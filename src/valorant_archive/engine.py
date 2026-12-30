from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

BUILD_VERSION_RE = re.compile(r"(\d+)\.(\d{2})(?:\.\d+)*")


def _key_parts(key: str) -> tuple[int, int]:
    major, _, minor = key.partition(".")
    return int(major), int(minor or 0)


def get_engine_settings(version: str, ue_versions_json: Path) -> tuple[str, dict[str, Any]]:
    """Return the first game version sharing these settings, and the settings: engine, UModel, FModel, FModel options."""
    match = BUILD_VERSION_RE.fullmatch(version)
    if match is None:
        raise ValueError(f"'{version}' is not a version like 13.11 or 13.11.00.6022148")
    wanted = (int(match[1]), int(match[2]))
    data = json.loads(ue_versions_json.read_text(encoding="utf-8"))["data"]
    key = max((k for k in data if _key_parts(k) <= wanted), key=_key_parts)
    return key, data[key]
