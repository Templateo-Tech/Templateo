"""数据回填与卡片数据迭代（P4）。

* 手动数据回填最小闭环：发布后把真实表现（播放/点赞/评论/收藏/转发/完播率/转化）
  手动录入 → 按项目/平台汇总 → 复盘对比（不做流量承诺，只做记录与统计）。
* 卡片使用数据驱动迭代：渲染时自动记录用到的风格/转场/特效/动效卡，
  与回填表现数据关联出「卡片效果榜」，用数据决定保留/淘汰哪些卡。
"""
from __future__ import annotations

import datetime as dt

from sqlalchemy import func
from sqlalchemy.orm import Session

from templateo_engine.models import CardUsage, MetricReport, Project

PLATFORMS = ["douyin", "xhs", "shipinhao", "bilibili", "other"]
PLATFORM_LABEL = {"douyin": "抖音", "xhs": "小红书", "shipinhao": "视频号",
                  "bilibili": "B站", "other": "其他"}

_INT_FIELDS = ("views", "likes", "comments", "collects", "shares", "conversions")


def _report_row(r: MetricReport) -> dict:
    return {
        "id": r.id, "project_id": r.project_id,
        "platform": r.platform,
        "platform_label": PLATFORM_LABEL.get(r.platform, r.platform),
        "published_at": r.published_at.isoformat() if r.published_at else None,
        **{k: getattr(r, k) for k in _INT_FIELDS},
        "finish_rate": r.finish_rate,
        "note": r.note or "",
        "created_at": r.created_at.isoformat(),
    }


# --------------------------------------------------------------------------- #
# 回填 CRUD
# --------------------------------------------------------------------------- #
def add_report(db: Session, project: Project, payload: dict) -> dict:
    platform = str(payload.get("platform") or "douyin")
    if platform not in PLATFORMS:
        return {"ok": False, "reason": f"平台只支持 {PLATFORMS}"}
    row = MetricReport(project_id=project.id, tenant_id=project.tenant_id,
                       platform=platform)
    for k in _INT_FIELDS:
        try:
            v = int(payload.get(k) or 0)
        except (TypeError, ValueError):
            return {"ok": False, "reason": f"{k} 必须是整数"}
        if v < 0 or v > 10_000_000_000:
            return {"ok": False, "reason": f"{k} 数值异常"}
        setattr(row, k, v)
    fr = payload.get("finish_rate")
    if fr not in (None, ""):
        try:
            fr = float(fr)
        except (TypeError, ValueError):
            return {"ok": False, "reason": "finish_rate 必须是数字"}
        if not 0 <= fr <= 100:
            return {"ok": False, "reason": "finish_rate 取值 0~100"}
        row.finish_rate = fr
    pub = payload.get("published_at")
    if pub:
        try:
            row.published_at = dt.datetime.fromisoformat(str(pub).replace("Z", "+00:00"))
        except ValueError:
            return {"ok": False, "reason": "published_at 需为 ISO 日期"}
    row.note = str(payload.get("note") or "")[:300]

    db.add(row)
    db.commit()
    db.refresh(row)
    return {"ok": True, "report": _report_row(row)}


def delete_report(db: Session, report_id: str) -> dict:
    row = db.get(MetricReport, report_id)
    if not row:
        return {"ok": False, "reason": "记录不存在"}
    db.delete(row)
    db.commit()
    return {"ok": True}


def _summary(rows: list[MetricReport]) -> dict:
    if not rows:
        return {"count": 0}
    views = sum(r.views for r in rows)
    likes = sum(r.likes for r in rows)
    comments = sum(r.comments for r in rows)
    collects = sum(r.collects for r in rows)
    shares = sum(r.shares for r in rows)
    conversions = sum(r.conversions for r in rows)
    frs = [r.finish_rate for r in rows if r.finish_rate is not None]
    return {
        "count": len(rows),
        "views": views,
        "likes": likes,
        "comments": comments,
        "collects": collects,
        "shares": shares,
        "conversions": conversions,
        "like_rate": round(likes / views * 100, 2) if views else None,      # %
        "comment_rate": round(comments / views * 100, 2) if views else None,
        "avg_finish_rate": round(sum(frs) / len(frs), 1) if frs else None,
    }


def list_reports(db: Session, project_id: str) -> dict:
    rows = (db.query(MetricReport)
            .filter(MetricReport.project_id == project_id)
            .order_by(MetricReport.created_at.desc()).all())
    by_plat: dict[str, dict] = {}
    for r in rows:
        by_plat.setdefault(r.platform, []).append(r)
    return {
        "reports": [_report_row(r) for r in rows],
        "summary": _summary(rows),
        "by_platform": {PLATFORM_LABEL.get(p, p): _summary(rs)
                        for p, rs in by_plat.items()},
    }


def overview(db: Session, tenant_id: str | None) -> dict:
    """工作区概览：平台汇总 + 表现最好的项目 Top5。"""
    q = db.query(MetricReport)
    if tenant_id:
        q = q.filter(MetricReport.tenant_id == tenant_id)
    rows = q.all()
    by_plat: dict[str, list[MetricReport]] = {}
    by_proj: dict[str, list[MetricReport]] = {}
    for r in rows:
        by_plat.setdefault(r.platform, []).append(r)
        by_proj.setdefault(r.project_id, []).append(r)
    top = sorted(by_proj.items(),
                 key=lambda kv: sum(x.views for x in kv[1]), reverse=True)[:5]
    top_rows = []
    for pid, rs in top:
        p = db.get(Project, pid)
        top_rows.append({"project_id": pid,
                         "title": (p.title if p else "（已删除）")[:30],
                         **_summary(rs)})
    return {
        "total": _summary(rows),
        "by_platform": {PLATFORM_LABEL.get(p, p): _summary(rs)
                        for p, rs in by_plat.items()},
        "top_projects": top_rows,
    }


# --------------------------------------------------------------------------- #
# 卡片使用记录 + 效果榜
# --------------------------------------------------------------------------- #
def extract_cards(board: dict) -> list[tuple[str, str]]:
    """从分镜板提取本次用到的「卡片」清单：(card_type, card_id)。"""
    out: list[tuple[str, str]] = []
    style = board.get("style") or {}
    if style.get("recipe"):
        out.append(("style", str(style["recipe"])))
    for k in ("grade", "rhythm", "transition", "mood"):
        if style.get(k) and style.get(k) not in ("auto", "default", "none"):
            out.append(("style", f"{k}:{style[k]}"))
    seen = set()
    for s in board.get("shots") or []:
        tr = s.get("transition")
        tid = tr.get("type") if isinstance(tr, dict) else str(tr or "fade")
        if tid and tid != "cut":
            out.append(("transition", tid))
        mods = (tr.get("modifiers") or []) if isinstance(tr, dict) else []
        for m in mods:
            out.append(("modifier", m))
    for m in (style.get("film") or []) if isinstance(style.get("film"), list) else []:
        out.append(("film_effect", str(m)))
    for c in (board.get("cards") or []):
        if isinstance(c, dict) and c.get("template"):
            out.append(("motion_card", str(c["template"])))
    dedup = []
    for t in out:
        if t not in seen:
            seen.add(t)
            dedup.append(t)
    return dedup


def record_card_usage(db: Session, project: Project, board: dict) -> int:
    """渲染时调用：清旧记新（同一项目只留最近一次渲染的卡片集）。"""
    db.query(CardUsage).filter(CardUsage.project_id == project.id).delete()
    cards = extract_cards(board)
    for ctype, cid in cards:
        db.add(CardUsage(project_id=project.id, tenant_id=project.tenant_id,
                         card_type=ctype, card_id=cid[:64]))
    db.commit()
    return len(cards)


def card_stats(db: Session, tenant_id: str | None) -> list[dict]:
    """卡片效果榜：使用次数 + 关联作品的平均表现（数据驱动迭代依据）。"""
    q = db.query(CardUsage)
    if tenant_id:
        q = q.filter(CardUsage.tenant_id == tenant_id)
    usages = q.all()
    # project → metrics 汇总（一次取全量再本地聚合）
    mq = db.query(MetricReport)
    if tenant_id:
        mq = mq.filter(MetricReport.tenant_id == tenant_id)
    metrics = mq.all()
    by_proj: dict[str, list[MetricReport]] = {}
    for m in metrics:
        by_proj.setdefault(m.project_id, []).append(m)

    agg: dict[tuple[str, str], dict] = {}
    for u in usages:
        key = (u.card_type, u.card_id)
        a = agg.setdefault(key, {"projects": set(), "views": [], "like": [], "finish": []})
        a["projects"].add(u.project_id)
        rs = by_proj.get(u.project_id)
        if rs:
            v = sum(x.views for x in rs)
            lk = sum(x.likes for x in rs)
            frs = [x.finish_rate for x in rs if x.finish_rate is not None]
            a["views"].append(v)
            a["like"].append(lk / v * 100 if v else 0.0)
            if frs:
                a["finish"].append(sum(frs) / len(frs))

    def _avg(xs):
        return round(sum(xs) / len(xs), 1) if xs else None

    out = []
    for (ctype, cid), a in agg.items():
        out.append({
            "card_type": ctype, "card_id": cid,
            "usage_count": len(a["projects"]),
            "avg_views": _avg(a["views"]),
            "avg_like_rate": _avg(a["like"]),
            "avg_finish_rate": _avg(a["finish"]),
            "measured": bool(a["views"]),   # 是否已有关联表现数据
        })
    out.sort(key=lambda x: (x["measured"], x["avg_views"] or 0), reverse=True)
    return out
