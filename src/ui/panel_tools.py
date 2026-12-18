"""Panel tools for the Windows sticker library."""
from pathlib import Path
from PySide6.QtCore import Qt, QTimer, QEvent, QSize
from PySide6.QtGui import QCursor, QMovie, QPixmap, QGuiApplication, QDesktopServices
from PySide6.QtCore import QUrl
from PySide6.QtWidgets import (QDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMenu, QMessageBox, QToolButton, QVBoxLayout, QApplication)
from .. import config
from ..win32 import clipboard
from .capture_controller import CaptureController, build_sources_from_paths

STAR = '__favorites__'
RECENT = '__recent__'


def key(pack, item):
    return (pack.name, item.file_unique_id or item.md5 or item.media_file)


class PanelTools:
    def init_tools(self, row):
        self._favorites_path = self._store.root.parent / 'favorites.json'
        raw = config.read_json(self._favorites_path, [])
        self._stars = [tuple(x) for x in (raw if isinstance(raw, list) else [])
                       if isinstance(x, list) and len(x) == 2 and all(isinstance(v, str) for v in x)]
        self._visible = {}
        self._busy_menu = False
        self._dragging = False
        self._hover_tile = None
        self._zoom_timer = QTimer(self)
        self._zoom_timer.setSingleShot(True)
        self._zoom_timer.timeout.connect(self.zoom)
        self._popup = QLabel(self, Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint |
                             Qt.WindowType.WindowTransparentForInput | Qt.WindowType.WindowDoesNotAcceptFocus)
        self._popup.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self._popup.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._popup.setStyleSheet('background:#22263B;border:1px solid #67668C;border-radius:16px;')
        self._zoom_movie = None
        self.setAcceptDrops(True)
        self._search.setPlaceholderText('搜索表情 · 拖入图片收图')
        self._collector = CaptureController(self._config, self._store, self)
        self._collector.captured.connect(self.captured)
        self._collector.failed.connect(lambda msg: self._set_status(msg, 'error'))
        for label, slot in [('★ 收藏',lambda: self._select_pack(STAR)),('全部分类',self.categories)]:
            b = QToolButton(self._card)
            b.setText(label)
            b.setFixedHeight(27)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setStyleSheet('QToolButton {color:#D2D6F4;background:#262C43;border:1px solid #393F57;border-radius:8px;padding:0 9px} QToolButton:hover{background:#3C4166} QToolButton:checked{color:#FFDD8D;background:#423851}')
            b.clicked.connect(slot)
            if label.startswith('★'):
                self._star_button = b
                b.setCheckable(True)
            row.addWidget(b)

    def favorites(self):
        lookup = {key(p,i):(p,i) for p in self._packs for i in p.items}
        return [lookup[k] for k in self._stars if k in lookup]

    def star(self, pack, item):
        k = key(pack,item)
        stars = list(self._stars)
        if k in stars:
            stars.remove(k)
        else:
            stars.insert(0,k)
        config.atomic_write_json(self._favorites_path,stars)
        self._stars = stars
        if self._current_pack_name == STAR:
            self._render_current()
        self._set_status('已加入收藏' if k in stars else '已取消收藏','ok')

    def choose(self, caption, choices):
        self.dismiss()
        dlg = QDialog(self)
        dlg.setWindowTitle(caption)
        dlg.resize(360,420)
        lay = QVBoxLayout(dlg)
        search = QLineEdit()
        search.setPlaceholderText('搜索分类名称')
        lay.addWidget(search)
        view = QListWidget()
        view.setStyleSheet('QListWidget{background:#161A2B;border:0} QListWidget::item{padding:10px;border-radius:7px} QListWidget::item:hover{background:#272C44} QListWidget::item:selected{background:#403963}')
        lay.addWidget(view)
        for name,label,count in choices:
            it = QListWidgetItem(f'{label}    ·    {count} 张')
            it.setData(Qt.ItemDataRole.UserRole,name)
            view.addItem(it)
        def filter_items(text):
            first = None
            for i in range(view.count()):
                it = view.item(i)
                it.setHidden(text.casefold() not in (it.text()+' '+it.data(Qt.ItemDataRole.UserRole)).casefold())
                if first is None and not it.isHidden():
                    first = it
            view.setCurrentItem(first)
        filter_items('')
        search.textChanged.connect(filter_items)
        search.returnPressed.connect(dlg.accept)
        view.itemClicked.connect(dlg.accept)
        view.itemActivated.connect(dlg.accept)
        search.setFocus()
        previous = self._busy_menu
        self._busy_menu = True
        try:
            if dlg.exec() and view.currentItem() and not view.currentItem().isHidden():
                return view.currentItem().data(Qt.ItemDataRole.UserRole)
        finally:
            self._busy_menu = previous
            dlg.deleteLater()

    def categories(self):
        from ..storage.library import recent_items
        picked = self.choose('全部分类',[(STAR,'★ 我的收藏',len(self.favorites())),
            (RECENT,'最近使用',len(recent_items(self._store)))] +
            [(p.name,p.title or p.name,len(p.items)) for p in self._packs])
        if picked:
            self._select_pack(picked)

    def decorate(self, tile):
        tile.setToolTip('')
        tile.installEventFilter(self)
        button = QToolButton(tile)
        button.setText('⋯')
        button.setFixedSize(24,22)
        button.move(tile.width()-25,1)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.setStyleSheet('background:#353854;color:white;border:1px solid #8483AB;border-radius:7px;padding:0')
        button.hide()
        tile.tools_button = button
        button.clicked.connect(lambda: self.manage(tile.pack,tile.item))

    def hover(self, tile, event):
        kind = event.type()
        if kind == QEvent.Type.Enter:
            self.dismiss()
            tile.tools_button.show()
            self._hover_tile = tile
            self._zoom_timer.start(480)
        elif kind in (QEvent.Type.Leave,QEvent.Type.Hide,QEvent.Type.MouseButtonPress):
            if kind != QEvent.Type.MouseButtonPress:
                tile.tools_button.hide()
            if tile is self._hover_tile:
                self.dismiss()

    def dismiss(self):
        self._zoom_timer.stop()
        self._hover_tile = None
        self._popup.hide()
        self._popup.clear()
        if self._zoom_movie:
            self._zoom_movie.stop()
            self._zoom_movie.deleteLater()
            self._zoom_movie = None

    def zoom(self):
        t = self._hover_tile
        if not t or not t.isVisible() or not t.underMouse() or self._busy_menu or self._dragging:
            return
        path = self._store.media_path(t.pack,t.item)
        if not path:
            return
        pix = QPixmap(str(path))
        if pix.isNull():
            return
        size = pix.size().scaled(220,220,Qt.AspectRatioMode.KeepAspectRatio)
        self._popup.setFixedSize(size + QSize(24,24))
        self._popup.setPixmap(pix.scaled(size,Qt.AspectRatioMode.KeepAspectRatio,Qt.TransformationMode.SmoothTransformation))
        if path.suffix.lower()=='.gif':
            movie = QMovie(str(path))
            if movie.isValid():
                self._zoom_movie = movie
                movie.setScaledSize(size)
                self._popup.setMovie(movie)
                movie.start()
        pt = t.mapToGlobal(t.rect().center())
        screen = t.screen().availableGeometry()
        x = pt.x()+52
        if x+self._popup.width()>screen.right():
            x = pt.x()-52-self._popup.width()
        y = min(pt.y()-self._popup.height()//2,screen.bottom()-self._popup.height())
        self._popup.move(max(screen.left(),x),max(screen.top(),y))
        self._popup.show()

    def manage(self, pack, item):
        self.dismiss()
        menu = QMenu(self)
        fav = menu.addAction('取消收藏' if key(pack,item) in self._stars else '★  加入收藏')
        copy = menu.addAction('复制图片文件')
        view = menu.addAction('查看原图')
        move = menu.addAction('移动到分类…' if pack.is_editable else '复制到本地分类…')
        menu.addSeparator()
        delete = menu.addAction('删除这张表情…')
        delete.setEnabled(pack.is_editable)
        self._busy_menu = True
        try:
            action = menu.exec(QCursor.pos())
            if not action:
                return
            if action == fav:
                self.star(pack,item)
                return
            path = self._store.media_path(pack,item)
            if not path:
                raise ValueError('原图不存在')
            if action == copy:
                clipboard.write_files([path])
                self._set_status('已复制图片文件','ok')
            elif action == view:
                if path.suffix.lower() in ('.jpg','.jpeg','.png','.gif','.webp','.bmp'):
                    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
            elif action == move:
                dest = self.choose('移动到分类',[(p.name,p.title or p.name,len(p.items))
                    for p in self._packs if p.name != pack.name and p.is_editable] + ([( 'local_inbox','待整理',0)] if pack.name!='local_inbox' and not any(p.name=='local_inbox' for p in self._packs) else []))
                if dest:
                    self.transfer(pack,item,dest)
            elif action == delete:
                opts = QMessageBox.StandardButton
                if QMessageBox.question(self,'删除表情','从原分类永久删除这张表情？仅移出收藏请选择“取消收藏”。',
                                        opts.Yes|opts.Cancel,opts.Cancel)==opts.Yes:
                    self.transfer(pack,item,None)
        except Exception as exc:
            self._set_status(str(exc),'error')
        finally:
            self._busy_menu = False
            menu.deleteLater()

    def transfer(self, pack, item, dest):
        from ..storage.transfer import transfer_one
        transfer_one(self._store,pack.name,item,dest)
        k = key(pack,item)
        if pack.is_editable and k in self._stars:
            pos = self._stars.index(k)
            self._stars.pop(pos)
            if dest:
                self._stars.insert(pos,(dest,k[1]))
            config.atomic_write_json(self._favorites_path,self._stars)
        self.refresh()
        self._set_status('已复制到本地' if not pack.is_editable else '已移动' if dest else '已删除','ok')

    def dragEnterEvent(self,event):
        mime = event.mimeData()
        if mime.hasImage() or any(u.isLocalFile() for u in mime.urls()):
            self.dismiss()
            self._dragging = True
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            self._set_status('松开以收图到待整理','ok')

    def dragLeaveEvent(self,event):
        self._dragging = False
        self._update_heading()
        event.accept()

    def dropEvent(self,event):
        self._dragging = False
        mime = event.mimeData()
        paths = [Path(u.toLocalFile()) for u in mime.urls() if u.isLocalFile()]
        sources = build_sources_from_paths([p for p in paths if p.is_file()])
        inbox = self._config.default_inbox_pack or 'local_inbox'
        self._collector.set_config(self._config)
        if sources:
            self._collector._dispatch_files(sources,inbox,pack_title='待整理')
        elif mime.hasImage():
            img = mime.imageData()
            if isinstance(img,QPixmap):
                img = img.toImage()
            if img is None or img.isNull():
                return
            self._collector._dispatch_image(img,inbox)
        else:
            self._set_status('请拖入支持的图片文件','warn')
            return
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        self._set_status('正在收图…','ok')

    def captured(self,outcome):
        if outcome.added:
            self.refresh()
            self._select_pack(outcome.pack_name)
        self._set_status(outcome.summary(),'ok')
