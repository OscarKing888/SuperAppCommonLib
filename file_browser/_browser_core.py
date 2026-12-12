# -*- coding: utf-8 -*-
"""
file_browser._browser
=====================
目录树浏览器（DirectoryBrowserWidget）与图像文件列表面板（FileListPanel）。

本模块自包含，仅依赖：
- PyQt5 / PyQt6
- Pillow（PIL）
- piexif
- rawpy（可选，用于 RAW 缩略图）
- app_common.exif_io.read_batch_metadata
"""
from __future__ import annotations

import concurrent.futures as _futures
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
import hashlib
import html
import io as _io
import ntpath
import os
import queue as _queue
import sys
import threading
import time as _time
import unicodedata
from pathlib import Path, PureWindowsPath

# ── Qt 导入 ───────────────────────────────────────────────────────────────────
try:
    from PyQt6.QtWidgets import (
        QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
        QListWidget, QListWidgetItem, QListView, QTreeView,
        QMenu, QProgressBar, QToolButton, QHeaderView, QAbstractItemView,
        QTreeWidget, QTreeWidgetItem, QStyleOptionViewItem, QStyle,
        QStyledItemDelegate, QStackedWidget, QSlider, QMessageBox, QComboBox,
        QApplication, QToolTip,
    )
    from PyQt6.QtCore import Qt, QSize, QThread, pyqtSignal, QRect, QTimer, QUrl, QMimeData, QPoint, QEvent, QAbstractListModel, QAbstractTableModel, QModelIndex, QItemSelection, QItemSelectionModel, QSortFilterProxyModel
    from PyQt6.QtGui import (
        QPixmap, QImage, QFont, QColor, QIcon, QPainter, QBrush, QPen,
        QPainterPath, QKeySequence, QShortcut,
    )
except ImportError:
    from PyQt5.QtWidgets import (
        QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
        QListWidget, QListWidgetItem, QListView, QTreeView,
        QMenu, QProgressBar, QToolButton, QHeaderView, QAbstractItemView,
        QTreeWidget, QTreeWidgetItem, QStyleOptionViewItem, QStyle,
        QStyledItemDelegate, QStackedWidget, QSlider, QMessageBox, QComboBox,
        QApplication, QShortcut, QToolTip,
    )
    from PyQt5.QtCore import Qt, QSize, QThread, pyqtSignal, QRect, QTimer, QUrl, QMimeData, QPoint, QEvent, QAbstractListModel, QAbstractTableModel, QModelIndex, QItemSelection, QItemSelectionModel, QSortFilterProxyModel
    from PyQt5.QtGui import (
        QPixmap, QImage, QFont, QColor, QIcon, QPainter, QBrush, QPen,
        QPainterPath, QKeySequence,
    )

from app_common.exif_io import (
    DEFAULT_METADATA_TAGS,
    find_same_stem_xmp_sidecar,
    find_xmp_sidecar,
    inject_metadata_cache,
    read_batch_metadata,
    run_exiftool_assignments,
)
from app_common.exif_io.photo_meta import PhotoMetaDataProxy, PhotoMetaDataReportDB, extract_exposure_settings
from app_common.bird_sharpness_fields import (
    BirdSharpnessDisplay,
    bird_sharpness_from_meta as _metadata_bird_sharpness,
    browser_meta_fields as _bird_sharpness_browser_meta_fields,
)
from app_common.focus_calc import (
    extract_focus_box_for_display,
    resolve_focus_camera_type_from_metadata,
)
from app_common.perf_probe import perf_probes_enabled
from app_common.log import get_logger
from app_common.file_utils import (
    is_apple_double_metadata_file,
    reveal_in_file_manager,
    move_to_trash,
    move_empty_dirs_to_trash,
)
from app_common.send_to_app import external_app_display_name, get_external_apps, send_files_to_app
from app_common.report_db import (
    ReportDB,
    report_row_to_exiftool_style,
    get_preview_path_for_file,
    find_report_root,
)
from app_common.superviewer_user_options import (
    KEY_NAVIGATION_FPS_OPTIONS,
    apply_runtime_user_options,
    get_key_navigation_fps,
    get_persistent_thumb_max_size,
    get_persistent_thumb_sizes,
    get_preferred_persistent_thumb_sizes,
    get_persistent_thumb_workers,
    get_runtime_user_options,
    get_thumbnail_loader_workers,
    get_metadata_loader_workers,
    get_bird_sharpness_workers,
    save_user_options,
)
from app_common.ui_style.styles import COLORS
from app_common import thumb_stream
from app_common.image_formats import IMAGE_EXTENSIONS, RAW_EXTENSIONS

_log = get_logger("file_browser")

# ── Qt 兼容常量 ────────────────────────────────────────────────────────────────
try:
    _AlignCenter = Qt.AlignmentFlag.AlignCenter
except AttributeError:
    _AlignCenter = Qt.AlignCenter  # type: ignore[attr-defined]

try:
    _AscendingOrder = Qt.SortOrder.AscendingOrder
except AttributeError:
    _AscendingOrder = Qt.AscendingOrder  # type: ignore[attr-defined]

try:
    _UserRole = Qt.ItemDataRole.UserRole
except AttributeError:
    _UserRole = Qt.UserRole  # type: ignore[attr-defined]

try:
    _DisplayRole = Qt.ItemDataRole.DisplayRole
    _ToolTipRole = Qt.ItemDataRole.ToolTipRole
    _ForegroundRole = Qt.ItemDataRole.ForegroundRole
    _BackgroundRole = Qt.ItemDataRole.BackgroundRole
    _TextAlignmentRole = Qt.ItemDataRole.TextAlignmentRole
except AttributeError:
    _DisplayRole = Qt.DisplayRole  # type: ignore[attr-defined]
    _ToolTipRole = Qt.ToolTipRole  # type: ignore[attr-defined]
    _ForegroundRole = Qt.ForegroundRole  # type: ignore[attr-defined]
    _BackgroundRole = Qt.BackgroundRole  # type: ignore[attr-defined]
    _TextAlignmentRole = Qt.TextAlignmentRole  # type: ignore[attr-defined]

_orient = getattr(Qt, "Orientation", None)
_Horizontal = getattr(_orient, "Horizontal", None) if _orient else None
if _Horizontal is None:
    _Horizontal = getattr(Qt, "Horizontal", 1)

try:
    _ViewModeIcon = QListView.ViewMode.IconMode
except AttributeError:
    _ViewModeIcon = QListView.IconMode  # type: ignore[attr-defined]

try:
    _ListLayoutSinglePass = QListView.LayoutMode.SinglePass
except AttributeError:
    _ListLayoutSinglePass = QListView.SinglePass  # type: ignore[attr-defined]

try:
    _SingleSelection = QAbstractItemView.SelectionMode.SingleSelection
except AttributeError:
    _SingleSelection = QAbstractItemView.SingleSelection  # type: ignore[attr-defined]

try:
    _ExtendedSelection = QAbstractItemView.SelectionMode.ExtendedSelection
except AttributeError:
    _ExtendedSelection = QAbstractItemView.ExtendedSelection  # type: ignore[attr-defined]

try:
    _SelectRows = QAbstractItemView.SelectionBehavior.SelectRows
except AttributeError:
    _SelectRows = QAbstractItemView.SelectRows  # type: ignore[attr-defined]

try:
    _ItemIsEnabled = Qt.ItemFlag.ItemIsEnabled
    _ItemIsSelectable = Qt.ItemFlag.ItemIsSelectable
    _NoItemFlags = Qt.ItemFlag.NoItemFlags
except AttributeError:
    _ItemIsEnabled = Qt.ItemIsEnabled  # type: ignore[attr-defined]
    _ItemIsSelectable = Qt.ItemIsSelectable  # type: ignore[attr-defined]
    _NoItemFlags = Qt.NoItemFlags  # type: ignore[attr-defined]

try:
    _ScrollPerPixel = QAbstractItemView.ScrollMode.ScrollPerPixel
except AttributeError:
    _ScrollPerPixel = QAbstractItemView.ScrollPerPixel  # type: ignore[attr-defined]

try:
    _PositionAtCenter = QAbstractItemView.ScrollHint.PositionAtCenter
except AttributeError:
    _PositionAtCenter = QAbstractItemView.PositionAtCenter  # type: ignore[attr-defined]

try:
    _SelectCurrent = QItemSelectionModel.SelectionFlag.SelectCurrent
    _ClearAndSelect = QItemSelectionModel.SelectionFlag.ClearAndSelect
    _Select = QItemSelectionModel.SelectionFlag.Select
except AttributeError:
    _SelectCurrent = QItemSelectionModel.SelectCurrent  # type: ignore[attr-defined]
    _ClearAndSelect = QItemSelectionModel.ClearAndSelect  # type: ignore[attr-defined]
    _Select = QItemSelectionModel.Select  # type: ignore[attr-defined]

try:
    _QImageRGB888 = QImage.Format.Format_RGB888
except AttributeError:
    _QImageRGB888 = QImage.Format_RGB888  # type: ignore[attr-defined]

try:
    _TicksBelow = QSlider.TickPosition.TicksBelow
except AttributeError:
    _TicksBelow = QSlider.TicksBelow  # type: ignore[attr-defined]

try:
    _PainterAntialiasing = QPainter.RenderHint.Antialiasing
except AttributeError:
    _PainterAntialiasing = QPainter.Antialiasing  # type: ignore[attr-defined]

try:
    _NoPen = Qt.PenStyle.NoPen
except AttributeError:
    _NoPen = Qt.NoPen  # type: ignore[attr-defined]
try:
    _WindingFill = Qt.FillRule.WindingFill
except AttributeError:
    _WindingFill = Qt.WindingFill  # type: ignore[attr-defined]

try:
    _LeftButton = Qt.MouseButton.LeftButton
except AttributeError:
    _LeftButton = Qt.LeftButton  # type: ignore[attr-defined]

try:
    _SplitHCursor = Qt.CursorShape.SplitHCursor
    _ArrowCursor = Qt.CursorShape.ArrowCursor
except AttributeError:
    _SplitHCursor = Qt.SplitHCursor  # type: ignore[attr-defined]
    _ArrowCursor = Qt.ArrowCursor  # type: ignore[attr-defined]

try:
    _ResizeStretch = QHeaderView.ResizeMode.Stretch
    _ResizeInteractive = QHeaderView.ResizeMode.Interactive
    _ResizeToContents = QHeaderView.ResizeMode.ResizeToContents
except AttributeError:
    _ResizeStretch = QHeaderView.Stretch  # type: ignore[attr-defined]
    _ResizeInteractive = QHeaderView.Interactive  # type: ignore[attr-defined]
    _ResizeToContents = QHeaderView.ResizeToContents  # type: ignore[attr-defined]

# 自定义 item data role（UserRole + 偏移量）
_SortRole = int(_UserRole) + 10
_MetaColorRole = int(_UserRole) + 1
_MetaRatingRole = int(_UserRole) + 2
_MetaPickRole = int(_UserRole) + 3    # Pick/Reject 旗标：1=精选, 0=无, -1=排除
_MetaFocusRole = int(_UserRole) + 4
_ThumbPixmapRole = int(_UserRole) + 20
_ThumbSizeRole = int(_UserRole) + 21
_MetaSpeciesCnRole = int(_UserRole) + 22
_MetaBurstTextRole = int(_UserRole) + 23
_MetaFocusBoxRole = int(_UserRole) + 24
# 连拍分组底框：None 或 (配色序号 0/1, 是否组内首张, 是否组内末张)
_MetaBurstGroupRole = int(_UserRole) + 25
# 鸟清晰度检测结果：None 或 BirdSharpnessDisplay（见 app_common.bird_sharpness_fields）
_MetaBirdSharpRole = int(_UserRole) + 27  # +26 为 _models._VideoInfoRole
_CutPendingRole = int(_UserRole) + 28  # 当前系统剪贴板中的待剪切照片

# 连拍分组底框配色（两种颜色交替使用），半透明以兼容深/浅色主题
_BURST_GROUP_COLORS: tuple[str, str] = ("#3d8bfd", "#f5a623")
_BURST_GROUP_MIN_MEMBERS = 2
_BURST_GROUP_LIST_ALPHA = 64
_BURST_GROUP_THUMB_ALPHA = 60


def _burst_group_color(color_index: int, alpha: int) -> "QColor":
    color = QColor(_BURST_GROUP_COLORS[int(color_index) % len(_BURST_GROUP_COLORS)])
    color.setAlpha(max(0, min(255, int(alpha))))
    return color


def _burst_group_key(path: str, burst_id: int | None) -> tuple[str, int] | None:
    """连拍分组键：同目录 + 同 burst_id。不同目录各自的 report.db 可能重复使用 burst_id。"""
    if burst_id is None:
        return None
    try:
        parent = os.path.normcase(os.path.dirname(os.path.normpath(path)))
    except Exception:
        parent = ""
    return (parent, int(burst_id))


def _compute_burst_group_rows(
    keys: "list[tuple[str, int] | None]",
) -> "list[tuple[int, bool, bool] | None]":
    """按模型行序计算每行的连拍分组显示信息。

    返回列表与 keys 等长；元素为 None（不在可显示连拍组内）或
    (配色序号, 是否首张, 是否末张)。只有成员数 >= _BURST_GROUP_MIN_MEMBERS 的组
    才显示，配色序号按可显示组首次出现的顺序 0/1 交替。
    """
    rows_by_key: dict[tuple[str, int], list[int]] = {}
    for row, key in enumerate(keys):
        if key is None:
            continue
        rows_by_key.setdefault(key, []).append(row)
    result: list[tuple[int, bool, bool] | None] = [None] * len(keys)
    ordinal = 0
    for key, rows in rows_by_key.items():
        if len(rows) < _BURST_GROUP_MIN_MEMBERS:
            continue
        color_index = ordinal % len(_BURST_GROUP_COLORS)
        ordinal += 1
        first_row = rows[0]
        last_row = rows[-1]
        for row in rows:
            result[row] = (color_index, row == first_row, row == last_row)
    return result

_TREE_COL_SEQ = -1

# 列定义：每个元素为 (列键, 显示名)。
# 只需调整本列表的顺序，即可调整列在表格中的显示顺序；
# 下方的列索引常量(_TREE_COL_*)与表头(_FILE_TABLE_HEADERS)会按此顺序自动保持一致。
_FILE_TABLE_COLUMNS = [
    ("NAME", "文件名"),
    ("SPECIES", "鸟名"),
    ("BURST", "连拍"),
    ("FOCUS", "对焦"),
    ("STAR", "星级"),
    ("SHARP", "锐度"),
    ("BIRD_SHARP", "鸟清晰"),
    ("AESTHETIC", "美学"),
    ("SHUTTER", "快门"),
    ("APERTURE", "光圈"),
    ("ISO", "ISO"),
    ("FOCAL", "焦距"),
    ("CAPTURE_TIME", "拍摄时间"),
    ("CAMERA", "相机"),
    ("LENS", "镜头"),
    ("TAGS", "标签"),
    ("COMMENT", "注释"),
]
_FILE_TABLE_HEADERS = [display_name for _key, display_name in _FILE_TABLE_COLUMNS]
_FILE_TABLE_COLUMN_INDEX = {key: index for index, (key, _display) in enumerate(_FILE_TABLE_COLUMNS)}

# 列索引常量：均按 key 查表得到，与列表顺序无关，因此重排上面的列表时这里无需改动。
_TREE_COL_NAME = _FILE_TABLE_COLUMN_INDEX["NAME"]
_TREE_COL_SPECIES = _FILE_TABLE_COLUMN_INDEX["SPECIES"]
_TREE_COL_BURST = _FILE_TABLE_COLUMN_INDEX["BURST"]
_TREE_COL_FOCUS = _FILE_TABLE_COLUMN_INDEX["FOCUS"]
_TREE_COL_STAR = _FILE_TABLE_COLUMN_INDEX["STAR"]
_TREE_COL_TAGS = _FILE_TABLE_COLUMN_INDEX["TAGS"]
_TREE_COL_SHUTTER = _FILE_TABLE_COLUMN_INDEX["SHUTTER"]
_TREE_COL_APERTURE = _FILE_TABLE_COLUMN_INDEX["APERTURE"]
_TREE_COL_ISO = _FILE_TABLE_COLUMN_INDEX["ISO"]
_TREE_COL_FOCAL = _FILE_TABLE_COLUMN_INDEX["FOCAL"]
_TREE_COL_COMMENT = _FILE_TABLE_COLUMN_INDEX["COMMENT"]
_TREE_COL_CAMERA = _FILE_TABLE_COLUMN_INDEX["CAMERA"]
_TREE_COL_LENS = _FILE_TABLE_COLUMN_INDEX["LENS"]
_TREE_COL_CAPTURE_TIME = _FILE_TABLE_COLUMN_INDEX["CAPTURE_TIME"]
_TREE_COL_SHARP = _FILE_TABLE_COLUMN_INDEX["SHARP"]
_TREE_COL_BIRD_SHARP = _FILE_TABLE_COLUMN_INDEX["BIRD_SHARP"]
_TREE_COL_AESTHETIC = _FILE_TABLE_COLUMN_INDEX["AESTHETIC"]
_TREE_COL_TITLE = _TREE_COL_COMMENT
_TREE_COL_COLOR = _TREE_COL_TAGS
_TREE_COL_STATE = _TREE_COL_AESTHETIC
_TREE_COL_COUNTRY = _TREE_COL_FOCUS
# 每个字符的像素宽度：列宽 = 字符数量 × 该常量
_TREE_COL_CHAR_PX = 16
_FILE_TAG_DISPLAY_SEPARATOR = "、"
_SUPERBIRDSTAMP_CAMERA_METADATA_TAGS = [
    "-IFD0:Model",
    "-EXIF:Model",
    "-XMP-tiff:Model",
    "-CameraModelName",
    "-Model",
    "-ExifIFD:DateTimeOriginal",
    "-EXIF:DateTimeOriginal",
    "-XMP-exif:DateTimeOriginal",
    "-DateTimeOriginal",
    "-ExifIFD:ExposureTime",
    "-EXIF:ExposureTime",
    "-XMP-exif:ExposureTime",
    "-Composite:ShutterSpeed",
    "-ExifIFD:ISO",
    "-EXIF:ISO",
    "-XMP-exif:PhotographicSensitivity",
    "-XMP-exif:ISOSpeedRatings",
    "-ExifIFD:FNumber",
    "-EXIF:FNumber",
    "-XMP-exif:FNumber",
    "-Composite:Aperture",
    "-ExifIFD:FocalLength",
    "-EXIF:FocalLength",
    "-XMP-exif:FocalLength",
    "-Composite:FocalLength",
    "-ExifIFD:FocalLengthIn35mmFormat",
    "-EXIF:FocalLengthIn35mmFormat",
    "-XMP-exif:FocalLengthIn35mmFormat",
    "-Composite:FocalLength35efl",
    "-ExifIFD:LensModel",
    "-EXIF:LensModel",
    "-Composite:LensModel",
    "-XMP-aux:LensModel",
    "-XMP-aux:Lens",
    "-XMP-exifEX:LensModel",
    "-LensModel",
    "-Lens",
]


def _merge_unique_text_groups(*groups: list[str]) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for item in group or []:
            text = str(item or "").strip()
            if not text or text in seen:
                continue
            seen.add(text)
            merged.append(text)
    return merged


_SUPERBIRDSTAMP_BROWSER_METADATA_TAGS = _merge_unique_text_groups(
    DEFAULT_METADATA_TAGS,
    _SUPERBIRDSTAMP_CAMERA_METADATA_TAGS,
)
_SUPERBIRDSTAMP_BROWSER_METADATA_TAGS_SET = frozenset(_SUPERBIRDSTAMP_BROWSER_METADATA_TAGS)

# 缩略图尺寸档位（像素）
# 后台元数据读取：每块最大文件数（分块顺序读取，提升取消响应性）
_METADATA_CHUNK_SIZE = 150
# 主线程元数据显示分批大小（越小越流畅，越大越快）
_META_APPLY_BATCH_SIZE = 64
_META_APPLY_TIME_BUDGET_MS = 12.0


def _env_int(name: str, default: int = 0) -> int:
    try:
        v = os.environ.get(name, "")
        if v is None or str(v).strip() == "":
            return default
        return int(str(v).strip())
    except Exception:
        return default


def _env_flag(name: str, default: bool = False) -> bool:
    v = os.environ.get(name, "")
    if v is None or str(v).strip() == "":
        return default
    return str(v).strip().lower() not in ("0", "false", "no", "off")


_DEBUG_FILE_LIST_LIMIT = max(0, _env_int("SuperViewer_DEBUG_FILE_LIST_LIMIT", 0))
_DEBUG_FILE_LIST_MATCH = (os.environ.get("SuperViewer_DEBUG_FILE_LIST_MATCH", "") or "").strip().lower()
_THUMB_PROFILE_ENABLED = _env_flag("SuperViewer_THUMB_PROFILE", False)
_THUMB_PROFILE_VERBOSE = _env_flag("SuperViewer_THUMB_PROFILE_VERBOSE", False)
_THUMB_PROFILE_REPORT_INTERVAL_S = max(0.25, _env_int("SuperViewer_THUMB_PROFILE_INTERVAL_MS", 1500) / 1000.0)
_THUMB_BOTTLENECK_SAMPLE_LIMIT = max(256, _env_int("SuperViewer_THUMB_BOTTLENECK_SAMPLE_LIMIT", 50000))
_PERSISTENT_THUMB_CACHE_START_DELAY_MS = max(
    500,
    _env_int("SuperViewer_PERSISTENT_THUMB_DELAY_MS", 1800),
)
_PERSISTENT_THUMB_CACHE_AUTO_LIMIT = max(
    0,
    _env_int("SuperViewer_PERSISTENT_THUMB_AUTO_LIMIT", 0),
)
_FAST_PREVIEW_COMMIT_DELAY_MS = max(
    60,
    _env_int("SuperViewer_FAST_PREVIEW_COMMIT_DELAY_MS", 140),
)

_ACTUAL_PATH_CACHE: dict[str, str] = {}
_THUMB_BOTTLENECK_LOCK = threading.Lock()
_THUMB_BOTTLENECK_SAMPLES: dict[str, list[float]] = {
    "decode_ms": [],
    "flush_ms": [],
    "ready_wait_ms": [],
    "viewport_ms": [],
}


def _thumb_profile_enabled() -> bool:
    return bool(_THUMB_PROFILE_ENABLED or perf_probes_enabled())


def _record_thumb_bottleneck_sample(metric: str, value_ms: float) -> None:
    if not _thumb_profile_enabled():
        return
    try:
        sample = float(value_ms)
    except Exception:
        return
    if sample <= 0.0:
        return
    with _THUMB_BOTTLENECK_LOCK:
        samples = _THUMB_BOTTLENECK_SAMPLES.setdefault(metric, [])
        if len(samples) >= _THUMB_BOTTLENECK_SAMPLE_LIMIT:
            return
        samples.append(sample)


def _log_thumb_bottleneck_summary() -> None:
    if not _thumb_profile_enabled():
        return
    with _THUMB_BOTTLENECK_LOCK:
        snapshot = {
            metric: list(samples)
            for metric, samples in _THUMB_BOTTLENECK_SAMPLES.items()
            if samples
        }
    if not snapshot:
        return
    for metric, samples in snapshot.items():
        ordered = sorted(samples)
        count = len(ordered)
        top_count = max(1, (count + 19) // 20)
        top_slice = ordered[-top_count:]
        p95 = ordered[max(0, count - top_count)]
        top_values = ",".join(f"{value:.1f}" for value in top_slice[-min(3, len(top_slice)):])
        _log.info(
            "[THUMB_PROFILE][summary] metric=%s samples=%s top5_count=%s avg=%.1fms p95=%.1fms top5_avg=%.1fms max=%.1fms top=%s",
            metric,
            count,
            top_count,
            sum(ordered) / max(1, count),
            p95,
            sum(top_slice) / max(1, len(top_slice)),
            top_slice[-1],
            top_values,
        )

_THUMB_SIZE_STEPS = [128, 256, 512, 1024, 2048]
_THUMB_CACHE_BASE_SIZE = max(_THUMB_SIZE_STEPS)
_JPEG_MIP_EXTENSIONS = frozenset({".jpg", ".jpeg"})
_STAR_SILVER_COLOR = "#c0c0c0"

# Lightroom 颜色标签 → (十六进制色, 列表/缩略图显示文本)
# 红=眼部对焦，绿=飞版；其余保持常规色名
_COLOR_LABEL_COLORS: dict[str, tuple[str, str]] = {
    "Red":    ("#c0392b", "眼焦"),
    "Yellow": ("#d4ac0d", "黄"),
    "Green":  ("#27ae60", "飞版"),
    "Blue":   ("#2980b9", "蓝"),
    "Purple": ("#8e44ad", "紫"),
    "White":  ("#bdc3c7", "白"),
    "Orange": ("#e67e22", "橙"),
}

# 对焦状态（XMP:Country 等）原始值 → 可读中文（精焦/合焦/偏移/失焦）
# 生成端只写 BEST/GOOD/BAD/WORST；中文值用于兼容已规范化的缓存/显示值。
_FOCUS_STATUS_DISPLAY: dict[str, str] = {
    "BEST": "精焦",
    "GOOD": "合焦",
    "BAD": "偏移",
    "WORST": "失焦",
}
_FOCUS_STATUS_DISPLAY_ORDER: tuple[str, ...] = ("精焦", "合焦", "偏移", "失焦")
_COLOR_SORT_ORDER: dict[str, int] = {
    k: i for i, k in enumerate(
        ["Red", "Orange", "Yellow", "Green", "Blue", "Purple", "White", ""]
    )
}

_FOCUS_STATUS_TEXT_COLORS: dict[str, str] = {
    "精焦": COLORS["success"],
    "合焦": COLORS["warning"],
    "偏移": "#4C8DFF",   # 原 #0051FF 在深色底上过暗
    "失焦": "#888888",
}
_FOCUS_FILTER_OPTIONS: tuple[str, ...] = _FOCUS_STATUS_DISPLAY_ORDER


def _format_optional_number(raw: str, fmt: str) -> str:
    """若 raw 可解析为数字则按 fmt 格式化，否则返回 strip 后的原文。"""
    s = str(raw).strip()
    if not s:
        return ""
    try:
        return fmt % float(s)
    except (ValueError, TypeError):
        return s


def _first_non_empty(*values):
    """返回首个非空 metadata 值，保留原始类型。"""
    for value in values:
        if value is None:
            continue
        if str(value).strip():
            return value
    return ""


def _normalise_metadata_tag_values(value) -> list[str]:
    """将 XMP/IPTC tag/subject 值收敛为有序去重字符串列表。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set, frozenset)):
        values = list(value)
    else:
        text = str(value or "").strip()
        if not text:
            return []
        values = text.split(";") if ";" in text else [text]
    result: list[str] = []
    seen: set[str] = set()
    for item in values:
        clean = str(item or "").strip()
        if not clean or clean in seen:
            continue
        seen.add(clean)
        result.append(clean)
    return result


def _metadata_tags_from_meta(meta: dict | None) -> list[str]:
    if not isinstance(meta, dict):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for key in (
        "tags",
        "photo_tags",
        "XMP-dc:Subject",
        "XMP-dc:subject",
        "XMP:Subject",
        "Subject",
        "subject",
        "subjects",
        "IPTC:Keywords",
        "Keywords",
    ):
        for tag in _normalise_metadata_tag_values(meta.get(key)):
            if tag in seen:
                continue
            seen.add(tag)
            result.append(tag)
    return result


def _metadata_tags_display(meta: dict | None) -> str:
    return _FILE_TAG_DISPLAY_SEPARATOR.join(_metadata_tags_from_meta(meta))


def _metadata_comment_from_meta(meta: dict | None) -> str:
    if not isinstance(meta, dict):
        return ""
    value = _first_non_empty(
        meta.get("comment"),
        meta.get("description"),
        meta.get("Description"),
        meta.get("XMP-dc:Description"),
        meta.get("XMP-dc:description"),
        meta.get("XMP:Description"),
        meta.get("IFD0:ImageDescription"),
        meta.get("EXIF:ImageDescription"),
        meta.get("ExifIFD:UserComment"),
        meta.get("EXIF:UserComment"),
        meta.get("UserComment"),
        meta.get("IFD0:XPComment"),
        meta.get("IPTC:Caption-Abstract"),
        meta.get("caption"),
    )
    return str(value or "").strip()


def _metadata_species_text(meta: dict | None) -> str:
    """鸟名（中文物种名），存于标题字段，兼容 report/superpicky 别名。"""
    return _metadata_text_from_candidates(
        meta,
        "bird_species_cn",
        "XMP-dc:Title",
        "XMP:Title",
        "Title",
        "IFD0:XPTitle",
        "XPTitle",
        "IPTC:ObjectName",
        "ObjectName",
        "title",
    )


@lru_cache(maxsize=512)
def _metadata_candidate_keys(keys: tuple[str, ...]) -> tuple[str, ...]:
    """列定义反复使用同一组别名；只缓存查找顺序，不保留任何照片内容。"""
    candidates = {}
    for key in keys:
        text = str(key or "").strip()
        if not text or text in candidates:
            continue
        if ":" in text or text.startswith("report."):
            candidates[text] = None
        else:
            candidates[f"XMP-superpicky:{text}"] = None
            candidates[text] = None
            candidates[f"report.{text}"] = None
    return tuple(candidates)


def _metadata_value_from_candidates(meta: dict | None, *keys: str):
    """Return first non-empty metadata value, including report/superpicky aliases."""
    if isinstance(meta, dict):
        for key in _metadata_candidate_keys(keys):
            value = meta.get(key)
            if value is not None and str(value).strip():
                return value
    return ""


def _metadata_text_from_candidates(meta: dict | None, *keys: str) -> str:
    return str(_metadata_value_from_candidates(meta, *keys) or "").strip()


def _format_burst_text(burst_position: int | None, burst_id: int | None) -> str:
    if burst_position is None and burst_id is None:
        return ""
    position_text = str(burst_position) if burst_position is not None else "-"
    id_text = str(burst_id) if burst_id is not None else "-"
    return f"({position_text}/{id_text})"


def _parse_positive_fraction_or_float(raw) -> float | None:
    """兼容 1/2000、0.0005、f/5.6 等常见 EXIF 数值文本。"""
    text = str(raw or "").strip()
    if not text:
        return None
    text = text.lower().replace("seconds", "").replace("second", "").replace("sec", "").strip()
    if text.startswith("f/"):
        text = text[2:].strip()
    if text.endswith("s"):
        text = text[:-1].strip()
    if "(" in text and ")" in text:
        text = text.split("(", 1)[0].strip()
    if not text:
        return None
    if "/" in text:
        left, _, right = text.partition("/")
        try:
            numerator = float(left.strip())
            denominator = float(right.strip())
        except (ValueError, TypeError):
            return None
        if denominator == 0:
            return None
        value = numerator / denominator
    else:
        try:
            value = float(text)
        except (ValueError, TypeError):
            return None
    return value if value > 0 else None


def _parse_optional_int(raw) -> int | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.upper().startswith("ISO"):
        text = text[3:].strip()
    try:
        value = int(float(text))
    except (ValueError, TypeError):
        return None
    return value if value >= 0 else None


def _format_shutter_value(raw) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    seconds = _parse_positive_fraction_or_float(raw)
    if seconds is None:
        return text
    inverse = 1.0 / seconds if seconds > 0 else 0.0
    if seconds < 1 and inverse >= 2:
        denominator = round(inverse)
        if denominator > 0:
            return f"1/{denominator}s"
    return f"{seconds:g}s"


def _format_iso_value(raw) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    iso_value = _parse_optional_int(raw)
    if iso_value is None:
        return text
    return str(iso_value)


def _format_aperture_value(raw) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    aperture_value = _parse_positive_fraction_or_float(raw)
    if aperture_value is None:
        return text
    return f"f/{aperture_value:g}"


def _format_focal_length_value(raw) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    lower = text.lower()
    if lower.endswith("mm") or text.endswith("毫米"):
        return text
    cleaned = (
        lower.replace("millimeters", "")
        .replace("millimeter", "")
        .replace("毫米", "")
        .replace("mm", "")
        .strip()
    )
    value = _parse_positive_fraction_or_float(cleaned)
    if value is None:
        return text
    return f"{value:g}mm"


def _format_capture_time_value(raw) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    # EXIF commonly stores "YYYY:MM:DD HH:MM:SS"; keep it compact and sortable.
    if len(text) >= 16 and text[4:5] == ":" and text[7:8] == ":":
        return f"{text[0:4]}/{text[5:7]}/{text[8:10]} {text[11:16]}"
    if "T" in text and len(text) >= 16:
        return text.replace("T", " ")[:16]
    return text


def _format_score_value(raw) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        return f"{float(text):.2f}".rstrip("0").rstrip(".")
    except (ValueError, TypeError):
        return text


# 列显示和合并报告共用同一组别名，先确定原图实际提供了哪些拍摄值。
_CAPTURE_FIELD_KEYS = {
    "shutter_speed": (
        "XMP-exif:ExposureTime", "shutter", "shutter_speed", "ExposureTime", "ShutterSpeed",
        "Composite:ShutterSpeed", "ExifIFD:ExposureTime", "EXIF:ExposureTime",
    ),
    "aperture": (
        "XMP-exif:FNumber", "aperture", "FNumber", "Aperture", "Composite:Aperture", "ExifIFD:FNumber",
        "EXIF:FNumber",
    ),
    "iso": (
        "XMP-exif:PhotographicSensitivity", "XMP-exif:ISOSpeedRatings", "iso", "ISO",
        "PhotographicSensitivity", "ISOSpeedRatings", "ExifIFD:ISO", "EXIF:ISO", "EXIF:ISOSpeedRatings",
    ),
    "focal_length": (
        "XMP-exif:FocalLength", "focal_length", "FocalLength", "Composite:FocalLength",
        "ExifIFD:FocalLength", "EXIF:FocalLength",
    ),
    "camera_model": (
        "XMP-tiff:Model", "camera_model", "CameraModelName", "Model", "IFD0:Model", "EXIF:Model",
    ),
    "lens_model": (
        "XMP-aux:LensModel", "XMP-aux:Lens", "XMP-exifEX:LensModel", "lens_model", "LensModel", "Lens",
        "Composite:LensModel", "ExifIFD:LensModel", "EXIF:LensModel",
    ),
    "date_time_original": (
        "XMP-exif:DateTimeOriginal", "XMP-xmp:CreateDate", "date_time_original", "DateTimeOriginal",
        "SubSecDateTimeOriginal", "CreateDate", "ExifIFD:DateTimeOriginal", "EXIF:DateTimeOriginal",
    ),
}


def _metadata_shutter_text(meta: dict | None) -> str:
    return _format_shutter_value(_metadata_value_from_candidates(meta, *_CAPTURE_FIELD_KEYS["shutter_speed"]))


def _metadata_aperture_text(meta: dict | None) -> str:
    return _format_aperture_value(_metadata_value_from_candidates(meta, *_CAPTURE_FIELD_KEYS["aperture"]))


def _metadata_iso_text(meta: dict | None) -> str:
    return _format_iso_value(_metadata_value_from_candidates(meta, *_CAPTURE_FIELD_KEYS["iso"]))


def _metadata_focal_length_text(meta: dict | None) -> str:
    return _format_focal_length_value(_metadata_value_from_candidates(meta, *_CAPTURE_FIELD_KEYS["focal_length"]))


def _metadata_camera_model_text(meta: dict | None) -> str:
    return _metadata_text_from_candidates(meta, *_CAPTURE_FIELD_KEYS["camera_model"])


def _metadata_lens_model_text(meta: dict | None) -> str:
    return _metadata_text_from_candidates(meta, *_CAPTURE_FIELD_KEYS["lens_model"])


def _metadata_capture_time_text(meta: dict | None) -> str:
    return _format_capture_time_value(_metadata_value_from_candidates(meta, *_CAPTURE_FIELD_KEYS["date_time_original"]))


def _metadata_sharpness_text(meta: dict | None) -> str:
    return _format_score_value(
        _metadata_value_from_candidates(
            meta,
            "XMP:City",
            "XMP-photoshop:City",
            "IPTC:City",
            "sharpness",
            "adj_sharpness",
            "head_sharp",
            "city",
        )
    )


def _metadata_aesthetic_text(meta: dict | None) -> str:
    return _format_score_value(
        _metadata_value_from_candidates(
            meta,
            "XMP:State",
            "XMP-photoshop:State",
            "IPTC:Province-State",
            "aesthetic",
            "adj_topiq",
            "state_province",
            "state",
        )
    )


def _metadata_focus_status_text(meta: dict | None) -> str:
    return _focus_status_to_display(
        _metadata_text_from_candidates(
            meta,
            "XMP:Country",
            "XMP-photoshop:Country",
            "XMP-photoshop:Country-PrimaryLocationName",
            "IPTC:Country-PrimaryLocationName",
            "focus_status",
            "country",
        )
    )


def _focus_status_to_display(raw: str) -> str:
    """对焦状态原始值 → 可读中文（精焦/合焦/偏移/失焦），已为中文则原样返回。"""
    s = str(raw).strip()
    if not s:
        return ""
    u = s.upper()
    if u in _FOCUS_STATUS_DISPLAY:
        return _FOCUS_STATUS_DISPLAY[u]
    if s in _FOCUS_STATUS_DISPLAY_ORDER:
        return s
    return s


def _focus_status_text_color(raw: str) -> str:
    """返回对焦状态文本色；未知状态使用次级文字色。"""
    status = _focus_status_to_display(raw)
    return _FOCUS_STATUS_TEXT_COLORS.get(status, COLORS["text_secondary"])


def _focus_status_brush(raw: str) -> "QBrush | None":
    status = _focus_status_to_display(raw)
    if not status:
        return None
    return QBrush(QColor(_focus_status_text_color(status)))


def _bird_sharp_brush(display: BirdSharpnessDisplay | None) -> "QBrush | None":
    style = display.style if display is not None else None
    return QBrush(QColor(style.color)) if style is not None else None


def _bird_sharp_sort_value(display: BirdSharpnessDisplay | None) -> tuple:
    # 未检测的排在最后；已检测按 清晰→可用→失焦→运动模糊→无鸟眼→无鸟，同级按模糊半径。
    if display is None:
        return (1, 0, 0.0)
    return (0, *display.sort_key())


def _qcolor_rgba_css(color_value: str, alpha: int) -> str:
    q = QColor(color_value)
    if not q.isValid():
        q = QColor(COLORS["text_secondary"])
    a = max(0, min(255, int(alpha)))
    return f"rgba({q.red()}, {q.green()}, {q.blue()}, {a})"


def _filter_badge_stylesheet(
    color_value: str,
    *,
    min_width: int = 42,
    checked_fg: str = "#f5f5f5",
) -> str:
    color = color_value or COLORS["text_secondary"]
    border = _qcolor_rgba_css(color, 180)
    bg = _qcolor_rgba_css(color, 28)
    hover_bg = _qcolor_rgba_css(color, 52)
    checked_bg = _qcolor_rgba_css(color, 108)
    return (
        "QToolButton {"
        f"font-size: 10px; padding: 1px 6px; min-width: {int(min_width)}px; "
        f"border-radius: 9px; border: 1px solid {border}; "
        f"background: {bg}; color: {color};"
        "}"
        "QToolButton:hover {"
        f"background: {hover_bg};"
        "}"
        "QToolButton:checked {"
        f"background: {checked_bg}; border: 1px solid {color}; color: {checked_fg};"
        "}"
    )


def apply_compact_filter_badge_menu(
    inline_buttons,
    menu_button,
    compact: bool,
    *,
    menu_text: str,
    menu_tooltip: str = "",
) -> None:
    """在空间不足时将一组过滤 badge 切换为单个下拉菜单按钮。"""
    for button in inline_buttons or ():
        if button is None:
            continue
        button.setVisible(not compact)
    if menu_button is None:
        return
    menu_button.setVisible(bool(compact))
    menu_button.setText(str(menu_text or ""))
    if menu_tooltip:
        menu_button.setToolTip(menu_tooltip)


def _focus_filter_button_stylesheet(status: str) -> str:
    color = _focus_status_text_color(status)
    checked_fg = "#111111" if _focus_status_to_display(status) == "合焦" else "#f5f5f5"
    return _filter_badge_stylesheet(color, min_width=42, checked_fg=checked_fg)


# 右键菜单策略兼容常量
try:
    _CustomContextMenu = Qt.ContextMenuPolicy.CustomContextMenu
except AttributeError:
    _CustomContextMenu = Qt.CustomContextMenu  # type: ignore[attr-defined]

try:
    _EventResize = QEvent.Type.Resize
    _EventShow = QEvent.Type.Show
    _EventHide = QEvent.Type.Hide
    _EventFocusOut = QEvent.Type.FocusOut
    _EventWindowDeactivate = QEvent.Type.WindowDeactivate
    _EventKeyPress = QEvent.Type.KeyPress
    _EventKeyRelease = QEvent.Type.KeyRelease
    _EventToolTip = QEvent.Type.ToolTip
    _EventWheel = QEvent.Type.Wheel
    _EventMouseButtonPress = QEvent.Type.MouseButtonPress
except AttributeError:
    _EventResize = QEvent.Resize  # type: ignore[attr-defined]
    _EventShow = QEvent.Show  # type: ignore[attr-defined]
    _EventHide = QEvent.Hide  # type: ignore[attr-defined]
    _EventFocusOut = QEvent.FocusOut  # type: ignore[attr-defined]
    _EventWindowDeactivate = QEvent.WindowDeactivate  # type: ignore[attr-defined]
    _EventKeyPress = QEvent.KeyPress  # type: ignore[attr-defined]
    _EventKeyRelease = QEvent.KeyRelease  # type: ignore[attr-defined]
    _EventToolTip = QEvent.ToolTip  # type: ignore[attr-defined]
    _EventWheel = QEvent.Wheel  # type: ignore[attr-defined]
    _EventMouseButtonPress = QEvent.MouseButtonPress  # type: ignore[attr-defined]

try:
    _PreciseTimer = Qt.TimerType.PreciseTimer
except AttributeError:
    _PreciseTimer = Qt.PreciseTimer  # type: ignore[attr-defined]

_KeyUp = getattr(Qt.Key, "Key_Up", None) or getattr(Qt, "Key_Up", None)
_KeyDown = getattr(Qt.Key, "Key_Down", None) or getattr(Qt, "Key_Down", None)
_KeyLeft = getattr(Qt.Key, "Key_Left", None) or getattr(Qt, "Key_Left", None)
_KeyRight = getattr(Qt.Key, "Key_Right", None) or getattr(Qt, "Key_Right", None)
_KeyDelete = getattr(Qt.Key, "Key_Delete", None) or getattr(Qt, "Key_Delete", None)
_KeyPeriod = getattr(Qt.Key, "Key_Period", None) or getattr(Qt, "Key_Period", None)
_KeyQ = getattr(Qt.Key, "Key_Q", None) or getattr(Qt, "Key_Q", None)
_KeyQuoteLeft = getattr(Qt.Key, "Key_QuoteLeft", None) or getattr(Qt, "Key_QuoteLeft", None)
_KeyAsciiTilde = getattr(Qt.Key, "Key_AsciiTilde", None) or getattr(Qt, "Key_AsciiTilde", None)
_KeyBracketLeft = getattr(Qt.Key, "Key_BracketLeft", None) or getattr(Qt, "Key_BracketLeft", None)
_KeyBracketRight = getattr(Qt.Key, "Key_BracketRight", None) or getattr(Qt, "Key_BracketRight", None)
_KeyRatingDigits = {}
for _digit in range(1, 6):
    _key = getattr(Qt.Key, f"Key_{_digit}", None) or getattr(Qt, f"Key_{_digit}", None)
    if _key is not None:
        _KeyRatingDigits[_key] = _digit
        try:
            _KeyRatingDigits[int(_key)] = _digit
        except Exception:
            pass
_ShiftModifier = (
    getattr(Qt.KeyboardModifier, "ShiftModifier", None)
    or getattr(Qt, "ShiftModifier", None)
)
_ControlModifier = (
    getattr(Qt.KeyboardModifier, "ControlModifier", None)
    or getattr(Qt, "ControlModifier", None)
)
_AltModifier = (
    getattr(Qt.KeyboardModifier, "AltModifier", None)
    or getattr(Qt, "AltModifier", None)
)
_MetaModifier = (
    getattr(Qt.KeyboardModifier, "MetaModifier", None)
    or getattr(Qt, "MetaModifier", None)
)
try:
    _WindowShortcut = Qt.ShortcutContext.WindowShortcut
except AttributeError:
    _WindowShortcut = Qt.WindowShortcut  # type: ignore[attr-defined]

try:
    _WidgetWithChildrenShortcut = Qt.ShortcutContext.WidgetWithChildrenShortcut
except AttributeError:
    _WidgetWithChildrenShortcut = Qt.WidgetWithChildrenShortcut  # type: ignore[attr-defined]


def _platform_copy_key_sequence() -> "QKeySequence":
    """Return the native Copy shortcut sequence for macOS / Windows."""
    standard_key = None
    standard_key_enum = getattr(QKeySequence, "StandardKey", None)
    if standard_key_enum is not None:
        standard_key = getattr(standard_key_enum, "Copy", None)
    if standard_key is None:
        standard_key = getattr(QKeySequence, "Copy", None)
    if standard_key is not None:
        try:
            bindings = QKeySequence.keyBindings(standard_key)
            if bindings:
                return bindings[0]
        except Exception:
            pass
        try:
            return QKeySequence(standard_key)
        except Exception:
            pass
    return QKeySequence("Ctrl+C")


def _platform_cut_key_sequence() -> "QKeySequence":
    """Return the native Cut shortcut sequence for macOS / Windows."""
    standard_key = None
    standard_key_enum = getattr(QKeySequence, "StandardKey", None)
    if standard_key_enum is not None:
        standard_key = getattr(standard_key_enum, "Cut", None)
    if standard_key is None:
        standard_key = getattr(QKeySequence, "Cut", None)
    if standard_key is not None:
        try:
            bindings = QKeySequence.keyBindings(standard_key)
            if bindings:
                return bindings[0]
        except Exception:
            pass
        try:
            return QKeySequence(standard_key)
        except Exception:
            pass
    return QKeySequence("Ctrl+X")


def _platform_paste_key_sequence() -> "QKeySequence":
    """Return the native Paste shortcut sequence for macOS / Windows."""
    standard_key = None
    standard_key_enum = getattr(QKeySequence, "StandardKey", None)
    if standard_key_enum is not None:
        standard_key = getattr(standard_key_enum, "Paste", None)
    if standard_key is None:
        standard_key = getattr(QKeySequence, "Paste", None)
    if standard_key is not None:
        try:
            bindings = QKeySequence.keyBindings(standard_key)
            if bindings:
                return bindings[0]
        except Exception:
            pass
        try:
            return QKeySequence(standard_key)
        except Exception:
            pass
    return QKeySequence("Ctrl+V")


def _key_sequence_native_text(sequence: "QKeySequence") -> str:
    try:
        native_format = QKeySequence.SequenceFormat.NativeText
    except AttributeError:
        native_format = QKeySequence.NativeText  # type: ignore[attr-defined]
    try:
        text = sequence.toString(native_format)
    except Exception:
        text = sequence.toString()
    if text:
        return text
    return "⌘C" if sys.platform == "darwin" else "Ctrl+C"


def _apply_context_menu_shortcut(action, sequence: "QKeySequence") -> None:
    """Attach a shortcut to a context-menu action and force it to be displayed."""
    if action is None:
        return
    action.setShortcut(sequence)
    try:
        action.setShortcutContext(_WidgetWithChildrenShortcut)
    except Exception:
        pass
    try:
        action.setShortcutVisibleInContextMenu(True)
        return
    except Exception:
        pass
    text = str(action.text() or "")
    if "\t" not in text:
        shortcut_text = _key_sequence_native_text(sequence)
        if shortcut_text:
            action.setText(f"{text}\t{shortcut_text}")


def _key_matches(value, key) -> bool:
    if key is None:
        return False
    if value == key:
        return True
    try:
        return int(value) == int(key)
    except Exception:
        return False

try:
    _StateSelected = QStyle.StateFlag.State_Selected
    _StateMouseOver = QStyle.StateFlag.State_MouseOver
except AttributeError:
    _StateSelected = QStyle.State_Selected  # type: ignore[attr-defined]
    _StateMouseOver = QStyle.State_MouseOver  # type: ignore[attr-defined]

try:
    _ElideRight = Qt.TextElideMode.ElideRight
except AttributeError:
    _ElideRight = Qt.ElideRight  # type: ignore[attr-defined]

try:
    _KeepAspectRatio = Qt.AspectRatioMode.KeepAspectRatio
except AttributeError:
    _KeepAspectRatio = Qt.KeepAspectRatio  # type: ignore[attr-defined]

try:
    _SmoothTransformation = Qt.TransformationMode.SmoothTransformation
except AttributeError:
    _SmoothTransformation = Qt.SmoothTransformation  # type: ignore[attr-defined]

# ── 系统文件管理器工具函数 ────────────────────────────────────────────────────────

def _path_key(path: str) -> str:
    """Normalize path for case-insensitive comparison on Windows."""
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def _thumb_cache_key(path: str) -> str:
    return _path_key(path)


def _thumb_disk_cache_dir() -> str:
    """Return persistent cache directory for thumbnails (cross-platform)."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
    else:
        base = os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache"))
    return os.path.join(base, "SuperViewer", "thumb_cache")


def _thumb_disk_cache_dir_for_path(path: str, selected_dir: str | None = None) -> str:
    if path:
        try:
            current_dir = os.path.dirname(os.path.normpath(os.path.abspath(path)))
            superpicky_dir = (
                _find_cache_superpicky_dir_for_file(path, selected_dir)
                if selected_dir
                else _find_superpicky_dir(current_dir)
            )
        except Exception:
            superpicky_dir = ""
        if superpicky_dir:
            return os.path.join(superpicky_dir, "thumb_cache")
    return _thumb_disk_cache_dir()


def _thumb_disk_cache_path(path: str, mtime: float, size: int, selected_dir: str | None = None) -> str:
    """Full path to cached thumbnail file; path must be absolute/normalized for stable key."""
    try:
        size_dir = str(int(size))
    except Exception:
        size_dir = str(size)
    cache_dir = os.path.join(_thumb_disk_cache_dir_for_path(path, selected_dir), size_dir)
    raw = f"{_path_key(path)}\0{mtime}\0{size}"
    name = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24] + ".jpg"
    return os.path.join(cache_dir, name)


def _meta_disk_cache_db_dir() -> str:
    """无 .superpicky 作用域时，文件派生元数据磁盘缓存的本机回退目录。"""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
    else:
        base = os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache"))
    return os.path.join(base, "SuperViewer", "meta_cache")


def _meta_disk_cache_db_path_for_file(path: str, selected_dir: str | None = None) -> str:
    """返回某图片文件的元数据磁盘缓存 db 路径。

    优先放在最近的 .superpicky/meta_cache 下（与 thumb_cache 同一作用域规则）；
    无可用 .superpicky 作用域时回退到本机应用缓存目录，便于外置盘/无 report.db 目录也能加速重访。
    """
    cache_dir = ""
    if path:
        try:
            superpicky_dir = _find_cache_superpicky_dir_for_file(path, selected_dir)
        except Exception:
            superpicky_dir = ""
        if superpicky_dir:
            cache_dir = os.path.join(superpicky_dir, "meta_cache")
    if not cache_dir:
        cache_dir = _meta_disk_cache_db_dir()
    return os.path.join(cache_dir, "meta_cache.db")


def _persistent_thumb_cache_max_size() -> int:
    override = _env_int("SuperViewer_PERSISTENT_THUMB_SIZE", 0)
    if override in (128, 256, 512, 1024, 2048):
        return override
    return get_persistent_thumb_max_size()


def _persistent_thumb_cache_sizes() -> list[int]:
    return get_persistent_thumb_sizes(_persistent_thumb_cache_max_size())


def _effective_persistent_thumb_cache_sizes(preferred_size: int | None = None) -> list[int]:
    sizes: list[int] = []
    seen: set[int] = set()
    for size in _persistent_thumb_cache_sizes():
        size_int = int(size)
        if size_int not in _THUMB_SIZE_STEPS or size_int in seen:
            continue
        seen.add(size_int)
        sizes.append(size_int)
    if preferred_size is not None:
        try:
            preferred = int(preferred_size)
        except Exception:
            preferred = 0
        if preferred in _THUMB_SIZE_STEPS and preferred not in seen:
            sizes.append(preferred)
    return sorted(sizes)


def _preferred_persistent_thumb_sizes_for_request(
    requested_size: int,
    candidate_sizes: list[int] | tuple[int, ...] | None = None,
) -> list[int]:
    if candidate_sizes is None:
        return get_preferred_persistent_thumb_sizes(requested_size, _persistent_thumb_cache_max_size())
    normalized = sorted(
        {
            int(size)
            for size in (candidate_sizes or [])
            if int(size) in _THUMB_SIZE_STEPS
        }
    )
    if not normalized:
        return []
    req = max(1, int(requested_size))
    larger = [size for size in normalized if size >= req]
    smaller = [size for size in normalized if size < req]
    return larger + list(reversed(smaller))


def _persistent_thumb_cache_worker_count() -> int:
    override = _env_int("SuperViewer_PERSISTENT_THUMB_WORKERS", 0)
    if override > 0:
        return max(1, override)
    return max(1, get_persistent_thumb_workers())


def _metadata_loader_worker_count() -> int:
    override = _env_int("SuperViewer_METADATA_WORKERS", 0)
    if override > 0:
        return max(1, override)
    return max(1, get_metadata_loader_workers())


def _analysis_worker_count() -> int:
    """Concurrent long-running analysis actions (e.g. bird sharpness) in the browser pool.

    Each holds a full-resolution decode (~0.3-0.5 GB for a 25-60 MP RAW), so the
    default stays small; the pool further caps it to leave metadata and
    thumbnail capacity free. ``SuperViewer_ANALYSIS_WORKERS`` overrides it.
    """
    return get_bird_sharpness_workers()


def _metadata_loader_idle_worker_count() -> int:
    cpu_count = max(1, os.cpu_count() or 1)
    # Metadata loading is dominated by exiftool + sidecar I/O.  Use more than
    # the reserved metadata budget when thumbnail generation is idle, but avoid
    # launching so many parallel exiftool/sidecar scans that an external disk
    # stalls before the first batch can report progress.
    idle_target = min(12, max(4, (cpu_count * 2 + 2) // 3))
    return max(_metadata_loader_worker_count(), min(cpu_count, idle_target))


def _metadata_loader_worker_count_for_thumbnail_state(thumbnail_work_active: bool) -> int:
    if _env_int("SuperViewer_METADATA_WORKERS", 0) > 0:
        return _metadata_loader_worker_count()
    if thumbnail_work_active:
        return _metadata_loader_worker_count()
    return _metadata_loader_idle_worker_count()


def _persistent_thumb_cache_dirname(size: int) -> str:
    return str(int(size))


_ANCESTOR_SUPERPICKY_MAX_VOLUME_DEPTH = 3


def _volume_root_for_path(path: str) -> str:
    if not path:
        return ""
    try:
        norm = os.path.normpath(os.path.abspath(path))
        drive, _tail = os.path.splitdrive(norm)
        if drive:
            return os.path.normpath(drive + os.sep)
        anchor = Path(norm).anchor
        return os.path.normpath(anchor or os.path.abspath(os.sep))
    except Exception:
        return ""


def _path_depth_from_volume_root(path: str) -> int:
    """Return path component count below the drive / filesystem root."""
    if not path:
        return 0
    try:
        # 跨平台读取 Windows 路径时按盘符/共享根计算，不能拼到 macOS 工作目录下。
        windows_path = PureWindowsPath(ntpath.normpath(path))
        if windows_path.is_absolute():
            return len(windows_path.parts) - 1
        norm = os.path.normpath(os.path.abspath(path))
        root = _volume_root_for_path(norm)
        if not root:
            return 0
        rel = os.path.relpath(norm, root)
    except Exception:
        return 0
    if not rel or rel == os.curdir:
        return 0
    return len([part for part in rel.split(os.sep) if part and part != os.curdir])


def _is_within_volume_root_depth(path: str, max_depth: int = _ANCESTOR_SUPERPICKY_MAX_VOLUME_DEPTH) -> bool:
    return _path_depth_from_volume_root(path) <= int(max_depth)


def _superpicky_report_db_path(superpicky_dir: str | None) -> str:
    if not superpicky_dir:
        return ""
    path = os.path.join(os.path.normpath(superpicky_dir), ReportDB.DB_FILENAME)
    return os.path.normpath(path) if os.path.isfile(path) else ""


def _iter_superpicky_dirs_upward(current_dir: str, max_levels: int | None = 6):
    if not current_dir:
        return
    candidate = os.path.normpath(current_dir)
    if os.path.basename(candidate) == ".superpicky" and os.path.isdir(candidate):
        yield candidate
        candidate = os.path.dirname(candidate)
    depth = 0
    while candidate:
        if max_levels is not None and depth > max_levels:
            break
        superpicky = os.path.join(candidate, ".superpicky")
        if os.path.isdir(superpicky):
            yield os.path.normpath(superpicky)
        parent = os.path.dirname(candidate)
        if parent == candidate:
            break
        candidate = parent
        depth += 1


def _find_superpicky_dir(current_dir: str, max_levels: int | None = 6) -> str:
    """向上查找最近的现有 .superpicky 目录；找不到时返回空字符串。

    这里只查找，不创建目录；缺失时由调用方按应用策略询问或自动创建。
    """
    if not current_dir:
        return ""
    for superpicky in _iter_superpicky_dirs_upward(current_dir, max_levels=max_levels):
        return superpicky
    return ""


def _superpicky_scope_allowed_for_selected_dir(
    superpicky_dir: str,
    selected_dir: str | None,
    *,
    require_report_db_for_ancestor: bool = True,
) -> bool:
    if not superpicky_dir:
        return False
    if not selected_dir:
        return True
    root_dir = os.path.dirname(os.path.normpath(superpicky_dir))
    selected = os.path.normpath(selected_dir)
    if _is_same_or_child_path(selected, root_dir):
        return True
    if _is_same_or_child_path(root_dir, selected):
        if not require_report_db_for_ancestor:
            return True
        return bool(_superpicky_report_db_path(superpicky_dir)) and _is_within_volume_root_depth(selected)
    # Actual files can be resolved outside the currently selected tree; in that
    # case use the file's own nearest scope rather than forcing the selected one.
    return True


def _find_cache_superpicky_dir_for_file(path: str, selected_dir: str | None = None) -> str:
    if not path:
        return ""
    # 缓存归属只由源文件决定：本目录及向上六层内最近的 .superpicky。
    # selected_dir 保留接口兼容；不套用报告数据库的存在性和目录深度限制。
    current_dir = os.path.dirname(os.path.normpath(os.path.abspath(path)))
    return _find_superpicky_dir(current_dir, max_levels=6)


def _find_report_superpicky_dir_for_file(path: str, selected_dir: str | None = None) -> str:
    if not path:
        return ""
    current_dir = os.path.dirname(os.path.normpath(os.path.abspath(path)))
    for superpicky_dir in _iter_superpicky_dirs_upward(current_dir):
        if not _superpicky_report_db_path(superpicky_dir):
            continue
        if _superpicky_scope_allowed_for_selected_dir(
            superpicky_dir,
            selected_dir,
            require_report_db_for_ancestor=True,
        ):
            return superpicky_dir
    return ""


def _report_root_dir_for_file(path: str, selected_dir: str | None = None) -> str:
    superpicky_dir = _find_report_superpicky_dir_for_file(path, selected_dir)
    return os.path.dirname(superpicky_dir) if superpicky_dir else ""


def _superpicky_cache_root_dir(current_dir: str | None) -> str:
    """返回持有 .superpicky 的 root 目录；找不到现有 .superpicky 时返回空。"""
    superpicky_dir = _find_superpicky_dir(current_dir or "")
    if not superpicky_dir:
        return ""
    return os.path.dirname(superpicky_dir)


def _superpicky_cache_root_dir_for_file(path: str, selected_dir: str | None = None) -> str:
    superpicky_dir = _find_cache_superpicky_dir_for_file(path, selected_dir)
    return os.path.dirname(superpicky_dir) if superpicky_dir else ""


def _preview_cache_target_for_file(path: str, current_dir: str | None) -> str:
    if not path:
        return ""
    superpicky_dir = (
        _find_cache_superpicky_dir_for_file(path, current_dir)
        if current_dir
        else _find_superpicky_dir(os.path.dirname(os.path.normpath(path)))
    )
    if not superpicky_dir:
        return ""
    preview_dir = os.path.join(superpicky_dir, "cache", "temp_preview")
    stem = os.path.splitext(os.path.basename(path))[0]
    if not stem:
        return ""
    return os.path.normpath(os.path.join(preview_dir, f"{stem}.jpg"))


def _existing_preview_cache_path_for_file(path: str, current_dir: str | None) -> str:
    preview_path = _preview_cache_target_for_file(path, current_dir)
    if preview_path and os.path.isfile(preview_path):
        return preview_path
    return ""


def _persistent_thumb_cache_filename_for_file(path: str, current_dir: str | None = None) -> str:
    """生成平铺缓存文件名，优先保留相对路径信息以避免子目录重名冲突。"""
    norm_path = os.path.normpath(path)
    name = ""
    if current_dir:
        try:
            rel = os.path.relpath(norm_path, os.path.normpath(current_dir))
        except Exception:
            rel = ""
        if rel and rel != os.curdir and rel != os.pardir and not rel.startswith(os.pardir + os.sep):
            name = rel.replace("\\", "__").replace("/", "__")
    if not name:
        name = os.path.basename(norm_path)
    if not name:
        digest = hashlib.sha1(_path_key(path).encode("utf-8")).hexdigest()[:12]
        return f"{digest}.thumb.jpg"
    for ch in '<>:"/\\|?*':
        name = name.replace(ch, "_")
    max_base_length = 180
    if len(name) > max_base_length:
        digest = hashlib.sha1(_path_key(path).encode("utf-8")).hexdigest()[:8]
        stem, ext = os.path.splitext(name)
        keep = max(24, max_base_length - len(ext) - len(digest) - 2)
        name = f"{stem[:keep]}__{digest}{ext}"
    return f"{name}.thumb.jpg"


@dataclass(frozen=True)
class _PersistentThumbPaths:
    """一张照片一次查找/生成共用的路径；不跨任务缓存，允许期间新增更近的目录。"""

    source: str
    scope: str
    filename: str

    @classmethod
    def resolve(cls, path, current_dir, selected_dir):
        scope = ""
        if path:
            scope = (_find_cache_superpicky_dir_for_file(path, selected_dir)
                     if selected_dir else _find_superpicky_dir(current_dir or ""))
        filename = _persistent_thumb_cache_filename_for_file(path, os.path.dirname(scope) or current_dir) if scope else ""
        return cls(path, scope, filename)

    def target(self, size):
        if not self.scope:
            return ""
        return os.path.join(self.scope, "thumb_cache", _persistent_thumb_cache_dirname(size), self.filename)

    def legacy(self, size):
        if not self.scope:
            return []
        directory = os.path.join(self.scope, "cache", f"thumb_cache_{int(size)}")
        digest = hashlib.sha1(_path_key(self.source).encode("utf-8")).hexdigest()
        return [os.path.join(directory, self.filename), os.path.join(directory, digest[:2], f"{digest}.jpg")]


def _legacy_persistent_thumb_cache_paths_for_file(
    path: str,
    current_dir: str | None,
    size: int,
    *,
    selected_dir: str | None = None,
) -> list[str]:
    if not current_dir or not path:
        return []
    return _PersistentThumbPaths.resolve(path, current_dir, selected_dir).legacy(size)


def _legacy_persistent_thumb_cache_path_for_file(
    path: str,
    current_dir: str | None,
    size: int,
    *,
    selected_dir: str | None = None,
) -> str:
    paths = _legacy_persistent_thumb_cache_paths_for_file(
        path,
        current_dir,
        size,
        selected_dir=selected_dir,
    )
    return paths[0] if paths else ""


def _persistent_thumb_cache_path_for_file(
    path: str,
    current_dir: str | None,
    size: int,
    *,
    selected_dir: str | None = None,
) -> str:
    return _PersistentThumbPaths.resolve(path, current_dir, selected_dir).target(size)


def _migrate_legacy_persistent_thumb_cache_path(target_path: str, legacy_path: str) -> str:
    """将旧的二级目录缓存迁移到新的平铺目录；失败时仍回退使用旧路径。"""
    if not target_path or not legacy_path or not os.path.isfile(legacy_path):
        return ""
    if os.path.isfile(target_path):
        return target_path
    try:
        os.makedirs(os.path.dirname(target_path), exist_ok=True)
        os.replace(legacy_path, target_path)
        try:
            os.rmdir(os.path.dirname(legacy_path))
        except Exception:
            pass
        return target_path
    except Exception:
        return legacy_path


def _thumb_source_stamp(path: str, auxiliary_path: str = "") -> float:
    stamp = 0.0
    for candidate in dict.fromkeys((path, auxiliary_path)):
        if not candidate:
            continue
        try:
            stamp = max(stamp, float(os.path.getmtime(candidate)))
        except Exception:
            continue
    return stamp


def _thumb_cache_image_dimensions(cache_path: str) -> tuple[int, int] | None:
    try:
        from PIL import Image
        with Image.open(cache_path) as img:
            return int(img.width), int(img.height)
    except Exception:
        return None


def _thumb_image_matches_size_for_source(
    source_path: str,
    width: int,
    height: int,
    size: int,
) -> bool:
    width = int(width)
    height = int(height)
    if width <= 0 or height <= 0:
        return False
    size_int = max(1, int(size))
    max_edge = max(width, height)
    if max_edge > size_int + 2:
        return False
    # 旧 RAW 缓存可能把 160px ThumbnailImage 写进 512/1024 目录，直接判失效重建。
    if Path(source_path).suffix.lower() in RAW_EXTENSIONS and max_edge < int(size_int * 0.75):
        return False
    return True


def _thumb_cache_image_matches_size(
    cache_path: str,
    source_path: str,
    size: int,
) -> bool:
    dims = _thumb_cache_image_dimensions(cache_path)
    if dims is None:
        return False
    width, height = dims
    return _thumb_image_matches_size_for_source(source_path, width, height, size)


def _existing_persistent_thumb_cache_path_for_exact_size(
    path: str,
    current_dir: str | None,
    size: int,
    source_stamp: float | None = None,
    *,
    selected_dir: str | None = None,
    existence_only: bool = False,
    cache_paths: _PersistentThumbPaths | None = None,
) -> str:
    cache_paths = cache_paths or _PersistentThumbPaths.resolve(path, current_dir, selected_dir)
    cache_path = cache_paths.target(size)
    if not cache_path:
        return ""
    if not os.path.isfile(cache_path):
        for legacy_path in cache_paths.legacy(size):
            if os.path.isfile(legacy_path):
                cache_path = _migrate_legacy_persistent_thumb_cache_path(cache_path, legacy_path)
                if cache_path and os.path.isfile(cache_path):
                    break
        else:
            return ""
    # Viewer 的目录重访只检查文件存在；内容损坏或源图变更由显式刷新修复。
    if existence_only:
        return cache_path
    if not _thumb_cache_image_matches_size(cache_path, path, size):
        return ""
    if source_stamp is None:
        source_stamp = _thumb_source_stamp(path)
    if source_stamp and source_stamp > 0:
        try:
            cache_stamp = float(os.path.getmtime(cache_path))
        except Exception:
            return ""
        if cache_stamp + 0.5 < source_stamp:
            return ""
    return cache_path


def _existing_persistent_thumb_cache_path_for_file(
    path: str,
    current_dir: str | None,
    *,
    requested_size: int,
    source_stamp: float | None = None,
    candidate_sizes: list[int] | tuple[int, ...] | None = None,
    selected_dir: str | None = None,
    existence_only: bool = False,
) -> str:
    cache_paths = _PersistentThumbPaths.resolve(path, current_dir, selected_dir)
    if not cache_paths.scope:
        return ""
    for size in _preferred_persistent_thumb_sizes_for_request(
        requested_size,
        candidate_sizes=candidate_sizes,
    ):
        cache_path = _existing_persistent_thumb_cache_path_for_exact_size(
            path,
            current_dir,
            size,
            source_stamp=source_stamp,
            selected_dir=selected_dir,
            existence_only=existence_only,
            cache_paths=cache_paths,
        )
        if cache_path:
            return cache_path
    return ""


def _write_persistent_thumb_cache_image(
    target_path: str,
    qimg: "QImage",
    source_stamp: float | None = None,
) -> bool:
    if not target_path or qimg is None or qimg.isNull():
        return False
    tmp_path = f"{target_path}.tmp-{os.getpid()}-{threading.get_ident()}"
    try:
        os.makedirs(os.path.dirname(target_path), exist_ok=True)
        if not qimg.save(tmp_path, "JPEG", 85):
            return False
        os.replace(tmp_path, target_path)
        tmp_path = ""
        if source_stamp and source_stamp > 0:
            try:
                os.utime(target_path, (source_stamp, source_stamp))
            except Exception:
                pass
        return True
    except Exception:
        return False
    finally:
        if tmp_path:
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _report_row_candidate_paths(row: dict, report_root: str) -> list[str]:
    candidates: list[str] = []
    if not isinstance(row, dict):
        return candidates
    base_dir = report_root or str(row.get("_report_root_dir") or "")
    for key in ("current_path", "_current_path_report_raw", "original_path"):
        text = str(row.get(key) or "").strip()
        if not text:
            continue
        text = text.replace("\\", os.sep).replace("/", os.sep)
        if os.path.isabs(text):
            candidates.append(os.path.normpath(text))
        elif base_dir:
            candidates.append(os.path.normpath(os.path.join(base_dir, text)))
    current_text = str(row.get("current_path") or "").strip().replace("\\", os.sep).replace("/", os.sep)
    original_text = str(row.get("original_path") or "").strip().replace("\\", os.sep).replace("/", os.sep)
    original_ext = Path(original_text).suffix if original_text else ""
    if current_text and original_ext:
        try:
            current_full = current_text if os.path.isabs(current_text) else os.path.join(base_dir, current_text)
            candidates.append(os.path.normpath(str(Path(current_full).with_suffix(original_ext))))
        except Exception:
            pass
    # 文件系统操作只登记会话内的真实路径，不改写报告中的原始字段。
    for candidate in tuple(candidates):
        actual = _get_cached_actual_path(candidate)
        if actual and actual not in candidates:
            candidates.append(actual)
    return candidates


def _report_row_matches_path(row: dict, path: str, report_root: str = "") -> bool:
    if not isinstance(row, dict) or not path:
        return False
    target_key = _path_key(path)
    if target_key and any(_path_key(candidate) == target_key for candidate in _report_row_candidate_paths(row, report_root)):
        return True
    has_path_fields = any(str(row.get(key) or "").strip() for key in ("current_path", "_current_path_report_raw", "original_path"))
    if has_path_fields:
        return False
    stem = Path(path).stem
    if stem and str(row.get("filename") or "").strip() == stem:
        return True
    for key in ("current_path", "_current_path_report_raw", "original_path"):
        text = str(row.get(key) or "").strip()
        if text and Path(text.replace("\\", os.sep).replace("/", os.sep)).stem == stem:
            return True
    return False


class _ReportScopeBuildCancelled(RuntimeError):
    """A directory scan was superseded while building its report lookup."""


def _check_report_scope_cancelled(should_cancel: Callable[[], bool] | None) -> None:
    if should_cancel is not None and should_cancel():
        raise _ReportScopeBuildCancelled()


class _IndexedReportCache(dict):
    """A report snapshot with a path index owned by the same directory scope.

    Row metadata may be edited in place; replace a row when changing its path or
    filename so mapping mutation invalidates the index. No process-global cache
    retains old directories. Plain dict callers remain supported by the lookup.
    """

    def __init__(self, cache=(), *, should_cancel=None, progress_callback=None):
        super().__init__(cache)
        self._path_rows = None
        self._pathless_stem_rows = None
        self._ensure_path_index(should_cancel, progress_callback)

    def _ensure_path_index(self, should_cancel=None, progress_callback=None) -> None:
        if self._path_rows is not None:
            return
        path_rows: dict[str, tuple[int, dict]] = {}
        pathless_stem_rows: dict[str, tuple[int, dict]] = {}
        for ordinal, row in enumerate(self.values()):
            if ordinal % 128 == 0:
                _check_report_scope_cancelled(should_cancel)
                if progress_callback is not None:
                    progress_callback()
            if not isinstance(row, dict):
                continue
            root = str(row.get("_report_root_dir") or "")
            for candidate in _report_row_candidate_paths(row, root):
                path_rows.setdefault(_path_key(candidate), (ordinal, row))
            if not any(str(row.get(key) or "").strip() for key in (
                "current_path", "_current_path_report_raw", "original_path",
            )):
                stem = str(row.get("filename") or "").strip()
                if stem:
                    pathless_stem_rows.setdefault(stem, (ordinal, row))
        _check_report_scope_cancelled(should_cancel)
        self._pathless_stem_rows = pathless_stem_rows
        self._path_rows = path_rows

    def _invalidate_path_index(self) -> None:
        self._path_rows = None
        self._pathless_stem_rows = None

    def __setitem__(self, key, value) -> None:
        super().__setitem__(key, value)
        self._invalidate_path_index()

    def __delitem__(self, key) -> None:
        super().__delitem__(key)
        self._invalidate_path_index()

    def clear(self) -> None:
        super().clear()
        self._invalidate_path_index()

    def pop(self, key, *default):
        value = super().pop(key, *default)
        self._invalidate_path_index()
        return value

    def popitem(self):
        value = super().popitem()
        self._invalidate_path_index()
        return value

    def setdefault(self, key, default=None):
        if key not in self:
            self[key] = default
        return self[key]

    def update(self, *args, **kwargs) -> None:
        # Invalidate first: dict.update can partially apply before raising.
        self._invalidate_path_index()
        super().update(*args, **kwargs)

    def __ior__(self, other):
        self.update(other)
        return self

    def copy(self):
        # The row objects are shared by a normal dict.copy too. Index maps are
        # published once and never edited; either copy invalidates only its own
        # references when its mapping changes, without rebuilding on GUI stores.
        copied = dict.__new__(_IndexedReportCache)
        dict.__init__(copied, self)
        copied._path_rows = self._path_rows
        copied._pathless_stem_rows = self._pathless_stem_rows
        return copied

    def row_for_path(self, path: str) -> dict | None:
        stem = Path(path).stem
        row = self.get(stem) if stem else None
        # Preserve the old explicit stem-key preference even when a different
        # earlier row has the same candidate path.
        if isinstance(row, dict) and _report_row_matches_path(row, path, str(row.get("_report_root_dir") or "")):
            return row
        self._ensure_path_index()
        path_match = self._path_rows.get(_path_key(path))
        stem_match = self._pathless_stem_rows.get(stem) if stem else None
        if path_match is None:
            return stem_match[1] if stem_match is not None else None
        if stem_match is not None and stem_match[0] < path_match[0]:
            return stem_match[1]
        return path_match[1]


def _index_report_cache(
    report_cache: dict | None,
    *,
    should_cancel: Callable[[], bool] | None = None,
    progress_callback: Callable[[], None] | None = None,
) -> _IndexedReportCache:
    if isinstance(report_cache, _IndexedReportCache):
        report_cache._ensure_path_index(should_cancel, progress_callback)
        return report_cache
    return _IndexedReportCache(
        report_cache or {},
        should_cancel=should_cancel,
        progress_callback=progress_callback,
    )


def _report_row_from_cache_for_path(path: str, report_cache: dict | None) -> dict | None:
    if not path or not isinstance(report_cache, dict):
        return None
    if isinstance(report_cache, _IndexedReportCache):
        return report_cache.row_for_path(path)
    stem = Path(path).stem
    if stem:
        row = report_cache.get(stem)
        if isinstance(row, dict) and _report_row_matches_path(row, path, str(row.get("_report_root_dir") or "")):
            return row
    for row in report_cache.values():
        if isinstance(row, dict) and _report_row_matches_path(row, path, str(row.get("_report_root_dir") or "")):
            return row
    return None


def _load_report_cache_for_root(
    report_root: str,
    *,
    should_cancel: Callable[[], bool] | None = None,
    progress_callback: Callable[[], None] | None = None,
) -> dict[str, dict]:
    _check_report_scope_cancelled(should_cancel)
    if not report_root:
        return {}
    db = ReportDB.open_if_exists(report_root)
    if not db:
        return {}
    cache: dict[str, dict] = {}
    try:
        for idx, row in enumerate(db.get_all_photos()):
            if idx % 128 == 0:
                _check_report_scope_cancelled(should_cancel)
                if progress_callback is not None:
                    progress_callback()
            if not isinstance(row, dict):
                continue
            r = _normalize_report_row_paths(dict(row))
            r["_report_root_dir"] = os.path.normpath(report_root)
            stem = str(r.get("filename") or "").strip()
            key = stem or f"__row_{idx}"
            if key in cache:
                key = f"{key}\0{idx}"
            cache[key] = r
    finally:
        db.close()
    return cache


def _merge_report_cache_rows(
    caches_by_root: dict[str, dict[str, dict]],
    *,
    should_cancel: Callable[[], bool] | None = None,
    progress_callback: Callable[[], None] | None = None,
) -> dict[str, dict]:
    merged: dict[str, dict] = {}
    stem_counts: dict[str, int] = {}
    rows: list[tuple[str, dict]] = []
    for report_root, cache in caches_by_root.items():
        for row in cache.values():
            if len(rows) % 128 == 0:
                _check_report_scope_cancelled(should_cancel)
                if progress_callback is not None:
                    progress_callback()
            if not isinstance(row, dict):
                continue
            stem = str(row.get("filename") or "").strip()
            if stem:
                stem_counts[stem] = stem_counts.get(stem, 0) + 1
            rows.append((report_root, row))
    for idx, (report_root, row) in enumerate(rows):
        if idx % 128 == 0:
            _check_report_scope_cancelled(should_cancel)
            if progress_callback is not None:
                progress_callback()
        stem = str(row.get("filename") or "").strip()
        if stem and stem_counts.get(stem, 0) == 1:
            key = stem
        else:
            key = f"{stem or 'row'}\0{idx}"
        out = dict(row)
        out.setdefault("_report_root_dir", os.path.normpath(report_root))
        merged[key] = out
    return _index_report_cache(
        merged, should_cancel=should_cancel, progress_callback=progress_callback,
    )


def _build_report_scope_maps_for_files(
    files: list[str],
    selected_dir: str | None,
    *,
    should_cancel: Callable[[], bool] | None = None,
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> tuple[dict[str, dict], dict[str, dict], dict[str, dict]]:
    """Match a directory snapshot in O(files + report rows), including misses."""
    caches_by_root: dict[str, dict[str, dict]] = {}
    roots_by_directory: dict[str, str] = {}
    report_row_by_path: dict[str, dict] = {}
    total = len(files or [])
    completed = 0
    progress_dir = str(selected_dir or "")

    def report_progress() -> None:
        if progress_callback is not None:
            progress_callback(completed, total, progress_dir)

    _check_report_scope_cancelled(should_cancel)
    report_progress()
    for raw_path in files or []:
        _check_report_scope_cancelled(should_cancel)
        norm_path = os.path.normpath(raw_path) if raw_path else ""
        completed += 1
        if completed % 128 == 0:
            report_progress()
        if not norm_path:
            continue
        parent_dir = os.path.dirname(norm_path)
        if parent_dir not in roots_by_directory:
            roots_by_directory[parent_dir] = _report_root_dir_for_file(norm_path, selected_dir)
        report_root = roots_by_directory[parent_dir]
        if not report_root:
            continue
        cache = caches_by_root.get(report_root)
        if cache is None:
            progress_dir = report_root
            report_progress()
            cache = _index_report_cache(
                _load_report_cache_for_root(
                    report_root, should_cancel=should_cancel, progress_callback=report_progress,
                ),
                should_cancel=should_cancel,
                progress_callback=report_progress,
            )
            caches_by_root[report_root] = cache
        row = _report_row_from_cache_for_path(norm_path, cache)
        if isinstance(row, dict):
            annotated = dict(row)
            annotated.setdefault("_report_root_dir", os.path.normpath(report_root))
            report_row_by_path[norm_path] = annotated
    full_report_cache = _merge_report_cache_rows(
        caches_by_root, should_cancel=should_cancel, progress_callback=report_progress,
    )
    selected_report_cache: dict[str, dict] = {}
    for idx, row in enumerate(report_row_by_path.values()):
        if idx % 128 == 0:
            _check_report_scope_cancelled(should_cancel)
        stem = str(row.get("filename") or "").strip()
        if stem and stem not in selected_report_cache:
            selected_report_cache[stem] = row
    selected_report_cache = _index_report_cache(
        selected_report_cache, should_cancel=should_cancel, progress_callback=report_progress,
    )
    _check_report_scope_cancelled(should_cancel)
    report_progress()
    return selected_report_cache, full_report_cache, report_row_by_path


def _resolve_thumb_source_path(path: str, report_cache: dict | None, current_dir: str | None) -> str:
    from app_common.video import is_video
    if is_video(path):
        return path
    norm_path = os.path.normpath(path)
    stem = Path(norm_path).stem
    if stem and isinstance(report_cache, dict):
        row = _report_row_from_cache_for_path(norm_path, report_cache)
        if isinstance(row, dict):
            temp_jpeg_path = str(row.get("temp_jpeg_path") or "").strip()
            if temp_jpeg_path:
                base_dir = str(row.get("_report_root_dir") or current_dir or "").strip()
                candidate = (
                    os.path.normpath(temp_jpeg_path)
                    if os.path.isabs(temp_jpeg_path)
                    else os.path.normpath(os.path.join(base_dir, temp_jpeg_path))
                    if base_dir
                    else ""
                )
                if candidate and os.path.isfile(candidate):
                    return candidate
    preview_path = _existing_preview_cache_path_for_file(norm_path, current_dir)
    return preview_path or norm_path


def _read_thumb_from_disk_cache(
    path: str,
    mtime: float,
    size: int,
    selected_dir: str | None = None,
) -> "QImage | None":
    """Load thumbnail from disk cache if present and valid; returns QImage or None."""
    cache_path = _thumb_disk_cache_path(path, mtime, size, selected_dir)
    if not os.path.isfile(cache_path):
        return None
    try:
        from PIL import Image
        img = Image.open(cache_path)
        img.load()
        w, h = img.size
        if w > size or h > size:
            img.thumbnail((size, size), Image.LANCZOS)
        if img.mode != "RGB":
            img = img.convert("RGB")
        data = img.tobytes("raw", "RGB")
        w, h = img.size
        if not _thumb_image_matches_size_for_source(path, w, h, size):
            return None
        qimg = QImage(data, w, h, w * 3, _QImageRGB888)
        return qimg.copy()
    except Exception:
        return None


# 只限制视口的临时哈希缓存，持久多档生成和手动刷新不经过此队列。
_THUMB_DISK_WRITER_LOCK = threading.Lock()
_THUMB_DISK_WRITER: _futures.ThreadPoolExecutor | None = None
_THUMB_DISK_WRITES: set[str] = set()
_THUMB_DISK_WRITE_BYTES = 0
_THUMB_DISK_WRITE_MAX_BYTES = 64 * 1024 * 1024
_THUMB_DISK_WRITE_MAX_ITEMS = 128


def _schedule_thumb_disk_cache_write(cache_path: str, qimg: "QImage") -> None:
    """慢盘下合并同一路径，满额只跳过临时写入，避免阻塞解码或无限积压大图。"""
    global _THUMB_DISK_WRITER, _THUMB_DISK_WRITE_BYTES
    size = _qimage_num_bytes(qimg)
    if not cache_path or not size:
        return
    key = _path_key(cache_path)

    def write(image):
        global _THUMB_DISK_WRITE_BYTES
        try:
            _write_persistent_thumb_cache_image(cache_path, image)
        finally:
            with _THUMB_DISK_WRITER_LOCK:
                _THUMB_DISK_WRITES.discard(key)
                _THUMB_DISK_WRITE_BYTES -= size

    with _THUMB_DISK_WRITER_LOCK:
        if (key in _THUMB_DISK_WRITES or len(_THUMB_DISK_WRITES) >= _THUMB_DISK_WRITE_MAX_ITEMS
                or _THUMB_DISK_WRITE_BYTES + size > _THUMB_DISK_WRITE_MAX_BYTES):
            return
        if _THUMB_DISK_WRITER is None:
            _THUMB_DISK_WRITER = _futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="thumb_disk")
        _THUMB_DISK_WRITES.add(key)
        _THUMB_DISK_WRITE_BYTES += size
        try:
            # 解码结果已持有像素，使用 Qt 写时复制，保存时在同目录原子替换。
            _THUMB_DISK_WRITER.submit(write, QImage(qimg))
        except Exception:
            _THUMB_DISK_WRITES.discard(key)
            _THUMB_DISK_WRITE_BYTES -= size


def _rgb_bytes_to_qimage(data: bytes, w: int, h: int) -> QImage:
    """将 thumb_stream 返回的 RGB 字节转为 QImage（主线程或 worker 线程均可）。"""
    return QImage(data, w, h, w * 3, _QImageRGB888).copy()


def _shutdown_thumb_disk_writer(wait: bool = True) -> None:
    global _THUMB_DISK_WRITER
    with _THUMB_DISK_WRITER_LOCK:
        executor = _THUMB_DISK_WRITER
        _THUMB_DISK_WRITER = None
    if executor is None:
        return
    try:
        executor.shutdown(wait=wait, cancel_futures=False)
    except Exception:
        pass


def _qimage_num_bytes(image: QImage | None) -> int:
    if image is None or image.isNull():
        return 0
    try:
        return int(image.sizeInBytes())
    except AttributeError:
        return int(image.byteCount())  # type: ignore[attr-defined]


def _scale_qimage_for_thumb(image: QImage, size: int) -> QImage:
    if image.isNull():
        return image
    if image.width() <= size and image.height() <= size:
        return image.copy()
    scaled = image.scaled(
        int(size),
        int(size),
        _KeepAspectRatio,
        _SmoothTransformation,
    )
    return scaled.copy()


def _thumbnail_loader_worker_count() -> int:
    try:
        override = int(str(os.environ.get("SuperViewer_THUMB_WORKERS", "")).strip() or "0")
    except Exception:
        override = 0
    if override > 0:
        return max(1, override)
    return max(1, get_thumbnail_loader_workers())


def _thumbnail_loader_batch_size(worker_count: int) -> int:
    try:
        override = int(str(os.environ.get("SuperViewer_THUMB_BATCH_SIZE", "")).strip() or "0")
    except Exception:
        override = 0
    if override > 0:
        return min(max(1, override), max(1, worker_count))
    return min(max(1, worker_count), max(4, (worker_count * 2 + 2) // 3))


def _get_cached_actual_path(path: str) -> str | None:
    if not path:
        return None
    actual = None
    seen = {_path_key(path)}
    # 连续目录改名保留原报告路径，经会话别名追到最新位置；循环或异常长链有界退出。
    for _ in range(32):
        next_path = _ACTUAL_PATH_CACHE.get(_path_key(actual or path))
        if not next_path:
            break
        if _path_key(next_path) in seen:
            return actual or os.path.normpath(next_path)
        actual = os.path.normpath(next_path)
        seen.add(_path_key(actual))
    return actual


def _set_cached_actual_path(source_path: str, actual_path: str) -> None:
    if not source_path or not actual_path:
        return
    _ACTUAL_PATH_CACHE[_path_key(source_path)] = os.path.normpath(actual_path)


def _is_same_or_child_path(parent: str, child: str) -> bool:
    """Whether child is parent itself or under parent."""
    try:
        parent_abs = os.path.normpath(os.path.abspath(parent))
        child_abs = os.path.normpath(os.path.abspath(child))
        if _path_key(parent_abs) == _path_key(child_abs):
            return True
        common = os.path.commonpath([parent_abs, child_abs])
        return _path_key(common) == _path_key(parent_abs)
    except Exception:
        return False


def _resolve_report_full_path(row: dict, report_root: str, fallback_dir: str) -> str | None:
    """Resolve full file path from report row current_path/original_path.

    report.db may have been created on Windows, so current_path / original_path
    can use backslashes as separators.  Normalise them to the OS-native separator
    before any path operation so that os.path.join / os.path.normpath work
    correctly on macOS/Linux.
    """
    cp = row.get("current_path")
    if not cp or not str(cp).strip():
        return None

    cp_text = str(cp).strip().replace("\\", os.sep)
    if os.path.isabs(cp_text):
        full_path = os.path.normpath(cp_text)
    else:
        base_dir = report_root or fallback_dir
        full_path = os.path.normpath(os.path.join(base_dir, cp_text))

    op = row.get("original_path")
    if op and str(op).strip():
        ext_orig = Path(str(op).strip().replace("\\", os.sep)).suffix
        if ext_orig:
            full_path = str(Path(full_path).with_suffix(ext_orig))
    return full_path


def _get_report_current_path_raw(row: dict) -> str:
    if not isinstance(row, dict):
        return ""
    raw = row.get("_current_path_report_raw")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    cp = row.get("current_path")
    return str(cp).strip() if cp is not None else ""


def _normalize_report_row_paths(row: dict) -> dict:
    if not isinstance(row, dict):
        return row
    out = dict(row)
    cp_text = str(out.get("current_path") or "").strip().replace("\\", os.sep)
    op_text = str(out.get("original_path") or "").strip().replace("\\", os.sep)
    out["_current_path_report_raw"] = cp_text
    if cp_text.lower().endswith(".xmp") and op_text:
        ext_orig = Path(op_text).suffix
        if ext_orig:
            normalized = str(Path(cp_text).with_suffix(ext_orig))
            if normalized != cp_text:
                out["current_path"] = normalized
                _log.info(
                    "[_normalize_report_row_paths] filename=%r current_path=%r normalized=%r original_path=%r",
                    out.get("filename"),
                    cp_text,
                    normalized,
                    op_text,
                )
    return out


def _norm_rel_path_for_match(path_text: str) -> str:
    """Normalize relative path text for prefix matching."""
    s = str(path_text or "").strip()
    if not s:
        return ""
    s = s.replace("/", os.sep).replace("\\", os.sep)
    s = os.path.normpath(s)
    while s.startswith("." + os.sep):
        s = s[2:]
    if s == ".":
        s = ""
    return os.path.normcase(s)


def _select_report_scope_files(
    selected_dir: str,
    report_root: str,
    full_report_cache: dict,
    *,
    recursive: bool = True,
) -> tuple[list, dict]:
    """Filter the full report cache to the selected directory or its subtree."""
    files: list = []
    selected_report_cache: dict = {}
    selected_dir = os.path.normpath(selected_dir)
    report_root = os.path.normpath(report_root)
    selected_rel = ""
    if _is_same_or_child_path(report_root, selected_dir):
        try:
            selected_rel = os.path.relpath(selected_dir, report_root)
        except Exception:
            selected_rel = ""
    selected_rel_norm = _norm_rel_path_for_match(selected_rel)

    for stem, row in sorted(full_report_cache.items(), key=lambda kv: (kv[0].lower() if kv[0] else "")):
        cp_text = str(row.get("current_path") or "").strip()
        if selected_rel_norm and cp_text and not os.path.isabs(cp_text):
            cp_norm = _norm_rel_path_for_match(cp_text)
            if cp_norm != selected_rel_norm and not cp_norm.startswith(selected_rel_norm + os.sep):
                continue
        full_path = _resolve_report_full_path(row, report_root, selected_dir)
        if not full_path:
            continue
        if is_apple_double_metadata_file(full_path):
            continue
        if not _is_same_or_child_path(selected_dir, full_path):
            continue
        if not recursive and _path_key(os.path.dirname(full_path)) != _path_key(selected_dir):
            continue
        files.append(full_path)
        selected_report_cache[stem] = row
    return files, selected_report_cache


def _exec_menu(menu: "QMenu", global_pos) -> None:
    """兼容 PyQt5/6 的 QMenu.exec() 调用。"""
    try:
        menu.exec(global_pos)
    except TypeError:
        menu.exec_(global_pos)  # type: ignore[attr-defined]


# ── RAW 缩略图工具函数 ─────────────────────────────────────────────────────────

def _get_raw_thumbnail(path: str) -> bytes | None:
    """从 RAW 文件中提取嵌入 JPEG 缩略图字节，失败返回 None。"""
    if Path(path).suffix.lower() not in RAW_EXTENSIONS:
        return None
    try:
        import piexif
        data = piexif.load(path)
        thumb = data.get("thumbnail")
        if isinstance(thumb, bytes) and len(thumb) > 100:
            return thumb
    except Exception:
        pass
    try:
        import rawpy
        with rawpy.imread(path) as rp:
            thumb = rp.extract_thumb()
        if thumb is None:
            return None
        if hasattr(rawpy, "ThumbFormat") and thumb.format == rawpy.ThumbFormat.JPEG:
            if isinstance(thumb.data, bytes):
                return thumb.data
    except Exception:
        pass
    return None


def _load_thumbnail_image(path: str, size: int, selected_dir: str | None = None, *,
                          cancelled=lambda: False, write_cache: bool = True,
                          mtime: float | None = None) -> "QImage | None":
    """
    线程安全的缩略图生成，返回 QImage（不使用 QPixmap）。
    先查磁盘缓存；未命中则调用 thumb_stream.load_thumbnail_rgb 解码，再异步写入磁盘缓存。
    """
    try:
        if mtime is None:
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                mtime = 0.0
        disk_cached = _read_thumb_from_disk_cache(path, mtime, size, selected_dir)
        if disk_cached is not None and not disk_cached.isNull():
            return disk_cached
        if cancelled():
            return None
        from app_common.video import is_video, video_thumbnail_rgb
        result = video_thumbnail_rgb(path, size, cancelled=cancelled) if is_video(path) else thumb_stream.load_thumbnail_rgb(path, size)
        if result is None or cancelled():
            return None
        data, w, h = result
        out = _rgb_bytes_to_qimage(data, w, h)
        if write_cache:
            cache_path = _thumb_disk_cache_path(path, mtime, size, selected_dir)
            _schedule_thumb_disk_cache_write(cache_path, out)
        return out
    except Exception:
        return None


# ── 可排序树节点 ───────────────────────────────────────────────────────────────

def _collect_image_files_impl(dir_path: str, recursive: bool, *, cancelled=None) -> list:
    """
    收集目录下支持的图像文件路径。
    recursive=True 时递归遍历所有子目录；不进入以 . 开头的目录（如 .superpicky）。
    """
    files: list = []
    try:
        if recursive:
            for root, dirs, names in os.walk(dir_path, topdown=True):
                if cancelled is not None and cancelled():
                    return []
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                for name in sorted(names, key=str.lower):
                    if cancelled is not None and cancelled():
                        return []
                    if (
                        not is_apple_double_metadata_file(name)
                        and Path(name).suffix.lower() in IMAGE_EXTENSIONS
                    ):
                        files.append(os.path.join(root, name))
        else:
            for entry in sorted(os.scandir(dir_path), key=lambda e: e.name.lower()):
                if cancelled is not None and cancelled():
                    return []
                if (
                    entry.is_file()
                    and not is_apple_double_metadata_file(entry.name)
                    and Path(entry.name).suffix.lower() in IMAGE_EXTENSIONS
                ):
                    files.append(entry.path)
    except (PermissionError, OSError):
        pass
    return files


# ── 目录树浏览器 ───────────────────────────────────────────────────────────────


__all__ = [name for name in globals() if not name.startswith('__')]
