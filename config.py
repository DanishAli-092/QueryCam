"""
config.py
=========
Single source of truth for every hardware ceiling, path, and tunable
constant referenced across Query-Cam's six modules (SDS §3.1).
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

# --------------------------------------------------------------------------- #
# Filesystem layout (all local — zero network I/O anywhere in this app)
# --------------------------------------------------------------------------- #
# In the PyInstaller exe (PB-16), __file__ points inside the read-only bundle,
# so user data (database, uploads, weights) lives next to QueryCam.exe instead.
if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"

# --------------------------------------------------------------------------- #
# Offline mode (TC-15). This module is imported before any model library, so
# these are set in time. BLIP and MiniLM then load only from the local
# HuggingFace cache and never try the internet. For the one-time online
# setup (first download), run with:  $env:HF_HUB_OFFLINE="0"
# If data/hf_cache exists (copied there for the exe), it is used as the cache.
# --------------------------------------------------------------------------- #
if (DATA_DIR / "hf_cache").is_dir():
    os.environ.setdefault("HF_HOME", str(DATA_DIR / "hf_cache"))
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", os.environ["HF_HUB_OFFLINE"])
os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")  # ChromaDB usage telemetry off

UPLOAD_DIR = DATA_DIR / "uploads"
CROP_DIR = DATA_DIR / "crops"
DB_DIR = DATA_DIR / "db"
VECTOR_STORE_DIR = DATA_DIR / "vector_store"
MODEL_WEIGHTS_DIR = DATA_DIR / "weights"
PROCESSED_VIDEO_DIR = DATA_DIR / "processed_videos"

SQLITE_DB_PATH = DB_DIR / "querycam.sqlite3"
CHROMA_PERSIST_PATH = str(VECTOR_STORE_DIR)

for _d in (UPLOAD_DIR, CROP_DIR, DB_DIR, VECTOR_STORE_DIR, MODEL_WEIGHTS_DIR, PROCESSED_VIDEO_DIR):
    _d.mkdir(parents=True, exist_ok=True)


@dataclass(frozen=True)
class HardwareConfig:
    total_vram_gb: float = 4.0
    total_ram_gb: float = 16.0
    vram_safety_cap_pct: float = 0.92
    vram_poll_interval_sec: float = 0.5
    absolute_peak_vram_gb: float = 3.20
    cuda_compute_capability: str = "5.0"


@dataclass(frozen=True)
class PipelineConfig:
    target_fps: int = 5
    # (width, height) the detector was exported with. Keyframes are also shrunk
    # to fit inside it, so it sets the size of the saved crops too.
    frame_size: tuple[int, int] = (960, 544)
    motion_diff_threshold: float = 5.0
    motion_pixel_diff_threshold: int = 25
    motion_area_ratio: float = 0.04   #0.03 discard 75% frames
    # Motion method. True: OpenCV MOG2 background subtraction + blob check
    # (each pixel learns its own normal look and noise, so small/far people
    # and darker scenes are caught, while scattered noise is ignored).
    # False: the old fixed frame difference (pixel diff + motion_area_ratio).
    motion_use_mog2: bool = True
    # How many sampled frames MOG2 remembers as "background" (500 at 5 FPS
    # = 100 s). Someone who stops moving fades into the background after a while.
    mog2_history: int = 500
    # How different a pixel must be from its learned background to count as
    # foreground (OpenCV default 16; higher = less sensitive).
    mog2_var_threshold: float = 16.0
    # A sample counts as motion when its largest connected moving region
    # (blob) covers at least this fraction of the frame (0.002 = 0.2%,
    # about a small, far person at 640 px width).
    motion_min_blob_ratio: float = 0.002
    # First seconds of a video: MOG2 is still learning the background, so no
    # keyframes are taken (avoids false motion at the start).
    motion_warmup_sec: float = 1.0
    # At most one keyframe per this many seconds, even if every sampled frame
    # has motion (busy scene). Without it a crowded video keeps 5 keyframes per
    # second, and every object in each one gets a slow BLIP caption.
    min_keyframe_gap_sec: float = 1.0
    min_keyframe_reduction_pct: float = 0.60

    yolo_confidence_threshold: float = 0.45
    # Caption reuse: if a box has the same label as a box in the previous
    # keyframe and they overlap at least this much (IoU, 0..1), it is treated
    # as the same object that did not move, and its BLIP caption is reused.
    caption_reuse_iou: float = 0.5
    # The two pictures must also look alike (1 = same picture, 0 = nothing in
    # common), because another person can stand where the first one was. In 110
    # pairs from 13 videos every changed person was below 0.5.
    caption_reuse_similarity: float = 0.5
    # An object that matches the previous keyframe (did not move: same label,
    # IoU >= caption_reuse_iou) is saved again only after this many seconds,
    # not in every keyframe. A safe or a parked car then fills the index once
    # per 30 s instead of once per second. 0 = save in every keyframe.
    # People are not affected: a person is saved in every keyframe.
    static_object_resave_sec: float = 30.0
    # BLIP captions this many crops in one GPU call. Lower it (e.g. 4) if the
    # VRAM Sentinel warns during ingestion.
    blip_batch_size: int = 8
    # yolo_classes: tuple[str, ...] = (
    #     "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train",
    #     "truck", "boat", "traffic light", "fire hydrant", "stop sign",
    #     "parking meter", "bench", "bird", "cat", "dog", "horse", "sheep", "cow",
    #     "elephant", "bear", "zebra", "giraffe", "backpack", "umbrella",
    #     "handbag", "tie", "suitcase", "frisbee", "skis", "snowboard",
    #     "sports ball", "kite", "baseball bat", "baseball glove", "skateboard",
    #     "surfboard", "tennis racket", "bottle", "wine glass", "cup", "fork",
    #     "knife", "spoon", "bowl", "banana", "apple", "sandwich", "orange",
    #     "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair",
    #     "couch", "potted plant", "bed", "dining table", "toilet", "tv",
    #     "laptop", "mouse", "remote", "keyboard", "cell phone", "microwave",
    #     "oven", "toaster", "sink", "refrigerator", "book", "clock", "vase",
    #     "scissors", "teddy bear", "hair drier", "toothbrush",
    # )
    # Must be in the same order as in the ONNX file, or the labels are wrong.
    # "bag" covers backpack, handbag and suitcase.
    yolo_classes: tuple[str, ...] = (
        "person", "car", "motorcycle", "bicycle", "bus", "truck", "bag", "firearm",
    )
    
    embedding_dimension: int = 384
    rag_top_k: int = 5
    # The search first takes this many matches, then keeps the rag_top_k best
    # ones that are at least rag_min_gap_sec apart. Otherwise one person who
    # stays in view for a few seconds would fill the whole answer.
    rag_candidates: int = 50
    rag_min_gap_sec: float = 5.0
    # ChromaDB cosine distance = 1 - similarity (0 = same meaning). Hits
    # farther than this are treated as "not in the video" (TC-08).
    # Tune on real footage if good matches get dropped.
    rag_max_distance: float = 0.60
    # Looser limit when the colour / position in the question was already
    # matched exactly, so the hits are checked once before.
    rag_max_distance_filtered: float = 0.75

    qwen_context_window: int = 4096
    qwen_max_new_tokens: int = 512

    # --- Long-format video handling constants ---
    annotated_video_stride: int = 5
    long_video_warning_sec: int = 300
    annotated_video_max_duration_sec: int = 900
    upload_chunk_size_bytes: int = 8388608


@dataclass(frozen=True)
class SecurityConfig:
    max_failed_attempts: int = 3
    lockout_duration_minutes: int = 5
    bcrypt_rounds: int = 12


@dataclass(frozen=True)
class ModelPaths:
    # Two detectors with the same classes and input size. The user picks one
    # for each video: "Fast" (YOLO11n) or "Detailed" (YOLO11s, slower).
    yolo_onnx: Path = MODEL_WEIGHTS_DIR / "querycam_main_n_960x544.onnx"
    yolo_onnx_detailed: Path = MODEL_WEIGHTS_DIR / "querycam_main_s_960x544.onnx"
    blip_model_id: str = "Salesforce/blip-image-captioning-base"
    sentence_transformer_id: str = "sentence-transformers/all-MiniLM-L6-v2"
    qwen_gguf: Path = MODEL_WEIGHTS_DIR / "qwen2.5-1.5b-instruct-q4_k_m.gguf"


HARDWARE = HardwareConfig()
PIPELINE = PipelineConfig()
SECURITY = SecurityConfig()
MODELS = ModelPaths()

FORCE_CPU_ONLY: bool = os.environ.get("QUERYCAM_FORCE_CPU", "0") == "1"


