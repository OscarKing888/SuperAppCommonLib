"""Accepted local edits survive deferred/failed XMP publication and cache churn."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
import sqlite3
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET

import pytest

from app_common.exif_io.metadata_store import MetadataStore, resource_key
from app_common.exif_io.photo_meta import PhotoMetaDataXMP, PhotoMetaDataReportDB


@pytest.fixture
def store(tmp_path, monkeypatch):
    from app_common.exif_io import metadata_store
    monkeypatch.setenv("SUPERBIRD_METADATA_STORE_DIR", str(tmp_path / "local"))
    monkeypatch.setattr(PhotoMetaDataReportDB, "_row_for", lambda *_: None)
    result = MetadataStore(tmp_path / "store.sqlite3", start_scheduler=False)
    monkeypatch.setattr(metadata_store, "_default", result)
    yield result
    result.close()


def photo(tmp_path, name="白鹭.JPG"):
    result = tmp_path / name
    result.write_bytes(b"original photo")
    return str(result)


def test_missing_snapshot_and_revision_queries_scale_with_batches(store, tmp_path):
    jpg, raw = photo(tmp_path), photo(tmp_path, "白鹭.ARW")
    pending = store.submit_edit(jpg, {"title": "尚未同步"}).result(5)
    store.refresh_scope(str(tmp_path)).result(5)
    paths = [jpg, *(str(tmp_path / f"照片{i}.JPG") for i in range(630)), raw]
    statements = []
    store._call(lambda conn: conn.set_trace_callback(statements.append))
    try:
        records = store.read_many(paths)
        revisions = store.revisions(paths)
    finally:
        store._call(lambda conn: conn.set_trace_callback(None))
    assert set(records) == {jpg, raw}
    for path in (raw, jpg):
        assert records[path]["SourceFile"] == path and records[path]["Title"] == "尚未同步"
        assert revisions[path] == pending.revision
    assert revisions[paths[1]] == 0
    assert len([s for s in statements if s.startswith("SELECT")]) <= 24


def test_read_alias_eviction_keeps_recent_paths_and_durable_edits(store, tmp_path):
    store.max_entries = 2
    first, second, third = (photo(tmp_path, f"{n}.JPG") for n in range(3))
    edit = store.submit_edit(first, {"title": "已提交"}).result(5)
    store.remember_many({second: {"ISO": 100}}).result(5)
    store.remember_many({third: {"ISO": 200}}).result(5)
    aliases = store._call(lambda conn: dict(conn.execute("SELECT path,resource FROM read_aliases")))
    assert set(aliases.values()) == {resource_key(second), resource_key(third)}
    assert store.read_many([first])[first]["Title"] == "已提交"
    assert store.revisions([first])[first] == edit.revision


def test_direct_write_receipt_belongs_to_that_write_not_a_later_edit(store, tmp_path):
    from app_common.exif_io.metadata_store import write_with_published_revision
    path = photo(tmp_path)
    later = []

    class Writer:
        def write(self, path, fields):
            ok = PhotoMetaDataXMP().write(path, fields)
            later.append(store.submit_edit(path, {"title": "随后提交的新鸟名"}).result(3))
            return ok

    revision = write_with_published_revision(Writer(), path, {"title": "识鸟结果"})
    assert revision < later[0].revision == store.current_revision(path)
    assert store.peek(path)["Title"] == "随后提交的新鸟名"


def test_failed_or_unnotified_direct_write_cannot_return_success_revision(store, tmp_path):
    from types import SimpleNamespace
    from app_common.exif_io.metadata_store import write_with_published_revision
    path = photo(tmp_path)
    assert write_with_published_revision(SimpleNamespace(write=lambda *args: False), path, {"title": "失败"}) is None
    with pytest.raises(RuntimeError, match="版本通知"):
        write_with_published_revision(SimpleNamespace(write=lambda *args: True), path, {"title": "未通知"})
    assert store.current_revision(path) == 0


def test_direct_write_notification_completes_after_memory_publication(store, tmp_path, monkeypatch):
    from collections import OrderedDict
    entered, release = threading.Event(), threading.Event()

    class DelayedVersions(OrderedDict):
        def __setitem__(self, key, value):
            entered.set()
            assert release.wait(3)
            super().__setitem__(key, value)

    monkeypatch.setattr(store, "_versions", DelayedVersions())
    path = photo(tmp_path)
    future = store.note_sidecar_write(path)
    try:
        assert entered.wait(3)
        assert not future.done()
    finally:
        release.set()
    revision, _pending = future.result(3)
    assert store.current_revision(path) == revision


def test_commit_is_sql_only_and_reads_pending_before_sidecar(store, tmp_path, monkeypatch):
    path = photo(tmp_path)
    monkeypatch.setattr(PhotoMetaDataXMP, "write", lambda *args: pytest.fail("commit cannot write XML"))
    store.remember_many({path: {"XMP-dc:Title": "旧标题", "ISO": 100}}).result(3)
    receipt = store.submit_edit(path, {"title": "中文新标题", "rating": 4}).result(3)
    assert receipt.before["XMP-dc:Title"] == "旧标题"
    assert receipt.record["Title"] == "中文新标题"
    assert store.peek(path)["rating"] == 4
    assert store.read_many([path])[path]["Title"] == "中文新标题"
    assert store.current_revision(path) == receipt.revision == 1
    assert not Path(path).with_suffix(".xmp").exists()


def test_outbox_survives_restart_refresh_and_cache_eviction(store, tmp_path):
    path = photo(tmp_path)
    store.submit_edit(path, {"title": "断点恢复"}).result(3)
    store.refresh_scope(str(tmp_path)).result(3)
    store.max_entries = 0
    store.remember_many({photo(tmp_path, "other.JPG"): {"ISO": 200}}).result(3)
    database = store.path
    store.close()
    reopened = MetadataStore(database, start_scheduler=False)
    try:
        assert reopened.pending_status([path])[0]["revision"] == 1
        assert reopened.flush_paths([path])
        assert PhotoMetaDataXMP().read(path)["Title"] == "断点恢复"
        assert not reopened.pending_status()
    finally:
        reopened.close()


def test_same_stem_pending_overlay_and_chinese_sync(store, tmp_path):
    raw = photo(tmp_path, "白鹭.ARW")
    jpeg = photo(tmp_path)
    store.remember_many({p: {"Title": "旧鸟名"} for p in (raw, jpeg)}).result(3)
    store.submit_edit(raw, {"title": "池鹭", "description": "中文描述 Ω", "pick": 1}).result(3)
    assert store.read_many([jpeg])[jpeg]["Title"] == "池鹭"
    assert store.flush_paths([jpeg])
    assert PhotoMetaDataXMP().read(jpeg)["Description"] == "中文描述 Ω"
    assert PhotoMetaDataXMP().read(raw)["pick"] == 1


def test_subject_intent_preserves_disk_only_subjects_and_before_snapshot(store, tmp_path):
    path = photo(tmp_path)
    assert PhotoMetaDataXMP().write_subjects(path, ["unknown;literal", "remove", "external"])
    store.remember_many({path: {"XMP-dc:Subject": ["unknown;literal", "remove"]}}, profile="subjects").result(3)
    receipt = store.submit_edit(path, {}, subject_states={"remove": False, "中文标签": True}).result(3)
    assert receipt.before["XMP-dc:Subject"] == ["unknown;literal", "remove"]
    assert receipt.record["XMP-dc:Subject"] == ["unknown;literal", "中文标签"]
    assert store.flush_paths([path])
    assert PhotoMetaDataXMP().read_subjects(path, strict=True) == ["unknown;literal", "external", "中文标签"]
    assert store.peek(path, profile="subjects")["XMP-dc:Subject"] == ["unknown;literal", "external", "中文标签"]
    assert store.peek_revision(path, profile="subjects") > receipt.revision


def test_failed_sync_keeps_edit_and_retry_information(store, tmp_path, monkeypatch):
    path = photo(tmp_path)
    store.submit_edit(path, {"title": "仍须保存"}).result(3)
    original = PhotoMetaDataXMP.write
    monkeypatch.setattr(PhotoMetaDataXMP, "write", lambda *_: False)
    assert not store.flush_paths([path])
    pending = store.pending_status([path])[0]
    assert pending["attempts"] == 1 and pending["error"]
    monkeypatch.setattr(PhotoMetaDataXMP, "write", original)
    assert store.flush_paths([path])
    assert PhotoMetaDataXMP().read(path)["Title"] == "仍须保存"


def _packet_missing_last_bracket():
    return """<?xpacket begin='\ufeff' id='W5M0MpCehiHzreSzNTczkc9d'?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/">
   <dc:title><rdf:Alt><rdf:li xml:lang="x-default">白鹭</rdf:li></rdf:Alt></dc:title>
   <dc:subject><rdf:Bag><rdf:li>旧标签</rdf:li></rdf:Bag></dc:subject>
  </rdf:Description>
  <rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/" xmp:Rating="2"
    xmlns:p="https://superbirdtools.local/xmp/superpicky/1.0/">
   <p:photo_edit>{"name":"原来的配方"}</p:photo_edit>
  </rdf:Description>
  <rdf:Description rdf:about="other.jpg" xmlns:extra="urn:extra" extra:note="保留"/>
 </rdf:RDF>
</x:xmpmeta>
<?xpacket end='w'?""".encode()


@pytest.mark.parametrize("subjects", [False, True])
def test_sync_complete_rdf_missing_only_xpacket_terminator(store, tmp_path, subjects):
    from app_common.exif_io.export_xmp import merge_export_xmp
    path = photo(tmp_path, "白鹭.ARW")
    sidecar = Path(path).with_suffix(".XMP")
    original = _packet_missing_last_bracket()
    sidecar.write_bytes(original)
    metadata = PhotoMetaDataXMP()
    assert metadata.read(path)["Title"] == "白鹭"
    assert metadata.read_json_field(path, "photo_edit") == {"name": "原来的配方"}
    assert "白鹭" in merge_export_xmp(b"", original, source=Path(path)).decode()
    assert sidecar.read_bytes() == original
    store.submit_edit(path, {"XMP-superpicky:shooting_location": "中文拍摄地"},
                      subject_states={"新标签": True} if subjects else None).result(3)
    assert store.flush_paths([path])
    assert not store.pending_status()
    assert Path(path).read_bytes() == b"original photo"
    root = ET.parse(sidecar).getroot()
    assert root.find(".//*[@{urn:extra}note='保留']") is not None
    record = metadata.read(path)
    assert (record["Title"], record["rating"], record["shooting_location"]) == ("白鹭", 2, "中文拍摄地")
    assert metadata.read_json_field(path, "photo_edit") == {"name": "原来的配方"}
    assert metadata.read_subjects(path, strict=True) == (["旧标签", "新标签"] if subjects else ["旧标签"])


def test_xpacket_fix_waits_for_successful_publish(store, tmp_path, monkeypatch):
    path = photo(tmp_path)
    sidecar = Path(path).with_suffix(".xmp")
    original = _packet_missing_last_bracket().replace(b"end='w'", b'end="w"')
    sidecar.write_bytes(original)
    store.submit_edit(path, {"rating": 4}).result(3)
    with monkeypatch.context() as patch:
        patch.setattr(PhotoMetaDataXMP, "_write_tree_atomic", lambda *_: False)
        assert not store.flush_paths([path])
    assert sidecar.read_bytes() == original
    assert store.pending_edits(path)["fields"]["XMP-xmp:Rating"] == 4
    assert store.flush_paths([path])
    assert PhotoMetaDataXMP().read(path)["rating"] == 4


def test_recipe_update_uses_original_bytes_for_conflict_check(store, tmp_path):
    path = photo(tmp_path)
    sidecar = Path(path).with_suffix(".xmp")
    sidecar.write_bytes(_packet_missing_last_bracket())
    metadata = PhotoMetaDataXMP()
    metadata.update_json_field(path, "photo_edit", lambda current: {**current, "rating": 4})
    assert metadata.read_json_field(path, "photo_edit") == {"name": "原来的配方", "rating": 4}
    assert metadata.read(path)["Title"] == "白鹭"


@pytest.mark.parametrize("footer", [b"<?xpacket end='r'?", b"<?xpacket end='w'", b"<?unknown?"])
def test_other_incomplete_footers_remain_untouched(store, tmp_path, footer):
    path = photo(tmp_path)
    sidecar = Path(path).with_suffix(".xmp")
    original = _packet_missing_last_bracket().replace(b"<?xpacket end='w'?", footer)
    sidecar.write_bytes(original)
    with pytest.raises(ET.ParseError):
        PhotoMetaDataXMP().update_json_field(path, "photo_edit", lambda _: {})
    assert sidecar.read_bytes() == original


@pytest.mark.parametrize("subjects", [False, True])
def test_damaged_body_keeps_original_and_edit_until_external_repair(store, tmp_path, subjects):
    path = photo(tmp_path)
    sidecar = Path(path).with_suffix(".xmp")
    packet = _packet_missing_last_bracket()
    damaged = packet.replace(b"</dc:title>", b"")
    sidecar.write_bytes(damaged)
    store.submit_edit(path, {"XMP-superpicky:shooting_location": "杭州"},
                      subject_states={"新标签": True} if subjects else None).result(3)
    for _ in range(2):
        assert not store.flush_paths([path])
    assert sidecar.read_bytes() == damaged
    status, = store.pending_status()
    assert status["attempts"] == 2
    assert "XML" in status["error"] and "行" in status["error"] and sidecar.name in status["error"]
    assert store.pending_edits(path)["fields"]["XMP-superpicky:shooting_location"] == "杭州"
    assert [c["kind"] for c in store.changes_since(0)["changes"]].count("failed") == 1
    sidecar.write_bytes(b"<broken>")
    assert not store.flush_paths([path])
    assert [c["kind"] for c in store.changes_since(0)["changes"]].count("failed") == 2
    sidecar.write_bytes(packet + b">")
    assert store.flush_paths([path])
    assert not store.pending_status()
    record = PhotoMetaDataXMP().read(path)
    assert (record["Title"], record["shooting_location"]) == ("白鹭", "杭州")


def test_new_revision_is_not_acknowledged_by_older_sync(store, tmp_path, monkeypatch):
    path = photo(tmp_path)
    store.submit_edit(path, {"title": "第一版"}).result(3)
    started, release = threading.Event(), threading.Event()
    original = PhotoMetaDataXMP.write
    def slow(self, source, fields):
        started.set()
        assert release.wait(3)
        return original(self, source, fields)
    monkeypatch.setattr(PhotoMetaDataXMP, "write", slow)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(store._sync_one, path)
        assert started.wait(3)
        store.submit_edit(path, {"title": "第二版"}).result(3)
        release.set()
        assert pending.result(3)
    assert store.pending_status([path])[0]["revision"] == 2
    assert store.peek(path)["Title"] == "第二版"
    assert store.flush_paths([path])
    assert PhotoMetaDataXMP().read(path)["Title"] == "第二版"


def test_stale_import_cannot_overwrite_edit_after_sync(store, tmp_path):
    path = photo(tmp_path)
    versions = store.revisions([path])
    store.submit_edit(path, {"title": "新值"}).result(3)
    assert store.flush_paths([path])
    assert store.remember_many({path: {"Title": "过时值"}}, expected_revisions=versions).result(3) == {}
    assert store.read_many([path])[path]["Title"] == "新值"
    current = store.revisions([path])
    store.remember_many({path: {"Title": "外部后来编辑"}}, expected_revisions=current).result(3)
    assert store.read_many([path])[path]["Title"] == "外部后来编辑"


def test_full_profile_is_not_satisfied_by_partial_edit(store, tmp_path):
    path = photo(tmp_path)
    store.submit_edit(path, {"title": "待同步"}).result(3)
    assert store.read_many([path], profile="full") == {}
    assert store.peek(path, profile="full") is None


def test_file_operation_flushes_subtree_and_rejects_edits_across_stores(store, tmp_path):
    path = photo(tmp_path)
    other = MetadataStore(store.path, start_scheduler=False)
    try:
        store.submit_edit(path, {"title": "先同步"}).result(3)
        with store.file_operation([str(tmp_path)]):
            assert not store.pending_status()
            assert PhotoMetaDataXMP().read(path)["Title"] == "先同步"
            with store.file_operation([path]):
                with pytest.raises(RuntimeError, match="未被接受"):
                    other.submit_edit(path, {"rating": 5}).result(3)
            with pytest.raises(RuntimeError):
                with other.file_operation([path]):
                    pytest.fail("must not acquire another process/store guard")
        other.submit_edit(path, {"rating": 5}).result(3)
        assert other.flush_paths([path])
    finally:
        other.close()


def test_failed_flush_prevents_file_operation_and_releases_guard(store, tmp_path, monkeypatch):
    path = photo(tmp_path)
    store.submit_edit(path, {"title": "保留"}).result(3)
    monkeypatch.setattr(PhotoMetaDataXMP, "write", lambda *_: False)
    with pytest.raises(OSError, match="文件操作已停止"):
        with store.file_operation([path]):
            pytest.fail("file mutation must not start")
    assert store.submit_edit(path, {"rating": 3}).result(3).revision == 2


def test_change_feed_and_cache_totals(store, tmp_path):
    path = photo(tmp_path)
    store.remember_many({path: {"ISO": 200}}).result(3)
    store.remember_many({path: {"ISO": 400}}).result(3)
    store.submit_edit(path, {"title": "白鹭"}).result(3)
    changes = store.changes_since(0)
    assert changes["changes"][-1]["kind"] == "edit"
    assert changes["changes"][-1]["resource"] == resource_key(path)
    with sqlite3.connect(store.path) as conn:
        assert conn.execute("SELECT count,bytes FROM snapshot_totals").fetchone() == conn.execute("SELECT count(*),sum(bytes) FROM snapshots").fetchone()


def test_pending_partial_survives_refresh_without_faking_complete_profile(store, tmp_path):
    path = photo(tmp_path)
    store.submit_edit(path, {"title": "新标题"}).result(3)
    store.refresh_scope(str(tmp_path)).result(3)
    assert store.peek(path)["Title"] == "新标题"
    record = store.read_many([path])[path]
    assert record["_metadata_complete"] is False
    assert store.read_many([path], profile="full") == {}
    assert store.read_many([path], signatures={path: (1,)}) == {}


def test_edit_preserves_validated_complete_snapshot_signature(store, tmp_path):
    path = photo(tmp_path)
    signatures = {path: ((1,), None, "full")}
    store.remember_many({path: {"ISO": 800}}, profile="full", signatures=signatures).result(3)
    store.submit_edit(path, {"title": "本地编辑"}).result(3)
    record = store.read_many([path], profile="full", signatures=signatures)[path]
    assert record["Title"] == "本地编辑" and record["ISO"] == 800
    assert record["_metadata_complete"] is True


def test_external_import_changes_feed_only_when_payload_changes(store, tmp_path):
    path = photo(tmp_path)
    store.remember_many({path: {"ISO": 100}}).result(3)
    first = store.changes_since(0)["seq"]
    store.remember_many({path: {"ISO": 100}}).result(3)
    assert store.changes_since(first)["changes"] == []
    store.remember_many({path: {"ISO": 200}}).result(3)
    assert store.changes_since(first)["changes"][0]["kind"] == "import"
    assert store.peek_revision(path) == 1
    last = store.changes_since(first)["seq"]
    store.remember_many({path: {"ISO": 200}}).result(3)
    assert store.changes_since(last)["changes"] == []
    assert store.peek_revision(path) == 1


def test_read_touch_protects_hot_snapshot_from_eviction(store, tmp_path):
    a, b, c = [photo(tmp_path, name + ".JPG") for name in "abc"]
    store.max_entries = 2
    store.remember_many({a: {"ISO": 100}, b: {"ISO": 200}}).result(3)
    store.read_many([a])
    store.remember_many({c: {"ISO": 300}}).result(3)
    assert set(store.read_many([a, b, c])) == {a, c}


def test_derived_read_alias_observes_parent_edit_but_writes_own_sidecar(store, tmp_path):
    parent = photo(tmp_path)
    derived_dir = tmp_path / "Export"
    derived_dir.mkdir()
    derived = photo(derived_dir)
    parent_sidecar = str(Path(parent).with_suffix(".xmp"))
    signatures = {path: ((1,), (parent_sidecar, (2,)), "full") for path in (parent, derived)}
    store.remember_many({path: {"Title": "旧标题"} for path in (parent, derived)}, signatures=signatures).result(3)
    store.submit_edit(parent, {"title": "父侧车新值"}).result(3)
    assert store.read_many([derived])[derived]["Title"] == "父侧车新值"
    assert store.peek(derived)["Title"] == "父侧车新值"
    assert store.revisions([derived], signatures=signatures)[derived] == 1
    store.submit_edit(derived, {"title": "派生图独立新值"}).result(3)
    assert store.flush_paths([parent, derived])
    assert PhotoMetaDataXMP().read(parent)["Title"] == "父侧车新值"
    assert PhotoMetaDataXMP().read(derived)["Title"] == "派生图独立新值"


def test_system_sidecar_lock_excludes_another_process(store, tmp_path):
    from app_common.exif_io.photo_meta import xmp_sidecar_write_lock
    path = photo(tmp_path)
    code = """import sys
from app_common.exif_io.photo_meta import xmp_sidecar_write_lock
with xmp_sidecar_write_lock(sys.argv[1]):
    print('locked', flush=True)
    sys.stdin.readline()
"""
    child = subprocess.Popen([sys.executable, "-c", code, path], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    try:
        assert child.stdout.readline().strip() == "locked"
        lock = xmp_sidecar_write_lock(str(Path(path).with_suffix(".ARW")))
        acquired = lock.acquire(blocking=False)
        if acquired:
            lock.release()
        assert not acquired
    finally:
        child.communicate("release\n", timeout=5)
    assert child.returncode == 0
    with xmp_sidecar_write_lock(path):
        pass


def test_pool_barrier_timeout_preserves_pending_and_ownership(store, tmp_path, monkeypatch):
    path = photo(tmp_path)
    store.submit_edit(path, {"title": "慢侧车"}).result(3)
    started, release = threading.Event(), threading.Event()
    original = PhotoMetaDataXMP.write
    def slow(self, source, fields):
        started.set()
        assert release.wait(3)
        return original(self, source, fields)
    monkeypatch.setattr(PhotoMetaDataXMP, "write", slow)
    class Pool:
        def __init__(self):
            self.executor = ThreadPoolExecutor(max_workers=1)
        def submit_action(self, action, **kwargs):
            return self.executor.submit(action.execute)
        def cancel(self, future):
            future.cancel()
    pool = Pool()
    store.attach_pool(pool)
    try:
        store._schedule_sync(path, pool)
        assert started.wait(3)
        before = time.monotonic()
        assert not store.flush_paths([path], timeout=.1)
        assert time.monotonic() - before < 1
        assert started.is_set() and store.pending_status()
    finally:
        release.set()
        pool.executor.shutdown(wait=True)
        store.detach_pool(pool)
    assert PhotoMetaDataXMP().read(path)["Title"] == "慢侧车"


def test_another_store_replays_and_polls_committed_changes(store, tmp_path):
    path = photo(tmp_path)
    store.remember_many({path: {"Title": "初始"}}).result(3)
    class Pool:
        def __init__(self):
            self.executor = ThreadPoolExecutor(max_workers=2)
        def submit_action(self, action, **kwargs):
            return self.executor.submit(action.execute)
        def cancel(self, future):
            future.cancel()
    pool = Pool()
    other = MetadataStore(store.path)
    try:
        other.read_many([path])
        other.attach_pool(pool)
        store.submit_edit(path, {"title": "跨应用编辑"}).result(3)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if not other.pending_status() and (other.peek(path) or {}).get("Title") == "跨应用编辑":
                break
            time.sleep(.02)
        assert other.peek(path)["Title"] == "跨应用编辑"
        assert not other.pending_status()
        assert PhotoMetaDataXMP().read(path)["Title"] == "跨应用编辑"
        # A reconciler importing a genuinely later external edit publishes one
        # change and refreshes the other application's warmed memory snapshot.
        other.detach_pool(pool)
        other.remember_many({path: {"Title": "外部编辑"}}, expected_revisions=other.revisions([path])).result(3)
        assert other.peek(path)["Title"] == "外部编辑"
    finally:
        pool.executor.shutdown(wait=True)
        other.close()


def test_process_exit_after_commit_keeps_durable_edit(store, tmp_path):
    path = photo(tmp_path)
    code = """import os,sys
from app_common.exif_io.metadata_store import MetadataStore
store=MetadataStore(sys.argv[1],start_scheduler=False)
store.submit_edit(sys.argv[2],{'XMP-dc:Title':'crash-recovery'}).result(5)
os._exit(0)
"""
    result = subprocess.run([sys.executable, "-c", code, str(store.path), path], capture_output=True,
                            timeout=10, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    assert result.returncode == 0, result.stderr
    assert not Path(path).with_suffix(".xmp").exists()
    assert store.read_many([path])[path]["Title"] == "crash-recovery"
    assert store.flush_paths([path])
    assert PhotoMetaDataXMP().read(path)["Title"] == "crash-recovery"


def test_file_operation_allows_owner_but_rejects_concurrent_direct_writer(store, tmp_path):
    path = photo(tmp_path)
    destination = str(tmp_path / "moved.JPG")
    with ThreadPoolExecutor(max_workers=1) as pool:
        with store.file_operation([path]):
            assert PhotoMetaDataXMP().write_title(path, "事务内编辑")
            assert not pool.submit(PhotoMetaDataXMP().write_title, path, "迟到写入").result(3)
            os.replace(path, destination)
            os.replace(str(Path(path).with_suffix(".xmp")), str(Path(destination).with_suffix(".xmp")))
        assert not pool.submit(PhotoMetaDataXMP().write_title, path, "已移动照片").result(3)
    assert not Path(path).with_suffix(".xmp").exists()
    assert PhotoMetaDataXMP().read(destination)["Title"] == "事务内编辑"


def test_file_operation_waits_for_earlier_direct_source_transaction(store, tmp_path, monkeypatch):
    path = photo(tmp_path)
    started, release, entered = threading.Event(), threading.Event(), threading.Event()
    original = PhotoMetaDataXMP._load_or_create_xmp_tree
    def slow(sidecar):
        started.set()
        assert release.wait(3)
        return original(sidecar)
    monkeypatch.setattr(PhotoMetaDataXMP, "_load_or_create_xmp_tree", staticmethod(slow))
    def operation():
        with store.file_operation([path]):
            entered.set()
    with ThreadPoolExecutor(max_workers=2) as pool:
        writer = pool.submit(PhotoMetaDataXMP().write_title, path, "先完成写入")
        assert started.wait(3)
        moving = pool.submit(operation)
        assert not entered.wait(.05)
        release.set()
        assert writer.result(3)
        moving.result(3)
    assert entered.is_set()


def test_direct_write_invalidates_shared_aliases_and_preserves_pending(store, tmp_path):
    path = photo(tmp_path)
    derived_dir = tmp_path / "Export"
    derived_dir.mkdir()
    derived = photo(derived_dir)
    signatures = {p: ((1,), (str(Path(path).with_suffix(".xmp")), (2,)), "browser") for p in (path, derived)}
    store.remember_many({p: {"Title": "旧标题"} for p in (path, derived)}, signatures=signatures).result(3)
    store.submit_edit(path, {"description": "尚未同步"}).result(3)
    seq = store.changes_since(0)["seq"]
    assert PhotoMetaDataXMP().write_title(path, "分析结果")
    assert store.changes_since(seq)["changes"][-1]["kind"] == "external"
    assert store.affected_paths([derived], [resource_key(path)]) == [derived]
    assert store.peek(derived)["Description"] == "尚未同步"
    assert store.read_many([derived])[derived]["Description"] == "尚未同步"
    assert store.read_many([path])[path]["Description"] == "尚未同步"
    assert store.pending_status([path])
    assert store.flush_paths([path])
    assert PhotoMetaDataXMP().read(path)["Title"] == "分析结果"
    assert PhotoMetaDataXMP().read(path)["Description"] == "尚未同步"


def test_sync_emits_no_recursive_external_change(store, tmp_path):
    path = photo(tmp_path)
    store.submit_edit(path, {"title": "同步"}).result(3)
    assert store.flush_paths([path])
    assert [item["kind"] for item in store.changes_since(0)["changes"]] == ["edit", "synced"]


@pytest.mark.parametrize("synchronize", [False, True])
def test_close_waits_for_actual_source_completion_before_closing_sql(store, tmp_path, monkeypatch, synchronize):
    path = photo(tmp_path)
    if synchronize:
        store.submit_edit(path, {"title": "关闭前完成"}).result(3)
    started, release = threading.Event(), threading.Event()
    original = PhotoMetaDataXMP._load_or_create_xmp_tree
    def slow(sidecar):
        started.set()
        assert release.wait(3)
        return original(sidecar)
    monkeypatch.setattr(PhotoMetaDataXMP, "_load_or_create_xmp_tree", staticmethod(slow))
    with ThreadPoolExecutor(max_workers=2) as pool:
        operation = pool.submit(store._sync_one, path) if synchronize else pool.submit(PhotoMetaDataXMP().write_title, path, "关闭前完成")
        assert started.wait(3)
        closing = pool.submit(store.close)
        time.sleep(.05)
        assert not closing.done() and store._sql.is_alive()
        release.set()
        assert operation.result(3)
        closing.result(3)
    assert not store._sql.is_alive()
    with sqlite3.connect(store.path) as conn:
        assert conn.execute("SELECT count(*) FROM source_write_leases").fetchone()[0] == 0
        if synchronize:
            assert conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0


def test_simultaneous_store_initialization_retries_wal_schema_contention(tmp_path):
    path = tmp_path / "simultaneous.sqlite3"
    stores = [MetadataStore(path, start_scheduler=False) for _ in range(6)]
    try:
        for item in stores:
            assert item.submit_sql(lambda conn: conn.execute("PRAGMA journal_mode").fetchone()[0], write=False).result(8) == "wal"
    finally:
        for item in stores:
            item.close()


def test_cleared_camera_title_and_comment_survive_sync_and_reopen(store, tmp_path, monkeypatch):
    from PIL import Image
    from app_common.exif_io import metadata_store
    from app_common.exif_io.exiftool_path import get_exiftool_executable_path
    from app_common.exif_io.reader import extract_metadata_with_xmp_priority
    if not get_exiftool_executable_path():
        pytest.skip("ExifTool unavailable")
    path = tmp_path / "camera.jpg"
    exif = Image.Exif()
    exif[269], exif[270], exif[272] = "Camera title", "Camera comment", "Camera model"
    Image.new("RGB", (8, 8), "green").save(path, exif=exif)
    original = path.read_bytes()
    fields = {"XMP-dc:Title": "", "XMP-dc:Description": "", "XMP-tiff:Model": ""}
    store.submit_edit(str(path), fields).result(3)
    assert store.flush_paths([str(path)])
    store.close()
    reopened = MetadataStore(store.path, start_scheduler=False)
    monkeypatch.setattr(metadata_store, "_default", reopened)
    try:
        fresh = extract_metadata_with_xmp_priority(path)
        assert all(fresh[key] == "" for key in fields)
        assert fresh["Title"] == fresh["Description"] == fresh["Model"] == ""
        assert path.read_bytes() == original
    finally:
        reopened.close()


def test_later_nonempty_edit_removes_clear_marker_and_zero_is_not_a_clear(store, tmp_path, monkeypatch):
    import json
    path = photo(tmp_path)
    monkeypatch.setattr(PhotoMetaDataReportDB, "_row_for", lambda *_: {"title": "报告旧值", "bird_species_cn": "报告鸟名"})
    writer = PhotoMetaDataXMP()
    assert writer.write_title(path, "")
    assert writer.write_rating_pick(path, rating=0, pick=0)
    cleared = writer.read(path)
    assert cleared["Title"] == ""
    assert json.loads(cleared["XMP-superpicky:metadata_cleared_fields"]) == ["XMP-dc:Title"]
    assert writer.write_title(path, "新标题")
    fresh = writer.read(path)
    assert fresh["Title"] == "新标题"
    assert "XMP-superpicky:metadata_cleared_fields" not in fresh
    assert int(fresh["rating"]) == int(fresh["pick"]) == 0


def test_close_keeps_sql_for_owned_file_transaction_and_final_direct_write(store, tmp_path):
    path = photo(tmp_path)
    entered, release = threading.Event(), threading.Event()
    def operation():
        with store.file_operation([path]):
            entered.set()
            assert release.wait(3)
            assert PhotoMetaDataXMP().write_title(path, "事务完整完成")
    with ThreadPoolExecutor(max_workers=2) as pool:
        current = pool.submit(operation)
        assert entered.wait(3)
        closing = pool.submit(store.close)
        time.sleep(.05)
        assert not closing.done() and store._sql.is_alive()
        release.set()
        current.result(3)
        closing.result(3)
    with sqlite3.connect(store.path) as conn:
        assert conn.execute("SELECT count(*) FROM operation_guards").fetchone()[0] == 0
    assert PhotoMetaDataXMP().read(path)["Title"] == "事务完整完成"


def test_late_sql_read_cannot_replace_newer_committed_and_synced_memory(store, tmp_path, monkeypatch):
    path = photo(tmp_path)
    store.remember_many({path: {"Title": "旧值"}}).result(3)
    read_ready, release = threading.Event(), threading.Event()
    original = store._remember_memory
    def publish(profile, source, record):
        if threading.current_thread().name.startswith("late-read"):
            read_ready.set()
            assert release.wait(3)
        return original(profile, source, record)
    monkeypatch.setattr(store, "_remember_memory", publish)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="late-read") as pool:
        old = pool.submit(store.read_many, [path])
        assert read_ready.wait(3)
        store.submit_edit(path, {"title": "新值"}).result(3)
        assert store.flush_paths([path])
        release.set()
        assert old.result(3)[path]["Title"] == "新值"
    assert store.peek(path)["Title"] == "新值"


def test_delete_paths_removes_snapshots_and_rejects_late_import(store, tmp_path):
    removed, kept = photo(tmp_path, "删除.JPG"), photo(tmp_path, "保留.JPG")
    initial = {removed: {"Title": "删除白鹭"}, kept: {"Title": "保留白鹭"}}
    store.remember_many(initial).result(3)
    store.remember_many(initial, profile="full").result(3)
    versions = store.revisions(initial)
    store.invalidate_paths([removed]).result(3)
    assert store.peek(removed) is None
    assert store.peek(kept)["Title"] == "保留白鹭"
    assert store.remember_many(initial, expected_revisions=versions).result(3).keys() == {kept}
    for profile in ("browser", "full"):
        records = store.read_many(initial, profile=profile)
        assert set(records) == {kept}
        assert records[kept]["Title"] == "保留白鹭"


def test_path_invalidation_preserves_durable_pending_edit(store, tmp_path):
    path = photo(tmp_path)
    store.submit_edit(path, {"title": "待同步白鹭"}).result(3)
    store.invalidate_paths([path]).result(3)
    assert store.pending_edits(path)["fields"]["XMP-dc:Title"] == "待同步白鹭"
    assert store.peek(path)["Title"] == "待同步白鹭"
    assert store.flush_paths([path])
    assert PhotoMetaDataXMP().read(path)["XMP-dc:Title"] == "待同步白鹭"


def test_late_sql_read_cannot_repopulate_deleted_memory(store, tmp_path, monkeypatch):
    path = photo(tmp_path)
    store.remember_many({path: {"Title": "已删除"}}).result(3)
    read_ready, release = threading.Event(), threading.Event()
    original = store._remember_memory

    def publish(profile, source, record):
        if threading.current_thread().name.startswith("late-delete-read"):
            read_ready.set()
            assert release.wait(3)
        return original(profile, source, record)

    monkeypatch.setattr(store, "_remember_memory", publish)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="late-delete-read") as pool:
        old = pool.submit(store.read_many, [path])
        assert read_ready.wait(3)
        store.invalidate_paths([path]).result(3)
        release.set()
        assert old.result(3) == {}
    assert store.peek(path) is None


def test_changed_alias_import_advances_once_and_keeps_pending_version(store, tmp_path):
    raw, jpeg = photo(tmp_path, "one.ARW"), photo(tmp_path, "one.JPG")
    store.remember_many({path: {"ISO": 100} for path in (raw, jpeg)}).result(3)
    store.submit_edit(raw, {"title": "待同步标题"}).result(3)
    baseline = store.revisions([raw, jpeg])
    result = store.remember_many({path: {"ISO": 200} for path in (raw, jpeg)}, expected_revisions=baseline).result(3)
    assert set(result) == {raw, jpeg}
    assert store.current_revision(raw) == store.peek_revision(jpeg) == 2
    assert store.pending_status()[0]["revision"] == 2
    assert store.peek(jpeg)["Title"] == "待同步标题"


def test_import_after_cache_refresh_advances_known_path_version(store, tmp_path):
    path = photo(tmp_path)
    store.remember_many({path: {"ISO": 100}}).result(3)
    before = store.peek_revision(path)
    store.refresh_scope(str(tmp_path)).result(3)
    store.remember_many({path: {"ISO": 200}}).result(3)
    assert store.peek_revision(path) > before


def test_file_barriers_in_all_pool_slots_sync_inline_without_starvation(store, tmp_path):
    from app_common.file_browser._work_pool import BrowserWorkPool
    paths = [photo(tmp_path, f"worker-{index}.JPG") for index in range(3)]
    for path in paths:
        store.submit_edit(path, {"title": "工作线程内同步"}).result(3)
    pool = BrowserWorkPool(3, 2)
    pool.set_thumbnail_mode(False)
    store.attach_pool(pool)
    ready = threading.Barrier(3)
    def operation(path):
        assert pool.is_worker_thread()
        ready.wait(3)
        with store.file_operation([path], timeout=2):
            return PhotoMetaDataXMP().read(path)["Title"]
    try:
        futures = [pool.submit(operation, path) for path in paths]
        assert [future.result(5) for future in futures] == ["工作线程内同步"] * 3
        assert not store.pending_status()
    finally:
        store.detach_pool(pool)
        assert pool.shutdown(timeout=5)


@pytest.mark.parametrize("field, old, new, aliases", [
    ("XMP-tiff:Model", "旧相机", "新相机", ("Model", "camera_model", "IFD0:Model")),
    ("XMP-aux:Lens", "旧镜头", "新镜头", ("Lens", "LensModel", "lens_model")),
    ("XMP-exif:FNumber", 2.8, 5.6, ("FNumber", "aperture", "ExifIFD:FNumber")),
    ("XMP-exif:ExposureTime", "1/100", "1/200", ("ExposureTime", "shutter")),
    ("XMP-exif:FocalLength", 100, 200, ("FocalLength", "focal_length")),
    ("XMP-exif:DateTimeOriginal", "2020:01:01 00:00:00", "2026:10:28 01:02:03",
     ("DateTimeOriginal", "date_time_original")),
])
def test_pending_camera_edits_replace_bare_full_metadata_aliases(store, tmp_path, field, old, new, aliases):
    path = photo(tmp_path)
    store.remember_many({path: {alias: old for alias in aliases}}, profile="full-pillow").result(3)
    store.submit_edit(path, {field: new}).result(3)
    for record in (store.peek(path, profile="full-pillow"), store.read_many([path], profile="full-pillow")[path]):
        assert all(record[alias] == new for alias in aliases)
