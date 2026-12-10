# 网页算法原型（Flask + OpenCV）

用于快速试验文档扫描算法与交互的本地网页应用：**手动四角 → 透视校正 → 方向/色彩/光照增强 → 彩色/灰度/黑白导出**。

只做经典几何与颜色处理（OpenCV / NumPy），不使用深度学习；参数手动可调。

## 快速开始

```bash
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r scan_app/requirements.txt
bash scan_app/run.sh
# 打开 http://127.0.0.1:8760/
```

也可直接：

```bash
cd scan_app
python3 server/app.py
```

## 功能

- 手动四角透视校正（含局部放大镜与键盘微调）
- 输出比例：自动 / A4 竖 / A4 横 / Letter / 自定义
- 自动/手动旋转 0/90/180/270°
- 色彩/光照：白平衡、光照均衡、CLAHE、亮度/对比度/Gamma/饱和度、降噪、USM 锐化
- 输出：彩色、灰度、Otsu 二值、自适应二值
- 参数面板由后端 schema 动态生成；结果/未增强/原图对比
- 导出长边 2600px

## 演示图片

`data/demo/` 中为程序合成的示例文档，姓名/编号/签名为虚构，不含真实个人信息。  
真实拍摄的私人文档请自行放在本地私有目录，不要提交到仓库。

## 目录

```
server/
├── app.py          # Flask 路由 + 静态页面
├── storage.py      # 会话/结果缓存
└── pipeline/
    ├── params.py   # 参数 schema/默认值
    ├── warp.py     # 透视变换/旋转
    ├── enhance.py  # 色彩/光照/二值化
    └── scan.py     # 管线编排
web/                # 原生 HTML/CSS/JS
data/demo/          # 公开合成演示图
tests/              # 可运行测试/验收脚本
```

接口见 [`API.md`](API.md)。

## License

MIT，与仓库根目录一致。
