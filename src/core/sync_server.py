"""PC 端局域网只读同步服务（StickerVault HTTP Server）。

对应《PC + 安卓通用数据协议》第一部分 §3：
* ``GET /api/sync/manifest``（Header ``X-Sync-Token``）→ 返回最新 ``manifest.json``；
* ``GET /api/sync/file/{pack_id}/{kind}/{filename}``（``kind`` = ``thumb`` / ``media``）→ 流式返回文件；
* token 每次启动随机生成，写进二维码；缺失/错误一律 401。

安全
----
* 只读（GET/HEAD），不接受写入；
* **路径穿越防护**：pack_id / filename 做严格白名单校验，最终路径必须 resolve 在
  ``vault/packs/<pack_id>/<kind>/`` 之内；
* 只监听局域网，不对外暴露（用户自行在防火墙放行）。
"""

from __future__ import annotations

import hmac
import os
import re
import secrets
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlparse

__all__ = ["SyncServer", "lan_ip"]

_PACK_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_FILE_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_KINDS = {"thumb", "media"}

_CONTENT_TYPES = {
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
}


def lan_ip() -> str:
    """尽力探测本机局域网 IPv4（对外连接一个地址看路由出口）；失败回落 127.0.0.1。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


class _Handler(BaseHTTPRequestHandler):
    server_version = "StickerVaultSync/1.0"

    # 从 ThreadingHTTPServer 注入
    vault_dir: Path = Path(".")
    token: str = ""

    def log_message(self, *args):  # 静音访问日志（避免污染 GUI 控制台）
        pass

    # -- 鉴权 -- #
    def _auth_ok(self) -> bool:
        provided = self.headers.get("X-Sync-Token") or ""
        if not provided:
            # 兼容 ?token= 查询参数
            query = urlparse(self.path).query
            for part in query.split("&"):
                if part.startswith("token="):
                    provided = part[len("token="):]
                    break
        return bool(self.token) and hmac.compare_digest(provided, self.token)

    def _send_json(self, code: int, payload: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(payload)

    def _send_err(self, code: int, message: str) -> None:
        import json

        self._send_json(code, json.dumps({"ok": False, "error": message}, ensure_ascii=False).encode("utf-8"))

    # -- 路由 -- #
    def do_HEAD(self):  # noqa: N802
        self.do_GET(head_only=True)

    def do_GET(self, head_only: bool = False):  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)

        if not self._auth_ok():
            self._send_err(401, "无效或缺失 X-Sync-Token")
            return

        if path == "/api/sync/manifest":
            self._serve_manifest(head_only)
            return

        if path.startswith("/api/sync/file/"):
            self._serve_file(path, head_only)
            return

        self._send_err(404, "未知接口")

    def _serve_manifest(self, head_only: bool) -> None:
        manifest = self.vault_dir / "manifest.json"
        if not manifest.is_file():
            self._send_err(404, "manifest.json 尚未生成，请在 PC 端点「重新导出」")
            return
        try:
            data = manifest.read_bytes()
        except OSError:
            self._send_err(500, "读取 manifest 失败")
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head_only:
            self.wfile.write(data)

    def _serve_file(self, path: str, head_only: bool) -> None:
        parts = path[len("/api/sync/file/"):].split("/")
        if len(parts) != 3:
            self._send_err(400, "文件路径格式应为 /api/sync/file/<pack>/<kind>/<filename>")
            return
        pack_id, kind, filename = parts
        if not _PACK_RE.match(pack_id) or kind not in _KINDS or not _FILE_RE.match(filename):
            self._send_err(400, "非法的 pack/kind/filename")
            return
        base = (self.vault_dir / "packs" / pack_id / kind)
        target = base / filename
        try:
            resolved = target.resolve()
            resolved.relative_to(base.resolve())
        except (OSError, ValueError):
            self._send_err(400, "非法的文件路径")
            return
        if not resolved.is_file():
            self._send_err(404, "文件不存在")
            return
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        ctype = _CONTENT_TYPES.get(ext, "application/octet-stream")
        try:
            size = resolved.stat().st_size
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            if head_only:
                return
            with open(resolved, "rb") as handle:
                while True:
                    chunk = handle.read(1 << 16)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except OSError:
            return


class SyncServer:
    """封装一个可 start/stop 的线程化 HTTP 服务。"""

    def __init__(self, vault_dir: Path, *, token: Optional[str] = None,
                 host: str = "0.0.0.0", port: int = 0) -> None:
        self.vault_dir = Path(vault_dir)
        self.token = token or secrets.token_hex(4)   # 8 位十六进制
        self.host = host
        self.port = port
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def bound_port(self) -> int:
        return self._httpd.server_address[1] if self._httpd is not None else self.port

    def url(self) -> str:
        return f"http://{lan_ip()}:{self.bound_port}"

    def payload(self) -> dict:
        """二维码内容：``{"url", "token", "version"}``。"""
        return {"url": self.url(), "token": self.token, "version": 1}

    def start(self) -> tuple[str, str]:
        """启动服务，返回 ``(url, token)``。幂等：已运行则直接返回。"""
        if self.running:
            return self.url(), self.token
        handler = type("_VaultHandler", (_Handler,), {
            "vault_dir": self.vault_dir,
            "token": self.token,
        })
        httpd = ThreadingHTTPServer((self.host, self.port), handler)
        httpd.daemon_threads = True
        self._httpd = httpd
        self._thread = threading.Thread(target=httpd.serve_forever, name="vault-sync-http", daemon=True)
        self._thread.start()
        return self.url(), self.token

    def stop(self) -> None:
        httpd = self._httpd
        self._httpd = None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:  # noqa: BLE001
                pass
            try:
                httpd.server_close()
            except Exception:  # noqa: BLE001
                pass
        self._thread = None
