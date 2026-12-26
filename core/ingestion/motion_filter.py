"""
core/ingestion/motion_filter.py
=================================
OpenCVMotionFilter — SDS §3.1 Module 4 (Data Ingestion & Filtration) /
§4.1 Class Diagram.

"Validate local MP4/AVI files and parse video streams. Calculates exact
millisecond timestamps. Applies structural pixel-differencing to
aggressively discard temporally redundant static frames (targeting a
>=60% reduction) before they reach the AI pipeline."

Two public methods, matching the Class Diagram exactly:
    extract_frames(video_path: str) -> List[Frame]
    compute_timestamps(video_path: str) -> List[str]

Design note on the two-pass split: extract_frames() does the expensive
full decode + resize + pixel-diff pass (this is where the >=60%
keyframe-reduction target is enforced). compute_timestamps() is
deliberately a *cheap, metadata-only* second pass — it reads only
CAP_PROP_FPS / CAP_PROP_FRAME_COUNT (no frame decoding) so calling it
separately, as the Sequence Diagram (§4.2.1, steps 7 & 9) shows, never
means paying for two full video decodes.

Execution Environment: CPU-Pinned (SDS §3.1 Module 4) — this class
never touches CUDA. It is pure OpenCV + NumPy.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable, Iterator

import cv2
import numpy as np

import config
from dto.entities import Frame

logger = logging.getLogger("querycam.ingestion.motion_filter")

# Only the two formats the SRS/SDS promise (US-03).
_SUPPORTED_EXTENSIONS = {".mp4", ".avi"}

# Maximum keyframes held in RAM (at most 960x544x3 = ~1.5 MB each -> ~1.1 GB max).
# Long-format videos with more keyframes transparently spill excess frames to
# disk so the 16GB system RAM ceiling (SDS §1.1) is never threatened.
_MAX_RAM_KEYFRAMES = 700


class VideoValidationError(ValueError):
    """Raised when an uploaded file fails the US-03/US-04 validity check."""


class OpenCVMotionFilter:
    """fps_target: int, pixel_diff_threshold: int, motion_area_ratio: float
    — SDS Class Diagram attributes (motion sensitivity tunables)."""

    def __init__(
        self,
        fps_target: int = config.PIPELINE.target_fps,
        pixel_diff_threshold: int = config.PIPELINE.motion_pixel_diff_threshold,
        motion_area_ratio: float = config.PIPELINE.motion_area_ratio,
        frame_size: tuple[int, int] = config.PIPELINE.frame_size,
        min_keyframe_gap_sec: float = config.PIPELINE.min_keyframe_gap_sec,
        use_mog2: bool = config.PIPELINE.motion_use_mog2,
        mog2_history: int = config.PIPELINE.mog2_history,
        mog2_var_threshold: float = config.PIPELINE.mog2_var_threshold,
        min_blob_ratio: float = config.PIPELINE.motion_min_blob_ratio,
        warmup_sec: float = config.PIPELINE.motion_warmup_sec,
    ) -> None:
        self.fps_target = fps_target
        self.pixel_diff_threshold = pixel_diff_threshold
        self.motion_area_ratio = motion_area_ratio
        self.min_keyframe_gap_sec = min_keyframe_gap_sec
        self.frame_size = frame_size
        # MOG2 + blob settings (see config.py and _largest_blob_ratio()).
        self.use_mog2 = use_mog2
        self.mog2_history = mog2_history
        self.mog2_var_threshold = mog2_var_threshold
        self.min_blob_ratio = min_blob_ratio
        self.warmup_sec = warmup_sec
        # frame_id -> resized BGR ndarray, populated only for detected
        # keyframes so the AI pipeline (YOLO/BLIP loop) never re-decodes
        # the video — this is the "Batch Ingestion" optimization mandate.
        self._keyframe_cache: dict[str, np.ndarray] = {}
        # Overflow disk cache for long-format videos (> _MAX_RAM_KEYFRAMES)
        self._spilled_keyframes: dict[str, Path] = {}

    # ------------------------------------------------------------------ #
    # Validation (US-03: "ingests local MP4/AVI files ... without any
    # external network calls")
    # ------------------------------------------------------------------ #

    @staticmethod
    def validate_video(video_path: str) -> None:
        path = Path(video_path)
        if not path.exists():
            raise VideoValidationError(f"File not found: {video_path}")
        if path.suffix.lower() not in _SUPPORTED_EXTENSIONS:
            raise VideoValidationError(
                f"Unsupported format '{path.suffix}'. Only MP4/AVI formats accepted."
            )
        cap = cv2.VideoCapture(str(path))
        if not cap.isOpened():
            cap.release()
            raise VideoValidationError(f"OpenCV could not open/decode: {video_path}")
        cap.release()

    # ------------------------------------------------------------------ #
    # extract_frames() -> List[Frame] — SDS Class Diagram
    # ------------------------------------------------------------------ #

    def extract_frames(self, video_path: str, session_id: str,
                       on_progress: Callable[[int], None] | None = None) -> list[Frame]:
        """
        Single decode pass:
          1. Downsample native FPS -> self.fps_target (temporal downsampling),
             using cap.grab() on non-sampled frames to avoid useless CPU decode.
          2. Shrink every sampled frame to fit self.frame_size (960x544), keeping its aspect ratio.
          3. Structural pixel-differencing against the previous *sampled*
             frame; frames whose changed-pixel area ratio exceeds
             motion_area_ratio are flagged is_keyframe=True (see
             _is_motion_detected()'s docstring for why this replaced a
             single global-mean threshold), AND at least
             min_keyframe_gap_sec has passed since the last keyframe
             (caps a busy scene at 1 keyframe per second).
          4. Only keyframe pixel data is cached in memory (self._keyframe_cache)
             up to _MAX_RAM_KEYFRAMES (spilling excess to disk on long videos)
             for the downstream YOLO pass — static frames are discarded
             immediately to respect the 16GB RAM ceiling.

        Returns metadata-only Frame DTOs; SQLiteMetadataStore.save_frame_metadata()
        persists each one (see QueryCamController.process_video_ingestion()).
        """
        self.validate_video(video_path)
        self.clear_cache()

        cap = cv2.VideoCapture(video_path)
        native_fps = cap.get(cv2.CAP_PROP_FPS) or self.fps_target
        sample_stride = max(1, round(native_fps / self.fps_target))

        spill_dir = config.CROP_DIR / session_id / "_kf_spill"

        frames: list[Frame] = []
        prev_gray: np.ndarray | None = None
        native_index = 0
        sampled_index = 0
        keyframe_count = 0
        motion_count = 0                         # frames with motion (rule 1)
        last_keyframe_sec: float | None = None   # time of the last keyframe (rule 2)
        # Diagnostics only (logged at the end, used to tune the thresholds):
        motion_scores: list[float] = []          # motion score (0..1 of frame) of each checked sample
        brightness_sum = 0.0                     # to report the video's mean brightness
        # A new background model for every video (MOG2 learns this camera's
        # normal look, pixel by pixel, while the video is read).
        subtractor = (cv2.createBackgroundSubtractorMOG2(
            history=self.mog2_history, varThreshold=self.mog2_var_threshold, detectShadows=True)
            if self.use_mog2 else None)
        warmup_samples = int(round(self.warmup_sec * self.fps_target))

        total_native = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        next_report_pct = 5

        while True:
            # Every 5%: tell the page how far we are. This is also the moment
            # when a click on Stop takes effect.
            if on_progress is not None and total_native > 0 and native_index * 100 >= next_report_pct * total_native:
                on_progress(next_report_pct)
                next_report_pct += 5

            if native_index % sample_stride != 0:
                # Fast-forward non-sampled frames without decoding pixel data
                if not cap.grab():
                    break
                native_index += 1
                continue

            ok, raw_frame = cap.read()
            if not ok:
                break

            resized = self._resize_keep_aspect(raw_frame)
            gray = cv2.cvtColor(resized, cv2.COLOR_BGR2GRAY)
            gray = cv2.GaussianBlur(gray, (5, 5), 0)

            timestamp_sec = native_index / native_fps

            # Rule 1 (motion). The first sampled frame is never a keyframe by
            # itself, so a video with no motion at all keeps zero frames (TC-18).
            has_motion = False
            if subtractor is not None:
                # MOG2: compare this frame with the learned background and
                # take the size of the largest moving region (blob).
                foreground = subtractor.apply(gray)
                if sampled_index >= max(1, warmup_samples):  # still learning before this
                    score = self._largest_blob_ratio(foreground)
                    motion_scores.append(score)
                    has_motion = score >= self.min_blob_ratio
            elif prev_gray is not None:
                # Old method: changed area between this and the previous sample.
                score = self._changed_ratio(prev_gray, gray)
                motion_scores.append(score)
                has_motion = score > self.motion_area_ratio
            prev_gray = gray  # always updated, so motion is still checked every 0.2s
            brightness_sum += float(gray.mean())

            # Rule 2 (time gap): at most one keyframe per min_keyframe_gap_sec.
            # The tiny 1e-6 absorbs float rounding (5 x 0.2s = 0.9999999...).
            gap_ok = (last_keyframe_sec is None
                      or timestamp_sec - last_keyframe_sec >= self.min_keyframe_gap_sec - 1e-6)

            is_keyframe = has_motion and gap_ok
            if has_motion:
                motion_count += 1
            if is_keyframe:
                last_keyframe_sec = timestamp_sec
            frame = Frame(
                session_id=session_id,
                frame_index=sampled_index,
                timestamp_sec=round(timestamp_sec, 3),
                is_keyframe=is_keyframe,
            )

            if is_keyframe:
                if len(self._keyframe_cache) < _MAX_RAM_KEYFRAMES:
                    self._keyframe_cache[frame.frame_id] = resized
                else:
                    spill_dir.mkdir(parents=True, exist_ok=True)
                    spill_path = spill_dir / f"{frame.frame_id}.jpg"
                    cv2.imwrite(str(spill_path), resized)
                    self._spilled_keyframes[frame.frame_id] = spill_path
                keyframe_count += 1

            frames.append(frame)
            sampled_index += 1
            native_index += 1

        cap.release()

        reduction_pct = 1.0 - (keyframe_count / max(sampled_index, 1))
        logger.info(
            "extract_frames(%s): %d sampled @ %dFPS -> %d with motion -> %d keyframes "
            "after %.1fs gap (%.1f%% discarded, target >=%.0f%%)",
            Path(video_path).name,
            sampled_index,
            self.fps_target,
            motion_count,
            keyframe_count,
            self.min_keyframe_gap_sec,
            reduction_pct * 100,
            config.PIPELINE.min_keyframe_reduction_pct * 100,
        )
        self._log_motion_diagnostics(Path(video_path).name, motion_scores,
                                     brightness_sum / max(sampled_index, 1))
        if sampled_index > 0 and reduction_pct < config.PIPELINE.min_keyframe_reduction_pct:
            logger.warning(
                "Motion filter reduction (%.1f%%) fell short of the SDS >=60%% target "
                "— consider raising motion_area_ratio for this footage.",
                reduction_pct * 100,
            )
        return frames

    def _resize_keep_aspect(self, frame: np.ndarray) -> np.ndarray:
        """Shrinks the frame so it fits inside frame_size (960x544) without
        changing its shape: a 1280x720 frame becomes 960x540, never a
        squashed one. YOLO then letterboxes it (see YOLOv11Detector._preprocess)."""
        max_w, max_h = self.frame_size
        h, w = frame.shape[:2]
        scale = min(max_w / w, max_h / h, 1.0)  # never enlarge small videos
        if scale == 1.0:
            return frame
        return cv2.resize(frame, (int(round(w * scale)), int(round(h * scale))),
                          interpolation=cv2.INTER_AREA)

    def get_keyframe_array(self, frame_id: str) -> np.ndarray | None:
        """Retrieves the cached pixel array for a keyframe produced by the
        most recent extract_frames() call — used by YOLOv11Detector.detect()
        in the ingestion loop so the video is never re-opened."""
        arr = self._keyframe_cache.get(frame_id)
        if arr is not None:
            return arr
        spill_path = self._spilled_keyframes.get(frame_id)
        if spill_path is not None and spill_path.exists():
            return cv2.imread(str(spill_path))
        return None

    def iter_keyframes(self, frames: list[Frame]) -> Iterator[tuple[Frame, np.ndarray]]:
        """Convenience generator over only the flagged keyframes, in order —
        exactly the population the SDS Sequence Diagram's 'loop / AI Pipeline
        on Keyframes' block iterates over.

        Progressively releases each keyframe from RAM/disk cache once yielded
        so long-format video ingestion never accumulates stale arrays.
        """
        try:
            for f in frames:
                if f.is_keyframe:
                    arr = self._keyframe_cache.pop(f.frame_id, None)
                    if arr is None:
                        spill_path = self._spilled_keyframes.pop(f.frame_id, None)
                        if spill_path is not None and spill_path.exists():
                            arr = cv2.imread(str(spill_path))
                            spill_path.unlink(missing_ok=True)
                    if arr is not None:
                        yield f, arr
        finally:
            self.clear_cache()

    def clear_cache(self) -> None:
        """Frees all in-memory and disk-spilled keyframe arrays."""
        self._keyframe_cache.clear()
        for spill_path in self._spilled_keyframes.values():
            try:
                spill_path.unlink(missing_ok=True)
            except OSError:
                pass
        self._spilled_keyframes.clear()

    # ------------------------------------------------------------------ #
    # compute_timestamps() -> List[str] — SDS Class Diagram
    # ------------------------------------------------------------------ #

    def compute_timestamps(self, video_path: str) -> list[str]:
        """
        Cheap metadata-only pass: derives one HH:MM:SS.mmm string per
        sampled frame index directly from native FPS / frame count,
        without decoding a single frame. This is the millisecond-precision
        timestamp source referenced in US-04 and persisted to SQLite's
        FRAME.timestamp_sec (this method's formatted-string output is what
        the Streamlit UI displays; the raw float is what extract_frames()
        already wrote per-frame).
        """
        cap = cv2.VideoCapture(video_path)
        native_fps = cap.get(cv2.CAP_PROP_FPS) or self.fps_target
        total_native_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        cap.release()

        sample_stride = max(1, round(native_fps / self.fps_target))
        timestamps: list[str] = []
        for native_index in range(0, total_native_frames, sample_stride):
            timestamps.append(self._format_timestamp(native_index / native_fps))
        return timestamps

    @staticmethod
    def _format_timestamp(seconds: float) -> str:
        total_ms = int(round(seconds * 1000))
        total_sec, millis = divmod(total_ms, 1000)
        h, rem = divmod(total_sec, 3600)
        m, s = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{s:02d}.{millis:03d}"

    def _is_motion_detected(self, prev_gray: np.ndarray, curr_gray: np.ndarray) -> bool:
        """
        Two-threshold check instead of a single global mean, because a
        global mean cannot distinguish "a small person moving against a
        large static background" (mean stays low/diluted even though real
        motion is happening) from "uniform lighting flicker across the
        whole frame" (mean rises even though no object actually moved).

        pixel_diff_threshold: how different one pixel must be to count as
        "changed" at all (filters out flicker/noise, which nudges every
        pixel only slightly rather than changing a few pixels a lot).
        motion_area_ratio: what fraction of the frame's pixels must cross
        that threshold for the frame to count as real motion (lets a
        small moving region register even though it's a tiny percentage
        of a large, otherwise-static CCTV frame).
        """
        return self._changed_ratio(prev_gray, curr_gray) > self.motion_area_ratio

    def _changed_ratio(self, prev_gray: np.ndarray, curr_gray: np.ndarray) -> float:
        """Fraction of pixels (0..1) whose brightness changed by more than
        pixel_diff_threshold between two sampled frames."""
        diff = cv2.absdiff(prev_gray, curr_gray)
        return float(np.mean(diff > self.pixel_diff_threshold))

    @staticmethod
    def _largest_blob_ratio(foreground: np.ndarray) -> float:
        """Size (0..1 of the frame) of the largest connected moving region in
        a MOG2 foreground mask.

        MOG2 marks foreground as 255 and shadows as 127; shadows are ignored.
        A small 3x3 opening removes scattered noise pixels, then the pixels
        that touch each other are joined into blobs. A person is one large
        blob; camera noise is many tiny ones, so only the largest blob counts.
        """
        mask = (foreground == 255).astype(np.uint8)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        count, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        if count <= 1:  # label 0 is the background
            return 0.0
        return float(stats[1:, cv2.CC_STAT_AREA].max()) / mask.size

    def _log_motion_diagnostics(self, video_name: str, motion_scores: list[float],
                                mean_brightness: float) -> None:
        """Logs the motion score across the video and how many samples WOULD
        count as motion at other thresholds. Logging only: it changes nothing,
        it shows which threshold fits the footage."""
        if not motion_scores:
            return
        scores = np.array(motion_scores) * 100  # as percent of the frame
        p50, p90, p99 = np.percentile(scores, [50, 90, 99])
        if self.use_mog2:
            method = "MOG2 largest moving blob"
            threshold_pct = self.min_blob_ratio * 100
            what_if_pcts = (0.05, 0.1, 0.2, 0.5, 1, 2)
        else:
            method = f"changed area, pixel diff > {self.pixel_diff_threshold}"
            threshold_pct = self.motion_area_ratio * 100
            what_if_pcts = (0.25, 0.5, 1, 2, 3, 4)
        what_if = ", ".join(f"{pct:g}%: {int(np.sum(scores > pct))}" for pct in what_if_pcts)
        logger.info(
            "Motion diagnostics(%s): %s (%% of frame): median %.2f, p90 %.2f, p99 %.2f, max %.2f "
            "| samples with motion if threshold were [%s] (current %.2f%%) | mean brightness %.0f/255",
            video_name, method, p50, p90, p99, float(scores.max()),
            what_if, threshold_pct, mean_brightness,
        )