"""画质增强三件套（P1，替代美摄 SDK）。

技术选型（用户指定，不再使用美摄）：
* 自动校色   → color-fx（LUT/胶片风格调色引擎；不可用时降级 ffmpeg 自动色阶）
* 智能重构图 → PyAutoFlip（显著性感知裁切；不可用时降级中心裁切，如实标注）
* 防抖       → FFmpeg + libvidstab（vidstabdetect 两遍法）

契约：引擎未安装时**如实报不可用/降级**，不伪造结果。
"""
from __future__ import annotations

import json
import logging
import shutil
import tempfile
import uuid
from pathlib import Path

from templateo_engine.services import ffmpeg as ff

log = logging.getLogger(__name__)

# 引擎探测（惰性缓存；安装后需重启进程）
_ENGINES: dict[str, dict] | None = None


def _probe_engines() -> dict:
    global _ENGINES
    if _ENGINES is not None:
        return _ENGINES
    out: dict[str, dict] = {}

    try:
        import color_fx  # noqa: F401
        from color_fx import api as _cfx  # noqa: F401
        out["color_fx"] = {"available": True, "hint": ""}
    except Exception as exc:  # noqa: BLE001
        out["color_fx"] = {"available": False,
                           "hint": f"color-fx 未安装（{type(exc).__name__}）：pip install color-fx；"
                                   f"未安装时自动校色降级为 ffmpeg 色阶均衡"}

    try:
        import pyautoflip  # noqa: F401
        from pyautoflip import reframe_video  # noqa: F401
        out["pyautoflip"] = {"available": True, "hint": ""}
    except Exception as exc:  # noqa: BLE001
        out["pyautoflip"] = {"available": False,
                             "hint": f"PyAutoFlip 未安装（{type(exc).__name__}）：pip install pyautoflip；"
                                     f"未安装时重构图降级为中心裁切（非显著性）"}

    # libvidstab：imageio-ffmpeg 自带的静态 ffmpeg 是否带 vidstab 滤镜
    try:
        code, text = ff.run(["-hide_banner", "-filters"], timeout=30)
        has = "vidstabdetect" in text and "vidstabtransform" in text
        out["vidstab"] = {"available": has,
                          "hint": "" if has else "当前 ffmpeg 未编译 libvidstab，防抖不可用"}
    except Exception as exc:  # noqa: BLE001
        out["vidstab"] = {"available": False, "hint": f"ffmpeg 滤镜探测失败: {exc}"}

    _ENGINES = out
    return out


def reset_engine_cache() -> None:
    """测试用：安装依赖后重新探测。"""
    global _ENGINES
    _ENGINES = None


_PATH_SHIM_DONE = False


def _ensure_ffmpeg_on_path() -> None:
    """color-fx 内部走 ffmpeg-python，它按名字找 PATH 上的 ``ffmpeg``。

    imageio-ffmpeg 的二进制文件名带版本号，不在 PATH 上 → 建一个硬链接
    ``ffmpeg.exe`` 放进临时 shim 目录并前置到 PATH，让 color-fx 可用。
    """
    global _PATH_SHIM_DONE
    if _PATH_SHIM_DONE:
        return
    import os
    from templateo_engine.services.ffmpeg import FFMPEG
    if Path(FFMPEG).name.lower() in ("ffmpeg", "ffmpeg.exe"):
        _PATH_SHIM_DONE = True
        return
    shim = Path(tempfile.gettempdir()) / "tpl_ffmpeg_shim"
    shim.mkdir(parents=True, exist_ok=True)
    target = shim / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    try:
        if target.exists():
            target.unlink()
        os.link(FFMPEG, target)
    except OSError:
        shutil.copyfile(FFMPEG, target)
    os.environ["PATH"] = f"{shim}{os.pathsep}{os.environ.get('PATH', '')}"
    _PATH_SHIM_DONE = True


def _patch_ffmpeg_probe() -> None:
    """color-fx 经 ffmpeg-python 调 ``ffprobe`` 取元数据，但 imageio-ffmpeg
    不带 ffprobe → 把 ``ffmpeg.probe`` 换成基于 ffmpeg -i 解析的等价实现。"""
    import ffmpeg as _ffp
    if getattr(_ffp.probe, "_tpl_patched", False):
        return

    def probe(filename, cmd="ffprobe", **kwargs):  # noqa: ARG001
        import re
        import subprocess
        from templateo_engine.services.ffmpeg import FFMPEG
        info = ff.probe(filename)
        if not info.get("width") or not info.get("height"):
            # 文件不可读/无视频流：模拟 ffprobe 失败（否则 color-fx 会拿 0 尺寸
            # 进入空帧死循环）
            import ffmpeg as _ffp2
            raise _ffp2.Error("ffprobe", b"", b"unreadable input")
        fps = 25.0
        try:
            proc = subprocess.run([FFMPEG, "-hide_banner", "-i", str(filename)],
                                  capture_output=True, text=True, errors="ignore",
                                  timeout=30)
            m = re.search(r"(\d+(?:\.\d+)?) fps", proc.stderr or "")
            if m:
                fps = float(m.group(1))
        except Exception:  # noqa: BLE001
            pass
        dur = float(info.get("duration") or 0.0)
        return {
            "format": {"duration": str(dur)},
            "streams": [{
                "codec_type": "video",
                "width": int(info.get("width") or 0),
                "height": int(info.get("height") or 0),
                "r_frame_rate": f"{fps:.3f}/1",
                "nb_frames": str(int(dur * fps)),
            }],
        }

    probe._tpl_patched = True  # type: ignore[attr-defined]
    _ffp.probe = probe


def status() -> dict:
    eng = _probe_engines()
    return {
        "engines": eng,
        "pipeline": {
            "auto_color": "color-fx" if eng["color_fx"]["available"] else "ffmpeg(降级)",
            "reframe": "PyAutoFlip" if eng["pyautoflip"]["available"] else "center-crop(降级)",
            "stabilize": "libvidstab" if eng["vidstab"]["available"] else "不可用",
        },
    }


# --------------------------------------------------------------------------- #
# 1. 自动校色（color-fx，降级 ffmpeg 色阶均衡）
# --------------------------------------------------------------------------- #
CFX_GRADE_PRESETS = {
    "auto": "log_to_rec709",           # 校色默认：还原到 Rec.709 标准
    "clean": "log_to_rec709",
    "warm": "golden_hour_standard",
    "cool": "nordic_desaturation_standard",
    "cinematic": "neo_noir_standard",
}


def cfx_grades() -> list[dict]:
    """列出 color-fx 可用风格（未安装返回空）。"""
    if not _probe_engines()["color_fx"]["available"]:
        return []
    try:
        from color_fx import api as cfx
        entries = []
        for fn in ("list_grades", "list_categories"):
            if hasattr(cfx, fn):
                try:
                    entries = getattr(cfx, fn)()
                    break
                except Exception:  # noqa: BLE001
                    continue
        out = []
        if isinstance(entries, list):
            for e in entries:
                if isinstance(e, str):
                    out.append({"slug": e})
                elif isinstance(e, dict):
                    out.append({"slug": e.get("slug") or e.get("id") or "",
                                "category": e.get("category"),
                                "description": e.get("description") or ""})
        return out
    except Exception as exc:  # noqa: BLE001
        log.warning("cfx_grades: %s", exc)
        return []


def auto_color(src: str | Path, dest: str | Path, *, grade: str = "auto",
               intensity: float = 1.0) -> dict:
    """自动校色。grade ∈ CFX_GRADE_PRESETS 或 color-fx 目录 slug。"""
    src, dest = str(src), str(dest)
    slug = CFX_GRADE_PRESETS.get(grade, grade)
    eng = _probe_engines()

    if eng["color_fx"]["available"]:
        try:
            _ensure_ffmpeg_on_path()
            _patch_ffmpeg_probe()
            from color_fx import api as cfx
            try:
                from color_fx.config import GradeConfig
                cfg = GradeConfig(grade=slug, lut_strength=max(0.0, min(1.0, intensity)))
            except Exception:  # noqa: BLE001
                cfg = None
            path = cfx.apply_grade(video=src, grade=slug, output=dest,
                                   config=cfg) if cfg else \
                cfx.apply_grade(video=src, grade=slug, output=dest)
            p = Path(path)
            if p.exists() and str(p) != dest:
                shutil.copyfile(p, dest)
            if Path(dest).exists():
                return {"ok": True, "engine": "color-fx", "grade": slug,
                        "intensity": intensity}
        except Exception as exc:  # noqa: BLE001
            log.warning("auto_color color-fx 失败，降级 ffmpeg: %s", exc)

    # 降级：ffmpeg 色阶/白平衡近似（如实标注 engine）
    code, lg = ff.run([
        "-y", "-i", src,
        "-vf", "eq=contrast=1.04:saturation=1.06:gamma=1.02:brightness=0.012,"
               "colorbalance=rs=0.03:bs=-0.02:rm=0.01",
        "-c:a", "copy", dest], timeout=1800)
    if code != 0:
        return {"ok": False, "reason": f"校色失败: {lg[-200:]}",
                "engine": "ffmpeg"}
    return {"ok": True, "engine": "ffmpeg(降级)", "grade": grade,
            "intensity": intensity,
            "note": "color-fx 未安装，已用 ffmpeg 色阶均衡近似"}


# --------------------------------------------------------------------------- #
# 2. 智能重构图（PyAutoFlip，降级中心裁切）
# --------------------------------------------------------------------------- #
RATIO_MAP = {"9:16": (9, 16), "16:9": (16, 9), "1:1": (1, 1), "4:3": (4, 3), "3:4": (3, 4)}


def smart_reframe(src: str | Path, dest: str | Path, *, target_ratio: str = "9:16",
                  method: str = "saliency", motion_threshold: float = 0.5) -> dict:
    """智能重构图：把视频裁到目标画幅，尽量保住显著主体。"""
    src, dest = str(src), str(dest)
    if target_ratio not in RATIO_MAP:
        return {"ok": False, "reason": f"不支持的画幅: {target_ratio}"}
    eng = _probe_engines()

    if eng["pyautoflip"]["available"]:
        try:
            from pyautoflip import reframe_video
            reframe_video(
                input_path=src, output_path=dest,
                target_aspect_ratio=target_ratio,
                detection_method=method if method in ("detection", "saliency") else "detection",
                motion_threshold=float(motion_threshold),
                padding_method="blur")
            if Path(dest).exists():
                return {"ok": True, "engine": "PyAutoFlip", "ratio": target_ratio,
                        "method": method}
        except Exception as exc:  # noqa: BLE001
            log.warning("smart_reframe pyautoflip 失败，降级中心裁切: %s", exc)

    # 降级：中心裁切 + 缩放（不是显著性裁切，如实标注）
    rw, rh = RATIO_MAP[target_ratio]
    info = ff.probe(src)
    w, h = int(info.get("width") or 0), int(info.get("height") or 0)
    if not w or not h:
        return {"ok": False, "reason": "无法读取源视频尺寸"}
    target_ar = rw / rh
    src_ar = w / h
    if src_ar > target_ar:
        # 源更宽 → 裁宽
        new_w = int(h * target_ar) // 2 * 2
        crop = f"crop={new_w}:{h}:(iw-{new_w})/2:0"
    else:
        new_h = int(w / target_ar) // 2 * 2
        crop = f"crop={w}:{new_h}:0:(ih-{new_h})/2"
    code, lg = ff.run(["-y", "-i", src, "-vf", crop, "-c:a", "copy", dest],
                      timeout=1800)
    if code != 0:
        return {"ok": False, "reason": f"重构图失败: {lg[-200:]}", "engine": "ffmpeg"}
    return {"ok": True, "engine": "center-crop(降级)", "ratio": target_ratio,
            "note": "PyAutoFlip 未安装，已用中心裁切（非显著性）"}


# --------------------------------------------------------------------------- #
# 3. 防抖（FFmpeg + libvidstab 两遍法）
# --------------------------------------------------------------------------- #
def stabilize(src: str | Path, dest: str | Path, *, shakiness: int = 5,
              smoothing: int = 15, zoom: int = 2) -> dict:
    """防抖：vidstabdetect（分析）→ vidstabtransform（变换）两遍渲染。"""
    src, dest = str(src), str(dest)
    if not _probe_engines()["vidstab"]["available"]:
        return {"ok": False, "reason": "当前 ffmpeg 未编译 libvidstab，防抖不可用",
                "engine": "libvidstab"}

    tmp = Path(tempfile.mkdtemp(prefix="stab_"))
    try:
        # Windows 盘符/反斜杠在滤镜参数里会被转义规则吃掉 → 结果文件用纯文件名
        # 落到进程 CWD，vidstabtransform 再读回，避开绝对路径解析问题。
        trf_name = f"vs_{uuid.uuid4().hex}.trf"
        code1, lg1 = ff.run([
            "-y", "-i", src,
            "-vf", f"vidstabdetect=shakiness={int(shakiness)}:accuracy=15:"
                   f"result={trf_name}",
            "-f", "null", "-"], timeout=3600)
        trf = Path(trf_name)
        if code1 != 0 or not trf.exists():
            trf.unlink(missing_ok=True)
            return {"ok": False, "reason": f"防抖分析失败: {lg1[-200:]}",
                    "engine": "libvidstab"}
        try:
            code2, lg2 = ff.run([
                "-y", "-i", src,
                "-vf", f"vidstabtransform=input={trf_name}:"
                       f"smoothing={int(smoothing)}:zoom={int(zoom)}:optzoom=1:"
                       f"interpol=bicubic:crop=black",
                "-c:a", "copy", dest], timeout=3600)
        finally:
            trf.unlink(missing_ok=True)
        if code2 != 0:
            return {"ok": False, "reason": f"防抖变换失败: {lg2[-200:]}",
                    "engine": "libvidstab"}
        return {"ok": True, "engine": "libvidstab",
                "shakiness": shakiness, "smoothing": smoothing, "zoom": zoom}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- #
# 组合：一条命令把三件套串起来（供任务队列调用）
# --------------------------------------------------------------------------- #
def enhance(src: str | Path, dest: str | Path, *, ops: list[str] | None = None,
            grade: str = "auto", target_ratio: str | None = None,
            motion_threshold: float = 0.5) -> dict:
    """依次执行 stabilize → auto_color → reframe（可选），中间产物落临时目录。"""
    ops = [o for o in (ops or ["stabilize", "auto_color"]) if o]
    src = str(src)
    tmp = Path(tempfile.mkdtemp(prefix="enh_"))
    try:
        cur = src
        steps = []
        pipeline = [
            ("stabilize", lambda a, b: stabilize(a, b)),
            ("auto_color", lambda a, b: auto_color(a, b, grade=grade)),
            ("reframe", lambda a, b: smart_reframe(
                a, b, target_ratio=target_ratio or "9:16",
                motion_threshold=motion_threshold)),
        ]
        for name, fn in pipeline:
            if name not in ops:
                continue
            nxt = str(tmp / f"{uuid.uuid4().hex[:8]}.mp4")
            r = fn(cur, nxt)
            steps.append({"step": name, **r})
            if not r.get("ok"):
                return {"ok": False, "steps": steps,
                        "reason": r.get("reason", f"{name} 失败")}
            cur = nxt
        shutil.copyfile(cur, str(dest))
        return {"ok": True, "steps": steps, "output": str(dest)}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
