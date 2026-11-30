"""
More stable depth (Z) for capture_and_detect.py:

    capture_averaged(gateway, n)  RGB of the first frame + the depth of n frames averaged
                                  pixel by pixel (median, 0 = no depth is ignored)
    mask_depth(depth, mask)       median depth inside the central half of the mask's
                                  width and height, excluding background and edges

The camera does not move between the frames, so the RGB of the first frame matches the
averaged depth. Needs: numpy, opencv-python, requests (through the gateway object).
"""

import time

import numpy as np

DEPTH_CORE_FRACTION = 0.5  # fraction of the mask's width AND height kept for depth
NEW_FRAME_WAIT = 2.0   # s, longest wait for the camera to deliver the next frame


def _frame(r, dtype, planes=1):
    """Raw frame bytes -> (planes, H, W) array, sized from the X-Frame-* headers."""
    w, h = int(r.headers["X-Frame-Width"]), int(r.headers["X-Frame-Height"])
    return np.frombuffer(r.content, dtype).reshape(planes, h, w)


def _pair(gateway, tries=5):
    """One matching RGB + depth pair from the gateway: (rgb BGR HxWx3, depth uint16 HxW, sequence)."""
    for _ in range(tries):
        r_rgb, r_depth = gateway.get("/camera/rgb"), gateway.get("/camera/depth")
        seq = r_depth.headers["X-Frame-Sequence"]
        if r_rgb.headers["X-Frame-Sequence"] == seq:
            rgb = _frame(r_rgb, np.uint8, 3).transpose(1, 2, 0).copy()   # planar BGR
            return rgb, _frame(r_depth, np.uint16)[0], seq
    raise RuntimeError("Could not get a matching RGB + depth pair from the gateway")


def average_depth(depths):
    """Pixel-by-pixel mean of several depth images (uint16 mm); 0 (no depth) is ignored,
    a pixel without depth in every image stays 0. (Saved as the capture's depth image;
    each object's Z is the mean of its Z in the single frames, see capture_and_detect.describe.)"""
    stack = np.stack(depths).astype(np.float32)
    stack[stack == 0] = np.nan
    with np.errstate(all="ignore"):
        mean = np.nanmean(stack, axis=0)        # all-NaN pixels give NaN (and a warning, silenced)
    return np.nan_to_num(mean, nan=0).round().astype(np.uint16)


def capture_averaged(gateway, n=3):
    """RGB of the first frame and the depth of n different frames averaged.
    Returns (rgb, averaged depth, list of the single depth frames); fewer frames if the
    camera stops delivering new ones."""
    rgb, depth, seq = _pair(gateway)
    depths = [depth]
    while len(depths) < n:
        deadline = time.monotonic() + NEW_FRAME_WAIT
        while True:                             # wait for the next camera frame
            _, depth, new_seq = _pair(gateway)
            if new_seq != seq or time.monotonic() > deadline:
                break
            time.sleep(0.05)
        if new_seq == seq:
            break                               # no new frame: use what we have
        depths.append(depth)
        seq = new_seq
    return rgb, (depths[0] if len(depths) == 1 else average_depth(depths)), depths


def mask_depth(depth, mask, core_fraction=DEPTH_CORE_FRACTION):
    """Median valid depth in the central fraction of the mask's bounding box.

    At 0.5, remove 25% from each side: a 100x80 mask uses its central 50x40
    pixels, intersected with the original mask. Round up to retain tiny masks.
    If the core has no masked/valid pixels, return None; never reuse the edges.
    """
    if not np.isfinite(core_fraction) or not 0 < core_fraction <= 1:
        raise ValueError("Depth core fraction must be greater than 0 and at most 1")
    mask = np.asarray(mask, dtype=bool)
    ys, xs = np.nonzero(mask)
    if not xs.size:
        return None
    height, width = int(ys.max() - ys.min() + 1), int(xs.max() - xs.min() + 1)
    core_height = max(1, int(np.ceil(height * core_fraction)))
    core_width = max(1, int(np.ceil(width * core_fraction)))
    top = int(ys.min()) + (height - core_height) // 2
    left = int(xs.min()) + (width - core_width) // 2
    region = np.s_[top:top + core_height, left:left + core_width]
    vals = depth[region][mask[region]]
    vals = vals[np.isfinite(vals) & (vals > 0)]  # 0 = no depth there
    return float(np.median(vals)) if vals.size else None
