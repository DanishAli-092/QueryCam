# """
# core/rag/rag_engine.py
# ========================
# RAGEngine — SDS §3.1 Module 6 (Retrieval-Augmented Generation).

# "Translates user text queries into dense numerical vectors, executes
# rapid Cosine-Similarity searches against the vector index, and fetches
# timestamp metadata. Finally, synthesizes the retrieved chunks into a
# fluent, timestamped forensic answer."

# This class is the concrete embodiment of Module 6's "Components
# Involved: Sentence-Transformer (CPU), ChromaDB, Qwen2.5-1.5B GGUF
# (GPU)" — it does not appear as its own box in the Class Diagram
# because the diagram shows QueryCamController calling each component
# directly, but bundling that call sequence here is what actually makes
# Module Decomposition (SDS §3.1) "highly cohesive, loosely coupled" in
# code: QueryCamController.handle_forensic_query() becomes a single call
# into RAGEngine.answer_query(), instead of the Controller knowing five
# different components' APIs.

# Reproduces SDS Sequence Diagram §4.2.2 (Forensic Query) steps 1-14
# verbatim, MINUS the GPU-mutex acquire/release bracket — that bracket
# is applied by the caller via `with gpu_locked(Phase.QUERY):`, because
# lock ownership must span exactly "generate_answer()" and nothing else
# (encode_text/search/fetch_timestamps are CPU-only and must NOT hold
# the GPU lock idle while they run — see SDS §3.2.C).
# """

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable

import config
from core.ingestion.attributes import colour_text, parse_query_attributes, unconfirmed_colour, vehicle_labels
from core.models.qwen_llm import QwenLLMEngine
from core.models.sentence_encoder import SentenceTransformerEncoder
from core.orchestration.gpu_mutex import GPUMutexOrchestrator, Phase, gpu_locked
from core.rag.vector_store import ChromaDBVectorStore
from core.storage.sqlite_store import SQLiteMetadataStore

logger = logging.getLogger("querycam.rag.rag_engine")


@dataclass
class RAGAnswer:
    answer_text: str
    context_object_ids: list[str] = field(default_factory=list)
    timestamps: list[str] = field(default_factory=list)
    positions: list[str | None] = field(default_factory=list)  # grid cell of each timestamp
    raw_hits: list[dict] = field(default_factory=list)
    missing_colour: str | None = None  # asked colour that no matching object has
    unconfirmed_colour: str | None = None  # asked colour we do not store and no caption mentions


class RAGEngine:
    def __init__(self, encoder: SentenceTransformerEncoder, vector_store: ChromaDBVectorStore,
                 metadata_store: SQLiteMetadataStore, llm: QwenLLMEngine,
                 orchestrator: GPUMutexOrchestrator | None = None,
                 top_k: int = config.PIPELINE.rag_top_k,
                 max_distance: float = config.PIPELINE.rag_max_distance,
                 max_distance_filtered: float = config.PIPELINE.rag_max_distance_filtered) -> None:
        self.encoder = encoder
        self.vector_store = vector_store
        self.metadata_store = metadata_store
        self.llm = llm
        self.orchestrator = orchestrator or GPUMutexOrchestrator.instance()
        self.top_k = top_k
        self.max_distance = max_distance
        self.max_distance_filtered = max_distance_filtered

    def answer_query(self, session_id: str, query_text: str,
                      progress_callback: Callable[[str], None] | None = None) -> RAGAnswer:
        def _report(stage: str) -> None:
            if progress_callback is not None:
                progress_callback(stage)

        # Steps 1-3 are CPU-only, so they run BEFORE the GPU lock is taken.
        _report("Encoding query and searching ChromaDB (CPU)...")
        query_vector = self.encoder.encode_text(query_text)

        # PB-17: colour / position words in the question become an exact
        # metadata filter ("person in red on the left" -> red AND left).
        filters = parse_query_attributes(query_text)
        # A question about a car searches only in objects that YOLO labelled "car".
        labels = vehicle_labels(query_text)
        hits = []
        missing_colour = None
        if filters:
            _report(f"Filtering by {filters}...")
            hits = self._search(query_vector, session_id, filters, labels)
        if not hits:
            # No filter words, or nothing matched them (e.g. a video ingested
            # before PB-17 has no colour data): plain semantic search.
            hits = self._search(query_vector, session_id, None, labels)
            missing_colour = filters.get("colour")  # the controller warns the user
        if not hits:
            logger.info("RAGEngine: no relevant hits for session=%s query=%r", session_id, query_text)
            return RAGAnswer(answer_text="")  # Qwen is not loaded at all

        object_ids = [h["object_id"] for h in hits]
        timestamp_rows = self.metadata_store.fetch_timestamps(object_ids)
        ts_by_object_id = {row["object_id"]: row for row in timestamp_rows}
        hits = self._spread_over_time(hits, ts_by_object_id)

        # Dedupe by formatted timestamp string + sort chronologically —
        # without this, near-duplicate keyframes produce repeated,
        # out-of-order timestamps in similarity-rank order.
        seen_timestamps: set[str] = set()
        enriched: list[tuple[float, str, str, str]] = []
        for hit in hits:
            row = ts_by_object_id.get(hit["object_id"])
            if row is None:
                continue
            ts_str = self._format_timestamp(row["timestamp_sec"])
            if ts_str in seen_timestamps:
                continue
            seen_timestamps.add(ts_str)
            enriched.append((row["timestamp_sec"], ts_str, hit["object_id"],
                             self._context_line(ts_str, row)))
        enriched.sort(key=lambda e: e[0])

        formatted_timestamps = [e[1] for e in enriched]
        deduped_object_ids = [e[2] for e in enriched]
        context_strings = [e[3] for e in enriched]
        positions = [ts_by_object_id[object_id].get("grid_cell") for object_id in deduped_object_ids]
        captions = [ts_by_object_id[object_id]["blip_caption"] for object_id in deduped_object_ids]

        # Step 4: only Qwen needs the GPU, so only this part holds the lock.
        _report("🔒 Acquiring GPU lock for Qwen...")
        with gpu_locked(Phase.QUERY, self.orchestrator):
            try:
                if not self.llm.is_loaded:
                    _report("🔒 Loading Qwen2.5-1.5B (GPU, 4-bit GGUF)...")
                    self.llm.load_model()
                _report("🔒 Qwen generating answer...")
                answer_text = self.llm.generate_answer(prompt=query_text, context=context_strings,
                                                       orchestrator=self.orchestrator)
            finally:
                # Unload first: if the page was closed, _report() stops the script
                # here, and Qwen would stay on the GPU.
                self.llm.unload_memory()
                _report("Qwen unloaded, VRAM released.")
        _report("✅ GPU lock released — Qwen idle.")

        return RAGAnswer(answer_text=answer_text, context_object_ids=deduped_object_ids,
                         timestamps=formatted_timestamps, positions=positions, raw_hits=hits,
                         missing_colour=missing_colour,
                         unconfirmed_colour=unconfirmed_colour(query_text, captions))

    def _search(self, query_vector, session_id: str, filters: dict | None,
                labels: list[str]) -> list[dict]:
        """Candidate search, best match first, keeping only close matches.
        Without the distance check the search always returns results, even
        for something that is not in the video (TC-08)."""
        candidates = max(self.top_k, config.PIPELINE.rag_candidates)
        hits = self.vector_store.similarity_search(query_vector, top_k=candidates,
                                                   session_id=session_id, filters=filters, labels=labels)
        limit = self.max_distance_filtered if filters else self.max_distance
        hits = [h for h in hits if h["distance"] <= limit]
        if filters and "colour" in filters:
            hits.sort(key=lambda h: self._colour_rank(h["metadata"], filters["colour"]))
        return hits

    @staticmethod
    def _colour_rank(metadata: dict, colour: str) -> int:
        """Surest colour first: 0 = confirmed, 1 = first colour, 2 = second colour.
        The sort is stable, so equal ranks stay ordered by distance."""
        if metadata.get("colour") != colour:
            return 2
        return 0 if metadata.get("colour_confirmed") else 1

    def _spread_over_time(self, hits: list[dict], rows: dict[str, dict]) -> list[dict]:
        """Picks the top_k hits so that they cover different moments.

        Round 1: best matches that are at least rag_min_gap_sec apart.
        Round 2: if places are left (short video), fill them with the next
        best matches, but never the same moment twice.
        """
        chosen: list[dict] = []
        times: list[float] = []
        for min_gap in (config.PIPELINE.rag_min_gap_sec, 0.001):
            for hit in hits:
                if len(chosen) == self.top_k:
                    return chosen
                row = rows.get(hit["object_id"])
                if row is None:
                    continue
                second = row["timestamp_sec"]
                if all(abs(second - t) >= min_gap for t in times):
                    chosen.append(hit)
                    times.append(second)
        return chosen

    @staticmethod
    def _context_line(ts_str: str, row: dict) -> str:
        """One retrieved object as a plain-English sentence for Qwen, e.g.
        'At 00:24:10.200: a person, mainly black. Caption: "a man in a black shirt".'
        The position is left out: Qwen mixed up the positions of several times,
        so the controller writes them below the answer instead.
        Plain words (no brackets or tags) so the small LLM does not copy
        machine-style text into its answer."""
        line = f"At {ts_str}: a {row['yolo_label']}"
        if row.get("dominant_colour") == "unknown":
            line += ", colour unknown"
        elif row.get("dominant_colour"):
            line += f", mainly {colour_text(row['dominant_colour'], row.get('second_colour'))}"
        return f'{line}. Caption: "{row["blip_caption"]}".'

    @staticmethod
    def _format_timestamp(seconds: float) -> str:
        # Round to whole milliseconds first, so 1.9996s becomes 00:00:02.000
        # and never "00:00:01.1000".
        total_ms = int(round(seconds * 1000))
        total_sec, millis = divmod(total_ms, 1000)
        h, rem = divmod(total_sec, 3600)
        m, s = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{s:02d}.{millis:03d}"