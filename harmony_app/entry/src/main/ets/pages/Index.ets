/**
 * 匠准扫描 TweakScan —— 鸿蒙端手动四角 + 透视校正（v0.4 预览）。
 *
 * 流程：选择图片（系统图库 Picker，无需存储权限）→ 拖动四角 → 应用四角 →
 * 透视校正预览（ArkTS 纯手写单应变换 + 双线性采样）。
 *
 * 约束：预览阶段最多解码 1600px、输出长边约 1000px，先保证可用；
 * 全分辨率导出、参数面板、增强/二值化在后续迭代接入。
 */
import { photoAccessHelper } from '@kit.MediaLibraryKit';
import { image } from '@kit.ImageKit';
import { fileIo as fs, fileUri } from '@kit.CoreFileKit';
import { common } from '@kit.AbilityKit';
import { taskpool } from '@kit.ArkTS';
import { exportRenderTask, ExportRenderResult } from '../common/ExportRender';
import { hilog } from '@kit.PerformanceAnalysisKit';
import { Pt, ImageRect, dist, warpRgba, rotateRgba, swapRedBlueChannels } from '../common/Warp';
import { EnhanceParams, enhanceRgba } from '../common/Enhance';

const DOMAIN = 0x0001;
const TAG = 'tweakscan';
const PREVIEW_DECODE_MAX = 1600;
const PREVIEW_OUTPUT_LONG = 800;
// 默认四角相对原图内缩 2.5%，避免手柄初始就贴在图像/屏幕边缘
const DEFAULT_QUAD_INSET_RATIO = 0.06;
// 取景区左右留白：避免拖角时触发系统侧边返回手势
const VIEWPORT_SIDE_MARGIN = 14;
// 拖角放大镜：边长 / 放大倍率
const LOUPE_SIZE = 132;
const LOUPE_ZOOM = 3.0;

interface RenderResult {
  pm: image.PixelMap;
  width: number;
  height: number;
  ms: number;
}

@Entry
@Component
struct Index {
  @State mode: number = 0; // 0=空态，1=编辑四角，2=校正结果
  @State imageUri: string = '';
  @State imageWidth: number = 0;
  @State imageHeight: number = 0;
  @State corners: Pt[] = [];
  @State busy: boolean = false;
  @State loupeVisible: boolean = false;
  @State loupeX: number = 0;
  @State loupeY: number = 0;
  @State loupeImgW: number = 0;
  @State loupeImgH: number = 0;
  @State loupeImgX: number = 0;
  @State loupeImgY: number = 0;
  @State loupeCoord: string = '';
  @State statusText: string = '选择一张文档照片开始';
  @State previewPm: image.PixelMap | undefined = undefined;
  @State resultPm: image.PixelMap | undefined = undefined;
  @State resultW: number = 0;
  @State resultH: number = 0;
  // ---- 参数（手动可调） ----
  @State aspectMode: number = 0; // 0=auto, 1=A4 竖, 2=A4 横
  @State rotationDeg: number = 0; // 0/90/180/270
  @State colorBrightness: number = 12; // -80..300
  @State colorContrast: number = 60; // -80..300（强对比用于扫描清晰度）
  @State colorSaturation: number = 20; // -100..100
  @State colorGamma: number = 1.0; // 0.5..2.0
  @State wbStrength: number = 0; // 0..1，默认关闭：灰度世界白平衡会改变彩色底纹背景色
  @State outputMode: number = 2; // 默认黑白输出；0=color, 1=gray, 2=bw_otsu（彩色/黑白预设可一键切换）
  @State bwThresholdOffset: number = 0; // 黑白 Otsu 阈值偏移 -80..80
  @State exportLongSide: number = 2600;
  @State paramPanelHeight: number = 300;
  @State paramPage: number = 0;
  @State showLoading: boolean = false;
  @State loadingProgress: number = 0;

  private displayW: number = 0;
  private displayH: number = 0;
  private imagePath: string = '';
  private activeCorner: number = -1;
  private dragOffsetX: number = 0;
  private dragOffsetY: number = 0;
  private draggingCorner: number = -1;
  private previewW: number = 0;
  private previewBytes: Uint8Array = new Uint8Array(0);
  private previewTimer: number = -1;
  private paramsDirty: boolean = false;
  private panelHeightStart: number = 300;
  private loadingTimer: number = -1;
  private loadingToken: number = 0;
  private previewH: number = 0;
  private ctx: CanvasRenderingContext2D = new CanvasRenderingContext2D(new RenderingContextSettings(true));

  // ----------------------------- 选择图片 -----------------------------

  /** Picker uri 只读；复制到应用沙箱，后续用沙箱路径/文件描述符解码。 */
  private copyToSandbox(uri: string): string {
    const context = this.getUIContext().getHostContext() as common.UIAbilityContext;
    const targetPath = context.filesDir + '/picked_scan_input.jpg';
    const srcFile = fs.openSync(uri, fs.OpenMode.READ_ONLY);
    const dstFile = fs.openSync(targetPath, fs.OpenMode.READ_WRITE | fs.OpenMode.CREATE | fs.OpenMode.TRUNC);
    fs.copyFileSync(srcFile.fd, dstFile.fd);
    fs.closeSync(srcFile);
    fs.closeSync(dstFile);
    return targetPath;
  }

  private defaultQuad(): Pt[] {
    const ix = Math.round(Math.max(0, this.imageWidth - 1) * DEFAULT_QUAD_INSET_RATIO);
    const iy = Math.round(Math.max(0, this.imageHeight - 1) * DEFAULT_QUAD_INSET_RATIO);
    return [
      { x: ix, y: iy },
      { x: this.imageWidth - 1 - ix, y: iy },
      { x: this.imageWidth - 1 - ix, y: this.imageHeight - 1 - iy },
      { x: ix, y: this.imageHeight - 1 - iy }
    ];
  }

  private async pickImage(): Promise<void> {
    if (this.busy) {
      return;
    }
    this.busy = true;
    try {
      const options = new photoAccessHelper.PhotoSelectOptions();
      options.MIMEType = photoAccessHelper.PhotoViewMIMETypes.IMAGE_TYPE;
      options.maxSelectNumber = 1;
      const picker = new photoAccessHelper.PhotoViewPicker();
      const result = await picker.select(options);
      if (result.photoUris.length === 0) {
        this.busy = false;
        return;
      }
      const uri = result.photoUris[0];
      // 图库 Picker 返回的 uri 只能交给 Image 直接显示；image.createImageSource 只接受
      // 应用沙箱路径/文件描述符，因此先把文件复制到沙箱再解码（参考 OpenHarmony 官方示例）。
      const sandboxPath = this.copyToSandbox(uri);
      this.imagePath = sandboxPath;
      this.imageUri = fileUri.getUriFromPath(sandboxPath);

      const fd = fs.openSync(sandboxPath, fs.OpenMode.READ_ONLY);
      const source = image.createImageSource(fd.fd);
      const info = await source.getImageInfo();
      const previewScale = Math.min(1, 1600 / Math.max(info.size.width, info.size.height));
      const previewSize: image.Size = {
        width: Math.max(1, Math.round(info.size.width * previewScale)),
        height: Math.max(1, Math.round(info.size.height * previewScale))
      };
      const previewOptions: image.DecodingOptions = {
        desiredSize: previewSize,
        desiredPixelFormat: image.PixelMapFormat.RGBA_8888,
        editable: false
      };
      const dispPm = await source.createPixelMap(previewOptions);
      const pvBuffer = new ArrayBuffer(dispPm.getPixelBytesNumber());
      await dispPm.readPixelsToBuffer(pvBuffer);
      await source.release();
      fs.closeSync(fd);

      this.previewPm = dispPm;
      this.previewBytes = new Uint8Array(pvBuffer);
      this.previewW = previewSize.width;
      this.previewH = previewSize.height;
      this.imageWidth = info.size.width;
      this.imageHeight = info.size.height;
      this.corners = this.defaultQuad();
      this.resultPm = undefined;
      this.mode = 1;
      this.statusText = '拖四角到纸张边缘，再点「应用四角」';
      this.busy = false;
      setTimeout((): void => {
        this.drawOverlay();
      }, 150);
    } catch (e) {
      const err = e as Error;
      hilog.error(DOMAIN, TAG, '选择图片失败: %{public}s', err.message);
      this.statusText = '选择图片失败：' + err.message;
      this.busy = false;
    }
  }

  // ----------------------------- 四角编辑 -----------------------------

  private getImageRect(): ImageRect | undefined {
    if (this.imageWidth <= 0 || this.imageHeight <= 0 || this.displayW <= 0 || this.displayH <= 0) {
      return undefined;
    }
    const scale = Math.min(this.displayW / this.imageWidth, this.displayH / this.imageHeight);
    const w = this.imageWidth * scale;
    const h = this.imageHeight * scale;
    return { x: (this.displayW - w) / 2, y: (this.displayH - h) / 2, w: w, h: h, scale: scale };
  }

  private cornerScreenPoints(): Pt[] {
    const rect = this.getImageRect();
    if (rect === undefined) {
      return [];
    }
    return this.corners.map((c: Pt): Pt => {
      return { x: rect.x + c.x * rect.scale, y: rect.y + c.y * rect.scale };
    });
  }

  private updateLoupe(): void {
    if (this.draggingCorner < 0 || this.mode !== 1) {
      this.loupeVisible = false;
      return;
    }
    const rect = this.getImageRect();
    const pts = this.cornerScreenPoints();
    if (rect === undefined || pts.length < 4 || this.displayW <= 0 || this.displayH <= 0) {
      this.loupeVisible = false;
      return;
    }
    const cp = pts[this.draggingCorner];
    const corner = this.corners[this.draggingCorner];
    const zoom = LOUPE_ZOOM;
    // 放大窗里放一张「整图放大版」的 Image，用 clip 裁出窗口区域；
    // 让当前角点正好落在窗口中心。
    this.loupeImgW = rect.w * zoom;
    this.loupeImgH = rect.h * zoom;
    this.loupeImgX = LOUPE_SIZE / 2 - corner.x * rect.scale * zoom;
    this.loupeImgY = LOUPE_SIZE / 2 - corner.y * rect.scale * zoom;
    this.loupeCoord = `${Math.round(corner.x)}, ${Math.round(corner.y)}`;

    // 窗口跟随角点：优先在右上/左上，贴边时翻转，并夹在取景区内
    const gap = 26;
    let x = cp.x + gap;
    if (x + LOUPE_SIZE > this.displayW - 8) {
      x = cp.x - LOUPE_SIZE - gap;
    }
    let y = cp.y - LOUPE_SIZE - gap;
    if (y < 8) {
      y = cp.y + gap;
    }
    this.loupeX = Math.max(8, Math.min(this.displayW - LOUPE_SIZE - 8, x));
    this.loupeY = Math.max(8, Math.min(this.displayH - LOUPE_SIZE - 8, y));
    this.loupeVisible = true;
  }

  private drawOverlay(): void {
    if (this.mode !== 1 || this.displayW <= 0 || this.displayH <= 0) {
      return;
    }
    const ctx = this.ctx;
    ctx.clearRect(0, 0, this.displayW, this.displayH);
    const rect = this.getImageRect();
    if (rect === undefined) {
      return;
    }
    // 图片边框
    ctx.strokeStyle = '#111111';
    ctx.lineWidth = 1;
    ctx.strokeRect(rect.x, rect.y, rect.w, rect.h);

    const pts = this.cornerScreenPoints();
    if (pts.length < 4) {
      return;
    }
    // 四边形
    ctx.beginPath();
    ctx.moveTo(pts[0].x, pts[0].y);
    ctx.lineTo(pts[1].x, pts[1].y);
    ctx.lineTo(pts[2].x, pts[2].y);
    ctx.lineTo(pts[3].x, pts[3].y);
    ctx.closePath();
    ctx.fillStyle = 'rgba(17, 17, 17, 0.06)';
    ctx.fill();
    ctx.strokeStyle = '#111111';
    ctx.lineWidth = 2;
    ctx.stroke();

    // 手柄 + 标签
    const labels: string[] = ['左上', '右上', '右下', '左下'];
    for (let i = 0; i < 4; i++) {
      const p = pts[i];
      const active = i === this.activeCorner;
      ctx.fillStyle = active ? '#FFFFFF' : '#111111';
      ctx.strokeStyle = '#111111';
      ctx.lineWidth = 2;
      ctx.fillRect(p.x - 10, p.y - 10, 20, 20);
      ctx.strokeRect(p.x - 10, p.y - 10, 20, 20);
      ctx.fillStyle = '#111111';
      ctx.font = '12px sans-serif';
      const isTop = i < 2;
      let labelX = p.x + 14;
      if (labelX > this.displayW - 36) {
        labelX = p.x - 40;
      }
      const labelY = isTop ? p.y + 16 : p.y - 26;
      ctx.fillText(labels[i], labelX, labelY);
    }
  }

  private hitCorner(x: number, y: number): number {
    const pts = this.cornerScreenPoints();
    let hit = -1;
    let best = 44;
    for (let i = 0; i < pts.length; i++) {
      const d = dist({ x: x, y: y }, pts[i]);
      if (d < best) {
        best = d;
        hit = i;
      }
    }
    return hit;
  }

  private handleTouch(event: TouchEvent): void {
    if (this.mode !== 1 || this.busy) {
      return;
    }
    const touch = event.touches[0];
    if (touch === undefined) {
      return;
    }
    const x = touch.x;
    const y = touch.y;
    if (event.type === TouchType.Down) {
      this.activeCorner = this.hitCorner(x, y);
      if (this.activeCorner >= 0) {
        const pts = this.cornerScreenPoints();
        if (pts.length >= 4) {
          // 记录手指与角点的偏移，避免第一次 Move 时角点突然跳到手指位置
          this.dragOffsetX = pts[this.activeCorner].x - x;
          this.dragOffsetY = pts[this.activeCorner].y - y;
          this.draggingCorner = this.activeCorner;
          this.updateLoupe();
        }
      }
    } else if (event.type === TouchType.Move) {
      if (this.activeCorner < 0) {
        return;
      }
      const rect = this.getImageRect();
      if (rect === undefined) {
        return;
      }
      const screenX = x + this.dragOffsetX;
      const screenY = y + this.dragOffsetY;
      const imgX = Math.max(0, Math.min(this.imageWidth - 1, (screenX - rect.x) / rect.scale));
      const imgY = Math.max(0, Math.min(this.imageHeight - 1, (screenY - rect.y) / rect.scale));
      const corner: Pt = { x: imgX, y: imgY };
      this.corners[this.activeCorner] = corner;
      this.statusText = `角点 ${this.activeCorner + 1}: (${Math.round(imgX)}, ${Math.round(imgY)})`;
      this.drawOverlay();
      this.updateLoupe();
    } else if (event.type === TouchType.Up || event.type === TouchType.Cancel) {
      if (this.activeCorner >= 0) {
        this.statusText = '四角已调整，点「应用四角」查看校正结果';
      }
      this.activeCorner = -1;
      this.draggingCorner = -1;
      this.loupeVisible = false;
      this.drawOverlay();
    }
  }

  private resetCorners(): void {
    if (this.imageWidth <= 0 || this.imageHeight <= 0) {
      return;
    }
    this.corners = this.defaultQuad();
    this.statusText = '已重置为默认四角（内缩 2.5%，避让屏幕边缘）';
    this.drawOverlay();
  }

  // ----------------------------- 透视校正 -----------------------------

  private applyWarp(): void {
    if (this.busy || this.corners.length < 4) {
      return;
    }
    this.busy = true;
    this.beginLoading();
    this.statusText = '正在做透视校正（预览）…';
    setTimeout((): void => {
      this.renderPreview();
    }, 80);
  }

  private async renderPreview(): Promise<void> {
    try {
      const r = await this.renderFromPreview(PREVIEW_OUTPUT_LONG);
      if (this.resultPm !== undefined) {
        await this.resultPm.release();
      }
      this.resultPm = r.pm;
      this.resultW = r.width;
      this.resultH = r.height;
      this.mode = 2;
      this.busy = false;
      this.finishLoading();
      this.statusText = `校正完成：${r.width} × ${r.height} · ${r.ms}ms`;
    } catch (e) {
      const err = e as Error;
      hilog.error(DOMAIN, TAG, '透视校正失败: %{public}s', err.message);
      this.statusText = '透视校正失败：' + err.message;
      this.busy = false;
      this.finishLoading();
    }
  }

  /** 根据四边长 / 比例预设 / 目标长边计算输出尺寸（未含旋转交换）。 */
  private outputSizeFor(quad: Pt[], targetLong: number): image.Size {
    const topLen = (dist(quad[0], quad[1]) + dist(quad[3], quad[2])) / 2;
    const leftLen = (dist(quad[0], quad[3]) + dist(quad[1], quad[2])) / 2;
    let ratio = leftLen > 0 ? topLen / leftLen : 210 / 297;
    if (this.aspectMode === 1) {
      ratio = 210 / 297;
    } else if (this.aspectMode === 2) {
      ratio = 297 / 210;
    }
    if (ratio <= 0.05) {
      ratio = 210 / 297;
    }
    let w = 0;
    let h = 0;
    if (ratio >= 1) {
      w = targetLong;
      h = Math.round(targetLong / ratio);
    } else {
      h = targetLong;
      w = Math.round(targetLong * ratio);
    }
    w = Math.max(16, Math.min(4000, w));
    h = Math.max(16, Math.min(4000, h));
    return { width: w, height: h };
  }

  /** 预览快速渲染：使用选图时缓存的预览 RGBA，避免每次调节参数都重新解码原图。 */
  private async renderFromPreview(targetLong: number): Promise<RenderResult> {
    const startedAt = Date.now();
    if (this.previewBytes.length < this.previewW * this.previewH * 4) {
      return await this.renderWarp(targetLong, PREVIEW_DECODE_MAX);
    }
    const scale = this.previewW / this.imageWidth;
    const quad: Pt[] = this.corners.map((c: Pt): Pt => {
      return { x: c.x * scale, y: c.y * scale };
    });
    const size = this.outputSizeFor(quad, targetLong);
    let outW = size.width;
    let outH = size.height;
    let outBytes = warpRgba(this.previewBytes, this.previewW, this.previewH, quad, outW, outH);
    const ep: EnhanceParams = {
      wbStrength: this.wbStrength,
      brightness: this.colorBrightness,
      contrast: this.colorContrast,
      saturation: this.colorSaturation,
      gamma: this.colorGamma,
      mode: this.outputMode,
      bwOffset: this.bwThresholdOffset
    };
    enhanceRgba(outBytes, outW, outH, ep);
    if (this.rotationDeg !== 0) {
      const rotated = rotateRgba(outBytes, outW, outH, this.rotationDeg);
      outBytes = rotated.data;
      outW = rotated.width;
      outH = rotated.height;
    }
    swapRedBlueChannels(outBytes);
    const outBuffer: ArrayBuffer = outBytes.buffer as ArrayBuffer;
    const outSize: image.Size = { width: outW, height: outH };
    const initOptions: image.InitializationOptions = {
      size: outSize,
      // createPixelMap 实际按 BGRA 解释 buffer；上面已把 RGBA swap 成 BGRA
      pixelFormat: image.PixelMapFormat.BGRA_8888,
      editable: false,
      alphaType: image.AlphaType.OPAQUE
    };
    const outPm = await image.createPixelMap(outBuffer, initOptions);
    return { pm: outPm, width: outW, height: outH, ms: Date.now() - startedAt };
  }

  /** 通用渲染：解码 → 透视 → 增强/二值化 → 旋转 → PixelMap。 */
  private async renderWarp(targetLong: number, decodeMax: number): Promise<RenderResult> {
    const startedAt = Date.now();
    const maxSide = Math.max(this.imageWidth, this.imageHeight);
    const ratio = Math.min(1, decodeMax / maxSide);
    const dw = Math.max(1, Math.round(this.imageWidth * ratio));
    const dh = Math.max(1, Math.round(this.imageHeight * ratio));

    const srcFd = fs.openSync(this.imagePath, fs.OpenMode.READ_ONLY);
    const source = image.createImageSource(srcFd.fd);
    const decodeSize: image.Size = { width: dw, height: dh };
    const decodeOptions: image.DecodingOptions = {
      desiredSize: decodeSize,
      desiredPixelFormat: image.PixelMapFormat.RGBA_8888,
      editable: false
    };
    const srcPm = await source.createPixelMap(decodeOptions);
    const buffer = new ArrayBuffer(srcPm.getPixelBytesNumber());
    await srcPm.readPixelsToBuffer(buffer);
    const srcBytes = new Uint8Array(buffer);

    const quad: Pt[] = this.corners.map((c: Pt): Pt => {
      return { x: c.x * ratio, y: c.y * ratio };
    });
    const size = this.outputSizeFor(quad, targetLong);
    let outW = size.width;
    let outH = size.height;
    let outBytes = warpRgba(srcBytes, dw, dh, quad, outW, outH);

    const ep: EnhanceParams = {
      wbStrength: this.wbStrength,
      brightness: this.colorBrightness,
      contrast: this.colorContrast,
      saturation: this.colorSaturation,
      gamma: this.colorGamma,
      mode: this.outputMode,
      bwOffset: this.bwThresholdOffset
    };
    enhanceRgba(outBytes, outW, outH, ep);
    if (this.rotationDeg !== 0) {
      const rotated = rotateRgba(outBytes, outW, outH, this.rotationDeg);
      outBytes = rotated.data;
      outW = rotated.width;
      outH = rotated.height;
    }
    swapRedBlueChannels(outBytes);
    const outBuffer: ArrayBuffer = outBytes.buffer as ArrayBuffer;
    const outSize: image.Size = { width: outW, height: outH };
    const initOptions: image.InitializationOptions = {
      size: outSize,
      // createPixelMap 实际按 BGRA 解释 buffer；上面已把 RGBA swap 成 BGRA
      pixelFormat: image.PixelMapFormat.BGRA_8888,
      editable: false,
      alphaType: image.AlphaType.OPAQUE
    };
    const outPm = await image.createPixelMap(outBuffer, initOptions);
    await srcPm.release();
    await source.release();
    fs.closeSync(srcFd);
    return { pm: outPm, width: outW, height: outH, ms: Date.now() - startedAt };
  }

  /** 导出渲染：解码留在主线程（快、异步），warp/增强/旋转交给 taskpool，避免卡死主线程。 */
  private async renderExportTaskpool(targetLong: number, decodeMax: number): Promise<RenderResult> {
    const startedAt = Date.now();
    const maxSide = Math.max(this.imageWidth, this.imageHeight);
    const ratio = Math.min(1, decodeMax / maxSide);
    const dw = Math.max(1, Math.round(this.imageWidth * ratio));
    const dh = Math.max(1, Math.round(this.imageHeight * ratio));

    const srcFd = fs.openSync(this.imagePath, fs.OpenMode.READ_ONLY);
    const source = image.createImageSource(srcFd.fd);
    const decodeSize: image.Size = { width: dw, height: dh };
    const decodeOptions: image.DecodingOptions = {
      desiredSize: decodeSize,
      desiredPixelFormat: image.PixelMapFormat.RGBA_8888,
      editable: false
    };
    const srcPm = await source.createPixelMap(decodeOptions);
    const buffer = new ArrayBuffer(srcPm.getPixelBytesNumber());
    await srcPm.readPixelsToBuffer(buffer);
    await srcPm.release();
    await source.release();
    fs.closeSync(srcFd);

    const quadXY: Array<number> = [];
    for (let i = 0; i < this.corners.length; i++) {
      quadXY.push(this.corners[i].x * ratio);
      quadXY.push(this.corners[i].y * ratio);
    }
    const size = this.outputSizeFor([
      { x: quadXY[0], y: quadXY[1] },
      { x: quadXY[2], y: quadXY[3] },
      { x: quadXY[4], y: quadXY[5] },
      { x: quadXY[6], y: quadXY[7] }
    ], targetLong);

    const res = await taskpool.execute(exportRenderTask,
      buffer, dw, dh, quadXY, size.width, size.height,
      this.wbStrength, this.colorBrightness, this.colorContrast, this.colorSaturation,
      this.colorGamma, this.outputMode, this.bwThresholdOffset, this.rotationDeg) as ExportRenderResult;
    const outSize: image.Size = { width: res.width, height: res.height };
    const initOptions: image.InitializationOptions = {
      size: outSize,
      pixelFormat: image.PixelMapFormat.BGRA_8888,
      editable: false,
      alphaType: image.AlphaType.OPAQUE
    };
    const outPm = await image.createPixelMap(res.data, initOptions);
    return { pm: outPm, width: res.width, height: res.height, ms: Date.now() - startedAt };
  }

  private exportImage(): void {
    if (this.busy) {
      return;
    }
    this.busy = true;
    this.beginLoading();
    this.statusText = `正在导出（长边 ${this.exportLongSide}px）…`;
    setTimeout((): void => {
      this.doExport();
    }, 80);
  }

  private async doExport(): Promise<void> {
    let exportPm: image.PixelMap | undefined = undefined;
    try {
      const r = await this.renderExportTaskpool(this.exportLongSide, 3600);
      exportPm = r.pm;
      const context = this.getUIContext().getHostContext() as common.UIAbilityContext;
      const cachePath = context.cacheDir + '/tweakscan_export_' + Date.now() + '.jpg';
      const cacheFile = fs.openSync(cachePath, fs.OpenMode.READ_WRITE | fs.OpenMode.CREATE | fs.OpenMode.TRUNC);
      const packer = image.createImagePacker();
      await packer.packToFile(exportPm, cacheFile.fd, { format: 'image/jpeg', quality: 95 });
      fs.closeSync(cacheFile);

      const helper = photoAccessHelper.getPhotoAccessHelper(context);
      const config: photoAccessHelper.PhotoCreationConfig = {
        title: 'jiangzhun_' + Date.now(),
        fileNameExtension: 'jpg',
        photoType: photoAccessHelper.PhotoType.IMAGE,
        subtype: photoAccessHelper.PhotoSubtype.DEFAULT
      };
      const destUris = await helper.showAssetsCreationDialog([fileUri.getUriFromPath(cachePath)], [config]);
      if (destUris.length === 0) {
        this.statusText = '已取消导出';
      } else {
        const src = fs.openSync(cachePath, fs.OpenMode.READ_ONLY);
        const dst = fs.openSync(destUris[0], fs.OpenMode.READ_WRITE);
        fs.copyFileSync(src.fd, dst.fd);
        fs.closeSync(src);
        fs.closeSync(dst);
        this.statusText = `已保存到相册：${r.width} × ${r.height} · ${r.ms}ms`;
      }
      await exportPm.release();
    } catch (e) {
      const err = e as Error;
      hilog.error(DOMAIN, TAG, '导出失败: %{public}s', err.message);
      this.statusText = '导出失败：' + err.message;
      if (exportPm !== undefined) {
        await exportPm.release();
      }
    } finally {
      this.busy = false;
    }
  }

  private backToEdit(): void {
    this.mode = 1;
    this.statusText = '拖四角到纸张边缘，再点「应用四角」';
    setTimeout((): void => {
      this.drawOverlay();
    }, 120);
  }

  private beginLoading(): void {
    this.loadingToken++;
    const token = this.loadingToken;
    if (this.loadingTimer >= 0) {
      clearTimeout(this.loadingTimer);
    }
    // 0.4s 内完成则不显示，避免快操作时闪一下
    this.loadingTimer = setTimeout((): void => {
      this.loadingTimer = -1;
      if (token !== this.loadingToken) {
        return;
      }
      this.showLoading = true;
      this.loadingProgress = 8;
      this.getUIContext().animateTo({ duration: 1100, curve: Curve.EaseOut }, (): void => {
        this.loadingProgress = 80;
      });
    }, 400);
  }

  private finishLoading(): void {
    const token = this.loadingToken + 1;
    this.loadingToken = token;
    if (this.loadingTimer >= 0) {
      clearTimeout(this.loadingTimer);
      this.loadingTimer = -1;
    }
    if (this.showLoading) {
      this.loadingProgress = 100;
      setTimeout((): void => {
        if (token === this.loadingToken) {
          this.showLoading = false;
          this.loadingProgress = 0;
        }
      }, 180);
    }
  }

  private applyColorPreset(): void {
    this.outputMode = 0;
    this.colorBrightness = 12;
    this.colorContrast = 60;
    this.colorSaturation = 20;
    this.colorGamma = 1.0;
    this.wbStrength = 0;
    this.onParamChanged();
  }

  private onParamChanged(): void {
    if (this.mode !== 2) {
      return;
    }
    this.paramsDirty = true;
    this.schedulePreview();
  }

  private schedulePreview(): void {
    if (this.mode !== 2) {
      return;
    }
    if (this.previewTimer >= 0) {
      clearTimeout(this.previewTimer);
    }
    this.previewTimer = setTimeout((): void => {
      this.previewTimer = -1;
      this.renderLivePreview();
    }, 280);
  }

  private async renderLivePreview(): Promise<void> {
    if (this.mode !== 2) {
      return;
    }
    if (this.busy) {
      this.paramsDirty = true;
      return;
    }
    this.busy = true;
    this.beginLoading();
    this.statusText = '正在更新预览…';
    try {
      const r = await this.renderFromPreview(PREVIEW_OUTPUT_LONG);
      if (this.resultPm !== undefined) {
        await this.resultPm.release();
      }
      this.resultPm = r.pm;
      this.resultW = r.width;
      this.resultH = r.height;
      this.statusText = `预览更新：${r.width} × ${r.height} · ${r.ms}ms`;
    } catch (e) {
      const err = e as Error;
      hilog.error(DOMAIN, TAG, '实时预览失败: %{public}s', err.message);
      this.statusText = '预览失败：' + err.message;
    } finally {
      this.busy = false;
      this.finishLoading();
      if (this.paramsDirty) {
        this.paramsDirty = false;
        this.schedulePreview();
      }
    }
  }

  private applyDocumentPreset(): void {
    this.outputMode = 2;
    this.colorBrightness = 8;
    this.colorContrast = 20;
    this.colorSaturation = 0;
    this.colorGamma = 1.0;
    this.wbStrength = 0;
    this.bwThresholdOffset = 0;
    this.onParamChanged();
  }

  @Builder
  paramPanel() {
    Column() {
      // 拖拽把手：上下拖动可调整面板高度
      Column() {
        Row() {
          Text('').width(44).height(4).backgroundColor('#111111').borderRadius(2)
        }
        .width('100%')
        .justifyContent(FlexAlign.Center)
        .height(14)
      }
      .width('100%')
      .gesture(PanGesture()
        .onActionStart((): void => {
          this.panelHeightStart = this.paramPanelHeight;
        })
        .onActionUpdate((event: GestureEvent): void => {
          this.paramPanelHeight = Math.max(220, Math.min(520, this.panelHeightStart - event.offsetY));
        }))

      Row() {
        Text(this.paramPage === 0 ? '基础参数' : '高级参数')
          .fontSize(14)
          .fontWeight(FontWeight.Bold)
          .fontColor('#111111')
        Blank()
        Button('彩色', { type: ButtonType.Normal })
          .height(28)
          .fontSize(11)
          .fontColor('#111111')
          .backgroundColor('#FFFFFF')
          .borderRadius(0)
          .border({ width: 1, color: '#111111' })
          .onClick((): void => {
            this.applyColorPreset();
          })
        Button('黑白', { type: ButtonType.Normal })
          .height(28)
          .fontSize(11)
          .fontColor('#111111')
          .backgroundColor('#FFFFFF')
          .borderRadius(0)
          .border({ width: 1, color: '#111111' })
          .margin({ left: 6 })
          .onClick((): void => {
            this.applyDocumentPreset();
          })
        Text(`${this.paramPage + 1} / 2`)
          .fontSize(12)
          .fontColor('#6B6B6B')
          .margin({ left: 10 })
      }
      .width('100%')
      .padding({ left: 16, right: 16, top: 2, bottom: 6 })

      Scroll() {
        if (this.paramPage === 0) {
          this.pageBasic()
        } else {
          this.pageAdvanced()
        }
      }
      .layoutWeight(1)
      .width('100%')
      .scrollBar(BarState.Auto)

      Row() {
        Button('上一页', { type: ButtonType.Normal })
          .height(36)
          .layoutWeight(1)
          .fontSize(13)
          .fontColor('#111111')
          .backgroundColor('#FFFFFF')
          .borderRadius(0)
          .border({ width: 1, color: '#111111' })
          .enabled(this.paramPage > 0)
          .onClick((): void => {
            if (this.paramPage > 0) {
              this.paramPage = this.paramPage - 1;
            }
          })
        Text(`${this.paramPage + 1} / 2`)
          .fontSize(12)
          .fontColor('#6B6B6B')
          .width(64)
          .textAlign(TextAlign.Center)
        Button('下一页', { type: ButtonType.Normal })
          .height(36)
          .layoutWeight(1)
          .fontSize(13)
          .fontColor('#111111')
          .backgroundColor('#FFFFFF')
          .borderRadius(0)
          .border({ width: 1, color: '#111111' })
          .enabled(this.paramPage < 1)
          .onClick((): void => {
            if (this.paramPage < 1) {
              this.paramPage = this.paramPage + 1;
            }
          })
      }
      .width('100%')
      .padding({ left: 16, right: 16, top: 6, bottom: 10 })
    }
    .width('100%')
    .height(this.paramPanelHeight)
    .backgroundColor('#FFFFFF')
    .border({ width: { top: 2 }, color: '#111111' })
  }

  @Builder
  pageBasic() {
    Column() {
      Text('色彩模式')
        .fontSize(12).fontColor('#6B6B6B').width('100%').margin({ top: 4, bottom: 6 })
      Row() {
        Button('彩色', { type: ButtonType.Normal })
          .height(36).layoutWeight(1).fontSize(13).borderRadius(0)
          .border({ width: 2, color: '#111111' })
          .backgroundColor(this.outputMode === 0 ? '#111111' : '#FFFFFF')
          .fontColor(this.outputMode === 0 ? '#FFFFFF' : '#111111')
          .onClick((): void => {
            this.outputMode = 0;
            this.onParamChanged();
          })
        Button('灰度', { type: ButtonType.Normal })
          .height(36).layoutWeight(1).fontSize(13).borderRadius(0).margin({ left: 8 })
          .border({ width: 2, color: '#111111' })
          .backgroundColor(this.outputMode === 1 ? '#111111' : '#FFFFFF')
          .fontColor(this.outputMode === 1 ? '#FFFFFF' : '#111111')
          .onClick((): void => {
            this.outputMode = 1;
            this.onParamChanged();
          })
        Button('黑白', { type: ButtonType.Normal })
          .height(36).layoutWeight(1).fontSize(13).borderRadius(0).margin({ left: 8 })
          .border({ width: 2, color: '#111111' })
          .backgroundColor(this.outputMode === 2 ? '#111111' : '#FFFFFF')
          .fontColor(this.outputMode === 2 ? '#FFFFFF' : '#111111')
          .onClick((): void => {
            this.outputMode = 2;
            this.onParamChanged();
          })
      }
      .width('100%')

      Text('旋转')
        .fontSize(12).fontColor('#6B6B6B').width('100%').margin({ top: 12, bottom: 6 })
      Row() {
        Button('0°', { type: ButtonType.Normal })
          .height(36).layoutWeight(1).fontSize(13).borderRadius(0)
          .border({ width: 2, color: '#111111' })
          .backgroundColor(this.rotationDeg === 0 ? '#111111' : '#FFFFFF')
          .fontColor(this.rotationDeg === 0 ? '#FFFFFF' : '#111111')
          .onClick((): void => {
            this.rotationDeg = 0;
            this.onParamChanged();
          })
        Button('90°', { type: ButtonType.Normal })
          .height(36).layoutWeight(1).fontSize(13).borderRadius(0).margin({ left: 8 })
          .border({ width: 2, color: '#111111' })
          .backgroundColor(this.rotationDeg === 90 ? '#111111' : '#FFFFFF')
          .fontColor(this.rotationDeg === 90 ? '#FFFFFF' : '#111111')
          .onClick((): void => {
            this.rotationDeg = 90;
            this.onParamChanged();
          })
        Button('180°', { type: ButtonType.Normal })
          .height(36).layoutWeight(1).fontSize(13).borderRadius(0).margin({ left: 8 })
          .border({ width: 2, color: '#111111' })
          .backgroundColor(this.rotationDeg === 180 ? '#111111' : '#FFFFFF')
          .fontColor(this.rotationDeg === 180 ? '#FFFFFF' : '#111111')
          .onClick((): void => {
            this.rotationDeg = 180;
            this.onParamChanged();
          })
        Button('270°', { type: ButtonType.Normal })
          .height(36).layoutWeight(1).fontSize(13).borderRadius(0).margin({ left: 8 })
          .border({ width: 2, color: '#111111' })
          .backgroundColor(this.rotationDeg === 270 ? '#111111' : '#FFFFFF')
          .fontColor(this.rotationDeg === 270 ? '#FFFFFF' : '#111111')
          .onClick((): void => {
            this.rotationDeg = 270;
            this.onParamChanged();
          })
      }
      .width('100%')

      Row() {
        Text('亮度').fontSize(12).width(56).fontColor('#111111')
        Slider({ value: this.colorBrightness, min: -50, max: 50, step: 1 })
          .layoutWeight(1)
          .blockColor('#111111').trackColor('#D9D9D9').selectedColor('#111111')
          .onChange((value: number): void => {
            this.colorBrightness = value;
            this.onParamChanged();
          })
        Text(`${this.colorBrightness}`).fontSize(12).width(40).textAlign(TextAlign.End).fontColor('#6B6B6B')
      }
      .width('100%').height(34).margin({ top: 10 })

      Row() {
        Text('对比度').fontSize(12).width(56).fontColor('#111111')
        Slider({ value: this.colorContrast, min: -80, max: 300, step: 1 })
          .layoutWeight(1)
          .blockColor('#111111').trackColor('#D9D9D9').selectedColor('#111111')
          .onChange((value: number): void => {
            this.colorContrast = value;
            this.onParamChanged();
          })
        Text(`${this.colorContrast}`).fontSize(12).width(40).textAlign(TextAlign.End).fontColor('#6B6B6B')
      }
      .width('100%').height(34)

      if (this.outputMode === 0) {
        Row() {
          Text('饱和度').fontSize(12).width(56).fontColor('#111111')
          Slider({ value: this.colorSaturation, min: -100, max: 100, step: 1 })
            .layoutWeight(1)
            .blockColor('#111111').trackColor('#D9D9D9').selectedColor('#111111')
            .onChange((value: number): void => {
              this.colorSaturation = value;
              this.onParamChanged();
            })
          Text(`${this.colorSaturation}`).fontSize(12).width(40).textAlign(TextAlign.End).fontColor('#6B6B6B')
        }
        .width('100%').height(34)
      } else if (this.outputMode === 2) {
        Row() {
          Text('黑白阈值').fontSize(12).width(56).fontColor('#111111')
          Slider({ value: this.bwThresholdOffset, min: -80, max: 80, step: 1 })
            .layoutWeight(1)
            .blockColor('#111111').trackColor('#D9D9D9').selectedColor('#111111')
            .onChange((value: number): void => {
              this.bwThresholdOffset = value;
              this.onParamChanged();
            })
          Text(`${this.bwThresholdOffset}`).fontSize(12).width(40).textAlign(TextAlign.End).fontColor('#6B6B6B')
        }
        .width('100%').height(34)
        Text('阈值越小→黑字越粗；越大→白底越干净')
          .fontSize(10).fontColor('#9A9A9A').width('100%').margin({ top: 2 })
      } else {
        Text('灰度输出时饱和度不参与显示')
          .fontSize(10).fontColor('#9A9A9A').width('100%').margin({ top: 4 })
      }
    }
    .width('100%')
    .padding({ left: 16, right: 16, bottom: 10 })
  }

  @Builder
  pageAdvanced() {
    Column() {
      Text('输出比例')
        .fontSize(12).fontColor('#6B6B6B').width('100%').margin({ top: 4, bottom: 6 })
      Row() {
        Button('自动', { type: ButtonType.Normal })
          .height(36).layoutWeight(1).fontSize(13).borderRadius(0)
          .border({ width: 2, color: '#111111' })
          .backgroundColor(this.aspectMode === 0 ? '#111111' : '#FFFFFF')
          .fontColor(this.aspectMode === 0 ? '#FFFFFF' : '#111111')
          .onClick((): void => {
            this.aspectMode = 0;
            this.onParamChanged();
          })
        Button('A4 竖', { type: ButtonType.Normal })
          .height(36).layoutWeight(1).fontSize(13).borderRadius(0).margin({ left: 8 })
          .border({ width: 2, color: '#111111' })
          .backgroundColor(this.aspectMode === 1 ? '#111111' : '#FFFFFF')
          .fontColor(this.aspectMode === 1 ? '#FFFFFF' : '#111111')
          .onClick((): void => {
            this.aspectMode = 1;
            this.onParamChanged();
          })
        Button('A4 横', { type: ButtonType.Normal })
          .height(36).layoutWeight(1).fontSize(13).borderRadius(0).margin({ left: 8 })
          .border({ width: 2, color: '#111111' })
          .backgroundColor(this.aspectMode === 2 ? '#111111' : '#FFFFFF')
          .fontColor(this.aspectMode === 2 ? '#FFFFFF' : '#111111')
          .onClick((): void => {
            this.aspectMode = 2;
            this.onParamChanged();
          })
      }
      .width('100%')

      Row() {
        Text('Gamma').fontSize(12).width(56).fontColor('#111111')
        Slider({ value: this.colorGamma, min: 0.5, max: 2.0, step: 0.05 })
          .layoutWeight(1)
          .blockColor('#111111').trackColor('#D9D9D9').selectedColor('#111111')
          .onChange((value: number): void => {
            this.colorGamma = value;
            this.onParamChanged();
          })
        Text(this.colorGamma.toFixed(2)).fontSize(12).width(40).textAlign(TextAlign.End).fontColor('#6B6B6B')
      }
      .width('100%').height(34).margin({ top: 10 })

      Row() {
        Text('白平衡').fontSize(12).width(56).fontColor('#111111')
        Slider({ value: this.wbStrength, min: 0, max: 1, step: 0.05 })
          .layoutWeight(1)
          .blockColor('#111111').trackColor('#D9D9D9').selectedColor('#111111')
          .onChange((value: number): void => {
            this.wbStrength = value;
            this.onParamChanged();
          })
        Text(`${Math.round(this.wbStrength * 100)}%`).fontSize(12).width(40).textAlign(TextAlign.End).fontColor('#6B6B6B')
      }
      .width('100%').height(34)
      Text('白平衡是灰度世界自动校正：彩色底纹/彩纸文档建议保持 0%，避免背景偏色；偏色照片再调高。')
        .fontSize(10).fontColor('#9A9A9A').width('100%').margin({ top: 2 })

      Text('导出长边')
        .fontSize(12).fontColor('#6B6B6B').width('100%').margin({ top: 12, bottom: 6 })
      Row() {
        Button('1600', { type: ButtonType.Normal })
          .height(36).layoutWeight(1).fontSize(13).borderRadius(0)
          .border({ width: 2, color: '#111111' })
          .backgroundColor(this.exportLongSide === 1600 ? '#111111' : '#FFFFFF')
          .fontColor(this.exportLongSide === 1600 ? '#FFFFFF' : '#111111')
          .onClick((): void => { this.exportLongSide = 1600; })
        Button('2600', { type: ButtonType.Normal })
          .height(36).layoutWeight(1).fontSize(13).borderRadius(0).margin({ left: 8 })
          .border({ width: 2, color: '#111111' })
          .backgroundColor(this.exportLongSide === 2600 ? '#111111' : '#FFFFFF')
          .fontColor(this.exportLongSide === 2600 ? '#FFFFFF' : '#111111')
          .onClick((): void => { this.exportLongSide = 2600; })
        Button('3200', { type: ButtonType.Normal })
          .height(36).layoutWeight(1).fontSize(13).borderRadius(0).margin({ left: 8 })
          .border({ width: 2, color: '#111111' })
          .backgroundColor(this.exportLongSide === 3200 ? '#111111' : '#FFFFFF')
          .fontColor(this.exportLongSide === 3200 ? '#FFFFFF' : '#111111')
          .onClick((): void => { this.exportLongSide = 3200; })
      }
      .width('100%')

      Text('提示：基础页只放最常用项；黑白/灰度的饱和度不生效。')
        .fontSize(10).fontColor('#9A9A9A').width('100%').margin({ top: 14, bottom: 10 })
    }
    .width('100%')
    .padding({ left: 16, right: 16, bottom: 10 })
  }

  build() {
    Column() {
      // 顶部品牌栏
      Row() {
        Column() {
          Text('匠准扫描')
            .fontSize(22)
            .fontWeight(FontWeight.Bold)
            .fontColor('#111111')
            .letterSpacing(1)
          Text('TWEAK SCAN')
            .fontSize(10)
            .fontWeight(FontWeight.Bold)
            .fontColor('#6B6B6B')
            .letterSpacing(2)
            .margin({ top: 2 })
        }
        .alignItems(HorizontalAlign.Start)
        Blank()
        Text('v0.6.8 · 默认黑白')
          .fontSize(12)
          .fontColor('#6B6B6B')
      }
      .width('100%')
      .padding({ left: 16, right: 16, top: 10, bottom: 10 })

      // 页眉下的固定 2vp 黑线：加载时变成进度条，避免布局跳动
      Row() {
        if (this.showLoading) {
          Row() {
            Row()
              .width(`${this.loadingProgress}%`)
              .height(2)
              .backgroundColor('#111111')
          }
          .width('100%')
          .height(2)
          .backgroundColor('#D9D9D9')
        } else {
          Row().width('100%').height(2).backgroundColor('#111111')
        }
      }
      .width('100%')
      .height(2)

      // 取景区（外层 Column 负责左右安全边距）
      Column() {
        Stack() {
        if (this.mode === 2 && this.resultPm !== undefined) {
          Image(this.resultPm)
            .objectFit(ImageFit.Contain)
            .width('100%')
            .height('100%')
        } else if (this.mode === 1) {
          if (this.previewPm !== undefined) {
            Image(this.previewPm)
              .objectFit(ImageFit.Contain)
              .width('100%')
              .height('100%')
              .hitTestBehavior(HitTestMode.None)
          } else {
            Image(this.imageUri)
              .objectFit(ImageFit.Contain)
              .width('100%')
              .height('100%')
              .hitTestBehavior(HitTestMode.None)
          }
          Canvas(this.ctx)
            .width('100%')
            .height('100%')
            .hitTestBehavior(HitTestMode.None)
            .onReady((): void => {
              this.drawOverlay();
            })
          if (this.loupeVisible && this.previewPm !== undefined) {
            Stack() {
              Image(this.previewPm)
                .width(this.loupeImgW)
                .height(this.loupeImgH)
                .objectFit(ImageFit.Fill)
                .position({ x: this.loupeImgX, y: this.loupeImgY })
              Row()
                .width(LOUPE_SIZE)
                .height(1)
                .backgroundColor('#111111')
                .position({ x: 0, y: LOUPE_SIZE / 2 })
              Column()
                .width(1)
                .height(LOUPE_SIZE)
                .backgroundColor('#111111')
                .position({ x: LOUPE_SIZE / 2, y: 0 })
              Row()
                .width(10)
                .height(10)
                .border({ width: 2, color: '#111111' })
                .position({ x: LOUPE_SIZE / 2 - 5, y: LOUPE_SIZE / 2 - 5 })
              Text(this.loupeCoord)
                .width(LOUPE_SIZE)
                .height(18)
                .fontSize(11)
                .fontColor('#111111')
                .backgroundColor('rgba(255,255,255,0.92)')
                .textAlign(TextAlign.Start)
                .padding({ left: 6, top: 3 })
                .position({ x: 0, y: LOUPE_SIZE - 18 })
            }
            .width(LOUPE_SIZE)
            .height(LOUPE_SIZE)
            .backgroundColor('#FFFFFF')
            .clip(true)
            .border({ width: 2, color: '#111111' })
            .position({ x: this.loupeX, y: this.loupeY })
            .hitTestBehavior(HitTestMode.None)
          }
        } else {
          Column() {
            Text('暂无文档')
              .fontSize(18)
              .fontWeight(FontWeight.Bold)
              .fontColor('#111111')
            Text('选择一张照片，手动标定四角后校正')
              .fontSize(12)
              .fontColor('#6B6B6B')
              .margin({ top: 8 })
          }
          .justifyContent(FlexAlign.Center)
          .width('100%')
          .height('100%')
        }

        // L 形取景角标
        Column() {
          Row() {
            Text('').width(18).height(18).border({ width: { left: 2, top: 2 }, color: '#111111' })
            Blank()
            Text('').width(18).height(18).border({ width: { right: 2, top: 2 }, color: '#111111' })
          }
          .width('100%')
          Blank()
          Row() {
            Text('').width(18).height(18).border({ width: { left: 2, bottom: 2 }, color: '#111111' })
            Blank()
            Text('').width(18).height(18).border({ width: { right: 2, bottom: 2 }, color: '#111111' })
          }
          .width('100%')
        }
        .width('100%')
        .height('100%')
        .padding(8)
        .hitTestBehavior(HitTestMode.None)

      }
        .width('100%')
        .height('100%')
        .border({ width: 2, color: '#111111' })
        .backgroundColor('#F2F2F2')
        .onAreaChange((oldValue: Area, newValue: Area): void => {
          this.displayW = newValue.width as number;
          this.displayH = newValue.height as number;
          this.drawOverlay();
        })
        .onTouch((event: TouchEvent): void => {
          this.handleTouch(event);
        })
      }
      .layoutWeight(1)
      .width('100%')
      .padding({ left: VIEWPORT_SIDE_MARGIN, right: VIEWPORT_SIDE_MARGIN, top: 10, bottom: 6 })

      if (this.mode === 2) {
        this.paramPanel()
      }

      // 状态行
      Row() {
        Text(this.statusText)
          .fontSize(12)
          .fontColor('#6B6B6B')
          .maxLines(2)
          .textOverflow({ overflow: TextOverflow.Ellipsis })
      }
      .width('100%')
      .height(36)
      .padding({ left: 16, right: 16 })

      // 底部操作
      Row() {
        if (this.mode === 2) {
          Button('返回编辑', { type: ButtonType.Normal })
            .height(48)
            .layoutWeight(1)
            .fontSize(16)
            .fontColor('#111111')
            .backgroundColor('#FFFFFF')
            .borderRadius(0)
            .border({ width: 2, color: '#111111' })
            .onClick((): void => {
              this.backToEdit();
            })
          Button('导出到相册', { type: ButtonType.Normal })
            .height(48)
            .layoutWeight(1)
            .margin({ left: 8 })
            .fontSize(15)
            .fontWeight(FontWeight.Bold)
            .fontColor('#FFFFFF')
            .backgroundColor('#111111')
            .borderRadius(0)
            .enabled(!this.busy)
            .onClick((): void => {
              this.exportImage();
            })
        } else if (this.mode === 1) {
          Button('重选图片', { type: ButtonType.Normal })
            .height(48)
            .layoutWeight(1)
            .fontSize(14)
            .fontColor('#111111')
            .backgroundColor('#FFFFFF')
            .borderRadius(0)
            .border({ width: 2, color: '#111111' })
            .enabled(!this.busy)
            .onClick((): void => {
              this.pickImage();
            })
          Button('重置四角', { type: ButtonType.Normal })
            .height(48)
            .layoutWeight(1)
            .margin({ left: 8 })
            .fontSize(14)
            .fontColor('#111111')
            .backgroundColor('#FFFFFF')
            .borderRadius(0)
            .border({ width: 2, color: '#111111' })
            .enabled(!this.busy)
            .onClick((): void => {
              this.resetCorners();
            })
          Button('应用四角', { type: ButtonType.Normal })
            .height(48)
            .layoutWeight(1)
            .margin({ left: 8 })
            .fontSize(15)
            .fontWeight(FontWeight.Bold)
            .fontColor('#FFFFFF')
            .backgroundColor('#111111')
            .borderRadius(0)
            .enabled(!this.busy)
            .onClick((): void => {
              this.applyWarp();
            })
        } else {
          Button('选择图片', { type: ButtonType.Normal })
            .height(48)
            .layoutWeight(1)
            .fontSize(16)
            .fontWeight(FontWeight.Bold)
            .fontColor('#FFFFFF')
            .backgroundColor('#111111')
            .borderRadius(0)
            .enabled(!this.busy)
            .onClick((): void => {
              this.pickImage();
            })
          Button('关于', { type: ButtonType.Normal })
            .height(48)
            .layoutWeight(1)
            .margin({ left: 8 })
            .fontSize(16)
            .fontColor('#111111')
            .backgroundColor('#FFFFFF')
            .borderRadius(0)
            .border({ width: 2, color: '#111111' })
            .onClick((): void => {
              this.statusText = '匠准扫描 TweakScan · 无 AI · 手动四角 · 本地处理';
            })
        }
      }
      .width('100%')
      .padding({ left: 16, right: 16, top: 8, bottom: 16 })
    }
    .width('100%')
    .height('100%')
    .backgroundColor('#FFFFFF')
  }
}
