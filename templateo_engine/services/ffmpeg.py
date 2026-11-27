from __future__ import annotations

import re
import subprocess
import uuid
from pathlib import Path

import imageio_ffmpeg

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()

RATIO_SIZES = {
    "9:16": (1080, 1920),
    "16:9": (1920, 1080),
    "1:1": (1080, 1080),
    "4:3": (1440, 1080),
    "3:4": (1080, 1440),
}

_DUR_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+\.\d+)")
_DIM_RE = re.compile(r"(\d{2,5})x(\d{2,5})")


def probe(path: str | Path) -> dict:
    """Return {duration, width, height} by parsing ffmpeg stderr (no ffprobe)."""
    try:
        proc = subprocess.run(
            [FFMPEG, "-hide_banner", "-i", str(path)],
            capture_output=True, text=True, errors="ignore",
            timeout=30,  # 损坏/异常输入不允许挂死调用线程
        )
        text = proc.stderr
    except Exception:
        return {"duration": None, "width": None, "height": None}

    duration = None
    m = _DUR_RE.search(text)
    if m:
        h, mnt, s = m.groups()
        duration = int(h) * 3600 + int(mnt) * 60 + float(s)

    width = height = None
    dm = _DIM_RE.search(text)
    if dm:
        width, height = int(dm.group(1)), int(dm.group(2))
    return {"duration": duration, "width": width, "height": height}


def version() -> str:
    try:
        out = subprocess.run([FFMPEG, "-version"], capture_output=True, text=True,
                             errors="ignore")
        return out.stdout.splitlines()[0] if out.stdout else "ffmpeg"
    except Exception:
        return "ffmpeg (unknown)"


def run(args: list[str], timeout: int = 900) -> tuple[int, str]:
    proc = subprocess.run(
        [FFMPEG, "-hide_banner", "-nostdin", *args],
        capture_output=True, text=True, errors="ignore", timeout=timeout,
    )
    return proc.returncode, (proc.stderr or "") + (proc.stdout or "")


def temp_name(suffix: str = ".mp4") -> str:
    return f"tmp_{uuid.uuid4().hex[:10]}{suffix}"
