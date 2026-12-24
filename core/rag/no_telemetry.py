"""
Replaces ChromaDB's usage reporting, so the app stays fully offline (TC-15).

ChromaDB calls capture() for every event even when telemetry is turned off.
Here capture() does nothing, so the reporting library is never used.
ChromaDB loads this class by name (see the Settings in vector_store.py).
"""

from chromadb.telemetry.product import ProductTelemetryClient, ProductTelemetryEvent
from overrides import override


class NoTelemetry(ProductTelemetryClient):
    @override
    def capture(self, event: ProductTelemetryEvent) -> None:
        pass
