# -*- coding: utf-8 -*-
"""Windows 中文路径的图像读写（P1）。

`cv2.imread` / `cv2.imwrite` 走 ANSI 路径，`…\\图片\\测试1.png` 会静默返回 `None`，
主链路只报"无法读取图片/截图"，排查成本极高。`unicode_image` 用 numpy 的 Unicode
文件 API 读写字节、编解码仍交给 OpenCV，结果与 imread 逐像素一致。
"""

from __future__ import annotations

import os

import cv2
import numpy as np

from src.app.utils.image_utils import load_image, save_image
from src.app.utils.unicode_image import imread_unicode, imwrite_unicode


def _gradient(width: int = 64, height: int = 48) -> np.ndarray:
    image = np.zeros((height, width, 3), np.uint8)
    for x in range(width):
        image[:, x] = (x % 256, (x * 3) % 256, (255 - x) % 256)
    return image


def test_roundtrip_on_chinese_path(tmp_path) -> None:
    path = tmp_path / "图片" / "测试1.png"
    image = _gradient()
    assert imwrite_unicode(path, image) is True
    assert path.is_file()
    back = imread_unicode(path)
    assert back is not None
    assert np.array_equal(back, image)


def test_cv2_imread_fails_on_the_same_path_on_windows(tmp_path) -> None:
    """对照组：证明这确实是个真问题，而不是多余的封装。"""
    path = tmp_path / "图片" / "测试1.png"
    imwrite_unicode(path, _gradient())
    if os.name == "nt":
        assert cv2.imread(str(path)) is None
    else:  # 非 Windows 平台 cv2 自己能处理
        assert cv2.imread(str(path)) is not None


def test_imwrite_creates_parent_dirs(tmp_path) -> None:
    path = tmp_path / "深" / "层" / "目录" / "输出图.png"
    assert imwrite_unicode(path, _gradient(8, 8)) is True
    assert path.is_file()


def test_imread_missing_returns_none(tmp_path) -> None:
    assert imread_unicode(tmp_path / "不存在.png") is None
    assert imread_unicode(tmp_path) is None  # 目录也不该抛


def test_load_image_and_save_image_use_unicode_paths(tmp_path) -> None:
    source = tmp_path / "图片" / "输入 测试.png"
    imwrite_unicode(source, _gradient())
    frame = load_image(source)
    assert frame.shape == (48, 64, 3)
    target = tmp_path / "图片" / "输出 测试.png"
    save_image(frame, target)
    assert target.is_file()
    assert np.array_equal(imread_unicode(target), frame)
