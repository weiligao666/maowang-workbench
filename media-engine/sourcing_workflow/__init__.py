"""Automated batch video sourcing, quality inspection, and smart slicing workflow."""

from .config import (
    BILIFETCH_ROOT,
    CACHE_DIR,
    DATA_DIR,
    DEFAULT_MASTER_XLSX,
    DURATION_BUCKETS,
    OUTPUT_DIR,
    PREVIEW_DIR,
    PROJECT_ROOT,
    WATERMARK_WORKFLOW_ROOT,
)

__all__ = [
    "PROJECT_ROOT",
    "BILIFETCH_ROOT",
    "WATERMARK_WORKFLOW_ROOT",
    "DATA_DIR",
    "CACHE_DIR",
    "PREVIEW_DIR",
    "OUTPUT_DIR",
    "DEFAULT_MASTER_XLSX",
    "DURATION_BUCKETS",
]
