#!/usr/bin/env python3
"""帧压 FramePress：本地视频压缩工具的 HTTP 服务与转码任务调度。

只使用 Python 标准库。启动后仅在 127.0.0.1 上提供页面与接口，
视频处理全部由本机的 FFmpeg / FFprobe 完成。
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
import uuid
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import core  # noqa: E402

DATA_DIR = Path(os.environ.get("FRAMEPRESS_DATA_DIR", str(ROOT / "data"))).resolve()
UPLOAD_DIR = DATA_DIR / "uploads"
WORK_DIR = DATA_DIR / "work"
OUTPUT_DIR = Path(os.environ.get("FRAMEPRESS_OUTPUT_DIR", str(ROOT / "output"))).resolve()
WEB_DIR = ROOT / "app" / "web"
LOG_DIR = DATA_DIR / "logs"

MAX_JSON_BYTES = 64 * 1024
UPLOAD_RETENTION_HOURS = 24
TERMINAL_STATUSES = ("done", "error", "cancelled")
CHUNK_SIZE = 1024 * 1024
ERROR_ID_PATTERN = r"([0-9a-f]{32})"

STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".json": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _clock() -> str:
    return datetime.now().strftime("%H:%M:%S")


def sanitize_filename(name: str) -> str:
    """只保留文件名本身，并移除 Windows 不允许的字符。"""
    cleaned = (name or "").replace("\\", "/").split("/")[-1]
    cleaned = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]', "_", cleaned).strip().strip(".")
    if not cleaned:
        cleaned = "video"
    return cleaned[:180]


def make_output_path(stem: str) -> Path:
    """在输出目录中找一个不冲突的文件名（调用方需持有输出锁）。"""
    clean_stem = sanitize_filename(stem)[:120].rstrip(" .") or "video"
    candidate = OUTPUT_DIR / f"{clean_stem}_压缩.mp4"
    counter = 2
    while candidate.exists():
        candidate = OUTPUT_DIR / f"{clean_stem}_压缩_{counter}.mp4"
        counter += 1
    return candidate


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class JobCancelled(Exception):
    pass


class JobFailed(Exception):
    pass


# ---------------------------------------------------------------------------
# 转码任务
# ---------------------------------------------------------------------------


class Job:
    def __init__(
        self,
        state: "AppState",
        job_id: str,
        file_id: str,
        media: dict[str, Any],
        settings: dict[str, Any],
        plan: dict[str, Any],
    ):
        self.state = state
        self.id = job_id
        self.file_id = file_id
        self.media = media
        self.source_path = Path(media["path"])
        self.source_name = str(media["name"])
        self.settings = settings
        self.plan = plan
        self.passes = int(plan["passes"])
        self.lock = threading.RLock()
        self.status = "queued"
        self.progress = 0.0
        self.phase = "排队中"
        self.pass_index = 0
        self.speed: float | None = None
        self.elapsed_sec = 0.0
        self.eta_sec: float | None = None
        self.error: str | None = None
        self.error_detail: list[str] = []
        self.result: dict[str, Any] | None = None
        self.target_corrections = 0
        self.cancel_requested = False
        self.proc: subprocess.Popen[str] | None = None
        self.created_at = time.time()
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self._start_monotonic: float | None = None
        self._thread = threading.Thread(target=self._run, name=f"job-{job_id[:8]}", daemon=True)

    # -- 对外状态 ---------------------------------------------------------

    def start(self) -> None:
        self._thread.start()

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            elapsed = self.elapsed_sec
            if self.status == "running" and self._start_monotonic is not None:
                elapsed = max(elapsed, time.monotonic() - self._start_monotonic)
            return {
                "ok": True,
                "id": self.id,
                "fileId": self.file_id,
                "status": self.status,
                "progress": round(self.progress, 1),
                "phase": self.phase,
                "pass": self.pass_index,
                "passes": self.passes,
                "targetCorrections": self.target_corrections,
                "speed": self.speed,
                "elapsedSec": round(elapsed, 1),
                "etaSec": None if self.eta_sec is None else round(self.eta_sec, 1),
                "error": self.error,
                "errorDetail": self.error_detail[-6:] if self.status == "error" else [],
                "result": self.result,
                "createdAt": datetime.fromtimestamp(self.created_at).astimezone().isoformat(timespec="seconds"),
                "startedAt": (
                    datetime.fromtimestamp(self.started_at).astimezone().isoformat(timespec="seconds")
                    if self.started_at else None
                ),
                "finishedAt": (
                    datetime.fromtimestamp(self.finished_at).astimezone().isoformat(timespec="seconds")
                    if self.finished_at else None
                ),
            }

    def cancel(self) -> bool:
        with self.lock:
            if self.status in TERMINAL_STATUSES:
                return False
            self.cancel_requested = True
            proc = self.proc
            if self.status == "running":
                self.phase = "正在取消…"
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        return True

    def _is_cancelled(self) -> bool:
        with self.lock:
            return bool(self.cancel_requested)

    def _check_cancel(self) -> None:
        if self._is_cancelled():
            raise JobCancelled()

    def _set(self, **values: Any) -> None:
        with self.lock:
            for key, value in values.items():
                setattr(self, key, value)

    def _record_error_detail(self, lines: list[str]) -> None:
        with self.lock:
            self.error_detail = lines[-12:].copy()

    # -- 进度 -------------------------------------------------------------

    def _mapped_progress(self, pass_index: int, ratio: float) -> float:
        ratio = max(0.0, min(1.0, ratio))
        if self.passes == 1:
            return 2.0 + ratio * 97.0
        if pass_index == 1:
            return 2.0 + ratio * 48.0
        return 50.0 + ratio * 49.0

    def _update_progress(self, pass_index: int, ratio: float) -> None:
        now = time.monotonic()
        mapped = self._mapped_progress(pass_index, ratio)
        with self.lock:
            progress = min(99.0, max(self.progress, mapped))
            elapsed = max(0.0, now - (self._start_monotonic or now))
            eta: float | None = None
            if progress >= 4.0 and elapsed >= 1.0:
                eta = elapsed * (100.0 - progress) / progress
            self.progress = progress
            self.elapsed_sec = elapsed
            self.eta_sec = eta

    # -- 执行 FFmpeg ------------------------------------------------------

    def _run_command(self, command: list[str], pass_index: int, phase: str | None = None) -> None:
        self._check_cancel()
        with self.lock:
            self.pass_index = pass_index
            if phase:
                self.phase = phase
            elif self.passes == 2:
                self.phase = "第 1 遍 · 分析画面" if pass_index == 1 else "第 2 遍 · 精细编码"
            else:
                self.phase = "正在编码"
        self.state.log(
            f"任务 {self.id[:8]}：{phase or f'开始第 {pass_index}/{self.passes} 遍编码'}"
            f"（{self.plan['width']}×{self.plan['height']}）"
        )

        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                **kwargs,
            )
        except OSError as exc:
            raise JobFailed(f"无法启动 FFmpeg：{exc}") from exc

        with self.lock:
            self.proc = proc
        with self.state.procs_lock:
            self.state.procs[self.id] = proc

        stderr_tail: list[str] = []

        def drain_stderr() -> None:
            try:
                for raw in proc.stderr:  # type: ignore[union-attr]
                    line = raw.rstrip()
                    if line:
                        stderr_tail.append(line)
                        if len(stderr_tail) > 100:
                            del stderr_tail[:-100]
            except (OSError, ValueError):
                pass

        reader = threading.Thread(target=drain_stderr, name=f"stderr-{self.id[:8]}", daemon=True)
        reader.start()
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                parsed = core.parse_progress_line(raw)
                if not parsed:
                    continue
                key, value = parsed
                if key in ("out_time_us", "out_time_ms"):
                    try:
                        seconds = int(value) / 1_000_000.0
                    except ValueError:
                        continue
                    duration = float(self.plan["source"]["durationSec"])
                    self._update_progress(pass_index, seconds / duration if duration > 0 else 0.0)
                elif key == "speed":
                    parsed_speed = core.parse_speed(value)
                    if parsed_speed is not None:
                        with self.lock:
                            self.speed = parsed_speed
                elif key == "progress" and value == "end":
                    self._update_progress(pass_index, 1.0)
                if self._is_cancelled() and proc.poll() is None:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        finally:
            reader.join(timeout=2)
            with self.lock:
                self.proc = None
            with self.state.procs_lock:
                self.state.procs.pop(self.id, None)

        self._record_error_detail(stderr_tail)
        if self._is_cancelled():
            raise JobCancelled()
        if proc.returncode != 0:
            raise JobFailed(core.friendly_encoder_error(stderr_tail))
        with self.lock:
            if pass_index < self.passes:
                self.progress = max(self.progress, 50.0)
            else:
                self.progress = max(self.progress, 99.0)

    def _run(self) -> None:
        started = time.monotonic()
        with self.lock:
            self.status = "running"
            self.started_at = time.time()
            self._start_monotonic = started
            self.phase = "准备编码…"
            self.progress = max(self.progress, 1.0)
        workdir = WORK_DIR / self.id
        try:
            self._check_cancel()
            workdir.mkdir(parents=True, exist_ok=True)
            temp_output = workdir / "output.mp4"
            passlog = workdir / "x264pass"
            commands = core.build_ffmpeg_commands(self.plan, self.source_path, temp_output, passlog)
            for index, command in enumerate(commands, start=1):
                self._run_command(command, index)
            self._check_cancel()
            if not temp_output.exists() or temp_output.stat().st_size <= 0:
                raise JobFailed("编码结束但没有生成有效的输出文件，请重试。")
            # 目标体积匹配：两遍编码只是第一步。实际体积偏离目标时，按差值微调视频码率并
            # 重跑第二遍（第一遍的分析日志仍可复用），最多自动校正 TARGET_MAX_CORRECTIONS 次。
            if self.plan.get("mode") == "target":
                for attempt in range(1, core.TARGET_MAX_CORRECTIONS + 1):
                    self._check_cancel()
                    actual = temp_output.stat().st_size
                    next_kbps = core.corrected_target_bitrate(self.plan, actual)
                    if next_kbps is None:
                        break
                    self.plan["videoBitrateKbps"] = next_kbps
                    with self.lock:
                        self.target_corrections = attempt
                    self.state.log(
                        f"任务 {self.id[:8]}：实际 {actual / core.MB:.3f} MB 偏离目标，"
                        f"自动校正视频码率为 {next_kbps} kbps（第 {attempt} 次）"
                    )
                    correction = core.build_ffmpeg_commands(
                        self.plan, self.source_path, temp_output, passlog,
                    )[-1]
                    self._run_command(correction, 2, phase=f"自动校正体积（第 {attempt} 次）")
                    self._check_cancel()
                self._check_cancel()
                if not temp_output.exists() or temp_output.stat().st_size <= 0:
                    raise JobFailed("自动校正后没有生成有效的输出文件，请重试。")
            self._set(phase="正在整理输出…", progress=99.5)
            result = self.state.publish_output(self, temp_output)
            elapsed = max(0.0, time.monotonic() - started)
            with self.lock:
                self.result = result
                self.status = "done"
                self.progress = 100.0
                self.phase = "压缩完成"
                self.elapsed_sec = elapsed
                self.eta_sec = 0.0
                self.finished_at = time.time()
            self.state.log(
                f"任务 {self.id[:8]} 完成：{result['filename']} "
                f"（{result['sizeBytes'] / core.MB:.2f} MB，用时 {result['elapsedSec']:.1f} 秒）"
            )
        except JobCancelled:
            elapsed = max(0.0, time.monotonic() - started)
            with self.lock:
                self.status = "cancelled"
                self.phase = "已取消"
                self.error = None
                self.elapsed_sec = elapsed
                self.eta_sec = None
                self.finished_at = time.time()
            self.state.log(f"任务 {self.id[:8]} 已取消，临时文件已清理")
        except JobFailed as exc:
            elapsed = max(0.0, time.monotonic() - started)
            with self.lock:
                self.status = "error"
                self.phase = "压缩失败"
                self.error = str(exc)
                self.elapsed_sec = elapsed
                self.eta_sec = None
                self.finished_at = time.time()
            self.state.log(f"任务 {self.id[:8]} 失败：{exc}")
        except Exception as exc:  # noqa: BLE001 - 后台线程必须兜底
            elapsed = max(0.0, time.monotonic() - started)
            traceback.print_exc()
            with self.lock:
                self.status = "error"
                self.phase = "压缩失败"
                self.error = f"压缩过程中出现意外错误：{exc}"
                self.elapsed_sec = elapsed
                self.eta_sec = None
                self.finished_at = time.time()
        finally:
            with self.lock:
                self.proc = None
            with self.state.procs_lock:
                self.state.procs.pop(self.id, None)
            # 临时输出、pass 日志等都在这个目录里，任务结束后统一清理。
            shutil.rmtree(workdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# 应用状态
# ---------------------------------------------------------------------------


class AppState:
    def __init__(self, verbose: bool = False):
        self.verbose = verbose
        self.lock = threading.RLock()
        self.output_lock = threading.Lock()
        self.procs_lock = threading.Lock()
        self.media: dict[str, dict[str, Any]] = {}
        self.jobs: dict[str, Job] = {}
        self.outputs: dict[str, dict[str, Any]] = {}
        self.procs: dict[str, subprocess.Popen[str]] = {}

    # -- 日志与初始化 -----------------------------------------------------

    def log(self, message: str) -> None:
        print(f"[{_clock()}] {message}", flush=True)

    def prepare_directories(self) -> None:
        for directory in (DATA_DIR, UPLOAD_DIR, WORK_DIR, OUTPUT_DIR, LOG_DIR):
            directory.mkdir(parents=True, exist_ok=True)
        # 上次运行遗留的半成品工作目录没有任何价值，启动时全部清理。
        for child in WORK_DIR.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                try:
                    child.unlink()
                except OSError:
                    pass
        cutoff = time.time() - UPLOAD_RETENTION_HOURS * 3600
        removed = 0
        for child in UPLOAD_DIR.iterdir():
            try:
                if child.is_dir() and child.stat().st_mtime < cutoff:
                    shutil.rmtree(child, ignore_errors=True)
                    removed += 1
            except OSError:
                continue
        if removed:
            self.log(f"已清理 {removed} 个超过 {UPLOAD_RETENTION_HOURS} 小时的临时上传目录")

    def shutdown(self) -> None:
        with self.lock:
            jobs = list(self.jobs.values())
        for job in jobs:
            job.cancel()
        for job in jobs:
            job._thread.join(timeout=4.0)
        for child in WORK_DIR.iterdir() if WORK_DIR.exists() else []:
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)

    # -- 媒体 -------------------------------------------------------------

    def public_media(self, media: dict[str, Any]) -> dict[str, Any]:
        thumb = media.get("thumbPath")
        has_thumb = bool(thumb and Path(thumb).is_file())
        return {
            "id": media["id"],
            "name": media["name"],
            "sizeBytes": media["sizeBytes"],
            "durationSec": media["durationSec"],
            "width": media["width"],
            "height": media["height"],
            "fps": media.get("fps"),
            "videoCodec": media.get("videoCodec"),
            "pixFmt": media.get("pixFmt"),
            "bitrateKbps": media.get("bitrateKbps"),
            "videoBitrateKbps": media.get("videoBitrateKbps"),
            "hasAudio": bool(media.get("hasAudio")),
            "audioCodec": media.get("audioCodec"),
            "audioBitrateKbps": media.get("audioBitrateKbps"),
            "audio": media.get("audio"),
            "thumbnailUrl": f"/api/media/{media['id']}/thumb" if has_thumb else None,
        }

    def get_media(self, file_id: Any) -> dict[str, Any]:
        if not isinstance(file_id, str):
            raise ApiError(400, "缺少视频文件标识。")
        with self.lock:
            media = self.media.get(file_id)
        if not media:
            raise ApiError(404, "找不到这个视频，请重新导入。")
        if not Path(media["path"]).is_file():
            raise ApiError(410, "临时视频文件已被清理，请重新导入。")
        return media

    def save_upload(self, file_id: str, extension: str) -> tuple[Path, Path]:
        upload_dir = UPLOAD_DIR / file_id
        upload_dir.mkdir(parents=True, exist_ok=True)
        source = upload_dir / f"source{extension}"
        thumb = upload_dir / "thumb.jpg"
        return source, thumb

    def clean_upload(self, file_id: str) -> None:
        shutil.rmtree(UPLOAD_DIR / file_id, ignore_errors=True)

    # -- 输出 -------------------------------------------------------------

    def publish_output(self, job: Job, temp_output: Path) -> dict[str, Any]:
        stem = Path(job.source_name).stem or "video"
        with self.output_lock:
            destination = make_output_path(stem)
            shutil.move(str(temp_output), str(destination))
            output_id = uuid.uuid4().hex
            entry = {
                "id": output_id,
                "path": str(destination),
                "filename": destination.name,
                "createdAt": time.time(),
                "jobId": job.id,
            }
            self.outputs[output_id] = entry
        size = destination.stat().st_size
        try:
            output_probe = core.probe_file(destination)
        except Exception:  # noqa: BLE001 - 输出已经生成，探测失败不应阻止交付
            output_probe = {}
        with job.lock:
            elapsed = max(0.0, time.monotonic() - (job._start_monotonic or time.monotonic()))
        source_size = int(job.plan["source"]["sizeBytes"])
        target = job.plan.get("target")
        target_bytes = target["sizeBytes"] if target else None
        saved_bytes = source_size - size
        saved_percent = round(saved_bytes / source_size * 100, 1) if source_size > 0 else None
        target_delta = (
            round((size - target_bytes) / target_bytes * 100, 1) if target_bytes else None
        )
        return {
            "outputId": output_id,
            "filename": destination.name,
            "path": str(destination),
            "downloadUrl": f"/api/outputs/{output_id}/download",
            "sizeBytes": size,
            "width": int(output_probe.get("width") or job.plan["width"]),
            "height": int(output_probe.get("height") or job.plan["height"]),
            "durationSec": output_probe.get("durationSec") or job.plan["source"]["durationSec"],
            "fps": output_probe.get("fps"),
            "videoCodec": output_probe.get("videoCodec", "h264"),
            "audioCodec": output_probe.get("audioCodec"),
            "videoBitrateKbps": output_probe.get("videoBitrateKbps"),
            "audioBitrateKbps": output_probe.get("audioBitrateKbps"),
            "bitrateKbps": output_probe.get("bitrateKbps"),
            "sourceSizeBytes": source_size,
            "savedBytes": saved_bytes,
            "savedPercent": saved_percent,
            "targetSizeBytes": target_bytes,
            "targetDeltaPercent": target_delta,
            "targetHit": abs(target_delta) <= 5.0 if target_delta is not None else None,
            "targetCorrections": getattr(job, "target_corrections", 0),
            "elapsedSec": round(elapsed, 1),
        }

    def create_job(self, file_id: Any, settings: Any) -> tuple[Job, dict[str, Any]]:
        media = self.get_media(file_id)
        plan = core.calculate_plan(settings, media)
        job_id = uuid.uuid4().hex
        job = Job(self, job_id, str(file_id), media, settings if isinstance(settings, dict) else {}, plan)
        with self.lock:
            self.jobs[job_id] = job
        job.start()
        return job, plan

    def get_job(self, job_id: str) -> Job:
        with self.lock:
            job = self.jobs.get(job_id)
        if not job:
            raise ApiError(404, "找不到这个压缩任务。")
        return job

    def find_output(self, output_id: str) -> dict[str, Any]:
        with self.lock:
            entry = self.outputs.get(output_id)
        if not entry:
            raise ApiError(404, "找不到这个输出文件，请重新压缩。")
        path = Path(entry["path"])
        if not path.is_file():
            raise ApiError(410, "输出文件已被移动或删除，请打开输出文件夹查看。")
        return entry

    # -- 打开文件夹 -------------------------------------------------------

    def reveal(self, path: Path, select_file: bool) -> None:
        try:
            if os.name == "nt":
                if select_file:
                    subprocess.Popen(
                        ["explorer.exe", "/select,", str(path)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                else:
                    os.startfile(str(path))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "-R" if select_file else "-a", str(path)])
            else:
                target = path.parent if select_file else path
                subprocess.Popen(["xdg-open", str(target)])
        except OSError as exc:
            raise ApiError(500, f"无法打开文件夹：{exc}") from exc


# ---------------------------------------------------------------------------
# HTTP 处理
# ---------------------------------------------------------------------------


class FramePressHandler(BaseHTTPRequestHandler):
    server_version = "FramePress/1.0"
    protocol_version = "HTTP/1.1"

    @property
    def state(self) -> AppState:
        return self.server.state  # type: ignore[attr-defined]

    # -- 基础输出 ---------------------------------------------------------

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        if getattr(self.server, "verbose", False):
            sys.stderr.write(f"[{_clock()}] {self.address_string()} {fmt % args}\n")

    def _security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        cache_control: str = "no-store",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self._security_headers()
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _error(self, status: int, message: str) -> None:
        self._json(status, {"ok": False, "error": message})

    # -- GET --------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        try:
            self._handle_get()
        except ApiError as exc:
            self._error(exc.status, exc.message)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            try:
                self._error(500, f"服务器内部错误：{exc}")
            except OSError:
                pass

    def _handle_get(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            self._serve_static("index.html")
            return
        if path == "/favicon.ico":
            self._send_bytes(
                302, b"", "text/plain; charset=utf-8",
                extra_headers={"Location": "/static/favicon.svg"},
            )
            return
        if path.startswith("/static/"):
            self._serve_static(urllib.parse.unquote(path[len("/static/"):]))
            return
        if path == "/api/health":
            self._json(200, {
                "ok": True,
                "app": core.APP_NAME,
                "version": core.APP_VERSION,
                "engine": core.engine_health(),
                "config": core.public_config(),
                "outputDir": str(OUTPUT_DIR),
            })
            return
        match = re.fullmatch(rf"/api/media/{ERROR_ID_PATTERN}/thumb", path)
        if match:
            self._serve_thumbnail(match.group(1))
            return
        match = re.fullmatch(rf"/api/outputs/{ERROR_ID_PATTERN}/download", path)
        if match:
            self._serve_download(match.group(1))
            return
        match = re.fullmatch(rf"/api/jobs/{ERROR_ID_PATTERN}", path)
        if match:
            job = self.state.get_job(match.group(1))
            self._json(200, job.snapshot())
            return
        raise ApiError(404, "页面或接口不存在。")

    def _serve_static(self, relative: str) -> None:
        if not relative or relative.endswith("/"):
            raise ApiError(404, "文件不存在。")
        try:
            target = (WEB_DIR / relative).resolve()
            target.relative_to(WEB_DIR.resolve())
        except (ValueError, OSError):
            raise ApiError(404, "文件不存在。") from None
        if not target.is_file():
            raise ApiError(404, "文件不存在。")
        contentType = STATIC_TYPES.get(target.suffix.lower()) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        body = target.read_bytes()
        headers: dict[str, str] = {}
        if contentType.startswith("text/html"):
            headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data: blob:; connect-src 'self'; font-src 'self' data:; "
                "media-src 'self' blob:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
            )
            headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
            cache = "no-cache"
        else:
            cache = "no-cache"
        self._send_bytes(200, body, contentType, cache_control=cache, extra_headers=headers)

    def _serve_thumbnail(self, file_id: str) -> None:
        media = self.state.get_media(file_id)
        thumb_path = media.get("thumbPath")
        if not thumb_path or not Path(thumb_path).is_file():
            raise ApiError(404, "没有可用的视频封面。")
        body = Path(thumb_path).read_bytes()
        self._send_bytes(
            200, body, "image/jpeg", cache_control="private, max-age=3600",
        )

    def _serve_download(self, output_id: str) -> None:
        entry = self.state.find_output(output_id)
        path = Path(entry["path"])
        size = path.stat().st_size
        filename = entry["filename"]
        # 现代浏览器都会优先使用 filename* 里的 UTF-8 中文文件名；filename 只作为
        # 旧客户端读取 Content-Disposition 时的通用后备名。
        ascii_name = "framepress-video.mp4"
        quoted = urllib.parse.quote(filename, safe="")
        disposition = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quoted}"
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", disposition)
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with path.open("rb") as handle:
                while True:
                    chunk = handle.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    # -- POST -------------------------------------------------------------

    def do_POST(self) -> None:  # noqa: N802
        try:
            self._handle_post()
        except ApiError as exc:
            # 有些错误发生在读取请求体之前（例如来源校验、格式校验、磁盘不足），
            # 关闭连接可以避免剩余的请求体被误当作下一次请求。
            self.close_connection = True
            self._error(exc.status, exc.message)
        except core.PlanError as exc:
            self.close_connection = True
            self._error(422, str(exc))
        except core.MediaError as exc:
            self.close_connection = True
            self._error(422, str(exc))
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            try:
                self.close_connection = True
                self._error(500, f"服务器内部错误：{exc}")
            except OSError:
                pass

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._error(405, "不支持跨域请求。")

    def _require_local_header(self) -> None:
        if self.headers.get("X-FramePress") != "1":
            raise ApiError(403, "请求来源校验失败，请从工具页面内操作。")

    def _read_json(self) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise ApiError(411, "请求缺少 Content-Length。")
        try:
            length = int(raw_length)
        except ValueError:
            raise ApiError(400, "请求长度无效。") from None
        if length <= 0 or length > MAX_JSON_BYTES:
            raise ApiError(413 if length > MAX_JSON_BYTES else 400, "请求内容为空或过大。")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(400, "请求内容不是有效的 JSON。") from None
        if not isinstance(data, dict):
            raise ApiError(400, "请求内容格式不正确。")
        return data

    def _handle_post(self) -> None:
        self._require_local_header()
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path == "/api/upload":
            self._handle_upload(parsed.query)
            return
        if path == "/api/plan":
            payload = self._read_json()
            media = self.state.get_media(payload.get("fileId"))
            plan = core.calculate_plan(payload.get("settings"), media)
            self._json(200, {"ok": True, "plan": plan})
            return
        if path == "/api/jobs":
            payload = self._read_json()
            job, plan = self.state.create_job(payload.get("fileId"), payload.get("settings"))
            self._json(201, {"ok": True, "jobId": job.id, "plan": plan, "job": job.snapshot()})
            return
        match = re.fullmatch(rf"/api/jobs/{ERROR_ID_PATTERN}/cancel", path)
        if match:
            job = self.state.get_job(match.group(1))
            job.cancel()
            self._json(200, {"ok": True, "job": job.snapshot()})
            return
        match = re.fullmatch(rf"/api/outputs/{ERROR_ID_PATTERN}/reveal", path)
        if match:
            entry = self.state.find_output(match.group(1))
            self.state.reveal(Path(entry["path"]), select_file=True)
            self._json(200, {"ok": True})
            return
        if path == "/api/reveal-output-folder":
            OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
            self.state.reveal(OUTPUT_DIR, select_file=False)
            self._json(200, {"ok": True})
            return
        raise ApiError(404, "页面或接口不存在。")

    def _handle_upload(self, query: str) -> None:
        params = urllib.parse.parse_qs(query, keep_blank_values=True)
        original_name = sanitize_filename((params.get("filename") or [""])[0])
        extension = Path(original_name).suffix.lower()
        if extension not in core.ALLOWED_EXTENSIONS:
            raise ApiError(
                415,
                "不支持这种文件格式。请选择 MP4、MOV、MKV、AVI、WebM、TS 等常见视频文件。",
            )
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise ApiError(411, "上传请求缺少文件大小。")
        try:
            length = int(raw_length)
        except ValueError:
            raise ApiError(400, "上传文件大小无效。") from None
        if length <= 0:
            raise ApiError(400, "文件内容为空。")
        max_bytes = 20 * 1024 ** 3
        if length > max_bytes:
            raise ApiError(413, "文件超过 20 GB 上限，请先分段或选择更小的视频。")
        try:
            free = shutil.disk_usage(DATA_DIR).free
        except OSError:
            free = None
        if free is not None and free < length + 128 * core.MB:
            raise ApiError(507, "磁盘剩余空间不足，请清理后再导入视频。")
        if not core.find_ffprobe() or not core.find_ffmpeg():
            raise ApiError(503, "FFmpeg 运行环境未准备好，请先运行 python setup_ffmpeg.py。")

        file_id = uuid.uuid4().hex
        source, thumb = self.state.save_upload(file_id, extension)
        registered = False
        try:
            remaining = length
            written = 0
            last_report = time.monotonic()
            with source.open("wb") as handle:
                while remaining > 0:
                    chunk = self.rfile.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        raise ApiError(400, "上传中断，文件没有传完，请重试。")
                    handle.write(chunk)
                    written += len(chunk)
                    remaining -= len(chunk)
                    if self.state.verbose and time.monotonic() - last_report > 2:
                        self.state.log(f"上传 {original_name}: {written / core.MB:.0f}/{length / core.MB:.0f} MB")
                        last_report = time.monotonic()
            if written != length:
                raise ApiError(400, "上传的文件大小与声明不一致，请重试。")
            info = core.probe_file(source)
            thumb_ok = core.make_thumbnail(source, thumb, float(info["durationSec"]))
            media = dict(info)
            media.update({
                "id": file_id,
                "name": original_name,
                "path": str(source),
                "thumbPath": str(thumb) if thumb_ok else None,
                "uploadedAt": time.time(),
            })
            with self.state.lock:
                self.state.media[file_id] = media
            registered = True
            self.state.log(
                f"已导入 {original_name}：{info['width']}×{info['height']}，"
                f"{info['durationSec']:.1f} 秒，{info['sizeBytes'] / core.MB:.1f} MB"
            )
            self._json(200, {
                "ok": True,
                "fileId": file_id,
                "media": self.state.public_media(media),
            })
        finally:
            if not registered:
                self.state.clean_upload(file_id)


class FramePressServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], state: AppState, verbose: bool = False):
        super().__init__(address, FramePressHandler)
        self.state = state
        self.verbose = verbose


# ---------------------------------------------------------------------------
# 启动入口
# ---------------------------------------------------------------------------


def _existing_instance(port: int) -> bool:
    if port <= 0:
        return False
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/api/health", timeout=1.0) as response:
            data = json.loads(response.read().decode("utf-8"))
        return data.get("app") == core.APP_NAME
    except Exception:  # noqa: BLE001
        return False


def _bind_server(host: str, preferred_port: int, state: AppState, verbose: bool) -> FramePressServer:
    if preferred_port == 0:
        return FramePressServer((host, 0), state, verbose)
    last_error: OSError | None = None
    for offset in range(0, 20):
        port = preferred_port + offset
        try:
            return FramePressServer((host, port), state, verbose)
        except OSError as exc:
            last_error = exc
    try:
        return FramePressServer((host, 0), state, verbose)
    except OSError as exc:
        raise SystemExit(f"无法启动本地服务：{exc or last_error}") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="帧压 FramePress · 本地视频压缩工具")
    parser.add_argument("--port", type=int, default=8765, help="监听端口，默认 8765；0 表示自动分配")
    parser.add_argument("--no-browser", action="store_true", help="启动后不要自动打开浏览器")
    parser.add_argument("--verbose", action="store_true", help="在控制台输出 HTTP 访问日志")
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        pass
    args = build_parser().parse_args(argv)
    if not core.python_version_ok():
        print("需要 Python 3.9 或更高版本。")
        return 1
    host = "127.0.0.1"
    state = AppState(verbose=args.verbose)

    if _existing_instance(args.port):
        url = f"http://{host}:{args.port}/"
        print(f"帧压已经在运行：{url}")
        if not args.no_browser:
            webbrowser.open(url)
        return 0

    state.prepare_directories()
    server = _bind_server(host, args.port, state, args.verbose)
    actual_port = server.server_address[1]
    url = f"http://{host}:{actual_port}/"
    engine = core.engine_health()
    print("")
    print("  帧压 FramePress · 本地视频压缩工具")
    print("  " + "─" * 44)
    print(f"  访问地址：{url}")
    print(f"  输出目录：{OUTPUT_DIR}")
    if engine["ready"]:
        print(f"  转码引擎：{engine['version']}")
    else:
        print("  [提示] 尚未找到 FFmpeg，请运行：python setup_ffmpeg.py")
    print("  按 Ctrl+C 可停止服务；直接关闭此窗口也可以。")
    print("")
    if not args.no_browser:
        def open_browser() -> None:
            time.sleep(0.5)
            try:
                webbrowser.open(url)
            except Exception:  # noqa: BLE001
                pass
        threading.Thread(target=open_browser, daemon=True).start()
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("\n正在停止服务，已运行的任务会被取消…", flush=True)
    finally:
        state.shutdown()
        server.server_close()
        print("服务已停止。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
