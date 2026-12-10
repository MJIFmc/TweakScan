"""扫描管线编排（API v0.2）：

``解码(会话里已完成) → 透视变换(必须传入手动四角) → 自动/手动旋转 → 输出模式增强 → 编码``

v0.2 起不再包含任何边界自动检测：四角完全由前端/调用方以原图像素坐标传入
（顺序 ``[左上, 右上, 右下, 左下]``），后端只做合法性校验。

``include_raw=True`` 时的 raw 图 = 旋转后、增强前的校正图。
"""

from __future__ import annotations

import time
from typing import Any

import cv2
import numpy as np

from . import params as P
from .enhance import detect_text_rotation, enhance
from .enhance import _rot_cw
from .warp import order_quad_points, quad_area, warp_document

VERSION = P.VERSION

#: 手动四角最小面积占比（占整图面积），低于此值视为非法
MIN_QUAD_AREA_RATIO = 0.005


class ScanError(Exception):
    """可映射到 API 错误 JSON 的业务异常。"""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def encode_image(
    image: np.ndarray, fmt: str, jpeg_quality: int = 92
) -> tuple[bytes, str, str]:
    """编码为 bytes，返回 (data, ext, mime)。"""
    if fmt == "png":
        params = [int(cv2.IMWRITE_PNG_COMPRESSION), 6]
        ok, buf = cv2.imencode(".png", image, params)
        ext, mime = "png", "image/png"
    else:
        quality = int(np.clip(jpeg_quality, 50, 100))
        ok, buf = cv2.imencode(
            ".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), quality]
        )
        ext, mime = "jpg", "image/jpeg"
    if not ok:
        raise ScanError("internal_error", "图片编码失败", 500)
    return buf.tobytes(), ext, mime


def validate_quad(
    quad: Any, width: int, height: int
) -> np.ndarray:
    """校验手动四角（原图像素坐标），返回 ``[左上,右上,右下,左下]`` float64 (4,2)。

    规则（API v0.2）：
    - 必须是 4 个 ``[x, y]`` 数字；
    - 坐标越界时夹取到图像范围内；
    - 四边形面积必须 > 整图面积的 0.5%，且不能退化（相邻角点过近）。
    不合法时抛 :class:`ScanError`（HTTP 400）。
    """
    if quad is None:
        raise ScanError("bad_request", "缺少 quad：v0.2 渲染必须传入 4 个手动四角", 400)
    if not isinstance(quad, (list, tuple)) or len(quad) != 4:
        raise ScanError(
            "bad_request", "quad 非法：需要 4 个 [x, y] 点（原图像素坐标）", 400
        )
    pts: list[list[float]] = []
    for item in quad:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            raise ScanError(
                "bad_request", "quad 非法：需要 4 个 [x, y] 点（原图像素坐标）", 400
            )
        if isinstance(item[0], bool) or isinstance(item[1], bool):
            raise ScanError("bad_request", "quad 非法：坐标必须是数字", 400)
        try:
            x = float(item[0])
            y = float(item[1])
        except (TypeError, ValueError):
            raise ScanError("bad_request", "quad 非法：坐标必须是数字", 400)
        if not np.isfinite(x) or not np.isfinite(y):
            raise ScanError("bad_request", "quad 非法：坐标必须是有限数字", 400)
        pts.append(
            [
                min(max(x, 0.0), float(width - 1)),
                min(max(y, 0.0), float(height - 1)),
            ]
        )

    ordered = order_quad_points(np.asarray(pts, dtype=np.float64)).astype(np.float64)
    area = quad_area(ordered)
    if area <= 0.0:
        raise ScanError("bad_request", "quad 非法：四点共线或面积为 0", 400)
    if area / float(width * height) <= MIN_QUAD_AREA_RATIO:
        raise ScanError(
            "bad_request",
            f"quad 非法：面积 {area / float(width * height):.4%} 不超过全图的 "
            f"{MIN_QUAD_AREA_RATIO:.1%}",
            400,
        )
    # 退化检查：相邻角点距离过近会让透视矩阵病态
    for i in range(4):
        a = ordered[i]
        b = ordered[(i + 1) % 4]
        if float(np.hypot(a[0] - b[0], a[1] - b[1])) < 2.0:
            raise ScanError("bad_request", "quad 非法：存在重合/过近的角点", 400)
    return ordered


def run_scan(
    bgr: np.ndarray,
    flat_params: dict[str, Any],
    quad: Any,
    preview: bool = True,
    include_raw: bool = False,
) -> dict[str, Any]:
    """执行完整扫描管线（不落盘；编码结果以 bytes 返回，由 app 存入缓存）。

    - ``flat_params`` 必须是 ``params.sanitize`` 之后的全量参数；
    - ``quad`` 必须为原图像素坐标 4 点（必填，越界夹取、非法抛 ScanError）。
    """
    t_total = time.perf_counter()
    h, w = bgr.shape[:2]
    timings: dict[str, float] = {}
    quad_used = validate_quad(quad, w, h)

    # 1) 透视变换到目标尺寸
    t = time.perf_counter()
    warped_info = warp_document(bgr, quad_used, flat_params, preview=preview)
    warped = warped_info["bgr"]
    timings["warp_ms"] = round((time.perf_counter() - t) * 1000.0, 1)

    # 2) 旋转（auto = 经典文字方向启发式；手动值照做）
    t = time.perf_counter()
    rotation_mode = str(flat_params["rotation"])
    if rotation_mode == "auto":
        rotation_applied = int(detect_text_rotation(warped))
    else:
        rotation_applied = int(rotation_mode) % 360
    rotated = _rot_cw(warped, rotation_applied)
    timings["rotate_ms"] = round((time.perf_counter() - t) * 1000.0, 1)

    # 3) 增强（颜色 / 灰度 / 二值化分支）
    t = time.perf_counter()
    enhanced = enhance(rotated, flat_params)
    timings["enhance_ms"] = round((time.perf_counter() - t) * 1000.0, 1)

    final_img = enhanced["image"]
    fmt = enhanced["format"]
    out_h, out_w = final_img.shape[:2]
    jpeg_quality = int(flat_params["jpeg_quality"])

    # 4) 编码
    t = time.perf_counter()
    result_data, result_ext, result_mime = encode_image(final_img, fmt, jpeg_quality)
    raw_data = None
    raw_ext = "jpg"
    raw_mime = "image/jpeg"
    if include_raw:
        raw_data, raw_ext, raw_mime = encode_image(rotated, "jpeg", jpeg_quality)
    timings["encode_ms"] = round((time.perf_counter() - t) * 1000.0, 1)

    timings["total_ms"] = round((time.perf_counter() - t_total) * 1000.0, 1)

    quad_list = [
        [int(round(float(p[0]))), int(round(float(p[1])))] for p in quad_used
    ]
    return {
        "result": {
            "data": result_data,
            "format": fmt,
            "ext": result_ext,
            "mime": result_mime,
        },
        "raw": (
            {"data": raw_data, "format": "jpeg", "ext": raw_ext, "mime": raw_mime}
            if raw_data is not None
            else None
        ),
        "width": int(out_w),
        "height": int(out_h),
        "preview": bool(preview),
        "quad_used": quad_list,
        "rotation_applied": int(rotation_applied),
        "output_mode": str(enhanced["output_mode"]),
        "aspect": warped_info["aspect"],
        "aspect_source": warped_info["aspect_source"],
        "timings": timings,
    }
