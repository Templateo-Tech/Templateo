"""FireRedASR 启动器 —— 在不改动第三方代码的前提下跑它的官方 CLI。

为什么需要它
------------
PyTorch 2.6+ 把 ``torch.load`` 的 ``weights_only`` 默认值改成了 True，
而 FireRedASR 的 checkpoint 里带一个 ``argparse.Namespace``（模型超参），
直接跑官方 CLI 会抛 ``UnpicklingError: Unsupported global: argparse.Namespace``。

这里在**运行前**把该全局加入安全清单（白名单只放 argparse.Namespace，
不是无条件 weights_only=False），然后照原样执行官方 ``speech2text.py``。
好处：vendor 里的第三方代码保持一字不改，升级/核对都方便。

用法与官方 CLI 完全一致：
    py -3.12 backend/services/firered_runner.py --asr_type aed \
        --model_dir <权重目录> --wav_scp <清单> --output <结果文件>
"""
from __future__ import annotations

import argparse
import runpy
import sys
from pathlib import Path

# 以脚本方式启动时，sys.path[0] 是本目录（backend/services），里面的 email.py
# 会遮蔽标准库 email，进而拖垮 urllib / torch 的导入。这里先把它摘掉。
_HERE = Path(__file__).resolve().parent
sys.path[:] = [p for p in sys.path
               if not (p and Path(p).resolve() == _HERE)]


def _allow_safe_globals() -> None:
    try:
        import torch
    except Exception:  # noqa: BLE001
        return
    try:
        add = getattr(torch.serialization, "add_safe_globals", None)
        if add:
            add([argparse.Namespace])
    except Exception:  # noqa: BLE001
        pass
    # 老版本 torch 没有 add_safe_globals，只能放宽默认值
    if not hasattr(torch.serialization, "add_safe_globals"):
        _orig = torch.load

        def _load(*a, **kw):
            kw.setdefault("weights_only", False)
            return _orig(*a, **kw)

        torch.load = _load


def main() -> int:
    _allow_safe_globals()
    home = Path(__file__).resolve().parents[1] / "vendor" / "FireRedASR"
    entry = home / "fireredasr" / "speech2text.py"
    if not entry.exists():
        print(f"找不到 FireRedASR 入口：{entry}", file=sys.stderr)
        return 2

    for p in (str(home), str(home / "fireredasr")):
        if p not in sys.path:
            sys.path.insert(0, p)

    sys.argv = [str(entry)] + sys.argv[1:]
    runpy.run_path(str(entry), run_name="__main__")
    return 0


if __name__ == "__main__":
    sys.exit(main())
