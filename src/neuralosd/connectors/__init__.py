"""Connector SDK and registry (3.11.17).

One contract (`Connector`), one closed registry, and the shipped connectors:
SQLite/DB-API (`sql`), HTTP/JSON (`http`), the declarative vendor endpoint
maps (`vendors`), and the exception-queue sinks (`sinks`).
"""
from .base import Connector, ConnectorError, Registry, registry
from .http import HTTPConnector
from .sinks import FileSink, WebhookSink
from .sql import SQLConnector
from . import vendors

__all__ = ["Connector", "ConnectorError", "Registry", "registry",
           "SQLConnector", "HTTPConnector", "FileSink", "WebhookSink",
           "vendors"]
