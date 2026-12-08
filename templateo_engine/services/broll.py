"""B-roll 语义匹配 + 叙事重排（Milo 的执行手）。

痛点：镜头顺序=素材上传顺序，文案有叙事结构但画面不跟。
这里用 LLM 做两件事：
  1. **语义匹配**：每句文案（hook/point/cta）配最贴的素材（文件名/类型作线索）；
  2. **叙事重排**：按「钩子 → 对比/卖点 → 体验 → 促单」等逻辑重排镜头顺序。

输出结构化 mapping，前端/后端应用后真实改写分镜（素材绑定 + 顺序）。
"""
from __future__ import annotations

import json
import re

from sqlalchemy.orm import Session

from templateo_engine.services import effects

_SYSTEM = (
    "你是素材匹配导演（B-roll 编排）。给定：\n"
    "A. 素材清单（id / 类型 / 文件名 / 时长）\n"
    "B. 分镜清单（每镜：现有文案、叙事角色 hook/point/cta、时长）\n"
    "任务：\n"
    "1. 为每个镜头挑**语义最贴**的素材（图片=产品/静物特写，视频=动态/场景，音频不当画面）；\n"
    "2. 若文案的叙事顺序与画面不搭，给出重排后的镜头顺序（叙事逻辑优先：钩子在前、促单在后、对比相邻）；\n"
    "3. 每镜给一句 ≤10 字的选材理由。\n"
    "输出严格 JSON（不要多余文字）：\n"
    '{"mapping": [{"i": 0, "asset_id": "ast_x", "reason": "理由"}], '
    '"order": [0, 2, 1, 3]}\n'
    "i 是**重排后位置**对应的原始镜头序号；order 必须是原始序号的完整排列；"
    "每个镜头必须且只能分配一个画面素材（image/video）。"
)


def generate(db: Session, board: dict, assets_meta: list[dict]) -> dict:
    """LLM 生成匹配与重排。返回 {ok, mapping, order, model} / {ok:False, reason}。"""
    from templateo_engine.services import llm

    shots = board.get("shots") or []
    visuals = [a for a in assets_meta if a.get("kind") in ("image", "video")]
    if not shots:
        return {"ok": False, "reason": "分镜为空"}
    if not visuals:
        return {"ok": False, "reason": "没有可用的画面素材（image/video）"}

    lines = ["素材清单："]
    for a in visuals:
        lines.append(f"  {a['id']} | {a['kind']} | {a.get('filename', '')[:40]} | "
                     f"{a.get('duration') or 0:.1f}s")
    lines.append("分镜清单：")
    for i, s in enumerate(shots):
        role = ("hook" if i == 0 else "cta" if i == len(shots) - 1 else "point")
        lines.append(f"  [{i}] {effects.shot_duration(s.get('duration')):.1f}s 角色={role} "
                     f"文案={s.get('text') or '（无）'} 当前素材={s.get('asset_id')}")

    res = llm.call_chat(db, system_prompt=_SYSTEM, user_prompt="\n".join(lines),
                        tenant_id=getattr(project, "tenant_id", None),
                        max_tokens=1600, temperature=0.5)
    if not res.get("ok"):
        return {"ok": False, "reason": res.get("reason")}
    raw = (res.get("content") or "").strip()
    m = re.search(r"\{.*\}", raw, re.S)
    try:
        obj = json.loads(m.group(0) if m else raw)
    except json.JSONDecodeError:
        return {"ok": False, "reason": "匹配结果解析失败"}

    valid_ids = {a["id"] for a in visuals}
    mapping: list[dict] = []
    for it in (obj.get("mapping") or []):
        if not isinstance(it, dict):
            continue
        try:
            i = int(it.get("i"))
        except (TypeError, ValueError):
            continue
        aid = str(it.get("asset_id") or "")
        if 0 <= i < len(shots) and aid in valid_ids:
            mapping.append({"i": i, "asset_id": aid,
                            "reason": str(it.get("reason") or "")[:40]})
    order_raw = obj.get("order") or []
    order = []
    try:
        order = [int(x) for x in order_raw]
    except (TypeError, ValueError):
        order = []
    if sorted(order) != list(range(len(shots))):
        order = list(range(len(shots)))  # 排列不合法 → 保持原顺序
    if not mapping:
        return {"ok": False, "reason": "没有可用的匹配结果"}
    return {"ok": True, "mapping": mapping, "order": order, "model": res.get("model")}


def apply(board: dict, mapping: list[dict], order: list[int]) -> dict:
    """应用匹配与重排：先按 order 重排，再按**原始序号**绑定素材。"""
    board = dict(board or {})
    shots = list(board.get("shots") or [])
    if sorted(order) != list(range(len(shots))):
        order = list(range(len(shots)))
    by_i = {it["i"]: it for it in mapping}
    reordered: list[dict] = []
    for pos, orig in enumerate(order):
        s = dict(shots[orig])
        it = by_i.get(orig)
        if it:
            s["asset_id"] = it["asset_id"]
        s["id"] = f"sh_{pos + 1}"  # 重排后重新编号，保持时间线连续
        s["_match_reason"] = (it or {}).get("reason", "")
        reordered.append(s)
    board["shots"] = reordered
    return {"board": board, "applied": len(mapping)}
