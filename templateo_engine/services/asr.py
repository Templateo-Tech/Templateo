"""ASR adapter — FireRedASR (本地部署) with an HTTP fallback.

关键设计（这也是「AI 字幕」能做到真实时间戳的原因）
--------------------------------------------------
FireRedASR 是**非流式**模型，本身不输出时间戳。所以我们不猜时间：

  1. 用 ffmpeg ``silencedetect`` 做真实静音切分（VAD），得到「有声区间」；
  2. 每个有声区间切成独立 wav（≤ ``ASR_MAX_CHUNK`` 秒，AED 单次上限 60s）；
  3. 一次性把所有 chunk 丢给 FireRedASR CLI（``--wav_scp`` 批量，模型只加载一次）；
  4. 把识别文本按 chunk 的真实起止时间拼回字幕段。

因此每个字幕段的时间轴都是**音频里真实存在的语音区间**，而不是按字数均摊。
只有当单个区间内的文本过长需要再切分时，才会在区间内部按字长比例拆分，并在
``precision`` 字段里如实标注为 ``estimated``。

模型文件不存在 / torch 未安装时，状态接口会明确说缺什么，绝不编造转写结果。
"""
from __future__ import annotations

import functools
import hashlib
import importlib.util
import os
import re

from templateo_engine.services.fsutil import purge_dir
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from sqlalchemy.orm import Session

from templateo_engine.config import (
    ASR_DIR,
    ASR_ENGINE,
    ASR_HTTP_KEY,
    ASR_HTTP_URL,
    ASR_MAX_CHUNK,
    ASR_MIN_CHUNK,
    ASR_VAD_MIN_SILENCE,
    ASR_VAD_NOISE_DB,
    BASE_DIR,
    FIRERED_ASR_TYPE,
    FIRERED_HOME,
    FIRERED_MODEL_DIR,
    FIRERED_USE_GPU,
)
from templateo_engine.models import Setting
from templateo_engine.services import asr_daemon
from templateo_engine.services import ffmpeg as ff

DEFAULTS = {
    "asr_engine": ASR_ENGINE,                       # firered | http | none
    "firered_home": FIRERED_HOME,
    "firered_model_dir": FIRERED_MODEL_DIR,
    "firered_asr_type": FIRERED_ASR_TYPE,           # aed | llm
    "firered_use_gpu": FIRERED_USE_GPU,
    "asr_http_url": ASR_HTTP_URL,
    "asr_http_key": ASR_HTTP_KEY,
    "asr_vad_noise_db": ASR_VAD_NOISE_DB,
    "asr_vad_min_silence": ASR_VAD_MIN_SILENCE,
    "asr_max_chunk": ASR_MAX_CHUNK,
    "asr_min_chunk": ASR_MIN_CHUNK,
}

# FireRedASR 加载模型时真正读取的文件（少一个都起不来）
MODEL_FILES_AED = ("model.pth.tar", "cmvn.ark", "dict.txt", "train_bpe1000.model")
MODEL_FILES_LLM = ("model.pth.tar", "asr_encoder.pth.tar", "cmvn.ark")

_PY = sys.executable
_SIL_START = re.compile(r"silence_start:\s*(-?\d+(?:\.\d+)?)")
_SIL_END = re.compile(r"silence_end:\s*(-?\d+(?:\.\d+)?)")


# --------------------------------------------------------------------------- #
# config / status
# --------------------------------------------------------------------------- #
def cfg(db: Session) -> dict:
    rows = {s.key: s.value for s in db.query(Setting).all()}
    c = {k: (rows.get(k) or v) for k, v in DEFAULTS.items()}
    # 模型目录没显式配时，按默认约定补全，避免把空字符串传到下游
    if not c.get("firered_model_dir"):
        home = Path(c["firered_home"]) if c.get("firered_home") else None
        resolved = _resolve_model_dir(c, home) if home else None
        if resolved:
            c["firered_model_dir"] = str(resolved)
    return c


def _entry_script(home: Path) -> Path:
    """FireRedASR 的 CLI 入口：fireredasr/speech2text.py（不是 examples/）。"""
    return home / "fireredasr" / "speech2text.py"


def _resolve_model_dir(c: dict, home: Path) -> Path | None:
    if c.get("firered_model_dir"):
        return Path(c["firered_model_dir"])
    if not home:
        return None
    name = "FireRedASR-AED-L" if c.get("firered_asr_type") == "aed" else "FireRedASR-LLM-L"
    return home / "pretrained_models" / name


@functools.lru_cache(maxsize=1)
def _torch_ok() -> bool:
    # 用 find_spec 探测而不真 import —— torch 运行时有数百 MB~GB，
    # 探测不该把它永久拉进 Web 进程内存
    try:
        return importlib.util.find_spec("torch") is not None
    except Exception:
        return False


@functools.lru_cache(maxsize=1)
def _firered_modules_ok() -> tuple[bool, str]:
    """探测 FireRedASR 的 python 依赖是否装齐（不真的加载模块/模型）。"""
    missing = []
    for mod in ("torch", "kaldiio", "kaldi_native_fbank", "sentencepiece", "numpy"):
        try:
            if importlib.util.find_spec(mod) is None:
                missing.append(mod)
        except Exception:
            missing.append(mod)
    return (not missing), ", ".join(missing)


def status(db: Session) -> dict:
    c = cfg(db)
    engine = (c.get("asr_engine") or "firered").strip()
    home = Path(c["firered_home"]) if c.get("firered_home") else Path(FIRERED_HOME)
    model_dir = _resolve_model_dir(c, home)

    entry = _entry_script(home) if home else None
    missing: list[str] = []
    warnings: list[str] = []

    if engine == "http":
        ready = bool(c.get("asr_http_url"))
        if not ready:
            missing.append("未配置 ASR HTTP 地址（管理后台 → 配置 → AI 接口）")
        return {
            "engine": "http", "ready": ready, "entry": "", "model_dir": "",
            "asr_type": c.get("firered_asr_type"), "use_gpu": c.get("firered_use_gpu"),
            "http_url": c.get("asr_http_url"), "missing": missing, "warnings": [],
            "vad": {"noise_db": c.get("asr_vad_noise_db"),
                    "min_silence": c.get("asr_vad_min_silence"),
                    "max_chunk": c.get("asr_max_chunk")},
            "hint": "" if ready else "把 ASR 服务地址填进来即可，后端不需要装 torch。",
        }

    if engine == "none":
        return {"engine": "none", "ready": False, "entry": "", "model_dir": "",
                "missing": ["ASR 已关闭（asr_engine=none）"], "warnings": [],
                "hint": "把 asr_engine 设为 firered 或 http 后重试。"}

    if not entry or not entry.exists():
        missing.append(f"FireRedASR 代码目录不存在或缺少 fireredasr/speech2text.py（当前: {home}）")
    if not model_dir or not model_dir.exists():
        missing.append(f"模型目录不存在（当前: {model_dir}），需下载权重后解压")
    else:
        need = MODEL_FILES_AED if c.get("firered_asr_type") == "aed" else MODEL_FILES_LLM
        lack = [f for f in need if not (model_dir / f).exists()]
        if c.get("firered_asr_type") == "llm" and not (model_dir / "Qwen2-7B-Instruct").exists():
            lack.append("Qwen2-7B-Instruct/")
        if lack:
            missing.append("模型文件缺失: " + ", ".join(lack))

    mods_ok, mods_missing = _firered_modules_ok()
    if not mods_ok:
        missing.append(f"Python 依赖缺失: {mods_missing}")

    if c.get("firered_use_gpu") in ("1", "true", "True") and not _torch_ok():
        warnings.append("已开启 GPU 但 torch 不可用，将回退 CPU")

    ready = not missing
    hint = "" if ready else (
        "① 把 FireRedASR 代码放到 backend/vendor/FireRedASR（或设置 FIRERED_HOME）；"
        "② 下载 FireRedASR-AED-L 权重并用 FIRERED_MODEL_DIR 指向它；"
        "③ pip install torch kaldiio kaldi_native_fbank sentencepiece numpy。"
        " 详见 backend/vendor/README.md。"
    )
    return {
        "engine": "firered", "ready": ready,
        "entry": str(entry) if entry else "", "model_dir": str(model_dir) if model_dir else "",
        "asr_type": c.get("firered_asr_type"), "use_gpu": c.get("firered_use_gpu"),
        "missing": missing, "warnings": warnings, "hint": hint,
        "daemon": asr_daemon.status(),
        "vad": {"noise_db": c.get("asr_vad_noise_db"),
                "min_silence": c.get("asr_vad_min_silence"),
                "max_chunk": c.get("asr_max_chunk"),
                "min_chunk": c.get("asr_min_chunk")},
    }


# --------------------------------------------------------------------------- #
# audio prep + real VAD segmentation
# --------------------------------------------------------------------------- #
_WAV_CACHE_MAX_AGE = 7 * 24 * 3600  # 16k WAV 缓存保留 7 天（小时级素材约 115MB/个）


def _cleanup_old_wavs(directory: Path, patterns: tuple[str, ...],
                      max_age: float = _WAV_CACHE_MAX_AGE) -> None:
    """惰性清理过期缓存：生成新缓存时顺手扫一次，成本可忽略。"""
    try:
        cutoff = time.time() - max_age
        for pat in patterns:
            for f in directory.glob(pat):
                try:
                    if f.stat().st_mtime < cutoff:
                        f.unlink(missing_ok=True)
                except OSError:
                    pass
    except OSError:
        pass


def _wav_cache_path(src: str) -> Path:
    st = Path(src).stat()
    tag = hashlib.sha1(f"{Path(src).as_posix()}:{int(st.st_mtime)}:{st.st_size}".encode()).hexdigest()[:16]
    return ASR_DIR / f"{Path(src).stem}_{tag}_16k.wav"


def to_wav16k(src: str) -> str:
    out = _wav_cache_path(src)
    if out.exists():
        return str(out)
    ASR_DIR.mkdir(parents=True, exist_ok=True)
    _cleanup_old_wavs(ASR_DIR, ("*_16k.wav",))
    # 临时文件 + 原子替换：并发任务命中同一缓存键时不会互相写坏
    tmp = out.with_name(out.stem + ".tmp.wav")
    code, log = ff.run(["-y", "-i", src, "-vn", "-ar", "16000", "-ac", "1",
                        "-acodec", "pcm_s16le", str(tmp)])
    if code != 0 or not tmp.exists():
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"音频转码失败: {log[-300:]}")
    os.replace(tmp, out)
    return str(out)


def speech_regions(wav: str, noise_db: str = "-32", min_silence: str = "0.35",
                   min_chunk: float = 0.6) -> list[tuple[float, float]]:
    """用 ffmpeg silencedetect 找出真实「有声区间」。"""
    dur = ff.probe(wav).get("duration") or 0.0
    if dur <= 0:
        return []
    _, log = ff.run(["-i", wav, "-af",
                     f"silencedetect=noise={noise_db}dB:d={min_silence}",
                     "-f", "null", "-"])
    starts = [float(x) for x in _SIL_START.findall(log)]
    ends = [float(x) for x in _SIL_END.findall(log)]

    silences = []
    for i, s in enumerate(starts):
        e = ends[i] if i < len(ends) else dur
        silences.append((max(0.0, s), min(dur, e)))

    regions: list[tuple[float, float]] = []
    cursor = 0.0
    for s, e in silences:
        if s > cursor + 0.02:
            regions.append((cursor, s))
        cursor = max(cursor, e)
    if cursor < dur - 0.02:
        regions.append((cursor, dur))

    # 太短的碎片（< min_chunk）就近合并，避免一个字幕段只有 0.1 秒
    merged: list[tuple[float, float]] = []
    for s, e in regions:
        if merged and (e - s) < min_chunk:
            ps, _pe = merged[-1]
            merged[-1] = (ps, e)
        else:
            merged.append((s, e))
    if len(merged) > 1 and (merged[0][1] - merged[0][0]) < min_chunk:
        merged[1] = (merged[0][0], merged[1][1])
        merged.pop(0)

    # 区间两端各留一点余量，字幕不会贴得太紧
    pad = 0.10
    out = [(max(0.0, s - pad), min(dur, e + pad)) for s, e in merged]
    # 相邻区间不要重叠
    fixed = []
    for i, (s, e) in enumerate(out):
        if fixed and s < fixed[-1][1]:
            s = fixed[-1][1]
        if e > s + 0.05:
            fixed.append((s, e))
    return fixed


def _split_long_regions(regions: list[tuple[float, float]],
                        max_chunk: float) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for s, e in regions:
        span = e - s
        if span <= max_chunk:
            out.append((s, e))
            continue
        n = int(span // max_chunk) + 1
        step = span / n
        for k in range(n):
            out.append((round(s + k * step, 3), round(s + (k + 1) * step, 3)))
    return out


def _cut(wav: str, start: float, end: float, dest: Path) -> bool:
    code, _ = ff.run(["-y", "-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", wav,
                      "-ar", "16000", "-ac", "1", "-acodec", "pcm_s16le", str(dest)])
    return code == 0 and dest.exists() and dest.stat().st_size > 1024


# --------------------------------------------------------------------------- #
# FireRedASR CLI (batch: model loads once)
# --------------------------------------------------------------------------- #
def _run_firered(c: dict, wav: str, regions: list[tuple[float, float]],
                 on_progress=None) -> list[str]:
    home = Path(c["firered_home"])
    entry = _entry_script(home)
    model_dir = _resolve_model_dir(c, home)
    work = Path(tempfile.mkdtemp(prefix="firered_", dir=str(ASR_DIR)))
    try:
        kept: list[tuple[float, float]] = []
        paths: list[str] = []
        for i, (s, e) in enumerate(regions):
            dest = work / f"seg{i:04d}.wav"
            if not _cut(wav, s, e, dest):
                continue
            kept.append((s, e))
            paths.append(str(dest))
        if not paths:
            return []

        # 优先走常驻服务（模型只加载一次）；不可用再回退到冷启动 CLI
        st = asr_daemon.ensure_ready(c, timeout=900, on_progress=on_progress)
        if st.get("ready"):
            if on_progress:
                on_progress(35, f"FireRedASR 识别中（{len(paths)} 个语音片段）")
            texts = asr_daemon.transcribe_paths(paths)
            if len(texts) < len(kept):
                texts += [""] * (len(kept) - len(texts))
            return texts[:len(kept)]

        if st.get("running"):
            # 常驻服务还活着（模型仍在加载）：绝不并行冷启动第二份 4.5GB 模型，
            # 那会把内存峰值翻倍。等加载完成后重试即可。
            raise RuntimeError(
                "FireRedASR 常驻服务仍在加载模型（首次约 3-5 分钟），请稍后重试。"
                "为避免内存中出现两份模型，加载期间不回退到冷启动 CLI。")

        asr_daemon_start_error = st.get("error") or "常驻服务未就绪"

        scp = work / "wav.scp"
        scp.write_text("\n".join(f"seg{i:04d}\t{Path(p).as_posix()}"
                                 for i, p in enumerate(paths)) + "\n", encoding="utf-8")

        env = dict(os.environ)
        env["PYTHONPATH"] = str(home) + os.pathsep + env.get("PYTHONPATH", "")
        env["PATH"] = str(home / "fireredasr") + os.pathsep + env.get("PATH", "")
        env.setdefault("PYTHONIOENCODING", "utf-8")

        out_txt = work / "out.txt"
        cmd = [
            _PY, str(BASE_DIR / "services" / "firered_runner.py"),
            "--asr_type", str(c["firered_asr_type"]),
            "--model_dir", str(model_dir),
            "--use_gpu", "1" if str(c.get("firered_use_gpu")) in ("1", "true", "True") else "0",
            "--batch_size", "4", "--beam_size", "3", "--nbest", "1",
            "--decode_max_len", "0", "--softmax_smoothing", "1.25",
            "--aed_length_penalty", "0.6", "--eos_penalty", "1.0",
            "--decode_min_len", "0", "--repetition_penalty", "3.0",
            "--llm_length_penalty", "1.0", "--temperature", "1.0",
            "--wav_scp", str(scp), "--output", str(out_txt),
        ]
        if on_progress:
            on_progress(15, f"FireRedASR 冷启动识别（{len(kept)} 个片段，首次较慢）")
        proc = subprocess.run(cmd, cwd=str(BASE_DIR), env=env, capture_output=True,
                              text=True, errors="ignore", timeout=7200)
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "")[-600:]
            raise RuntimeError(f"FireRedASR 运行失败: {tail}"
                               f"（常驻服务：{asr_daemon_start_error}）")

        texts: dict[str, str] = {}
        if out_txt.exists():
            for line in out_txt.read_text(encoding="utf-8", errors="ignore").splitlines():
                if "\t" in line:
                    utt, text = line.split("\t", 1)
                    texts[utt.strip()] = text.strip()

        if not texts:  # 兜底：解析 stdout 里的 {'uttid':..,'text':..}
            import ast
            for line in (proc.stdout or "").splitlines():
                if "'text'" in line and "'uttid'" in line:
                    try:
                        d = ast.literal_eval(line)
                        texts[str(d.get("uttid"))] = str(d.get("text") or "").strip()
                    except Exception:
                        pass

        return [texts.get(f"seg{i:04d}", "") for i in range(len(kept))]
    finally:
        purge_dir(work)


def _run_http(c: dict, wav: str) -> dict:
    url = c.get("asr_http_url")
    if not url:
        raise RuntimeError("未配置 ASR HTTP 地址")
    headers = {}
    if c.get("asr_http_key"):
        headers["Authorization"] = f"Bearer {c['asr_http_key']}"
    with httpx.Client(timeout=1800) as client:
        with open(wav, "rb") as f:
            r = client.post(url, files={"file": (Path(wav).name, f, "audio/wav")}, headers=headers)
    if r.status_code >= 300:
        raise RuntimeError(f"ASR 服务返回 {r.status_code}: {r.text[:200]}")
    data = r.json()
    if isinstance(data, dict):
        return data
    return {"text": str(data)}


# --------------------------------------------------------------------------- #
# segment post-processing
# --------------------------------------------------------------------------- #
_SENT_SPLIT = re.compile(r"(?<=[。！？!?；;…])")
_TAIL = "，,、 "


def _split_text_for_span(text: str, start: float, end: float) -> list[dict]:
    """一段识别文本 → 若干字幕段。时间在真实区间内按字长比例切。

    真实语音区间来自 VAD；只有在某个区间内文本过长时才做内部拆分，
    precision 标记为 estimated 以示区别。
    """
    text = (text or "").strip()
    if not text:
        return []
    span = max(0.4, end - start)
    # 中文一行约 14~18 字，超过 26 字必须断
    limit = 26
    pieces: list[str] = []
    if len(text) <= limit:
        pieces = [text]
    else:
        for sent in [p.strip() for p in _SENT_SPLIT.split(text) if p.strip()]:
            if len(sent) <= limit:
                pieces.append(sent)
            else:
                buf = ""
                for ch in sent:
                    buf += ch
                    if len(buf) >= limit or ch in _TAIL:
                        if buf.strip(" ，,、"):
                            pieces.append(buf.strip())
                        buf = ""
                if buf.strip(" ，,、"):
                    pieces.append(buf.strip())
    pieces = [p for p in pieces if p]
    if not pieces:
        return []
    if len(pieces) == 1:
        return [{"start": round(start, 3), "end": round(end, 3),
                 "text": pieces[0], "precision": "region"}]

    weights = [max(1, len(p)) for p in pieces]
    total_w = sum(weights)
    segs: list[dict] = []
    cursor = start
    for i, (p, w) in enumerate(zip(pieces, weights)):
        share = span * (w / total_w)
        s = cursor
        e = end if i == len(pieces) - 1 else min(end, cursor + share)
        segs.append({"start": round(s, 3), "end": round(max(e, s + 0.2), 3),
                     "text": p, "precision": "estimated"})
        cursor = e
    return segs


# --------------------------------------------------------------------------- #
# public entry
# --------------------------------------------------------------------------- #
def transcribe(db: Session, audio_path: str, on_progress=None,
               with_chars: bool = False) -> dict:
    """转写音频 → 带真实时间戳的字幕段。

    返回 {"ok": True, "engine", "segments":[{start,end,text,precision,chars}]}
    失败时返回 {"ok": False, "reason", "missing", "hint"}，绝不编造文本。

    ``with_chars=True`` 时额外做逐字（音节级）对齐，供卡拉OK字幕使用。
    """
    c = cfg(db)
    st = status(db)
    if not st["ready"]:
        return {"ok": False, "engine": c.get("asr_engine"), "reason": "ASR 未就绪",
                "missing": st.get("missing") or [], "hint": st.get("hint") or ""}

    wav = to_wav16k(audio_path)
    dur = ff.probe(wav).get("duration") or 0.0
    if dur <= 0:
        return {"ok": False, "reason": "无法读取音频时长（文件可能损坏）"}

    if on_progress:
        on_progress(5, "检测语音区间")

    regions = speech_regions(
        wav,
        noise_db=str(c.get("asr_vad_noise_db") or "-32"),
        min_silence=str(c.get("asr_vad_min_silence") or "0.35"),
        min_chunk=float(c.get("asr_min_chunk") or 0.6),
    )
    regions = _split_long_regions(regions, float(c.get("asr_max_chunk") or 25))
    if not regions:
        return {"ok": False, "reason": "没有检测到有效人声（全静音或纯音乐）",
                "duration": round(dur, 2), "segments": []}

    if on_progress:
        on_progress(10, f"共 {len(regions)} 个语音片段")

    engine = c.get("asr_engine")
    segments: list[dict] = []

    if engine == "http":
        data = _run_http(c, wav)
        if isinstance(data.get("segments"), list) and data["segments"]:
            for s in data["segments"]:
                segments.append({
                    "start": round(float(s.get("start", 0)), 3),
                    "end": round(float(s.get("end", 0)), 3),
                    "text": (s.get("text") or "").strip(),
                    "precision": "region",
                })
        else:
            text = (data.get("text") or "").strip()
            for (s, e), piece in zip(regions, _split_text_for_span(text, regions[0][0], regions[-1][1])):
                segments.append(piece)
        engine_name = "http"
    else:
        texts = _run_firered(c, wav, regions, on_progress=on_progress)
        for (s, e), text in zip(regions, texts):
            segments.extend(_split_text_for_span(text, s, e))
        engine_name = f"firered-{c.get('firered_asr_type')}"

    segments = [s for s in segments if s["text"] and s["end"] > s["start"]]
    segments.sort(key=lambda x: x["start"])
    if on_progress:
        on_progress(92, f"生成 {len(segments)} 条字幕")

    if not segments:
        return {"ok": False, "engine": engine_name,
                "reason": "识别结果为空（可能无人声或音质过差）",
                "duration": round(dur, 2), "segments": []}

    if with_chars and segments:
        from templateo_engine.services import align as aligner

        if on_progress:
            on_progress(93, "逐字对齐（音节核）")
        segments = aligner.align_segments(segments, wav, on_progress=None)

    aligned = sum(1 for s in segments if s.get("char_precision") == "syllable")
    return {
        "ok": True, "engine": engine_name,
        "segments": segments,
        "text": "".join(s["text"] for s in segments),
        "duration": round(dur, 2),
        "regions": len(regions),
        "karaoke": bool(with_chars),
        "char_aligned": aligned,
        "vad": {"noise_db": c.get("asr_vad_noise_db"),
                "min_silence": c.get("asr_vad_min_silence")},
    }


def transcribe_audio(db: Session, audio_path: str) -> dict:
    """兼容旧调用：返回纯文本 + 段。"""
    res = transcribe(db, audio_path)
    if res.get("ok"):
        res["text"] = res.get("text", "")
    return res
