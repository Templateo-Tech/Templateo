"""分镜版本历史：自动快照 / 手动存档 / 任意回滚。

设计要点
--------
* **不丢任何改动**：回滚前先把当前状态存为「回滚前存档」，回滚只是新增
  一份当前版本指向历史快照，历史链永远完整，可再滚回来。
* **节流自动快照**：手动编辑走节流（同项目 30 秒内不重复自动存档，避免
  拖一个滑杆刷出几十个版本）；AI 改片 / 风格应用 / 回滚等关键动作强制存档。
* **容量控制**：每个项目保留最近 50 个版本，更旧的自动修剪。
"""
from __future__ import annotations

import json
import time

from sqlalchemy.orm import Session

from templateo_engine.models import Project, StoryboardVersion

MAX_VERSIONS = 50
AUTO_SNAPSHOT_INTERVAL = 30.0  # 秒：自动快照最小间隔

_last_auto: dict[str, float] = {}


def _summary(board: dict) -> dict:
    shots = board.get("shots") or []
    style = board.get("style") or {}
    return {
        "shots": len(shots),
        "duration": round(sum(float(s.get("duration") or 0) for s in shots), 1),
        "recipe": style.get("recipe"),
        "grade": style.get("grade"),
        "rhythm": style.get("rhythm"),
    }


def _serialize(v: StoryboardVersion) -> dict:
    return {
        "id": v.id, "label": v.label, "source": v.source,
        "summary": v.summary or {}, "created_at": v.created_at.isoformat(),
    }


def _prune(db: Session, project_id: str) -> None:
    rows = (db.query(StoryboardVersion)
            .filter(StoryboardVersion.project_id == project_id)
            .order_by(StoryboardVersion.created_at.desc())
            .offset(MAX_VERSIONS).all())
    for r in rows:
        db.delete(r)


def snapshot(db: Session, project: Project, source: str = "manual",
             label: str = "", force: bool = False) -> StoryboardVersion | None:
    """给 project.storyboard 当前内容存一个版本。

    自动快照（source="auto"）受 30s 节流；force=True 或关键动作来源忽略节流。
    内容与最新版本完全一致时跳过（避免重复存档）。
    """
    board = dict(project.storyboard or {})
    if source == "auto" and not force:
        # 仅普通自动快照受节流；force（关键动作）不占节流窗
        now = time.monotonic()
        key = project.id
        if now - _last_auto.get(key, 0.0) < AUTO_SNAPSHOT_INTERVAL:
            return None
        _last_auto[key] = now

    latest = (db.query(StoryboardVersion)
              .filter(StoryboardVersion.project_id == project.id)
              .order_by(StoryboardVersion.created_at.desc()).first())
    if latest and json.dumps(latest.storyboard, sort_keys=True, ensure_ascii=False) \
            == json.dumps(board, sort_keys=True, ensure_ascii=False):
        return None

    v = StoryboardVersion(
        project_id=project.id, tenant_id=project.tenant_id,
        label=label or {"manual": "手动编辑", "ai": "AI 改片", "auto": "自动存档",
                        "rollback": "回滚前存档", "micro": "AI 微调"}.get(source, "存档"),
        source=source, storyboard=board, summary=_summary(board),
    )
    db.add(v)
    db.flush()
    _prune(db, project.id)
    return v


def list_versions(db: Session, project_id: str) -> list[dict]:
    rows = (db.query(StoryboardVersion)
            .filter(StoryboardVersion.project_id == project_id)
            .order_by(StoryboardVersion.created_at.desc()).limit(MAX_VERSIONS).all())
    return [_serialize(v) for v in rows]


def get_version(db: Session, project_id: str, vid: str) -> StoryboardVersion | None:
    return db.query(StoryboardVersion).filter(
        StoryboardVersion.project_id == project_id,
        StoryboardVersion.id == vid).first()


def rollback(db: Session, project: Project, vid: str) -> tuple[dict | None, str]:
    """回滚到指定版本。返回 (error_dict, "") 或 (None, new_version_id)。

    流程：当前状态强制存档 → 把快照写回 project.storyboard。
    """
    v = get_version(db, project.id, vid)
    if not v:
        return {"error": "版本不存在"}, ""
    # 回滚前强制保存当前状态（无论节流）
    snapshot(db, project, source="rollback", label="回滚前存档", force=True)
    project.storyboard = dict(v.storyboard or {})
    db.commit()
    db.refresh(project)
    # 回滚后也留一个「已回滚到 vN」的节点，方便识别
    snap = snapshot(db, project, source="rollback",
                    label=f"已回滚到「{v.label or v.id[-6:]}」", force=True)
    return None, (snap.id if snap else v.id)
