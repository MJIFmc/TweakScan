/**
 * 透视校正数学（纯 ArkTS，无第三方依赖）。
 *
 * 输入输出坐标约定：
 *  - quad: 原图上 4 个角点，顺序 [左上, 右上, 右下, 左下]；
 *  - 输出图: width × height，同样四角对应 [左上, 右上, 右下, 左下]。
 *
 * 做法：解 8×8 线性方程求「输出 → 原图」的单应矩阵，再逐像素做双线性采样。
 */
export interface Pt {
  x: number;
  y: number;
}

export interface ImageRect {
  x: number;
  y: number;
  w: number;
  h: number;
  scale: number;
}

/** 两点距离 */
export function dist(a: Pt, b: Pt): number {
  const dx = a.x - b.x;
  const dy = a.y - b.y;
  return Math.sqrt(dx * dx + dy * dy);
}

/**
 * 求单应矩阵 H，使 H * [from.x, from.y, 1]^T 与 [to.x, to.y, 1]^T 共线。
 * 返回 h[0..7]，隐含 h[8]=1；奇异时返回 null。
 */
export function solveHomography(from: Pt[], to: Pt[]): number[] | null {
  if (from.length < 4 || to.length < 4) {
    return null;
  }
  const A: number[][] = [];
  const b: number[] = [];
  for (let i = 0; i < 4; i++) {
    const u = from[i].x;
    const v = from[i].y;
    const x = to[i].x;
    const y = to[i].y;
    A.push([u, v, 1, 0, 0, 0, -u * x, -v * x]);
    b.push(x);
    A.push([0, 0, 0, u, v, 1, -u * y, -v * y]);
    b.push(y);
  }
  // 高斯消元（部分主元）
  for (let col = 0; col < 8; col++) {
    let pivot = col;
    let best = Math.abs(A[col][col]);
    for (let row = col + 1; row < 8; row++) {
      const val = Math.abs(A[row][col]);
      if (val > best) {
        best = val;
        pivot = row;
      }
    }
    if (best < 1e-12) {
      return null;
    }
    if (pivot !== col) {
      const tmpRow = A[col];
      A[col] = A[pivot];
      A[pivot] = tmpRow;
      const tmpB = b[col];
      b[col] = b[pivot];
      b[pivot] = tmpB;
    }
    const div = A[col][col];
    for (let j = col; j < 8; j++) {
      A[col][j] = A[col][j] / div;
    }
    b[col] = b[col] / div;
    for (let row = 0; row < 8; row++) {
      if (row === col) {
        continue;
      }
      const factor = A[row][col];
      if (Math.abs(factor) < 1e-15) {
        continue;
      }
      for (let j = col; j < 8; j++) {
        A[row][j] = A[row][j] - factor * A[col][j];
      }
      b[row] = b[row] - factor * b[col];
    }
  }
  return b;
}

/**
 * 将原图 RGBA 像素按 quad 做透视校正，输出 outputW × outputH 的 RGBA。
 * 输入 source: RGBA_8888 像素，长度 = sw*sh*4。
 */
export function warpRgba(
  source: Uint8Array,
  sw: number,
  sh: number,
  quad: Pt[],
  outputW: number,
  outputH: number
): Uint8Array {
  const out = new Uint8Array(outputW * outputH * 4);
  const dst: Pt[] = [
    { x: 0, y: 0 },
    { x: outputW - 1, y: 0 },
    { x: outputW - 1, y: outputH - 1 },
    { x: 0, y: outputH - 1 }
  ];
  const h = solveHomography(dst, quad);
  if (h === null) {
    return out;
  }
  let outIndex = 0;
  const maxX = sw - 1;
  const maxY = sh - 1;
  for (let v = 0; v < outputH; v++) {
    for (let u = 0; u < outputW; u++) {
      const den = h[6] * u + h[7] * v + 1;
      if (Math.abs(den) < 1e-9) {
        outIndex += 4;
        continue;
      }
      const sx = (h[0] * u + h[1] * v + h[2]) / den;
      const sy = (h[3] * u + h[4] * v + h[5]) / den;
      if (sx < 0 || sy < 0 || sx > maxX || sy > maxY) {
        out[outIndex] = 0;
        out[outIndex + 1] = 0;
        out[outIndex + 2] = 0;
        out[outIndex + 3] = 255;
        outIndex += 4;
        continue;
      }
      const x0 = Math.floor(sx);
      const y0 = Math.floor(sy);
      const x1 = Math.min(maxX, x0 + 1);
      const y1 = Math.min(maxY, y0 + 1);
      const fx = sx - x0;
      const fy = sy - y0;
      const i00 = (y0 * sw + x0) * 4;
      const i10 = (y0 * sw + x1) * 4;
      const i01 = (y1 * sw + x0) * 4;
      const i11 = (y1 * sw + x1) * 4;
      for (let c = 0; c < 4; c++) {
        const top = source[i00 + c] * (1 - fx) + source[i10 + c] * fx;
        const bottom = source[i01 + c] * (1 - fx) + source[i11 + c] * fx;
        const value = top * (1 - fy) + bottom * fy;
        out[outIndex + c] = Math.max(0, Math.min(255, Math.round(value)));
      }
      out[outIndex + 3] = 255;
      outIndex += 4;
    }
  }
  return out;
}

export interface RotatedImage {
  data: Uint8Array;
  width: number;
  height: number;
}

/**
 * 顺时针旋转 RGBA 图像 0/90/180/270 度；返回新 buffer（不修改输入）。
 */
export function rotateRgba(src: Uint8Array, w: number, h: number, degrees: number): RotatedImage {
  const deg = ((degrees % 360) + 360) % 360;
  if (deg === 0) {
    return { data: src, width: w, height: h };
  }
  if (deg === 180) {
    const out = new Uint8Array(w * h * 4);
    const last = w * h - 1;
    for (let i = 0; i < w * h; i++) {
      const si = i * 4;
      const di = (last - i) * 4;
      out[di] = src[si];
      out[di + 1] = src[si + 1];
      out[di + 2] = src[si + 2];
      out[di + 3] = src[si + 3];
    }
    return { data: out, width: w, height: h };
  }
  const outW = h;
  const outH = w;
  const out = new Uint8Array(outW * outH * 4);
  for (let y = 0; y < h; y++) {
    for (let x = 0; x < w; x++) {
      const si = (y * w + x) * 4;
      let dx: number;
      let dy: number;
      if (deg === 90) {
        dx = h - 1 - y;
        dy = x;
      } else {
        dx = y;
        dy = w - 1 - x;
      }
      const di = (dy * outW + dx) * 4;
      out[di] = src[si];
      out[di + 1] = src[si + 1];
      out[di + 2] = src[si + 2];
      out[di + 3] = src[si + 3];
    }
  }
  return { data: out, width: outW, height: outH };
}

/**
 * HarmonyOS 的 image.createPixelMap 对输入 buffer 实际按 BGRA 流解释（即使 options 写 RGBA_8888），
 * 而 readPixelsToBuffer 返回的是 RGBA；在创建输出 PixelMap 前把 R/B 交换为 BGRA 顺序。
 * 灰度/黑白输出时 R=G=B，交换无影响。
 */
export function swapRedBlueChannels(bytes: Uint8Array): void {
  const total = Math.floor(bytes.length / 4) * 4;
  for (let i = 0; i < total; i += 4) {
    const r = bytes[i];
    bytes[i] = bytes[i + 2];
    bytes[i + 2] = r;
  }
}
