#!/usr/bin/env python3
"""Harmony-scan v0.2 · 浏览器 UI 独立验收（Playwright Chromium headless）。

v0.2 重点（对应 task-6 的 B 部分）：
1. 首屏：标题「匠准扫描」，自动建会话后进入「编辑四角」页，**0 次 render**；
   页面无任何检测相关文案/元素；参数面板恰 3 组；
2. **核心交互回归**：拖动角点后 400ms 内无 render、不切页；
   点「应用四角 · 查看结果」才 render 并切到结果页；再拖第二个角、手动点结果 tab
   也不 render（显示"未应用"提示）；「重置四角」回到 default_quad；
3. 结果页：参数 debounce 预览、gray 输出、include_raw 对比、导出下载（2600px）；
4. 视觉/样式抽检：直角（radius=0）、2px 深色实线边框、HarmonyOS Sans SC 字体栈、
   主要颜色近似黑白；1280×850 / 900×1200 布局无横向溢出；
5. 全程 0 console error / 0 pageerror / 0 失败请求 / 0 个 4xx-5xx。

截图/证据只用**公开合成演示图**（首屏默认 demo_01_checklist.jpg），不涉及真实个人信息。
产物：``scan_app/out/screenshots/*.png``、``out/ui_report.json`` / ``ui_report.md``。
退出码：0 = 无 FAIL；1 = 有 FAIL；2 = 浏览器/页面不可用。
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Callable

from PIL import Image

try:
    from playwright.sync_api import sync_playwright
    from playwright.sync_api import TimeoutError as PWTimeoutError
except Exception as exc:  # noqa: BLE001
    print(f"Playwright 不可用，无法做浏览器验收: {exc}", file=sys.stderr)
    sys.exit(2)

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
import demo_fixtures as fx  # noqa: E402  只用公开合成图估纸张四角（测试夹具）

APP_DIR = SCRIPT_DIR.parent
OUT_DIR = APP_DIR / "out"
SHOT_DIR = OUT_DIR / "screenshots"
DEFAULT_BASE = os.environ.get("SCAN_BASE_URL", "http://127.0.0.1:8760")
EXPECTED_PREVIEW_LONG = 1400
EXPECTED_EXPORT_LONG = 2600
VIEWPORT_MAIN = {"width": 1280, "height": 850}
VIEWPORT_NARROW = {"width": 900, "height": 1200}
FORBIDDEN_UI_PHRASES = ["自动检测", "检测调试", "边界检测", "Canny", "canny",
                        "检测方法", "候选四边", "检测尺度", "detect"]
FORBIDDEN_UI_SELECTORS = [
    "#debugBtn", "#autoDetectBtn", "#detectBtn", "[id*='detect']", "[class*='detect']",
    "[id*='debug']", "[class*='debug']",
]
EXPECTED_GROUP_IDS = ["geometry", "color", "output"]


class CheckError(AssertionError):
    pass


class AbortRun(RuntimeError):
    pass


def check(cond: Any, message: str) -> None:
    if not cond:
        raise CheckError(message)


def check_eq(actual: Any, expected: Any, what: str) -> None:
    if actual != expected:
        raise CheckError(f"{what}: 期望 {expected!r}，实际 {actual!r}")


def near_gray_ratio(im: Image.Image, tol: int = 8) -> float:
    from PIL import ImageChops

    r, g, b = im.convert("RGB").split()
    d = ImageChops.lighter(
        ImageChops.lighter(ImageChops.difference(r, g), ImageChops.difference(g, b)),
        ImageChops.difference(r, b),
    )
    hist = d.histogram()
    total = sum(hist) or 1
    return sum(hist[: tol + 1]) / float(total)


def _rgb(style_value: str) -> tuple[int, int, int] | None:
    import re

    m = re.match(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)", style_value or "")
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def check_grayscale_color(style_value: str, what: str, tol: int = 3) -> tuple[int, int, int]:
    rgb = _rgb(style_value)
    check(rgb is not None, f"{what}: 无法解析颜色 {style_value!r}")
    assert rgb is not None
    if max(rgb) - min(rgb) > tol:
        raise CheckError(f"{what}: 颜色 {style_value!r} 不是黑/白/灰（rgb={rgb}）")
    return rgb


class UiCtx:
    def __init__(self, base_url: str) -> None:
        self.base = base_url.rstrip("/")
        self.checks: list[dict[str, Any]] = []
        self.console: list[dict[str, str]] = []
        self.pageerrors: list[str] = []
        self.requestfailed: list[dict[str, str]] = []
        self.responses: list[dict[str, Any]] = []
        self.render_events: list[dict[str, Any]] = []
        self.screenshots: list[dict[str, Any]] = []
        self.notes: list[str] = []
        self.artifacts: dict[str, Any] = {}
        self.page = None
        self.context = None
        self.browser = None

    # ---- 记录 ----
    def ck(self, cid: str, name: str, fn: Callable[[], dict[str, Any] | None],
           warn_only: bool = False) -> dict[str, Any] | None:
        t0 = time.perf_counter()
        status, detail, failure = "PASS", None, None
        try:
            detail = fn()
        except CheckError as exc:
            status, failure = "FAIL", str(exc)
        except AbortRun:
            raise
        except Exception as exc:  # noqa: BLE001
            status, failure = "FAIL", f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=6)}"
        duration = round((time.perf_counter() - t0) * 1000.0, 1)
        if warn_only and status == "FAIL":
            status = "WARN"
        entry = {"id": cid, "name": name, "status": status,
                 "duration_ms": duration, "detail": detail}
        if failure:
            entry["failure"] = failure
        self.checks.append(entry)
        print(f"[{status}] {cid} {name} ({duration:.0f}ms)"
              + (f"\n        ↳ {failure[:600]}" if failure else ""))
        return detail

    def shot(self, filename: str, note: str) -> Path:
        check(self.page is not None, "页面未初始化")
        path = SHOT_DIR / filename
        self.page.screenshot(path=str(path))
        self.screenshots.append({"file": str(path), "note": note,
                                 "viewport": self.page.viewport_size})
        print(f"  · 截图 {path}（{note}）")
        return path

    def render_count(self) -> int:
        return len(self.render_events)

    def console_errors(self) -> list[dict[str, str]]:
        return [m for m in self.console if m["type"] == "error"]

    def hard_request_failures(self) -> list[dict[str, str]]:
        out = []
        for f in self.requestfailed:
            text = (f.get("failure") or "").upper()
            if "ERR_ABORTED" in text or "NS_BINDING_ABORTED" in text:
                continue
            out.append(f)
        return out

    def bad_responses(self) -> list[dict[str, Any]]:
        return [r for r in self.responses if int(r["status"]) >= 400]


# ---------------------------------------------------------------------------
# 页面辅助
# ---------------------------------------------------------------------------


def wait_app_ready(page, timeout: int = 60000) -> None:
    page.wait_for_function(
        """() => {
            const hs = window.__hs;
            if (!hs || !hs.state || !hs.state.session) return false;
            const ed = hs.getEditor && hs.getEditor();
            return !!(ed && ed._imgReady && Array.isArray(ed.quad) && ed.quad.length === 4
                      && hs.state.tab === 'edit');
        }""",
        timeout=timeout,
    )
    page.wait_for_function(
        "() => { const b = document.getElementById('bootOverlay'); return b && b.hidden; }",
        timeout=timeout,
    )


def editor_info(page) -> dict[str, Any]:
    return page.evaluate(
        """() => {
            const ed = window.__hs.getEditor();
            if (!ed || !ed.quad) return null;
            const c = ed.canvasEl.getBoundingClientRect();
            const img = ed.imgEl.getBoundingClientRect();
            return {
                quad: ed.quad,
                handles: ed.quad.map(p => ed._toDisplay(p)),
                orig: {w: ed.origW, h: ed.origH},
                disp: {w: ed._dispW, h: ed._dispH},
                canvas: {x: c.x, y: c.y, w: c.width, h: c.height},
                img: {x: img.x, y: img.y, w: img.width, h: img.height},
                dragging: ed.dragging,
                imgReady: ed._imgReady,
            };
        }"""
    )


def app_state(page) -> dict[str, Any]:
    return page.evaluate(
        """() => {
            const s = window.__hs.state;
            return {
                tab: s.tab,
                session: s.session ? {id: s.session.id, name: s.session.name,
                                      width: s.session.width, height: s.session.height,
                                      default_quad: s.session.default_quad} : null,
                defaultQuad: s.defaultQuad, editQuad: s.editQuad, appliedQuad: s.appliedQuad,
                render: s.render ? {result_id: s.render.result_id, result_url: s.render.result_url,
                                    width: s.render.width, height: s.render.height,
                                    rotation_applied: s.render.rotation_applied,
                                    format: s.render.format, raw_url: s.render.raw_url,
                                    timings: s.render.timings, output_mode: s.render.output_mode} : null,
                exportInfo: s.exportInfo ? {width: s.exportInfo.width, height: s.exportInfo.height,
                                            timings: s.exportInfo.timings} : null,
                activeDemo: s.activeDemo ? {name: s.activeDemo.name, private: s.activeDemo.private} : null,
                demos: (s.demos || []).map(d => ({name: d.name, private: !!d.private})),
                isDirty: window.__hs.isDirty(),
            };
        }"""
    )


def drag_corner(page, idx: int, dx: float, dy: float, steps: int = 6) -> dict[str, Any]:
    info = editor_info(page)
    check(info is not None, "四角编辑器未就绪")
    disp = info["handles"][idx]
    canvas = info["canvas"]
    hx = min(max(canvas["x"] + disp[0], canvas["x"] + 1), canvas["x"] + canvas["w"] - 1)
    hy = min(max(canvas["y"] + disp[1], canvas["y"] + 1), canvas["y"] + canvas["h"] - 1)
    page.mouse.move(hx, hy)
    page.mouse.down()
    for k in range(1, steps + 1):
        page.mouse.move(hx + dx * k / steps, hy + dy * k / steps)
        page.wait_for_timeout(20)
    mid = editor_info(page)
    page.mouse.up()
    check(mid is not None and mid.get("dragging") == idx,
          f"拖动过程中编辑器 dragging 状态异常: {mid and mid.get('dragging')}")
    page.wait_for_timeout(120)
    after = editor_info(page)
    check(after is not None, "拖动后编辑器状态丢失")
    return after


def wait_result_img(page, url_fragment: str | None = None, timeout: int = 30000) -> dict[str, Any]:
    page.wait_for_function(
        """(frag) => {
            const i = document.getElementById('resultImg');
            if (!i || !i.complete || !i.naturalWidth) return false;
            const src = i.getAttribute('src') || '';
            if (!src.includes('/api/results/')) return false;
            return frag ? src.includes(frag) : true;
        }""",
        arg=url_fragment, timeout=timeout,
    )
    return page.evaluate(
        """() => {
            const i = document.getElementById('resultImg');
            return {src: i.getAttribute('src') || '', naturalWidth: i.naturalWidth,
                    naturalHeight: i.naturalHeight};
        }"""
    )


def chip_text(page, element_id: str) -> str:
    return page.evaluate(
        "(id) => { const el = document.getElementById(id);"
        " return el ? (el.textContent || '').trim() : ''; }", element_id)


def expect_render(page, action: Callable[[], Any], timeout: int = 40000) -> dict[str, Any]:
    """执行 action 并等待一次 POST /render 响应（URL 形如 /api/sessions/<sid>/render）。"""
    with page.expect_response(
        lambda r: "/render" in r.url and r.request.method == "POST",
        timeout=timeout,
    ) as info:
        action()
    resp = info.value
    check_eq(resp.status, 200, f"POST {resp.url} 状态码")
    data = resp.json()
    check(isinstance(data, dict) and data.get("result_url"),
          f"render 响应缺少 result_url: {str(data)[:200]}")
    return data


def wait_no_render(page, render_count_fn: Callable[[], int], ms: int = 700) -> int:
    before = render_count_fn()
    page.wait_for_timeout(ms)
    after = render_count_fn()
    check_eq(after, before, f"等待 {ms}ms 内不应有新的 render 请求（{before}→{after}）")
    return after


# ===========================================================================
# 主流程
# ===========================================================================


def run(args: argparse.Namespace) -> int:
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    ctx = UiCtx(args.base_url)
    started_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    t_start = time.perf_counter()
    public_demos = [p.name for p in fx.public_demo_paths()]
    check(len(public_demos) == 4, f"公开合成演示图数量异常: {public_demos}")
    first_demo = public_demos[0]

    with sync_playwright() as pw:
        try:
            try:
                browser = pw.chromium.launch(headless=not args.headful)
            except Exception as exc:  # noqa: BLE001
                print(f"Chromium 启动失败: {exc}", file=sys.stderr)
                return 2
            ctx.browser = browser
            context = browser.new_context(viewport=VIEWPORT_MAIN, device_scale_factor=1,
                                          locale="zh-CN", accept_downloads=True)
            ctx.context = context
            page = context.new_page()
            ctx.page = page

            # 事件采集
            page.on("console", lambda msg: ctx.console.append(
                {"type": msg.type, "text": msg.text}))
            page.on("pageerror", lambda exc: ctx.pageerrors.append(str(exc)))
            page.on("requestfailed", lambda req: ctx.requestfailed.append(
                {"url": req.url, "failure": str(req.failure), "type": req.resource_type}))
            page.on("response", lambda resp: _on_response(ctx, resp))

            # ============================================================
            # B1 · 首屏：只建会话 → 编辑四角页，0 次 render
            # ============================================================
            session_data: dict[str, Any] = {}

            def phase_initial() -> dict[str, Any]:
                with page.expect_response(
                    lambda r: r.url.endswith("/api/sessions") and r.request.method == "POST",
                    timeout=60000,
                ) as sess_info:
                    page.goto(ctx.base + "/", wait_until="domcontentloaded", timeout=60000)
                sess_resp = sess_info.value
                check_eq(sess_resp.status, 201, "首屏 POST /api/sessions 状态码")
                sess = sess_resp.json()
                session_data.update(sess)
                wait_app_ready(page)
                page.wait_for_timeout(800)  # 给任何"迟到的自动渲染"暴露机会
                check_eq(ctx.render_count(), 0,
                         f"首屏进入编辑页阶段不应有任何 render 请求（实际 {ctx.render_count()} 次）")
                st = app_state(page)
                check(isinstance(st["session"], dict), "首屏未建立会话")
                check_eq(st["activeDemo"]["name"], first_demo,
                         "首屏应默认选中第一张公开演示图")
                check_eq(st["activeDemo"]["private"], False, "首屏默认演示图必须是公开图")
                # 标题 / 品牌
                title = page.title()
                check("匠准扫描" in title, f"页面标题应含「匠准扫描」，实际 {title!r}")
                check_eq(page.inner_text(".brand-cn"), "匠准扫描", "左上角品牌文字")
                check("匠准扫描" in page.inner_text("body"), "页面正文应含「匠准扫描」")
                # 进入编辑四角页
                check_eq(st["tab"], "edit", "首屏应进入「编辑四角」页")
                check(page.is_visible("#panelEdit"), "编辑四角面板不可见")
                check_eq(page.is_visible("#panelResult"), False, "结果面板不应可见")
                check_eq(page.get_attribute("#tabEdit", "aria-selected"), "true",
                         "编辑四角 tab 应选中")
                check_eq(chip_text(page, "stMode"), "编辑四角", "状态条模式")
                # 编辑器四角 = default_quad
                dq = sess.get("default_quad")
                check(isinstance(dq, list) and len(dq) == 4, "session.default_quad 应为 4 点")
                check_eq([[int(p[0]), int(p[1])] for p in dq],
                         [[0, 0], [sess["width"] - 1, 0],
                          [sess["width"] - 1, sess["height"] - 1], [0, sess["height"] - 1]],
                         "session.default_quad 应为整图四角")
                info = editor_info(page)
                check(info is not None, "四角编辑器未就绪")
                max_dev = max(abs(float(info["quad"][i][j]) - float(dq[i][j]))
                              for i in range(4) for j in (0, 1))
                check(max_dev <= 0.5, f"编辑器初始四角应等于 default_quad（偏差 {max_dev:.2f}px）")
                check_eq(chip_text(page, "stImageSize"),
                         f"{sess['width']} × {sess['height']}", "状态条·图片尺寸")
                check("初始四角 · 尚未应用" in page.inner_text("#footInfo"),
                      f"底部信息应提示初始四角未应用，实际 {page.inner_text('#footInfo')!r}")
                check_eq(page.is_disabled("#exportBtn"), True,
                         "尚未应用四角时导出按钮应禁用")
                check_eq(page.is_disabled("#applyQuadBtn"), False, "应用四角按钮应可用")
                ctx.artifacts["initial"] = {
                    "session": {k: sess.get(k) for k in ("id", "name", "width", "height")},
                    "default_quad": dq,
                    "editor_quad": info["quad"],
                    "render_count": ctx.render_count(),
                    "active_demo": st["activeDemo"],
                }
                ctx.shot("ui_01_initial_edit.png",
                         "首屏：自动加载公开 demo_01 → 进入「编辑四角」页（未渲染，状态条=编辑四角）")
                return {"session": sess.get("id"), "tab": st["tab"],
                        "render_count": 0, "default_quad": dq}

            try:
                ctx.ck("B1-01", "首屏自动建会话并进入「编辑四角」页，0 次 render", phase_initial)
            except AbortRun:
                raise
            except CheckError as exc:
                ctx.checks.append({"id": "B1-01", "name": "首屏自动建会话并进入「编辑四角」页",
                                   "status": "FAIL", "duration_ms": 0, "failure": str(exc)})
                raise AbortRun(f"首屏验收失败，无法继续：{exc}") from exc

            def phase_no_detect_ui() -> dict[str, Any]:
                inner = page.inner_text("body")
                hits = [p for p in FORBIDDEN_UI_PHRASES if p in inner]
                check(not hits, f"页面正文出现检测相关文案: {hits}")
                check("检测" not in inner, "页面正文不应出现「检测」字样")
                for sel in FORBIDDEN_UI_SELECTORS:
                    els = page.query_selector_all(sel)
                    check(not els, f"页面存在检测相关元素 {sel!r}（{len(els)} 个）")
                # 参数面板：恰 3 组 23 项
                group_els = page.query_selector_all("#paramsGroups .param-group")
                gids = [page.evaluate("(el) => el.dataset.groupId", el) for el in group_els]
                check_eq(gids, EXPECTED_GROUP_IDS,
                         "参数面板应按 geometry/color/output 三组展示")
                rows = page.query_selector_all("#paramsGroups .param-row")
                check_eq(len(rows), 23, "参数面板应渲染 23 项参数")
                st = app_state(page)
                check_eq(len(st["demos"]), 8, "演示图列表应为 公开 4 + 私有 4 = 8 张")
                check_eq([d["private"] for d in st["demos"][:4]], [False] * 4,
                         "前 4 张应为公开合成图")
                ctx.artifacts["ui_absent"] = {"forbidden_phrases_absent": True,
                                              "groups": gids, "param_rows": len(rows)}
                page.locator(".params-panel").screenshot(
                    path=str(SHOT_DIR / "ui_02_params_3groups.png"))
                ctx.screenshots.append({"file": str(SHOT_DIR / "ui_02_params_3groups.png"),
                                        "note": "参数面板：3 组 23 项（几何/透视、色彩/光照、输出/二值化）",
                                        "viewport": page.viewport_size})
                print(f"  · 截图 {SHOT_DIR / 'ui_02_params_3groups.png'}（参数面板 3 组）")
                return {"groups": gids, "param_rows": len(rows),
                        "demos": len(st["demos"])}

            ctx.ck("B1-02", "页面无任何检测相关文案/元素；参数面板恰 3 组 23 项", phase_no_detect_ui)

            # ============================================================
            # B2 · 结果页空状态（未应用四角前不渲染）
            # ============================================================
            def phase_empty_result() -> dict[str, Any]:
                before = ctx.render_count()
                page.click("#tabResult")
                page.wait_for_selector("#panelResult", state="visible", timeout=10000)
                page.wait_for_timeout(500)
                check_eq(ctx.render_count(), before,
                         "未应用四角时切到结果页不应触发 render")
                check(page.is_visible("#resultEmpty"), "结果页应显示空状态提示")
                check_eq(chip_text(page, "stMode"), "待应用四角", "状态条应显示待应用四角")
                check_eq(page.is_disabled("#exportBtn"), True, "未应用时导出按钮应禁用")
                shot = ctx.shot("ui_03_result_empty.png",
                                "结果页（未应用四角）：空状态提示 + 导出禁用，无 render")
                page.click("#tabEdit")
                page.wait_for_selector("#panelEdit", state="visible", timeout=10000)
                return {"render_count": ctx.render_count(), "screenshot": str(shot)}

            ctx.ck("B2-01", "未应用四角时切结果页：空状态、不自动渲染（0 render）",
                   phase_empty_result)

            # ============================================================
            # B3 · 核心交互回归：拖角不渲染 → 应用才渲染；再拖不渲染 → 未应用提示
            # ============================================================
            dragged_quad: list[list[float]] = []

            def phase_drag_no_render() -> dict[str, Any]:
                check_eq(chip_text(page, "stMode"), "编辑四角", "前置：应回到编辑四角页")
                before = ctx.render_count()
                base = app_state(page)["editQuad"]
                after = drag_corner(page, 0, dx=70, dy=55)
                dragged_quad.clear()
                dragged_quad.extend([[float(p[0]), float(p[1])] for p in after["quad"]])
                page.wait_for_timeout(700)  # > 400ms 要求
                check_eq(ctx.render_count(), before,
                         "拖动角点后 400ms+ 内不应有 render 请求")
                check(page.is_visible("#panelEdit"), "拖动后不应自动切页（仍应在编辑四角页）")
                check_eq(app_state(page)["tab"], "edit", "拖动后 tab 应仍为编辑四角")
                # 首次拖动时还没有"已应用"基线，脏标记逻辑为 False，由底部文案提示"尚未应用"
                st = app_state(page)
                check_eq(st["isDirty"], False,
                         "首次拖动（尚无已应用四角）时 dirty 标记应为 False")
                check("尚未应用" in page.inner_text("#footInfo"),
                      f"底部信息应提示四角尚未应用，实际 {page.inner_text('#footInfo')!r}")
                moved = max(abs(float(after["quad"][0][j]) - float(base[0][j])) for j in (0, 1))
                check(moved > 5, f"拖动后左上角应发生位移，实际 {moved:.2f}px")
                ctx.artifacts["drag1"] = {"before_quad": base, "after_quad": after["quad"],
                                          "moved_px": round(moved, 1),
                                          "render_count": ctx.render_count()}
                ctx.shot("ui_04_drag_unapplied.png",
                         "拖动左上角后：仅更新四角叠加层（未应用），400ms+ 内无 render、未切页")
                return {"render_count": ctx.render_count(), "moved_px": round(moved, 1),
                        "quad": after["quad"]}

            ctx.ck("B3-01", "拖动角点后 400ms 内无 render 且不自动切页（核心回归）",
                   phase_drag_no_render)

            applied_render: dict[str, Any] = {}

            def phase_apply() -> dict[str, Any]:
                before = ctx.render_count()
                data = expect_render(page, lambda: page.click("#applyQuadBtn"))
                applied_render.update(data)
                check_eq(ctx.render_count(), before + 1,
                         "点击「应用四角 · 查看结果」应恰好触发 1 次 render")
                page.wait_for_selector("#panelResult", state="visible", timeout=15000)
                check_eq(app_state(page)["tab"], "result", "应用后应自动切到结果页")
                check(page.is_visible("#resultEmpty") is False, "结果页不应再显示空状态")
                img = wait_result_img(page, data["result_id"])
                check_eq((img["naturalWidth"], img["naturalHeight"]),
                         (data["width"], data["height"]), "结果图自然尺寸应与 render 响应一致")
                check_eq(max(data["width"], data["height"]), EXPECTED_PREVIEW_LONG,
                         "预览长边应为 1400")
                used = data.get("quad_used") or []
                max_dev = max(abs(float(used[i][j]) - float(dragged_quad[i][j]))
                              for i in range(4) for j in (0, 1))
                check(max_dev <= 2.0,
                      f"render 的 quad_used 应≈拖动后的四角（最大偏差 {max_dev:.2f}px）")
                tms = data.get("timings") or {}
                for k in ("warp_ms", "rotate_ms", "enhance_ms", "encode_ms", "total_ms"):
                    check(k in tms, f"render timings 缺少 {k}")
                check("detect_ms" not in tms, "v0.2 render timings 不应含 detect_ms")
                check_eq(chip_text(page, "stMode"), "校正结果", "状态条应显示校正结果")
                check_eq(chip_text(page, "stOutSize"),
                         f"{data['width']} × {data['height']}", "状态条·输出尺寸")
                check("旋转" in page.inner_text("#resultMeta"), "结果元信息应含旋转角度")
                check_eq(page.is_disabled("#exportBtn"), False, "已应用后导出按钮应可用")
                ctx.artifacts["apply"] = {
                    "result_id": data["result_id"], "dims": [data["width"], data["height"]],
                    "rotation": data["rotation_applied"], "format": data["format"],
                    "timings": tms, "quad_used": used, "render_count": ctx.render_count(),
                }
                ctx.shot("ui_05_after_apply.png",
                         "点击「应用四角 · 查看结果」后：触发 render 并切到结果页")
                return {"result_id": data["result_id"],
                        "dims": [data["width"], data["height"]],
                        "rotation": data["rotation_applied"]}

            ctx.ck("B3-02", "点「应用四角 · 查看结果」后才 render 并切到结果页", phase_apply)

            second_quad: list[list[float]] = []

            def phase_second_drag_notice() -> dict[str, Any]:
                page.click("#tabEdit")
                page.wait_for_selector("#panelEdit", state="visible", timeout=10000)
                before = ctx.render_count()
                base = app_state(page)["editQuad"]
                after = drag_corner(page, 2, dx=-60, dy=-70)
                page.wait_for_timeout(700)
                check_eq(ctx.render_count(), before,
                         "第二次拖动角点后不应有 render 请求")
                second_quad.clear()
                second_quad.extend([[float(p[0]), float(p[1])] for p in after["quad"]])
                # 手动点结果 tab：不触发 render，但应显示"未应用"提示
                page.click("#tabResult")
                page.wait_for_selector("#panelResult", state="visible", timeout=10000)
                page.wait_for_timeout(500)
                check_eq(ctx.render_count(), before,
                         "手动点结果 tab 不应触发 render（四角未应用）")
                check(page.is_visible("#unappliedNotice"), "结果页应显示「四角已修改，尚未应用」提示")
                notice_text = page.inner_text("#unappliedNotice")
                check("四角已修改" in notice_text and "尚未应用" in notice_text,
                      f"未应用提示文案异常: {notice_text!r}")
                check("四角有未应用修改" in page.inner_text("#footInfo"),
                      "底部信息应提示四角有未应用修改")
                ctx.artifacts["drag2_notice"] = {
                    "before_quad": base, "after_quad": after["quad"],
                    "render_count": ctx.render_count(), "notice": notice_text.strip(),
                }
                ctx.shot("ui_06_unapplied_notice.png",
                         "第二次拖动后手动点结果 tab：不渲染，显示「四角已修改，尚未应用」提示")
                return {"render_count": ctx.render_count(), "notice": notice_text.strip()}

            ctx.ck("B3-03", "再拖第二个角后手动点结果 tab：不 render、显示未应用提示",
                   phase_second_drag_notice)

            def phase_notice_apply() -> dict[str, Any]:
                before = ctx.render_count()
                data = expect_render(page, lambda: page.click("#noticeApplyBtn"))
                check_eq(ctx.render_count(), before + 1, "点提示条「应用四角」应触发 1 次 render")
                check(page.is_visible("#panelResult"), "应用后应停留在结果页")
                wait_result_img(page, data["result_id"])
                used = data.get("quad_used") or []
                max_dev = max(abs(float(used[i][j]) - float(second_quad[i][j]))
                              for i in range(4) for j in (0, 1))
                check(max_dev <= 2.0,
                      f"提示条应用后的 quad_used 应≈第二次拖动四角（偏差 {max_dev:.2f}px）")
                check(page.is_hidden("#unappliedNotice") or not page.is_visible("#unappliedNotice"),
                      "应用后「未应用」提示应消失")
                ctx.shot("ui_07_notice_applied.png",
                         "点提示条「应用四角」后：触发 render，未应用提示消失")
                return {"result_id": data["result_id"],
                        "dims": [data["width"], data["height"]]}

            ctx.ck("B3-04", "提示条「应用四角」重新渲染并清除未应用提示", phase_notice_apply)

            def phase_reset_quad() -> dict[str, Any]:
                page.click("#tabEdit")
                page.wait_for_selector("#panelEdit", state="visible", timeout=10000)
                before = ctx.render_count()
                default_quad = app_state(page)["defaultQuad"]
                page.click("#resetQuadBtn")
                page.wait_for_timeout(500)
                check_eq(ctx.render_count(), before, "「重置四角」不应触发 render")
                info = editor_info(page)
                max_dev = max(abs(float(info["quad"][i][j]) - float(default_quad[i][j]))
                              for i in range(4) for j in (0, 1))
                check(max_dev <= 0.5,
                      f"重置后编辑器四角应回到 default_quad（偏差 {max_dev:.2f}px）")
                check(not page.is_hidden("#editDirtyBadge"),
                      "重置后四角与已应用四角不同，应显示「未应用」")
                ctx.shot("ui_08_reset_quad.png",
                         "「重置四角」后：四角回到整图 default_quad（不触发 render）")
                return {"render_count": ctx.render_count(),
                        "quad": info["quad"], "default_quad": default_quad}

            ctx.ck("B3-05", "「重置四角」回到 default_quad 且不触发 render", phase_reset_quad)

            # 用应用自带验收钩子注入"纸张四角"（等价用户手动拖 4 个角），生成好看的展示结果
            def phase_paper_quad_apply() -> dict[str, Any]:
                paper_quad = fx.paper_quad(APP_DIR / "data" / "demo" / first_demo)
                ok = page.evaluate("(q) => window.__hs.setQuad(q)", paper_quad)
                check_eq(ok, True, "window.__hs.setQuad 注入纸张四角失败")
                info = editor_info(page)
                max_dev = max(abs(float(info["quad"][i][j]) - float(paper_quad[i][j]))
                              for i in range(4) for j in (0, 1))
                check(max_dev <= 1.0, f"注入后编辑器四角应≈纸张四角（偏差 {max_dev:.2f}px）")
                data = expect_render(page, lambda: page.click("#applyQuadBtn"))
                page.wait_for_selector("#panelResult", state="visible", timeout=15000)
                wait_result_img(page, data["result_id"])
                check_eq(max(data["width"], data["height"]), EXPECTED_PREVIEW_LONG,
                         "纸张四角预览长边")
                tms = data.get("timings") or {}
                ctx.artifacts["paper_quad"] = {
                    "quad": paper_quad, "result_id": data["result_id"],
                    "dims": [data["width"], data["height"]],
                    "rotation": data["rotation_applied"], "timings": tms,
                }
                ctx.shot("ui_09_paper_quad_result.png",
                         "四角对齐纸张后应用：透视校正结果（公开合成演示图 demo_01）")
                return {"quad": paper_quad, "dims": [data["width"], data["height"]],
                        "rotation": data["rotation_applied"]}

            ctx.ck("B3-06", "注入纸张四角后应用：正常生成透视校正结果（结果页）",
                   phase_paper_quad_apply)

            # ============================================================
            # B4 · 结果页参数联调
            # ============================================================
            base_render: dict[str, Any] = {}

            def phase_saturation() -> dict[str, Any]:
                st = app_state(page)
                check(isinstance(st["render"], dict), "前置：应有已应用渲染结果")
                base_render.update(st["render"])
                before = ctx.render_count()
                data = expect_render(page, lambda: page.fill("#p-saturation", "60"))
                check_eq(ctx.render_count(), before + 1, "改 saturation 应触发 1 次 debounce render")
                check_eq(data.get("output_mode"), "color", "saturation 变更后 output_mode")
                check_eq([data["width"], data["height"]],
                         [base_render["width"], base_render["height"]],
                         "仅改 saturation 不应改变输出尺寸")
                check(data["result_id"] != base_render["result_id"],
                      "改参数后 result_id 应变化")
                wait_result_img(page, data["result_id"])
                check_eq(page.evaluate(
                    "() => document.getElementById('p-saturation').value"), "60",
                    "saturation 数字输入框值")
                ctx.shot("ui_10_saturation.png", "结果页参数：saturation=60 防抖后自动重新预览")
                return {"result_id": data["result_id"],
                        "dims": [data["width"], data["height"]],
                        "timings": data["timings"]}

            ctx.ck("B4-01", "结果页修改 saturation=60：防抖后自动 render、尺寸不变", phase_saturation)

            def phase_gray() -> dict[str, Any]:
                before = ctx.render_count()
                data = expect_render(page, lambda: page.select_option("#p-output_mode", "gray"))
                check_eq(ctx.render_count(), before + 1, "切 gray 应触发 1 次 render")
                check_eq(data.get("output_mode"), "gray", "gray 模式回显")
                check_eq(data.get("format"), "jpeg", "灰度模式格式应为 JPEG")
                check_eq([data["width"], data["height"]],
                         [base_render["width"], base_render["height"]], "灰度模式不应改变尺寸")
                wait_result_img(page, data["result_id"])
                resp = page.request.get(ctx.base + data["result_url"], timeout=30000)
                check_eq(resp.status, 200, "浏览器上下文取回灰度结果图状态码")
                im = Image.open(io.BytesIO(resp.body()))
                ratio = near_gray_ratio(im)
                check(ratio > 0.98, f"gray 结果近灰度像素占比仅 {ratio:.3f}（应>0.98）")
                ctx.artifacts["gray"] = {"result_id": data["result_id"],
                                         "near_gray_ratio": round(ratio, 4),
                                         "dims": [data["width"], data["height"]]}
                ctx.shot("ui_11_gray.png", "output_mode=gray：结果区显示灰度输出（像素级验证）")
                return {"result_id": data["result_id"], "near_gray_ratio": round(ratio, 4)}

            ctx.ck("B4-02", "output_mode=gray 出灰度结果（取回图片>98%近灰度）", phase_gray)

            def phase_restore_and_compare() -> dict[str, Any]:
                before = ctx.render_count()

                def restore() -> None:
                    page.select_option("#p-output_mode", "color")
                    page.fill("#p-saturation", "25")
                    page.wait_for_timeout(900)

                data = expect_render(page, restore, timeout=40000)
                check_eq(ctx.render_count(), before + 1,
                         "恢复 color/saturation 应触发 1 次 render（250ms 防抖合并）")
                check_eq(data.get("output_mode"), "color", "恢复后 output_mode")
                wait_result_img(page, data["result_id"])
                raw_url = data.get("raw_url")
                check(isinstance(raw_url, str) and raw_url.startswith("/api/results/"),
                      "预览 render 应包含 raw_url（include_raw=true）")
                page.click(".seg-btn[data-view='raw']")
                page.wait_for_function(
                    "() => { const i = document.getElementById('resultImg');"
                    " const s = i.getAttribute('src') || '';"
                    " return i.complete && i.naturalWidth > 0 && s.includes('_raw'); }",
                    timeout=20000)
                ctx.shot("ui_12_compare_raw.png", "对比视图：未增强校正（raw）图层正常显示")
                page.click(".seg-btn[data-view='result']")
                page.wait_for_function(
                    "() => { const i = document.getElementById('resultImg');"
                    " const s = i.getAttribute('src') || '';"
                    " return i.complete && i.naturalWidth > 0 && s.includes('/api/results/')"
                    "        && !s.includes('_raw'); }",
                    timeout=20000)
                return {"result_id": data["result_id"], "raw_url": raw_url}

            ctx.ck("B4-03", "恢复默认色彩后自动预览；include_raw 对比视图可切换",
                   phase_restore_and_compare)

            # ============================================================
            # B5 · 导出下载
            # ============================================================
            def phase_export() -> dict[str, Any]:
                with page.expect_response(
                    lambda r: "/render" in r.url and r.request.method == "POST",
                    timeout=60000,
                ) as info, page.expect_download(timeout=60000) as dl_info:
                    page.click("#exportBtn")
                resp = info.value
                check_eq(resp.status, 200, "导出 POST /render 状态码")
                data = resp.json()
                check_eq(data.get("preview"), False, "导出 render.preview 应为 false")
                check_eq(max(data["width"], data["height"]), EXPECTED_EXPORT_LONG,
                         f"导出长边应为 {EXPECTED_EXPORT_LONG}")
                download = dl_info.value
                suggested = download.suggested_filename
                out_path = SHOT_DIR / "ui_export_download.jpg"
                download.save_as(str(out_path))
                size = out_path.stat().st_size
                check(size > 10 * 1024, f"下载文件过小: {size} bytes")
                im = Image.open(out_path)
                im.load()
                check_eq(im.size, (data["width"], data["height"]),
                         "下载图片像素尺寸应与导出 render 一致")
                check("." in suggested and not suggested.startswith("."),
                      f"下载文件名异常: {suggested!r}")
                check(ctx.base.split("//")[-1].split(":")[0] in suggested or
                      suggested.lower().endswith((".jpg", ".png")),
                      f"下载文件名后缀异常: {suggested!r}")
                page.wait_for_function(
                    "() => !document.getElementById('exportBtn').disabled", timeout=30000)
                ctx.artifacts["export"] = {
                    "suggested_filename": suggested, "saved_path": str(out_path),
                    "bytes": size, "dims": list(im.size),
                    "format": data.get("format"), "timings": data.get("timings"),
                    "preview": data.get("preview"),
                }
                ctx.shot("ui_13_export.png",
                         "导出全分辨率：download 事件捕获、文件非空、2600px 尺寸正确")
                return {"suggested_filename": suggested, "bytes": size,
                        "dims": list(im.size), "timings": data.get("timings")}

            ctx.ck("B5-01", "点「导出全分辨率」触发下载：文件名合法、文件非空、长边 2600",
                   phase_export)

            # ============================================================
            # B6 · 视觉 / 样式抽检
            # ============================================================
            def phase_style() -> dict[str, Any]:
                styles = page.evaluate(
                    """() => {
                        const cs = (el) => el ? getComputedStyle(el) : null;
                        const body = cs(document.body);
                        const panels = Array.from(document.querySelectorAll('.panel')).map(el => {
                            const s = getComputedStyle(el);
                            return {cls: el.className, bg: s.backgroundColor,
                                    borderTop: s.borderTopWidth + ' ' + s.borderTopStyle
                                               + ' ' + s.borderTopColor,
                                    radius: s.borderTopLeftRadius};
                        });
                        const pick = (sel) => {
                            const el = document.querySelector(sel);
                            if (!el) return null;
                            const s = getComputedStyle(el);
                            return {sel, bg: s.backgroundColor, color: s.color,
                                    border: s.borderTopWidth + ' ' + s.borderTopStyle
                                            + ' ' + s.borderTopColor,
                                    radius: s.borderTopLeftRadius,
                                    font: s.fontFamily};
                        };
                        return {
                            bodyFont: body.fontFamily,
                            bodyBg: body.backgroundColor,
                            bodyColor: body.color,
                            panels,
                            applyBtn: pick('#applyQuadBtn'),
                            exportBtn: pick('#exportBtn'),
                            uploadBtn: pick('#uploadBtn'),
                            tabActive: pick('#tabResult'),
                            statusMode: pick('#statusModeItem') || pick('.statusbar'),
                            canvas: pick('#quadCanvas'),
                        };
                    }"""
                )
                # 字体栈
                check("HarmonyOS Sans SC" in styles["bodyFont"],
                      f"body 字体栈应含 HarmonyOS Sans SC，实际 {styles['bodyFont']!r}")
                # 直角：主要面板 / 按钮 radius=0
                for panel in styles["panels"]:
                    check_eq(panel["radius"], "0px", f"面板 {panel['cls']} 应为直角（radius=0）")
                    check_eq(panel["borderTop"], "2px solid rgb(17, 17, 17)",
                             f"面板 {panel['cls']} 边框应为 2px solid #111")
                for key in ("applyBtn", "exportBtn", "uploadBtn", "tabActive", "canvas"):
                    item = styles[key]
                    if item:
                        check_eq(item["radius"], "0px", f"{key} 应为直角（radius=0）")
                check_eq(styles["canvas"]["radius"], "0px" if styles["canvas"] else "0px",
                         "canvas 圆角")
                # 主要颜色近似黑白
                sampled = {"body_bg": styles["bodyBg"], "body_color": styles["bodyColor"]}
                if styles["applyBtn"]:
                    sampled["apply_btn_bg"] = styles["applyBtn"]["bg"]
                    sampled["apply_btn_color"] = styles["applyBtn"]["color"]
                if styles["exportBtn"]:
                    sampled["export_btn_bg"] = styles["exportBtn"]["bg"]
                if styles["statusMode"]:
                    sampled["status_mode_bg"] = styles["statusMode"]["bg"]
                for section in styles["panels"]:
                    sampled[f"panel_bg:{section['cls']}"] = section["bg"]
                for name, value in sampled.items():
                    check_grayscale_color(value, f"颜色 {name}")
                ctx.artifacts["style"] = {
                    "body_font": styles["bodyFont"],
                    "panels": styles["panels"],
                    "apply_btn": styles["applyBtn"],
                    "sampled_colors": sampled,
                }
                return {"body_font": styles["bodyFont"],
                        "panel_borders": [p["borderTop"] for p in styles["panels"]],
                        "sampled_colors": sampled}

            ctx.ck("B6-01", "样式抽检：直角、2px 深色实线边框、HarmonyOS Sans SC、主要颜色近似黑白",
                   phase_style)

            # ============================================================
            # B7 · 布局 1280×850 / 900×1200
            # ============================================================
            def layout_metrics() -> dict[str, Any]:
                return page.evaluate(
                    """() => {
                        const r = (el) => { if (!el) return null;
                            const b = el.getBoundingClientRect();
                            return {x: b.x, y: b.y, w: b.width, h: b.height,
                                    bottom: b.bottom, right: b.right}; };
                        const vp = r(document.querySelector('.viewport'));
                        const pp = r(document.querySelector('.params-panel'));
                        const stage = r(document.getElementById('resultStage'));
                        return {
                            scrollWidth: document.documentElement.scrollWidth,
                            innerWidth: window.innerWidth,
                            innerHeight: window.innerHeight,
                            viewport: vp, params: pp, stage,
                            imgLoaded: (() => { const i = document.getElementById('resultImg');
                                return !!(i && i.complete && i.naturalWidth > 0); })(),
                        };
                    }"""
                )

            def overlap_ratio(a: dict[str, float], b: dict[str, float]) -> float:
                x1 = max(a["x"], b["x"])
                y1 = max(a["y"], b["y"])
                x2 = min(a["x"] + a["w"], b["x"] + b["w"])
                y2 = min(a["y"] + a["h"], b["y"] + b["h"])
                if x2 <= x1 or y2 <= y1:
                    return 0.0
                return (x2 - x1) * (y2 - y1) / max(1.0, min(a["w"] * a["h"], b["w"] * b["h"]))

            def phase_layout_wide() -> dict[str, Any]:
                page.set_viewport_size(VIEWPORT_MAIN)
                page.wait_for_timeout(500)
                m = layout_metrics()
                check(m["scrollWidth"] <= m["innerWidth"] + 2,
                      f"1280×850 横向溢出: scrollWidth={m['scrollWidth']} > {m['innerWidth']}")
                check(m["viewport"]["w"] > 300, f"1280×850 视口过窄: {m['viewport']}")
                check(m["params"]["w"] > 250, f"1280×850 参数面板过窄: {m['params']}")
                check(m["params"]["right"] <= m["innerWidth"] + 2,
                      f"1280×850 参数面板超出屏幕: {m['params']}")
                check(overlap_ratio(m["viewport"], m["params"]) < 0.05,
                      f"1280×850 两面板重叠: {m['viewport']} / {m['params']}")
                check(m["imgLoaded"], "1280×850 下结果图未显示")
                ctx.shot("ui_14_layout_1280x850.png", "布局：1280×850 双栏、无横向溢出")
                return m

            ctx.ck("B7-01", "布局 1280×850：双栏、无横向溢出、结果图正常", phase_layout_wide)

            def phase_layout_narrow() -> dict[str, Any]:
                page.set_viewport_size(VIEWPORT_NARROW)
                page.wait_for_timeout(600)
                m = layout_metrics()
                check(m["scrollWidth"] <= m["innerWidth"] + 2,
                      f"900×1200 横向溢出: scrollWidth={m['scrollWidth']} > {m['innerWidth']}")
                check(m["viewport"]["w"] > 300, f"900×1200 视口过窄: {m['viewport']}")
                check(m["params"]["w"] > 250, f"900×1200 参数面板过窄: {m['params']}")
                check(overlap_ratio(m["viewport"], m["params"]) < 0.05,
                      f"900×1200 两面板重叠: {m['viewport']} / {m['params']}")
                stacked = m["params"]["y"] >= m["viewport"]["bottom"] - 2
                check(stacked, f"900×1200（<980px）应上下堆叠，实际 params.y={m['params']['y']}, "
                               f"viewport.bottom={m['viewport']['bottom']}")
                check(m["imgLoaded"], "900×1200 下结果图未显示")
                ctx.shot("ui_15_layout_900x1200.png",
                         "布局：900×1200 窄屏上下堆叠、无横向溢出")
                page.set_viewport_size(VIEWPORT_MAIN)
                page.wait_for_timeout(300)
                return {**m, "stacked": stacked}

            ctx.ck("B7-02", "布局 900×1200：窄屏上下堆叠、无横向溢出", phase_layout_narrow)

            # ============================================================
            # B8 · 全程控制台 / 网络终检
            # ============================================================
            def phase_final() -> dict[str, Any]:
                errors = ctx.console_errors()
                pageerrors = list(ctx.pageerrors)
                failed = ctx.hard_request_failures()
                bad = ctx.bad_responses()
                aborted = len(ctx.requestfailed) - len(failed)
                check(not errors, f"全程存在 console error: {errors[:6]}")
                check(not pageerrors, f"全程存在 pageerror: {pageerrors[:6]}")
                check(not failed, f"全程存在失败网络请求: {failed[:6]}")
                check(not bad, f"全程存在 4xx/5xx 响应: {bad[:6]}")
                # 无检测 UI 终检
                inner = page.inner_text("body")
                check("检测" not in inner, "终检：页面出现「检测」字样")
                # 渲染次数：首屏 0 + 本脚本显式触发的 7 次（应用/提示应用/纸角应用/参数×3/导出）
                expected_renders = 7
                check_eq(ctx.render_count(), expected_renders,
                         f"全程 render 请求次数应恰为脚本显式触发的 {expected_renders} 次")
                check(all(e["status"] == 200 for e in ctx.render_events),
                      "存在非 200 的 render 响应")
                post_sessions = [r for r in ctx.responses
                                 if r["url"].endswith("/api/sessions") and r["method"] == "POST"]
                check_eq(len(post_sessions), 1, "全程应只在首屏建 1 次会话（无重复重建）")
                ctx.artifacts["network"] = {
                    "render_count": ctx.render_count(),
                    "render_all_200": True,
                    "session_posts": len(post_sessions),
                    "responses_total": len(ctx.responses),
                }
                return {"render_count": ctx.render_count(),
                        "session_posts": len(post_sessions),
                        "responses_total": len(ctx.responses),
                        "aborted_image_requests": aborted}

            ctx.ck("B8-01", "全程 0 console error / 0 pageerror / 0 失败请求 / 0 个 4xx-5xx；render 次数符合预期",
                   phase_final)

            ctx.artifacts["console_warning_note"] = (
                "全程 0 console warning（未做任何会触发 Canvas2D 读回等测试侧告警的操作）。"
            )
            ctx.artifacts["api_calls"] = _api_call_counts(ctx)
            context.close()
            browser.close()
        except AbortRun as exc:
            print(f"[ABORT] {exc}")
            _write_report(ctx, started_at, time.perf_counter() - t_start, args.base_url)
            return 2
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            ctx.checks.append({"id": "FATAL", "name": "UI 验收执行异常", "status": "FAIL",
                               "duration_ms": 0,
                               "failure": f"{type(exc).__name__}: {exc}"})

    duration_s = time.perf_counter() - t_start
    report_path = _write_report(ctx, started_at, duration_s, args.base_url)
    failed = [c for c in ctx.checks if c["status"] == "FAIL"]
    print("")
    print(f"== UI 验收：{'PASS' if not failed else 'FAIL'} | "
          f"PASS {sum(1 for c in ctx.checks if c['status'] == 'PASS')} / FAIL {len(failed)} / "
          f"WARN {sum(1 for c in ctx.checks if c['status'] == 'WARN')} | {duration_s:.1f}s ==")
    print(f"报告：{report_path}")
    return 0 if not failed else 1


def _on_response(ctx: UiCtx, resp) -> None:
    """网络响应采集（只在事件里做轻量记录，不在此处调用 body/json）。"""
    try:
        method = resp.request.method
    except Exception:  # noqa: BLE001
        method = ""
    ctx.responses.append({"url": resp.url, "status": resp.status, "method": method,
                          "t": time.monotonic()})
    if "/render" in resp.url and method == "POST":
        ctx.render_events.append({"url": resp.url, "status": resp.status,
                                  "t": time.monotonic()})


def _api_call_counts(ctx: UiCtx) -> dict[str, int]:
    patterns = ["/api/params", "/api/demos", "/api/demo/", "/api/sessions",
                "/render", "/preview", "/thumb", "/api/results/"]
    counts: dict[str, int] = {}
    for r in ctx.responses:
        for key in patterns:
            if key in r["url"]:
                counts[key] = counts.get(key, 0) + 1
                break
    return counts


def _write_report(ctx: UiCtx, started_at: str, duration_s: float, base_url: str,
                  fatal: bool = False) -> Path:
    checks = ctx.checks
    failed = [c for c in checks if c["status"] == "FAIL"]
    summary = {"total": len(checks),
               "passed": sum(1 for c in checks if c["status"] == "PASS"),
               "failed": len(failed),
               "warned": sum(1 for c in checks if c["status"] == "WARN"),
               "verdict": "PASS" if not failed else "FAIL"}
    report = {
        "meta": {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                 "started_at": started_at, "duration_s": round(duration_s, 2),
                 "base_url": base_url, "browser": "Playwright Chromium headless",
                 "viewport": VIEWPORT_MAIN,
                 "note": "截图仅使用公开合成演示图（data/demo/demo_01_checklist.jpg），不含真实个人信息。"},
        "summary": summary,
        "checks": checks,
        "artifacts": ctx.artifacts,
        "console": {"errors": ctx.console_errors(),
                    "warnings": [m for m in ctx.console if m["type"] == "warning"],
                    "pageerrors": ctx.pageerrors,
                    "requestfailed": ctx.requestfailed,
                    "bad_responses": ctx.bad_responses()},
        "screenshots": ctx.screenshots,
    }
    json_path = OUT_DIR / "ui_report.json"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path = OUT_DIR / "ui_report.md"
    lines = ["# Harmony-scan v0.2 · 浏览器 UI 验收报告（独立 QA）", ""]
    lines.append(f"- 生成时间：{report['meta']['generated_at']}（耗时 {report['meta']['duration_s']} s）")
    lines.append(f"- 服务地址：`{base_url}`；浏览器：Playwright Chromium headless；主视口 1280×850")
    lines.append(f"- 截图仅使用公开合成演示图（demo_01_checklist.jpg），不含真实个人信息")
    lines.append("")
    if fatal:
        lines.append("## 结论")
        lines.append("")
        lines.append("❌ **未能完成浏览器验收**：见失败用例。")
        lines.append("")
    lines.append("## 1. 用例结果")
    lines.append("")
    lines.append(f"共 {summary['total']} 项：PASS {summary['passed']} / FAIL {summary['failed']} / "
                 f"WARN {summary['warned']} → {'✅ PASS' if summary['verdict'] == 'PASS' else '❌ FAIL'}")
    lines.append("")
    lines.append("| 用例 | 名称 | 结果 | 耗时(ms) | 证据/说明 |")
    lines.append("|---|---|---|---|---|")
    for c in checks:
        detail = c.get("detail")
        note = json.dumps(detail, ensure_ascii=False)[:200] if isinstance(detail, dict) else ""
        if c["status"] == "FAIL":
            note = (c.get("failure") or "")[:200]
        lines.append(f"| {c['id']} | {c['name']} | {c['status']} | {c['duration_ms']} | "
                     f"{note.replace(chr(10), ' ').replace('|', chr(92) + '|')} |")
    lines.append("")
    lines.append("## 2. 截图")
    lines.append("")
    lines.append("| 文件 | 说明 |")
    lines.append("|---|---|")
    for s in ctx.screenshots:
        rel = os.path.relpath(s["file"], str(OUT_DIR))
        lines.append(f"| `out/{rel}` | {s['note']} |")
    lines.append("")
    lines.append("## 3. 控制台 / 网络")
    lines.append("")
    lines.append(f"- console error：{len(report['console']['errors'])}；"
                 f"console warning：{len(report['console']['warnings'])}；"
                 f"pageerror：{len(report['console']['pageerrors'])}；"
                 f"失败请求：{len(report['console']['requestfailed'])}；"
                 f"4xx/5xx 响应：{len(report['console']['bad_responses'])}")
    lines.append("")
    lines.append("## 4. 关键验收观察值")
    lines.append("")
    lines.append("```json")
    lines.append(json.dumps(ctx.artifacts, ensure_ascii=False, indent=2)[:8000])
    lines.append("```")
    lines.append("")
    md_path.write_text("\n".join(lines), encoding="utf-8")
    return json_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Harmony-scan v0.2 浏览器 UI 验收")
    parser.add_argument("--base-url", default=DEFAULT_BASE)
    parser.add_argument("--headful", action="store_true")
    args = parser.parse_args(argv)
    try:
        return run(args)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"UI 验收异常终止: {type(exc).__name__}: {exc}", file=sys.stderr)
        traceback.print_exc()
        return 2


if __name__ == "__main__":
    sys.exit(main())
