"""TTS 供应商抽象层：口播语音生成（含零样本音色克隆 / 情绪复刻 / 固定时长）。

供应商（全部免费，零购买型 API）
-------------------------------
* **IndexTTS2**（首选，本地推理）：project-git/indexTTS2-main
  - ``spk_audio_prompt`` 参考音频 = 口播语音导入（零样本克隆音色）
  - ``use_emo_text`` / ``emo_audio_prompt`` = 零样本情绪复刻（文字描述或参考音频）
  - ``target_dur`` = 固定时长模式（实测误差如实记录，达标或回退）
* **edge-tts**（兜底，在线免费）：微软 Edge 神经语音（zh-CN-XiaoxiaoNeural 等），
  无需任何密钥/购买；不支持克隆与定长，结果如实标注。

SeedAudio（火山语音）已完全移除：属于需购买的商业 API，不符合零购买依赖原则。

时间戳：生成后用 services.align（音节核检测）产出字/句级时间戳，
供字幕对齐与动效卡锚定。成片若使用 TTS 音频，origin="tts" 全程可追溯（AI 标识）。
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

from templateo_engine.config import AUDIO_DIR, BASE_DIR

# IndexTTS2 本地仓库（用户提供的 project-git）
INDEX_TTS_HOME = BASE_DIR.parent / "project-git" / "indexTTS2-main"
_INDEX_TTS_CKPT = INDEX_TTS_HOME / "checkpoints"

# edge-tts 免费音色（无需密钥）；voice 参数可传中文名或完整音色 ID
EDGE_VOICES = {
    "女声·晓晓": "zh-CN-XiaoxiaoNeural",
    "男声·云希": "zh-CN-YunxiNeural",
    "女声·晓伊": "zh-CN-XiaoyiNeural",
    "男声·云健": "zh-CN-YunjianNeural",
    "女声·晓墨": "zh-CN-XiaomoNeural",
}
DEFAULT_EDGE_VOICE = "zh-CN-XiaoxiaoNeural"

_LOCK = threading.Lock()
_MODEL = None          # 懒加载单例（IndexTTS2 推理器）
_MODEL_ERR = ""


def indextts_status() -> dict:
    """IndexTTS2 就绪状态（代码在 / 权重在 / 已加载）。"""
    code_ok = (INDEX_TTS_HOME / "indextts" / "infer_indextts2.py").exists()
    ckpt_ok = (_INDEX_TTS_CKPT / "config.yaml").exists() and (_INDEX_TTS_CKPT / "gpt.pth").exists()
    return {
        "available": bool(code_ok and ckpt_ok),
        "code_ready": code_ok,
        "weights_ready": ckpt_ok,
        "loaded": _MODEL is not None,
        "model_dir": str(_INDEX_TTS_CKPT),
        "hint": ("" if (code_ok and ckpt_ok) else
                 "IndexTTS2 权重未就绪：huggingface-cli download IndexTeam/IndexTTS-1.5 "
                 "--local-dir project-git/indexTTS2-main/checkpoints（国内可用 HF_ENDPOINT=hf-mirror.com）"),
    }


def edge_tts_status() -> dict:
    """edge-tts 免费神经语音可用性（pip install edge-tts；在线免费无密钥）。"""
    try:
        import edge_tts  # noqa: F401
        return {"available": True, "voices": EDGE_VOICES,
                "note": "微软 Edge 神经语音，免费无需密钥；不支持克隆/定长"}
    except Exception as exc:  # noqa: BLE001
        return {"available": False,
                "hint": f"edge-tts 未安装（{type(exc).__name__}）：pip install edge-tts（免费）"}


def status() -> dict:
    """TTS 总状态：优先 IndexTTS2，兜底 edge-tts（全部免费）。"""
    idx = indextts_status()
    edge = edge_tts_status()
    chain = []
    if idx["available"]:
        chain.append("IndexTTS2（克隆/情绪/定长）")
    if edge["available"]:
        chain.append("edge-tts（免费兜底）")
    return {
        "available": bool(idx["available"] or edge["available"]),
        "chain": chain,
        "indextts2": idx,
        "edge_tts": edge,
        "hint": ("" if chain else
                 "TTS 不可用：pip install edge-tts（免费）或部署 IndexTTS2 权重"),
    }


def _load_model():
    global _MODEL, _MODEL_ERR
    with _LOCK:
        if _MODEL is not None:
            return _MODEL
        if _MODEL_ERR:
            raise RuntimeError(_MODEL_ERR)
        try:
            import sys
            home = str(INDEX_TTS_HOME)
            if home not in sys.path:
                sys.path.insert(0, home)
            from indextts.infer_indextts2 import IndexTTS2  # noqa: PLC0415
            _MODEL = IndexTTS2(
                cfg_path=str(_INDEX_TTS_CKPT / "config.yaml"),
                model_dir=str(_INDEX_TTS_CKPT),
                is_fp16=False, use_cuda_kernel=False,
            )
            return _MODEL
        except Exception as exc:  # noqa: BLE001
            _MODEL_ERR = f"IndexTTS2 加载失败：{type(exc).__name__}: {exc}"
            raise RuntimeError(_MODEL_ERR) from exc


# --------------------------------------------------------------------------- #
# 统一结果结构
# --------------------------------------------------------------------------- #
def _wav_duration(path: str) -> float | None:
    try:
        import wave
        with wave.open(path, "rb") as w:
            return round(w.getnframes() / max(1, w.getframerate()), 3)
    except Exception:  # noqa: BLE001
        from templateo_engine.services import ffmpeg as ff
        return ff.probe(path).get("duration")


def _timestamps(wav_path: str, text: str) -> list[dict]:
    """字级时间戳（音节核对齐；对不齐的字按比例均分兜底）。"""
    try:
        from templateo_engine.services import align
        res = align.align_segment(text, wav_path, 0.0, _wav_duration(wav_path) or 0.0)
        return [{"char": c.get("c"), "start": c.get("s"), "end": c.get("e")}
                for c in (res.get("chars") or [])]
    except Exception:  # noqa: BLE001
        return []


# --------------------------------------------------------------------------- #
# 供应商实现
# --------------------------------------------------------------------------- #
def _index_tts2(text: str, ref_audio: str, out_wav: str,
                target_duration: float | None, emotion: str | None,
                emotion_audio: str | None) -> dict:
    t0 = time.time()
    model = _load_model()
    kwargs: dict = {}
    if target_duration and target_duration > 0.2:
        kwargs["use_speed"] = True
        kwargs["target_dur"] = float(target_duration)
    if emotion_audio:
        kwargs["emo_audio_prompt"] = emotion_audio
    elif (emotion or "").strip():
        kwargs["use_emo_text"] = True
        kwargs["emo_text"] = emotion.strip()
    with _LOCK:  # torch 前向非线程安全，与 ASR daemon 同策略
        model.infer(spk_audio_prompt=ref_audio, text=text,
                    output_path=out_wav, verbose=False, **kwargs)
    actual = _wav_duration(out_wav) or 0.0
    err = abs(actual - target_duration) if target_duration else None
    return {
        "ok": True, "provider": "indextts2", "path": out_wav,
        "actual_duration": actual, "target_duration": target_duration,
        "duration_error_ms": round(err * 1000, 1) if err is not None else None,
        "emotion": emotion, "cloned_from_ref": True,
        "seconds": round(time.time() - t0, 1),
        "timestamps": _timestamps(out_wav, text),
    }


def _edge_tts(text: str, out_wav: str, voice: str | None,
              target_duration: float | None) -> dict:
    """edge-tts 免费神经语音（无密钥、无购买）。语速按目标时长估算调整。"""
    try:
        import asyncio

        import edge_tts
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "provider": "edge-tts",
                "reason": f"edge-tts 未安装：pip install edge-tts（{type(exc).__name__}）"}

    voice_id = EDGE_VOICES.get(voice or "", voice) or DEFAULT_EDGE_VOICE
    rate = "+0%"
    if target_duration and target_duration > 0.5:
        # 粗估：中文 ~4.2 字/秒为基准语速，按目标时长差值调整
        est = max(1.0, len(text) / 4.2)
        pct = int(max(-50, min(100, (est / target_duration - 1) * 100)))
        rate = f"{'+' if pct >= 0 else ''}{pct}%"

    t0 = time.time()
    tmp_mp3 = str(out_wav) + ".edge.mp3"
    try:
        async def _run():
            tts = edge_tts.Communicate(text, voice_id, rate=rate)
            await tts.save(tmp_mp3)

        asyncio.run(_run())
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "provider": "edge-tts",
                "reason": f"edge-tts 合成失败：{type(exc).__name__}: {exc}"}

    from templateo_engine.services import ffmpeg as ff
    code, lg = ff.run(["-y", "-i", tmp_mp3, "-ar", "24000", "-ac", "1", out_wav],
                      timeout=300)
    Path(tmp_mp3).unlink(missing_ok=True)
    if code != 0:
        return {"ok": False, "provider": "edge-tts",
                "reason": f"转 wav 失败: {lg[-120:]}"}

    actual = _wav_duration(out_wav) or 0.0
    err = abs(actual - target_duration) if target_duration else None
    return {
        "ok": True, "provider": "edge-tts", "path": out_wav,
        "actual_duration": actual, "target_duration": target_duration,
        "duration_error_ms": round(err * 1000, 1) if err is not None else None,
        "emotion": None, "cloned_from_ref": False,
        "voice": voice_id, "rate": rate,
        "seconds": round(time.time() - t0, 1),
        "timestamps": _timestamps(out_wav, text),
        "note": "免费神经语音（不支持克隆/情绪复刻）",
    }


def synthesize(db, *, text: str, ref_audio: str | None = None,
               out_path: str | None = None,
               target_duration: float | None = None,
               emotion: str | None = None,
               emotion_audio: str | None = None,
               voice: str | None = None) -> dict:
    """合成口播语音：IndexTTS2 优先（克隆+情绪+定长），不可用回退 edge-tts（免费）。"""
    text = (text or "").strip()
    if not text:
        return {"ok": False, "reason": "文本为空"}
    out = out_path or str(AUDIO_DIR / f"tts_{int(time.time()*1000)}.wav")

    if indextts_status()["available"] and ref_audio and Path(ref_audio).exists():
        try:
            return _index_tts2(text, ref_audio, out, target_duration,
                               emotion, emotion_audio)
        except Exception as exc:  # noqa: BLE001
            fb = _edge_tts(text, out, voice, target_duration)
            if fb.get("ok"):
                fb["fallback_reason"] = f"IndexTTS2 失败：{type(exc).__name__}"
                return fb
            return {"ok": False,
                    "reason": f"IndexTTS2 失败（{exc}）且 edge-tts 不可用（{fb.get('reason')}）"}

    # 无参考音频 / IndexTTS2 未就绪 → 免费 edge-tts
    fb = _edge_tts(text, out, voice, target_duration)
    if fb.get("ok"):
        reasons = []
        if not indextts_status()["available"]:
            reasons.append("IndexTTS2 未就绪")
        if not ref_audio:
            reasons.append("未提供克隆参考音频")
        fb["fallback_reason"] = "、".join(reasons) or None
    return fb
