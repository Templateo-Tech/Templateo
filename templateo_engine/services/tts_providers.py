"""TTS 供应商抽象层：口播语音生成（含零样本音色克隆 / 情绪复刻 / 固定时长）。

供应商
------
* **IndexTTS2**（首选，本地推理）：project-git/indexTTS2-main
  - ``spk_audio_prompt`` 参考音频 = 口播语音导入（零样本克隆音色）
  - ``use_emo_text`` / ``emo_audio_prompt`` = 零样本情绪复刻（文字描述或参考音频）
  - ``target_dur`` = 固定时长模式（实测误差如实记录，达标或回退）
* **SeedAudio**（兜底，在线）：无克隆能力，固定音色，走 providers.synthesize_speech。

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


def _seed_audio(db, text: str, out_path: str) -> dict:
    from templateo_engine.services import providers
    res = providers.synthesize_speech(db, text, None, 1.0, out_path)
    if not res.get("available"):
        return {"ok": False, "provider": "seed_audio",
                "reason": res.get("reason") or "Seed-Audio 不可用"}
    actual = _wav_duration(out_path) or res.get("duration") or 0.0
    return {"ok": True, "provider": "seed_audio", "path": out_path,
            "actual_duration": actual, "target_duration": None,
            "duration_error_ms": None, "cloned_from_ref": False,
            "timestamps": _timestamps(out_path, text),
            "note": "在线兜底音色（不支持克隆/定长）"}


def synthesize(db, *, text: str, ref_audio: str | None = None,
               out_path: str | None = None,
               target_duration: float | None = None,
               emotion: str | None = None,
               emotion_audio: str | None = None) -> dict:
    """合成口播语音：IndexTTS2 优先（克隆+情绪+定长），不可用回退 SeedAudio。"""
    text = (text or "").strip()
    if not text:
        return {"ok": False, "reason": "文本为空"}
    out = out_path or str(AUDIO_DIR / f"tts_{int(time.time()*1000)}.wav")

    if indextts_status()["available"]:
        if not ref_audio or not Path(ref_audio).exists():
            return {"ok": False, "reason": "IndexTTS2 需要参考音频（口播语音导入）才能克隆音色，"
                                           "请上传一段本人声音样本"}
        try:
            return _index_tts2(text, ref_audio, out, target_duration, emotion, emotion_audio)
        except Exception as exc:  # noqa: BLE001
            # 回退在线兜底，并如实标注
            fb = _seed_audio(db, text, out)
            if fb.get("ok"):
                fb["fallback_reason"] = f"IndexTTS2 失败：{type(exc).__name__}"
                return fb
            return {"ok": False, "reason": f"IndexTTS2 失败（{exc}）且 Seed-Audio 不可用"}

    fb = _seed_audio(db, text, out)
    if fb.get("ok"):
        fb["fallback_reason"] = "IndexTTS2 未就绪（见 status.hint）"
    return fb
