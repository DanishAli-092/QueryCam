"""
core/orchestration/gpu_mutex.py
=================================
GPUMutexOrchestrator — <<Singleton>>, SDS §3.1 Module 3 / §4.1 Class Diagram.

The only object allowed to give a GPU_Model (BLIP or Qwen) access to the
GPU. One lock, two entry calls:

    acquire_ingestion_lock()  -> BLIP may use the GPU (Shift 1)
    acquire_query_lock()      -> Qwen may use the GPU (Shift 2)
    release_lock()            -> lock freed + VRAM garbage collection

Why ONE lock and not two: with two separate locks both models could be
"acquired" at once, which is exactly the out-of-memory case on a 4GB GPU.

Why threading.Lock: Streamlit runs every browser session in its own
thread, so the lock must work across threads. (An earlier asyncio.Lock did
not: it is bound to one event loop and is not thread-safe.)
"""

from __future__ import annotations

import logging
import threading
from enum import Enum
from typing import Optional

from core.orchestration.vram_sentinel import VRAMSentinel

logger = logging.getLogger("querycam.orchestration.gpu_mutex")

# How long a second heavy job waits for the GPU before it is refused (TC-16).
DEFAULT_WAIT_SEC = 5.0


class Phase(str, Enum):
    IDLE = "idle"
    INGESTION = "ingestion"   # BLIP holds the GPU
    QUERY = "query"           # Qwen holds the GPU


class GPUMutexOrchestrator:
    """<<Singleton>> — use GPUMutexOrchestrator.instance(), not the constructor."""

    _instance: Optional["GPUMutexOrchestrator"] = None
    _instance_lock = threading.Lock()

    def __init__(self, vram_sentinel: Optional[VRAMSentinel] = None) -> None:
        if GPUMutexOrchestrator._instance is not None:
            raise RuntimeError(
                "GPUMutexOrchestrator is a singleton — use .instance() instead "
                "of constructing it directly."
            )
        self._lock = threading.Lock()
        self._active_phase: Phase = Phase.IDLE
        self.vram_sentinel = vram_sentinel or VRAMSentinel()
        # Human-readable reason for the last refused request (shown in the UI).
        self.last_refusal: str = ""

    @classmethod
    def instance(cls) -> "GPUMutexOrchestrator":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    @property
    def active_phase(self) -> Phase:
        return self._active_phase

    def is_locked(self) -> bool:
        return self._active_phase != Phase.IDLE

    # ------------------------------------------------------------------ #
    # Public API (SDS Class Diagram)
    # ------------------------------------------------------------------ #

    def acquire_ingestion_lock(self, timeout_sec: float = DEFAULT_WAIT_SEC) -> bool:
        return self._acquire(Phase.INGESTION, timeout_sec)

    def acquire_query_lock(self, timeout_sec: float = DEFAULT_WAIT_SEC) -> bool:
        return self._acquire(Phase.QUERY, timeout_sec)

    def release_lock(self) -> None:
        """Frees the GPU, then runs VRAM garbage collection. Safe to call twice."""
        if self._active_phase == Phase.IDLE:
            logger.warning("release_lock() called with no active phase — ignoring.")
            return
        released_phase = self._active_phase
        self._active_phase = Phase.IDLE
        self._lock.release()
        self.vram_sentinel.trigger_emergency_gc()
        logger.info("GPU lock released (was: %s). VRAM cleared.", released_phase.value)

    # ------------------------------------------------------------------ #
    # Internals
    # ------------------------------------------------------------------ #

    def _acquire(self, phase: Phase, timeout_sec: float) -> bool:
        # 1. Wait for the GPU to be free.
        if not self._lock.acquire(timeout=timeout_sec):
            self.last_refusal = (
                f"GPU is busy with {self._active_phase.value}. "
                "Wait until it finishes, then try again."
            )
            logger.error("Refusing %s lock — %s", phase.value, self.last_refusal)
            return False

        # 2. GPU is free; check that VRAM is below the 92% cap (GC once if not).
        snap = self.vram_sentinel.check_vram()
        if snap.used_fraction >= self.vram_sentinel.safety_cap:
            self.vram_sentinel.trigger_emergency_gc()
            snap = self.vram_sentinel.check_vram()
            if snap.used_fraction >= self.vram_sentinel.safety_cap:
                self._lock.release()
                self.last_refusal = (
                    f"VRAM is {snap.used_fraction * 100:.0f}% used, above the "
                    f"{self.vram_sentinel.safety_cap * 100:.0f}% cap, even after garbage collection."
                )
                logger.error("Refusing %s lock — %s", phase.value, self.last_refusal)
                return False

        # 3. Granted.
        self._active_phase = phase
        logger.info("GPU lock acquired for phase=%s (VRAM used=%.1f%%)",
                    phase.value, snap.used_fraction * 100)
        return True


class gpu_locked:
    """
    Context manager so pipeline code reads like the sequence diagrams:
        with gpu_locked(Phase.INGESTION): ...
    release_lock() always runs, even if the model raises an error.
    """

    def __init__(self, phase: Phase, orchestrator: Optional[GPUMutexOrchestrator] = None):
        self.phase = phase
        self.orchestrator = orchestrator or GPUMutexOrchestrator.instance()
        self._granted = False

    def __enter__(self) -> GPUMutexOrchestrator:
        if self.phase == Phase.INGESTION:
            self._granted = self.orchestrator.acquire_ingestion_lock()
        elif self.phase == Phase.QUERY:
            self._granted = self.orchestrator.acquire_query_lock()
        else:
            raise ValueError(f"Cannot lock for phase={self.phase}")
        if not self._granted:
            raise RuntimeError(f"Could not get the GPU: {self.orchestrator.last_refusal}")
        return self.orchestrator

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._granted:
            self.orchestrator.release_lock()
