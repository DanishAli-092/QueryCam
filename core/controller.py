# """
# core/controller.py
# ====================
# QueryCamController — SDS §4.1 Class Diagram (<<Controller>>).

#     +process_video_ingestion(path: str): bool
#     +handle_forensic_query(query_text: str): str
#     +update_ui_display(result: str): void

# This is the ONLY class that talks to every other module. Streamlit's
# app.py should never import OpenCVMotionFilter, YOLOv11Detector,
# BLIPCaptioner, etc. directly — it calls this Controller and nothing
# else, which is the Layered Architecture (SDS §1.1) justification
# actually enforced in code.
# """

from __future__ import annotations

import logging
import time
import uuid
from pathlib import Path
from typing import Callable

import cv2
import numpy as np

import config
from core.export.pdf_exporter import PDFExporter
from core.ingestion.attributes import (BLIP_COLOURS, colour_text, combine_colours,
                                       dominant_colour, grid_cell,
                                       is_black_and_white, mentions_colour)
from core.ingestion.motion_filter import OpenCVMotionFilter, VideoValidationError
from core.models.blip_captioner import BLIPCaptioner
from core.models.qwen_llm import QwenLLMEngine
from core.models.sentence_encoder import SentenceTransformerEncoder
from core.models.yolo_detector import YOLOv11Detector
from core.orchestration.gpu_mutex import GPUMutexOrchestrator, Phase, gpu_locked
from core.rag.rag_engine import RAGEngine
from core.rag.vector_store import ChromaDBVectorStore
from core.security.auth import AuthService
from core.storage.sqlite_store import SQLiteMetadataStore
from core.video_utils import ensure_browser_playable
from dto.entities import ChatRecord, DetectedObject, VideoSession

logger = logging.getLogger("querycam.controller")

BLACK_AND_WHITE_NOTE = "This video is black and white, so colours cannot be confirmed."
COLOUR_NOT_FOUND_NOTE = ("No {colour} object matching this question was found. "
                         "These are the closest matches, so check the pictures.")
COLOUR_NOT_CONFIRMED_NOTE = "The colour {colour} could not be confirmed. Check the pictures."


class IngestionResult:
    def __init__(self, success: bool, message: str, session_id: str | None = None,
                 total_frames: int = 0, keyframe_count: int = 0) -> None:
        self.success = success
        self.message = message
        self.session_id = session_id
        self.total_frames = total_frames
        self.keyframe_count = keyframe_count


class QueryResult:
    def __init__(self, success: bool, message: str, answer: str = "",
                 evidence: list[dict] | None = None) -> None:
        self.success = success
        self.message = message
        self.answer = answer
        self.evidence = evidence or []  # exhibits, see get_evidence()


def _time_left_text(seconds: float) -> str:
    """9000 -> "about 2 h 30 min left"."""
    minutes = round(seconds / 60)
    if minutes < 1:
        return "less than 1 min left"
    if minutes < 60:
        return f"about {minutes} min left"
    return f"about {minutes // 60} h {minutes % 60} min left"


class QueryCamController:
    def __init__(self) -> None:
        self.store = SQLiteMetadataStore(str(config.SQLITE_DB_PATH))
        self.vector_store = ChromaDBVectorStore(index_path=config.CHROMA_PERSIST_PATH)
        self.auth = AuthService(self.store)

        self.orchestrator = GPUMutexOrchestrator.instance()
        self.orchestrator.vram_sentinel.start()

        self.motion_filter = OpenCVMotionFilter()
        # The two detectors the user can choose from when uploading a video.
        self.detectors = {"Fast": config.MODELS.yolo_onnx, "Detailed": config.MODELS.yolo_onnx_detailed}
        self.detector_name = "Fast"
        self.yolo = YOLOv11Detector()
        self.encoder = SentenceTransformerEncoder()

        self.blip = BLIPCaptioner()
        self.qwen = QwenLLMEngine()

        self.rag_engine = RAGEngine(encoder=self.encoder, vector_store=self.vector_store,
                                    metadata_store=self.store, llm=self.qwen, orchestrator=self.orchestrator)
        self.pdf_exporter = PDFExporter()

        # Per-session proof-of-constraint data (SDS §3.2 visibility) — kept
        # in-memory on the controller instance (which itself lives in
        # st.session_state), same pattern as get_processed_video_path's
        # disk-cache lookup: survives Streamlit tab-switch reruns without
        # needing a new SQLite table for throwaway diagnostic data.
        self._session_vram_history: dict[str, list[dict]] = {}
        self._session_frame_stats: dict[str, dict] = {}

    def _ensure_cpu_models_loaded(self) -> None:
        if not self.yolo.is_loaded:
            self.yolo.load_model()
        if not self.encoder.is_loaded:
            self.encoder.load_model()

    def available_detectors(self) -> list[str]:
        """The detectors whose model file is on this computer."""
        return [name for name, path in self.detectors.items() if path.exists()] or ["Fast"]

    def _select_detector(self, name: str) -> None:
        """Switches between Fast and Detailed. The old model is unloaded first,
        so only one YOLO model is in RAM at a time."""
        if name != self.detector_name:
            self.yolo.unload_memory()
            self.yolo = YOLOv11Detector(model_path=str(self.detectors[name]))
            self.detector_name = name

    def process_video_ingestion(self, video_path: str, user_id: int,
                                progress_callback: Callable[[str], None] | None = None,
                                render_full_video: bool = True,
                                detector: str = "Fast") -> IngestionResult:
        def _report(stage: str) -> None:
            logger.info(stage)
            if progress_callback is not None:
                progress_callback(stage)

        _report("Validating video file...")
        try:
            OpenCVMotionFilter.validate_video(video_path)
        except VideoValidationError as e:
            self.store.log_system_event(user_id, "INGESTION_REJECTED", str(e))
            return IngestionResult(False, f"Video rejected: {e}")

        _report(f"Loading YOLOv11 {detector} + Sentence-Encoder (CPU)...")
        try:
            self._select_detector(detector)
            self._ensure_cpu_models_loaded()
        except Exception as e:
            # e.g. missing ONNX file or sentence-transformer not in the cache
            logger.exception("Could not load CPU models")
            self.store.log_system_event(user_id, "INGESTION_FAILED", f"model load: {e}")
            return IngestionResult(False, f"Could not load models: {type(e).__name__}: {e}")

        cap = cv2.VideoCapture(video_path)
        native_fps = cap.get(cv2.CAP_PROP_FPS) or config.PIPELINE.target_fps
        total_native_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        cap.release()

        session = VideoSession(user_id=user_id, video_path=video_path,
                               fps=int(native_fps), total_frames=total_native_frames,
                               detector=f"{detector} ({self.detectors[detector].stem})")
        self.store.save_video_session(session)
        self.store.update_session_status(session.session_id, "Processing")

        # Start the VRAM timeline capture for this ingestion run — covers
        # CPU-model loading too, not just the GPU-locked window, so the
        # chart shows the full "before BLIP / BLIP active / after BLIP"
        # story (SDS §3.2 proof-of-constraint).
        self.orchestrator.vram_sentinel.start_recording()

        # Set to True only when the session is marked Completed. If anything
        # stops the run early (an error, or Streamlit stopping the script
        # because the user clicked something), the finally block marks the
        # session Failed so it never stays stuck in 'Processing'.
        completed = False
        try:
            with gpu_locked(Phase.INGESTION, self.orchestrator):
                _report("Extracting frames (OpenCV motion filter, 5FPS, max 960px)...")
                frames = self.motion_filter.extract_frames(
                    video_path, session.session_id,
                    on_progress=lambda pct: _report(f"Extracting frames (motion filter): {pct}%..."))
                self.motion_filter.compute_timestamps(video_path)

                # All sampled frames in one transaction (one disk commit)
                # instead of one commit per frame.
                self.store.save_frames(frames)

                keyframe_count, object_count = 0, 0
                if any(f.is_keyframe for f in frames):
                    keyframe_count, object_count = self._ingest_keyframes(frames, session.session_id, _report)

            if object_count > 0 and render_full_video:
                _report("Rendering processed video (strided YOLO pass)...")
                try:
                    self.render_annotated_video(
                        video_path,
                        session.session_id,
                        progress_callback=_report,
                    )
                except Exception:
                    logger.exception("render_annotated_video failed for session=%s", session.session_id)
            elif object_count > 0 and not render_full_video:
                _report("Skipping full-video render (long-format fast mode enabled)...")

            _report("Finalizing index...")
            self.store.update_session_status(session.session_id, "Completed")
            completed = True

            # Frame-reduction proof (SDS target: min_keyframe_reduction_pct
            # >= 0.60) — native decoded frames -> 5FPS-sampled frames ->
            # motion-filtered keyframes.
            sampled_count = len(frames)
            reduction_pct = 1.0 - (keyframe_count / max(sampled_count, 1))
            self._session_frame_stats[session.session_id] = {
                "total_native_frames": total_native_frames,
                "sampled_frame_count": sampled_count,
                "keyframe_count": keyframe_count,
                "reduction_pct": reduction_pct,
            }

            if keyframe_count == 0:
                self.store.log_system_event(user_id, "INGESTION",
                                            f"session={session.session_id}: no motion-active frames detected")
                return IngestionResult(True, "No motion-active frames detected – nothing to index.",
                                       session_id=session.session_id, total_frames=len(frames), keyframe_count=0)

            if object_count == 0:
                self.store.log_system_event(user_id, "INGESTION",
                                            f"session={session.session_id}: motion found but no objects detected")
                return IngestionResult(True, "Motion found, but no objects were detected – nothing to index.",
                                       session_id=session.session_id, total_frames=len(frames),
                                       keyframe_count=keyframe_count)

            self.store.log_system_event(
                user_id, "INGESTION",
                f"session={session.session_id}: {len(frames)} frames, {keyframe_count} keyframes, "
                f"{object_count} objects indexed, detector {session.detector}")
            return IngestionResult(True, "Ingestion complete.", session_id=session.session_id,
                                   total_frames=len(frames), keyframe_count=keyframe_count)

        except Exception as e:
            # Show the real reason (GPU lock refused, model file missing, ...)
            # instead of one fixed message for every error.
            self.store.log_system_event(user_id, "INGESTION_FAILED", f"{type(e).__name__}: {e}")
            logger.exception("Ingestion failed for session=%s", session.session_id)
            return IngestionResult(False, f"Ingestion failed: {type(e).__name__}: {e}",
                                   session_id=session.session_id)

        except BaseException:
            # Not an error: the user pressed Stop (or changed something on the
            # page), and Streamlit ends the running script with its stop signal.
            if not completed:
                self.store.log_system_event(user_id, "INGESTION_STOPPED",
                                            f"session={session.session_id}: stopped before it was complete")
            raise

        finally:
            if not completed:
                self.store.update_session_status(session.session_id, "Failed")
                self.motion_filter.clear_cache()  # keyframes that were still waiting in RAM
            # Stop + snapshot the timeline regardless of success/failure,
            # so even a failed run leaves a VRAM history behind to debug.
            self.orchestrator.vram_sentinel.stop_recording()
            self._session_vram_history[session.session_id] = self.orchestrator.vram_sentinel.get_history()

    def _ingest_keyframes(self, frames: list, session_id: str,
                          report: Callable[[str], None] = lambda stage: None) -> tuple[int, int]:
        """Returns (keyframes processed, objects indexed in ChromaDB)."""
        crop_dir = config.CROP_DIR / session_id
        crop_dir.mkdir(parents=True, exist_ok=True)
        keyframe_count = 0
        object_count = 0
        new_captions = 0
        reused_captions = 0
        skipped_static = 0
        total_keyframes = sum(1 for f in frames if f.is_keyframe)
        # (box, caption, last_saved_sec, blip_colour, small_picture) of the previous
        # keyframe that had detections: used to reuse BLIP results of objects that did not move,
        # and to save such objects only once per static_object_resave_sec.
        previous_objects: list[tuple] = []
        resave_sec = config.PIPELINE.static_object_resave_sec

        sentinel = self.orchestrator.vram_sentinel
        seen_alerts = sentinel.alert_count

        try:
            report("Loading BLIP-Base (GPU, float16)...")
            self.blip.load_model()
            loop_start = time.perf_counter()
            for frame, frame_array in self.motion_filter.iter_keyframes(frames):
                keyframe_count += 1

                # VRAM Sentinel crossed the 92% cap since the last keyframe:
                # it already ran emergency GC; pause briefly so memory can
                # settle, and tell the user (TC-05).
                if sentinel.alert_count != seen_alerts:
                    seen_alerts = sentinel.alert_count
                    report(f"⚠️ VRAM at {sentinel.last_alert_pct:.0f}% (cap 92%) — emergency GC done, "
                           "pausing for 2 seconds...")
                    time.sleep(2)

                # Time left = average time of the finished keyframes x keyframes left.
                # The first few are skipped: they are slower than the rest.
                finished = keyframe_count - 1
                time_left = ""
                if finished >= 5:
                    seconds_each = (time.perf_counter() - loop_start) / finished
                    time_left = f" ({_time_left_text(seconds_each * (total_keyframes - finished))})"
                report(f"YOLOv11 + BLIP: keyframe {keyframe_count}/{total_keyframes}...{time_left}")
                # Timing of each step, written to the log only (for finding
                # the slow step). perf_counter() is a precise stopwatch.
                t_start = time.perf_counter()
                boxes = self.yolo.detect(frame_array)
                yolo_sec = time.perf_counter() - t_start
                if not boxes:
                    logger.info("Timing keyframe %d/%d: yolo %.2fs, no objects",
                                keyframe_count, total_keyframes, yolo_sec)
                    continue
                crops = self.yolo.crop_entities(frame_array, boxes)

                annotated = frame_array.copy()
                for box in boxes:
                    x1, y1, x2, y2 = box.as_xyxy()
                    cv2.rectangle(annotated, (x1, y1), (x2, y2), (0, 0, 255), 2)
                    cv2.putText(annotated, f"{box.label} {box.confidence:.2f}", (x1, max(y1 - 6, 10)),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 255), 1, cv2.LINE_AA)
                annotated_path = crop_dir / f"{frame.frame_id}_annotated.jpg"
                cv2.imwrite(str(annotated_path), annotated)
                self.store.update_frame_image_path(frame.frame_id, str(annotated_path))

                frame_h, frame_w = frame_array.shape[:2]
                no_colour = is_black_and_white(frame_array)  # IR / night camera
                # Step 1: same object as in the previous keyframe? Then reuse
                # its caption instead of running BLIP again (the slow GPU step).
                unmatched_previous = list(previous_objects)
                captions: list[str | None] = []
                last_saved: list[float | None] = []  # when the matched object was last saved
                blip_colours: list[tuple[str, float] | None] = []  # (colour, confidence) from BLIP
                small_pictures = [self._small_picture(crop) for crop in crops]
                for box, small in zip(boxes, small_pictures):
                    match = self._find_same_object(box, small, unmatched_previous)
                    if match is not None:
                        unmatched_previous.remove(match)
                        captions.append(match[1])
                        last_saved.append(match[2])
                        blip_colours.append(match[3])
                    else:
                        captions.append(None)  # needs a new caption
                        last_saved.append(None)
                        blip_colours.append(None)

                # Step 2: caption all NEW objects of this frame together, in
                # one batched BLIP call instead of one call per object.
                t_blip = time.perf_counter()
                new_indices = [i for i, c in enumerate(captions) if c is None]
                if new_indices:
                    new_texts = self.blip.generate_captions([crops[i] for i in new_indices], self.orchestrator)
                    for i, text in zip(new_indices, new_texts):
                        captions[i] = text
                # Ask BLIP for the colour too, as a second opinion to the HSV
                # colour. Not in a black & white frame: it has no real colours.
                if not no_colour:
                    for i, known in enumerate(blip_colours):
                        if known is None:
                            blip_colours[i] = self.blip.name_colour(crops[i], boxes[i].label, BLIP_COLOURS,
                                                                    self.orchestrator)
                blip_sec = time.perf_counter() - t_blip
                new_captions += len(new_indices)
                reused_captions += len(boxes) - len(new_indices)

                # Step 3: save new objects and every person; other unchanged
                # (static) objects only once per resave_sec. People are never
                # skipped, so each keyframe lists everyone who is in it.
                t_save = time.perf_counter()
                current_objects: list[tuple] = []
                for box, crop_arr, caption, saved_at, blip_colour, small in zip(
                        boxes, crops, captions, last_saved, blip_colours, small_pictures):
                    now = frame.timestamp_sec
                    if (box.label != "person" and saved_at is not None
                            and resave_sec > 0 and now - saved_at < resave_sec):
                        # Same object, did not move, saved recently: keep
                        # tracking it, but do not save it again yet.
                        current_objects.append((box, caption, saved_at, blip_colour, small))
                        skipped_static += 1
                        continue
                    current_objects.append((box, caption, now, blip_colour, small))

                    object_id = str(uuid.uuid4())
                    crop_path = crop_dir / f"{object_id}.jpg"
                    cv2.imwrite(str(crop_path), crop_arr)

                    # PB-17: colour (HSV) and 3x3 grid position of this object.
                    # A black & white frame has no real colours to read.
                    colour, second_colour, confirmed = "unknown", None, None
                    if not no_colour:
                        hsv_colour = dominant_colour(crop_arr, box.label)
                        if hsv_colour[0] != "unknown":
                            colour, second_colour, confirmed = combine_colours(hsv_colour, blip_colour)
                    grid_row, grid_col = grid_cell(box, frame_w, frame_h)
                    cell = f"{grid_row}-{grid_col}"

                    detected_obj = DetectedObject(frame_id=frame.frame_id, yolo_label=box.label,
                                                  confidence=box.confidence, bbox=box, blip_caption=caption,
                                                  object_id=object_id, crop_image_path=str(crop_path),
                                                  dominant_colour=colour, grid_cell=cell,
                                                  second_colour=second_colour, colour_confirmed=confirmed)
                    self.store.save_detected_object(detected_obj)

                    # The colour and position words are added to the indexed text,
                    # so semantic search can use them too; the metadata fields
                    # allow an exact filter ("red" AND "left").
                    document = f"{caption}. colour: {colour_text(colour, second_colour)}. position: {cell}"
                    # BLIP often describes only the person in a picture of a bag, so
                    # "Is there a bag?" would miss it. The YOLO name fixes that.
                    if box.label != "person":
                        document = f"{box.label}. {document}"
                    embedding = self.encoder.encode_text(document)
                    self.vector_store.insert_vector(
                        vector_id=object_id, embedding=embedding, document=document,
                        metadata={"session_id": session_id, "frame_id": frame.frame_id, "yolo_label": box.label,
                                  "colour": colour, "second_colour": second_colour or "",
                                  "colour_confirmed": bool(confirmed), "grid_row": grid_row, "grid_col": grid_col,
                                  "grid_cell": cell})
                    self.store.link_vector(object_id, object_id)
                    object_count += 1

                previous_objects = current_objects
                save_sec = time.perf_counter() - t_save
                total_sec = time.perf_counter() - t_start
                # "other" = drawing boxes, annotated JPEG and reuse matching.
                logger.info("Timing keyframe %d/%d: yolo %.2fs, blip %.2fs (%d new, %d reused), "
                            "save+index %.2fs, other %.2fs, total %.2fs",
                            keyframe_count, total_keyframes, yolo_sec, blip_sec, len(new_indices),
                            len(boxes) - len(new_indices), save_sec,
                            total_sec - yolo_sec - blip_sec - save_sec, total_sec)
        finally:
            # First the unload, then the message: after a stop, the message
            # raises Streamlit's stop signal again and would skip the unload.
            logger.info("Unloading BLIP, releasing VRAM...")
            self.blip.unload_memory()
            report("BLIP unloaded, VRAM released.")

        # A static object is still saved once per static_object_resave_sec with
        # its own timestamp, so "how long was the car there?" still works.
        report(f"BLIP captions: {new_captions} new, {reused_captions} reused (same object, did not move)")
        report(f"Static objects: {skipped_static} not re-saved (unchanged non-person objects, saved at most once per "
               f"{resave_sec:g}s), {object_count} saved")
        return keyframe_count, object_count

    @staticmethod
    def _small_picture(crop: np.ndarray) -> np.ndarray:
        """The crop as a tiny 16x32 picture, scaled so that the dot product of
        two of them is their correlation: 1 = same picture, about 0 = different."""
        small = cv2.resize(crop, (16, 32), interpolation=cv2.INTER_AREA).astype(np.float32).ravel()
        small -= small.mean()
        length = np.linalg.norm(small)
        return small / length if length > 0 else small

    @staticmethod
    def _find_same_object(box, small_picture: np.ndarray, previous_objects: list[tuple]):
        """Returns the previous_objects entry (see _ingest_keyframes) with the
        same label and the highest overlap (IoU) with `box`, if that overlap
        is at least config.PIPELINE.caption_reuse_iou and the two pictures look
        alike. Otherwise None."""
        best, best_iou = None, config.PIPELINE.caption_reuse_iou
        for previous in previous_objects:
            prev_box = previous[0]
            if prev_box.label != box.label:
                continue
            if float(small_picture @ previous[4]) < config.PIPELINE.caption_reuse_similarity:
                continue  # another person or object is standing in the same place
            iou = QueryCamController._box_iou(box, prev_box)
            if iou >= best_iou:
                best, best_iou = previous, iou
        return best

    @staticmethod
    def _box_iou(a, b) -> float:
        """Intersection over Union: overlap area / combined area (0 = apart, 1 = same box)."""
        ax1, ay1, ax2, ay2 = a.as_xyxy()
        bx1, by1, bx2, by2 = b.as_xyxy()
        inter_w = max(0, min(ax2, bx2) - max(ax1, bx1))
        inter_h = max(0, min(ay2, by2) - max(ay1, by1))
        inter = inter_w * inter_h
        union = a.w * a.h + b.w * b.h - inter
        return inter / union if union > 0 else 0.0

    def render_annotated_video(
        self,
        video_path: str,
        session_id: str,
        progress_callback: Callable[[str], None] | None = None,
        stride: int | None = None,
    ) -> str:
        """Strided YOLO pass for a continuous, playable 'processed
        video' with bounding boxes drawn — distinct from the sparse,
        motion-filtered keyframe sampling used for RAG indexing. Runs
        OUTSIDE the GPU mutex lock (YOLO is CPU-only).

        For long-format videos, runs YOLO every `effective_stride` frames
        and reuses the most recent bounding boxes on intermediate frames
        to prevent visual flickering while reducing CPU time by ~80-90%.
        """
        self._ensure_cpu_models_loaded()

        raw_path = config.PROCESSED_VIDEO_DIR / f"{session_id}_annotated_raw.mp4"
        cap = cv2.VideoCapture(video_path)
        fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        duration_sec = total_frames / max(fps, 1.0)

        if stride is not None:
            effective_stride = max(1, stride)
        elif duration_sec >= config.PIPELINE.long_video_warning_sec:
            # On 5+ min videos, align YOLO pass with target_fps (e.g. ~5 detections/sec)
            effective_stride = max(
                config.PIPELINE.annotated_video_stride,
                int(round(fps / max(config.PIPELINE.target_fps, 1))),
            )
        else:
            effective_stride = max(1, config.PIPELINE.annotated_video_stride)

        writer = cv2.VideoWriter(str(raw_path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (width, height))
        report_interval = max(1, total_frames // 20) if total_frames > 0 else 150

        frame_idx = 0
        last_boxes = []

        try:
            while True:
                ok, frame = cap.read()
                if not ok:
                    break

                if frame_idx % effective_stride == 0:
                    last_boxes = self.yolo.detect(frame)

                for box in last_boxes:
                    x1, y1, x2, y2 = box.as_xyxy()
                    cv2.rectangle(frame, (x1, y1), (x2, y2), (0, 0, 255), 2)
                    cv2.putText(frame, f"{box.label} {box.confidence:.2f}", (x1, max(y1 - 6, 10)),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 255), 1, cv2.LINE_AA)

                writer.write(frame)
                frame_idx += 1

                if progress_callback is not None and total_frames > 0 and frame_idx % report_interval == 0:
                    pct = min(100, int((frame_idx / total_frames) * 100))
                    progress_callback(
                        f"Rendering processed video: {pct}% ({frame_idx:,}/{total_frames:,} frames, stride={effective_stride})..."
                    )
        finally:
            cap.release()
            writer.release()

        if progress_callback is not None:
            progress_callback("Transcoding annotated video for browser playback...")
        final_path = ensure_browser_playable(raw_path)
        logger.info("Annotated video rendered for session=%s (stride=%d) -> %s", session_id, effective_stride, final_path)
        return final_path

    def get_processed_video_path(self, session_id: str) -> str | None:
        raw_path = config.PROCESSED_VIDEO_DIR / f"{session_id}_annotated_raw.mp4"
        preview_path = raw_path.with_name(raw_path.stem + "_preview.mp4")
        if preview_path.exists():
            return str(preview_path)
        if raw_path.exists():
            return str(raw_path)
        return None

    def handle_forensic_query(self, session_id: str, user_id: int, query_text: str,
                              progress_callback: Callable[[str], None] | None = None) -> QueryResult:
        try:
            self._ensure_cpu_models_loaded()
            result = self.rag_engine.answer_query(session_id, query_text, progress_callback=progress_callback)
        except Exception as e:
            # Real reason (GPU busy, Qwen GGUF missing, ...) instead of one fixed message.
            logger.exception("Query failed for session=%s", session_id)
            self.store.log_system_event(user_id, "QUERY_FAILED", f"{type(e).__name__}: {e}")
            return QueryResult(False, f"Query failed: {type(e).__name__}: {e}")

        if not result.context_object_ids:
            answer = self._with_colour_note(session_id, query_text,
                                            "No relevant timestamps found. Try different keywords.")
            record = ChatRecord(user_id=user_id, session_id=session_id, query_text=query_text, answer_text=answer)
            self.store.persist_chat_log(record)
            return QueryResult(True, "No matches.", answer=answer)

        answer = self._with_positions(result.answer_text, result.timestamps, result.positions)
        answer = self._with_colour_note(session_id, query_text, answer,
                                        result.missing_colour, result.unconfirmed_colour)
        record = ChatRecord(user_id=user_id, session_id=session_id, query_text=query_text,
                            answer_text=answer, retrieved_context_ids=result.context_object_ids)
        self.store.persist_chat_log(record)
        self.store.log_system_event(user_id, "QUERY", f"session={session_id}: {query_text!r}")
        return QueryResult(True, "OK", answer=answer,
                           evidence=self.get_evidence(result.context_object_ids, query_text))

    @staticmethod
    def _with_positions(answer: str, timestamps: list[str], positions: list[str | None]) -> str:
        """Lists the times of all exhibits by their position in the frame, below
        Qwen's answer. The app writes this from SQLite, because Qwen mixed up
        positions and left out times. Now the text always agrees with the pictures."""
        if any(positions):
            by_position: dict[str, list[str]] = {}
            for time_text, position in zip(timestamps, positions):
                by_position.setdefault(position or "not saved", []).append(time_text)
            lines = [f"- {position}: {', '.join(times)}" for position, times in by_position.items()]
            return f"{answer}\n\nPosition in the frame:\n" + "\n".join(lines)
        # Videos ingested before PB-17 have no positions: list only the missing times.
        left_out = [t for t in timestamps if t not in answer]
        if not left_out:
            return answer
        title = "Matches" if len(left_out) == len(timestamps) else "Other matches"
        return f"{answer}\n\n{title}: {', '.join(left_out)}"

    def _with_colour_note(self, session_id: str, query_text: str, answer: str,
                          missing_colour: str | None = None,
                          unconfirmed_colour: str | None = None) -> str:
        """Puts a warning above the answer when the question asks for a colour
        but the video is black & white, or nothing with that colour was found
        and the closest matches are shown instead, or the colour is one we do
        not store (e.g. brown) and no caption mentions it. It is written by the app, not
        by Qwen, so it is always there and is also saved in the history and the PDF."""
        if mentions_colour(query_text) and self.store.is_black_and_white_video(session_id):
            return f"{BLACK_AND_WHITE_NOTE}\n\n{answer}"
        if missing_colour:
            return f"{COLOUR_NOT_FOUND_NOTE.format(colour=missing_colour)}\n\n{answer}"
        if unconfirmed_colour:
            return f"{COLOUR_NOT_CONFIRMED_NOTE.format(colour=unconfirmed_colour)}\n\n{answer}"
        return answer

    def update_ui_display(self, result: str) -> None:
        logger.debug("update_ui_display: %s", result)

    def get_user_sessions(self, user_id: int) -> list[dict]:
        """Completed video sessions of this user, newest first (session picker)."""
        return self.store.get_completed_sessions(user_id)

    def get_chat_history(self, session_id: str) -> list[ChatRecord]:
        return self.store.get_chat_history(session_id)

    def clear_chat_history(self, session_id: str, user_id: int) -> bool:
        # Only chat logs are deleted (US-10). The video's ChromaDB index is
        # kept, so the same session can still be queried after clearing.
        ok = self.store.delete_chat_log(session_id)
        if ok:
            self.store.log_system_event(user_id, "CLEAR_HISTORY", f"session={session_id}")
        return ok

    def get_evidence(self, object_ids: list[str] | None, query_text: str) -> list[dict]:
        """The exhibits of one answer, sorted by time, one per timestamp: time,
        label, position and pictures. Read straight from SQLite, so it is always
        complete and correct even when the LLM's text leaves something out.

        "colour" is filled only when the question itself names a colour,
        because colour detection is less reliable than label and position.
        """
        if not object_ids:
            return []
        show_colour = mentions_colour(query_text or "")
        evidence: list[dict] = []
        seen: set[str] = set()
        for row in self.store.fetch_timestamps(object_ids):  # sorted by timestamp_sec in SQL
            ts = RAGEngine._format_timestamp(row["timestamp_sec"])
            if ts in seen:
                continue
            seen.add(ts)
            colour = row.get("dominant_colour") if show_colour else None
            evidence.append({
                "timestamp": ts,
                "seconds": row["timestamp_sec"],
                "label": row["yolo_label"],
                "colour": (colour_text(colour, row.get("second_colour"), row.get("colour_confirmed"))
                           if colour else None),
                "cell": row.get("grid_cell"),
                "confidence": row["confidence"],
                "bbox": (row["bbox_x"], row["bbox_y"], row["bbox_w"], row["bbox_h"]),
                "crop_path": row["crop_image_path"],
                "frame_path": row["frame_image_path"],
            })
        return evidence

    def export_pdf(self, session_id: str, user_id: int, log_ids: list[int],
                   include_evidence_frames: bool = True, username: str | None = None) -> str:
        all_records = self.store.get_chat_history(session_id)
        selected = [r for r in all_records if r.log_id in log_ids]
        # Every exhibit of every answer, read again from SQLite, so old answers work too.
        exhibits = {r.log_id: self.get_evidence(r.retrieved_context_ids, r.query_text) for r in selected}
        path = self.pdf_exporter.generate_report(session_id, selected, exhibits,
                                                 self.store.get_report_info(session_id),
                                                 investigator_username=username,
                                                 include_pictures=include_evidence_frames)
        self.store.log_system_event(user_id, "PDF_EXPORT", f"session={session_id}, path={path}")
        return path

    def get_session_gallery(self, session_id: str) -> list[dict]:
        return self.store.get_session_detections(session_id)

    def get_vram_history(self, session_id: str) -> list[dict]:
        """[{"t": elapsed_sec, "used_mb": float, "total_mb": float}, ...]
        captured during this session's ingestion — empty list on a
        CPU-only host (no NVIDIA GPU to poll)."""
        return self._session_vram_history.get(session_id, [])

    def get_frame_stats(self, session_id: str) -> dict | None:
        """{"total_native_frames", "sampled_frame_count", "keyframe_count",
        "reduction_pct"} for the motion-filter reduction proof."""
        return self._session_frame_stats.get(session_id)

    def get_peak_vram_status(self, session_id: str) -> dict | None:
        """Compares the recorded peak against this project's own
        absolute_peak_vram_gb constraint (config.HardwareConfig) — the
        direct "did we meet our own design target" proof for the jury.

        Returns None when there's no real GPU reading to compare (CPU-only
        host, or nvidia-smi unavailable) — total_mb==0 is VRAMSentinel's
        explicit "nothing to report" sentinel (see _read_vram_via_nvidia_smi),
        not an actual zero-VRAM-used measurement, so those entries must be
        filtered out rather than treated as a (misleadingly perfect) reading.
        """
        real_readings = [h for h in self.get_vram_history(session_id) if h["total_mb"] > 0]
        if not real_readings:
            return None
        peak_mb = max(h["used_mb"] for h in real_readings)
        budget_mb = config.HARDWARE.absolute_peak_vram_gb * 1024
        return {
            "peak_mb": peak_mb,
            "peak_gb": round(peak_mb / 1024, 2),
            "budget_gb": config.HARDWARE.absolute_peak_vram_gb,
            "within_budget": peak_mb <= budget_mb,
        }

    def get_system_logs(self, user_id: int | None = None) -> list:
        return self.store.get_system_logs(user_id)

    def get_model_status(self) -> dict:
        phase = self.orchestrator.active_phase.value
        return {
            "gpu_lock_phase": phase,
            "models": [
                {"key": "yolo", "name": f"YOLOv11 {self.detector_name} (CPU)", "loaded": self.yolo.is_loaded, "gpu": False},
                {"key": "encoder", "name": "Sentence-Encoder (CPU)", "loaded": self.encoder.is_loaded, "gpu": False},
                {"key": "blip", "name": "BLIP-Base (GPU)", "loaded": self.blip.is_loaded, "gpu": True},
                {"key": "qwen", "name": "Qwen2.5-1.5B (GPU)", "loaded": self.qwen.is_loaded, "gpu": True},
            ],
        }

    def get_vram_status(self) -> dict:
        self.orchestrator.vram_sentinel.check_vram()
        return {"vram_free_pct": self.orchestrator.vram_sentinel.get_free_vram_percent(),
                "locked": self.orchestrator.is_locked(), "active_phase": self.orchestrator.active_phase.value}

    def shutdown(self) -> None:
        self.orchestrator.vram_sentinel.stop()
        self.store.close()