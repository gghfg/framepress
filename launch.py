#!/usr/bin/env python3
"""帧压 FramePress 启动器。

GitHub 仓库不会提交超过 100 MB 的 FFmpeg 可执行文件。首次从仓库启动时，
本脚本会先调用 setup_ffmpeg.py 自动下载一次运行环境，然后启动本地服务。
已经带有 bin/ffmpeg.exe 与 bin/ffprobe.exe 的目录会直接跳过下载。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BIN_DIR = ROOT / "bin"


def binary(name: str) -> Path:
    return BIN_DIR / (f"{name}.exe" if os.name == "nt" else name)


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        pass

    ffmpeg = binary("ffmpeg")
    ffprobe = binary("ffprobe")
    if not ffmpeg.is_file() or not ffprobe.is_file():
        print("")
        print("  首次运行：未找到 FFmpeg，正在准备运行环境（需要联网，约 120 MB）…")
        print("  只需下载一次，完成后会自动启动帧压。")
        print("")
        try:
            completed = subprocess.run([sys.executable, str(ROOT / "setup_ffmpeg.py")], cwd=str(ROOT))
        except OSError as exc:
            print(f"无法运行 FFmpeg 准备脚本：{exc}")
            return 1
        if completed.returncode != 0:
            print("")
            print("  FFmpeg 准备失败，无法启动。请检查网络后重试，")
            print("  或参考 README 的“常见问题”手动放置 ffmpeg / ffprobe 到 bin 目录。")
            return completed.returncode or 1
        if not ffmpeg.is_file() or not ffprobe.is_file():
            print("  FFmpeg 仍未就绪，无法启动。")
            return 1
        print("")

    command = [sys.executable, "-u", str(ROOT / "server.py"), *sys.argv[1:]]
    try:
        return subprocess.call(command, cwd=str(ROOT))
    except KeyboardInterrupt:
        # 服务端会自行处理 Ctrl+C 并打印停止信息；这里等待其一起收尾。
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
