"""Templateo Engine 配置（开源版）。

全部通过环境变量配置（无内置密钥）。数据目录默认放在当前工作目录下
``./data``，可用 TEMPLATEO_DATA_DIR 覆盖。
"""
from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("TEMPLATEO_DATA_DIR", (Path.cwd() / "data").as_posix()))

UPLOAD_DIR = DATA_DIR / "uploads"
RENDER_DIR = DATA_DIR / "renders"
AUDIO_DIR = DATA_DIR / "audio"
THUMB_DIR = DATA_DIR / "thumbs"
SUBS_DIR = DATA_DIR / "subs"
ASR_DIR = DATA_DIR / "asr"

# 本地第三方源码/权重目录（如 FireRedASR、IndexTTS2），不随包分发
VENDOR_DIR = Path(os.getenv("VENDOR_DIR", BASE_DIR / "vendor"))

for _p in (DATA_DIR, UPLOAD_DIR, RENDER_DIR, AUDIO_DIR, THUMB_DIR, SUBS_DIR, ASR_DIR):
    _p.mkdir(parents=True, exist_ok=True)
VENDOR_DIR.mkdir(parents=True, exist_ok=True)

# SQLite 默认零配置；生产可切 Postgres：
# DATABASE_URL=postgresql+psycopg2://user:pass@host/db
DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{(DATA_DIR / 'engine.db').as_posix()}")

MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_BYTES", str(200 * 1024 * 1024)))

ALLOWED_IMAGE = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
ALLOWED_AUDIO = {".mp3", ".wav", ".m4a", ".aac", ".flac"}
ALLOWED_VIDEO = {".mp4", ".mov", ".m4v", ".webm"}

# --- Provider（BYO key：自带密钥，不配置则相应能力明确报不可用）---
DEFAULT_ARK_BASE_URL = os.getenv("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3")
DEFAULT_ARK_API_KEY = os.getenv("ARK_API_KEY", "")
DEFAULT_SEEDANCE_MODEL = os.getenv("SEEDANCE_MODEL", "doubao-seedance-1-0-pro-250528")
DEFAULT_SEEDREAM_MODEL = os.getenv("SEEDREAM_MODEL", "doubao-seedream-3-0-t2i-250415")

DEFAULT_TTS_ENDPOINT = os.getenv("SEED_AUDIO_ENDPOINT", "https://openspeech.bytedance.com/api/v1/tts")
DEFAULT_TTS_APPID = os.getenv("SEED_AUDIO_APPID", "")
DEFAULT_TTS_TOKEN = os.getenv("SEED_AUDIO_TOKEN", "")
DEFAULT_TTS_CLUSTER = os.getenv("SEED_AUDIO_CLUSTER", "volcano_tts")
DEFAULT_TTS_VOICE = os.getenv("SEED_AUDIO_VOICE", "BV700_streaming")

DEFAULT_KLING_API_KEY = os.getenv("KLING_API_KEY", "")
DEFAULT_RUNWAY_API_KEY = os.getenv("RUNWAY_API_KEY", "")

# 产品硬规则：画面只来自上传素材，不合成新影像
STRICT_UPLOAD_ONLY = os.getenv("STRICT_UPLOAD_ONLY", "1") not in {"0", "false", "False"}

# --- LLM（OpenAI 兼容网关；双网关热备）---
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "")
LLM_FALLBACK_MODEL = os.getenv("LLM_FALLBACK_MODEL", "")
LLM_TEMPERATURE = float(os.getenv("LLM_TEMPERATURE", "0.7"))
LLM_MAX_TOKENS = int(os.getenv("LLM_MAX_TOKENS", "2000"))
LLM_TIMEOUT = float(os.getenv("LLM_TIMEOUT", "120"))
LLM_BASE_URL_2 = os.getenv("LLM_BASE_URL_2", "")
LLM_API_KEY_2 = os.getenv("LLM_API_KEY_2", "")
LLM_MODEL_2 = os.getenv("LLM_MODEL_2", "")
LLM_FAILOVER_AFTER = int(os.getenv("LLM_FAILOVER_AFTER", "2"))

# --- 任务队列（可选 Redis；未配置则进程内执行）---
REDIS_URL = os.getenv("REDIS_URL", "")

# --- ASR（FireRedASR 本地部署 / HTTP 服务）---
FIRERED_HOME = os.getenv("FIRERED_HOME", str(VENDOR_DIR / "FireRedASR"))
FIRERED_MODEL_DIR = os.getenv("FIRERED_MODEL_DIR", "")
FIRERED_ASR_TYPE = os.getenv("FIRERED_ASR_TYPE", "aed")
FIRERED_USE_GPU = os.getenv("FIRERED_USE_GPU", "0")
ASR_ENGINE = os.getenv("ASR_ENGINE", "firered")
ASR_HTTP_URL = os.getenv("ASR_HTTP_URL", "")
ASR_HTTP_KEY = os.getenv("ASR_HTTP_KEY", "")
ASR_VAD_NOISE_DB = os.getenv("ASR_VAD_NOISE_DB", "-32")
ASR_VAD_MIN_SILENCE = os.getenv("ASR_VAD_MIN_SILENCE", "0.35")
ASR_MAX_CHUNK = int(os.getenv("ASR_MAX_CHUNK", "25"))
ASR_MIN_CHUNK = float(os.getenv("ASR_MIN_CHUNK", "0.6"))
