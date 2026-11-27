from __future__ import annotations

import os
import uuid
from pathlib import Path

from templateo_engine.config import UPLOAD_DIR, ALLOWED_AUDIO, ALLOWED_IMAGE, ALLOWED_VIDEO
from templateo_engine.services import ffmpeg as ff


# Magic bytes: 文件头校验，防止伪装成图片/视频的恶意文件
MAGIC_BYTES = {
    "image": {
        ".jpg": b"\xff\xd8\xff",
        ".jpeg": b"\xff\xd8\xff",
        ".png": b"\x89PNG\r\n\x1a\n",
        ".webp": b"RIFF",
        ".bmp": b"BM",
    },
    "audio": {
        ".mp3": b"\xff\xfb",
        ".wav": b"RIFF",
        ".m4a": b"\x00\x00\x00 ",
        ".aac": b"\xff\xf1",
    },
    "video": {
        ".mp4": b"\x00\x00\x00 ",
        ".mov": b"moov",
        ".webm": b"\x1a\x45\xdf\xa3",
    },
}


def classify(filename: str) -> str | None:
    ext = Path(filename).suffix.lower()
    if ext in ALLOWED_IMAGE:
        return "image"
    if ext in ALLOWED_AUDIO:
        return "audio"
    if ext in ALLOWED_VIDEO:
        return "video"
    return None


def save_bytes(filename: str, data: bytes) -> tuple[str, str]:
    # 验证文件内容
    if len(data) > 4:
        magic = data[:4]
        ext = Path(filename).suffix.lower()
        allowed = False
        for category, formats in MAGIC_BYTES.items():
            if ext in formats:
                expected = formats[ext]
                if magic.startswith(expected) or (ext == ".webp" and magic == b"RIFF"):
                    allowed = True
                    break
        if not allowed and len(data) > 8:
            # 尝试用ffmpeg探测
            import tempfile, subprocess
            with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
                tmp.write(data[:min(len(data), 1024*1024)])
                tmp_path = tmp.name
            try:
                result = subprocess.run([ff.FFMPEG, "-i", tmp_path],
                                      capture_output=True, text=True, errors="ignore", timeout=5)
                if "Video:" in result.stderr or "Audio:" in result.stderr:
                    allowed = True
            finally:
                os.unlink(tmp_path)

        if not allowed:
            raise ValueError(f"不支持的文件类型: {filename}")

    ext = Path(filename).suffix.lower()
    stored = f"{uuid.uuid4().hex}{ext}"
    dest = UPLOAD_DIR / stored
    dest.write_bytes(data)
    return stored, str(dest)


def path_of(stored_name: str) -> str:
    return str(UPLOAD_DIR / stored_name)
