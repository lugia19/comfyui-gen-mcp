"""ComfyUI extension installed in the Modal image and in the MCPB's local ComfyUI.

GET /comfy-gen/wait/{prompt_id}?timeout=S:

Holds the request until the prompt finishes or S seconds pass, then answers
{"state": "done", "status": ..., "outputs": ...}, {"state": "running"},
{"state": "pending", "position": n} or {"state": "unknown"}. The Worker waits with one held request
instead of polling /history and /queue: each request it makes costs it CPU, and a finished image is
seen at once instead of at the next poll. Clients fall back to polling on a 404, so a ComfyUI
without this extension still works.

Parent watchdog: with COMFY_GEN_PARENT_PID set (the MCPB sets it), ComfyUI exits when that process
is gone. Claude Desktop may end the extension without a chance to stop its ComfyUI (on Windows a
killed process leaves its children running), which would otherwise hold the GPU until reboot.

ComfyGenRemoveMarks (node): finds the signatures and watermarks some artist styles paint into an
image's corners (a YOLO detector, models/comfy_gen/MARK_DETECTOR) and fills each one with LaMa
(models/comfy_gen/MARK_INPAINTER) at full resolution: a crop around the mark, the mark grown a
little as the hole, pasted back with a soft edge. An image with no mark comes back as it was; a
missing package or model file, or any error, passes the image through with a log line, so a
generation never fails over it. The packs' workflows get it before their SaveImage when the
remove_marks setting is on (core packs.ts).

ComfyGenRedrawRegion and ComfyGenRedrawPaste (nodes): the redraw tool (core workflow.ts
redrawWorkflow). The first picks what to repaint (a caller's box, or the largest face the anime face
detector finds, models/comfy_gen/FACE_DETECTOR, run by onnxruntime), builds its soft mask, and hands
the sampler the whole image (the prompt describes all of it), or with area_only a crop around the
area scaled to about a megapixel (the prompt describes only the area: more pixels for a small
detail, no knowledge of the rest); the second puts the result back through the mask, so every other
pixel stays as it was and the image keeps its size and transparency.

ComfyGenInpaintControl (node): kohya's Anima ControlNet-LLLite inpainting control on a redraw's model
(models/comfy_gen; the model code is lllite.py, copied from kohya-ss/ComfyUI-Anima-LLLite under the
Apache License 2.0), so the repainted area continues what surrounds it.

ComfyGenAnimaRef (node): ArcAnima's Anima Reference Adapter on the model, so it draws the character
in a reference image in the scene the prompt describes (the generate_from_reference packs; the
weights are in models/comfy_gen, the code is anima_ref.py, copied from
ArcAnima/ComfyUI-Anima-Ref-Adapter under the Apache License 2.0). It can weaken the reference, so the
prompt's style comes through, and crop it to the head, so the prompt's clothes do.

ComfyGenCutout (node): turns ComfyUI's background removal (RMBG 2.0) into the RGBA image, cleaned:
background enclosed by the silhouette (which BiRefNet models keep) cleared where isnet-anime
(models/comfy_gen/ISNET) disagrees and the patch is the background's colour, the mask shrunk past
the light ring generated images have around their lineart, and the edge colours cleaned of the
background's.

Windows: psutil.virtual_memory() from GlobalMemoryStatusEx (winmem.py), switched at load, before
any prompt: psutil's own takes about 200 ms a call once a game has leaked handles, and ComfyUI calls
it for every weight it pins.

Loaded by ComfyUI from custom_nodes/, where it can import `server`. The nodes' heavy imports
(torch, ultralytics, spandrel, onnxruntime, scipy) are inside them: tests import this module without ComfyUI.
"""

import asyncio
import logging
import os
import sys
import threading
import time

MAX_WAIT_S = 120
CHECK_EVERY_S = 0.25


def job_state(queue, prompt_id: str) -> dict:
    """The prompt's state from ComfyUI's PromptQueue. The queue is read before the history: a job
    leaves the running set and enters the history under one lock, so it is always seen in one."""
    running, pending = queue.get_current_queue_volatile()
    if any(len(item) > 1 and item[1] == prompt_id for item in running):
        return {"state": "running"}
    ordered = sorted(pending, key=lambda item: item[0])
    for position, item in enumerate(ordered, 1):
        if len(item) > 1 and item[1] == prompt_id:
            return {"state": "pending", "position": position}
    entry = queue.get_history(prompt_id=prompt_id).get(prompt_id)
    if entry is None:
        return {"state": "unknown"}
    return {"state": "done", "status": entry.get("status"), "outputs": entry.get("outputs", {})}


async def wait_for(queue, prompt_id: str, timeout: float) -> dict:
    deadline = time.monotonic() + min(max(timeout, 0.0), MAX_WAIT_S)
    while True:
        state = job_state(queue, prompt_id)
        if state["state"] in ("done", "unknown") or time.monotonic() >= deadline:
            return state
        await asyncio.sleep(CHECK_EVERY_S)


def pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)  # POSIX only: on Windows this would terminate the process
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def watch_parent(pid: int, alive=pid_alive, every_s: float = 1.0, exit=os._exit) -> None:
    """Exit the process once *pid* is gone. Blocks; run it in a daemon thread. Every second: the
    check costs next to nothing, and on Linux Claude Desktop ends the extension without a signal it
    can catch, so this is how its ComfyUI stops (it took up to 5 s, checking every 5)."""
    while alive(pid):
        time.sleep(every_s)
    # Straight to the file descriptor: ComfyUI wraps sys.stdout in its log interceptor, whose buffer
    # os._exit would drop (seen live: the line never reached comfyui.log).
    try:
        os.write(sys.__stdout__.fileno() if sys.__stdout__ else 1, f"[comfy-gen] parent process {pid} is gone; exiting\n".encode())
    except OSError:
        pass
    exit(0)


def _start_watchdog() -> None:
    pid = os.environ.get("COMFY_GEN_PARENT_PID", "")
    if pid.isdigit():
        threading.Thread(target=watch_parent, args=(int(pid),), daemon=True, name="comfy-gen-watchdog").start()


def _register() -> None:
    from aiohttp import web
    from server import PromptServer

    server = PromptServer.instance

    @server.routes.get("/comfy-gen/wait/{prompt_id}")
    async def wait(request):
        try:
            timeout = float(request.query.get("timeout", "0"))
        except ValueError:
            return web.json_response({"error": "timeout must be a number"}, status=400)
        return web.json_response(await wait_for(server.prompt_queue, request.match_info["prompt_id"], timeout))


# ── Removing signatures and watermarks ──────────────────────────────────────────────────────────

MARK_DETECTOR = "mimilens_y26l.pt"  # MimiLens YOLO26 (huggingface.co/Minthy/MimiLens-Models)
MARK_INPAINTER = "big-lama.pt"  # LaMa, TorchScript, loaded by spandrel
MARK_FOLDER = "comfy_gen"  # models/comfy_gen, or the extra_model_paths key of that name
MARK_LABELS = ("watermark", "signature")  # not text or speech bubbles: those may belong in the image
# The hole: the box grown by this many pixels, or this share of its longer side, whichever is more
# (strokes run past the box, more so on bigger marks), out to the image's edge when within EDGE of it.
GROW_MIN, GROW_SHARE, EDGE = 8, 0.12, 24
FEATHER = 6  # the pasted fill's soft edge, in pixels
# Only a small box in a corner is a mark: the detector also takes holograms, floating text and logos
# on clothes for watermarks, as surely as real ones (up to 0.87), and filling those smudges the
# picture. Real marks were within 6.8% of the width from a side and 2.3% of the height from the top
# or bottom, and up to 2.2% of the image; the false ones sat further in, at 0.3% to 7%.
CORNER_X, CORNER_Y = 0.08, 0.04
MAX_SHARE = 0.04
# How sure the detector must be, at most: in a corner, small faint marks score down to 0.15. Here and
# not in the Worker's threshold (0.2), which also reaches nodes from before the corner rule.
MARK_CONF = 0.1


def is_mark(box, width, height):
    """Whether box [x0, y0, x1, y1] is where a signature or watermark goes, a corner of the image, and
    small enough to be one."""
    x0, y0, x1, y1 = box
    in_corner = min(x0, width - x1) <= CORNER_X * width and min(y0, height - y1) <= CORNER_Y * height
    return in_corner and (x1 - x0) * (y1 - y0) <= MAX_SHARE * width * height


def merge_boxes(boxes):
    """Boxes [x0, y0, x1, y1] that overlap or touch, joined: one mark found twice is filled once."""
    out = [list(b) for b in boxes]
    merged = True
    while merged:
        merged = False
        for i in range(len(out)):
            for j in range(i + 1, len(out)):
                a, b = out[i], out[j]
                if a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]:
                    out[i] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
                    del out[j]
                    merged = True
                    break
            if merged:
                break
    return out


def hole_box(box, width, height):
    """The area to fill for a mark's box: grown, clipped to the image, and taken to an edge it nearly
    touches (a signature in a corner often runs off it)."""
    x0, y0, x1, y1 = box
    g = max(GROW_MIN, int(GROW_SHARE * max(x1 - x0, y1 - y0)))
    x0, y0, x1, y1 = max(0, x0 - g), max(0, y0 - g), min(width, x1 + g), min(height, y1 + g)
    x0, y0 = (0 if x0 < EDGE else x0), (0 if y0 < EDGE else y0)
    x1, y1 = (width if width - x1 < EDGE else x1), (height if height - y1 < EDGE else y1)
    return [int(x0), int(y0), int(x1), int(y1)]


def crop_box(hole, width, height):
    """The crop LaMa sees around a hole: the hole and as much again around it (at least 48 px), so
    the fill has the surroundings to continue from, clipped to the image."""
    x0, y0, x1, y1 = hole
    m = max(48, (x1 - x0 + y1 - y0) // 2)
    return [max(0, x0 - m), max(0, y0 - m), min(width, x1 + m), min(height, y1 + m)]


_mark_models = {}


def _mark_model(kind):
    """The detector ("detect") or LaMa ("fill"), loaded once."""
    if kind not in _mark_models:
        import folder_paths

        path = folder_paths.get_full_path(MARK_FOLDER, MARK_DETECTOR if kind == "detect" else MARK_INPAINTER)
        if not path:
            raise FileNotFoundError(f"models/{MARK_FOLDER}/{MARK_DETECTOR if kind == 'detect' else MARK_INPAINTER} is missing")
        if kind == "detect":
            from ultralytics import YOLO

            _mark_models[kind] = YOLO(path)
        else:
            import comfy.model_management
            from spandrel import ModelLoader

            model = ModelLoader().load_from_file(path).model.eval()
            _mark_models[kind] = model.to(comfy.model_management.get_torch_device())
    return _mark_models[kind]


def _fill(image, holes):
    """*image* (H, W, C float tensor, 0-1) with each hole filled by LaMa, at full resolution."""
    import comfy.model_management
    import torch
    import torch.nn.functional as F

    lama = _mark_model("fill")
    device = comfy.model_management.get_torch_device()
    out = image.clone()
    height, width = image.shape[:2]
    for hole in holes:
        cx0, cy0, cx1, cy1 = crop_box(hole, width, height)
        crop = out[cy0:cy1, cx0:cx1].permute(2, 0, 1)[None, :3].to(device)
        mask = torch.zeros(1, 1, cy1 - cy0, cx1 - cx0, device=device)
        mask[..., hole[1] - cy0 : hole[3] - cy0, hole[0] - cx0 : hole[2] - cx0] = 1
        # LaMa wants sides in multiples of 8: pad (repeating the border), fill, cut the padding off.
        ph, pw = -crop.shape[2] % 8, -crop.shape[3] % 8
        with torch.no_grad():
            filled = lama(F.pad(crop, (0, pw, 0, ph), mode="replicate"), F.pad(mask, (0, pw, 0, ph)))
        filled = filled[..., : crop.shape[2], : crop.shape[3]].clamp(0, 1)
        r = FEATHER // 2  # a soft edge: the hole grown by r, then blurred over r
        soft = F.max_pool2d(mask, 2 * r + 1, stride=1, padding=r)
        soft = F.avg_pool2d(F.avg_pool2d(soft, 2 * r + 1, stride=1, padding=r, count_include_pad=False), 2 * r + 1, stride=1, padding=r, count_include_pad=False)
        mixed = crop * (1 - soft) + filled * soft
        out[cy0:cy1, cx0:cx1, :3] = mixed[0].permute(1, 2, 0).to(out.device, out.dtype)
    return out


def remove_marks(images, threshold):
    """The batch (B, H, W, C float tensor) with the signatures and watermarks found in each filled."""
    import comfy.model_management
    import numpy as np
    import torch
    from PIL import Image

    detector = _mark_model("detect")
    device = str(comfy.model_management.get_torch_device())
    out = []
    for image in images:
        height, width = image.shape[:2]
        rgb = Image.fromarray((image[..., :3].cpu().numpy() * 255).round().astype(np.uint8))
        found = detector.predict(rgb, conf=min(threshold, MARK_CONF), device=device, verbose=False)[0]
        boxes = [[int(v) for v in b] for c, b in zip(found.boxes.cls.tolist(), found.boxes.xyxy.tolist()) if found.names[int(c)] in MARK_LABELS]
        boxes = [b for b in boxes if is_mark(b, width, height)]
        if not boxes:
            out.append(image)
            continue
        holes = merge_boxes([hole_box(b, width, height) for b in boxes])
        logging.info(f"[comfy-gen] removing {len(holes)} signature/watermark area(s)")
        out.append(_fill(image, holes))
    return torch.stack(out)


class ComfyGenRemoveMarks:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"images": ("IMAGE",), "threshold": ("FLOAT", {"default": 0.2, "min": 0.05, "max": 0.95, "step": 0.05})}}

    RETURN_TYPES = ("IMAGE",)
    FUNCTION = "run"
    CATEGORY = "comfy-gen"

    def run(self, images, threshold=0.2):
        try:
            return (remove_marks(images, threshold),)
        except Exception as e:  # never fail a generation over this: the image as it was
            logging.warning(f"[comfy-gen] signature/watermark removal skipped: {type(e).__name__}: {e}")
            return (images,)


# ── Redrawing part of an image ─────────────────────────────────────────────────────────────────

FACE_DETECTOR = "face_detect_v1.4_s.onnx"  # deepghs/anime_face_detection v1.4 s (YOLOv8, MIT), in MARK_FOLDER
FACE_SIZE, FACE_CONF, FACE_IOU = 640, 0.3, 0.5
FACE_GROW = 1.2  # a found face, grown: the redrawn ellipse takes in the chin and the fringe
# A caller's box, grown: an estimated box need not be exact, and the model needs room to draw the
# thing whole (a knight's hand at 1.15 was mostly left out; 1.5 drew it in 6 of 8 tries, 2 redrew
# too much around it).
BOX_GROW = 1.5
DEFAULT_PIXELS = 1024 * 1024
# area_only: the crop is a square this many times the grown area's longer side (some surroundings
# to continue from), sampled at REGION_PIXELS, scaled up when smaller: the point of the mode.
CONTEXT = 2.0
REGION_PIXELS = 1024 * 1024
# The mask's soft edge (Gaussian sigma): this share of the grown area's shorter side. DifferentialDiffusion
# already eases the repaint into the edge; 0.08 left the knight's new hand half see-through.
FEATHER_SHARE = 0.04
ROUND_SHARE = 0.2  # a box's corner radius: this share of its shorter side
SIDE_STEP = 16  # sampled sides are multiples of this (the latent's 8, times the model's 2x2 patches)
NO_FACE = "No face found in this image: pass a box around it instead."
# extend (outpainting, v1.21.0): the canvas grown by shares of the image's sides. The repainted area is
# the new border and a band of the original; the original comes back from further in, where the
# sampler barely changed it, so nothing it cut through shows half-transparent (the spike's ghosts).
# All as shares of the image's shorter side (the spike's pixels at about 1024).
EXTEND_OVERLAP = 0.047  # the band of the original repainted with the border (48 px)
EXTEND_INSET = 0.031  # the original pasted back from this much further in (32 px)
EXTEND_FEATHER = 0.016  # the masks' soft edge (16 px)
EXTEND_FILL_BLUR = 0.023  # the new border starts as the image's edge, stretched and blurred (24 px)


def parse_box(text, width, height):
    """A caller's box, "left,top,right,bottom" fractions of the image, in pixels; None for "" (the
    largest face)."""
    text = (text or "").strip()
    if not text:
        return None
    parts = [float(v) for v in text.split(",")]
    if len(parts) != 4:
        raise ValueError(f"box must be 4 numbers, got {text!r}")
    l, t, r, b = (min(1.0, max(0.0, v)) for v in parts)
    if r <= l or b <= t:
        raise ValueError(f"box {text!r} is empty: left < right and top < bottom")
    return [l * width, t * height, r * width, b * height]


def parse_extend(text, width, height):
    """extend's "left,top,right,bottom" shares of the image's width and height, as whole pixels;
    None for "". Each side 0 or more, at most 1 per axis (twice the image), one side at least."""
    text = (text or "").strip()
    if not text:
        return None
    parts = [float(v) for v in text.split(",")]
    if len(parts) != 4 or any(v < 0 for v in parts):
        raise ValueError(f"extend must be 4 shares of 0 or more, got {text!r}")
    l, t, r, b = parts
    if l + r > 1.0001 or t + b > 1.0001:
        raise ValueError(f"extend {text!r} grows an axis more than twice: at most 1 per axis per call")
    pad = [round(l * width), round(t * height), round(r * width), round(b * height)]
    if not any(pad):
        raise ValueError(f"extend {text!r} adds nothing")
    return pad


def extend_geometry(width, height, pad):
    """For a *width* x *height* image padded by *pad* (left, top, right, bottom pixels): the canvas
    size, the original's offset in it, the part of the original the sampler keeps (inside the band)
    and the part pasted back (further in), boxes [x0, y0, x1, y1] in canvas pixels."""
    l, t, r, b = pad
    short = min(width, height)
    ov, ins = round(EXTEND_OVERLAP * short), round(EXTEND_INSET * short)

    def shrink(box, d):
        return [box[0] + (d if l else 0), box[1] + (d if t else 0), box[2] - (d if r else 0), box[3] - (d if b else 0)]

    keep = shrink([l, t, l + width, t + height], ov)
    return (width + l + r, height + t + b), (l, t), keep, shrink(keep, ins)


def grow(box, factor):
    """*box* scaled by *factor* about its centre."""
    x0, y0, x1, y1 = box
    cx, cy, hw, hh = (x0 + x1) / 2, (y0 + y1) / 2, (x1 - x0) * factor / 2, (y1 - y0) * factor / 2
    return [cx - hw, cy - hh, cx + hw, cy + hh]


def crop_for(box, width, height):
    """area_only's crop, [x0, y0, x1, y1] in pixels: a square of CONTEXT times *box*'s longer side
    around it, kept inside the image (moved in from an edge before it is cut)."""
    x0, y0, x1, y1 = box
    side = CONTEXT * max(x1 - x0, y1 - y0)

    def span(c, limit):
        s = min(side, limit)
        lo = min(max(c - s / 2, 0), limit - s)
        return int(round(lo)), int(round(lo + s))

    cx0, cx1 = span((x0 + x1) / 2, width)
    cy0, cy1 = span((y0 + y1) / 2, height)
    return [cx0, cy0, cx1, cy1]


def sample_size(width, height, pixels, scale_up=False):
    """(w, h) to sample a *width* x *height* image at: its own size, or *pixels* in area when it is
    bigger (or, with *scale_up*, smaller), the sides rounded to multiples of SIDE_STEP."""
    s = (pixels / (width * height)) ** 0.5
    if not scale_up:
        s = min(1.0, s)
    return tuple(max(SIDE_STEP, round(side * s / SIDE_STEP) * SIDE_STEP) for side in (width, height))


def shape_mask(height, width, box, ellipse):
    """A (height, width) float mask: 1 inside *box* (an ellipse, else a rounded rectangle), its edge
    blurred by FEATHER_SHARE of the box's shorter side."""
    import torch

    x0, y0, x1, y1 = box
    cx, cy, hw, hh = (x0 + x1) / 2, (y0 + y1) / 2, (x1 - x0) / 2, (y1 - y0) / 2
    ys = torch.arange(height, dtype=torch.float32)[:, None] + 0.5
    xs = torch.arange(width, dtype=torch.float32)[None, :] + 0.5
    if ellipse:
        inside = ((xs - cx) / hw) ** 2 + ((ys - cy) / hh) ** 2 <= 1
    else:
        r = ROUND_SHARE * min(hw, hh) * 2
        dx = ((xs - cx).abs() - (hw - r)).clamp(min=0)
        dy = ((ys - cy).abs() - (hh - r)).clamp(min=0)
        inside = dx**2 + dy**2 <= r**2
    return blur(inside.float()[None, None], FEATHER_SHARE * min(hw, hh) * 2)[0, 0].clamp(0, 1)


def blur(x, sigma):
    """A (B, C, H, W) batch blurred by a Gaussian of *sigma* pixels (the edges replicated)."""
    import torch
    import torch.nn.functional as F

    if sigma < 0.5:
        return x
    k = int(3 * sigma)
    g = torch.exp(-(torch.arange(-k, k + 1, dtype=torch.float32) ** 2) / (2 * sigma**2))
    g = (g / g.sum()).to(x).view(1, 1, 1, -1).repeat(x.shape[1], 1, 1, 1)  # (C, 1, 1, K): each channel alone
    x = F.conv2d(F.pad(x, (k, k, 0, 0), mode="replicate"), g, groups=x.shape[1])
    return F.conv2d(F.pad(x, (0, 0, k, k), mode="replicate"), g.transpose(-1, -2), groups=x.shape[1])


def box_mask(height, width, box, sigma):
    """A (height, width) float mask, 1 inside *box*, its edge blurred by *sigma* pixels."""
    import torch

    x0, y0, x1, y1 = (int(round(v)) for v in box)
    m = torch.zeros(1, 1, height, width)
    m[..., max(0, y0):y1, max(0, x0):x1] = 1
    return blur(m, sigma)[0, 0].clamp(0, 1)


def extend_region(image, extend_text, max_pixels):
    """extend's (sample, mask, region): the canvas (the image, its edge stretched and blurred into the
    new border), the mask to repaint (the border and a band of the original), and the paste-back."""
    import torch
    import torch.nn.functional as F

    height, width = image.shape[1:3]
    pad = parse_extend(extend_text, width, height)
    (cw, ch), (ox, oy), keep, paste = extend_geometry(width, height, pad)
    short = min(width, height)
    rgb = image[:1, ..., :3].movedim(-1, 1)
    canvas = F.pad(rgb, (pad[0], pad[2], pad[1], pad[3]), mode="replicate")
    canvas = blur(canvas, EXTEND_FILL_BLUR * short)
    canvas[..., oy : oy + height, ox : ox + width] = rgb
    canvas = canvas.movedim(1, -1)
    feather = EXTEND_FEATHER * short
    repaint = 1 - box_mask(ch, cw, keep, feather)
    back = torch.minimum(box_mask(ch, cw, paste, feather), box_mask(ch, cw, [ox, oy, ox + width, oy + height], 0))
    sw, sh = sample_size(cw, ch, max_pixels)
    sample = resize(canvas, sw, sh)
    mask = resize(repaint[None, ..., None], sw, sh)[..., 0]
    return sample, mask, {"canvas": [cw, ch], "offset": [ox, oy], "keep": back.to(torch.float32)}


def resize(images, width, height):
    """A (B, H, W, C) batch resized to *width* x *height* (bicubic, antialiased when shrinking)."""
    import torch.nn.functional as F

    out = F.interpolate(images.movedim(-1, 1), size=(height, width), mode="bicubic", antialias=True, align_corners=False)
    return out.movedim(1, -1).clamp(0, 1)


def face_boxes(output, scale, conf=FACE_CONF):
    """Face boxes [x0, y0, x1, y1] in source pixels from the detector's (5, N) output (centre x,
    centre y, width, height at the letterboxed size, score), largest first."""
    import torch
    from torchvision.ops import nms

    out = torch.as_tensor(output, dtype=torch.float32)
    keep = out[4] >= conf
    cx, cy, w, h, score = out[:, keep]
    boxes = torch.stack([cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2], dim=1) / scale
    boxes = boxes[nms(boxes, score, FACE_IOU)]
    area = (boxes[:, 2] - boxes[:, 0]) * (boxes[:, 3] - boxes[:, 1])
    return boxes[area.argsort(descending=True)].tolist()


_face_session = []


def largest_face(image, missing=NO_FACE):
    """The largest face in *image* (H, W, C float tensor), [x0, y0, x1, y1] in pixels; raises
    ValueError(*missing*) when there is none."""
    import numpy as np

    if not _face_session:
        import folder_paths
        import onnxruntime

        path = folder_paths.get_full_path(MARK_FOLDER, FACE_DETECTOR)
        if not path:
            raise FileNotFoundError(f"models/{MARK_FOLDER}/{FACE_DETECTOR} is missing")
        _face_session.append(onnxruntime.InferenceSession(path, providers=["CPUExecutionProvider"]))
    height, width = image.shape[:2]
    scale = FACE_SIZE / max(width, height)
    small = resize(image[None, ..., :3], max(1, round(width * scale)), max(1, round(height * scale)))[0]
    board = np.full((FACE_SIZE, FACE_SIZE, 3), 114 / 255, dtype=np.float32)  # letterboxed, YOLO's grey
    board[: small.shape[0], : small.shape[1]] = small.cpu().numpy()
    output = _face_session[0].run(None, {"images": board.transpose(2, 0, 1)[None]})[0][0]
    boxes = face_boxes(output, scale)
    if not boxes:
        raise ValueError(missing)
    return boxes[0]


def redraw_region(image, box_text, max_pixels, area_only=False, extend_text=""):
    """(sample, mask, region) for the first image of a batch: the image to sample (all of it, scaled
    down to *max_pixels* if over; with *area_only* a crop around the area, scaled to REGION_PIXELS
    either way; with *extend_text* the grown canvas), its mask, and what ComfyGenRedrawPaste needs to
    put the result back."""
    import torch

    if (extend_text or "").strip():
        return extend_region(image, extend_text, max_pixels)

    height, width = image.shape[1:3]
    box = parse_box(box_text, width, height)
    face = box is None
    box = grow(largest_face(image[0]) if face else box, FACE_GROW if face else BOX_GROW)
    full = shape_mask(height, width, box, ellipse=face)
    x0, y0, x1, y1 = crop = crop_for(box, width, height) if area_only else [0, 0, width, height]
    if area_only:
        sw, sh = sample_size(x1 - x0, y1 - y0, min(REGION_PIXELS, max_pixels), scale_up=True)
    else:
        sw, sh = sample_size(width, height, max_pixels)
    sample = resize(image[:1, y0:y1, x0:x1, :3], sw, sh)
    mask = resize(full[None, y0:y1, x0:x1, None], sw, sh)[..., 0]
    return sample, mask, {"crop": crop, "mask": full.to(torch.float32)}


def redraw_paste(original, redrawn, region, alpha=None):
    """*original* with *redrawn* blended in through the region's mask: every pixel outside it as it
    was, the output the original's size. A source with transparency (LoadImage's mask, 1 where
    transparent) gets its alpha back. After extend: the canvas, with the original pasted back from
    inside its band (opaque: the border has no transparency to give)."""
    import torch

    if "canvas" in region:
        (cw, ch), (ox, oy) = region["canvas"], region["offset"]
        out = resize(redrawn[:1, ..., :3].to(original), cw, ch).clone()
        h, w = original.shape[1:3]
        k = region["keep"][oy : oy + h, ox : ox + w, None].to(out)
        out[:, oy : oy + h, ox : ox + w] = out[:, oy : oy + h, ox : ox + w] * (1 - k) + original[:1, ..., :3].to(out) * k
        return out

    out = original[:1, ..., :3].clone()
    x0, y0, x1, y1 = region.get("crop") or [0, 0, out.shape[2], out.shape[1]]
    part = resize(redrawn[:1, ..., :3].to(out), x1 - x0, y1 - y0)
    m = region["mask"][y0:y1, x0:x1, None].to(out)
    out[:, y0:y1, x0:x1] = out[:, y0:y1, x0:x1] * (1 - m) + part * m
    if alpha is not None and tuple(alpha.shape[-2:]) == tuple(out.shape[1:3]) and float(alpha.max()) > 0:
        out = torch.cat([out, (1 - alpha[:1, ..., None]).to(out)], dim=-1)
    return out


class ComfyGenRedrawRegion:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE",),
                "box": ("STRING", {"default": ""}),
                "max_pixels": ("INT", {"default": DEFAULT_PIXELS, "min": 65536, "max": 16777216}),
            },
            # Optional, so a graph without them (before v1.20.0, v1.21.0) samples the whole image as it did.
            "optional": {"area_only": ("BOOLEAN", {"default": False}), "extend": ("STRING", {"default": ""})},
        }

    RETURN_TYPES = ("IMAGE", "MASK", "CG_REGION")
    RETURN_NAMES = ("sample", "mask", "region")
    FUNCTION = "run"
    CATEGORY = "comfy-gen"

    def run(self, image, box="", max_pixels=DEFAULT_PIXELS, area_only=False, extend=""):
        return redraw_region(image, box, max_pixels, area_only, extend)


class ComfyGenRedrawPaste:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"original": ("IMAGE",), "redrawn": ("IMAGE",), "region": ("CG_REGION",)}, "optional": {"alpha": ("MASK",)}}

    RETURN_TYPES = ("IMAGE",)
    FUNCTION = "run"
    CATEGORY = "comfy-gen"

    def run(self, original, redrawn, region, alpha=None):
        return (redraw_paste(original, redrawn, region, alpha),)


# ── Inpainting control: kohya's Anima ControlNet-LLLite on a redraw ────────────────────────────
# Adapted from kohya-ss/ComfyUI-Anima-LLLite nodes.py (commit b7495bd, Apache License 2.0; the model
# code is lllite.py beside this file). The weights (a 4-channel inpainting control: the image with the
# area blanked, and the mask) guide the sampler to continue what surrounds the area; without them
# Anima redrew a glove into the hip and lightened a muzzle (design §3, Redraw).


def control_hw(latent_h, latent_w, patch=2):
    """The size the control image and mask are resized to: the latent padded to whole patches, times 8
    (the control's first convolution has stride 16; an odd latent side would silently skip it)."""
    return -(-latent_h // patch) * patch * 8, -(-latent_w // patch) * patch * 8


def control_cond(image, mask, latent_h, latent_w, masked_input, device, dtype, patch=2):
    """(1, 4, H, W) in [-1, 1]: the image (blanked inside the area when the weights were trained so)
    and the mask, binarized at 0.5, as the fourth channel."""
    import torch
    import torch.nn.functional as F

    h, w = control_hw(latent_h, latent_w, patch)
    rgb = image[:1].permute(0, 3, 1, 2)
    if tuple(rgb.shape[-2:]) != (h, w):
        rgb = F.interpolate(rgb, size=(h, w), mode="bicubic", align_corners=False).clamp(0.0, 1.0)
    m = mask[:1].unsqueeze(1).float()
    if tuple(m.shape[-2:]) != (h, w):
        m = F.interpolate(m, size=(h, w), mode="nearest")
    m = (m >= 0.5).to(rgb.dtype)
    rgb = rgb * 2.0 - 1.0
    if masked_input:
        rgb = rgb * (1 - m)
    return torch.cat([rgb, m * 2.0 - 1.0], dim=1).to(device=device, dtype=dtype)


def apply_inpaint_control(model, weights_path, image, mask, strength):
    """A clone of *model* that runs the control on every sampler step, through ComfyUI's model wrapper
    (an earlier wrapper, if any, still runs inside it)."""
    from .lllite import ASPP_DEFAULT_DILATIONS, ControlNetLLLiteDiT, load_lllite_weights, read_lllite_metadata

    meta = read_lllite_metadata(weights_path)
    if int(meta.get("lllite.cond_in_channels", 3)) != 4:
        raise ValueError(f"{os.path.basename(weights_path)} is not an inpainting control (it takes no mask)")
    use_aspp = str(meta.get("lllite.use_aspp", "false")).lower() == "true"
    dilations = meta.get("lllite.aspp_dilations")
    masked_input = str(meta.get("lllite.inpaint_masked_input", "false")).lower() == "true"
    dit = model.model.diffusion_model
    patch = int(getattr(dit, "patch_spatial", 2))
    control = ControlNetLLLiteDiT(
        dit,
        cond_emb_dim=int(meta.get("lllite.cond_emb_dim", 32)),
        mlp_dim=int(meta.get("lllite.mlp_dim", 64)),
        target_layers=meta.get("lllite.target_atomics", meta.get("lllite.target_layers", "self_attn_q")),
        multiplier=strength,
        cond_dim=int(meta.get("lllite.cond_dim", 64)),
        cond_resblocks=int(meta.get("lllite.cond_resblocks", 1)),
        use_aspp=use_aspp,
        aspp_dilations=tuple(int(d) for d in dilations.split(",") if d.strip()) if use_aspp and dilations else ASPP_DEFAULT_DILATIONS,
        cond_in_channels=4,
        inpaint_masked_input=masked_input,
    )
    load_lllite_weights(control, weights_path, strict=False)
    control.eval().requires_grad_(False)
    image, mask = image.detach().clone(), mask.detach().clone()
    cache = {"to": None, "key": None, "cond": None}
    earlier = model.model_options.get("model_function_wrapper")

    def wrapper(apply_model, args):
        x, t, c = args["input"], args["timestep"], args["c"]
        tag = (x.device, x.dtype)
        if cache["to"] != tag:
            control.to(device=x.device, dtype=x.dtype)
            cache["to"], cache["cond"] = tag, None
        key = (int(x.shape[-2]), int(x.shape[-1]), tag)
        if cache["key"] != key or cache["cond"] is None:
            cache["cond"] = control_cond(image, mask, key[0], key[1], masked_input, x.device, x.dtype, patch)
            cache["key"] = key
        control.set_multiplier(strength)
        control.set_cond_image(cache["cond"])
        control.apply_to()
        try:
            if earlier is not None:
                return earlier(apply_model, {"input": x, "timestep": t, "c": c})
            return apply_model(x, t, **c)
        finally:
            control.restore()
            control.clear_cond_image()

    patched = model.clone()
    patched.set_model_unet_function_wrapper(wrapper)
    return patched


class ComfyGenInpaintControl:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "model": ("MODEL",),
                "image": ("IMAGE",),
                "mask": ("MASK",),  # 1 = repaint, 0 = keep
                "control_name": ("STRING", {"default": "anima-lllite-inpainting-v2.safetensors"}),
                "strength": ("FLOAT", {"default": 1.0, "min": 0.0, "max": 2.0, "step": 0.05}),
            }
        }

    RETURN_TYPES = ("MODEL",)
    FUNCTION = "run"
    CATEGORY = "comfy-gen"

    def run(self, model, image, mask, control_name, strength=1.0):
        import folder_paths

        path = folder_paths.get_full_path(MARK_FOLDER, control_name)
        if not path:
            raise FileNotFoundError(f"The inpainting control {control_name} is not in models/{MARK_FOLDER}")
        return (apply_inpaint_control(model, path, image, mask, strength),)


# ── Characters from a reference: the Anima Reference Adapter ──────────────────────────────────

ANIMA_REF = "anima_ref_adapter_v2_r64.safetensors"  # in MARK_FOLDER: the generate_from_reference packs' model


# head_only: the reference cropped to its head, so the prompt can dress the character (what the adapter
# sees, it draws). The detector's face box grown by these shares of its sides: the hair, and ears on
# top of the head; nothing under the chin, where a collar would come along (tested 2026-11-24).
HEAD_SIDE, HEAD_UP = 0.4, 1.0
NO_HEAD = "No face found in the reference: use one that shows the face, or leave new_outfit out."


def head_box(face, width, height):
    """The head around *face* ([x0, y0, x1, y1] in pixels), in whole pixels inside the image."""
    x0, y0, x1, y1 = face
    w, h = x1 - x0, y1 - y0
    return [
        max(0, round(x0 - HEAD_SIDE * w)),
        max(0, round(y0 - HEAD_UP * h)),
        min(width, round(x1 + HEAD_SIDE * w)),
        min(height, round(y1)),
    ]


def crop_head(image):
    """The first image of a batch, cropped to its largest face's head."""
    height, width = image.shape[1:3]
    x0, y0, x1, y1 = head_box(largest_face(image[0], NO_HEAD), width, height)
    return image[:1, y0:y1, x0:x1, :3]


class ComfyGenAnimaRef:
    """The model, after its LoRAs, patched to draw the reference image's character (anima_ref.py,
    ArcAnima's Anima Reference Adapter). *ref_guidance* above 1 costs a model call per step
    (*ref_end* ends that guidance, not the reference).
    Weakening the reference: *ref_cutoff*, the share of the steps it is on for, and *blend*, its
    share of each step (a model call more per step); 1 leaves either out. *head_only* crops it to
    the head."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "model": ("MODEL",),
                "vae": ("VAE",),
                "image": ("IMAGE",),
                "adapter_name": ("STRING", {"default": ANIMA_REF}),
                "ref_guidance": ("FLOAT", {"default": 4.5, "min": 0.0, "max": 20.0, "step": 0.1}),
                "correction": (["apg", "rescale", "none"],),
            },
            "optional": {
                "ref_end": ("FLOAT", {"default": 1.0, "min": 0.0, "max": 1.0, "step": 0.01}),
                "ref_megapixels": ("FLOAT", {"default": 1.0, "min": 0.25, "max": 2.0, "step": 0.05}),
                "ref_cutoff": ("FLOAT", {"default": 1.0, "min": 0.0, "max": 1.0, "step": 0.01}),
                "blend": ("FLOAT", {"default": 1.0, "min": 0.0, "max": 1.0, "step": 0.01}),
                "head_only": ("BOOLEAN", {"default": False}),
            },
        }

    RETURN_TYPES = ("MODEL",)
    FUNCTION = "run"
    CATEGORY = "comfy-gen"

    def run(self, model, vae, image, adapter_name, ref_guidance, correction, ref_end=1.0, ref_megapixels=1.0,
            ref_cutoff=1.0, blend=1.0, head_only=False):
        if not ref_cutoff or not blend:
            return (model,)  # no reference at all

        import folder_paths

        from .anima_ref import apply

        path = folder_paths.get_full_path(MARK_FOLDER, adapter_name)
        if not path:
            raise FileNotFoundError(f"The reference adapter {adapter_name} is not in models/{MARK_FOLDER}")
        if head_only:
            image = crop_head(image)
        return (apply(model, vae, image, path, ref_guidance, correction, ref_end=ref_end, ref_megapixels=ref_megapixels,
                      ref_cutoff=ref_cutoff, blend=blend),)


# ── Cut-outs: the background removal's mask, cleaned ──────────────────────────────────────────

ISNET = "isnet-anime.onnx"  # skytnt/anime-seg (Apache-2.0), in MARK_FOLDER: the second opinion on gaps
ISNET_SIZE = 1024
# A plain background: the median colour of what the mask clears, its pixels within this of it.
PLAIN_SPREAD = 0.05
# A patch the base model keeps and isnet clears is background (hair-enclosed gaps, which BiRefNet
# models fill) when its median colour is within this of the background's; the user's sprites
# measured 0.01 to 0.05 for such gaps, 0.25 for a cream inner ear.
GAP_DISTANCE = 0.12
GAP_GROW = 4  # a cleared patch's rim goes too: the shading next to the hair, else a ring stays
# The generated images have a ring lighter than the background just outside the lineart, and every
# mask's soft edge keeps a sliver of it (a white contour over dark scenes): the mask shrinks by this
# many pixels, which thick anime lineart doesn't miss.
SHRINK = 2
MIN_ALPHA = 0.05  # decontamination's floor: below it the colour would blow up for no visible gain

_isnet = []


def isnet_alpha(rgb):
    """isnet-anime's subject alpha for *rgb* (H, W, 3 float 0-1 numpy), at its size (rembg's
    dis_anime preprocessing)."""
    import numpy as np
    from PIL import Image

    if not _isnet:
        import folder_paths
        import onnxruntime

        path = folder_paths.get_full_path(MARK_FOLDER, ISNET)
        if not path:
            raise FileNotFoundError(f"models/{MARK_FOLDER}/{ISNET} is missing")
        _isnet.append(onnxruntime.InferenceSession(path, providers=["CPUExecutionProvider"]))
    height, width = rgb.shape[:2]
    im = Image.fromarray((rgb * 255).round().astype(np.uint8)).resize((ISNET_SIZE, ISNET_SIZE), Image.LANCZOS)
    x = np.asarray(im, np.float32)
    x = x / max(float(x.max()), 1e-6) - np.array([0.485, 0.456, 0.406], np.float32)
    session = _isnet[0]
    pred = session.run(None, {session.get_inputs()[0].name: x.transpose(2, 0, 1)[None]})[0][0, 0]
    pred = (pred - pred.min()) / max(float(pred.max() - pred.min()), 1e-6)
    out = Image.fromarray((pred * 255).astype(np.uint8)).resize((width, height), Image.LANCZOS)
    return np.asarray(out, np.float32) / 255


def background_colour(rgb, alpha):
    """The plain background's colour: the median of what *alpha* clears; None when there is too
    little of it or it isn't plain."""
    import numpy as np

    clear = rgb[alpha < 0.02]
    if len(clear) < 100:
        return None
    colour = np.median(clear, axis=0)
    spread = np.median(np.abs(clear - colour), axis=0).max()
    return colour if spread <= PLAIN_SPREAD else None


def clear_gaps(rgb, alpha, second, colour):
    """*alpha* with the background-coloured patches it keeps and *second* clears taken from
    *second*, each with its rim."""
    import numpy as np
    from scipy import ndimage

    labels, count = ndimage.label((alpha > 0.5) & (second < 0.5))
    if not count:
        return alpha
    distance = np.abs(rgb - colour).max(axis=2)
    medians = np.asarray(ndimage.median(distance, labels, index=np.arange(1, count + 1)))
    gaps = np.isin(labels, np.arange(1, count + 1)[medians < GAP_DISTANCE])
    if not gaps.any():
        return alpha
    gaps = ndimage.binary_dilation(gaps, iterations=GAP_GROW)
    out = alpha.copy()
    out[gaps] = np.minimum(alpha[gaps], second[gaps])
    return out


def shrink(alpha, px=SHRINK):
    """*alpha* pulled in by *px* pixels all round."""
    from scipy import ndimage

    return ndimage.grey_erosion(alpha, size=(2 * px + 1, 2 * px + 1)) if px else alpha


def decontaminate(rgb, alpha, colour):
    """*rgb* with the background's share taken out of the colour of every partly transparent pixel."""
    import numpy as np

    out = rgb.copy()
    soft = (alpha > 0) & (alpha < 1)
    out[soft] = np.clip(colour + (rgb[soft] - colour) / np.maximum(alpha[soft, None], MIN_ALPHA), 0, 1)
    return out


def cutout(rgb, alpha, second=None):
    """(rgb, alpha) for one image: *alpha* (the base model's) with enclosed background gaps cleared
    by *second* (isnet's, when there is one), shrunk, and the edge colours cleaned of the background.
    On a background that isn't plain, only the shrink."""
    colour = background_colour(rgb, alpha)
    if colour is not None and second is not None:
        alpha = clear_gaps(rgb, alpha, second, colour)
    alpha = shrink(alpha)
    if colour is not None:
        rgb = decontaminate(rgb, alpha, colour)
    return rgb, alpha


def cutout_batch(images, masks):
    """RGBA images (B, H, W, 4) from *images* and RemoveBackground's subject *masks* (B, H, W)."""
    import numpy as np
    import torch

    out = []
    for i, image in enumerate(images):
        rgb = image[..., :3].cpu().numpy().astype(np.float32)
        alpha = masks[min(i, len(masks) - 1)].cpu().numpy().astype(np.float32)
        try:
            second = isnet_alpha(rgb)
        except Exception as e:  # no second opinion: the rest still runs
            logging.warning(f"[comfy-gen] cut-out without isnet: {type(e).__name__}: {e}")
            second = None
        rgb, alpha = cutout(rgb, alpha, second)
        out.append(torch.from_numpy(np.concatenate([rgb, alpha[..., None]], axis=2)))
    return torch.stack(out).to(images.dtype)


class ComfyGenCutout:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"image": ("IMAGE",), "mask": ("MASK",)}}

    RETURN_TYPES = ("IMAGE",)
    FUNCTION = "run"
    CATEGORY = "comfy-gen"

    def run(self, image, mask):
        return (cutout_batch(image, mask),)


NODE_CLASS_MAPPINGS = {
    "ComfyGenRemoveMarks": ComfyGenRemoveMarks,
    "ComfyGenRedrawRegion": ComfyGenRedrawRegion,
    "ComfyGenRedrawPaste": ComfyGenRedrawPaste,
    "ComfyGenInpaintControl": ComfyGenInpaintControl,
    "ComfyGenAnimaRef": ComfyGenAnimaRef,
    "ComfyGenCutout": ComfyGenCutout,
}
NODE_DISPLAY_NAME_MAPPINGS = {
    "ComfyGenRemoveMarks": "Remove signatures and watermarks (Comfy-Gen)",
    "ComfyGenRedrawRegion": "Redraw: region and mask (Comfy-Gen)",
    "ComfyGenRedrawPaste": "Redraw: paste back (Comfy-Gen)",
    "ComfyGenInpaintControl": "Redraw: inpainting control, Anima LLLite (Comfy-Gen)",
    "ComfyGenAnimaRef": "Character from a reference, Anima Reference Adapter (Comfy-Gen)",
    "ComfyGenCutout": "Cut-out: clean the background removal (Comfy-Gen)",
}


def _register_mark_folder() -> None:
    """models/comfy_gen as a model folder, besides any path extra_model_paths.yaml gives it."""
    import folder_paths

    folder_paths.add_model_folder_path(MARK_FOLDER, os.path.join(folder_paths.models_dir, MARK_FOLDER))


try:
    import server as _comfy_server  # noqa: F401  (only importable inside ComfyUI)
except ImportError:
    pass
else:
    if sys.platform == "win32":
        from . import winmem

        winmem.install()
    _register()
    _register_mark_folder()
    _start_watchdog()
