"""FireRedASR 常驻服务管理器。

后端自己把 ``tools/firered_server.py`` 拉起来（只监听 127.0.0.1），模型只加载一次。
识别时优先走它；服务不可用才回退到「每个任务起一次 CLI」（慢但能跑）。

进程生命周期：
  * 后端启动时预热（main.py 里起一个守护线程），用户第一次点识别时通常已就绪；
  * daemon 挂掉会自动重启一次；
  * 后端退出不主动杀它（uvicorn --reload 时避免反复加载 4.5GB 模型），
    需要清理时调 ``stop()``；
  * **启动前先探测已有实例并复用**——后端重启时旧实例往往还活着，
    直接连上它，绝不重复加载第二份模型（否则每次重启泄漏 4.5GB 内存）。
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx

from templateo_engine.config import ASR_DIR, BASE_DIR

_LOG = ASR_DIR / "firered_daemon.log"
_STATE = {
    "proc": None,
    "port": 0,
    "ready": False,
    "starting": False,
    "error": "",
    "started_at": 0.0,
    "adopted": False,   # 复用的旧实例（非本进程子进程）
}
_LOCK = threading.Lock()
_PREFERRED_PORT = int(os.getenv("FIRERED_PORT", "9110"))
_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _base() -> str:
    return f"http://127.0.0.1:{_STATE['port']}"


def _alive() -> bool:
    p = _STATE.get("proc")
    if p is not None:
        return p.poll() is None
    # 复用的旧实例：不是本进程的子进程，但服务确实在跑
    return bool(_STATE.get("adopted"))


def _probe_health(port: int, timeout: float = 2.0) -> dict | None:
    """探测某端口上是否已有健康的 FireRedASR 实例（按 engine 识别，避免误认无关服务）。"""
    if not port:
        return None
    try:
        r = httpx.get(f"http://127.0.0.1:{port}/health", timeout=timeout)
        data = r.json()
        if isinstance(data, dict) and str(data.get("engine", "")).startswith("firered"):
            return data
    except Exception:  # noqa: BLE001
        pass
    return None


def _healthy(timeout: float = 3.0) -> bool:
    if not _STATE.get("port"):
        return False
    try:
        r = httpx.get(_base() + "/health", timeout=timeout)
        data = r.json()
        _STATE["ready"] = bool(data.get("ready"))
        if data.get("error"):
            _STATE["error"] = data["error"]
        return True
    except Exception:  # noqa: BLE001
        return False


def status() -> dict:
    alive = _alive()
    if alive and not _STATE["ready"]:
        _healthy(1.5)
    return {
        "running": alive,
        "ready": bool(_STATE["ready"]) and alive,
        "starting": bool(_STATE["starting"]),
        "port": _STATE["port"],
        "pid": _STATE["proc"].pid if (_STATE.get("proc") and _STATE["proc"].poll() is None) else None,
        "adopted": bool(_STATE.get("adopted")),
        "error": _STATE["error"],
        "log": str(_LOG),
    }


def _reap(p: subprocess.Popen | None) -> None:
    """回收子进程：terminate → wait，超时则 kill，杜绝僵尸/句柄泄漏。"""
    if p is None or p.poll() is not None:
        return
    try:
        p.terminate()
    except Exception:  # noqa: BLE001
        pass
    try:
        p.wait(timeout=5)
    except Exception:  # noqa: BLE001
        try:
            p.kill()
            p.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass


def stop() -> None:
    _reap(_STATE.get("proc"))
    _STATE.update({"proc": None, "ready": False, "error": "", "port": 0,
                   "starting": False, "adopted": False})


def ensure_started(cfg: dict, wait: float = 0.0) -> dict:
    """确保服务在跑。``wait`` > 0 时最多等这么久直到就绪。"""
    with _LOCK:
        if _alive() and _STATE["ready"]:
            return status()
        if _alive():
            if wait > 0:
                pass  # 已在启动中，交给下面的等待逻辑
            else:
                return status()

        if not _alive():
            # 先探测旧实例（后端重启 / --reload 场景）：活着就直接复用，
            # 绝不在另一端口再加载一份 4.5GB 模型
            existing = _probe_health(_PREFERRED_PORT)
            if existing is not None:
                _STATE.update({"proc": None, "port": _PREFERRED_PORT,
                               "ready": bool(existing.get("ready")),
                               "error": str(existing.get("error") or ""),
                               "adopted": True,
                               "starting": not bool(existing.get("ready"))})
            else:
                home = Path(cfg.get("firered_home") or "")
                model_dir = Path(cfg.get("firered_model_dir") or "")
                if not (home / "fireredasr" / "speech2text.py").exists():
                    _STATE["error"] = f"FireRedASR 代码不存在：{home}"
                    return status()
                if not model_dir.is_dir():
                    _STATE["error"] = f"模型目录不存在：{model_dir}"
                    return status()
                if not (model_dir / "cmvn.ark").exists():
                    _STATE["error"] = (f"模型目录缺少 cmvn.ark：{model_dir}"
                                       f"（请检查 FIRERED_MODEL_DIR 是否指向权重目录）")
                    return status()

                _LOG.parent.mkdir(parents=True, exist_ok=True)
                port = _PREFERRED_PORT or _free_port()
                if not _port_free(port):
                    port = _free_port()
                cmd = [
                    sys.executable, str(BASE_DIR / "tools" / "firered_server.py"),
                    "--home", str(home),
                    "--model_dir", str(model_dir),
                    "--asr_type", str(cfg.get("firered_asr_type") or "aed"),
                    "--port", str(port),
                    # 路径白名单：识别片段都在 ASR_DIR 下生成，服务不读其它目录
                    "--allowed_dir", str(ASR_DIR),
                ]
                if str(cfg.get("firered_use_gpu")) in ("1", "true", "True"):
                    cmd.append("--use_gpu")
                _reap(_STATE.get("proc"))  # 换新实例前先回收旧句柄
                logf = open(_LOG, "ab")
                env = dict(os.environ)
                env["PYTHONIOENCODING"] = "utf-8"
                try:
                    proc = subprocess.Popen(cmd, cwd=str(BASE_DIR), env=env,
                                            stdin=subprocess.DEVNULL,
                                            stdout=logf, stderr=logf,
                                            close_fds=True,
                                            creationflags=_CREATE_NO_WINDOW)
                finally:
                    logf.close()
                _STATE.update({"proc": proc, "port": port, "ready": False,
                               "error": "", "started_at": time.time(),
                               "adopted": False})
                _STATE["starting"] = True

    if wait <= 0:
        return status()

    deadline = time.time() + wait
    while time.time() < deadline:
        if _healthy(2.0) and _STATE["ready"]:
            _STATE["starting"] = False
            return status()
        if not _alive():
            _STATE["starting"] = False
            if not _STATE["error"]:
                _STATE["error"] = "FireRedASR 服务进程已退出（详见 firered_daemon.log）"
            return status()
        time.sleep(2.0)
    _STATE["starting"] = False
    return status()


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def transcribe_paths(paths: list[str], timeout: float = 3600) -> list[str]:
    """批量识别（一次请求，模型只加载一次）。"""
    if not paths:
        return []
    r = httpx.post(_base() + "/transcribe",
                   json={"paths": paths, "beam_size": 3, "nbest": 1},
                   timeout=timeout)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(data.get("error") or "FireRedASR 服务返回失败")
    return list(data.get("texts") or [])


def ensure_ready(cfg: dict, timeout: float = 900.0, on_progress=None) -> dict:
    """确保服务就绪（首次要等模型加载），期间可回调进度。"""
    st = ensure_started(cfg, wait=0)
    if st.get("ready"):
        return st
    if not st.get("running"):
        if st.get("error"):
            return st
        st = ensure_started(cfg, wait=timeout)
        return st

    t0 = time.time()
    while time.time() - t0 < timeout:
        if _healthy(3.0):
            if _STATE["ready"]:
                return status()
            # 服务起来了但明确报错（配置/权重问题）→ 立刻返回，不要傻等
            if _STATE["error"]:
                return status()
        if not _alive():
            _STATE["error"] = _STATE["error"] or "FireRedASR 服务进程已退出"
            return status()
        if on_progress:
            on_progress(12, f"ASR 模型加载中（已等 {int(time.time() - t0)}s，首次约 3-5 分钟）")
        time.sleep(3.0)
    return status()
