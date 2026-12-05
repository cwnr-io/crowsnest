"""Sinks receive scan results. SQLite today; an HTTP sink (push to an ingestion API)
is the natural next one for remote agents."""

from crowsnest.sinks.base import NullSink, Sink

__all__ = ["NullSink", "Sink"]
