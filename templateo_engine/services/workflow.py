"""节点式创作流水线（借鉴 FireRed-OpenStoryline 的 node workflow，Apache-2.0）。
每个节点做一件可验证的事，结果写回项目分镜（``board["analysis"]`` 等）；
因此节点是 *可单独重跑、可审计* 的 —— 这是一句话改片之外，
专业用户真正需要的东西：看得见每一步干了什么。
节点清单
--------
    analyze_media  素材技术分析（清晰度/曝光/运动/响度/黑帧）
    auto_shots     长视频自动切分镜（ffmpeg 场景切点 -> 真切片素材）
    beats          节拍检测（能量突变 -> 节拍网格）
    rough_cut      口播粗剪（ASR 去废词/去重复，或静音兜底）
    plan           按节拍重排分镜（卡点）
    qc             成片质检
"""
from __future__ import annotations

import datetime as dt
from datetime import timezone
import shutil
import uuid
from pathlib import Path

from sqlalchemy.orm import Session

from templateo_engine.config import UPLOAD_DIR
from templateo_engine.database import SessionLocal
from templateo_engine.models import Asset, Project, WorkflowJob
from templateo_engine.services import analyze, asr, qc, roughcut, subtitles as subs
from templateo_engine.services import ffmpeg as ff
from templateo_engine.services import job_queue
from templateo_engine.storage import path_of

STEPS: list[dict] = [
    {"id": "analyze_media", "label": "素材分析", "async": False,
     "desc": "检测每个素材的清晰度 / 曝光 / 运动量 / 响度 / 黑帧，给出可用度评分"},
    {"id": "auto_shots", "label": "视频自动分镜", "async": True,
     "desc": "用 ffmpeg 场景检测找出真实切点，把长视频切成可直接排进分镜的片段"},
    {"id": "beats", "label": "节拍检测", "async": False,
     "desc": "从 BGM 的能量突变里提取节拍网格，供卡点剪辑使用"},
    {"id": "rough_cut", "label": "口播粗剪", "async": True,
     "desc": "识别口播 -> 删语气词/重复/长停顿，输出精简素材"},
    {"id": "plan", "label": "卡点重排", "async": False,
     "desc": "按节拍网格重新分配镜头时长（需要先做节拍检测）"},
    {"id": "qc", "label": "成片质检", "async": True,
     "desc": "黑帧 / 冻结 / 响度 / 字幕时间轴 / 素材完整性检查"},
]
STEP_MAP = {s["id"]: s for s in STEPS}


# --------------------------------------------------------------------------- #
# state helpers
# --------------------------------------------------------------------------- #
def board_of(project: Project) -> dict:
    return dict(project.storyboard or {})


def _stamp(project: Project, db: Session, step: str, status: str,
           summary: str, meta: dict | None = None) -> None:
    board = board_of(project)
    wf = dict(board.get("workflow") or {})
    wf[step] = {
        "status": status,
        "at": dt.datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "summary": summary,
        "meta": meta or {},
    }
    board["workflow"] = wf
    project.storyboard = board
    db.commit()


def state(project: Project) -> list[dict]:
    board = board_of(project)
    wf = board.get("workflow") or {}
    out = []
    for s in STEPS:
        rec = wf.get(s["id"]) or {}
        out.append({**s, "status": rec.get("status") or "idle",
                    "at": rec.get("at"), "summary": rec.get("summary") or "",
                    "meta": rec.get("meta") or {}})
    return out


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _visual_assets(db: Session, project: Project) -> list[Asset]:
    return (db.query(Asset).filter(Asset.project_id == project.id,
                                   Asset.kind.in_(["image", "video"]))
            .order_by(Asset.created_at.asc()).all())


def _audio_assets(db: Session, project: Project) -> list[Asset]:
    return (db.query(Asset).filter(Asset.project_id == project.id,
                                   Asset.kind.in_(["audio", "video"]))
            .order_by(Asset.created_at.asc()).all())


def _pick_music(db: Session, project: Project) -> Asset | None:
    """优先用分镜里选的配乐，其次文件名像音乐的音频，最后是有音轨的素材。
    视频素材自带音轨时也可以用来找节拍（口播/现场收音都有节奏线索）。"""
    board = board_of(project)
    mid = (board.get("music") or {}).get("asset_id")
    if mid:
        a = db.get(Asset, mid)
        if a:
            return a

    assets = (db.query(Asset)
              .filter(Asset.project_id == project.id,
                      Asset.kind.in_(["audio", "video"]))
              .order_by(Asset.created_at.asc()).all())
    audios = [a for a in assets if a.kind == "audio"]
    named = [a for a in audios if "music" in (a.filename or "").lower()
             or "bgm" in (a.filename or "").lower()]
    if named:
        return named[0]
    if audios:
        return audios[0]
    return assets[0] if assets else None


def _new_asset_from_file(db: Session, project: Project, path: str, filename: str,
                         kind: str = "video", origin: str = "auto") -> Asset:
    stored = f"{uuid.uuid4().hex}{Path(path).suffix or '.mp4'}"
    shutil.copyfile(path, UPLOAD_DIR / stored)
    info = ff.probe(path)
    asset = Asset(project_id=project.id, tenant_id=project.tenant_id, kind=kind,
                  filename=filename[:300], stored_name=stored,
                  url=f"/media/{stored}", duration=info.get("duration"),
                  width=info.get("width"), height=info.get("height"), origin=origin)
    db.add(asset)
    db.commit()
    db.refresh(asset)
    return asset


# --------------------------------------------------------------------------- #
# step: analyze_media
# --------------------------------------------------------------------------- #
def run_analyze(db: Session, project: Project, params: dict) -> dict:
    assets = _visual_assets(db, project)
    if not assets:
        return {"ok": False, "error": "还没有画面素材"}

    board = board_of(project)
    analysis = dict(board.get("analysis") or {})
    rows = []
    for a in assets:
        try:
            m = analyze.clip_metrics(path_of(a.stored_name), a.kind)
        except Exception as exc:  # noqa: BLE001
            rows.append({"asset_id": a.id, "filename": a.filename,
                         "error": str(exc)})
            continue
        scored = analyze.technical_score(m)
        entry = {
            "asset_id": a.id, "filename": a.filename, "kind": a.kind,
            "duration": m.get("duration"), "width": m.get("width"),
            "height": m.get("height"), "fps": m.get("fps"),
            "brightness": m.get("brightness"), "contrast": m.get("contrast"),
            "sharpness": m.get("sharpness"), "motion": m.get("motion"),
            "defects": m.get("defects"), "loudness": m.get("loudness"),
            "score": scored["score"], "parts": scored["parts"],
        }
        analysis[a.id] = entry
        rows.append(entry)

    board["analysis"] = analysis
    project.storyboard = board
    db.commit()

    rows_ok = [r for r in rows if "score" in r]
    rows_ok.sort(key=lambda r: r["score"], reverse=True)
    good = [r for r in rows_ok if r["score"] >= 70]
    low = [r for r in rows_ok if r["score"] < 50]
    summary = f"分析了 {len(rows_ok)} 个素材，{len(good)} 个评分 >= 70"
    if low:
        summary += f"（{len(low)} 个建议替换（清晰度/曝光/黑帧问题））"
    _stamp(project, db, "analyze_media", "done", summary,
           {"count": len(rows_ok), "good": len(good), "low": len(low)})
    return {"ok": True, "summary": summary, "items": rows_ok,
            "suggested_order": [r["asset_id"] for r in rows_ok]}


# --------------------------------------------------------------------------- #
# step: auto_shots （异步）
# --------------------------------------------------------------------------- #
def _run_auto_shots(job_id: str, project_id: str, asset_id: str, params: dict) -> None:
    db = SessionLocal()
    try:
        job = db.get(WorkflowJob, job_id)
        project = db.get(Project, project_id)
        if not job or not project:
            return
        asset = db.get(Asset, asset_id)
        if not asset:
            raise RuntimeError("素材不存在")

        def progress(pct: int, msg: str):
            job.progress = max(0, min(99, pct))
            job.message = msg
            db.commit()

        job.status = "running"
        job.progress = 5
        job.message = "检测场景切点"
        db.commit()

        threshold = float(params.get("threshold") or 12.0)
        min_dur = float(params.get("min_duration") or 0.8)
        max_dur = float(params.get("max_duration") or 8.0)
        limit = int(params.get("limit") or 40)
        rebuild = bool(params.get("rebuild_storyboard", True))
        width = int(params.get("width") or project.width or 1080)
        height = int(params.get("height") or project.height or 1920)
        fps = int(params.get("fps") or project.fps or 25)

        det = analyze.detect_scene_cuts(path_of(asset.stored_name), threshold)
        segs = analyze.segments_from_cuts(det["duration"], det["cuts"],
                                         min_dur=min_dur, max_dur=max_dur)
        if not segs:
            raise RuntimeError("没有检测到有效场景（可能是单镜头长片或纯色画面）")
        segs = segs[:limit]

        work = Path(path_of(asset.stored_name)).parent / f"split_{job_id}"
        work.mkdir(parents=True, exist_ok=True)
        created: list[dict] = []
        try:
            for i, s in enumerate(segs):
                progress(10 + int(80 * (i + 1) / len(segs)),
                         f"切分片段 {i + 1}/{len(segs)}")
                dest = work / f"seg{i:03d}.mp4"
                if not analyze.cut_segment(path_of(asset.stored_name),
                                          s["start"], s["end"], dest,
                                          width=width, height=height, fps=fps):
                    continue
                a = _new_asset_from_file(
                    db, project, str(dest),
                    f"{Path(asset.filename).stem}_段{i + 1:02d}.mp4",
                    kind="video", origin="autoshots")
                created.append({"asset_id": a.id, "url": a.url,
                                "start": s["start"], "end": s["end"],
                                "duration": s["duration"]})
        finally:
            shutil.rmtree(work, ignore_errors=True)

        if not created:
            raise RuntimeError("片段切分全部失败")

        board = board_of(project)
        board["scene_split"] = {
            "source_asset_id": asset.id,
            "cuts": det["cuts"][:200],
            "segments": created,
            "threshold": threshold,
        }
        if rebuild:
            board["shots"] = [{
                "id": f"sh_{i + 1}", "type": "broll", "asset_id": c["asset_id"],
                "duration": round(min(8.0, max(1.2, c["duration"])), 2),
                "motion": "static", "transition": "fade", "text": "",
            } for i, c in enumerate(created)]
            project.status = "storyboard"
        project.storyboard = board
        db.commit()

        job.status = "done"
        job.progress = 100
        job.message = f"切出 {len(created)} 个片段" + ("，分镜已重建" if rebuild else "")
        job.result = {"created": created, "cuts": len(det["cuts"]),
                      "duration": det["duration"], "rebuild": rebuild}
        job.finished_at = dt.datetime.now(timezone.utc)
        db.commit()
        _stamp(project, db, "auto_shots", "done", job.message,
               {"segments": len(created), "cuts": len(det["cuts"])})
    except Exception as exc:  # noqa: BLE001
        job = db.get(WorkflowJob, job_id)
        if job:
            job.status = "failed"
            job.error = str(exc)
            job.message = str(exc)[:300]
            job.finished_at = dt.datetime.now(timezone.utc)
            db.commit()
        project = db.get(Project, project_id)
        if project:
            _stamp(project, db, "auto_shots", "failed", str(exc)[:200])
    finally:
        db.close()


# --------------------------------------------------------------------------- #
# step: beats
# --------------------------------------------------------------------------- #
def run_beats(db: Session, project: Project, params: dict) -> dict:
    asset_id = params.get("asset_id")
    asset = db.get(Asset, asset_id) if asset_id else _pick_music(db, project)
    if not asset:
        return {"ok": False, "error": "请先上传一段音乐（或指定 asset_id）"}

    result = analyze.detect_beats(path_of(asset.stored_name),
                                  sensitivity=float(params.get("sensitivity") or 1.25))
    if not result.get("beats"):
        return {"ok": False,
                "error": "没有检测到稳定的节拍（可能是纯人声/无节奏内容）",
                "detail": result}

    board = board_of(project)
    board["beats"] = result["beats"]
    board["beat_meta"] = {k: result.get(k) for k in
                          ("bpm", "beat_interval", "confidence", "source", "note")}
    board["beat_asset_id"] = asset.id
    project.storyboard = board
    db.commit()

    summary = (f"{result['bpm']} BPM · {len(result['beats'])} 个节拍点 路 "
               f"置信度 {result['confidence']}")
    _stamp(project, db, "beats", "done", summary,
           {"bpm": result["bpm"], "beats": len(result["beats"])})
    return {"ok": True, "summary": summary,
            "bpm": result["bpm"], "beats": result["beats"][:400],
            "confidence": result["confidence"], "note": result.get("note")}


# --------------------------------------------------------------------------- #
# step: rough_cut （异步）
# --------------------------------------------------------------------------- #
def _run_rough_cut(job_id: str, project_id: str, asset_id: str, params: dict) -> None:
    db = SessionLocal()
    try:
        job = db.get(WorkflowJob, job_id)
        project = db.get(Project, project_id)
        if not job or not project:
            return
        asset = db.get(Asset, asset_id)
        if not asset:
            raise RuntimeError("素材不存在")

        def progress(pct: int, msg: str):
            job.progress = max(0, min(99, pct))
            job.message = msg
            db.commit()

        job.status = "running"
        job.progress = 3
        job.message = "准备音频"
        db.commit()

        src = path_of(asset.stored_name)
        info = analyze.probe(src)
        total = info["duration"] or 0.0
        use_asr = bool(params.get("use_asr", True))
        plan = None
        engine = None

        if use_asr:
            progress(8, "语音识别（FireRedASR）")
            res = asr.transcribe(db, src,
                                 on_progress=lambda p, m: progress(max(8, p), m))
            if res.get("ok"):
                engine = res.get("engine")
                segs = subs.normalize_segments(res["segments"], total or None)
                plan = roughcut.plan(
                    segs, total,
                    drop_fillers=bool(params.get("drop_fillers", True)),
                    drop_repeats=bool(params.get("drop_repeats", True)),
                    padding=float(params.get("padding") or 0.06))
            else:
                plan = None
                job.message = "ASR 不可用，改用静音切分兜底"

        if plan is None:
            progress(30, "静音切分（兜底）")
            wav = asr.to_wav16k(src)
            regions = asr.speech_regions(wav)
            plan = roughcut.plan_from_silence(regions, total)

        if not plan["keep"]:
            raise RuntimeError("分析后没有可保留的片段（可能整段都是静音）")

        progress(70, "按保留区间剪辑")
        work = Path(path_of(asset.stored_name)).parent / f"rough_{job_id}"
        work.mkdir(parents=True, exist_ok=True)
        dest = work / "roughcut.mp4"
        try:
            ok, log = roughcut.apply(src, plan["keep"], dest,
                                     has_audio=info.get("has_audio", True))
            if not ok:
                raise RuntimeError(f"粗剪失败: {log[-300:]}")
            progress(88, "导入新素材")
            new_asset = _new_asset_from_file(
                db, project, str(dest),
                f"{Path(asset.filename).stem}_粗剪.mp4",
                kind="video", origin="roughcut")
        finally:
            shutil.rmtree(work, ignore_errors=True)

        board = board_of(project)
        board["roughcut"] = {
            "source_asset_id": asset.id,
            "result_asset_id": new_asset.id,
            "engine": engine,
            "mode": plan["mode"],
            "total": plan["total"],
            "kept_seconds": plan["kept_seconds"],
            "saved_seconds": plan["saved_seconds"],
            "dropped": plan["dropped"][:80],
            "keep": plan["keep"][:200],
        }
        project.storyboard = board
        db.commit()

        summary = (f"节省 {plan['saved_seconds']}s（保留 {plan['kept_seconds']}s / "
                   f"原 {plan['total']}s）")
        job.status = "done"
        job.progress = 100
        job.message = summary
        job.result = {"asset_id": new_asset.id, "url": new_asset.url,
                      **{k: plan[k] for k in ("mode", "total", "kept_seconds",
                                              "saved_seconds", "kept_ratio", "note")},
                      "dropped": plan["dropped"][:80]}
        job.finished_at = dt.datetime.now(timezone.utc)
        db.commit()
        _stamp(project, db, "rough_cut", "done", summary,
               {"asset_id": new_asset.id, "mode": plan["mode"]})
    except Exception as exc:  # noqa: BLE001
        job = db.get(WorkflowJob, job_id)
        if job:
            job.status = "failed"
            job.error = str(exc)
            job.message = str(exc)[:300]
            job.finished_at = dt.datetime.now(timezone.utc)
            db.commit()
        project = db.get(Project, project_id)
        if project:
            _stamp(project, db, "rough_cut", "failed", str(exc)[:200])
    finally:
        db.close()


# --------------------------------------------------------------------------- #
# step: plan（卡点重排）
# --------------------------------------------------------------------------- #
def run_plan(db: Session, project: Project, params: dict) -> dict:
    from templateo_engine.services import effects
    from templateo_engine.services import storyboard as sb

    board = board_of(project)
    if not board.get("shots"):
        return {"ok": False, "error": "分镜为空，请先生成分镜（或先做视频自动分镜）"}
    if not board.get("beats"):
        return {"ok": False, "error": "请先做节拍检测，再卡点重排"}

    style = dict(board.get("style") or {})
    style["rhythm"] = "beat_sync"
    if params.get("beats_per_shot"):
        style["beats_per_shot"] = int(params["beats_per_shot"])
    res = sb.apply_style(board, style, retime=True)
    board = res["board"]
    project.storyboard = board
    db.commit()

    total = sum(float(s.get("duration") or 0) for s in board.get("shots") or [])
    meta = board.get("beat_meta") or {}
    summary = (f"按 {meta.get('bpm')} BPM 卡点重排 {len(board['shots'])} 个镜头，"
               f"总时长 {round(total, 1)}s")
    _stamp(project, db, "plan", "done", summary,
           {"bpm": meta.get("bpm"), "shots": len(board["shots"]),
            "total": round(total, 2)})
    return {"ok": True, "summary": summary, "style": res["style"],
            "durations": [s.get("duration") for s in board["shots"]]}


# --------------------------------------------------------------------------- #
# step: qc （异步）
# --------------------------------------------------------------------------- #
def _run_qc(job_id: str, project_id: str, params: dict) -> None:
    db = SessionLocal()
    try:
        job = db.get(WorkflowJob, job_id)
        project = db.get(Project, project_id)
        if not job or not project:
            return
        job.status = "running"
        job.progress = 10
        job.message = "读取成片"
        db.commit()

        video = params.get("video_path")
        if not video:
            url = project.output_url or ""
            if not url:
                raise RuntimeError("还没有成片，请先渲染")
            from templateo_engine.config import RENDER_DIR

            video = str(RENDER_DIR / url.split("/")[-1])

        job.progress = 30
        job.message = "检测黑帧 / 冻结"
        db.commit()
        result = qc.check_render(video, board_of(project))

        board = board_of(project)
        board["qc"] = {k: result.get(k) for k in ("score", "level", "summary",
                                                 "issues", "duration")}
        project.storyboard = board
        db.commit()

        job.status = "done" if result.get("ok") else "failed"
        job.progress = 100
        job.message = result.get("summary") or "质检完成"
        job.result = result
        job.finished_at = dt.datetime.now(timezone.utc)
        db.commit()
        _stamp(project, db, "qc", "done", job.message,
               {"score": result.get("score"), "level": result.get("level"),
                "issues": len(result.get("issues") or [])})
    except Exception as exc:  # noqa: BLE001
        job = db.get(WorkflowJob, job_id)
        if job:
            job.status = "failed"
            job.error = str(exc)
            job.message = str(exc)[:300]
            job.finished_at = dt.datetime.now(timezone.utc)
            db.commit()
        project = db.get(Project, project_id)
        if project:
            _stamp(project, db, "qc", "failed", str(exc)[:200])
    finally:
        db.close()


# --------------------------------------------------------------------------- #
# dispatcher
# --------------------------------------------------------------------------- #
def _create_job(db: Session, project: Project, step: str) -> WorkflowJob:
    job = WorkflowJob(project_id=project.id, tenant_id=project.tenant_id,
                      step=step, status="queued", progress=0, message="排队中")
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def run(db: Session, project: Project, step: str, params: dict | None = None) -> dict:
    """执行一个节点。异步节点返回 job；同步节点返回结果。"""
    params = params or {}
    if step not in STEP_MAP:
        return {"ok": False, "error": f"未知节点: {step}"}

    if step == "analyze_media":
        r = run_analyze(db, project, params)
        return r
    if step == "beats":
        return run_beats(db, project, params)
    if step == "plan":
        return run_plan(db, project, params)

    if step == "auto_shots":
        asset_id = params.get("asset_id")
        if not asset_id:
            vids = [a for a in _visual_assets(db, project) if a.kind == "video"]
            if not vids:
                return {"ok": False, "error": "没有视频素材可切"}
            vids.sort(key=lambda a: a.duration or 0, reverse=True)
            asset_id = vids[0].id
        job = _create_job(db, project, step)
        job_queue.enqueue("workflow", "workflow.auto_shots",
                          {"job_id": job.id, "project_id": project.id,
                           "asset_id": asset_id, "params": params})
        return {"ok": True, "async": True, "job_id": job.id,
                "asset_id": asset_id, "message": "已开始切分"}

    if step == "rough_cut":
        asset_id = params.get("asset_id")
        if not asset_id:
            cands = [a for a in _audio_assets(db, project) if a.kind == "video"]
            if not cands:
                return {"ok": False, "error": "请先上传一段口播视频"}
            cands.sort(key=lambda a: a.duration or 0, reverse=True)
            asset_id = cands[0].id
        job = _create_job(db, project, step)
        job_queue.enqueue("workflow", "workflow.rough_cut",
                          {"job_id": job.id, "project_id": project.id,
                           "asset_id": asset_id, "params": params})
        return {"ok": True, "async": True, "job_id": job.id,
                "asset_id": asset_id, "message": "已开始粗剪"}

    if step == "qc":
        job = _create_job(db, project, step)
        job_queue.enqueue("workflow", "workflow.qc",
                          {"job_id": job.id, "project_id": project.id,
                           "params": params})
        return {"ok": True, "async": True, "job_id": job.id, "message": "已开始质检"}

    return {"ok": False, "error": "节点未实现"}
