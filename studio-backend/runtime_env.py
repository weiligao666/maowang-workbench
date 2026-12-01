# -*- coding: utf-8 -*-
"""
runtime_env.py

Shared cross-platform runtime helpers for Long Video Workflow:
- Load optional local .env file without overriding process environment variables.
- Resolve binaries (ffmpeg, ffprobe, node) across Linux containers and Windows hosts.
- Resolve configurable storage directories and cross-OS filenames.
"""

import os
import pathlib
import shutil
import sys
from typing import Optional

WORKFLOW_DIR = pathlib.Path(__file__).resolve().parent


def load_local_dotenv(env_path: Optional[pathlib.Path] = None) -> None:
    """Load key=value pairs from .env into os.environ using setdefault."""
    target = env_path or (WORKFLOW_DIR / ".env")
    if not target.is_file():
        return
    try:
        raw_lines = target.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in raw_lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        val = val.strip()
        if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
            val = val[1:-1]
        os.environ.setdefault(key, val)


def add_optional_python_deps(deps_dir: str) -> None:
    """Append local Windows python_deps directory to sys.path when present."""
    if deps_dir and os.path.isdir(deps_dir) and deps_dir not in sys.path:
        sys.path.insert(0, deps_dir)


def resolve_executable(env_keys: tuple[str, ...], cmd_name: str, win_fallbacks: tuple[str, ...] = ()) -> str:
    """Resolve an executable from env override, PATH, or Windows fallback paths."""
    for key in env_keys:
        val = (os.environ.get(key) or "").strip()
        if val:
            found = shutil.which(val)
            if found:
                return found
            if pathlib.Path(val).is_file():
                return val
            return val
    found = shutil.which(cmd_name)
    if found:
        return found
    for fb in win_fallbacks:
        if pathlib.Path(fb).is_file():
            return fb
    return cmd_name


def resolve_dir_env(env_key: str, default_path: pathlib.Path) -> pathlib.Path:
    """Resolve a directory path from environment variable or fallback default."""
    raw = (os.environ.get(env_key) or "").strip()
    return pathlib.Path(raw) if raw else default_path


def cross_os_basename(raw_path: str) -> str:
    """Extract filename from either Windows or POSIX path strings."""
    return raw_path.replace("\\", "/").rsplit("/", 1)[-1]
