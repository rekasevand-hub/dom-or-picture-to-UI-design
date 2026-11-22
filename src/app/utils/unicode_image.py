# -*- coding: utf-8 -*-
"""Windows 中文路径安全的图像读写。

`cv2.imread` / `cv2.imwrite` 在 Windows 上走 ANSI 路径：遇到 `C:\\…\\图片\\测试1.png`
这类非 ASCII 路径会静默返回 `None`（读）或直接失败（写），调用方只能看到
"读不到图"，排查成本极高。

这里统一改走 `numpy.fromfile` + `cv2.imdecode` / `cv2.imencode` + `ndarray.tofile`：
解码/编码仍是 OpenCV 自己，结果与 `imread` / `imwrite` 逐像素一致，只是路径交给
Python 的 Unicode 文件 API。
"""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np


def imread_unicode(path, flags: int = cv2.IMREAD_COLOR):
    """读图（支持中文/emoji 路径）。读不到返回 `None`，与 `cv2.imread` 同语义。"""
    try:
        data = np.fromfile(str(Path(path)), dtype=np.uint8)
    except (OSError, ValueError):
        return None
    if data.size == 0:
        return None
    image = cv2.imdecode(data, flags)
    return image


def imwrite_unicode(path, image, params=None) -> bool:
    """写图（支持中文路径）；格式按后缀推断，父目录不存在时自动创建。"""
    target = Path(path)
    suffix = target.suffix or ".png"
    ok, buffer = cv2.imencode(suffix, image, params or [])
    if not ok:
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    buffer.tofile(str(target))
    return True
