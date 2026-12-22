"""
core/evidence_image.py
=======================
Pictures for the query page: the full frame of one exhibit (one timestamp of
an answer) with the 3x3 position grid drawn on it.

The app stores positions as words ("middle-left"). The grid shows the same
thing on the picture, so the user can check it by eye. Only a copy in memory
is drawn on; the saved evidence frame on disk is never changed.
"""

from __future__ import annotations

import cv2
import numpy as np

from core.ingestion.attributes import GRID_COLS, GRID_ROWS

YELLOW = (48, 196, 244)  # BGR, same yellow as the app theme
WHITE = (255, 255, 255)


def exhibit_frame(image_path: str, bbox: tuple[int, int, int, int],
                  cell: str | None, show_grid: bool = True) -> np.ndarray | None:
    """The saved frame as an RGB image with this exhibit's box in yellow and,
    if show_grid, the 3x3 grid with the exhibit's cell tinted.
    None if the file is missing."""
    frame = cv2.imread(image_path)
    if frame is None:
        return None
    h, w = frame.shape[:2]

    if show_grid:
        if cell:
            row_name, col_name = cell.split("-")
            row, col = GRID_ROWS.index(row_name), GRID_COLS.index(col_name)
            part = frame[row * h // 3:(row + 1) * h // 3, col * w // 3:(col + 1) * w // 3]
            part[:] = (0.75 * part + 0.25 * np.array(YELLOW)).astype(np.uint8)
        for i in (1, 2):
            cv2.line(frame, (i * w // 3, 0), (i * w // 3, h), WHITE, 1)
            cv2.line(frame, (0, i * h // 3), (w, i * h // 3), WHITE, 1)

    x, y, box_w, box_h = bbox
    cv2.rectangle(frame, (x, y), (x + box_w, y + box_h), YELLOW, max(2, w // 320))
    return cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
