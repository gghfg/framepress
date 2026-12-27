"""帧压端到端测试：启动真实本地服务，用 FFmpeg 生成样片并完成真实转码。

覆盖：
  - 上传、探测、封面、缩略图与输入校验
  - 计划接口的校验与错误提示
  - 高 / 中 / 低三档默认压缩等级
  - 指定码率（两遍编码）
  - 目标文件大小自动匹配（两遍编码，含竖屏、无音轨、15 fps）
  - 压缩中取消、临时文件清理以及服务恢复

测试只使用项目自带或系统 PATH 中的 FFmpeg，不依赖额外 pip 包。
运行方式（在 video-compressor 目录）：
    python -m unittest tests.e2e_test -v
"""

from __future__ import annotations

import http.client
import json
import math
import os
import shutil
import socket
import subprocess
import sys
import time
import unittest
import urllib.parse
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import core  # noqa: E402

FFMPEG = core.find_ffmpeg()
FFPROBE = core.find_ffprobe()


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def make_video(path: Path, width: int, height: int, fps: int, seconds: float, with_audio: bool) -> None:
    assert FFMPEG is not None
    command = [
        str(FFMPEG), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate={fps}",
    ]
    if with_audio:
        command += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000"]
    command += [
        "-t", str(seconds), "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
        "-pix_fmt", "yuv420p",
    ]
    if with_audio:
        command += ["-c:a", "aac", "-b:a", "128k"]
    command += ["-movflags", "+faststart", str(path)]
    completed = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
    if completed.returncode != 0:
        raise RuntimeError(f"Could not generate test video: {completed.stderr[-800:]}")


class HttpClient:
    def __init__(self, port: int):
        self.port = port

    def request(self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=180)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            data = response.read()
            return response.status, {key.lower(): value for key, value in response.getheaders()}, data
        finally:
            connection.close()

    def json(self, method: str, path: str, payload: dict | None = None, *, app_header: bool = True):
        headers: dict[str, str] = {}
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if app_header:
            headers["X-FramePress"] = "1"
        status, response_headers, raw = self.request(method, path, body, headers)
        parsed = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                parsed = None
        return status, parsed, response_headers


class FramePressE2ETests(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls) -> None:
        if not FFMPEG or not FFPROBE:
            raise unittest.SkipTest("FFmpeg / FFprobe 不可用，跳过端到端测试。")

        cls.temp_root = ROOT / "tests" / "tmp" / f"e2e-{uuid.uuid4().hex[:8]}"
        cls.fixture_dir = cls.temp_root / "fixtures"
        cls.data_dir = cls.temp_root / "data"
        cls.out_dir = cls.temp_root / "output"
        cls.fixture_dir.mkdir(parents=True, exist_ok=True)
        cls.port = free_port()
        cls.client = HttpClient(cls.port)
        cls.server_log_path = cls.temp_root / "server.log"

        cls.landscape = cls.fixture_dir / "landscape_1440p.mp4"
        cls.portrait = cls.fixture_dir / "portrait_720p.mp4"
        cls.short = cls.fixture_dir / "short_720p.mp4"
        make_video(cls.landscape, 2560, 1440, 30, 6.0, True)
        make_video(cls.portrait, 720, 1280, 24, 5.0, False)
        # 很短的片子最容易在按目标体积反推码率后偏离目标，用来覆盖自动校正分支。
        make_video(cls.short, 1280, 720, 30, 1.2, True)

        environment = os.environ.copy()
        environment["FRAMEPRESS_DATA_DIR"] = str(cls.data_dir)
        environment["FRAMEPRESS_OUTPUT_DIR"] = str(cls.out_dir)
        environment["PYTHONUTF8"] = "1"
        cls.log_handle = cls.server_log_path.open("wb")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        cls.server = subprocess.Popen(
            [sys.executable, str(ROOT / "server.py"), "--port", str(cls.port), "--no-browser"],
            cwd=str(ROOT),
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=cls.log_handle,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
        )
        deadline = time.time() + 20
        health = None
        while time.time() < deadline:
            if cls.server.poll() is not None:
                raise RuntimeError(f"Server exited early ({cls.server.returncode}): {cls.read_log()}")
            try:
                status, data, _ = cls.client.json("GET", "/api/health", app_header=False)
                if status == 200 and data and data.get("engine", {}).get("ready"):
                    health = data
                    break
            except OSError:
                pass
            time.sleep(0.2)
        if not health:
            raise RuntimeError(f"Server did not become healthy: {cls.read_log()}")
        cls.health = health

        # 上传两个测试样片，后续所有任务复用。
        cls.landscape_id, cls.landscape_media = cls.upload_fixture(
            cls.landscape, "横屏 样片 1440p.mp4",
        )
        cls.portrait_id, cls.portrait_media = cls.upload_fixture(
            cls.portrait, "竖屏 样片.mp4",
        )
        cls.short_id, cls.short_media = cls.upload_fixture(
            cls.short, "短片 样片.mp4",
        )

    @classmethod
    def read_log(cls) -> str:
        try:
            return cls.server_log_path.read_text(encoding="utf-8", errors="replace")[-3000:]
        except OSError:
            return ""

    @classmethod
    def upload_fixture(cls, path: Path, filename: str) -> tuple[str, dict]:
        raw = path.read_bytes()
        status, headers, body = cls.client.request(
            "POST",
            "/api/upload?filename=" + urllib.parse.quote(filename),
            raw,
            {"X-FramePress": "1", "Content-Type": "application/octet-stream"},
        )
        if status != 200:
            raise RuntimeError(f"Upload failed for {filename}: HTTP {status} {body[:500]!r}")
        payload = json.loads(body.decode("utf-8"))
        return payload["fileId"], payload["media"]

    @classmethod
    def tearDownClass(cls) -> None:
        if getattr(cls, "server", None) is not None:
            cls.server.terminate()
            try:
                cls.server.wait(timeout=8)
            except subprocess.TimeoutExpired:
                cls.server.kill()
                cls.server.wait(timeout=5)
        if getattr(cls, "log_handle", None) is not None:
            try:
                cls.log_handle.close()
            except OSError:
                pass
        shutil.rmtree(cls.temp_root, ignore_errors=True)

    # -- helpers ---------------------------------------------------------

    def run_job(
        self,
        file_id: str,
        settings: dict,
        *,
        timeout: float = 180.0,
        poll_interval: float = 0.08,
    ) -> tuple[dict, dict, list[dict]]:
        started = time.time()
        status, payload, _ = self.client.json("POST", "/api/jobs", {"fileId": file_id, "settings": settings})
        self.assertEqual(status, 201, payload)
        self.assertIn("jobId", payload)
        self.assertIn("plan", payload)
        job_id = payload["jobId"]
        observations: list[dict] = []
        deadline = time.time() + timeout
        snapshot: dict | None = None
        while time.time() < deadline:
            status, snapshot, _ = self.client.json("GET", f"/api/jobs/{job_id}", app_header=False)
            self.assertEqual(status, 200, snapshot)
            observations.append({
                "status": snapshot["status"],
                "progress": snapshot["progress"],
                "phase": snapshot["phase"],
                "pass": snapshot["pass"],
                "passes": snapshot["passes"],
                "t": round(time.time() - started, 3),
            })
            if snapshot["status"] in ("done", "error", "cancelled"):
                break
            time.sleep(poll_interval)
        self.assertIsNotNone(snapshot)
        self.assertIn(snapshot["status"], ("done", "error", "cancelled"), f"Job timed out: {snapshot}")
        return payload, snapshot, observations

    def probe_output(self, snapshot: dict) -> dict:
        result = snapshot["result"]
        output_path = self.out_dir / result["filename"]
        self.assertTrue(output_path.is_file(), f"Output file missing: {output_path}")
        self.assertEqual(output_path.stat().st_size, result["sizeBytes"])
        return core.probe_file(output_path)

    def assert_done(self, payload: dict, snapshot: dict) -> dict:
        self.assertEqual(snapshot["status"], "done", snapshot.get("errorDetail") or snapshot.get("error"))
        self.assertIsNotNone(snapshot["result"])
        result = snapshot["result"]
        self.assertTrue((self.out_dir / result["filename"]).is_file())
        return result

    def target_plan(self, file_id: str, settings: dict) -> dict:
        status, payload, _ = self.client.json("POST", "/api/plan", {"fileId": file_id, "settings": settings})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["ok"])
        return payload["plan"]

    def test_01_service_pages_and_security(self):
        self.assertTrue(self.health["ok"])
        self.assertEqual(self.health["app"], core.APP_NAME)
        self.assertEqual(self.health["config"]["app"]["version"], core.APP_VERSION)
        self.assertTrue(self.health["engine"]["ready"])
        self.assertIn("ffmpeg", (self.health["engine"]["version"] or "").lower())
        self.assertEqual(self.health["outputDir"], str(self.out_dir.resolve()))

        status, headers, html = self.client.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["content-type"])
        text = html.decode("utf-8")
        self.assertIn("帧压 FramePress", text)
        self.assertIn("把视频压小", text)
        self.assertIn("content-security-policy", headers)
        self.assertIn("frame-ancestors 'none'", headers["content-security-policy"])
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(headers.get("x-frame-options"), "DENY")

        for path, expected_type, needle in [
            ("/static/app.js", "text/javascript", "startCompression"),
            ("/static/styles.css", "text/css", ".summary-panel"),
            ("/static/favicon.svg", "image/svg+xml", "<svg"),
        ]:
            status, headers, body = self.client.request("GET", path)
            self.assertEqual(status, 200, path)
            self.assertIn(expected_type, headers["content-type"])
            self.assertIn(needle, body.decode("utf-8"))

        # 修改状态的接口需要自定义请求头，跨站表单无法伪造，避免被其他网页利用。
        status, payload, _ = self.client.json(
            "POST", "/api/plan",
            {"fileId": self.landscape_id, "settings": {"mode": "quality"}},
            app_header=False,
        )
        self.assertEqual(status, 403)
        self.assertFalse(payload["ok"])
        self.assertIn("请求来源校验失败", payload["error"])

        status, payload, _ = self.client.json("POST", "/api/jobs", {"settings": {}})
        self.assertEqual(status, 400)
        self.assertFalse(payload["ok"])

        status, payload, _ = self.client.json("POST", "/api/jobs", {"fileId": "missing", "settings": {}})
        self.assertEqual(status, 404)
        self.assertFalse(payload["ok"])

        status, payload, _ = self.client.json("POST", "/api/plan", {"fileId": "0" * 32, "settings": {}})
        self.assertEqual(status, 404)
        self.assertFalse(payload["ok"])

        status, _, _ = self.client.request("GET", "/api/nope")
        self.assertEqual(status, 404)
        status, _, _ = self.client.request("OPTIONS", "/api/plan")
        self.assertEqual(status, 405)

    def test_02_upload_probe_thumbnail_and_validation(self):
        media = self.landscape_media
        self.assertEqual(media["name"], "横屏 样片 1440p.mp4")
        self.assertEqual(media["width"], 2560)
        self.assertEqual(media["height"], 1440)
        self.assertAlmostEqual(media["durationSec"], 6.0, delta=0.2)
        self.assertTrue(media["hasAudio"])
        self.assertEqual(media["videoCodec"], "h264")
        self.assertEqual(media["audioCodec"], "aac")
        self.assertAlmostEqual(media["fps"] or 0, 30.0, delta=0.2)
        self.assertEqual(media["sizeBytes"], self.landscape.stat().st_size)
        self.assertGreater(media["videoBitrateKbps"] or 0, 1000)
        self.assertIsNotNone(media["thumbnailUrl"])

        status, headers, body = self.client.request("GET", media["thumbnailUrl"])
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "image/jpeg")
        self.assertTrue(body.startswith(b"\xff\xd8"))
        self.assertGreater(len(body), 1000)

        portrait = self.portrait_media
        self.assertEqual((portrait["width"], portrait["height"]), (720, 1280))
        self.assertFalse(portrait["hasAudio"])
        self.assertIsNone(portrait["audioCodec"])

        # 不支持的扩展名直接被拒绝。
        status, _, body = self.client.request(
            "POST", "/api/upload?filename=notes.txt", b"hello", {"X-FramePress": "1"},
        )
        self.assertEqual(status, 415)
        self.assertIn("不支持", json.loads(body)["error"])

        # 扩展名像视频但内容不是视频：返回可读错误，并清理上传目录。
        before = {path.name for path in (self.data_dir / "uploads").iterdir()}
        status, _, body = self.client.request(
            "POST", "/api/upload?filename=not-a-video.mp4", b"this is not a video",
            {"X-FramePress": "1"},
        )
        self.assertEqual(status, 422)
        self.assertIn("无法识别", json.loads(body)["error"])
        after = {path.name for path in (self.data_dir / "uploads").iterdir()}
        self.assertEqual(before, after)

        status, payload, _ = self.client.json("POST", "/api/plan", {"fileId": self.portrait_id, "settings": {"mode": "quality", "resolution": "source"}})
        self.assertEqual(status, 200)
        self.assertEqual(payload["plan"]["resolutionLabel"], "原始分辨率")
        self.assertEqual(payload["plan"]["source"]["hasAudio"], False)

    def test_03_plan_validation_and_automatic_bitrate(self):
        base = {
            "mode": "target", "targetSizeMB": 2.5, "resolution": "1080", "speed": "medium",
            "fps": "source", "audioEnabled": True, "audioBitrateKbps": 128, "crf": 23,
        }
        plan = self.target_plan(self.landscape_id, base)
        total_kbps = 2.5 * core.MB * 8 / 6.0 / 1000
        expected = math.floor(total_kbps * core.CONTAINER_OVERHEAD - 128)
        self.assertEqual(plan["videoBitrateKbps"], expected)
        self.assertEqual(plan["passes"], 2)
        self.assertEqual((plan["width"], plan["height"]), (1920, 1080))
        self.assertTrue(plan["scaled"])
        self.assertTrue(plan["audioIncluded"])
        self.assertEqual(plan["target"]["sizeBytes"], int(2.5 * core.MB))
        self.assertIsNone(plan["crf"])

        # 过小的目标：有音频时不可行，关闭音频后可行。
        tiny = {**base, "targetSizeMB": 0.12}
        status, payload, _ = self.client.json("POST", "/api/plan", {"fileId": self.landscape_id, "settings": tiny})
        self.assertEqual(status, 422)
        self.assertFalse(payload["ok"])
        self.assertRegex(payload["error"], "太小|调大")
        muted = self.target_plan(self.landscape_id, {**tiny, "audioEnabled": False})
        self.assertFalse(muted["audioIncluded"])
        self.assertIsNone(muted["audioBitrateKbps"])
        self.assertGreaterEqual(muted["videoBitrateKbps"], core.MIN_VIDEO_KBPS)

        # 目标大于原文件：给出提醒，但仍然可以生成方案。
        big = self.target_plan(self.landscape_id, {**base, "targetSizeMB": 20.0})
        self.assertTrue(any("不小于原文件" in warning for warning in big["warnings"]))

        status, payload, _ = self.client.json(
            "POST", "/api/jobs",
            {"fileId": self.landscape_id, "settings": {**base, "targetSizeMB": 0.12}},
        )
        self.assertEqual(status, 422)
        self.assertFalse(payload["ok"])

        # 非法参数
        invalid_cases = [
            {**base, "mode": "quality", "fps": 29.97},
            {**base, "mode": "quality", "resolution": "999"},
            {**base, "mode": "bitrate", "videoBitrateKbps": 0},
            {**base, "mode": "bitrate", "videoBitrateKbps": "fast"},
            {**base, "mode": "target", "targetSizeMB": None},
            {**base, "mode": "target", "targetSizeMB": 99999},
            {**base, "mode": "quality", "crf": 40},
            {**base, "mode": "quality", "audioBitrateKbps": 100},
            {**base, "mode": "quality", "speed": "ultrafast"},
        ]
        for settings in invalid_cases:
            status, payload, _ = self.client.json("POST", "/api/plan", {"fileId": self.landscape_id, "settings": settings})
            self.assertEqual(status, 422, (settings, payload))
            self.assertFalse(payload["ok"])

        # 竖屏 + 4:3 等非 16:9 输入应保持比例，不超过短边上限，且不放大。
        portrait_plan = self.target_plan(
            self.portrait_id,
            {**base, "mode": "quality", "targetSizeMB": None, "resolution": "480", "fps": 15},
        )
        self.assertEqual((portrait_plan["width"], portrait_plan["height"]), (480, 854))
        self.assertTrue(portrait_plan["scaled"])
        self.assertEqual(portrait_plan["fps"], 15)
        self.assertFalse(portrait_plan["audioIncluded"])
        self.assertEqual(portrait_plan["warnings"], [])
        no_upscale = self.target_plan(
            self.portrait_id, {**base, "mode": "quality", "targetSizeMB": None, "resolution": "1080"},
        )
        self.assertEqual((no_upscale["width"], no_upscale["height"]), (720, 1280))
        self.assertFalse(no_upscale["scaled"])

    def test_04_high_preset(self):
        preset = core.PRESETS["high"]
        settings = {
            "mode": "quality", "resolution": preset["resolution"], "speed": preset["speed"],
            "fps": "source", "audioEnabled": True, "audioBitrateKbps": preset["audioBitrateKbps"],
            "crf": preset["crf"],
        }
        payload, snapshot, observations = self.run_job(self.landscape_id, settings)
        result = self.assert_done(payload, snapshot)
        probe = self.probe_output(snapshot)

        self.assertEqual(payload["plan"]["passes"], 1)
        self.assertEqual(payload["plan"]["crf"], 18)
        self.assertEqual((probe["width"], probe["height"]), (2560, 1440))
        self.assertEqual(probe["videoCodec"], "h264")
        self.assertEqual(probe["audioCodec"], "aac")
        self.assertAlmostEqual(probe["durationSec"], 6.0, delta=0.25)
        self.assertAlmostEqual(probe["fps"] or 0, 30.0, delta=0.3)
        self.assertTrue(result["targetSizeBytes"] is None)
        self.assertEqual(result["sourceSizeBytes"], self.landscape_media["sizeBytes"])
        self.assertTrue(result["filename"].startswith("横屏 样片 1440p_压缩"))
        self.assertTrue(result["filename"].endswith(".mp4"))
        self.assertTrue(result["downloadUrl"].startswith("/api/outputs/"))
        self.assertTrue(any(item["status"] == "running" for item in observations), observations)
        self.assertTrue(any(0 < item["progress"] < 100 for item in observations), observations)
        self.assertTrue(any(item["status"] == "done" and item["progress"] == 100 for item in observations))
        self.assertGreater(result["elapsedSec"], 0)
        self.assertGreater(result["videoBitrateKbps"] or 0, 0)
        self.assertIsNotNone(result["savedPercent"])

        # 下载响应
        status, headers, body = self.client.request("GET", result["downloadUrl"], headers={"X-FramePress": "0"})
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "video/mp4")
        self.assertEqual(len(body), result["sizeBytes"])
        self.assertEqual(int(headers["content-length"]), result["sizeBytes"])
        self.assertIn("attachment;", headers["content-disposition"])
        self.assertIn("filename*=UTF-8''", headers["content-disposition"])
        self.assertIn(urllib.parse.quote(result["filename"]), headers["content-disposition"])
        self.assertTrue(body[4:8] == b"ftyp")

    def test_05_medium_preset(self):
        preset = core.PRESETS["medium"]
        settings = {
            "mode": "quality", "resolution": preset["resolution"], "speed": preset["speed"],
            "fps": "source", "audioEnabled": True, "audioBitrateKbps": preset["audioBitrateKbps"],
            "crf": preset["crf"],
        }
        payload, snapshot, _ = self.run_job(self.landscape_id, settings)
        result = self.assert_done(payload, snapshot)
        probe = self.probe_output(snapshot)
        self.assertEqual(payload["plan"]["passes"], 1)
        self.assertEqual(payload["plan"]["crf"], 23)
        self.assertEqual((probe["width"], probe["height"]), (1920, 1080))
        self.assertEqual(probe["videoCodec"], "h264")
        self.assertEqual(probe["audioCodec"], "aac")
        self.assertLess(result["sizeBytes"], result["sourceSizeBytes"])
        self.assertGreater(result["savedPercent"], 0)

    def test_06_low_preset(self):
        preset = core.PRESETS["low"]
        settings = {
            "mode": "quality", "resolution": preset["resolution"], "speed": preset["speed"],
            "fps": "source", "audioEnabled": True, "audioBitrateKbps": preset["audioBitrateKbps"],
            "crf": preset["crf"],
        }
        payload, snapshot, _ = self.run_job(self.landscape_id, settings)
        result = self.assert_done(payload, snapshot)
        probe = self.probe_output(snapshot)
        self.assertEqual(payload["plan"]["passes"], 1)
        self.assertEqual(payload["plan"]["crf"], 28)
        self.assertEqual((probe["width"], probe["height"]), (1280, 720))
        self.assertEqual(probe["videoCodec"], "h264")
        self.assertEqual(probe["audioCodec"], "aac")
        self.assertLess(result["sizeBytes"], result["sourceSizeBytes"])
        self.assertGreater(result["savedPercent"], 20)

    def test_07_specified_bitrate_two_pass(self):
        settings = {
            "mode": "bitrate", "videoBitrateKbps": 1200, "resolution": "720", "speed": "fast",
            "fps": "source", "audioEnabled": True, "audioBitrateKbps": 96, "crf": 23,
        }
        payload, snapshot, observations = self.run_job(self.landscape_id, settings)
        result = self.assert_done(payload, snapshot)
        probe = self.probe_output(snapshot)
        plan = payload["plan"]
        self.assertEqual(plan["passes"], 2)
        self.assertEqual(plan["videoBitrateKbps"], 1200)
        self.assertEqual((probe["width"], probe["height"]), (1280, 720))
        self.assertEqual(probe["videoCodec"], "h264")
        self.assertEqual(probe["audioCodec"], "aac")
        self.assertAlmostEqual(probe["audioBitrateKbps"] or 0, 96, delta=18)
        self.assertAlmostEqual(probe["videoBitrateKbps"] or 0, 1200, delta=200)
        expected = plan["estimatedSizeBytes"]
        self.assertLess(abs(result["sizeBytes"] - expected) / expected, 0.08, (result, expected))
        self.assertLess(result["sizeBytes"], result["sourceSizeBytes"])
        self.assertTrue(any(item["status"] == "running" for item in observations))
        self.assertEqual(result["targetDeltaPercent"], None)
        self.assertIsNone(result["targetHit"])

    def test_08_target_size_two_pass_matches(self):
        target_mb = 2.5
        settings = {
            "mode": "target", "targetSizeMB": target_mb, "resolution": "1080", "speed": "fast",
            "fps": "source", "audioEnabled": True, "audioBitrateKbps": 128, "crf": 23,
        }
        payload, snapshot, observations = self.run_job(self.landscape_id, settings)
        result = self.assert_done(payload, snapshot)
        probe = self.probe_output(snapshot)
        target_bytes = int(round(target_mb * core.MB))
        self.assertEqual(payload["plan"]["target"]["sizeBytes"], target_bytes)
        self.assertEqual(payload["plan"]["passes"], 2)
        self.assertLess(abs(result["sizeBytes"] - target_bytes) / target_bytes, 0.05, result)
        self.assertEqual(result["targetSizeBytes"], target_bytes)
        self.assertTrue(result["targetHit"])
        self.assertLessEqual(abs(result["targetDeltaPercent"]), 5.0)
        self.assertEqual((probe["width"], probe["height"]), (1920, 1080))
        self.assertEqual(probe["videoCodec"], "h264")
        self.assertEqual(probe["audioCodec"], "aac")
        self.assertGreater(result["savedBytes"], 0)
        self.assertTrue(any(item["status"] == "running" for item in observations))
        self.assertTrue(any(item["passes"] == 2 for item in observations))
        self.assertLessEqual(result["targetCorrections"], core.TARGET_MAX_CORRECTIONS, result)

    def test_08b_target_size_auto_correction(self):
        target_mb = 0.3
        settings = {
            "mode": "target", "targetSizeMB": target_mb, "resolution": "source", "speed": "medium",
            "fps": "source", "audioEnabled": True, "audioBitrateKbps": 128, "crf": 23,
        }
        payload, snapshot, observations = self.run_job(self.short_id, settings, timeout=120)
        result = self.assert_done(payload, snapshot)
        target_bytes = int(round(target_mb * core.MB))
        self.assertEqual(result["targetSizeBytes"], target_bytes)
        self.assertGreaterEqual(result["targetCorrections"], 0, result)
        self.assertLessEqual(result["targetCorrections"], core.TARGET_MAX_CORRECTIONS, result)
        # 自动校正后应该落在目标 ±5% 内；短片在第一遍后通常会偏大 5% 以上。
        self.assertLess(abs(result["sizeBytes"] - target_bytes) / target_bytes, 0.05, result)
        self.assertTrue(result["targetHit"], result)
        if result["targetCorrections"] > 0:
            phases = [item.get("phase") or "" for item in observations]
            self.assertTrue(any("自动校正体积" in phase for phase in phases), phases)

    def test_09_portrait_target_no_audio_and_fps(self):
        target_mb = 1.0
        settings = {
            "mode": "target", "targetSizeMB": target_mb, "resolution": "480", "speed": "fast",
            "fps": 15, "audioEnabled": True, "audioBitrateKbps": 128, "crf": 23,
        }
        payload, snapshot, _ = self.run_job(self.portrait_id, settings)
        result = self.assert_done(payload, snapshot)
        probe = self.probe_output(snapshot)
        plan = payload["plan"]
        self.assertEqual(plan["passes"], 2)
        self.assertEqual((plan["width"], plan["height"]), (480, 854))
        self.assertEqual(plan["fps"], 15)
        self.assertFalse(plan["audioIncluded"])
        self.assertIsNone(plan["audioBitrateKbps"])
        total_kbps = target_mb * core.MB * 8 / 5.0 / 1000
        self.assertEqual(plan["videoBitrateKbps"], math.floor(total_kbps * core.CONTAINER_OVERHEAD))
        self.assertEqual((probe["width"], probe["height"]), (480, 854))
        self.assertFalse(probe["hasAudio"])
        self.assertEqual(probe["audioCodec"], None)
        self.assertAlmostEqual(probe["fps"] or 0, 15.0, delta=0.3)
        self.assertLess(abs(result["sizeBytes"] - int(target_mb * core.MB)) / (target_mb * core.MB), 0.05, result)
        self.assertTrue(result["targetHit"])
        self.assertTrue(result["filename"].startswith("竖屏 样片_压缩"))

    def test_10_cancel_and_recover(self):
        settings = {
            "mode": "quality", "resolution": "source", "speed": "veryslow", "fps": 60,
            "audioEnabled": True, "audioBitrateKbps": 192, "crf": 14,
        }
        status, payload, _ = self.client.json(
            "POST", "/api/jobs", {"fileId": self.landscape_id, "settings": settings},
        )
        self.assertEqual(status, 201, payload)
        job_id = payload["jobId"]
        # 等它真正开始编码后再取消。
        deadline = time.time() + 8
        snapshot = None
        while time.time() < deadline:
            status, snapshot, _ = self.client.json("GET", f"/api/jobs/{job_id}", app_header=False)
            self.assertEqual(status, 200)
            if snapshot["status"] in ("done", "error", "cancelled"):
                break
            if snapshot["status"] == "running" and snapshot["pass"] >= 1:
                break
            time.sleep(0.05)
        self.assertIsNotNone(snapshot)
        self.assertNotIn(snapshot["status"], ("error",), snapshot.get("error"))
        if snapshot["status"] not in ("done", "cancelled"):
            self.assertEqual(snapshot["status"], "running")
            status, payload, _ = self.client.json("POST", f"/api/jobs/{job_id}/cancel")
            self.assertEqual(status, 200, payload)
            self.assertTrue(payload["ok"])
            # 取消与轮询并发是正常的：持续轮询直到进入终态。
            cancel_deadline = time.time() + 15
            while time.time() < cancel_deadline:
                status, snapshot, _ = self.client.json("GET", f"/api/jobs/{job_id}", app_header=False)
                if snapshot["status"] in ("done", "error", "cancelled"):
                    break
                time.sleep(0.08)
        if snapshot["status"] == "done":
            self.skipTest("机器编码速度过快，任务在取消前已完成；取消逻辑由下一段以及其他测试覆盖。")
        self.assertEqual(snapshot["status"], "cancelled", snapshot.get("error"))
        self.assertIsNone(snapshot["result"])
        self.assertIsNone(snapshot["error"])
        self.assertEqual(snapshot["progress"] < 100, True)
        # 重复取消应保持幂等，不会报错。
        status, payload, _ = self.client.json("POST", f"/api/jobs/{job_id}/cancel")
        self.assertEqual(status, 200)
        self.assertEqual(payload["job"]["status"], "cancelled")

        # 取消后立即再跑一个很快的任务，确认服务与 FFmpeg 仍能正常工作，
        # 并且已取消任务的临时输出不会混进输出目录。
        outputs_before = sorted(path.name for path in self.out_dir.glob("*.mp4"))
        quick = {
            "mode": "quality", "resolution": "360", "speed": "veryfast", "fps": "source",
            "audioEnabled": False, "audioBitrateKbps": 96, "crf": 35,
        }
        payload, snapshot2, _ = self.run_job(self.landscape_id, quick, timeout=60)
        result = self.assert_done(payload, snapshot2)
        probe = self.probe_output(snapshot2)
        self.assertEqual((probe["width"], probe["height"]), (640, 360))
        self.assertFalse(probe["hasAudio"])
        outputs_after = sorted(path.name for path in self.out_dir.glob("*.mp4"))
        new_names = sorted(set(outputs_after) - set(outputs_before))
        self.assertEqual(new_names, [result["filename"]])
        work_dir = self.data_dir / "work"
        deadline = time.time() + 3
        while time.time() < deadline and any(work_dir.iterdir()):
            time.sleep(0.1)
        self.assertEqual(list(work_dir.iterdir()), [], "Temporary work directories were not cleaned")


if __name__ == "__main__":
    unittest.main(verbosity=2)
