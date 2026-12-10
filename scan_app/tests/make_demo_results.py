#!/usr/bin/env python3
"""Harmony-scan v0.2 · 生成演示产物（供 Lead 展示 / 人工肉眼复核）。

**只使用公开合成演示图**（``scan_app/data/demo/demo_01..04``，不含真实个人信息），
绝不读取/渲染 ``scan_app/data/demo_private/`` 中的真实文档。

对每张公开图生成：
- 预览图（preview=true，长边 1400）
- 全分辨率图（preview=false，长边 2600）
- 四种输出模式样例（color / gray / bw_otsu / bw_adaptive，预览尺度）

四角来源（v0.2 核心流程是"用户手动标定四角"）：QA 用离线夹具
``demo_fixtures.paper_quad()`` 从公开合成图中估计纸张四角，模拟用户拖拽结果
（仅测试产物生成用，不进入产品实现）；默认参数 = /api/params 默认值。
方向：默认 rotation=auto；若 auto 在合成图（含桌面背景）上误判，则记录
``auto_rotation`` 并用显式 ``rotation`` 纠正为文字正立方向（manifest 中如实记录）。

产物目录：``scan_app/out/demo_results/``（命名清晰）+ ``manifest.json``（含 sha256）。
用法::

    python3 scan_app/tests/make_demo_results.py
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

from PIL import Image

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
import e2e_api as api          # noqa: E402  复用 HTTP/断言工具（只读接口，无副作用）
import demo_fixtures as fx     # noqa: E402  只读公开合成图的测试夹具

APP_DIR = SCRIPT_DIR.parent
OUT_DIR = APP_DIR / "out"
DEMO_OUT = OUT_DIR / "demo_results"
DEFAULT_BASE = os.environ.get("SCAN_BASE_URL", "http://127.0.0.1:8760")

MODES = [
    ("color", "jpeg", "jpg"),
    ("gray", "jpeg", "jpg"),
    ("bw_otsu", "png", "png"),
    ("bw_adaptive", "png", "png"),
]

#: 公开合成图"文字正立"的期望方向（由文件/label 语义确定：demo_04 为侧放 90° 的证明）
EXPECTED_UPRIGHT = {
    "demo_01_checklist.jpg": 0,
    "demo_02_leave_form.jpg": 0,
    "demo_03_receipt.jpg": 0,
    "demo_04_certificate_side.jpg": 270,
}


def save_result(ctx: api.Ctx, url: str, path: Path, what: str) -> dict:
    resp = ctx.get(url)
    api.check_status(resp, 200, f"{what} GET {url}")
    data = resp.body
    path.write_bytes(data)
    im = api.decode_image(data, what)
    return {
        "file": str(path),
        "relative": os.path.relpath(path, str(OUT_DIR)),
        "bytes": len(data),
        "width": im.size[0],
        "height": im.size[1],
        "format": im.format,
        "sha256": hashlib.sha256(data).hexdigest()[:16],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成 Harmony-scan v0.2 演示产物（只用公开合成图）")
    parser.add_argument("--base-url", default=DEFAULT_BASE)
    parser.add_argument("--out", default=str(DEMO_OUT))
    args = parser.parse_args(argv)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    ctx = api.Ctx(args.base_url)
    started_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    t_start = time.perf_counter()
    try:
        health = ctx.get_json("/api/health", "GET /api/health")
    except (api.TransportError, api.CheckError) as exc:
        print(f"服务不可用: {exc}", file=sys.stderr)
        return 2
    api.check_eq(health.get("version"), "0.2.0", "health.version")

    public_paths = fx.public_demo_paths()
    public_names = [p.name for p in public_paths]
    private_names = [p.name for p in fx.private_demo_paths()]
    for name in public_names:
        api.check(name not in private_names, f"公开演示图不应出现在私有目录: {name}")
    api.check_eq(len(public_names), 4, "公开合成演示图数量应为 4")

    demos = ctx.demos_list()
    demo_map = {d["name"]: d for d in demos}
    for name in public_names:
        api.check(name in demo_map, f"/api/demos 缺少公开演示图 {name}")
        api.check_eq(demo_map[name].get("private"), False, f"{name} private 应为 false")

    manifest: dict = {
        "generated_at": started_at,
        "base_url": args.base_url,
        "health": health,
        "version_contract": "API.md v0.2",
        "source_policy": "仅使用公开合成演示图 scan_app/data/demo/（无真实个人信息）；"
                         "未读取 data/demo_private/。",
        "quad_policy": "v0.2 为手动四角流程：四角由 QA 离线夹具 demo_fixtures.paper_quad() "
                       "从公开合成图估计纸张四角（模拟用户拖拽），不使用任何产品侧检测代码；"
                       "其余参数均为 /api/params 默认值。",
        "rotation_policy": "默认 rotation=auto；若 auto 在该合成图上误判，则改用显式 rotation "
                           "使文字正立，并在每个 demo 的 auto_rotation/rotation_used 中如实记录。",
        "public_demos": public_names,
        "private_demos_not_used": private_names,
        "demos": [],
    }
    for path, name in zip(public_paths, public_names):
        stem = Path(name).stem
        meta = demo_map[name]
        print(f"\n== {name}（{meta.get('label')}）==")
        sess = ctx.demo_session(name)
        sid = sess["id"]
        quad = fx.paper_quad(path)
        # 1) 先探测 rotation=auto 的实际结果
        probe = api.parse_json(
            ctx.post_json(f"/api/sessions/{sid}/render",
                          {"quad": quad, "preview": True}),
            f"[{name}] rotation 探测")
        auto_rotation = int(probe["rotation_applied"])
        expected = EXPECTED_UPRIGHT.get(name, 0)
        rotation_used = expected if auto_rotation != expected else "auto"
        rotation_note = ("auto 与期望一致" if auto_rotation == expected
                         else f"auto 误判为 {auto_rotation}°，已显式指定 rotation={expected} 纠正")
        print(f"  纸张四角: {[[int(v) for v in p] for p in quad]}")
        print(f"  rotation: auto={auto_rotation}° expected={expected}° → used={rotation_used}（{rotation_note}）")
        body_base = {"quad": quad, "rotation": rotation_used}

        # 2) 预览
        rnd = api.parse_json(
            ctx.post_json(f"/api/sessions/{sid}/render",
                          {**body_base, "preview": True, "include_raw": False}),
            f"[{name}] render preview")
        pv = save_result(ctx, rnd["result_url"],
                         out_dir / f"{stem}_preview_{max(rnd['width'], rnd['height'])}.{'png' if rnd['format'] == 'png' else 'jpg'}",
                         f"[{name}] preview")
        pv["render"] = {k: rnd.get(k) for k in
                        ("result_id", "format", "width", "height", "preview",
                         "rotation_applied", "output_mode", "timings")}
        print(f"  预览: {pv['width']}x{pv['height']} {pv['format']} "
              f"{rnd['timings']['total_ms']:.1f}ms → {pv['relative']}")

        # 3) 全分辨率导出
        exp = api.parse_json(
            ctx.post_json(f"/api/sessions/{sid}/render",
                          {**body_base, "preview": False, "include_raw": False}),
            f"[{name}] render export")
        full = save_result(ctx, exp["result_url"],
                           out_dir / f"{stem}_full_{max(exp['width'], exp['height'])}.{'png' if exp['format'] == 'png' else 'jpg'}",
                           f"[{name}] export")
        full["render"] = {k: exp.get(k) for k in
                          ("result_id", "format", "width", "height", "preview",
                           "rotation_applied", "output_mode", "timings")}
        print(f"  全分辨率: {full['width']}x{full['height']} {full['format']} "
              f"{exp['timings']['total_ms']:.1f}ms → {full['relative']}")

        # 4) 四种输出模式样例（同一四角/方向，保证构图一致）
        modes: dict[str, dict] = {}
        for mode, exp_fmt, ext in MODES:
            data = api.parse_json(
                ctx.post_json(f"/api/sessions/{sid}/render",
                              {**body_base, "preview": True, "output_mode": mode}),
                f"[{name}] render mode={mode}")
            api.check_eq(data.get("format"), exp_fmt, f"[{name}] mode={mode} format")
            info = save_result(ctx, data["result_url"],
                               out_dir / f"{stem}_mode_{mode}.{ext}",
                               f"[{name}] mode={mode}")
            info["render"] = {k: data.get(k) for k in
                              ("result_id", "format", "width", "height",
                               "rotation_applied", "output_mode", "timings")}
            im = Image.open(out_dir / f"{stem}_mode_{mode}.{ext}")
            if mode.startswith("bw_"):
                info["near_bw_ratio"] = round(api.near_black_white_ratio(im), 4)
            modes[mode] = info
            print(f"  模式 {mode:12s}: {info['width']}x{info['height']} {info['format']} "
                  f"{data['timings']['total_ms']:.1f}ms → {info['relative']}")
        manifest["demos"].append({
            "name": name,
            "label": meta.get("label"),
            "note": meta.get("note"),
            "input_dims": [sess["width"], sess["height"]],
            "default_quad": sess["default_quad"],
            "paper_quad": [[int(round(float(v))) for v in p] for p in quad],
            "auto_rotation": auto_rotation,
            "expected_upright_rotation": expected,
            "rotation_used": rotation_used,
            "rotation_note": rotation_note,
            "files": {"preview": pv, "full": full, "modes": modes},
        })

    duration = time.perf_counter() - t_start
    manifest["duration_s"] = round(duration, 2)
    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                             encoding="utf-8")
    print(f"\n== 完成：{len(manifest['demos'])} 张公开合成演示图 · {duration:.1f}s ==")
    print(f"产物目录：{out_dir}")
    print(f"清单：{manifest_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
