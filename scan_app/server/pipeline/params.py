"""参数 schema / 默认值 / 合法化（API v0.2，已删除边界检测参数）。

契约见 scan_app/API.md（v0.2）。本模块是后端唯一的参数事实来源：
- ``GROUPS``：前端 ``/api/params`` 动态生成控件的 schema（含中文 label/help）
- ``DEFAULTS``：所有参数的默认值（扁平 dict，key 与 API 完全一致）
- ``sanitize``：把任意 JSON 输入夹取/转换成合法参数（绝不抛异常）
- ``clamp_quad_points``：手动四角合法性校验/夹取

只依赖标准库，方便前端联调时单独调用。
"""

from __future__ import annotations

from typing import Any

VERSION = "0.2.0"

# ---------------------------------------------------------------------------
# 参数分组（顺序即前端展示顺序，契约要求四组齐全）
# ---------------------------------------------------------------------------

GROUPS: list[dict[str, Any]] = [
    {
        "id": "geometry",
        "label": "几何 / 透视",
        "desc": "透视矫正后的画幅、旋转与重采样方式。",
        "params": [
            {
                "key": "aspect",
                "label": "输出纵横比",
                "type": "select",
                "default": "auto",
                "options": [
                    {"value": "auto", "label": "自动（按四边长）"},
                    {"value": "a4p", "label": "A4 竖向（210×297）"},
                    {"value": "a4l", "label": "A4 横向（297×210）"},
                    {"value": "letterp", "label": "Letter 竖向（8.5×11）"},
                    {"value": "letterl", "label": "Letter 横向（11×8.5）"},
                    {"value": "custom", "label": "自定义"},
                ],
                "help": "auto 用四边形对边平均长度比；选固定纸张可消除透视拉长。",
            },
            {
                "key": "custom_aspect",
                "label": "自定义宽高比",
                "type": "float",
                "default": 0.71,
                "min": 0.2,
                "max": 3.0,
                "step": 0.01,
                "help": "仅 aspect=custom 生效：目标宽度 / 高度（0.71≈A4 竖版）。",
            },
            {
                "key": "out_long_side",
                "label": "导出长边",
                "type": "int",
                "default": 2600,
                "min": 800,
                "max": 4000,
                "step": 100,
                "unit": "px",
                "help": "导出（preview=false）时的目标长边像素，越大越清晰也越慢。",
            },
            {
                "key": "preview_long_side",
                "label": "预览长边",
                "type": "int",
                "default": 1400,
                "min": 600,
                "max": 2000,
                "step": 100,
                "unit": "px",
                "help": "预览（preview=true）时的目标长边像素，追求低延迟。",
            },
            {
                "key": "rotation",
                "label": "旋转",
                "type": "select",
                "default": "auto",
                "options": [
                    {"value": "auto", "label": "自动（文字方向）"},
                    {"value": "0", "label": "0°"},
                    {"value": "90", "label": "顺时针 90°"},
                    {"value": "180", "label": "180°"},
                    {"value": "270", "label": "顺时针 270°"},
                ],
                "help": "透视矫正后顺时针旋转的角度。auto 用经典文本方向启发式猜测。",
            },
            {
                "key": "interp",
                "label": "透视重采样",
                "type": "select",
                "default": "cubic",
                "options": [
                    {"value": "cubic", "label": "双三次 Cubic"},
                    {"value": "lanczos", "label": "Lanczos（最锐利）"},
                    {"value": "linear", "label": "双线性 Linear（最快）"},
                ],
                "help": "导出追求画质选 Lanczos/Cubic，弱机器或预览可换 Linear。",
            },
        ],
    },
    {
        "id": "color",
        "label": "色彩 / 光照增强",
        "desc": "仅 color / gray 输出模式生效；按固定顺序执行。",
        "params": [
            {
                "key": "wb_strength",
                "label": "白平衡强度",
                "type": "float",
                "default": 0.75,
                "min": 0.0,
                "max": 1.0,
                "step": 0.05,
                "help": "百分位白块与灰度世界混合估计色偏，0=关。偏色照片调大。",
            },
            {
                "key": "flatten_strength",
                "label": "光照均衡强度",
                "type": "float",
                "default": 0.8,
                "min": 0.0,
                "max": 1.0,
                "step": 0.05,
                "help": "用大核高斯估计背景并做除法，压掉阴影/台灯光斑；0=关。",
            },
            {
                "key": "flatten_kernel",
                "label": "背景估计核比例",
                "type": "float",
                "default": 0.06,
                "min": 0.02,
                "max": 0.25,
                "step": 0.005,
                "help": "背景模糊核半径相对长边的比例，越大越只压大范围明暗、越不伤内容。",
            },
            {
                "key": "clahe_clip",
                "label": "CLAHE 对比度限制",
                "type": "float",
                "default": 2.0,
                "min": 0.0,
                "max": 8.0,
                "step": 0.1,
                "help": "在 LAB 亮度通道做局部直方图均衡；0=关。字迹淡时可加大到 3~4。",
            },
            {
                "key": "clahe_grid",
                "label": "CLAHE 网格",
                "type": "int",
                "default": 8,
                "min": 2,
                "max": 20,
                "step": 1,
                "help": "网格越多局部对比越强、越可能出现噪点。",
            },
            {
                "key": "brightness",
                "label": "亮度",
                "type": "float",
                "default": 0.0,
                "min": -60.0,
                "max": 60.0,
                "step": 1.0,
                "help": "整体加减亮度（-60~60）。",
            },
            {
                "key": "contrast",
                "label": "对比度",
                "type": "float",
                "default": 10.0,
                "min": -60.0,
                "max": 60.0,
                "step": 1.0,
                "help": "以中灰为轴缩放对比度（-60~60）。",
            },
            {
                "key": "gamma",
                "label": "伽马",
                "type": "float",
                "default": 1.0,
                "min": 0.4,
                "max": 2.5,
                "step": 0.05,
                "help": ">1 提亮暗部，<1 压暗；不影响白平衡。",
            },
            {
                "key": "saturation",
                "label": "饱和度",
                "type": "float",
                "default": 25.0,
                "min": -100.0,
                "max": 100.0,
                "step": 5.0,
                "help": "-100 = 灰度观感，0 = 原色，100 = 更鲜艳。",
            },
            {
                "key": "denoise",
                "label": "降噪强度",
                "type": "float",
                "default": 0.0,
                "min": 0.0,
                "max": 10.0,
                "step": 1.0,
                "help": "双边滤波降噪，0=关。越大越平滑也越慢（导出时尤其明显）。",
            },
            {
                "key": "sharpen_amount",
                "label": "USM 锐化强度",
                "type": "float",
                "default": 0.3,
                "min": 0.0,
                "max": 2.0,
                "step": 0.05,
                "help": "非锐化掩模强度，0=关。适合让文字更清晰，过大出现白边。",
            },
            {
                "key": "sharpen_radius",
                "label": "USM 半径",
                "type": "float",
                "default": 1.0,
                "min": 0.5,
                "max": 4.0,
                "step": 0.1,
                "unit": "px",
                "help": "锐化时的高斯半径，越大越偏轮廓增强。",
            },
        ],
    },
    {
        "id": "output",
        "label": "输出 / 二值化",
        "desc": "选择输出模式与编码质量。bw_* 模式输出 PNG。",
        "params": [
            {
                "key": "output_mode",
                "label": "输出模式",
                "type": "select",
                "default": "color",
                "options": [
                    {"value": "color", "label": "彩色"},
                    {"value": "gray", "label": "灰度"},
                    {"value": "bw_otsu", "label": "二值化 Otsu（全局）"},
                    {"value": "bw_adaptive", "label": "二值化 自适应（抗阴影）"},
                ],
                "help": "color/gray 输出 JPEG；bw_* 输出 PNG 黑白，适合打印/OCR。",
            },
            {
                "key": "bw_block",
                "label": "自适应二值化窗口",
                "type": "int",
                "default": 31,
                "min": 11,
                "max": 151,
                "step": 2,
                "unit": "px",
                "help": "仅 bw_adaptive 生效，需为奇数。窗口应大于笔画宽度，文字大时调大。",
            },
            {
                "key": "bw_c",
                "label": "自适应阈值偏移 C",
                "type": "float",
                "default": 10.0,
                "min": -20.0,
                "max": 50.0,
                "step": 1.0,
                "help": "仅 bw_adaptive 生效；越大越容易保留浅色笔画，过大会把背景变黑。",
            },
            {
                "key": "bw_blur",
                "label": "二值化前模糊",
                "type": "int",
                "default": 3,
                "min": 1,
                "max": 11,
                "step": 2,
                "unit": "px",
                "help": "奇数核；先高斯平滑可减少二值化噪点。1 = 关闭。",
            },
            {
                "key": "jpeg_quality",
                "label": "JPEG 质量",
                "type": "int",
                "default": 92,
                "min": 50,
                "max": 100,
                "step": 1,
                "help": "彩色/灰度 JPEG 编码质量；PNG（二值化）模式忽略此项。",
            },
        ],
    },
]

# API §3 actions（前端可据此生成“恢复默认”按钮）
ACTIONS: list[dict[str, str]] = [
    {"id": "reset_all", "label": "恢复默认参数"},
    {"id": "reset_defaults", "label": "恢复默认参数"},
]

# ---------------------------------------------------------------------------
# 默认值表 / 分组索引
# ---------------------------------------------------------------------------


def _specs() -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for group in GROUPS:
        for p in group["params"]:
            out[p["key"]] = p
    return out


SPECS: dict[str, dict[str, Any]] = _specs()

DEFAULTS: dict[str, Any] = {k: v["default"] for k, v in SPECS.items()}

#: 组 id -> 参数 key 列表
GROUP_KEYS: dict[str, list[str]] = {
    g["id"]: [p["key"] for p in g["params"]] for g in GROUPS
}

#: 需要保证为奇数的整数参数
_ODD_KEYS = {"bw_block", "bw_blur"}

#: 比例类参数 / 数值参数（用于浮点容错）
_BOOL_KEYS = {k for k, v in SPECS.items() if v["type"] == "bool"}


def schema() -> dict[str, Any]:
    """返回 ``GET /api/params`` 的完整响应体。"""
    return {
        "version": VERSION,
        "groups": GROUPS,
        "actions": ACTIONS,
        "defaults": dict(DEFAULTS),
    }


def defaults() -> dict[str, Any]:
    return dict(DEFAULTS)


# ---------------------------------------------------------------------------
# 合法化 / 夹取
# ---------------------------------------------------------------------------


def _to_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        v = value.strip().lower()
        if v in {"1", "true", "yes", "on", "是", "开"}:
            return True
        if v in {"0", "false", "no", "off", "否", "关", "none", "null", ""}:
            return False
    return default


def _to_number(value: Any, default: float) -> float | None:
    if isinstance(value, bool):
        return float(default)
    if isinstance(value, (int, float)):
        v = float(value)
    elif isinstance(value, str):
        try:
            v = float(value.strip())
        except (TypeError, ValueError):
            return None
    else:
        return None
    if v != v or v in (float("inf"), float("-inf")):  # NaN / inf
        return None
    return v


def _odd(value: int, min_v: int, max_v: int) -> int:
    """把整数夹取到 [min,max] 并转成最接近的奇数。"""
    v = min(max(value, min_v), max_v)
    if v % 2 == 0:
        # 优先向区间内部调整，保持不超过边界
        if v + 1 <= max_v:
            v += 1
        elif v - 1 >= min_v:
            v -= 1
    return v


def coerce(key: str, value: Any, default: Any | None = None) -> Any:
    """把单个参数值转换成合法值；非法时返回 default（再退到契约默认值）。"""
    spec = SPECS.get(key)
    if spec is None:
        return value
    fallback = spec["default"] if default is None else default
    ptype = spec["type"]

    if ptype == "bool":
        return _to_bool(value, bool(fallback))

    if ptype == "select":
        options = [o["value"] for o in spec["options"]]
        if isinstance(value, str):
            v = value.strip()
            if v in options:
                return v
            # 数字型 select（rotation）允许多种写法
            try:
                num = float(v)
                for opt in options:
                    try:
                        if float(opt) == num:
                            return opt
                    except (TypeError, ValueError):
                        continue
            except (TypeError, ValueError):
                pass
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            for opt in options:
                try:
                    if float(opt) == float(value):
                        return opt
                except (TypeError, ValueError):
                    continue
        return fallback

    # int / float
    num = _to_number(value, float(fallback))
    if num is None:
        num = float(fallback)
    lo, hi = float(spec["min"]), float(spec["max"])
    num = min(max(num, lo), hi)
    if ptype == "int":
        v = int(round(num))
        if key in _ODD_KEYS:
            v = _odd(v, int(round(lo)), int(round(hi)))
        return v
    return round(num, 6)


def sanitize(values: Any, only: list[str] | None = None) -> dict[str, Any]:
    """把可能缺失/非法/越界/多余的参数对象整理成合法扁平参数 dict。

    - ``only`` 给定时只返回这些 key（例如只取检测组参数）；
    - 缺省 key 用契约默认值补齐；
    - 未知 key 忽略（避免前端/QA 传入无关字段导致 400）；
    - 永不抛异常。
    """
    src = values if isinstance(values, dict) else {}
    keys = only if only is not None else list(SPECS.keys())
    out: dict[str, Any] = {}
    for key in keys:
        out[key] = coerce(key, src.get(key, None))
    return out


def clamp_quad_points(quad: Any, width: int, height: int) -> list[list[float]] | None:
    """校验并夹取前端传入的手动四角。

    返回 4 个 ``[x, y]``（原图像素坐标，未排序），非法返回 None。
    """
    if not isinstance(quad, (list, tuple)) or len(quad) != 4:
        return None
    pts: list[list[float]] = []
    for item in quad:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            return None
        if isinstance(item[0], bool) or isinstance(item[1], bool):
            return None
        x = _to_number(item[0], 0.0)
        y = _to_number(item[1], 0.0)
        if x is None or y is None:
            return None
        pts.append([min(max(x, 0.0), float(width - 1)), min(max(y, 0.0), float(height - 1))])
    return pts
