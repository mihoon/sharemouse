"""Shared low-latency JSON-lines protocol for ShareMouse (PC <-> Android)."""

from __future__ import annotations

import json
from typing import Any

DEFAULT_TCP_PORT = 27183
DEFAULT_UDP_DISCOVERY_PORT = 27184
DISCOVERY_MAGIC = "SHAREMOUSE_DISCOVER_V1"


def encode_message(msg: dict[str, Any]) -> bytes:
    """Encode a message dict into a compact UTF-8 newline-delimited frame."""
    return (json.dumps(msg, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def decode_message(line: bytes) -> dict[str, Any] | None:
    """Decode a single newline-delimited UTF-8 JSON frame."""
    text = line.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None
