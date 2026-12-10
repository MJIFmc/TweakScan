#!/usr/bin/env python3
"""Harmony-scan v0.2 · 环境/启动与文档一致性验收（task-6 的 D 部分）。

验收内容：
1. ``scan_app/run.sh`` 在**非冲突端口**（默认 8761）冷启动成功：curl /api/health
   （version=0.2.0、demos=8）、静态首页/演示图接口可用；启动日志无异常；
   随后只停掉该测试进程，8760 常驻服务不受影响；
2. ``requirements.txt`` 与实际安装环境一致：依赖名称/版本满足约束、可 import、
   不包含任何深度学习依赖；
3. ``README.md`` / ``API.md`` 与实际实现一致（v0.2 文案：无自动检测、手动四角、
   3 组 23 项、公开/私有演示图、停止命令等），并检查 ``.gitignore`` 隐私条目。

产物：``scan_app/out/env_check.json`` + ``scan_app/out/runsh_<port>.log``。
只读检查；不修改实现文件、不执行任何写 git 操作。

用法::
    python3 scan_app/tests/check_env.py
    python3 scan_app/tests/check_env.py --base-url http://127.0.0.1:8760 --port 8761
"""

from __future__ import annotations

import argparse
import importlib
import importlib.metadata
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
APP_DIR = SCRIPT_DIR.parent
REPO_DIR = APP_DIR.parent
OUT_DIR = APP_DIR / "out"
DEFAULT_BASE = os.environ.get("SCAN_BASE_URL", "http://127.0.0.1:8760")
FORBIDDEN_DL = ["torch", "tensorflow", "onnx", "keras", "paddle", "mxnet", "ultralytics"]
EXPECTED_VERSION = "0.2.0"


class CheckError(AssertionError):
    pass


def check(cond: Any, message: str) -> None:
    if not cond:
        raise CheckError(message)


def http_get_json(url: str, timeout: float = 5.0) -> tuple[int, Any]:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 本机
            body = resp.read()
            try:
                return resp.status, json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return resp.status, body
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def http_get(url: str, timeout: float = 5.0) -> tuple[int, bytes]:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 本机
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def find_free_port(start: int) -> int:
    for port in range(start, start + 50):
        if not port_open("127.0.0.1", port):
            return port
    raise RuntimeError(f"{start} 起 50 个端口都被占用，找不到空闲端口")


def urlsplit_port(url: str) -> int:
    from urllib.parse import urlsplit

    return urlsplit(url).port or 80


def _parse_version(text: str) -> tuple:
    nums = re.findall(r"\d+", text)
    return tuple(int(n) for n in nums[:4])


def _cmp_versions(a: str, b: str) -> int:
    va, vb = _parse_version(a), _parse_version(b)
    n = max(len(va), len(vb))
    va = va + (0,) * (n - len(va))
    vb = vb + (0,) * (n - len(vb))
    return (va > vb) - (va < vb)


def version_satisfies(installed: str, spec: str) -> tuple[bool, str]:
    for clause in [c.strip() for c in spec.split(",") if c.strip()]:
        m = re.match(r"^(>=|<=|==|~=|>|<)\s*([0-9][0-9A-Za-z.\-]*)", clause)
        if not m:
            return False, f"无法解析版本约束: {clause!r}"
        op, want = m.group(1), m.group(2)
        cmp = _cmp_versions(installed, want)
        if op == "==" and cmp != 0:
            return False, f"需要 =={want}，实际 {installed}"
        if op == ">=" and cmp < 0:
            return False, f"需要 >={want}，实际 {installed}"
        if op == "<=" and cmp > 0:
            return False, f"需要 <={want}，实际 {installed}"
        if op == ">" and cmp <= 0:
            return False, f"需要 >{want}，实际 {installed}"
        if op == "<" and cmp >= 0:
            return False, f"需要 <{want}，实际 {installed}"
        if op == "~=" and not installed.startswith(want.rsplit(".", 1)[0]):
            return False, f"需要 ~={want}，实际 {installed}"
    return True, "ok"


def read_requirements(path: Path) -> list[dict[str, str]]:
    reqs: list[dict[str, str]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        m = re.match(r"^([A-Za-z0-9_.\-]+)\s*(.*)$", line)
        check(m is not None, f"无法解析 requirements 行: {raw!r}")
        reqs.append({"name": m.group(1), "spec": m.group(2).strip(), "raw": raw.strip()})
    return reqs


def process_cmdlines() -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for pid_dir in Path("/proc").iterdir():
        if not pid_dir.name.isdigit():
            continue
        try:
            raw = (pid_dir / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        out.append((int(pid_dir.name), raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip()))
    return out


# ---------------------------------------------------------------------------
# D1 · run.sh 非冲突端口冷启动
# ---------------------------------------------------------------------------


def step_runsh(base_url: str, preferred_port: int) -> dict[str, Any]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    evidence: dict[str, Any] = {}
    st, health_before = http_get_json(base_url + "/api/health", timeout=10)
    check(st == 200 and isinstance(health_before, dict) and health_before.get("ok") is True,
          f"前置：8760 常驻服务 health 异常: {st} {str(health_before)[:200]}")
    check(health_before.get("version") == EXPECTED_VERSION,
          f"前置：8760 常驻服务应为 v{EXPECTED_VERSION}，实际 {health_before.get('version')}")
    evidence["base_health_before"] = health_before

    port = find_free_port(preferred_port)
    check(port != urlsplit_port(base_url), f"测试端口 {port} 与常驻服务端口冲突")
    evidence["test_port"] = port
    runsh = APP_DIR / "run.sh"
    check(runsh.is_file(), f"run.sh 不存在: {runsh}")
    check(os.access(runsh, os.X_OK), "run.sh 没有可执行权限")
    evidence["runsh_executable"] = True

    log_path = OUT_DIR / f"runsh_{port}.log"
    env = dict(os.environ)
    env["PORT"] = str(port)
    log_file = log_path.open("w", encoding="utf-8")
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        ["bash", str(runsh)], cwd=str(APP_DIR), env=env,
        stdout=log_file, stderr=subprocess.STDOUT,
        preexec_fn=os.setsid,  # 独立进程组，便于精确停止（不误伤 8760）
    )
    evidence["pid"] = proc.pid
    evidence["log"] = str(log_path)
    started = False
    health = None
    try:
        deadline = time.time() + 45
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            try:
                st, data = http_get_json(f"http://127.0.0.1:{port}/api/health", timeout=2)
                if st == 200 and isinstance(data, dict) and data.get("ok") is True:
                    health, started = data, True
                    break
            except (urllib.error.URLError, ConnectionError, OSError):
                pass
            time.sleep(0.4)
        boot_ms = (time.perf_counter() - t0) * 1000.0
        evidence["boot_ms"] = round(boot_ms, 1)
        evidence["health"] = health
        check(started, f"run.sh 冷启动 45s 内 /api/health 未就绪；日志：{log_path}")
        check_eq(health.get("version"), EXPECTED_VERSION, "新实例 health.version")
        local_count = len([p for d in (APP_DIR / "data" / "demo",
                                       APP_DIR / "data" / "demo_private")
                           if d.is_dir() for p in d.iterdir()
                           if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}])
        check_eq(health.get("demos"), local_count,
                 "新实例 health.demos 应等于本地公开+私有演示图数量")
        st_root, html = http_get(f"http://127.0.0.1:{port}/", timeout=10)
        check(st_root == 200 and "匠准扫描".encode("utf-8") in html,
              f"新实例静态首页异常: status={st_root}, bytes={len(html)}")
        st_demos, demos = http_get_json(f"http://127.0.0.1:{port}/api/demos", timeout=10)
        check(st_demos == 200 and isinstance(demos, dict) and len(demos.get("demos", [])) == local_count,
              f"新实例 /api/demos 异常: {st_demos} {str(demos)[:200]}")
        evidence["static_ok"] = True
        evidence["demos"] = len(demos.get("demos", []))
    finally:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            proc.wait(timeout=10)
        log_file.close()
    stopped = False
    for _ in range(30):
        if not port_open("127.0.0.1", port):
            stopped = True
            break
        time.sleep(0.2)
    evidence["stopped"] = stopped
    check(stopped, f"测试实例停止后端口 {port} 仍可连接")
    st, health_after = http_get_json(base_url + "/api/health", timeout=10)
    check(st == 200 and isinstance(health_after, dict) and health_after.get("ok") is True,
          f"测试实例停止后 8760 常驻服务不健康: {st}")
    evidence["base_health_after"] = health_after
    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    bad_tokens = ["Traceback", "Address already in use", "缺少依赖",
                  "ModuleNotFoundError", "ImportError"]
    found = [t for t in bad_tokens if t in log_text]
    check(not found, f"run.sh 启动日志疑似异常（出现 {found}）；见 {log_path}")
    evidence["log_tail"] = log_text.strip().splitlines()[-6:]
    return evidence


def check_eq(actual: Any, expected: Any, what: str) -> None:
    if actual != expected:
        raise CheckError(f"{what}: 期望 {expected!r}，实际 {actual!r}")


# ---------------------------------------------------------------------------
# D2 · requirements 一致性
# ---------------------------------------------------------------------------


def step_requirements() -> dict[str, Any]:
    req_path = APP_DIR / "requirements.txt"
    check(req_path.is_file(), f"requirements.txt 不存在: {req_path}")
    reqs = read_requirements(req_path)
    evidence: dict[str, Any] = {"file": str(req_path), "requirements": [], "issues": []}
    check(len(reqs) >= 3, f"requirements.txt 条目过少: {len(reqs)}")
    names = [r["name"].lower() for r in reqs]
    for bad in FORBIDDEN_DL:
        check(not any(bad in name for name in names),
              f"requirements.txt 出现深度学习依赖 {bad}（契约 §10 禁止）")
    for req in reqs:
        name = req["name"]
        try:
            installed = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            raise CheckError(f"requirements 中的 {name} 未安装") from None
        ok, reason = version_satisfies(installed, req["spec"]) if req["spec"] else (True, "ok")
        check(ok, f"{name}: {reason}")
        evidence["requirements"].append({"name": name, "spec": req["spec"],
                                         "installed": installed, "satisfied": True})
    module_map = {"opencv-python-headless": "cv2", "flask": "flask",
                  "numpy": "numpy", "pillow": "PIL"}
    imports: dict[str, str] = {}
    for name in names:
        mod = module_map.get(name, name.replace("-", "_"))
        try:
            importlib.import_module(mod)
            imports[name] = "import-ok"
        except Exception as exc:  # noqa: BLE001
            raise CheckError(f"依赖 {name} 可安装但 import 失败: {exc}") from exc
    evidence["imports"] = imports
    hits: list[str] = []
    for py in (APP_DIR / "server").rglob("*.py"):
        text = py.read_text(encoding="utf-8", errors="replace")
        for bad in FORBIDDEN_DL:
            if re.search(rf"^\s*(?:import|from)\s+{bad}\b", text, re.M):
                hits.append(f"{py.name}: {bad}")
    check(not hits, f"服务端源码出现深度学习框架 import: {hits}")
    evidence["dl_imports"] = hits
    return evidence


# ---------------------------------------------------------------------------
# D3 · README / API.md / .gitignore 一致性（v0.2）
# ---------------------------------------------------------------------------


def git_readonly(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(REPO_DIR), *args],
                          capture_output=True, text=True, timeout=30)


def step_docs() -> dict[str, Any]:
    readme_path = APP_DIR / "README.md"
    api_path = APP_DIR / "API.md"
    check(readme_path.is_file(), f"README 不存在: {readme_path}")
    check(api_path.is_file(), f"API.md 不存在: {api_path}")
    readme = readme_path.read_text(encoding="utf-8")
    api = api_path.read_text(encoding="utf-8")
    app_py = (APP_DIR / "server" / "app.py").read_text(encoding="utf-8")
    runsh = (APP_DIR / "run.sh").read_text(encoding="utf-8")
    evidence: dict[str, Any] = {"readme": str(readme_path), "api_md": str(api_path),
                                "checks": [], "issues": []}

    def add(name: str, ok: bool, detail: str) -> None:
        evidence["checks"].append({"name": name, "status": "PASS" if ok else "FAIL",
                                   "detail": detail})
        if not ok:
            evidence["issues"].append({"name": name, "detail": detail})

    # v0.2 版本/流程文案
    add("README/API.md 均标注 v0.2",
        "v0.2" in readme and "v0.2" in api and "0.2.0" in api,
        "README 标题 v0.2、API.md 标题/版本 0.2.0")
    add("README 描述「手动四角 / 无自动检测」流程",
        "手动标定四角" in readme and "不提供自动边界检测" in readme,
        "README：手动标定四角 → 透视校正；已知限制写明不提供自动边界检测")
    add("API.md 声明移除 detect 端点与检测参数",
        "移除" in api and "/detect" in api and "23 项" in api,
        "API.md §1/§7/§11：v0.2 移除 detect、参数 23 项")
    # 默认端口 / 启动脚本
    add("默认端口 8760（README / app.py / run.sh 一致）",
        "8760" in readme and 'os.environ.get("PORT", "8760")' in app_py and "8760" in runsh,
        "README 提到 8760；app.py 默认 PORT=8760；run.sh 默认 PORT=8760")
    add("run.sh 可执行 + bash 语法正确",
        os.access(APP_DIR / "run.sh", os.X_OK)
        and subprocess.run(["bash", "-n", str(APP_DIR / "run.sh")],
                           capture_output=True).returncode == 0,
        "bash -n scan_app/run.sh 通过")
    add("安装命令引用 scan_app/requirements.txt 且文件存在",
        "scan_app/requirements.txt" in readme
        and (REPO_DIR / "scan_app" / "requirements.txt").is_file(),
        "README 安装命令 -r scan_app/requirements.txt；文件存在")
    add("无 venv（README 声称系统 python3）", not (APP_DIR / ".venv").exists(),
        "scan_app/ 下不存在 .venv")
    # README 停止命令是否真能匹配当前进程命令行（v0.2 应为 "server/app.py"）
    m = re.search(r'pkill\s+-f\s+"([^"]+)"', readme)
    if m:
        pattern = m.group(1)
        candidates = [(pid, cmd) for pid, cmd in process_cmdlines()
                      if "server/app.py" in cmd and "python" in cmd]
        matches = [(pid, cmd) for pid, cmd in candidates
                   if re.search(re.escape(pattern), cmd)]
        add("README 停止命令可匹配实际启动进程", bool(matches),
            f"README: pkill -f \"{pattern}\"；实际进程: {[c for _, c in candidates][:2]}；"
            f"匹配数={len(matches)}")
    else:
        add("README 停止命令可匹配实际启动进程", False, "README 中找不到 pkill 停止命令")
    # 目录结构
    required = [
        "API.md", "README.md", "server/app.py", "server/storage.py",
        "server/pipeline/params.py", "server/pipeline/warp.py",
        "server/pipeline/enhance.py", "server/pipeline/scan.py",
        "web/index.html", "web/app.js", "web/editor.js", "data/demo",
        "data/demo_private", "tools", "tests", "out",
    ]
    missing = [p for p in required if not (APP_DIR / p).exists()]
    add("README 目录/架构清单关键路径存在", not missing,
        f"缺失: {missing}" if missing else "API.md/server/pipeline/web/data/demo(_private)/tools/tests/out 均存在")
    add("README 声明的公开/私有演示图目录与内容一致",
        len([p for p in (APP_DIR / "data" / "demo").iterdir()
             if p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}]) == 4
        and len([p for p in (APP_DIR / "data" / "demo_private").iterdir()
                 if p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}]) == 4
        and (APP_DIR / "data" / "demo" / "labels.json").is_file()
        and (APP_DIR / "data" / "demo_private" / "labels.json").is_file(),
        "data/demo 4 张公开合成图 + labels.json；data/demo_private 4 张私有图 + labels.json")
    add("README 目录说明 tests/=验收脚本、out/=产物（本机，不入库）",
        (APP_DIR / "tests" / "e2e_api.py").is_file() and OUT_DIR.is_dir()
        and "out/" in readme,
        "tests/e2e_api.py、out/ 存在且 README 已说明")
    # 参数与接口实际值
    try:
        st, params = http_get_json(DEFAULT_BASE + "/api/params", timeout=10)
        groups = params.get("groups", [])
        gids = [g.get("id") for g in groups]
        total = sum(len(g.get("params", [])) for g in groups)
        defaults = {p["key"]: p["default"] for g in groups for p in g["params"]}
        add("API 参数与文档一致（v0.2.0 / 3 组 23 项 / 长边 1400&2600）",
            params.get("version") == EXPECTED_VERSION
            and gids == ["geometry", "color", "output"] and total == 23
            and defaults.get("preview_long_side") == 1400
            and defaults.get("out_long_side") == 2600
            and "23 项" in api,
            f"params: version={params.get('version')}, groups={gids}, total={total}, "
            f"preview_long_side={defaults.get('preview_long_side')}, "
            f"out_long_side={defaults.get('out_long_side')}")
        st_h, health = http_get_json(DEFAULT_BASE + "/api/health", timeout=10)
        add("health 版本与 README/API 一致（0.2.0）",
            isinstance(health, dict) and health.get("version") == EXPECTED_VERSION,
            f"health.version={health.get('version') if isinstance(health, dict) else '?'}")
        m_api_demos = re.search(r'"demos"\s*:\s*(\d+)', api)
        api_demos = int(m_api_demos.group(1)) if m_api_demos else None
        actual_demos = health.get("demos") if isinstance(health, dict) else None
        add("API.md §2 示例 demos 与 health 一致",
            api_demos is not None and actual_demos is not None and api_demos == actual_demos,
            f"API.md 示例 demos={api_demos}，health.demos={actual_demos}")
    except (urllib.error.URLError, ConnectionError, OSError) as exc:
        add("API 参数与文档一致（v0.2.0 / 3 组 23 项 / 长边 1400&2600）", False,
            f"无法读取 /api/params: {exc}")
    # 前端无外部 CDN（README 声称纯本地）
    external: list[str] = []
    for html in (APP_DIR / "web").glob("*.html"):
        body = html.read_text(encoding="utf-8")
        external.extend(re.findall(r'(?:src|href)\s*=\s*"(https?://[^"]+)"', body))
    add("前端无外部 CDN/网络依赖（README 声称纯本地）", not external,
        f"web/*.html 外部资源: {external or '无'}")
    # README 实测数据占位（Lead/QA 后续填入）→ 建议项
    if "v0.2 验收后由 QA / Lead 填入" in readme:
        evidence["issues"].append({
            "name": "README「实测数据」仍为占位",
            "detail": "README '实测数据' 段仍是占位文案，建议用 out/VERIFY.md 的实测值填入。",
        })
    # .gitignore 隐私条目
    gitignore = (REPO_DIR / ".gitignore").read_text(encoding="utf-8", errors="replace")
    missing_ignore = [e for e in ("scan_app/out/", "scan_app/data/demo_private/", "data/raw/")
                      if e not in gitignore]
    add(".gitignore 包含隐私/产物排除条目", not missing_ignore,
        f"缺少: {missing_ignore}" if missing_ignore else
        "已排除 scan_app/out/、scan_app/data/demo_private/、data/raw/")
    # GitHub 安全自检（只读 git 查询；不做任何写操作）
    status = git_readonly("status", "--porcelain")
    ls = git_readonly("ls-files")
    status_lines = [ln for ln in status.stdout.splitlines() if ln.strip()] if status.returncode == 0 else []
    tracked = [ln for ln in ls.stdout.splitlines() if ln.strip()] if ls.returncode == 0 else []
    risky_status = [ln for ln in status_lines
                    if "demo_private" in ln or "scan_app/out/" in ln
                    or re.search(r"(^|/)data/raw(/|$)", ln)]
    risky_tracked = [ln for ln in tracked
                     if re.search(r"demo_private|(^|/)out/|(^|/)data/raw/", ln)]
    add("GitHub 安全：工作区/已跟踪文件不含隐私数据",
        status.returncode == 0 and ls.returncode == 0 and not risky_status and not risky_tracked,
        f"git status 命中禁止路径 {len(risky_status)} 条；git ls-files 命中 {len(risky_tracked)} 个；"
        f"已跟踪文件 {len(tracked)} 个")
    evidence["git"] = {"status_lines": len(status_lines),
                       "tracked_files": len(tracked),
                       "risky_status": risky_status[:5],
                       "risky_tracked": risky_tracked[:5]}
    return evidence


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass
    parser = argparse.ArgumentParser(description="Harmony-scan v0.2 环境/启动/文档一致性验收")
    parser.add_argument("--base-url", default=DEFAULT_BASE)
    parser.add_argument("--port", type=int, default=8761, help="run.sh 冷启动测试端口")
    args = parser.parse_args(argv)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    started_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    t_start = time.perf_counter()
    steps: list[dict[str, Any]] = []

    def run_step(step_id: str, name: str, fn, warn_only: bool = False) -> None:
        t0 = time.perf_counter()
        status, detail, failure = "PASS", None, None
        try:
            detail = fn()
        except CheckError as exc:
            status, failure = "FAIL", str(exc)
        except Exception as exc:  # noqa: BLE001
            status, failure = "FAIL", f"{type(exc).__name__}: {exc}"
        if warn_only and status == "FAIL":
            status = "WARN"
        if status == "PASS" and isinstance(detail, dict) and detail.get("issues"):
            status = "WARN"
            failure = "文档/一致性建议（非阻塞）：" + "；".join(
                i.get("name", "") for i in detail["issues"])
        steps.append({"id": step_id, "name": name, "status": status,
                      "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                      "detail": detail, "failure": failure})
        print(f"[{status}] {step_id} {name}" + (f"\n        ↳ {failure}" if failure else ""))

    run_step("D1", "run.sh 在非冲突端口冷启动 → health(v0.2.0)/静态首页/demos → 停止 → 8760 不受影响",
             lambda: step_runsh(args.base_url, args.port))
    run_step("D2", "requirements.txt 与实际安装环境一致（版本/import/无深度学习依赖）",
             step_requirements)
    run_step("D3", "README/API.md/.gitignore 与实际实现一致（v0.2 文案、23 参数、隐私条目）",
             step_docs, warn_only=True)

    duration_s = time.perf_counter() - t_start
    failed = [s for s in steps if s["status"] == "FAIL"]
    warned = [s for s in steps if s["status"] == "WARN"]
    report = {
        "meta": {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                 "started_at": started_at, "duration_s": round(duration_s, 2),
                 "base_url": args.base_url, "python": sys.version.split()[0],
                 "contract": "API.md v0.2"},
        "summary": {"total": len(steps),
                    "passed": sum(1 for s in steps if s["status"] == "PASS"),
                    "failed": len(failed), "warned": len(warned),
                    "verdict": "PASS" if not failed else "FAIL"},
        "steps": steps,
    }
    json_path = OUT_DIR / "env_check.json"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("")
    print(f"== 环境/启动/文档验收：{report['summary']['verdict']} | "
          f"PASS {report['summary']['passed']} / FAIL {len(failed)} / WARN {len(warned)} | "
          f"{duration_s:.1f}s ==")
    print(f"报告：{json_path}")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
