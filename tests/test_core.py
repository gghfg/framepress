"""帧压核心逻辑单元测试（只依赖 Python 标准库）。

运行方式（在 video-compressor 目录）：
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import core  # noqa: E402


def sample_media(**overrides):
    media = {
        "sizeBytes": 200 * core.MB,
        "durationSec": 20.0,
        "width": 1920,
        "height": 1080,
        "fps": 30.0,
        "hasAudio": True,
        "videoBitrateKbps": 6000,
        "audioBitrateKbps": 128,
        "audioCodec": "aac",
    }
    media.update(overrides)
    return media


def quality_settings(**overrides):
    settings = {
        "mode": "quality",
        "resolution": "source",
        "speed": "medium",
        "fps": "source",
        "audioEnabled": True,
        "audioBitrateKbps": 128,
        "crf": 23,
    }
    settings.update(overrides)
    return settings


class PresetTests(unittest.TestCase):
    def test_three_levels_have_expected_defaults(self):
        self.assertEqual(list(core.PRESETS.keys()), ["high", "medium", "low"])
        self.assertEqual([core.PRESETS[key]["crf"] for key in ("high", "medium", "low")], [18, 23, 28])
        self.assertEqual([core.PRESETS[key]["resolution"] for key in ("high", "medium", "low")], ["source", "1080", "720"])
        self.assertEqual([core.PRESETS[key]["speed"] for key in ("high", "medium", "low")], ["slow", "medium", "fast"])
        self.assertEqual([core.PRESETS[key]["audioBitrateKbps"] for key in ("high", "medium", "low")], [192, 128, 96])

    def test_public_config_is_complete(self):
        config = core.public_config()
        self.assertEqual([item["id"] for item in config["levels"]], ["high", "medium", "low"])
        self.assertEqual(len(config["resolutions"]), 7)
        self.assertIn("maxUploadBytes", config["limits"])
        self.assertEqual(config["limits"]["minCrf"], 14)
        self.assertEqual(config["limits"]["maxCrf"], 35)
        self.assertEqual(config["limits"]["maxUploadBytes"], 20 * 1024 ** 3)


class DimensionTests(unittest.TestCase):
    def test_landscape_1080p_to_720p(self):
        self.assertEqual(core.output_dimensions(1920, 1080, "720"), (1280, 720))

    def test_4k_to_1440p(self):
        self.assertEqual(core.output_dimensions(3840, 2160, "1440"), (2560, 1440))

    def test_portrait_uses_short_side_cap(self):
        self.assertEqual(core.output_dimensions(1080, 1920, "720"), (720, 1280))
        self.assertEqual(core.output_dimensions(2160, 3840, "1080"), (1080, 1920))

    def test_never_upscales(self):
        self.assertEqual(core.output_dimensions(1280, 720, "1080"), (1280, 720))
        self.assertEqual(core.output_dimensions(720, 1280, "1080"), (720, 1280))
        self.assertEqual(core.output_dimensions(640, 360, "source"), (640, 360))

    def test_odd_dimensions_result_in_even_numbers(self):
        width, height = core.output_dimensions(1918, 1078, "720")
        self.assertEqual(width % 2, 0)
        self.assertEqual(height % 2, 0)
        self.assertLessEqual(min(width, height), 720)
        self.assertLessEqual(width, 1918)
        self.assertLessEqual(height, 1078)


class SettingsValidationTests(unittest.TestCase):
    def test_quality_defaults(self):
        clean = core.normalize_settings({})
        self.assertEqual(clean["mode"], "quality")
        self.assertEqual(clean["resolution"], "source")
        self.assertEqual(clean["speed"], "medium")
        self.assertEqual(clean["fps"], "source")
        self.assertTrue(clean["audioEnabled"])
        self.assertEqual(clean["audioBitrateKbps"], 128)
        self.assertEqual(clean["crf"], 23)
        self.assertIsNone(clean["videoBitrateKbps"])
        self.assertIsNone(clean["targetSizeMB"])

    def test_fps_string_number_is_accepted(self):
        clean = core.normalize_settings(quality_settings(fps="30"))
        self.assertEqual(clean["fps"], 30)

    def test_rejects_invalid_modes(self):
        for mode in ("", "fast", None, "TARGET"):
            with self.subTest(mode=mode), self.assertRaises(core.PlanError):
                core.normalize_settings(quality_settings(mode=mode))

    def test_rejects_invalid_resolution(self):
        for value in ("999", "4k", "", None):
            with self.subTest(value=value), self.assertRaises(core.PlanError):
                core.normalize_settings(quality_settings(resolution=value))

    def test_rejects_invalid_fps(self):
        for value in (30.5, "29.97", 120, 0, -1, True, "abc"):
            with self.subTest(value=value), self.assertRaises(core.PlanError):
                core.normalize_settings(quality_settings(fps=value))

    def test_rejects_invalid_numbers(self):
        cases = [
            {"crf": 13},
            {"crf": 36},
            {"crf": 23.5},
            {"crf": True},
            {"audioBitrateKbps": 100},
            {"audioBitrateKbps": "128k"},
            {"audioEnabled": "yes"},
            {"speed": "ultrafast"},
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides), self.assertRaises(core.PlanError):
                core.normalize_settings(quality_settings(**overrides))

    def test_target_requires_value(self):
        with self.assertRaisesRegex(core.PlanError, "目标文件大小"):
            core.normalize_settings({"mode": "target", "targetSizeMB": None})

    def test_bitrate_requires_value(self):
        with self.assertRaisesRegex(core.PlanError, "视频码率"):
            core.normalize_settings({"mode": "bitrate", "videoBitrateKbps": None})

    def test_target_range_checked(self):
        for value in (0.09, 20481, float("nan"), float("inf"), True, "abc"):
            with self.subTest(value=value), self.assertRaises(core.PlanError):
                core.normalize_settings({"mode": "target", "targetSizeMB": value})

    def test_bitrate_range_checked(self):
        for value in (49, 100001, 1500.5, "fast", False):
            with self.subTest(value=value), self.assertRaises(core.PlanError):
                core.normalize_settings({"mode": "bitrate", "videoBitrateKbps": value})

    def test_unused_fields_can_be_absent(self):
        clean = core.normalize_settings({"mode": "quality", "resolution": "720", "speed": "fast", "fps": "source",
                                         "audioEnabled": True, "audioBitrateKbps": 96, "crf": 28})
        self.assertIsNone(clean["videoBitrateKbps"])
        self.assertIsNone(clean["targetSizeMB"])

    def test_non_dict_settings_rejected(self):
        for value in (None, [], "quality", 3):
            with self.subTest(value=value), self.assertRaises(core.PlanError):
                core.normalize_settings(value)


class PlanTests(unittest.TestCase):
    def test_quality_plan_uses_crf_and_single_pass(self):
        plan = core.calculate_plan(quality_settings(crf=18, speed="slow", resolution="source"), sample_media())
        self.assertEqual(plan["mode"], "quality")
        self.assertEqual(plan["passes"], 1)
        self.assertEqual(plan["crf"], 18)
        self.assertEqual(plan["speed"], "slow")
        self.assertIsNone(plan["videoBitrateKbps"])
        self.assertIsNone(plan["estimatedSizeBytes"])
        self.assertTrue(plan["audioIncluded"])
        self.assertEqual(plan["audioBitrateKbps"], 128)
        self.assertEqual((plan["width"], plan["height"]), (1920, 1080))
        self.assertFalse(plan["scaled"])

    def test_quality_plan_downscales(self):
        plan = core.calculate_plan(quality_settings(resolution="720"), sample_media())
        self.assertEqual((plan["width"], plan["height"]), (1280, 720))
        self.assertTrue(plan["scaled"])
        self.assertIn("720p", plan["resolutionLabel"])
        self.assertEqual(plan["warnings"], [])

    def test_audio_disabled_and_missing_audio(self):
        disabled = core.calculate_plan(quality_settings(audioEnabled=False), sample_media())
        self.assertFalse(disabled["audioIncluded"])
        self.assertIsNone(disabled["audioBitrateKbps"])
        no_audio = core.calculate_plan(quality_settings(audioEnabled=True), sample_media(hasAudio=False))
        self.assertFalse(no_audio["audioIncluded"])
        self.assertIsNone(no_audio["audioBitrateKbps"])
        self.assertEqual(no_audio["audioCodec"], None)

    def test_bitrate_plan_estimate(self):
        plan = core.calculate_plan(
            {"mode": "bitrate", "videoBitrateKbps": 2500, "resolution": "720", "speed": "fast",
             "fps": "source", "audioEnabled": True, "audioBitrateKbps": 128, "crf": 23},
            sample_media(),
        )
        self.assertEqual(plan["passes"], 2)
        self.assertEqual(plan["videoBitrateKbps"], 2500)
        self.assertIsNone(plan["crf"])
        expected = round((2500 + 128) * 1000 / 8 * 20 / core.CONTAINER_OVERHEAD)
        self.assertEqual(plan["estimatedSizeBytes"], expected)
        self.assertIsNone(plan["target"])
        self.assertEqual((plan["width"], plan["height"]), (1280, 720))

    def test_target_plan_calculates_video_bitrate(self):
        target_mb = 25.0
        plan = core.calculate_plan(
            {"mode": "target", "targetSizeMB": target_mb, "resolution": "1080", "speed": "medium",
             "fps": "source", "audioEnabled": True, "audioBitrateKbps": 128, "crf": 23},
            sample_media(),
        )
        total_kbps = target_mb * core.MB * 8 / 20.0 / 1000
        expected_video = math.floor(total_kbps * core.CONTAINER_OVERHEAD - 128)
        self.assertEqual(plan["videoBitrateKbps"], expected_video)
        self.assertEqual(plan["passes"], 2)
        self.assertEqual(plan["target"]["sizeBytes"], int(target_mb * core.MB))
        self.assertEqual(plan["estimatedSizeBytes"], int(target_mb * core.MB))
        self.assertIsNone(plan["crf"])
        self.assertFalse(plan["scaled"])
        self.assertEqual(plan["warnings"], [])

    def test_target_without_audio_gives_more_bits_to_video(self):
        base = {"mode": "target", "targetSizeMB": 25.0, "resolution": "source", "speed": "medium",
                "fps": "source", "audioEnabled": True, "audioBitrateKbps": 128, "crf": 23}
        with_audio = core.calculate_plan(base, sample_media())
        without_audio = core.calculate_plan(base, sample_media(hasAudio=False))
        self.assertEqual(without_audio["videoBitrateKbps"] - with_audio["videoBitrateKbps"], 128)

    def test_target_too_small_with_audio_but_ok_without_audio(self):
        base = {"mode": "target", "targetSizeMB": 0.2, "resolution": "source", "speed": "medium",
                "fps": "source", "audioEnabled": True, "audioBitrateKbps": 128, "crf": 23}
        with self.assertRaisesRegex(core.PlanError, "关闭音频"):
            core.calculate_plan(base, sample_media())
        plan = core.calculate_plan({**base, "audioEnabled": False}, sample_media())
        self.assertFalse(plan["audioIncluded"])
        self.assertGreaterEqual(plan["videoBitrateKbps"], core.MIN_VIDEO_KBPS)

    def test_target_larger_than_source_warns(self):
        plan = core.calculate_plan(
            {"mode": "target", "targetSizeMB": 210.0, "resolution": "source", "speed": "medium",
             "fps": "source", "audioEnabled": True, "audioBitrateKbps": 128, "crf": 23},
            sample_media(),
        )
        self.assertTrue(any("不小于原文件" in warning for warning in plan["warnings"]))

    def test_high_bitrate_warns_when_above_source(self):
        plan = core.calculate_plan(
            {"mode": "bitrate", "videoBitrateKbps": 8000, "resolution": "source", "speed": "medium",
             "fps": "source", "audioEnabled": True, "audioBitrateKbps": 128, "crf": 23},
            sample_media(sizeBytes=15 * core.MB),
        )
        self.assertTrue(any("高于原片" in warning for warning in plan["warnings"]))

    def test_fps_above_source_warns(self):
        plan = core.calculate_plan(quality_settings(fps=60), sample_media(fps=30.0))
        self.assertEqual(plan["fps"], 60)
        self.assertTrue(any("帧率高于原片" in warning for warning in plan["warnings"]))

    def test_fps_below_source_does_not_warn(self):
        plan = core.calculate_plan(quality_settings(fps=24), sample_media(fps=30.0))
        self.assertEqual(plan["fps"], 24)
        self.assertEqual(plan["warnings"], [])

    def test_target_bitrate_upper_limit(self):
        with self.assertRaisesRegex(core.PlanError, "码率超出工具上限"):
            core.calculate_plan(
                {"mode": "target", "targetSizeMB": 20480.0, "resolution": "source", "speed": "medium",
                 "fps": "source", "audioEnabled": True, "audioBitrateKbps": 128, "crf": 23},
                sample_media(),
            )


class TargetCorrectionTests(unittest.TestCase):
    """目标体积匹配：两遍编码后按实际体积计算下一次第二遍的新码率。"""

    def target_plan(self, target_mb=20.0):
        return core.calculate_plan(
            {"mode": "target", "targetSizeMB": target_mb, "resolution": "source", "speed": "medium",
             "fps": "source", "audioEnabled": True, "audioBitrateKbps": 128, "crf": 23},
            sample_media(),
        )

    def test_within_tolerance_needs_no_correction(self):
        plan = self.target_plan()
        target = plan["target"]["sizeBytes"]
        self.assertIsNone(core.corrected_target_bitrate(plan, int(target * 1.015)))
        self.assertIsNone(core.corrected_target_bitrate(plan, int(target * 0.985)))
        self.assertIsNone(core.corrected_target_bitrate(plan, target))

    def test_overshoot_lowers_video_bitrate(self):
        plan = self.target_plan()
        target = plan["target"]["sizeBytes"]
        actual = int(target * 1.10)
        expected = round(plan["videoBitrateKbps"] - (actual - target) * 8 / 20.0 / 1000)
        self.assertEqual(core.corrected_target_bitrate(plan, actual), expected)
        self.assertLess(expected, plan["videoBitrateKbps"])

    def test_small_undershoot_raises_video_bitrate(self):
        plan = self.target_plan()
        target = plan["target"]["sizeBytes"]
        actual = int(target * 0.95)
        corrected = core.corrected_target_bitrate(plan, actual)
        self.assertIsNotNone(corrected)
        self.assertGreater(corrected, plan["videoBitrateKbps"])

    def test_large_undershoot_is_not_chased(self):
        # 画面太简单时编码器用不满目标体积，硬加码率也只会得到差不多大小的文件。
        plan = self.target_plan()
        target = plan["target"]["sizeBytes"]
        self.assertIsNone(core.corrected_target_bitrate(plan, int(target * 0.80)))

    def test_correction_clamps_to_minimum_bitrate(self):
        plan = self.target_plan(target_mb=0.5)
        target = plan["target"]["sizeBytes"]
        self.assertEqual(core.corrected_target_bitrate(plan, int(target * 4)), core.MIN_VIDEO_KBPS)

    def test_only_target_mode_is_corrected(self):
        target_plan = self.target_plan()
        target = target_plan["target"]["sizeBytes"]
        quality = core.calculate_plan(quality_settings(), sample_media())
        self.assertIsNone(core.corrected_target_bitrate(quality, int(target * 1.2)))
        bitrate = core.calculate_plan(
            {"mode": "bitrate", "videoBitrateKbps": 2500, "resolution": "source", "speed": "medium",
             "fps": "source", "audioEnabled": True, "audioBitrateKbps": 128, "crf": 23},
            sample_media(),
        )
        self.assertIsNone(core.corrected_target_bitrate(bitrate, int(target * 1.2)))

    def test_invalid_measurements_are_ignored(self):
        plan = self.target_plan()
        self.assertIsNone(core.corrected_target_bitrate(plan, 0))
        self.assertIsNone(core.corrected_target_bitrate({**plan, "source": {**plan["source"], "durationSec": 0}}, 123))
        self.assertIsNone(core.corrected_target_bitrate({**plan, "target": None}, 123))


class FilterAndCommandTests(unittest.TestCase):
    def test_filters_only_when_needed(self):
        plan = core.calculate_plan(quality_settings(), sample_media())
        self.assertIsNone(core.video_filter_chain(plan))
        scaled = core.calculate_plan(quality_settings(resolution="720"), sample_media())
        self.assertEqual(core.video_filter_chain(scaled), "scale=1280:720:flags=lanczos,setsar=1")
        with_fps = core.calculate_plan(quality_settings(resolution="720", fps=24), sample_media())
        self.assertEqual(core.video_filter_chain(with_fps), "scale=1280:720:flags=lanczos,setsar=1,fps=24")
        fps_only = core.calculate_plan(quality_settings(fps=24), sample_media())
        self.assertEqual(core.video_filter_chain(fps_only), "fps=24")

    def test_quality_has_single_command(self):
        plan = core.calculate_plan(quality_settings(crf=18, speed="slow"), sample_media())
        commands = core.build_ffmpeg_commands(plan, "in.mp4", "out.mp4", "passlog")
        self.assertEqual(len(commands), 1)
        command = commands[0]
        self.assertIn("-crf", command)
        self.assertEqual(command[command.index("-crf") + 1], "18")
        self.assertNotIn("-pass", command)
        self.assertNotIn("-b:v", command)
        self.assertEqual(command[command.index("-c:v") + 1], "libx264")
        self.assertEqual(command[command.index("-preset") + 1], "slow")
        self.assertIn("-map_metadata", command)
        self.assertIn("+faststart", command)
        self.assertIn("-pix_fmt", command)
        self.assertIn("-c:a", command)
        self.assertIn("128k", command)
        self.assertEqual(command[-1], "out.mp4")

    def test_target_has_two_commands(self):
        plan = core.calculate_plan(
            {"mode": "target", "targetSizeMB": 25.0, "resolution": "1080", "speed": "medium",
             "fps": "source", "audioEnabled": True, "audioBitrateKbps": 128, "crf": 23},
            sample_media(),
        )
        commands = core.build_ffmpeg_commands(plan, "input.mp4", "final.mp4", "work/pass", null_sink="NUL")
        self.assertEqual(len(commands), 2)
        first, second = commands
        self.assertEqual(first[first.index("-pass") + 1], "1")
        self.assertEqual(first[first.index("-passlogfile") + 1], "work/pass")
        self.assertEqual(first[first.index("-b:v") + 1], f"{plan['videoBitrateKbps']}k")
        self.assertIn("-an", first)
        self.assertEqual(first[-2:], ["null", "NUL"])
        self.assertNotIn("final.mp4", first)
        self.assertNotIn("-c:a", first)

        self.assertEqual(second[second.index("-pass") + 1], "2")
        self.assertEqual(second[second.index("-b:v") + 1], f"{plan['videoBitrateKbps']}k")
        self.assertNotIn("-crf", second)
        self.assertIn("0:a:0?", second)
        self.assertEqual(second[second.index("-c:a") + 1], "aac")
        self.assertEqual(second[second.index("-b:a") + 1], "128k")
        self.assertEqual(second[-1], "final.mp4")
        self.assertIn("-movflags", second)
        self.assertNotIn("-an", second)

    def test_disabled_audio_removes_audio_from_output(self):
        plan = core.calculate_plan(quality_settings(audioEnabled=False), sample_media())
        command = core.build_ffmpeg_commands(plan, "in.mp4", "out.mp4", "passlog")[0]
        self.assertIn("-an", command)
        self.assertNotIn("-c:a", command)
        self.assertNotIn("0:a:0?", command)

    def test_audio_map_is_optional_for_video_without_audio(self):
        plan = core.calculate_plan(quality_settings(), sample_media(hasAudio=False))
        command = core.build_ffmpeg_commands(plan, "in.mp4", "out.mp4", "passlog")[0]
        self.assertIn("-an", command)
        self.assertNotIn("0:a:0?", command)

    def test_paths_stay_single_arguments(self):
        plan = core.calculate_plan(quality_settings(), sample_media())
        tricky_output = r"C:\Users\Bob\Videos\我的 视频 & 100% done.mp4"
        command = core.build_ffmpeg_commands(plan, "input file & 100%.mp4", tricky_output, "pass log")[0]
        self.assertEqual(command[command.index("-i") + 1], "input file & 100%.mp4")
        self.assertEqual(command[-1], tricky_output)
        self.assertIsInstance(command, list)
        self.assertTrue(all(isinstance(item, str) for item in command))


class ProgressAndErrorTests(unittest.TestCase):
    def test_parse_progress_lines(self):
        self.assertEqual(core.parse_progress_line("out_time_us=1200000"), ("out_time_us", "1200000"))
        self.assertEqual(core.parse_progress_line(" speed=2.5x \n"), ("speed", "2.5x"))
        self.assertIsNone(core.parse_progress_line(""))
        self.assertIsNone(core.parse_progress_line("no equals sign"))

    def test_parse_speed(self):
        self.assertEqual(core.parse_speed("2.5x"), 2.5)
        self.assertEqual(core.parse_speed("0.75x"), 0.75)
        self.assertIsNone(core.parse_speed("N/A"))
        self.assertIsNone(core.parse_speed(""))
        self.assertIsNone(core.parse_speed("fast"))

    def test_friendly_errors(self):
        self.assertIn("磁盘空间不足", core.friendly_encoder_error(["No space left on device"]))
        self.assertIn("损坏", core.friendly_encoder_error(["Invalid data found when processing input"]))
        self.assertIn("编码器", core.friendly_encoder_error(["Unknown encoder 'libx264'"]))
        message = core.friendly_encoder_error(["some error", "  something   went   wrong  "])
        self.assertTrue(message.startswith("编码失败："))
        self.assertIn("something went wrong", message)
        self.assertEqual(core.friendly_encoder_error([]), "编码失败，FFmpeg 没有返回具体原因。请重试或更换视频。")

    def test_python_version_supported(self):
        self.assertTrue(core.python_version_ok())


if __name__ == "__main__":
    unittest.main(verbosity=2)
