#!/usr/bin/env python3
"""Harmony-scan 本机网页扫描原型 —— 后端服务入口（API v0.2）。

v0.2 起移除自动边界检测：扫描流程为「前端手动标定四角 → 透视校正 → 方向/色彩
增强 → 输出」，后端只做经典几何 + 色彩处理（OpenCV / NumPy），无任何深度学习。
接口契约见 ``scan_app/API.md``；前端静态文件从 ``scan_app/web/`` 托管。

启动::

    cd scan_app && python3 server/app.py          # 默认 0.0.0.0:8760
    PORT=9000 python3 server/app.py               # 环境变量覆盖端口

或使用 ``scan_app/run.sh``（先检查依赖）。
"""

from __future__ import annotations

import io
import json
import logging
import mimetypes
import os
import sys
import time
import traceback
from pathlib import Path
from typing import Any

# 允许 `python3 server/app.py` 与 `python3 -m server.app` 两种启动方式
_SERVER_DIR = Path(__file__).resolve().parent
if str(_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(_SERVER_DIR))

import cv2  # noqa: E402
import numpy as np  # noqa: E402
from flask import Flask, Response, jsonify, request, send_file  # noqa: E402
from PIL import Image, ImageOps  # noqa: E402
from werkzeug.exceptions import HTTPException  # noqa: E402

import storage  # noqa: E402
from pipeline import params as P  # noqa: E402
from pipeline.scan import ScanError, run_scan  # noqa: E402

# ---------------------------------------------------------------------------
# 常量 / 路径
# ---------------------------------------------------------------------------

BASE_DIR = _SERVER_DIR.parent           # scan_app/
WEB_DIR = BASE_DIR / "web"
DATA_DIR = BASE_DIR / "data"
PUBLIC_DEMO_DIR = DATA_DIR / "demo"         # 公开（会提交 Git）
PRIVATE_DEMO_DIR = DATA_DIR / "demo_private"  # 私有（.gitignore 排除）
OUT_DIR = BASE_DIR / "out"

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}

MAX_UPLOAD_BYTES = 40 * 1024 * 1024     # 单文件 40 MiB
MAX_PIXELS = 80_000_000                 # 总像素 80 MP
# 给 multipart 头部留一点余量，真正的 40MiB 由代码显式校验
MAX_REQUEST_BYTES = MAX_UPLOAD_BYTES + 2 * 1024 * 1024

PREVIEW_MAX_DEFAULT = 1400
PREVIEW_MAX_MIN, PREVIEW_MAX_MAX = 320, 3000
THUMB_LONG_SIDE = 320
PREVIEW_JPEG_QUALITY = 85
THUMB_JPEG_QUALITY = 80

VERSION = P.VERSION

log = logging.getLogger("scan_app")


# ---------------------------------------------------------------------------
# 演示图元数据（启动时加载 labels.json / 图片尺寸）
# ---------------------------------------------------------------------------


def _load_labels(directory: Path) -> dict[str, dict[str, Any]]:
    """读取目录下的 labels.json（文件名 -> {label, note}）；缺失/损坏时返回空。"""
    labels: dict[str, dict[str, Any]] = {}
    label_file = directory / "labels.json"
    if not label_file.is_file():
        return labels
    try:
        label_data = json.loads(label_file.read_text(encoding="utf-8"))
        if isinstance(label_data, dict):
            labels = {
                str(k): v for k, v in label_data.items() if isinstance(v, dict)
            }
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("labels.json 读取失败 %s: %s", label_file, exc)
    return labels


def _scan_demo_dir(
    directory: Path, private: bool
) -> tuple[list[dict[str, Any]], dict[str, Path]]:
    """扫描一个演示图目录，返回 (演示图元数据列表, 文件名 -> 路径索引)。"""
    demos: list[dict[str, Any]] = []
    index: dict[str, Path] = {}
    if not directory.is_dir():
        return demos, index
    labels = _load_labels(directory)
    for path in sorted(directory.iterdir()):
        if not path.is_file() or path.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        width = height = 0
        try:
            with Image.open(path) as im:
                width, height = im.size
        except Exception as exc:  # noqa: BLE001 - 尺寸读不到不影响列表
            log.warning("演示图尺寸读取失败 %s: %s", path.name, exc)
        info = labels.get(path.name, {})
        demo: dict[str, Any] = {
            "name": path.name,
            "label": str(info.get("label") or path.stem),
            "width": int(width),
            "height": int(height),
            "private": bool(private),
            "url": f"/api/demo/{path.name}",
            "thumb_url": f"/api/demo/{path.name}",
        }
        if info.get("note"):
            demo["note"] = str(info["note"])
        demos.append(demo)
        index[path.name] = path
    return demos, index


def _load_demo_catalog() -> tuple[list[dict[str, Any]], dict[str, Path]]:
    """公开目录在前、私有目录在后；同名文件公开目录优先。"""
    demos: list[dict[str, Any]] = []
    index: dict[str, Path] = {}
    for directory, is_private in ((PUBLIC_DEMO_DIR, False), (PRIVATE_DEMO_DIR, True)):
        dir_demos, dir_index = _scan_demo_dir(directory, is_private)
        demos.extend(dir_demos)
        for name, path in dir_index.items():
            index.setdefault(name, path)
    return demos, index


DEMOS, DEMO_INDEX = _load_demo_catalog()


# ---------------------------------------------------------------------------
# Flask 应用与统一错误格式
# ---------------------------------------------------------------------------


class ApiError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


_STATUS_TO_CODE = {
    400: "bad_request",
    404: "not_found",
    405: "bad_request",
    413: "too_large",
    415: "unsupported_media",
    500: "internal_error",
}


def _error_body(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


def _error_response(code: str, message: str, status: int) -> Response:
    resp = jsonify(_error_body(code, message))
    resp.status_code = status
    return resp


def create_app() -> Flask:
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BYTES
    app.config["JSON_SORT_KEYS"] = False
    app.json.ensure_ascii = False
    app.json.sort_keys = False

    # -- 统一错误处理 ---------------------------------------------------

    @app.errorhandler(ApiError)
    def _handle_api_error(exc: ApiError) -> Response:
        return _error_response(exc.code, exc.message, exc.status)

    @app.errorhandler(ScanError)
    def _handle_scan_error(exc: ScanError) -> Response:
        return _error_response(exc.code, exc.message, exc.status)

    @app.errorhandler(HTTPException)
    def _handle_http_error(exc: HTTPException) -> Response:
        status = exc.code or 500
        code = _STATUS_TO_CODE.get(status, "internal_error")
        message = exc.description or exc.name or "请求错误"
        return _error_response(code, str(message), status)

    @app.errorhandler(Exception)
    def _handle_unexpected(exc: Exception) -> Response:
        log.error("未处理异常: %s\n%s", exc, traceback.format_exc())
        reason = f"{type(exc).__name__}: {exc}"
        if len(reason) > 200:
            reason = reason[:200] + "…"
        return _error_response("internal_error", f"处理异常：{reason}", 500)

    @app.after_request
    def _no_store(resp: Response) -> Response:
        # 本机开发原型：所有响应都不缓存，避免前端/QA 调试时看到旧图
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        return resp

    # -- 请求辅助 -------------------------------------------------------

    def json_body() -> dict[str, Any]:
        raw = request.get_data(cache=True)
        if not raw:
            return {}
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError("bad_request", "JSON 解析失败，请发送合法的 JSON body")
        if not isinstance(body, dict):
            raise ApiError("bad_request", "JSON body 必须是对象（扁平参数对象）")
        return body

    def as_bool(value: Any, default: bool = False) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value != 0
        if isinstance(value, str):
            v = value.strip().lower()
            if v in {"1", "true", "yes", "on"}:
                return True
            if v in {"0", "false", "no", "off", ""}:
                return False
        return default

    def as_int(value: Any, default: int, lo: int | None = None, hi: int | None = None) -> int:
        try:
            v = int(float(value))
        except (TypeError, ValueError):
            return default
        if lo is not None:
            v = max(lo, v)
        if hi is not None:
            v = min(hi, v)
        return v

    def get_session_or_404(sid: str) -> storage.Session:
        session = storage.STORE.get_session(sid)
        if session is None:
            raise ApiError("not_found", f"会话不存在或已过期：{sid}", 404)
        return session

    # -- 图片解码 / 编码辅助 --------------------------------------------

    def decode_image_bytes(data: bytes) -> tuple[np.ndarray, int, int]:
        """字节 → (BGR ndarray, width, height)，已按 EXIF 方向校正。"""
        if not data:
            raise ApiError("bad_request", "图片内容为空")
        try:
            with Image.open(io.BytesIO(data)) as im:
                w, h = im.size
                if w <= 0 or h <= 0:
                    raise ApiError("unsupported_media", "无法识别的图片尺寸", 415)
                if w * h > MAX_PIXELS:
                    raise ApiError(
                        "too_large",
                        f"图片像素数 {w * h} 超过上限 {MAX_PIXELS}（80MP）",
                        413,
                    )
                oriented = ImageOps.exif_transpose(im)
                rgb = oriented.convert("RGB")
                arr = np.asarray(rgb)
        except ApiError:
            raise
        except Image.DecompressionBombError:
            raise ApiError("too_large", "图片像素数超过安全上限（80MP）", 413)
        except Exception as exc:  # noqa: BLE001 - 统一映射为 415
            raise ApiError(
                "unsupported_media", f"无法解码图片：{type(exc).__name__}", 415
            )
        bgr = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
        return bgr, int(bgr.shape[1]), int(bgr.shape[0])

    def encode_jpeg_bytes(image: np.ndarray, quality: int) -> bytes:
        ok, buf = cv2.imencode(
            ".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)]
        )
        if not ok:
            raise ApiError("internal_error", "JPEG 编码失败", 500)
        return buf.tobytes()

    def image_response(data: bytes, mimetype: str) -> Response:
        resp = Response(data, mimetype=mimetype)
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        return resp

    def resized_long_side(
        image: np.ndarray, long_side: int
    ) -> tuple[np.ndarray, int, int]:
        h, w = image.shape[:2]
        current = max(h, w)
        if current <= long_side:
            return image, w, h
        scale = long_side / float(current)
        new_w = max(8, int(round(w * scale)))
        new_h = max(8, int(round(h * scale)))
        out = cv2.resize(image, (new_w, new_h), interpolation=cv2.INTER_AREA)
        return out, new_w, new_h

    # ===================================================================
    # 健康检查 / 参数 / 演示图
    # ===================================================================

    @app.get("/api/health")
    def health() -> Response:
        return jsonify(
            {
                "ok": True,
                "version": VERSION,
                "opencv": cv2.__version__,
                "demos": len(DEMOS),
            }
        )

    @app.get("/api/params")
    def get_params() -> Response:
        return jsonify(P.schema())

    @app.get("/api/demos")
    def get_demos() -> Response:
        return jsonify({"demos": DEMOS})

    @app.get("/api/demo/<name>")
    def get_demo(name: str) -> Response:
        path = DEMO_INDEX.get(name)
        if path is None:
            raise ApiError("not_found", f"演示图不存在：{name}", 404)
        mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
        resp = send_file(path, mimetype=mime, conditional=False, etag=False)
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        return resp

    # ===================================================================
    # 会话
    # ===================================================================

    @app.post("/api/sessions")
    def create_session() -> Response:
        body: dict[str, Any] = {}
        if request.is_json:
            try:
                body = json_body()
            except ApiError:
                body = {}

        upload = request.files.get("file")
        demo_name = request.form.get("demo") or body.get("demo")
        if upload is None and not demo_name:
            raise ApiError("bad_request", "缺少 file 或 demo 字段")

        if upload is not None:
            name = upload.filename or "upload"
            data = upload.read()
            if len(data) > MAX_UPLOAD_BYTES:
                raise ApiError(
                    "too_large", "文件超过 40 MiB 上限", 413
                )
        else:
            demo_name = str(demo_name)
            path = DEMO_INDEX.get(demo_name)
            if path is None:
                raise ApiError("not_found", f"演示图不存在：{demo_name}", 404)
            name = path.name
            try:
                data = path.read_bytes()
            except OSError as exc:
                raise ApiError("internal_error", f"演示图读取失败：{exc}", 500) from exc

        bgr, width, height = decode_image_bytes(data)
        session = storage.STORE.create_session(name=name, bgr=bgr)
        # v0.2：返回整图四角，供前端初始化手动标定
        default_quad = [
            [0, 0],
            [int(width - 1), 0],
            [int(width - 1), int(height - 1)],
            [0, int(height - 1)],
        ]
        return (
            jsonify(
                {
                    "id": session.id,
                    "name": session.name,
                    "width": width,
                    "height": height,
                    "default_quad": default_quad,
                    "default_quad_norm": [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]],
                    "preview_url": f"/api/sessions/{session.id}/preview?max={PREVIEW_MAX_DEFAULT}",
                    "thumb_url": f"/api/sessions/{session.id}/thumb",
                }
            ),
            201,
        )

    @app.get("/api/sessions/<sid>/preview")
    def session_preview(sid: str) -> Response:
        get_session_or_404(sid)
        max_side = as_int(
            request.args.get("max"), PREVIEW_MAX_DEFAULT, PREVIEW_MAX_MIN, PREVIEW_MAX_MAX
        )
        cached = storage.STORE.get_cached_preview(sid, max_side)
        if cached is not None:
            return image_response(cached, "image/jpeg")
        session = get_session_or_404(sid)
        resized, _, _ = resized_long_side(session.bgr, max_side)
        data = encode_jpeg_bytes(resized, PREVIEW_JPEG_QUALITY)
        storage.STORE.set_cached_preview(sid, max_side, data)
        return image_response(data, "image/jpeg")

    @app.get("/api/sessions/<sid>/thumb")
    def session_thumb(sid: str) -> Response:
        session = get_session_or_404(sid)
        cached = storage.STORE.get_thumb(sid)
        if cached is not None:
            return image_response(cached, "image/jpeg")
        resized, _, _ = resized_long_side(session.bgr, THUMB_LONG_SIDE)
        data = encode_jpeg_bytes(resized, THUMB_JPEG_QUALITY)
        storage.STORE.set_thumb(sid, data)
        return image_response(data, "image/jpeg")

    # ===================================================================
    # 渲染
    # ===================================================================

    @app.post("/api/sessions/<sid>/render")
    def session_render(sid: str) -> Response:
        session = get_session_or_404(sid)
        body = json_body()
        flat_params = P.sanitize(body)
        preview = as_bool(body.get("preview"), True)
        include_raw = as_bool(body.get("include_raw"), False)

        # v0.2：quad 必填（4 个原图像素 [x,y]），合法性由 run_scan 统一校验（非法 400）
        raw_quad = body.get("quad", None)
        if raw_quad is None:
            raise ApiError(
                "bad_request",
                "缺少 quad 参数：v0.2 渲染必须传入 4 个手动四角（原图像素坐标）",
            )

        result = run_scan(
            session.bgr,
            flat_params,
            quad=raw_quad,
            preview=preview,
            include_raw=include_raw,
        )

        stored = storage.STORE.add_result(result["result"]["data"], result["result"]["ext"])
        raw_url = None
        if result["raw"] is not None:
            raw_result = storage.STORE.add_result(
                result["raw"]["data"], "jpg", rid=f"{stored.id}_raw"
            )
            raw_url = f"/api/results/{raw_result.id}.jpg"

        payload: dict[str, Any] = {
            "result_id": stored.id,
            "result_url": f"/api/results/{stored.id}.{stored.ext}",
            "format": result["result"]["format"],
            "width": result["width"],
            "height": result["height"],
            "preview": result["preview"],
            "quad_used": result["quad_used"],
            "rotation_applied": result["rotation_applied"],
            "output_mode": result["output_mode"],
            "timings": result["timings"],
        }
        if raw_url is not None:
            payload["raw_url"] = raw_url
        return jsonify(payload)

    @app.get("/api/results/<rid>.<ext>")
    def get_result(rid: str, ext: str) -> Response:
        ext = ext.lower()
        if ext not in {"jpg", "jpeg", "png"}:
            raise ApiError("not_found", f"结果图格式不支持：{ext}", 404)
        result = storage.STORE.get_result(rid)
        if result is None:
            raise ApiError("not_found", f"结果不存在或已过期：{rid}", 404)
        if result.ext == "png" and ext != "png":
            raise ApiError("not_found", "结果图是 PNG，请使用 .png 扩展名", 404)
        return image_response(result.data, result.mime)

    # ===================================================================
    # 静态前端（scan_app/web/）
    # ===================================================================

    def _send_web_file(filename: str) -> Response:
        if not filename or filename.endswith("/"):
            filename = "index.html"
        candidate = (WEB_DIR / filename).resolve()
        try:
            candidate.relative_to(WEB_DIR.resolve())
        except ValueError:
            raise ApiError("not_found", "静态文件路径非法", 404)
        if not candidate.is_file():
            raise ApiError(
                "not_found",
                f"静态文件不存在：{filename}（前端 web/ 目录尚未就绪？）",
                404,
            )
        mime = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        if candidate.suffix.lower() in {".js", ".mjs"}:
            mime = "application/javascript"
        elif candidate.suffix.lower() == ".css":
            mime = "text/css"
        resp = send_file(candidate, mimetype=mime, conditional=False, etag=False)
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        return resp

    @app.get("/")
    def index() -> Response:
        return _send_web_file("index.html")

    @app.get("/web/<path:filename>")
    def web_prefixed(filename: str) -> Response:
        return _send_web_file(filename)

    @app.get("/<path:filename>")
    def web_root_relative(filename: str) -> Response:
        if filename.startswith("api/"):
            raise ApiError("not_found", "接口不存在", 404)
        return _send_web_file(filename)

    @app.post("/api/<path:filename>")
    def api_post_not_found(filename: str) -> Response:
        # v0.2 已删除的接口（如旧版 /detect）统一按 404 处理，避免被静态兜底路由
        # 判成 405；具体 POST 路由优先于本兜底路由。
        raise ApiError("not_found", f"接口不存在：/api/{filename}", 404)

    return app


app = create_app()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    port = int(os.environ.get("PORT", "8760"))
    host = os.environ.get("HOST", "0.0.0.0")
    log.info(
        "Harmony-scan backend v%s | OpenCV %s | demo=%d | web=%s | out=%s",
        VERSION,
        cv2.__version__,
        len(DEMOS),
        WEB_DIR,
        OUT_DIR,
    )
    log.info("监听 http://%s:%d/ （按 Ctrl+C 停止）", host, port)
    app.run(host=host, port=port, threaded=True, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
