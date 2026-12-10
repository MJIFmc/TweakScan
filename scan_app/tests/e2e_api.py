#!/usr/bin/env python3
"""Harmony-scan · API E2E 验收脚本（独立 QA，验收基准 = 冻结契约 scan_app/API.md **v0.2**）。

v0.2 变化：移除自动边界检测（无 `/detect` 端点、无检测参数）；`/render` 的 quad 必填；
`/sessions` 返回 `default_quad`；`/demos` 合并公开 + 私有目录；参数 3 组 23 项。

用法::

    python3 scan_app/tests/e2e_api.py                  # 打 http://127.0.0.1:8760，产物写 scan_app/out/
    python3 scan_app/tests/e2e_api.py --category A3    # 只跑某一类（调试用）
    python3 scan_app/tests/e2e_api.py --fail-fast

依赖：仅 Python 标准库 + Pillow（图片解码/像素分布校验）。不引入 requests/numpy。
产物：
    scan_app/out/test_report.json   机器可读：用例结果、统计、耗时、失败详情与复现信息
    scan_app/out/test_report.md     人读版
退出码：0 = 无 FAIL（WARN 不算失败）；1 = 有 FAIL；2 = 连接/环境失败。

注意：私有演示图（data/demo_private/）只在内存里校验可访问/尺寸，**不落盘到 out/**；
GitHub 安全自检只执行只读的 `git status` / `git ls-files`（不做任何写操作）。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import http.client
import io
import json
import math
import os
import re
import secrets
import statistics
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from PIL import Image

SCRIPT_DIR = Path(__file__).resolve().parent
APP_DIR = SCRIPT_DIR.parent                      # scan_app/
REPO_DIR = APP_DIR.parent                        # 仓库根
API_MD = APP_DIR / "API.md"
PUBLIC_DEMO_DIR = APP_DIR / "data" / "demo"
PRIVATE_DEMO_DIR = APP_DIR / "data" / "demo_private"
DEFAULT_OUT = APP_DIR / "out"
DEFAULT_BASE = os.environ.get("SCAN_BASE_URL", "http://127.0.0.1:8760")

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
EXPECTED_VERSION = "0.2.0"
EXPECTED_GROUPS = ["geometry", "color", "output"]
EXPECTED_GROUP_SIZES = {"geometry": 6, "color": 12, "output": 5}
EXPECTED_PARAM_COUNT = 23
PREVIEW_LONG = 1400
OUT_LONG = 2600
TIMINGS_REQUIRED = {"warp_ms", "rotate_ms", "enhance_ms", "encode_ms", "total_ms"}
TIMINGS_FORBIDDEN = {"detect_ms", "decode_ms", "detect_total_ms"}

#: v0.1 的检测参数，v0.2 必须全部消失
V01_DETECT_KEYS = [
    "detect_scale", "detect_blur", "detect_illum", "canny_mode", "canny_sigma",
    "canny_lo", "canny_hi", "close_k", "approx_eps", "min_area", "angle_tol",
    "refine_corners", "fallback_inset",
]
#: v0.1 render 响应里的检测字段，v0.2 不应再出现
V01_RENDER_FIELDS = ["method", "score", "area_ratio", "detect_method",
                     "detect_score", "candidates", "debug_image", "debug_scale"]

ASPECT_PRESETS = {
    "a4p": 210.0 / 297.0,
    "a4l": 297.0 / 210.0,
    "letterp": 8.5 / 11.0,
    "letterl": 11.0 / 8.5,
}
LEAK_MARKERS = [b"MAX_UPLOAD_BYTES", b"create_app", b"import cv2", b"Flask(",
                b"#!/usr/bin/env python3", b"app.run", b"DEMO_INDEX",
                b"PRIVATE_DEMO_DIR", b"demo_private"]
#: 公开合成演示图在默认/纸角四角下"文字正立"的期望旋转（来自文件名/label 语义）
EXPECTED_UPRIGHT_ROTATION = {
    "demo_01_checklist.jpg": 0,
    "demo_02_leave_form.jpg": 0,
    "demo_03_receipt.jpg": 0,
    "demo_04_certificate_side.jpg": 270,
}


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def local_demo_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.iterdir()
                  if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES)


# ---------------------------------------------------------------------------
# HTTP 传输层（标准库）；连接类错误自动重试 1 次
# ---------------------------------------------------------------------------


class TransportError(RuntimeError):
    pass


@dataclass
class Resp:
    status: int
    headers: dict[str, str]
    body: bytes
    elapsed_ms: float
    method: str = ""
    url: str = ""

    def header(self, name: str, default: str = "") -> str:
        return self.headers.get(name.lower(), default)

    def json(self) -> Any:
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CheckError(
                f"响应不是合法 JSON: {exc}; status={self.status}; body[:300]={self.body[:300]!r}"
            ) from exc

    def body_snippet(self, n: int = 400) -> str:
        try:
            text = self.body.decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            text = repr(self.body[:n])
        return text[:n]


def http_request(method: str, url: str, data: bytes | None = None,
                 headers: dict[str, str] | None = None, timeout: float = 120.0,
                 retries: int = 1) -> Resp:
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        t0 = time.perf_counter()
        req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 本机
                body = resp.read()
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return Resp(resp.status, hdrs, body,
                            (time.perf_counter() - t0) * 1000.0, method, url)
        except urllib.error.HTTPError as exc:
            body = b""
            try:
                body = exc.read()
            except Exception:  # noqa: BLE001
                pass
            hdrs = {k.lower(): v for k, v in (exc.headers or {}).items()}
            return Resp(exc.code, hdrs, body,
                        (time.perf_counter() - t0) * 1000.0, method, url)
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(0.6)
                continue
            break
    raise TransportError(f"{method} {url} 连接失败（已重试 {retries} 次）: {last_err}")


def raw_http_get(base_url: str, raw_path: str, timeout: float = 15.0) -> Resp:
    """用 http.client 发送未规范化的原始路径（路径穿越测试）。"""
    parsed = urllib.parse.urlsplit(base_url)
    host, port = parsed.hostname or "127.0.0.1", parsed.port or 80
    t0 = time.perf_counter()
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", raw_path, headers={"Connection": "close"})
        resp = conn.getresponse()
        body = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return Resp(resp.status, hdrs, body, (time.perf_counter() - t0) * 1000.0,
                    "GET", base_url + raw_path)
    finally:
        conn.close()


def make_multipart(fields: dict[str, str],
                   files: dict[str, tuple[str, bytes, str]]) -> tuple[bytes, str]:
    boundary = "----QABoundary" + secrets.token_hex(12)
    out: list[bytes] = []
    for name, value in fields.items():
        out.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )
    for name, (filename, content, ctype) in files.items():
        out.append(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; '
                f'filename="{filename}"\r\nContent-Type: {ctype}\r\n\r\n'
            ).encode("utf-8")
        )
        out.append(content)
        out.append(b"\r\n")
    out.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(out), f"multipart/form-data; boundary={boundary}"


# ---------------------------------------------------------------------------
# 断言 / 图片工具
# ---------------------------------------------------------------------------


class CheckError(AssertionError):
    pass


def check(cond: Any, message: str) -> None:
    if not cond:
        raise CheckError(message)


def check_eq(actual: Any, expected: Any, what: str) -> None:
    if actual != expected:
        raise CheckError(f"{what}: 期望 {expected!r}，实际 {actual!r}")


def check_in(value: Any, options: Any, what: str) -> None:
    if value not in options:
        raise CheckError(f"{what}: {value!r} 不在允许集合 {options!r}")


def check_range(value: Any, lo: float, hi: float, what: str) -> None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise CheckError(f"{what}: 需要数值，实际 {value!r}")
    if not (lo <= float(value) <= hi):
        raise CheckError(f"{what}: {value!r} 超出范围 [{lo}, {hi}]")


def check_status(resp: Resp, expected: int, what: str) -> None:
    if resp.status != expected:
        raise CheckError(
            f"{what}: 期望 HTTP {expected}，实际 {resp.status}; body[:400]={resp.body_snippet()}"
        )


def parse_json(resp: Resp, what: str) -> dict[str, Any]:
    try:
        data = resp.json()
    except CheckError as exc:
        raise CheckError(f"{what}: {exc}") from exc
    check(isinstance(data, dict), f"{what}: JSON 顶层应为对象，实际 {type(data).__name__}")
    return data


def check_error_body(resp: Resp, expected_status: int, expected_code: str, what: str) -> None:
    check_status(resp, expected_status, what)
    ctype = resp.header("content-type")
    check("json" in ctype.lower(), f"{what}: 错误响应 Content-Type 应为 JSON，实际 {ctype!r}")
    body = parse_json(resp, what)
    check("error" in body and isinstance(body["error"], dict),
          f"{what}: 错误体缺少 error 对象，实际 keys={list(body)}")
    err = body["error"]
    check(isinstance(err.get("code"), str) and err["code"],
          f"{what}: error.code 缺失/非字符串")
    check(isinstance(err.get("message"), str) and err["message"],
          f"{what}: error.message 缺失/非字符串")
    check_eq(err["code"], expected_code, f"{what}: error.code")


def decode_image(data: bytes, what: str) -> Image.Image:
    check(len(data) > 0, f"{what}: 图片内容为空")
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
    except Exception as exc:  # noqa: BLE001
        raise CheckError(f"{what}: 图片无法解码: {type(exc).__name__}: {exc}; "
                         f"head={data[:16]!r}") from exc
    return im


def check_jpeg_magic(data: bytes, what: str) -> None:
    check(data[:3] == b"\xff\xd8\xff", f"{what}: 不是 JPEG（magic={data[:4]!r}）")


def check_png_magic(data: bytes, what: str) -> None:
    check(data[:8] == b"\x89PNG\r\n\x1a\n", f"{what}: 不是 PNG（magic={data[:8]!r}）")


def image_long_side(im_or_size: Image.Image | tuple[int, int] | list[int]) -> int:
    if isinstance(im_or_size, (tuple, list)):
        return max(int(im_or_size[0]), int(im_or_size[1]))
    w, h = im_or_size.size
    return max(w, h)


def dist(a: list[float] | tuple[float, float], b: list[float] | tuple[float, float]) -> float:
    return math.hypot(float(a[0]) - float(b[0]), float(a[1]) - float(b[1]))


def shoelace_area(quad: list[list[float]]) -> float:
    s = 0.0
    for i in range(4):
        x1, y1 = quad[i]
        x2, y2 = quad[(i + 1) % 4]
        s += float(x1) * float(y2) - float(x2) * float(y1)
    return abs(s) / 2.0


def quad_aspect(quad: list[list[float]]) -> float:
    top = dist(quad[0], quad[1])
    bottom = dist(quad[3], quad[2])
    left = dist(quad[0], quad[3])
    right = dist(quad[1], quad[2])
    w_est = max((top + bottom) * 0.5, 1.0)
    h_est = max((left + right) * 0.5, 1.0)
    return w_est / h_est


def expected_dims(aspect: float, long_side: int) -> tuple[int, int]:
    if aspect >= 1.0:
        w = long_side
        h = int(round(long_side / aspect))
    else:
        h = long_side
        w = int(round(long_side * aspect))
    return max(16, w), max(16, h)


def rotate_dims(w: int, h: int, rotation: int) -> tuple[int, int]:
    return (h, w) if rotation in (90, 270) else (w, h)


def _chroma_image(im: Image.Image) -> Image.Image:
    from PIL import ImageChops

    r, g, b = im.convert("RGB").split()
    return ImageChops.lighter(
        ImageChops.lighter(ImageChops.difference(r, g), ImageChops.difference(g, b)),
        ImageChops.difference(r, b),
    )


def near_black_white_ratio(im: Image.Image, tol: int = 8) -> float:
    hist = im.convert("L").histogram()
    total = sum(hist) or 1
    return (sum(hist[: tol + 1]) + sum(hist[255 - tol:])) / float(total)


def near_gray_ratio(im: Image.Image, tol: int = 8) -> float:
    hist = _chroma_image(im).histogram()
    total = sum(hist) or 1
    return sum(hist[: tol + 1]) / float(total)


# ---------------------------------------------------------------------------
# 独立解析 API.md §7 参数冻结表（v0.2）
# ---------------------------------------------------------------------------


def parse_api_md_params(path: Path = API_MD) -> dict[str, dict[str, Any]]:
    text = path.read_text(encoding="utf-8")
    m = re.search(r"## 7\. 参数冻结表.*?(?=\n## 8\.)", text, re.S)
    check(m is not None, "API.md: 找不到 §7 参数冻结表")
    block = m.group(0)
    check("v0.2 共 23 项" in block or "23 项" in block,
          "API.md §7 标题未声明 23 项")
    rows = re.findall(
        r"^\| `([a-z0-9_]+)` \| (int|float|bool|select) \| ([^|]+?) \| ([^|]*)\|",
        block, re.M,
    )
    specs: dict[str, dict[str, Any]] = {}
    for key, ptype, default_str, range_str in rows:
        raw = default_str.strip().strip("`").strip()
        if ptype == "bool":
            value: Any = raw.lower() == "true"
        elif ptype == "int":
            value = int(raw)
        elif ptype == "float":
            value = float(raw)
        else:
            value = raw
        spec: dict[str, Any] = {"type": ptype, "default": value, "range": range_str.strip()}
        if ptype in ("int", "float"):
            rm = re.search(r"(-?\d+(?:\.\d+)?)\s*[–\-]\s*(-?\d+(?:\.\d+)?)\s*step\s*"
                           r"(\d+(?:\.\d+)?)", range_str)
            check(rm is not None, f"API.md §7 参数 {key} 的数值范围无法解析: {range_str!r}")
            spec["min"] = float(rm.group(1))
            spec["max"] = float(rm.group(2))
            spec["step"] = float(rm.group(3))
        elif ptype == "select":
            spec["options"] = [v.strip() for v in range_str.split("/") if v.strip()]
        specs[key] = spec
    check(len(specs) == EXPECTED_PARAM_COUNT,
          f"API.md §7 解析到 {len(specs)} 项参数，期望 {EXPECTED_PARAM_COUNT}")
    return specs


def _git_readonly(*args: str, timeout: float = 30.0) -> subprocess.CompletedProcess:
    """只读 git 查询（本任务明确禁止任何写操作/提交）。"""
    return subprocess.run(["git", "-C", str(REPO_DIR), *args],
                          capture_output=True, text=True, timeout=timeout)


# ---------------------------------------------------------------------------
# 验收上下文
# ---------------------------------------------------------------------------


@dataclass
class Case:
    cid: str
    category: str
    name: str
    fn: Callable[["Ctx"], dict[str, Any] | None]
    warn_only: bool = False


CASES: list[Case] = []


def case(cid: str, category: str, name: str, warn_only: bool = False):
    def deco(fn: Callable[["Ctx"], dict[str, Any] | None]):
        CASES.append(Case(cid, category, name, fn, warn_only))
        return fn
    return deco


class Ctx:
    def __init__(self, base_url: str) -> None:
        self.base = base_url.rstrip("/")
        self.demos: list[dict[str, Any]] | None = None
        self.demo_sessions: dict[str, dict[str, Any]] = {}
        self.upload_sessions: dict[str, dict[str, Any]] = {}
        self.per_demo: dict[str, dict[str, Any]] = {}
        self.metrics: dict[str, list[float]] = {
            "preview_total_ms": [], "preview_wall_ms": [],
            "export_total_ms": [], "export_wall_ms": [],
            "cold_preview_ms": [], "cold_export_ms": [],
        }
        self.warnings: list[dict[str, str]] = []
        self.matrix: list[dict[str, Any]] = []
        self.error_rows: list[dict[str, Any]] = []
        self.last_request: dict[str, Any] | None = None
        self.server_health: dict[str, Any] = {}
        self.git_safety: dict[str, Any] = {}
        self.rotation_observations: dict[str, int] = {}

    # ---- 请求辅助 -----------------------------------------------------
    def url(self, path: str) -> str:
        return self.base + path

    def req(self, method: str, path: str, data: bytes | None = None,
            headers: dict[str, str] | None = None, timeout: float = 120.0,
            retries: int = 1, body_repr: Any = None) -> Resp:
        self.last_request = {
            "method": method,
            "path": path,
            "body": body_repr if body_repr is not None
            else ("<binary %d bytes>" % len(data) if data else None),
        }
        return http_request(method, self.url(path), data=data, headers=headers,
                            timeout=timeout, retries=retries)

    def get(self, path: str, timeout: float = 60.0) -> Resp:
        return self.req("GET", path, timeout=timeout)

    def get_json(self, path: str, what: str | None = None) -> dict[str, Any]:
        return parse_json(self.get(path), what or f"GET {path}")

    def post_json(self, path: str, body: dict[str, Any] | None = None,
                  timeout: float = 120.0) -> Resp:
        payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        return self.req("POST", path, data=payload,
                        headers={"Content-Type": "application/json"},
                        timeout=timeout, body_repr=body if body is not None else "<empty>")

    def post_multipart(self, path: str, fields: dict[str, str],
                       files: dict[str, tuple[str, bytes, str]],
                       timeout: float = 180.0) -> Resp:
        body, ctype = make_multipart(fields, files)
        return self.req("POST", path, data=body, headers={"Content-Type": ctype},
                        timeout=timeout,
                        body_repr={"fields": fields,
                                   "files": {k: v[0] for k, v in files.items()},
                                   "file_bytes": {k: len(v[1]) for k, v in files.items()}})

    def api_raw_get(self, raw_path: str) -> Resp:
        self.last_request = {"method": "GET(raw)", "path": raw_path, "body": None}
        return raw_http_get(self.base, raw_path)

    # ---- 演示图 / 会话 -------------------------------------------------
    def demos_list(self) -> list[dict[str, Any]]:
        if self.demos is None:
            data = self.get_json("/api/demos", "GET /api/demos")
            demos = data.get("demos")
            check(isinstance(demos, list), "GET /api/demos: demos 应为列表")
            self.demos = demos
        return self.demos

    def demo_meta(self, name: str) -> dict[str, Any]:
        for d in self.demos_list():
            if d.get("name") == name:
                return d
        raise CheckError(f"演示图列表中找不到 {name}")

    def demo_session(self, name: str) -> dict[str, Any]:
        if name in self.demo_sessions:
            return self.demo_sessions[name]
        resp = self.post_multipart("/api/sessions", {"demo": name}, {})
        check_status(resp, 201, f"POST /api/sessions(demo={name})")
        sess = parse_json(resp, f"POST /api/sessions(demo={name})")
        self.demo_sessions[name] = sess
        return sess

    def upload_session(self, name: str) -> dict[str, Any]:
        if name in self.upload_sessions:
            return self.upload_sessions[name]
        src = PUBLIC_DEMO_DIR / name
        check(src.is_file(), f"本地公开演示图不存在: {src}")
        resp = self.post_multipart("/api/sessions", {},
                                   {"file": (name, src.read_bytes(), "image/jpeg")})
        check_status(resp, 201, f"POST /api/sessions(file={name})")
        sess = parse_json(resp, f"POST /api/sessions(file={name})")
        self.upload_sessions[name] = sess
        return sess

    def demo_quad(self, name: str) -> list[list[float]]:
        sess = self.demo_session(name)
        return [[float(p[0]), float(p[1])] for p in sess["default_quad"]]

    def warn(self, message: str, case_id: str = "") -> None:
        self.warnings.append({"case": case_id, "message": message})


def fetch_result_image(ctx: Ctx, url: str, expected_format: str,
                       expected_dims: tuple[int, int] | None,
                       what: str) -> tuple[Resp, Image.Image]:
    resp = ctx.get(url)
    check_status(resp, 200, f"{what} GET {url}")
    ctype = resp.header("content-type").split(";")[0].strip().lower()
    if expected_format == "png":
        check_eq(ctype, "image/png", f"{what} Content-Type")
        check_png_magic(resp.body, what)
    else:
        check_eq(ctype, "image/jpeg", f"{what} Content-Type")
        check_jpeg_magic(resp.body, what)
    im = decode_image(resp.body, what)
    if expected_dims is not None:
        check_eq(im.size, expected_dims, f"{what} 解码后像素尺寸")
    return resp, im


def check_timings(timings: Any, what: str) -> dict[str, float]:
    check(isinstance(timings, dict), f"{what}: timings 应为对象")
    missing = TIMINGS_REQUIRED - set(timings)
    check(not missing, f"{what}: timings 缺少字段 {sorted(missing)}")
    bad = TIMINGS_FORBIDDEN & set(timings)
    check(not bad, f"{what}: v0.2 不应再返回检测耗时字段 {sorted(bad)}")
    for key in TIMINGS_REQUIRED:
        check_range(timings[key], 0, 60000, f"{what}: timings.{key}")
    return timings


def check_rotation(value: Any, what: str) -> int:
    check_in(value, (0, 90, 180, 270), what)
    return int(value)


# ===========================================================================
# A1 · 基础端点 / 契约
# ===========================================================================


@case("A1-01", "A1 基础", "健康检查 /api/health（version=0.2.0、demos=公开+私有合并数）")
def test_health(ctx: Ctx) -> dict[str, Any]:
    resp = ctx.get("/api/health")
    check_status(resp, 200, "GET /api/health")
    data = parse_json(resp, "GET /api/health")
    check_eq(data.get("ok"), True, "health.ok")
    check_eq(data.get("version"), EXPECTED_VERSION, "health.version")
    check(isinstance(data.get("opencv"), str) and data["opencv"], "health.opencv 缺失")
    local_total = len(local_demo_files(PUBLIC_DEMO_DIR)) + len(local_demo_files(PRIVATE_DEMO_DIR))
    check_eq(data.get("demos"), local_total,
             "health.demos 应等于本地公开+私有演示图总数")
    ctx.server_health = data
    # 契约 §2 示例 JSON 写的是 "demos": 4，与合并后实际数量不一致 → 记录为文档建议项（非阻塞）
    if local_total != 4:
        ctx.warn(f"API.md §2 示例 `demos: 4` 与合并后实际 {local_total} 张不一致"
                 f"（示例过时，建议改为实际值或写明「公开+私有」）", "A1-01")
    return data


@case("A1-02", "A1 基础", "参数 schema（3 组 23 项：geometry 6/color 12/output 5，字段与默认值合法、无检测参数）")
def test_params_schema(ctx: Ctx) -> dict[str, Any]:
    data = ctx.get_json("/api/params", "GET /api/params")
    check_eq(data.get("version"), EXPECTED_VERSION, "params.version")
    groups = data.get("groups")
    check(isinstance(groups, list), "params.groups 应为列表")
    gids = [g.get("id") for g in groups]
    check_eq(gids, EXPECTED_GROUPS, "params 分组（v0.2 恰好 geometry/color/output 三组且顺序固定）")

    seen: dict[str, str] = {}
    total = 0
    for group in groups:
        gid = group.get("id")
        check(isinstance(group.get("label"), str) and group["label"], f"group[{gid}].label 缺失")
        params = group.get("params")
        check(isinstance(params, list) and params, f"group[{gid}].params 应为非空列表")
        check_eq(len(params), EXPECTED_GROUP_SIZES[gid], f"组 {gid} 参数数量")
        for p in params:
            total += 1
            key = p.get("key")
            check(isinstance(key, str) and key, f"group[{gid}] 存在无 key 参数")
            check(key not in seen, f"参数 key 重复: {key}")
            seen[key] = gid
            check(isinstance(p.get("label"), str) and p["label"], f"参数 {key}.label 缺失")
            ptype = p.get("type")
            check_in(ptype, ("int", "float", "bool", "select"), f"参数 {key}.type")
            check("default" in p, f"参数 {key} 缺少 default")
            default = p["default"]
            if ptype in ("int", "float"):
                for f in ("min", "max", "step"):
                    check(f in p, f"参数 {key} 缺少 {f}")
                    check(isinstance(p[f], (int, float)) and not isinstance(p[f], bool),
                          f"参数 {key}.{f} 应为数值")
                check(p["min"] < p["max"], f"参数 {key}: min<max 不成立")
                check(p["step"] > 0, f"参数 {key}: step 应 >0")
                check_range(default, p["min"], p["max"], f"参数 {key}.default")
                if ptype == "int":
                    check(isinstance(default, int) and not isinstance(default, bool),
                          f"参数 {key}（int）default 应为整数")
            elif ptype == "bool":
                check(isinstance(default, bool), f"参数 {key}（bool）default 应为布尔")
            else:
                options = p.get("options")
                check(isinstance(options, list) and options, f"参数 {key}（select）缺少 options")
                values = []
                for opt in options:
                    check(isinstance(opt, dict), f"参数 {key}.options 项应为对象")
                    check(isinstance(opt.get("value"), str) and opt["value"],
                          f"参数 {key}.options 项缺少 value")
                    check(isinstance(opt.get("label"), str) and opt["label"],
                          f"参数 {key}.options 项缺少 label")
                    values.append(opt["value"])
                check_in(default, values, f"参数 {key}.default（select）")
    check_eq(total, EXPECTED_PARAM_COUNT, "参数总数（v0.2 契约 §7 共 23 项）")

    # 检测相关参数必须全部消失
    leftovers = sorted(set(seen) & set(V01_DETECT_KEYS))
    check(not leftovers, f"v0.2 参数中仍残留 v0.1 检测参数: {leftovers}")
    suspicious = sorted(k for k in seen if re.search(r"detect|canny|min_area|angle_tol|close_k",
                                                     k))
    check(not suspicious, f"v0.2 参数中出现疑似检测参数: {suspicious}")

    actions = data.get("actions")
    check(isinstance(actions, list) and actions, "params.actions 缺失")
    action_ids = [a.get("id") for a in actions if isinstance(a, dict)]
    for aid in ("reset_all", "reset_defaults"):
        check_in(aid, action_ids, f"params.actions 缺少 {aid}")
    return {"groups": gids, "group_sizes": EXPECTED_GROUP_SIZES,
            "total": total, "actions": action_ids}


@case("A1-03", "A1 基础", "参数默认值/类型/范围与 API.md v0.2 §7 冻结表逐项一致（独立解析契约文件）")
def test_params_contract(ctx: Ctx) -> dict[str, Any]:
    specs = parse_api_md_params()
    data = ctx.get_json("/api/params", "GET /api/params")
    actual: dict[str, dict[str, Any]] = {}
    for group in data.get("groups", []):
        for p in group.get("params", []):
            actual[p["key"]] = p

    missing = sorted(set(specs) - set(actual))
    extra = sorted(set(actual) - set(specs))
    check(not missing, f"API.md §7 冻结参数在 /api/params 中缺失: {missing}")
    check(not extra, f"/api/params 出现 API.md §7 未冻结的参数: {extra}")

    diffs: list[str] = []
    for key, spec in specs.items():
        got = actual[key]
        if got.get("type") != spec["type"]:
            diffs.append(f"{key}.type 契约={spec['type']} 实际={got.get('type')}")
            continue
        gdef, sdef = got.get("default"), spec["default"]
        if isinstance(sdef, float):
            if not (isinstance(gdef, (int, float)) and abs(float(gdef) - sdef) <= 1e-9):
                diffs.append(f"{key}.default 契约={sdef!r} 实际={gdef!r}")
        elif gdef != sdef:
            diffs.append(f"{key}.default 契约={sdef!r} 实际={gdef!r}")
        if spec["type"] in ("int", "float"):
            for f in ("min", "max", "step"):
                if abs(float(got.get(f, 1e9)) - spec[f]) > 1e-9:
                    diffs.append(f"{key}.{f} 契约={spec[f]} 实际={got.get(f)}")
        if spec["type"] == "select":
            got_values = [o.get("value") for o in got.get("options", [])]
            check_eq(got_values, spec["options"], f"参数 {key}.options")
    check(not diffs, "参数与 API.md §7 不一致: " + "; ".join(diffs))
    # 抽查任务要求的关键默认值
    expect_defaults = {"wb_strength": 0.75, "flatten_strength": 0.8, "contrast": 10.0,
                       "saturation": 25.0, "custom_aspect": 0.71}
    for key, want in expect_defaults.items():
        check(abs(float(actual[key]["default"]) - want) <= 1e-9,
              f"关键默认值 {key} 应为 {want}，实际 {actual[key]['default']!r}")
    return {"checked_params": len(specs), "diffs": diffs,
            "key_defaults": expect_defaults}


@case("A1-04", "A1 基础", "演示图列表 /api/demos（公开在前、私有在后、private/label/note、两目录都可取）")
def test_demos(ctx: Ctx) -> dict[str, Any]:
    data = ctx.get_json("/api/demos", "GET /api/demos")
    demos = data.get("demos")
    check(isinstance(demos, list), "/api/demos: demos 应为列表")

    public = local_demo_files(PUBLIC_DEMO_DIR)
    private = local_demo_files(PRIVATE_DEMO_DIR)
    public_names = [p.name for p in public]
    private_names = [p.name for p in private]
    expected_order = public_names + private_names
    got_order = [d.get("name") for d in demos]
    check_eq(got_order, expected_order,
             "演示图顺序（公开目录在前、私有目录在后，各自按文件名排序）")

    def load_labels(directory: Path) -> dict[str, dict[str, Any]]:
        path = directory / "labels.json"
        if not path.is_file():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return {k: v for k, v in raw.items() if isinstance(v, dict)}
        except (OSError, json.JSONDecodeError):
            return {}

    public_labels = load_labels(PUBLIC_DEMO_DIR)
    private_labels = load_labels(PRIVATE_DEMO_DIR)
    rows = []
    for demo in demos:
        name = demo["name"]
        is_private = name in private_names
        expected_private = is_private
        check_eq(demo.get("private"), expected_private, f"demo[{name}].private")
        check(isinstance(demo.get("label"), str) and demo["label"], f"demo[{name}].label 缺失")
        check(isinstance(demo.get("width"), int) and demo["width"] > 0, f"demo[{name}].width 非法")
        check(isinstance(demo.get("height"), int) and demo["height"] > 0, f"demo[{name}].height 非法")
        check_eq(demo.get("url"), f"/api/demo/{name}", f"demo[{name}].url")
        check(isinstance(demo.get("thumb_url"), str) and demo["thumb_url"],
              f"demo[{name}].thumb_url 缺失")
        label_map = private_labels if is_private else public_labels
        if name in label_map:
            check_eq(demo["label"], label_map[name].get("label", name), f"demo[{name}].label 来源")
            if label_map[name].get("note"):
                check_eq(demo["note"], label_map[name]["note"], f"demo[{name}].note 来源")
        src = (PRIVATE_DEMO_DIR if is_private else PUBLIC_DEMO_DIR) / name
        with Image.open(src) as im:
            real = im.size
        check_eq((demo["width"], demo["height"]), real, f"demo[{name}] 宽高应与本地文件一致")

        img_resp = ctx.get(demo["url"])
        check_status(img_resp, 200, f"GET {demo['url']}")
        ctype = img_resp.header("content-type").split(";")[0].lower()
        check(ctype.startswith("image/"), f"GET {demo['url']}: Content-Type 应为图片")
        im = decode_image(img_resp.body, f"GET {demo['url']}")
        check_eq(im.size, real, f"GET {demo['url']} 图片尺寸")
        rows.append({"name": name, "private": is_private, "dims": list(real),
                     "bytes": len(img_resp.body)})
    check_eq(len(rows), len(public) + len(private), "演示图总数")
    # 公开演示图数量与任务预期一致
    check_eq(len(public), 4, "公开合成演示图数量（demo_01..04）")
    return {"public": public_names, "private": private_names, "rows": rows}


@case("A1-05", "A1 基础", "静态前端托管（/、/app.js、/styles.css、/web/ 前缀、未知 API 404 JSON）")
def test_static(ctx: Ctx) -> dict[str, Any]:
    for path, needle, ctype_prefix in [
        ("/", "匠准扫描", "text/html"),
        ("/app.js", "TweakScan", "javascript"),
        ("/styles.css", "--ink", "text/css"),
        ("/web/index.html", "匠准扫描", "text/html"),
    ]:
        resp = ctx.get(path)
        check_status(resp, 200, f"GET {path}")
        ctype = resp.header("content-type").lower()
        check(ctype_prefix in ctype, f"GET {path}: Content-Type 期望含 {ctype_prefix}，实际 {ctype!r}")
        check(needle.encode("utf-8") in resp.body, f"GET {path}: 内容中找不到 {needle!r}")
    resp = ctx.get("/api/definitely_not_exists")
    check_error_body(resp, 404, "not_found", "GET 未知 API")
    resp = ctx.req("POST", "/api/definitely_not_exists", data=b"{}",
                   headers={"Content-Type": "application/json"}, body_repr="{}")
    check_error_body(resp, 404, "not_found", "POST 未知 API")
    return {"static_ok": ["/", "/app.js", "/styles.css", "/web/index.html"]}


@case("A1-06", "A1 基础", "v0.2 删除检测回归：/detect 404、参数无检测项、render 无检测字段/耗时")
def test_detect_removed(ctx: Ctx) -> dict[str, Any]:
    name = ctx.demos_list()[0]["name"]
    sess = ctx.demo_session(name)
    sid = sess["id"]
    for method in ("POST", "GET"):
        if method == "POST":
            resp = ctx.post_json(f"/api/sessions/{sid}/detect", {})
        else:
            resp = ctx.get(f"/api/sessions/{sid}/detect")
        check_error_body(resp, 404, "not_found", f"{method} /api/sessions/<sid>/detect（v0.2 已删除）")
    # render 响应不含 v0.1 检测字段 / 耗时
    resp = ctx.post_json(f"/api/sessions/{sid}/render",
                         {"quad": sess["default_quad"], "preview": True})
    check_status(resp, 200, "render（检测删除回归）")
    data = parse_json(resp, "render（检测删除回归）")
    leftovers = sorted(set(data) & set(V01_RENDER_FIELDS))
    check(not leftovers, f"render 响应仍含 v0.1 检测字段: {leftovers}")
    timings = data.get("timings") or {}
    check("detect_ms" not in timings, "render.timings 不应再含 detect_ms")
    # 参数 schema 中无 detect 组
    params = ctx.get_json("/api/params", "GET /api/params")
    gids = [g["id"] for g in params["groups"]]
    check("detect" not in gids, f"params 分组中仍有 detect: {gids}")
    return {"detect_route": "404 OK", "v01_fields_absent": True, "groups": gids}


# ===========================================================================
# A2 · 公开演示图逐图流程 / 上传 / 预览
# ===========================================================================


def run_demo_flow(ctx: Ctx, name: str) -> dict[str, Any]:
    meta = ctx.demo_meta(name)
    w, h = int(meta["width"]), int(meta["height"])
    sess = ctx.demo_session(name)
    sid = sess["id"]
    check(isinstance(sid, str) and sid.startswith("s_"), f"[{name}] session.id 格式非法")
    check_eq(sess.get("name"), name, f"[{name}] session.name")
    check_eq((sess.get("width"), sess.get("height")), (w, h), f"[{name}] session 宽高")
    check_eq(meta.get("private"), False, f"[{name}] 公开演示图 private 应为 false")

    # default_quad / default_quad_norm
    dq = sess.get("default_quad")
    check(isinstance(dq, list) and len(dq) == 4, f"[{name}] default_quad 应为 4 点")
    for i, pt in enumerate(dq):
        check(isinstance(pt, (list, tuple)) and len(pt) == 2, f"[{name}] default_quad[{i}] 应为 [x,y]")
        check(isinstance(pt[0], int) and isinstance(pt[1], int),
              f"[{name}] default_quad[{i}] 应为整数像素坐标")
    expect_dq = [[0, 0], [w - 1, 0], [w - 1, h - 1], [0, h - 1]]
    check_eq([list(map(int, p)) for p in dq], expect_dq,
             f"[{name}] default_quad 应为整图四角且顺序 [左上,右上,右下,左下]")
    dqn = sess.get("default_quad_norm")
    check(isinstance(dqn, list) and len(dqn) == 4, f"[{name}] default_quad_norm 应为 4 点")
    for i, (pt, npt) in enumerate(zip(dq, dqn)):
        check(abs(float(npt[0]) - float(pt[0]) / w) <= 0.01
              and abs(float(npt[1]) - float(pt[1]) / h) <= 0.01,
              f"[{name}] default_quad_norm[{i}] 与 default_quad 归一化不符")
    check(isinstance(sess.get("preview_url"), str)
          and sess["preview_url"].startswith("/api/sessions/"), f"[{name}] preview_url 缺失")
    check(isinstance(sess.get("thumb_url"), str)
          and sess["thumb_url"].startswith("/api/sessions/"), f"[{name}] thumb_url 缺失")

    # 原图预览 / 缩略图
    pv = ctx.get(sess["preview_url"])
    check_status(pv, 200, f"[{name}] GET preview")
    check_eq(pv.header("content-type").split(";")[0].lower(), "image/jpeg",
             f"[{name}] preview Content-Type")
    pv_im = decode_image(pv.body, f"[{name}] preview")
    check_eq(image_long_side(pv_im), min(PREVIEW_LONG, max(w, h)), f"[{name}] preview 长边")
    pw, ph = pv_im.size
    check(abs(pw / ph - w / h) <= 0.02, f"[{name}] preview 宽高比≠原图")
    th = ctx.get(sess["thumb_url"])
    check_status(th, 200, f"[{name}] GET thumb")
    th_im = decode_image(th.body, f"[{name}] thumb")
    check_eq(image_long_side(th_im), min(320, max(w, h)), f"[{name}] thumb 长边")

    # render preview（default_quad，默认参数）
    t0 = time.perf_counter()
    rnd_resp = ctx.post_json(f"/api/sessions/{sid}/render",
                             {"quad": dq, "preview": True, "include_raw": True})
    preview_wall_ms = (time.perf_counter() - t0) * 1000.0
    check_status(rnd_resp, 200, f"[{name}] POST render(preview=true)")
    rnd = parse_json(rnd_resp, f"[{name}] render(preview=true)")
    check(isinstance(rnd.get("result_id"), str) and rnd["result_id"].startswith("r_"),
          f"[{name}] result_id 格式非法")
    fmt = rnd.get("format")
    check_in(fmt, ("jpeg", "png"), f"[{name}] format")
    check_eq(fmt, "jpeg", f"[{name}] 默认 output_mode=color 时 format 应为 jpeg")
    ext = "jpg" if fmt == "jpeg" else "png"
    check_eq(rnd.get("result_url"), f"/api/results/{rnd['result_id']}.{ext}",
             f"[{name}] result_url 与 result_id/format 不符")
    check_eq(rnd.get("preview"), True, f"[{name}] preview 标志")
    ow, oh = rnd.get("width"), rnd.get("height")
    check(isinstance(ow, int) and isinstance(oh, int) and ow > 0 and oh > 0,
          f"[{name}] render.width/height 非法")
    rotation = check_rotation(rnd.get("rotation_applied"), f"[{name}] rotation_applied")
    ctx.rotation_observations[name] = rotation
    expected = rotate_dims(*expected_dims(quad_aspect(dq), PREVIEW_LONG), rotation)
    check(abs(ow - expected[0]) <= 1 and abs(oh - expected[1]) <= 1,
          f"[{name}] 预览尺寸应≈{expected}（auto 纵横比×旋转），实际 {ow}x{oh}")
    check_eq(image_long_side((ow, oh)), PREVIEW_LONG, f"[{name}] 预览长边")
    check_eq(rnd.get("output_mode"), "color", f"[{name}] output_mode")
    used = rnd.get("quad_used")
    check(isinstance(used, list) and len(used) == 4, f"[{name}] quad_used 应为 4 点")
    max_dev = max(abs(float(used[i][j]) - float(dq[i][j]))
                  for i in range(4) for j in (0, 1))
    check(max_dev <= 1.0, f"[{name}] quad_used 应回显传入四角（最大偏差 {max_dev:.2f}px）")
    timings = check_timings(rnd.get("timings"), f"[{name}] render")
    total_ms = float(timings["total_ms"])
    check(total_ms <= 600, f"[{name}] 预览耗时 {total_ms}ms 超过契约目标 600ms")
    ctx.metrics["preview_total_ms"].append(total_ms)
    ctx.metrics["preview_wall_ms"].append(preview_wall_ms)
    fetch_result_image(ctx, rnd["result_url"], fmt, (ow, oh), f"[{name}] preview 结果图")
    raw_url = rnd.get("raw_url")
    check(isinstance(raw_url, str) and raw_url.startswith("/api/results/"),
          f"[{name}] include_raw=true 时应返回 raw_url")
    if raw_url:
        _, raw_im = fetch_result_image(ctx, raw_url, "jpeg", (ow, oh), f"[{name}] raw")
        check(raw_im.size == (ow, oh), f"[{name}] raw 图尺寸应与结果图一致")

    # 任务/Lead 明确要求：demo_04（侧放 90°）rotation=auto 应为 270°
    if name in EXPECTED_UPRIGHT_ROTATION:
        want = EXPECTED_UPRIGHT_ROTATION[name]
        if name == "demo_04_certificate_side.jpg":
            check_eq(rotation, want,
                     f"[{name}] rotation=auto 应把侧放 90° 的证明转正（270°）")
        elif rotation != want:
            ctx.warn(f"{name} 默认四角（整图）下 rotation=auto 判为 {rotation}°，"
                     f"期望正立方向为 {want}°（合成图含桌面背景时启发式不稳，"
                     f"README 已有 180° 消歧限制说明；非阻塞质量项）", "A2")

    # render export
    t0 = time.perf_counter()
    exp_resp = ctx.post_json(f"/api/sessions/{sid}/render",
                             {"quad": dq, "preview": False, "include_raw": False})
    export_wall_ms = (time.perf_counter() - t0) * 1000.0
    check_status(exp_resp, 200, f"[{name}] POST render(preview=false)")
    exp = parse_json(exp_resp, f"[{name}] render(preview=false)")
    check_eq(exp.get("preview"), False, f"[{name}] export.preview")
    ew, eh = int(exp["width"]), int(exp["height"])
    check_eq(image_long_side((ew, eh)), OUT_LONG, f"[{name}] 导出长边应={OUT_LONG}")
    exp_rotation = check_rotation(exp.get("rotation_applied"), f"[{name}] export rotation")
    exp_expected = rotate_dims(*expected_dims(quad_aspect(dq), OUT_LONG), exp_rotation)
    check(abs(ew - exp_expected[0]) <= 2 and abs(eh - exp_expected[1]) <= 2,
          f"[{name}] 导出尺寸应≈{exp_expected}，实际 {ew}x{eh}")
    etimings = check_timings(exp.get("timings"), f"[{name}] export")
    export_total_ms = float(etimings["total_ms"])
    check(export_total_ms <= 2500, f"[{name}] 导出耗时 {export_total_ms}ms 超过 2500ms")
    check(exp.get("result_id") != rnd.get("result_id"), f"[{name}] 导出与预览 result_id 不应相同")
    ctx.metrics["export_total_ms"].append(export_total_ms)
    ctx.metrics["export_wall_ms"].append(export_wall_ms)
    fetch_result_image(ctx, exp["result_url"], exp.get("format", "jpeg"),
                       (ew, eh), f"[{name}] export 结果图")

    info = {
        "name": name, "label": meta.get("label"), "input_dims": [w, h],
        "default_quad": [list(map(int, p)) for p in dq],
        "preview": {"dims": [ow, oh], "rotation": rotation, "format": fmt,
                    "total_ms": total_ms, "wall_ms": round(preview_wall_ms, 1),
                    "timings": timings},
        "export": {"dims": [ew, eh], "format": exp.get("format"),
                   "total_ms": export_total_ms, "wall_ms": round(export_wall_ms, 1),
                   "timings": etimings},
        "result_id_preview": rnd.get("result_id"),
        "result_id_export": exp.get("result_id"),
        "quad_used": used,
    }
    ctx.per_demo[name] = info
    return info


@case("A2-01", "A2 逐图流程", "公开 demo_01 · 会话(default_quad)→预览/缩略图→render 预览→导出")
def test_demo_flow_01(ctx: Ctx) -> dict[str, Any]:
    return run_demo_flow(ctx, "demo_01_checklist.jpg")


@case("A2-02", "A2 逐图流程", "公开 demo_02 · 会话(default_quad)→预览/缩略图→render 预览→导出")
def test_demo_flow_02(ctx: Ctx) -> dict[str, Any]:
    return run_demo_flow(ctx, "demo_02_leave_form.jpg")


@case("A2-03", "A2 逐图流程", "公开 demo_03 · 会话(default_quad)→预览/缩略图→render 预览→导出")
def test_demo_flow_03(ctx: Ctx) -> dict[str, Any]:
    return run_demo_flow(ctx, "demo_03_receipt.jpg")


@case("A2-04", "A2 逐图流程", "公开 demo_04（侧放 90°）· rotation=auto 应为 270°")
def test_demo_flow_04(ctx: Ctx) -> dict[str, Any]:
    return run_demo_flow(ctx, "demo_04_certificate_side.jpg")


@case("A2-05", "A2 逐图流程", "file 上传方式建会话（4 张公开图）：default_quad 与渲染可用")
def test_upload_flows(ctx: Ctx) -> dict[str, Any]:
    out = []
    for name in [d["name"] for d in ctx.demos_list() if not d.get("private")]:
        meta = ctx.demo_meta(name)
        sess = ctx.upload_session(name)
        w, h = int(meta["width"]), int(meta["height"])
        check_eq((sess.get("width"), sess.get("height")), (w, h), f"[upload {name}] 宽高")
        check_eq([list(map(int, p)) for p in sess["default_quad"]],
                 [[0, 0], [w - 1, 0], [w - 1, h - 1], [0, h - 1]],
                 f"[upload {name}] default_quad")
        rnd = parse_json(ctx.post_json(f"/api/sessions/{sess['id']}/render",
                                      {"quad": sess["default_quad"], "preview": True}),
                         f"[upload {name}] render")
        check_eq(image_long_side((rnd["width"], rnd["height"])), PREVIEW_LONG,
                 f"[upload {name}] 预览长边")
        fetch_result_image(ctx, rnd["result_url"], rnd["format"],
                           (rnd["width"], rnd["height"]), f"[upload {name}] preview")
        out.append({"name": name, "session": sess["id"], "dims": [rnd["width"], rnd["height"]],
                    "total_ms": rnd["timings"]["total_ms"]})
    return {"uploads": out}


@case("A2-06", "A2 逐图流程", "会话预览 max 参数（320–3000、不放大、缺省 1400）")
def test_preview_max(ctx: Ctx) -> dict[str, Any]:
    name = ctx.demos_list()[0]["name"]
    meta = ctx.demo_meta(name)
    sess = ctx.demo_session(name)
    orig_long = max(int(meta["width"]), int(meta["height"]))
    results = []
    for max_side in (320, 500, 1400, 3000):
        resp = ctx.get(f"/api/sessions/{sess['id']}/preview?max={max_side}")
        check_status(resp, 200, f"GET preview?max={max_side}")
        im = decode_image(resp.body, f"preview?max={max_side}")
        check_eq(image_long_side(im), min(orig_long, max_side),
                 f"preview?max={max_side} 长边（不放大）")
        results.append({"max": max_side, "long_side": image_long_side(im)})
    resp = ctx.get(f"/api/sessions/{sess['id']}/preview")
    im = decode_image(resp.body, "preview 缺省 max")
    check_eq(image_long_side(im), min(orig_long, PREVIEW_LONG), "缺省 max 时长边")
    return {"previews": results}


# ===========================================================================
# A3 · 参数矩阵
# ===========================================================================


def _render_matrix(ctx: Ctx, name: str, body: dict[str, Any], expect_fmt: str | None,
                   what: str, long_side: int = PREVIEW_LONG) -> tuple[dict[str, Any], Image.Image]:
    sess = ctx.demo_session(name)
    quad = ctx.demo_quad(name)
    payload = {"quad": quad, "preview": True, **body}
    resp = ctx.post_json(f"/api/sessions/{sess['id']}/render", payload)
    check_status(resp, 200, f"{what} POST render body={json.dumps(body, ensure_ascii=False)}")
    data = parse_json(resp, what)
    fmt = data.get("format")
    check_in(fmt, ("jpeg", "png"), f"{what} format")
    if expect_fmt:
        check_eq(fmt, expect_fmt, f"{what} format")
    w, h = int(data["width"]), int(data["height"])
    check_eq(image_long_side((w, h)), long_side, f"{what} 长边")
    check_timings(data.get("timings"), what)
    check_rotation(data.get("rotation_applied"), f"{what} rotation_applied")
    _, im = fetch_result_image(ctx, data["result_url"], fmt, (w, h), what)
    return data, im


@case("A3-01", "A3 参数矩阵", "output_mode 四种（color/gray JPEG；bw_otsu/bw_adaptive PNG 且>95%像素接近 0/255）")
def test_output_modes(ctx: Ctx) -> dict[str, Any]:
    name = "demo_01_checklist.jpg"
    observed: dict[str, Any] = {}
    imgs: dict[str, Image.Image] = {}
    for mode, exp_fmt in (("color", "jpeg"), ("gray", "jpeg"),
                          ("bw_otsu", "png"), ("bw_adaptive", "png")):
        data, im = _render_matrix(ctx, name, {"output_mode": mode, "rotation": 0}, exp_fmt,
                                  f"output_mode={mode}")
        check_eq(data.get("output_mode"), mode, f"output_mode={mode} 响应回显")
        imgs[mode] = im
        observed[mode] = {"format": data["format"],
                          "dims": [data["width"], data["height"]],
                          "total_ms": data["timings"]["total_ms"]}
        ctx.matrix.append({"item": f"output_mode={mode}", "expected": exp_fmt,
                           "observed": data["format"],
                           "dims": f"{data['width']}x{data['height']}"})
    gray_ratio = near_gray_ratio(imgs["gray"])
    check(gray_ratio > 0.98, f"gray 模式结果近灰度像素占比仅 {gray_ratio:.3f}（应>0.98）")
    observed["gray_near_gray_ratio"] = round(gray_ratio, 4)
    for mode in ("bw_otsu", "bw_adaptive"):
        ratio = near_black_white_ratio(imgs[mode])
        check(ratio > 0.95, f"{mode} 接近 0/255 的像素占比仅 {ratio:.3f}（契约要求>95%）")
        observed[mode]["near_bw_ratio"] = round(ratio, 4)
    return observed


@case("A3-02", "A3 参数矩阵", "rotation 手动 0/90/180/270（90/270 宽高互换）")
def test_rotation(ctx: Ctx) -> dict[str, Any]:
    name = "demo_01_checklist.jpg"
    observed: dict[str, Any] = {}
    base_dims: tuple[int, int] | None = None
    for rotation in (0, 90, 180, 270):
        data, _ = _render_matrix(ctx, name, {"rotation": rotation}, "jpeg",
                                 f"rotation={rotation}")
        check_eq(data.get("rotation_applied"), rotation, f"rotation={rotation} 回显")
        dims = (int(data["width"]), int(data["height"]))
        if rotation == 0:
            base_dims = dims
        else:
            assert base_dims is not None
            expected = rotate_dims(*base_dims, rotation)
            check_eq(dims, expected, f"rotation={rotation} 输出尺寸（相对 0° 的 {base_dims}）")
        observed[str(rotation)] = {"dims": list(dims),
                                   "total_ms": data["timings"]["total_ms"]}
        ctx.matrix.append({"item": f"rotation={rotation}", "expected": "宽高按旋转互换",
                           "observed": f"{dims[0]}x{dims[1]}", "dims": f"{dims[0]}x{dims[1]}"})
    return observed


@case("A3-03", "A3 参数矩阵", "aspect 预设 a4p/a4l/letterp/letterl + custom（宽高比正确、长边 1400）")
def test_aspect(ctx: Ctx) -> dict[str, Any]:
    name = "demo_01_checklist.jpg"
    observed: dict[str, Any] = {}
    cases: list[tuple[str, dict[str, Any], float]] = [
        ("a4p", {"aspect": "a4p", "rotation": 0}, ASPECT_PRESETS["a4p"]),
        ("a4l", {"aspect": "a4l", "rotation": 0}, ASPECT_PRESETS["a4l"]),
        ("letterp", {"aspect": "letterp", "rotation": 0}, ASPECT_PRESETS["letterp"]),
        ("letterl", {"aspect": "letterl", "rotation": 0}, ASPECT_PRESETS["letterl"]),
        ("custom1.5", {"aspect": "custom", "custom_aspect": 1.5, "rotation": 0}, 1.5),
        ("custom0.71默认", {"aspect": "custom", "rotation": 0}, 0.71),
    ]
    for label, body, ratio in cases:
        data, _ = _render_matrix(ctx, name, body, "jpeg", f"aspect={label}")
        w, h = int(data["width"]), int(data["height"])
        got = w / float(h)
        check(abs(got - ratio) <= 0.01,
              f"aspect={label} 宽高比 {got:.5f} 与期望 {ratio:.5f} 不符（{w}x{h}）")
        check_eq(image_long_side((w, h)), PREVIEW_LONG, f"aspect={label} 长边")
        observed[label] = {"dims": [w, h], "ratio": round(got, 5),
                           "total_ms": data["timings"]["total_ms"]}
        ctx.matrix.append({"item": f"aspect={label}", "expected": f"w/h≈{ratio:.4f}",
                           "observed": f"{w}x{h} (w/h={got:.4f})", "dims": f"{w}x{h}"})
    return observed


@case("A3-04", "A3 参数矩阵", "include_raw：true 返回 raw_url（同尺寸 JPEG），false 不返回")
def test_include_raw(ctx: Ctx) -> dict[str, Any]:
    name = "demo_01_checklist.jpg"
    sess = ctx.demo_session(name)
    quad = ctx.demo_quad(name)
    data = parse_json(ctx.post_json(f"/api/sessions/{sess['id']}/render",
                                    {"quad": quad, "preview": True, "include_raw": True,
                                     "rotation": 0}),
                      "render include_raw=true")
    raw_url = data.get("raw_url")
    check(isinstance(raw_url, str) and raw_url.startswith("/api/results/"),
          f"include_raw=true 应返回 raw_url，实际 {raw_url!r}")
    raw_resp = ctx.get(raw_url)
    check_status(raw_resp, 200, "GET raw_url")
    check(raw_resp.header("content-type").startswith("image/jpeg"),
          "raw_url Content-Type 应为 JPEG")
    check_jpeg_magic(raw_resp.body, "raw")
    raw_im = decode_image(raw_resp.body, "raw")
    check_eq(raw_im.size, (data["width"], data["height"]), "raw 图尺寸应与结果图一致")
    main_resp = ctx.get(data["result_url"])
    check(raw_resp.body != main_resp.body, "raw（未增强）与增强结果不应相同")
    data2 = parse_json(ctx.post_json(f"/api/sessions/{sess['id']}/render",
                                     {"quad": quad, "preview": True, "include_raw": False,
                                      "rotation": 0}),
                       "render include_raw=false")
    check("raw_url" not in data2 or data2.get("raw_url") in (None, ""),
          "include_raw=false 时不应返回 raw_url")
    return {"raw_url": raw_url, "raw_dims": list(raw_im.size)}


@case("A3-05", "A3 参数矩阵", "quad 越界夹取 / 乱序重排 / 极值与全量参数组合不崩")
def test_quad_and_extremes(ctx: Ctx) -> dict[str, Any]:
    name = "demo_02_leave_form.jpg"
    meta = ctx.demo_meta(name)
    w, h = int(meta["width"]), int(meta["height"])
    sess = ctx.demo_session(name)
    sid = sess["id"]
    # 越界坐标 → 夹取到图像范围内（而非 400）
    data = parse_json(ctx.post_json(f"/api/sessions/{sid}/render",
                                    {"quad": [[-50, -50], [99999, -50],
                                              [99999, 99999], [-50, 99999]],
                                     "preview": True}),
                      "quad 越界夹取")
    used = data.get("quad_used")
    expect = [[0, 0], [w - 1, 0], [w - 1, h - 1], [0, h - 1]]
    max_dev = max(abs(int(used[i][j]) - expect[i][j]) for i in range(4) for j in (0, 1))
    check(max_dev <= 1, f"越界 quad 应夹取回整图四角 {expect}，实际 {used}")
    # 打乱顺序 → 后端按几何重排为 [左上,右上,右下,左下]
    shuffled = [[w - 1, h - 1], [0, 0], [0, h - 1], [w - 1, 0]]
    data2 = parse_json(ctx.post_json(f"/api/sessions/{sid}/render",
                                     {"quad": shuffled, "preview": True, "rotation": 0}),
                       "quad 乱序重排")
    used2 = [[int(p[0]), int(p[1])] for p in data2["quad_used"]]
    max_dev2 = max(abs(used2[i][j] - expect[i][j]) for i in range(4) for j in (0, 1))
    check(max_dev2 <= 1, f"乱序 quad 应重排为 {expect}，实际 {used2}")
    # 极值参数 + 全量参数组合不崩 & 越界被夹取
    extremes = {
        "quad": sess["default_quad"], "preview": True, "rotation": 0,
        "aspect": "custom", "custom_aspect": 3.0,
        "preview_long_side": 600, "out_long_side": 800, "interp": "lanczos",
        "wb_strength": 1.0, "flatten_strength": 0.0, "flatten_kernel": 0.25,
        "clahe_clip": 8.0, "clahe_grid": 20, "brightness": 60.0, "contrast": 60.0,
        "gamma": 2.5, "saturation": 100.0, "denoise": 10.0,
        "sharpen_amount": 2.0, "sharpen_radius": 4.0, "jpeg_quality": 50,
    }
    data3 = parse_json(ctx.post_json(f"/api/sessions/{sid}/render", extremes),
                       "极值参数组合")
    check_eq(image_long_side((data3["width"], data3["height"])), 600, "极值 preview_long_side=600")
    check(abs(data3["width"] / data3["height"] - 3.0) <= 0.01, "custom_aspect=3.0 宽高比")
    # 越界参数被夹取（不 500）
    data4 = parse_json(ctx.post_json(f"/api/sessions/{sid}/render",
                                     {"quad": sess["default_quad"], "preview": True,
                                      "preview_long_side": 99999, "out_long_side": 99999,
                                      "jpeg_quality": 1, "wb_strength": 5.0,
                                      "gamma": 100.0}),
                       "越界参数夹取")
    check(image_long_side((data4["width"], data4["height"])) <= 2000,
          "预览长边越界应夹取到契约上限 2000")
    # 四种 interp 均可用
    interps = []
    for interp in ("cubic", "lanczos", "linear"):
        d, _ = _render_matrix(ctx, name, {"rotation": 0, "interp": interp}, "jpeg",
                              f"interp={interp}")
        interps.append(interp)
    return {"clamp_quad_used": used, "shuffled_quad_used": used2,
            "extreme_dims": [data3["width"], data3["height"]],
            "clamped_long_side": image_long_side((data4["width"], data4["height"])),
            "interps": interps}


# ===========================================================================
# A4 · 错误分支
# ===========================================================================


def record_error(ctx: Ctx, label: str, resp: Resp, expected_status: int,
                 expected_code: str, leak_check: bool = False) -> dict[str, Any]:
    check_error_body(resp, expected_status, expected_code, label)
    if leak_check:
        for marker in LEAK_MARKERS:
            check(marker not in resp.body,
                  f"{label}: 响应疑似泄露服务端源码/私有目录（出现 {marker!r}）")
    parsed = resp.json()["error"]
    row = {"case": label, "status": resp.status, "code": parsed["code"],
           "message": parsed["message"][:160]}
    ctx.error_rows.append(row)
    return row


@case("A4-01", "A4 错误分支", "404：不存在会话/结果/演示图/未知 API/detect 路由（统一 JSON）")
def test_error_404(ctx: Ctx) -> dict[str, Any]:
    rows = []
    rows.append(record_error(ctx, "GET 不存在会话 preview",
                             ctx.get("/api/sessions/s_doesnotexist/preview"), 404, "not_found"))
    rows.append(record_error(ctx, "GET 不存在会话 thumb",
                             ctx.get("/api/sessions/s_doesnotexist/thumb"), 404, "not_found"))
    rows.append(record_error(ctx, "POST 不存在会话 render",
                             ctx.post_json("/api/sessions/s_doesnotexist/render",
                                           {"quad": [[0, 0], [10, 0], [10, 10], [0, 10]]}),
                             404, "not_found"))
    rows.append(record_error(ctx, "GET 不存在结果图",
                             ctx.get("/api/results/r_doesnotexist.jpg"), 404, "not_found"))
    rows.append(record_error(ctx, "GET 不存在演示图",
                             ctx.get("/api/demo/doesnotexist.jpg"), 404, "not_found"))
    rows.append(record_error(ctx, "POST 不存在演示图建会话",
                             ctx.post_multipart("/api/sessions",
                                                {"demo": "doesnotexist.jpg"}, {}),
                             404, "not_found"))
    rows.append(record_error(ctx, "GET 未知 API", ctx.get("/api/nope"), 404, "not_found"))
    name = ctx.demos_list()[0]["name"]
    sess = ctx.demo_session(name)
    for method in ("POST", "GET"):
        if method == "POST":
            resp = ctx.post_json(f"/api/sessions/{sess['id']}/detect", {})
        else:
            resp = ctx.get(f"/api/sessions/{sess['id']}/detect")
        rows.append(record_error(ctx, f"{method} 已删除的 detect 路由",
                                 resp, 404, "not_found"))
    return {"rows": rows}


@case("A4-02", "A4 错误分支", "400：quad 缺失/3 点/非数字/面积<0.5%/非法 JSON/空请求")
def test_error_400(ctx: Ctx) -> dict[str, Any]:
    name = ctx.demos_list()[0]["name"]
    sess = ctx.demo_session(name)
    sid = sess["id"]
    w, h = int(sess["width"]), int(sess["height"])
    cx, cy = w // 2, h // 2
    rows = [
        record_error(ctx, "render 缺 quad",
                     ctx.post_json(f"/api/sessions/{sid}/render", {"preview": True}),
                     400, "bad_request"),
        record_error(ctx, "render quad 只有 3 点",
                     ctx.post_json(f"/api/sessions/{sid}/render",
                                   {"quad": [[10, 10], [100, 10], [100, 100]],
                                    "preview": True}),
                     400, "bad_request"),
        record_error(ctx, "render quad 含非数字",
                     ctx.post_json(f"/api/sessions/{sid}/render",
                                   {"quad": [["a", 10], [100, 10], [100, 100], [10, 100]],
                                    "preview": True}),
                     400, "bad_request"),
        record_error(ctx, "render quad 中心小四边形（面积<0.5%）",
                     ctx.post_json(f"/api/sessions/{sid}/render",
                                   {"quad": [[cx - 5, cy - 5], [cx + 5, cy - 5],
                                             [cx + 5, cy + 5], [cx - 5, cy + 5]],
                                    "preview": True}),
                     400, "bad_request"),
        record_error(ctx, "render quad 5 点",
                     ctx.post_json(f"/api/sessions/{sid}/render",
                                   {"quad": [[0, 0], [10, 0], [10, 10], [0, 10], [5, 5]],
                                    "preview": True}),
                     400, "bad_request"),
        record_error(ctx, "render 非法 JSON",
                     ctx.req("POST", f"/api/sessions/{sid}/render",
                             data=b"this-is-not-json",
                             headers={"Content-Type": "application/json"},
                             body_repr="<invalid json>"),
                     400, "bad_request"),
        record_error(ctx, "POST /api/sessions 空请求",
                     ctx.req("POST", "/api/sessions", data=b"", headers={}),
                     400, "bad_request"),
        record_error(ctx, "POST /api/sessions JSON 空对象",
                     ctx.post_json("/api/sessions", {}), 400, "bad_request"),
    ]
    return {"rows": rows}


@case("A4-03", "A4 错误分支", "415：非图片文件上传（文本/随机字节）")
def test_error_415(ctx: Ctx) -> dict[str, Any]:
    rows = [
        record_error(ctx, "上传文本文件 evil.txt",
                     ctx.post_multipart("/api/sessions", {},
                                        {"file": ("evil.txt",
                                                  b"hello, not an image.\n", "text/plain")}),
                     415, "unsupported_media"),
        record_error(ctx, "上传随机字节 fake.jpg",
                     ctx.post_multipart("/api/sessions", {},
                                        {"file": ("fake.jpg", secrets.token_bytes(2048),
                                                  "image/jpeg")}),
                     415, "unsupported_media"),
    ]
    return {"rows": rows}


@case("A4-04", "A4 错误分支", "路径穿越：/api/demo/../app.py 等变体不得泄露（含私有目录名）")
def test_path_traversal(ctx: Ctx) -> dict[str, Any]:
    variants = [
        "/api/demo/../app.py",
        "/api/demo/../../server/app.py",
        "/api/demo/..%2Fapp.py",
        "/api/demo/%2e%2e%2fapp.py",
        "/api/demo/%2e%2e/server/app.py",
        "/api/demo/....//app.py",
        "/api/demo/../data/demo_private/labels.json",
    ]
    rows = []
    for path in variants:
        resp = ctx.api_raw_get(path)
        check(resp.status != 200,
              f"路径穿越 {path} 不应返回 200（实际 {resp.status}）")
        for marker in LEAK_MARKERS:
            check(marker not in resp.body,
                  f"路径穿越 {path} 响应疑似泄露（出现 {marker!r}，"
                  f"body[:300]={resp.body[:300]!r}）")
        rows.append({"path": path, "status": resp.status, "leak": False,
                     "body_head": resp.body_snippet(80)})
    resp = ctx.post_multipart("/api/sessions", {"demo": "../../server/app.py"}, {})
    record_error(ctx, "POST sessions demo=../../server/app.py", resp, 404, "not_found",
                 leak_check=True)
    rows.append({"path": "POST demo=../../server/app.py", "status": resp.status,
                 "leak": False})
    return {"variants": rows}


@case("A4-05", "A4 错误分支", "413：超大文件（>40MiB）与超大像素（>80MP）")
def test_error_413(ctx: Ctx) -> dict[str, Any]:
    big = b"\x00" * (40 * 1024 * 1024 + 1024)
    rows = [record_error(ctx, "上传 >40MiB 文件",
                         ctx.post_multipart("/api/sessions", {},
                                            {"file": ("big.jpg", big, "image/jpeg")}),
                         413, "too_large")]
    buf = io.BytesIO()
    Image.new("L", (10000, 9000), 255).save(buf, format="PNG")
    huge = buf.getvalue()
    rows.append(record_error(ctx, "上传 90MP PNG",
                             ctx.post_multipart("/api/sessions", {},
                                                {"file": ("huge.png", huge, "image/png")}),
                             413, "too_large"))
    return {"rows": rows, "big_file_bytes": len(big), "huge_png_bytes": len(huge)}


# ===========================================================================
# A5 · 结果唯一性 / 并发
# ===========================================================================


@case("A5-01", "A5 缓存/并发", "同一参数连续两次 render：result_id 唯一且都可取")
def test_two_renders(ctx: Ctx) -> dict[str, Any]:
    name = "demo_02_leave_form.jpg"
    sess = ctx.demo_session(name)
    quad = ctx.demo_quad(name)
    body = {"quad": quad, "preview": True, "output_mode": "color", "rotation": 0}
    ids = []
    for i in range(2):
        data = parse_json(ctx.post_json(f"/api/sessions/{sess['id']}/render", body),
                          f"第 {i + 1} 次 render")
        ids.append(data["result_id"])
        fetch_result_image(ctx, data["result_url"], data["format"],
                           (data["width"], data["height"]), f"第 {i + 1} 次 render 结果")
    check_eq(len(set(ids)), 2, f"两次 render 的 result_id 应不同，实际 {ids}")
    return {"result_ids": ids}


@case("A5-02", "A5 缓存/并发", "两个并发 render 请求都成功（threaded Flask 无死锁/串图）")
def test_concurrency(ctx: Ctx) -> dict[str, Any]:
    name = "demo_03_receipt.jpg"
    sess = ctx.demo_session(name)
    quad = ctx.demo_quad(name)
    sid = sess["id"]

    def one(body: dict[str, Any]) -> dict[str, Any]:
        t0 = time.perf_counter()
        resp = http_request("POST", ctx.url(f"/api/sessions/{sid}/render"),
                            data=json.dumps(body).encode(),
                            headers={"Content-Type": "application/json"}, timeout=120)
        wall = (time.perf_counter() - t0) * 1000.0
        check_status(resp, 200, f"并发 render body={body}")
        data = parse_json(resp, f"并发 render body={body}")
        return {**data, "wall_ms": wall}

    bodies = [
        {"quad": quad, "preview": True, "output_mode": "color", "rotation": 0},
        {"quad": quad, "preview": True, "output_mode": "bw_otsu", "rotation": 0},
    ]
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = [f.result(timeout=120) for f in [pool.submit(one, b) for b in bodies]]
    check_eq(results[0]["output_mode"], "color", "并发请求1 output_mode")
    check_eq(results[1]["output_mode"], "bw_otsu", "并发请求2 output_mode")
    check(results[0]["result_id"] != results[1]["result_id"], "并发 result_id 不应相同")
    for data, body in zip(results, bodies):
        check_eq(data["format"], "png" if body["output_mode"].startswith("bw") else "jpeg",
                 "并发请求 format")
        fetch_result_image(ctx, data["result_url"], data["format"],
                           (data["width"], data["height"]), "并发请求结果")
    return {"result_ids": [r["result_id"] for r in results],
            "wall_ms": [round(r["wall_ms"], 1) for r in results]}


# ===========================================================================
# A6 · 性能
# ===========================================================================


@case("A6-01", "A6 性能", "冷渲染预览（新会话首次 render）长边 1400 耗时 ≤600ms（3 次取最小）")
def test_cold_preview_perf(ctx: Ctx) -> dict[str, Any]:
    name = "demo_01_checklist.jpg"
    measured: list[float] = []
    dims: list[tuple[int, int]] = []
    for i in range(3):
        sess_resp = ctx.post_multipart("/api/sessions", {"demo": name}, {})
        check_status(sess_resp, 201, f"冷预览会话 {i + 1}")
        sess = parse_json(sess_resp, f"冷预览会话 {i + 1}")
        t0 = time.perf_counter()
        data = parse_json(ctx.post_json(f"/api/sessions/{sess['id']}/render",
                                        {"quad": sess["default_quad"], "preview": True}),
                          f"冷预览 {i + 1}")
        wall = (time.perf_counter() - t0) * 1000.0
        check_eq(image_long_side((data["width"], data["height"])), PREVIEW_LONG,
                 f"冷预览 {i + 1} 长边")
        total = float(data["timings"]["total_ms"])
        measured.append(total)
        ctx.metrics["cold_preview_ms"].append(total)
        dims.append((data["width"], data["height"]))
        ctx.warn(f"冷预览第 {i + 1} 次：服务端 total={total:.1f}ms，墙钟={wall:.1f}ms", "A6")
    best = min(measured)
    check(best <= 600, f"冷预览最佳耗时 {best:.1f}ms 超过契约目标 600ms")
    return {"runs_ms": [round(v, 1) for v in measured], "best_ms": round(best, 1),
            "dims": dims}


@case("A6-02", "A6 性能", "冷渲染导出（新会话首次 render）长边 2600 耗时 ≤2.5s（2 次取最小）")
def test_cold_export_perf(ctx: Ctx) -> dict[str, Any]:
    name = "demo_02_leave_form.jpg"
    measured: list[float] = []
    for i in range(2):
        sess_resp = ctx.post_multipart("/api/sessions", {"demo": name}, {})
        check_status(sess_resp, 201, f"冷导出会话 {i + 1}")
        sess = parse_json(sess_resp, f"冷导出会话 {i + 1}")
        t0 = time.perf_counter()
        data = parse_json(ctx.post_json(f"/api/sessions/{sess['id']}/render",
                                        {"quad": sess["default_quad"], "preview": False}),
                          f"冷导出 {i + 1}")
        wall = (time.perf_counter() - t0) * 1000.0
        check_eq(image_long_side((data["width"], data["height"])), OUT_LONG,
                 f"冷导出 {i + 1} 长边")
        total = float(data["timings"]["total_ms"])
        measured.append(total)
        ctx.metrics["cold_export_ms"].append(total)
        ctx.warn(f"冷导出第 {i + 1} 次：服务端 total={total:.1f}ms，墙钟={wall:.1f}ms", "A6")
    best = min(measured)
    check(best <= 2500, f"冷导出最佳耗时 {best:.1f}ms 超过契约目标 2500ms")
    return {"runs_ms": [round(v, 1) for v in measured], "best_ms": round(best, 1)}


# ===========================================================================
# A7 · GitHub 安全自检（只读 git 查询）
# ===========================================================================


@case("A7-01", "A7 GitHub 安全", "git status / git ls-files 不含 demo_private、out/、data/raw（隐私不入库）")
def test_git_safety(ctx: Ctx) -> dict[str, Any]:
    check((REPO_DIR / ".git").exists(), f"仓库根没有 .git: {REPO_DIR}")
    check((REPO_DIR / ".gitignore").is_file(), "仓库根缺少 .gitignore")
    status = _git_readonly("status", "--porcelain")
    check_eq(status.returncode, 0, f"git status 退出码（stderr={status.stderr[:200]}）")
    status_lines = [ln for ln in status.stdout.splitlines() if ln.strip()]
    risky_status = [ln for ln in status_lines
                    if ("demo_private" in ln or "scan_app/out/" in ln
                        or re.search(r"(^|/)data/raw(/|$)", ln))]
    check(not risky_status,
          f"git status 中出现禁止入库的路径: {risky_status[:8]}")

    ls = _git_readonly("ls-files")
    check_eq(ls.returncode, 0, f"git ls-files 退出码（stderr={ls.stderr[:200]}）")
    tracked = [ln for ln in ls.stdout.splitlines() if ln.strip()]
    risky_tracked = [ln for ln in tracked
                     if re.search(r"demo_private|(^|/)out/|(^|/)data/raw/", ln)]
    check(not risky_tracked,
          f"git ls-files 中出现禁止入库的已跟踪文件: {risky_tracked[:8]}")

    gitignore = (REPO_DIR / ".gitignore").read_text(encoding="utf-8", errors="replace")
    for entry in ("scan_app/out/", "scan_app/data/demo_private/", "data/raw/"):
        check(entry in gitignore, f".gitignore 缺少禁止入库条目: {entry}")
    # 私有目录被 ignore 且不在跟踪列表
    check(not any("demo_private" in ln for ln in tracked),
          "git ls-files 中出现 demo_private 相关文件")

    ctx.git_safety = {
        "status_total_lines": len(status_lines),
        "status_risky": risky_status,
        "tracked_total": len(tracked),
        "tracked_risky": risky_tracked,
        "gitignore_entries": ["scan_app/out/", "scan_app/data/demo_private/", "data/raw/"],
        "private_dir_exists": PRIVATE_DEMO_DIR.is_dir(),
        "private_files_tracked": 0,
    }
    return ctx.git_safety


# ===========================================================================
# 运行器 / 报告
# ===========================================================================


def stats_of(values: list[float]) -> dict[str, Any]:
    vals = sorted(round(float(v), 1) for v in values)
    n = len(vals)
    if n == 0:
        return {"n": 0}
    if n == 1:
        return {"n": 1, "min": vals[0], "median": vals[0], "mean": vals[0],
                "p95": vals[0], "max": vals[0]}

    def pct(p: float) -> float:
        k = (n - 1) * p
        f = int(math.floor(k))
        c = min(f + 1, n - 1)
        return vals[f] + (vals[c] - vals[f]) * (k - f)

    return {"n": n, "min": vals[0], "median": round(statistics.median(vals), 1),
            "mean": round(statistics.fmean(vals), 1), "p95": round(pct(0.95), 1),
            "max": vals[-1]}


def _curl_repro(ctx: Ctx, last: dict[str, Any] | None) -> str | None:
    if not last:
        return None
    method = last.get("method", "GET")
    if method.startswith("GET(raw)"):
        return f"curl -s --path-as-is -i {ctx.base}{last['path']}"
    url = f"{ctx.base}{last.get('path', '')}"
    body = last.get("body")
    if body is None:
        return f"curl -s -i -X {method} {url}"
    payload = json.dumps(body, ensure_ascii=False) if isinstance(body, dict) else str(body)
    return f"curl -s -i -X {method} {url} -H 'Content-Type: application/json' -d '{payload}'"


def run_all(ctx: Ctx, fail_fast: bool = False) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for c in CASES:
        t0 = time.perf_counter()
        status, detail, failure = "PASS", None, None
        try:
            detail = c.fn(ctx)
        except CheckError as exc:
            status, failure = "FAIL", {"type": "CheckError", "message": str(exc)}
        except TransportError as exc:
            status, failure = "FAIL", {"type": "TransportError", "message": str(exc)}
        except Exception as exc:  # noqa: BLE001
            status = "FAIL"
            failure = {"type": type(exc).__name__, "message": str(exc),
                       "traceback": traceback.format_exc(limit=8)}
        duration = (time.perf_counter() - t0) * 1000.0
        if c.warn_only and status == "FAIL":
            status = "WARN"
        entry = {"id": c.cid, "category": c.category, "name": c.name,
                 "status": status, "duration_ms": round(duration, 1),
                 "detail": detail if isinstance(detail, (dict, list)) else None}
        if failure is not None:
            entry["failure"] = failure
            entry["repro"] = {"request": ctx.last_request,
                              "curl": _curl_repro(ctx, ctx.last_request)}
        if status == "WARN" and failure is not None:
            entry["warning"] = failure["message"]
        results.append(entry)
        mark = {"PASS": "PASS", "FAIL": "FAIL", "WARN": "WARN"}[status]
        print(f"[{mark}] {c.cid} {c.name} ({duration:.0f}ms)"
              + (f"\n        ↳ {failure['message'][:400]}" if failure else ""))
        if status == "FAIL" and fail_fast:
            print("--fail-fast：遇到 FAIL 提前结束")
            break
    return results


def build_report(ctx: Ctx, results: list[dict[str, Any]], started_at: str,
                 duration_s: float, base_url: str) -> dict[str, Any]:
    counts = {"PASS": 0, "FAIL": 0, "WARN": 0, "SKIP": 0}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    total = len(results)
    cat_stats: dict[str, dict[str, int]] = {}
    for r in results:
        cs = cat_stats.setdefault(r["category"], {"PASS": 0, "FAIL": 0, "WARN": 0})
        cs[r["status"]] = cs.get(r["status"], 0) + 1
    failures = [r for r in results if r["status"] == "FAIL"]
    warns = [r for r in results if r["status"] == "WARN"]
    return {
        "meta": {
            "generated_at": now_iso(), "started_at": started_at,
            "duration_s": round(duration_s, 2), "base_url": base_url,
            "health": ctx.server_health, "python": sys.version.split()[0],
            "pillow": Image.__version__,
            "contract": "scan_app/API.md v0.2（冻结）",
        },
        "summary": {
            "total": total, "passed": counts["PASS"], "failed": counts["FAIL"],
            "warned": counts["WARN"], "skipped": counts["SKIP"],
            "pass_rate": round(counts["PASS"] / total * 100.0, 2) if total else 0.0,
            "verdict": "PASS" if counts["FAIL"] == 0 else "FAIL",
        },
        "categories": cat_stats,
        "cases": results,
        "failures": failures,
        "warnings": warns,
        "non_blocking_notes": ctx.warnings,
        "rotation_observations": ctx.rotation_observations,
        "param_matrix": ctx.matrix,
        "error_branches": ctx.error_rows,
        "per_demo": ctx.per_demo,
        "timing_stats_ms": {k: stats_of(v) for k, v in ctx.metrics.items()},
        "git_safety": ctx.git_safety,
    }


def _md(value: Any) -> str:
    return str(value).replace("\n", " ").replace("|", "\\|")


def build_markdown(report: dict[str, Any]) -> str:
    meta, summary = report["meta"], report["summary"]
    lines: list[str] = []
    lines.append("# Harmony-scan · API E2E 验收报告（v0.2，独立 QA）")
    lines.append("")
    lines.append(f"- 生成时间：{meta['generated_at']}（耗时 {meta['duration_s']} s）")
    lines.append(f"- 服务地址：`{meta['base_url']}`；健康检查：{json.dumps(meta['health'], ensure_ascii=False)}")
    lines.append(f"- 验收基准：`{meta['contract']}`；环境：Python {meta['python']} / Pillow {meta['pillow']}")
    lines.append(f"- 运行命令：`python3 scan_app/tests/e2e_api.py --base-url {meta['base_url']}`")
    lines.append("")
    lines.append("## 1. 总体结论")
    lines.append("")
    verdict = "✅ **通过（无 FAIL）**" if summary["verdict"] == "PASS" else "❌ **存在失败用例**"
    lines.append(f"{verdict}：共 {summary['total']} 个用例，PASS {summary['passed']} / "
                 f"FAIL {summary['failed']} / WARN {summary['warned']}，通过率 {summary['pass_rate']}%。")
    lines.append("")
    lines.append("| 类别 | PASS | FAIL | WARN |")
    lines.append("|---|---|---|---|")
    for cat, cs in report["categories"].items():
        lines.append(f"| {_md(cat)} | {cs.get('PASS', 0)} | {cs.get('FAIL', 0)} | {cs.get('WARN', 0)} |")
    lines.append("")

    lines.append("## 2. 失败详情")
    lines.append("")
    if report["failures"]:
        for f in report["failures"]:
            lines.append(f"### ❌ {f['id']} {f['name']}")
            lines.append("")
            lines.append(f"- 失败信息：{_md(f['failure']['message'])}")
            if f.get("repro", {}).get("curl"):
                lines.append("")
                lines.append("```bash")
                lines.append(f["repro"]["curl"])
                lines.append("```")
            lines.append("")
    else:
        lines.append("无失败用例。")
        lines.append("")

    lines.append("## 3. 警告 / 非阻塞观察")
    lines.append("")
    rows = [(w["id"], w["name"], w.get("warning", "")) for w in report["warnings"]]
    rows += [(n.get("case", "-"), "运行观察", n.get("message", ""))
             for n in report["non_blocking_notes"]]
    if rows:
        lines.append("| 用例 | 内容 | 说明 |")
        lines.append("|---|---|---|")
        for cid, name, msg in rows:
            lines.append(f"| {_md(cid)} | {_md(name)} | {_md(msg)} |")
    else:
        lines.append("无。")
    lines.append("")

    lines.append("## 4. 公开演示图逐图流程（A2）")
    lines.append("")
    per_demo = report["per_demo"]
    if per_demo:
        lines.append("| 演示图 | 输入尺寸 | default_quad | 预览尺寸 | rotation | 预览 total_ms | 导出尺寸 | 导出 total_ms |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for name, d in per_demo.items():
            pv, ex = d["preview"], d["export"]
            lines.append(
                f"| {_md(name)} | {d['input_dims'][0]}×{d['input_dims'][1]} | "
                f"{_md(json.dumps(d['default_quad']))} | {pv['dims'][0]}×{pv['dims'][1]} | "
                f"{pv['rotation']}° | {pv['total_ms']} | {ex['dims'][0]}×{ex['dims'][1]} | "
                f"{ex['total_ms']} |"
            )
        lines.append("")
    else:
        lines.append("（无数据）")
        lines.append("")

    lines.append("## 5. 参数矩阵（A3）")
    lines.append("")
    if report["param_matrix"]:
        lines.append("| 项 | 期望 | 实测 | 输出尺寸 |")
        lines.append("|---|---|---|---|")
        for row in report["param_matrix"]:
            lines.append(f"| {_md(row.get('item'))} | {_md(row.get('expected'))} | "
                         f"{_md(row.get('observed'))} | {_md(row.get('dims', '-'))} |")
    else:
        lines.append("（无数据）")
    lines.append("")

    lines.append("## 6. 错误分支（A4）")
    lines.append("")
    if report["error_branches"]:
        lines.append("| 场景 | HTTP | error.code | error.message |")
        lines.append("|---|---|---|---|")
        for row in report["error_branches"]:
            lines.append(f"| {_md(row['case'])} | {row['status']} | {row['code']} | "
                         f"{_md(row['message'])} |")
    else:
        lines.append("（无数据）")
    lines.append("")

    lines.append("## 7. 耗时统计（服务端 timings，ms）")
    lines.append("")
    lines.append("| 指标 | n | min | median | mean | p95 | max |")
    lines.append("|---|---|---|---|---|---|---|")
    for key, st in report["timing_stats_ms"].items():
        if not st or not st.get("n"):
            continue
        lines.append(f"| {_md(key)} | {st['n']} | {st.get('min')} | {st.get('median')} | "
                     f"{st.get('mean')} | {st.get('p95')} | {st.get('max')} |")
    lines.append("")
    lines.append("契约性能目标（API.md §10）：预览长边 1400 ≤600ms；导出长边 2600 ≤2500ms。"
                 "v0.2 已移除检测耗时字段。")
    lines.append("")

    lines.append("## 8. GitHub 安全自检（A7，只读 git 查询）")
    lines.append("")
    gs = report.get("git_safety") or {}
    if gs:
        lines.append(f"- `git status --porcelain` 共 {gs.get('status_total_lines')} 行；"
                     f"命中禁止入库路径（demo_private / scan_app/out / data/raw）：**{len(gs.get('status_risky', []))} 条**")
        lines.append(f"- `git ls-files` 共 {gs.get('tracked_total')} 个已跟踪文件；"
                     f"命中禁止入库路径：**{len(gs.get('tracked_risky', []))} 个**")
        lines.append(f"- `.gitignore` 已包含：{', '.join(gs.get('gitignore_entries', []))}")
        lines.append(f"- 私有目录存在（仅本机）：{gs.get('private_dir_exists')}；"
                     f"被跟踪的私有文件：{gs.get('private_files_tracked')} 个")
    else:
        lines.append("（未执行或失败）")
    lines.append("")

    lines.append("## 9. 用例明细")
    lines.append("")
    lines.append("| 用例 | 类别 | 名称 | 结果 | 耗时(ms) |")
    lines.append("|---|---|---|---|---|")
    for r in report["cases"]:
        lines.append(f"| {r['id']} | {_md(r['category'])} | {_md(r['name'])} | "
                     f"{r['status']} | {r['duration_ms']} |")
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("产物：本文件、`test_report.json`、`scan_app/tests/e2e_api.py`。"
                 "以上仅为公开合成演示图/接口数据，不含真实个人信息。")
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Harmony-scan API E2E 验收（v0.2）")
    parser.add_argument("--base-url", default=DEFAULT_BASE)
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--category", default="")
    parser.add_argument("--filter", default="")
    parser.add_argument("--fail-fast", action="store_true")
    args = parser.parse_args(argv)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    ctx = Ctx(args.base_url)
    try:
        health = ctx.get_json("/api/health", "GET /api/health（预检）")
        if health.get("ok") is not True or health.get("version") != EXPECTED_VERSION:
            print(f"预检失败：/api/health 异常或版本不是 v0.2.0: {health}", file=sys.stderr)
            return 2
    except (TransportError, CheckError) as exc:
        print(f"预检失败：服务不可用 {args.base_url}: {exc}", file=sys.stderr)
        return 2

    selected = CASES
    if args.category:
        selected = [c for c in selected if c.category.startswith(args.category)
                    or c.cid.startswith(args.category)]
    if args.filter:
        needle = args.filter.lower()
        selected = [c for c in selected
                    if needle in c.cid.lower() or needle in c.name.lower()]
    if not selected:
        print("没有匹配的用例", file=sys.stderr)
        return 2
    original = list(CASES)
    CASES[:] = selected

    started_at = now_iso()
    t_start = time.perf_counter()
    print(f"== Harmony-scan API E2E v0.2 | {args.base_url} | {len(selected)} 个用例 ==")
    results = run_all(ctx, fail_fast=args.fail_fast)
    duration_s = time.perf_counter() - t_start
    CASES[:] = original

    report = build_report(ctx, results, started_at, duration_s, args.base_url)
    json_path = out_dir / "test_report.json"
    md_path = out_dir / "test_report.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(build_markdown(report), encoding="utf-8")
    summary = report["summary"]
    print("")
    print(f"== 结果：{summary['verdict']} | PASS {summary['passed']} / FAIL {summary['failed']} "
          f"/ WARN {summary['warned']} | 通过率 {summary['pass_rate']}% | 耗时 {duration_s:.1f}s ==")
    print(f"报告：{json_path}")
    print(f"      {md_path}")
    return 0 if summary["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
