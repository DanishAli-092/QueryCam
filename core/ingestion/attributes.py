"""
core/ingestion/attributes.py
==============================
PB-17 / US-13: colour and screen position of each detected object.

Two small, pure OpenCV/NumPy functions (CPU only, no model):

    dominant_colour(crop)          -> "red", "blue", "black", ...
    grid_cell(box, frame_w, frame_h) -> ("top", "left")  (3x3 grid)

They are stored as metadata next to the BLIP caption, so a query such as
"person in red on the left" can be filtered by colour and grid position.
"""

from __future__ import annotations

import cv2
import numpy as np

from dto.entities import BoundingBox

COLOUR_NAMES = ("red", "orange", "yellow", "green", "blue", "purple",
                "white", "gray", "black")
GRID_ROWS = ("top", "middle", "bottom")
GRID_COLS = ("left", "center", "right")


def dominant_colour(crop_bgr: np.ndarray) -> str:
    """Most common colour name in the centre of the object crop.

    Only the central part of the crop is used, because the edges of a
    bounding box are mostly background (road, wall, floor).
    """
    h, w = crop_bgr.shape[:2]
    if h < 4 or w < 4:
        return "unknown"
    centre = crop_bgr[h // 4: h - h // 4, w // 4: w - w // 4]
    hsv = cv2.cvtColor(centre, cv2.COLOR_BGR2HSV)
    hue, sat, val = hsv[..., 0], hsv[..., 1], hsv[..., 2]   # OpenCV: H 0-179, S/V 0-255

    # One label per pixel. Dark pixels are black, pale ones white/gray,
    # everything else is named by its hue.
    labels = np.full(hue.shape, "", dtype=object)
    dark = val < 50
    pale = (sat < 40) & ~dark
    colourful = ~dark & ~pale

    labels[dark] = "black"
    labels[pale & (val >= 190)] = "white"
    labels[pale & (val < 190)] = "gray"

    hue_ranges = [("red", 0, 8), ("orange", 8, 20), ("yellow", 20, 33),
                  ("green", 33, 85), ("blue", 85, 130), ("purple", 130, 165),
                  ("red", 165, 180)]
    for name, low, high in hue_ranges:
        labels[colourful & (hue >= low) & (hue < high)] = name

    names, counts = np.unique(labels, return_counts=True)
    return str(names[np.argmax(counts)])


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
