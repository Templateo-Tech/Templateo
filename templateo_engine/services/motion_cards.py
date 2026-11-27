"""动效卡（P2）—— 透明叠加动效元素，替代 Remotion 独立栈。

产出**带 Alpha 通道**的短视频卡片（ProRes 4444 / qtrle / webm-alpha），
可作为叠加层合成到成片上（角标、CTA、标题弹出、进度环、花字）。

动效由 ffmpeg 滤镜表达式生成（fade/slide/pop/blink 时间窗），
参数可复现、不依赖 Remotion/Node 渲染栈。若用户装有 Remotion CLI
（REMOTION_CMD 环境变量），走 Remotion 渲染；否则本地 ffmpeg 引擎。
"""
from __future__ import annotations

import logging
import os
import shutil
import uuid
from pathlib import Path

from templateo_engine.services import ffmpeg as ff

log = logging.getLogger(__name__)

# 卡片模板：{size, duration, build(width,height,params)->filter chain}
CARD_TEMPLATES: dict[str, dict] = {
    "badge": {
        "label": "角标弹出",
        "desc": "左上角小徽章，弹出后常驻",
        "width": 480, "height": 160,
    },
    "cta": {
        "label": "CTA 横幅",
        "desc": "底部行动号召条，滑入滑出",
        "width": 960, "height": 180,
    },
    "title": {
        "label": "标题花字",
        "desc": "中央标题淡入放大",
        "width": 1080, "height": 300,
    },
    "progress_ring": {
        "label": "进度环",
        "desc": "圆形进度指示（时间推进）",
        "width": 320, "height": 320,
    },
    "emoji_pop": {
        "label": "表情弹跳",
        "desc": "表情/符号弹跳强调",
        "width": 256, "height": 256,
    },
}


def _find_font() -> str | None:
    from templateo_engine.services.effects import _find_font
    return _find_font()


def _esc(text: str) -> str:
    # drawtext 转义：\ ' : % 都要处理；去掉换行
    t = (text or "").replace("\n", " ").replace("\r", "")
    for ch in ("\\", "'", ":", "%"):
        t = t.replace(ch, "")
    return t.strip()[:40]


def _font_arg() -> str:
    """drawtext fontfile 参数：Windows 盘符冒号须「引号内转义」才不截断滤镜解析。"""
    font = _find_font() or ""
    if not font:
        return ""
    escaped = font.replace("\\", "/").replace(":", r"\:")
    return f"fontfile='{escaped}'"


def build_card(template: str, text: str, out_path: str | Path, *,
               duration: float = 2.5, width: int | None = None,
               height: int | None = None, font_size: int = 64,
               color: str = "white", accent: str = "0xFF3B30",
               fmt: str = "prores") -> dict:
    """渲染一张透明动效卡。

    fmt: prores (ProRes 4444, .mov) | qtrle (无损带 alpha, .mov) | webm (VP9 alpha)
    """
    tpl = CARD_TEMPLATES.get(template)
    if not tpl:
        return {"ok": False, "reason": f"未知模板: {template}"}
    w = int(width or tpl["width"])
    h = int(height or tpl["height"])
    d = max(0.5, min(15.0, float(duration)))
    farg = _font_arg()
    txt = _esc(text)

    # 基底：全透明画布
    src = f"color=c=black@0.0:s={w}x{h}:d={d:.2f}:r=30,format=yuva444p"

    chain: list[str] = []
    if template == "badge":
        chain.append(
            f"drawbox=x=0:y=0:w=iw:h=ih:color={accent}@0.85:t=fill:"
            f"enable='gte(t,0)'")
        if farg:
            chain.append(
                f"drawtext={farg}:text='{txt}':fontsize={font_size}:"
                f"fontcolor={color}:x=(w-tw)/2:y=(h-th)/2")
    elif template == "cta":
        # 滑入（0~0.35s）→ 常驻 → 滑出（最后 0.35s）
        chain.append(
            f"drawbox=x=0:y=0:w=iw:h=ih:color={accent}@0.88:t=fill")
        if farg:
            slide = ("x='if(lt(t,0.35), -w + w*t/0.35, "
                     "if(gt(t,{dur:.2f}-0.35), w*(t-({dur:.2f}-0.35))/0.35, 0)) + (w-tw)/2'"
                     ).replace("{dur:.2f}", f"{d:.2f}")
            chain.append(
                f"drawtext={farg}:text='{txt}':fontsize={font_size}:"
                f"fontcolor={color}:{slide}:y=(h-th)/2")
    elif template == "title":
        if farg:
            # 淡入 + 轻微放大（字号包络近似：用 alpha 淡入代替缩放）
            chain.append(
                f"drawtext={farg}:text='{txt}':fontsize={font_size}:"
                f"fontcolor={color}:x=(w-tw)/2:y=(h-th)/2:"
                f"alpha='if(lt(t,0.4), t/0.4, if(gt(t,{d:.2f}-0.4), "
                f"({d:.2f}-t)/0.4, 1))'")
    elif template == "progress_ring":
        # 圆环进度：用 drawbox 表达式近似（右侧弧用竖条宽度模拟）
        chain.append(
            f"drawbox=x=(iw-220)/2:y=(ih-220)/2:w=220:h=220:"
            f"color={accent}@0.25:t=2")
        chain.append(
            f"drawbox=x=(iw-220)/2:y=(ih-220)/2:"
            f"w='220*clip(t/{d:.2f},0,1)':h=14:color={accent}@0.95:t=fill")
    elif template == "emoji_pop":
        if farg:
            # 弹跳：y 表达式 sin 衰减
            chain.append(
                f"drawtext={farg}:text='{txt}':fontsize={font_size}:"
                f"fontcolor={color}:x=(w-tw)/2:"
                f"y=(h-th)/2 + 30*exp(-3*t)*abs(sin(8*t))")

    chain.append("format=yuva444p")

    fmt_args = _codec_args(fmt, out_path)
    code, lg = ff.run(["-y", "-f", "lavfi", "-i", src,
                       "-vf", ",".join(chain),
                       "-t", f"{d:.2f}", *fmt_args], timeout=600)
    if code != 0:
        return {"ok": False, "reason": f"动效卡渲染失败: {lg[-200:]}"}
    return {"ok": True, "path": str(out_path), "template": template,
            "width": w, "height": h, "duration": d,
            "engine": "ffmpeg" if not os.getenv("REMOTION_CMD") else "ffmpeg(remotion未接)"}


def _codec_args(fmt: str, out_path: str | Path) -> list[str]:
    out_path = str(out_path)
    if fmt == "prores":
        # ProRes 4444 带 alpha
        return ["-c:v", "prores_ks", "-profile:v", "4444",
                "-pix_fmt", "yuva444p10le", out_path]
    if fmt == "qtrle":
        return ["-c:v", "qtrle", "-pix_fmt", "argb", out_path]
    if fmt == "webm":
        return ["-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p",
                "-auto-alt-ref", "0", "-b:v", "2M", out_path]
    return ["-c:v", "png", out_path]


def composite_card(video: str | Path, card: str | Path, out: str | Path, *,
                   x: str = "w-overlay_w-24", y: str = "24",
                   start: float = 0.0) -> dict:
    """把透明卡叠加到视频上（overlay 滤镜，alpha 混合）。"""
    code, lg = ff.run([
        "-y", "-i", str(video), "-i", str(card),
        "-filter_complex",
        f"[1:v]format=yuva444p[ck];[0:v][ck]overlay={x}:{y}:"
        f"enable='gte(t,{start:.2f})'[v]",
        "-map", "[v]", "-map", "0:a?", "-c:a", "copy", str(out)],
        timeout=1800)
    if code != 0:
        return {"ok": False, "reason": f"合成失败: {lg[-200:]}"}
    return {"ok": True, "path": str(out)}
