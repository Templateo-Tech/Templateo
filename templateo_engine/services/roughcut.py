"""口播粗剪（speech rough cut）—— 去废话、去重复、去长静音。

参考 FireRed-OpenStoryline 的 ``speech_rough_cut`` 技能思路
（Apache-2.0）：把 ASR 结果逐句清洗，删除语气词/口头禅/整句重复，
中间被删除的内容会自然形成切点。差异在于：

* 他们用 LLM 做逐句决策（需要大模型 Key）；
* 我们先用**规则引擎**跑一遍（零 Key 可用），把「为什么删」写清楚，
  LLM 只是在后面可选增强，因此功能永远「跑得起来」。

诚实标注：我们的 ASR 只到「句/语音区间」级别，没有逐字时间戳，
所以这里做的是**句级**清理与切分，不做句内逐字裁剪。
"""
from __future__ import annotations

import re
from pathlib import Path

from templateo_engine.services import ffmpeg as ff

# 纯语气词 / 口头禅（整句只由这些组成 → 整句删）
FILLERS = {
    "嗯", "呃", "啊", "哦", "唔", "诶", "唉", "哎", "呀", "哈", "嘿",
    "那个", "这个", "然后", "就是", "就是说", "那", "那么", "其实",
    "反正", "对不对", "对吧", "是吧", "你知道吧", "你懂吧", "怎么说呢",
    "这样", "这样子", "就是说啊", "嗯嗯", "啊啊", "那个那个",
}
# 句内可安全删除的口头禅（只在句中出现，删掉不影响语义）
INLINE_FILLERS = ["嗯", "呃", "那个那个", "就是说", "然后呢", "那个", "就是说啊"]

_PUNCT = re.compile(r"[\s，,。.!！?？；;：:、~～…—\-—\"'“”‘’()（）\[\]【】]")
_REPEAT = re.compile(r"(.{1,4})\1{1,}")


def _norm(text: str) -> str:
    return _PUNCT.sub("", text or "").lower()


def _is_pure_filler(text: str) -> bool:
    t = _norm(text)
    if not t:
        return True
    stripped = t
    for f in sorted(FILLERS, key=len, reverse=True):
        stripped = stripped.replace(f, "")
    return len(stripped) == 0 or (len(stripped) <= 1 and len(t) <= 6)


def clean_text(text: str) -> str:
    """删除句内口头禅与重复词，保留语义。"""
    t = (text or "").strip()
    if not t:
        return ""
    for f in INLINE_FILLERS:
        t = t.replace(f, "")
    t = _REPEAT.sub(r"\1", t)
    t = re.sub(r"[，,]{2,}", "，", t).strip(" ，,")
    return t


def plan(segments: list[dict], total: float, *,
         padding: float = 0.06, merge_gap: float = 0.18,
         drop_fillers: bool = True, drop_repeats: bool = True,
         keep_min: float = 0.35) -> dict:
    """ASR 句级清理 → 保留区间（keep ranges）+ 逐句理由。"""
    rows: list[dict] = []
    kept: list[dict] = []

    for s in segments or []:
        start = float(s.get("start") or 0)
        end = float(s.get("end") or 0)
        raw_text = (s.get("text") or "").strip()
        text = clean_text(raw_text)
        decision = "keep"
        reason = ""

        if end <= start:
            decision, reason = "drop", "时间无效"
        elif drop_fillers and _is_pure_filler(raw_text):
            decision, reason = "drop", "整句只有语气词/口头禅"
        elif drop_repeats and kept:
            prev = _norm(kept[-1]["text"])
            cur = _norm(text)
            if cur and (cur == prev or (len(cur) >= 4 and cur in prev)):
                decision, reason = "drop", "与上一句重复（保留后一次）"
                # 规则「删前不删后」：把上一句撤下，保留当前这句
                last = kept.pop()
                last["decision"], last["reason"] = "drop", "与后一句重复（保留后一次）"
                rows.append(last)
        if decision == "keep" and (end - start) < keep_min:
            decision, reason = "keep", "句子很短但保留"

        row = {"start": round(start, 3), "end": round(end, 3),
               "text": text, "original": raw_text,
               "decision": decision, "reason": reason}
        if decision == "keep":
            kept.append(row)
        rows.append(row)

    # keep → 合并相邻区间
    ranges: list[list[float]] = []
    for k in kept:
        a = max(0.0, k["start"] - padding)
        b = min(total or k["end"], k["end"] + padding)
        if ranges and a - ranges[-1][1] <= merge_gap:
            ranges[-1][1] = max(ranges[-1][1], b)
        else:
            ranges.append([a, b])

    kept_seconds = sum(b - a for a, b in ranges)
    dropped = [r for r in rows if r["decision"] == "drop"]
    return {
        "keep": [{"start": round(a, 3), "end": round(b, 3)} for a, b in ranges],
        "rows": rows,
        "dropped": dropped,
        "total": round(float(total or 0), 3),
        "kept_seconds": round(kept_seconds, 3),
        "saved_seconds": round(max(0.0, float(total or 0) - kept_seconds), 3),
        "kept_ratio": round(kept_seconds / total, 3) if total else None,
        "mode": "asr-sentence",
        "note": "句级清理：语气词整句删除、重复句保留最后一次、删除长停顿。",
    }


def plan_from_silence(regions: list[tuple[float, float]], total: float,
                      padding: float = 0.12, merge_gap: float = 0.30) -> dict:
    """没有 ASR 时的兜底：只按真实语音区间去长静音（ffmpeg silencedetect）。"""
    ranges: list[list[float]] = []
    for s, e in regions:
        a = max(0.0, s - padding)
        b = min(total or e, e + padding)
        if ranges and a - ranges[-1][1] <= merge_gap:
            ranges[-1][1] = max(ranges[-1][1], b)
        else:
            ranges.append([a, b])
    kept = sum(b - a for a, b in ranges)
    return {
        "keep": [{"start": round(a, 3), "end": round(b, 3)} for a, b in ranges],
        "rows": [], "dropped": [],
        "total": round(float(total or 0), 3),
        "kept_seconds": round(kept, 3),
        "saved_seconds": round(max(0.0, float(total or 0) - kept), 3),
        "kept_ratio": round(kept / total, 3) if total else None,
        "mode": "silence-only",
        "note": "未使用语音识别：仅按检测到的语音区间剪掉静音空档。",
    }


def apply(src: str | Path, keep: list[dict], dest: str | Path,
          has_audio: bool = True) -> tuple[bool, str]:
    """按保留区间真实剪辑（trim + concat）。"""
    if not keep:
        return False, "没有可保留的区间"
    if len(keep) == 1 and keep[0]["start"] <= 0.01:
        # 整段保留 → 直接复制
        code, log = ff.run(["-y", "-i", str(src), "-c", "copy", str(dest)])
        if code == 0:
            return True, ""
        # copy 失败则回退重编码
    parts_v: list[str] = []
    parts_a: list[str] = []
    graph: list[str] = []
    for i, r in enumerate(keep):
        s, e = float(r["start"]), float(r["end"])
        graph.append(f"[0:v]trim=start={s:.3f}:end={e:.3f},setpts=PTS-STARTPTS[v{i}]")
        parts_v.append(f"[v{i}]")
        if has_audio:
            graph.append(f"[0:a]atrim=start={s:.3f}:end={e:.3f},asetpts=PTS-STARTPTS[a{i}]")
            parts_a.append(f"[a{i}]")
    n = len(keep)
    if has_audio:
        # concat 要求「每段先视频后音频」的顺序：[v0][a0][v1][a1]...
        interleaved = "".join(v + a for v, a in zip(parts_v, parts_a))
        graph.append(f"{interleaved}concat=n={n}:v=1:a=1[vout][aout]")
        maps = ["-map", "[vout]", "-map", "[aout]"]
    else:
        graph.append(f"{''.join(parts_v)}concat=n={n}:v=1:a=0[vout]")
        maps = ["-map", "[vout]"]

    args = ["-y", "-i", str(src), "-filter_complex", ";".join(graph), *maps,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-pix_fmt", "yuv420p"]
    if has_audio:
        args += ["-c:a", "aac", "-b:a", "160k"]
    args += ["-movflags", "+faststart", str(dest)]
    code, log = ff.run(args, timeout=1800)
    return code == 0 and Path(dest).exists(), log[-500:]
