/**
 * 色彩/光照/输出模式增强（纯 ArkTS，RGBA_8888 原地处理）。
 *
 * 参数刻意保持少量、可手调：白平衡、亮度、对比度、饱和度、Gamma、输出模式（彩色/灰度/黑白）。
 * 去阴影/CLAHE/锐化等后续增量补齐。
 */
export interface EnhanceParams {
  wbStrength: number; // 0..1
  brightness: number; // -50..50
  contrast: number; // -50..50
  saturation: number; // -100..100
  gamma: number; // 0.5..2.0
  mode: number; // 0=color, 1=gray, 2=bw_otsu
  bwOffset: number; // 黑白 Otsu 阈值偏移 -80..80
}

function clamp255(v: number): number {
  return v < 0 ? 0 : (v > 255 ? 255 : Math.round(v));
}

/** 原地处理 RGBA 像素。 */
export function enhanceRgba(bytes: Uint8Array, width: number, height: number, p: EnhanceParams): void {
  const total = width * height;
  if (total <= 0 || bytes.length < total * 4) {
    return;
  }
  // 白平衡：灰度世界 + 百分位近似（简单均值即可，prototype）
  let gainR = 1;
  let gainG = 1;
  let gainB = 1;
  if (p.wbStrength > 0.001) {
    let sr = 0;
    let sg = 0;
    let sb = 0;
    const stride = Math.max(1, Math.floor(total / 200000));
    let n = 0;
    for (let i = 0; i < total; i += stride) {
      const o = i * 4;
      sr += bytes[o];
      sg += bytes[o + 1];
      sb += bytes[o + 2];
      n++;
    }
    if (n > 0) {
      const ar = sr / n;
      const ag = sg / n;
      const ab = sb / n;
      const avg = (ar + ag + ab) / 3;
      if (ar > 1 && ag > 1 && ab > 1) {
        const s = p.wbStrength;
        gainR = 1 + (avg / ar - 1) * s;
        gainG = 1 + (avg / ag - 1) * s;
        gainB = 1 + (avg / ab - 1) * s;
      }
    }
  }
  // 亮度/对比度/Gamma 合成 LUT
  const contrast = 1 + p.contrast / 100;
  const bright = p.brightness * 2.55;
  const invGamma = 1 / Math.max(0.1, p.gamma);
  const lut = new Uint8Array(256);
  for (let i = 0; i < 256; i++) {
    let v = (i - 128) * contrast + 128 + bright;
    v = v < 0 ? 0 : (v > 255 ? 255 : v);
    if (Math.abs(invGamma - 1) > 0.001) {
      v = Math.pow(v / 255, invGamma) * 255;
    }
    lut[i] = clamp255(v);
  }
  const sat = 1 + p.saturation / 100;
  const totalSafe = total;
  for (let i = 0; i < totalSafe; i++) {
    const o = i * 4;
    let r = lut[clamp255(bytes[o] * gainR)];
    let g = lut[clamp255(bytes[o + 1] * gainG)];
    let b = lut[clamp255(bytes[o + 2] * gainB)];
    if (Math.abs(sat - 1) > 0.001) {
      const luma = 0.299 * r + 0.587 * g + 0.114 * b;
      r = clamp255(luma + (r - luma) * sat);
      g = clamp255(luma + (g - luma) * sat);
      b = clamp255(luma + (b - luma) * sat);
    }
    bytes[o] = r;
    bytes[o + 1] = g;
    bytes[o + 2] = b;
    bytes[o + 3] = 255;
  }
  if (p.mode === 1 || p.mode === 2) {
    // 灰度
    const gray = new Uint8Array(total);
    const hist = new Array<number>(256).fill(0);
    for (let i = 0; i < total; i++) {
      const o = i * 4;
      const v = clamp255(0.299 * bytes[o] + 0.587 * bytes[o + 1] + 0.114 * bytes[o + 2]);
      gray[i] = v;
      hist[v]++;
    }
    let threshold = 128;
    if (p.mode === 2) {
      // Otsu
      let sum = 0;
      for (let i = 0; i < 256; i++) {
        sum += i * hist[i];
      }
      let sumB = 0;
      let wB = 0;
      let maxVar = -1;
      for (let t = 0; t < 256; t++) {
        wB += hist[t];
        if (wB === 0) {
          continue;
        }
        const wF = total - wB;
        if (wF === 0) {
          break;
        }
        sumB += t * hist[t];
        const mB = sumB / wB;
        const mF = (sum - sumB) / wF;
        const between = wB * wF * (mB - mF) * (mB - mF);
        if (between > maxVar) {
          maxVar = between;
          threshold = t;
        }
      }
      threshold = Math.max(0, Math.min(255, threshold + p.bwOffset));
    }
    for (let i = 0; i < total; i++) {
      const o = i * 4;
      const v = p.mode === 2 ? (gray[i] > threshold ? 255 : 0) : gray[i];
      bytes[o] = v;
      bytes[o + 1] = v;
      bytes[o + 2] = v;
      bytes[o + 3] = 255;
    }
  }
}
