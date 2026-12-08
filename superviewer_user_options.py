# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import os
import re
import sys
import threading

from .metadata_badges import METADATA_BADGE_DEFAULT_OPTIONS, normalize_metadata_badge_options

USER_OPTIONS_FILENAME = "SuperViewerUser.cfg"
PERSISTENT_THUMB_SIZE_LEVELS = (128, 256, 512, 1024, 2048)
KEY_NAVIGATION_FPS_OPTIONS = (1, 2, 4, 8, 10, 12, 13, 15, 20, 24, 25, 30, 40, 45, 50, 60, 120)
KEY_PERF_PROBES_ENABLED = "perf_probes_enabled"
KEY_BIRD_HOVER_COLOR = "bird_hover_color"
KEY_METADATA_MEMORY_MB = "metadata_memory_mb"
METADATA_MEMORY_DEFAULT_MB = 256
METADATA_MEMORY_MIN_MB = 64
METADATA_MEMORY_MAX_MB = 4096
# Birds measured per photo by bird sharpness; 0 = no limit (birds on the focus box go first when limited).
KEY_BIRD_SHARPNESS_MAX_BIRDS = "bird_sharpness_max_birds"
BIRD_SHARPNESS_MAX_BIRDS_LIMIT = 999
# 调度选项不参与图像分析参数或算法版本；0 沿用自动并发。
KEY_BIRD_SHARPNESS_WORKERS = "bird_sharpness_workers"
BIRD_SHARPNESS_WORKERS_MAX = 64
# How bird sharpness reads blur from the strongest edges: "standard" (default) or "dense".
KEY_BIRD_SHARPNESS_EDGE_ESTIMATOR = "bird_sharpness_edge_estimator"
BIRD_SHARPNESS_EDGE_ESTIMATORS = ("standard", "dense")
# No-bird tiling. Whole image (no focus point): tile side in px. Manual focus: tiles of the
# frame centre (side % of the frame), the sharpest % of the measurable tiles decide.
KEY_BIRD_SHARPNESS_FULL_TILE = "bird_sharpness_full_tile"
KEY_BIRD_SHARPNESS_MF_CENTER = "bird_sharpness_mf_center"
KEY_BIRD_SHARPNESS_MF_CENTER_PERCENT = "bird_sharpness_mf_center_percent"
KEY_BIRD_SHARPNESS_MF_TILE = "bird_sharpness_mf_tile"
KEY_BIRD_SHARPNESS_MF_SHARPEST_PERCENT = "bird_sharpness_mf_sharpest_percent"
# Detection models (file names, "auto" = the built-in choice) and SAM2 mask refinement ("" = off).
KEY_BIRD_SHARPNESS_DETECTOR = "bird_sharpness_detector"
KEY_BIRD_SHARPNESS_SAM_MODEL = "bird_sharpness_sam_model"
KEY_BIRD_SHARPNESS_SAM_SCOPE = "bird_sharpness_sam_scope"
BIRD_SHARPNESS_SAM_SCOPES = ("all", "rechecked")  # all (default): every detected bird
# Measured pixels of each bird ("outline" = segmentation / SAM mask, "box" = the whole box core) and
# whether the rest of the bird's crop is painted grey (114) before measuring.
KEY_BIRD_SHARPNESS_PIXELS = "bird_sharpness_pixels"
BIRD_SHARPNESS_PIXELS = ("outline", "box")
KEY_BIRD_SHARPNESS_GREY_FILL = "bird_sharpness_grey_fill"
# Ignore detected birds whose box long side (full-resolution px) is below this; 0 = keep every bird.
KEY_BIRD_SHARPNESS_MIN_BIRD_SIDE = "bird_sharpness_min_bird_side"
# Enhanced bird search when no bird is found: zoomed overlapping windows over the centre region.
KEY_BIRD_SHARPNESS_ENH_MODE = "bird_sharpness_enhanced_mode"
BIRD_SHARPNESS_ENH_MODES = ("off", "manual", "nobird")
KEY_BIRD_SHARPNESS_ENH_REGION_PERCENT = "bird_sharpness_enhanced_region_percent"
KEY_BIRD_SHARPNESS_ENH_GRID = "bird_sharpness_enhanced_grid"
KEY_BIRD_SHARPNESS_ENH_IMGSZ = "bird_sharpness_enhanced_imgsz"
KEY_BIRD_SHARPNESS_ENH_MIN_CONF_PERCENT = "bird_sharpness_enhanced_min_conf_percent"
KEY_BIRD_SHARPNESS_ENH_LIFT = "bird_sharpness_enhanced_lift"
# Which pixels are measured: the camera's embedded JPEG (SuperViewer default), the RAW decode
# (bird_sharpness.params.AnalysisParams / CLI default, thresholds calibrated on it) or the denoised rendering.
KEY_BIRD_SHARPNESS_IMAGE_SOURCE = "bird_sharpness_image_source"
BIRD_SHARPNESS_IMAGE_SOURCES = ("jpeg", "raw", "denoised")
_MODEL_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\.pt$")
KEY_BIRD_SHARPNESS_DETECT_LONG_EDGE = "bird_sharpness_detect_long_edge"
KEY_BIRD_SHARPNESS_DETECT_IMGSZ = "bird_sharpness_detect_imgsz"
KEY_BIRD_SHARPNESS_DETECT_CONF_PERCENT = "bird_sharpness_detect_conf_percent"
KEY_BIRD_SHARPNESS_DUPLICATE_BOX_PERCENT = "bird_sharpness_duplicate_box_percent"
KEY_BIRD_SHARPNESS_DUPLICATE_MASK_PERCENT = "bird_sharpness_duplicate_mask_percent"
KEY_BIRD_SHARPNESS_EXCLUDE_BIRDS = "bird_sharpness_exclude_birds"
KEY_BIRD_SHARPNESS_FLOCK_MODE = "bird_sharpness_flock_mode"
# key -> (default, min, max); keep in step with bird_sharpness.params.AnalysisParams
BIRD_SHARPNESS_INT_LIMITS = {
    KEY_BIRD_SHARPNESS_DETECT_LONG_EDGE: (1024, 640, 4096),
    KEY_BIRD_SHARPNESS_DETECT_IMGSZ: (640, 320, 2048),
    KEY_BIRD_SHARPNESS_DETECT_CONF_PERCENT: (25, 5, 95),
    KEY_BIRD_SHARPNESS_DUPLICATE_BOX_PERCENT: (70, 1, 100),
    KEY_BIRD_SHARPNESS_DUPLICATE_MASK_PERCENT: (70, 1, 100),
    KEY_BIRD_SHARPNESS_EXCLUDE_BIRDS: (1, 0, 1),

    KEY_BIRD_SHARPNESS_FULL_TILE: (1024, 128, 4096),
    KEY_BIRD_SHARPNESS_MF_CENTER: (1, 0, 1),
    KEY_BIRD_SHARPNESS_MF_CENTER_PERCENT: (50, 10, 100),
    KEY_BIRD_SHARPNESS_MF_TILE: (256, 32, 2048),
    KEY_BIRD_SHARPNESS_MF_SHARPEST_PERCENT: (10, 1, 100),
    KEY_BIRD_SHARPNESS_ENH_REGION_PERCENT: (70, 20, 100),
    KEY_BIRD_SHARPNESS_ENH_GRID: (2, 1, 6),
    KEY_BIRD_SHARPNESS_ENH_IMGSZ: (1024, 320, 2048),
    KEY_BIRD_SHARPNESS_ENH_MIN_CONF_PERCENT: (50, 5, 95),
    KEY_BIRD_SHARPNESS_ENH_LIFT: (1, 0, 1),
    KEY_BIRD_SHARPNESS_GREY_FILL: (0, 0, 1),
    KEY_BIRD_SHARPNESS_MIN_BIRD_SIDE: (0, 0, 4096),
}
# key -> (default, allowed values or None for a model file name)
BIRD_SHARPNESS_TEXT_CHOICES = {
    KEY_BIRD_SHARPNESS_FLOCK_MODE: ("auto", ("auto", "always", "off")),
    KEY_BIRD_SHARPNESS_DETECTOR: ("auto", None),
    KEY_BIRD_SHARPNESS_SAM_MODEL: ("", None),
    KEY_BIRD_SHARPNESS_SAM_SCOPE: ("all", BIRD_SHARPNESS_SAM_SCOPES),
    KEY_BIRD_SHARPNESS_ENH_MODE: ("off", BIRD_SHARPNESS_ENH_MODES),
    KEY_BIRD_SHARPNESS_PIXELS: ("outline", BIRD_SHARPNESS_PIXELS),
    KEY_BIRD_SHARPNESS_IMAGE_SOURCE: ("jpeg", BIRD_SHARPNESS_IMAGE_SOURCES),
}
# bird_sharpness.params.AnalysisParams.as_params() name -> user option key (the one mapping between them)
BIRD_SHARPNESS_PARAM_KEYS = {
    "detect_long_edge": KEY_BIRD_SHARPNESS_DETECT_LONG_EDGE,
    "detect_imgsz": KEY_BIRD_SHARPNESS_DETECT_IMGSZ,
    "detect_conf_percent": KEY_BIRD_SHARPNESS_DETECT_CONF_PERCENT,
    "duplicate_box_percent": KEY_BIRD_SHARPNESS_DUPLICATE_BOX_PERCENT,
    "duplicate_mask_percent": KEY_BIRD_SHARPNESS_DUPLICATE_MASK_PERCENT,
    "exclude_birds": KEY_BIRD_SHARPNESS_EXCLUDE_BIRDS,
    "flock_mode": KEY_BIRD_SHARPNESS_FLOCK_MODE,

    "max_birds": KEY_BIRD_SHARPNESS_MAX_BIRDS, "edge_estimator": KEY_BIRD_SHARPNESS_EDGE_ESTIMATOR,
    "detector": KEY_BIRD_SHARPNESS_DETECTOR, "sam_model": KEY_BIRD_SHARPNESS_SAM_MODEL,
    "sam_scope": KEY_BIRD_SHARPNESS_SAM_SCOPE, "enh_mode": KEY_BIRD_SHARPNESS_ENH_MODE,
    "enh_region_percent": KEY_BIRD_SHARPNESS_ENH_REGION_PERCENT, "enh_grid": KEY_BIRD_SHARPNESS_ENH_GRID,
    "enh_imgsz": KEY_BIRD_SHARPNESS_ENH_IMGSZ, "enh_min_conf_percent": KEY_BIRD_SHARPNESS_ENH_MIN_CONF_PERCENT,
    "enh_lift": KEY_BIRD_SHARPNESS_ENH_LIFT, "full_tile": KEY_BIRD_SHARPNESS_FULL_TILE,
    "mf_center": KEY_BIRD_SHARPNESS_MF_CENTER, "mf_center_percent": KEY_BIRD_SHARPNESS_MF_CENTER_PERCENT,
    "mf_tile": KEY_BIRD_SHARPNESS_MF_TILE, "mf_sharpest_percent": KEY_BIRD_SHARPNESS_MF_SHARPEST_PERCENT,
    "bird_pixels": KEY_BIRD_SHARPNESS_PIXELS, "grey_fill": KEY_BIRD_SHARPNESS_GREY_FILL,
    "min_bird_side": KEY_BIRD_SHARPNESS_MIN_BIRD_SIDE, "image_source": KEY_BIRD_SHARPNESS_IMAGE_SOURCE,
}
_BOOL_PARAMS = ("mf_center", "enh_lift", "grey_fill", "exclude_birds")
DENOISE_DEFAULT_OPTIONS = {
    "denoise_output_mode": "source_subdir",
    "denoise_subdir": "denoised",
    "denoise_output_directory": "",
    "denoise_format": "tiff",
    "denoise_strength": 100,
    "denoise_chroma_strength": 100,
    "denoise_device": "auto",
    "denoise_workers": 2,
}

PHOTO_EDIT_DEFAULT_OPTIONS = {
    "photo_edit_output_mode": "source_subdir",
    "photo_edit_subdir": "edited",
    "photo_edit_output_directory": "",
    "photo_edit_format": "tiff",
    "photo_edit_memory_mb": 512,
    "photo_edit_disk_mb": 1024,
}

VIDEO_FRAME_DEFAULT_OPTIONS = {
    "video_frame_output_mode": "source_subdir",
    "video_frame_output_directory": "",
    "video_frame_suffix": "_Frames",
}

_OPTIONS_LOCK = threading.RLock()
_DEFAULT_CPU_COUNT = max(1, os.cpu_count() or 1)
_DEFAULT_METADATA_WORKERS = max(1, min(8, _DEFAULT_CPU_COUNT // 4 or 1))
_DEFAULT_PERSISTENT_THUMB_WORKERS = max(1, _DEFAULT_CPU_COUNT - _DEFAULT_METADATA_WORKERS)
_DEFAULT_OPTIONS = {
    KEY_BIRD_HOVER_COLOR: "#FF0000",
    "thumbnail_loader_workers": _DEFAULT_CPU_COUNT,
    "metadata_loader_workers": _DEFAULT_METADATA_WORKERS,
    KEY_METADATA_MEMORY_MB: METADATA_MEMORY_DEFAULT_MB,
    "persistent_thumb_workers": _DEFAULT_PERSISTENT_THUMB_WORKERS,
    "persistent_thumb_max_size": 128,
    "key_navigation_fps": 24,
    "keep_view_on_switch": 1,
    KEY_PERF_PROBES_ENABLED: 0,
    KEY_BIRD_SHARPNESS_MAX_BIRDS: 0,
    KEY_BIRD_SHARPNESS_WORKERS: 0,
    KEY_BIRD_SHARPNESS_EDGE_ESTIMATOR: "standard",
    **{key: limits[0] for key, limits in BIRD_SHARPNESS_INT_LIMITS.items()},
    **{key: choice[0] for key, choice in BIRD_SHARPNESS_TEXT_CHOICES.items()},
    **DENOISE_DEFAULT_OPTIONS,
    **PHOTO_EDIT_DEFAULT_OPTIONS,
    **VIDEO_FRAME_DEFAULT_OPTIONS,
    **METADATA_BADGE_DEFAULT_OPTIONS,
}
_RUNTIME_OPTIONS = dict(_DEFAULT_OPTIONS)


def _get_app_dir() -> str:
    if getattr(sys, "frozen", False):
        app_dir = os.path.dirname(os.path.abspath(sys.executable))
    else:
        app_dir = os.path.dirname(os.path.abspath(sys.argv[0]))
    if not app_dir:
        app_dir = os.getcwd()
    return app_dir


def get_user_state_dir() -> str:
    """源码版和打包版共用用户状态目录，保持已有历史文件的位置。"""
    if sys.platform.startswith("win"):
        base_dir = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base_dir, "SuperViewer")
    if sys.platform == "darwin":
        return os.path.join(os.path.expanduser("~"), "Library", "Application Support", "SuperViewer")
    return os.path.join(os.path.expanduser("~"), ".superviewer")


def get_user_config_dir() -> str:
    """返回与安装目录、版本无关的可写配置目录。"""
    return os.path.join(get_user_state_dir(), "Config")


def get_user_options_path() -> str:
    return os.path.join(get_user_config_dir(), USER_OPTIONS_FILENAME)


def valid_denoise_subdir(value) -> bool:
    """子目录是单个跨平台名称，禁止路径逃逸和 Windows 保留文件名。"""
    return (isinstance(value, str) and bool(value) and value == value.strip()
            and value not in {".", ".."} and not value.endswith(".")
            and not any(ord(c) < 32 or c in '<>:"/\\|?*' for c in value)
            and not re.match(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", value, re.I))


def valid_video_frame_suffix(value) -> bool:
    """A suffix appended to a file stem, never a path; empty means no suffix."""
    return (isinstance(value, str) and len(value) <= 64
            and not value.endswith((".", " "))
            and not any(ord(c) < 32 or c in '<>:"/\\|?*' for c in value))


def normalize_user_options(data: dict | None) -> dict[str, int | str]:
    source = data if isinstance(data, dict) else {}
    normalized = dict(_DEFAULT_OPTIONS)
    metadata_missing = "metadata_loader_workers" not in source
    persistent_missing = "persistent_thumb_workers" not in source

    try:
        value = int(source.get("thumbnail_loader_workers", normalized["thumbnail_loader_workers"]) or 0)
    except Exception:
        value = normalized["thumbnail_loader_workers"]
    normalized["thumbnail_loader_workers"] = max(1, value)

    try:
        value = int(source.get("metadata_loader_workers", normalized["metadata_loader_workers"]) or 0)
    except Exception:
        value = normalized["metadata_loader_workers"]
    normalized["metadata_loader_workers"] = max(1, value)

    try:
        value = int(source.get(KEY_METADATA_MEMORY_MB, METADATA_MEMORY_DEFAULT_MB))
    except (TypeError, ValueError, OverflowError):
        value = METADATA_MEMORY_DEFAULT_MB
    normalized[KEY_METADATA_MEMORY_MB] = max(METADATA_MEMORY_MIN_MB, min(METADATA_MEMORY_MAX_MB, value))

    try:
        value = int(source.get("persistent_thumb_workers", normalized["persistent_thumb_workers"]) or 0)
    except Exception:
        value = normalized["persistent_thumb_workers"]
    if metadata_missing and not persistent_missing and value == _DEFAULT_CPU_COUNT:
        value = normalized["persistent_thumb_workers"]
    normalized["persistent_thumb_workers"] = max(1, value)

    try:
        value = int(source.get("persistent_thumb_max_size", normalized["persistent_thumb_max_size"]) or 0)
    except Exception:
        value = normalized["persistent_thumb_max_size"]
    if value not in PERSISTENT_THUMB_SIZE_LEVELS:
        value = normalized["persistent_thumb_max_size"]
    normalized["persistent_thumb_max_size"] = value

    try:
        value = int(source.get("key_navigation_fps", normalized["key_navigation_fps"]) or 0)
    except Exception:
        value = normalized["key_navigation_fps"]
    if value not in KEY_NAVIGATION_FPS_OPTIONS:
        value = normalized["key_navigation_fps"]
    normalized["key_navigation_fps"] = value

    try:
        value = int(source.get("keep_view_on_switch", 1) or 0)
    except Exception:
        value = 1
    normalized["keep_view_on_switch"] = max(0, min(1, value))

    try:
        value = int(source.get(KEY_PERF_PROBES_ENABLED, normalized[KEY_PERF_PROBES_ENABLED]) or 0)
    except Exception:
        value = normalized[KEY_PERF_PROBES_ENABLED]
    normalized[KEY_PERF_PROBES_ENABLED] = max(0, min(1, value))

    try:
        value = int(source.get(KEY_BIRD_SHARPNESS_MAX_BIRDS, 0) or 0)
    except (TypeError, ValueError, OverflowError):
        value = 0
    normalized[KEY_BIRD_SHARPNESS_MAX_BIRDS] = max(0, min(BIRD_SHARPNESS_MAX_BIRDS_LIMIT, value))
    try:
        value = int(source.get(KEY_BIRD_SHARPNESS_WORKERS, 0) or 0)
    except (TypeError, ValueError, OverflowError):
        value = 0
    normalized[KEY_BIRD_SHARPNESS_WORKERS] = max(0, min(BIRD_SHARPNESS_WORKERS_MAX, value))
    value = source.get(KEY_BIRD_SHARPNESS_EDGE_ESTIMATOR)
    if isinstance(value, str) and value in BIRD_SHARPNESS_EDGE_ESTIMATORS:
        normalized[KEY_BIRD_SHARPNESS_EDGE_ESTIMATOR] = value
    for key, (default, low, high) in BIRD_SHARPNESS_INT_LIMITS.items():
        try:
            value = int(source.get(key, default))
        except (TypeError, ValueError, OverflowError):
            value = default
        normalized[key] = max(low, min(high, value))
    for key, (default, allowed) in BIRD_SHARPNESS_TEXT_CHOICES.items():
        value = source.get(key, default)
        if not isinstance(value, str):
            value = default
        value = value.strip()
        if allowed is not None:
            ok = value in allowed
        else:  # a model file name; "auto" / "" are the built-in choices
            ok = value in ("auto", "") or bool(_MODEL_FILE_RE.match(value))
        normalized[key] = value if ok else default

    for key, allowed in (
        ("denoise_output_mode", {"source_subdir", "source_dir", "sibling_dir", "fixed", "ask"}),
        ("denoise_format", {"tiff", "jpeg"}),
        ("denoise_device", {"auto", "cpu", "cuda", "mps"}),
    ):
        value = source.get(key)
        if isinstance(value, str) and value in allowed:
            normalized[key] = value
    if valid_denoise_subdir(source.get("denoise_subdir")):
        normalized["denoise_subdir"] = source["denoise_subdir"]
    directory = source.get("denoise_output_directory", "")
    if isinstance(directory, str) and "\x00" not in directory:
        normalized["denoise_output_directory"] = directory.strip()
    for key, minimum, maximum in (("denoise_strength", 0, 100),
                                  ("denoise_chroma_strength", 0, 100),
                                  ("denoise_workers", 1, 4)):
        # Older configurations used one strength for both channels.
        default = normalized["denoise_strength"] if key == "denoise_chroma_strength" else normalized[key]
        try:
            value = int(source.get(key, default))
        except (TypeError, ValueError, OverflowError):
            value = default
        normalized[key] = max(minimum, min(maximum, value))

    from app_common.image_output_paths import OUTPUT_MODES, validate_component
    for key, allowed in (("photo_edit_output_mode", dict(OUTPUT_MODES)),
                         ("photo_edit_format", {"tiff", "jpeg", "png"})):
        value = source.get(key)
        if isinstance(value, str) and value in allowed:
            normalized[key] = value
    try:
        validate_component(source.get("photo_edit_subdir"))
        normalized["photo_edit_subdir"] = source["photo_edit_subdir"]
    except ValueError:
        pass
    directory = source.get("photo_edit_output_directory", "")
    if isinstance(directory, str) and "\x00" not in directory:
        normalized["photo_edit_output_directory"] = directory.strip()
    for key, minimum, maximum in (("photo_edit_memory_mb", 64, 4096), ("photo_edit_disk_mb", 0, 16384)):
        try:
            value = int(source.get(key, normalized[key]))
        except (TypeError, ValueError, OverflowError):
            value = normalized[key]
        normalized[key] = max(minimum, min(maximum, value))

    mode = source.get("video_frame_output_mode")
    if isinstance(mode, str) and mode in {"source_subdir", "fixed", "ask"}:
        normalized["video_frame_output_mode"] = mode
    directory = source.get("video_frame_output_directory", "")
    if isinstance(directory, str) and "\x00" not in directory:
        normalized["video_frame_output_directory"] = directory.strip()
    suffix = source.get("video_frame_suffix")
    if valid_video_frame_suffix(suffix):
        normalized["video_frame_suffix"] = suffix

    color = source.get(KEY_BIRD_HOVER_COLOR)
    if isinstance(color, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", color.strip()):
        normalized[KEY_BIRD_HOVER_COLOR] = color.strip().upper()
    normalized.update(normalize_metadata_badge_options(source))
    return normalized


def load_user_options(path: str | None = None) -> dict[str, int | str]:
    cfg_path = path or get_user_options_path()
    if path is None and not os.path.isfile(cfg_path):
        # 旧程序目录仅作读取回退；保存始终写入统一用户目录。
        cfg_path = os.path.join(_get_app_dir(), USER_OPTIONS_FILENAME)
    if not os.path.isfile(cfg_path):
        return dict(_DEFAULT_OPTIONS)
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return dict(_DEFAULT_OPTIONS)
    return normalize_user_options(data if isinstance(data, dict) else None)


def save_user_options(data: dict | None, path: str | None = None) -> dict[str, int | str]:
    normalized = normalize_user_options(data)
    cfg_path = path or get_user_options_path()
    os.makedirs(os.path.dirname(os.path.abspath(cfg_path)), exist_ok=True)
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(normalized, f, ensure_ascii=False, indent=2)
    return normalized


def apply_runtime_user_options(data: dict | None) -> dict[str, int | str]:
    normalized = normalize_user_options(data)
    with _OPTIONS_LOCK:
        _RUNTIME_OPTIONS.clear()
        _RUNTIME_OPTIONS.update(normalized)
        return dict(_RUNTIME_OPTIONS)


def reload_runtime_user_options() -> dict[str, int | str]:
    return apply_runtime_user_options(load_user_options())


def get_runtime_user_options() -> dict[str, int | str]:
    with _OPTIONS_LOCK:
        return dict(_RUNTIME_OPTIONS)


def get_thumbnail_loader_workers() -> int:
    with _OPTIONS_LOCK:
        return int(_RUNTIME_OPTIONS["thumbnail_loader_workers"])


def get_metadata_loader_workers() -> int:
    with _OPTIONS_LOCK:
        return int(_RUNTIME_OPTIONS["metadata_loader_workers"])


def get_metadata_memory_mb() -> int:
    with _OPTIONS_LOCK:
        return int(_RUNTIME_OPTIONS[KEY_METADATA_MEMORY_MB])


def get_persistent_thumb_workers() -> int:
    with _OPTIONS_LOCK:
        return int(_RUNTIME_OPTIONS["persistent_thumb_workers"])


def get_persistent_thumb_max_size() -> int:
    with _OPTIONS_LOCK:
        return int(_RUNTIME_OPTIONS["persistent_thumb_max_size"])


def get_key_navigation_fps() -> int:
    with _OPTIONS_LOCK:
        return int(_RUNTIME_OPTIONS["key_navigation_fps"])


def get_keep_view_on_switch() -> bool:
    with _OPTIONS_LOCK:
        return bool(_RUNTIME_OPTIONS.get("keep_view_on_switch", 1))


def get_perf_probes_enabled() -> bool:
    with _OPTIONS_LOCK:
        return bool(_RUNTIME_OPTIONS.get(KEY_PERF_PROBES_ENABLED, 0))


def get_persistent_thumb_sizes(max_size: int | None = None) -> list[int]:
    cap = int(max_size or get_persistent_thumb_max_size())
    if cap not in PERSISTENT_THUMB_SIZE_LEVELS:
        cap = get_persistent_thumb_max_size()
    return [size for size in PERSISTENT_THUMB_SIZE_LEVELS if size <= cap]


def get_preferred_persistent_thumb_sizes(requested_size: int, max_size: int | None = None) -> list[int]:
    sizes = get_persistent_thumb_sizes(max_size)
    if not sizes:
        return []
    req = max(1, int(requested_size))
    larger = [size for size in sizes if size >= req]
    smaller = [size for size in sizes if size < req]
    return larger + list(reversed(smaller))


apply_runtime_user_options(None)


def get_bird_sharpness_max_birds() -> int:
    """Birds measured per photo by bird sharpness; 0 means no limit."""
    with _OPTIONS_LOCK:
        return int(_RUNTIME_OPTIONS[KEY_BIRD_SHARPNESS_MAX_BIRDS])


def get_bird_sharpness_workers() -> int:
    """Resolved analysis concurrency for the next batch; environment overrides settings.

    A positive ``SuperViewer_ANALYSIS_WORKERS`` keeps its existing precedence.
    Both explicit sources are bounded to 64; zero/invalid environment values
    fall through to the setting, whose zero means CPU/2 (at most six).
    """
    try:
        override = int(os.environ.get("SuperViewer_ANALYSIS_WORKERS", "0"))
    except (TypeError, ValueError, OverflowError):
        override = 0
    if override > 0:
        return min(BIRD_SHARPNESS_WORKERS_MAX, override)
    with _OPTIONS_LOCK:
        workers = int(_RUNTIME_OPTIONS[KEY_BIRD_SHARPNESS_WORKERS])
    return workers or min(6, max(1, (os.cpu_count() or 2) // 2))


def get_bird_sharpness_edge_estimator() -> str:
    with _OPTIONS_LOCK:
        return str(_RUNTIME_OPTIONS[KEY_BIRD_SHARPNESS_EDGE_ESTIMATOR])


def get_bird_sharpness_params() -> dict:
    """Every bird sharpness analysis option as ``bird_sharpness.params.AnalysisParams`` names."""
    with _OPTIONS_LOCK:
        out = {name: _RUNTIME_OPTIONS[key] for name, key in BIRD_SHARPNESS_PARAM_KEYS.items()}
    for name in _BOOL_PARAMS:
        out[name] = bool(out[name])
    return out


def bird_sharpness_params_to_options(params: dict) -> dict:
    """User option entries for the known ``AnalysisParams`` names in ``params`` (others ignored)."""
    out = {}
    for name, key in BIRD_SHARPNESS_PARAM_KEYS.items():
        if name in params:
            value = params[name]
            out[key] = int(value) if isinstance(value, bool) else value
    return out


def get_bird_sharpness_tile_options() -> dict:
    """No-bird tiling as ``bird_sharpness.metrics.TileOptions`` keyword arguments."""
    with _OPTIONS_LOCK:
        o = _RUNTIME_OPTIONS
        return {"full_tile": int(o[KEY_BIRD_SHARPNESS_FULL_TILE]),
                "mf_center": bool(o[KEY_BIRD_SHARPNESS_MF_CENTER]),
                "mf_center_percent": int(o[KEY_BIRD_SHARPNESS_MF_CENTER_PERCENT]),
                "mf_tile": int(o[KEY_BIRD_SHARPNESS_MF_TILE]),
                "mf_sharpest_percent": int(o[KEY_BIRD_SHARPNESS_MF_SHARPEST_PERCENT])}
