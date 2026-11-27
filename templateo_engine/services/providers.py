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
    DEFAULT_TTS_CLUSTER,
    DEFAULT_TTS_ENDPOINT,
    DEFAULT_TTS_VOICE,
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
        DEFAULT_TTS_APPID,
        DEFAULT_TTS_TOKEN,
        DEFAULT_KLING_API_KEY,
        DEFAULT_RUNWAY_API_KEY,
        DEFAULT_SEEDREAM_MODEL,
    )

    return {
        "ark_api_key": rows.get("ark_api_key") or DEFAULT_ARK_API_KEY,
        "ark_base_url": rows.get("ark_base_url") or DEFAULT_ARK_BASE_URL,
        "seedance_model": rows.get("seedance_model") or DEFAULT_SEEDANCE_MODEL,
        "seedream_model": rows.get("seedream_model") or DEFAULT_SEEDREAM_MODEL,
        "tts_endpoint": rows.get("tts_endpoint") or DEFAULT_TTS_ENDPOINT,
        "tts_appid": rows.get("tts_appid") or DEFAULT_TTS_APPID,
        "tts_token": rows.get("tts_token") or DEFAULT_TTS_TOKEN,
        "tts_cluster": rows.get("tts_cluster") or DEFAULT_TTS_CLUSTER,
        "tts_voice": rows.get("tts_voice") or DEFAULT_TTS_VOICE,
        "kling_api_key": rows.get("kling_api_key") or DEFAULT_KLING_API_KEY,
        "runway_api_key": rows.get("runway_api_key") or DEFAULT_RUNWAY_API_KEY,
    }


def status(db) -> dict:
    cfg = resolve(db)
    return {
        "seedance": {
            "configured": bool(cfg["ark_api_key"]),
            "model": cfg["seedance_model"],
            "mode": "image-to-video (仅基于上传首帧)",
            "base_url": cfg["ark_base_url"],
        },
        "seed_audio": {
            "configured": bool(cfg["tts_appid"] and cfg["tts_token"]),
            "voice": cfg["tts_voice"],
            "endpoint": cfg["tts_endpoint"],
        },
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


# --------------------------------------------------------------------------- #
# Seed-Audio / Volcengine TTS (人物配音)
# --------------------------------------------------------------------------- #
def synthesize_speech(db, text: str, voice_type: str | None, speed: float,
                      out_path: str) -> dict:
    cfg = resolve(db)
    if not (cfg["tts_appid"] and cfg["tts_token"]):
        return {"available": False, "reason": "未配置 Seed-Audio（appid/token），配音不可用"}

    voice = voice_type or cfg["tts_voice"]
    payload = {
        "app": {"appid": cfg["tts_appid"], "token": cfg["tts_token"], "cluster": cfg["tts_cluster"]},
        "user": {"uid": "templateo"},
        "audio": {"voice_type": voice, "encoding": "mp3", "speed_ratio": speed},
        "request": {"reqid": uuid.uuid4().hex, "text": text, "operation": "query"},
    }
    headers = {"Authorization": f"Bearer; {cfg['tts_token']}", "Content-Type": "application/json"}
    with httpx.Client(timeout=60) as c:
        r = c.post(cfg["tts_endpoint"], headers=headers, json=payload)
    if r.status_code >= 300:
        return {"available": False, "reason": f"TTS HTTP {r.status_code}: {r.text[:300]}"}

    data = r.json()
    # Volcengine returns code 3000 on success with base64 audio in `data`.
    code = data.get("code")
    if code not in (3000, 0, None):
        return {"available": False, "reason": f"TTS 返回错误 code={code} msg={data.get('message')}"}
    audio_b64 = data.get("data")
    if not audio_b64:
        return {"available": False, "reason": "TTS 未返回音频数据"}
    Path(out_path).write_bytes(base64.b64decode(audio_b64))
    return {"available": True, "path": out_path}
