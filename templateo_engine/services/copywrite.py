"""逐镜文案（copywriting）：DeepSeek 为每个镜头写短文案，并按镜头时间轴生成字幕段。

这是成片「有内容」的关键一步——此前分镜 text 为空，字幕只能靠通用文稿。
现在：钩子/卖点/促单按叙事角色落到每颗镜头，字幕时间轴与镜头精确对齐。
"""
from __future__ import annotations

import json
import re

from sqlalchemy.orm import Session

from templateo_engine.services import effects

_SYSTEM = (
    "你是短视频文案策划。给定分镜（含每镜时长），为每个镜头写一句**屏幕文案**"
    "（烧进字幕/大字用）。\n"
    "要求：\n"
    "· 每句 ≤ 14 个字，口语、有画面感，不用句号结尾；\n"
    "· 按叙事角色分配：开头镜头=hook（钩子/冲突/数字），中段=point（卖点/痛点），"
    "结尾=cta（行动引导）；\n"
    "· 不用广告法绝对化用语（最佳/第一/顶级等），不编造数据；\n"
    "· 输出严格 JSON 数组（不要多余文字）：\n"
    '[{"i": 0, "text": "文案", "role": "hook"}]\n'
    "i 是镜头序号（从 0 开始），每个镜头都必须出现一次。"
)


def _shot_windows(shots: list[dict]) -> list[tuple[float, float]]:
    """与渲染器一致的镜头绝对时间窗（扣除转场重叠）。"""
    out: list[tuple[float, float]] = []
    cursor = 0.0
    for i, s in enumerate(shots):
        dur = effects.shot_duration(s.get("duration"))
        if i > 0:
            spec = effects.normalize_transition(s.get("transition"))
            td = spec["duration"]
            if td > 0.01:
                td = min(td, max(0.05, cursor - 0.08), max(0.05, dur - 0.08))
            if td > 0.01 and (cursor - td) > 0.02:
                cursor -= td
        start = cursor
        cursor += dur
        out.append((round(start, 2), round(cursor, 2)))
    return out


def generate(db: Session, board: dict, brief: str = "", title: str = "") -> dict:
    """LLM 生成逐镜文案。返回 {ok, items:[{i,text,role}]} 或 {ok:False, reason}。"""
    from templateo_engine.services import llm

    shots = board.get("shots") or []
    if not shots:
        return {"ok": False, "reason": "分镜为空"}
    lines = [f"项目：{title or '未命名'}（{board.get('ratio', '9:16')}）"]
    if (brief or "").strip():
        lines.append(f"需求简介：{brief.strip()[:200]}")
    lines.append("分镜：")
    for i, s in enumerate(shots):
        role_hint = "开头" if i == 0 else ("结尾" if i == len(shots) - 1 else "中段")
        lines.append(f"  [{i}] {effects.shot_duration(s.get('duration')):.1f}s（{role_hint}）"
                     f"{('｜已有文案：' + str(s.get('text'))[:20]) if s.get('text') else ''}")
    res = llm.call_chat(db, system_prompt=_SYSTEM, user_prompt="\n".join(lines),
                        tenant_id=getattr(project, "tenant_id", None),
                        max_tokens=1200, temperature=0.8)
    if not res.get("ok"):
        return {"ok": False, "reason": res.get("reason")}
    raw = (res.get("content") or "").strip()
    m = re.search(r"\[.*\]", raw, re.S)
    try:
        items = json.loads(m.group(0) if m else raw)
    except json.JSONDecodeError:
        return {"ok": False, "reason": "文案解析失败"}
    out = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        try:
            i = int(it.get("i"))
        except (TypeError, ValueError):
            continue
        if 0 <= i < len(shots):
            out.append({"i": i, "text": str(it.get("text") or "").strip()[:24],
                        "role": str(it.get("role") or "point")[:8]})
    if not out:
        return {"ok": False, "reason": "文案为空"}
    return {"ok": True, "items": out, "model": res.get("model")}


def apply(board: dict, items: list[dict]) -> dict:
    """把文案写进 shot.text，并按镜头时间窗生成字幕段。返回 {board, segments}。"""
    board = dict(board or {})
    shots = list(board.get("shots") or [])
    by_i = {it["i"]: it for it in items if 0 <= it.get("i", -1) < len(shots)}
    windows = _shot_windows(shots)
    segments: list[dict] = []
    for i, s in enumerate(shots):
        it = by_i.get(i)
        if not it:
            continue
        s["text"] = it["text"]
        start, end = windows[i]
        segments.append({"start": start, "end": end, "text": it["text"]})
    board["shots"] = shots
    return {"board": board, "segments": segments}
