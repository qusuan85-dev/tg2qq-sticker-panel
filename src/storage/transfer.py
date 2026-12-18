import shutil
from .library import _INDEX_LOCK, _MEDIA_DIR, _THUMB_DIR, _child_of

def transfer_one(store, name, item, destination):
    """先将图片复制到唯一的新路径，目标元数据落盘后再更新源分类。"""
    import secrets
    from dataclasses import replace
    with _INDEX_LOCK:
        src = store.load_pack(name)
        if not src or destination == name:
            raise ValueError('请重新选择分类')
        found = [x for x in src.items if x.index == item.index and
                 x.file_unique_id == item.file_unique_id and x.media_file == item.media_file]
        if len(found) != 1:
            raise ValueError('分类内容已更改，请刷新后重试')
        current = found[0]
        media = store.media_path(src,current)
        thumb = store.thumb_path(src,current)
        if not media:
            raise ValueError('原图不存在')
        if destination:
            dest = store.load_pack(destination)
            if not dest and destination == 'local_inbox':
                dest = store.ensure_pack(destination,'待整理',source='custom')
            if not dest or not dest.is_editable:
                raise ValueError('目标分类不可编辑')
            if any((current.file_unique_id and t.file_unique_id == current.file_unique_id) or
                   (current.md5 and t.md5 == current.md5) for t in dest.items):
                raise ValueError('目标分类已有该表情')
            uid = secrets.token_hex(12)
            new = replace(current,index=len(dest.items)+1,
                          media_file=f'{_MEDIA_DIR}/{uid}{media.suffix}',
                          thumb_file=f'{_THUMB_DIR}/{uid}.png' if thumb else '')
            created = []
            try:
                for path, rel in ((media,new.media_file),(thumb,new.thumb_file)):
                    if not path:
                        continue
                    target = _child_of(store.pack_dir(dest.name),rel,store.root)
                    if not target:
                        raise ValueError('目标路径无效')
                    target.parent.mkdir(parents=True,exist_ok=True)
                    with path.open('rb') as r, target.open('xb') as w:
                        created.append(target)
                        shutil.copyfileobj(r,w)
                dest.items.append(new)
                dest.touch()
                store.save_pack(dest)
            except Exception:
                for path in created:
                    path.unlink(missing_ok=True)
                raise
        if src.is_editable:
            src.items.remove(current)
            src.resort()
            src.touch()
            store.save_pack(src)
            for path in (media,thumb):
                if path and path.parent.parent == store.pack_dir(name) and not any(
                        path.relative_to(store.pack_dir(name)).as_posix() in (i.media_file,i.thumb_file)
                        for i in src.items):
                    path.unlink(missing_ok=True)
        elif not destination:
            raise ValueError('只读套图不能删除单张表情')
