"""Templateo Engine API —— 可自托管的「AI 剪辑 API 封装」。

定位：给 MCN / 开发者集成用的引擎接口。**不带鉴权/计费**（那部分在商业版），
默认只监听内网；对外暴露时请自行套网关鉴权（见 docs/DEPLOY.md）。

启动：
    uvicorn templateo_engine.api:app --host 0.0.0.0 --port 8080
"""
from __future__ import annotations

import shutil
import uuid
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from templateo_engine import __version__
from templateo_engine.database import get_db, init_db
from templateo_engine.models import Asset, Project, RenderJob, WorkflowJob

app = FastAPI(title="Templateo Engine", version=__version__,
              description="真人出镜短视频 AI 剪辑引擎（Apache-2.0 开源核心）")


@app.on_event("startup")
def _startup() -> None:
    init_db()
    from templateo_engine.services import tasks  # noqa: F401  注册命名任务


# --------------------------------------------------------------------------- #
# 健康与能力探测
# --------------------------------------------------------------------------- #
@app.get("/health")
def health():
    from templateo_engine.services import ffmpeg as ff
    from templateo_engine.services import job_queue, quality
    out = {"engine": __version__, "ffmpeg": ff.version(),
           "queue": job_queue.status(), "quality": quality.status()}
    try:
        from templateo_engine.services import llm
        out["llm"] = llm.gateway_state()
    except Exception:  # noqa: BLE001
        out["llm"] = {"configured": False}
    return out


@app.get("/skills")
def skills():
    """列出已加载的 Skill 技能包（插件协议，见 docs/SKILL_SPEC.md）。"""
    from templateo_engine.services import skill_loader
    return {"packs": skill_loader.all_packs()}


# --------------------------------------------------------------------------- #
# 项目 / 分镜（时间线逻辑）
# --------------------------------------------------------------------------- #
class ProjectCreate(BaseModel):
    title: str = "未命名项目"
    brief: str = ""
    ratio: str = "9:16"
    width: int = 1080
    height: int = 1920
    fps: int = 25
    tenant_id: str | None = None


@app.post("/projects")
def create_project(payload: ProjectCreate, db: Session = Depends(get_db)):
    p = Project(title=payload.title, brief=payload.brief, ratio=payload.ratio,
                width=payload.width, height=payload.height, fps=payload.fps,
                tenant_id=payload.tenant_id)
    db.add(p)
    db.commit()
    db.refresh(p)
    return {"id": p.id, "title": p.title, "status": p.status}


@app.get("/projects/{pid}")
def get_project(pid: str, db: Session = Depends(get_db)):
    p = db.get(Project, pid)
    if not p:
        raise HTTPException(404, "project not found")
    return {"id": p.id, "title": p.title, "status": p.status,
            "storyboard": p.storyboard or {}, "output_url": p.output_url,
            "ratio": p.ratio, "width": p.width, "height": p.height, "fps": p.fps}


@app.put("/projects/{pid}/storyboard")
def save_storyboard(pid: str, board: dict, db: Session = Depends(get_db)):
    p = db.get(Project, pid)
    if not p:
        raise HTTPException(404, "project not found")
    from templateo_engine.services import effects, versions
    versions.snapshot(db, p, source="auto", label="api-save")
    board["style"] = effects.normalize_style(board.get("style"))
    p.storyboard = board
    db.commit()
    return {"ok": True}


@app.post("/projects/{pid}/storyboard")
def generate_storyboard(pid: str, payload: dict | None = None,
                        db: Session = Depends(get_db)):
    """规则化分镜：从项目素材自动生成时间线（零 LLM 依赖）。"""
    p = db.get(Project, pid)
    if not p:
        raise HTTPException(404, "project not found")
    from templateo_engine.services import storyboard as sb
    from templateo_engine.storage import path_of
    assets = db.query(Asset).filter(Asset.project_id == p.id).all()
    visual = [(a, path_of(a.stored_name)) for a in assets if a.kind in ("video", "image")]
    audios = [(a, path_of(a.stored_name)) for a in assets if a.kind in ("audio", "video")]
    board = sb.rule_storyboard(p, visual, audios, None,
                               style=(payload or {}).get("style"))
    p.storyboard = board
    db.commit()
    return {"ok": True, "shots": len(board.get("shots") or [])}


# --------------------------------------------------------------------------- #
# 渲染（FFmpeg 调度）
# --------------------------------------------------------------------------- #
@app.post("/projects/{pid}/render")
def start_render(pid: str, payload: dict | None = None,
                 db: Session = Depends(get_db)):
    p = db.get(Project, pid)
    if not p:
        raise HTTPException(404, "project not found")
    board = dict(p.storyboard or {})
    if not board.get("shots"):
        raise HTTPException(400, "storyboard empty")
    from templateo_engine.storage import path_of
    ids = {s["asset_id"] for s in board.get("shots", []) if s.get("asset_id")}
    asset_paths = {}
    for a in db.query(Asset).filter(Asset.id.in_(ids)).all() if ids else []:
        asset_paths[a.id] = (path_of(a.stored_name), a.kind)
    missing = ids - set(asset_paths)
    if missing:
        raise HTTPException(400, f"assets missing: {sorted(missing)[:5]}")

    out_name = f"{p.id}_{uuid.uuid4().hex[:6]}"
    job = RenderJob(project_id=p.id, status="queued", message="queued")
    db.add(job)
    db.commit()
    db.refresh(job)
    from templateo_engine.services import job_queue
    job_queue.enqueue("render", "render.job", {
        "job_id": job.id, "storyboard": board, "asset_paths": asset_paths,
        "out_name": out_name, "transitions": bool((payload or {}).get("transitions", True))})
    return {"job_id": job.id}


@app.get("/render/{job_id}")
def render_job(job_id: str, db: Session = Depends(get_db)):
    j = db.get(RenderJob, job_id)
    if not j:
        raise HTTPException(404, "job not found")
    return {"id": j.id, "status": j.status, "progress": j.progress,
            "message": j.message, "output_url": j.output_url, "log": j.log}


# --------------------------------------------------------------------------- #
# 素材（集成方上传到引擎）
# --------------------------------------------------------------------------- #
@app.post("/projects/{pid}/assets")
async def upload_asset(pid: str, file: bytes, filename: str,
                       db: Session = Depends(get_db)):
    """简化上传：multipart 请用 /assets/upload 的商业版；引擎版直接收 bytes 场景少见，
    这里提供路径导入更常用：见 POST /projects/{pid}/assets/import。"""
    raise HTTPException(410, "use /projects/{pid}/assets/import")


class ImportReq(BaseModel):
    path: str
    kind: str = "video"
    filename: str = ""


@app.post("/projects/{pid}/assets/import")
def import_asset(pid: str, payload: ImportReq, db: Session = Depends(get_db)):
    """把本机/共享存储上的媒体文件登记为项目素材（服务器集成主路径）。"""
    p = db.get(Project, pid)
    if not p:
        raise HTTPException(404, "project not found")
    src = Path(payload.path)
    if not src.exists() or not src.is_file():
        raise HTTPException(404, "file not found")
    if src.suffix.lower() not in ({".jpg", ".jpeg", ".png", ".webp", ".bmp"} |
                                  {".mp3", ".wav", ".m4a", ".aac", ".flac"} |
                                  {".mp4", ".mov", ".m4v", ".webm"}):
        raise HTTPException(400, "unsupported media type")
    from templateo_engine.config import UPLOAD_DIR
    from templateo_engine.services import ffmpeg as ff
    stored = f"{uuid.uuid4().hex}{src.suffix.lower()}"
    shutil.copyfile(src, UPLOAD_DIR / stored)
    info = ff.probe(str(UPLOAD_DIR / stored))
    kind = payload.kind if payload.kind in ("video", "image", "audio") else "video"
    a = Asset(project_id=p.id, tenant_id=p.tenant_id, kind=kind,
              filename=payload.filename or src.name, stored_name=stored,
              url=f"/media/{stored}", duration=info.get("duration"),
              width=info.get("width"), height=info.get("height"))
    db.add(a)
    db.commit()
    db.refresh(a)
    return {"id": a.id, "url": a.url, "duration": a.duration}


@app.get("/media/{name}")
def media(name: str):
    """引擎媒体文件（自托管场景默认内网使用；对外请套鉴权）。"""
    from templateo_engine.config import UPLOAD_DIR
    f = UPLOAD_DIR / Path(name).name
    if not f.exists():
        raise HTTPException(404, "not found")
    return FileResponse(f)


# --------------------------------------------------------------------------- #
# Agent 工序（插件与 Agent 协议，见 docs/AGENT_PROTOCOL.md）
# --------------------------------------------------------------------------- #
@app.post("/agent/consult")
def agent_consult(payload: dict, db: Session = Depends(get_db)):
    """单 Agent 咨询（非流式）。返回 {reply, actions}，actions 为可执行动作卡。"""
    from templateo_engine.services import agents
    agent_id = str(payload.get("agent_id") or "aria")
    res = agents.consult(db, agent_id, str(payload.get("message") or ""),
                         context=payload.get("context"))
    return res


@app.post("/agent/orchestrate")
def agent_orchestrate(payload: dict, db: Session = Depends(get_db)):
    """多 Agent 流水线（非流式聚合）：会诊 → 分工 → 评审。"""
    from templateo_engine.services import agents
    events = list(agents.orchestrate_stream(
        db, str(payload.get("message") or ""),
        context=payload.get("context"), phase=str(payload.get("phase") or "full")))
    return {"events": len(events),
            "stages": [e for e in events if e.get("type") == "stage_done"],
            "verdict": next((e.get("verdict") for e in events
                             if e.get("type") == "verdict"), None)}


# --------------------------------------------------------------------------- #
# 时间线版本
# --------------------------------------------------------------------------- #
@app.get("/projects/{pid}/versions")
def list_versions(pid: str, db: Session = Depends(get_db)):
    p = db.get(Project, pid)
    if not p:
        raise HTTPException(404, "project not found")
    from templateo_engine.services import versions
    return {"versions": versions.list_versions(db, p)}


@app.post("/projects/{pid}/versions/{vid}/rollback")
def rollback(pid: str, vid: str, db: Session = Depends(get_db)):
    p = db.get(Project, pid)
    if not p:
        raise HTTPException(404, "project not found")
    from templateo_engine.services import versions
    res = versions.rollback(db, p, vid)
    if not res.get("ok"):
        raise HTTPException(400, res.get("reason"))
    return res
