"""素材 AI 理解（P1）—— 让系统真正「看懂」上传的素材。

用 LLM 视觉能力（网关 vision）对素材抽帧分析，产出：
* 中文描述 / 主体标签 / 场景氛围 / 构图注意点 / 可用角色（主素材/B-roll/封面）
结果落 Asset.ai_meta（JSON），供 B-roll 匹配、分镜建议、素材检索复用。
契约：LLM 不可用时如实报不可用，不编造标签。
"""
from __future__ import annotations

import base64
import json
import logging
import mimetypes
import re
import uuid
from pathlib import Path

from templateo_engine.services import ffmpeg as ff
from templateo_engine.services.fsutil import purge_dir

log = logging.getLogger(__name__)

ANALYZE_PROMPT = """你是短视频素材分析师。看这几帧（同一素材的不同时间点），只输出一个 JSON 对象：
{
  "description": "50字以内的中文画面描述",
  "subjects": ["主体标签，如 人物/产品特写/风景/文字卡"],
  "mood": "氛围词，如 明快/沉稳/紧张/温暖",
  "composition": "构图与运镜注意点，30字内",
  "roles": ["建议用途：hero(主素材)|broll|cover|texture"],
  "quality_notes": "画质/曝光/抖动问题，没有写空字符串"
}
不要 markdown 代码块，不要解释。"""


def _frame_data_urls(video: str, max_frames: int = 3) -> list[str]:
    """抽关键帧（首/中/尾附近）→ data URL 列表。图片直接编码。"""
    out: list[str] = []
    mime = mimetypes.guess_type(video)[0] or "image/jpeg"
    if mime.startswith("image"):
        b = base64.b64encode(Path(video).read_bytes()).decode()
        return [f"data:{mime};base64,{b}"]

    info = ff.probe(video)
    dur = float(info.get("duration") or 0)
    if dur <= 0:
        return out
    stamps = [dur * r for r in (0.15, 0.5, 0.85)][:max_frames]
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="aif_"))
    try:
        for i, ts in enumerate(stamps):
            fp = tmp / f"f{i}.jpg"
            code, _ = ff.run(["-y", "-ss", f"{ts:.2f}", "-i", video,
                              "-frames:v", "1", "-vf", "scale=640:-2",
                              str(fp)], timeout=120)
            if code == 0 and fp.exists() and fp.stat().st_size > 0:
                b = base64.b64encode(fp.read_bytes()).decode()
                out.append(f"data:image/jpeg;base64,{b}")
    finally:
        purge_dir(tmp)
    return out


def understand(db, asset_path: str, *, kind: str = "video",
               filename: str = "", tenant_id: str | None = None) -> dict:
    """分析一个素材文件，返回 {ok, meta} 或 {ok:False, reason}。"""
    from templateo_engine.services import llm as llm_svc

    st = llm_svc.status(db)
    if not st.get("configured"):
        return {"ok": False, "reason": "LLM 未配置，无法做素材理解",
                "hint": st.get("hint") or ""}

    frames = _frame_data_urls(asset_path)
    if not frames:
        return {"ok": False, "reason": "无法从素材提取画面帧"}

    user = f"素材文件名：{filename or Path(asset_path).name}；类型：{kind}。请分析。"
    res = llm_svc.call_chat(db, system_prompt=ANALYZE_PROMPT, user_prompt=user,
                            images=frames, max_tokens=600, temperature=0.3,
                            tenant_id=tenant_id)
    if not res.get("ok"):
        return {"ok": False, "reason": res.get("reason", "LLM 调用失败")}

    raw = (res.get("content") or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw).strip()
    try:
        meta = json.loads(raw)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", raw, re.S)
        if not m:
            return {"ok": False, "reason": "LLM 未返回可解析 JSON", "raw": raw[:300]}
        try:
            meta = json.loads(m.group(0))
        except json.JSONDecodeError:
            return {"ok": False, "reason": "LLM JSON 解析失败", "raw": raw[:300]}

    clean = {
        "description": str(meta.get("description") or "")[:120],
        "subjects": [str(s)[:20] for s in (meta.get("subjects") or [])][:6],
        "mood": str(meta.get("mood") or "")[:20],
        "composition": str(meta.get("composition") or "")[:80],
        "roles": [str(r) for r in (meta.get("roles") or [])
                  if str(r) in ("hero", "broll", "cover", "texture")][:4],
        "quality_notes": str(meta.get("quality_notes") or "")[:120],
        "analyzed_by": res.get("model") or "",
    }
    return {"ok": True, "meta": clean}


def tagline(meta: dict) -> str:
    """给 UI 一行摘要。"""
    if not meta:
        return ""
    parts = [meta.get("description") or ""]
    if meta.get("subjects"):
        parts.append("、".join(meta["subjects"][:3]))
    if meta.get("mood"):
        parts.append(meta["mood"])
    return " · ".join(p for p in parts if p)
