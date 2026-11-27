"""最小闭环示例：生成测试素材 → 规则分镜 → 渲染出片（纯库调用，不走 HTTP）。

运行（在 oss/ 目录下）：
    python examples/render_demo.py
产物：./data/renders/demo_*.mp4
"""
from __future__ import annotations

import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # 便于未安装时直接跑

from templateo_engine.config import DATA_DIR, UPLOAD_DIR
from templateo_engine.services import ffmpeg as ff
from templateo_engine.services import renderer


def make_clip(name: str, color: str, seconds: float = 3.0) -> str:
    out = UPLOAD_DIR / name
    ff.run(["-y", "-f", "lavfi", "-i",
            f"testsrc=size=1080x1920:rate=25:duration={seconds}",
            "-vf", f"colorchannelmixer=rr=0.9:gg=0.8:bb=0.7", "-c:v", "libx264",
            str(out)], timeout=120)
    return str(out)


def main() -> None:
    p1 = make_clip(f"demo_{uuid.uuid4().hex[:6]}_a.mp4", "red")
    p2 = make_clip(f"demo_{uuid.uuid4().hex[:6]}_b.mp4", "blue")
    board = {
        "title": "引擎演示", "ratio": "9:16", "width": 1080, "height": 1920, "fps": 25,
        "style": {},
        "shots": [
            {"id": "sh_1", "asset_id": "a1", "duration": 2.2, "motion": "zoom_in",
             "transition": {"type": "fade", "duration": 0.4, "modifiers": []},
             "text": "前3秒给结论"},
            {"id": "sh_2", "asset_id": "a2", "duration": 2.8, "motion": "pan_right",
             "transition": {"type": "cut", "duration": 0, "modifiers": []},
             "text": "CTA 收尾"},
        ],
    }
    asset_paths = {"a1": (p1, "video"), "a2": (p2, "video")}
    out_name = f"demo_{uuid.uuid4().hex[:6]}"
    print("rendering …")
    result = renderer.render(board, asset_paths, out_name, transitions=True,
                             on_progress=lambda pct, msg: print(f"  [{pct:3d}%] {msg}"))
    if result.get("ok"):
        print(f"OK → {result['output_path']}  ({result['total_duration']}s)")
    else:
        print("FAILED:", result.get("error"))
        sys.exit(1)


if __name__ == "__main__":
    main()
