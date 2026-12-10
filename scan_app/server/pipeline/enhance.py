"""色彩 / 光照增强、二值化与文字方向启发式（全部为经典 CV，无深度学习）。

输出分支严格按 API.md §6.4 的顺序：

颜色链路（color / gray）::

    百分位白平衡 → 光照均衡（大核背景除法）→ LAB-L CLAHE
    → 亮度/对比度/伽马 → 饱和度 → 双边降噪 → USM 锐化 → (灰度化)

二值化链路（bw_otsu / bw_adaptive）::

    灰度 → bw_blur → 光照均衡 → Otsu / adaptiveThreshold → PNG

另有 ``detect_text_rotation``：把透视校正后的图缩小、自适应二值化，比较 4 个
旋转下“行投影”的变异系数判断文字行方向（0/180 vs 90/270），再用标题行位置
与红色印章位置做 180° 消歧，返回顺时针旋转角。
"""

from __future__ import annotations

import time
from typing import Any

import cv2
import numpy as np

# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _rot_cw(img: np.ndarray, deg: int) -> np.ndarray:
    deg = int(deg) % 360
    if deg == 0:
        return img
    if deg == 90:
        return cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE)
    if deg == 180:
        return cv2.rotate(img, cv2.ROTATE_180)
    if deg == 270:
        return cv2.rotate(img, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return img


def _odd(value: float, minimum: int = 1) -> int:
    v = max(int(minimum), int(round(value)))
    return v if v % 2 == 1 else v + 1


def _sample_pixels(img: np.ndarray, step: int = 4) -> np.ndarray:
    """按步长抽样像素（用于快速统计，避免对整幅高清图排序）。"""
    step = max(1, int(step))
    return img[::step, ::step].reshape(-1, img.shape[2])


# ---------------------------------------------------------------------------
# 颜色增强子步骤
# ---------------------------------------------------------------------------


def _white_balance(bgr: np.ndarray, strength: float) -> np.ndarray:
    """百分位白块 + 灰度世界混合白平衡（把纸面白点拉到接近纯白）。

    “白块”取每通道 98.5 分位作为纸面白点参考，把白点映射到 ``_WHITE_TARGET``；
    再与灰度世界增益各占一半，最后按 ``wb_strength`` 与原始图混合。
    这样纸面会明显变白、色偏被拉正，红章等彩色内容依然鲜艳。
    """
    if strength <= 0.0:
        return bgr
    img = bgr.astype(np.float32)
    step = 4 if max(img.shape[:2]) > 900 else 2
    samples = _sample_pixels(img, step).astype(np.float32)
    if samples.size == 0:
        return bgr
    white = np.percentile(samples, 98.5, axis=0)             # B,G,R 纸面白点
    white = np.maximum(white, 1.0)
    pct_gain = _WHITE_TARGET / white                          # 白点归一增益
    mean = samples.mean(axis=0)
    gray_gain = float(mean.mean()) / np.maximum(mean, 1.0)    # 灰度世界增益
    gain = 0.5 * pct_gain + 0.5 * gray_gain
    gain = np.clip(gain, 0.5, 2.6)
    gain = 1.0 + float(strength) * (gain - 1.0)
    out = img * gain.reshape(1, 1, 3)
    return np.clip(out, 0, 255).astype(np.uint8)


def _background_luma(gray: np.ndarray, kernel_ratio: float) -> np.ndarray:
    """大核高斯背景估计（先缩小再模糊再放大，等效大核但快很多）。"""
    h, w = gray.shape[:2]
    long_side = max(h, w)
    tmp_long = 256
    s = tmp_long / float(long_side)
    tw = max(8, int(round(w * s)))
    th = max(8, int(round(h * s)))
    tiny = cv2.resize(gray, (tw, th), interpolation=cv2.INTER_AREA)
    k = _odd(max(3.0, kernel_ratio * tmp_long), 3)
    bg = cv2.GaussianBlur(tiny, (k, k), 0)
    return cv2.resize(bg, (w, h), interpolation=cv2.INTER_LINEAR)


def _flatten_color(bgr: np.ndarray, strength: float, kernel_ratio: float) -> np.ndarray:
    """光照/阴影均衡：在 LAB 的 L 通道上除以背景亮度。"""
    if strength <= 0.0:
        return bgr
    lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
    l_chan = lab[:, :, 0].astype(np.float32)
    bg = _background_luma(lab[:, :, 0], kernel_ratio).astype(np.float32)
    bg = np.maximum(bg, 1.0)
    # 归一化到“纸面亮度水平”（高百分位），而不是背景均值：纸面会变白、阴影被压平
    paper_level = float(np.percentile(l_chan, 88))
    target = min(255.0, max(_FLATTEN_TARGET_MIN, paper_level))
    correction = target / bg
    correction = np.clip(correction, 0.45, 2.6)
    correction = 1.0 + float(strength) * (correction - 1.0)
    l_new = np.clip(l_chan * correction, 0, 255)
    lab[:, :, 0] = l_new.astype(np.uint8)
    return cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)


def _clahe(bgr: np.ndarray, clip: float, grid: int) -> np.ndarray:
    if clip <= 0.0:
        return bgr
    grid = int(np.clip(grid, 2, 20))
    lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
    clahe = cv2.createCLAHE(clipLimit=float(clip), tileGridSize=(grid, grid))
    lab[:, :, 0] = clahe.apply(lab[:, :, 0])
    return cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)


def _tone_lut(
    brightness: float, contrast: float, gamma: float
) -> np.ndarray | None:
    """亮度/对比度/伽马合成 256 项 LUT；全为默认值时返回 None。"""
    if brightness == 0.0 and contrast == 0.0 and abs(gamma - 1.0) < 1e-6:
        return None
    x = np.arange(256, dtype=np.float32)
    factor = 1.0 + float(contrast) / 100.0
    x = (x - 128.0) * factor + 128.0 + float(brightness)
    x = np.clip(x, 0, 255)
    if abs(gamma - 1.0) > 1e-6:
        g = max(0.05, float(gamma))
        x = 255.0 * np.power(x / 255.0, 1.0 / g)
    return np.clip(x, 0, 255).astype(np.uint8)


def _saturation(bgr: np.ndarray, saturation: float) -> np.ndarray:
    if saturation == 0.0:
        return bgr
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    s = hsv[:, :, 1].astype(np.float32) * (1.0 + float(saturation) / 100.0)
    hsv[:, :, 1] = np.clip(s, 0, 255).astype(np.uint8)
    return cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)


def _denoise(bgr: np.ndarray, level: float) -> np.ndarray:
    if level <= 0.0:
        return bgr
    level = float(np.clip(level, 0.0, 10.0))
    d = int(round(5 + level * 0.8))
    if d % 2 == 0:
        d += 1
    sigma = 8.0 + level * 6.0
    return cv2.bilateralFilter(bgr, d, sigma, sigma)


def _unsharp(bgr: np.ndarray, amount: float, radius: float) -> np.ndarray:
    if amount <= 0.0:
        return bgr
    radius = max(0.3, float(radius))
    blurred = cv2.GaussianBlur(bgr, (0, 0), sigmaX=radius)
    return cv2.addWeighted(
        bgr, 1.0 + float(amount), blurred, -float(amount), 0
    )


def _enhance_color(bgr: np.ndarray, p: dict[str, Any]) -> np.ndarray:
    img = bgr
    img = _white_balance(img, float(p["wb_strength"]))
    img = _flatten_color(
        img, float(p["flatten_strength"]), float(p["flatten_kernel"])
    )
    img = _clahe(img, float(p["clahe_clip"]), int(p["clahe_grid"]))
    lut = _tone_lut(
        float(p["brightness"]), float(p["contrast"]), float(p["gamma"])
    )
    if lut is not None:
        img = cv2.LUT(img, lut)
    if float(p["saturation"]) != 0.0:
        img = _saturation(img, float(p["saturation"]))
    if float(p["denoise"]) > 0.0:
        img = _denoise(img, float(p["denoise"]))
    if float(p["sharpen_amount"]) > 0.0:
        img = _unsharp(
            img, float(p["sharpen_amount"]), float(p["sharpen_radius"])
        )
    return img


# ---------------------------------------------------------------------------
# 二值化分支
# ---------------------------------------------------------------------------


def _flatten_gray(gray: np.ndarray, strength: float, kernel_ratio: float) -> np.ndarray:
    if strength <= 0.0:
        return gray
    g = gray.astype(np.float32)
    bg = _background_luma(gray, kernel_ratio).astype(np.float32)
    bg = np.maximum(bg, 1.0)
    paper_level = float(np.percentile(gray, 88))
    target = min(255.0, max(_FLATTEN_TARGET_MIN, paper_level))
    correction = target / bg
    correction = np.clip(correction, 0.45, 2.6)
    correction = 1.0 + float(strength) * (correction - 1.0)
    return np.clip(g * correction, 0, 255).astype(np.uint8)


def _enhance_binary(bgr: np.ndarray, p: dict[str, Any]) -> np.ndarray:
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    blur_k = int(p["bw_blur"])
    if blur_k > 1:
        blur_k = blur_k if blur_k % 2 == 1 else blur_k + 1
        gray = cv2.GaussianBlur(gray, (blur_k, blur_k), 0)
    gray = _flatten_gray(
        gray, float(p["flatten_strength"]), float(p["flatten_kernel"])
    )
    if str(p["output_mode"]) == "bw_adaptive":
        block = int(p["bw_block"])
        if block % 2 == 0:
            block += 1
        block = int(np.clip(block, 3, 255))
        out = cv2.adaptiveThreshold(
            gray,
            255,
            cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            cv2.THRESH_BINARY,
            block,
            float(p["bw_c"]),
        )
    else:
        _, out = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    return out


# ---------------------------------------------------------------------------
# 对外入口：增强
# ---------------------------------------------------------------------------


def enhance(bgr: np.ndarray, params: dict[str, Any]) -> dict[str, Any]:
    """按 output_mode 分支做最终增强。

    返回 ``{"image": ndarray, "format": "jpeg"|"png", "output_mode": str,
    "timings": {"enhance_ms": ...}}``。
    """
    t0 = time.perf_counter()
    mode = str(params["output_mode"])
    if mode in ("bw_otsu", "bw_adaptive"):
        image = _enhance_binary(bgr, params)
        fmt = "png"
    else:
        image = _enhance_color(bgr, params)
        if mode == "gray":
            image = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        fmt = "jpeg"
    elapsed = (time.perf_counter() - t0) * 1000.0
    return {
        "image": image,
        "format": fmt,
        "output_mode": mode,
        "timings": {"enhance_ms": round(elapsed, 1)},
    }


# ---------------------------------------------------------------------------
# 文字方向启发式（rotation=auto）
# ---------------------------------------------------------------------------

#: 旋转估计时使用的长边像素（越小越快）
_ROT_ANALYSIS_LONG = 640
#: 白平衡把纸面白点拉到的目标亮度（接近纯白但留一点余量防溢出）
_WHITE_TARGET = 248.0
#: 光照均衡的目标纸面亮度
_FLATTEN_TARGET_MIN = 205.0


def _text_binary(gray: np.ndarray) -> np.ndarray:
    """自适应二值化，返回 ink=255 的掩膜（稀疏前景）。"""
    blur = cv2.GaussianBlur(gray, (3, 3), 0)
    block = _odd(max(15, min(gray.shape[:2]) * 0.035), 15)
    block = min(block, 151)
    binary = cv2.adaptiveThreshold(
        blur,
        255,
        cv2.ADAPTIVE_THRESH_MEAN_C,
        cv2.THRESH_BINARY_INV,
        block,
        10,
    )
    frac = float(binary.mean()) / 255.0
    if frac > 0.5:  # 白字黑底等异常情况：取反
        binary = cv2.bitwise_not(binary)
    return binary


def _line_runs(profile: np.ndarray, threshold: float) -> list[tuple[int, int]]:
    """把一维投影中超过阈值的连续段转成 [(start, end_exclusive)]。"""
    active = profile > threshold
    runs: list[tuple[int, int]] = []
    start = -1
    for idx, flag in enumerate(active):
        if flag and start < 0:
            start = idx
        elif not flag and start >= 0:
            runs.append((start, idx))
            start = -1
    if start >= 0:
        runs.append((start, len(active)))
    return runs


def _red_seal_cue(bgr_rot: np.ndarray) -> tuple[float, float]:
    """红色印章提示：返回 (红色像素占比, 红色质心相对纵坐标 0..1)。"""
    b = bgr_rot[:, :, 0].astype(np.int16)
    g = bgr_rot[:, :, 1].astype(np.int16)
    r = bgr_rot[:, :, 2].astype(np.int16)
    red = (r > 95) & (r - g > 35) & (r - b > 35)
    total = int(red.size)
    count = int(red.sum())
    if total == 0 or count == 0:
        return 0.0, 0.5
    ys = np.nonzero(red)[0]
    return count / float(total), float(ys.mean() / max(1, bgr_rot.shape[0] - 1))


def _orientation_cues(
    gray_rot: np.ndarray, bgr_rot: np.ndarray
) -> tuple[float, float]:
    """为单个候选朝向计算 (行方向评分, 180° 校正评分)。"""
    binary = _text_binary(gray_rot)
    h = binary.shape[0]
    profile = binary.mean(axis=1) / 255.0
    mean = float(profile.mean())
    std = float(profile.std())
    axis_score = std / (mean + 1e-6)  # 变异系数：横向文字行 → 高

    # —— 180° 消歧：标题行（最长的高墨量行段）应靠近顶部 ——
    pmax = float(profile.max()) if profile.size else 0.0
    threshold = max(0.012, 0.22 * pmax)
    runs = _line_runs(profile, threshold)
    runs = [r for r in runs if r[1] - r[0] >= 1]
    if runs:
        tallest = max(runs, key=lambda r: r[1] - r[0])
        title_y = ((tallest[0] + tallest[1]) * 0.5) / max(1, h - 1)
    else:
        title_y = 0.5
    title_score = float(np.exp(-(((title_y - 0.16) / 0.24) ** 2)))

    # —— 红色印章：多数文档印章位于页面下半部 ——
    red_frac, red_y = _red_seal_cue(bgr_rot)
    if red_frac > 0.0004:
        # 文档印章/公章大多盖在页面下半部：红色印章是比“标题在顶部”更硬的 180° 线索
        seal_score = float(np.clip((red_y - 0.38) / 0.30, 0.0, 1.0))
        updown_score = 0.40 * title_score + 0.60 * seal_score
    else:
        updown_score = title_score
    return axis_score, updown_score


def detect_text_rotation(
    bgr: np.ndarray, debug: bool = False
) -> int | tuple[int, dict[str, float]]:
    """经典文本方向启发式：返回顺时针旋转角 0/90/180/270。

    做法：缩小 → 灰度 → 自适应二值化；分别对 4 个旋转后的图计算“行投影变异
    系数”（横向文字行清晰 → 高，竖向文字 → 低）选出文字行方向是横还是竖；
    再在 0/180 或 90/270 内用标题行位置 + 红色印章位置选出正确朝向。
    """
    h, w = bgr.shape[:2]
    long_side = max(h, w)
    scale = min(1.0, _ROT_ANALYSIS_LONG / float(long_side))
    if scale < 1.0:
        small = cv2.resize(
            bgr,
            (max(8, int(round(w * scale))), max(8, int(round(h * scale)))),
            interpolation=cv2.INTER_AREA,
        )
    else:
        small = bgr
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)

    details: dict[str, float] = {}
    for deg in (0, 90, 180, 270):
        gray_rot = _rot_cw(gray, deg)
        bgr_rot = _rot_cw(small, deg)
        axis_score, updown_score = _orientation_cues(gray_rot, bgr_rot)
        details[f"axis_{deg}"] = round(axis_score, 5)
        details[f"updown_{deg}"] = round(updown_score, 5)

    # 文字行方向：横 vs 竖（180° 旋转不改变行投影，因此成对比较）
    horizontal_axis = max(details["axis_0"], details["axis_180"])
    vertical_axis = max(details["axis_90"], details["axis_270"])
    details["horizontal_axis"] = round(horizontal_axis, 5)
    details["vertical_axis"] = round(vertical_axis, 5)
    candidates = [0, 180] if horizontal_axis >= vertical_axis else [90, 270]

    # 微小平局偏好：少旋转优先（0 优于 180，90 优于 270）
    bias = {0: 0.03, 90: 0.01, 180: 0.0, 270: 0.0}
    best = max(candidates, key=lambda d: details[f"updown_{d}"] + bias[d])
    details["chosen"] = float(best)
    details["pair"] = 0.0 if candidates[0] == 0 else 90.0

    if debug:
        return best, details
    return best
