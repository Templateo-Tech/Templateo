"""PenClip 式代码动效管线：LLM 生成 HTML/Canvas/Three.js → headless 浏览器渲染成帧 → FFmpeg 合成片段。

产品定位：短视频里的**运动排版 / 数据可视化 / 文字动画**等「代码动效」。
调用契约：**仅当用户明确提出需求时才执行**（默认流水线禁止自动调用）。

架构定位：LLM（DeepSeek 等）只负责「写动效代码」这一决策产物；
渲染合成由 headless 浏览器 + FFmpeg 管线确定性执行，模型不参与渲染。

渲染契约（scene.html）：
  * 固定尺寸 canvas，页面加载时同步调用 ``render(t)`` 画出 t 秒时刻的帧（0 ≤ t < duration）；
  * ``render(t)`` 必须是 t 的**纯函数**（同一 t 同一画面）——禁止 Date.now/rAF/setInterval
    驱动动画，禁止异步作画；
  * 禁止外部图片/音频/视频资源；字体只用系统字体（微软雅黑/sans-serif 等）；
  * Three.js 仅允许 CDN UMD 构建（three@0.149），默认 Canvas 2D。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

THREE_SRC = '<script src="https://unpkg.com/three@0.149.0/build/three.min.js"></script>'

_TEMPLATE = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>html,body{{margin:0;padding:0;background:#000;overflow:hidden}}canvas{{display:block}}</style>
{three_src}
</head>
<body>
<canvas id="stage"></canvas>
<script>
var __params = new URLSearchParams(location.search);
var __t = parseFloat(__params.get('t') || '0');
var canvas = document.getElementById('stage');
canvas.width = {width};
canvas.height = {height};
var ctx = canvas.getContext('2d');
</script>
<script>
{scene}
</script>
<script>
if (typeof render !== 'function') {{ throw new Error('scene must define render(t)'); }}
render(__t);
</script>
</body>
</html>
"""

_GEN_SYSTEM = """你是短视频动效代码工程师。根据需求写一段 JavaScript，放进已有 HTML 模板的 <script> 中执行。
模板已提供全局变量：canvas / ctx（2D 上下文）/ __t。尺寸与时长由需求给定。

契约（必须严格遵守）：
1. 必须定义 function render(t){...}：把 t 秒（0 ≤ t < duration）时刻的画面完整画到 canvas 上。
2. render(t) 必须是 t 的纯函数：同一 t 输出同一画面。禁止 Date.now()/Math.random()/
   requestAnimationFrame/setInterval/Promise 异步作画——所有动画必须由 t 计算。
3. 只用系统字体（'Microsoft YaHei'、'sans-serif'、'Arial Black' 等）；禁止外部图片/音频/视频。
4. 每帧先清屏或整屏铺底色，避免残影。
5. 只输出 JS 代码本身：不要 HTML/script 标签、不要 markdown 围栏、不要任何解释文字。
6. 动效要有短视频节奏：入画/出画带缓动（ease-out/回弹），中段可有持续缓动（缓推/漂浮/数字滚动）。
7. 文案必须逐字使用需求给出的内容，不得改写。"""

_KIND_BRIEF = {
    "motion_typo": "运动排版：超大字重排版动效（字块冲击入画、缩放/位移/描边闪烁），适合片头钩子与金句卡",
    "dataviz": "数据可视化：数字滚动增长、条形/环形进度、折线生长等图表动效，信息清晰、动效克制",
    "text_anim": "文字动画：逐字/逐词出现、打字机、手写体擦入等叙事文字动画",
}


# --------------------------------------------------------------------------- #
# headless 浏览器
# --------------------------------------------------------------------------- #
def edge_binary() -> str | None:
    """找可用的 headless 浏览器（Edge 优先，Chrome/Chromium 兜底）。"""
    env = os.environ.get("TEMPLATEO_BROWSER")
    if env and Path(env).exists():
        return env
    for p in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Google\Chrome\Application\chrome.exe",
              r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
              "/usr/bin/microsoft-edge", "/usr/bin/google-chrome",
              "/usr/bin/chromium", "/usr/bin/chromium-browser"):
        if Path(p).exists():
            return p
    return shutil.which("msedge") or shutil.which("chrome") or shutil.which("chromium")


def extract_code(text: str) -> str:
    """从 LLM 回复里剥出纯 JS（去围栏/误带的 script 标签）。"""
    t = (text or "").strip()
    t = re.sub(r"^```[a-zA-Z]*\n?", "", t)
    t = re.sub(r"\n?```\s*$", "", t)
    t = re.sub(r"^\s*<script[^>]*>", "", t)
    t = re.sub(r"</script>\s*$", "", t)
    return t.strip()


def wrap_scene(scene_js: str, width: int, height: int, engine: str = "canvas2d") -> str:
    """把场景 JS 包进固定 harness（保证 render(t) 被确定性调用）。"""
    if "function render" not in scene_js and "render =" not in scene_js and "render=" not in scene_js:
        raise ValueError("动效代码缺少 render(t) 函数定义")
    return _TEMPLATE.format(
        three_src=THREE_SRC if engine == "three" else "",
        width=int(width), height=int(height), scene=scene_js,
    )


def generate_scene_code(db, spec: dict, tenant_id: str | None = None) -> str:
    """LLM 生成动效 JS（编排大脑产出代码决策，渲染交给管线）。"""
    from templateo_engine.services import llm

    kind = (spec.get("kind") or "motion_typo").strip()
    brief = _KIND_BRIEF.get(kind, _KIND_BRIEF["motion_typo"])
    w, h = int(spec.get("width") or 1080), int(spec.get("height") or 1920)
    dur = float(spec.get("duration") or 5.0)
    text = (spec.get("text") or "").strip()
    hint = (spec.get("style_hint") or "").strip()
    user = (
        f"动效类型：{kind}（{brief}）\n"
        f"画面尺寸：{w}x{h}；时长：{dur:.1f}s\n"
        f"屏幕文案：{text or '（无固定文案，按类型设计）'}\n"
        f"风格要求：{hint or '短视频风格，冲击力强、节奏明快，配色高对比'}\n"
        f"请输出 render(t) 的 JS 实现。"
    )
    engine = "three" if (spec.get("engine") or "canvas2d") == "three" else "canvas2d"
    if engine == "three":
        user += "\n使用 Three.js（全局 THREE，UMD 已加载）：render(t) 里更新场景后调用 renderer.render。"

    # 推理型模型（如 deepseek-v4.1-flash）思考会挤占 max_tokens，预算太小答案会被截空
    # （实测 6000 偶发空返回、8000 三连出码）；空返回/缺 render 时自动重试
    last_err = "动效代码生成失败"
    for attempt in range(3):
        res = llm.call_chat(db, system_prompt=_GEN_SYSTEM, user_prompt=user,
                            max_tokens=8000, temperature=0.4 + 0.15 * attempt,
                            tenant_id=tenant_id)
        if not res.get("ok"):
            last_err = res.get("reason") or res.get("detail") or last_err
            continue
        code = extract_code(res.get("content") or "")
        if code and re.search(r"function\s+render|render\s*=", code):
            return code
        last_err = "模型返回的动效代码为空或缺少 render(t)，已自动重试"
    raise RuntimeError(last_err)


# --------------------------------------------------------------------------- #
# 逐帧渲染 + 合成
# --------------------------------------------------------------------------- #
def render_frames(html: str, *, width: int, height: int, duration: float, fps: int,
                  workdir: Path, engine: str = "canvas2d") -> list[Path]:
    """headless 浏览器逐帧截图（?t= 确定性寻址，4 并发）。"""
    edge = edge_binary()
    if not edge:
        raise RuntimeError("未找到 headless 浏览器（Edge/Chrome），无法渲染代码动效")
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    scene = workdir / "scene.html"
    scene.write_text(html, encoding="utf-8")
    n = max(1, int(round(float(duration) * int(fps))))
    url_base = scene.as_uri()

    extra = (["--use-angle=swiftshader", "--enable-unsafe-swiftshader"]
             if engine == "three" else ["--disable-gpu"])

    def _one(i: int) -> Path:
        t = i / fps
        out = workdir / f"f_{i:04d}.png"
        prof = workdir / f"prof_{i:04d}"
        args = [edge, "--headless=old", *extra,
                "--no-first-run", "--no-default-browser-check",
                "--hide-scrollbars", "--force-device-scale-factor=1",
                f"--user-data-dir={prof}", f"--window-size={width},{height}",
                f"--screenshot={out}", f"{url_base}?t={t:.4f}"]
        kw = {"capture_output": True, "timeout": 90}
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.run(args, **kw)
        except subprocess.TimeoutExpired:
            pass
        # msedge 可能先返回、后台写图——轮询等待
        for _ in range(60):
            if out.exists() and out.stat().st_size > 0:
                return out
            time.sleep(0.25)
        raise RuntimeError(f"第 {i} 帧截图失败（headless 浏览器无输出）")

    with ThreadPoolExecutor(max_workers=4) as ex:
        return list(ex.map(_one, range(n)))


def frames_to_clip(frames: list[Path], fps: int, out_path: str) -> bool:
    """PNG 帧序列 → H.264 mp4。"""
    from templateo_engine.services import ffmpeg as ff

    if not frames:
        return False
    workdir = Path(frames[0]).parent
    code, _ = ff.run([
        "-y", "-framerate", str(int(fps)),
        "-start_number", "0", "-i", str(workdir / "f_%04d.png"),
        "-frames:v", str(len(frames)),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-pix_fmt", "yuv420p", str(out_path),
    ])
    return code == 0


# --------------------------------------------------------------------------- #
# 全流程：需求 → 代码 → 帧 → 片段素材
# --------------------------------------------------------------------------- #
def create_motion_clip(db, project, user, spec: dict):
    """生成代码动效片段并落为项目视频素材。返回 Asset。"""
    import tempfile

    from templateo_engine.services import ffmpeg as ff
    from templateo_engine.services.fsutil import purge_dir
    from templateo_engine.storage import save_bytes

    from templateo_engine.models import Asset

    w = int(spec.get("width") or (project.storyboard or {}).get("width") or 1080)
    h = int(spec.get("height") or (project.storyboard or {}).get("height") or 1920)
    dur = float(spec.get("duration") or 5.0)
    dur = max(1.0, min(dur, 30.0))
    fps = int(spec.get("fps") or 12)
    fps = max(6, min(fps, 30))
    engine = "three" if (spec.get("engine") or "canvas2d") == "three" else "canvas2d"

    code = generate_scene_code(db, spec, tenant_id=getattr(user, "tenant_id", None))
    html = wrap_scene(code, w, h, engine)

    tmp = Path(tempfile.mkdtemp(prefix="penclip_"))
    try:
        frames = render_frames(html, width=w, height=h, duration=dur, fps=fps,
                               workdir=tmp, engine=engine)
        clip = tmp / "clip.mp4"
        if not frames_to_clip(frames, fps, str(clip)):
            raise RuntimeError("动效帧合成 mp4 失败")
        info = ff.probe(str(clip))
        tag = uuid.uuid4().hex[:8]
        data = clip.read_bytes()
        stored, url = save_bytes(f"penclip_{tag}.mp4", data)
        asset = Asset(
            project_id=project.id, tenant_id=getattr(user, "tenant_id", None),
            kind="video", filename=f"penclip_{(spec.get('kind') or 'motion')[:12]}_{tag}.mp4",
            stored_name=stored, url=url, duration=info.get("duration") or dur,
            origin="penclip",
            origin_detail=(spec.get("text") or spec.get("description") or "")[:60],
        )
        db.add(asset)
        db.commit()
        db.refresh(asset)
        return asset
    finally:
        purge_dir(tmp)
