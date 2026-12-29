/* ==========================================================================
   views/promociones.js — Siguiente promoción, Ajustes en curso, Reloj de
   rezagados, Vista de impacto, Calendario, Resultado anterior y Lotes
   ========================================================================== */

(function (window) {
  'use strict';

  const ESCALERA = [20, 25, 30, 35, 40, 45, 50, 55, 60];

  const PromocionesView = {
    container: null,
    state: {
      tab: 'siguiente', // siguiente | ajustes | rezagados | calendario | resultado
      data: null,
      draftDiscounts: {}, // product_id -> discount_pct
      sigPage: 1,
      sigPageSize: 100,
    },

    async render(container, params, navToken) {
      this.container = container;
      this._navToken = navToken;
      if (params && params.tab) this.state.tab = params.tab;
      this.state.draftDiscounts = {};
      if (!window.API.getCached('/api/promotions', null, 300000)) {
        container.innerHTML = window.UI.skeleton('table');
      }
      await window.API.fetchSWR('space', '/api/promotions', null, {
        onData: (data) => {
          if (navToken && !window.App.isCurrentNav(navToken)) return;
          this.state.data = data;
          this.renderAll();
        },
        onError: (err) => {
          if (navToken && !window.App.isCurrentNav(navToken)) return;
          container.innerHTML = `<div class="empty-state"><div class="empty-state-title">No se pudo cargar Promociones</div><div>${window.UI.esc(err.message)}</div></div>`;
        },
      });
    },

    renderAll() {
      const c = this.container;
      const d = this.state.data || {};
      const nextRows = Array.isArray(d.next_promotion) ? d.next_promotion : [];
      const adjRows = Array.isArray(d.active_adjustments) ? d.active_adjustments : [];
      const rezRows = Array.isArray(d.slow_mover_clock) ? d.slow_mover_clock : [];
      const batches = Array.isArray(d.batches) ? d.batches : [];
      const impact = d.impact_summary || {};
      const isStore = window.App.isStoreManager();
      const canEditPromos =
        window.App.hasAction('discount_batch_schedule') ||
        window.App.hasFieldEdit('manual_discount_pct') ||
        window.App.canApproveRole('gerente_comercial');

      c.innerHTML = `
        <!-- Vista de impacto del lote -->
        <section class="kpi-grid">
          <div class="kpi-card">
            <div class="kpi-label">Ciclo comercial</div>
            <div class="kpi-value">${window.UI.esc((d.cycle && d.cycle.label) || 'Día 26 al 25')}</div>
            <div class="kpi-sub">${window.UI.esc((d.cycle && d.cycle.next_start_date) ? `Siguiente inicio: ${d.cycle.next_start_date}` : '')}</div>
          </div>
          <div class="kpi-card">
            <div class="kpi-label">Suben / Bajan / Se mantienen</div>
            <div class="kpi-value num">${window.UI.num(impact.up_count ?? 0, 0)} / ${window.UI.num(impact.down_count ?? 0, 0)} / ${window.UI.num(impact.same_count ?? 0, 0)}</div>
            <div class="kpi-sub">Productos en el lote</div>
          </div>
          ${
            !isStore
              ? `<div class="kpi-card">
                  <div class="kpi-label">Margen promedio (antes → después)</div>
                  <div class="kpi-value num">${window.UI.pct(impact.margin_before_pct, 1)} → ${window.UI.pct(impact.margin_after_pct, 1)}</div>
                </div>
                <div class="kpi-card">
                  <div class="kpi-label">Inventario a mover (costo sin IVA)</div>
                  <div class="kpi-value num">${window.UI.moneyInline(impact.inventory_cost_to_move)}</div>
                </div>`
              : ''
          }
        </section>

        <div class="tabs-bar" id="promo-tabs">
          <button type="button" class="tab-btn ${this.state.tab === 'siguiente' ? 'active' : ''}" data-tab="siguiente">Siguiente promoción <span class="tab-count">${nextRows.length}</span></button>
          <button type="button" class="tab-btn ${this.state.tab === 'ajustes' ? 'active' : ''}" data-tab="ajustes">Ajustes en curso <span class="tab-count">${adjRows.length}</span></button>
          <button type="button" class="tab-btn ${this.state.tab === 'rezagados' ? 'active' : ''}" data-tab="rezagados">Reloj de rezagados <span class="tab-count">${rezRows.length}</span></button>
          <button type="button" class="tab-btn ${this.state.tab === 'calendario' ? 'active' : ''}" data-tab="calendario">Calendario de promociones</button>
          <button type="button" class="tab-btn ${this.state.tab === 'resultado' ? 'active' : ''}" data-tab="resultado">Resultado promoción anterior</button>
        </div>

        <div id="promo-content"></div>

        ${
          batches.length
            ? `<div class="card" style="margin-top:20px;">
                <div class="card-header"><h3 class="card-title">Lotes programados y vigentes</h3></div>
                <div class="data-table-wrap">
                  <table class="data-table">
                    <thead>
                      <tr><th>Lote</th><th>Vigencia</th><th>Estado</th><th class="num">Productos</th><th>Acciones</th></tr>
                    </thead>
                    <tbody>
                      ${batches
                        .map(
                          (b) => `<tr>
                            <td><strong>${window.UI.esc(b.name || `Lote #${b.id}`)}</strong></td>
                            <td>${window.UI.esc(b.start_date || '—')} a ${window.UI.esc(b.end_date || '—')}</td>
                            <td><span class="pill">${window.UI.esc(b.status)}</span></td>
                            <td class="num">${window.UI.num(b.items_count ?? (b.items && b.items.length) ?? 0, 0)}</td>
                            <td>
                              <div class="row-gap">
                                <a class="btn btn-xs" href="${window.API.printablePromoBatchUrl(b.id)}" target="_blank" rel="noopener">Ver archivo imprimible</a>
                                ${canEditPromos && String(b.status).toLowerCase() === 'programado' ? `<button type="button" class="btn btn-xs btn-danger js-cancel-batch" data-bid="${window.UI.esc(b.id)}">Cancelar lote</button>` : ''}
                              </div>
                            </td>
                          </tr>`
                        )
                        .join('')}
                    </tbody>
                  </table>
                </div>
              </div>`
            : ''
        }
      `;

      c.querySelectorAll('#promo-tabs .tab-btn').forEach((btn) => {
        btn.addEventListener('click', () => {
          this.state.tab = btn.getAttribute('data-tab');
          this.renderAll();
        });
      });

      c.querySelectorAll('.js-cancel-batch').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const bid = btn.getAttribute('data-bid');
          const auth = await window.App.promptProtectedAction({
            title: 'Cancelar lote de descuentos',
            summaryHtml: `Se cancelará el lote #${window.UI.esc(bid)} antes de su fecha de inicio.`,
            confirmLabel: 'Cancelar lote',
            danger: true,
          });
          if (!auth) return;
          try {
            await window.API.cancelPromoBatch(bid, auth);
            window.App.toast('Lote cancelado.', 'success');
            this.state.data = await window.API.getPromotions();
            this.renderAll();
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      });

      const body = c.querySelector('#promo-content');
      if (this.state.tab === 'siguiente') this.renderSiguiente(body, nextRows, canEditPromos, isStore);
      else if (this.state.tab === 'ajustes') this.renderAjustes(body, adjRows, canEditPromos);
      else if (this.state.tab === 'rezagados') this.renderRezagados(body, rezRows, canEditPromos, isStore);
      else if (this.state.tab === 'calendario') this.renderCalendario(body, d.calendar || []);
      else if (this.state.tab === 'resultado') this.renderResultado(body, d.previous_promotion_result || []);
    },

    renderSiguiente(el, rows, canEdit, isStore) {
      const rules = (this.state.data && this.state.data.discount_rules) || {};
      const ladder = Array.isArray(rules.ladder) && rules.ladder.length ? rules.ladder : ESCALERA;
      const maestraMax = Number(rules.maestra_max_discount_pct ?? 35);
      const maestraMinMargin = Number(rules.maestra_min_margin_pct ?? 35);
      const rowMap = new Map(rows.map((r) => [String(r.product_id || r.id), r]));

      const calcRowPreview = (r, discPct) => {
        const listPrice = Number(r.list_price || 0);
        const supCost = Number(r.supplier_cost || 0);
        const netPrice = listPrice > 0 ? Math.round(listPrice * (1 - Number(discPct) / 100) * 100) / 100 : null;
        let marginPct = r.projected_margin_pct ?? r.margin_pct;
        if (!isStore && netPrice !== null && netPrice > 0 && supCost > 0) {
          marginPct = Math.round(((netPrice - supCost) / netPrice) * 1000) / 10;
        }
        const isMaestraOver = r.status === 'Maestra' && Number(discPct) > maestraMax;
        const marginLow = !isStore && marginPct !== undefined && marginPct !== null && Number(marginPct) < maestraMinMargin && r.status === 'Maestra';
        return { netPrice, marginPct, isMaestraOver, marginLow };
      };

      const totalRows = rows.length;
      const pageSize = this.state.sigPageSize || 100;
      const totalPages = Math.max(1, Math.ceil(totalRows / pageSize));
      const curPage = Math.min(Math.max(1, this.state.sigPage || 1), totalPages);
      this.state.sigPage = curPage;
      const startIdx = (curPage - 1) * pageSize;
      const pageRows = rows.slice(startIdx, startIdx + pageSize);

      el.innerHTML = `
        <div class="card">
          <div class="card-header">
            <h3 class="card-title">Siguiente promoción</h3>
            <div class="row-gap">
              <span class="muted">Mostrando ${totalRows ? startIdx + 1 : 0}–${Math.min(startIdx + pageRows.length, totalRows)} de ${window.UI.num(totalRows, 0)}</span>
              ${totalPages > 1 ? `<button type="button" class="btn btn-xs" id="promo-sig-prev" ${curPage <= 1 ? 'disabled' : ''}>← Anterior</button><button type="button" class="btn btn-xs" id="promo-sig-next" ${curPage >= totalPages ? 'disabled' : ''}>Siguiente →</button>` : ''}
              ${canEdit ? '<button type="button" class="btn btn-primary btn-sm" id="btn-schedule-promo">Programar</button>' : ''}
            </div>
          </div>
          <div class="data-table-wrap">
            <table class="data-table">
              <thead>
                <tr>
                  <th>Producto</th>
                  <th>Estatus</th>
                  <th class="num">Descuento vigente</th>
                  <th class="num">Sugerido</th>
                  <th>Por qué</th>
                  <th class="num">Nuevo descuento</th>
                  ${!isStore ? '<th class="num">Margen resultante</th>' : ''}
                </tr>
              </thead>
              <tbody>
                ${pageRows
                  .map((r) => {
                    const pid = r.product_id || r.id;
                    const newDisc = this.state.draftDiscounts[pid] !== undefined ? this.state.draftDiscounts[pid] : (r.next_discount_pct ?? r.suggested_discount_pct ?? r.current_discount_pct);
                    const prev = calcRowPreview(r, newDisc);
                    return `<tr data-promo-pid="${window.UI.esc(pid)}">
                      <td>
                        <div class="row-gap">
                          ${window.UI.dualPhotos(r.photo_product_url, r.photo_finish_url, r.name, pid, { hideFinish: true })}
                          <div>
                            <button type="button" class="prod-name-btn js-pr-open js-name-trigger" data-pid="${window.UI.esc(pid)}" data-product-id="${window.UI.esc(pid)}">${window.UI.esc(r.name)}</button>
                            <div class="prod-sku">${window.UI.esc(r.sku || '')}</div>
                          </div>
                        </div>
                      </td>
                      <td><span class="pill">${window.UI.esc(r.status || '')}</span></td>
                      <td class="num">${window.UI.pct(r.current_discount_pct)}</td>
                      <td class="num muted">✦ ${window.UI.pct(r.suggested_discount_pct)}</td>
                      <td style="max-width:260px;">${window.UI.esc(r.why_discount || r.reason || '—')}</td>
                      <td class="num">
                        ${
                          canEdit
                            ? `<select class="js-promo-disc" data-pid="${window.UI.esc(pid)}">
                                ${ladder.map((v) => `<option value="${v}" ${Number(newDisc) === Number(v) ? 'selected' : ''}>${v}%</option>`).join('')}
                              </select>`
                            : `<strong>${window.UI.pct(newDisc)}</strong>`
                        }
                        <div class="muted js-promo-net">${prev.netPrice !== null ? window.UI.moneyInline(prev.netPrice) : ''}</div>
                        <div class="js-promo-cap-warn">${prev.isMaestraOver ? `<div style="margin-top:3px;">${window.UI.semBadge('rojo', `Tope ${maestraMax}% en Maestra`)}</div>` : ''}</div>
                      </td>
                      ${
                        !isStore
                          ? `<td class="num js-promo-margin-cell ${prev.marginLow ? 'cell-sem-rojo' : ''}">
                              <span class="js-promo-margin-val">${window.UI.pct(prev.marginPct, 1)}</span>
                              <div class="js-promo-margin-warn">${prev.marginLow ? window.UI.semBadge('rojo', `Margen < ${maestraMinMargin}%`) : ''}</div>
                            </td>`
                          : ''
                      }
                    </tr>`;
                  })
                  .join('')}
              </tbody>
            </table>
          </div>
        </div>
      `;

      const prevBtn = el.querySelector('#promo-sig-prev');
      const nextBtn = el.querySelector('#promo-sig-next');
      if (prevBtn) {
        prevBtn.addEventListener('click', () => {
          this.state.sigPage = Math.max(1, (this.state.sigPage || 1) - 1);
          this.renderSiguiente(el, rows, canEdit, isStore);
        });
      }
      if (nextBtn) {
        nextBtn.addEventListener('click', () => {
          this.state.sigPage = Math.min(totalPages, (this.state.sigPage || 1) + 1);
          this.renderSiguiente(el, rows, canEdit, isStore);
        });
      }

      const canHover = window.App.canHoverPointer();
      const isTouch = !canHover;
      this._sigRowMap = rowMap;

      if (el.dataset.sigQvBound !== '1') {
        el.dataset.sigQvBound = '1';

        if (canHover) {
          el.addEventListener('mouseover', (e) => {
            const trig = e.target.closest('.js-photo-trigger, .js-name-trigger');
            if (!trig) return;
            if (e.relatedTarget && trig.contains(e.relatedTarget)) return;
            const row = this._sigRowMap && this._sigRowMap.get(String(trig.getAttribute('data-product-id') || trig.getAttribute('data-pid')));
            if (!row) return;
            if (window.FichaProducto) {
              window.FichaProducto.scheduleQuickView(row, trig);
            } else {
              window.App.ensureFichaLoaded().then((fp) => {
                if (fp && trig.matches(':hover')) fp.scheduleQuickView(row, trig);
              }).catch((err) => {
                if (!window.API.isAbortError(err)) {
                  window.App.toast(err.message || 'No se pudo cargar la ficha del producto.', 'error');
                }
              });
            }
          });
          el.addEventListener('mouseout', (e) => {
            const trig = e.target.closest('.js-photo-trigger, .js-name-trigger');
            if (!trig || !window.FichaProducto) return;
            if (e.relatedTarget && trig.contains(e.relatedTarget)) return;
            window.FichaProducto.hideQuickView(180);
          });
        }

        const activateTrigger = async (trig) => {
          const pid = trig.getAttribute('data-product-id') || trig.getAttribute('data-pid');
          const row = this._sigRowMap && this._sigRowMap.get(String(pid));
          if (!row) return;
          const fp = await window.App.ensureFichaLoaded();
          if (fp) fp.handleTouchOrClick(row, trig, isTouch);
        };

        el.addEventListener('click', async (e) => {
          const trig = e.target.closest('.js-photo-trigger, .js-pr-open');
          if (!trig) return;
          e.preventDefault();
          await activateTrigger(trig);
        });

        el.addEventListener('keydown', async (e) => {
          const trig = e.target.closest('.js-photo-trigger');
          if (!trig) return;
          if (e.key === ' ') {
            e.preventDefault();
          } else if (e.key === 'Enter') {
            e.preventDefault();
            await activateTrigger(trig);
          }
        });

        el.addEventListener('keyup', async (e) => {
          if (e.key !== ' ') return;
          const trig = e.target.closest('.js-photo-trigger');
          if (!trig) return;
          e.preventDefault();
          await activateTrigger(trig);
        });
      }

      el.querySelectorAll('.js-promo-disc').forEach((sel) => {
        sel.addEventListener('change', () => {
          const pid = sel.getAttribute('data-pid');
          const disc = Number(sel.value);
          this.state.draftDiscounts[pid] = disc;
          const r = rowMap.get(String(pid));
          if (!r) return;
          const prev = calcRowPreview(r, disc);
          const tr = sel.closest('tr');
          if (!tr) return;
          const netEl = tr.querySelector('.js-promo-net');
          if (netEl) netEl.textContent = prev.netPrice !== null ? window.UI.moneyInline(prev.netPrice) : '';
          const capEl = tr.querySelector('.js-promo-cap-warn');
          if (capEl) capEl.innerHTML = prev.isMaestraOver ? `<div style="margin-top:3px;">${window.UI.semBadge('rojo', `Tope ${maestraMax}% en Maestra`)}</div>` : '';
          const mCell = tr.querySelector('.js-promo-margin-cell');
          if (mCell) {
            mCell.classList.toggle('cell-sem-rojo', prev.marginLow);
            const mVal = mCell.querySelector('.js-promo-margin-val');
            if (mVal) mVal.textContent = window.UI.pct(prev.marginPct, 1);
            const mWarn = mCell.querySelector('.js-promo-margin-warn');
            if (mWarn) mWarn.innerHTML = prev.marginLow ? window.UI.semBadge('rojo', `Margen < ${maestraMinMargin}%`) : '';
          }
        });
      });

      const schedBtn = el.querySelector('#btn-schedule-promo');
      if (schedBtn) {
        schedBtn.addEventListener('click', () => this.openScheduleModal(rows));
      }
    },

    openScheduleModal(rows) {
      const items = rows.map((r) => {
        const pid = r.product_id || r.id;
        return {
          product_id: pid,
          discount_pct: this.state.draftDiscounts[pid] !== undefined ? this.state.draftDiscounts[pid] : Number(r.next_discount_pct ?? r.suggested_discount_pct ?? r.current_discount_pct),
        };
      });

      window.App.openModal({
        title: 'Programar lote de descuentos',
        bodyHtml: `
          <div class="field-group"><label>Nombre del lote</label><input type="text" id="sc-name" value="Promoción siguiente ciclo" required></div>
          <div class="two-col-grid" style="grid-template-columns:1fr 1fr;gap:10px;">
            <div class="field-group"><label>Fecha de inicio</label><input type="date" id="sc-start" required></div>
            <div class="field-group"><label>Fecha de fin</label><input type="date" id="sc-end" required></div>
          </div>
          <div class="field-group"><label>Motivo (una línea, obligatorio)</label><input type="text" id="sc-reason" required></div>
          <div class="field-group"><label for="sc-pass">Contraseña personal</label>${window.UI.passwordInput('sc-pass', 'autocomplete="current-password" required')}</div>
          <div class="muted">Se programarán ${items.length} productos. En la fecha de inicio se actualizan precios y se genera el archivo imprimible.</div>
          <div id="sc-err" class="form-error hidden"></div>
        `,
        footerHtml: `
          <button type="button" class="btn" id="sc-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="sc-ok">Programar</button>
        `,
        onBind: (d) => {
          d.querySelector('#sc-cancel').addEventListener('click', () => window.App.closeModal());
          d.querySelector('#sc-ok').addEventListener('click', async () => {
            const name = d.querySelector('#sc-name').value.trim();
            const start_date = d.querySelector('#sc-start').value;
            const end_date = d.querySelector('#sc-end').value;
            const reason = d.querySelector('#sc-reason').value.trim();
            const password = d.querySelector('#sc-pass').value;
            const errEl = d.querySelector('#sc-err');
            if (!start_date || !end_date || !reason || !password) {
              errEl.textContent = 'Completa fechas, motivo y contraseña personal.';
              errEl.classList.remove('hidden');
              return;
            }
            try {
              await window.API.schedulePromotion({ name, start_date, end_date, items, password, reason });
              window.App.closeModal();
              window.App.toast('Lote de descuentos programado.', 'success');
              this.state.data = await window.API.getPromotions();
              this.renderAll();
            } catch (err) {
              errEl.textContent = err.message;
              errEl.classList.remove('hidden');
            }
          });
        },
      });
    },

    renderAjustes(el, rows, canEdit) {
      el.innerHTML = `
        <div class="card">
          <div class="card-header">
            <h3 class="card-title">Ajustes en curso (sugeridos dinámicos semanales)</h3>
            ${canEdit && rows.length ? '<button type="button" class="btn btn-primary btn-sm" id="btn-apply-dyn">Aplicar cambios</button>' : ''}
          </div>
          ${
            rows.length
              ? `<div class="data-table-wrap">
                  <table class="data-table">
                    <thead>
                      <tr>
                        <th>Producto</th>
                        <th class="num">Descuento actual</th>
                        <th class="num">Sugerido dinámico</th>
                        <th>Motivo</th>
                      </tr>
                    </thead>
                    <tbody>
                      ${rows
                        .map(
                          (r) => `<tr>
                            <td><strong>${window.UI.esc(r.name)}</strong> <span class="prod-sku">${window.UI.esc(r.sku || '')}</span></td>
                            <td class="num">${window.UI.pct(r.current_discount_pct)}</td>
                            <td class="num"><strong>${window.UI.pct(r.new_discount_pct ?? r.dynamic_discount_pct)}</strong></td>
                            <td>${window.UI.esc(r.reason || r.why || '')}</td>
                          </tr>`
                        )
                        .join('')}
                    </tbody>
                  </table>
                </div>`
              : '<div class="empty-state"><div class="empty-state-title">Sin ajustes dinámicos sugeridos esta semana</div></div>'
          }
        </div>
      `;

      const applyBtn = el.querySelector('#btn-apply-dyn');
      if (applyBtn) {
        applyBtn.addEventListener('click', async () => {
          const auth = await window.App.promptProtectedAction({
            title: 'Aplicar cambios dinámicos',
            summaryHtml: `Se aplicarán <strong>${rows.length}</strong> cambios dinámicos de descuento y se generará el comunicado a gerentes de tienda.`,
            confirmLabel: 'Aplicar cambios',
          });
          if (!auth) return;
          try {
            await window.API.applyDynamicPromotion({
              items: rows.map((r) => ({ product_id: r.product_id || r.id, new_discount_pct: r.new_discount_pct ?? r.dynamic_discount_pct })),
              password: auth.password,
              reason: auth.reason,
            });
            window.App.toast('Ajustes dinámicos aplicados.', 'success');
            this.state.data = await window.API.getPromotions();
            this.renderAll();
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      }
    },

    renderRezagados(el, rows, canEdit, isStore) {
      el.innerHTML = `
        <div class="card">
          <div class="card-header"><h3 class="card-title">Reloj de rezagados</h3></div>
          ${
            rows.length
              ? `<div class="data-table-wrap">
                  <table class="data-table">
                    <thead>
                      <tr>
                        <th>Producto</th>
                        <th class="num">Descuento actual</th>
                        <th>Próxima subida</th>
                        <th class="num">Piezas</th>
                        ${!isStore ? '<th class="money">Dinero por recuperar (sin IVA)</th>' : ''}
                        ${canEdit ? '<th>Acción</th>' : ''}
                      </tr>
                    </thead>
                    <tbody>
                      ${rows
                        .map((r) => {
                          const pid = r.product_id || r.id;
                          return `<tr>
                            <td>
                              <div class="row-gap">
                                ${window.UI.dualPhotos(r.photo_product_url, r.photo_finish_url, r.name, pid, { hideFinish: true })}
                                <div>
                                  <strong>${window.UI.esc(r.name)}</strong>
                                  <div class="prod-sku">${window.UI.esc(r.sku || '')}</div>
                                </div>
                              </div>
                            </td>
                            <td class="num"><strong>${window.UI.pct(r.current_discount_pct)}</strong></td>
                            <td>${r.paused ? '<span class="pill">Pausado</span>' : `${window.UI.pct(r.next_step_discount_pct)} (${window.UI.esc(r.next_step_date || 'en 14 días')})`}</td>
                            <td class="num">${window.UI.num(r.remaining_qty ?? r.qty, 0)}</td>
                            ${!isStore ? `<td class="money">${window.UI.money(r.recovery_value ?? r.inventory_cost, 'costo')}</td>` : ''}
                            ${
                              canEdit
                                ? `<td><div class="row-gap">
                                    <button type="button" class="btn btn-xs js-rez-act" data-pid="${window.UI.esc(pid)}" data-act="pause">Pausar</button>
                                    <button type="button" class="btn btn-xs js-rez-act" data-pid="${window.UI.esc(pid)}" data-act="advance">Adelantar</button>
                                    <button type="button" class="btn btn-xs btn-danger js-rez-act" data-pid="${window.UI.esc(pid)}" data-act="send_outlet">Outlet</button>
                                  </div></td>`
                                : ''
                            }
                          </tr>`;
                        })
                        .join('')}
                    </tbody>
                  </table>
                </div>`
              : '<div class="empty-state"><div class="empty-state-title">Sin productos en el reloj de rezagados</div></div>'
          }
        </div>
      `;

      el.querySelectorAll('.js-rez-act').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const pid = btn.getAttribute('data-pid');
          const action = btn.getAttribute('data-act');
          const labels = { pause: 'Pausar reloj', advance: 'Adelantar reloj', send_outlet: 'Enviar a Outlet' };
          const auth = await window.App.promptProtectedAction({
            title: labels[action],
            summaryHtml: `Acción <strong>${labels[action]}</strong> en reloj de rezagados.`,
            confirmLabel: labels[action],
            danger: action === 'send_outlet',
          });
          if (!auth) return;
          try {
            await window.API.actRezagado(pid, { action, password: auth.password, reason: auth.reason });
            window.App.toast('Reloj de rezagados actualizado.', 'success');
            this.state.data = await window.API.getPromotions();
            this.renderAll();
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      });
      const rezMap = new Map(rows.map((r) => [String(r.product_id || r.id), Object.assign({ id: r.product_id || r.id }, r)]));
      window.App.bindQuickViewHover(el, rezMap);
    },

    renderCalendario(el, calendar) {
      const cycles = Array.isArray(calendar) ? calendar : (calendar && calendar.cycles) || [];
      el.innerHTML = `
        <div class="card">
          <div class="card-header"><h3 class="card-title">Calendario de promociones y llegadas</h3></div>
          ${
            cycles.length
              ? `<div class="stack-md">
                  ${cycles
                    .map(
                      (cy) => `<div class="card" style="background:var(--bg-canvas);padding:12px 14px;">
                        <div class="row-between">
                          <strong>${window.UI.esc(cy.label || cy.name)}</strong>
                          <span class="pill">${window.UI.esc(cy.start_date || '')} – ${window.UI.esc(cy.end_date || '')}</span>
                        </div>
                        <div class="muted" style="margin-top:4px;">Mercancía que llega en este ciclo: ${window.UI.num(cy.arrivals_count ?? (cy.arrivals && cy.arrivals.length) ?? 0, 0)} órdenes</div>
                        ${
                          Array.isArray(cy.arrivals) && cy.arrivals.length
                            ? `<div class="row-gap" style="margin-top:8px;">${cy.arrivals.map((a) => `<span class="pill">${window.UI.esc(a.product_name || a.sku)} (${window.UI.num(a.qty, 0)} pzas · ${window.UI.esc(a.expected_date || '')})</span>`).join('')}</div>`
                            : ''
                        }
                      </div>`
                    )
                    .join('')}
                </div>`
              : '<div class="empty-state"><div class="empty-state-title">Sin ciclos en calendario</div></div>'
          }
        </div>
      `;
    },

    renderResultado(el, rows) {
      const list = Array.isArray(rows) ? rows : (rows && rows.items) || [];
      el.innerHTML = `
        <div class="card">
          <div class="card-header"><h3 class="card-title">Resultado de la promoción anterior contra venta base</h3></div>
          ${
            list.length
              ? `<div class="data-table-wrap">
                  <table class="data-table">
                    <thead>
                      <tr>
                        <th>Producto</th>
                        <th class="num">Descuento aplicado</th>
                        <th class="num">Venta en promoción</th>
                        <th class="num">Venta base</th>
                        <th class="num">Variación</th>
                        <th>Lectura</th>
                      </tr>
                    </thead>
                    <tbody>
                      ${list
                        .map(
                          (r) => `<tr>
                            <td><strong>${window.UI.esc(r.name || r.product_name)}</strong> <span class="prod-sku">${window.UI.esc(r.sku || '')}</span></td>
                            <td class="num">${window.UI.pct(r.discount_pct)}</td>
                            <td class="num">${window.UI.num(r.promo_units, 0)}</td>
                            <td class="num">${window.UI.num(r.base_units, 1)}</td>
                            <td class="num">${window.UI.pct(r.lift_pct, 1)}</td>
                            <td><span class="pill">${window.UI.esc(r.verdict || r.assessment || '—')}</span></td>
                          </tr>`
                        )
                        .join('')}
                    </tbody>
                  </table>
                </div>`
              : '<div class="empty-state"><div class="empty-state-title">Sin resultados de promoción anterior</div></div>'
          }
        </div>
      `;
    },
  };

  window.PromocionesView = PromocionesView;
})(window);
