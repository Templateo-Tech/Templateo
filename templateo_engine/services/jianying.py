"""剪映（CapCut 国内版）工程导出 —— 让成片可以继续在剪映里改。

分工原则（和 video-shotcraft 的做法一致，见其 references/jianying-export.md）
--------------------------------------------------------------------------
| 层                | 剪映里的形态                  | 可编辑度
| 镜头内动效/转场    | 烘焙进底片（我们已渲好）        | 整段变速/调色
| 镜头边界          | 底片按镜头切段（同一文件多段）   | 变速/重排/删减
| 字幕              | 剪映原生文本轨                | 文字/字号/颜色/位置
| BGM               | 剪映音频轨（带音量）           | 替换/裁切/调音量

所以这里导出的不是「工程源码」，而是「可编辑的交付物」：
底片用**无字幕版**渲染（plate），字幕重建为剪映文本轨，音乐重建为音频轨。

依赖 pyJianYingDraft（Apache-2.0）。没装时明确报错并给出安装命令，不静默降级。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import unicodedata
import zipfile
from pathlib import Path

from templateo_engine.config import DATA_DIR

EXPORT_DIR = DATA_DIR / "exports"
_EXPORT_KEEP = 5  # 每次导出都复制整条成片进 Resources/，旧导出只保留最近 5 份


def _prune_exports(keep: int = _EXPORT_KEEP) -> None:
    """清理旧导出（草稿目录和 zip 各自保留最近 keep 份），防止磁盘无限增长。"""
    try:
        by_mtime = lambda p: p.stat().st_mtime  # noqa: E731
        dirs = sorted((p for p in EXPORT_DIR.iterdir() if p.is_dir()),
                      key=by_mtime, reverse=True)
        zips = sorted((p for p in EXPORT_DIR.iterdir() if p.suffix == ".zip"),
                      key=by_mtime, reverse=True)
        for stale in dirs[keep:]:
            shutil.rmtree(stale, ignore_errors=True)
        for stale in zips[keep:]:
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass

try:  # 可选依赖：装了才能导出
    import pyJianYingDraft as jyd

    AVAILABLE = True
    IMPORT_ERROR = ""
except Exception as exc:  # noqa: BLE001
    jyd = None  # type: ignore[assignment]
    AVAILABLE = False
    IMPORT_ERROR = f"{type(exc).__name__}: {exc}"


# --------------------------------------------------------------------------- #
# 环境探测
# --------------------------------------------------------------------------- #
def draft_roots() -> list[str]:
    """剪映草稿根目录候选（用户改过位置时以剪映「全局设置-草稿位置」为准）。"""
    env = os.getenv("JIANYING_DRAFT_ROOT")
    cands = [env] if env else []
    cands += [
        os.path.expandvars(r"%LOCALAPPDATA%\JianyingPro\User Data\Projects\com.lveditor.draft"),
        os.path.expanduser(r"~\JianyingPro Drafts"),
    ]
    out: list[str] = []
    for c in cands:
        if c and os.path.isdir(c) and c not in out:
            out.append(c)
    return out


def jianying_running() -> bool:
    if os.name != "nt":
        return False
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq JianyingPro.exe", "/NH"],
                             capture_output=True, text=True, errors="ignore",
                             timeout=15).stdout
        return "JianyingPro" in out
    except Exception:  # noqa: BLE001
        return False


def status() -> dict:
    roots = draft_roots()
    return {
        "available": AVAILABLE,
        "error": IMPORT_ERROR,
        "install_hint": "" if AVAILABLE else
        "py -3.12 -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple pyJianYingDraft pymediainfo imageio uiautomation",
        "draft_roots": roots,
        "running": jianying_running(),
        "can_install": bool(roots),
    }


# --------------------------------------------------------------------------- #
# 时间轴
# --------------------------------------------------------------------------- #
def shot_ranges(shots: list[dict], fps: int) -> tuple[list[dict], float]:
    """按渲染器的拼接逻辑还原每颗镜头在成片时间轴上的区间。

    转场有重叠，所以这里在**转场中点**切段：既不重叠，也不丢画面。
    """
    starts: list[float] = []
    cursor = 0.0
    for i, s in enumerate(shots):
        dur = float(s.get("duration") or 3.0)
        if i > 0:
            t = s.get("transition") or {}
            td = float(t.get("duration") or 0) if isinstance(t, dict) else 0.0
            ttype = (t.get("type") if isinstance(t, dict) else t) or "fade"
            if ttype == "cut":
                td = 0.0
            cursor -= td
            starts.append(cursor + td / 2)   # 转场中点
        else:
            starts.append(0.0)
        cursor += dur
    total = cursor

    ranges = []
    for i, st in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else total
        ranges.append({"index": i, "start": round(st, 3), "end": round(end, 3),
                       "duration": round(max(0.05, end - st), 3)})
    return ranges, round(max(0.05, total), 3)


def _us(sec: float) -> int:
    return int(round(max(0.0, sec) * 1_000_000))


def _rgb(hex_color: str) -> tuple[float, float, float]:
    h = (hex_color or "#FFFFFF").lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        return (int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0)
    except ValueError:
        return (1.0, 1.0, 1.0)


ALIGN_MAP = {"bottom": 1, "middle": 1, "top": 1}   # 位置交给 ClipSettings，这里只居中


def _text_style(style: dict, width: int, height: int):
    """把我们的 ASS 样式换算成剪映 TextStyle / ClipSettings。

    标定（参考 video-shotcraft 的 Mac 11.2 实测）：剪映 size ≈ 画布高度百分比，
    size 15 ≈ 150px @1080p → size = px * 100 / height。
    """
    font_px = float(style.get("font_size") or max(24, height * 0.045))
    size = round(font_px * 100.0 / max(1, height), 1)
    color = _rgb(style.get("color") or "#FFFFFF")
    ts = jyd.TextStyle(size=size, bold=bool(style.get("bold", True)), color=color,
                       align=1, auto_wrapping=True, max_line_width=0.86)

    # 底部字幕：屏幕 y ≈ height - margin_v - 半行高；剪映 transform_y 按半高归一
    margin = float(style.get("margin_v") or height * 0.08)
    pos = style.get("position") or "bottom"
    if pos == "top":
        y_px = margin + font_px * 0.6
    elif pos == "middle":
        y_px = height / 2
    else:
        y_px = height - margin - font_px * 0.6
    ty = max(-1.0, min(1.0, 1.0 - 2.0 * y_px / max(1, height)))
    cs = jyd.ClipSettings(transform_y=round(ty, 3))

    border = None
    if int(style.get("outline") or 0) > 0:
        border = jyd.TextBorder(color=_rgb(style.get("outline_color") or "#000000"),
                                alpha=1.0, width=float(style.get("outline") or 2) * 12)
    bg = None
    if style.get("box"):
        bg = jyd.TextBackground(color="".join(
            f"{int(c * 255):02X}" for c in _rgb(style.get("box_color") or "#000000")),
            alpha=float(style.get("box_alpha") or 0.6),
            round_radius=0.02, height=0.16, width=0.16)
    return ts, cs, border, bg


# --------------------------------------------------------------------------- #
# 导出
# --------------------------------------------------------------------------- #
def export(name: str, plate_path: str, shots: list[dict], subtitles: dict,
           music_path: str | None, width: int, height: int, fps: int,
           sub_style: dict | None = None, music_volume: float = 0.18) -> dict:
    """生成一个自包含的剪映草稿目录 + zip。"""
    if not AVAILABLE:
        return {"ok": False, "error": "未安装 pyJianYingDraft", "hint": status()["install_hint"]}
    if not Path(plate_path).exists():
        return {"ok": False, "error": f"底片不存在：{plate_path}"}

    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    safe = "".join(c for c in (name or "templateo") if c not in r'\/:*?"<>|').strip() or "templateo"
    bundle_dir = EXPORT_DIR / safe
    if bundle_dir.exists():
        shutil.rmtree(bundle_dir, ignore_errors=True)
    bundle_dir.mkdir(parents=True, exist_ok=True)

    # pyJianYingDraft 在 <folder>/<draft_name>/ 下写 draft_content.json
    folder = jyd.DraftFolder(str(bundle_dir))
    script = folder.create_draft(safe, int(width), int(height), fps=int(fps),
                                 allow_replace=True)

    track_video = script.append_track(jyd.TrackSpec(jyd.TrackType.video, name="底片"))
    track_text = script.append_track(jyd.TrackSpec(jyd.TrackType.text, name="字幕"))
    track_audio = None
    if music_path and Path(music_path).exists():
        track_audio = script.append_track(jyd.TrackSpec(jyd.TrackType.audio, name="BGM"))

    # 1) 底片按镜头切段
    ranges, total = shot_ranges(shots, fps)
    material = jyd.VideoMaterial(plate_path)
    seg_count = 0
    for r in ranges:
        st, du = _us(r["start"]), _us(r["end"]) - _us(r["start"])
        if du <= 1000:
            continue
        rng = jyd.Timerange(st, du)
        script.add_segment(jyd.VideoSegment(material, rng, source_timerange=rng),
                           track_video)
        seg_count += 1

    # 2) 字幕重建为文本轨
    from templateo_engine.services import subtitles as subs

    style = subs.resolve_style(sub_style if sub_style is not None
                               else (subtitles.get("style") or {}), height)
    segs = subs.normalize_segments(subtitles.get("segments") or [], total or None)
    text_count = 0
    if subtitles.get("enabled") and segs:
        ts, cs, border, bg = _text_style(style, width, height)
        for s in segs:
            st = _us(s["start"])
            du = max(200_000, _us(s["end"]) - st)
            text_count += 1
            script.add_segment(
                jyd.TextSegment(s["text"], jyd.Timerange(st, du),
                                style=ts, clip_settings=cs, border=border, background=bg),
                track_text)

    # 3) BGM
    audio_count = 0
    if track_audio is not None:
        am = jyd.AudioMaterial(str(music_path))
        du = min(int(am.duration), _us(total) if total else int(am.duration))
        script.add_segment(jyd.AudioSegment(am, jyd.Timerange(0, du),
                                            volume=float(music_volume or 0.18)),
                           track_audio)
        audio_count = 1

    script.save()

    # 4) 素材打包进草稿（自包含，换机器也不丢媒体）
    draft_dir = bundle_dir / safe
    bundled = _bundle_media(draft_dir)

    # 5) 打个 zip 方便下载
    zip_path = EXPORT_DIR / f"{safe}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for p in draft_dir.rglob("*"):
            z.write(p, p.relative_to(bundle_dir))
        readme = bundle_dir / "导出说明.txt"
        readme.write_text(
            "Templateo 剪映工程导出\n"
            "======================\n"
            "1. 关闭剪映专业版；\n"
            "2. 把本压缩包里的草稿目录整体放到剪映草稿根目录：\n"
            "   Windows: %LOCALAPPDATA%\\JianyingPro\\User Data\\Projects\\com.lveditor.draft\n"
            "   macOS:   ~/Movies/JianyingPro/User Data/Projects/com.lveditor.draft\n"
            "3. 打开剪映 → 草稿列表即可看到；若没刷新，进出一个旧草稿或重启剪映。\n\n"
            f"轨道：底片 {seg_count} 段 / 字幕 {text_count} 条 / BGM {audio_count} 条\n"
            f"总时长：{total:.2f}s · {width}×{height} @{fps}fps\n\n"
            "说明：\n"
            "· 转场与镜头内动效已烘焙进底片，剪映里只能整段变速/调色；\n"
            "· 字幕是剪映原生文本轨，文字/字号/颜色/位置都可以改；\n"
            "· 卡拉OK逐字高亮是 ASS 特性，剪映文本轨不支持，导出为整句。\n",
            encoding="utf-8")
        z.write(readme, readme.relative_to(bundle_dir))

    # 磁盘占用控制：旧导出（含整条成片副本）只留最近 N 份
    _prune_exports()

    return {
        "ok": True,
        "draft_dir": str(draft_dir),
        "zip": str(zip_path),
        "zip_name": zip_path.name,
        "tracks": {"video": seg_count, "text": text_count, "audio": audio_count},
        "duration": total,
        "bundled_media": bundled,
        "install_available": bool(draft_roots()),
    }


def _bundle_media(draft_dir: Path) -> int:
    """把 draft_content.json 里引用的媒体拷进 Resources/ 并改写路径。"""
    content_path = draft_dir / "draft_content.json"
    if not content_path.exists():
        return 0
    with open(content_path, encoding="utf-8") as f:
        content = json.load(f)
    res_dir = draft_dir / "Resources"
    res_dir.mkdir(parents=True, exist_ok=True)
    final_base = str((draft_dir / "Resources").resolve())
    used: set[str] = set()
    count = 0
    mapping: dict[str, str] = {}
    for kind in ("videos", "audios"):
        for m in content.get("materials", {}).get(kind, []):
            src = m.get("path") or ""
            if not src or src.startswith(final_base):
                continue
            if src not in mapping:
                base = Path(src).name
                key = unicodedata.normalize("NFC", base).casefold()
                if key in used:
                    stem, ext = os.path.splitext(base)
                    i = 2
                    while unicodedata.normalize("NFC", f"{stem}-{i}{ext}").casefold() in used:
                        i += 1
                    base = f"{stem}-{i}{ext}"
                    key = unicodedata.normalize("NFC", base).casefold()
                used.add(key)
                if Path(src).exists():
                    shutil.copy2(src, res_dir / base)
                    count += 1
                mapping[src] = str(res_dir / base)
            m["path"] = mapping[src]
    tmp = content_path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(content, f, ensure_ascii=False)
    os.replace(tmp, content_path)
    return count


# --------------------------------------------------------------------------- #
# 装进本机剪映草稿库
# --------------------------------------------------------------------------- #
def _safe_name(name: str, root: str) -> Path:
    if (not name or name in (".", "..") or "/" in name or "\\" in name
            or ":" in name or os.path.isabs(name)):
        raise ValueError(f"非法草稿名 {name!r}")
    target = Path(root) / name
    if Path(os.path.realpath(target)).parent != Path(os.path.realpath(root)):
        raise ValueError(f"草稿名逃逸草稿根目录：{target}")
    return target


def install(draft_dir: str, name: str, draft_root: str | None = None) -> dict:
    """把导出的草稿目录放进本机剪映草稿库（会先检查剪映是否在运行）。"""
    roots = draft_roots()
    root = draft_root or (roots[0] if roots else "")
    if not root:
        return {"ok": False, "error": "没找到剪映草稿目录。请在剪映「全局设置-草稿位置」查看后，"
                                     "设置环境变量 JIANYING_DRAFT_ROOT 再试，或直接手动解压 zip。"}
    if jianying_running():
        return {"ok": False, "error": "剪映正在运行，请先完全退出剪映再点安装"}

    try:
        target = _safe_name(name, root)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    src = Path(draft_dir)
    if not src.exists():
        return {"ok": False, "error": "草稿目录不存在，请先导出"}

    trash = Path(root) / ".tmpl-export-trash"
    trash.mkdir(parents=True, exist_ok=True)
    old = None
    if target.exists():
        import time

        old = trash / f"{name}.replaced-{time.strftime('%Y%m%d-%H%M%S')}"
        target.rename(old)

    # 拷贝到最终位置，并把媒体路径改写成最终目录（草稿自包含）
    shutil.copytree(src, target)
    content_path = target / "draft_content.json"
    if content_path.exists():
        try:
            with open(content_path, encoding="utf-8") as f:
                content = json.load(f)
            old_res = str((src / "Resources").resolve())
            new_res = str((target / "Resources").resolve())
            for kind in ("videos", "audios"):
                for m in content.get("materials", {}).get(kind, []):
                    p = m.get("path") or ""
                    if p.startswith(old_res):
                        m["path"] = p.replace(old_res, new_res)
            tmp = content_path.with_suffix(".json.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(content, f, ensure_ascii=False)
            os.replace(tmp, content_path)
        except Exception:  # noqa: BLE001
            pass

    if old:
        shutil.rmtree(old, ignore_errors=True)
    return {"ok": True, "installed_to": str(target),
            "note": "打开剪映即可在草稿列表看到；没刷新的话进出一个旧草稿或重启剪映。"}
