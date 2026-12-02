"""Read-only log backends (Loki, Datadog, Elasticsearch) behind the LogSource port."""

from firstline.connectors.logs.base import LogRecord
from firstline.connectors.logs.fake import FakeLogSource
from firstline.connectors.logs.source import NamedLogSource

__all__ = ["FakeLogSource", "LogRecord", "NamedLogSource"]
