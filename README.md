# 匠准扫描 · TweakScan

**一个完全本地运行的 HarmonyOS 文档扫描 App：手动标定四角 → 透视校正 → 手动调参 → 导出到相册。**

不调用任何 AI / 深度学习模型，不使用网络，不申请相机/存储/位置等敏感权限；所有几何与颜色处理都在设备本地完成。

[![License: MIT](https://img.shields.io/badge/License-MIT-black.svg)](LICENSE)

<p align="center">
  <img src="docs/screenshots/harmony-home.png" width="260" alt="鸿蒙 App 首页" />
  <img src="docs/screenshots/web-editor.png" width="420" alt="网页原型：手动四角标定" />
  <img src="docs/screenshots/web-result.png" width="420" alt="网页原型：校正结果与参数面板" />
</p>

> 中间/右侧截图为网页原型，演示图片为程序合成的示例文档（姓名/编号均为虚构，无真实个人信息）。

---

## 特性

- **手动四角标定**：不自动检测边界；四点手柄可拖动，带 3× 放大镜、十字标线和原图坐标。
- **经典透视校正**：8×8 单应矩阵求解 + 双线性采样，纯 ArkTS 实现；不依赖 OpenCV。
- **可调参数面板**：
  - 色彩模式：彩色 / 灰度 / 黑白（Otsu）
  - 旋转 0°/90°/180°/270°
  - 亮度、对比度、饱和度（彩色模式）、Gamma、白平衡
  - 黑白阈值偏移、A4 输出比例、导出长边
  - 彩色/黑白预设，参数改动后自动重渲染预览
- **拖角放大镜**：按住手柄时显示局部放大窗，辅助精确标定。
- **导出到相册**：按导出长边重新渲染，`ImagePacker` 编码 JPEG，系统保存对话框写入相册；无需存储权限。
- **零联网/零敏感权限**：无 INTERNET 声明，图库选择使用系统 Picker，导出使用系统保存对话框；图片仅在应用沙箱内临时处理。
- **网页原型**：Flask + OpenCV 的算法试验台，覆盖更完整的增强/二值化参数，便于快速对比与调参。

## 两个实现

| 目录 | 说明 |
|---|---|
| `harmony_app/` | HarmonyOS 原生 ArkTS/ArkUI 工程（Stage 模型），面向真机；当前版本 v0.6.8 |
| `scan_app/` | 网页算法原型：Flask + OpenCV，手动四角、透视、增强、二值化、参数面板 |
| `docs/screenshots/` | 公开截图（均为程序合成的演示文档或空白界面） |

## 下载

- [最新 Release](https://github.com/MJIFmc/TweakScan/releases/tag/v0.6.8)
- Release 提供 **unsigned release/debug HAP**，仅供开发者使用自己的证书/Profile 签名后侧载；不能直接 `hdc install`。
- 没有可用 Profile 时，请从源码构建并把 `harmony_app/AppScope/app.json5` 中的 `bundleName` 改为你自己的包名，再用自己的 AGC 调试/发布证书签名。

## 快速开始

### 1. HarmonyOS App

要求：

- DevEco Studio 5.1.0+（或 DevEco Command Line Tools 5.1.0）
- HarmonyOS SDK API 18（`compatibleSdkVersion 5.1.0(18)`）
- HarmonyOS 5.0+ 真机/模拟器

```bash
# DevEco Studio 中打开 harmony_app/，配置自己的签名后运行到真机。
# 或用 CLI 构建 unsigned HAP：
export DEVECO_SDK_HOME=/path/to/command-line-tools/sdk
export PATH=/path/to/command-line-tools/bin:/path/to/command-line-tools/sdk/default/openharmony/toolchains:$PATH
cd harmony_app
hvigorw assembleHap --mode module -p product=default -p buildMode=debug --no-daemon
# 产物：entry/build/default/outputs/default/entry-default-unsigned.hap
```

> 仓库**不包含任何签名证书/Profile**。请在 DevEco Studio 中自动签名，或使用你自己的 AGC 发布/调试证书和 Profile。`.p12/.p7b/.cer/.csr` 等签名材料已被 `.gitignore` 排除。

### 2. 网页原型

```bash
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r scan_app/requirements.txt
bash scan_app/run.sh
# 浏览器打开 http://127.0.0.1:8760/
```

> 网页原型只做经典几何/颜色处理（OpenCV / NumPy），不使用深度学习。依赖版本见 `scan_app/requirements.txt`。

## 目录结构

```
TweakScan/
├── harmony_app/                 # HarmonyOS 原生工程（ArkTS）
│   ├── AppScope/                # 应用级配置（bundleName/图标）
│   ├── entry/src/main/ets/
│   │   ├── entryability/        # 应用入口
│   │   ├── pages/Index.ets      # 主界面：选图/四角/放大镜/参数/导出
│   │   └── common/
│   │       ├── Warp.ets         # 单应矩阵、双线性采样、旋转
│   │       ├── Enhance.ets      # 白平衡/LUT/饱和度/Otsu
│   │       └── ExportRender.ets # taskpool 导出渲染
│   ├── README.md
│   └── ...
├── scan_app/                    # 网页原型
│   ├── server/pipeline/         # warp/enhance/params/scan
│   ├── web/                     # 原生 HTML/CSS/JS
│   ├── data/demo/               # 公开合成演示图（无真实个人信息）
│   ├── tests/                   # 可运行的测试/验收脚本
│   ├── API.md
│   └── README.md
├── docs/screenshots/            # README 截图
├── PRIVACY.md
├── CONTRIBUTING.md
├── LICENSE
└── .gitignore
```

## 隐私与图片素材

- App **不声明网络权限**，不包含任何网络请求代码；无账号、无广告、无第三方统计 SDK。
- 选图通过系统 PhotoViewPicker 临时只读授权；导出通过系统“保存到相册”对话框。
- 处理过程中的原图和临时文件只存在于应用沙箱；导出图片由用户确认后写入系统相册。
- 本仓库公开演示图均为**程序合成**的示例文档，姓名/编号/签名为虚构；真实拍摄的私人文档不随仓库分发，相关目录已被 `.gitignore` 排除。
- README 中的鸿蒙截图裁掉了系统状态栏，仅保留应用界面；网页原型截图中使用了纯合成演示文档。
- 在线隐私政策：https://mjifmc.github.io/TweakScan/privacy-policy.html  
- 在线隐私权利：https://mjifmc.github.io/TweakScan/privacy-rights.html  
- 详见 [PRIVACY.md](PRIVACY.md)。

## 开发说明

本项目的代码、文档和测试材料在开发过程中使用了 **AI 辅助生成与整理**，并由维护者进行需求设计、功能取舍、审查、修改、调试与真机验证。  
**应用运行时不含任何 AI/深度学习模型**：所有图像处理都是经典几何/颜色算法（单应变换、双线性采样、色彩增强、Otsu 等）。

## 已知限制

- 不自动检测纸张边界，四角需手动标定（这是有意的设计选择）。
- 不处理弯曲/折痕页面，不支持多页 PDF、OCR 或云同步。
- 鸿蒙导出在 taskpool 中执行；超大原图/高导出分辨率仍可能需要数秒。
- 网页原型与鸿蒙实现的功能/参数不完全一一对应；网页版用于算法试验，鸿蒙版是实际 App。

## 声明

- “匠准扫描 / TweakScan”为项目名称；本项目与华为/HarmonyOS 官方无关联，不使用华为商标作为品牌。
- 本项目按 MIT 许可证开源；第三方依赖（OpenCV、Flask、NumPy、Pillow 等）遵循各自许可证，详见各依赖项目。

## License

[MIT](LICENSE) © 2026 MJIFmc
