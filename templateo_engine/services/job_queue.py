"""统一任务队列 —— P0 工程底座。

生产形态：REDIS_URL 配置后走 Redis 列表队列，由独立 worker 进程消费
（``python worker.py``），API 进程只入队，实现 web / 计算分离。

开发形态：未配置 Redis（或 redis 包未装）时自动降级为进程内线程执行，
复用 task_limiter 的分组信号量限流，零配置可跑。

任务必须注册为「名字 → 可调用」的注册表项，参数为 JSON 可序列化 dict，
这样 worker 进程才能跨进程序列化派发。
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# 任务注册表
# --------------------------------------------------------------------------- #
_TASKS: dict[str, callable] = {}

# 队列分组 → 并发上限（worker / 进程内模式共用语义）
GROUP_LIMITS = {
    "render": 2,
    "asr": 1,
    "export": 1,
    "workflow": 2,
}


def register(name: str):
    """把任务函数登记为可序列化派发的命名任务。"""
    def deco(fn):
        if name in _TASKS:
            raise ValueError(f"任务名重复注册: {name}")
        _TASKS[name] = fn
        return fn
    return deco


def known_tasks() -> list[str]:
    return sorted(_TASKS)


# --------------------------------------------------------------------------- #
# Redis 通道（可选）
# --------------------------------------------------------------------------- #
_redis_client = None
_redis_checked = False
_redis_lock = threading.Lock()


def _redis():
    """惰性连接 Redis；不可用时返回 None（走进程内降级）。"""
    global _redis_client, _redis_checked
    with _redis_lock:
        if _redis_checked:
            return _redis_client
        _redis_checked = True
        from templateo_engine.config import REDIS_URL
        if not REDIS_URL:
            return None
        try:
            import redis as redis_lib
            client = redis_lib.Redis.from_url(
                REDIS_URL, decode_responses=True, socket_connect_timeout=3,
                socket_timeout=3)
            client.ping()
            _redis_client = client
            log.info("job_queue: Redis 已连接 %s", REDIS_URL.split("@")[-1])
        except Exception as exc:  # noqa: BLE001 — 未装 redis / 连不上都走降级
            log.warning("job_queue: Redis 不可用（%s），降级进程内执行", exc)
            _redis_client = None
        return _redis_client


def _queue_key(group: str) -> str:
    return f"templateo:queue:{group}"


def reset_redis_cache() -> None:
    """测试用：重置连接缓存，让 REDIS_URL 变更生效。"""
    global _redis_client, _redis_checked
    with _redis_lock:
        if _redis_client is not None:
            try:
                _redis_client.close()
            except Exception:  # noqa: BLE001
                pass
        _redis_client = None
        _redis_checked = False


# --------------------------------------------------------------------------- #
# 入口：入队
# --------------------------------------------------------------------------- #
def enqueue(group: str, task_name: str, payload: dict | None = None) -> dict:
    """提交后台任务。返回 {job_id, mode}；mode = redis | inline。

    Redis 可用 → LPUSH 到分组队列由 worker 消费；
    否则进程内线程执行（信号量限流，与 task_limiter 行为一致）。
    """
    if group not in GROUP_LIMITS:
        raise ValueError(f"未知任务组: {group}")
    if task_name not in _TASKS:
        try:
            import templateo_engine.services as services.tasks  # noqa: F401  兜底：调用方未导入时懒注册
        except Exception:  # noqa: BLE001
            pass
    if task_name not in _TASKS:
        raise ValueError(f"未注册的任务: {task_name}")
    payload = dict(payload or {})
    job_id = f"tsk_{uuid.uuid4().hex[:12]}"
    record = {"id": job_id, "task": task_name, "group": group,
              "payload": payload, "ts": time.time()}

    client = _redis()
    if client is not None:
        client.rpush(_queue_key(group), json.dumps(record, ensure_ascii=False))
        return {"job_id": job_id, "mode": "redis"}

    from templateo_engine.services import task_limiter
    task_limiter.spawn(group, _run_record, args=(record,))
    return {"job_id": job_id, "mode": "inline"}


def _run_record(record: dict) -> None:
    """执行单条任务记录（inline 模式线程体 / worker 派发共用）。"""
    name = record.get("task")
    fn = _TASKS.get(name)
    if fn is None:
        log.error("job_queue: 未注册任务 %s，丢弃", name)
        return
    try:
        fn(record.get("payload") or {})
    except Exception:  # noqa: BLE001 — 任务体自行落库错误状态，这里只兜底记日志
        log.exception("job_queue: 任务 %s(%s) 未捕获异常", name, record.get("id"))


# --------------------------------------------------------------------------- #
# Worker 进程消费循环
# --------------------------------------------------------------------------- #
def run_worker(groups: list[str] | None = None, stop_event: threading.Event | None = None) -> None:
    """阻塞式消费循环：BRPOP 各分组队列并按信号量并发执行。

    仅当 Redis 可用时有意义（否则用不到独立 worker）。
    """
    client = _redis()
    if client is None:
        raise RuntimeError("Redis 不可用，无法启动独立 worker（请配置 REDIS_URL）")

    groups = groups or list(GROUP_LIMITS)
    sems = {g: threading.Semaphore(GROUP_LIMITS.get(g, 1)) for g in groups}
    stop_event = stop_event or threading.Event()
    log.info("job_queue worker 启动: groups=%s tasks=%s", groups, known_tasks())

    def _dispatch(record: dict) -> None:
        group = record.get("group") or "workflow"
        sem = sems.get(group) or threading.Semaphore(1)

        def _guarded():
            sem.acquire()
            try:
                _run_record(record)
            finally:
                sem.release()

        threading.Thread(target=_guarded, daemon=True).start()

    while not stop_event.is_set():
        try:
            # 轮询各队列（超时 1s），有活就派发
            got = False
            for g in groups:
                item = client.lpop(_queue_key(g))
                if item:
                    got = True
                    try:
                        _dispatch(json.loads(item))
                    except json.JSONDecodeError:
                        log.error("job_queue: 队列消息损坏，丢弃: %s", item[:120])
            if not got:
                time.sleep(0.5)
        except Exception as exc:  # noqa: BLE001 — Redis 瞬断不退出循环
            log.warning("job_queue worker: 轮询异常 %s，1s 后重试", exc)
            time.sleep(1.0)


# --------------------------------------------------------------------------- #
# 状态上报（/api/system/status 用）
# --------------------------------------------------------------------------- #
def status() -> dict:
    client = _redis()
    out = {
        "mode": "redis" if client is not None else "inline",
        "tasks": known_tasks(),
        "groups": dict(GROUP_LIMITS),
    }
    if client is not None:
        try:
            out["queues"] = {g: client.llen(_queue_key(g)) for g in GROUP_LIMITS}
        except Exception as exc:  # noqa: BLE001
            out["queues_error"] = str(exc)
    return out
