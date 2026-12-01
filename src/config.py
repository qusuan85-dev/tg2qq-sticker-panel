"""应用配置读写与路径解析（便携模式）。

便携模式规则（规格书 §4）
------------------------
程序目录下存在 ``portable.flag`` 时，所有数据放在 ``程序目录/data/``，
用户可以整目录拷贝走做备份；标记文件缺失时退回到 ``%LOCALAPPDATA%/TG2QQ_StickerPanel/``。
**默认就带 portable.flag**，所以开箱即为便携模式。

同时兼容两种运行形态：

* 源码运行：程序目录 = 项目根目录（``main.py`` 所在处）；
* PyInstaller ``--onedir`` 打包后：程序目录 = ``.exe`` 所在目录。
  这里刻意**不用** ``sys._MEIPASS``（那是 ``--onefile`` 的临时解压目录，每次运行都会变，
  数据放进去等于丢失），只用 ``sys.executable`` 的父目录。

写盘策略
--------
配置是**小文件 + 高频读写**（设置页拖滑块就保存一次）。为保证半路崩溃/断电不会
留下半截 JSON，统一走 :func:`atomic_write_text`：写临时文件 → ``os.replace`` 原子替换。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Optional

from .models import AppConfig

__all__ = [
    "APP_NAME",
    "PORTABLE_FLAG",
    "atomic_write_json",
    "atomic_write_text",
    "config_path",
    "data_dir",
    "ensure_data_dirs",
    "is_frozen",
    "is_portable",
    "load_config",
    "load_recents",
    "packs_dir",
    "program_dir",
    "recents_path",
    "save_config",
    "save_recents",
]

#: 应用名（同时用作 %LOCALAPPDATA% 下的目录名与单实例互斥量前缀）
APP_NAME = "TG2QQ_StickerPanel"

#: 便携模式标记文件名（存在即启用便携模式）
PORTABLE_FLAG = "portable.flag"

#: 最近使用记录最多保存条数（规格书 §4）
MAX_RECENT_ITEMS = 40

_TMP_SUFFIX = ".tmp"


# --------------------------------------------------------------------------- #
# 路径解析
# --------------------------------------------------------------------------- #


def is_frozen() -> bool:
    """是否运行在 PyInstaller 打包后的可执行文件里。"""
    return bool(getattr(sys, "frozen", False))


def program_dir() -> Path:
    """程序所在目录（决定便携模式数据位置）。

    - 打包后：``.exe`` 的父目录（对 ``--onedir`` 而言就是解压后的程序文件夹）；
    - 源码运行：本包上一级（即包含 ``main.py`` 的项目根目录）。
    """
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _fallback_data_dir() -> Path:
    """非便携模式下的数据目录：``%LOCALAPPDATA%/TG2QQ_StickerPanel``。"""
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if not base:
        base = str(Path.home() / "AppData" / "Local")
    return Path(base) / APP_NAME


def is_portable() -> bool:
    """是否启用便携模式（程序目录下存在 ``portable.flag``）。"""
    return (program_dir() / PORTABLE_FLAG).is_file()


def data_dir() -> Path:
    """数据根目录（``data/``），存在性不保证，需要落盘前先调 :func:`ensure_data_dirs`。"""
    if is_portable():
        return program_dir() / "data"
    return _fallback_data_dir()


def config_path() -> Path:
    """``config.json`` 的完整路径。"""
    return data_dir() / "config.json"


def recents_path() -> Path:
    """``recents.json`` 的完整路径。"""
    return data_dir() / "recents.json"


def packs_dir() -> Path:
    """``packs/`` 目录（每个套图一个子目录）。"""
    return data_dir() / "packs"


def ensure_data_dirs() -> Path:
    """创建数据目录骨架并返回数据根目录（幂等）。"""
    root = data_dir()
    for path in (root, packs_dir()):
        path.mkdir(parents=True, exist_ok=True)
    return root


def resources_dir() -> Path:
    """``resources/`` 目录（含 ``bin/ffmpeg.exe`` 与图标）。

    打包后 PyInstaller 会把 ``--add-data`` 的资源放到 ``_MEIPASS``；
    ``--onedir`` 时它与 exe 同级，这里做一次存在性优先的顺序查找。
    """
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "resources")
    candidates.append(program_dir() / "resources")
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return program_dir() / "resources"


# --------------------------------------------------------------------------- #
# 原子写盘
# --------------------------------------------------------------------------- #


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """原子写入文本文件：先写同目录临时文件再 ``os.replace``。

    同目录放置临时文件是必需的 —— ``os.replace`` 只能保证同一卷内的原子性，
    跨卷（如临时目录在另一个分区）会退化成"先删后写"，反而更不安全。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=_TMP_SUFFIX
    )
    try:
        with os.fdopen(descriptor, "w", encoding=encoding, newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except BaseException:
        # 任何失败都不能留下临时文件污染 data/ 目录
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, payload: Any, *, indent: int = 2) -> None:
    """原子写入 JSON（``ensure_ascii=False`` 让中文标题保持可读）。"""
    text = json.dumps(payload, ensure_ascii=False, indent=indent) + "\n"
    atomic_write_text(path, text)


def read_json(path: Path, default: Any = None) -> Any:
    """读取 JSON；文件不存在或内容损坏时返回 ``default``（不让坏文件拖垮启动）。

    损坏的文件会被重命名为 ``xxx.json.corrupt`` 保底，方便用户/我们事后排查，
    同时避免下一次写入时把用户唯一的数据源悄悄覆盖掉。
    """
    path = Path(path)
    if not path.is_file():
        return default
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (json.JSONDecodeError, UnicodeDecodeError, OSError):
        try:
            shutil.move(str(path), str(path.with_suffix(path.suffix + ".corrupt")))
        except OSError:
            pass
        return default


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #


def load_config() -> AppConfig:
    """读取 ``config.json``；不存在或损坏时返回默认配置（不抛异常）。"""
    raw = read_json(config_path(), default=None)
    if raw is None:
        return AppConfig.default()
    return AppConfig.from_dict(raw if isinstance(raw, dict) else {})


def save_config(config: AppConfig) -> Path:
    """原子写入 ``config.json``，返回写入路径。"""
    ensure_data_dirs()
    payload = config.to_dict()
    target = config_path()
    atomic_write_json(target, payload)
    return target


# --------------------------------------------------------------------------- #
# 最近使用
# --------------------------------------------------------------------------- #


def load_recents() -> list[dict[str, str]]:
    """读取最近使用记录（最多 40 条，每条形如 ``{"pack": ..., "file": ...}``）。

    返回的列表保持磁盘顺序（最新在前）；任何非法元素都会被过滤掉，
    避免 UI 层拿到脏数据。
    """
    raw = read_json(recents_path(), default=None)
    if not isinstance(raw, list):
        return []
    cleaned: list[dict[str, str]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        pack = entry.get("pack")
        file = entry.get("file")
        if not pack or not file:
            continue
        cleaned.append({"pack": str(pack), "file": str(file)})
        if len(cleaned) >= MAX_RECENT_ITEMS:
            break
    return cleaned


def save_recents(entries: list[dict[str, str]]) -> Path:
    """原子写入最近使用记录（自动截断到 :data:`MAX_RECENT_ITEMS` 条）。"""
    ensure_data_dirs()
    trimmed = [
        {"pack": str(entry.get("pack", "")), "file": str(entry.get("file", ""))}
        for entry in entries
        if entry.get("pack") and entry.get("file")
    ][:MAX_RECENT_ITEMS]
    target = recents_path()
    atomic_write_json(target, trimmed)
    return target


def push_recent(pack: str, file: str) -> list[dict[str, str]]:
    """把一次发送推到最近使用最前面（同项去重）并落盘，返回新列表。"""
    entries = load_recents()
    entries = [entry for entry in entries if not (entry["pack"] == pack and entry["file"] == file)]
    entries.insert(0, {"pack": str(pack), "file": str(file)})
    save_recents(entries)
    return entries[:MAX_RECENT_ITEMS]


def describe_paths() -> dict[str, str]:
    """返回关键路径摘要，供 CLI 自检与问题排查打印。"""
    return {
        "frozen": "是" if is_frozen() else "否",
        "portable": "是" if is_portable() else "否",
        "program_dir": str(program_dir()),
        "data_dir": str(data_dir()),
        "config": str(config_path()),
        "recents": str(recents_path()),
        "packs": str(packs_dir()),
        "resources": str(resources_dir()),
    }


def ensure_portable_flag() -> Optional[Path]:
    """确保程序目录存在 ``portable.flag``；创建成功返回其路径，失败返回 ``None``。"""
    flag = program_dir() / PORTABLE_FLAG
    if flag.is_file():
        return flag
    try:
        flag.write_text("portable mode: data/ lives next to the program\n", encoding="utf-8")
        return flag
    except OSError:
        return None
