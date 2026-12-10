#!/usr/bin/env python3
"""生成「匠准扫描 / TweakScan」可公开的合成演示文档照片。

背景
----
真实拍摄的演示照片可能包含个人信息，不能进入 Git。本脚本完全使用程序绘制
虚构的中文表单，再把这些表单"拍"到模拟桌面上，输出可直接提交的 JPEG。

实现步骤
--------
1. 用 PIL 在 1800 × 2546（近似 A4 比例）的画布上排版表单，加入纸纹、表格、
   勾选、手写感签字等细节；每页底部都印有"程序生成的演示样例"字样。
2. 用 numpy 生成浅灰 / 木纹桌面，并叠加低频污渍、细噪点、灯光渐变。
3. 为纸张加投影：先模糊纸张蒙版，再偏移、压暗桌面，模拟悬空纸张的投影。
4. 用 OpenCV 对整页做轻微透视变换（四角 ±1.5%～3%）和整页旋转（±1.5°～2.5°），
   把纸贴到桌面；随后叠加纸面照明渐变、卷边阴影和纸张颗粒。
5. 最后加极轻的相机柔化、传感器噪声、暗角与整体色调。JPEG 优先使用
   quality 93 保存；若文件超过 900 KiB，脚本会在 90～93 的范围内自动降质量。

所有姓名、编号、单位、金额均为虚构；不包含身份证号、手机号、二维码、条形码
或任何真实机构信息。脚本使用固定随机种子，可重复生成一致的图片。

运行
----
    cd scan_app
    python3 tools/generate_demo_docs.py

需要：Pillow、numpy、opencv-python-headless（项目已安装）。
"""

from __future__ import annotations

import io
import json
import math
import random
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

# ---------------------------------------------------------------------------
# 路径、字体与全局配色
# ---------------------------------------------------------------------------

TOOL_DIR = Path(__file__).resolve().parent
APP_DIR = TOOL_DIR.parent                      # scan_app/
OUT_DIR = APP_DIR / "data" / "demo"
PAGE_W, PAGE_H = 1800, 2546                    # A4 比例；输出时会被透视缩放到照片中

FONT_DIR = Path("/usr/local/share/fonts/h")
FONT_CANDIDATES = {
    "regular": [
        FONT_DIR / "HarmonyOS_Sans_SC_Regular.ttf",
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
    ],
    "medium": [
        FONT_DIR / "HarmonyOS_Sans_SC_Medium.ttf",
        FONT_DIR / "HarmonyOS_Sans_SC_Regular.ttf",
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
    ],
    "bold": [
        FONT_DIR / "HarmonyOS_Sans_SC_Bold.ttf",
        FONT_DIR / "HarmonyOS_Sans_SC_Medium.ttf",
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
    ],
}
SIGN_FONT_CANDIDATES = [
    Path("/usr/share/fonts/wps-office/HTYYXSTJ.ttf"),  # 汉仪叶叶相思体简（手写感）
    Path("/usr/local/share/fonts/h/HarmonyOS_Sans_SC_Medium.ttf"),
]

INK = (39, 43, 47)                 # 印刷黑（略偏暖灰，不刺眼）
INK_SOFT = (84, 90, 92)
GRAY = (118, 121, 119)
LINE = (104, 109, 107)
LINE_LIGHT = (170, 171, 164)
PAPER_BASE = (245, 242, 233)       # 纸面偏白但不纯白，略暖
LABEL_BG = (234, 231, 221)
HEADER_BG = (222, 225, 219)
NOTE_BG = (244, 240, 230)
PEN_BLUE = (38, 61, 105)           # 蓝色圆珠笔：勾选、签字
STAMP_RED = (176, 66, 58)

LEFT, RIGHT = 150, 1650
CONTENT_W = RIGHT - LEFT
CENTER_X = (LEFT + RIGHT) // 2

ORG_MAIN = "示例科技有限公司"
ORG_CENTER = "示例职业培训中心"
DISCLAIMER = "本文件为程序生成的演示样例，非真实文件"


# ---------------------------------------------------------------------------
# 字体与基础绘图工具
# ---------------------------------------------------------------------------

_font_cache: dict[tuple[str, int], ImageFont.FreeTypeFont] = {}


def _first_existing(paths: list[Path]) -> Path:
    for path in paths:
        if path.is_file():
            return path
    raise FileNotFoundError(f"找不到可用字体，候选路径：{paths}")


def get_font(weight: str, size: int) -> ImageFont.FreeTypeFont:
    """按字重/字号取缓存字体，避免反复打开大体积中文字体。"""
    key = (weight, max(8, int(size)))
    if key not in _font_cache:
        _font_cache[key] = ImageFont.truetype(str(_first_existing(FONT_CANDIDATES[weight])), key[1])
    return _font_cache[key]


_signature_font_path = _first_existing(SIGN_FONT_CANDIDATES)


def text_w(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont) -> float:
    return draw.textlength(text, font=font)


def draw_center(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    text: str,
    font: ImageFont.FreeTypeFont,
    fill=INK,
) -> None:
    draw.text((cx, cy), text, font=font, fill=fill, anchor="mm")


def draw_rich_center(
    draw: ImageDraw.ImageDraw,
    cx: float,
    baseline: float,
    parts: list[tuple[str, ImageFont.FreeTypeFont, tuple[int, int, int]]],
) -> list[tuple[float, float]]:
    """在同一基线上绘制由多段字体拼成的居中一行，返回每段的 x 区间。"""
    widths = [text_w(draw, text, font) for text, font, _ in parts]
    x = cx - sum(widths) / 2.0
    spans: list[tuple[float, float]] = []
    for (text, font, fill), width in zip(parts, widths):
        draw.text((x, baseline), text, font=font, fill=fill, anchor="ls")
        spans.append((x, x + width))
        x += width
    return spans


def draw_letterspaced_center(
    draw: ImageDraw.ImageDraw,
    cx: float,
    baseline: float,
    text: str,
    font: ImageFont.FreeTypeFont,
    spacing: float,
    fill=GRAY,
) -> None:
    widths = [text_w(draw, ch, font) for ch in text]
    total = sum(widths) + spacing * max(0, len(text) - 1)
    x = cx - total / 2.0
    for ch, width in zip(text, widths):
        draw.text((x, baseline), ch, font=font, fill=fill, anchor="ls")
        x += width + spacing


def draw_header(draw: ImageDraw.ImageDraw, code: str, subtitle: str = "内部管理表单 · 仅作演示") -> None:
    """页眉：左侧虚构单位，右侧示例编号 + 示例文件小标签。"""
    draw.text((LEFT, 100), ORG_MAIN, font=get_font("medium", 29), fill=(51, 61, 65), anchor="lm")
    draw.text((LEFT, 143), subtitle, font=get_font("regular", 21), fill=GRAY, anchor="lm")
    draw.text((RIGHT, 100), code, font=get_font("medium", 24), fill=INK_SOFT, anchor="rm")

    badge_w, badge_h = 112, 34
    bx, by = RIGHT - badge_w, 130
    draw.rounded_rectangle(
        (bx, by, bx + badge_w, by + badge_h),
        radius=7,
        outline=(161, 149, 127),
        width=2,
        fill=(248, 243, 229),
    )
    draw.text(
        (bx + badge_w / 2, by + badge_h / 2 + 1),
        "示例文件",
        font=get_font("regular", 19),
        fill=(124, 94, 65),
        anchor="mm",
    )
    draw.line((LEFT, 186, RIGHT, 186), fill=LINE, width=2)


def draw_footer(draw: ImageDraw.ImageDraw, extra: str | None = None) -> None:
    """页脚统一放防误用声明。"""
    draw.line((LEFT, 2382, RIGHT, 2382), fill=LINE_LIGHT, width=1)
    draw.text((CENTER_X, 2417), DISCLAIMER, font=get_font("regular", 21), fill=(126, 127, 120), anchor="ma")
    text = extra or "DEMO SAMPLE · ALL DATA FICTIONAL"
    draw.text((CENTER_X, 2452), text, font=get_font("regular", 15), fill=(158, 156, 147), anchor="ma")


def draw_section(draw: ImageDraw.ImageDraw, x: int, y: int, title: str, width: int = CONTENT_W) -> None:
    """章节标题：短竖条 + 标题 + 细线，让页面有正式表单的层次。"""
    draw.rectangle((x, y + 3, x + 7, y + 30), fill=(59, 83, 91))
    draw.text((x + 18, y), title, font=get_font("bold", 29), fill=(48, 55, 58), anchor="la")
    title_w = text_w(draw, title, get_font("bold", 29))
    line_start = x + 18 + title_w + 18
    if line_start < x + width - 12:
        draw.line((line_start, y + 18, x + width, y + 18), fill=LINE_LIGHT, width=1)


def _shrink_font(
    draw: ImageDraw.ImageDraw,
    text: str,
    weight: str,
    size: int,
    max_width: float,
    min_size: int = 19,
) -> ImageFont.FreeTypeFont:
    font = get_font(weight, size)
    while size > min_size and text_w(draw, text, font) > max_width:
        size -= 1
        font = get_font(weight, size)
    return font


def draw_span_table(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    col_widths: list[int],
    row_heights: list[int],
    rows: list[list[tuple]],
) -> dict[str, list[int]]:
    """绘制支持跨列合并的细线表单。

    rows 的每个元素是一行的若干单元格；单元格格式为
    ``(起始列, 结束列, 文本, 样式)``，样式可选 label / header / value /
    center / amount / tiny / custom。
    返回横纵坐标，方便调用方在 custom 单元格里继续画勾选框或签字。
    """
    col_x = [x]
    for width in col_widths:
        col_x.append(col_x[-1] + width)
    row_y = [y]
    for height in row_heights:
        row_y.append(row_y[-1] + height)

    # 先铺 label / header 底色，再写文字，最后统一画线，线不会被文字压住太多。
    for r, row in enumerate(rows):
        y1, y2 = row_y[r], row_y[r + 1]
        for cell in row:
            c0, c1, text, style = cell[:4]
            align = cell[4] if len(cell) > 4 else None
            x1, x2 = col_x[c0], col_x[c1 + 1]

            if style in {"label", "header"}:
                draw.rectangle((x1 + 1, y1 + 1, x2 - 1, y2 - 1), fill=LABEL_BG if style == "label" else HEADER_BG)

            if style == "custom" or not text:
                continue

            if style == "header":
                font = get_font("bold", 27)
                draw.text(((x1 + x2) / 2, (y1 + y2) / 2), text, font=font, fill=(49, 56, 58), anchor="mm")
            elif style == "label":
                font = get_font("medium", 27)
                draw.text(((x1 + x2) / 2, (y1 + y2) / 2), text, font=font, fill=(55, 60, 61), anchor="mm")
            elif style == "tiny":
                font = _shrink_font(draw, text, "regular", 23, x2 - x1 - 36)
                draw.text((x1 + 18, (y1 + y2) / 2), text, font=font, fill=GRAY, anchor="lm")
            elif style == "amount":
                font = _shrink_font(draw, text, "medium", 28, x2 - x1 - 36)
                draw.text((x2 - 26, (y1 + y2) / 2), text, font=font, fill=INK, anchor="rm")
            elif style == "center":
                font = _shrink_font(draw, text, "regular", 27, x2 - x1 - 28)
                draw.text(((x1 + x2) / 2, (y1 + y2) / 2), text, font=font, fill=INK, anchor="mm")
            else:
                font = _shrink_font(draw, text, "regular", 27, x2 - x1 - 44)
                draw.text((x1 + 24, (y1 + y2) / 2), text, font=font, fill=INK, anchor="lm")

    # 外框略粗，内部线稍细。
    draw.rectangle((col_x[0], row_y[0], col_x[-1], row_y[-1]), outline=LINE, width=3)
    for yy in row_y[1:-1]:
        draw.line((col_x[0], yy, col_x[-1], yy), fill=LINE, width=2)
    for r, row in enumerate(rows):
        y1, y2 = row_y[r] + 1, row_y[r + 1] - 1
        boundaries = set()
        for cell in row:
            c0, _, _, _ = cell[:4]
            boundaries.add(col_x[c0])
        boundaries.add(col_x[-1])
        for bx in sorted(boundaries):
            draw.line((bx, y1, bx, y2), fill=LINE, width=2)

    return {"xs": col_x, "ys": row_y}


def draw_checkbox(
    draw: ImageDraw.ImageDraw,
    x: float,
    cy: float,
    checked: bool,
    label: str | None = None,
    size: int = 25,
    label_font: ImageFont.FreeTypeFont | None = None,
) -> float:
    """画一个方框和一个略带抖动的手写勾，返回该选项后的 x 坐标。"""
    box = (x, cy - size / 2, x + size, cy + size / 2)
    draw.rectangle(box, outline=(87, 91, 88), width=2)
    if checked:
        # 勾的落笔略低于中心，收笔略超出方框，模拟圆珠笔的手写轨迹。
        pts = [
            (x + size * 0.18, cy + size * 0.02),
            (x + size * 0.42, cy + size * 0.28),
            (x + size * 0.86, cy - size * 0.35),
        ]
        draw.line(pts, fill=PEN_BLUE, width=max(3, int(size * 0.14)), joint="curve")
    if label:
        font = label_font or get_font("regular", 26)
        draw.text((x + size + 10, cy), label, font=font, fill=INK, anchor="lm")
        return x + size + 10 + text_w(draw, label, font)
    return x + size


def draw_check_option_group(
    draw: ImageDraw.ImageDraw,
    x: float,
    cy: float,
    options: list[tuple[str, bool]],
    font: ImageFont.FreeTypeFont | None = None,
    gap: int = 26,
) -> None:
    font = font or get_font("regular", 26)
    for label, checked in options:
        x = draw_checkbox(draw, x, cy, checked, label, label_font=font) + gap


# ---------------------------------------------------------------------------
# 手写感签字 / 纸纹
# ---------------------------------------------------------------------------


def _bezier(points: list[tuple[float, float]], steps: int = 50) -> list[tuple[float, float]]:
    """采样三次贝塞尔曲线，用于手绘风格的替代签字。"""
    (x0, y0), (x1, y1), (x2, y2), (x3, y3) = points
    out = []
    for i in range(steps + 1):
        t = i / steps
        u = 1 - t
        x = u**3 * x0 + 3 * u**2 * t * x1 + 3 * u * t**2 * x2 + t**3 * x3
        y = u**3 * y0 + 3 * u**2 * t * y1 + 3 * u * t**2 * y2 + t**3 * y3
        out.append((x, y))
    return out


def draw_signature(
    page: Image.Image,
    box: tuple[float, float, float, float],
    name: str,
    seed: int,
    angle: float = -2.5,
) -> None:
    """在指定框内贴一枚手写感签字。

    优先使用系统里的手写体；若没有该字体，则用几条贝塞尔曲线模拟签名。
    签字层带一点旋转并叠加一条收笔横线，避免看上去像印刷字。
    """
    x1, y1, x2, y2 = box
    box_w, box_h = max(1, int(x2 - x1)), max(1, int(y2 - y1))
    layer_w, layer_h = box_w + 70, box_h + 44
    layer = Image.new("RGBA", (layer_w, layer_h), (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)
    rng = random.Random(seed)
    ink = (*PEN_BLUE, 238)

    try:
        font_size = max(36, min(76, int(box_h * 0.78)))
        font = ImageFont.truetype(str(_signature_font_path), font_size)
        bbox = ld.textbbox((0, 0), name, font=font, stroke_width=1)
        text_w_px, text_h_px = bbox[2] - bbox[0], bbox[3] - bbox[1]
        tx = (layer_w - text_w_px) / 2 - bbox[0]
        ty = (layer_h - text_h_px) / 2 - bbox[1] - 2
        ld.text((tx, ty), name, font=font, fill=ink, stroke_width=1, stroke_fill=ink)
        # 收笔一道很轻的横画，让签名不像居中排版的字。
        fy = ty + text_h_px + rng.uniform(1, 5)
        sx1 = tx + rng.uniform(-2, 5)
        sx2 = tx + text_w_px + rng.uniform(30, 62)
        flourish = _bezier(
            [
                (sx1, fy),
                (sx1 + (sx2 - sx1) * 0.3, fy - rng.uniform(2, 8)),
                (sx1 + (sx2 - sx1) * 0.7, fy + rng.uniform(1, 7)),
                (sx2, fy - rng.uniform(1, 5)),
            ],
            steps=38,
        )
        ld.line(flourish, fill=(*PEN_BLUE, 205), width=max(2, font_size // 24), joint="curve")
    except Exception:  # 字体缺失时退化为抽象连笔
        cy = layer_h * 0.53
        strokes = [
            [(0.06, 0.50), (0.15, 0.22), (0.37, 0.18), (0.29, 0.50)],
            [(0.18, 0.53), (0.05, 0.70), (0.28, 0.80), (0.42, 0.55)],
            [(0.44, 0.40), (0.55, 0.18), (0.61, 0.71), (0.79, 0.66)],
            [(0.58, 0.35), (0.76, 0.34), (0.64, 0.55), (0.91, 0.50)],
        ]
        for stroke in strokes:
            pts = _bezier([(layer_w * a, layer_h * b) for a, b in stroke])
            ld.line(pts, fill=ink, width=max(3, int(box_h * 0.045)), joint="curve")

    angle = angle + rng.uniform(-1.4, 1.4)
    rotated = layer.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)
    px = int(x1 + (box_w - rotated.width) / 2)
    py = int(y1 + (box_h - rotated.height) / 2)
    page.alpha_composite(rotated, (px, py))


def draw_stamp(page: Image.Image, center: tuple[int, int], seed: int) -> None:
    """盖一枚淡红色示例章：文字明确标注“示例”，不含任何真实机构标识。"""
    cx, cy = center
    size = 344
    layer = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    color = (*STAMP_RED, 120)
    d.ellipse((20, 20, size - 20, size - 20), outline=color, width=7)
    d.ellipse((37, 37, size - 37, size - 37), outline=color, width=2)
    d.text((size / 2, size / 2 - 27), "示例", font=get_font("bold", 53), fill=color, anchor="mm")
    d.text((size / 2, size / 2 + 42), "培训专用章", font=get_font("medium", 31), fill=color, anchor="mm")
    d.text((size / 2, size / 2 + 89), "DEMO ONLY", font=get_font("medium", 15), fill=color, anchor="mm")
    d.line((104, size - 104, size - 104, size - 104), fill=color, width=2)
    rng = random.Random(seed)
    rotated = layer.rotate(rng.uniform(-18, -10), resample=Image.Resampling.BICUBIC, expand=True)
    page.alpha_composite(rotated, (int(cx - rotated.width / 2), int(cy - rotated.height / 2)))


def make_paper_texture(seed: int) -> Image.Image:
    """生成略暖的纸面：低对比云斑 + 细颗粒 + 少量纤维，绝不使用纯白。"""
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:PAGE_H, 0:PAGE_W].astype(np.float32)

    base = np.empty((PAGE_H, PAGE_W, 3), dtype=np.float32)
    # 从左上的极淡暖白渐变到右下稍微灰一点，模拟纸张本身的色差。
    grad_x = xx / (PAGE_W - 1)
    grad_y = yy / (PAGE_H - 1)
    for i, value in enumerate(PAPER_BASE):
        base[..., i] = value + 2.8 * (1 - grad_x) + 1.4 * (1 - grad_y)

    # 低频云斑（放大模糊后的随机场）与细颗粒。
    low = rng.normal(0, 1, (PAGE_H // 28 + 2, PAGE_W // 28 + 2)).astype(np.float32)
    low = cv2.resize(low, (PAGE_W, PAGE_H), interpolation=cv2.INTER_CUBIC)
    low = cv2.GaussianBlur(low, (0, 0), 28)
    low = low / max(1e-6, float(np.std(low)))
    fine = rng.normal(0, 1, (PAGE_H, PAGE_W)).astype(np.float32)
    base += low[..., None] * 2.4

    # 纸张纤维：少量很淡的短线，避免像屏幕一样干净。
    fiber = np.zeros((PAGE_H, PAGE_W), dtype=np.float32)
    for _ in range(450):
        fx = int(rng.integers(0, PAGE_W))
        fy = int(rng.integers(0, PAGE_H))
        length = int(rng.integers(8, 42))
        angle = float(rng.uniform(-0.35, 0.35))
        x2 = int(fx + length * math.cos(angle))
        y2 = int(fy + length * math.sin(angle))
        cv2.line(fiber, (fx, fy), (x2, y2), float(rng.uniform(-1, 1)), 1, cv2.LINE_AA)
    fiber = cv2.GaussianBlur(fiber, (3, 3), 0.55)
    base += fiber[..., None] * 1.7
    base += fine[..., None] * 0.72

    return Image.fromarray(np.clip(base, 0, 255).astype(np.uint8), mode="RGB").convert("RGBA")


def new_page(seed: int) -> tuple[Image.Image, ImageDraw.ImageDraw]:
    page = make_paper_texture(seed)
    return page, ImageDraw.Draw(page)


# ---------------------------------------------------------------------------
# 文档一：设备检修记录单
# ---------------------------------------------------------------------------


def build_checklist(seed: int = 101) -> Image.Image:
    page, draw = new_page(seed)
    draw_header(draw, "文件编号：DEMO-QA-0001")

    draw_center(draw, CENTER_X, 263, "设备检修记录单", get_font("bold", 76))
    draw_center(draw, CENTER_X, 336, "设备日常保养与安全检查", get_font("regular", 27), fill=INK_SOFT)

    draw_section(draw, LEFT, 392, "一、设备信息")
    info_rows = [
        [
            (0, 0, "设备名称", "label"),
            (1, 1, "示例空压机 01 号", "value"),
            (2, 2, "设备编号", "label"),
            (3, 3, "DEMO-0001", "value"),
        ],
        [
            (0, 0, "使用部门", "label"),
            (1, 1, "示例服务中心 · 运维部", "value"),
            (2, 2, "检修日期", "label"),
            (3, 3, "2026年11月18日", "value"),
        ],
        [
            (0, 0, "检修类别", "label"),
            (1, 1, "", "custom"),
            (2, 2, "检修人员", "label"),
            (3, 3, "张三", "value"),
        ],
    ]
    info = draw_span_table(draw, LEFT, 432, [170, 580, 170, 580], [68, 68, 68], info_rows)
    draw_check_option_group(
        draw,
        info["xs"][1] + 30,
        info["ys"][3] - 34,
        [("日常保养", True), ("故障维修", False), ("专项检查", False)],
        font=get_font("regular", 27),
        gap=24,
    )

    draw_section(draw, LEFT, 688, "二、检查项目")
    col_widths = [84, 416, 468, 532]
    headers = [
        (0, 0, "序号", "header"),
        (1, 1, "检查项目", "header"),
        (2, 2, "检查结果", "header"),
        (3, 3, "备注", "header"),
    ]
    check_items = [
        ("电源线及插头", "无松动、无破损"),
        ("机身与紧固件", "表面清洁，螺钉紧固"),
        ("散热风扇", "运转平稳，无异响"),
        ("进风过滤网", "已清理积尘"),
        ("润滑与油位", "油位在刻度线内"),
        ("压力表读数", "0.60 MPa（示例值）"),
        ("安全保护装置", "动作可靠"),
        ("接地保护", "连接牢固，标识清晰"),
        ("运行试机", "空载运行 10 分钟"),
    ]
    table_rows = [headers]
    for i, (item, note) in enumerate(check_items, 1):
        table_rows.append(
            [
                (0, 0, f"{i:02d}", "center"),
                (1, 1, item, "value"),
                (2, 2, "", "custom"),
                (3, 3, note, "value"),
            ]
        )
    table = draw_span_table(draw, LEFT, 728, col_widths, [64] + [82] * 9, table_rows)
    for row_idx in range(1, 10):
        cy = (table["ys"][row_idx] + table["ys"][row_idx + 1]) / 2
        draw_check_option_group(
            draw,
            table["xs"][2] + 48,
            cy,
            [("正常", True), ("异常", False)],
            font=get_font("regular", 25),
            gap=34,
        )

    # 检修结论：浅底框，模拟印刷表单上的结论栏。
    box = (LEFT, 1508, RIGHT, 1626)
    draw.rounded_rectangle(box, radius=4, fill=NOTE_BG, outline=LINE_LIGHT, width=2)
    draw.text((LEFT + 26, 1534), "检修结论", font=get_font("bold", 26), fill=(54, 60, 62), anchor="la")
    draw.text(
        (LEFT + 148, 1532),
        "设备运行正常，各项指标符合示例要求，建议 30 天后复检。",
        font=get_font("regular", 26),
        fill=INK,
        anchor="la",
    )
    draw.text(
        (LEFT + 26, 1582),
        "补充说明：本次记录为合成演示数据，不对应任何真实设备。",
        font=get_font("regular", 22),
        fill=GRAY,
        anchor="la",
    )

    # 签字区：两个带基线的签字栏，分别放蓝色手写签名。
    draw_section(draw, LEFT, 1682, "三、签字确认")
    sig_top, sig_height = 1724, 280
    for idx, (x, role, name, date, text_seed) in enumerate(
        [
            (LEFT, "检修人员", "张三", "2026年11月18日", 11),
            (LEFT + 780, "复核人员", "李四", "2026年11月19日", 12),
        ]
    ):
        x2 = x + 720
        draw.rounded_rectangle(
            (x, sig_top, x2, sig_top + sig_height),
            radius=4,
            fill=(249, 246, 238),
            outline=LINE_LIGHT,
            width=2,
        )
        draw.text((x + 24, sig_top + 24), f"{role}（签字）", font=get_font("medium", 25), fill=INK_SOFT, anchor="la")
        draw_signature(page, (x + 54, sig_top + 80, x + 430, sig_top + 182), name, text_seed, angle=-3.0)
        draw.line((x + 24, sig_top + 198, x2 - 24, sig_top + 198), fill=(154, 157, 151), width=1)
        draw.text(
            (x + 24, sig_top + 222),
            f"姓名：{name}     签字日期：{date}",
            font=get_font("regular", 22),
            fill=GRAY,
            anchor="la",
        )

    draw.text(
        (CENTER_X, 2250),
        "备注：发现异常时应立即停机，并按示例流程填写处理记录。",
        font=get_font("regular", 21),
        fill=GRAY,
        anchor="ma",
    )
    draw_footer(draw)
    return page.convert("RGB")


# ---------------------------------------------------------------------------
# 文档二：请假申请表
# ---------------------------------------------------------------------------


def build_leave_form(seed: int = 202) -> Image.Image:
    page, draw = new_page(seed)
    draw_header(draw, "表单编号：DEMO-HR-0002")

    draw_center(draw, CENTER_X, 266, "请假申请表", get_font("bold", 78))
    draw_center(draw, CENTER_X, 338, "员工休假申请与审批记录", get_font("regular", 27), fill=INK_SOFT)

    draw_section(draw, LEFT, 392, "一、申请信息")
    rows = [
        [
            (0, 0, "姓名", "label"),
            (1, 1, "张三", "value"),
            (2, 2, "工号", "label"),
            (3, 3, "DEMO-EMP-0042", "value"),
        ],
        [
            (0, 0, "部门", "label"),
            (1, 1, "示例服务中心 · 运维部", "value"),
            (2, 2, "岗位", "label"),
            (3, 3, "设备维护", "value"),
        ],
        [
            (0, 0, "请假类型", "label"),
            (1, 1, "", "custom"),
            (2, 2, "申请日期", "label"),
            (3, 3, "2026年11月18日", "value"),
        ],
        [
            (0, 0, "开始时间", "label"),
            (1, 1, "2026年11月20日 09:00", "value"),
            (2, 2, "结束时间", "label"),
            (3, 3, "2026年11月20日 18:00", "value"),
        ],
        [
            (0, 0, "请假天数", "label"),
            (1, 1, "1 天", "value"),
            (2, 2, "工作交接人", "label"),
            (3, 3, "李四", "value"),
        ],
        [
            (0, 0, "请假事由", "label"),
            (1, 3, "家中有事，需请假一天。", "value"),
        ],
        [
            (0, 0, "工作交接", "label"),
            (1, 3, "当日设备巡检工作已与李四交接，紧急事项按值班表处理。", "value"),
        ],
    ]
    info = draw_span_table(
        draw,
        LEFT,
        432,
        [180, 570, 180, 570],
        [66, 66, 66, 66, 66, 116, 116],
        rows,
    )
    cy = (info["ys"][2] + info["ys"][3]) / 2
    draw_check_option_group(
        draw,
        info["xs"][1] + 26,
        cy,
        [("事假", True), ("年假", False), ("病假", False), ("调休", False)],
        font=get_font("regular", 25),
        gap=22,
    )

    draw_section(draw, LEFT, 1072, "二、审批记录")
    approval_headers = [
        (0, 0, "审批环节", "header"),
        (1, 1, "审批人", "header"),
        (2, 2, "审批意见", "header"),
        (3, 3, "签字确认", "header"),
        (4, 4, "日期", "header"),
    ]
    approval_rows = [
        approval_headers,
        [
            (0, 0, "部门负责人", "label"),
            (1, 1, "李四", "center"),
            (2, 2, "同意，工作已交接。", "value"),
            (3, 3, "", "custom"),
            (4, 4, "2026年11月18日", "tiny"),
        ],
        [
            (0, 0, "人力资源部", "label"),
            (1, 1, "王五", "center"),
            (2, 2, "同意，按事假计。", "value"),
            (3, 3, "", "custom"),
            (4, 4, "2026年11月19日", "tiny"),
        ],
    ]
    approval = draw_span_table(
        draw,
        LEFT,
        1112,
        [240, 190, 400, 450, 220],
        [60, 158, 158],
        approval_rows,
    )
    for i, (name, text_seed) in enumerate([("李四", 21), ("王五", 22)], start=1):
        y1 = approval["ys"][i] + 16
        y2 = approval["ys"][i + 1] - 14
        draw_signature(page, (approval["xs"][3] + 45, y1, approval["xs"][4] - 30, y2), name, text_seed, angle=-2.2)

    # 申请人确认：大一点的行，便于在手机照片里看清签字栏结构。
    confirm_top = 1560
    draw.rounded_rectangle(
        (LEFT, confirm_top, RIGHT, confirm_top + 232),
        radius=4,
        fill=NOTE_BG,
        outline=LINE_LIGHT,
        width=2,
    )
    draw.text(
        (LEFT + 28, confirm_top + 26),
        "申请人确认：本人已知悉请假相关制度，所填信息真实有效（示例）。",
        font=get_font("regular", 24),
        fill=INK,
        anchor="la",
    )
    draw.text((LEFT + 28, confirm_top + 86), "申请人签字：", font=get_font("medium", 24), fill=INK_SOFT, anchor="la")
    draw_signature(page, (LEFT + 180, confirm_top + 66, LEFT + 450, confirm_top + 154), "张三", 23, angle=-2.8)
    draw.line((LEFT + 28, confirm_top + 162, LEFT + 690, confirm_top + 162), fill=(154, 157, 151), width=1)
    draw.text(
        (LEFT + 28, confirm_top + 184),
        "签字日期：2026年11月18日",
        font=get_font("regular", 21),
        fill=GRAY,
        anchor="la",
    )
    draw.line((LEFT + 780, confirm_top + 66, LEFT + 780, confirm_top + 194), fill=LINE_LIGHT, width=1)
    draw.text((LEFT + 816, confirm_top + 86), "审批状态", font=get_font("medium", 22), fill=INK_SOFT, anchor="la")
    draw_check_option_group(
        draw,
        LEFT + 830,
        confirm_top + 142,
        [("已审批", True), ("待审批", False)],
        font=get_font("regular", 24),
        gap=30,
    )

    # 底部提示区，内容是虚构的样例规则，避免页面显得空。
    tips_top = 1852
    draw.rounded_rectangle(
        (LEFT, tips_top, RIGHT, tips_top + 238),
        radius=4,
        fill=(248, 245, 237),
        outline=LINE_LIGHT,
        width=2,
    )
    draw.text((LEFT + 28, tips_top + 24), "请假说明", font=get_font("bold", 24), fill=(54, 60, 62), anchor="la")
    tip_lines = [
        "1. 请假一天以内由部门负责人审批，超过一天须经人力资源部审批。",
        "2. 请提前完成工作交接，并在返岗后及时办理销假。",
        "3. 本表所有姓名、编号、审批信息均为程序生成的示例数据。",
    ]
    for i, line in enumerate(tip_lines):
        draw.text((LEFT + 30, tips_top + 76 + i * 46), line, font=get_font("regular", 22), fill=INK_SOFT, anchor="la")

    draw_footer(draw)
    return page.convert("RGB")


# ---------------------------------------------------------------------------
# 文档三：费用报销单
# ---------------------------------------------------------------------------


def build_receipt(seed: int = 303) -> Image.Image:
    page, draw = new_page(seed)
    draw_header(draw, "单据编号：DEMO-RCPT-0007")

    draw_center(draw, CENTER_X, 266, "费用报销单", get_font("bold", 78))
    draw_center(draw, CENTER_X, 338, "日常费用明细与审批", get_font("regular", 27), fill=INK_SOFT)

    draw_section(draw, LEFT, 392, "一、报销信息")
    info_rows = [
        [
            (0, 0, "报销人", "label"),
            (1, 1, "张三", "value"),
            (2, 2, "工号", "label"),
            (3, 3, "DEMO-EMP-0042", "value"),
        ],
        [
            (0, 0, "所属部门", "label"),
            (1, 1, "示例服务中心 · 运维部", "value"),
            (2, 2, "报销日期", "label"),
            (3, 3, "2026年11月19日", "value"),
        ],
        [
            (0, 0, "报销事由", "label"),
            (1, 1, "设备维护耗材及交通费（示例）", "value"),
            (2, 2, "附件", "label"),
            (3, 3, "示例票据 3 张", "value"),
        ],
    ]
    draw_span_table(draw, LEFT, 432, [170, 580, 170, 580], [68, 68, 68], info_rows)
    draw_section(draw, LEFT, 676, "二、费用明细")

    expense_headers = [
        (0, 0, "序号", "header"),
        (1, 1, "日期", "header"),
        (2, 2, "费用项目 / 摘要", "header"),
        (3, 3, "金额（元）", "header"),
        (4, 4, "附件", "header"),
    ]
    expenses = [
        ("1", "11月12日", "市内公共交通（示例）", "46.00", "电子小票 1 张"),
        ("2", "11月13日", "办公文具（示例）", "128.50", "发票 2 张"),
        ("3", "11月14日", "资料打印装订（示例）", "32.00", "发票 1 张"),
        ("4", "11月15日", "设备维护耗材（示例）", "80.00", "发票 1 张"),
    ]
    expense_rows = [expense_headers]
    for no, date, item, amount, attach in expenses:
        expense_rows.append(
            [
                (0, 0, no, "center"),
                (1, 1, date, "center"),
                (2, 2, item, "value"),
                (3, 3, f"¥ {amount}", "amount"),
                (4, 4, attach, "value"),
            ]
        )
    expense_rows.append(
        [
            (0, 2, "合计（小写）", "label"),
            (3, 3, "¥ 286.50", "amount"),
            (4, 4, "共 4 项", "center"),
        ]
    )
    expense_rows.append(
        [
            (0, 2, "合计（大写）", "label"),
            (3, 4, "人民币贰佰捌拾陆元伍角整", "value"),
        ]
    )
    expense = draw_span_table(
        draw,
        LEFT,
        716,
        [80, 220, 580, 240, 380],
        [60, 82, 82, 82, 82, 72, 72],
        expense_rows,
    )

    draw_section(draw, LEFT, 1332, "三、审批确认")
    approval_top, approval_h = 1372, 256
    cols = [
        (LEFT, "部门负责人", "李四", "2026年11月19日", 31),
        (LEFT + 510, "财务审核", "王五", "2026年11月20日", 32),
        (LEFT + 1020, "报销人", "张三", "2026年11月19日", 33),
    ]
    for x, role, name, date, text_seed in cols:
        x2 = x + 480
        draw.rounded_rectangle(
            (x, approval_top, x2, approval_top + approval_h),
            radius=4,
            fill=(249, 246, 238),
            outline=LINE_LIGHT,
            width=2,
        )
        draw.text((x + 24, approval_top + 22), f"{role}（签字）", font=get_font("medium", 24), fill=INK_SOFT, anchor="la")
        draw.text((x + 24, approval_top + 60), f"姓名：{name}", font=get_font("regular", 21), fill=GRAY, anchor="la")
        draw_signature(page, (x + 38, approval_top + 94, x2 - 42, approval_top + 184), name, text_seed, angle=-2.4)
        draw.line((x + 24, approval_top + 196, x2 - 24, approval_top + 196), fill=(154, 157, 151), width=1)
        draw.text((x + 24, approval_top + 216), f"日期：{date}", font=get_font("regular", 20), fill=GRAY, anchor="la")

    # 附件说明 / 支付方式，让页面下半部分有真实报销单的信息层级。
    note_top = 1700
    draw.rounded_rectangle(
        (LEFT, note_top, RIGHT, note_top + 260),
        radius=4,
        fill=NOTE_BG,
        outline=LINE_LIGHT,
        width=2,
    )
    draw.text((LEFT + 28, note_top + 24), "附件与审核说明", font=get_font("bold", 24), fill=(54, 60, 62), anchor="la")
    draw.text(
        (LEFT + 30, note_top + 78),
        "附件清单：示例电子小票 1 张、示例发票 2 张。",
        font=get_font("regular", 23),
        fill=INK_SOFT,
        anchor="la",
    )
    draw.text(
        (LEFT + 30, note_top + 124),
        "审核意见：票据齐全，金额无误；本单据及所有信息均为程序合成的演示样例。",
        font=get_font("regular", 22),
        fill=GRAY,
        anchor="la",
    )
    draw.text(
        (LEFT + 30, note_top + 174),
        "备注：本页金额、姓名与单位均为虚构，不对应任何真实报销事项。",
        font=get_font("regular", 21),
        fill=(149, 149, 141),
        anchor="la",
    )

    # 领款确认：补齐报销单常见的付款/签收环节，也让页面下半部分更完整。
    draw_section(draw, LEFT, 2018, "四、领款确认")
    pay_rows = [
        [
            (0, 0, "付款方式", "label"),
            (1, 1, "现金（示例）", "value"),
            (2, 2, "付款日期", "label"),
            (3, 3, "2026年11月20日", "value"),
        ],
        [
            (0, 0, "领款人（签字）", "label"),
            (1, 1, "", "custom"),
            (2, 2, "出纳（签字）", "label"),
            (3, 3, "", "custom"),
        ],
    ]
    pay = draw_span_table(draw, LEFT, 2058, [210, 540, 210, 540], [74, 118], pay_rows)
    draw_signature(page, (pay["xs"][1] + 24, pay["ys"][1] + 8, pay["xs"][2] - 24, pay["ys"][2] - 8), "张三", 34, angle=-2.6)
    draw_signature(page, (pay["xs"][3] + 24, pay["ys"][1] + 8, pay["xs"][4] - 24, pay["ys"][2] - 8), "王五", 35, angle=-2.0)

    draw_footer(draw)
    return page.convert("RGB")


# ---------------------------------------------------------------------------
# 文档四：培训合格证明（最终照片中整页旋转 90°）
# ---------------------------------------------------------------------------


def build_certificate(seed: int = 404) -> Image.Image:
    page, draw = new_page(seed)

    # 双线边框 + 四角短线，保持证书感但不使用任何 logo。
    outer = (102, 102, 1698, 2444)
    inner = (126, 126, 1674, 2420)
    draw.rectangle(outer, outline=(72, 102, 105), width=5)
    draw.rectangle(inner, outline=(129, 148, 145), width=2)
    corner = 40
    for x, sx in ((inner[0], 1), (inner[2], -1)):
        for y, sy in ((inner[1], 1), (inner[3], -1)):
            draw.line((x + sx * 10, y, x + sx * (corner + 10), y), fill=(72, 102, 105), width=3)
            draw.line((x, y + sy * 10, x, y + sy * (corner + 10)), fill=(72, 102, 105), width=3)

    # 顶部机构与标题。
    draw_letterspaced_center(draw, CENTER_X, 244, "示 例 职 业 培 训 中 心", get_font("medium", 30), 1.5, fill=(58, 79, 80))
    draw_center(draw, CENTER_X, 352, "培训合格证明", get_font("bold", 86), fill=(42, 57, 59))
    draw_letterspaced_center(draw, CENTER_X, 432, "CERTIFICATE OF COMPLETION", get_font("medium", 18), 5.0, fill=(119, 129, 126))

    # 标题下的细线 + 中央菱形装饰。
    draw.line((430, 484, 806, 484), fill=(151, 165, 159), width=1)
    draw.line((994, 484, 1370, 484), fill=(151, 165, 159), width=1)
    cx, cy = CENTER_X, 484
    draw.polygon([(cx, cy - 8), (cx + 8, cy), (cx, cy + 8), (cx - 8, cy)], outline=(86, 113, 112), fill=(86, 113, 112))

    draw_center(draw, CENTER_X, 528, "证书编号：DEMO-CERT-0009", get_font("regular", 23), fill=GRAY)

    # 正文：逐行居中，姓名加粗。
    body_font = get_font("regular", 35)
    name_font = get_font("bold", 38)
    body_color = (51, 56, 57)
    draw_rich_center(
        draw,
        CENTER_X,
        676,
        [
            ("兹证明  ", body_font, body_color),
            ("张三", name_font, (41, 54, 59)),
            ("  同志（工号：DEMO-EMP-0042）", body_font, body_color),
        ],
    )
    draw_center(draw, CENTER_X, 756, "于 2026 年 11 月 10 日至 11 月 14 日", body_font, fill=body_color)
    draw_center(draw, CENTER_X, 836, "参加本中心举办的「设备安全操作（示例）」培训，", body_font, fill=body_color)
    draw_center(draw, CENTER_X, 916, "完成规定课程，经考核成绩合格，特发此证。", body_font, fill=body_color)

    # 培训信息条：细线上下包住，填充极浅的灰绿底色。
    info_top, info_bottom = 1058, 1210
    draw.rounded_rectangle(
        (286, info_top, 1514, info_bottom),
        radius=3,
        fill=(246, 245, 237),
        outline=(167, 177, 171),
        width=2,
    )
    col_x = [286, 695, 1104, 1514]
    for x in col_x[1:-1]:
        draw.line((x, info_top + 24, x, info_bottom - 24), fill=(177, 184, 177), width=1)
    info_items = [
        ("培训课程", "设备安全操作（示例）"),
        ("培训学时", "16 学时"),
        ("考核结果", "合格"),
    ]
    for i, (label, value) in enumerate(info_items):
        x1, x2 = col_x[i], col_x[i + 1]
        draw.text(((x1 + x2) / 2, info_top + 54), label, font=get_font("regular", 21), fill=GRAY, anchor="mm")
        f = get_font("medium", 28) if i != 0 else get_font("medium", 25)
        draw.text(((x1 + x2) / 2, info_top + 106), value, font=f, fill=(49, 60, 61), anchor="mm")

    # 落款：机构、日期、负责人签名、示例章。
    draw_letterspaced_center(draw, CENTER_X, 1510, "特 此 证 明", get_font("medium", 28), 4.0, fill=(76, 93, 93))
    draw.line((760, 1560, 1040, 1560), fill=(167, 176, 170), width=1)

    draw.text((1110, 1720), "示例职业培训中心", font=get_font("bold", 38), fill=(48, 64, 65), anchor="la")
    draw.text((1110, 1792), "2026 年 11 月 18 日", font=get_font("regular", 27), fill=(67, 73, 72), anchor="la")

    draw.text((500, 1748), "培训负责人（签字）：", font=get_font("regular", 22), fill=INK_SOFT, anchor="la")
    draw_signature(page, (720, 1698, 1000, 1818), "王五", 41, angle=-3.2)
    draw.text((500, 1836), "王五", font=get_font("regular", 22), fill=GRAY, anchor="la")
    draw_stamp(page, (1215, 2000), 42)

    # 证书内页底部的免责声明；最终图片旋转后依然位于纸张底部。
    draw.line((250, 2342, 1550, 2342), fill=(180, 184, 176), width=1)
    draw.text((CENTER_X, 2378), DISCLAIMER, font=get_font("regular", 20), fill=(130, 132, 123), anchor="ma")
    draw.text(
        (CENTER_X, 2408),
        "DEMO CERTIFICATE · FICTIONAL TRAINING RECORD",
        font=get_font("regular", 14),
        fill=(159, 160, 150),
        anchor="ma",
    )
    return page.convert("RGB")


# ---------------------------------------------------------------------------
# 桌面、投影、透视和手机拍摄质感
# ---------------------------------------------------------------------------


DESK_PROFILES: dict[str, dict] = {
    "cool_grey": {
        "start": (201, 199, 190),
        "end": (164, 164, 159),
        "grain": 0.0,
        "light": (0.24, 0.18),
        "seed_offset": 17,
    },
    "pale_oak": {
        "start": (214, 190, 159),
        "end": (175, 148, 117),
        "grain": 1.0,
        "light": (0.20, 0.24),
        "seed_offset": 31,
    },
    "greige": {
        "start": (198, 194, 183),
        "end": (158, 157, 151),
        "grain": 0.0,
        "light": (0.30, 0.16),
        "seed_offset": 47,
    },
    "warm_walnut": {
        "start": (163, 138, 111),
        "end": (112, 91, 72),
        "grain": 1.0,
        "light": (0.22, 0.20),
        "seed_offset": 59,
    },
}


def make_desk(width: int, height: int, profile_name: str, seed: int) -> np.ndarray:
    """生成带光照渐变的桌面纹理，返回 float32 RGB（0～255）。"""
    profile = DESK_PROFILES[profile_name]
    rng = np.random.default_rng(seed + profile["seed_offset"])
    yy, xx = np.mgrid[0:height, 0:width].astype(np.float32)

    u = xx / max(1, width - 1) * 0.58 + yy / max(1, height - 1) * 0.42
    # 两侧稍暗、中间偏亮的柔和渐变。
    u = np.clip(u, 0, 1)
    start = np.array(profile["start"], dtype=np.float32)
    end = np.array(profile["end"], dtype=np.float32)
    arr = start[None, None, :] + (end - start)[None, None, :] * u[..., None]

    # 低频斑驳：图像处理里常用的“放大随机场”，给桌面一点不均匀。
    small = rng.normal(0, 1, (height // 24 + 3, width // 24 + 3)).astype(np.float32)
    mottle = cv2.resize(small, (width, height), interpolation=cv2.INTER_CUBIC)
    mottle = cv2.GaussianBlur(mottle, (0, 0), 22)
    mottle /= max(1e-6, float(np.std(mottle)))
    arr += mottle[..., None] * (2.0 if float(profile["grain"]) else 2.8)

    # 木纹：低频正弦条纹 + 轻微扭曲，叠加少量细长划痕。
    grain_strength = float(profile["grain"])
    if grain_strength:
        warp = cv2.GaussianBlur(
            cv2.resize(
                rng.normal(0, 1, (height // 40 + 2, width // 40 + 2)).astype(np.float32),
                (width, height),
                interpolation=cv2.INTER_CUBIC,
            ),
            (0, 0),
            20,
        )
        warp /= max(1e-6, float(np.std(warp)))
        # 横向木纹；不同频率叠加，避免规则得像墙纸。
        # 横向拉长的木纹：随机场在 x 方向压缩得比 y 方向更厉害，视觉上像长条木纹。
        elongated = rng.normal(
            0, 1, (max(6, height // 7 + 3), max(6, width // 100 + 3))
        ).astype(np.float32)
        elongated = cv2.resize(elongated, (width, height), interpolation=cv2.INTER_CUBIC)
        elongated = cv2.GaussianBlur(elongated, (0, 0), 1.2)
        elongated /= max(1e-6, float(np.std(elongated)))
        arr += elongated[..., None] * 3.1

        # 多频率细木纹，方向主要沿 x 轴铺开。
        stripes = (
            0.75 * np.sin(yy * 0.055 + warp * 2.2 + 0.8)
            + 0.45 * np.sin(yy * 0.014 + xx * 0.003 + warp * 0.9)
            + 0.32 * np.sin(yy * 0.19 + warp * 1.5)
            + 0.18 * np.sin(yy * 0.45 + xx * 0.012 + warp * 2.8)
        )
        stripes = cv2.GaussianBlur(stripes.astype(np.float32), (0, 0), 0.9)
        warm_shift = np.array([4.0, 1.5, 0.0], dtype=np.float32)  # RGB：让木纹稍微偏暖
        arr += (stripes[..., None] * 4.8 + warm_shift * 1.4) * grain_strength

        # 细划痕，透明度极低。
        scratches = np.zeros((height, width), dtype=np.float32)
        for _ in range(22):
            sx = int(rng.integers(0, width))
            sy = int(rng.integers(0, height))
            length = int(rng.integers(width // 10, width // 3))
            slope = float(rng.uniform(-0.015, 0.015))
            cv2.line(
                scratches,
                (sx, sy),
                (min(width - 1, sx + length), int(np.clip(sy + length * slope, 0, height - 1))),
                float(rng.uniform(-1, 1)),
                thickness=int(rng.integers(1, 3)),
                lineType=cv2.LINE_AA,
            )
        arr += cv2.GaussianBlur(scratches, (3, 3), 0.7)[..., None] * 1.8

    # 桌面本身先轻微虚化（不在景深中心），再补上可见但克制的细颗粒。
    arr = cv2.GaussianBlur(arr, (0, 0), 0.95)
    if not grain_strength:
        # 浅灰桌面加一点几乎察觉不到的斜向纤维感，避免像纯色渐变背景。
        weave = (
            np.sin(yy * 0.24 + xx * 0.045 + mottle * 0.6)
            + 0.45 * np.sin(yy * 0.61 - xx * 0.08)
        )
        arr += cv2.GaussianBlur(weave.astype(np.float32), (0, 0), 1.4)[..., None] * 0.65
    fine = rng.normal(0, 1.8, (height, width, 1)).astype(np.float32)
    chroma = rng.normal(0, 0.7, (height, width, 3)).astype(np.float32)
    arr += fine + chroma

    # 极少量桌面灰尘/细小划痕，只出现在留白区域，可增加手机拍摄的真实感。
    dust = np.zeros((height, width), dtype=np.float32)
    for _ in range(130):
        dx = int(rng.integers(0, width))
        dy = int(rng.integers(0, height))
        dust[dy, dx] += float(rng.uniform(-2.5, 1.2))
    arr += cv2.GaussianBlur(dust, (3, 3), 0.65)[..., None]

    # 场景照明：一个柔和光斑 + 整体斜向渐变。
    light_x = float(profile["light"][0]) * width
    light_y = float(profile["light"][1]) * height
    dist2 = ((xx - light_x) / width) ** 2 + ((yy - light_y) / height) ** 2
    hotspot = np.exp(-dist2 / 0.18)
    arr += hotspot[..., None] * np.array([10.0, 8.0, 5.0], dtype=np.float32)
    arr += ((0.5 - xx / width) * 4.0 + (0.5 - yy / height) * 3.0)[..., None]

    # 暗角；不要压得太重，避免桌面纹理变成黑边。
    nx = (xx - width / 2) / (width / 2)
    ny = (yy - height / 2) / (height / 2)
    vignette = 1.0 - 0.075 * np.clip((nx * nx * 0.8 + ny * ny * 1.0) ** 1.3, 0, 1)
    arr *= vignette[..., None]

    return np.clip(arr, 0, 255).astype(np.float32)


def perspective_spec(
    canvas_w: int,
    canvas_h: int,
    page_w: int,
    page_h: int,
    *,
    fraction: float,
    rng: np.random.Generator,
    angle_deg: float,
    center_shift: tuple[float, float] = (0.0, 0.0),
    min_margin: float = 0.088,
) -> np.ndarray:
    """计算纸张四角在照片中的坐标。

    先按画面短边/长边确定纸张大小，再给四角加 1.5%～3.0% 的透视偏移，
    整页旋转 ±1.4°～2.8°，最后按最小留白约束等比收缩，防止纸张出画。
    返回顺序为左上、右上、右下、左下。
    """
    if page_w >= page_h:  # 横向纸张（例如侧放的证书）
        w = canvas_w * fraction
        h = w * page_h / page_w
    else:
        h = canvas_h * fraction
        w = h * page_w / page_h
    cx = canvas_w * (0.5 + center_shift[0])
    cy = canvas_h * (0.5 + center_shift[1])

    base = np.array(
        [
            [cx - w / 2, cy - h / 2],
            [cx + w / 2, cy - h / 2],
            [cx + w / 2, cy + h / 2],
            [cx - w / 2, cy + h / 2],
        ],
        dtype=np.float32,
    )

    # 四个角的透视分量分别取 1.5%～3.1%，方向按种子变化。
    mags = rng.uniform(0.015, 0.031, size=(4, 2))
    mags *= rng.choice([-1.0, 1.0], size=(4, 2))
    base[:, 0] += mags[:, 0] * w
    base[:, 1] += mags[:, 1] * h

    theta = math.radians(angle_deg)
    rot = np.array([[math.cos(theta), -math.sin(theta)], [math.sin(theta), math.cos(theta)]], dtype=np.float32)
    rotated = (base - np.array([cx, cy], dtype=np.float32)) @ rot.T + np.array([cx, cy], dtype=np.float32)

    # 如果倾斜后越界或留白不足，就先围绕纸张中心等比缩小，再做最小平移，
    # 把所有边距压回 [min_margin, 画面尺寸 - min_margin] 的安全区。
    margin_x = min_margin * canvas_w
    margin_y = min_margin * canvas_h
    for _ in range(3):
        minx, miny = float(rotated[:, 0].min()), float(rotated[:, 1].min())
        maxx, maxy = float(rotated[:, 0].max()), float(rotated[:, 1].max())
        box_w = max(1.0, maxx - minx)
        box_h = max(1.0, maxy - miny)
        scale = min(
            1.0,
            (canvas_w - 2 * margin_x) / box_w,
            (canvas_h - 2 * margin_y) / box_h,
        )
        if scale < 0.9999:
            center = rotated.mean(axis=0)
            rotated = (rotated - center) * scale + center
        minx, miny = float(rotated[:, 0].min()), float(rotated[:, 1].min())
        maxx, maxy = float(rotated[:, 0].max()), float(rotated[:, 1].max())
        shift = np.zeros(2, dtype=np.float32)
        if minx < margin_x:
            shift[0] = margin_x - minx
        elif maxx > canvas_w - margin_x:
            shift[0] = (canvas_w - margin_x) - maxx
        if miny < margin_y:
            shift[1] = margin_y - miny
        elif maxy > canvas_h - margin_y:
            shift[1] = (canvas_h - margin_y) - maxy
        if abs(float(shift[0])) < 0.01 and abs(float(shift[1])) < 0.01:
            break
        rotated += shift

    return rotated.astype(np.float32)


def warp_page_onto_desk(
    page: Image.Image,
    canvas_w: int,
    canvas_h: int,
    *,
    desk: str,
    seed: int,
    fraction: float,
    angle_deg: float,
    center_shift: tuple[float, float],
    page_rotation: int = 0,
) -> np.ndarray:
    """把整页文档透视贴到桌面，返回 RGB float32 图像。"""
    if page_rotation:
        # PIL 的 ROTATE_90 是逆时针；文档四要求“旋转 90° 侧放”，用顺时针更自然。
        page = page.transpose(Image.Transpose.ROTATE_270 if page_rotation == 90 else page_rotation)

    page_np = np.array(page.convert("RGB"), dtype=np.uint8)
    page_h, page_w = page_np.shape[:2]

    rng = np.random.default_rng(seed)
    dst = perspective_spec(
        canvas_w,
        canvas_h,
        page_w,
        page_h,
        fraction=fraction,
        rng=rng,
        angle_deg=angle_deg,
        center_shift=center_shift,
    )
    src = np.array([[0, 0], [page_w, 0], [page_w, page_h], [0, page_h]], dtype=np.float32)
    matrix = cv2.getPerspectiveTransform(src, dst)

    # 页面的 alpha 通道用于后续遮罩、投影和边缘暗化。
    mask_src = np.full((page_h, page_w), 255, dtype=np.uint8)
    warped = cv2.warpPerspective(page_np, matrix, (canvas_w, canvas_h), flags=cv2.INTER_CUBIC)
    mask = cv2.warpPerspective(mask_src, matrix, (canvas_w, canvas_h), flags=cv2.INTER_LINEAR)
    mask = cv2.GaussianBlur(mask, (3, 3), 0.65)

    bg = make_desk(canvas_w, canvas_h, desk, seed)

    # 投影分两层：大而淡的悬空阴影 + 较小较实的接触阴影。
    shadow_broad = cv2.GaussianBlur(mask, (0, 0), max(12.0, min(canvas_w, canvas_h) * 0.022))
    shadow_tight = cv2.GaussianBlur(mask, (0, 0), max(3.0, min(canvas_w, canvas_h) * 0.0045))
    shadow_broad = cv2.warpAffine(
        shadow_broad,
        np.float32([[1, 0, canvas_w * 0.007], [0, 1, canvas_h * 0.012]]),
        (canvas_w, canvas_h),
    )
    shadow_tight = cv2.warpAffine(
        shadow_tight,
        np.float32([[1, 0, canvas_w * 0.0025], [0, 1, canvas_h * 0.0035]]),
        (canvas_w, canvas_h),
    )
    shadow = (shadow_broad.astype(np.float32) / 255.0) * 0.46
    shadow += (shadow_tight.astype(np.float32) / 255.0) * 0.25
    bg *= (1.0 - np.clip(shadow, 0, 0.7))[..., None]

    # 纸面照明：主光从左上来，右下略暗；再加少量低频纸面起伏。
    yy, xx = np.mgrid[0:canvas_h, 0:canvas_w].astype(np.float32)
    nx = xx / max(1, canvas_w - 1)
    ny = yy / max(1, canvas_h - 1)
    ill = 1.035 - 0.055 * nx - 0.060 * ny
    wrinkle_seed = seed + 9001
    wrill = np.random.default_rng(wrinkle_seed)
    wrinkle = cv2.resize(
        wrill.normal(0, 1, (max(4, canvas_h // 70), max(4, canvas_w // 70))).astype(np.float32),
        (canvas_w, canvas_h),
        interpolation=cv2.INTER_CUBIC,
    )
    wrinkle = cv2.GaussianBlur(wrinkle, (0, 0), 18)
    wrinkle /= max(1e-6, float(np.std(wrinkle)))
    ill = ill + wrinkle * 0.012

    alpha = np.clip(mask.astype(np.float32) / 255.0, 0, 1)
    paper = warped.astype(np.float32)
    paper *= ill[..., None] * (1.0 + np.clip(wrinkle, -2.0, 2.0)[..., None] * 0.008)

    # 纸张边缘吃光：用距离变换在纸张边缘暗一点点，增加厚度/卷边感。
    binary = (mask > 110).astype(np.uint8)
    dist = cv2.distanceTransform(binary, cv2.DIST_L2, 5)
    edge = np.clip(dist / max(4.0, min(canvas_w, canvas_h) * 0.010), 0, 1)
    edge_factor = (0.915 + 0.085 * edge)[..., None]
    paper *= edge_factor

    # 纸面颗粒和极轻微的污点，与原始纸纹叠加。
    paper_rng = np.random.default_rng(seed + 700)
    grain = paper_rng.normal(0, 1.15, (canvas_h, canvas_w, 1)).astype(np.float32)
    fiber_pixels = (paper_rng.random((canvas_h, canvas_w, 1)) > 0.9997).astype(np.float32) * 8.0
    paper += grain + fiber_pixels

    out = bg * (1.0 - alpha[..., None]) + paper * alpha[..., None]

    return np.clip(out, 0, 255).astype(np.float32)


def finish_phone_photo(image_rgb: np.ndarray, seed: int, warmth: float = 0.0) -> Image.Image:
    """添加整图照明、轻模糊、传感器噪声与 JPEG 前的色彩微调。"""
    h, w = image_rgb.shape[:2]
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    nx = (xx - w / 2) / (w / 2)
    ny = (yy - h / 2) / (h / 2)

    img = image_rgb.copy()
    # 全局暖/冷色 + 暗角；幅度小，避免破坏纸面细节。
    img += np.array([warmth * 2.0, warmth * 0.6, -warmth * 1.2], dtype=np.float32)
    vignette = 1.0 - 0.10 * np.clip((0.72 * nx * nx + 1.0 * ny * ny) ** 1.25, 0, 1)
    img *= vignette[..., None]

    # 手机镜头极轻微的柔化，再补上传感器噪点（含少量色彩噪点）。
    img = cv2.GaussianBlur(img, (3, 3), 0.42)
    rng = np.random.default_rng(seed + 1299)
    noise_luma = rng.normal(0, 1.55, (h, w, 1)).astype(np.float32)
    noise_color = rng.normal(0, 0.55, (h, w, 3)).astype(np.float32)
    img += noise_luma + noise_color

    # 相机色彩微调：纸面保持偏暖白，暗部稍冷（RGB 顺序）。
    img[..., 0] = img[..., 0] * 1.003 + 0.5
    img[..., 1] = img[..., 1] * 1.001
    img[..., 2] = img[..., 2] * 0.997

    img = np.clip(img, 0, 255).astype(np.uint8)
    return Image.fromarray(img, mode="RGB")


def save_jpeg_limited(
    image: Image.Image,
    path: Path,
    min_quality: int = 90,
    max_quality: int = 93,
) -> tuple[int, int]:
    """保存 JPEG，优先保证不超过 900 KiB；返回 (字节数, 实际 quality)。"""
    best_bytes = b""
    used_quality = min_quality
    for quality in range(max_quality, min_quality - 1, -1):
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=quality, subsampling=2, optimize=True, progressive=False)
        data = buffer.getvalue()
        best_bytes = data
        used_quality = quality
        if len(data) <= 900 * 1024:
            path.write_bytes(data)
            return len(data), quality
    path.write_bytes(best_bytes)
    return len(best_bytes), used_quality


# ---------------------------------------------------------------------------
# 任务配置与主流程
# ---------------------------------------------------------------------------

PHOTO_SPECS = [
    {
        "filename": "demo_01_checklist.jpg",
        "builder": build_checklist,
        "seed": 1001,
        "canvas": (1650, 2200),
        "desk": "cool_grey",
        "fraction": 0.815,
        "angle": -1.55,
        "center_shift": (-0.006, 0.008),
        "warmth": -0.5,
    },
    {
        "filename": "demo_02_leave_form.jpg",
        "builder": build_leave_form,
        "seed": 1002,
        "canvas": (1650, 2200),
        "desk": "pale_oak",
        "fraction": 0.805,
        "angle": 2.15,
        "center_shift": (0.009, -0.004),
        "warmth": 0.6,
    },
    {
        "filename": "demo_03_receipt.jpg",
        "builder": build_receipt,
        "seed": 1003,
        "canvas": (1650, 2200),
        "desk": "greige",
        "fraction": 0.810,
        "angle": -2.35,
        "center_shift": (-0.004, 0.003),
        "warmth": 0.1,
    },
    {
        "filename": "demo_04_certificate_side.jpg",
        "builder": build_certificate,
        "seed": 1004,
        "canvas": (2200, 1650),  # 整页侧放，照片为横向
        "desk": "warm_walnut",
        "fraction": 0.795,
        "angle": 1.65,
        "center_shift": (0.008, 0.010),
        "warmth": 1.0,
        "page_rotation": 90,
    },
]

LABELS = {
    "demo_01_checklist.jpg": {
        "label": "示例·设备检修记录单",
        "note": "程序合成：带表格、勾选项与手写感签字的设备检修记录单，不含真实个人信息。",
    },
    "demo_02_leave_form.jpg": {
        "label": "示例·请假申请表",
        "note": "程序合成：含申请信息、审批栏与签字的请假申请表，人物与编号均为虚构。",
    },
    "demo_03_receipt.jpg": {
        "label": "示例·费用报销单",
        "note": "程序合成：含费用明细、金额大写与审批签字的报销单，不含真实票据或可扫描码。",
    },
    "demo_04_certificate_side.jpg": {
        "label": "示例·培训合格证明（侧放 90°）",
        "note": "程序合成：整张证明旋转 90° 侧放，文字侧向，可用于验证 rotation=auto 自动旋转。",
    },
}


def build_contact_sheet(images: list[tuple[str, Image.Image]], path: Path) -> None:
    """生成 2×2 检查拼图；仅供开发预览，不放入演示目录。"""
    thumbs: list[tuple[str, Image.Image]] = []
    for filename, image in images:
        thumb = image.copy()
        thumb.thumbnail((640, 640), Image.Resampling.LANCZOS)
        thumbs.append((filename, thumb))

    gap, margin, label_h = 24, 30, 40
    cell_w = max(t.width for _, t in thumbs)
    cell_h = max(t.height for _, t in thumbs) + label_h
    sheet = Image.new("RGB", (margin * 2 + cell_w * 2 + gap, margin * 2 + cell_h * 2 + gap), (235, 232, 225))
    d = ImageDraw.Draw(sheet)
    small = get_font("medium", 20)
    for i, (filename, thumb) in enumerate(thumbs):
        row, col = divmod(i, 2)
        x = margin + col * (cell_w + gap) + (cell_w - thumb.width) // 2
        y = margin + row * (cell_h + gap)
        sheet.paste(thumb, (x, y))
        d.text((x, y + thumb.height + 8), filename, font=small, fill=(54, 60, 62), anchor="la")
    sheet.save(path, format="JPEG", quality=90, subsampling=1, optimize=True)


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    generated: list[tuple[str, Image.Image]] = []
    print(f"输出目录：{OUT_DIR}")
    for spec in PHOTO_SPECS:
        page = spec["builder"](spec["seed"] - 900)
        canvas_w, canvas_h = spec["canvas"]
        photo = warp_page_onto_desk(
            page,
            canvas_w,
            canvas_h,
            desk=spec["desk"],
            seed=spec["seed"],
            fraction=spec["fraction"],
            angle_deg=spec["angle"],
            center_shift=spec["center_shift"],
            page_rotation=spec.get("page_rotation", 0),
        )
        final = finish_phone_photo(photo, spec["seed"], spec["warmth"])
        path = OUT_DIR / spec["filename"]
        size, quality = save_jpeg_limited(final, path)
        if not (1800 <= max(final.size) <= 2200):
            raise RuntimeError(f"{spec['filename']} 长边不在 1800～2200px 范围内")
        if not (200 * 1024 <= size <= 900 * 1024):
            raise RuntimeError(f"{spec['filename']} 文件大小不在 200～900 KiB 范围内")
        generated.append((spec["filename"], final))
        print(
            f"  {spec['filename']}: {final.width}×{final.height}px, "
            f"{size / 1024:.1f} KiB, JPEG q{quality}"
        )

    labels_path = OUT_DIR / "labels.json"
    labels_path.write_text(json.dumps(LABELS, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"  labels.json: {len(LABELS)} 项")

    # 仅作肉眼 QA，放在 tools 下，避免被后端当成第五张演示图列出来。
    contact_path = TOOL_DIR / "demo_contact_sheet.jpg"
    build_contact_sheet(generated, contact_path)
    print(f"  开发检查拼图（不参与演示）：{contact_path}")


if __name__ == "__main__":
    main()
