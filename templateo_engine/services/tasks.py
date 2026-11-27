"""引擎命名任务注册表（开源版）—— 供 job_queue 跨进程序列化派发。

与商业版的差异：只注册引擎层任务（渲染 / 工作流节点 / 工程导出 / 画质增强），
不依赖 Web 路由层。payload 必须 JSON 可序列化。
"""
from __future__ import annotations

import datetime as dt
import shutil
import uuid

from templateo_engine.services.job_queue import register


@register("render.job")
def render_job(payload: dict) -> None:
    from templateo_engine.database import SessionLocal
    from templateo_engine.models import Project, RenderJob
    from templateo_engine.services import renderer

    db = SessionLocal()
    try:
        job = db.get(RenderJob, payload["job_id"])
        if not job:
            return
        job.status = "running"
        job.progress = 2
        job.message = "preparing"
        db.commit()

        def progress(pct: int, msg: str):
            job.progress = pct
            job.message = msg
            db.commit()

        paths = {k: tuple(v) for k, v in (payload.get("asset_paths") or {}).items()}
        result = renderer.render(payload.get("storyboard") or {}, paths,
                                 payload["out_name"],
                                 transitions=bool(payload.get("transitions", True)),
                                 on_progress=progress)
        if result.get("ok"):
            job.status = "done"
            job.progress = 100
            job.message = f"rendered {result.get('total_duration', 0)}s"
            job.output_url = f"/renders/{payload['out_name']}.mp4"
            job.output_name = f"{payload['out_name']}.mp4"
            job.log = (result.get("log") or "")[-4000:]
            project = db.get(Project, job.project_id)
            if project:
                project.output_url = job.output_url
                project.status = "rendered"
        else:
            job.status = "failed"
            job.message = result.get("error", "render failed")
            job.log = (result.get("log") or result.get("error") or "")[-4000:]
        job.finished_at = dt.datetime.now(dt.timezone.utc)
        db.commit()
    except Exception as exc:  # noqa: BLE001
        job = db.get(RenderJob, payload.get("job_id", ""))
        if job:
            job.status = "failed"
            job.message = f"render error: {exc}"
            job.finished_at = dt.datetime.now(dt.timezone.utc)
            db.commit()
    finally:
        db.close()


@register("workflow.auto_shots")
def workflow_auto_shots(payload: dict) -> None:
    from templateo_engine.services.workflow import _run_auto_shots
    _run_auto_shots(payload["job_id"], payload["project_id"],
                    payload["asset_id"], payload.get("params") or {})


@register("workflow.rough_cut")
def workflow_rough_cut(payload: dict) -> None:
    from templateo_engine.services.workflow import _run_rough_cut
    _run_rough_cut(payload["job_id"], payload["project_id"],
                   payload["asset_id"], payload.get("params") or {})


@register("workflow.qc")
def workflow_qc(payload: dict) -> None:
    from templateo_engine.services.workflow import _run_qc
    _run_qc(payload["job_id"], payload["project_id"], payload.get("params") or {})


@register("export.pr")
def export_pr(payload: dict) -> None:
    """FCPXML + EDL 工程包导出。"""
    from templateo_engine.config import DATA_DIR
    from templateo_engine.database import SessionLocal
    from templateo_engine.models import Project, WorkflowJob
    from templateo_engine.services import pr_export
    from templateo_engine.storage import path_of

    db = SessionLocal()
    try:
        job = db.get(WorkflowJob, payload["job_id"])
        project = db.get(Project, payload["project_id"])
        if not job or not project:
            return
        job.status = "running"
        job.progress = 10
        job.message = "exporting"
        db.commit()
        board = dict(project.storyboard or {})
        paths = {s["asset_id"]: path_of(_asset_stored(db, s["asset_id"]))
                 for s in board.get("shots", []) if s.get("asset_id")}
        out = pr_export.export(project.id, board, paths,
                               str(DATA_DIR / "exports"), audio_paths={})
        job.status = "done"
        job.progress = 100
        job.result = {"zip": out.get("zip_url") or out.get("zip_path"),
                      "tracks": out.get("tracks")}
        job.message = "exported"
        job.finished_at = dt.datetime.now(dt.timezone.utc)
        db.commit()
    except Exception as exc:  # noqa: BLE001
        job = db.get(WorkflowJob, payload.get("job_id", ""))
        if job:
            job.status = "failed"
            job.error = str(exc)
            job.message = f"export error: {exc}"[:300]
            job.finished_at = dt.datetime.now(dt.timezone.utc)
            db.commit()
    finally:
        db.close()


def _asset_stored(db, asset_id: str) -> str:
    from templateo_engine.models import Asset
    a = db.get(Asset, asset_id)
    return a.stored_name if a else ""


@register("enhance.run")
def enhance_run(payload: dict) -> None:
    """画质增强：stabilize → auto_color → reframe（color-fx / PyAutoFlip / libvidstab）。"""
    from templateo_engine.config import UPLOAD_DIR
    from templateo_engine.database import SessionLocal
    from templateo_engine.models import Asset, WorkflowJob
    from templateo_engine.services import ffmpeg as ff
    from templateo_engine.services import quality

    db = SessionLocal()
    try:
        job = db.get(WorkflowJob, payload["job_id"])
        if not job:
            return
        job.status = "running"
        job.progress = 5
        job.message = "enhancing"
        db.commit()
        out = UPLOAD_DIR / f"enh_{uuid.uuid4().hex}.mp4"
        res = quality.enhance(payload["src"], str(out),
                              ops=payload.get("ops"),
                              grade=payload.get("grade") or "auto",
                              target_ratio=payload.get("target_ratio") or "9:16")
        if not res.get("ok"):
            job.status = "failed"
            job.message = res.get("reason", "enhance failed")
            job.result = {"steps": res.get("steps") or []}
            job.finished_at = dt.datetime.now(dt.timezone.utc)
            db.commit()
            return
        info = ff.probe(str(out))
        stored = f"{uuid.uuid4().hex}.mp4"
        shutil.copyfile(out, UPLOAD_DIR / stored)
        out.unlink(missing_ok=True)
        asset = Asset(project_id=payload["project_id"], tenant_id=job.tenant_id,
                      kind="video", filename=f"enhanced_{payload.get('filename', '')[:36]}",
                      stored_name=stored, url=f"/media/{stored}",
                      duration=info.get("duration"), width=info.get("width"),
                      height=info.get("height"), origin="enhance")
        db.add(asset)
        job.status = "done"
        job.progress = 100
        job.message = "enhanced"
        job.finished_at = dt.datetime.now(dt.timezone.utc)
        db.commit()
        db.refresh(asset)
        job.result = {"asset_id": asset.id, "url": asset.url,
                      "steps": res.get("steps") or []}
        db.commit()
    except Exception as exc:  # noqa: BLE001
        job = db.get(WorkflowJob, payload.get("job_id", ""))
        if job:
            job.status = "failed"
            job.message = f"enhance error: {exc}"[:300]
            job.finished_at = dt.datetime.now(dt.timezone.utc)
            db.commit()
    finally:
        db.close()
