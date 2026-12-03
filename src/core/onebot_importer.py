"""OneBot 11 HTTP 接口客户端：精准拉取 QQ 云端收藏表情（NapCat / LLOneBot / SnowLuma）。

设计约束（对应 V2.2 规格书 §二）
------------------------------
* **强制直连**：所有请求 ``proxy=None`` 且 ``trust_env=False``，绝不复用 Telegram 代理。
* **不阻塞 UI**：本模块是同步实现，供 UI 放进 ``QThreadPool`` 工作线程调用。
* **不依赖 URL 后缀**：下载字节后写临时文件，复用现有**魔数识别**判断真实格式。
* **失败不中断**：单张链接失效只计 ``failed``，整体流程继续；完成时汇总 成功/重复/失效。
* 返回 :class:`SourceFile` 列表，直接复用现有 ``StickerImporter.import_sources`` 与
  预览勾选弹窗、全局 MD5 去重索引。
"""

from __future__ import annotations

import os
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional
from concurrent.futures import ThreadPoolExecutor, as_completed

import httpx
from PIL import Image

from .qq_importer import SourceFile, md5_of_bytes, sniff_magic

__all__ = [
    "OneBotClient",
    "OneBotConn",
    "OneBotError",
    "OneBotFetchResult",
]

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36 TG2QQ"
)

_UNSUPPORTED_HINT = (
    "当前 OneBot 协议端不支持 fetch_custom_face 接口，"
    "请确认使用 NapCat / LLOneBot 等支持该扩展接口的版本"
)


class OneBotError(RuntimeError):
    """带中文提示与分类的 OneBot 调用异常。"""

    def __init__(self, message: str, *, kind: str = "unknown") -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind


@dataclass
class OneBotConn:
    """``get_login_info`` 的连接测试结果。"""

    ok: bool
    nickname: str = ""
    user_id: str = ""
    error: str = ""

    def summary(self) -> str:
        if self.ok:
            return f"已连接：{self.nickname or '(无昵称)'} ({self.user_id})"
        return self.error or "连接失败"


@dataclass
class OneBotFetchResult:
    """一次「拉取 + 下载」的结果。"""

    sources: list[SourceFile] = field(default_factory=list)
    total: int = 0          # 接口返回的 URL 总数
    downloaded: int = 0     # 成功下载且格式可识别
    failed: int = 0         # 下载失败 / HTTP 非 200
    invalid: int = 0        # 下载成功但格式无法识别
    temp_dir: Optional[Path] = None

    def summary(self) -> str:
        return f"下载成功 {self.downloaded} 张 / 失效 {self.failed} 张 / 无法识别 {self.invalid} 张"


def _normalize_base_url(url: str) -> str:
    """去掉尾部斜杠，保证拼接 ``/get_login_info`` 正确。"""
    text = (url or "").strip() or "http://127.0.0.1:3000"
    if not text.lower().startswith(("http://", "https://")):
        text = "http://" + text
    return text.rstrip("/")


def _extract_url(item) -> str:
    """从字符串或字典元素里提取 URL（依次尝试 url / file / src）。"""
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, dict):
        for key in ("url", "file", "src"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


class OneBotClient:
    """OneBot 11 HTTP 客户端（同步，供后台线程调用）。"""

    def __init__(
        self,
        base_url: str,
        access_token: str = "",
        *,
        connect_timeout: float = 5.0,
        fetch_timeout: float = 15.0,
        image_timeout: float = 15.0,
        max_workers: int = 6,
    ) -> None:
        self.base_url = _normalize_base_url(base_url)
        self.access_token = (access_token or "").strip()
        self.connect_timeout = connect_timeout
        self.fetch_timeout = fetch_timeout
        self.image_timeout = image_timeout
        self.max_workers = max(1, min(int(max_workers), 16))

    # ------------------------------------------------------------------ #
    # 内部：构造客户端
    # ------------------------------------------------------------------ #
    def _api_client(self, timeout: float) -> httpx.Client:
        headers = {"Accept": "application/json"}
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        # 强制直连：proxy=None + trust_env=False
        return httpx.Client(proxy=None, trust_env=False, timeout=timeout, headers=headers)

    def _image_client(self) -> httpx.Client:
        return httpx.Client(
            proxy=None, trust_env=False, timeout=self.image_timeout,
            headers={"User-Agent": _USER_AGENT}, follow_redirects=True,
        )

    def _post(self, path: str, payload: dict, timeout: float) -> httpx.Response:
        url = f"{self.base_url}{path}"
        with self._api_client(timeout) as client:
            return client.post(url, json=payload)

    @staticmethod
    def _decode_json(resp: httpx.Response) -> dict:
        try:
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise OneBotError("OneBot 返回的内容不是合法 JSON", kind="bad_response") from exc
        if not isinstance(data, dict):
            raise OneBotError("OneBot 返回结构异常（不是对象）", kind="bad_response")
        return data

    @staticmethod
    def _is_ok(data: dict) -> bool:
        return data.get("status") == "ok" or int(data.get("retcode", -1) or 0) == 0

    # ------------------------------------------------------------------ #
    # 连通性测试
    # ------------------------------------------------------------------ #
    def test_connection(self) -> OneBotConn:
        """调用 ``get_login_info`` 验证连通性与 Token，返回昵称与 QQ 号。"""
        try:
            resp = self._post("/get_login_info", {}, self.connect_timeout)
        except httpx.ConnectError:
            return OneBotConn(False, error="无法连接 OneBot HTTP 服务（连接被拒绝）。"
                              "请确认 NapCat / LLOneBot 已开启 OneBot 11 HTTP Server 且地址端口正确")
        except httpx.TimeoutException:
            return OneBotConn(False, error="连接 OneBot 超时，请确认协议端已启动且地址正确")
        except httpx.HTTPError as exc:
            return OneBotConn(False, error=f"连接 OneBot 失败：{type(exc).__name__}")

        if resp.status_code in (401, 403):
            return OneBotConn(False, error="Token 错误（401/403），请检查 Access Token")
        if resp.status_code == 404:
            return OneBotConn(False, error="未找到 /get_login_info 接口，请确认是 OneBot 11 HTTP 服务")
        try:
            data = self._decode_json(resp)
        except OneBotError as exc:
            return OneBotConn(False, error=exc.message)
        if not self._is_ok(data):
            return OneBotConn(False, error=f"接口返回失败：retcode={data.get('retcode')}")
        payload = data.get("data") or {}
        return OneBotConn(
            True,
            nickname=str(payload.get("nickname") or ""),
            user_id=str(payload.get("user_id") or ""),
        )

    # ------------------------------------------------------------------ #
    # 拉取收藏 URL 列表
    # ------------------------------------------------------------------ #
    def fetch_custom_face_urls(self, count: int = 500) -> list[str]:
        """调用 ``fetch_custom_face`` 返回去重后的图片 URL 列表（保持原始顺序）。"""
        count = max(1, min(int(count), 2000))
        try:
            resp = self._post("/fetch_custom_face", {"count": count}, self.fetch_timeout)
        except httpx.ConnectError as exc:
            raise OneBotError("无法连接 OneBot HTTP 服务（连接被拒绝）", kind="connect_refused") from exc
        except httpx.TimeoutException as exc:
            raise OneBotError("拉取云端收藏超时（15 秒）", kind="timeout") from exc
        except httpx.HTTPError as exc:
            raise OneBotError(f"拉取失败：{type(exc).__name__}", kind="http_error") from exc

        if resp.status_code == 404:
            raise OneBotError(_UNSUPPORTED_HINT, kind="unsupported")
        if resp.status_code in (401, 403):
            raise OneBotError("Token 错误（401/403），请检查 Access Token", kind="token")
        data = self._decode_json(resp)
        retcode = int(data.get("retcode", 0) or 0)
        if retcode != 0 or data.get("status") == "failed":
            raise OneBotError(_UNSUPPORTED_HINT, kind="unsupported")

        raw = data.get("data")
        # 兼容个别实现把列表包在对象里
        if isinstance(raw, dict):
            for key in ("list", "urls", "faces", "data"):
                if isinstance(raw.get(key), list):
                    raw = raw[key]
                    break
        if not isinstance(raw, list):
            return []

        urls: list[str] = []
        seen: set[str] = set()
        for item in raw:
            url = _extract_url(item)
            if not url or url in seen:
                continue
            seen.add(url)
            urls.append(url)
        return urls

    # ------------------------------------------------------------------ #
    # 下载 + 落地为 SourceFile
    # ------------------------------------------------------------------ #
    def _download_one(self, index: int, url: str, temp_dir: Path) -> tuple[str, Optional[SourceFile]]:
        """下载单张（失败自动重试 1 次）。

        :returns: ``("ok", SourceFile)`` / ``("invalid", None)``（下载成功但格式无法识别）/
            ``("failed", None)``（HTTP 非 200 / 网络异常）。
        """
        for _attempt in range(2):
            try:
                with self._image_client() as client:
                    resp = client.get(url)
                if resp.status_code != 200 or not resp.content:
                    raise OneBotError(f"HTTP {resp.status_code}", kind="download")
                data = resp.content
                tmp_path = temp_dir / f"{index:04d}.img"
                tmp_path.write_bytes(data)
                magic = sniff_magic(tmp_path)
                if magic == "unknown":
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
                    return ("invalid", None)
                try:
                    with Image.open(tmp_path) as img:
                        width, height = int(img.size[0]), int(img.size[1])
                        frames = int(getattr(img, "n_frames", 1) or 1)
                except (OSError, ValueError):
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
                    return ("invalid", None)
                is_animated = magic == "webp_anim" or (magic == "gif" and frames > 1)
                return ("ok", SourceFile(
                    path=tmp_path, magic=magic, size=len(data), md5=md5_of_bytes(data),
                    width=width, height=height, is_animated=is_animated,
                    mtime=time.time(), rel_path=url,
                ))
            except Exception:  # noqa: BLE001 - 网络/HTTP 失败重试一次
                continue
        return ("failed", None)

    def fetch_and_download(
        self,
        count: int = 500,
        *,
        progress: Optional[Callable[[int, int, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> OneBotFetchResult:
        """拉取 URL 列表并并发下载，返回 :class:`OneBotFetchResult`（临时文件保留）。"""
        if progress:
            progress(0, 0, "正在从 OneBot 拉取云端收藏列表…")
        urls = self.fetch_custom_face_urls(count)
        total = len(urls)
        result = OneBotFetchResult(total=total)

        temp_dir = Path(tempfile.mkdtemp(prefix="onebot_faces_"))
        result.temp_dir = temp_dir
        if total == 0:
            if progress:
                progress(0, 0, "接口返回 0 张云端收藏")
            return result

        results: dict[int, SourceFile] = {}
        done = 0
        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            future_map = {}
            for index, url in enumerate(urls):
                if cancel_event is not None and cancel_event.is_set():
                    result.failed += total - index
                    break
                future_map[executor.submit(self._download_one, index, url, temp_dir)] = index
            for future in as_completed(future_map):
                index = future_map[future]
                done += 1
                try:
                    kind, sf = future.result()
                except Exception:  # noqa: BLE001
                    kind, sf = "failed", None
                if kind == "ok" and sf is not None:
                    results[index] = sf
                    result.downloaded += 1
                elif kind == "invalid":
                    result.invalid += 1
                else:
                    result.failed += 1
                if progress:
                    progress(done, total, f"下载中 {done}/{total}")

        result.sources = [results[i] for i in sorted(results)]
        if progress:
            progress(total, total, "下载完成：" + result.summary())
        return result
