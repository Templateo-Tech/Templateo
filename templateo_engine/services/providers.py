"""Third-party AI provider clients.

Design contract:
  * Every client is a thin, real HTTP client against the official API shape.
  * A provider is "configured" only when its key is present. When it is not,
    callers get a structured `unavailable` result — never fabricated output.
  * Seedance is deliberately restricted to image-to-video over an *uploaded*
    frame (STRICT_UPLOAD_ONLY), so we never synthesise new imagery.
"""
from __future__ import annotations

import base64
import mimetypes
import uuid
from pathlib import Path

import httpx

from templateo_engine.config import (
    DEFAULT_ARK_BASE_URL,
    DEFAULT_SEEDANCE_MODEL,
    STRICT_UPLOAD_ONLY,
)


# --------------------------------------------------------------------------- #
# Settings resolution (DB overrides env)
# --------------------------------------------------------------------------- #
def resolve(db) -> dict:
    from templateo_engine.models import Setting

    rows = {s.key: s.value for s in db.query(Setting).all()}

    from templateo_engine.config import (
        DEFAULT_ARK_API_KEY,
        DEFAULT_KLING_API_KEY,
        DEFAULT_RUNWAY_API_KEY,
        DEFAULT_SEEDREAM_MODEL,
    )

    return {
        "ark_api_key": rows.get("ark_api_key") or DEFAULT_ARK_API_KEY,
        "ark_base_url": rows.get("ark_base_url") or DEFAULT_ARK_BASE_URL,
        "seedance_model": rows.get("seedance_model") or DEFAULT_SEEDANCE_MODEL,
        "seedream_model": rows.get("seedream_model") or DEFAULT_SEEDREAM_MODEL,
        "kling_api_key": rows.get("kling_api_key") or DEFAULT_KLING_API_KEY,
        "runway_api_key": rows.get("runway_api_key") or DEFAULT_RUNWAY_API_KEY,
    }


def status(db) -> dict:
    cfg = resolve(db)
    try:
        from templateo_engine.services import tts_providers
        tts_state = tts_providers.status()
    except Exception:  # noqa: BLE001
        tts_state = {"available": False, "hint": "TTS 探测失败"}
    return {
        "seedance": {
            "configured": bool(cfg["ark_api_key"]),
            "model": cfg["seedance_model"],
            "mode": "image-to-video (仅基于上传首帧)",
            "base_url": cfg["ark_base_url"],
        },
        # SeedAudio 已移除；TTS 全免费链（IndexTTS2 / edge-tts）
        "tts": tts_state,
        "kling": {"configured": bool(cfg["kling_api_key"])},
        "runway": {"configured": bool(cfg["runway_api_key"])},
        "strict_upload_only": STRICT_UPLOAD_ONLY,
    }


# --------------------------------------------------------------------------- #
# Seedance (Volcengine Ark 视频生成)
# --------------------------------------------------------------------------- #
def _data_uri(path: str) -> str:
    mime = mimetypes.guess_type(path)[0] or "image/jpeg"
    data = base64.b64encode(Path(path).read_bytes()).decode()
    return f"data:{mime};base64,{data}"


class SeedanceClient:
    """Ark content-generation task API.

    POST {base}/contents/generations/tasks   -> {"id": task_id}
    GET  {base}/contents/generations/tasks/{id} -> {"status", "content":{"video_url"}}
    """

    def __init__(self, base_url: str, api_key: str, model: str):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}

    def create_i2v_task(self, first_frame_path: str, prompt: str, duration: int,
                        ratio: str, resolution: str) -> dict:
        directive = (
            f"{prompt.strip()} "
            f"--ratio {ratio} --duration {duration} --resolution {resolution} "
            f"--watermark false --camerafixed false"
        ).strip()
        content = [
            {"type": "text", "text": directive},
            {"type": "image_url", "image_url": {"url": _data_uri(first_frame_path)}, "role": "first_frame"},
        ]
        body = {"model": self.model, "content": content}
        with httpx.Client(timeout=60) as c:
            r = c.post(f"{self.base_url}/contents/generations/tasks", headers=self._headers(), json=body)
        if r.status_code >= 300:
            raise RuntimeError(f"Seedance 创建任务失败 [{r.status_code}]: {r.text[:400]}")
        return r.json()

    def get_task(self, task_id: str) -> dict:
        with httpx.Client(timeout=30) as c:
            r = c.get(f"{self.base_url}/contents/generations/tasks/{task_id}", headers=self._headers())
        if r.status_code >= 300:
            raise RuntimeError(f"Seedance 查询任务失败 [{r.status_code}]: {r.text[:400]}")
        return r.json()


def create_seedance_task(db, asset_path: str, prompt: str, duration: int,
                         ratio: str, resolution: str) -> dict:
    cfg = resolve(db)
    if not cfg["ark_api_key"]:
        return {"available": False, "reason": "未配置 ARK_API_KEY，Seedance 不可用（不会伪造结果）"}
    if STRICT_UPLOAD_ONLY and not asset_path:
        return {"available": False, "reason": "严格上传模式下必须提供上传首帧，禁止文生视频"}
    client = SeedanceClient(cfg["ark_base_url"], cfg["ark_api_key"], cfg["seedance_model"])
    data = client.create_i2v_task(asset_path, prompt, duration, ratio, resolution)
    return {"available": True, "task_id": data.get("id"), "raw": data}


def poll_seedance_task(db, task_id: str) -> dict:
    cfg = resolve(db)
    if not cfg["ark_api_key"]:
        return {"available": False, "reason": "未配置 ARK_API_KEY"}
    client = SeedanceClient(cfg["ark_base_url"], cfg["ark_api_key"], cfg["seedance_model"])
    data = client.get_task(task_id)
    status = data.get("status")
    url = (data.get("content") or {}).get("video_url")
    return {"available": True, "status": status, "video_url": url, "raw": data}


# SeedAudio（火山语音 TTS）已完全移除：属需购买的商业 API。
# 免费替代见 services/tts_providers.py（IndexTTS2 本地 / edge-tts 免费神经语音）。
