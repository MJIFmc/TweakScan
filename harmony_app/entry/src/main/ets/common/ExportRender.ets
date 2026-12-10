/**
 * 导出渲染的 taskpool 并发函数：把透视/增强/旋转放到工作线程，
 * 避免 2600/3200px 导出阻塞主线程触发 THREAD_BLOCK 看门狗。
 */
import { Pt, warpRgba, rotateRgba, swapRedBlueChannels } from './Warp';
import { EnhanceParams, enhanceRgba } from './Enhance';

export interface ExportRenderResult {
  data: ArrayBuffer;
  width: number;
  height: number;
}

@Concurrent
export function exportRenderTask(
  srcBuf: ArrayBuffer,
  sw: number,
  sh: number,
  quadXY: Array<number>,
  outW: number,
  outH: number,
  wb: number,
  brightness: number,
  contrast: number,
  saturation: number,
  gamma: number,
  mode: number,
  bwOffset: number,
  rotation: number
): ExportRenderResult {
  const src = new Uint8Array(srcBuf);
  const quad: Pt[] = [
    { x: quadXY[0], y: quadXY[1] },
    { x: quadXY[2], y: quadXY[3] },
    { x: quadXY[4], y: quadXY[5] },
    { x: quadXY[6], y: quadXY[7] }
  ];
  const ep: EnhanceParams = {
    wbStrength: wb,
    brightness: brightness,
    contrast: contrast,
    saturation: saturation,
    gamma: gamma,
    mode: mode,
    bwOffset: bwOffset
  };
  let outBytes = warpRgba(src, sw, sh, quad, outW, outH);
  enhanceRgba(outBytes, outW, outH, ep);
  if (rotation !== 0) {
    const rotated = rotateRgba(outBytes, outW, outH, rotation);
    outBytes = rotated.data;
    outW = rotated.width;
    outH = rotated.height;
  }
  // createPixelMap 实际按 BGRA 解释 buffer
  swapRedBlueChannels(outBytes);
  return { data: outBytes.buffer as ArrayBuffer, width: outW, height: outH };
}
