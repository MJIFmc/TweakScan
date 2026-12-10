# scan_app · 网页扫描原型 API 契约 v0.2

> 本文件是后端与前端唯一的接口约定。**v0.2 起移除自动边界检测**：扫描流程改为「用户手动标定四角 → 透视校正 → 方向/色彩增强 → 输出」。
> 服务默认 `http://127.0.0.1:8760`（`PORT` 环境变量可覆盖），后端同源托管静态页面，前端无需处理跨域。
> 所有 API 返回 JSON（图片端点除外）；错误统一格式见 §9。

## 1. 端点总览

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/health` | 健康检查 |
| GET | `/api/params` | 参数 schema（前端据此动态生成控件，3 组 23 项） |
| GET | `/api/demos` | 演示图列表（公开 + 私有合并） |
| GET | `/api/demo/<name>` | 演示图原图（JPEG/PNG 二进制） |
| POST | `/api/sessions` | 上传图片或选择演示图，建立会话（返回默认四角） |
| GET | `/api/sessions/<sid>/preview?max=1400` | 会话原图预览（EXIF 方向校正、缩小，JPEG） |
| GET | `/api/sessions/<sid>/thumb` | 会话缩略图（长边 320，JPEG） |
| POST | `/api/sessions/<sid>/render` | 用**手动四角**做透视校正 + 方向/色彩处理，输出结果图 |
| GET | `/api/results/<rid>.<ext>` | 结果图二进制（JPEG 或 PNG） |
| GET | `/` 与根相对静态路径 | 静态前端（`scan_app/web/`）；兼容 `/web/...` 前缀 |

**v0.2 移除**：`POST /api/sessions/<sid>/detect`（及 debug_image / candidates / detect 参数组）不再提供。

## 2. 健康检查

`GET /api/health` → `200`（`demos` 为公开+私有合并后的数量，本机为 8）
```json
{"ok": true, "version": "0.2.0", "opencv": "5.1.0", "demos": 8}
```

## 3. 参数 schema

`GET /api/params` → `200`
```json
{
  "version": "0.2.0",
  "groups": [
    {
      "id": "geometry",
      "label": "几何 / 透视",
      "desc": "透视校正后的画幅、旋转与重采样方式。",
      "params": [
        {"key": "aspect", "label": "输出纵横比", "type": "select", "default": "auto",
         "options": [{"value": "auto", "label": "自动（按四边长）"}, {"value": "a4p", "label": "A4 竖向（210×297）"}]},
        {"key": "out_long_side", "label": "导出长边", "type": "int", "default": 2600,
         "min": 800, "max": 4000, "step": 100, "unit": "px", "help": "全分辨率导出时的长边像素"}
      ]
    }
  ]
}
```

约束：
- 每个参数项必含：`key`, `label`, `type`, `default`；`type` ∈ `int | float | bool | select`。
- `int/float` 必有 `min`, `max`, `step`，可选 `unit`, `help`。
- `select` 必有 `options: [{value,label}]`。
- 组顺序即前端展示顺序；v0.2 固定为 `geometry` / `color` / `output` 三组，共 23 项（详见 §7）。
- 后端可以新增参数（前端自动渲染），但 §7 已冻结的 key 语义不得更改。

## 4. 演示图

`GET /api/demos` → `200`
```json
{"demos": [
  {"name": "demo_01_checklist.jpg", "label": "示例 · 设备检修记录单（合成图）",
   "note": "程序生成的演示文档，不含真实个人信息", "private": false,
   "url": "/api/demo/demo_01_checklist.jpg", "thumb_url": "/api/demo/demo_01_checklist.jpg"},
  {"name": "01_medical_cert_side.jpg", "label": "私有演示图", "private": true,
   "url": "/api/demo/01_medical_cert_side.jpg", "thumb_url": "/api/demo/01_medical_cert_side.jpg"}
]}
```
- 演示图来自两个目录，**公开目录在前、私有目录在后**：
  - `scan_app/data/demo/`：可公开提交 Git 的合成/公共素材；
  - `scan_app/data/demo_private/`：真实拍摄的私人文档（含个人信息，已被 `.gitignore` 排除，不会提交）。
- 两个目录都可放 `labels.json`：`{文件名: {"label": "...", "note": "..."}}`，用于中文标签；缺失则用文件名。
- `GET /api/demo/<name>` → `200 image/jpeg`：在两个目录内安全查找（禁止路径穿越）。
- `private` 字段仅供前端提示（如标注「本地私有」），不参与权限控制。

## 5. 会话与渲染

### 5.1 建立会话

`POST /api/sessions`，`multipart/form-data`：
- `file`：图片文件（JPEG/PNG/WebP），**或**
- `demo`：演示图文件名，二选一。

成功 `201`：
```json
{"id": "s_8f3a2c1d", "name": "demo_01_checklist.jpg",
 "width": 1600, "height": 2200,
 "default_quad": [[0, 0], [1599, 0], [1599, 2199], [0, 2199]],
 "default_quad_norm": [[0, 0], [1, 0], [1, 1], [0, 1]],
 "preview_url": "/api/sessions/s_8f3a2c1d/preview?max=1400",
 "thumb_url": "/api/sessions/s_8f3a2c1d/thumb"}
```
- `width/height` 为**按 EXIF 方向校正后**的原图像素尺寸。
- `default_quad`：整图四角（原图像素、顺序 `[左上,右上,右下,左下]`），前端作为手动标定的初始值。
- 限制：单文件 ≤ 40 MiB，总像素 ≤ 80 MP；超限 `413`。
- 会话数上限 40，超限淘汰最旧；会话 TTL 2 小时。

### 5.2 原图预览

`GET /api/sessions/<sid>/preview?max=1400` → `200 image/jpeg`
- 长边缩到 `max`（不放大），应用 EXIF 方向；用于前端显示与四角叠加。`max` 缺省 1400，范围 320–3000。

### 5.3 渲染（v0.2：四角必填）

`POST /api/sessions/<sid>/render`，JSON body：
```json
{
  "quad": [[212, 233], [1379, 291], [1416, 2087], [257, 2013]],
  "preview": true,
  "include_raw": false,
  "out_long_side": 2600,
  "output_mode": "color"
}
```
- **`quad` 必填**：4 个 `[x, y]`，原图像素坐标，顺序 `[左上, 右上, 右下, 左下]`（图像坐标序，不假设文字朝向；文档侧放也可，由 `rotation` 处理方向）。坐标越界会被夹取；缺失/非 4 点/非数字/面积 < 全图 0.5% → `400`。
- 其余键见 §7；`preview=true` 用 `preview_long_side`，`preview=false` 用于导出，用 `out_long_side`。
- `include_raw=true` 时额外输出「只校正、未增强」的图（字段 `raw_url`）。

成功 `200`：
```json
{
  "result_id": "r_2c9d17",
  "result_url": "/api/results/r_2c9d17.jpg",
  "raw_url": "/api/results/r_2c9d17_raw.jpg",
  "format": "jpeg",
  "width": 1240, "height": 1754,
  "preview": true,
  "quad_used": [[212, 233], [1379, 291], [1416, 2087], [257, 2013]],
  "rotation_applied": 90,
  "output_mode": "color",
  "timings": {"warp_ms": 21.0, "rotate_ms": 18.2, "enhance_ms": 118.4, "encode_ms": 22.7, "total_ms": 176.3}
}
```
- `quad_used`：实际使用的四角（夹取/取整后）。
- `rotation_applied`：顺时针 0/90/180/270；`rotation=auto` 时为经典文本方向启发式的实际选择值。
- `format`：`jpeg`（彩色/灰度）或 `png`（二值化模式）。
- 结果图保存于内存/临时缓存，`GET /api/results/<rid>.<ext>` 返回 `image/jpeg|png`；结果缓存上限 80 张。

## 6. 前端交互约定（非 HTTP 契约，供联调对齐）

- 首屏：建会话 → 用 `default_quad` 初始化四角 → 默认进入「编辑四角」页；**不做自动检测、不自动渲染**。
- 拖动四角只更新本地状态与叠加层；用户点「应用四角 · 查看结果」后才调用 `/render` 并切到结果页。
- 四角修改未应用时，结果页只显示上次渲染结果并提示；不自动渲染、不自动跳转。
- 请求 `quad` 始终传当前已应用四角（原图像素）。

## 7. 参数冻结表（flat key，v0.2 共 23 项）

> 前端把所有参数平铺成一个 JSON 对象发给 `/render`；未知键忽略，越界夹取。

### 7.1 几何/透视（geometry，6 项）
| key | type | 默认 | 范围/选项 | 语义 |
|---|---|---|---|---|
| `aspect` | select | auto | auto / a4p / a4l / letterp / letterl / custom | 输出纵横比；auto=按四边形边长 |
| `custom_aspect` | float | 0.71 | 0.2–3.0 step0.01 | `aspect=custom` 时宽/高（0.71≈A4 竖版） |
| `out_long_side` | int | 2600 | 800–4000 step100 | 导出长边 px |
| `preview_long_side` | int | 1400 | 600–2000 step100 | 预览长边 px |
| `rotation` | select | auto | auto / 0 / 90 / 180 / 270 | 顺时针旋转；auto=文本方向启发式 |
| `interp` | select | cubic | cubic / lanczos / linear | 透视重采样插值 |

### 7.2 色彩/光照（color，12 项）
| key | type | 默认 | 范围/选项 | 语义 |
|---|---|---|---|---|
| `wb_strength` | float | 0.75 | 0–1 step0.05 | 白平衡强度（百分位白块 + 灰度世界混合） |
| `flatten_strength` | float | 0.8 | 0–1 step0.05 | 光照/阴影均衡强度 |
| `flatten_kernel` | float | 0.06 | 0.02–0.25 step0.005 | 背景估计核大小（相对长边比例） |
| `clahe_clip` | float | 2.0 | 0–8 step0.1 | CLAHE 对比度限制，0=关 |
| `clahe_grid` | int | 8 | 2–20 step1 | CLAHE 网格数 |
| `brightness` | float | 0 | -60–60 step1 | 亮度 |
| `contrast` | float | 10 | -60–60 step1 | 对比度 |
| `gamma` | float | 1.0 | 0.4–2.5 step0.05 | 伽马 |
| `saturation` | float | 25 | -100–100 step5 | 饱和度 |
| `denoise` | float | 0 | 0–10 step1 | 降噪强度（0=关） |
| `sharpen_amount` | float | 0.3 | 0–2 step0.05 | USM 锐化强度 |
| `sharpen_radius` | float | 1.0 | 0.5–4 step0.1 | USM 半径 px |

### 7.3 输出/二值化（output，5 项）
| key | type | 默认 | 范围/选项 | 语义 |
|---|---|---|---|---|
| `output_mode` | select | color | color / gray / bw_otsu / bw_adaptive | 输出模式 |
| `bw_block` | int | 31 | 11–151 step2 | 自适应二值化窗口（奇数） |
| `bw_c` | float | 10 | -20–50 step1 | 自适应阈值偏移 C |
| `bw_blur` | int | 3 | 1–11 step2 | 二值化前模糊核（奇数） |
| `jpeg_quality` | int | 92 | 50–100 step1 | JPEG 质量（PNG 模式忽略） |

处理顺序：
1. 解码 + EXIF 方向校正 → 2. 用 `quad` 透视变换到目标尺寸 → 3. 自动/手动旋转
→ 4. 输出模式分支（color/gray 走色彩增强；bw_* 走灰度+阈值）→ 5. 编码返回。
`include_raw` 的 raw 图 = 步骤 3 结束（未增强）的原图。

## 8. 演示图目录与隐私

- `scan_app/data/demo/`：**可公开**（合成示例图；会提交到 Git）。
- `scan_app/data/demo_private/`：**私有**（真实拍摄文档，含个人信息；`.gitignore` 已排除）。发布/上传 GitHub 前务必确认私有目录未被跟踪。
- 结果图/导出图可能包含私有内容：`scan_app/out/` 已被 `.gitignore` 排除，只留在本机。

## 9. 错误格式

所有非 2xx：
```json
{"error": {"code": "bad_request", "message": "缺少 quad 参数"}}
```
| HTTP | code | 场景 |
|---|---|---|
| 400 | `bad_request` | 参数/表单/JSON 非法（含 quad 缺失/非法） |
| 404 | `not_found` | 会话、结果、演示图不存在 |
| 413 | `too_large` | 文件 >40MiB 或像素 >80MP |
| 415 | `unsupported_media` | 无法解码的图片 |
| 500 | `internal_error` | 处理异常（message 带简短原因） |

## 10. 非功能约定

- 服务：Flask，`threaded=True`，监听 `0.0.0.0:${PORT:-8760}`；入口 `scan_app/server/app.py`。
- 目录：`scan_app/data/demo/`（公开演示图）、`scan_app/data/demo_private/`（私有）、`scan_app/web/`（前端）、`scan_app/out/`（测试产物，不入库）。
- 性能目标（本机，8 核）：预览渲染（长边 1400）单次 ≤ 600 ms；导出（长边 2600）≤ 2.5 s。
- 耗时字段单位 ms，浮点一位小数。
- 处理只允许经典几何/色彩算法（OpenCV/NumPy 手写），**不允许任何深度学习/大模型依赖**。

## 11. v0.2 变更记录（相对 v0.1）

1. 移除自动边界检测：删除 `/detect` 端点、12 个检测参数、`detect_method`/`method`/`score`/`area_ratio`/`debug_image`/`candidates` 字段及对应缓存；`detect.py` 删除。
2. `/render` 的 `quad` 由可选改为**必填**；四角完全由前端手动提供。
3. `/sessions` 响应新增 `default_quad` / `default_quad_norm`（整图四角初始值）。
4. `/demos` 合并公开+私有目录，新增 `private`/`note` 字段；服务端两目录安全查找。
5. 参数组由 4 组 36 项减为 3 组 23 项；版本号 0.2.0。
6. 前端交互改为「编辑四角不自动跳转，用户手动应用后查看结果」。
