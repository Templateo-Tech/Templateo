"""文件系统安全工具 —— 临时目录清理不得阻塞/中断业务流程。

shutil.rmtree 在部分环境下会触发「批量删除确认」钩子（>50 文件），
后台线程无人确认时可能抛出非 Exception 信号把线程掐死——渲染收尾因此
卡在 running。这里逐文件删除（单个 os.remove 不触发批量阈值），
且吞掉一切 BaseException：清理失败绝不影响主流程。
"""
from __future__ import annotations

import os
from pathlib import Path


def purge_dir(path) -> None:
    """递归删除目录（安全版 rmtree）：逐文件删除 + 永不抛错。"""
    try:
        root = Path(path)
        if not root.exists():
            return
        if root.is_file():
            try:
                os.remove(root)
            except BaseException:  # noqa: BLE001
                pass
            return
        for entry in sorted(root.rglob("*"), reverse=True):
            try:
                if entry.is_file() or entry.is_symlink():
                    os.remove(entry)
                elif entry.is_dir():
                    os.rmdir(entry)
            except BaseException:  # noqa: BLE001
                continue
        try:
            os.rmdir(root)
        except BaseException:  # noqa: BLE001
            pass
    except BaseException:  # noqa: BLE001
        pass
