"""Where playbridge keeps its settings, certificate, logs and (on Windows) its shairport copy."""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP = "playbridge"


def home_dir() -> Path:
    """Per-user state directory. PLAYBRIDGE_HOME overrides it (used by tests and portable setups)."""
    override = os.environ.get("PLAYBRIDGE_HOME")
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / APP
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / APP


def ensure_home(path: Path | None = None) -> Path:
    path = path or home_dir()
    (path / "logs").mkdir(parents=True, exist_ok=True)
    return path
