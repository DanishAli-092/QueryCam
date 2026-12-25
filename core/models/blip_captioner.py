"""
core/models/blip_captioner.py
================================
BLIPCaptioner — SDS §3.1 Module 5 (VLP) / §4.1 Class Diagram.

"A heavyweight generative vision-language model that strictly utilizes
the GPU to synthesize rich semantic textual captions from the cropped
visual data."

Initialized at torch.float16 (Ingestion Pipeline spec) to roughly halve
BLIP-Base's VRAM footprint versus fp32 — this is a memory-capacity
optimization, not a Tensor Core speed optimization: the Quadro M1200
(Maxwell, SM 5.0) predates hardware fp16 tensor cores, so compute
still runs at fp32 throughput internally on many ops. We accept that
trade explicitly because VRAM headroom, not speed, is the binding
constraint on this GPU (system prompt Hardware Constraints).

VRAM Safeguard enforcement (defense in depth): generate_caption()
optionally accepts the live GPUMutexOrchestrator and refuses to run if
the ingestion lock is not currently held by the caller. This does NOT
replace the Controller's responsibility to wrap calls in
`with gpu_locked(Phase.INGESTION):` — it is a second, cheap assertion
so a coding mistake elsewhere in the pipeline fails loudly instead of
silently double-booking the GPU.
"""

from __future__ import annotations

import logging

import cv2
import numpy as np

import config
from core.models.base import GPU_Model
from core.orchestration.gpu_mutex import GPUMutexOrchestrator, Phase

logger = logging.getLogger("querycam.models.blip_captioner")

try:
    import torch
except ImportError:  # pragma: no cover
    torch = None

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None

try:
    from transformers import BlipForConditionalGeneration, BlipProcessor
except ImportError:  # pragma: no cover
    BlipForConditionalGeneration = None
    BlipProcessor = None


class ModelNotLoadedError(RuntimeError):
    pass


class GPULockViolationError(RuntimeError):
    """Raised when a GPU_Model is asked to run outside its mutex window."""


class BLIPCaptioner(GPU_Model):
    """processor: transformers.BlipProcessor — SDS Class Diagram attribute."""

    def __init__(
        self,
        model_path: str = config.MODELS.blip_model_id,
        max_allocation_gb: float = 1.5,
        max_new_tokens: int = 40,
        batch_size: int = config.PIPELINE.blip_batch_size,
    ) -> None:
        super().__init__(model_path, max_allocation_gb)
        self.processor = None
        self.max_new_tokens = max_new_tokens
        self.batch_size = max(1, batch_size)

    # ------------------------------------------------------------------ #
    # AI_Model contract
    # ------------------------------------------------------------------ #

    def load_model(self) -> None:
        if BlipForConditionalGeneration is None or BlipProcessor is None:
            raise RuntimeError(
                "transformers is not installed. `pip install transformers`."
            )
        if torch is None:
            raise RuntimeError("torch is not installed — required for BLIP inference.")

        logger.info("Loading BLIP-Base VLM from %s onto device=%s ...", self.model_path, self.device)
        self.processor = BlipProcessor.from_pretrained(self.model_path)

        dtype = torch.float16 if self.device == "cuda" else torch.float32
        self._model = BlipForConditionalGeneration.from_pretrained(
            self.model_path, torch_dtype=dtype
        )
        self._model.eval()

        # transfer_to_vram() (GPU_Model) moves + .half()'s the model when
        # self.device == 'cuda'; on CPU fallback it is a no-op placement.
        self.transfer_to_vram()
        self.is_loaded = True
        logger.info("BLIP-Base ready on %s (dtype=%s).", self.device, dtype)

    def unload_memory(self) -> None:
        self.processor = None
        super().unload_memory()  # GPU_Model.clear_cuda_cache()

    # ------------------------------------------------------------------ #
    # generate_caption() -> str — SDS Class Diagram
    # ------------------------------------------------------------------ #

    def generate_caption(
        self,
        crop: np.ndarray,
        orchestrator: GPUMutexOrchestrator | None = None,
    ) -> str:
        """
        crop: BGR ndarray produced by YOLOv11Detector.crop_entities().

        SDS Sequence Diagram §4.2.1 step 15: 'caption()' for one object
        crop. It is a batch of one, so there is only one captioning path.
        """
        return self.generate_captions([crop], orchestrator)[0]

    def generate_captions(
        self,
        crops: list[np.ndarray],
        orchestrator: GPUMutexOrchestrator | None = None,
    ) -> list[str]:
        """
        Captions many crops with as few GPU calls as possible: crops are sent
        to BLIP in groups of `batch_size` (one model.generate() per group)
        instead of one call per crop. The GPU works on the whole group at
        once, which is much faster than many small calls. The group size is
        capped so the 4GB VRAM is not overloaded.

        Returns one caption per crop, in the same order.
        """
        if not self.is_loaded or self._model is None:
            raise ModelNotLoadedError("Call load_model() before generate_captions().")
        self._assert_lock_held(orchestrator)

        if Image is None:
            raise RuntimeError("Pillow is not installed. `pip install pillow`.")

        captions: list[str] = []
        for start in range(0, len(crops), self.batch_size):
            group = crops[start:start + self.batch_size]
            # The processor resizes every crop to 384x384, so different crop
            # sizes can be stacked into one batch tensor.
            pil_images = [Image.fromarray(cv2.cvtColor(c, cv2.COLOR_BGR2RGB)) for c in group]
            inputs = self.processor(images=pil_images, return_tensors="pt")
            inputs = {k: v.to(self.device) for k, v in inputs.items()}
            if self.device == "cuda":
                inputs = {
                    k: (v.half() if torch.is_floating_point(v) else v)
                    for k, v in inputs.items()
                }

            with torch.no_grad():
                # On blurry crops BLIP can loop ("a red scr scr scr ..."), so the
                # same pair of words may not appear twice in one caption.
                output_ids = self._model.generate(**inputs, max_new_tokens=self.max_new_tokens,
                                                  no_repeat_ngram_size=2)
            texts = self.processor.batch_decode(output_ids, skip_special_tokens=True)
            captions.extend(t.strip() for t in texts)
        return captions

    def name_colour(
        self,
        crop: np.ndarray,
        label: str,
        colours: tuple[str, ...],
        orchestrator: GPUMutexOrchestrator | None = None,
    ) -> tuple[str, float]:
        """
        Asks BLIP which colour fits the object best -> (colour, confidence 0-1).

        BLIP reads one sentence per colour ("a person wearing a red shirt",
        "a person wearing a blue shirt", ...) and gives each a score for how
        well it fits the picture. The best score wins; softmax turns the
        scores into shares that add up to 1.
        """
        if not self.is_loaded or self._model is None:
            raise ModelNotLoadedError("Call load_model() before name_colour().")
        self._assert_lock_held(orchestrator)

        sentences = [f"a person wearing a {c} shirt" if label == "person" else f"a {c} {label}"
                     for c in colours]
        image = Image.fromarray(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB))
        inputs = self.processor(images=image, text=sentences, return_tensors="pt", padding=True).to(self.device)
        pixels = inputs["pixel_values"]
        if self.device == "cuda":
            pixels = pixels.half()
        words, mask = inputs["input_ids"], inputs["attention_mask"]

        with torch.no_grad():
            # The picture is encoded once and shared by all sentences.
            picture = self._model.vision_model(pixel_values=pixels)[0].expand(len(colours), -1, -1)
            logits = self._model.text_decoder(input_ids=words, attention_mask=mask,
                                              encoder_hidden_states=picture).logits
            # Score of a sentence = sum of the log probabilities of its words.
            log_probs = logits.float().log_softmax(-1)[:, :-1]
            word_scores = log_probs.gather(-1, words[:, 1:, None])[..., 0] * mask[:, 1:]
            shares = word_scores.sum(1).softmax(0)
        best = int(shares.argmax())
        return colours[best], float(shares[best])

    # ------------------------------------------------------------------ #
    # Internals
    # ------------------------------------------------------------------ #

    @staticmethod
    def _assert_lock_held(orchestrator: GPUMutexOrchestrator | None) -> None:
        if orchestrator is None:
            return  # caller opted out of the defense-in-depth check
        if orchestrator.active_phase != Phase.INGESTION:
            raise GPULockViolationError(
                "BLIPCaptioner.generate_caption() called without the GPU "
                f"ingestion lock held (active_phase={orchestrator.active_phase.value}). "
                "Wrap the ingestion loop in `with gpu_locked(Phase.INGESTION):`."
            )
