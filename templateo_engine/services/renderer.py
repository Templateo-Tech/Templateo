"""Real video composition with ffmpeg.

Pipeline
--------
  1. per-shot clip  : Ken-Burns / pan motion over uploaded media
  2. stitch         : pairwise xfade (58 transitions) or hard cut
  3. grade+fx       : 调色链（模式矩阵的 grade）+ 全片叠加层 + 衔接点时间窗特效
                      （白闪/黑闪/双闪/冲击推近/震动/数码撕裂/模糊冲击/微旋转）
  4. subtitles      : ASS burn-in（样式预设来自字幕模式）
  5. audio          : music bed + TTS stems, loudness-normalised to -14 LUFS

全部是 ffmpeg 滤镜图在用户自己的素材上做的真实合成 —— 这也是「纯系统转场」：
零 AI、可复现、参数完全可控。
"""
from __future__ import annotations

import os

from templateo_engine.services.fsutil import purge_dir
from pathlib import Path

from templateo_engine.config import RENDER_DIR, SUBS_DIR, THUMB_DIR
from templateo_engine.services import effects
from templateo_engine.services import ffmpeg as ff
from templateo_engine.services import subtitles as subs

# 滤镜能力缓存：某些构建缺滤镜时，单独降级而不是让整片渲染失败
_CAP: dict[str, bool] = {}


def _filter_ok(expr: str, w: int = 0, h: int = 0) -> bool:
    key = f"{w}x{h}|{expr}"
    if key in _CAP:
        return _CAP[key]
    # 探测画布要覆盖成片尺寸：crop/scale 目标可能就是成片尺寸，
    # 画布太小会把 4K 等大尺寸滤镜误判为「不支持」而静默丢效果
    cw = max(1920, w) + 128 >> 1 << 1
    ch = max(1920, h) + 128 >> 1 << 1
    code, _ = ff.run(["-v", "error", "-y", "-f", "lavfi",
                      "-i", f"color=c=black:s={cw}x{ch}:d=0.4:r=25",
                      "-vf", expr, "-frames:v", "4", "-f", "null", "-"])
    _CAP[key] = code == 0
    return _CAP[key]


def _filter_chain_safe(chain: list[str], w: int = 0, h: int = 0) -> tuple[list[str], list[str]]:
    """逐条探测，剔掉不支持的那一条，返回 (可用链, 被剔除的)。"""
    keep: list[str] = []
    dropped: list[str] = []
    for f in chain:
        if _filter_ok(f, w, h):
            keep.append(f)
        else:
            dropped.append(f)
    return keep, dropped


# --------------------------------------------------------------------------- #
# per-shot clip
# --------------------------------------------------------------------------- #
def _motion_filter(motion: str, w: int, h: int, duration: float, fps: int) -> str:
    frames = max(1, int(round(duration * fps)))
    big_w, big_h = w * 2, h * 2
    base = (f"scale={big_w}:{big_h}:force_original_aspect_ratio=increase,"
            f"crop={big_w}:{big_h}")
    if motion == "static":
        return f"{base},zoompan=z=1.02:x='(iw-iw/zoom)/2':y='(ih-ih/zoom)/2':d={frames}:s={w}x{h}:fps={fps},format=yuv420p"
    if motion == "zoom_out":
        return f"{base},zoompan=z='if(eq(on,0),1.28,max(1.001,zoom-0.0016))':x='(iw-iw/zoom)/2':y='(ih-ih/zoom)/2':d={frames}:s={w}x{h}:fps={fps},format=yuv420p"
    if motion == "pan_left":
        return f"{base},zoompan=z=1.18:x='(iw-iw/zoom)*(1-on/{frames})':y='(ih-ih/zoom)/2':d={frames}:s={w}x{h}:fps={fps},format=yuv420p"
    if motion == "pan_right":
        return f"{base},zoompan=z=1.18:x='(iw-iw/zoom)*(on/{frames})':y='(ih-ih/zoom)/2':d={frames}:s={w}x{h}:fps={fps},format=yuv420p"
    z = "min(zoom+0.0016,1.28)"
    return f"{base},zoompan=z='{z}':x='(iw-iw/zoom)/2':y='(ih-ih/zoom)/2':d={frames}:s={w}x{h}:fps={fps},format=yuv420p"


def _video_fit_filter(w: int, h: int, duration: float, fps: int,
                      src_in: float = 0.0, src_out: float | None = None) -> str:
    parts = [f"scale={w}:{h}:force_original_aspect_ratio=increase", f"crop={w}:{h}"]
    # 时间线指令的裁剪点：从素材 src_in 起取（src_out 可选上界）
    if src_in and src_in > 0:
        parts.append(f"trim=start={src_in:.3f}")
    if src_out and src_out > 0:
        parts.append(f"trim=end={src_out:.3f}")
    parts += [f"fps={fps}", f"trim=duration={duration}",
              "setpts=PTS-STARTPTS", "format=yuv420p"]
    return ",".join(parts)


def _render_shot_clip(shot: dict, asset_path: str, kind: str, w: int, h: int,
                      fps: int, out_path: str) -> tuple[bool, str]:
    duration = effects.shot_duration(shot.get("duration"))
    motion = shot.get("motion", "zoom_in")
    if kind == "image":
        vf = _motion_filter(motion, w, h, duration, fps)
        args = ["-y", "-loop", "1", "-i", asset_path, "-t", f"{duration:.3f}",
                "-vf", vf, *_enc(out_path)]
    else:
        try:
            src_in = float(shot.get("src_in") or 0)
        except (TypeError, ValueError):
            src_in = 0.0
        src_out = shot.get("src_out")
        try:
            src_out = float(src_out) if src_out is not None else None
        except (TypeError, ValueError):
            src_out = None
        vf = _video_fit_filter(w, h, duration, fps, src_in=src_in, src_out=src_out)
        args = ["-y", "-i", asset_path, "-t", f"{duration:.3f}",
                "-vf", vf, *_enc(out_path)]
    code, log = ff.run(args)
    return code == 0, log


# --------------------------------------------------------------------------- #
# stitching
# --------------------------------------------------------------------------- #
def _enc(args_out: str) -> list[str]:
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-pix_fmt", "yuv420p", "-an", args_out]


def _concat(paths: list[str], out: str) -> bool:
    listing = Path(out).with_suffix(".txt")
    listing.write_text("\n".join(f"file '{Path(p).as_posix()}'" for p in paths), encoding="utf-8")
    code, _ = ff.run(["-y", "-f", "concat", "-safe", "0", "-i", str(listing), *_enc(out)])
    try:
        listing.unlink(missing_ok=True)
    except Exception:
        pass
    return code == 0


def _xfade_pair(a: str, b: str, out: str, xfade_name: str | None, dur: float) -> bool:
    if not xfade_name or dur <= 0.01:
        return _concat([a, b], out)
    a_dur = ff.probe(a).get("duration") or 3.0
    b_dur = ff.probe(b).get("duration") or 3.0
    # 双侧截断（与 _stitch_one_pass 一致），短镜头时不让转场吃掉整个片段
    d = min(dur, max(0.05, a_dur - 0.08), max(0.05, b_dur - 0.08))
    offset = max(0.05, a_dur - d)
    if offset <= 0.02:
        return _concat([a, b], out)
    fc = (f"[0:v][1:v]xfade=transition={xfade_name}:duration={d:.3f}:"
          f"offset={offset:.3f},format=yuv420p[v]")
    code, _ = ff.run(["-y", "-i", a, "-i", b, "-filter_complex", fc,
                      "-map", "[v]", *_enc(out)])
    return code == 0


def _stitch_one_pass(clips: list[str], trans: list[dict], out: str) -> bool:
    """一次性 filter_complex 链式拼接（xfade 与硬切 concat 混合），只编码一遍。

    对比旧的两两拼接：后者第 i 次要把已累计的 i 个镜头长的成片重新编码，
    总编码量是 O(N²)；这里所有输入只进一次编码器。
    失败时返回 False，由调用方退回两两拼接兜底。
    """
    if len(clips) < 2:
        return False
    durs: list[float] = []
    for c in clips:
        d = ff.probe(c).get("duration")
        if not d or float(d) <= 0:
            return False
        durs.append(float(d))

    inputs: list[str] = []
    for c in clips:
        inputs += ["-i", c]

    graph: list[str] = []
    run_len = durs[0]
    prev = "[0:v]"
    for k in range(1, len(clips)):
        spec = trans[k - 1] if k - 1 < len(trans) else {}
        name = effects.XFADE.get(spec.get("type") or "")
        td = float(spec.get("duration") or 0)
        if name and td > 0.01:
            # 转场时长不能超过前后片段可让出的余量
            td = min(td, max(0.05, run_len - 0.08), max(0.05, durs[k] - 0.08))
            offset = run_len - td
            if offset <= 0.02:
                graph.append(f"{prev}[{k}:v]concat=n=2:v=1:a=0[v{k}]")
                run_len += durs[k]
            else:
                graph.append(f"{prev}[{k}:v]xfade=transition={name}:"
                             f"duration={td:.3f}:offset={offset:.3f}[v{k}]")
                run_len = run_len + durs[k] - td
        else:
            graph.append(f"{prev}[{k}:v]concat=n=2:v=1:a=0[v{k}]")
            run_len += durs[k]
        prev = f"[v{k}]"
    graph.append(f"{prev}format=yuv420p[vout]")

    code, _ = ff.run(["-y", *inputs, "-filter_complex", ";".join(graph),
                      "-map", "[vout]", *_enc(out)])
    return code == 0


# --------------------------------------------------------------------------- #
# grade + composable effects
# --------------------------------------------------------------------------- #
def build_effect_chain(storyboard: dict, shots: list[dict], w: int, h: int) -> list[str]:
    style = effects.normalize_style(storyboard.get("style"))
    chain: list[str] = []
    # 全片叠加层（风格挂的 + 镜头显式要求的）
    total = sum(effects.shot_duration(s.get("duration")) for s in shots)
    badge = str(storyboard.get("badge_text") or storyboard.get("title") or "")
    chain.extend(effects.film_filter_chain(
        effects.film_modifiers(shots, style), w, h, total=total, badge_text=badge))
    # 衔接点时间窗特效
    for ev in effects.boundary_events(shots, style):
        chain.extend(effects.event_filter_chain(ev, w, h))
    # 调色放最后：前面特效产生的噪点/抖动也会被一起统一影调
    chain.extend(effects.grade_chain(style))
    return chain


def _apply_grading(src: str, out: str, chain: list[str],
                   w: int = 0, h: int = 0) -> tuple[bool, str, list[str]]:
    keep, dropped = _filter_chain_safe(chain, w, h)
    if not keep:
        shutil.copyfile(src, out)
        return True, "无可应用的滤镜", dropped
    code, log = ff.run(["-y", "-i", src, "-vf", ",".join(keep), *_enc(out)])
    if code != 0:
        # 整条链失败 → 退回逐条尝试，尽量保住能用的效果
        shutil.copyfile(src, out)
        good: list[str] = []
        for f in keep:
            trial = ",".join(good + [f])
            code2, _ = ff.run(["-y", "-i", src, "-vf", trial, *_enc(out)])
            if code2 == 0:
                good.append(f)
            else:
                dropped.append(f)
        if good:
            code3, log = ff.run(["-y", "-i", src, "-vf", ",".join(good), *_enc(out)])
            if code3 != 0:
                shutil.copyfile(src, out)
                return True, "调色失败，已跳过滤镜", dropped
        return True, f"部分特效降级（剔除 {len(dropped)} 条滤镜）", dropped
    return True, "", dropped


# --------------------------------------------------------------------------- #
# subtitles
# --------------------------------------------------------------------------- #
def _escape_filter_path(p: str) -> str:
    p = p.replace("\\", "/").replace(":", "\\:")
    return p


def _burn_subtitles(src: str, out: str, ass_path: str) -> tuple[bool, str]:
    vf = f"ass='{_escape_filter_path(ass_path)}'"
    code, log = ff.run(["-y", "-i", src, "-vf", vf, *_enc(out)])
    return code == 0, log


# --------------------------------------------------------------------------- #
# audio
# --------------------------------------------------------------------------- #
def _attach_audio(video: str, music: str | None, volume: float, out: str,
                  tts_tracks: list[tuple[str, float]] | None = None) -> tuple[bool, str]:
    tts_tracks = tts_tracks or []
    inputs = ["-i", video]
    graph: list[str] = []
    aidx = 1
    labels: list[str] = []

    if music:
        inputs += ["-stream_loop", "-1", "-i", music]
        graph.append(f"[{aidx}:a]volume={volume:.3f}[bg]")
        labels.append("[bg]")
        aidx += 1
    for path, delay in tts_tracks:
        inputs += ["-i", path]
        graph.append(f"[{aidx}:a]adelay={int(delay * 1000)}|{int(delay * 1000)}[v{aidx}]")
        labels.append(f"[v{aidx}]")
        aidx += 1

    if not labels:
        code, log = ff.run(["-y", *inputs, "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                            "-shortest", "-map", "0:v", "-map", f"{aidx}:a",
                            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", out])
        return code == 0, log

    amix_in = "".join(labels)
    graph.append(f"{amix_in}amix=inputs={len(labels)}:duration=longest:dropout_transition=0,"
                 f"loudnorm=I=-14:TP=-1.5:LRA=11[aout]")
    code, log = ff.run(["-y", *inputs, "-filter_complex", ";".join(graph),
                        "-map", "0:v", "-map", "[aout]", "-shortest",
                        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", out])
    return code == 0, log


def _thumb(video: str, out: str) -> None:
    ff.run(["-y", "-ss", "0.3", "-i", video, "-frames:v", "1", "-vf", "scale=540:-2", out])


# --------------------------------------------------------------------------- #
# public entry
# --------------------------------------------------------------------------- #
def render(storyboard: dict, asset_paths: dict[str, tuple[str, str]],
           out_name: str, transitions: bool = True,
           on_progress=None) -> dict:
    w = int(storyboard.get("width") or 1080)
    h = int(storyboard.get("height") or 1920)
    fps = int(storyboard.get("fps") or 25)
    shots = [s for s in storyboard.get("shots", []) if s.get("asset_id")]

    if not shots:
        return {"ok": False, "error": "分镜中没有可用的画面素材，请先上传并绑定素材。"}

    work = RENDER_DIR / f"work_{os.getpid()}_{abs(hash(out_name)) % 99999}"
    work.mkdir(parents=True, exist_ok=True)
    clips: list[str] = []
    rendered_shots: list[dict] = []  # 与 clips 一一对应（跳过素材缺失的镜头）

    try:
        # ---- 1. per-shot clips
        for i, shot in enumerate(shots):
            aid = shot["asset_id"]
            if aid not in asset_paths:
                continue
            path, kind = asset_paths[aid]
            clip = str(work / f"clip_{i:02d}.mp4")
            ok, log = _render_shot_clip(shot, path, kind, w, h, fps, clip)
            if not ok:
                raise RuntimeError(f"镜头 {i + 1} 渲染失败: {log[-300:]}")
            clips.append(clip)
            rendered_shots.append(shot)
            if on_progress:
                on_progress(int(5 + 50 * (i + 1) / len(shots)), f"合成镜头 {i + 1}/{len(shots)}")

        if not clips:
            return {"ok": False, "error": "没有成功渲染的镜头"}

        # ---- 2. stitch（转场/特效一律基于 rendered_shots，与 clips 对齐）
        if len(clips) == 1:
            stitched = clips[0]
        elif transitions:
            trans = [effects.normalize_transition(rendered_shots[i].get("transition"))
                     for i in range(1, len(rendered_shots))]
            stitched = str(work / "stitched.mp4")
            if _stitch_one_pass(clips, trans, stitched):
                if on_progress:
                    on_progress(62, "拼接转场（单次编码）")
            else:
                # 一次性拼接失败（个别滤镜/参数不被 ffmpeg 支持）→ 退回两两拼接
                current = clips[0]
                for i in range(1, len(clips)):
                    spec = trans[i - 1]
                    nxt = str(work / f"stitch_{i}.mp4")
                    if not _xfade_pair(current, clips[i], nxt,
                                       effects.XFADE.get(spec["type"]), spec["duration"]):
                        _concat([current, clips[i]], nxt)
                    current = nxt
                    if on_progress:
                        on_progress(int(55 + 12 * i / len(clips)), f"拼接转场 {i}/{len(clips) - 1}")
                stitched = current
        else:
            stitched = str(work / "concat.mp4")
            _concat(clips, stitched)

        if on_progress:
            on_progress(70, "调色与特效")

        # ---- 3. grade + effects
        chain = build_effect_chain(storyboard, rendered_shots, w, h)
        graded = str(work / "graded.mp4")
        ok, glog, dropped = _apply_grading(stitched, graded, chain, w, h)
        if not ok:
            shutil.copyfile(stitched, graded)
            glog = "调色失败，跳过滤镜"

        # ---- 4. subtitles
        sub_info: dict = {}
        final_video = graded
        sub_cfg = dict(storyboard.get("subtitles") or {})
        segs = subs.normalize_segments(sub_cfg.get("segments") or [])
        if sub_cfg.get("enabled") and segs:
            if on_progress:
                on_progress(78, "烧录字幕")
            paths = subs.write_files(segs, SUBS_DIR, out_name, w, h,
                                     style=sub_cfg.get("style") or {},
                                     want_srt=True, want_ass=True)
            sub_info = {
                "srt": f"/subs/{Path(paths['srt']).name}",
                "ass": f"/subs/{Path(paths['ass']).name}",
                "count": len(segs),
                "source": sub_cfg.get("source") or "script",
                "preset": (subs.resolve_style(sub_cfg.get("style"), h)).get("preset"),
            }
            burned = str(work / "subbed.mp4")
            okb, blog = _burn_subtitles(graded, burned, paths["ass"])
            if okb:
                final_video = burned
            else:
                sub_info["burn_error"] = ("字幕烧录失败，已跳过：" + (blog or "")[-300:])

        if on_progress:
            on_progress(85, "混流音频 / 响度归一")

        # ---- 5. audio
        music = storyboard.get("music") or {}
        music_id = music.get("asset_id")
        music_path = asset_paths.get(music_id, (None, None))[0] if music_id else None

        final = str(RENDER_DIR / f"{out_name}.mp4")
        oka, alog = _attach_audio(final_video, music_path,
                                  float(music.get("volume", 0.18)), final)
        if not oka:
            shutil.copyfile(final_video, final)
            alog = "音频混流失败，已输出无音轨成片\n" + (alog or "")[-800:]

        # AIGC 标识写入容器元数据（合规凭证核验项；失败不阻塞出片）
        tagged = str(RENDER_DIR / f"{out_name}.tag.mp4")
        code_t, _ = ff.run(["-y", "-i", final, "-c", "copy",
                            "-metadata", "comment=AI-Generated: Templateo (AIGC)",
                            "-metadata", "encoder=Templateo", tagged])
        if code_t == 0 and Path(tagged).exists():
            os.replace(tagged, final)
        else:
            Path(tagged).unlink(missing_ok=True)

        thumb = str(THUMB_DIR / f"{out_name}.jpg")
        _thumb(final, thumb)

        total = ff.probe(final).get("duration") or 0
        style = effects.normalize_style(storyboard.get("style"))
        if on_progress:
            on_progress(100, "完成")
        return {
            "ok": True, "output_path": final, "thumb_path": thumb,
            "total_duration": round(total, 2),
            "log": (glog + alog)[-1500:],
            "subtitles": sub_info,
            "effects_applied": {
                "style": style,
                "film": effects.film_modifiers(rendered_shots, style),
                "boundary_events": len(effects.boundary_events(rendered_shots, style)),
                "dropped_filters": dropped[:8],
            },
        }
    finally:
        purge_dir(work)
