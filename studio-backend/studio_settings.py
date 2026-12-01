#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
studio_settings.py
Persistent, portable API & model settings for Demon Studio Canvas.
Supports Gemini (native + custom relay URL, including gemini-omni-1.2-flash),
OpenAI-compatible LLM/Image endpoints (Qwen DashScope / DeepSeek / OneAPI),
and default video/QC parameters. Never stores keys in C: drive.
"""
from __future__ import annotations

import copy
import json
import os
import pathlib
import tempfile
from typing import Any

from runtime_env import WORKFLOW_DIR, load_local_dotenv

load_local_dotenv()


def get_studio_data_dir() -> pathlib.Path:
    env_dir = (os.environ.get("STUDIO_DATA_DIR") or "").strip()
    base = pathlib.Path(env_dir) if env_dir else (WORKFLOW_DIR / "studio_data")
    base.mkdir(parents=True, exist_ok=True)
    return base


def get_settings_path() -> pathlib.Path:
    return get_studio_data_dir() / "studio_settings.json"


DEFAULT_SETTINGS: dict[str, Any] = {
    "provider": "gemini",  # "gemini" | "openai_compat"
    "gemini": {
        "api_key": "",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "llm_model": "gemini-3.8-flash",
        "image_model": "gemini-3.1-flash-image",
        "video_model": "gemini-omni-1.2-flash",
        "qc_model": "gemini-3.8-flash",
    },
    "openai_compat": {
        "api_key": "",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "llm_model": "qwen-plus",
        "image_model": "",
    },
    "defaults": {
        "aspect_ratio": "16:9",
        "resolution": "720P",
        "video_backend": "gemini-omni",  # "gemini-omni" | "kenburns"
        "shot_seconds": 5,
        "enable_qc": True,
        "qc_threshold": 75,
        "three_view_sheet": True,
        "default_voice": "zh-CN-YunxiNeural",
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        elif v is not None:
            out[k] = v
    return out


def mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "*" * len(s)
    return f"{s[:4]}••••{s[-4:]}"


def load_settings(resolve_env_fallback: bool = True) -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_SETTINGS)
    p = get_settings_path()
    if p.is_file():
        try:
            saved = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                cfg = _deep_merge(cfg, saved)
        except Exception:
            pass
    if resolve_env_fallback:
        if not cfg["gemini"]["api_key"]:
            env_gk = (os.environ.get("GEMINI_API_KEY") or "").strip()
            if env_gk:
                cfg["gemini"]["api_key"] = env_gk
        if not cfg["openai_compat"]["api_key"]:
            env_qk = (os.environ.get("QWEN_API_KEY") or os.environ.get("DASHSCOPE_API_KEY") or os.environ.get("OPENAI_API_KEY") or "").strip()
            if env_qk:
                cfg["openai_compat"]["api_key"] = env_qk
    return cfg


def load_public_settings() -> dict[str, Any]:
    """Return settings safe for frontend display (keys masked + has_key flags)."""
    cfg = load_settings(resolve_env_fallback=True)
    pub = copy.deepcopy(cfg)
    gk = cfg["gemini"]["api_key"]
    ok = cfg["openai_compat"]["api_key"]
    pub["gemini"]["has_key"] = bool(gk)
    pub["gemini"]["api_key_masked"] = mask_secret(gk)
    pub["gemini"]["api_key"] = ""
    pub["openai_compat"]["has_key"] = bool(ok)
    pub["openai_compat"]["api_key_masked"] = mask_secret(ok)
    pub["openai_compat"]["api_key"] = ""
    return pub


def save_settings(patch: dict[str, Any]) -> dict[str, Any]:
    """Merge settings update while preserving existing API keys if blank/masked."""
    current = load_settings(resolve_env_fallback=False)
    incoming = copy.deepcopy(patch or {})

    for sec in ("gemini", "openai_compat"):
        if isinstance(incoming.get(sec), dict):
            sub = incoming[sec]
            raw_key = sub.get("api_key")
            clear_key = bool(sub.pop("clear_key", False))
            if clear_key:
                sub["api_key"] = ""
            elif raw_key is None or str(raw_key).strip() == "" or "••••" in str(raw_key):
                sub.pop("api_key", None)
            else:
                sub["api_key"] = str(raw_key).strip()
            sub.pop("has_key", None)
            sub.pop("api_key_masked", None)

    merged = _deep_merge(current, incoming)
    # Normalize URLs
    for sec in ("gemini", "openai_compat"):
        u = (merged[sec].get("base_url") or "").strip().rstrip("/")
        merged[sec]["base_url"] = u or DEFAULT_SETTINGS[sec]["base_url"]

    dst = get_settings_path()
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".settings_", suffix=".tmp", dir=str(dst.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(merged, f, ensure_ascii=False, indent=2)
        os.replace(tmp_name, dst)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return load_public_settings()
