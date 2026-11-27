"""全局任务并发限流与启动恢复。

所有 CPU/磁盘密集型后台任务（渲染 / ASR / 剪映导出 / 工作流节点）统一经
`spawn()` 启动，按组用信号量限流，防止用户连点堆积大量 ffmpeg/ASR 进程。
"""
from __future__ import annotations

import logging
import threading

log = logging.getLogger(__name__)

# 各任务组并发上限（单机部署，宁可排队不可打爆 CPU/内存）
_LIMITS = {
    "render": 2,    # ffmpeg 渲染
    "asr": 1,       # FireRedASR 转写（模型非线程安全）
    "export": 1,    # 剪映导出（整片拷贝 + 打包，磁盘密集）
    "workflow": 2,  # 切分镜 / 粗剪 / 质检
}

_semaphores: dict[str, threading.Semaphore] = {
    name: threading.Semaphore(lim) for name, lim in _LIMITS.items()
}


def spawn(group: str, target, args=(), kwargs=None) -> threading.Thread:
    """启动受限后台线程：拿到信号量才真正执行 target。

    拿不到时线程在队列里等；任务在信号量保护下运行，避免超卖。
    """
    if group not in _semaphores:
        raise ValueError(f"未知任务组: {group}")
    sem = _semaphores[group]
    kwargs = kwargs or {}

    def _runner() -> None:
        sem.acquire()
        try:
            target(*args, **kwargs)
        except Exception:  # noqa: BLE001 — 任务体内部应自行处理并落库状态
            log.exception("任务组 %s 执行未捕获异常", group)
        finally:
            sem.release()

    t = threading.Thread(target=_runner, daemon=True)
    t.start()
    return t


def recover_stale_jobs() -> dict:
    """服务启动时把上次进程退出遗留的 queued/running 任务标记为失败。

    后台线程是 daemon，进程退出即消失，遗留任务永远不会自行完成；
    不恢复的话前端会永久停在「渲染中」。
    """
    from templateo_engine.database import SessionLocal
    from templateo_engine.models import RenderJob, SubtitleJob, WorkflowJob

    recovered = {}
    db = SessionLocal()
    try:
        for model, label in ((RenderJob, "render"), (SubtitleJob, "subtitle"),
                             (WorkflowJob, "workflow")):
            stale = (db.query(model)
                     .filter(model.status.in_(("queued", "running")))
                     .all())
            for job in stale:
                job.status = "failed"
                job.message = "服务重启导致任务中断，请重新发起"
                job.progress = job.progress or 0
            recovered[label] = len(stale)
        db.commit()
    finally:
        db.close()
    if any(recovered.values()):
        log.warning("启动恢复：标记中断任务 %s", recovered)
    return recovered
