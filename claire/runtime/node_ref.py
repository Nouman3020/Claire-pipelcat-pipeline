"""The current node is FlowManager's node. Nothing else is a source of truth."""

from __future__ import annotations

from typing import Any


def current_node(flow: Any) -> str:
    current = getattr(flow, "current_node", None)
    return current if isinstance(current, str) and current else ""
