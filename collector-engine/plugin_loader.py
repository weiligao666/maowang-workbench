#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
plugin_loader.py — 魔王工作台 · 通用外部插件加载器（平台无关）

设计目标：
  1. 公开仓只提供「插槽」，不内置任何具体平台实现；
  2. 插件以独立目录形式放在 `resources/plugins/<id>/`（打包后）或 `plugins/<id>/`（开发态），
     不进入 app.asar，不进 git；
  3. 插件通过 `plugin.json` 声明元数据，通过 `PROVIDER` 字典（或 `register(registry)` 函数）
     暴露能力，主服务只认统一契约，不认识任何平台名字。

插件目录结构：
  plugins/<id>/
    plugin.json      # 元数据（id / name / version / entry / enabled / capabilities）
    provider.py      # 实现 PROVIDER = {...}
    ...              # 私有资源、编译后的 .pyd 等

plugin.json 示例：
  {
    "id": "example",
    "name": "示例平台",
    "version": "0.1.0",
    "entry": "provider.py",
    "enabled": true,
    "capabilities": ["resolve", "episodes", "stream", "download"]
  }

PROVIDER 契约（全部可选，按 capabilities 声明）：
  PROVIDER = {
    "id": "example",
    "name": "示例平台",
    "version": "0.1.0",
    "handlers": {
      "resolve":  fn(text: str) -> dict,          # 分享口令/链接 → 元数据
      "episodes": fn(drama_id: str) -> list[dict],# 剧集清单
      "stream":   fn(vid: str) -> dict,           # 取直链 → {url, headers, kind}
      "download": fn(payload: dict) -> dict,      # 自行下载（可选，不实现则回落到 ffmpeg）
    }
  }

  也支持模块级函数 `def register(registry)`，在其中调用 registry.register({...})。

安全说明：
  - 只从本地磁盘加载，不联网、不自动下载；
  - 插件以当前进程权限运行，等同本机代码，请只放置可信插件；
  - 单个插件加载失败不会影响主服务，失败原因记录在 registry.errors 里。
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import sys
import traceback
from typing import Any, Callable, Iterable

PLUGIN_API_VERSION = 1
MANIFEST_NAME = "plugin.json"

# 能力名 → 中文说明（前端展示用）
CAPABILITY_LABELS: dict[str, str] = {
    "resolve": "口令解析",
    "episodes": "剧集清单",
    "stream": "直链提取",
    "download": "自定义下载",
}


def candidate_dirs(base: pathlib.Path | None = None) -> list[pathlib.Path]:
    """按优先级返回可能存放插件的目录（去重、保持顺序）。"""
    base = pathlib.Path(base) if base else pathlib.Path(__file__).resolve().parent.parent
    dirs: list[pathlib.Path] = []

    env_dir = (os.environ.get("MAOWANG_PLUGIN_DIR") or "").strip()
    if env_dir:
        dirs.append(pathlib.Path(env_dir))

    dirs.append(base / "plugins")
    dirs.append(base / "private" / "plugins")

    try:
        exe_dir = pathlib.Path(sys.executable).resolve().parent
        dirs.append(exe_dir / "plugins")
    except OSError:
        pass

    dirs.append(pathlib.Path.cwd() / "plugins")

    seen: set[str] = set()
    out: list[pathlib.Path] = []
    for d in dirs:
        try:
            key = str(d.resolve()).lower()
        except OSError:
            key = str(d).lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(d)
    return out


class PluginRegistry:
    """插件注册表：统一持有 provider，向 HTTP 层提供只读视图。"""

    def __init__(self) -> None:
        self.providers: dict[str, dict[str, Any]] = {}
        self.errors: list[dict[str, str]] = []
        self.loaded_dirs: list[str] = []

    # ---------- 注册 ----------
    def register(self, provider: dict[str, Any], source_dir: str = "") -> dict[str, Any]:
        if not isinstance(provider, dict):
            raise TypeError("provider 必须是 dict")
        pid = str(provider.get("id") or "").strip()
        if not pid:
            raise ValueError("provider 缺少 id")
        handlers_raw = provider.get("handlers") or {}
        if not isinstance(handlers_raw, dict):
            raise TypeError("provider.handlers 必须是 dict")
        handlers: dict[str, Callable[..., Any]] = {}
        for name, fn in handlers_raw.items():
            if fn is None:
                continue
            if not callable(fn):
                raise TypeError(f"handler {name} 不可调用")
            handlers[str(name)] = fn
        if not handlers:
            raise ValueError("provider 未提供任何 handler")

        entry = {
            "id": pid,
            "name": str(provider.get("name") or pid),
            "version": str(provider.get("version") or "0"),
            "api_version": int(provider.get("api_version") or PLUGIN_API_VERSION),
            "capabilities": sorted(handlers.keys()),
            "capability_labels": [CAPABILITY_LABELS.get(k, k) for k in sorted(handlers.keys())],
            "dir": source_dir,
            "handlers": handlers,
        }
        self.providers[pid] = entry
        return entry

    # ---------- 查询 ----------
    def get(self, pid: str) -> dict[str, Any] | None:
        return self.providers.get(str(pid or "").strip())

    def public_list(self) -> list[dict[str, Any]]:
        """给前端的清单（不含 handler 函数对象，JSON 可序列化）。"""
        out = []
        for p in self.providers.values():
            out.append({
                "id": p["id"],
                "name": p["name"],
                "version": p["version"],
                "capabilities": p["capabilities"],
                "capability_labels": p["capability_labels"],
            })
        out.sort(key=lambda x: x["id"])
        return out

    def __len__(self) -> int:
        return len(self.providers)

    def __contains__(self, pid: object) -> bool:
        return str(pid) in self.providers


REGISTRY = PluginRegistry()


# ---------------------------------------------------------------------------
# 加载
# ---------------------------------------------------------------------------
def _load_module_from_path(path: pathlib.Path, module_name: str, plugin_root: pathlib.Path | None = None):
    if path.is_dir():
        init = path / "__init__.py"
        if not init.is_file():
            raise FileNotFoundError(f"插件目录缺少 __init__.py: {path}")
        spec = importlib.util.spec_from_file_location(
            module_name, str(init), submodule_search_locations=[str(path)]
        )
    else:
        if not path.is_file():
            raise FileNotFoundError(f"插件入口不存在: {path}")
        spec = importlib.util.spec_from_file_location(module_name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"无法为 {path} 构建 import spec")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    root_str = str((plugin_root or path.parent).resolve())
    added_path = False
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
        added_path = True
    try:
        spec.loader.exec_module(mod)
    finally:
        if added_path and root_str in sys.path:
            sys.path.remove(root_str)
    return mod


def _provider_from_module(mod, manifest: dict[str, Any], source_dir: str) -> dict[str, Any] | None:
    """优先读 PROVIDER，其次调用 register(registry)。"""
    provider = getattr(mod, "PROVIDER", None)
    if isinstance(provider, dict):
        merged = dict(provider)
        merged.setdefault("id", manifest.get("id"))
        merged.setdefault("name", manifest.get("name"))
        merged.setdefault("version", manifest.get("version"))
        return merged

    reg_fn = getattr(mod, "register", None)
    if callable(reg_fn):
        # 让插件自己往注册表里塞，返回 None（已注册）
        reg_fn(REGISTRY)
        return None

    raise AttributeError("插件既没有 PROVIDER 字典，也没有 register(registry) 函数")


def load_plugins(
    base: pathlib.Path | None = None,
    registry: PluginRegistry | None = None,
    logger: Callable[[str], None] | None = None,
    extra_dirs: Iterable[pathlib.Path] | None = None,
) -> PluginRegistry:
    """扫描所有候选目录并加载插件；返回注册表。重复 id 以先加载者为准。"""
    registry = registry or REGISTRY
    log = logger or (lambda msg: print(msg, flush=True))

    dirs = list(extra_dirs or [])
    dirs += candidate_dirs(base)

    for root in dirs:
        try:
            if not root.is_dir():
                continue
        except OSError:
            continue
        try:
            children = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError as exc:
            registry.errors.append({"dir": str(root), "error": f"无法列出目录: {exc}"})
            continue

        for child in children:
            manifest_path = child / MANIFEST_NAME
            if not child.is_dir() or not manifest_path.is_file():
                continue
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except Exception as exc:
                registry.errors.append({"dir": str(child), "error": f"plugin.json 解析失败: {exc}"})
                continue

            if not manifest.get("enabled", True):
                continue

            pid = str(manifest.get("id") or child.name).strip()
            if pid in registry:
                log(f"[plugin] 跳过重复插件 id={pid} ({child})")
                continue

            entry_rel = str(manifest.get("entry") or "provider.py")
            entry_path = (child / entry_rel).resolve()
            try:
                # 防目录穿越：入口必须落在插件目录内
                entry_path.relative_to(child.resolve())
            except ValueError:
                registry.errors.append({"dir": str(child), "error": "entry 越出插件目录，已拒绝"})
                continue

            module_name = f"mw_plugin_{pid.replace('-', '_')}"
            try:
                mod = _load_module_from_path(entry_path, module_name, plugin_root=child)
                provider = _provider_from_module(mod, manifest, str(child))
                if provider is not None:
                    registry.register(provider, source_dir=str(child))
                registry.loaded_dirs.append(str(child))
                log(f"[plugin] 已加载 {pid} v{manifest.get('version', '0')} ← {child.name}")
            except Exception as exc:
                registry.errors.append({
                    "dir": str(child),
                    "error": f"{type(exc).__name__}: {exc}",
                    "traceback": traceback.format_exc(limit=4),
                })
                log(f"[plugin] 加载失败 {pid}: {type(exc).__name__}: {exc}")

    if not len(registry):
        log("[plugin] 未发现外部插件（公开版默认无插件，属正常状态）")
    return registry


def reload_plugins(
    base: pathlib.Path | None = None,
    registry: PluginRegistry | None = None,
    logger: Callable[[str], None] | None = None,
    extra_dirs: Iterable[pathlib.Path] | None = None,
) -> PluginRegistry:
    """清空现有插件缓存并从磁盘动态重扫（支持热更新 provider.py / plugin.json）。"""
    registry = registry or REGISTRY
    old_dirs = [str(pathlib.Path(d).resolve()).lower() for d in registry.loaded_dirs if d]
    for mod_name, mod_obj in list(sys.modules.items()):
        if mod_name.startswith("mw_plugin_"):
            sys.modules.pop(mod_name, None)
            continue
        mod_file = getattr(mod_obj, "__file__", None)
        if mod_file and old_dirs:
            try:
                mf_low = str(pathlib.Path(mod_file).resolve()).lower()
                if any(mf_low.startswith(od) for od in old_dirs):
                    sys.modules.pop(mod_name, None)
            except OSError:
                pass
    importlib.invalidate_caches()
    registry.providers.clear()
    registry.errors.clear()
    registry.loaded_dirs.clear()
    return load_plugins(base=base, registry=registry, logger=logger, extra_dirs=extra_dirs)


def describe(registry: PluginRegistry | None = None, base: pathlib.Path | None = None) -> dict[str, Any]:
    """给 /api/plugin/list 的结构。"""
    registry = registry or REGISTRY
    return {
        "api_version": PLUGIN_API_VERSION,
        "search_dirs": [str(d) for d in candidate_dirs(base)],
        "count": len(registry),
        "plugins": registry.public_list(),
        "errors": registry.errors,
    }
