"""Configuration loading and external tool/model resolution."""

from __future__ import annotations

import copy
import os
import shutil
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.default.yaml"

_FFMPEG_CANDIDATES = (
    str(PROJECT_ROOT / "bin"),
    str(PROJECT_ROOT.parent / "resources" / "app.asar.unpacked" / "resources" / "plugin"),
    r"D:\ffmpeg\bin",
    r"D:\Tools\ffmpeg\bin",
)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge override values into a copy of base."""
    merged = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def resolve_executable(name: str, configured: str = "") -> str:
    """Resolve an executable path from explicit config, env, bundled folders, or PATH."""
    if configured:
        p = Path(configured)
        if p.is_file():
            return str(p)
    env_key = f"BILIFETCH_{name.upper()}"
    env_val = (os.environ.get(env_key) or "").strip()
    if env_val and Path(env_val).is_file():
        return env_val
    exe_name = name if name.lower().endswith(".exe") else f"{name}.exe"
    for folder in _FFMPEG_CANDIDATES[:2]:
        cand = Path(folder) / exe_name
        if cand.is_file():
            return str(cand)
    found = shutil.which(name)
    if found:
        return found
    exe_name = name if name.lower().endswith(".exe") else f"{name}.exe"
    for folder in _FFMPEG_CANDIDATES:
        cand = Path(folder) / exe_name
        if cand.is_file():
            return str(cand)
    raise FileNotFoundError(f"Could not locate executable '{name}'. Set tools.{name} in config.")


def resolve_lama_model(configured: str = "") -> str | None:
    """Resolve the LaMa ONNX model path if present on disk."""
    candidates: list[Path] = []
    if os.environ.get("LAMA_MODEL_PATH"):
        candidates.append(Path(os.environ["LAMA_MODEL_PATH"]))
    if configured:
        p = Path(configured)
        candidates.append(p if p.is_absolute() else PROJECT_ROOT / p)
    candidates.append(PROJECT_ROOT / "models" / "lama_fp32.onnx")
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


def load_config(config_path: str | Path | None = None) -> dict[str, Any]:
    """Load default config merged with optional custom YAML config."""
    with open(DEFAULT_CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    if config_path:
        with open(config_path, "r", encoding="utf-8") as f:
            custom = yaml.safe_load(f) or {}
        cfg = _deep_merge(cfg, custom)

    tools = cfg.setdefault("tools", {})
    tools["ffmpeg_resolved"] = resolve_executable("ffmpeg", tools.get("ffmpeg", ""))
    tools["ffprobe_resolved"] = resolve_executable("ffprobe", tools.get("ffprobe", ""))
    tools["lama_model_resolved"] = resolve_lama_model(tools.get("lama_model", ""))
    return cfg
