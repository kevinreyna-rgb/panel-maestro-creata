/* ==========================================================================
   api.js — Cliente HTTP con AbortController, caché SWR en memoria, utilidades
   de formato y componentes base (imágenes lazy/async + esqueletos sin texto)
   ========================================================================== */

(function (window) {
  'use strict';

  const READONLY_POST_URLS = new Set([
    '/api/budget/simulate',
    '/api/config/parameters/preview',
    '/api/inventory-analysis/preview',
  ]);

  const API = {
    _cache: new Map(), // fullUrl -> { data, sig, ts }
    _controllers: new Map(), // key -> AbortController
    _defaultTtlMs: 90000,

    buildUrl(url, params) {
      let fullUrl = url;
      if (params) {
        const qs = new URLSearchParams();
        Object.keys(params)
          .sort()
          .forEach((k) => {
            const v = params[k];
            if (v !== undefined && v !== null && v !== '') {
              qs.append(k, typeof v === 'object' ? JSON.stringify(v) : String(v));
            }
          });
        const str = qs.toString();
        if (str) fullUrl += (fullUrl.includes('?') ? '&' : '?') + str;
      }
      return fullUrl;
    },

    isAbortError(err) {
      return Boolean(err && (err.name === 'AbortError' || err.code === 'ABORT_ERR'));
    },

    abort(key) {
      const ctrl = this._controllers.get(key);
      if (ctrl) {
        try { ctrl.abort(); } catch (_) {}
        this._controllers.delete(key);
      }
    },

    abortAll() {
      this._controllers.forEach((ctrl) => {
        try { ctrl.abort(); } catch (_) {}
      });
      this._controllers.clear();
    },

    invalidateCache(prefix) {
      if (!prefix) {
        this._cache.clear();
        return;
      }
      Array.from(this._cache.keys()).forEach((k) => {
        if (k.startsWith(prefix)) this._cache.delete(k);
      });
    },

    getCached(url, params, maxAgeMs) {
      const fullUrl = this.buildUrl(url, params);
      const entry = this._cache.get(fullUrl);
      if (!entry) return null;
      const limit = maxAgeMs !== undefined ? maxAgeMs : this._defaultTtlMs;
      if (limit > 0 && Date.now() - entry.ts > limit) return null;
      return entry.data;
    },

    _exceedsSizeBudget(root, maxBytes) {
      let approx = 0;
      let steps = 0;
      const stack = [root];
      while (stack.length) {
        const cur = stack.pop();
        steps += 1;
        if (steps > 6000 || approx > maxBytes) return true;
        if (cur === null || cur === undefined) {
          approx += 4;
        } else if (typeof cur === 'string') {
          approx += cur.length + 2;
        } else if (typeof cur === 'number' || typeof cur === 'boolean') {
          approx += 8;
        } else if (Array.isArray(cur)) {
          approx += 2;
          for (let i = 0; i < cur.length; i += 1) {
            stack.push(cur[i]);
          }
        } else if (typeof cur === 'object') {
          approx += 2;
          const keys = Object.keys(cur);
          for (let i = 0; i < keys.length; i += 1) {
            approx += keys[i].length + 4;
            stack.push(cur[keys[i]]);
          }
        }
      }
      return approx > maxBytes;
    },

    _setCache(fullUrl, data) {
      const prev = this._cache.get(fullUrl);
      if (prev && prev.data === data) {
        this._cache.delete(fullUrl);
        this._cache.set(fullUrl, { data, sig: prev.sig, ts: Date.now() });
        return false;
      }
      let sig = null;
      if (!this._exceedsSizeBudget(data, 200 * 1024)) {
        try {
          const s = JSON.stringify(data);
          if (s && s.length <= 200 * 1024) sig = s;
        } catch (_) {
          sig = null;
        }
      }
      const changed = !prev || sig === null || prev.sig === null || prev.sig !== sig;
      this._cache.delete(fullUrl);
      this._cache.set(fullUrl, { data, sig, ts: Date.now() });
      // Limitar tamaño máximo del caché en memoria
      if (this._cache.size > 120) {
        const oldestKey = this._cache.keys().next().value;
        if (oldestKey) this._cache.delete(oldestKey);
      }
      return changed;
    },

    async request(url, options) {
      const opts = Object.assign(
        {
          method: 'GET',
          credentials: 'same-origin',
          headers: {},
        },
        options || {}
      );

      if (opts.cache === false) {
        opts.cache = 'no-store';
      } else if (opts.cache === true) {
        delete opts.cache;
      }

      if (opts.body && !(opts.body instanceof FormData) && typeof opts.body === 'object') {
        opts.headers['Content-Type'] = 'application/json';
        opts.body = JSON.stringify(opts.body);
      }

      const resp = await fetch(url, opts);
      const ct = resp.headers.get('content-type') || '';
      let data = null;
      if (ct.includes('application/json')) {
        data = await resp.json();
      } else {
        data = await resp.text();
      }

      if (!resp.ok) {
        const err = new Error(
          (data && data.error) || (typeof data === 'string' && data) || `Error HTTP ${resp.status}`
        );
        err.status = resp.status;
        err.code = data && data.code ? data.code : null;
        err.payload = data;
        const cleanPath = String(url || '').split('?')[0];
        if (
          resp.status === 401 &&
          err.code !== 'invalid_password' &&
          cleanPath !== '/api/auth/login' &&
          window.App &&
          typeof window.App.onUnauthorized === 'function'
        ) {
          window.App.onUnauthorized();
        } else if (
          resp.status === 403 &&
          err.code === 'password_change_required' &&
          window.App &&
          typeof window.App.showForcePasswordChange === 'function'
        ) {
          window.App.showForcePasswordChange();
        }
        throw err;
      }

      const method = String(opts.method || 'GET').toUpperCase();
      const reqPath = String(url || '').split('?')[0];
      if ((method === 'POST' || method === 'DELETE' || method === 'PUT' || method === 'PATCH') && !READONLY_POST_URLS.has(reqPath)) {
        if (reqPath === '/api/auth/ui-state') {
          // UI/tour state does not alter domain data cache
        } else if (reqPath === '/api/views' || reqPath.startsWith('/api/views/')) {
          this.invalidateCache('/api/views');
        } else {
          this.invalidateCache();
        }
      }

      return data;
    },

    async get(url, params, opts) {
      const fullUrl = this.buildUrl(url, params);
      const data = await this.request(fullUrl, Object.assign({ method: 'GET' }, opts || {}));
      if (!opts || opts.cache !== false) {
        this._setCache(fullUrl, data);
      }
      return data;
    },

    async getCancellable(key, url, params, opts) {
      this.abort(key);
      const ctrl = new AbortController();
      this._controllers.set(key, ctrl);
      const fullUrl = this.buildUrl(url, params);
      try {
        const data = await this.request(fullUrl, Object.assign({ method: 'GET', signal: ctrl.signal }, opts || {}));
        if (!opts || opts.cache !== false) {
          this._setCache(fullUrl, data);
        }
        return data;
      } finally {
        if (this._controllers.get(key) === ctrl) {
          this._controllers.delete(key);
        }
      }
    },

    /**
     * Stale-While-Revalidate con cancelación automática:
     * 1) Si existe en caché en memoria, invoca `onData(cached, true)` al instante (0 ms).
     * 2) Lanza GET cancelable en segundo plano y solo vuelve a invocar `onData(fresh, false)`
     *    si no había caché o si el contenido realmente cambió.
     */
    async fetchSWR(key, url, params, { onData, onError, maxAgeMs } = {}) {
      const fullUrl = this.buildUrl(url, params);
      const cached = this.getCached(url, params, maxAgeMs !== undefined ? maxAgeMs : 300000);
      let hadCache = false;
      if (cached && typeof onData === 'function') {
        hadCache = true;
        onData(cached, true);
      }

      this.abort(key);
      const ctrl = new AbortController();
      this._controllers.set(key, ctrl);

      try {
        const fresh = await this.request(fullUrl, { method: 'GET', signal: ctrl.signal });
        const changed = this._setCache(fullUrl, fresh);
        if ((!hadCache || changed) && typeof onData === 'function') {
          onData(fresh, false);
        }
        return fresh;
      } catch (err) {
        if (this.isAbortError(err)) return null;
        if (!hadCache) {
          if (typeof onError === 'function') onError(err);
          else throw err;
        }
        return null;
      } finally {
        if (this._controllers.get(key) === ctrl) {
          this._controllers.delete(key);
        }
      }
    },

    post(url, body) {
      return this.request(url, { method: 'POST', body });
    },

    patch(url, body) {
      return this.request(url, { method: 'PATCH', body });
    },

    del(url) {
      return this.request(url, { method: 'DELETE' });
    },

    /* ---- Auth ---- */
    getDemoUsers() { return this.get('/api/auth/demo-users', null, { cache: false }); },
    login(username, password) { return this.post('/api/auth/login', { username, password }); },
    logout() { return this.post('/api/auth/logout', {}); },
    me() { return this.get('/api/me', null, { cache: false }); },
    changePassword(current_password, new_password, confirm_password) {
      return this.post('/api/auth/change-password', { current_password, new_password, confirm_password });
    },

    /* ---- Inicio y Panel Maestro ---- */
    getInicio(key) { return key ? this.getCancellable(key, '/api/inicio') : this.get('/api/inicio'); },
    getPanel(params, key) { return key ? this.getCancellable(key, '/api/panel', params) : this.get('/api/panel', params); },
    getProduct(id, params, key) {
      const u = `/api/products/${encodeURIComponent(id)}`;
      return key ? this.getCancellable(key, u, params) : this.get(u, params);
    },
    getProductExhibirOptions(id) {
      return this.get(`/api/products/${encodeURIComponent(id)}/exhibir-options`, null, { cache: false });
    },
    editPanel(payload) { return this.post('/api/panel/edit', payload); },
    undoPanel(undoToken) { return this.post('/api/panel/undo', undoToken ? { undo_token: undoToken } : {}); },
    getViews() { return this.get('/api/views'); },
    saveView(payload) { return this.post('/api/views', payload); },
    saveUiState(payload) { return this.post('/api/auth/ui-state', payload); },
    deleteView(id) { return this.del(`/api/views/${encodeURIComponent(id)}`); },
    createProduct(payload) { return this.post('/api/products', payload); },
    addComment(productId, payload) { return this.post(`/api/products/${encodeURIComponent(productId)}/comments`, payload); },
    sendAnalysisFeedback(productId, payload) { return this.post(`/api/products/${encodeURIComponent(productId)}/analysis-feedback`, payload); },
    syncPhotos() { return this.post('/api/photos/sync', {}); },
    exportExcelUrl(params) {
      const qs = new URLSearchParams();
      if (params) {
        Object.keys(params).forEach((k) => {
          const v = params[k];
          if (v !== undefined && v !== null && v !== '') {
            qs.append(k, typeof v === 'object' ? JSON.stringify(v) : String(v));
          }
        });
      }
      const str = qs.toString();
      return '/api/export/excel' + (str ? '?' + str : '');
    },

    /* ---- Categorías DOC 4 ---- */
    getCategoryProposals(params) { return this.get('/api/categories/proposals', params, { cache: false }); },
    recalculateCategories(payload) { return this.post('/api/categories/recalculate', payload || {}); },
    decideCategory(payload) { return this.post('/api/categories/decide', payload); },
    importInitialCategoriesExcel(file, dryRun, reason) {
      const fd = new FormData();
      fd.append('file', file);
      fd.append('dry_run', dryRun ? '1' : '0');
      if (reason) fd.append('reason', reason);
      return this.request('/api/categories/import-initial', { method: 'POST', body: fd });
    },
    getCategoryHistory(productId, limit) {
      return this.get(`/api/categories/${encodeURIComponent(productId)}/history`, limit ? { limit } : null, { cache: false });
    },

    /* ---- Presupuesto y Pedidos ---- */
    getBudget(key) { return key ? this.getCancellable(key, '/api/budget') : this.get('/api/budget'); },
    simulateBudget(payload) { return this.post('/api/budget/simulate', payload); },
    applyBudgetSimulator(payload) { return this.post('/api/budget/apply-simulator', payload); },
    submitProposal(payload) { return this.post('/api/proposals/submit', payload); },
    getProposalPreview(proposalId) { return this.get('/api/proposals/preview', proposalId ? { proposal_id: proposalId } : null, { cache: false }); },
    decideProposal(id, payload) { return this.post(`/api/proposals/${encodeURIComponent(id)}/decide`, payload); },
    returnProposal(id, payload) { return this.post(`/api/proposals/${encodeURIComponent(id)}/return`, payload); },
    confirmDraftPo(poId, payload) { return this.post(`/api/purchase-orders/${encodeURIComponent(poId)}/confirm`, payload); },
    cancelOrder(id, payload) { return this.post(`/api/orders/${encodeURIComponent(id)}/cancel`, payload); },
    requestOrderDate(id, payload) { return this.post(`/api/orders/${encodeURIComponent(id)}/request-date`, payload); },

    /* ---- Sesión de compra por categoría, canasta importación y pendientes ---- */
    getPurchaseSchedule() { return this.get('/api/purchase-sessions/schedule', null, { cache: false }); },
    listPurchaseSessions(params) { return this.get('/api/purchase-sessions', params, { cache: false }); },
    openPurchaseSession(payload) { return this.post('/api/purchase-sessions/open', payload || {}); },
    getPurchaseSession(id) { return this.get(`/api/purchase-sessions/${encodeURIComponent(id)}`, null, { cache: false }); },
    getPurchaseSessionTotals(id) { return this.get(`/api/purchase-sessions/${encodeURIComponent(id)}/totals`, null, { cache: false }); },
    patchPurchaseSessionLine(sessionId, lineId, payload) {
      return this.patch(`/api/purchase-sessions/${encodeURIComponent(sessionId)}/lines/${encodeURIComponent(lineId)}`, payload);
    },
    bulkSelectPurchaseLines(sessionId, payload) {
      return this.post(`/api/purchase-sessions/${encodeURIComponent(sessionId)}/select`, payload);
    },
    authorizeSessionBudgetOverride(sessionId, payload) {
      return this.post(`/api/purchase-sessions/${encodeURIComponent(sessionId)}/budget-override`, payload);
    },
    sendSessionToPreview(sessionId, payload) {
      return this.post(`/api/purchase-sessions/${encodeURIComponent(sessionId)}/preview`, payload || {});
    },
    closePurchaseSession(sessionId) {
      return this.post(`/api/purchase-sessions/${encodeURIComponent(sessionId)}/close`, {});
    },
    getPendingDecisions(category) {
      return this.get('/api/purchase-pending-decisions', category ? { category } : null, { cache: false });
    },
    resolvePendingDecision(lineId, payload) {
      return this.post(`/api/purchase-pending-decisions/${encodeURIComponent(lineId)}/resolve`, payload);
    },
    getImportBaskets() { return this.get('/api/import-baskets', null, { cache: false }); },
    removeImportBasketLine(supplierId, lineId) {
      return this.del(`/api/import-baskets/${encodeURIComponent(supplierId)}/lines/${encodeURIComponent(lineId)}`);
    },
    closeImportBasket(supplierId, payload) {
      return this.post(`/api/import-baskets/${encodeURIComponent(supplierId)}/close`, payload);
    },
    getPurchaseLearning() { return this.get('/api/purchase-learning', null, { cache: false }); },

    /* ---- Promociones ---- */
    getPromotions(key) { return key ? this.getCancellable(key, '/api/promotions') : this.get('/api/promotions'); },
    schedulePromotion(payload) { return this.post('/api/promotions/schedule', payload); },
    applyDynamicPromotion(payload) { return this.post('/api/promotions/apply-dynamic', payload); },
    actRezagado(id, payload) { return this.post(`/api/promotions/rezagados/${encodeURIComponent(id)}`, payload); },
    cancelPromoBatch(id, payload) { return this.post(`/api/promotions/batches/${encodeURIComponent(id)}/cancel`, payload); },
    printablePromoBatchUrl(id) { return `/api/promotions/batches/${encodeURIComponent(id)}/printable`; },

    /* ---- Tiendas ---- */
    getStores(storeId, key) {
      const p = storeId ? { store_id: storeId } : null;
      return key ? this.getCancellable(key, '/api/stores', p) : this.get('/api/stores', p);
    },
    compareStores(key) { return key ? this.getCancellable(key, '/api/stores/compare') : this.get('/api/stores/compare'); },
    moveFloor(payload) { return this.post('/api/stores/move-floor', payload); },
    notifyStockout(payload) { return this.post('/api/stores/stockout-notice', payload); },
    submitExchange(payload) { return this.post('/api/exchanges/submit', payload); },
    approveExchange(id, payload) { return this.post(`/api/exchanges/${encodeURIComponent(id)}/approve`, payload); },

    /* ---- Análisis y Picos ---- */
    getAnalytics(report, key) {
      const p = report ? { report } : null;
      return key ? this.getCancellable(key, '/api/analytics', p) : this.get('/api/analytics', p);
    },
    getPeaks(key) { return key ? this.getCancellable(key, '/api/peaks') : this.get('/api/peaks'); },
    classifyPeak(id, payload) { return this.post(`/api/peaks/${encodeURIComponent(id)}/classify`, payload); },

    /* ---- Análisis de inventario (8.º espacio local, sin Odoo) ---- */
    getInventoryAnalysis(params, key) {
      return key ? this.getCancellable(key, '/api/inventory-analysis', params) : this.get('/api/inventory-analysis', params);
    },
    previewInventoryAnalysis(payload) { return this.post('/api/inventory-analysis/preview', payload); },
    confirmInventoryAnalysisParams(payload) { return this.post('/api/inventory-analysis/confirm-params', payload); },
    createInventoryAnalysisCut(payload) { return this.post('/api/inventory-analysis/cuts', payload); },
    getInventoryAnalysisCut(cutId) { return this.get(`/api/inventory-analysis/cuts/${encodeURIComponent(cutId)}`); },
    updateInventoryCutItemStatus(itemId, payload) { return this.post(`/api/inventory-analysis/cut-items/${encodeURIComponent(itemId)}/status`, payload); },
    acceptStoreMovements(payload) { return this.post('/api/inventory-analysis/actions/accept-store-movements', payload); },
    completeLocalExchange(reqId, payload) { return this.post(`/api/inventory-analysis/exchanges/${encodeURIComponent(reqId)}/complete`, payload || {}); },
    addAnalysisDiscountBatch(payload) { return this.post('/api/inventory-analysis/actions/add-to-discount-batch', payload); },
    recordAnalysisPoAction(payload) { return this.post('/api/inventory-analysis/actions/po-action', payload); },
    markAnalysisPoBet(payload) { return this.post('/api/inventory-analysis/actions/po-bet', payload); },
    inspectReturnStore(formDataOrPayload) {
      return this.request('/api/inventory-analysis/returns/inspect-store', { method: 'POST', body: formDataOrPayload });
    },
    inspectReturnCedis(payload) { return this.post('/api/inventory-analysis/returns/inspect-cedis', payload); },
    storeComunicadoUrl(storeId, format) {
      return `/api/inventory-analysis/store-comunicado/${encodeURIComponent(storeId)}${format ? `?format=${encodeURIComponent(format)}` : ''}`;
    },
    migrateDiscountsTo5(payload) { return this.post('/api/inventory-analysis/migrate-discounts-5', payload); },
    getDiscountMigrationReport() { return this.get('/api/inventory-analysis/discount-migration-report'); },
    getDoc5Summary(params, key) {
      return key
        ? this.getCancellable(key, '/api/inventory-analysis/doc5-summary', params)
        : this.get('/api/inventory-analysis/doc5-summary', params);
    },
    exportDoc5PlanUrl(params) {
      return this.buildUrl('/api/inventory-analysis/export-doc5-plan', params);
    },
    exportDoc5DiscountsUrl(params) {
      return this.buildUrl('/api/inventory-analysis/export-doc5-discounts', params);
    },

    /* ---- Configuración ---- */
    getParameters(key) { return key ? this.getCancellable(key, '/api/config/parameters') : this.get('/api/config/parameters'); },
    previewParameter(payload) { return this.post('/api/config/parameters/preview', payload); },
    updateParameter(payload) { return this.post('/api/config/parameters/update', payload); },
    getUsers() { return this.get('/api/config/users'); },
    saveUser(payload) { return this.post('/api/config/users', payload); },
    resetUserPassword(userId, payload) { return this.post(`/api/config/users/${encodeURIComponent(userId)}/reset-password`, payload); },
    getRolePermissions(key) { return key ? this.getCancellable(key, '/api/config/roles') : this.get('/api/config/roles'); },
    saveRolePermissions(payload) { return this.post('/api/config/roles', payload); },
    getDelegates() { return this.get('/api/config/delegates'); },
    saveDelegate(payload) { return this.post('/api/config/delegates', payload); },
    getAuditLog(params, key) { return key ? this.getCancellable(key, '/api/config/audit-log', params) : this.get('/api/config/audit-log', params); },
    exportAuditLogUrl(params, format) {
      const p = Object.assign({}, params || {}, { format: format || 'csv' });
      const qs = new URLSearchParams();
      Object.keys(p).forEach((k) => {
        if (p[k] !== undefined && p[k] !== null && p[k] !== '') qs.append(k, String(p[k]));
      });
      return '/api/config/audit-log?' + qs.toString();
    },
    importExcel(file, password, reason) {
      const fd = new FormData();
      fd.append('file', file);
      fd.append('password', password || '');
      fd.append('reason', reason || '');
      return this.request('/api/config/import-excel', { method: 'POST', body: fd });
    },
    importStockOrder(formData) {
      return this.request('/api/config/import-stock-order', { method: 'POST', body: formData });
    },
    validateStoreCapacity(payload) { return this.post('/api/stores/capacity/validate', payload); },
    saveProductSet(id, payload) { return this.post(`/api/products/${encodeURIComponent(id)}/set`, payload); },
    getCertifications(key) { return key ? this.getCancellable(key, '/api/config/certifications') : this.get('/api/config/certifications'); },
    certifyProduct(payload) { return this.post('/api/config/certifications/certify', payload); },
    approveProductOnboarding(payload) { return this.post('/api/config/products/approve-onboarding', payload); },
    getCharacteristics(key) { return key ? this.getCancellable(key, '/api/config/characteristics') : this.get('/api/config/characteristics'); },
    saveCharacteristic(payload) { return this.post('/api/config/characteristics', payload); },
    getTopSubcategories(key) { return key ? this.getCancellable(key, '/api/config/top-subcategories') : this.get('/api/config/top-subcategories'); },
    saveTopSubcategory(payload) { return this.post('/api/config/top-subcategories', payload); },
    getStoreExceptions(key) { return key ? this.getCancellable(key, '/api/config/store-exceptions') : this.get('/api/config/store-exceptions'); },
    saveStoreException(payload) { return this.post('/api/config/store-exceptions', payload); },
    getCommunications(key) { return key ? this.getCancellable(key, '/api/config/communications') : this.get('/api/config/communications'); },
    saveCommunications(payload) { return this.post('/api/config/communications', payload); },
    getSuppliers(key) { return key ? this.getCancellable(key, '/api/config/suppliers') : this.get('/api/config/suppliers'); },
    saveSupplier(payload) { return this.post('/api/config/suppliers', payload); },
    getSandboxLog(key) { return key ? this.getCancellable(key, '/api/sandbox/odoo-log') : this.get('/api/sandbox/odoo-log'); },
    getSyncStatus(key) { return key ? this.getCancellable(key, '/api/sync/status') : this.get('/api/sync/status'); },
    extractLiveData() { return this.post('/api/sync/extract', {}); },
  };

  /* ========================================================================
     Utilidades de formato (español de México, MXN sin IVA, semáforo)
     ======================================================================== */

  const fmtInt = new Intl.NumberFormat('es-MX', { maximumFractionDigits: 0 });
  const fmtDec1 = new Intl.NumberFormat('es-MX', { minimumFractionDigits: 1, maximumFractionDigits: 1 });
  const fmtDec2 = new Intl.NumberFormat('es-MX', { minimumFractionDigits: 2, maximumFractionDigits: 2 });

  const UI = {
    esc(str) {
      if (str === null || str === undefined) return '';
      return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    },

    num(val, decimals) {
      if (val === null || val === undefined || val === '' || Number.isNaN(Number(val))) return '—';
      const n = Number(val);
      if (decimals === 1) return fmtDec1.format(n);
      if (decimals === 2) return fmtDec2.format(n);
      return fmtInt.format(n);
    },

    money(val, kindLabel) {
      if (val === null || val === undefined || val === '' || Number.isNaN(Number(val))) return '—';
      const n = Number(val);
      const sign = n < 0 ? '-' : '';
      const formatted = `${sign}$${fmtInt.format(Math.round(Math.abs(n)))}`;
      if (!kindLabel) return formatted;
      if (kindLabel === 'costo_iva') {
        return `<span>${formatted}</span><span class="money-tag">costo con IVA</span>`;
      }
      return `<span>${formatted}</span><span class="money-tag">${this.esc(kindLabel)} sin IVA</span>`;
    },

    moneyInline(val, kindLabel) {
      if (val === null || val === undefined || val === '' || Number.isNaN(Number(val))) return '—';
      const n = Number(val);
      const sign = n < 0 ? '-' : '';
      const base = `${sign}$${fmtInt.format(Math.round(Math.abs(n)))}`;
      return kindLabel ? `${base} (${kindLabel} sin IVA)` : base;
    },

    pct(val, decimals) {
      if (val === null || val === undefined || val === '' || Number.isNaN(Number(val))) return '—';
      const n = Number(val);
      const formatted = decimals === 1 ? fmtDec1.format(n) : fmtInt.format(Math.round(n));
      return `${formatted}%`;
    },

    months(val) {
      if (val === null || val === undefined || val === '') return '—';
      if (val === Infinity || val === 'inf' || val === 'Infinita' || Number(val) >= 999) return 'Sin venta (∞)';
      const n = Number(val);
      if (Number.isNaN(n)) return this.esc(val);
      return `${fmtDec1.format(n)} meses`;
    },

    semColor(raw) {
      const c = String(raw || 'gris').toLowerCase();
      if (c === 'red' || c === 'rojo') return 'rojo';
      if (c === 'amber' || c === 'ambar' || c === 'ámbar' || c === 'yellow') return 'ambar';
      if (c === 'green' || c === 'verde') return 'verde';
      return 'gris';
    },

    semIcon(color) {
      const c = this.semColor(color);
      if (c === 'rojo') return '▲';
      if (c === 'ambar') return '◆';
      if (c === 'verde') return '●';
      return '○';
    },

    semDefaultWord(color) {
      const c = this.semColor(color);
      if (c === 'rojo') return 'Requiere acción hoy';
      if (c === 'ambar') return 'Atender esta semana';
      if (c === 'verde') return 'Sano';
      return 'Sin datos';
    },

    semBadge(color, word, customIcon) {
      const c = this.semColor(color);
      const useCustom = customIcon && !/[a-zA-Z]{2,}/.test(String(customIcon));
      const icon = useCustom ? customIcon : this.semIcon(c);
      const text = word || this.semDefaultWord(c);
      return `<span class="sem-badge sem-${c}"><span aria-hidden="true">${this.esc(icon)}</span><span>${this.esc(text)}</span></span>`;
    },

    safeImgUrl(url) {
      if (url === null || url === undefined) return '';
      const s = String(url).trim();
      if (!s || /[\u0000-\u001f\u007f]/.test(s)) return '';
      if (s.startsWith('/')) {
        if (s.startsWith('//') || s.startsWith('/\\')) return '';
        return s;
      }
      try {
        const parsed = new URL(s);
        if (parsed.protocol === 'https:' || parsed.protocol === 'http:') {
          return parsed.href;
        }
      } catch (_) {}
      return '';
    },

    safeUrl(url) {
      return this.safeImgUrl(url);
    },

    toast(message, type) {
      if (window.App && typeof window.App.toast === 'function') {
        window.App.toast(message, type);
      }
    },

    dualPhotos(productUrl, finishUrl, name, productId, options) {
      const opts = options || {};
      const hideFinish = opts.hideFinish !== false;
      const pidAttr = productId !== undefined && productId !== null ? ` data-product-id="${this.esc(productId)}"` : '';
      const altProd = this.esc(name || 'Producto');
      const dim = hideFinish ? 68 : 42;
      const safeProdUrl = this.safeImgUrl(productUrl);
      const safeFinUrl = this.safeImgUrl(finishUrl);
      const imgProd = safeProdUrl
        ? `<img src="${this.esc(safeProdUrl)}" alt="${altProd}" width="${dim}" height="${dim}" loading="lazy" decoding="async" data-fallback="Sin foto">`
        : `<div class="thumb-missing">Sin foto</div>`;

      if (hideFinish) {
        return `<div class="dual-photos dual-photos-single"${pidAttr}>
          <div class="thumb-wrap thumb-single js-photo-trigger"${pidAttr} role="button" tabindex="0" aria-label="${altProd}">${imgProd}</div>
        </div>`;
      }

      const imgFinish = safeFinUrl
        ? `<img src="${this.esc(safeFinUrl)}" alt="Tela o acabado de ${altProd}" width="42" height="42" loading="lazy" decoding="async" data-fallback="Sin tela">`
        : `<div class="thumb-missing">Sin tela</div>`;

      return `<div class="dual-photos"${pidAttr}>
        <div class="thumb-wrap js-photo-trigger"${pidAttr} role="button" tabindex="0" aria-label="${altProd}">${imgProd}</div>
        <div class="thumb-wrap js-photo-trigger"${pidAttr} role="button" tabindex="0" aria-label="Tela o acabado de ${altProd}">${imgFinish}${safeFinUrl ? '<span class="thumb-tag">Tela</span>' : ''}</div>
      </div>`;
    },

    EYE_OPEN_SVG: '<svg class="eye-icon" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M1 12s4-7 11-7 11 7 11 7-4 7-11 7-11-7-11-7z"/><circle cx="12" cy="12" r="3"/></svg>',
    EYE_OFF_SVG: '<svg class="eye-icon" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M17.94 17.94A10.94 10.94 0 0 1 12 19c-7 0-11-7-11-7a21.77 21.77 0 0 1 5.06-5.94"/><path d="M9.9 4.24A10.94 10.94 0 0 1 12 5c7 0 11 7 11 7a21.82 21.82 0 0 1-3.17 4.22"/><line x1="1" y1="1" x2="23" y2="23"/></svg>',

    passwordInput(id, extraAttrs) {
      const attrs = extraAttrs ? ` ${extraAttrs}` : '';
      return `<div class="password-field">
        <input type="password" id="${this.esc(id)}"${attrs}>
        <button type="button" class="password-toggle-btn" data-target="${this.esc(id)}" aria-label="Mostrar contraseña" aria-pressed="false">${this.EYE_OPEN_SVG}</button>
      </div>`;
    },

    /** Esqueleto visual puro (sin textos nuevos) */
    skeleton(kind) {
      if (kind === 'table') {
        const rows = Array.from({ length: 8 })
          .map(
            () => `<div class="skeleton-table-row">
              <div style="display:flex;gap:5px;"><div class="skeleton-block" style="width:42px;height:42px;"></div><div class="skeleton-block" style="width:42px;height:42px;"></div></div>
              <div class="skeleton-block skeleton-line full"></div>
              <div class="skeleton-block skeleton-line"></div>
              <div class="skeleton-block skeleton-line"></div>
              <div class="skeleton-block skeleton-line"></div>
              <div class="skeleton-block skeleton-line"></div>
            </div>`
          )
          .join('');
        return `<div class="card" style="padding:0;overflow:hidden;" aria-busy="true">${rows}</div>`;
      }
      if (kind === 'drawer') {
        return `<div class="stack-md" aria-busy="true">
          <div class="drawer-photos">
            <div class="skeleton-block" style="height:180px;"></div>
            <div class="skeleton-block" style="height:180px;"></div>
          </div>
          <div class="skeleton-card"><div class="skeleton-line skeleton-block"></div><div class="skeleton-line full skeleton-block"></div><div class="skeleton-line full skeleton-block"></div></div>
          <div class="skeleton-block" style="height:180px;"></div>
        </div>`;
      }
      const kpis = Array.from({ length: 4 })
        .map(() => '<div class="skeleton-card"><div class="skeleton-block skeleton-line"></div><div class="skeleton-block skeleton-line lg"></div></div>')
        .join('');
      const cards = Array.from({ length: 6 })
        .map(() => '<div class="skeleton-card"><div class="skeleton-block skeleton-line"></div><div class="skeleton-block skeleton-line lg"></div><div class="skeleton-block skeleton-line full"></div></div>')
        .join('');
      return `<div aria-busy="true"><div class="skeleton-kpi-grid">${kpis}</div><div class="action-cards-grid">${cards}</div></div>`;
    },
  };

  window.API = API;
  window.UI = UI;
})(window);
