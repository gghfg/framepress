#!/usr/bin/env python3
"""重新准备 FFmpeg 运行环境。

项目已经自带 bin/ffmpeg.exe 与 bin/ffprobe.exe。如果它们被误删、被杀毒软件
隔离，或者你想更新版本，可以在项目目录运行：

    python setup_ffmpeg.py

脚本会从 gyan.dev 下载 Windows essentials 构建，只提取 ffmpeg.exe、
ffprobe.exe 与许可证到项目的 bin 目录。Linux / macOS 用户请通过系统包管理器
安装 ffmpeg（例如 brew install ffmpeg 或 apt install ffmpeg）。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BIN_DIR = ROOT / "bin"
URL = os.environ.get(
    "FRAMEPRESS_FFMPEG_URL",
    "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
)


def human(size: float) -> str:
    return f"{size / (1024 * 1024):.1f} MB"


def download(url: str, destination: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "FramePress/1.0"})
    started = time.time()
    with urllib.request.urlopen(request, timeout=90) as response, destination.open("wb") as output:
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        last_print = 0.0
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            output.write(chunk)
            done += len(chunk)
            now = time.time()
            if now - last_print >= 2 or (total and done >= total):
                if total:
                    print(f"  已下载 {human(done)} / {human(total)}（{done / total * 100:.0f}%）", flush=True)
                else:
                    print(f"  已下载 {human(done)}", flush=True)
                last_print = now
    elapsed = time.time() - started
    print(f"下载完成：{human(destination.stat().st_size)}，用时 {elapsed:.0f} 秒", flush=True)


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        pass

    if os.name != "nt":
        print("这个脚本只负责下载 Windows 版本的 FFmpeg。")
        print("macOS 请运行：brew install ffmpeg")
        print("Debian / Ubuntu 请运行：sudo apt install ffmpeg")
        print("也可以设置环境变量 FFMPEG_PATH 和 FFPROBE_PATH 指向已有可执行文件。")
        return 0

    BIN_DIR.mkdir(parents=True, exist_ok=True)
    print("帧压 FramePress · 准备 FFmpeg")
    print(f"下载地址：{URL}")
    temp_dir = Path(tempfile.mkdtemp(prefix="framepress-ffmpeg-"))
    archive = temp_dir / "ffmpeg.zip"
    targets = {
        "ffmpeg.exe": BIN_DIR / "ffmpeg.exe",
        "ffprobe.exe": BIN_DIR / "ffprobe.exe",
    }
    try:
        download(URL, archive)
        print("正在解压运行文件…", flush=True)
        with zipfile.ZipFile(archive) as bundle:
            names = bundle.namelist()
            for entry in names:
                base = entry.replace("\\", "/").rsplit("/", 1)[-1]
                lower_base = base.lower()
                if lower_base in targets and "/bin/" in entry.replace("\\", "/").lower():
                    target = targets[lower_base]
                    with bundle.open(entry) as source, target.open("wb") as output:
                        shutil.copyfileobj(source, output)
                    print(f"  已更新 {target.name}（{human(target.stat().st_size)}）")
                elif lower_base == "license" and "/bin/" not in entry.replace("\\", "/").lower():
                    license_path = BIN_DIR / "FFmpeg-LICENSE.txt"
                    with bundle.open(entry) as source, license_path.open("wb") as output:
                        shutil.copyfileobj(source, output)
        missing = [name for name, target in targets.items() if not target.is_file()]
        if missing:
            print(f"[失败] 压缩包中缺少：{', '.join(missing)}")
            return 1
        completed = subprocess.run(
            [str(targets["ffmpeg.exe"]), "-version"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if completed.returncode != 0:
            print("[失败] 下载的 FFmpeg 无法运行，可能被安全软件拦截。")
            return 1
        first_line = (completed.stdout or "").splitlines()[0]
        print("")
        print(f"准备完成：{first_line}")
        print("请重新启动启动脚本，然后刷新浏览器页面。")
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"\n[失败] {exc}")
        print("可以手动下载 FFmpeg essentials 压缩包，把其中的 ffmpeg.exe 和 ffprobe.exe 放到：")
        print(f"  {BIN_DIR}")
        print("也可以设置环境变量 FFMPEG_PATH / FFPROBE_PATH 指向已有程序。")
        return 1
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
