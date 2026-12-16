"""
config.py
=========
Single source of truth for every hardware ceiling, path, and tunable
constant referenced across Query-Cam's six modules (SDS §3.1).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

# --------------------------------------------------------------------------- #
# Filesystem layout (all local — zero network I/O anywhere in this app)
# --------------------------------------------------------------------------- #
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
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
    frame_size: tuple[int, int] = (640, 640)
    motion_diff_threshold: float = 5.0
    motion_pixel_diff_threshold: int = 25
    motion_area_ratio: float = 0.04   #0.03 discard 75% frames 
    min_keyframe_reduction_pct: float = 0.60

    yolo_confidence_threshold: float = 0.45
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
    yolo_classes: tuple[str, ...] = (
    "person", "car", "motorcycle", "bicycle", "bus", "truck",
    "backpack", "handbag", "suitcase", "knife", "firearm",
)
    
    embedding_dimension: int = 384
    rag_top_k: int = 5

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
    yolo_onnx: Path = MODEL_WEIGHTS_DIR / "yolo11n_querycam_640.onnx"
    blip_model_id: str = "Salesforce/blip-image-captioning-base"
    sentence_transformer_id: str = "sentence-transformers/all-MiniLM-L6-v2"
    qwen_gguf: Path = MODEL_WEIGHTS_DIR / "qwen2.5-1.5b-instruct-q4_k_m.gguf"


HARDWARE = HardwareConfig()
PIPELINE = PipelineConfig()
SECURITY = SecurityConfig()
MODELS = ModelPaths()

FORCE_CPU_ONLY: bool = os.environ.get("QUERYCAM_FORCE_CPU", "0") == "1"


