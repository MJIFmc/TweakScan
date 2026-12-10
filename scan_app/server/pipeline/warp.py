"""透视变换（文档摆正）+ 目标画幅计算。

- ``aspect=auto``：用四边形对边平均长度比；
- ``a4p/a4l/letterp/letterl/custom``：固定纸张比例（宽/高）；
- 预览用 ``preview_long_side``、导出用 ``out_long_side`` 作为目标长边；
- 性能：先把原图用 INTER_AREA 预缩到目标长边的 ~1.35 倍以内（避免在 12MP+
  原图上直接做 cubic/Lanczos 重采样），再 warp 到目标尺寸；预缩时同步修正
  透视矩阵，输出尺寸精确不变。
"""

from __future__ import annotations

import time
from typing import Any

import cv2
import numpy as np

# ---------------------------------------------------------------------------
# 几何小工具（v0.2 起不再依赖 detect.py）
# ---------------------------------------------------------------------------


def order_quad_points(pts: Any) -> np.ndarray:
    """按图像坐标几何排序四点，返回 ``[左上, 右上, 右下, 左下]`` 的 float32 (4,2)。

    用绕质心的极角升序排序（图像坐标系 y 向下，升序即顺时针），再旋转到
    “最靠左上”的角点开头。只依赖坐标几何，不假设文档文字方向。
    """
    pts = np.asarray(pts, dtype=np.float64).reshape(4, 2)
    center = pts.mean(axis=0)
    angles = np.arctan2(pts[:, 1] - center[1], pts[:, 0] - center[0])
    pts = pts[np.argsort(angles)]
    start = int(np.argmin(pts[:, 0] + pts[:, 1]))
    pts = np.roll(pts, -start, axis=0)
    return pts.astype(np.float32)


def quad_area(quad: Any) -> float:
    """四边形面积（像素²）。"""
    return float(
        abs(cv2.contourArea(np.asarray(quad, dtype=np.float32).reshape(-1, 2)))
    )


def _dist(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.hypot(float(a[0]) - float(b[0]), float(a[1]) - float(b[1])))

#: 纸张预设比例（宽 / 高）
ASPECT_PRESETS: dict[str, float] = {
    "a4p": 210.0 / 297.0,      # 0.7071
    "a4l": 297.0 / 210.0,      # 1.4142
    "letterp": 8.5 / 11.0,     # 0.7727
    "letterl": 11.0 / 8.5,     # 1.2941
}

INTERP_FLAGS: dict[str, int] = {
    "linear": cv2.INTER_LINEAR,
    "cubic": cv2.INTER_CUBIC,
    "lanczos": cv2.INTER_LANCZOS4,
}

#: 预缩小倍数（相对于目标长边），>=1 表示比目标略大，保证重采样质量
_PRE_SCALE_FACTOR = 1.35
_MIN_DIM = 16


def quad_aspect(quad: Any) -> float:
    """auto 纵横比：四边形对边平均长度之比（宽 / 高）。"""
    q = order_quad_points(quad)
    top = _dist(q[0], q[1])
    bottom = _dist(q[3], q[2])
    left = _dist(q[0], q[3])
    right = _dist(q[1], q[2])
    w_est = max((top + bottom) * 0.5, 1.0)
    h_est = max((left + right) * 0.5, 1.0)
    return float(np.clip(w_est / h_est, 0.05, 20.0))


def resolve_aspect(
    quad: Any, params: dict[str, Any]
) -> tuple[float, str]:
    """返回 (宽/高, 来源说明)。"""
    mode = str(params.get("aspect", "auto"))
    if mode in ASPECT_PRESETS:
        return ASPECT_PRESETS[mode], mode
    if mode == "custom":
        return float(np.clip(float(params.get("custom_aspect", 0.7071)), 0.05, 20.0)), "custom"
    return quad_aspect(quad), "auto"


def target_size(aspect: float, long_side: int) -> tuple[int, int]:
    """按“长边 = long_side、宽高比 = aspect”算输出尺寸（宽, 高）。"""
    long_side = int(max(_MIN_DIM, long_side))
    if aspect >= 1.0:
        w = long_side
        h = int(round(long_side / aspect))
    else:
        h = long_side
        w = int(round(long_side * aspect))
    return max(_MIN_DIM, w), max(_MIN_DIM, h)


def warp_document(
    bgr: np.ndarray,
    quad: Any,
    params: dict[str, Any],
    preview: bool = True,
) -> dict[str, Any]:
    """透视校正到目标画幅。

    参数 ``quad`` 为原图像素坐标的 4 点（任意顺序），输出为
    ``[左上, 右上, 右下, 左下]`` 对应目标矩形的 BGR 图。
    """
    t0 = time.perf_counter()
    src_h, src_w = bgr.shape[:2]
    order = order_quad_points(quad)
    aspect, aspect_source = resolve_aspect(order, params)

    long_side = int(
        params["preview_long_side"] if preview else params["out_long_side"]
    )
    out_w, out_h = target_size(aspect, long_side)

    # 预缩小：把源图控制在目标长边 * _PRE_SCALE_FACTOR 以内
    target_long = max(out_w, out_h)
    pre_long = max(_MIN_DIM, int(round(target_long * _PRE_SCALE_FACTOR)))
    src_long = max(src_h, src_w)
    scale = min(1.0, pre_long / float(src_long))
    if scale < 0.995:
        new_w = max(_MIN_DIM, int(round(src_w * scale)))
        new_h = max(_MIN_DIM, int(round(src_h * scale)))
        src = cv2.resize(bgr, (new_w, new_h), interpolation=cv2.INTER_AREA)
        scale_x = new_w / float(src_w)
        scale_y = new_h / float(src_h)
    else:
        src = bgr
        scale = 1.0
        scale_x = scale_y = 1.0

    # 原图坐标 -> 预缩小图坐标（乘 scale，不是除！）
    src_pts = np.asarray(order, dtype=np.float64).copy()
    src_pts[:, 0] *= scale_x
    src_pts[:, 1] *= scale_y
    dst_pts = np.array(
        [[0.0, 0.0], [out_w, 0.0], [out_w, out_h], [0.0, out_h]], dtype=np.float64
    )
    matrix = cv2.getPerspectiveTransform(
        src_pts.astype(np.float32), dst_pts.astype(np.float32)
    )

    interp = INTERP_FLAGS.get(str(params.get("interp", "cubic")), cv2.INTER_CUBIC)
    warped = cv2.warpPerspective(
        src,
        matrix,
        (out_w, out_h),
        flags=interp,
        borderMode=cv2.BORDER_REPLICATE,
    )

    elapsed = (time.perf_counter() - t0) * 1000.0
    return {
        "bgr": warped,
        "width": out_w,
        "height": out_h,
        "aspect": round(aspect, 6),
        "aspect_source": aspect_source,
        "pre_scale": round(scale, 6),
        "timings": {"warp_ms": round(elapsed, 1)},
    }


def is_valid_quad_for_warp(quad: Any, width: int, height: int) -> bool:
    """四角是否可安全用于透视（凸、面积足够、退化检测）。"""
    try:
        q = order_quad_points(quad)
    except Exception:
        return False
    if not np.all(np.isfinite(q)):
        return False
    q = np.clip(q, [0.0, 0.0], [float(width - 1), float(height - 1)])
    if not cv2.isContourConvex(q.reshape(-1, 1, 2).astype(np.int32)):
        return False
    area = quad_area(q)
    if area < 0.005 * float(width * height):
        return False
    # 任意一条边太短说明退化
    for i in range(4):
        if _dist(q[i], q[(i + 1) % 4]) < 8.0:
            return False
    return True
