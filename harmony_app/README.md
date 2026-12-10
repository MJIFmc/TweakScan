# HarmonyOS 原生工程（ArkTS）

「匠准扫描 / TweakScan」的 HarmonyOS 原生实现，基于 **ArkTS + ArkUI Stage 模型**。

> 应用运行时不含 AI/深度学习，不联网；图像处理全部为经典几何/颜色算法。

## 功能

- 系统图库 Picker 选图（无需存储权限）
- 手动四角编辑：Canvas 叠加、手柄拖拽、44vp 命中半径、默认内缩
- 拖角放大镜：3× 局部放大 + 十字标线 + 坐标
- 透视校正：8×8 单应矩阵 + 双线性采样
- 实时参数面板：
  - 彩色 / 灰度 / 黑白（Otsu）
  - 旋转 0/90/180/270°
  - 亮度、对比度、饱和度、Gamma、白平衡、黑白阈值
  - A4 比例、导出长边 1600/2600/3200
  - 彩色/黑白预设；参数变化 280ms 防抖后自动重渲染预览
- 导出到相册：按输出长边重新渲染 + JPEG 编码 + 系统保存对话框；使用 taskpool 后台计算
- 不申请网络/相机/存储等敏感权限

## 运行

1. 用 DevEco Studio 5.1.0+ 打开本目录；
2. 配置你自己的签名（File → Project Structure → Signing Configs）；
3. 连接 HarmonyOS 5.0+ 真机，`hdc list targets` 确认设备后 Run `entry`。

CLI 构建 unsigned HAP：

```bash
export DEVECO_SDK_HOME=/path/to/command-line-tools/sdk
export PATH=/path/to/command-line-tools/bin:/path/to/command-line-tools/sdk/default/openharmony/toolchains:$PATH
cd harmony_app
hvigorw assembleHap --mode module -p product=default -p buildMode=debug --no-daemon
# entry/build/default/outputs/default/entry-default-unsigned.hap
```

## 签名

仓库**不包含** `.p12/.p7b/.cer/.csr` 等签名材料，已在 `.gitignore` 中排除。请使用自己的华为开发者证书/Profile；调试签名只对已登记 UDID 的真机有效，发布签名请按 AGC 流程申请发布证书和发布 Profile。

## 代码结构

```
entry/src/main/ets/
├── entryability/EntryAbility.ets  # 应用入口
├── pages/Index.ets                # 主界面：选图/四角/放大镜/参数/导出
└── common/
    ├── Warp.ets                   # 单应矩阵、双线性采样、旋转
    ├── Enhance.ets                # 白平衡/LUT/饱和度/Otsu
    └── ExportRender.ets           # taskpool 导出渲染
```

## 已知限制

- 无自动边界检测，四角需手动标定（设计选择）。
- 不支持多页 PDF、OCR、弯曲页面去畸变。
- 高分辨率导出耗时取决于设备性能。
