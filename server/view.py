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


FOVS = (60, 70, 80)                  # degrees; the lens has no more to give
# How calm: the pace in Hz at which the picture follows the head. 0 = it is the head.
STEADY = {"off": 0.0, "soft": 0.7, "strong": 0.35}
PANEL_PER_RADIAN = 1346 / 2160       # pixels per radian straight ahead, for each pixel of an eye's width


def lens_view(layout: str, height: int, fov: float) -> View:
    """The flat view through the real lens. It moves inside the eye's picture, so it needs all of it."""
    width = height * 16 // 9
    eye = 0.5 if layout == "mono-flat-right" else 0.0
    per_radian = width / 2 / math.tan(math.radians(fov / 2))
    return View(width, height, (eye, 0.0, eye + 0.5, 1.0), math.ceil(1.1 * per_radian / PANEL_PER_RADIAN))



def on_picture(yaw: float, pitch: float, fov: float, turn: tuple | None = None) -> tuple[float, float]:
    """Where a direction (degrees to the right and up) is on the flat picture: -1..1 each way.

    `turn` is the picture's rotation against the head, as sfenc tells it for every frame.
    """
    # both angles are measured from straight ahead (server/gaze.py), so their tangents are the direction
    x, y, z = (*(math.tan(math.radians(max(-80.0, min(80.0, a)))) for a in (yaw, pitch)), -1.0)
    if turn:
        x, y, z = (turn[i] * x + turn[i + 3] * y + turn[i + 6] * z for i in range(3))
    if z > -0.05:                    # behind the picture
        z = -0.05
    half = math.tan(math.radians(fov / 2))
    return max(-1.0, min(1.0, x / -z / half)), max(-1.0, min(1.0, y / -z / (half * 9 / 16)))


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
