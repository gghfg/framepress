"""帧压（FramePress）的压缩方案、参数校验与 FFmpeg 命令构建。

这个模块只依赖 Python 标准库，方便单元测试，也方便单独复用。
所有体积单位换算统一使用 1 MB = 1024 × 1024 字节。
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any

APP_NAME = "FramePress"
APP_TITLE = "帧压 FramePress"
APP_VERSION = "1.0.0"

ROOT = Path(__file__).resolve().parent.parent
BIN_DIR = ROOT / "bin"
MB = 1024 * 1024
CONTAINER_OVERHEAD = 0.985  # MP4 封装开销的保守估计
MIN_VIDEO_KBPS = 50
MAX_VIDEO_KBPS = 100_000
MIN_TARGET_MB = 0.1
MAX_TARGET_MB = 20 * 1024
MIN_CRF = 14
MAX_CRF = 35
# 目标体积匹配：两遍编码后若偏差超过该比例，就微调视频码率再跑一遍第二遍。
TARGET_CORRECTION_TOLERANCE = 0.02
TARGET_MAX_CORRECTIONS = 2
# 实际明显小于目标通常是因为画面太简单、编码器用不满码率，继续加码率意义不大。
TARGET_UNDERSHOOT_ATTEMPT = 0.12

ALLOWED_EXTENSIONS = {
    ".mp4", ".m4v", ".mov", ".mkv", ".avi", ".webm", ".flv",
    ".wmv", ".mpg", ".mpeg", ".ts", ".mts", ".m2ts", ".3gp",
}

RESOLUTIONS: list[dict[str, str]] = [
    {"value": "source", "label": "原始分辨率"},
    {"value": "2160", "label": "4K · 2160p"},
    {"value": "1440", "label": "2K · 1440p"},
    {"value": "1080", "label": "Full HD · 1080p"},
    {"value": "720", "label": "HD · 720p"},
    {"value": "480", "label": "标清 · 480p"},
    {"value": "360", "label": "流畅 · 360p"},
]

SPEEDS: list[dict[str, str]] = [
    {"value": "veryslow", "label": "极致压缩 · 最慢"},
    {"value": "slow", "label": "慢速 · 更省体积"},
    {"value": "medium", "label": "标准 · 推荐"},
    {"value": "fast", "label": "快速 · 稍大"},
    {"value": "veryfast", "label": "极速 · 体积最大"},
]

AUDIO_BITRATES = [64, 96, 128, 160, 192, 256]

FPS_CHOICES: list[dict[str, Any]] = [
    {"value": "source", "label": "保持原帧率"},
    {"value": 60, "label": "60 fps"},
    {"value": 30, "label": "30 fps"},
    {"value": 25, "label": "25 fps"},
    {"value": 24, "label": "24 fps"},
    {"value": 15, "label": "15 fps"},
]

# 三档默认压缩等级。bitrateRatio 仅用于界面在切换到“指定码率”时给出一个
# 基于原片码率的合理初值，并不参与最终编码。
PRESETS: dict[str, dict[str, Any]] = {
    "high": {
        "id": "high",
        "name": "高画质",
        "tag": "画质优先",
        "description": "细节优先，适合收藏、归档与二次创作",
        "crf": 18,
        "speed": "slow",
        "resolution": "source",
        "audioBitrateKbps": 192,
        "bitrateRatio": 0.68,
    },
    "medium": {
        "id": "medium",
        "name": "均衡",
        "tag": "推荐",
        "description": "画质与体积的平衡点，适合分享与网盘留存",
        "crf": 23,
        "speed": "medium",
        "resolution": "1080",
        "audioBitrateKbps": 128,
        "bitrateRatio": 0.46,
    },
    "low": {
        "id": "low",
        "name": "小体积",
        "tag": "省空间",
        "description": "体积优先，适合聊天软件、邮件与快速传输",
        "crf": 28,
        "speed": "fast",
        "resolution": "720",
        "audioBitrateKbps": 96,
        "bitrateRatio": 0.28,
    },
}

MODES = ("quality", "bitrate", "target")
_RESOLUTION_VALUES = {item["value"] for item in RESOLUTIONS}
_SPEED_VALUES = {item["value"] for item in SPEEDS}
_FPS_VALUES = {item["value"] for item in FPS_CHOICES}


class PlanError(ValueError):
    """用户可读的方案校验错误。"""


class MediaError(ValueError):
    """无法读取或解析媒体文件。"""


# ---------------------------------------------------------------------------
# 可执行文件定位与执行
# ---------------------------------------------------------------------------


def _tool_name(name: str) -> str:
    return f"{name}.exe" if os.name == "nt" else name


@lru_cache(maxsize=None)
def find_ffmpeg() -> Path | None:
    override = os.environ.get("FFMPEG_PATH")
    candidates = [BIN_DIR / _tool_name("ffmpeg")]
    if override:
        candidates.append(Path(override))
    found = shutil.which("ffmpeg")
    if found:
        candidates.append(Path(found))
    for candidate in candidates:
        try:
            if candidate and candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


@lru_cache(maxsize=None)
def find_ffprobe() -> Path | None:
    override = os.environ.get("FFPROBE_PATH")
    candidates = [BIN_DIR / _tool_name("ffprobe")]
    if override:
        candidates.append(Path(override))
    ffmpeg = find_ffmpeg()
    if ffmpeg:
        candidates.append(ffmpeg.with_name(_tool_name("ffprobe")))
    found = shutil.which("ffprobe")
    if found:
        candidates.append(Path(found))
    for candidate in candidates:
        try:
            if candidate and candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


@lru_cache(maxsize=None)
def ffmpeg_version() -> str | None:
    binary = find_ffmpeg()
    if not binary:
        return None
    try:
        result = subprocess.run(
            [str(binary), "-version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        first = (result.stdout or "").splitlines()[0].strip()
        return first or None
    except (OSError, subprocess.SubprocessError):
        return None


def engine_health() -> dict[str, Any]:
    ffmpeg = find_ffmpeg()
    ffprobe = find_ffprobe()
    ready = bool(ffmpeg and ffprobe)
    message = "" if ready else (
        "未找到 FFmpeg / FFprobe。请确认 bin 文件夹完整，"
        "或在本项目目录运行 python setup_ffmpeg.py 重新下载。"
    )
    return {
        "ready": ready,
        "version": ffmpeg_version() if ready else None,
        "message": message,
    }


def public_config() -> dict[str, Any]:
    """返回给前端使用的全部默认值与约束。"""
    return {
        "app": {"name": APP_NAME, "title": APP_TITLE, "version": APP_VERSION},
        "levels": [PRESETS[key] for key in ("high", "medium", "low")],
        "resolutions": RESOLUTIONS,
        "speeds": SPEEDS,
        "audioBitrates": AUDIO_BITRATES,
        "fpsChoices": FPS_CHOICES,
        "limits": {
            "minVideoKbps": MIN_VIDEO_KBPS,
            "maxVideoKbps": MAX_VIDEO_KBPS,
            "minTargetMB": MIN_TARGET_MB,
            "maxTargetMB": MAX_TARGET_MB,
            "minCrf": MIN_CRF,
            "maxCrf": MAX_CRF,
            "maxUploadBytes": 20 * 1024 ** 3,
            "allowedExtensions": sorted(ALLOWED_EXTENSIONS),
        },
    }


# ---------------------------------------------------------------------------
# 探测媒体
# ---------------------------------------------------------------------------


def _parse_fps(stream: dict[str, Any]) -> float | None:
    for key in ("avg_frame_rate", "r_frame_rate"):
        raw = stream.get(key)
        if not raw or raw in ("0/0", "0"):
            continue
        try:
            value = float(Fraction(raw))
        except (ValueError, ZeroDivisionError):
            continue
        if 0 < value < 10000:
            return round(value, 3)
    return None


def _rotation_of(stream: dict[str, Any]) -> int:
    rotation = 0.0
    tags = stream.get("tags") or {}
    for key, value in tags.items():
        if key.lower() == "rotate":
            try:
                rotation = float(value)
            except (TypeError, ValueError):
                pass
    for side_data in stream.get("side_data_list") or []:
        if "rotation" in side_data:
            try:
                rotation = float(side_data["rotation"])
            except (TypeError, ValueError):
                pass
    normalized = int(round(rotation)) % 360
    return normalized


def probe_with_binary(ffprobe: Path | str, path: Path | str) -> dict[str, Any]:
    """用 ffprobe 读取文件并整理成前端/方案需要的结构。"""
    try:
        result = subprocess.run(
            [
                str(ffprobe), "-v", "error", "-print_format", "json",
                "-show_format", "-show_streams", str(path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except FileNotFoundError as exc:
        raise MediaError("找不到 FFprobe，请检查运行环境。") from exc
    except subprocess.TimeoutExpired as exc:
        raise MediaError("读取视频信息超时，请确认文件没有损坏。") from exc
    except OSError as exc:
        raise MediaError(f"无法读取视频信息：{exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or "").strip().splitlines()
        tail = detail[-1][:160] if detail else "未知错误"
        raise MediaError(f"无法识别这个文件，它可能不是视频或已经损坏。（{tail}）")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise MediaError("读取到的视频信息不完整，请重试。") from exc

    streams = payload.get("streams") or []
    formats = payload.get("format") or {}
    video = next(
        (
            item for item in streams
            if item.get("codec_type") == "video"
            and not (item.get("disposition") or {}).get("attached_pic")
        ),
        None,
    )
    if video is None:
        raise MediaError("这个文件里没有可处理的视频画面（它可能只有音频或只是图片）。")
    audio = next((item for item in streams if item.get("codec_type") == "audio"), None)

    width = int(video.get("width") or 0)
    height = int(video.get("height") or 0)
    if width <= 0 or height <= 0:
        raise MediaError("无法读取视频分辨率，请更换文件后重试。")
    rotation = _rotation_of(video)
    if rotation in (90, 270):
        width, height = height, width

    duration = 0.0
    for raw in (formats.get("duration"), video.get("duration")):
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value > 0:
            duration = value
            break
    if duration <= 0:
        raise MediaError("无法读取视频时长，这个文件可能不完整。")

    file_path = Path(path)
    size_bytes = file_path.stat().st_size if file_path.exists() else 0
    try:
        total_bps = float(formats.get("bit_rate") or 0)
    except (TypeError, ValueError):
        total_bps = 0.0
    if total_bps <= 0 and size_bytes > 0:
        total_bps = size_bytes * 8 / duration

    audio_bps = 0.0
    audio_info: dict[str, Any] | None = None
    if audio is not None:
        try:
            audio_bps = float(audio.get("bit_rate") or 0)
        except (TypeError, ValueError):
            audio_bps = 0.0
        audio_info = {
            "codec": str(audio.get("codec_name") or "unknown"),
            "bitrateKbps": int(round(audio_bps / 1000)) if audio_bps > 0 else None,
            "channels": int(audio.get("channels") or 0) or None,
            "sampleRate": int(audio.get("sample_rate") or 0) or None,
        }

    try:
        video_bps = float(video.get("bit_rate") or 0)
    except (TypeError, ValueError):
        video_bps = 0.0
    if video_bps <= 0:
        video_bps = max(total_bps - audio_bps, total_bps * 0.9)
    if video_bps <= 0:
        video_bps = size_bytes * 8 / duration * 0.95 if size_bytes else 0

    fps = _parse_fps(video)
    return {
        "sizeBytes": int(size_bytes),
        "durationSec": round(duration, 3),
        "width": width,
        "height": height,
        "fps": fps,
        "videoCodec": str(video.get("codec_name") or "unknown"),
        "pixFmt": video.get("pix_fmt"),
        "bitrateKbps": int(round(total_bps / 1000)) if total_bps > 0 else None,
        "videoBitrateKbps": int(round(video_bps / 1000)) if video_bps > 0 else None,
        "hasAudio": audio is not None,
        "audio": audio_info,
        "audioCodec": audio_info["codec"] if audio_info else None,
        "audioBitrateKbps": audio_info["bitrateKbps"] if audio_info else None,
        "container": formats.get("format_name"),
        "rotation": rotation,
    }


def probe_file(path: Path | str) -> dict[str, Any]:
    binary = find_ffprobe()
    if not binary:
        raise MediaError("找不到 FFprobe，请检查运行环境。")
    return probe_with_binary(binary, path)


# ---------------------------------------------------------------------------
# 缩略图
# ---------------------------------------------------------------------------


def make_thumbnail(
    source: Path | str,
    destination: Path | str,
    duration: float,
) -> bool:
    """截取一帧作为封面；失败时返回 False，不影响主流程。"""
    binary = find_ffmpeg()
    if not binary:
        return False
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    seek = max(0.0, min(duration * 0.1, 4.0)) if duration > 1 else 0.0
    attempts = [seek, 0.0] if seek > 0 else [0.0]
    for position in attempts:
        if destination.exists():
            try:
                destination.unlink()
            except OSError:
                pass
        command = [
            str(binary), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-ss", f"{position:.3f}", "-i", str(source),
            "-map", "0:v:0", "-frames:v", "1",
            "-vf", "scale=720:720:force_original_aspect_ratio=decrease:force_divisible_by=2",
            "-q:v", "3", "-update", "1", str(destination),
        ]
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=45,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode == 0 and destination.exists() and destination.stat().st_size > 0:
            return True
    return False


# ---------------------------------------------------------------------------
# 压缩方案
# ---------------------------------------------------------------------------


def _strict_int(value: Any, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        raise PlanError(f"{name} 必须是整数。")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise PlanError(f"{name} 必须是整数。") from exc
    if isinstance(value, float) and not value.is_integer():
        raise PlanError(f"{name} 必须是整数。")
    if number < minimum or number > maximum:
        raise PlanError(f"{name} 需要在 {minimum} 到 {maximum} 之间。")
    return number


def normalize_settings(settings: Any) -> dict[str, Any]:
    """校验并规范化来自前端的设置。"""
    if not isinstance(settings, dict):
        raise PlanError("压缩设置格式不正确。")
    mode = settings.get("mode", "quality")
    if mode not in MODES:
        raise PlanError("不支持的压缩方式。")

    resolution_raw = settings.get("resolution", "source")
    resolution = str(resolution_raw) if not isinstance(resolution_raw, bool) else ""
    if resolution not in _RESOLUTION_VALUES:
        raise PlanError("不支持这个分辨率选项。")

    speed = settings.get("speed", "medium")
    if speed not in _SPEED_VALUES:
        raise PlanError("不支持的编码速度选项。")

    fps_raw = settings.get("fps", "source")
    if isinstance(fps_raw, bool):
        raise PlanError("帧率设置不正确。")
    if str(fps_raw) == "source":
        fps: str | int = "source"
    else:
        candidate = _strict_int(fps_raw, "帧率", 1, 240)
        if candidate not in _FPS_VALUES:
            raise PlanError("不支持这个帧率选项。")
        fps = candidate

    audio_enabled = settings.get("audioEnabled", True)
    if not isinstance(audio_enabled, bool):
        raise PlanError("音频开关设置不正确。")
    audio_bitrate = _strict_int(
        settings.get("audioBitrateKbps", 128), "音频码率", 32, 320,
    )
    if audio_bitrate not in AUDIO_BITRATES:
        raise PlanError("不支持这个音频码率选项。")

    crf = _strict_int(settings.get("crf", 23), "CRF 画质值", MIN_CRF, MAX_CRF)

    video_bitrate = None
    if settings.get("videoBitrateKbps") is not None:
        video_bitrate = _strict_int(
            settings.get("videoBitrateKbps"), "视频码率", MIN_VIDEO_KBPS, MAX_VIDEO_KBPS,
        )

    target_mb = None
    if settings.get("targetSizeMB") is not None:
        raw = settings.get("targetSizeMB")
        if isinstance(raw, bool):
            raise PlanError("目标大小必须是数字。")
        try:
            target_mb = float(raw)
        except (TypeError, ValueError) as exc:
            raise PlanError("请输入有效的目标大小。") from exc
        if not math.isfinite(target_mb):
            raise PlanError("请输入有效的目标大小。")
        if target_mb < MIN_TARGET_MB or target_mb > MAX_TARGET_MB:
            raise PlanError(
                f"目标大小需要在 {MIN_TARGET_MB:g} MB 到 {MAX_TARGET_MB:g} MB 之间。"
            )

    if mode == "bitrate" and video_bitrate is None:
        raise PlanError("请输入视频码率。")
    if mode == "target" and target_mb is None:
        raise PlanError("请输入目标文件大小。")

    return {
        "mode": mode,
        "resolution": resolution,
        "speed": speed,
        "fps": fps,
        "audioEnabled": bool(audio_enabled),
        "audioBitrateKbps": audio_bitrate,
        "crf": crf,
        "videoBitrateKbps": video_bitrate,
        "targetSizeMB": round(target_mb, 4) if target_mb is not None else None,
    }


def output_dimensions(width: int, height: int, resolution: str) -> tuple[int, int]:
    """按“短边上限”缩放并保持宽高比，永不放大。

    这样竖屏 1080×1920 在 1080p 档位保持原尺寸，在 720p 档位
    变为 720×1280，而不是被错误地压成 405×720。
    """
    width, height = int(width), int(height)
    if resolution == "source":
        return max(2, width), max(2, height)
    cap = int(resolution)
    short_side = min(width, height)
    if short_side <= cap:
        return max(2, width), max(2, height)
    scale = cap / short_side
    new_width = max(2, int(round(width * scale / 2.0)) * 2)
    new_height = max(2, int(round(height * scale / 2.0)) * 2)
    return new_width, new_height


def _resolution_label(resolution: str, width: int, height: int) -> str:
    if resolution == "source":
        return "原始分辨率"
    labels = {"2160": "4K", "1440": "2K", "1080": "1080p", "720": "720p", "480": "480p", "360": "360p"}
    return f"{labels.get(resolution, resolution + 'p')} · {width}×{height}"


def _audio_payload(settings: dict[str, Any], media: dict[str, Any]) -> tuple[bool, int | None]:
    if settings["audioEnabled"] and media.get("hasAudio"):
        return True, int(settings["audioBitrateKbps"])
    return False, None


def calculate_plan(settings: Any, media: dict[str, Any]) -> dict[str, Any]:
    """根据源视频信息和用户设置，计算最终编码参数与预估结果。"""
    clean = normalize_settings(settings)
    mode = clean["mode"]
    source_width, source_height = int(media["width"]), int(media["height"])
    width, height = output_dimensions(source_width, source_height, clean["resolution"])
    duration = float(media["durationSec"])
    if duration <= 0 or not math.isfinite(duration):
        raise PlanError("无法读取视频时长，不能生成压缩方案。")
    audio_included, audio_kbps = _audio_payload(clean, media)
    source_size = int(media.get("sizeBytes") or 0)

    crf: int | None = None
    video_kbps: int | None = None
    estimated_size: int | None = None
    target_bytes: int | None = None
    passes = 1

    if mode == "quality":
        crf = clean["crf"]
    elif mode == "bitrate":
        video_kbps = int(clean["videoBitrateKbps"])
        passes = 2
        total_kbps = video_kbps + (audio_kbps or 0)
        estimated_size = int(round(total_kbps * 1000 / 8 * duration / CONTAINER_OVERHEAD))
    else:
        passes = 2
        target_mb = float(clean["targetSizeMB"])
        target_bytes = int(round(target_mb * MB))
        total_kbps = target_bytes * 8 / duration / 1000
        available_kbps = total_kbps * CONTAINER_OVERHEAD - (audio_kbps or 0)
        video_kbps = int(math.floor(available_kbps))
        if video_kbps < MIN_VIDEO_KBPS:
            hint = "，或关闭音频后重试" if audio_included else ""
            raise PlanError(
                f"目标 {target_mb:g} MB 太小，无法在这么短的视频里同时容纳画面和声音。"
                f"请把目标调大{hint}。"
            )
        if video_kbps > MAX_VIDEO_KBPS:
            raise PlanError(
                "目标大小相对视频时长过大，所需码率超出工具上限。请调小目标，"
                "或改用“画质优先 / 指定码率”。"
            )
        estimated_size = target_bytes

    warnings: list[str] = []
    if mode == "target" and target_bytes is not None and source_size > 0 and target_bytes >= source_size:
        warnings.append("目标大小不小于原文件，压完未必会更小。")
    if mode == "bitrate" and estimated_size is not None and source_size > 0:
        if estimated_size > source_size * 1.02:
            warnings.append("设定码率高于原片水平，输出可能比原文件更大。")
    source_fps = media.get("fps")
    if clean["fps"] != "source" and source_fps and clean["fps"] > float(source_fps) + 0.01:
        warnings.append(f"所选帧率高于原片（约 {float(source_fps):g} fps），不会增加画面细节。")

    scaled = (width, height) != (source_width, source_height)
    return {
        "valid": True,
        "mode": mode,
        "passes": passes,
        "resolution": clean["resolution"],
        "width": width,
        "height": height,
        "resolutionLabel": _resolution_label(clean["resolution"], width, height),
        "sourceWidth": source_width,
        "sourceHeight": source_height,
        "scaled": scaled,
        "fps": None if clean["fps"] == "source" else int(clean["fps"]),
        "sourceFps": source_fps,
        "speed": clean["speed"],
        "crf": crf,
        "videoBitrateKbps": video_kbps,
        "audioIncluded": audio_included,
        "audioBitrateKbps": audio_kbps,
        "estimatedSizeBytes": estimated_size,
        "target": (
            {"sizeBytes": target_bytes, "sizeMB": float(clean["targetSizeMB"])}
            if target_bytes is not None else None
        ),
        "source": {
            "sizeBytes": source_size,
            "durationSec": duration,
            "videoBitrateKbps": media.get("videoBitrateKbps"),
            "fps": source_fps,
            "hasAudio": bool(media.get("hasAudio")),
        },
        "overheadFactor": CONTAINER_OVERHEAD,
        "warnings": warnings,
        "container": "mp4",
        "videoCodec": "h264",
        "audioCodec": "aac" if audio_included else None,
    }


def corrected_target_bitrate(plan: dict[str, Any], actual_bytes: int) -> int | None:
    """根据实际输出体积，给目标体积模式的下一次第二遍编码算出新码率。

    返回 None 表示不需要 / 无法继续校正：不是目标体积模式、偏差已在容差内、
    画面过于简单导致明显小于目标，或码率已经顶到上下限。
    """
    if plan.get("mode") != "target" or int(plan.get("passes", 1)) != 2:
        return None
    target = plan.get("target") or {}
    target_bytes = int(target.get("sizeBytes") or 0)
    duration = float((plan.get("source") or {}).get("durationSec") or 0)
    current = plan.get("videoBitrateKbps")
    if target_bytes <= 0 or duration <= 0 or actual_bytes <= 0 or current is None:
        return None
    current = int(current)
    drift = (int(actual_bytes) - target_bytes) / target_bytes
    if abs(drift) <= TARGET_CORRECTION_TOLERANCE:
        return None
    if drift < -TARGET_UNDERSHOOT_ATTEMPT:
        return None
    # 把体积差换算成码率差（kbps）：多出来的体积就降码率，少了的就加码率。
    delta_kbps = (int(actual_bytes) - target_bytes) * 8 / duration / 1000
    proposed = int(round(current - delta_kbps))
    proposed = max(MIN_VIDEO_KBPS, min(MAX_VIDEO_KBPS, proposed))
    return proposed if proposed != current else None


# ---------------------------------------------------------------------------
# FFmpeg 命令
# ---------------------------------------------------------------------------


def video_filter_chain(plan: dict[str, Any]) -> str | None:
    filters: list[str] = []
    if plan.get("scaled"):
        filters.append(f"scale={int(plan['width'])}:{int(plan['height'])}:flags=lanczos")
        filters.append("setsar=1")
    if plan.get("fps"):
        filters.append(f"fps={int(plan['fps'])}")
    return ",".join(filters) if filters else None


def _video_encoding_args(plan: dict[str, Any], pass_number: int | None) -> list[str]:
    args = [
        "-c:v", "libx264",
        "-preset", str(plan["speed"]),
        "-pix_fmt", "yuv420p",
    ]
    if plan["mode"] == "quality":
        args += ["-crf", str(int(plan["crf"]))]
    else:
        args += ["-b:v", f"{int(plan['videoBitrateKbps'])}k"]
    if pass_number is not None:
        args += ["-pass", str(pass_number)]
    return args


def build_ffmpeg_commands(
    plan: dict[str, Any],
    input_path: Path | str,
    output_path: Path | str,
    passlog_prefix: Path | str,
    ffmpeg_binary: Path | str | None = None,
    null_sink: str | None = None,
) -> list[list[str]]:
    """根据方案生成一条或两条 FFmpeg 命令（两遍编码时返回两条）。"""
    binary = str(ffmpeg_binary or find_ffmpeg() or "ffmpeg")
    sink = null_sink if null_sink is not None else ("NUL" if os.name == "nt" else "/dev/null")
    filters = video_filter_chain(plan)
    head = [
        binary, "-hide_banner", "-loglevel", "error", "-nostdin",
        "-progress", "pipe:1", "-nostats", "-y", "-i", str(input_path),
    ]
    two_pass = int(plan.get("passes", 1)) == 2
    include_audio = bool(plan.get("audioIncluded"))
    commands: list[list[str]] = []

    def video_part(pass_number: int | None) -> list[str]:
        result = ["-map", "0:v:0"]
        if filters:
            result += ["-vf", filters]
        result += _video_encoding_args(plan, pass_number)
        return result

    if two_pass:
        first = head + video_part(1)
        first += ["-passlogfile", str(passlog_prefix), "-an", "-sn", "-dn", "-f", "null", sink]
        commands.append(first)
        second = head + video_part(2)
        second += ["-passlogfile", str(passlog_prefix)]
    else:
        second = head + video_part(None)

    if include_audio:
        second += ["-map", "0:a:0?", "-c:a", "aac", "-b:a", f"{int(plan['audioBitrateKbps'])}k"]
    else:
        second += ["-an"]
    second += [
        "-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1",
        "-movflags", "+faststart", str(output_path),
    ]
    commands.append(second)
    return commands


# ---------------------------------------------------------------------------
# 解析进度与错误
# ---------------------------------------------------------------------------


def parse_progress_line(line: str) -> tuple[str, str] | None:
    """解析 ffmpeg -progress 的 ``key=value`` 行。"""
    line = line.strip()
    if not line or "=" not in line:
        return None
    key, value = line.split("=", 1)
    return key.strip(), value.strip()


def parse_speed(value: str) -> float | None:
    value = (value or "").strip().lower()
    if not value or value in ("n/a", "nan"):
        return None
    try:
        return float(value.rstrip("x"))
    except ValueError:
        return None


def friendly_encoder_error(stderr_tail: list[str]) -> str:
    text = "\n".join(line for line in stderr_tail if line.strip())
    lowered = text.lower()
    last_line = next((line.strip() for line in reversed(stderr_tail) if line.strip()), "")
    if "no space left on device" in lowered:
        return "磁盘空间不足，压缩已停止。请清理磁盘后重试。"
    if "invalid data found" in lowered or "error opening input" in lowered or "moov atom not found" in lowered:
        return "无法读取视频文件，它可能已损坏或格式不受支持。"
    if "permission denied" in lowered:
        return "没有权限读写输出文件，请检查输出目录权限。"
    if "unknown encoder" in lowered or "encoder not found" in lowered:
        return "当前 FFmpeg 缺少 H.264 编码器（libx264），请重新准备完整版本。"
    if last_line:
        last_line = " ".join(last_line.split())
        return f"编码失败：{last_line[:240]}"
    return "编码失败，FFmpeg 没有返回具体原因。请重试或更换视频。"


def python_version_ok() -> bool:
    return sys.version_info >= (3, 9)
