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
      const canEditPromos = window.App.canApproveRole('gerente_comercial');

      c.innerHTML = `
        <!-- Vista de impacto del lote -->
        <section class="kpi-grid">
          <div class="kpi-card">
            <div class="kpi-label">Ciclo comercial</div>
            <div class="kpi-value" style="font-size:17px;">${window.UI.esc((d.cycle && d.cycle.label) || 'Día 26 al 25')}</div>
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
      el.innerHTML = `
        <div class="card">
          <div class="card-header">
            <h3 class="card-title">Siguiente promoción</h3>
            ${canEdit ? '<button type="button" class="btn btn-primary btn-sm" id="btn-schedule-promo">Programar</button>' : ''}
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
                ${rows
                  .map((r) => {
                    const pid = r.product_id || r.id;
                    const newDisc = this.state.draftDiscounts[pid] !== undefined ? this.state.draftDiscounts[pid] : (r.next_discount_pct ?? r.suggested_discount_pct ?? r.current_discount_pct);
                    const isMaestraOver = r.status === 'Maestra' && Number(newDisc) > 35;
                    const marginLow = !isStore && r.projected_margin_pct !== undefined && Number(r.projected_margin_pct) < 35 && r.status === 'Maestra';
                    return `<tr>
                      <td>
                        <div class="row-gap">
                          ${window.UI.dualPhotos(r.photo_product_url, r.photo_finish_url, r.name, pid)}
                          <div>
                            <button type="button" class="prod-name-btn js-pr-open" data-pid="${window.UI.esc(pid)}">${window.UI.esc(r.name)}</button>
                            <div class="prod-sku">${window.UI.esc(r.sku || '')}</div>
                          </div>
                        </div>
                      </td>
                      <td><span class="pill">${window.UI.esc(r.status || '')}</span></td>
                      <td class="num">${window.UI.pct(r.current_discount_pct)}</td>
                      <td class="num muted">✦ ${window.UI.pct(r.suggested_discount_pct)}</td>
                      <td style="max-width:260px;font-size:12px;">${window.UI.esc(r.why_discount || r.reason || '—')}</td>
                      <td class="num">
                        ${
                          canEdit
                            ? `<select class="js-promo-disc" data-pid="${window.UI.esc(pid)}">
                                ${ESCALERA.map((v) => `<option value="${v}" ${Number(newDisc) === v ? 'selected' : ''}>${v}%</option>`).join('')}
                              </select>`
                            : `<strong>${window.UI.pct(newDisc)}</strong>`
                        }
                        ${isMaestraOver ? `<div style="margin-top:3px;">${window.UI.semBadge('rojo', 'Tope 35% en Maestra')}</div>` : ''}
                      </td>
                      ${
                        !isStore
                          ? `<td class="num ${marginLow ? 'cell-sem-rojo' : ''}">
                              ${window.UI.pct(r.projected_margin_pct ?? r.margin_pct, 1)}
                              ${marginLow ? `<div>${window.UI.semBadge('rojo', 'Margen < 35%')}</div>` : ''}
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

      el.querySelectorAll('.js-pr-open').forEach((b) => {
        b.addEventListener('click', () => window.App.openProductDrawer(b.getAttribute('data-pid'), []));
      });

      el.querySelectorAll('.js-promo-disc').forEach((sel) => {
        sel.addEventListener('change', () => {
          this.state.draftDiscounts[sel.getAttribute('data-pid')] = Number(sel.value);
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
          <div class="field-group"><label>Contraseña personal</label><input type="password" id="sc-pass" required></div>
          <div class="muted" style="font-size:12px;">Se programarán ${items.length} productos. En la fecha de inicio se actualizan precios en sandbox y se genera el archivo imprimible.</div>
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
                                ${window.UI.dualPhotos(r.photo_product_url, r.photo_finish_url, r.name, pid)}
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
                        <div class="muted" style="font-size:12.5px;margin-top:4px;">Mercancía que llega en este ciclo: ${window.UI.num(cy.arrivals_count ?? (cy.arrivals && cy.arrivals.length) ?? 0, 0)} órdenes</div>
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
