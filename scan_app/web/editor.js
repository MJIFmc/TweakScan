/* ==========================================================================
   QuadEditor —— 匠准扫描 v0.2 手动四角编辑器
   · 4 个可拖拽方形手柄（左上/右上/右下/左下），pointer 事件
   · 拖动只重绘 overlay 并通过 onChange 通知外部，不自动渲染/不切页
   · 坐标换算到原图像素，越界限制在图像内
   · 拖拽放大镜（4x）+ 键盘微调（1-4 选角，方向键移动）
   ========================================================================== */
(function () {
  'use strict';

  const CORNER_LABELS = ['左上', '右上', '右下', '左下'];
  const HANDLE_HALF = 7;    // 画布 CSS px（方形手柄半边长）
  const HIT_R = 18;         // 命中半径（CSS px）
  const MAG_SIZE = 176;
  const MAG_ZOOM = 4;

  function clamp(v, a, b) { return v < a ? a : (v > b ? b : v); }
  function round1(v) { return Math.round(v * 10) / 10; }

  class QuadEditor {
    constructor(opts) {
      this.opts = opts || {};
      this.stageEl = opts.stageEl;
      this.wrapEl = opts.wrapEl;
      this.imgEl = opts.imgEl;
      this.canvasEl = opts.canvasEl;
      this.magEl = opts.magnifierEl || null;
      this.magCanvasEl = opts.magCanvasEl || null;
      this.magCoordEl = opts.magCoordEl || null;
      this.onChange = typeof opts.onChange === 'function' ? opts.onChange : null;

      this.ctx = this.canvasEl.getContext('2d');
      this.magCtx = this.magCanvasEl ? this.magCanvasEl.getContext('2d') : null;

      this.origW = 0;
      this.origH = 0;
      this.quad = null;
      this.active = 0;
      this.dragging = null;
      this.hover = -1;
      this.enabled = true;
      this._imgReady = false;
      this._imgRetried = false;
      this._dispW = 0;
      this._dispH = 0;
      this._dpr = Math.min(window.devicePixelRatio || 1, 2.5);

      this.liveEl = document.createElement('span');
      this.liveEl.className = 'sr-only';
      this.liveEl.setAttribute('aria-live', 'polite');
      this.wrapEl.appendChild(this.liveEl);

      this._bind();
      this._observe();
    }

    /* ---------------- 对外 API ---------------- */

    setImage(url, width, height) {
      this.origW = Number(width) || 0;
      this.origH = Number(height) || 0;
      this.quad = null;
      this._imgReady = false;
      this._imgRetried = false;
      this._hideMagnifier();
      this.imgEl.src = url;
      this._layout();
      this.redraw();
    }

    /** 程序化设置四角（默认四角 / 重置 / 应用后同步），不触发 onChange */
    setQuad(quad) {
      this.quad = cloneQuad(quad);
      this.redraw();
    }

    getQuad() {
      return cloneQuad(this.quad);
    }

    setEnabled(enabled) {
      this.enabled = !!enabled;
      this.canvasEl.style.cursor = enabled ? 'crosshair' : 'default';
      this.wrapEl.classList.toggle('is-disabled', !enabled);
    }

    refreshLayout() {
      this._layout();
      this.redraw();
    }

    /* ---------------- 初始化 ---------------- */

    _bind() {
      this.imgEl.addEventListener('load', () => {
        this._imgReady = true;
        this._imgRetried = false;
        this._layout();
        this.redraw();
        if (typeof this.opts.onImageLoad === 'function') this.opts.onImageLoad();
      });
      this.imgEl.addEventListener('error', () => {
        this._imgReady = false;
        this.redraw();
        if (!this._imgRetried) {
          this._imgRetried = true;
          const src = this.imgEl.getAttribute('src') || '';
          window.setTimeout(() => {
            if (src) this.imgEl.src = src + (src.indexOf('?') >= 0 ? '&' : '?') + 'retry=1';
          }, 450);
          return;
        }
        this._imgRetried = false;
        if (typeof this.opts.onImageError === 'function') this.opts.onImageError();
      });

      this.canvasEl.addEventListener('pointerdown', (e) => this._onPointerDown(e));
      this.canvasEl.addEventListener('pointermove', (e) => this._onPointerMove(e));
      this.canvasEl.addEventListener('pointerup', (e) => this._onPointerUp(e));
      this.canvasEl.addEventListener('pointercancel', (e) => this._onPointerUp(e));
      this.canvasEl.addEventListener('lostpointercapture', () => this._endDrag(false));
      this.canvasEl.addEventListener('pointerleave', () => {
        if (this.dragging == null) {
          this.hover = -1;
          this.canvasEl.style.cursor = this.enabled ? 'crosshair' : 'default';
          this.redraw();
        }
      });
      this.canvasEl.addEventListener('keydown', (e) => this._onKeyDown(e));
      this.canvasEl.addEventListener('focus', () => this.redraw());
      this.canvasEl.addEventListener('blur', () => this.redraw());
      window.addEventListener('resize', () => this.refreshLayout());
    }

    _observe() {
      if (typeof ResizeObserver === 'function') {
        this._ro = new ResizeObserver(() => {
          if (this._layout()) this.redraw();
        });
        this._ro.observe(this.stageEl);
      }
    }

    /* ---------------- 布局 ---------------- */

    _layout() {
      if (!this.origW || !this.origH) return false;
      const stage = this.stageEl;
      const rect = stage.getBoundingClientRect();
      const cs = window.getComputedStyle(stage);
      const padX = (parseFloat(cs.paddingLeft) || 0) + (parseFloat(cs.paddingRight) || 0);
      const padY = (parseFloat(cs.paddingTop) || 0) + (parseFloat(cs.paddingBottom) || 0);
      const availW = Math.max(40, rect.width - padX);
      const availH = Math.max(40, rect.height - padY);
      const scale = Math.min(availW / this.origW, availH / this.origH);
      const dispW = Math.max(1, Math.round(this.origW * scale));
      const dispH = Math.max(1, Math.round(this.origH * scale));
      if (dispW === this._dispW && dispH === this._dispH &&
          this.canvasEl.width === Math.round(dispW * this._dpr)) {
        return false;
      }
      this._dispW = dispW;
      this._dispH = dispH;
      this.imgEl.style.width = dispW + 'px';
      this.imgEl.style.height = dispH + 'px';
      this.canvasEl.width = Math.round(dispW * this._dpr);
      this.canvasEl.height = Math.round(dispH * this._dpr);
      return true;
    }

    /* ---------------- 坐标换算 ---------------- */

    _toDisplay(pt) {
      if (!this._dispW || !this._dispH) return [0, 0];
      return [(pt[0] / this.origW) * this._dispW, (pt[1] / this.origH) * this._dispH];
    }

    _fromClient(clientX, clientY) {
      const rect = this.canvasEl.getBoundingClientRect();
      const x = rect.width ? ((clientX - rect.left) / rect.width) * this.origW : 0;
      const y = rect.height ? ((clientY - rect.top) / rect.height) * this.origH : 0;
      return [clamp(x, 0, this.origW), clamp(y, 0, this.origH)];
    }

    _hitTest(displayX, displayY) {
      if (!this.quad) return -1;
      let best = -1;
      let bestD = HIT_R * HIT_R;
      for (let i = 0; i < 4; i++) {
        const p = this._toDisplay(this.quad[i]);
        const dx = p[0] - displayX;
        const dy = p[1] - displayY;
        const d = dx * dx + dy * dy;
        if (d <= bestD) { bestD = d; best = i; }
      }
      return best;
    }

    /* ---------------- 指针交互（只更新本地 overlay） ---------------- */

    _onPointerDown(e) {
      if (!this.enabled || !this.quad || !this._imgReady) return;
      if (e.button != null && e.button !== 0) return;
      const rect = this.canvasEl.getBoundingClientRect();
      const idx = this._hitTest(e.clientX - rect.left, e.clientY - rect.top);
      if (idx < 0) return;
      e.preventDefault();
      this.dragging = idx;
      this.active = idx;
      this.hover = idx;
      try { this.canvasEl.setPointerCapture(e.pointerId); } catch (err) { /* 忽略 */ }
      this.canvasEl.style.cursor = 'grabbing';
      this._showMagnifier(e.clientX, e.clientY);
      this.redraw();
    }

    _onPointerMove(e) {
      if (!this.quad || !this._imgReady) return;
      if (this.dragging != null) {
        const pt = this._fromClient(e.clientX, e.clientY);
        this.quad[this.dragging] = [round1(pt[0]), round1(pt[1])];
        this.redraw();
        this._updateMagnifier(e.clientX, e.clientY);
        this._emitChange();
        return;
      }
      const rect = this.canvasEl.getBoundingClientRect();
      const idx = this._hitTest(e.clientX - rect.left, e.clientY - rect.top);
      if (idx !== this.hover) {
        this.hover = idx;
        this.canvasEl.style.cursor = idx >= 0 ? 'grab' : (this.enabled ? 'crosshair' : 'default');
        this.redraw();
      }
    }

    _onPointerUp(e) {
      if (this.dragging == null) return;
      this._endDrag(true);
      try { this.canvasEl.releasePointerCapture(e.pointerId); } catch (err) { /* 忽略 */ }
    }

    _endDrag(notify) {
      if (this.dragging == null) return;
      this.dragging = null;
      this._hideMagnifier();
      this.hover = -1;
      this.canvasEl.style.cursor = this.enabled ? 'crosshair' : 'default';
      this.redraw();
      if (notify) this._emitChange();
    }

    _onKeyDown(e) {
      if (!this.quad || !this.enabled) return;
      if (e.key >= '1' && e.key <= '4') {
        this.active = Number(e.key) - 1;
        e.preventDefault();
        this._announce();
        this.redraw();
        return;
      }
      const dirs = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };
      const d = dirs[e.key];
      if (!d) return;
      e.preventDefault();
      const step = e.shiftKey ? 10 : 1;
      const p = this.quad[this.active];
      this.quad[this.active] = [
        round1(clamp(p[0] + d[0] * step, 0, this.origW)),
        round1(clamp(p[1] + d[1] * step, 0, this.origH))
      ];
      this._announce();
      this.redraw();
      this._emitChange();
    }

    _announce() {
      if (!this.quad) return;
      const p = this.quad[this.active];
      this.liveEl.textContent = '当前角点 ' + CORNER_LABELS[this.active] + '，坐标 ' +
        Math.round(p[0]) + '，' + Math.round(p[1]);
    }

    _emitChange() {
      if (this.onChange && this.quad) this.onChange(this.getQuad());
    }

    /* ---------------- 放大镜 ---------------- */

    _showMagnifier(clientX, clientY) {
      if (!this.magEl || !this.magCtx || !this._imgReady) return;
      this.magEl.hidden = false;
      this._updateMagnifier(clientX, clientY);
    }

    _hideMagnifier() {
      if (this.magEl) this.magEl.hidden = true;
    }

    _updateMagnifier(clientX, clientY) {
      if (!this.magEl || this.magEl.hidden || !this.quad || this.dragging == null) return;
      const img = this.imgEl;
      if (!img.naturalWidth || !this._dispW) return;

      const dpr = this._dpr;
      const magCanvas = this.magCanvasEl;
      const cssSize = magCanvas.clientWidth || MAG_SIZE;
      const pix = Math.round(cssSize * dpr);
      if (magCanvas.width !== pix || magCanvas.height !== pix) {
        magCanvas.width = pix;
        magCanvas.height = pix;
      }
      const ctx = this.magCtx;
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(0, 0, magCanvas.width, magCanvas.height);

      const pt = this.quad[this.dragging];
      const previewScaleX = img.naturalWidth / this.origW;
      const previewScaleY = img.naturalHeight / this.origH;
      const cx = pt[0] * previewScaleX;
      const cy = pt[1] * previewScaleY;

      const dispPerPixX = img.naturalWidth / this._dispW;
      const dispPerPixY = img.naturalHeight / this._dispH;
      const srcHalfW = (cssSize / MAG_ZOOM / 2) * dispPerPixX;
      const srcHalfH = (cssSize / MAG_ZOOM / 2) * dispPerPixY;
      const sx = cx - srcHalfW;
      const sy = cy - srcHalfH;
      const sw = srcHalfW * 2;
      const sh = srcHalfH * 2;

      ctx.imageSmoothingEnabled = true;
      try {
        ctx.drawImage(img, sx, sy, sw, sh, 0, 0, pix, pix);
      } catch (err) { /* 图像未就绪 */ }

      const magX = (px) => ((px - sx) / srcHalfW) * (pix / 2);
      const magY = (py) => ((py - sy) / srcHalfH) * (pix / 2);
      const cornerMag = [magX(cx), magY(cy)];
      const prev = (this.dragging + 3) % 4;
      const next = (this.dragging + 1) % 4;

      // 两条相邻边
      ctx.lineWidth = 2 * dpr;
      ctx.strokeStyle = '#111111';
      for (const nIdx of [prev, next]) {
        const n = this.quad[nIdx];
        ctx.beginPath();
        ctx.moveTo(cornerMag[0], cornerMag[1]);
        ctx.lineTo(magX(n[0] * previewScaleX), magY(n[1] * previewScaleY));
        ctx.stroke();
      }

      // 十字线（白衬底 + 黑线，保证任何底图上可读）
      ctx.strokeStyle = '#ffffff';
      ctx.lineWidth = 4 * dpr;
      ctx.beginPath();
      ctx.moveTo(cornerMag[0], 0); ctx.lineTo(cornerMag[0], pix);
      ctx.moveTo(0, cornerMag[1]); ctx.lineTo(pix, cornerMag[1]);
      ctx.stroke();
      ctx.strokeStyle = '#111111';
      ctx.lineWidth = 1.5 * dpr;
      ctx.beginPath();
      ctx.moveTo(cornerMag[0], 0); ctx.lineTo(cornerMag[0], pix);
      ctx.moveTo(0, cornerMag[1]); ctx.lineTo(pix, cornerMag[1]);
      ctx.stroke();

      // 角点标记（方形）
      const hs = 5 * dpr;
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(cornerMag[0] - hs, cornerMag[1] - hs, hs * 2, hs * 2);
      ctx.lineWidth = 2 * dpr;
      ctx.strokeStyle = '#111111';
      ctx.strokeRect(cornerMag[0] - hs, cornerMag[1] - hs, hs * 2, hs * 2);

      // 定位（屏幕空间）
      const el = this.magEl;
      const rect = el.getBoundingClientRect();
      const w = rect.width || 188;
      const h = rect.height || 220;
      let left = clientX + 24;
      let top = clientY - h * 0.5;
      if (left + w > window.innerWidth - 12) left = clientX - w - 24;
      if (left < 12) left = 12;
      if (top < 12) top = 12;
      if (top + h > window.innerHeight - 12) top = window.innerHeight - h - 12;
      el.style.left = Math.round(left) + 'px';
      el.style.top = Math.round(top) + 'px';

      if (this.magCoordEl) {
        this.magCoordEl.textContent = CORNER_LABELS[this.dragging] + ' · ' +
          Math.round(pt[0]) + ', ' + Math.round(pt[1]) + ' px';
      }
    }

    /* ---------------- 绘制（黑线 / 方形手柄 / 黑底标签） ---------------- */

    redraw() {
      const ctx = this.ctx;
      const canvas = this.canvasEl;
      const dpr = this._dpr;
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      if (!this._dispW || !this._dispH || !this.quad) return;

      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      const W = this._dispW;
      const H = this._dispH;
      const pts = this.quad.map((p) => this._toDisplay(p));

      // 四角形外压暗（中性灰，非渐变）
      ctx.save();
      ctx.beginPath();
      ctx.rect(0, 0, W, H);
      ctx.moveTo(pts[0][0], pts[0][1]);
      for (let i = 1; i < 4; i++) ctx.lineTo(pts[i][0], pts[i][1]);
      ctx.closePath();
      ctx.fillStyle = this.enabled ? 'rgba(17, 17, 17, 0.18)' : 'rgba(17, 17, 17, 0.10)';
      ctx.fill('evenodd');
      ctx.restore();

      // 四边形边线（2px 黑）
      ctx.beginPath();
      ctx.moveTo(pts[0][0], pts[0][1]);
      for (let i = 1; i < 4; i++) ctx.lineTo(pts[i][0], pts[i][1]);
      ctx.closePath();
      ctx.lineJoin = 'miter';
      ctx.lineWidth = 2;
      ctx.strokeStyle = '#111111';
      ctx.stroke();

      const centroid = [
        (pts[0][0] + pts[1][0] + pts[2][0] + pts[3][0]) / 4,
        (pts[0][1] + pts[1][1] + pts[2][1] + pts[3][1]) / 4
      ];

      for (let i = 0; i < 4; i++) {
        const p = pts[i];
        const isActive = (this.dragging === i) ||
          (this.dragging == null && i === this.active && document.activeElement === this.canvasEl);
        const half = isActive ? HANDLE_HALF + 1.5 : HANDLE_HALF;

        // 白色衬底方形（保证深色照片上也可见）
        ctx.fillStyle = '#ffffff';
        ctx.fillRect(p[0] - half - 3, p[1] - half - 3, (half + 3) * 2, (half + 3) * 2);
        // 手柄方块
        ctx.fillStyle = (this.dragging === i) ? '#111111' : '#ffffff';
        ctx.fillRect(p[0] - half, p[1] - half, half * 2, half * 2);
        ctx.lineWidth = 2;
        ctx.strokeStyle = '#111111';
        ctx.strokeRect(p[0] - half, p[1] - half, half * 2, half * 2);
        if (this.dragging === i) {
          ctx.fillStyle = '#ffffff';
          ctx.fillRect(p[0] - 2, p[1] - 2, 4, 4);
        }

        // 角点标签：黑底白字矩形，向四边形外侧偏移
        let ox = p[0] - centroid[0];
        let oy = p[1] - centroid[1];
        const len = Math.hypot(ox, oy) || 1;
        ox /= len; oy /= len;
        const chipW = 42;
        const chipH = 22;
        let cx = p[0] + ox * 28;
        let cy = p[1] + oy * 26;
        cx = clamp(cx, chipW / 2 + 2, W - chipW / 2 - 2);
        cy = clamp(cy, chipH / 2 + 2, H - chipH / 2 - 2);
        ctx.fillStyle = '#111111';
        ctx.fillRect(cx - chipW / 2, cy - chipH / 2, chipW, chipH);
        ctx.strokeStyle = '#ffffff';
        ctx.lineWidth = 1;
        ctx.strokeRect(cx - chipW / 2 + 1, cy - chipH / 2 + 1, chipW - 2, chipH - 2);
        ctx.fillStyle = '#ffffff';
        ctx.font = '700 11px "HarmonyOS Sans SC","Noto Sans CJK SC",sans-serif';
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillText(CORNER_LABELS[i], cx, cy + 0.5);
      }
      ctx.textAlign = 'start';
      ctx.textBaseline = 'alphabetic';
    }
  }

  function cloneQuad(quad) {
    if (!Array.isArray(quad) || quad.length !== 4) return null;
    const out = [];
    for (const p of quad) {
      if (!Array.isArray(p) || p.length < 2) return null;
      const x = Number(p[0]);
      const y = Number(p[1]);
      if (!isFinite(x) || !isFinite(y)) return null;
      out.push([x, y]);
    }
    return out;
  }

  window.QuadEditor = QuadEditor;
})();
