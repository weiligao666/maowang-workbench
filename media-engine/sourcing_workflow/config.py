"""Configuration and cross-project path wiring for video-sourcing-workflow."""

from __future__ import annotations

import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
CACHE_DIR = PROJECT_ROOT / "cache"
PREVIEW_DIR = PROJECT_ROOT / "previews"
OUTPUT_DIR = PROJECT_ROOT / "exports"
DB_PATH = DATA_DIR / "sourcing.db"

BILIFETCH_ROOT = Path(os.environ.get("BILIFETCH_ROOT") or (PROJECT_ROOT / "web"))
WATERMARK_WORKFLOW_ROOT = Path(os.environ.get("WM_WORKFLOW_ROOT") or PROJECT_ROOT)
DEFAULT_MASTER_XLSX = Path(os.environ.get("SOURCING_MASTER_XLSX") or "")

DURATION_BUCKETS: dict[str, tuple[float, float]] = {
    "4-10s": (4.0, 10.0),
    "10-20s": (10.0, 20.0),
    "20-30s": (20.0, 30.0),
    "30-40s": (30.0, 40.0),
}
BUCKET_ORDER = ("4-10s", "10-20s", "20-30s", "30-40s")

GLOBAL_AI_EXCLUDE_TERMS = (
    "ai生成",
    "aigc",
    "ai绘画",
    "ai动画",
    "ai翻唱",
    "ai换脸",
    "ai视频",
    "数字人",
    "即梦",
    "可灵",
    "keling",
    "sora",
    "runway",
    "midjourney",
    "pika",
    "海螺ai",
)


def ensure_runtime_dirs() -> None:
    """Create all local workspace storage directories on D: drive."""
    for d in (DATA_DIR, CACHE_DIR, PREVIEW_DIR, OUTPUT_DIR):
        d.mkdir(parents=True, exist_ok=True)


def ensure_shared_imports() -> None:
    """Ensure media-engine and watermark-workflow packages are importable."""
    for p in (str(BILIFETCH_ROOT), str(WATERMARK_WORKFLOW_ROOT)):
        if os.path.isdir(p) and p not in sys.path:
            sys.path.insert(0, p)
