"""Premiere Pro 工程导出 —— FCPXML 1.9 + 分镜源片段（AI 剪辑结果进 PR 二次精修）。

与剪映导出的差异
----------------
* 每个镜头输出**独立干净片段**（运镜/时长已烘焙，无字幕、无转场、无调色链），
  在 PR 里可单独变速 / 调色 / 替换素材 / 重排 / 删除；
* 工程文件为 FCPXML 1.9（Premiere：文件 → 导入 → Final Cut Pro XML），
  DaVinci Resolve / Final Cut Pro 也可直接打开；
* 字幕以 SRT 交付（PR 可导入生成字幕轨），音乐为独立音轨，音量可再调；
* 媒体以**相对路径**引用（Resources/），整包解压后在 PR 里「链接媒体」一次即可。

产物结构（zip）::

    {name}.zip
    ├── project.fcpxml      # 工程文件（PR/FCP/Resolve 可导入）
    ├── Resources/
    │   ├── seg_000.mp4     # 镜头 1 干净片段（含运镜，无字幕）
    │   ├── seg_001.mp4
    │   └── music.mp3       # BGM（如有）
    ├── subtitles.srt       # 字幕（如项目有字幕）
    └── 导出说明.txt
"""
from __future__ import annotations

import datetime as dt
import shutil
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

from templateo_engine.config import DATA_DIR
from templateo_engine.services import ffmpeg as ff
from templateo_engine.services import renderer
from templateo_engine.services import subtitles as subs

PR_EXPORT_DIR = DATA_DIR / "exports_pr"
_EXPORT_KEEP = 5


# --------------------------------------------------------------------------- #
# FCPXML
# --------------------------------------------------------------------------- #
def _t(seconds: float) -> str:
    """FCPXML 时间格式（秒，如 3.5 -> '3.500s'）。"""
    return f"{max(0.0, float(seconds)):.3f}s"


def _fcpxml(name: str, w: int, h: int, fps: int,
            clips: list[dict], music: dict | None, total: float) -> str:
    fd = f"1/{fps}s"
    e = escape
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<!DOCTYPE fcpxml>',
        '<fcpxml version="1.9">',
        '  <resources>',
        f'    <format id="r1" name="FFVideoFormatCustom" frameDuration="{fd}" '
        f'width="{w}" height="{h}"/>',
    ]
    rid = 2
    clip_ids: list[str] = []
    for c in clips:
        cid = f"r{rid}"
        rid += 1
        clip_ids.append(cid)
        lines += [
            f'    <asset id="{cid}" name="{e(c["label"])}" start="0s" '
            f'duration="{_t(c["duration"])}" hasVideo="1" format="r1">',
            f'      <media-rep kind="original-media" src="{e(c["file"])}"/>',
            '    </asset>',
        ]
    music_id = None
    if music:
        music_id = f"r{rid}"
        lines += [
            f'    <asset id="{music_id}" name="{e(music["name"])}" start="0s" '
            f'duration="{_t(music["duration"])}" hasAudio="1">',
            f'      <media-rep kind="original-media" src="{e(music["file"])}"/>',
            '    </asset>',
        ]
    lines += [
        '  </resources>',
        '  <library>',
        '    <event name="Templateo">',
        f'      <project name="{e(name)}">',
        f'        <sequence format="r1" duration="{_t(total)}" tcStart="0s">',
        '          <spine>',
    ]
    off = 0.0
    for i, c in enumerate(clips):
        lines.append(
            f'            <asset-clip ref="{clip_ids[i]}" name="{e(c["label"])}" '
            f'offset="{_t(off)}" start="0s" duration="{_t(c["duration"])}"/>')
        off += float(c["duration"])
    if music_id:
        lines.append(
            f'            <audio ref="{music_id}" name="BGM" role="music" lane="-1" '
            f'offset="0s" start="0s" duration="{_t(total)}"/>')
    lines += [
        '          </spine>',
        '        </sequence>',
        '      </project>',
        '    </event>',
        '  </library>',
        '</fcpxml>',
    ]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# prune (与剪映导出一致：草稿目录和 zip 各留最近 N 份)
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# EDL（CMX3600）—— DaVinci Resolve 原生导入，PR 也可用
# --------------------------------------------------------------------------- #
def _tc(seconds: float, fps: int) -> str:
    # 半进舍入（不用 round 的银行家舍入，避免 62.5 帧 -> 62 的边界漂移）
    frames = max(0, int(float(seconds) * fps + 0.5))
    f_per_s = max(1, int(round(fps)))
    hh, rem = divmod(frames, f_per_s * 3600)
    mm, rem = divmod(rem, f_per_s * 60)
    ss, ff = divmod(rem, f_per_s)
    return f"{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}"


def _edl(name: str, fps: int, clips: list[dict]) -> str:
    """CMX3600 EDL：每个镜头一段，V 轨顺序排列。"""
    lines = [f"TITLE: {name}", "FCM: NON-DROP FRAME", ""]
    rec = 0.0
    for i, c in enumerate(clips, 1):
        dur = float(c.get("duration") or 3.0)
        src_in, src_out = 0.0, dur
        lines.append(
            f"{i:03d}  AX       V     C        "
            f"{_tc(src_in, fps)} {_tc(src_out, fps)} {_tc(rec, fps)} {_tc(rec + dur, fps)}")
        lines.append(f"* FROM CLIP NAME: {Path(c['file']).name}")
        lines.append("")
        rec += dur
    return "\n".join(lines)


def _prune_exports(keep: int = _EXPORT_KEEP) -> None:
    try:
        by_mtime = lambda p: p.stat().st_mtime  # noqa: E731
        dirs = sorted((p for p in PR_EXPORT_DIR.iterdir() if p.is_dir()),
                      key=by_mtime, reverse=True)
        zips = sorted((p for p in PR_EXPORT_DIR.iterdir() if p.suffix == ".zip"),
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


# --------------------------------------------------------------------------- #
# public entry
# --------------------------------------------------------------------------- #
def export(name: str, storyboard: dict,
           asset_paths: dict[str, tuple[str, str]],
           on_progress=None, doc_md: str | None = None) -> dict:
    """生成 Premiere 可导入的工程包。

    ``asset_paths``: {asset_id: (abs_path, kind)}，与渲染入口一致。
    ``doc_md``: 项目说明文档（商业化声明/来源清单），随包交付。
    """
    w = int(storyboard.get("width") or 1080)
    h = int(storyboard.get("height") or 1920)
    fps = int(storyboard.get("fps") or 25)
    shots = [s for s in storyboard.get("shots", []) if s.get("asset_id")]
    if not shots:
        return {"ok": False, "error": "分镜中没有绑定素材的镜头"}

    PR_EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    safe = "".join(c for c in (name or "templateo") if c not in r'\/:*?"<>|').strip() or "templateo"
    bundle = PR_EXPORT_DIR / safe
    if bundle.exists():
        shutil.rmtree(bundle, ignore_errors=True)
    res_dir = bundle / "Resources"
    res_dir.mkdir(parents=True, exist_ok=True)

    clips: list[dict] = []
    try:
        # 1) 每个镜头渲染成干净片段（运镜烘焙、无字幕/转场 —— PR 里自由重排）
        for i, shot in enumerate(shots):
            aid = shot["asset_id"]
            if aid not in asset_paths:
                continue
            path, kind = asset_paths[aid]
            out = res_dir / f"seg_{i:03d}.mp4"
            ok, log = renderer._render_shot_clip(shot, path, kind, w, h, fps, str(out))
            if not ok:
                return {"ok": False, "error": f"镜头 {i + 1} 片段生成失败: {(log or '')[-200:]}"}
            clips.append({"file": f"Resources/{out.name}", "duration": float(shot.get("duration") or 3.0),
                          "label": f"镜头 {i + 1}"})
            if on_progress:
                on_progress(int(5 + 55 * (i + 1) / len(shots)), f"生成镜头片段 {i + 1}/{len(shots)}")
        if not clips:
            return {"ok": False, "error": "没有可用的镜头片段"}

        total = sum(c["duration"] for c in clips)

        # 2) BGM
        music = None
        music_id = (storyboard.get("music") or {}).get("asset_id")
        if music_id and music_id in asset_paths:
            msrc, _kind = asset_paths[music_id]
            if Path(msrc).exists():
                ext = Path(msrc).suffix or ".mp3"
                mdest = res_dir / f"music{ext}"
                shutil.copyfile(msrc, mdest)
                music = {"file": f"Resources/{mdest.name}", "name": f"music{ext}",
                         "duration": float(ff.probe(str(mdest)).get("duration") or total)}

        # 3) 字幕 SRT
        if on_progress:
            on_progress(75, "生成工程文件")
        srt_name = ""
        segs = subs.normalize_segments((storyboard.get("subtitles") or {}).get("segments") or [])
        if segs:
            srt_name = "subtitles.srt"
            (bundle / srt_name).write_text(subs.to_srt(segs), encoding="utf-8")

        # 4) FCPXML + EDL + 说明
        (bundle / "project.fcpxml").write_text(
            _fcpxml(safe, w, h, fps, clips, music, total), encoding="utf-8")
        (bundle / "project.edl").write_text(
            _edl(safe, fps, clips), encoding="utf-8")
        (bundle / "导出说明.txt").write_text(
            "Templateo · 剪辑工程导出（Premiere Pro / DaVinci Resolve）\n"
            "================================================\n"
            "导入步骤（二选一）：\n"
            "1. 解压 zip 到本地目录（保持 Resources/ 与工程文件同级）；\n"
            "2a. Premiere Pro：文件 → 导入 → 选择 project.fcpxml\n"
            "2b. DaVinci Resolve：文件 → 导入 → 时间线 → 导入 AAF/EDL/XML →\n"
            "    选 project.edl（或 project.fcpxml，Resolve 两者都支持）；\n"
            "3. 若提示媒体离线：右键片段 → 链接媒体，指向 Resources/ 目录一次即可。\n\n"
            "内容说明：\n"
            "· 每个「镜头 N」是一个独立片段（运镜已烘焙，无字幕无转场），可单独\n"
            "  变速/调色/替换/重排/删除 —— 这就是 AI 剪辑的二次修改点；\n"
            "· BGM 为独立音轨（role=music），音量可在软件里再调；\n"
            "· 转场未写入工程（软件里自行添加或保持硬切）；\n"
            + (f"· 字幕在 subtitles.srt，可导入生成字幕轨；\n" if srt_name else "")
            + f"\n镜头 {len(clips)} 个 · 总时长 {total:.1f}s · {w}×{h} @{fps}fps\n",
            encoding="utf-8")

        if doc_md:
            (bundle / "视频说明文档.md").write_text(doc_md, encoding="utf-8")

        # 5) zip
        if on_progress:
            on_progress(90, "打包 zip")
        zip_path = PR_EXPORT_DIR / f"{safe}.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            for p in bundle.rglob("*"):
                if p.is_file():
                    z.write(p, p.relative_to(bundle))

        _prune_exports()
        if on_progress:
            on_progress(100, "完成")
        return {
            "ok": True,
            "draft_dir": str(bundle),
            "zip": str(zip_path),
            "zip_name": zip_path.name,
            "fcpxml": "project.fcpxml",
            "edl": "project.edl",
            "tracks": {"video": len(clips), "text": len(segs), "audio": 1 if music else 0},
            "duration": round(total, 2),
            "exported_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        }
    except Exception:
        # 半成品目录不留垃圾
        shutil.rmtree(bundle, ignore_errors=True)
        raise
