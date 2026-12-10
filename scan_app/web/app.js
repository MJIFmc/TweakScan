/* ==========================================================================
   匠准扫描 TweakScan · v0.2 主逻辑
   流程：/api/params + /api/demos → 建会话(default_quad) → 编辑四角（不自动渲染）
        → 用户点「应用四角 · 查看结果」才 render(preview) → 结果页
        结果页改参数 debounce 自动预览；导出用已应用四角。
   ========================================================================== */
(function () {
  'use strict';

  const SVGNS = 'http://www.w3.org/2000/svg';
  const APPLY_DEBOUNCE = 250;
  const RETRY_DELAY_MS = 400;
  const UPLOAD_MAX_BYTES = 40 * 1024 * 1024;
  const DEFAULT_HINT = '改动参数会自动更新预览（结果页生效）';
  const HINT_EDIT = '编辑四角页不自动渲染；拖动角点后点「应用四角 · 查看结果」';

  const $ = (id) => document.getElementById(id);

  /* ======================================================================
     状态
     ====================================================================== */
  const state = {
    schema: null,
    demos: [],
    activeDemo: null,
    values: {},
    defaults: {},
    session: null,
    defaultQuad: null,
    editQuad: null,
    appliedQuad: null,
    render: null,
    exportInfo: null,
    view: 'result',
    tab: 'edit',
    paramsDirty: false,
    exporting: false,
    applying: false,
    seq: { session: 0, render: 0, export: 0 },
    lastSource: null
  };

  let panel = null;
  let editor = null;
  let previewTimer = null;
  let busyCount = 0;

  /* ======================================================================
     小工具
     ====================================================================== */
  function svgIcon(id, cls) {
    const svg = document.createElementNS(SVGNS, 'svg');
    svg.setAttribute('class', 'icon' + (cls ? ' ' + cls : ''));
    svg.setAttribute('aria-hidden', 'true');
    const use = document.createElementNS(SVGNS, 'use');
    use.setAttribute('href', '#' + id);
    svg.appendChild(use);
    return svg;
  }

  function fmtMs(v) {
    if (typeof v !== 'number' || !isFinite(v)) return '—';
    return (v >= 100 ? Math.round(v) : Math.round(v * 10) / 10) + ' ms';
  }
  function fmtSize(w, h) {
    return (typeof w === 'number' && typeof h === 'number' && w > 0 && h > 0) ? w + ' × ' + h : '—';
  }
  function clamp(v, a, b) { return v < a ? a : (v > b ? b : v); }
  function withVersion(url, version) {
    if (!url) return '';
    const sep = url.indexOf('?') >= 0 ? '&' : '?';
    return url + sep + 'v=' + encodeURIComponent(String(version == null ? Date.now() : version));
  }
  function setText(el, text) {
    if (el) el.textContent = (text == null || text === '') ? '—' : text;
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
  function quadEqual(a, b, tol) {
    if (!a || !b || a.length !== 4 || b.length !== 4) return false;
    const t = typeof tol === 'number' ? tol : 0.75;
    for (let i = 0; i < 4; i++) {
      if (Math.abs(a[i][0] - b[i][0]) > t || Math.abs(a[i][1] - b[i][1]) > t) return false;
    }
    return true;
  }
  function sanitizeQuad(quad, w, h) {
    const pts = cloneQuad(quad);
    if (!pts || !w || !h) return null;
    const out = pts.map((p) => [clamp(p[0], 0, w), clamp(p[1], 0, h)]);
    let area = 0;
    for (let i = 0; i < 4; i++) {
      const a = out[i];
      const b = out[(i + 1) % 4];
      area += a[0] * b[1] - b[0] * a[1];
    }
    if (Math.abs(area) / 2 < 0.001 * w * h) return null;
    return out;
  }
  function fullQuad(w, h) {
    return [[0, 0], [Math.max(0, w - 1), 0], [Math.max(0, w - 1), Math.max(0, h - 1)], [0, Math.max(0, h - 1)]];
  }
  function quadAreaRatio(quad, w, h) {
    if (!quad || !w || !h) return 0;
    let area = 0;
    for (let i = 0; i < 4; i++) {
      const a = quad[i];
      const b = quad[(i + 1) % 4];
      area += a[0] * b[1] - b[0] * a[1];
    }
    return Math.min(1, Math.abs(area) / 2 / (w * h));
  }

  /* ======================================================================
     API（网络错误/5xx 自动重试一次）
     ====================================================================== */
  class ApiError extends Error {
    constructor(message, code, status, path) {
      super(message);
      this.name = 'ApiError';
      this.code = code || 'error';
      this.status = status || 0;
      this.path = path || '';
    }
  }

  function isRetryable(err) {
    return err instanceof ApiError && (err.code === 'network_error' || err.status >= 500);
  }

  async function apiOnce(path, opts) {
    opts = opts || {};
    const init = { method: opts.method || 'GET', headers: { Accept: 'application/json' } };
    if (opts.form) init.body = opts.form;
    else if (opts.json !== undefined) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(opts.json);
    }
    let res;
    try {
      res = await fetch(path, init);
    } catch (err) {
      throw new ApiError('无法连接后端服务，请确认服务运行在 8760 端口（' + path + '）', 'network_error', 0, path);
    }
    let data = null;
    const ct = res.headers.get('content-type') || '';
    if (ct.indexOf('json') >= 0) {
      try { data = await res.json(); } catch (err) { data = null; }
    }
    if (!res.ok) {
      let message = '请求失败（HTTP ' + res.status + '）';
      let code = 'http_error';
      if (data && data.error) {
        if (data.error.message) message = String(data.error.message);
        if (data.error.code) code = String(data.error.code);
      }
      throw new ApiError(message, code, res.status, path);
    }
    if (data === null) {
      try { data = await res.json(); } catch (err) {
        throw new ApiError('后端返回的内容不是合法 JSON（' + path + '）', 'bad_response', res.status, path);
      }
    }
    return data;
  }

  async function api(path, opts) {
    try {
      return await apiOnce(path, opts);
    } catch (err) {
      if (!isRetryable(err)) throw err;
      await new Promise((r) => window.setTimeout(r, RETRY_DELAY_MS));
      return apiOnce(path, opts);
    }
  }

  function handleError(err, context) {
    let message;
    if (err instanceof ApiError) message = err.message;
    else if (err && err.message) message = err.message;
    else message = String(err);
    const full = (context ? context + '：' : '') + message;
    showStageError(full);
    toast(full, 'error', 5600);
    setFootInfo('出错 · ' + full);
  }

  /* ======================================================================
     视图工具
     ====================================================================== */
  function showStageError(message) {
    $('stageErrorText').textContent = message || '出错了';
    $('stageError').hidden = false;
  }
  function clearStageError() { $('stageError').hidden = true; }

  function pushBusy(text) {
    busyCount += 1;
    $('stageLoading').hidden = false;
    if (text) $('stageLoadingText').textContent = text;
  }
  function setBusyText(text) {
    if (!$('stageLoading').hidden) $('stageLoadingText').textContent = text;
  }
  function popBusy() {
    busyCount = Math.max(0, busyCount - 1);
    if (busyCount === 0) $('stageLoading').hidden = true;
  }

  function showBootError(err) {
    const message = err && err.message ? err.message : String(err);
    $('bootSpinner').hidden = true;
    $('bootError').hidden = false;
    $('bootErrorText').textContent = message;
    $('bootText').textContent = '初始化失败';
    $('bootOverlay').classList.remove('is-hiding');
    $('bootOverlay').hidden = false;
  }

  function toast(message, type, timeout) {
    const host = $('toastHost');
    const el = document.createElement('div');
    el.className = 'toast' + (type === 'error' ? ' toast-error' : type === 'warn' ? ' toast-warn' : '');
    el.appendChild(svgIcon(type === 'error' || type === 'warn' ? 'i-warn' : 'i-check'));
    const span = document.createElement('span');
    span.textContent = message;
    el.appendChild(span);
    host.appendChild(el);
    while (host.children.length > 3) host.removeChild(host.firstElementChild);
    const life = typeof timeout === 'number' ? timeout : 3400;
    window.setTimeout(() => {
      el.classList.add('is-leaving');
      window.setTimeout(() => el.remove(), 150);
    }, life);
  }

  /* ======================================================================
     脏状态 / 可用性
     ====================================================================== */
  function isDirty() {
    if (!state.session || !state.editQuad || !state.appliedQuad) return false;
    return !quadEqual(state.editQuad, state.appliedQuad);
  }

  function updateDirtyUI() {
    const dirty = isDirty();
    $('editDirtyBadge').hidden = !dirty;
    $('unappliedNotice').hidden = !(dirty && state.tab === 'result' && !!state.render);
    setText($('viewportCaption'), state.tab === 'edit'
      ? (dirty ? '四角已修改 · 点「应用四角」生效' : '拖动四角 → 应用 → 查看结果')
      : (state.render ? '对比 · 导出' : '尚未应用四角'));
    setText($('stMode'), state.tab === 'edit' ? '编辑四角' : (state.render ? '校正结果' : '待应用四角'));
    updateFootInfo();
  }

  function updateActionAvailability() {
    const hasSession = !!state.session;
    $('applyQuadBtn').disabled = !hasSession || state.applying;
    $('resetQuadBtn').disabled = !hasSession || !state.editQuad;
    $('noticeApplyBtn').disabled = !hasSession || state.applying;
    $('exportBtn').disabled = !hasSession || !state.appliedQuad || state.exporting;
    $('goEditBtn').disabled = !hasSession;
  }

  function updateStatus() {
    const sess = state.session;
    const ren = state.render;
    setText($('stImageSize'), sess ? fmtSize(sess.width, sess.height) : '—');
    setText($('stOutSize'), ren ? fmtSize(ren.width, ren.height) : '—');
    setText($('stRotation'), ren && ren.rotation_applied != null ? ren.rotation_applied + '°' : '—');
    setText($('stPreviewTime'), ren ? fmtMs(ren.timings && ren.timings.total_ms) : '—');
    setText($('stExportTime'), state.exportInfo
      ? fmtSize(state.exportInfo.width, state.exportInfo.height) + ' · ' + fmtMs(state.exportInfo.timings && state.exportInfo.timings.total_ms)
      : '—');
    const meta = $('resultMeta');
    if (meta) {
      meta.textContent = ren
        ? fmtSize(ren.width, ren.height) + ' · ' + String(ren.format || '').toUpperCase() +
          ' · 旋转 ' + (ren.rotation_applied != null ? ren.rotation_applied + '°' : '—') +
          ' · ' + fmtMs(ren.timings && ren.timings.total_ms)
        : '—';
    }
  }

  function setFootInfo(text) {
    $('footInfo').textContent = text || '—';
    $('footInfo').title = text || '';
  }

  function updateFootInfo() {
    const sess = state.session;
    const ren = state.render;
    if (!sess) {
      setFootInfo('请上传图片或选择演示图');
      return;
    }
    if (state.tab === 'edit') {
      const ratio = quadAreaRatio(state.editQuad, sess.width, sess.height);
      const cornerState = !state.appliedQuad
        ? '初始四角 · 尚未应用'
        : (isDirty() ? '四角已修改（未应用）' : '四角已应用');
      const parts = [
        '原图 ' + fmtSize(sess.width, sess.height),
        '四角面积 ' + (ratio * 100).toFixed(1) + '%',
        cornerState
      ];
      setFootInfo(parts.join('  ·  '));
      return;
    }
    if (!ren) {
      setFootInfo('尚未生成校正结果 · 请先在「编辑四角」页应用四角');
      return;
    }
    const parts = [
      '输出 ' + fmtSize(ren.width, ren.height),
      String(ren.format || '').toUpperCase(),
      '旋转 ' + (ren.rotation_applied != null ? ren.rotation_applied + '°' : '—'),
      '预览 ' + fmtMs(ren.timings && ren.timings.total_ms),
      isDirty() ? '四角有未应用修改' : '四角已应用'
    ];
    if (state.exportInfo) {
      parts.push('全分辨率 ' + fmtSize(state.exportInfo.width, state.exportInfo.height) +
        ' · ' + fmtMs(state.exportInfo.timings && state.exportInfo.timings.total_ms));
    }
    setFootInfo(parts.join('  ·  '));
  }

  /* ======================================================================
     演示图选择器
     ====================================================================== */
  function renderDemoMenu() {
    const menu = $('demoMenu');
    menu.innerHTML = '';
    state.demos.forEach((d) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'demo-item';
      btn.setAttribute('role', 'option');
      btn.setAttribute('aria-selected', 'false');
      btn.dataset.name = d.name;
      btn.title = d.label || d.name;

      const img = document.createElement('img');
      img.className = 'demo-item-thumb';
      img.alt = '';
      img.loading = 'lazy';
      img.draggable = false;
      img.src = d.thumb_url || d.url || '';
      img.addEventListener('error', () => { img.style.visibility = 'hidden'; });

      const text = document.createElement('span');
      text.className = 'demo-item-text';
      const lab = document.createElement('span');
      lab.className = 'demo-item-label';
      lab.textContent = d.label || d.name;
      const meta = document.createElement('span');
      meta.className = 'demo-item-meta';
      const bits = [];
      if (d.width && d.height) bits.push(d.width + '×' + d.height);
      meta.textContent = bits.join(' · ') || '—';
      text.appendChild(lab);
      text.appendChild(meta);

      const tag = document.createElement('span');
      tag.className = 'demo-item-tag' + (d.private ? ' is-private' : '');
      tag.textContent = d.private ? '本地私有' : '公开';

      btn.appendChild(img);
      btn.appendChild(text);
      btn.appendChild(tag);
      btn.addEventListener('click', () => {
        closeDemoMenu();
        if (state.session && state.activeDemo && state.activeDemo.name === d.name) return;
        void startSession({ demo: d.name, demoObj: d });
      });
      menu.appendChild(btn);
    });
    updateActiveDemoItem();
  }

  function updateActiveDemoItem() {
    document.querySelectorAll('#demoMenu .demo-item').forEach((el) => {
      const active = !!(state.activeDemo && el.dataset.name === state.activeDemo.name);
      el.classList.toggle('is-active', active);
      el.setAttribute('aria-selected', String(active));
    });
  }

  function updateDemoButton() {
    const demo = state.activeDemo;
    const sess = state.session;
    const img = $('demoBtnThumb');
    const thumbUrl = demo ? (demo.thumb_url || demo.url) : (sess ? sess.thumb_url : '');
    if (thumbUrl) {
      img.src = withVersion(thumbUrl, 'thumb');
      img.hidden = false;
    } else {
      img.hidden = true;
      img.removeAttribute('src');
    }
    setText($('demoBtnLabel'), demo ? (demo.label || demo.name) : (sess ? sess.name : '选择演示图'));
    const bits = [];
    if (sess && sess.width && sess.height) bits.push(sess.width + '×' + sess.height);
    if (demo && demo.private) bits.push('本地私有');
    setText($('demoBtnMeta'), bits.join(' · ') || '—');
    $('demoBtn').title = demo ? (demo.label || demo.name) : '切换演示图';
  }

  function openDemoMenu() {
    if (!state.demos.length) {
      toast('没有可用的演示图，请上传图片', 'warn');
      return;
    }
    $('demoMenu').hidden = false;
    $('demoBtn').setAttribute('aria-expanded', 'true');
    const active = $('demoMenu').querySelector('.demo-item.is-active') ||
      $('demoMenu').querySelector('.demo-item');
    if (active) active.focus();
  }
  function closeDemoMenu() {
    if ($('demoMenu').hidden) return;
    $('demoMenu').hidden = true;
    $('demoBtn').setAttribute('aria-expanded', 'false');
  }
  function toggleDemoMenu() {
    if ($('demoMenu').hidden) openDemoMenu();
    else closeDemoMenu();
  }

  /* ======================================================================
     会话
     ====================================================================== */
  async function startSession(source) {
    const gen = ++state.seq.session;
    closeDemoMenu();
    clearStageError();
    clearPreviewTimer();
    state.paramsDirty = false;
    state.session = null;
    state.defaultQuad = null;
    state.editQuad = null;
    state.appliedQuad = null;
    state.render = null;
    state.exportInfo = null;
    state.view = 'result';
    state.activeDemo = source.demoObj || (source.demo ? findDemoByName(source.demo) : null);
    state.seq.render = 0;
    pushBusy('正在加载图片…');
    $('fileInput').disabled = true;
    editor.setEnabled(false);
    hideResultImage();
    hideResultFallback();
    hideResultEmpty();
    $('resultBadge').hidden = true;
    setFootInfo('正在加载图片…');
    try {
      const fd = new FormData();
      if (source.file) fd.append('file', source.file, source.file.name || 'upload.jpg');
      else fd.append('demo', source.demo);
      const sess = await api('/api/sessions', { method: 'POST', form: fd });
      if (gen !== state.seq.session) return;
      if (!sess || !sess.id) throw new ApiError('会话响应缺少 id', 'bad_response', 200, '/api/sessions');
      state.session = sess;
      state.lastSource = source.file
        ? { file: source.file }
        : { demo: source.demo, demoObj: source.demoObj || findDemoByName(source.demo) };
      state.defaultQuad = sanitizeQuad(sess.default_quad, sess.width, sess.height) || fullQuad(sess.width, sess.height);
      state.editQuad = cloneQuad(state.defaultQuad);
      editor.setImage(withVersion(sess.preview_url, sess.id), sess.width, sess.height);
      editor.setQuad(state.editQuad);
      hideEditFallback();
      updateDemoButton();
      updateActiveDemoItem();
      updateStatus();
      updateActionAvailability();
      setTab('edit', { silent: true });
      updateDirtyUI();
      toast('已加载，请拖动四角后点「应用四角 · 查看结果」', 'info', 3200);
    } catch (err) {
      if (gen !== state.seq.session) return;
      handleError(err, source.file ? '上传失败' : '加载演示图失败');
      showEditFallback('图片加载失败，请重试或重新选择');
      setFootInfo('加载失败，请重试');
    } finally {
      if (gen === state.seq.session) {
        $('fileInput').disabled = false;
        editor.setEnabled(true);
      }
      popBusy();
    }
  }

  function findDemoByName(name) {
    return state.demos.find((d) => d.name === name) || null;
  }

  /* ======================================================================
     Tab / 视图
     ====================================================================== */
  function setTab(tab, opts) {
    opts = opts || {};
    if (tab !== 'edit' && tab !== 'result') return;
    state.tab = tab;
    const isEdit = tab === 'edit';
    $('tabEdit').classList.toggle('is-active', isEdit);
    $('tabEdit').setAttribute('aria-selected', String(isEdit));
    $('tabEdit').tabIndex = isEdit ? 0 : -1;
    $('tabResult').classList.toggle('is-active', !isEdit);
    $('tabResult').setAttribute('aria-selected', String(!isEdit));
    $('tabResult').tabIndex = isEdit ? -1 : 0;
    $('panelEdit').hidden = !isEdit;
    $('panelResult').hidden = isEdit;
    if (isEdit) {
      window.requestAnimationFrame(() => { if (editor) editor.refreshLayout(); });
    } else {
      renderResultView();
      if (state.paramsDirty && state.appliedQuad) void runPreviewUpdate();
      if (!opts.silent && state.paramsDirty && !state.appliedQuad) {
        $('paramsHint').textContent = '参数已修改；应用四角后生效';
      }
    }
    updateDirtyUI();
    updateActionAvailability();
  }

  function syncCompareButtons() {
    document.querySelectorAll('#compareSeg .seg-btn').forEach((btn) => {
      const active = btn.dataset.view === state.view;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-pressed', String(active));
      const unavailable = !state.render;
      btn.disabled = unavailable;
      btn.title = unavailable ? '尚未应用四角，暂无结果可对比' : '';
    });
  }

  function setView(view) {
    if (view !== 'result' && view !== 'raw' && view !== 'original') return;
    if (view !== 'original' && !state.render) {
      toast('请先应用四角生成结果', 'warn', 2600);
      return;
    }
    state.view = view;
    syncCompareButtons();
    renderResultView();
  }

  /* ======================================================================
     结果图展示
     ====================================================================== */
  function hideResultImage() {
    const img = $('resultImg');
    img.classList.add('is-empty');
    img.removeAttribute('src');
    $('resultBadge').hidden = true;
  }
  function hideResultFallback() { $('resultFallback').hidden = true; }
  function showResultFallback(text) {
    $('resultFallbackText').textContent = text || '图片加载失败';
    $('resultFallback').hidden = false;
    hideResultImage();
  }
  function hideResultEmpty() { $('resultEmpty').hidden = true; }
  function showResultEmpty() { $('resultEmpty').hidden = false; }

  function renderResultView() {
    const sess = state.session;
    const ren = state.render;
    const view = state.view;
    if (!sess) {
      hideResultImage();
      showResultEmpty();
      return;
    }
    if (!ren) {
      hideResultImage();
      hideResultFallback();
      showResultEmpty();
      syncCompareButtons();
      return;
    }
    hideResultEmpty();
    hideResultFallback();
    let url = '';
    let badge = '';
    if (view === 'original') {
      url = withVersion(sess.preview_url, sess.id);
      badge = '原图 · ' + fmtSize(sess.width, sess.height);
    } else if (view === 'raw') {
      if (!ren.raw_url) {
        toast('本次结果未包含未增强图', 'warn', 2400);
        state.view = 'result';
        syncCompareButtons();
        // 递归展示结果
        renderResultView();
        return;
      }
      url = withVersion(ren.raw_url, ren.result_id);
      badge = '未增强校正 · ' + fmtSize(ren.width, ren.height);
    } else {
      url = withVersion(ren.result_url, ren.result_id);
      badge = '结果 · ' + fmtSize(ren.width, ren.height) + ' · ' +
        String(ren.format || '').toUpperCase();
      if (ren.rotation_applied != null) badge += ' · 旋转 ' + ren.rotation_applied + '°';
    }
    const img = $('resultImg');
    img.onload = () => {
      img.classList.remove('is-empty');
      hideResultFallback();
      const b = $('resultBadge');
      b.textContent = badge;
      b.hidden = false;
    };
    img.onerror = () => {
      if (!img._autoRetried) {
        img._autoRetried = true;
        window.setTimeout(() => {
          if (img.getAttribute('src')) {
            img.src = url + (url.indexOf('?') >= 0 ? '&' : '?') + 'retry=1';
          }
        }, 450);
        return;
      }
      img._autoRetried = false;
      showResultFallback('结果图加载失败，可点重试');
    };
    img._autoRetried = false;
    img.classList.add('is-empty');
    $('resultBadge').hidden = true;
    img.src = url;
  }

  /* ======================================================================
     应用四角 / 预览更新 / 导出
     ====================================================================== */
  function clearPreviewTimer() {
    if (previewTimer != null) {
      window.clearTimeout(previewTimer);
      previewTimer = null;
    }
  }

  function setApplyBusy(busy) {
    state.applying = busy;
    $('applyQuadSpinner').hidden = !busy;
    $('applyQuadBtn').disabled = busy || !state.session;
    $('applyQuadText').textContent = busy ? '正在应用…' : '应用四角 · 查看结果';
    $('noticeApplyBtn').disabled = busy || !state.session;
  }

  async function applyQuad(opts) {
    opts = opts || {};
    if (!state.session || !state.editQuad) {
      toast('四角数据未就绪', 'warn');
      return;
    }
    if (state.applying) return;
    clearPreviewTimer();
    const gen = state.seq.session;
    const seq = ++state.seq.render;
    setApplyBusy(true);
    clearStageError();
    pushBusy('正在应用四角…');
    panel.setHint('正在应用四角并生成预览…', true);
    try {
      const quad = cloneQuad(state.editQuad);
      const res = await api('/api/sessions/' + encodeURIComponent(state.session.id) + '/render', {
        method: 'POST',
        json: renderBody(quad, true, true)
      });
      if (gen !== state.seq.session || seq !== state.seq.render) return;
      if (!res || !res.result_url) throw new ApiError('render 响应缺少 result_url', 'bad_response', 200);
      state.render = res;
      state.appliedQuad = quad;
      state.paramsDirty = false;
      state.view = 'result';
      syncCompareButtons();
      updateStatus();
      updateDirtyUI();
      updateActionAvailability();
      if (opts.switchTab !== false) setTab('result', { silent: true });
      else renderResultView();
      if (!opts.silent) toast('已应用四角，已生成校正预览', 'info', 2600);
    } catch (err) {
      if (gen !== state.seq.session) return;
      handleError(err, '应用四角失败');
    } finally {
      if (gen === state.seq.session) setApplyBusy(false);
      popBusy();
      panel.setHint(DEFAULT_HINT, false);
    }
  }

  function renderBody(quad, preview, includeRaw) {
    const body = Object.assign({}, state.values);
    body.quad = quad;
    body.preview = !!preview;
    body.include_raw = !!includeRaw;
    return body;
  }

  async function runPreviewUpdate() {
    if (!state.session || !state.appliedQuad) return;
    if (state.tab !== 'result') return;
    clearPreviewTimer();
    const gen = state.seq.session;
    const seq = ++state.seq.render;
    pushBusy('正在更新预览…');
    panel.setHint('正在更新预览…', true);
    try {
      const res = await api('/api/sessions/' + encodeURIComponent(state.session.id) + '/render', {
        method: 'POST',
        json: renderBody(cloneQuad(state.appliedQuad), true, true)
      });
      if (gen !== state.seq.session || seq !== state.seq.render) return;
      if (!res || !res.result_url) throw new ApiError('render 响应缺少 result_url', 'bad_response', 200);
      state.render = res;
      state.paramsDirty = false;
      syncCompareButtons();
      updateStatus();
      updateDirtyUI();
      renderResultView();
    } catch (err) {
      if (gen !== state.seq.session) return;
      handleError(err, '预览更新失败');
    } finally {
      popBusy();
      panel.setHint(DEFAULT_HINT, false);
    }
  }

  function schedulePreview() {
    state.paramsDirty = true;
    clearPreviewTimer();
    if (state.tab !== 'result' || !state.appliedQuad) {
      panel.setHint('参数已修改；在结果页会自动更新预览', false);
      return;
    }
    panel.setHint('参数已修改，约 250ms 后自动更新预览…', true);
    previewTimer = window.setTimeout(() => {
      previewTimer = null;
      void runPreviewUpdate();
    }, APPLY_DEBOUNCE);
  }

  async function exportFullResolution() {
    if (!state.session || state.exporting) return;
    if (!state.appliedQuad) {
      toast('请先应用四角再导出', 'warn', 2800);
      return;
    }
    const gen = state.seq.session;
    const exportSeq = ++state.seq.export;
    clearStageError();
    state.exporting = true;
    $('exportBtn').disabled = true;
    $('exportSpinner').hidden = false;
    $('exportIcon').style.display = 'none';
    $('exportBtnText').textContent = '正在渲染全分辨率…';
    pushBusy('正在渲染全分辨率…');
    try {
      const res = await api('/api/sessions/' + encodeURIComponent(state.session.id) + '/render', {
        method: 'POST',
        json: renderBody(cloneQuad(state.appliedQuad), false, false)
      });
      if (gen !== state.seq.session || exportSeq !== state.seq.export) return;
      if (!res || !res.result_url) throw new ApiError('render 响应缺少 result_url', 'bad_response', 200);
      state.exportInfo = res;
      updateStatus();
      updateFootInfo();
      const a = document.createElement('a');
      a.href = withVersion(res.result_url, res.result_id);
      a.download = downloadName(res);
      a.rel = 'noopener';
      document.body.appendChild(a);
      a.click();
      a.remove();
      toast('已导出 ' + fmtSize(res.width, res.height) + ' · ' +
        fmtMs(res.timings && res.timings.total_ms) + '（长边 ' + state.values.out_long_side + ' px）', 'info', 4600);
    } catch (err) {
      if (gen !== state.seq.session) return;
      handleError(err, '导出全分辨率失败');
    } finally {
      if (gen === state.seq.session) {
        state.exporting = false;
        $('exportSpinner').hidden = true;
        $('exportIcon').style.display = '';
        $('exportBtnText').textContent = '导出全分辨率';
        updateActionAvailability();
      }
      popBusy();
    }
  }

  function downloadName(res) {
    const sess = state.session;
    const demo = state.activeDemo;
    let base = demo ? (demo.name || demo.label) : (sess ? sess.name : 'scan');
    base = String(base).replace(/\.[^.]+$/, '').replace(/[\\/:*?"<>|\s]+/g, '_').slice(0, 60) || 'scan';
    const ext = res.format === 'png' ? 'png' : 'jpg';
    const rid = String(res.result_id || Date.now()).replace(/[^\w-]/g, '');
    return base + '_' + res.width + 'x' + res.height + '_' + rid + '.' + ext;
  }

  /* ======================================================================
     参数回调
     ====================================================================== */
  function onParamChange(key, value) {
    state.values[key] = value;
    schedulePreview();
  }

  function resetAllParams() {
    if (!panel || !panel.schema) return;
    clearPreviewTimer();
    state.values = Object.assign({}, panel.defaults);
    state.defaults = Object.assign({}, panel.defaults);
    panel.setValues(state.values);
    panel.refreshDependencies();
    panel.markDirty();
    toast('已恢复全部默认参数', 'info', 2400);
    if (state.tab === 'result' && state.appliedQuad) {
      void runPreviewUpdate();
    } else {
      state.paramsDirty = true;
      panel.setHint('参数已恢复默认；在结果页会自动更新预览', false);
    }
  }

  function resetGroup(groupId) {
    if (!panel || !panel.schema) return;
    const group = (state.schema.groups || []).find((g) => g.id === groupId);
    if (!group) return;
    clearPreviewTimer();
    let changed = 0;
    for (const p of group.params || []) {
      if (!p || typeof p.key !== 'string') continue;
      const util = window.HSParamsUtil;
      if (util && !util.valuesEqual(state.values[p.key], p.default)) changed++;
      state.values[p.key] = p.default;
    }
    panel.setValues(state.values);
    panel.refreshDependencies();
    panel.markDirty();
    if (!changed) {
      toast('「' + (group.label || group.id) + '」已是默认值', 'info', 2000);
      return;
    }
    toast('已恢复「' + (group.label || group.id) + '」默认参数', 'info', 2200);
    state.paramsDirty = true;
    if (state.tab === 'result' && state.appliedQuad) void runPreviewUpdate();
  }

  /* ======================================================================
     四角编辑回调
     ====================================================================== */
  function onEditorChange(quad) {
    state.editQuad = quad;
    updateDirtyUI();
    updateActionAvailability();
  }

  function resetQuad() {
    if (!state.session || !state.defaultQuad) {
      toast('四角数据未就绪', 'warn');
      return;
    }
    state.editQuad = cloneQuad(state.defaultQuad);
    editor.setQuad(state.editQuad);
    updateDirtyUI();
    updateActionAvailability();
    toast('已重置为初始四角', 'info', 2200);
  }

  /* ======================================================================
     上传 / 演示图
     ====================================================================== */
  function onFilePicked(e) {
    const input = e.target;
    const file = input.files && input.files[0];
    input.value = '';
    if (!file) return;
    const problem = validateUpload(file);
    if (problem) {
      handleError(new Error(problem), '无法上传');
      return;
    }
    void startSession({ file });
  }

  function validateUpload(file) {
    const okMime = ['image/jpeg', 'image/png', 'image/webp'];
    const okExt = /\.(jpe?g|png|webp)$/i.test(file.name || '');
    if (!okMime.includes(file.type) && !okExt) return '仅支持 JPG / PNG / WebP 图片';
    if (file.size > UPLOAD_MAX_BYTES) return '文件超过 40 MiB 限制';
    return '';
  }

  /* ======================================================================
     编辑/结果页备用提示
     ====================================================================== */
  function showEditFallback(text) {
    const fb = $('editFallback');
    const p = fb.querySelector('p');
    if (p && text) p.textContent = text;
    fb.hidden = false;
  }
  function hideEditFallback() { $('editFallback').hidden = true; }

  /* ======================================================================
     初始化
     ====================================================================== */
  function bindEvents() {
    $('demoBtn').addEventListener('click', (e) => { e.stopPropagation(); toggleDemoMenu(); });
    document.addEventListener('click', (e) => {
      if (!$('demoMenu').hidden && !e.target.closest('.demo-picker')) closeDemoMenu();
    });

    $('uploadBtn').addEventListener('click', () => $('fileInput').click());
    $('fileInput').addEventListener('change', onFilePicked);
    $('resetAllBtn').addEventListener('click', resetAllParams);
    $('paramsResetAll').addEventListener('click', resetAllParams);

    $('paramsToggleAll').addEventListener('click', () => {
      const btn = $('paramsToggleAll');
      const collapsed = !(panel && panel.allCollapsed());
      if (panel) panel.toggleAll(collapsed);
      btn.classList.toggle('is-collapsed', collapsed);
      btn.setAttribute('aria-expanded', String(!collapsed));
    });

    $('tabEdit').addEventListener('click', () => setTab('edit'));
    $('tabResult').addEventListener('click', () => setTab('result'));
    document.querySelector('.tabs').addEventListener('keydown', (e) => {
      if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
      e.preventDefault();
      const next = state.tab === 'edit' ? 'result' : 'edit';
      setTab(next);
      (next === 'edit' ? $('tabEdit') : $('tabResult')).focus();
    });

    document.querySelectorAll('#compareSeg .seg-btn').forEach((btn) => {
      btn.addEventListener('click', () => setView(btn.dataset.view));
    });

    $('resetQuadBtn').addEventListener('click', resetQuad);
    $('applyQuadBtn').addEventListener('click', () => { void applyQuad(); });
    $('noticeApplyBtn').addEventListener('click', () => { void applyQuad({ switchTab: false }); });
    $('goEditBtn').addEventListener('click', () => setTab('edit'));
    $('exportBtn').addEventListener('click', () => { void exportFullResolution(); });

    $('stageErrorDismiss').addEventListener('click', () => { $('stageError').hidden = true; });
    $('resultRetryBtn').addEventListener('click', () => {
      if (!state.session) return;
      hideResultFallback();
      if (state.render) renderResultView();
    });
    $('editRetryBtn').addEventListener('click', () => {
      if (!state.session) return;
      hideEditFallback();
      editor.setImage(withVersion(state.session.preview_url, Date.now()), state.session.width, state.session.height);
      editor.setQuad(state.editQuad);
    });
    $('bootRetryBtn').addEventListener('click', () => { void boot(); });

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && !$('demoMenu').hidden) closeDemoMenu();
    });
  }

  function initEditor() {
    editor = new QuadEditor({
      stageEl: $('editStage'),
      wrapEl: $('editorWrap'),
      imgEl: $('editImg'),
      canvasEl: $('quadCanvas'),
      magnifierEl: $('magnifier'),
      magCanvasEl: $('magCanvas'),
      magCoordEl: $('magCoord'),
      onChange: onEditorChange,
      onImageLoad: () => hideEditFallback(),
      onImageError: () => {
        showEditFallback('原图预览加载失败，请点重试');
        toast('原图预览加载失败', 'error', 3600);
      }
    });
    editor.setEnabled(false);
  }

  function initPanel(schema) {
    panel = new ParamPanel({
      container: $('paramsGroups'),
      subtitleEl: $('paramsSub'),
      hintEl: $('paramsHint'),
      getValues: () => state.values,
      onChange: onParamChange,
      onResetGroup: resetGroup
    });
    panel.build(schema);
    state.defaults = Object.assign({}, panel.defaults);
    state.values = Object.assign({}, panel.defaults);
    panel.setValues(state.values);
    panel.refreshDependencies();
    panel.markDirty();
  }

  async function boot() {
    $('bootOverlay').hidden = false;
    $('bootOverlay').classList.remove('is-hiding');
    $('bootError').hidden = true;
    $('bootSpinner').hidden = false;
    $('bootText').textContent = '正在加载参数与演示图…';
    panel = null;
    try {
      const results = await Promise.all([api('/api/params'), api('/api/demos')]);
      const schema = results[0];
      const demosResp = results[1];
      if (!schema || !Array.isArray(schema.groups)) {
        throw new ApiError('参数 schema 格式异常：缺少 groups 数组', 'bad_schema', 200, '/api/params');
      }
      state.schema = schema;
      initPanel(schema);
      state.demos = (demosResp && Array.isArray(demosResp.demos)) ? demosResp.demos : [];
      renderDemoMenu();
      updateStatus();
      updateActionAvailability();
      window.setTimeout(() => hideBoot(), 40);
      if (state.demos.length) {
        await startSession({ demo: state.demos[0].name, demoObj: state.demos[0] });
      } else {
        setText($('demoBtnLabel'), '无演示图 · 请上传');
        setText($('demoBtnMeta'), '支持 JPG / PNG / WebP');
        showEditFallback('请上传一张图片开始（JPG / PNG / WebP）');
        setFootInfo('未发现演示图，请上传图片开始');
        updateDirtyUI();
        toast('未发现演示图，请上传图片开始', 'warn', 4800);
      }
    } catch (err) {
      showBootError(err);
    }
  }

  function hideBoot() {
    const overlay = $('bootOverlay');
    if (overlay.hidden) return;
    overlay.classList.add('is-hiding');
    window.setTimeout(() => {
      if (overlay.classList.contains('is-hiding')) overlay.hidden = true;
    }, 140);
  }

  function init() {
    bindEvents();
    initEditor();
    updateStatus();
    updateActionAvailability();
    updateDirtyUI();
    setFootInfo('正在初始化…');
    // 调试钩子：浏览器验收 / 控制台排查用，不影响业务
    window.__hs = {
      state,
      getEditor: () => editor,
      getPanel: () => panel,
      applyQuad: (opts) => applyQuad(opts || {}),
      // 浏览器控制台 / 验收脚本用：程序化设置四角（会同步脏状态，不触发渲染）
      setQuad: (quad) => {
        const q = sanitizeQuad(quad, state.session ? state.session.width : 0,
          state.session ? state.session.height : 0);
        if (!q) return false;
        state.editQuad = q;
        editor.setQuad(q);
        updateDirtyUI();
        updateActionAvailability();
        return true;
      },
      renderPreview: () => runPreviewUpdate(),
      setTab: (t) => setTab(t),
      isDirty: () => isDirty()
    };
    void boot();
  }

  init();
})();
