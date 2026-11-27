"""项目封面：从镜头素材生成封面图（用户可指定哪个镜头做封面）。

规则
----
* 分镜里 ``cover_shot_id`` 指定的镜头优先；没指定就取**第一个镜头**（开头）。
* 图片素材直接缩放；视频素材抽 0.5s（或时长 10%）处一帧。
* 封面写入 THUMB_DIR，文件名带时间戳防浏览器缓存旧图；同项目旧封面自动清理。
"""
from __future__ import annotations

import glob
import os
from pathlib import Path

from templateo_engine.config import THUMB_DIR
from templateo_engine.services import ffmpeg as ff

_W = 480  # 列表卡片宽度足够


def _extract(src: str, kind: str, out: str) -> bool:
    if kind == "image":
        code, _ = ff.run(["-y", "-i", src, "-vf",
                          f"scale={_W}:-2:force_original_aspect_ratio=decrease,"
                          f"pad=ceil(iw/2)*2:ceil(ih/2)*2",  # 兜底防奇数
                          "-frames:v", "1", out])
        if code != 0:
            code, _ = ff.run(["-y", "-i", src, "-vf", f"scale={_W}:-2",
                              "-frames:v", "1", out])
        return code == 0
    # 视频：尽量取开头偏后一点的帧（避开纯黑首帧）
    dur = (ff.probe(src).get("duration") or 0) or 0
    ss = 0.5 if dur >= 1.5 else min(0.1, max(0.0, dur * 0.1))
    code, _ = ff.run(["-y", "-ss", f"{ss:.2f}", "-i", src, "-frames:v", "1",
                      "-vf", f"scale={_W}:-2", out])
    return code == 0


def make_cover(board: dict, asset_paths: dict[str, tuple[str, str]],
               project_id: str) -> str | None:
    """生成项目封面，返回 URL（/thumbs/...）。无可用水源时返回 None。"""
    shots = board.get("shots") or []
    cover_id = board.get("cover_shot_id")
    shot = next((s for s in shots if s.get("id") == cover_id and s.get("asset_id")), None)
    if shot is None:
        shot = next((s for s in shots if s.get("asset_id")), None)
    if not shot:
        return None
    aid = shot["asset_id"]
    if aid not in asset_paths:
        return None
    src, kind = asset_paths[aid]
    if not src or not Path(src).exists():
        return None

    THUMB_DIR.mkdir(parents=True, exist_ok=True)
    import time
    out = THUMB_DIR / f"cover_{project_id}_{int(time.time() * 1000)}.jpg"
    if not _extract(src, kind, str(out)):
        return None
    # 清理同项目旧封面（只留最新一张）
    for old in glob.glob(str(THUMB_DIR / f"cover_{project_id}_*.jpg")):
        if os.path.abspath(old) != os.path.abspath(str(out)):
            try:
                os.remove(old)
            except OSError:
                pass
    return f"/thumbs/{out.name}"
