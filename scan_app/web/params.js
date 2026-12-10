/* ==========================================================================
   ParamPanel —— 由 /api/params 动态生成参数面板（v0.2：3 组 23 项）
   支持 int / float / bool / select，分组折叠、组内恢复默认、参数联动。
   ========================================================================== */
(function () {
  'use strict';

  function decimalsOfStep(step) {
    const s = String(step == null ? 1 : step);
    if (s.indexOf('e-') >= 0) {
      const n = Number(step);
      let d = 0;
      while (d < 8 && Math.abs(n * Math.pow(10, d) - Math.round(n * Math.pow(10, d))) > 1e-9) d++;
      return d;
    }
    const dot = s.indexOf('.');
    return dot >= 0 ? Math.min(s.length - dot - 1, 6) : 0;
  }

  function clamp(v, a, b) {
    if (a != null && v < a) return a;
    if (b != null && v > b) return b;
    return v;
  }

  function roundToStep(v, step, min) {
    if (!(typeof step === 'number' && step > 0) || !isFinite(v)) return v;
    const base = typeof min === 'number' ? min : 0;
    const n = Math.round((v - base) / step);
    const dec = decimalsOfStep(step);
    return Number((base + n * step).toFixed(Math.max(dec, 0)));
  }

  function fmtValue(v, type, dec) {
    if (typeof v !== 'number' || !isFinite(v)) return '—';
    if (type === 'int') return String(Math.round(v));
    return v.toFixed(dec);
  }

  function valuesEqual(a, b) {
    if (typeof a === 'number' && typeof b === 'number') return Math.abs(a - b) < 1e-6;
    if (typeof a === 'boolean' || typeof b === 'boolean') return !!a === !!b;
    if (a == null && b == null) return true;
    return String(a) === String(b);
  }

  class ParamPanel {
    constructor(opts) {
      this.opts = opts || {};
      this.container = opts.container;
      this.schema = null;
      this.groups = [];
      this.rows = new Map();
      this.groupEls = new Map();
      this.defaults = {};
      this._hintEl = opts.hintEl || null;
      this._subEl = opts.subtitleEl || null;
      this._rowRecords = null;
    }

    build(schema) {
      this.schema = schema;
      this.container.innerHTML = '';
      this.rows.clear();
      this.groupEls.clear();
      this.defaults = {};
      this._rowRecords = new Map();

      const groups = Array.isArray(schema && schema.groups) ? schema.groups : [];
      this.groups = groups;

      for (const group of groups) {
        const params = Array.isArray(group.params) ? group.params : [];
        const groupEl = this._buildGroup(group, params);
        this.container.appendChild(groupEl);
        this.groupEls.set(group.id, groupEl);
        for (const p of params) {
          if (!p || typeof p.key !== 'string') continue;
          this.defaults[p.key] = p.default;
          const rec = this._rowRecords.get(p.key);
          if (rec) this.rows.set(p.key, rec);
        }
      }
      this._rowRecords = null;

      if (this._subEl) {
        const version = (schema && schema.version) ? 'v' + schema.version + ' · ' : '';
        this._subEl.textContent = version + groups.length + ' 组 / ' + this.rows.size + ' 项参数';
      }
      return this;
    }

    _buildGroup(group, params) {
      const el = document.createElement('section');
      el.className = 'param-group';
      el.dataset.groupId = group.id;

      const head = document.createElement('div');
      head.className = 'group-head';

      const toggle = document.createElement('button');
      toggle.type = 'button';
      toggle.className = 'group-toggle';
      toggle.setAttribute('aria-expanded', 'true');

      const fold = document.createElement('span');
      fold.className = 'fold-square';
      fold.setAttribute('aria-hidden', 'true');
      const titleWrap = document.createElement('span');
      titleWrap.className = 'group-title-wrap';
      const title = document.createElement('span');
      title.className = 'group-title';
      title.textContent = group.label || group.id;
      const dot = document.createElement('span');
      dot.className = 'group-dirty-dot';
      dot.setAttribute('aria-hidden', 'true');
      titleWrap.appendChild(title);
      titleWrap.appendChild(dot);
      toggle.appendChild(fold);
      toggle.appendChild(titleWrap);
      toggle.addEventListener('click', () => {
        const collapsed = el.classList.toggle('is-collapsed');
        toggle.setAttribute('aria-expanded', String(!collapsed));
      });

      const resetBtn = document.createElement('button');
      resetBtn.type = 'button';
      resetBtn.className = 'group-reset';
      resetBtn.textContent = '恢复';
      resetBtn.title = '恢复「' + (group.label || group.id) + '」默认参数';
      resetBtn.setAttribute('aria-label', '恢复「' + (group.label || group.id) + '」默认参数');
      resetBtn.addEventListener('click', () => {
        if (typeof this.opts.onResetGroup === 'function') this.opts.onResetGroup(group.id);
      });

      head.appendChild(toggle);
      head.appendChild(resetBtn);
      el.appendChild(head);

      if (group.desc) {
        const desc = document.createElement('p');
        desc.className = 'group-desc';
        desc.textContent = group.desc;
        el.appendChild(desc);
      }

      const body = document.createElement('div');
      body.className = 'group-body';
      for (const p of params) {
        try {
          const rec = this._buildRow(p, group);
          if (rec) body.appendChild(rec.el);
        } catch (err) {
          const row = document.createElement('div');
          row.className = 'param-row is-disabled';
          row.textContent = '参数 ' + (p && p.key) + ' 渲染失败';
          body.appendChild(row);
        }
      }
      el.appendChild(body);
      return el;
    }

    _buildRow(p, group) {
      const key = p.key;
      const type = p.type;
      const dec = type === 'int' ? 0 : decimalsOfStep(p.step);
      const row = document.createElement('div');
      row.className = 'param-row';
      row.dataset.key = key;
      row.dataset.type = type;
      row.dataset.groupId = group.id;

      const headRow = document.createElement('div');
      headRow.className = 'param-head-row';

      const labelWrap = document.createElement('span');
      labelWrap.className = 'param-label';
      const labelEl = document.createElement('label');
      labelEl.textContent = p.label || key;
      labelEl.htmlFor = 'p-' + key;
      labelWrap.appendChild(labelEl);

      if (p.help) {
        labelEl.title = p.help;
        labelEl.setAttribute('aria-label', (p.label || key) + '，说明：' + p.help);
        const helpBtn = document.createElement('button');
        helpBtn.type = 'button';
        helpBtn.className = 'help-dot';
        helpBtn.textContent = '?';
        helpBtn.title = p.help;
        helpBtn.setAttribute('aria-label', '参数说明：' + p.help);
        labelWrap.appendChild(helpBtn);
      }

      const rec = {
        key, type, def: p, groupId: group.id,
        el: row, labelEl, dec,
        valueEl: null, numberEl: null, rangeEl: null, selectEl: null,
        checkboxEl: null, options: []
      };

      if (type === 'int' || type === 'float') {
        const valueWrap = document.createElement('span');
        valueWrap.className = 'param-value';
        const strong = document.createElement('strong');
        strong.textContent = fmtValue(p.default, type, dec);
        valueWrap.appendChild(strong);
        if (p.unit) {
          const unitEl = document.createElement('span');
          unitEl.className = 'param-unit';
          unitEl.textContent = p.unit;
          valueWrap.appendChild(unitEl);
        }
        rec.valueEl = strong;

        const control = document.createElement('div');
        control.className = 'param-control';

        const range = document.createElement('input');
        range.type = 'range';
        range.className = 'range';
        range.min = String(p.min);
        range.max = String(p.max);
        range.step = String(p.step);
        range.id = 'p-' + key + '-range';
        range.setAttribute('aria-label', (p.label || key) + ' 滑块');
        range.value = String(p.default);

        const number = document.createElement('input');
        number.type = 'number';
        number.className = 'param-number';
        number.min = String(p.min);
        number.max = String(p.max);
        number.step = String(p.step);
        number.id = 'p-' + key;
        number.setAttribute('aria-label', (p.label || key) + ' 数值');
        number.value = fmtValue(p.default, type, dec);

        control.appendChild(range);
        control.appendChild(number);
        headRow.appendChild(labelWrap);
        headRow.appendChild(valueWrap);
        row.appendChild(headRow);
        row.appendChild(control);
        rec.rangeEl = range;
        rec.numberEl = number;

        range.addEventListener('input', () => this._applyRow(rec, Number(range.value), 'slider', false, false));
        range.addEventListener('change', () => this._applyRow(rec, Number(range.value), 'slider', true, false));
        number.addEventListener('input', () => {
          const raw = number.value.trim();
          if (raw === '' || raw === '-' || raw === '.' || raw === '-.') return;
          const v = Number(raw);
          if (!isFinite(v)) return;
          this._applyRow(rec, v, 'number', false, true);
        });
        number.addEventListener('change', () => this._normalizeNumber(rec));
        number.addEventListener('blur', () => this._normalizeNumber(rec));
        number.addEventListener('keydown', (e) => {
          if (e.key === 'Enter') { this._normalizeNumber(rec); number.blur(); }
        });
      } else if (type === 'select') {
        headRow.appendChild(labelWrap);
        row.appendChild(headRow);
        const select = document.createElement('select');
        select.className = 'param-select';
        select.id = 'p-' + key;
        select.setAttribute('aria-label', p.label || key);
        const options = Array.isArray(p.options) ? p.options : [];
        rec.options = options;
        for (const opt of options) {
          const o = document.createElement('option');
          o.value = String(opt.value);
          o.textContent = opt.label != null ? String(opt.label) : String(opt.value);
          select.appendChild(o);
        }
        select.value = String(p.default);
        row.appendChild(select);
        rec.selectEl = select;
        select.addEventListener('change', () => {
          const selected = rec.options[select.selectedIndex];
          const v = selected ? selected.value : select.value;
          this._applyRow(rec, v, 'select', true, false);
        });
      } else if (type === 'bool') {
        row.classList.add('param-bool-row');
        const cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.className = 'param-check';
        cb.id = 'p-' + key;
        cb.checked = !!p.default;
        cb.setAttribute('aria-label', p.label || key);
        headRow.appendChild(labelWrap);
        headRow.appendChild(cb);
        row.appendChild(headRow);
        rec.checkboxEl = cb;
        cb.addEventListener('change', () => this._applyRow(rec, cb.checked, 'bool', true, false));
      } else {
        const msg = document.createElement('div');
        msg.className = 'param-note';
        msg.textContent = '未知参数类型：' + type;
        headRow.appendChild(labelWrap);
        row.appendChild(headRow);
        row.appendChild(msg);
        row.classList.add('is-disabled');
      }

      this._rowRecords.set(key, rec);
      return rec;
    }

    _applyRow(rec, value, source, commit, fromNumber) {
      if (rec.type === 'int' || rec.type === 'float') {
        let v = Number(value);
        if (!isFinite(v)) return;
        v = clamp(v, rec.def.min, rec.def.max);
        if (rec.type === 'int') v = Math.round(v);
        if (source === 'slider') v = roundToStep(v, rec.def.step, rec.def.min);
        if (source === 'number') v = roundToStep(v, rec.def.step, rec.def.min);
        if (rec.rangeEl && String(rec.rangeEl.value) !== String(v)) rec.rangeEl.value = String(v);
        this._paintRow(rec, v);
        if (!fromNumber) rec.numberEl.value = fmtValue(v, rec.type, rec.dec);
        this.opts.onChange(rec.key, v, { source, commit: !!commit });
      } else {
        this.opts.onChange(rec.key, value, { source, commit: !!commit });
      }
      this.refreshDependencies();
      this.markDirty();
    }

    _normalizeNumber(rec) {
      if (!rec.numberEl) return;
      const values = this.opts.getValues();
      rec.numberEl.value = fmtValue(values[rec.key], rec.type, rec.dec);
    }

    _paintRow(rec, v) {
      if (!rec.valueEl) return;
      rec.valueEl.textContent = fmtValue(v, rec.type, rec.dec);
    }

    setValues(values) {
      for (const [key, rec] of this.rows) {
        const raw = values[key];
        if (raw === undefined) continue;
        if (rec.type === 'int' || rec.type === 'float') {
          const v = Number(raw);
          rec.rangeEl.value = String(v);
          rec.numberEl.value = fmtValue(v, rec.type, rec.dec);
          this._paintRow(rec, v);
        } else if (rec.type === 'select') {
          const idx = rec.options.findIndex((o) => String(o.value) === String(raw));
          rec.selectEl.selectedIndex = idx >= 0 ? idx : 0;
        } else if (rec.type === 'bool') {
          rec.checkboxEl.checked = !!raw;
        }
      }
      this.refreshDependencies();
      this.markDirty();
    }

    refreshDependencies() {
      const values = this.opts.getValues();
      const setDisabled = (key, disabled, reason) => {
        const rec = this.rows.get(key);
        if (!rec) return;
        rec.el.classList.toggle('is-disabled', !!disabled);
        rec.el.querySelectorAll('input, select, button.help-dot').forEach((c) => { c.disabled = !!disabled; });
        rec.el.title = disabled ? (reason || '') : '';
      };

      // aspect=custom 时才显示 custom_aspect
      const aspectCustom = String(values.aspect) === 'custom';
      const customRec = this.rows.get('custom_aspect');
      if (customRec) {
        customRec.el.classList.toggle('is-hidden', !aspectCustom);
        setDisabled('custom_aspect', !aspectCustom, '仅当输出纵横比为「自定义」时生效');
      }

      // 输出模式联动：bw_* 时强调二值化参数
      const outputMode = String(values.output_mode);
      const isBw = outputMode === 'bw_otsu' || outputMode === 'bw_adaptive';
      const isAdaptive = outputMode === 'bw_adaptive';
      for (const k of ['bw_block', 'bw_c', 'bw_blur']) {
        const rec = this.rows.get(k);
        if (rec) rec.el.classList.toggle('is-highlight', isBw && !(k !== 'bw_blur' && !isAdaptive));
      }
      if (this.rows.has('bw_block')) setDisabled('bw_block', !isAdaptive, '仅自适应二值化（bw_adaptive）生效');
      if (this.rows.has('bw_c')) setDisabled('bw_c', !isAdaptive, '仅自适应二值化（bw_adaptive）生效');
      if (this.rows.has('bw_blur')) setDisabled('bw_blur', !isBw, '仅二值化输出模式生效');
      if (this.rows.has('jpeg_quality')) setDisabled('jpeg_quality', isBw, '二值化输出为 PNG，JPEG 质量不生效');
    }

    markDirty() {
      const values = this.opts.getValues();
      const dirtyGroups = new Map();
      for (const [key, rec] of this.rows) {
        if (!valuesEqual(values[key], this.defaults[key])) dirtyGroups.set(rec.groupId, true);
      }
      for (const [gid, el] of this.groupEls) {
        el.classList.toggle('is-dirty', !!dirtyGroups.get(gid));
      }
      for (const [key, rec] of this.rows) {
        const dirty = !valuesEqual(values[key], this.defaults[key]);
        rec.labelEl.classList.toggle('is-modified', dirty);
      }
      return dirtyGroups;
    }

    countDirty() {
      const values = this.opts.getValues();
      let n = 0;
      for (const [key] of this.rows) {
        if (!valuesEqual(values[key], this.defaults[key])) n++;
      }
      return n;
    }

    toggleAll(collapsed) {
      for (const el of this.groupEls.values()) {
        el.classList.toggle('is-collapsed', !!collapsed);
        const toggle = el.querySelector('.group-toggle');
        if (toggle) toggle.setAttribute('aria-expanded', String(!collapsed));
      }
      return !!collapsed;
    }

    allCollapsed() {
      let any = false;
      for (const el of this.groupEls.values()) {
        if (!el.classList.contains('is-collapsed')) return false;
        any = true;
      }
      return any;
    }

    setHint(text, busy) {
      if (!this._hintEl) return;
      this._hintEl.textContent = text;
      this._hintEl.classList.toggle('is-busy', !!busy);
    }
  }

  window.ParamPanel = ParamPanel;
  window.HSParamsUtil = { decimalsOfStep, clamp, roundToStep, valuesEqual };
})();
