#!/usr/bin/env python3
"""QA v0.2 测试夹具（只读公开合成演示图，绝不触碰 data/demo_private/）。

用途（仅验收脚本使用，不属于产品实现）：
- ``public_demo_paths()``：列出 ``scan_app/data/demo/`` 下的公开合成演示图；
- ``paper_quad(path)``：用离线 OpenCV 从公开合成图里估计纸张四角，模拟"用户手动
  拖拽到纸张四角"的结果，供生成展示产物 / 浏览器验收用。
  真实使用流程（v0.2）本就要求用户手动标定四角，因此这里只是自动化一个正常用户操作；
  它不是产品功能，不与 server/ 下实现共享任何代码。

⚠️ 本模块只处理 ``scan_app/data/demo/``（公开、可提交 Git）的合成图，不读取
``scan_app/data/demo_private/`` 中的任何真实文档。
"""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

SCRIPT_DIR = Path(__file__).resolve().parent
APP_DIR = SCRIPT_DIR.parent                 # scan_app/
PUBLIC_DEMO_DIR = APP_DIR / "data" / "demo"
PRIVATE_DEMO_DIR = APP_DIR / "data" / "demo_private"

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}


def public_demo_paths() -> list[Path]:
    """公开合成演示图（只读 data/demo/，按文件名排序）。"""
    return sorted(
        p for p in PUBLIC_DEMO_DIR.iterdir()
        if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES
    )


def private_demo_paths() -> list[Path]:
    """私有真实演示图（仅用于枚举/检查不被使用，不下发内容）。"""
    if not PRIVATE_DEMO_DIR.is_dir():
        return []
    return sorted(
        p for p in PRIVATE_DEMO_DIR.iterdir()
        if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES
    )


def paper_quad(image_path: str | Path, min_area_ratio: float = 0.30) -> list[list[float]]:
    """离线估计合成图里的纸张四角（原图像素坐标，顺序 [左上,右上,右下,左下]）。

    做法（与产品实现无关，纯测试夹具）：
    1. HSV 的 V 通道 Otsu 阈值取亮区 + S 通道 Otsu 取低饱和区 → 纸面掩码；
    2. 形态学闭/开运算后取最大轮廓，approxPolyDP 拟合四边形；
    3. 用几何排序得到 [左上,右上,右下,左下]。

    找不到合理四边形时抛 ``RuntimeError``（夹具失败应让测试显式失败，而不是静默用整图）。
    """
    img = cv2.imread(str(image_path))
    if img is None:
        raise RuntimeError(f"无法读取图片: {image_path}")
    h, w = img.shape[:2]
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    _, th_v = cv2.threshold(hsv[:, :, 2], 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    _, th_s = cv2.threshold(hsv[:, :, 1], 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    mask = cv2.morphologyEx(cv2.bitwise_and(th_v, th_s), cv2.MORPH_CLOSE,
                            np.ones((15, 15), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((9, 9), np.uint8))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for contour in sorted(contours, key=cv2.contourArea, reverse=True):
        if cv2.contourArea(contour) < min_area_ratio * w * h:
            continue
        peri = cv2.arcLength(contour, True)
        for eps in (0.01, 0.02, 0.03, 0.04, 0.05):
            approx = cv2.approxPolyDP(contour, eps * peri, True)
            if len(approx) == 4 and cv2.isContourConvex(approx):
                return order_quad(approx.reshape(4, 2).astype(np.float64).tolist())
    raise RuntimeError(f"测试夹具未能从 {image_path} 中估计出纸张四角")


def order_quad(quad: list[list[float]]) -> list[list[float]]:
    """几何排序为 [左上, 右上, 右下, 左下]（与 API v0.2 的约定一致）。"""
    pts = sorted(([float(p[0]), float(p[1])] for p in quad), key=lambda p: p[1])
    top = sorted(pts[:2], key=lambda p: p[0])
    bottom = sorted(pts[2:], key=lambda p: p[0])
    return [top[0], top[1], bottom[1], bottom[0]]


def quad_inset(width: int, height: int, ratio: float = 0.05) -> list[list[float]]:
    """整图四角按比例内缩的合法四边形（测试用，避免退化）。"""
    dx, dy = width * ratio, height * ratio
    return [
        [dx, dy],
        [width - 1 - dx, dy],
        [width - 1 - dx, height - 1 - dy],
        [dx, height - 1 - dy],
    ]
