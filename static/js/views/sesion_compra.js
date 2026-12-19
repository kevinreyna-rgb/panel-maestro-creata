/* ==========================================================================
   views/sesion_compra.js — Complemento: Sesión de compra por categoría con
   selección explícita de líneas, canasta de importación y pendientes de decisión
   ========================================================================== */

(function (window) {
  'use strict';

  const STATE_LABELS = {
    sugerido: 'Sugerido',
    seleccionado: 'Seleccionado',
    en_previsualizacion: 'En previsualización',
    aprobado: 'Aprobado',
    oc_borrador: 'OC en borrador en Odoo',
    oc_confirmada: 'OC confirmada',
    pospuesto: 'Pospuesto',
    descartado: 'Descartado',
    ya_cubierto: 'Ya cubierto',
  };

  const SesionCompraView = {
    container: null,
    state: {
      subtab: 'sesion', // sesion | canasta | pendientes
      schedule: null,
      selectedCategory: '',
      sessionData: null, // { session, lines, totals, discard_reasons }
      baskets: [],
      pendingItems: [],
      search: '',
      filterSupplier: '',
      filterSubcategory: '',
      filterSemaphore: '',
      filterState: '',
      sortKey: 'is_red_line',
      sortDir: 'desc',
      activeRowIdx: 0,
      loading: false,
    },
    _kbBound: false,
    _sendingPreview: false,
    _pendingSendKey: null,

    async mount(container, opts) {
      this.container = container;
      if (opts && opts.subtab) this.state.subtab = opts.subtab;
      if (opts && opts.category) this.state.selectedCategory = opts.category;
      this.bindKeyboardOnce();
      await this.loadInitial();
    },

    canManage() {
      return window.App.hasRole(['compras', 'direccion']);
    },

    canApproveDireccion() {
      return window.App.canApproveRole('direccion');
    },

    async loadInitial() {
      this.state.loading = true;
      this.render();
      try {
        const [sched, basketsRes, pendRes] = await Promise.all([
          window.API.getPurchaseSchedule(),
          window.API.getImportBaskets(),
          window.API.getPendingDecisions(),
        ]);
        this.state.schedule = sched;
        this.state.baskets = (basketsRes && basketsRes.baskets) || [];
        this.state.pendingItems = (pendRes && pendRes.items) || [];

        if (!this.state.selectedCategory) {
          this.state.selectedCategory = (sched && sched.default_category) || '';
        }

        const catEntry = ((sched && sched.categories) || []).find(
          (c) => c.category === this.state.selectedCategory
        );
        if (catEntry && catEntry.open_session_id) {
          this.state.sessionData = await window.API.getPurchaseSession(catEntry.open_session_id);
        } else {
          this.state.sessionData = null;
        }
      } catch (err) {
        window.App.toast(err.message || 'No se pudo cargar Sesión de compra.', 'error');
      } finally {
        this.state.loading = false;
        this.render();
      }
    },

    async reloadSessionOnly() {
      const sd = this.state.sessionData;
      if (!sd || !sd.session) return;
      try {
        const [fresh, basketsRes, pendRes] = await Promise.all([
          window.API.getPurchaseSession(sd.session.id),
          window.API.getImportBaskets(),
          window.API.getPendingDecisions(),
        ]);
        this.state.sessionData = fresh;
        this.state.baskets = (basketsRes && basketsRes.baskets) || [];
        this.state.pendingItems = (pendRes && pendRes.items) || [];
        this.render();
      } catch (err) {
        window.App.toast(err.message, 'error');
      }
    },

    async handleOpenSession() {
      if (!this.state.selectedCategory) {
        window.App.toast('Selecciona una categoría primero.', 'error');
        return;
      }
      try {
        this.state.sessionData = await window.API.openPurchaseSession({
          category: this.state.selectedCategory,
        });
        this.state.schedule = await window.API.getPurchaseSchedule();
        this.state.activeRowIdx = 0;
        window.App.toast(`Sesión abierta para ${this.state.selectedCategory}.`, 'success');
        this.render();
      } catch (err) {
        window.App.toast(err.message, 'error');
      }
    },

    async handleCategoryChange(cat) {
      this.state.selectedCategory = cat;
      this.state.search = '';
      this.state.filterSupplier = '';
      this.state.filterSubcategory = '';
      this.state.filterSemaphore = '';
      this.state.filterState = '';
      this.state.activeRowIdx = 0;
      const catEntry = ((this.state.schedule && this.state.schedule.categories) || []).find(
        (c) => c.category === cat
      );
      if (catEntry && catEntry.open_session_id) {
        try {
          this.state.sessionData = await window.API.getPurchaseSession(catEntry.open_session_id);
        } catch (err) {
          this.state.sessionData = null;
          window.App.toast(err.message, 'error');
        }
      } else {
        this.state.sessionData = null;
      }
      this.render();
    },

    getFilteredLines() {
      const sd = this.state.sessionData;
      if (!sd || !Array.isArray(sd.lines)) return [];
      const q = (this.state.search || '').trim().toLowerCase();
      let rows = sd.lines.slice();
      if (q) {
        rows = rows.filter((r) =>
          `${r.sku || ''} ${r.product_name || ''} ${r.supplier_name || ''} ${r.subcategory || ''}`
            .toLowerCase()
            .includes(q)
        );
      }
      if (this.state.filterSupplier) {
        rows = rows.filter((r) => String(r.supplier_id) === String(this.state.filterSupplier));
      }
      if (this.state.filterSubcategory) {
        rows = rows.filter((r) => String(r.subcategory || '') === this.state.filterSubcategory);
      }
      if (this.state.filterSemaphore) {
        rows = rows.filter(
          (r) => window.UI.semColor(r.semaphore_overall) === this.state.filterSemaphore
        );
      }
      if (this.state.filterState) {
        rows = rows.filter((r) => r.state === this.state.filterState);
      }
      const sk = this.state.sortKey;
      const dir = this.state.sortDir === 'asc' ? 1 : -1;
      rows.sort((a, b) => {
        const va = a[sk];
        const vb = b[sk];
        if (typeof va === 'number' || typeof vb === 'number') {
          return ((Number(va) || 0) - (Number(vb) || 0)) * dir;
        }
        return String(va || '').localeCompare(String(vb || ''), 'es') * dir;
      });
      return rows;
    },

    bindKeyboardOnce() {
      if (this._kbBound) return;
      this._kbBound = true;
      document.addEventListener('keydown', (e) => {
        if (window.App.state.currentSpace !== 'panel_maestro') return;
        if (!window.PanelMaestroView || window.PanelMaestroView.state.tab !== 'sesion_compra') return;
        if (this.state.subtab !== 'sesion') return;
        if (!this.state.sessionData || !this.canManage()) return;
        const modalOpen = !document.getElementById('modal-overlay').classList.contains('hidden');
        if (modalOpen) return;
        const tag = ((e.target && e.target.tagName) || '').toLowerCase();
        if (tag === 'input' || tag === 'textarea' || tag === 'select') return;

        const rows = this.getFilteredLines();
        if (!rows.length) return;
        if (this.state.activeRowIdx >= rows.length) this.state.activeRowIdx = rows.length - 1;
        const row = rows[this.state.activeRowIdx];

        if (e.key === 'ArrowDown') {
          e.preventDefault();
          this.state.activeRowIdx = Math.min(rows.length - 1, this.state.activeRowIdx + 1);
          this.highlightActiveRow();
        } else if (e.key === 'ArrowUp') {
          e.preventDefault();
          this.state.activeRowIdx = Math.max(0, this.state.activeRowIdx - 1);
          this.highlightActiveRow();
        } else if (e.key === ' ') {
          e.preventDefault();
          if (row && !row.locked) {
            this.toggleLineSelection(row, row.state !== 'seleccionado');
          }
        } else if (e.key === '+' || e.key === '=' || e.key === '-') {
          e.preventDefault();
          if (row && !row.locked) {
            const step = Math.max(1, Number(row.order_multiple) || 1);
            const delta = e.key === '-' ? -step : step;
            const nextQty = Math.max(0, (Number(row.qty) || 0) + delta);
            this.patchLine(row, { qty: nextQty });
          }
        } else if (e.key === 'Enter') {
          e.preventDefault();
          if (row && this.container) {
            const inp = this.container.querySelector(`.js-ps-qty[data-lid="${row.id}"]`);
            if (inp) {
              inp.focus();
              inp.select();
            }
          }
        }
      });
    },

    highlightActiveRow() {
      if (!this.container) return;
      const rows = this.getFilteredLines();
      const active = rows[this.state.activeRowIdx];
      this.container.querySelectorAll('tr.js-ps-row').forEach((tr) => {
        const isAct = active && String(tr.getAttribute('data-lid')) === String(active.id);
        tr.classList.toggle('ps-row-active', Boolean(isAct));
        if (isAct) tr.scrollIntoView({ block: 'nearest' });
      });
    },

    async patchLine(row, changes) {
      const sd = this.state.sessionData;
      if (!sd || !sd.session) return;
      try {
        const res = await window.API.patchPurchaseSessionLine(
          sd.session.id,
          row.id,
          Object.assign({ version: row.version }, changes)
        );
        if (res.routed_to_basket) {
          window.App.toast(
            `Acumulado en canasta de importación (${res.routed_to_basket.supplier_name}).`,
            'success'
          );
        }
        this._pendingSendKey = null;
        await this.reloadSessionOnly();
      } catch (err) {
        window.App.toast(err.message, 'error');
        await this.reloadSessionOnly();
      }
    },

    async toggleLineSelection(row, checked) {
      if (checked) {
        const qty = Number(row.qty) > 0 ? Number(row.qty) : Math.max(1, Number(row.suggested_qty_snapshot) || 1);
        await this.patchLine(row, { state: 'seleccionado', qty });
      } else {
        // Si es línea roja y se deselecciona, ofrecer captura rápida de motivo
        if (row.is_red_line) {
          this.openReasonModal(row, 'deseleccionar');
        } else {
          await this.patchLine(row, { state: 'sugerido' });
        }
      }
    },

    openReasonModal(row, mode) {
      const reasons = (this.state.sessionData && this.state.sessionData.discard_reasons) ||
        (this.state.schedule && this.state.schedule.discard_reasons) || [
          'ya viene en camino',
          'esperar',
          'descontinuar',
          'negociar',
          'otro',
        ];
      const isPendingBoard = mode === 'pending';
      window.App.openModal({
        title: `Motivo · ${row.product_name || row.sku}`,
        bodyHtml: `
          <div class="stack-sm">
            ${row.is_red_line ? `<div class="pill" style="background:var(--red-soft);color:var(--red);border-color:var(--red-border);">Línea roja: requiere motivo si no se compra</div>` : ''}
            <div class="field-group">
              <label for="ps-reason-state">Acción</label>
              <select id="ps-reason-state">
                <option value="descartado">Descartado</option>
                <option value="pospuesto">Pospuesto</option>
                ${!isPendingBoard ? '<option value="sugerido">Dejar en Sugerido</option>' : ''}
              </select>
            </div>
            <div class="field-group" id="ps-reason-code-wrap">
              <label for="ps-reason-code">Motivo</label>
              <select id="ps-reason-code">
                ${reasons.map((r) => `<option value="${window.UI.esc(r)}">${window.UI.esc(r)}</option>`).join('')}
              </select>
            </div>
            <div class="field-group hidden" id="ps-review-date-wrap">
              <label for="ps-review-date">Fecha de revisión</label>
              <input type="date" id="ps-review-date">
            </div>
            <div class="field-group">
              <label for="ps-reason-text">Detalle</label>
              <input type="text" id="ps-reason-text" value="${window.UI.esc(row.reason_text || '')}">
            </div>
            <div id="ps-reason-err" class="form-error hidden"></div>
          </div>
        `,
        footerHtml: `
          <button type="button" class="btn" id="ps-reason-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="ps-reason-save">Guardar</button>
        `,
        onBind: (d) => {
          const stSel = d.querySelector('#ps-reason-state');
          const rdWrap = d.querySelector('#ps-review-date-wrap');
          const rcWrap = d.querySelector('#ps-reason-code-wrap');
          const syncVis = () => {
            const v = stSel.value;
            rdWrap.classList.toggle('hidden', v !== 'pospuesto');
            rcWrap.classList.toggle('hidden', v === 'sugerido');
          };
          stSel.addEventListener('change', syncVis);
          syncVis();
          d.querySelector('#ps-reason-cancel').addEventListener('click', () => window.App.closeModal());
          d.querySelector('#ps-reason-save').addEventListener('click', async () => {
            const dec = stSel.value;
            const reason_code = d.querySelector('#ps-reason-code').value;
            const reason_text = d.querySelector('#ps-reason-text').value.trim();
            const review_date = d.querySelector('#ps-review-date').value;
            try {
              if (isPendingBoard) {
                await window.API.resolvePendingDecision(row.id, {
                  decision: dec,
                  reason_code,
                  reason_text,
                  review_date: review_date || null,
                });
                window.App.closeModal();
                window.App.toast('Decisión guardada en bitácora.', 'success');
                await this.loadInitial();
              } else {
                await this.patchLine(row, {
                  state: dec,
                  reason_code: dec === 'sugerido' ? '' : reason_code,
                  reason_text,
                  review_date: dec === 'pospuesto' ? review_date : null,
                });
                window.App.closeModal();
              }
            } catch (err) {
              d.querySelector('#ps-reason-err').textContent = err.message;
              d.querySelector('#ps-reason-err').classList.remove('hidden');
            }
          });
        },
      });
    },

    async handleBulkAction(action, extraFilters) {
      const sd = this.state.sessionData;
      if (!sd || !sd.session) return;
      const filters = Object.assign(
        {
          search: this.state.search,
          semaphore: this.state.filterSemaphore,
          supplier_id: this.state.filterSupplier || undefined,
          subcategory: this.state.filterSubcategory || undefined,
        },
        extraFilters || {}
      );
      try {
        const res = await window.API.bulkSelectPurchaseLines(sd.session.id, { action, filters });
        const parts = [];
        if (res.updated_count) parts.push(`${res.updated_count} líneas`);
        if (res.basket_routed_count) parts.push(`${res.basket_routed_count} a canasta importación`);
        if (res.skipped_count) parts.push(`${res.skipped_count} omitidas`);
        this._pendingSendKey = null;
        window.App.toast(parts.join(' · ') || 'Sin cambios.', 'success');
        await this.reloadSessionOnly();
      } catch (err) {
        window.App.toast(err.message, 'error');
      }
    },

    async handleBudgetOverride() {
      const sd = this.state.sessionData;
      if (!sd || !sd.session) return;
      const tot = sd.totals || {};
      const auth = await window.App.promptProtectedAction({
        title: 'Autorizar exceso de presupuesto',
        summaryHtml: `Categoría: <strong>${window.UI.esc(sd.session.category)}</strong> · Monto seleccionado: <strong>${window.UI.moneyInline(tot.selected_landed_cost)}</strong> · Saldo actual: <strong style="color:var(--red);">${window.UI.moneyInline(tot.remaining_balance)}</strong>.`,
        confirmLabel: 'Autorizar exceso de presupuesto',
      });
      if (!auth) return;
      try {
        await window.API.authorizeSessionBudgetOverride(sd.session.id, {
          password: auth.password,
          reason: auth.reason,
          authorized_limit: tot.selected_landed_cost,
        });
        window.App.toast('Autorización de presupuesto registrada en bitácora.', 'success');
        await this.reloadSessionOnly();
      } catch (err) {
        window.App.toast(err.message, 'error');
      }
    },

    async handleSendToPreview() {
      const sd = this.state.sessionData;
      if (!sd || !sd.session || this._sendingPreview) return;
      this._sendingPreview = true;
      const sendBtn = this.container && this.container.querySelector('#ps-send-preview');
      if (sendBtn) sendBtn.disabled = true;
      try {
        const tot = sd.totals || {};
        const ok = await window.App.confirmIrreversible({
          title: 'Enviar a previsualización',
          summaryHtml: `
            <div class="kv-grid">
              <div class="kv-item"><div class="kv-label">Líneas seleccionadas</div><div class="kv-value num">${window.UI.num(tot.selected_count, 0)}</div></div>
              <div class="kv-item"><div class="kv-label">Piezas</div><div class="kv-value num">${window.UI.num(tot.selected_units, 0)}</div></div>
              <div class="kv-item"><div class="kv-label">Costo sin IVA</div><div class="kv-value money">${window.UI.money(tot.selected_cost_no_iva, 'costo')}</div></div>
              <div class="kv-item"><div class="kv-label">Costo con IVA</div><div class="kv-value money">${window.UI.money(tot.selected_cost_with_iva, 'costo_iva')}</div></div>
            </div>
          `,
          confirmLabel: 'Enviar a previsualización',
        });
        if (!ok) {
          this._pendingSendKey = null;
          return;
        }
        if (!this._pendingSendKey || !this._pendingSendKey.startsWith(`ps-${sd.session.id}-`)) {
          this._pendingSendKey = `ps-${sd.session.id}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
        }
        const idempKey = this._pendingSendKey;
        const res = await window.API.sendSessionToPreview(sd.session.id, {
          idempotency_key: idempKey,
        });
        this._pendingSendKey = null;
        window.App.toast(`Propuesta #${res.proposal_id} enviada a previsualización.`, 'success');
        window.App.navigate('presupuesto', { tab: 'aprobacion', proposal_id: res.proposal_id });
      } catch (err) {
        window.App.toast(err.message, 'error');
      } finally {
        this._sendingPreview = false;
        if (sendBtn) sendBtn.disabled = false;
      }
    },

    async handleCloseSession() {
      const sd = this.state.sessionData;
      if (!sd || !sd.session) return;
      const ok = await window.App.confirmIrreversible({
        title: 'Cerrar sesión',
        summaryHtml: `Se cerrará la sesión de <strong>${window.UI.esc(sd.session.category)}</strong>. Las líneas rojas sin decisión quedarán en "Pendientes de decisión".`,
        confirmLabel: 'Cerrar sesión',
      });
      if (!ok) return;
      try {
        const res = await window.API.closePurchaseSession(sd.session.id);
        const s = res.summary || {};
        window.App.openModal({
          title: `Resumen de cierre · ${sd.session.category}`,
          wide: true,
          bodyHtml: `
            <div class="kpi-grid">
              <div class="kpi-card"><div class="kpi-label">Compradas</div><div class="kpi-value num">${window.UI.num(s.lines_bought, 0)}</div></div>
              <div class="kpi-card"><div class="kpi-label">Pospuestas</div><div class="kpi-value num">${window.UI.num(s.lines_postponed, 0)}</div></div>
              <div class="kpi-card"><div class="kpi-label">Descartadas</div><div class="kpi-value num">${window.UI.num(s.lines_discarded, 0)}</div></div>
              <div class="kpi-card"><div class="kpi-label">Rojas pendientes</div><div class="kpi-value num" style="${s.undecided_red_lines ? 'color:var(--red);' : ''}">${window.UI.num(s.undecided_red_lines, 0)}</div></div>
              <div class="kpi-card"><div class="kpi-label">Presupuesto restante</div><div class="kpi-value num">${window.UI.moneyInline(s.remaining_budget)}</div></div>
            </div>
            ${
              (s.by_supplier || []).length
                ? `<div class="data-table-wrap"><table class="data-table">
                    <thead><tr><th>Proveedor</th><th class="num">Líneas</th><th class="money">Costo sin IVA</th><th class="money">Costo puesto</th></tr></thead>
                    <tbody>${s.by_supplier.map((sp) => `<tr>
                      <td><strong>${window.UI.esc(sp.supplier_name)}</strong></td>
                      <td class="num">${window.UI.num(sp.lines_count, 0)}</td>
                      <td class="money">${window.UI.money(sp.subtotal_no_iva, 'costo')}</td>
                      <td class="money">${window.UI.money(sp.total_landed, 'costo')}</td>
                    </tr>`).join('')}</tbody>
                  </table></div>`
                : ''
            }
          `,
          footerHtml: '<button type="button" class="btn btn-primary" id="ps-close-sum-ok">Cerrar</button>',
          onBind: (d) => {
            d.querySelector('#ps-close-sum-ok').addEventListener('click', () => window.App.closeModal());
          },
        });
        await this.loadInitial();
      } catch (err) {
        window.App.toast(err.message, 'error');
      }
    },

    async handleCloseImportBasket(basket) {
      const auth = await window.App.promptProtectedAction({
        title: `Cerrar canasta · ${basket.supplier_name}`,
        summaryHtml: `Se enviarán <strong>${window.UI.num(basket.lines_count, 0)}</strong> líneas (${window.UI.num(basket.total_cbm, 2)} m³ · ${window.UI.pct(basket.container_fill_pct, 1)} contenedor) a previsualización de Dirección.`,
        confirmLabel: 'Cerrar canasta',
      });
      if (!auth) return;
      try {
        const res = await window.API.closeImportBasket(basket.supplier_id, {
          password: auth.password,
          reason: auth.reason,
        });
        window.App.toast(`Canasta de ${basket.supplier_name} enviada a previsualización (#${res.proposal_id}).`, 'success');
        window.App.navigate('presupuesto', { tab: 'aprobacion', proposal_id: res.proposal_id });
      } catch (err) {
        window.App.toast(err.message, 'error');
      }
    },

    render() {
      const c = this.container;
      if (!c) return;
      if (this.state.loading && !this.state.schedule) {
        c.innerHTML = window.UI.skeleton('table');
        return;
      }

      const sched = this.state.schedule || {};
      const cats = Array.isArray(sched.categories) ? sched.categories : [];
      const curCatMeta = cats.find((x) => x.category === this.state.selectedCategory) || {};
      const basketsTotalLines = this.state.baskets.reduce((s, b) => s + (b.lines_count || 0), 0);
      const pendCount = this.state.pendingItems.length;

      c.innerHTML = `
        <div class="stack-md ps-root">
          <div class="card" style="padding:12px 16px;">
            <div class="row-between" style="flex-wrap:wrap;gap:10px;">
              <div class="row-gap" style="flex-wrap:wrap;">
                <select id="ps-cat-select" aria-label="Categoría">
                  ${cats
                    .map(
                      (x) => `<option value="${window.UI.esc(x.category)}" ${x.category === this.state.selectedCategory ? 'selected' : ''}>${window.UI.esc(x.category)} · ${window.UI.esc(x.review_weekday)}${x.is_today ? ' (hoy)' : ''}${x.open_session_id ? ' · abierta' : ''}</option>`
                    )
                    .join('')}
                </select>
                ${curCatMeta.responsible ? `<span class="pill">Responsable: ${window.UI.esc(curCatMeta.responsible)}</span>` : ''}
                ${curCatMeta.review_weekday ? `<span class="pill">Día: ${window.UI.esc(curCatMeta.review_weekday)}</span>` : ''}
              </div>
              <div class="row-gap">
                <button type="button" class="btn btn-sm ${this.state.subtab === 'sesion' ? 'btn-primary' : ''}" data-ps-subtab="sesion">Sesión</button>
                <button type="button" class="btn btn-sm ${this.state.subtab === 'canasta' ? 'btn-primary' : ''}" data-ps-subtab="canasta">Importación ${basketsTotalLines ? `<span class="tab-count">${basketsTotalLines}</span>` : ''}</button>
                <button type="button" class="btn btn-sm ${this.state.subtab === 'pendientes' ? 'btn-primary' : ''}" data-ps-subtab="pendientes">Pendientes de decisión ${pendCount ? `<span class="tab-count">${pendCount}</span>` : ''}</button>
                ${
                  this.canManage() && this.state.subtab === 'sesion'
                    ? this.state.sessionData && this.state.sessionData.session.status === 'abierta'
                      ? '<button type="button" class="btn btn-sm btn-danger" id="ps-close-btn">Cerrar sesión</button>'
                      : '<button type="button" class="btn btn-sm btn-primary" id="ps-open-btn">Abrir sesión</button>'
                    : ''
                }
              </div>
            </div>
          </div>

          <div id="ps-body"></div>
        </div>
      `;

      const catSel = c.querySelector('#ps-cat-select');
      if (catSel) catSel.addEventListener('change', () => this.handleCategoryChange(catSel.value));
      c.querySelectorAll('[data-ps-subtab]').forEach((btn) => {
        btn.addEventListener('click', () => {
          this.state.subtab = btn.getAttribute('data-ps-subtab');
          this.render();
        });
      });
      const openBtn = c.querySelector('#ps-open-btn');
      if (openBtn) openBtn.addEventListener('click', () => this.handleOpenSession());
      const closeBtn = c.querySelector('#ps-close-btn');
      if (closeBtn) closeBtn.addEventListener('click', () => this.handleCloseSession());

      const body = c.querySelector('#ps-body');
      if (this.state.subtab === 'canasta') this.renderImportBaskets(body);
      else if (this.state.subtab === 'pendientes') this.renderPendingDecisions(body);
      else this.renderSessionBody(body);
    },

    renderSessionBody(el) {
      const sd = this.state.sessionData;
      if (!sd || !sd.session) {
        el.innerHTML = `
          <div class="empty-state">
            <div class="empty-state-title">Sin sesión abierta para ${window.UI.esc(this.state.selectedCategory || 'esta categoría')}</div>
            ${this.canManage() ? '<button type="button" class="btn btn-primary" id="ps-open-empty" style="margin-top:10px;">Abrir sesión</button>' : ''}
          </div>
        `;
        const b = el.querySelector('#ps-open-empty');
        if (b) b.addEventListener('click', () => this.handleOpenSession());
        return;
      }

      const allLines = sd.lines || [];
      const rows = this.getFilteredLines();
      const tot = sd.totals || {};
      const canEdit = this.canManage() && sd.session.status === 'abierta';
      const isStore = window.App.isStoreManager();

      const supMap = new Map();
      const subcats = new Set();
      allLines.forEach((l) => {
        if (l.supplier_id) supMap.set(String(l.supplier_id), l.supplier_name || String(l.supplier_id));
        if (l.subcategory) subcats.add(l.subcategory);
      });

      const sortArrow = (key) =>
        this.state.sortKey === key ? (this.state.sortDir === 'asc' ? ' ▲' : ' ▼') : '';

      el.innerHTML = `
        <div class="stack-md" style="padding-bottom:130px;">
          <div class="panel-toolbar">
            <div class="toolbar-row" style="flex-wrap:wrap;gap:8px;">
              <input type="search" id="ps-search" value="${window.UI.esc(this.state.search)}" placeholder="Buscar clave, producto, proveedor…" style="min-width:210px;">
              <select id="ps-f-sup">
                <option value="">Proveedor: todos</option>
                ${Array.from(supMap.entries()).map(([id, name]) => `<option value="${window.UI.esc(id)}" ${String(this.state.filterSupplier) === id ? 'selected' : ''}>${window.UI.esc(name)}</option>`).join('')}
              </select>
              <select id="ps-f-sub">
                <option value="">Subcategoría: todas</option>
                ${Array.from(subcats).sort().map((sc) => `<option value="${window.UI.esc(sc)}" ${this.state.filterSubcategory === sc ? 'selected' : ''}>${window.UI.esc(sc)}</option>`).join('')}
              </select>
              <select id="ps-f-sem">
                <option value="">Semáforo: todos</option>
                <option value="rojo" ${this.state.filterSemaphore === 'rojo' ? 'selected' : ''}>Rojo</option>
                <option value="ambar" ${this.state.filterSemaphore === 'ambar' ? 'selected' : ''}>Ámbar</option>
                <option value="verde" ${this.state.filterSemaphore === 'verde' ? 'selected' : ''}>Verde</option>
              </select>
              <select id="ps-f-state">
                <option value="">Estado: todos</option>
                ${Object.entries(STATE_LABELS).map(([k, lbl]) => `<option value="${k}" ${this.state.filterState === k ? 'selected' : ''}>${window.UI.esc(lbl)}</option>`).join('')}
              </select>
            </div>
            ${
              canEdit
                ? `<div class="toolbar-row" style="flex-wrap:wrap;gap:6px;margin-top:8px;">
                    <button type="button" class="btn btn-xs" id="ps-act-filtered">Seleccionar filtrado</button>
                    <button type="button" class="btn btn-xs" id="ps-act-sem">Por semáforo</button>
                    <button type="button" class="btn btn-xs" id="ps-act-sup">Por proveedor</button>
                    <button type="button" class="btn btn-xs" id="ps-act-sub">Por subcategoría</button>
                    <button type="button" class="btn btn-xs" id="ps-act-top">Solo Top en quiebre</button>
                    <button type="button" class="btn btn-xs" id="ps-act-clear">Deseleccionar todo</button>
                    <span class="muted" style="margin-left:auto;">Teclado: ↑/↓ · Espacio · +/− · Enter</span>
                  </div>`
                : ''
            }
          </div>

          <div class="data-table-wrap">
            <table class="data-table">
              <thead>
                <tr>
                  <th style="width:36px;"></th>
                  <th class="js-ps-sort" data-sort="product_name" style="cursor:pointer;">Producto${sortArrow('product_name')}</th>
                  <th class="js-ps-sort" data-sort="supplier_name" style="cursor:pointer;">Proveedor${sortArrow('supplier_name')}</th>
                  <th class="num js-ps-sort" data-sort="available_today" style="cursor:pointer;">Disponible${sortArrow('available_today')}</th>
                  <th class="num js-ps-sort" data-sort="incoming_qty" style="cursor:pointer;">En camino${sortArrow('incoming_qty')}</th>
                  <th class="num js-ps-sort" data-sort="coverage_months" style="cursor:pointer;">Cobertura${sortArrow('coverage_months')}</th>
                  <th class="num js-ps-sort" data-sort="suggested_qty_snapshot" style="cursor:pointer;">Sugerido${sortArrow('suggested_qty_snapshot')}</th>
                  <th class="num">Cantidad a comprar</th>
                  <th>Por qué</th>
                  ${!isStore ? '<th class="money">Costo sin IVA</th><th class="money">Costo con IVA</th>' : ''}
                  <th class="js-ps-sort" data-sort="state" style="cursor:pointer;">Estado${sortArrow('state')}</th>
                  <th>Motivo</th>
                </tr>
              </thead>
              <tbody>
                ${rows
                  .map((r, idx) => {
                    const checked = r.state === 'seleccionado';
                    const sem = window.UI.semColor(r.semaphore_overall);
                    const editedCls = r.qty_edited ? 'ps-qty-edited' : '';
                    const warns = [];
                    if (r.tolerance_warning) warns.push(r.tolerance_message);
                    if (r.overstock_warning) warns.push(r.overstock_message);
                    if (r.min_multiple_warning) warns.push(r.min_multiple_message);
                    return `<tr class="js-ps-row ${idx === this.state.activeRowIdx ? 'ps-row-active' : ''}" data-lid="${r.id}" data-idx="${idx}">
                      <td>
                        <input type="checkbox" class="js-ps-chk" data-lid="${r.id}" ${checked ? 'checked' : ''} ${!canEdit || r.locked ? 'disabled' : ''}>
                      </td>
                      <td>
                        <div class="row-gap">
                          ${window.UI.dualPhotos(r.photo_product_url, r.photo_finish_url, r.product_name, r.product_id, { hideFinish: true })}
                          <div>
                            <strong>${window.UI.esc(r.product_name || '')}</strong>
                            <div class="prod-sku">${window.UI.esc(r.sku || '')} ${r.is_top ? '<span class="pill pill-accent">Top</span>' : ''} ${window.UI.semBadge(sem, sem)}</div>
                            ${r.has_overdue_po_90d ? window.UI.semBadge('rojo', `OC >90d (${window.UI.num(r.overdue_90_qty, 0)} pzas)`) : ''}
                            ${r.is_import_supplier ? '<span class="pill">Importación (canasta)</span>' : ''}
                          </div>
                        </div>
                      </td>
                      <td>
                        <div>${window.UI.esc(r.supplier_name || '')}</div>
                        ${r.subcategory ? `<div class="muted">${window.UI.esc(r.subcategory)}</div>` : ''}
                      </td>
                      <td class="num">${window.UI.num(r.available_today, 0)}</td>
                      <td class="num">${window.UI.num(r.incoming_qty, 0)}</td>
                      <td class="num">${r.coverage_months !== null && r.coverage_months !== undefined ? `${window.UI.num(r.coverage_months, 1)} m` : '—'}</td>
                      <td class="num muted">${window.UI.num(r.suggested_qty_snapshot, 0)}</td>
                      <td class="num ${editedCls}">
                        ${
                          canEdit && !r.locked
                            ? `<input type="number" class="cell-inline-input js-ps-qty ${editedCls}" data-lid="${r.id}" value="${window.UI.esc(r.qty)}" min="0" step="${Math.max(1, Number(r.order_multiple) || 1)}" style="width:74px;">`
                            : window.UI.num(r.qty, 0)
                        }
                        ${r.qty_edited ? `<div class="muted ps-meta-note">${window.UI.esc(r.qty_edited_by || '')} · ${window.UI.esc(String(r.qty_edited_at || '').slice(0, 16).replace('T', ' '))}</div>` : ''}
                        ${warns.length ? `<div class="ps-warn-note">${window.UI.esc(warns.join(' · '))}</div>` : ''}
                      </td>
                      <td style="max-width:240px;white-space:normal;">${window.UI.esc(r.why_replenish || '')}</td>
                      ${
                        !isStore
                          ? `<td class="money">${window.UI.money(r.line_cost_no_iva, 'costo')}</td>
                             <td class="money">${window.UI.money(r.line_cost_with_iva, 'costo_iva')}</td>`
                          : ''
                      }
                      <td>
                        <span class="pill ${r.state === 'seleccionado' ? 'pill-accent' : ''}">${window.UI.esc(STATE_LABELS[r.state] || r.state)}</span>
                        ${r.odoo_ref ? `<div class="prod-sku">${window.UI.esc(r.odoo_ref)}</div>` : ''}
                      </td>
                      <td style="white-space:normal;max-width:180px;">
                        ${r.reason_code ? `<div><strong>${window.UI.esc(r.reason_code)}</strong></div>` : ''}
                        ${r.reason_text ? `<div class="muted">${window.UI.esc(r.reason_text)}</div>` : ''}
                        ${r.review_date ? `<div class="muted">Revisión: ${window.UI.esc(r.review_date)}</div>` : ''}
                        ${canEdit && !r.locked ? `<button type="button" class="btn btn-xs js-ps-reason" data-lid="${r.id}">Motivo</button>` : ''}
                      </td>
                    </tr>`;
                  })
                  .join('')}
              </tbody>
            </table>
          </div>
        </div>

        ${
          !isStore
            ? `<div class="ps-sticky-bar" id="ps-totals-bar">
                <div class="ps-sticky-top">
                  <div class="live-metrics">
                    <div class="live-metric">
                      <span class="live-metric-label">Presupuesto categoría</span>
                      <span class="live-metric-value">${window.UI.moneyInline(tot.budget_gross_cap)}</span>
                    </div>
                    <div class="live-metric">
                      <span class="live-metric-label">Comprometido</span>
                      <span class="live-metric-value">${window.UI.moneyInline(tot.committed_cost)}</span>
                    </div>
                    <div class="live-metric">
                      <span class="live-metric-label">Seleccionado (${window.UI.num(tot.selected_count, 0)} · sin / con IVA)</span>
                      <span class="live-metric-value">${window.UI.moneyInline(tot.selected_cost_no_iva)} / ${window.UI.moneyInline(tot.selected_cost_with_iva)}</span>
                    </div>
                    <div class="live-metric">
                      <span class="live-metric-label">Saldo</span>
                      <span class="live-metric-value ${tot.exceeds_hard_cap ? 'danger' : 'ok'}">${window.UI.moneyInline(tot.remaining_balance)}</span>
                    </div>
                  </div>
                  <div class="row-gap">
                    ${
                      tot.exceeds_hard_cap && !tot.override_authorized && this.canApproveDireccion()
                        ? '<button type="button" class="btn btn-sm btn-danger" id="ps-override-btn">Autorizar exceso de presupuesto</button>'
                        : ''
                    }
                    ${
                      tot.override_authorized
                        ? `<span class="pill pill-accent">Exceso autorizado (${window.UI.esc(tot.override_by || '')})</span>`
                        : ''
                    }
                    ${
                      canEdit
                        ? `<button type="button" class="btn btn-primary btn-sm" id="ps-send-preview" ${tot.can_send_to_preview ? '' : 'disabled'}>Enviar a previsualización</button>`
                        : ''
                    }
                  </div>
                </div>
                ${
                  (tot.by_supplier || []).length
                    ? `<div class="ps-supplier-strip">
                        ${tot.by_supplier
                          .map(
                            (sp) => `<div class="ps-sup-chip">
                              <strong>${window.UI.esc(sp.supplier_name)}</strong>: ${window.UI.moneyInline(sp.subtotal_no_iva)} · ${window.UI.esc(sp.payment_terms_label)} · Anticipo hoy: ${window.UI.moneyInline(sp.cashflow && sp.cashflow.immediate_outflow)} · ${window.UI.num(sp.total_cbm, 2)} m³
                              ${sp.mergeable_draft_po ? ` · <span class="pill pill-accent">OC borrador ${window.UI.esc(sp.mergeable_draft_po.po_number)} en ventana</span>` : ''}
                            </div>`
                          )
                          .join('')}
                      </div>`
                    : ''
                }
              </div>`
            : ''
        }
      `;

      // Eventos de filtros y orden
      const sInp = el.querySelector('#ps-search');
      if (sInp) sInp.addEventListener('input', () => { this.state.search = sInp.value; this.state.activeRowIdx = 0; this.renderSessionBody(el); });
      const fSup = el.querySelector('#ps-f-sup');
      if (fSup) fSup.addEventListener('change', () => { this.state.filterSupplier = fSup.value; this.state.activeRowIdx = 0; this.renderSessionBody(el); });
      const fSub = el.querySelector('#ps-f-sub');
      if (fSub) fSub.addEventListener('change', () => { this.state.filterSubcategory = fSub.value; this.state.activeRowIdx = 0; this.renderSessionBody(el); });
      const fSem = el.querySelector('#ps-f-sem');
      if (fSem) fSem.addEventListener('change', () => { this.state.filterSemaphore = fSem.value; this.state.activeRowIdx = 0; this.renderSessionBody(el); });
      const fSt = el.querySelector('#ps-f-state');
      if (fSt) fSt.addEventListener('change', () => { this.state.filterState = fSt.value; this.state.activeRowIdx = 0; this.renderSessionBody(el); });

      el.querySelectorAll('.js-ps-sort').forEach((th) => {
        th.addEventListener('click', () => {
          const k = th.getAttribute('data-sort');
          if (this.state.sortKey === k) this.state.sortDir = this.state.sortDir === 'asc' ? 'desc' : 'asc';
          else { this.state.sortKey = k; this.state.sortDir = 'desc'; }
          this.renderSessionBody(el);
        });
      });

      // Atajos de selección
      const bindBtn = (id, fn) => { const b = el.querySelector(id); if (b) b.addEventListener('click', fn); };
      bindBtn('#ps-act-filtered', () => this.handleBulkAction('all_filtered'));
      bindBtn('#ps-act-sem', () => this.handleBulkAction('by_semaphore', { semaphore: this.state.filterSemaphore || 'rojo' }));
      bindBtn('#ps-act-sup', () => {
        if (!this.state.filterSupplier) { window.App.toast('Elige un proveedor en el filtro primero.', 'error'); return; }
        this.handleBulkAction('by_supplier', { supplier_id: this.state.filterSupplier });
      });
      bindBtn('#ps-act-sub', () => {
        if (!this.state.filterSubcategory) { window.App.toast('Elige una subcategoría en el filtro primero.', 'error'); return; }
        this.handleBulkAction('by_subcategory', { subcategory: this.state.filterSubcategory });
      });
      bindBtn('#ps-act-top', () => this.handleBulkAction('only_top_stockout'));
      bindBtn('#ps-act-clear', () => this.handleBulkAction('deselect_all'));
      bindBtn('#ps-override-btn', () => this.handleBudgetOverride());
      bindBtn('#ps-send-preview', () => this.handleSendToPreview());

      // Selección, cantidad y motivo por fila
      const byId = new Map(rows.map((r) => [String(r.id), r]));
      el.querySelectorAll('tr.js-ps-row').forEach((tr) => {
        tr.addEventListener('click', () => {
          this.state.activeRowIdx = Number(tr.getAttribute('data-idx')) || 0;
          this.highlightActiveRow();
        });
      });
      el.querySelectorAll('.js-ps-chk').forEach((chk) => {
        chk.addEventListener('change', (e) => {
          e.stopPropagation();
          const row = byId.get(chk.getAttribute('data-lid'));
          if (row) this.toggleLineSelection(row, chk.checked);
        });
      });
      el.querySelectorAll('.js-ps-qty').forEach((inp) => {
        inp.addEventListener('change', () => {
          const row = byId.get(inp.getAttribute('data-lid'));
          if (row) this.patchLine(row, { qty: Number(inp.value) });
        });
      });
      el.querySelectorAll('.js-ps-reason').forEach((btn) => {
        btn.addEventListener('click', (e) => {
          e.stopPropagation();
          const row = byId.get(btn.getAttribute('data-lid'));
          if (row) this.openReasonModal(row, 'session');
        });
      });
    },

    renderImportBaskets(el) {
      const baskets = this.state.baskets || [];
      const canEdit = this.canManage();
      if (!baskets.length) {
        el.innerHTML = '<div class="empty-state"><div class="empty-state-title">Sin proveedores de importación configurados</div></div>';
        return;
      }
      el.innerHTML = `
        <div class="stack-md">
          ${baskets
            .map(
              (b) => `<div class="card">
                <div class="card-header">
                  <div>
                    <h3 class="card-title">${window.UI.esc(b.supplier_name)}</h3>
                    <div class="muted">${window.UI.esc(b.payment_terms_label)} · Categorías: ${window.UI.esc((b.categories || []).join(', ') || '—')}</div>
                  </div>
                  ${
                    canEdit && b.lines_count > 0
                      ? `<button type="button" class="btn btn-primary btn-sm js-close-basket" data-sid="${b.supplier_id}">Cerrar canasta</button>`
                      : ''
                  }
                </div>
                <div class="kpi-grid">
                  <div class="kpi-card"><div class="kpi-label">CBM acumulado</div><div class="kpi-value num">${window.UI.num(b.total_cbm, 2)} / ${window.UI.num(b.container_cbm_capacity, 0)} m³ (${window.UI.pct(b.container_fill_pct, 1)})</div></div>
                  <div class="kpi-card"><div class="kpi-label">Líneas / Piezas</div><div class="kpi-value num">${window.UI.num(b.lines_count, 0)} / ${window.UI.num(b.total_units, 0)}</div></div>
                  <div class="kpi-card"><div class="kpi-label">Costo sin IVA</div><div class="kpi-value num">${window.UI.moneyInline(b.subtotal_no_iva)}</div></div>
                  <div class="kpi-card"><div class="kpi-label">Costo con IVA</div><div class="kpi-value num">${window.UI.moneyInline(b.subtotal_with_iva)}</div></div>
                </div>
                ${
                  b.cashflow && (b.cashflow.events || []).length
                    ? `<div class="row-gap" style="flex-wrap:wrap;margin-bottom:10px;">
                        ${b.cashflow.events.map((ev) => `<span class="pill">${window.UI.esc(ev.label)}: <strong>${window.UI.moneyInline(ev.amount)}</strong> (${window.UI.esc(ev.date)})</span>`).join('')}
                      </div>`
                    : ''
                }
                ${
                  (b.lines || []).length
                    ? `<div class="data-table-wrap"><table class="data-table">
                        <thead><tr><th>Categoría origen</th><th>Producto</th><th class="num">Cantidad a comprar</th><th class="num">CBM</th><th class="money">Costo sin IVA</th><th class="money">Costo con IVA</th>${canEdit ? '<th></th>' : ''}</tr></thead>
                        <tbody>${b.lines
                          .map(
                            (l) => `<tr>
                              <td>${window.UI.esc(l.source_category || l.category || '')}</td>
                              <td><strong>${window.UI.esc(l.product_name || '')}</strong> <span class="prod-sku">${window.UI.esc(l.sku || '')}</span></td>
                              <td class="num">${window.UI.num(l.qty, 0)}</td>
                              <td class="num">${window.UI.num(l.line_cbm, 2)}</td>
                              <td class="money">${window.UI.money(l.line_cost_no_iva, 'costo')}</td>
                              <td class="money">${window.UI.money(l.line_cost_with_iva, 'costo_iva')}</td>
                              ${canEdit ? `<td><button type="button" class="btn btn-xs js-rm-basket-line" data-sid="${b.supplier_id}" data-lid="${l.id}">Quitar</button></td>` : ''}
                            </tr>`
                          )
                          .join('')}</tbody>
                      </table></div>`
                    : '<div class="muted">Sin líneas acumuladas en esta canasta.</div>'
                }
              </div>`
            )
            .join('')}
        </div>
      `;

      el.querySelectorAll('.js-close-basket').forEach((btn) => {
        btn.addEventListener('click', () => {
          const b = baskets.find((x) => String(x.supplier_id) === btn.getAttribute('data-sid'));
          if (b) this.handleCloseImportBasket(b);
        });
      });
      el.querySelectorAll('.js-rm-basket-line').forEach((btn) => {
        btn.addEventListener('click', async () => {
          try {
            await window.API.removeImportBasketLine(btn.getAttribute('data-sid'), btn.getAttribute('data-lid'));
            window.App.toast('Línea retirada de la canasta.', 'success');
            await this.loadInitial();
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      });
    },

    renderPendingDecisions(el) {
      const items = this.state.pendingItems || [];
      const canEdit = this.canManage();
      if (!items.length) {
        el.innerHTML = '<div class="empty-state"><div class="empty-state-title">Sin pendientes de decisión</div></div>';
        return;
      }
      el.innerHTML = `
        <div class="card">
          <div class="card-header"><h3 class="card-title">Pendientes de decisión</h3></div>
          <div class="data-table-wrap">
            <table class="data-table">
              <thead>
                <tr>
                  <th>Categoría</th>
                  <th>Producto</th>
                  <th>Proveedor</th>
                  <th class="num">Sugerido</th>
                  <th>Sesión cerrada</th>
                  ${canEdit ? '<th>Acción</th>' : ''}
                </tr>
              </thead>
              <tbody>
                ${items
                  .map(
                    (it) => `<tr>
                      <td>${window.UI.esc(it.category || '')}</td>
                      <td>
                        <strong>${window.UI.esc(it.product_name || '')}</strong>
                        <div class="prod-sku">${window.UI.esc(it.sku || '')} ${window.UI.semBadge('rojo', it.is_top_stockout ? 'Top en quiebre' : 'Cobertura baja')}</div>
                      </td>
                      <td>${window.UI.esc(it.supplier_name || '')}</td>
                      <td class="num">${window.UI.num(it.suggested_qty_snapshot, 0)}</td>
                      <td>${window.UI.esc(String(it.closed_at || '').slice(0, 10))}</td>
                      ${canEdit ? `<td><button type="button" class="btn btn-xs btn-primary js-pend-resolve" data-lid="${it.id}">Motivo</button></td>` : ''}
                    </tr>`
                  )
                  .join('')}
              </tbody>
            </table>
          </div>
        </div>
      `;
      el.querySelectorAll('.js-pend-resolve').forEach((btn) => {
        btn.addEventListener('click', () => {
          const item = items.find((x) => String(x.id) === btn.getAttribute('data-lid'));
          if (item) this.openReasonModal(item, 'pending');
        });
      });
    },
  };

  window.SesionCompraView = SesionCompraView;
})(window);
