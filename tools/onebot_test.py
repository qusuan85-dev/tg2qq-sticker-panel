"""V2.2 第二部分自检：OneBot 11 客户端（用本地 http.server 模拟 NapCat/LLOneBot）。

覆盖：连通性测试 / Token 401 / 连接被拒 / 拉取 URL（字符串+字典+去重）/
并发下载+单张失效不中断 / 魔数识别 / MD5 与库去重 / 不支持的 fetch_custom_face。
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image, ImageDraw  # noqa: E402

from src.core.onebot_importer import OneBotClient, OneBotError  # noqa: E402
from src.core.qq_importer import StickerImporter  # noqa: E402
from src.core.converter import ConversionSettings  # noqa: E402
from src.storage.library import PackStore  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [ок] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


def make_image(n: int) -> bytes:
    buf = io.BytesIO()
    if n % 3 == 0:  # 动图 GIF（按 n 变化，避免多张内容完全相同被 MD5 去重）
        a = Image.new("P", (160, 160), 0)
        ImageDraw.Draw(a).ellipse([5 + n, 5 + n, 155 - n, 155 - n], fill=1 + n % 5)
        b = Image.new("P", (160, 160), 0)
        ImageDraw.Draw(b).rectangle([20 + n, 20 + n, 140 - n, 140 - n], fill=2 + n % 5)
        a.save(buf, format="GIF", save_all=True, append_images=[b], duration=100, loop=0)
    else:
        img = Image.frombytes("RGBA", (160, 160), os.urandom(160 * 160 * 4))
        img.save(buf, format="PNG")
    return buf.getvalue()


class _Handler(BaseHTTPRequestHandler):
    token = "secret"
    mode = "ok"
    base = ""

    def log_message(self, *args):  # 静音
        pass

    def _auth_ok(self):
        if not self.token:
            return True
        return self.headers.get("Authorization") == f"Bearer {self.token}"

    def _send(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        if self.path == "/get_login_info":
            if not self._auth_ok():
                self._send(401, {"status": "failed", "retcode": 401})
                return
            self._send(200, {"status": "ok", "retcode": 0,
                             "data": {"nickname": "Tester", "user_id": 123456789}})
        elif self.path == "/fetch_custom_face":
            if self.mode == "unsupported":
                self._send(404, {"status": "failed", "retcode": 1404})
                return
            if not self._auth_ok():
                self._send(401, {"status": "failed", "retcode": 401})
                return
            data = [f"{self.base}/img/{i}" for i in range(4)]
            data.append({"url": f"{self.base}/img/4"})       # 字典元素
            data.append(f"{self.base}/img/0")                 # 重复 URL
            data.append(f"{self.base}/img/999")               # 失效 URL
            self._send(200, {"status": "ok", "retcode": 0, "data": data})
        else:
            self._send(404, {"status": "failed", "retcode": 404})

    def do_GET(self):
        if self.path.startswith("/img/"):
            try:
                n = int(self.path.rsplit("/", 1)[-1])
            except ValueError:
                self._send(404, {})
                return
            if n == 999:
                self._send(404, {})
                return
            data = make_image(n)
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            self._send(404, {})


class _UnsupportedHandler(_Handler):
    mode = "unsupported"


def _serve(handler_cls):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    handler_cls.base = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, handler_cls.base


def main():
    print("=" * 70)
    print("V2.2 OneBot 客户端自检")
    print("=" * 70)
    tmp = Path(tempfile.mkdtemp(prefix="onebot_test_"))
    server = unsupported = None
    try:
        server, base = _serve(_Handler)
        client = OneBotClient(base, "secret")

        print("\n[1] 连通性测试")
        conn = client.test_connection()
        check("连接成功", conn.ok, conn.error)
        check("昵称=Tester", conn.nickname == "Tester", conn.nickname)
        check("QQ号=123456789", conn.user_id == "123456789", conn.user_id)

        print("\n[2] Token 错误 / 连接被拒")
        bad = OneBotClient(base, "wrong-token").test_connection()
        check("错误 Token 被识别", (not bad.ok) and ("Token" in bad.error or "401" in bad.error), bad.error)
        refused = OneBotClient("http://127.0.0.1:1", "").test_connection()
        check("连接被拒有明确提示", (not refused.ok) and ("连接" in refused.error), refused.error)

        print("\n[3] 拉取 URL 列表（去重/字典元素）")
        urls = client.fetch_custom_face_urls(500)
        check("去重后 6 个 URL（5 有效 + 1 失效）", len(urls) == 6, str(len(urls)))
        check("字典元素 url 已提取", any(u.endswith("/img/4") for u in urls), str(urls))

        print("\n[4] 并发下载 + 单张失效不中断")
        result = client.fetch_and_download(500)
        check("下载成功 5 张", result.downloaded == 5, result.summary())
        check("失效 1 张被记录", result.failed == 1, result.summary())
        anim = sum(1 for s in result.sources if s.is_animated)
        check("含动图（GIF）", anim >= 1, str(anim))
        check("魔数识别出真实格式", all(s.magic in ("png", "gif", "jpg", "webp_static", "webp_anim") for s in result.sources))
        check("临时文件已落地", all(Path(s.path).exists() for s in result.sources))

        print("\n[5] 与库全局 MD5 去重 + 导入")
        store = PackStore(tmp / "packs")
        importer = StickerImporter(store, ConversionSettings())
        outcome = importer.import_sources(result.sources, "qq_cloud", pack_title="QQ 云端收藏", source="onebot")
        check("首次导入 5 张", outcome.added == 5, outcome.summary())
        pack = store.load_pack("qq_cloud")
        check("分组 source=onebot", pack is not None and pack.source == "onebot", pack.source if pack else None)
        idx = store.md5_index()
        existing_keys = {s.md5 for s in result.sources if s.md5 in idx}
        check("再次拉取时 5 张都判定为已存在", len(existing_keys) == 5, str(len(existing_keys)))

        print("\n[6] 不支持 fetch_custom_face 的协议端")
        unsupported, ubase = _serve(_UnsupportedHandler)
        try:
            OneBotClient(ubase, "secret").fetch_custom_face_urls(10)
            check("应抛出 unsupported", False, "未抛异常")
        except OneBotError as exc:
            check("抛出 unsupported 且提示明确", exc.kind == "unsupported" and "fetch_custom_face" in exc.message,
                  f"{exc.kind}: {exc.message}")

    except Exception:
        global FAIL
        FAIL += 1
        traceback.print_exc()
    finally:
        for s in (server, unsupported):
            if s is not None:
                s.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + "=" * 70)
    print(f"结果：通过 {PASS} 项，失败 {FAIL} 项")
    print("=" * 70)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
