"""真实媒体分析引擎 —— 场景切分 / 片段技术指标 / 节拍检测。

参考 FireRed-OpenStoryline（Apache-2.0）的节点设计：
  * ``split_shots``         → 场景切分（他们用 TransNetV2 模型，这里用 ffmpeg scdet，
                              零权重、零 GPU，切点来自真实画面差异）
  * ``understand_clips``    → 片段理解（他们用多模态大模型；这里用**可测量的技术指标**
                              打分：亮度/对比/清晰度/运动量/响度/黑帧，不猜内容）
  * ``plan_timeline``       → 节拍卡点（他们用 BGM 的 beat 时间戳分配镜头时长，
                              这里用真实能量突变做 onset 检测，再规整成节拍网格）

设计红线：所有数字都来自 ffmpeg 对用户素材的实测，没有一项是猜的。
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import struct
import time
import wave
from array import array
from pathlib import Path

from templateo_engine.config import DATA_DIR
from templateo_engine.services import ffmpeg as ff

ANALYZE_DIR = DATA_DIR / "analysis"

# --------------------------------------------------------------------------- #
# scene detection
# --------------------------------------------------------------------------- #
_SCD = re.compile(r"lavfi\.scd\.score:\s*([\d.]+),\s*lavfi\.scd\.time:\s*([\d.]+)")


def probe(path: str | Path) -> dict:
    info = ff.probe(path)
    code, log = ff.run(["-v", "info", "-i", str(path)])
    has_audio = "Audio:" in log
    fps = None
    m = re.search(r"(\d+(?:\.\d+)?)\s*fps", log)
    if m:
        try:
            fps = float(m.group(1))
        except ValueError:
            fps = None
    return {
        "duration": round(float(info.get("duration") or 0), 3),
        "width": info.get("width"),
        "height": info.get("height"),
        "fps": fps,
        "has_audio": has_audio,
    }


def detect_scene_cuts(path: str | Path, threshold: float = 12.0,
                      min_gap: float = 0.6) -> dict:
    """基于 ffmpeg ``scdet`` 的真实切点检测。

    ``threshold`` 是 scdet 的百分比阈值（越大越保守）。返回的 cut 时间点已按
    ``min_gap`` 去抖，并剔除首尾 0.25s 内的误检。
    """
    info = probe(path)
    dur = info["duration"]
    if dur <= 0:
        return {"cuts": [], "duration": 0, "info": info}
    _, log = ff.run(["-v", "info", "-i", str(path),
                     "-an", "-vf", f"scdet=threshold={max(1.0, threshold):.1f}",
                     "-f", "null", "-"])
    raw = [(float(t), float(s)) for s, t in _SCD.findall(log)]
    raw.sort(key=lambda x: x[0])

    cuts: list[dict] = []
    for t, score in raw:
        if t < 0.25 or t > dur - 0.25:
            continue
        if cuts and t - cuts[-1]["t"] < min_gap:
            # 保留分数更高的那个
            if score > cuts[-1]["score"]:
                cuts[-1] = {"t": round(t, 3), "score": round(score, 2)}
            continue
        cuts.append({"t": round(t, 3), "score": round(score, 2)})
    return {"cuts": cuts, "duration": dur, "info": info,
            "threshold": threshold, "min_gap": min_gap}


def segments_from_cuts(duration: float, cuts: list[dict],
                       min_dur: float = 0.8, max_dur: float = 20.0) -> list[dict]:
    """把切点转成片段区间，太短合并、太长均分。"""
    points = [0.0] + [c["t"] for c in cuts] + [duration]
    raw: list[tuple[float, float]] = []
    for i in range(len(points) - 1):
        s, e = points[i], points[i + 1]
        if e - s > 0.05:
            raw.append((s, e))

    merged: list[list[float]] = []
    for s, e in raw:
        if merged and (e - s) < min_dur:
            merged[-1][1] = e
        else:
            merged.append([s, e])

    out: list[dict] = []
    for s, e in merged:
        span = e - s
        if span <= max_dur:
            out.append({"start": round(s, 3), "end": round(e, 3),
                        "duration": round(span, 3)})
        else:
            n = int(math.ceil(span / max_dur))
            step = span / n
            for k in range(n):
                a = s + k * step
                b = s + (k + 1) * step
                out.append({"start": round(a, 3), "end": round(b, 3),
                            "duration": round(b - a, 3)})
    return out


def cut_segment(src: str | Path, start: float, end: float, dest: str | Path,
                width: int | None = None, height: int | None = None,
                fps: int | None = None) -> bool:
    """真实切出一个片段（重编码，帧级精确）。"""
    vf = []
    if width and height:
        vf.append(f"scale={width}:{height}:force_original_aspect_ratio=increase")
        vf.append(f"crop={width}:{height}")
    if fps:
        vf.append(f"fps={fps}")
    vf.append("setpts=PTS-STARTPTS")
    args = ["-y", "-ss", f"{max(0.0, start):.3f}", "-to", f"{max(0.0, end):.3f}",
            "-i", str(src), "-vf", ",".join(vf)]
    code, _ = ff.run([*args, "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                      "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
                      "-movflags", "+faststart", str(dest)])
    return code == 0 and Path(dest).exists() and Path(dest).stat().st_size > 1024


# --------------------------------------------------------------------------- #
# clip metrics (可测量的「片段理解」)
# --------------------------------------------------------------------------- #
_YAVG = re.compile(r"lavfi\.signalstats\.YAVG=([\d.]+)")
_YDIF = re.compile(r"lavfi\.signalstats\.YDIF=([\d.]+)")
_BLUR = re.compile(r"lavfi\.blur=(nan|-?[\d.]+)")


def sample_visual_metrics(path: str | Path, sample_fps: float = 2.0,
                          max_seconds: float = 90.0) -> dict:
    """按固定采样率抽帧，测亮度 / 对比 / 清晰度 / 帧间差异。"""
    dur = min(probe(path)["duration"], max_seconds)
    if dur <= 0:
        return {}
    _, log = ff.run(["-v", "info", "-t", f"{dur:.2f}", "-i", str(path), "-an",
                     "-vf", (f"fps={sample_fps},"
                             "signalstats,metadata=print:key=lavfi.signalstats.YAVG,"
                             "metadata=print:key=lavfi.signalstats.YDIF,"
                             "blurdetect,metadata=print:key=lavfi.blur"),
                     "-f", "null", "-"], timeout=600)
    yavg = [float(x) for x in _YAVG.findall(log)]
    ydif = [float(x) for x in _YDIF.findall(log)]
    # blurdetect 在纯色/无明显边缘的画面会输出 nan，需要剔除
    blur = [float(x) for x in _BLUR.findall(log)
            if x not in ("nan", "-nan") and math.isfinite(float(x))]

    def avg(v):
        return round(sum(v) / len(v), 3) if v else None

    brightness = avg(yavg)
    motion = avg(ydif)
    sharpness = None
    if blur:
        b = avg(blur)
        # blurdetect 输出「模糊块占比」：0=全部清晰，1=全部模糊。
        # 接近 1 通常意味着画面本身没有边缘细节（纯色/极简背景），
        # 这种情况不做清晰度判定，避免冤枉干净的产品图。
        if b < 0.97:
            sharpness = round(100.0 * ((1.0 - b) ** 0.6), 1)
    # 对比度指标：YAVG 的标准差
    contrast = None
    if len(yavg) > 2:
        mean = sum(yavg) / len(yavg)
        contrast = round(math.sqrt(sum((v - mean) ** 2 for v in yavg) / len(yavg)), 2)
    return {
        "brightness": brightness, "contrast": contrast,
        "sharpness": sharpness, "motion": motion,
        "samples": len(yavg), "analyzed_seconds": round(dur, 2),
    }


def detect_defects(path: str | Path, max_seconds: float = 180.0) -> dict:
    """黑帧 / 冻结帧检测（都来自 ffmpeg 真实检测器）。"""
    dur = min(probe(path)["duration"], max_seconds)
    if dur <= 0:
        return {"black": [], "freeze": []}
    _, log = ff.run(["-v", "info", "-t", f"{dur:.2f}", "-i", str(path), "-an",
                     "-vf", "blackdetect=d=0.25:pix_th=0.12,freezedetect=n=-55dB:d=0.8",
                     "-f", "null", "-"], timeout=600)
    black = [(float(a), float(b)) for a, b in
             re.findall(r"black_start:\s*([\d.]+)\s+black_end:\s*([\d.]+)", log)]
    freeze = [(float(a), float(b)) for a, b in
              re.findall(r"freeze_start:\s*([\d.]+)\s+freeze_end:\s*([\d.]+)", log)]
    return {
        "black": [{"start": round(a, 3), "end": round(b, 3)} for a, b in black],
        "freeze": [{"start": round(a, 3), "end": round(b, 3)} for a, b in freeze],
        "black_seconds": round(sum(b - a for a, b in black), 2),
        "freeze_seconds": round(sum(b - a for a, b in freeze), 2),
        "analyzed_seconds": round(dur, 2),
    }


def measure_loudness(path: str | Path, max_seconds: float = 300.0) -> dict:
    """EBU R128 真实响度测量（I / LRA / True Peak）。"""
    info = probe(path)
    if not info["has_audio"]:
        return {"has_audio": False}
    dur = min(info["duration"], max_seconds)
    _, log = ff.run(["-v", "info", "-t", f"{dur:.2f}", "-i", str(path), "-vn",
                     "-af", "ebur128=peak=true", "-f", "null", "-"], timeout=600)
    blk = log.split("Summary:")
    tail = blk[-1] if blk else log
    i_lufs = re.search(r"I:\s*(-?[\d.]+)\s*LUFS", tail)
    lra = re.search(r"LRA:\s*(-?[\d.]+)\s*LU", tail)
    peak = re.search(r"Peak:\s*(-?[\d.]+)\s*dBFS", tail)
    return {
        "has_audio": True,
        "integrated_lufs": float(i_lufs.group(1)) if i_lufs else None,
        "lra": float(lra.group(1)) if lra else None,
        "true_peak_dbfs": float(peak.group(1)) if peak else None,
    }


def clip_metrics(path: str | Path, kind: str = "video") -> dict:
    """一个素材的完整技术档案（用于排序 / 筛选 / 提示）。"""
    info = probe(path)
    out = {"kind": kind, **info}
    if kind == "image":
        visual = sample_visual_metrics(path, sample_fps=1.0, max_seconds=1.0)
    else:
        visual = sample_visual_metrics(path)
    out.update(visual or {})
    if kind == "video":
        out["defects"] = detect_defects(path)
        out["loudness"] = measure_loudness(path)
    return out


def technical_score(m: dict) -> dict:
    """把技术指标折成 0~100 的「可用度」评分（用于高光/废片筛选）。

    评分只看可测量项：清晰度、亮度是否在合理区间、黑帧/冻结占比、有声。
    不判断内容好坏 —— 那需要多模态模型，我们不猜。
    """
    parts: dict[str, float] = {}
    sharp = m.get("sharpness")
    if sharp is not None:
        parts["清晰度"] = max(0.0, min(100.0, sharp))

    bright = m.get("brightness")
    if bright is not None:
        # 60~180 视为曝光合适，偏离则扣分
        if 60 <= bright <= 180:
            parts["曝光"] = 100.0
        elif bright < 60:
            parts["曝光"] = max(0.0, 100.0 - (60 - bright) * 1.6)
        else:
            parts["曝光"] = max(0.0, 100.0 - (bright - 180) * 1.6)

    motion = m.get("motion")
    if motion is not None:
        # 完全静止略扣分，适度运动最好
        parts["运动"] = 100.0 if 1.0 <= motion <= 25 else (
            max(0.0, 60.0 + motion * 4) if motion < 1.0 else max(20.0, 100.0 - (motion - 25)))

    defects = m.get("defects") or {}
    if m.get("duration"):
        bad = (defects.get("black_seconds") or 0) + (defects.get("freeze_seconds") or 0)
        ratio = min(1.0, bad / max(0.1, m["duration"]))
        parts["完整度"] = round(100.0 * (1.0 - ratio), 1)

    loud = m.get("loudness") or {}
    if loud.get("has_audio") and loud.get("integrated_lufs") is not None:
        lufs = loud["integrated_lufs"]
        parts["音频"] = 100.0 if -22 <= lufs <= -12 else max(
            0.0, 100.0 - abs(lufs + 17) * 6)

    score = round(sum(parts.values()) / len(parts), 1) if parts else 0.0
    return {"score": score, "parts": {k: round(v, 1) for k, v in parts.items()}}


# --------------------------------------------------------------------------- #
# 节拍检测（真实能量突变）
# --------------------------------------------------------------------------- #
def _to_wav16k(src: str | Path) -> Path:
    ANALYZE_DIR.mkdir(parents=True, exist_ok=True)
    # 缓存键含路径+mtime+size：不同目录的同名文件不再互相污染/覆盖
    st = Path(src).stat()
    tag = hashlib.sha1(f"{Path(src).as_posix()}:{int(st.st_mtime)}:{st.st_size}".encode()).hexdigest()[:16]
    out = ANALYZE_DIR / f"{Path(src).stem}_{tag}_beat16k.wav"
    if out.exists():
        return out
    # 惰性清理 7 天前的节拍缓存（16k 单声道，小时级约 115MB/个）
    cutoff = time.time() - 7 * 24 * 3600
    for f in ANALYZE_DIR.glob("*_beat16k.wav"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)
        except OSError:
            pass
    tmp = out.with_name(out.stem + ".tmp.wav")
    code, log = ff.run(["-y", "-i", str(src), "-vn", "-ar", "16000", "-ac", "1",
                        "-acodec", "pcm_s16le", str(tmp)])
    if code != 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"音频转码失败: {log[-200:]}")
    os.replace(tmp, out)
    return out


def detect_beats(audio_path: str | Path, min_gap: float = 0.16,
                 sensitivity: float = 1.25) -> dict:
    """基于短时能量的 onset 检测 → 节拍网格。

    纯 Python 实现（不依赖 numpy/librosa）：10ms hop 的能量包络，
    取正差分作为 onset 强度，自适应阈值取峰，再用间隔中位数估 BPM，
    最后把峰规整到一个等间隔的节拍网格上（相位对齐到最强 onset）。
    """
    wav = _to_wav16k(audio_path)
    with wave.open(str(wav), "rb") as w:
        sr = w.getframerate()
        frames = w.getnframes()
        raw = w.readframes(frames)
    samples = array("h")
    samples.frombytes(raw)
    if sr <= 0 or not samples:
        return {"beats": [], "onsets": [], "bpm": None, "confidence": 0.0}

    hop = max(1, int(sr * 0.010))
    win = max(hop, int(sr * 0.025))
    n = len(samples)
    energy: list[float] = []
    for i in range(0, max(1, n - win), hop):
        seg = samples[i:i + win]
        s = 0
        for v in seg:
            s += v * v
        energy.append(math.log1p(s / len(seg)))

    if len(energy) < 8:
        return {"beats": [], "onsets": [], "bpm": None, "confidence": 0.0}

    flux = [0.0]
    for i in range(1, len(energy)):
        d = energy[i] - energy[i - 1]
        flux.append(d if d > 0 else 0.0)

    mean = sum(flux) / len(flux)
    var = sum((f - mean) ** 2 for f in flux) / len(flux)
    th = mean + sensitivity * math.sqrt(var) + 0.05

    gap_frames = max(1, int(min_gap / 0.010))
    onsets: list[float] = []
    for i in range(1, len(flux) - 1):
        if flux[i] < th:
            continue
        left = flux[max(0, i - 3):i]
        right = flux[i + 1:i + 4]
        if left and flux[i] < max(left):
            continue
        if right and flux[i] < max(right):
            continue
        t = i * 0.010
        if onsets and t - onsets[-1] < min_gap:
            continue
        onsets.append(round(t, 3))

    if len(onsets) < 4:
        return {"beats": onsets, "onsets": onsets, "bpm": None,
                "confidence": 0.1, "note": "节拍点过少，可能不是节奏型音乐"}

    gaps = [b - a for a, b in zip(onsets, onsets[1:]) if b - a > 0.05]
    gaps.sort()
    median_gap = gaps[len(gaps) // 2] if gaps else 0.5
    bpm = 60.0 / median_gap if median_gap > 0 else None
    while bpm and bpm < 70:
        bpm *= 2
    while bpm and bpm > 175:
        bpm /= 2
    bpm = round(bpm, 1) if bpm else None

    # 规整成等间隔网格，相位对齐到最接近的中位数间隔序列起点
    beats: list[float] = []
    if bpm:
        step = 60.0 / bpm
        start = onsets[0]
        t = start
        total = float(probe(wav)["duration"] or 0)
        while t < total:
            beats.append(round(t, 3))
            t += step

    # 置信度：落在网格上的 onset 比例
    confidence = 0.0
    if beats:
        hit = sum(1 for o in onsets
                  if min(abs(o - b) for b in beats) < min_gap)
        confidence = round(hit / len(onsets), 2)

    return {
        "beats": beats, "onsets": onsets, "bpm": bpm,
        "beat_interval": round(60.0 / bpm, 3) if bpm else None,
        "confidence": confidence,
        "source": "energy-onset",
        "note": ("基于音频能量突变检测的节拍网格；不是音乐理论上的强拍，"
                 "但对卡点剪辑足够稳定。" if bpm else ""),
    }
