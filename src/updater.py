"""Windows portable release updater. Only replace the executable and its runtime."""
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile

import httpx
from PySide6.QtCore import QObject, Signal, QTimer, Slot
from PySide6.QtWidgets import QApplication, QMessageBox
from src import config

VERSION = '3.3.2'
REPO = 'qusuan85-dev/tg2qq-sticker-panel'
API = 'https://api.github.com/repos/' + REPO + '/releases'
EXE = 'TG2QQ_StickerPanel.exe'
PREFIX = '.tg2qq-update-'
LIMIT = 350 * 1024**2


def latest(releases):
    best = tuple(map(int, VERSION.split('.')))
    found = None
    for rel in releases:
        tag = rel.get('tag_name', '')
        if rel.get('draft') or rel.get('prerelease') or not re.fullmatch(r'v\d+\.\d+(?:\.\d+)?', tag):
            continue
        number = tuple(map(int, tag[1:].split('.')))
        if number <= best:
            continue
        name = f'TG2QQ-Aurora-{tag}-Windows-x64.zip'
        url = f'https://github.com/{REPO}/releases/download/{tag}/{name}'
        for asset in rel.get('assets', []):
            if asset.get('browser_download_url') == url and asset.get('state') == 'uploaded':
                best = number
                found = tag, url, asset.get('digest') or '', asset['size']
    return found


def unpack(archive, stage):
    with zipfile.ZipFile(archive) as z:
        if sum(i.file_size for i in z.infolist()) > 4 * LIMIT:
            raise ValueError('解压体积过大')
        for item in z.infolist():
            parts = item.filename.split('/')
            if item.is_dir() or parts[0] != 'TG2QQ_StickerPanel':
                continue
            parts = parts[1:]
            if parts != [EXE] and parts[:1] != ['_internal']:
                continue
            if any(not p or p.endswith((' ', '.')) or ':' in p or '\\' in p
                   or Path(p).is_reserved() for p in parts):
                raise ValueError('更新包路径异常')
            target = stage.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(item) as source, target.open('xb') as dest:
                shutil.copyfileobj(source, dest)
    if not (stage / EXE).is_file() or not (stage / '_internal/base_library.zip').is_file():
        raise ValueError('缺少程序或运行库')


def download(info, root):
    tag, url, digest, size = info
    if not re.fullmatch('sha256:[0-9a-f]{64}', digest) or not 0 < size <= LIMIT:
        raise ValueError('缺少有效的 SHA-256 或文件大小异常')
    stage = Path(tempfile.mkdtemp(prefix=PREFIX, dir=root))
    try:
        archive = stage / 'release.zip'
        checksum = hashlib.sha256()
        with httpx.stream('GET', url, follow_redirects=True, timeout=45) as resp:
            resp.raise_for_status()
            if resp.url.scheme != 'https':
                raise ValueError('下载连接异常')
            with archive.open('xb') as out:
                for chunk in resp.iter_bytes(262144):
                    if out.tell() + len(chunk) > size:
                        raise ValueError('文件超出预期大小')
                    checksum.update(chunk)
                    out.write(chunk)
        if archive.stat().st_size != size or 'sha256:' + checksum.hexdigest() != digest:
            raise ValueError('更新包校验失败')
        unpack(archive, stage)
        archive.unlink()
        return stage
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def launch(exe, *args):
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT='1')
    return subprocess.Popen([str(exe), *args], cwd=exe.parent, env=env)


def replace(stage, name, start):
    root = stage.parent
    backup = stage / 'previous'
    backup.mkdir()
    incoming = stage / 'incoming'
    incoming.mkdir()
    shutil.copytree(stage / '_internal', incoming / '_internal')
    shutil.copy2(stage / EXE, incoming / name)
    moved = []
    try:
        for part in (name, '_internal'):
            (root / part).rename(backup / part)
            moved.append(part)
            (incoming / part).rename(root / part)
        start(root / name)
    except Exception:
        for part in reversed(moved):
            if (root / part).exists():
                (root / part).rename(incoming / part)
            (backup / part).rename(root / part)
        raise


def finish():
    # Run from the verified, unpacked copy, never from the files being replaced.
    stage = Path(sys.executable).resolve().parent
    name = sys.argv[2]
    if not stage.name.startswith(PREFIX) or not re.fullmatch(r'TG2QQ_[A-Za-z0-9_.-]+\.exe', name):
        return 1
    import ctypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = kernel.OpenProcess(0x100000, False, int(sys.argv[3]))
    if handle:
        try:
            if kernel.WaitForSingleObject(ctypes.c_void_p(handle), 60000) != 0:
                return 1
        finally:
            kernel.CloseHandle(ctypes.c_void_p(handle))
    try:
        replace(stage, name, lambda exe: launch(exe, '--updated', stage.name))
    except Exception as exc:
        ctypes.windll.user32.MessageBoxW(None, '更新失败，请重新打开程序。\n' + str(exc), 'TG2QQ', 16)
        return 1
    return 0


class Updater(QObject):
    done = Signal(object, str)

    def __init__(self, tray):
        super().__init__(tray)
        self.tray = tray
        self.busy = False
        self.done.connect(self.completed)
        menu = tray.contextMenu()
        anchor = menu.actions()[-1]
        from PySide6.QtGui import QAction
        self.action = QAction('检查更新…  v' + VERSION, menu)
        self.auto = QAction('启动时检查更新', menu)
        self.auto.setCheckable(True)
        self.flag = config.data_dir() / 'disable_auto_update.flag'
        self.auto.setChecked(not self.flag.exists())
        self.auto.triggered.connect(self.toggle)
        self.action.triggered.connect(lambda: self.begin(True))
        menu.insertAction(anchor, self.action)
        menu.insertAction(anchor, self.auto)
        menu.insertSeparator(anchor)
        if len(sys.argv) == 3 and sys.argv[1] == '--updated':
            token = sys.argv[2]
            if re.fullmatch(PREFIX + r'[a-z0-9_]{8}', token):
                stage = config.program_dir() / token
                if stage.resolve().parent == config.program_dir() and (stage / 'previous').is_dir():
                    QTimer.singleShot(5000, lambda: threading.Thread(
                        target=shutil.rmtree, args=(stage, True), daemon=True).start())
            tray.notify('更新完成', '当前版本 v' + VERSION)
        else:
            QTimer.singleShot(10000, lambda: self.auto.isChecked() and self.begin(False))

    def toggle(self, enabled):
        try:
            if enabled:
                self.flag.unlink(missing_ok=True)
            else:
                self.flag.touch()
        except OSError:
            self.auto.setChecked(not enabled)
            self.tray.notify('保存失败', '请检查数据目录权限')

    def begin(self, manual, info=None):
        if self.busy:
            return
        self.busy = True
        self.manual = manual
        self.action.setEnabled(False)
        self.action.setText('正在下载更新…' if info else '正在检查更新…')

        def work():
            try:
                if info:
                    result = download(info, config.program_dir())
                else:
                    response = httpx.get(API, timeout=12)
                    response.raise_for_status()
                    result = latest(response.json())
            except Exception as exc:
                self.done.emit(None, str(exc)[:240])
            else:
                self.done.emit(result, '')
        threading.Thread(target=work, daemon=True).start()

    @Slot(object, str)
    def completed(self, result, error):
        self.busy = False
        self.action.setEnabled(True)
        self.action.setText('检查更新…  v' + VERSION)
        if error or result is None:
            if self.manual:
                self.tray.notify('检查或下载失败' if error else '已是最新版本', error or 'v' + VERSION)
            return
        buttons = QMessageBox.StandardButton
        if isinstance(result, Path):
            if QMessageBox.question(None, '安装更新', '校验通过。请确认导入和同步已完成。现在退出并安装？',
                                    buttons.Yes | buttons.Cancel, buttons.Cancel) != buttons.Yes:
                shutil.rmtree(result, ignore_errors=True)
                return
            try:
                launch(result / EXE, '--finish-update', Path(sys.executable).name, str(os.getpid()))
            except OSError as exc:
                self.tray.notify('安装失败', str(exc))
                return
            QApplication.quit()
            return
        if not re.fullmatch(r'TG2QQ_[A-Za-z0-9_.-]+\.exe', Path(sys.executable).name):
            self.tray.notify('发现新版本 ' + result[0], '请在 GitHub Releases 手动更新')
            return
        if QMessageBox.question(None, '发现新版本', f'当前 v{VERSION}，可更新至 {result[0]}。\n下载并校验 Windows 便携包？',
                                buttons.Yes | buttons.No, buttons.No) == buttons.Yes:
            self.begin(True, result)
