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

from collections import OrderedDict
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


#: 同一张原图在一轮闭环里会被 ROI 切图/中位色/均值差各读一遍。2544×1336 的 PNG
#: 单次解码 ~40ms，六块 ROI × 三处调用就是十几次，全是重复劳动。
#: 缓存键带上 `mtime_ns` 与文件大小：渲染图每轮会被覆盖重写，键随之变化，绝不会
#: 读到上一轮的旧像素。容量只留 4 张（两张图 × 前后各一版），内存上限 ~80MB。
_CACHE_MAX = 4
_CACHE: "OrderedDict[tuple[str, int, int], np.ndarray]" = OrderedDict()


def imread_cached(path, flags: int = cv2.IMREAD_COLOR):
    """带 4 槽 LRU 的 `imread_unicode`。**返回的数组是共享的，调用方不得原地修改。**"""
    target = Path(path)
    try:
        stat = target.stat()
        key = (str(target.resolve()), int(stat.st_mtime_ns), int(stat.st_size))
    except (OSError, ValueError):
        return imread_unicode(path, flags)
    if key in _CACHE:
        _CACHE.move_to_end(key)
        return _CACHE[key]
    image = imread_unicode(path, flags)
    if image is None:
        return None
    _CACHE[key] = image
    while len(_CACHE) > _CACHE_MAX:
        _CACHE.popitem(last=False)
    return image
