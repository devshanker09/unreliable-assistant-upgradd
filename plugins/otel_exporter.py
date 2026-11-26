"""``otel_exporter`` (ALL_SPANS, design.md §11/§12): owns the OTel providers and the OTLP exporter.

Constructing it installs a TracerProvider + MeterProvider exporting OTLP/gRPC to ``endpoint``
(``http://localhost:4317`` in ``mcp_config.json``). Exporting is batched in the background: an
unreachable collector never blocks or fails a request (it only logs from the SDK). The ``all_spans``
hook receives every finished ``SpanRecord`` and keeps the most recent ones for the workbench.
"""

from __future__ import annotations

import os
from collections import deque
from typing import Any

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter

from observability import metrics, tracing
from plugins.specs import hookimpl


class OtelExporter:
    def __init__(
        self,
        endpoint: str = "http://localhost:4317",
        service_name: str = "unreliable-assistant",
        exporter: SpanExporter | None = None,
        metric_reader: Any | None = None,
        keep: int = 500,
    ) -> None:
        self.endpoint = endpoint
        self.spans: deque[tracing.SpanRecord] = deque(maxlen=keep)
        resource = Resource.create({"service.name": service_name})
        self.provider = TracerProvider(resource=resource)
        # UA_TELEMETRY_EXPORT=off: spans are still recorded in-process (workbench) but
        # nothing is exported, so tests and offline runs never try to reach a collector.
        self.export_enabled = os.environ.get("UA_TELEMETRY_EXPORT", "on").lower() != "off"
        if exporter is None and self.export_enabled:
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

            exporter = OTLPSpanExporter(endpoint=endpoint, insecure=endpoint.startswith("http://"))
        if exporter is not None:
            self.provider.add_span_processor(BatchSpanProcessor(exporter))
        self.meter_provider = self._meter_provider(
            resource, endpoint, metric_reader, self.export_enabled
        )
        tracing.install(self.provider)
        metrics.install(self.meter_provider.get_meter("unreliable_assistant"))
        tracing.add_listener(self._on_span)

    @staticmethod
    def _meter_provider(
        resource: Resource, endpoint: str, reader: Any | None, export_enabled: bool
    ) -> Any:
        from opentelemetry.sdk.metrics import MeterProvider

        if reader is None and not export_enabled:
            return MeterProvider(resource=resource)
        if reader is None:
            from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
            from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

            reader = PeriodicExportingMetricReader(
                OTLPMetricExporter(endpoint=endpoint, insecure=endpoint.startswith("http://")),
                export_interval_millis=15_000,
            )
        return MeterProvider(resource=resource, metric_readers=[reader])

    def _on_span(self, rec: tracing.SpanRecord) -> None:
        self.spans.append(rec)

    @hookimpl
    def all_spans(self, span: Any) -> None:
        """Hook form of the same stream, for callers that dispatch through the registry."""
        if isinstance(span, tracing.SpanRecord):
            self.spans.append(span)

    def shutdown(self) -> None:
        tracing.remove_listener(self._on_span)
        tracing.install(None)
        metrics.install(None)
        self.provider.shutdown()
        self.meter_provider.shutdown()
