"""Failed source reads must remain retryable without poisoning full snapshots."""
import os
import threading

import pytest
from PIL import Image

from app_common.exif_io import metadata_store, reader
from app_common.exif_io.photo_meta import PhotoMetaDataXMP


@pytest.fixture
def store(tmp_path, monkeypatch):
    instance = metadata_store.MetadataStore(tmp_path / "store.sqlite3", start_scheduler=False)
    monkeypatch.setattr(metadata_store, "get_store", lambda: instance)
    yield instance
    instance.close()


@pytest.fixture
def photo(tmp_path):
    path = (tmp_path / "中文照片.png").resolve()
    Image.new("RGB", (8, 6), "green").save(path)
    return path


@pytest.mark.parametrize("failed_record", [None, {}, {"_metadata_read_ok": False},
                                         {"ExifTool:Error": "temporary failure"}])
def test_failed_full_read_is_not_cached_and_next_read_recovers(store, photo, failed_record):
    def failed(paths):
        return {} if failed_record is None else {photo: {"SourceFile": str(photo), **failed_record}}

    first = reader.read_full_metadata_snapshot([photo], failed)[photo]
    assert first["_metadata_read_ok"] is False
    assert first["_metadata_complete"] is False
    assert store.peek(str(photo), profile="full") is None

    recovered = reader.read_full_metadata_snapshot(
        [photo], lambda paths: {photo: {"SourceFile": str(photo), "Model": "恢复后的相机"}},
    )[photo]
    assert recovered["Model"] == "恢复后的相机"
    assert recovered["_metadata_read_ok"] is True
    assert reader.read_full_metadata_snapshot(
        [photo], lambda paths: pytest.fail("successful snapshot was not cached"),
    )[photo]["Model"] == "恢复后的相机"


def test_successful_photo_without_exif_is_a_complete_cache_hit(store, photo, monkeypatch):
    monkeypatch.setattr(reader, "get_exiftool_executable_path", lambda: None)
    first = reader.extract_many_with_xmp_priority([photo])[photo]
    assert first["_metadata_read_ok"] is True
    assert first["_metadata_complete"] is True
    monkeypatch.setattr(reader, "extract_many", lambda *a, **k: pytest.fail("empty EXIF reread"))
    assert reader.extract_many_with_xmp_priority([photo])[photo]["_metadata_read_ok"] is True


def test_full_batch_without_sidecars_scans_only_before_and_after_read(store, photo, monkeypatch):
    paths = [photo, *(photo.with_name(f"白鹭{n}.png") for n in range(12))]
    for peer in paths[1:]:
        peer.write_bytes(photo.read_bytes())
    scans = []
    scandir = os.scandir

    def count_scans(directory):
        if os.fspath(directory) == str(photo.parent):
            scans.append(directory)
        return scandir(directory)

    monkeypatch.setattr(os, "scandir", count_scans)
    batch = reader.extract_many_with_xmp_priority(paths, mode="off")
    assert len(batch) == len(paths) and all(row["_metadata_complete"] for row in batch.values())
    assert len(scans) == 2
    scans.clear()
    monkeypatch.setattr(store, "revisions", lambda *a, **kw: pytest.fail("整批命中无需再查询写入版本"))
    assert reader.extract_many_with_xmp_priority(paths, mode="off") == batch
    assert len(scans) == 1


def test_full_siblings_share_sidecar_sample_and_validate_after_parsing(store, photo, monkeypatch):
    from app_common.exif_io import metadata_sqlite, xmp_sidecar

    peer = photo.with_suffix(".jpg")
    peer.write_bytes(photo.read_bytes())
    sidecar = photo.with_suffix(".XMP")
    sidecar.write_text(f"""<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
        xmlns:dc="http://purl.org/dc/elements/1.1/">
        <rdf:Description rdf:about="{photo.name}" dc:title="原图白鹭"/>
        <rdf:Description rdf:about="{peer.name}" dc:title="另一只白鹭"/>
    </rdf:RDF>""", encoding="utf-8")
    opened = []
    open_shared = metadata_sqlite.open_shared_read

    def track_open(path):
        opened.append(path)
        return open_shared(path)

    monkeypatch.setattr(metadata_sqlite, "open_shared_read", track_open)
    monkeypatch.setattr(xmp_sidecar, "open_shared_read", track_open)
    batch = reader.extract_many_with_xmp_priority([photo, peer], mode="off")
    assert [batch[p]["Title"] for p in (photo, peer)] == ["原图白鹭", "另一只白鹭"]
    assert opened == [str(sidecar), str(sidecar)]


def test_full_read_retries_broken_xml_and_accepts_empty_resource(store, photo):
    sidecar = photo.with_suffix(".xmp")
    sidecar.write_text("<broken", encoding="utf-8")
    incomplete = reader.extract_many_with_xmp_priority([photo], mode="off")[photo]
    assert not incomplete["_metadata_complete"]
    assert not store.peek(str(photo), profile="full-pillow")
    assert sidecar.read_text(encoding="utf-8") == "<broken"
    sidecar.write_text('<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"/>',
                       encoding="utf-8")
    assert reader.extract_many_with_xmp_priority([photo], mode="off")[photo]["_metadata_complete"]


def test_full_read_revalidates_legacy_sidecar_row_even_when_source_read_succeeded(store, photo):
    name = str(photo)
    assert PhotoMetaDataXMP().write_title(name, "侧车评语")
    signature = reader.full_metadata_signatures([name])[name]
    store.remember_many(
        {name: {"Title": "旧的内嵌值", "_metadata_read_ok": True, "_metadata_complete": True}},
        profile="full", signatures={name: signature[:3]},
    ).result()
    refreshed = reader.read_full_metadata_snapshot([photo], lambda paths: {photo: {"Model": "相机"}})
    assert refreshed[photo]["Title"] == "侧车评语"
    assert refreshed[photo]["Model"] == "相机"


def test_legacy_sourcefile_only_poison_is_retried(store, photo):
    store.remember_many(
        {str(photo): {"SourceFile": str(photo), "_metadata_complete": True}},
        profile="full", signatures=reader.full_metadata_signatures([str(photo)]),
    ).result()
    result = reader.read_full_metadata_snapshot(
        [photo], lambda paths: {photo: {"SourceFile": str(photo), "Model": "重试成功"}},
    )[photo]
    assert result["Model"] == "重试成功"


def test_failed_revalidation_retains_complete_snapshot_and_pending_chinese_edit(store, photo):
    reader.read_full_metadata_snapshot(
        [photo], lambda paths: {photo: {"SourceFile": str(photo), "Model": "原相机"}},
    )
    revision = store.submit_edit(str(photo), {"XMP-dc:Title": "未同步白鹭"}).result().revision
    # A changed fingerprint forces a source retry; the failure must not erase
    # already-known camera fields or the accepted edit in the returned snapshot.
    photo.write_bytes(photo.read_bytes() + b"changed")
    result = reader.read_full_metadata_snapshot(
        [photo], lambda paths: {photo: {"SourceFile": str(photo), "_metadata_read_ok": False}},
    )[photo]
    assert result["Model"] == "原相机"
    assert result["Title"] == "未同步白鹭"
    assert result["_metadata_revision"] == revision
    assert result["_metadata_refresh_failed"] is True
    assert store.pending_edits(str(photo))["revision"] == revision
    recovered = reader.read_full_metadata_snapshot(
        [photo], lambda paths: {photo: {"SourceFile": str(photo), "Model": "新相机"}},
    )[photo]
    assert recovered["Model"] == "新相机"
    assert recovered["Title"] == "未同步白鹭"


def test_legacy_xmp_only_full_row_needs_successful_source_revalidation(store, photo):
    store.remember_many(
        {str(photo): {"SourceFile": str(photo), "XMP-dc:Title": "旧失败时读到的侧车"}},
        profile="full", signatures=reader.full_metadata_signatures([str(photo)]),
    ).result()
    provisional = reader.read_full_metadata_snapshot([photo], lambda paths: {})[photo]
    assert provisional["_metadata_read_ok"] is False
    assert provisional["_metadata_complete"] is False
    recovered = reader.read_full_metadata_snapshot(
        [photo], lambda paths: {photo: {"SourceFile": str(photo), "Model": "相机已恢复"}},
    )[photo]
    assert recovered["Model"] == "相机已恢复"
    assert recovered["_metadata_read_ok"] is True


def test_valid_xmp_does_not_turn_failed_source_into_complete_exif(store, photo):
    assert PhotoMetaDataXMP().write_title(str(photo), "中文侧车白鹭")
    result = reader.read_full_metadata_snapshot(
        [photo], lambda paths: {photo: {"SourceFile": str(photo), "_metadata_read_ok": False}},
    )[photo]
    assert result["Title"] == "中文侧车白鹭"
    assert result["_metadata_complete"] is False
    assert store.peek(str(photo), profile="full") is None


def test_failed_source_without_full_cache_still_reads_accepted_edit(store, photo):
    revision = store.submit_edit(str(photo), {"XMP-dc:Title": "SQLite 已保存白鹭"}).result().revision
    result = reader.read_full_metadata_snapshot([photo], lambda paths: {})[photo]
    assert result["Title"] == "SQLite 已保存白鹭"
    assert result["_metadata_revision"] == revision
    assert result["_metadata_read_ok"] is False
    assert result["_metadata_complete"] is False
    assert store.peek(str(photo), profile="full") is None


def test_cancelled_read_does_not_publish_partial_complete_snapshot(store, photo):
    stopped = threading.Event()

    def source(paths):
        stopped.set()
        return {photo: {"SourceFile": str(photo), "Model": "取消结果"}}

    assert reader.read_full_metadata_snapshot([photo], source, cancelled=stopped.is_set) == {}
    assert store.read_many([os.path.normpath(str(photo))], profile="full") == {}


def test_changed_source_during_read_still_overlays_accepted_edit(store, photo):
    def changing_source(paths):
        photo.write_bytes(photo.read_bytes() + b"external source change")
        store.submit_edit(str(photo), {"title": "已提交的新鸟名"}).result(3)
        return {photo: {"SourceFile": str(photo), "Title": "读取开始时的旧鸟名"}}

    result = reader.read_full_metadata_snapshot([photo], changing_source)[photo]
    assert result["Title"] == "已提交的新鸟名"
    assert result["_metadata_revision"] == store.current_revision(str(photo))
    # Unstable source data cannot become a validated full snapshot.
    assert store.peek(str(photo), profile="full") is None


def test_sidecar_sync_after_xml_read_cannot_return_pre_edit_metadata(store, photo, monkeypatch):
    from app_common.exif_io import xmp_sidecar
    original = xmp_sidecar.read_xmp_sidecar
    edited = False

    def read_then_edit(path, **options):
        nonlocal edited
        rows = original(path, **options)
        if not edited:
            edited = True
            store.submit_edit(str(photo), {"title": "已同步的新鸟名"}).result(3)
            assert store.flush_paths([str(photo)])
        return rows

    monkeypatch.setattr(xmp_sidecar, "read_xmp_sidecar", read_then_edit)
    result = reader.read_full_metadata_snapshot(
        [photo], lambda paths: {photo: {"SourceFile": str(photo), "Title": "旧鸟名"}},
    )[photo]
    assert result["Title"] == "已同步的新鸟名"
    assert result["_metadata_complete"] is False
    assert store.pending_edits(str(photo)) is None
    assert PhotoMetaDataXMP().read(str(photo))["Title"] == "已同步的新鸟名"
    refreshed = reader.read_full_metadata_snapshot(
        [photo], lambda paths: {photo: {"SourceFile": str(photo), "Title": "原图鸟名"}},
    )[photo]
    assert refreshed["Title"] == "已同步的新鸟名"
    assert refreshed["_metadata_complete"] is True
