"""渲染后真评审：Vera 看关键帧 + QC 数据，给出判定与返工意见。

闭环设计：渲染完成 → 抽每镜代表帧（时间轴中点）→ 多模态送审 →
VERDICT: pass / rework + 分条意见（P0/P1/P2）→ 前端播报进指挥台，
rework 时用户一条指令即可让 Kai 返工（版本回滚也随时可用）。
"""
from __future__ import annotations
from templateo_engine.services.fsutil import purge_dir

import base64
import re
import tempfile
from pathlib import Path

from sqlalchemy.orm import Session

from templateo_engine.services import effects
from templateo_engine.services import ffmpeg as ff
from templateo_engine.services.copywrite import _shot_windows

_MAX_FRAMES = 8
_FRAME_W = 480

_SYSTEM = (
    "你是成片评审 Vera，Templateo AI 剪辑团队的质量把关人。你将看到成片的若干关键帧"
    "（按镜头时间顺序）以及每镜的文案与技术检测数据。请从**观众视角**评审：\n"
    "1. 画面观感：明暗/构图/清晰度/风格一致性/有无穿帮或空镜；\n"
    "2. 文案贴合：字幕句与画面是否搭、钩子是否够抓人；\n"
    "3. 节奏包装：镜头间差异是否够、有无呆板。\n"
    "输出格式（严格遵守）：先给分条意见（每条以 P0/P1/P2 开头，P0=必须修），"
    "最后一行单独输出 VERDICT: pass（可发布）或 VERDICT: rework（需返工）。"
)


def _extract_frames(video: str, shots: list[dict]) -> list[str]:
    """每镜取时间轴中点一帧（超 8 镜均匀抽样），返回 data URL 列表。

    时间钳制在成片实际时长内——分镜与成片不同步时也不断链。
    """
    if not Path(video).exists():
        return []
    vdur = ff.probe(video).get("duration") or 0.0
    windows = _shot_windows(shots) if shots else []
    if not windows:
        dur = vdur or 5.0
        windows = [(i * dur / _MAX_FRAMES, (i + 1) * dur / _MAX_FRAMES)
                   for i in range(min(_MAX_FRAMES, 8))]
    # 只保留与成片时间轴有交集的窗口
    if vdur:
        windows = [(s, min(e, vdur)) for s, e in windows if s < vdur - 0.05] or [(0.0, vdur)]
    if len(windows) > _MAX_FRAMES:
        step = len(windows) / _MAX_FRAMES
        windows = [windows[int(i * step)] for i in range(_MAX_FRAMES)]
    out: list[str] = []
    tmpdir = tempfile.mkdtemp(prefix="rvw_")
    try:
        for i, (s, e) in enumerate(windows):
            mid = max(0.05, (s + e) / 2)
            if vdur:
                mid = min(mid, max(0.05, vdur - 0.1))
            jpg = str(Path(tmpdir) / f"f{i}.jpg")
            code, _ = ff.run(["-y", "-ss", f"{mid:.2f}", "-i", video, "-frames:v", "1",
                              "-vf", f"scale={_FRAME_W}:-2", jpg])
            if code == 0 and Path(jpg).exists() and Path(jpg).stat().st_size > 500:
                b64 = base64.b64encode(Path(jpg).read_bytes()).decode()
                out.append(f"data:image/jpeg;base64,{b64}")
        return out
    finally:
        purge_dir(tmpdir)


def review_render(db: Session, board: dict, video_path: str,
                  qc_result: dict | None = None,
                  model: str | None = None) -> dict:
    """Vera 看片评审。返回 {ok, reply, verdict, model, frames}。"""
    from templateo_engine.services import llm

    shots = board.get("shots") or []
    frames = _extract_frames(video_path, shots)
    if not frames:
        return {"ok": False, "reason": "无法从成片抽取关键帧"}

    lines = []
    windows = _shot_windows(shots) if shots else []
    for i, s in enumerate(shots[:len(windows) or len(shots)]):
        w = windows[i] if i < len(windows) else (0, 0)
        lines.append(f"[帧{i + 1}] {w[0]:.1f}-{w[1]:.1f}s 文案={s.get('text') or '无'}")
    if qc_result:
        lines.append(f"技术检测：评分 {qc_result.get('score')}/100（{qc_result.get('level')}），"
                     f"问题 {len(qc_result.get('issues') or [])} 条")
        for it in (qc_result.get("issues") or [])[:4]:
            lines.append(f"  · {it.get('level')} {it.get('message', '')[:40]}")

    res = llm.call_chat(db, system_prompt=_SYSTEM,
                        tenant_id=getattr(project, "tenant_id", None),
                        user_prompt="关键帧按时间顺序如下（每张对应一个镜头）。\n" + "\n".join(lines),
                        images=frames, max_tokens=1200, temperature=0.5,
                        model=model)
    if not res.get("ok"):
        return {"ok": False, "reason": res.get("reason")}
    raw = (res.get("content") or "").strip()
    m = re.search(r"VERDICT:\s*(pass|rework)", raw, re.I)
    if m:
        verdict = m.group(1).lower()
    else:
        # 模型没按格式给判定时：含 P0 / 必须返工等强信号 → rework（宁严勿松）
        verdict = "rework" if re.search(r"P0|必须返工|需返工|无法发布", raw) else "pass"
    reply = re.sub(r"\n?VERDICT:\s*(pass|rework)\s*$", "", raw, flags=re.I).strip()
    return {"ok": True, "reply": reply, "verdict": verdict,
            "model": res.get("model"), "frames": len(frames)}
