/* IdentidadFerretera - Shared Frontend Core (Zero XSS, CSRF-safe, Toasts & Modals) */
(function () {
  // Apply saved theme early
  const savedTheme = localStorage.getItem('ferr_theme') || 'light';
  document.documentElement.setAttribute('data-theme', savedTheme);
})();

window.ERP = (() => {
  function getCsrf() {
    const m = document.querySelector('meta[name="csrf-token"]');
    return m ? m.getAttribute('content') : '';
  }

  function setCsrf(token) {
    let m = document.querySelector('meta[name="csrf-token"]');
    if (!m) {
      m = document.createElement('meta');
      m.name = 'csrf-token';
      document.head.appendChild(m);
    }
    m.setAttribute('content', token || '');
  }

  function previewPdf(url, title = 'Vista Previa PDF', waHref = '') {
    let bd = document.getElementById('erp-pdf-modal');
    if (!bd) {
      bd = document.createElement('div');
      bd.id = 'erp-pdf-modal';
      bd.className = 'modal-backdrop';
      bd.innerHTML = `
        <div class="modal-box modal-lg" style="height:88dvh">
          <div class="modal-header">
            <h3 class="modal-title" id="erp-pdf-title">Vista Previa</h3>
            <button type="button" class="btn btn-ghost btn-icon" onclick="ERP.closeModal('erp-pdf-modal')">&times;</button>
          </div>
          <div class="modal-body" style="padding:0;display:flex;flex-direction:column;background:#334155">
            <iframe id="erp-pdf-frame" style="width:100%;flex:1;border:none;background:#fff"></iframe>
          </div>
          <div class="modal-footer" style="justify-content:space-between;flex-wrap:wrap">
            <div style="display:flex;gap:8px;flex-wrap:wrap">
              <button type="button" class="btn btn-primary btn-sm" id="erp-pdf-print">Imprimir</button>
              <a class="btn btn-sm" id="erp-pdf-dl" download>Descargar PDF</a>
              <a class="btn btn-success btn-sm" id="erp-pdf-wa" target="_blank" rel="noopener noreferrer" style="display:none">WhatsApp</a>
            </div>
            <button type="button" class="btn btn-sm" onclick="ERP.closeModal('erp-pdf-modal')">Cerrar (Esc)</button>
          </div>
        </div>`;
      document.body.appendChild(bd);
    }
    bd.querySelector('#erp-pdf-title').textContent = title;
    const frame = bd.querySelector('#erp-pdf-frame');
    frame.src = url;
    const dl = bd.querySelector('#erp-pdf-dl');
    dl.href = url;
    const wa = bd.querySelector('#erp-pdf-wa');
    if (waHref) { wa.href = waHref; wa.style.display = 'inline-flex'; }
    else { wa.style.display = 'none'; }
    bd.querySelector('#erp-pdf-print').onclick = () => {
      try { frame.contentWindow.focus(); frame.contentWindow.print(); }
      catch (_) { window.open(url, '_blank'); }
    };
    bd.classList.add('open');
  }

  function previewPdfFromEl(el) {
    if (!el || !el.dataset) return;
    previewPdf(el.dataset.pdfUrl || '', el.dataset.pdfTitle || 'Vista Previa PDF', el.dataset.pdfWa || '');
  }

  function escapeHtml(val) {
    if (val === null || val === undefined) return '';
    return String(val)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function normalizeText(val) {
    if (val === null || val === undefined) return '';
    return String(val)
      .normalize('NFD')
      .replace(/[\u0300-\u036f]/g, '')
      .toLowerCase();
  }

  function highlightMatch(text, query) {
    const raw = String(text === null || text === undefined ? '' : text);
    const tokens = normalizeText(query).split(/\s+/).filter((t) => t.length >= 1);
    if (!tokens.length || !raw) return escapeHtml(raw);

    // Build mapping from accent-stripped string indices back to original char indices
    const chars = Array.from(raw);
    let norm = '';
    const mapIdx = [];
    for (let i = 0; i < chars.length; i++) {
      const stripped = chars[i].normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
      for (let k = 0; k < stripped.length; k++) {
        norm += stripped[k];
        mapIdx.push(i);
      }
    }
    const marks = new Array(chars.length).fill(false);
    tokens.forEach((tok) => {
      let pos = 0;
      while ((pos = norm.indexOf(tok, pos)) !== -1) {
        for (let j = pos; j < pos + tok.length && j < mapIdx.length; j++) {
          marks[mapIdx[j]] = true;
        }
        pos += tok.length;
      }
    });

    let out = '';
    let inMark = false;
    for (let i = 0; i < chars.length; i++) {
      if (marks[i] && !inMark) { out += '<mark class="pos-hl">'; inMark = true; }
      else if (!marks[i] && inMark) { out += '</mark>'; inMark = false; }
      out += escapeHtml(chars[i]);
    }
    if (inMark) out += '</mark>';
    return out;
  }

  function fmtArs(val, sym = '$') {
    const n = Number(val || 0);
    if (Number.isNaN(n)) return `${sym} 0,00`;
    const neg = n < 0 ? '-' : '';
    const abs = Math.abs(n).toFixed(2);
    const parts = abs.split('.');
    parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, '.');
    return `${neg}${sym} ${parts[0]},${parts[1]}`;
  }

  function fmtQty(val) {
    const n = Number(val || 0);
    if (Number.isNaN(n)) return '0';
    if (Math.abs(n - Math.round(n)) < 0.0005) return String(Math.round(n));
    return n.toFixed(3).replace(/0+$/, '').replace(/\.$/, '');
  }

  function debounce(fn, ms = 260) {
    let t;
    return (...args) => {
      clearTimeout(t);
      t = setTimeout(() => fn(...args), ms);
    };
  }

  function toast(msg, type = 'info', duration = 3800) {
    let box = document.getElementById('toast-container');
    if (!box) {
      box = document.createElement('div');
      box.id = 'toast-container';
      document.body.appendChild(box);
    }
    const el = document.createElement('div');
    el.className = `toast ${type}`;
    el.textContent = msg;
    box.appendChild(el);
    setTimeout(() => {
      el.style.opacity = '0';
      el.style.transform = 'translateY(8px)';
      el.style.transition = 'all 0.2s';
      setTimeout(() => el.remove(), 220);
    }, duration);
  }

  async function api(url, opts = {}) {
    const method = (opts.method || 'GET').toUpperCase();
    const headers = Object.assign({}, opts.headers || {});
    if (method !== 'GET' && method !== 'HEAD') {
      headers['X-CSRF-Token'] = getCsrf();
    }
    if (opts.body && !(opts.body instanceof FormData) && typeof opts.body !== 'string') {
      headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(opts.body);
    }
    const res = await fetch(url, Object.assign({}, opts, { headers, credentials: 'same-origin' }));
    if (res.status === 401 && !window.location.pathname.startsWith('/login')) {
      window.location.href = '/login';
      throw new Error('Sesión expirada');
    }
    const ct = res.headers.get('content-type') || '';
    if (!res.ok) {
      let detail = `Error HTTP ${res.status}`;
      let payload = {};
      if (ct.includes('application/json')) {
        payload = await res.json().catch(() => ({}));
        if (typeof payload.detail === 'string' && payload.detail) detail = payload.detail;
        else if (payload.detail && typeof payload.detail === 'object' && payload.detail.message) detail = payload.detail.message;
      }
      const err = new Error(detail);
      err.status = res.status;
      err.code = payload.code || (payload.detail && payload.detail.code) || '';
      err.payload = payload;
      throw err;
    }
    if (ct.includes('application/json')) return res.json();
    return res;
  }

  function openModal(id) {
    const el = document.getElementById(id);
    if (!el) return;
    el.classList.add('open');
    const firstInput = el.querySelector('input:not([type="hidden"]):not([disabled]), select:not([disabled]), textarea:not([disabled])');
    if (firstInput) setTimeout(() => firstInput.focus(), 40);
  }

  function closeModal(id) {
    const el = document.getElementById(id);
    if (el) el.classList.remove('open');
  }

  function closeAllModals() {
    document.querySelectorAll('.modal-backdrop.open').forEach((m) => m.classList.remove('open'));
  }

  function confirmDialog({ title = 'Confirmar acción', message = '¿Estás seguro?', confirmText = 'Confirmar', danger = false }) {
    return new Promise((resolve) => {
      let bd = document.getElementById('erp-confirm-modal');
      if (!bd) {
        bd = document.createElement('div');
        bd.id = 'erp-confirm-modal';
        bd.className = 'modal-backdrop';
        bd.innerHTML = `
          <div class="modal-box modal-sm">
            <div class="modal-header">
              <h3 class="modal-title" id="erp-confirm-title"></h3>
              <button type="button" class="btn btn-ghost btn-icon" id="erp-confirm-x">&times;</button>
            </div>
            <div class="modal-body" id="erp-confirm-msg"></div>
            <div class="modal-footer">
              <button type="button" class="btn" id="erp-confirm-cancel">Cancelar</button>
              <button type="button" class="btn" id="erp-confirm-ok"></button>
            </div>
          </div>`;
        document.body.appendChild(bd);
      }
      bd.querySelector('#erp-confirm-title').textContent = title;
      bd.querySelector('#erp-confirm-msg').textContent = message;
      const okBtn = bd.querySelector('#erp-confirm-ok');
      okBtn.textContent = confirmText;
      okBtn.className = `btn ${danger ? 'btn-danger' : 'btn-primary'}`;

      const cleanup = (val) => {
        bd.classList.remove('open');
        okBtn.onclick = null;
        bd.querySelector('#erp-confirm-cancel').onclick = null;
        bd.querySelector('#erp-confirm-x').onclick = null;
        resolve(val);
      };
      okBtn.onclick = () => cleanup(true);
      bd.querySelector('#erp-confirm-cancel').onclick = () => cleanup(false);
      bd.querySelector('#erp-confirm-x').onclick = () => cleanup(false);
      bd.classList.add('open');
      setTimeout(() => okBtn.focus(), 30);
    });
  }

  function toggleTheme() {
    const cur = document.documentElement.getAttribute('data-theme') || 'light';
    const next = cur === 'dark' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', next);
    localStorage.setItem('ferr_theme', next);
    window.dispatchEvent(new CustomEvent('themechange', { detail: next }));
  }

  async function logout() {
    try {
      await api('/api/auth/logout', { method: 'POST' });
    } catch (_) {}
    window.location.href = '/login';
  }

  function estadoBadge(estado) {
    const e = String(estado || '').toLowerCase();
    const map = {
      confirmada: ['Pagada / OK', 'badge-green'],
      pagada: ['Pagada', 'badge-green'],
      emitido: ['Emitido', 'badge-green'],
      emitida: ['Emitida', 'badge-green'],
      cobrado: ['Cobrado', 'badge-green'],
      abierta: ['Abierta', 'badge-green'],
      pendiente: ['Pendiente', 'badge-amber'],
      parcial: ['Parcial', 'badge-amber'],
      en_cartera: ['En Cartera', 'badge-blue'],
      depositado: ['Depositado', 'badge-blue'],
      endosado: ['Endosado', 'badge-slate'],
      convertida: ['Convertida', 'badge-blue'],
      reservada: ['Reservada', 'badge-amber'],
      cerrada: ['Cerrada', 'badge-slate'],
      vencida: ['Vencida', 'badge-red'],
      anulada: ['Anulada', 'badge-red'],
      rechazado: ['Rechazado', 'badge-red'],
    };
    const [lbl, cls] = map[e] || [estado || '-', 'badge-slate'];
    return `<span class="badge ${cls}">${escapeHtml(lbl)}</span>`;
  }

  function whatsappLink(phone, text) {
    const digits = String(phone || '').replace(/\D/g, '');
    if (!digits) return '';
    const encoded = encodeURIComponent(text || '').replace(/'/g, '%27');
    return `https://wa.me/${digits}?text=${encoded}`;
  }

  // ==================== VALIDATION & LIVE INPUT MASKS ====================
  const CUIT_W = [5, 4, 3, 2, 7, 6, 5, 4, 3, 2];
  const CODE_RE = /^[A-Za-z0-9._/-]{1,40}$/;
  const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/;
  const PHONE_RE = /^[0-9+\-\s()]{8,20}$/;

  function formatCuitStr(raw) {
    const d = String(raw || '').replace(/\D/g, '').slice(0, 11);
    if (d.length <= 2) return d;
    if (d.length <= 10) return `${d.slice(0, 2)}-${d.slice(2)}`;
    return `${d.slice(0, 2)}-${d.slice(2, 10)}-${d.slice(10)}`;
  }

  function validateCuitMod11(raw) {
    const s = String(raw || '').trim();
    if (!s) return { ok: true, formatted: '' };
    const d = s.replace(/[-\s]/g, '');
    if (!/^\d{11}$/.test(d)) return { ok: false, msg: 'El CUIT debe tener exactamente 11 dígitos.' };
    const pref = Number(d.slice(0, 2));
    if (![20, 23, 24, 25, 26, 27, 30, 33, 34].includes(pref)) {
      return { ok: false, msg: `Prefijo de CUIT inválido (${d.slice(0, 2)}).` };
    }
    let sum = 0;
    for (let i = 0; i < 10; i++) sum += Number(d[i]) * CUIT_W[i];
    const rem = sum % 11;
    const expected = rem === 0 ? 0 : (rem === 1 ? 9 : 11 - rem);
    if (Number(d[10]) !== expected) {
      return { ok: false, msg: 'CUIT inválido: dígito verificador incorrecto (Módulo 11).' };
    }
    return { ok: true, formatted: formatCuitStr(d) };
  }

  function validateCuitOrDni(raw, condIva = 'CF') {
    const s = String(raw || '').trim();
    if (!s) return { ok: true, formatted: '' };
    if (/[^0-9\-\s]/.test(s)) return { ok: false, msg: 'Solo se permiten números y guiones.' };
    const d = s.replace(/[-\s]/g, '');
    if (condIva === 'CF' && (d === '0' || d === '00000000')) return { ok: true, formatted: d };
    if (['RI', 'MT', 'EX'].includes(condIva)) return validateCuitMod11(d);
    if (d.length === 11) return validateCuitMod11(d);
    if ((d.length === 7 || d.length === 8) && Number(d) > 0) return { ok: true, formatted: d };
    return { ok: false, msg: 'Ingresá un DNI (7-8 dígitos) o un CUIT válido (11 dígitos).' };
  }

  function setFieldError(el, msg) {
    if (!el) return;
    el.classList.add('input-error');
    const parent = el.closest('.form-group') || el.parentElement;
    if (!parent) return;
    let err = parent.querySelector('.field-error');
    if (!err) {
      err = document.createElement('div');
      err.className = 'field-error';
      parent.appendChild(err);
    }
    err.textContent = msg;
  }

  function clearFieldError(el) {
    if (!el) return;
    el.classList.remove('input-error');
    const parent = el.closest('.form-group') || el.parentElement;
    const err = parent && parent.querySelector('.field-error');
    if (err) err.remove();
  }

  function clearAllErrors(container) {
    const root = typeof container === 'string' ? document.getElementById(container) : container;
    if (!root) return;
    root.querySelectorAll('.input-error').forEach((e) => e.classList.remove('input-error'));
    root.querySelectorAll('.field-error').forEach((e) => e.remove());
  }

  function validateField(el) {
    if (!el || el.disabled) return true;
    clearFieldError(el);
    const val = String(el.value || '').trim();
    const mask = el.dataset.mask || '';
    const isReq = el.hasAttribute('required') || el.dataset.required === '1';

    if (isReq && !val) {
      setFieldError(el, 'Este campo es obligatorio.');
      return false;
    }
    if (!val) return true;

    if (mask === 'cuit') {
      const r = validateCuitMod11(val);
      if (!r.ok) { setFieldError(el, r.msg); return false; }
      el.value = r.formatted;
    } else if (mask === 'dni-cuit') {
      const condSel = el.dataset.condSelector ? document.querySelector(el.dataset.condSelector) : null;
      const cond = condSel ? condSel.value : 'CF';
      const r = validateCuitOrDni(val, cond);
      if (!r.ok) { setFieldError(el, r.msg); return false; }
      el.value = r.formatted;
    } else if (mask === 'code') {
      if (!CODE_RE.test(val)) {
        setFieldError(el, 'Solo letras, números y . _ / - sin espacios (máx. 40).');
        return false;
      }
    } else if (mask === 'phone') {
      if (!PHONE_RE.test(val) || val.replace(/\D/g, '').length < 7) {
        setFieldError(el, 'Teléfono inválido (8 a 20 caracteres numéricos).');
        return false;
      }
    } else if (el.type === 'email' || mask === 'email') {
      if (!EMAIL_RE.test(val)) {
        setFieldError(el, 'Formato de email inválido.');
        return false;
      }
    } else if (el.type === 'number' || mask === 'decimal' || mask === 'int') {
      const n = Number(val.replace(',', '.'));
      if (Number.isNaN(n) || !Number.isFinite(n)) {
        setFieldError(el, 'Ingresá un número válido.');
        return false;
      }
      if (el.min !== '' && n < Number(el.min)) {
        setFieldError(el, `El valor mínimo permitido es ${el.min}.`);
        return false;
      }
      if (el.max !== '' && n > Number(el.max)) {
        setFieldError(el, `El valor máximo permitido es ${el.max}.`);
        return false;
      }
      if (mask === 'int' && !Number.isInteger(n)) {
        setFieldError(el, 'Solo se permiten números enteros.');
        return false;
      }
    }
    return true;
  }

  function validateContainer(container) {
    const root = typeof container === 'string' ? document.getElementById(container) : container;
    if (!root) return true;
    clearAllErrors(root);
    let firstInvalid = null;
    root.querySelectorAll('input, select, textarea').forEach((el) => {
      if (!validateField(el) && !firstInvalid) firstInvalid = el;
    });
    if (firstInvalid) {
      firstInvalid.focus();
      toast('Revisá los campos marcados en rojo.', 'warning');
      return false;
    }
    return true;
  }

  async function withLoading(btn, fn) {
    if (!btn) return fn();
    if (btn.disabled) return;
    const prev = btn.textContent;
    btn.disabled = true;
    btn.dataset.busy = '1';
    try {
      return await fn();
    } finally {
      btn.disabled = false;
      delete btn.dataset.busy;
      if (btn.textContent === 'Procesando...') btn.textContent = prev;
    }
  }

  // Global live input filters (block letters in numeric/CUIT/phone, block spaces in code)
  document.addEventListener('keydown', (e) => {
    const el = e.target;
    if (!el || el.tagName !== 'INPUT') return;
    if (el.type === 'number' && ['e', 'E', '+'].includes(e.key)) {
      e.preventDefault();
    }
  });

  document.addEventListener('input', (e) => {
    const el = e.target;
    if (!el || el.tagName !== 'INPUT') return;
    clearFieldError(el);
    const mask = el.dataset.mask;
    if (!mask) return;
    if (mask === 'cuit') {
      el.value = formatCuitStr(el.value);
    } else if (mask === 'dni-cuit') {
      const d = el.value.replace(/\D/g, '').slice(0, 11);
      el.value = d.length > 8 ? formatCuitStr(d) : d;
    } else if (mask === 'phone') {
      el.value = el.value.replace(/[^0-9+\-\s()]/g, '').slice(0, 20);
    } else if (mask === 'code') {
      el.value = el.value.replace(/[^A-Za-z0-9._/-]/g, '').slice(0, 40);
    } else if (mask === 'int') {
      el.value = el.value.replace(/[^0-9]/g, '');
    } else if (mask === 'decimal') {
      el.value = el.value.replace(/[^0-9.,]/g, '');
    }
  });

  document.addEventListener('blur', (e) => {
    const el = e.target;
    if (el && (el.dataset && el.dataset.mask || el.type === 'email')) {
      validateField(el);
    }
  }, true);

  // Global keyboard shortcuts: Esc closes modals, Ctrl+K opens global search
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      closeAllModals();
    }
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
      const gs = document.getElementById('global-search-modal');
      if (gs) {
        e.preventDefault();
        openModal('global-search-modal');
      }
    }
  });

  // Backdrop click closes modal
  document.addEventListener('click', (e) => {
    if (e.target.classList && e.target.classList.contains('modal-backdrop') && e.target.id !== 'erp-confirm-modal') {
      e.target.classList.remove('open');
    }
  });

  // Setup global search + sidebar controls when DOM ready
  document.addEventListener('DOMContentLoaded', () => {
    const sb = document.getElementById('app-sidebar');
    const colBtn = document.getElementById('btn-collapse-sidebar');
    const mobBtn = document.getElementById('btn-mobile-menu');
    const mobBg = document.getElementById('mobile-backdrop');

    if (sb && localStorage.getItem('ferr_sb_collapsed') === '1') {
      sb.classList.add('collapsed');
    }
    if (colBtn && sb) {
      colBtn.addEventListener('click', () => {
        sb.classList.toggle('collapsed');
        localStorage.setItem('ferr_sb_collapsed', sb.classList.contains('collapsed') ? '1' : '0');
      });
    }
    if (mobBtn && sb && mobBg) {
      const openDrawer = () => { sb.classList.toggle('mobile-open'); mobBg.classList.toggle('open'); };
      mobBtn.addEventListener('click', openDrawer);
      const bottomMenuBtn = document.getElementById('btn-bottom-menu');
      if (bottomMenuBtn) bottomMenuBtn.addEventListener('click', openDrawer);
      mobBg.addEventListener('click', () => {
        sb.classList.remove('mobile-open');
        mobBg.classList.remove('open');
      });
    }

    // Auto-enhance ALL tables with data-label attributes so they become clean cards on mobile
    function labelTable(tbl) {
      const ths = [...tbl.querySelectorAll('thead th')];
      if (!ths.length) return;
      tbl.classList.add('mobile-cards');
      const labels = ths.map((th) => th.textContent.trim());
      tbl.querySelectorAll('tbody tr').forEach((tr) => {
        const tds = tr.querySelectorAll('td');
        if (tds.length === 1 && tds[0].hasAttribute('colspan')) return;
        tds.forEach((td, i) => {
          if (!td.hasAttribute('data-label')) {
            td.setAttribute('data-label', labels[i] || '');
          }
        });
      });
    }
    document.querySelectorAll('table.tbl').forEach(labelTable);
    const mo = new MutationObserver((muts) => {
      const touched = new Set();
      muts.forEach((m) => {
        const tbl = m.target && m.target.closest ? m.target.closest('table.tbl') : null;
        if (tbl) touched.add(tbl);
        m.addedNodes && m.addedNodes.forEach((n) => {
          if (n.nodeType === 1) {
            if (n.matches && n.matches('table.tbl')) touched.add(n);
            else if (n.querySelectorAll) n.querySelectorAll('table.tbl').forEach((t) => touched.add(t));
          }
        });
      });
      touched.forEach(labelTable);
    });
    mo.observe(document.body, { childList: true, subtree: true });

    const gsInput = document.getElementById('global-search-input');
    const gsResults = document.getElementById('global-search-results');
    if (gsInput && gsResults) {
      gsInput.addEventListener('input', debounce(async () => {
        const q = gsInput.value.trim();
        if (!q) {
          gsResults.innerHTML = '<div class="empty-state">Escribí un código, producto, cliente o número de comprobante...</div>';
          return;
        }
        try {
          const data = await api(`/api/global-search?q=${encodeURIComponent(q)}`);
          let html = '';
          if (data.productos.length) {
            html += '<div style="font-size:11px;font-weight:700;color:var(--text-subtle);margin:6px 0">PRODUCTOS</div>';
            data.productos.forEach((p) => {
              html += `<a href="/productos?q=${encodeURIComponent(p.codigo)}" class="pos-dd-item" style="text-decoration:none;color:inherit">
                <div><strong>${escapeHtml(p.codigo)}</strong> - ${escapeHtml(p.nombre)}</div>
                <div class="num">${fmtArs(p.precio_l1)} <span class="badge badge-slate">Stk ${fmtQty(p.stock)}</span></div>
              </a>`;
            });
          }
          if (data.clientes.length) {
            html += '<div style="font-size:11px;font-weight:700;color:var(--text-subtle);margin:10px 0 6px">CLIENTES</div>';
            data.clientes.forEach((c) => {
              html += `<a href="/clientes?id=${c.id}" class="pos-dd-item" style="text-decoration:none;color:inherit">
                <div><strong>${escapeHtml(c.nombre)}</strong> <span style="color:var(--text-subtle)">${escapeHtml(c.cuit_dni)}</span></div>
                <div class="num">Saldo: ${fmtArs(c.saldo_cc)}</div>
              </a>`;
            });
          }
          if (data.comprobantes.length) {
            html += '<div style="font-size:11px;font-weight:700;color:var(--text-subtle);margin:10px 0 6px">COMPROBANTES</div>';
            data.comprobantes.forEach((v) => {
              html += `<a href="/documentos?q=${encodeURIComponent(v.numero_completo)}" class="pos-dd-item" style="text-decoration:none;color:inherit">
                <div><strong>${escapeHtml(v.numero_completo)}</strong> - ${escapeHtml(v.cliente_nombre)}</div>
                <div class="num">${fmtArs(v.total)} ${estadoBadge(v.estado)}</div>
              </a>`;
            });
          }
          if (!html) html = '<div class="empty-state">Sin resultados para esa búsqueda.</div>';
          gsResults.innerHTML = html;
        } catch (err) {
          gsResults.innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
        }
      }, 220));
    }
  });

  return {
    setCsrf,
    previewPdf,
    previewPdfFromEl,
    escapeHtml,
    normalizeText,
    highlightMatch,
    fmtArs,
    fmtQty,
    debounce,
    toast,
    api,
    openModal,
    closeModal,
    closeAllModals,
    confirmDialog,
    toggleTheme,
    logout,
    estadoBadge,
    whatsappLink,
    formatCuitStr,
    validateCuitMod11,
    validateCuitOrDni,
    setFieldError,
    clearFieldError,
    clearAllErrors,
    validateField,
    validateContainer,
    withLoading,
  };
})();
