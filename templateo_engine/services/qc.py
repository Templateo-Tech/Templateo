"""成片质检（QC）—— 全部来自 ffmpeg 实测，不做主观评价。

参考 FireRed-OpenStoryline 的「逐帧验收」思路（Apache-2.0），
但把验收标准换成**可量化项**：黑帧、冻结、响度、字幕时间轴、素材完整性。

返回：
    {"score": 0-100, "level": "pass|warn|fail", "issues": [...], "stats": {...}}
"""
from __future__ import annotations

import re
from pathlib import Path

from templateo_engine.services import analyze
from templateo_engine.services import ffmpeg as ff


def _issue(level: str, code: str, message: str, at: float | None = None) -> dict:
    return {"level": level, "code": code, "message": message,
            "at": round(at, 2) if at is not None else None}


# ---- 合规扫描：隐私泄露（PII）+ 广告法绝对化用语 ----
_PII_PATTERNS = [
    ("手机号", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    ("身份证号", re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")),
    ("邮箱", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("银行卡号", re.compile(r"(?<!\d)\d{16,19}(?!\d)")),
]
# 《广告法》禁用的绝对化用语（常见子集，命中仅提示复核）
_AD_BANNED = ["最佳", "最优", "最好", "最强", "最先进", "第一品牌", "顶级", "绝无仅有",
              "史上最", "全网第一", "国家级", "世界级", "永久"]


def check_compliance(segments: list[dict]) -> tuple[list[dict], dict]:
    """字幕文本合规扫描：PII 泄露（fail 级隐私风险）与广告法违禁词（warn）。"""
    issues: list[dict] = []
    text_all = " ".join((s.get("text") or "") for s in (segments or []))
    hits: dict[str, int] = {}
    for name, pat in _PII_PATTERNS:
        found = pat.findall(text_all)
        if found:
            hits[name] = len(found)
            issues.append(_issue("fail", "privacy_pii",
                                 f"字幕疑似泄露{name}（{len(found)} 处），发布前必须脱敏"))
    banned = [w for w in _AD_BANNED if w in text_all]
    if banned:
        issues.append(_issue("warn", "ad_banned_words",
                             f"字幕含广告法绝对化用语：{'、'.join(banned[:6])}，建议修改"))
    return issues, {"pii": hits, "ad_banned": banned}


def check_subtitles(segments: list[dict], duration: float) -> tuple[list[dict], dict]:
    issues: list[dict] = []
    segs = [s for s in (segments or []) if (s.get("text") or "").strip()]
    total = 0.0
    overlap = 0
    out_of_range = 0
    too_short = 0
    too_long = 0
    prev_end = -1.0
    for s in segs:
        try:
            a = float(s.get("start") or 0)
            b = float(s.get("end") or 0)
        except (TypeError, ValueError):
            issues.append(_issue("warn", "sub_bad_time", "字幕时间不是数字，已跳过"))
            continue
        if b <= a:
            too_short += 1
        elif b - a < 0.3:
            too_short += 1
        if b - a > 8:
            too_long += 1
        if duration and (a < 0 or b > duration + 0.5):
            out_of_range += 1
        if a < prev_end - 0.05:
            overlap += 1
        prev_end = max(prev_end, b)
        total += max(0.0, b - a)

    if out_of_range:
        issues.append(_issue("fail", "sub_out_of_range",
                             f"{out_of_range} 条字幕超出成片时长，会被截断"))
    if overlap:
        issues.append(_issue("warn", "sub_overlap",
                             f"{overlap} 条字幕时间重叠，可能叠字"))
    if too_short:
        issues.append(_issue("warn", "sub_too_short",
                             f"{too_short} 条字幕不足 0.3 秒，观众读不完"))
    if too_long:
        issues.append(_issue("warn", "sub_too_long",
                             f"{too_long} 条字幕超过 8 秒，建议拆分"))

    coverage = round(total / duration, 3) if duration else None
    if segs and coverage is not None and coverage < 0.2:
        issues.append(_issue("warn", "sub_low_coverage",
                             f"字幕只覆盖 {int(coverage * 100)}% 时长，可能有漏识别"))
    return issues, {"count": len(segs), "coverage": coverage,
                    "total_seconds": round(total, 2),
                    "overlap": overlap, "out_of_range": out_of_range}


def check_storyboard(board: dict) -> tuple[list[dict], dict]:
    issues: list[dict] = []
    shots = board.get("shots") or []
    no_asset = [i for i, s in enumerate(shots) if not s.get("asset_id")]
    if no_asset:
        issues.append(_issue("fail", "shot_no_asset",
                             f"{len(no_asset)} 个镜头没有绑定素材，渲染时会被跳过"))
    too_short = [i for i, s in enumerate(shots) if float(s.get("duration") or 0) < 0.5]
    if too_short:
        issues.append(_issue("warn", "shot_too_short",
                             f"{len(too_short)} 个镜头短于 0.5 秒，可能看不清"))
    return issues, {"shots": len(shots), "no_asset": len(no_asset)}


def _content_check(video_path: str, max_seconds: float = 900.0) -> dict:
    """抽样帧的画面内容检测：单色帧（YMAX-YMIN 极小）与过暗帧（YAVG 极小）。

    比 ffmpeg blackdetect 更进一步：即使画面被调色/噪点抬离「纯黑」，
    只要空间上是单色（无内容）就能抓到。
    """
    info = analyze.probe(video_path)
    dur = min(info.get("duration") or 0.0, max_seconds)
    if dur <= 0:
        return {"sampled": 0, "flat_ratio": 0.0, "dark_ratio": 0.0}
    _, log = ff.run(["-v", "info", "-t", f"{dur:.2f}", "-i", str(video_path), "-an",
                     "-vf", "fps=1,signalstats,metadata=print",
                     "-f", "null", "-"], timeout=300)
    mins = [float(m) for m in re.findall(r"lavfi\.signalstats\.YMIN=([\d.]+)", log)]
    maxs = [float(m) for m in re.findall(r"lavfi\.signalstats\.YMAX=([\d.]+)", log)]
    avgs = [float(m) for m in re.findall(r"lavfi\.signalstats\.YAVG=([\d.]+)", log)]
    n = min(len(mins), len(maxs), len(avgs))
    if not n:
        return {"sampled": 0, "flat_ratio": 0.0, "dark_ratio": 0.0}
    flat = sum(1 for i in range(n) if (maxs[i] - mins[i]) < 20 and avgs[i] < 90)
    dark = sum(1 for i in range(n) if avgs[i] < 40)
    return {"sampled": n, "flat_frames": flat, "dark_frames": dark,
            "flat_ratio": round(flat / n, 3), "dark_ratio": round(dark / n, 3),
            "avg_luma": round(sum(avgs[:n]) / n, 1)}


def check_render(video_path: str | Path, board: dict | None = None,
                 max_seconds: float = 900.0) -> dict:
    board = board or {}
    path = str(video_path)
    if not Path(path).exists():
        return {"ok": False, "error": "成片文件不存在", "score": 0, "level": "fail",
                "issues": [_issue("fail", "no_file", "成片文件不存在")], "stats": {}}

    info = analyze.probe(path)
    duration = info["duration"] or 0.0
    issues: list[dict] = []
    stats: dict = {"probe": info}

    # ---- 黑帧 / 冻结
    defects = analyze.detect_defects(path, max_seconds=max_seconds)
    stats["defects"] = defects
    if defects.get("black_seconds", 0) > 0.3:
        first = (defects.get("black") or [{}])[0]
        issues.append(_issue("warn", "black_frames",
                             f"检测到 {defects['black_seconds']}s 黑帧",
                             first.get("start")))
    if defects.get("freeze_seconds", 0) > 1.0:
        first = (defects.get("freeze") or [{}])[0]
        issues.append(_issue("warn", "freeze_frames",
                             f"检测到 {defects['freeze_seconds']}s 画面冻结",
                             first.get("start")))

    # ---- 画面内容（空间方差）：黑帧/冻结查不出「整片压成单色」这类渲染故障，
    #      每秒抽一帧算 YMAX-YMIN，单色帧占比过高即判「无内容」。
    flat = _content_check(path, max_seconds=max_seconds)
    stats["content"] = flat
    if flat.get("flat_ratio", 0) >= 0.8:
        issues.append(_issue("fail", "flat_frames",
                             f"画面 {round(flat['flat_ratio'] * 100)}% 的抽样帧几乎无内容"
                             f"（单色/压黑，疑似渲染故障）"))
    elif flat.get("dark_ratio", 0) >= 0.8:
        issues.append(_issue("warn", "too_dark",
                             f"画面 {round(flat['dark_ratio'] * 100)}% 的抽样帧整体过暗"))

    # ---- 响度
    loud = analyze.measure_loudness(path, max_seconds=max_seconds)
    stats["loudness"] = loud
    if not loud.get("has_audio"):
        issues.append(_issue("fail", "no_audio", "成片没有音轨"))
    else:
        lufs = loud.get("integrated_lufs")
        if lufs is None:
            issues.append(_issue("warn", "loudness_unknown", "无法测出响度"))
        elif lufs < -24:
            issues.append(_issue("warn", "too_quiet",
                                 f"整体响度 {lufs} LUFS，偏小（建议 -14 左右）"))
        elif lufs > -9:
            issues.append(_issue("warn", "too_loud",
                                 f"整体响度 {lufs} LUFS，偏大，可能被平台压限"))
        peak = loud.get("true_peak_dbfs")
        if peak is not None and peak > -0.5:
            issues.append(_issue("warn", "clip_risk",
                                 f"真峰值 {peak} dBFS，有削波风险"))

    # ---- 字幕 / 分镜
    sub_cfg = board.get("subtitles") or {}
    sub_issues, sub_stats = check_subtitles(sub_cfg.get("segments") or [], duration)
    stats["subtitles"] = sub_stats
    if sub_cfg.get("enabled") and not (sub_cfg.get("segments") or []):
        issues.append(_issue("warn", "sub_enabled_empty", "已启用字幕但没有字幕段"))
    issues.extend(sub_issues)

    # ---- 合规：隐私（PII）/ 广告法违禁词
    comp_issues, comp_stats = check_compliance(sub_cfg.get("segments") or [])
    stats["compliance"] = comp_stats
    issues.extend(comp_issues)

    sb_issues, sb_stats = check_storyboard(board)
    stats["storyboard"] = sb_stats
    issues.extend(sb_issues)

    # ---- 时长与规划是否一致
    from templateo_engine.services import effects as _fx
    planned = sum(_fx.shot_duration(s.get("duration")) for s in board.get("shots") or [])
    if planned and duration:
        diff = abs(duration - planned)
        if diff > max(1.5, planned * 0.12):
            issues.append(_issue("warn", "duration_mismatch",
                                 f"成片 {round(duration, 1)}s 与分镜规划 "
                                 f"{round(planned, 1)}s 差异较大（转场重叠会缩短时长）"))

    # ---- 打分
    penalty = {"fail": 26, "warn": 9}
    score = 100.0
    for i in issues:
        score -= penalty.get(i["level"], 5)
    score = int(max(0, min(100, round(score))))
    level = "pass" if not any(i["level"] == "fail" for i in issues) and score >= 80 else (
        "fail" if any(i["level"] == "fail" for i in issues) else "warn")

    return {
        "ok": True, "score": score, "level": level,
        "duration": round(duration, 2),
        "issues": issues, "stats": stats,
        "summary": f"{len(issues)} 项提示 · 评分 {score}"
                   + (" · 通过" if level == "pass" else ""),
    }
