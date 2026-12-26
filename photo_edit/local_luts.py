"""Camera RAW 的个人色表库。文件内容、显示名称和 ID 在同一事务中保存。"""
from collections import Counter
from contextlib import closing
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import unicodedata

from app_common.superviewer_user_options import get_user_state_dir


LOCAL_LABEL_PREFIX = "本地 · "


def library_path():
    directory = os.environ.get("SUPERVIEWER_LUT_LIBRARY_DIR")
    root = Path(directory).expanduser().absolute() if directory else Path(get_user_state_dir()) / "LUTs"
    return root / "library.sqlite3"


def local_lut_labels():
    path = library_path()
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='luts'").fetchone():
            return {}
        rows = db.execute("SELECT id, name FROM luts ORDER BY rowid").fetchall()
    counts = Counter(name.casefold() for _, name in rows)
    labels = {}
    for key, name in rows:
        suffix = f" ({key[6:14]})" if counts[name.casefold()] > 1 else ""
        labels[key] = f"{LOCAL_LABEL_PREFIX}{name}{suffix}"
    return labels


def local_lut_titles(keys):
    """从原始 CUBE 头读取标题，显示名可改，内容 ID 和标题不随之变化。"""
    return dict(_titles(library_path(), frozenset(keys))) if keys else {}


@lru_cache(maxsize=4)
def _titles(path, keys):
    if not path.is_file():
        return ()
    titles = []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        for row, key in db.execute("SELECT rowid, id FROM luts"):
            if key not in keys:
                continue
            # 只读取文件头。列表刷新不解码整张色表，旧版 Python 仍可使用 SQLite 的截取函数。
            if hasattr(db, "blobopen"):
                with db.blobopen("luts", "data", row, readonly=True) as blob:
                    head = blob.read(512)
            else:
                head, = db.execute("SELECT substr(data, 1, 512) FROM luts WHERE rowid=?", (row,)).fetchone()
            for line in head.decode("utf-8-sig", errors="replace").splitlines():
                match = re.fullmatch(r'TITLE\s+"([^"]+)"', line.strip())
                if match:
                    titles.append((key, match[1]))
                    break
    return tuple(titles)


def read_local_lut(key):
    path = library_path()
    if not re.fullmatch(r"local-[0-9a-f]{64}", key) or not path.is_file():
        raise ValueError(f"找不到本地 LUT：{key}")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT data FROM luts WHERE id = ?", (key,)).fetchone()
    if row is None:
        raise ValueError(f"找不到本地 LUT：{key}")
    data, = row
    if hashlib.sha256(data).hexdigest() != key[6:]:
        raise ValueError("本地 LUT 内容校验失败，请重新导入原文件")
    return data


def update_local_lut(key, name):
    """重命名只改显示文字，预设引用的 SHA-256 不变。显式传入 None 才删除。"""
    path = library_path()
    if not re.fullmatch(r"local-[0-9a-f]{64}", key) or not path.is_file():
        raise ValueError("只能管理已导入的个人 LUT")
    with closing(sqlite3.connect(path, timeout=.25)) as db, db:
        if name is None:
            query = db.execute("DELETE FROM luts WHERE id=?", (key,))
        else:
            name = unicodedata.normalize("NFC", name.strip())
            if not name or not name.isprintable() or len(name) > 80:
                raise ValueError("名称须为 1 到 80 个可显示字符")
            query = db.execute("UPDATE luts SET name=? WHERE id=?", (name, key))
        if query.rowcount != 1:
            raise ValueError("当前个人 LUT 已不存在，请重新导入")


def import_local_lut(filename):
    from .assets import read_lut_bytes
    from .brand_luts import validate_brand_lut

    source = Path(filename)
    if source.suffix.lower() != ".cube":
        raise ValueError("请选择 .cube 格式的 LUT")
    data = read_lut_bytes(source)
    # 先验证实际渲染使用的色表和参数容量，通过后才发布到个人库。
    validate_brand_lut(source.name, data)
    key = "local-" + hashlib.sha256(data).hexdigest()
    printable = "".join(char if char.isprintable() else " " for char in source.stem)
    name = unicodedata.normalize("NFC", printable.strip()) or "LUT"
    path = library_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS luts (id TEXT PRIMARY KEY, name TEXT NOT NULL, data BLOB NOT NULL)")
        # 相同文件沿用首次导入的名称；重新导入也可以修复损坏的副本。
        db.execute("INSERT INTO luts VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET data=excluded.data "
                   "WHERE luts.data != excluded.data", (key, name, data))
    return key
