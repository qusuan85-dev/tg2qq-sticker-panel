"""V3 自检：PC 局域网同步 HTTP 服务（鉴权 / manifest / 文件下载 / 路径穿越防护）。"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
from PIL import Image  # noqa: E402

from src.core.converter import ConversionSettings  # noqa: E402
from src.core.qq_importer import StickerImporter, build_sources_from_paths  # noqa: E402
from src.core.sync_server import SyncServer  # noqa: E402
from src.core.vault import VaultExporter  # noqa: E402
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


def noise_png(path: Path, size=(160, 160)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.frombytes("RGBA", size, os.urandom(size[0] * size[1] * 4)).save(path)


def main():
    print("=" * 70)
    print("V3 局域网同步服务自检")
    print("=" * 70)
    tmp = Path(tempfile.mkdtemp(prefix="syncsrv_test_"))
    server = None
    try:
        store = PackStore(tmp / "packs")
        src = tmp / "src"; noise_png(src / "a.png", (200, 200))
        importer = StickerImporter(store, ConversionSettings())
        importer.import_sources(build_sources_from_paths([str(src / "a.png")]), "pack_a",
                                pack_title="分组A", source="local_folder")
        vault = tmp / "vault"
        VaultExporter(store, vault, device_id="win-test-01").export()
        manifest = json.loads((vault / "manifest.json").read_text(encoding="utf-8"))
        pack = manifest["packs"][0]; item = pack["items"][0]

        server = SyncServer(vault, token="testtoken123", host="127.0.0.1")
        url, token = server.start()
        base = f"http://127.0.0.1:{server.bound_port}"
        client = httpx.Client(trust_env=False, timeout=10, follow_redirects=True)
        print("\n[1] 鉴权")
        r = client.get(f"{base}/api/sync/manifest")
        check("无 token → 401", r.status_code == 401, str(r.status_code))
        r = client.get(f"{base}/api/sync/manifest", headers={"X-Sync-Token": "wrong"})
        check("错误 token → 401", r.status_code == 401, str(r.status_code))
        r = client.get(f"{base}/api/sync/manifest", headers={"X-Sync-Token": token})
        check("正确 token → 200", r.status_code == 200, str(r.status_code))

        print("\n[2] manifest 内容一致")
        got = r.json()
        check("schema=1", got.get("schema_version") == 1)
        check("packs=1", len(got.get("packs", [])) == 1)
        check("device_id 一致", got.get("device_id") == "win-test-01")

        print("\n[3] 文件下载（media / thumb）")
        media_path = f"/api/sync/file/{pack['id']}/media/{item['md5']}.{item['media_ext']}"
        thumb_path = f"/api/sync/file/{pack['id']}/thumb/{item['md5']}.{item['thumb_ext']}"
        r = client.get(base + media_path, headers={"X-Sync-Token": token})
        check("media 200", r.status_code == 200, str(r.status_code))
        check("media 字节数与 manifest 一致", len(r.content) == item["size_bytes"],
              f"{len(r.content)} vs {item['size_bytes']}")
        check("media Content-Type 正确", r.headers.get("Content-Type", "").startswith("image/"),
              r.headers.get("Content-Type"))
        r = client.get(base + thumb_path, headers={"X-Sync-Token": token})
        check("thumb 200", r.status_code == 200, str(r.status_code))

        print("\n[4] 路径穿越 / 未知接口")
        r = client.get(f"{base}/api/sync/file/{pack['id']}/media/..%2f..%2fmanifest.json",
                       headers={"X-Sync-Token": token})
        check("穿越被拒绝(400/404)", r.status_code in (400, 404), str(r.status_code))
        r = client.get(f"{base}/api/sync/file/../manifest/x.png", headers={"X-Sync-Token": token})
        check("非法 pack 被拒绝", r.status_code in (400, 404), str(r.status_code))
        r = client.get(f"{base}/api/nope", headers={"X-Sync-Token": token})
        check("未知接口 404", r.status_code == 404, str(r.status_code))
        client.close()

    except Exception:
        global FAIL
        FAIL += 1
        traceback.print_exc()
    finally:
        if server is not None:
            server.stop()
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + "=" * 70)
    print(f"结果：通过 {PASS} 项，失败 {FAIL} 项")
    print("=" * 70)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
