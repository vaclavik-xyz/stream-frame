"""What each layout shows, how large it is sent and which part of the picture that takes.

The compositor presents two fisheye eyes side by side, each covering 180 degrees. Coordinates here are
fractions of that whole upright picture. Asking the layer for no more than this is what makes a sharp
stream cheaper than a blurred one: the flat view needs a quarter of one eye.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

H_FOV, V_FOV = 110.0, 75.0           # the window the flat view looks through; native/sfenc.c has the same
HEIGHTS = (720, 1080)
MARGIN = 0.002


@dataclass(frozen=True)
class View:
    width: int                       # size of the encoded picture
    height: int
    region: tuple[float, float, float, float]      # u0, v0, u1, v1
    capture_width: int               # pixels worth having across the region


def view(layout: str, height: int) -> View:
    if height not in HEIGHTS:
        raise ValueError(f"height has to be one of {', '.join(map(str, HEIGHTS))}")
    eye = 0.5 if layout == "mono-flat-right" else 0.0
    if layout.startswith("mono-flat"):
        width = height * 16 // 9
        hu, hv = H_FOV / 360 + MARGIN, V_FOV / 360 + MARGIN       # half the region, as a share of one eye
        per_radian = width / 2 / math.tan(math.radians(H_FOV / 2))
        # a little more than the sharpest spot of the output; the layer never enlarges
        across = math.ceil(1.15 * per_radian * 2 * hu * math.pi)
        return View(width, height, (eye + (0.5 - hu) / 2, 0.5 - hv, eye + (0.5 + hu) / 2, 0.5 + hv), across)
    if layout == "mono-round":
        side = 960 if height == 720 else 1440
        return View(side, side, (0.0, 0.0, 0.5, 1.0), side)
    width = 1920 if height == 720 else 2880
    return View(width, width // 2, (0.0, 0.0, 1.0, 1.0), width)
