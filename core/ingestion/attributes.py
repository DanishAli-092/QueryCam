"""
core/ingestion/attributes.py
==============================
PB-17 / US-13: colour and screen position of each detected object.

Small, pure OpenCV/NumPy functions (CPU only, no model):

    dominant_colour(crop, label)   -> "red", "blue", "black", ...
    grid_cell(box, frame_w, frame_h) -> ("top", "left")  (3x3 grid)

They are stored as metadata next to the BLIP caption, so a query such as
"person in red on the left" can be filtered by colour and grid position.
"""

from __future__ import annotations

import re

import cv2
import numpy as np

from dto.entities import BoundingBox

COLOUR_NAMES = ("red", "orange", "yellow", "green", "blue", "purple",
                "white", "gray", "black")
GRID_ROWS = ("top", "middle", "bottom")
GRID_COLS = ("left", "center", "right")


# Colour limits, chosen on 64 hand-labelled crops from 24 different videos.
MIN_CHROMA = 40           # below this a pixel only has a faint tint, not a real colour
MIN_COLOUR_SHARE = 0.40   # this share of real-colour pixels makes the object coloured
BLACK_BELOW = 90          # median brightness (0-255) of an object without colour
WHITE_FROM = 160
BW_FRAME_CHROMA = 12      # a frame with less colour than this is black & white (IR/night)

# OpenCV hue runs 0-179. Red is at both ends.
_HUE_RANGES = [("red", 0, 8), ("orange", 8, 20), ("yellow", 20, 33),
               ("green", 33, 85), ("blue", 85, 130), ("purple", 130, 165),
               ("red", 165, 180)]


def _chroma(hsv: np.ndarray) -> np.ndarray:
    """How strong the colour of each pixel is (0-255). Saturation alone is
    misleading: a nearly black pixel can have a high saturation."""
    return hsv[..., 1].astype(float) * hsv[..., 2] / 255


def is_black_and_white(frame_bgr: np.ndarray) -> bool:
    """True for a frame without colour (IR / night camera)."""
    small = cv2.resize(frame_bgr, (160, 90), interpolation=cv2.INTER_AREA)
    chroma = _chroma(cv2.cvtColor(small, cv2.COLOR_BGR2HSV))
    return bool(np.percentile(chroma, 90) < BW_FRAME_CHROMA)


def _colour_region(crop: np.ndarray, label: str) -> np.ndarray:
    """The part of the crop that shows the object's own colour.

    Standing person: only the shirt (18-48% of the height), without head,
    trousers and background. Anything else, also a person who is lying or
    bending: the centre, because box edges are mostly background.
    """
    h, w = crop.shape[:2]
    if label == "person" and h > 1.2 * w:
        top, bottom = int(0.18 * h), int(0.48 * h)
    else:
        top, bottom = h // 4, h - h // 4
    return crop[top:max(top + 1, bottom), w // 4: w - w // 4]


def dominant_colour(crop_bgr: np.ndarray, label: str = "") -> str:
    """Colour name of one detected object, or "unknown" for a tiny crop.

    1. Enough pixels with a real colour -> the most common hue name.
    2. Otherwise the object is black, gray or white, by median brightness.
    """
    h, w = crop_bgr.shape[:2]
    if h < 4 or w < 4:
        return "unknown"
    hsv = cv2.cvtColor(_colour_region(crop_bgr, label), cv2.COLOR_BGR2HSV)
    hue, val = hsv[..., 0], hsv[..., 2]
    colourful = _chroma(hsv) >= MIN_CHROMA

    if colourful.mean() >= MIN_COLOUR_SHARE:
        counts: dict[str, int] = {}
        for name, low, high in _HUE_RANGES:
            in_range = colourful & (hue >= low) & (hue < high)
            counts[name] = counts.get(name, 0) + int(in_range.sum())
        return max(counts, key=counts.get)

    brightness = np.median(val[~colourful])
    if brightness < BLACK_BELOW:
        return "black"
    return "white" if brightness >= WHITE_FROM else "gray"


def colour_text(colour: str) -> str:
    """Colour as shown to the user: "red", or "colour unknown"."""
    return "colour unknown" if colour == "unknown" else colour


def grid_cell(box: BoundingBox, frame_w: int, frame_h: int) -> tuple[str, str]:
    """(row, col) of the box centre in a 3x3 grid, e.g. ("top", "left")."""
    cx = box.x + box.w / 2
    cy = box.y + box.h / 2
    col = min(2, max(0, int(cx / (frame_w / 3))))
    row = min(2, max(0, int(cy / (frame_h / 3))))
    return GRID_ROWS[row], GRID_COLS[col]


# Query words -> metadata filter. "middle" is left out on purpose: it could
# mean the middle row or the centre column.
_QUERY_COLOURS = {c: c for c in COLOUR_NAMES} | {"grey": "gray"}
_QUERY_ROWS = {"top": "top", "upper": "top", "bottom": "bottom", "lower": "bottom"}
_QUERY_COLS = {"left": "left", "right": "right", "center": "center", "centre": "center"}


# Colour words that people use but that are not stored as a colour name.
_OTHER_COLOUR_WORDS = {"grey", "pink", "brown", "maroon", "navy", "silver", "violet",
                       "golden", "beige", "cream"}


def mentions_colour(query_text: str) -> bool:
    """True when the question contains any colour word."""
    words = set(re.findall(r"[a-z]+", query_text.lower()))
    return bool(words & (set(COLOUR_NAMES) | _OTHER_COLOUR_WORDS))


def unconfirmed_colour(query_text: str, captions: list[str]) -> str | None:
    """A colour word in the question that is not a stored colour (e.g. "brown")
    and that no caption of the results mentions, or None. Such a colour can
    only be confirmed by a caption, because it is not saved with the object."""
    caption_words = set(re.findall(r"[a-z]+", " ".join(captions).lower()))
    for word in re.findall(r"[a-z]+", query_text.lower()):
        if (word in _OTHER_COLOUR_WORDS and word not in _QUERY_COLOURS
                and word not in caption_words):
            return word
    return None


def parse_query_attributes(query_text: str) -> dict:
    """Finds colour / position words in a question.

    "person in red on the left" -> {"colour": "red", "grid_col": "left"}
    """
    found: dict = {}
    for word in query_text.lower().replace(",", " ").replace("?", " ").split():
        if word in _QUERY_COLOURS and "colour" not in found:
            found["colour"] = _QUERY_COLOURS[word]
        elif word in _QUERY_ROWS and "grid_row" not in found:
            found["grid_row"] = _QUERY_ROWS[word]
        elif word in _QUERY_COLS and "grid_col" not in found:
            found["grid_col"] = _QUERY_COLS[word]
    return found
