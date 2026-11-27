"""RhythmMap 节奏地图（P3）—— 音乐情绪结构驱动剪辑。

对 BGM 做结构分析（纯 Python，不依赖 librosa）：
* 能量包络 → 段落划分（intro / build / drop / outro）
* 复用 analyze.detect_beats 的节拍网格
* 由 BPM + 能量分布推情绪基调（轻快 / 沉稳 / 燃 / 抒情）

产出「节奏地图」后可把分镜时长对齐到节拍网格（换镜落在重拍上），
让剪辑节奏和音乐情绪结构咬合，而不是匀速切。
"""
from __future__ import annotations

import math
import wave
from array import array
from pathlib import Path

from templateo_engine.services import analyze

# 段落命名（英文 key + 中文标签）
SECTION_LABEL = {"intro": "铺垫", "build": "推进", "drop": "高潮", "outro": "收尾"}


def _energy_envelope(audio_path: str | Path, hop_s: float = 0.12) -> tuple[list[float], float]:
    """16k 单声道 RMS 能量包络（复用 analyze 的转码缓存）。"""
    wav = analyze._to_wav16k(audio_path)  # noqa: SLF001 — 同包复用缓存逻辑
    with wave.open(str(wav), "rb") as w:
        sr = w.getframerate()
        raw = w.readframes(w.getnframes())
    samples = array("h")
    samples.frombytes(raw)
    hop = max(1, int(sr * hop_s))
    env: list[float] = []
    for i in range(0, len(samples), hop):
        seg = samples[i:i + hop]
        if not seg:
            break
        s = 0.0
        for v in seg:
            s += v * v
        env.append(math.sqrt(s / len(seg)))
    return env, sr


def _sections_from_energy(env: list[float], hop_s: float = 0.12) -> list[dict]:
    """按能量相对水平把包络切成 intro/build/drop/outro 四段（可合并重复段）。"""
    if len(env) < 8:
        return []
    peak = max(env) or 1.0
    norm = [e / peak for e in env]
    # 三阈值：低 < 0.45 ≤ 中 < 0.75 ≤ 高
    levels = []
    for v in norm:
        levels.append("low" if v < 0.45 else ("mid" if v < 0.75 else "high"))

    raw: list[tuple[str, int, int]] = []  # (level, start_idx, end_idx)
    cur, start = levels[0], 0
    for i, lv in enumerate(levels):
        if lv != cur:
            raw.append((cur, start, i))
            cur, start = lv, i
    raw.append((cur, start, len(levels)))

    # 合并过短的抖动段（< 1s）到前一段
    merged: list[tuple[str, int, int]] = []
    for lv, a, b in raw:
        if merged and (b - a) * hop_s < 1.0:
            continue
        merged.append((lv, a, b))

    # level 序列 → 语义段落
    out = []
    n = len(merged)
    for i, (lv, a, b) in enumerate(merged):
        if lv == "high":
            name = "drop"
        elif lv == "mid":
            name = "build"
        elif i == n - 1:
            name = "outro"
        else:
            name = "intro"
        out.append({"name": name, "label": SECTION_LABEL[name],
                    "start": round(a * hop_s, 2), "end": round(b * hop_s, 2),
                    "energy": "high" if lv == "high" else ("mid" if lv == "mid" else "low")})
    return out


def _mood(bpm: float | None, sections: list[dict]) -> dict:
    if not bpm:
        return {"key": "unknown", "label": "未知", "pace": 3.0}
    drop_ratio = sum(s["end"] - s["start"] for s in sections
                     if s["name"] == "drop") / max(1.0, sum(s["end"] - s["start"] for s in sections))
    if bpm >= 118 and drop_ratio > 0.3:
        return {"key": "energetic", "label": "燃", "pace": 1.6}
    if bpm >= 100:
        return {"key": "light", "label": "轻快", "pace": 2.2}
    if bpm >= 80:
        return {"key": "steady", "label": "沉稳", "pace": 3.0}
    return {"key": "lyrical", "label": "抒情", "pace": 4.0}


def analyze_music(audio_path: str | Path) -> dict:
    """分析 BGM → 节奏地图。"""
    beats_info = analyze.detect_beats(audio_path)
    env, _sr = _energy_envelope(audio_path)
    sections = _sections_from_energy(env)
    bpm = beats_info.get("bpm")
    mood = _mood(bpm, sections)
    total = (beats_info.get("beats") or [0])[-1] if beats_info.get("beats") else \
        (sections[-1]["end"] if sections else 0.0)
    return {
        "bpm": bpm,
        "beat_count": len(beats_info.get("beats") or []),
        "beats": (beats_info.get("beats") or [])[:400],
        "sections": sections,
        "mood": mood,
        "total": round(float(total or 0), 2),
        "confidence": beats_info.get("confidence", 0.0),
    }


def align_durations(total: float, count: int, rhythm: dict,
                    base_duration: float | None = None) -> list[float]:
    """把 count 个镜头的时长对齐到节拍网格。

    规则：高潮段镜头更短（切得快）、铺垫段更长；每个镜头时长取
    「节拍整数倍」，总时长尽量保持不变。
    """
    if count <= 0:
        return []
    beats = rhythm.get("beats") or []
    bpm = float(rhythm.get("bpm") or 100)
    beat = 60.0 / bpm if bpm > 0 else 0.6
    sections = rhythm.get("sections") or []

    # 每镜基础拍数：按所在段落节奏调整
    pace = rhythm.get("mood", {}).get("pace", 3.0)
    weights = []
    for i in range(count):
        t = total * (i + 0.5) / count
        sec = next((s for s in sections if s["start"] <= t < s["end"]), None)
        if sec and sec["name"] == "drop":
            w = max(1.0, pace * 0.55)
        elif sec and sec["name"] == "build":
            w = pace * 0.8
        elif sec and sec["name"] == "outro":
            w = pace * 1.15
        else:
            w = pace
        weights.append(w)

    # 归一化到总时长，再取整到拍
    wsum = sum(weights) or 1.0
    durs = []
    for i, w in enumerate(weights):
        d = total * w / wsum
        snaps = max(1, round(d / beat))
        durs.append(round(snaps * beat, 2))
    # 修正尾差：把误差加到最后一个镜头
    diff = round(total - sum(durs), 2)
    if abs(diff) >= 0.05 and durs:
        durs[-1] = round(max(0.3, durs[-1] + diff), 2)
    return durs


def cut_on_beats(beats: list[float], total: float, count: int) -> list[float]:
    """直接用拍点切镜：取等分拍点。"""
    if not beats or count <= 0:
        return []
    usable = [b for b in beats if 0 < b < total]
    if len(usable) < 2:
        return []
    out = []
    for i in range(count):
        # 第 i 镜结束于第 (i+1) 个等分位置最近的拍
        target = total * (i + 1) / count
        nearest = min(usable, key=lambda b: abs(b - target))
        out.append(round(nearest, 2))
    # 转成时长
    durs, prev = [], 0.0
    for t in out:
        durs.append(round(max(0.3, t - prev), 2))
        prev = t
    if durs:
        durs[-1] = round(max(0.3, total - sum(durs[:-1])), 2)
    return durs
