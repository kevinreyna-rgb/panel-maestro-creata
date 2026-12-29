/* ==========================================================================
   views/presupuesto.js — Presupuesto por categoría, cálculo A–G, simulador,
   lista de liberación, calendario de pagos y previsualización de aprobación
   ========================================================================== */

(function (window) {
  'use strict';

  const STEP_LABELS = {
    A: 'Inventario en CEDIS y rezagados',
    B: 'Inventario en bodega de tiendas (piso no cuenta)',
    C: 'Por llegar para inventario',
    D: 'Venta estimada de los meses de espera',
    E: 'Inventario disponible al inicio del periodo (A + B + C − D)',
    F: 'Pronóstico de costo de venta del periodo',
    G: 'Inventario objetivo al cierre',
  };

  const PresupuestoView = {
    container: null,
    state: {
      tab: 'resumen', // resumen | simulador | liberacion | pagos | aprobacion
      selectedCategory: null,
      data: null,
      simResult: null,
      simParams: { target_days: 60, growth_pct: 10, scenario: 'base' },
      previewData: null,
    },

    async render(container, params, navToken) {
      this.container = container;
      this._navToken = navToken;
      if (params && params.tab) this.state.tab = params.tab;
      this.state.requestedProposalId = (params && params.proposal_id) || null;
      if (!window.API.getCached('/api/budget', null, 300000)) {
        container.innerHTML = window.UI.skeleton('cards');
      }
      await window.API.fetchSWR('space', '/api/budget', null, {
        onData: async (data) => {
          if (navToken && !window.App.isCurrentNav(navToken)) return;
          this.state.data = data;
          const cats = (data && data.categories) || [];
          if (!this.state.selectedCategory && cats.length) {
            this.state.selectedCategory = cats[0].category;
          }
          if (this.state.tab === 'aprobacion') {
            await this.loadPreview(this.state.requestedProposalId);
            if (navToken && !window.App.isCurrentNav(navToken)) return;
          }
          this.renderAll();
        },
        onError: (err) => {
          if (navToken && !window.App.isCurrentNav(navToken)) return;
          container.innerHTML = `<div class="empty-state"><div class="empty-state-title">No se pudo cargar Presupuesto</div><div>${window.UI.esc(err.message)}</div></div>`;
        },
      });
    },

    async loadPreview(proposalId) {
      try {
        this.state.previewData = await window.API.getProposalPreview(proposalId);
      } catch (err) {
        this.state.previewData = null;
        if (!window.API.isAbortError(err)) {
          window.App.toast(err.message || 'No se pudo cargar la previsualización de aprobación.', 'error');
        }
      }
    },

    renderAll() {
      const c = this.container;
      const d = this.state.data || {};
      const cats = Array.isArray(d.categories) ? d.categories : [];
      const proposals = Array.isArray(d.proposals) ? d.proposals : [];
      const pendingProps = proposals.filter((p) => ['enviado', 'pendiente', 'submitted'].includes(String(p.status || '').toLowerCase()));

      c.innerHTML = `
        <div class="tabs-bar" id="bud-tabs">
          <button type="button" class="tab-btn ${this.state.tab === 'resumen' ? 'active' : ''}" data-tab="resumen">Categorías y cálculo A–G</button>
          <button type="button" class="tab-btn ${this.state.tab === 'simulador' ? 'active' : ''}" data-tab="simulador">Simulador</button>
          <button type="button" class="tab-btn ${this.state.tab === 'liberacion' ? 'active' : ''}" data-tab="liberacion">Lista de liberación</button>
          <button type="button" class="tab-btn ${this.state.tab === 'pagos' ? 'active' : ''}" data-tab="pagos">Calendario de pagos</button>
          <button type="button" class="tab-btn ${this.state.tab === 'aprobacion' ? 'active' : ''}" data-tab="aprobacion">Previsualización de aprobación ${pendingProps.length ? `<span class="tab-count">${pendingProps.length}</span>` : ''}</button>
        </div>
        <div id="bud-content"></div>
      `;

      c.querySelectorAll('#bud-tabs .tab-btn').forEach((btn) => {
        btn.addEventListener('click', async () => {
          this.state.tab = btn.getAttribute('data-tab');
          if (this.state.tab === 'aprobacion') await this.loadPreview();
          this.renderAll();
        });
      });

      const body = c.querySelector('#bud-content');
      if (this.state.tab === 'resumen') this.renderResumen(body, cats);
      else if (this.state.tab === 'simulador') this.renderSimulador(body);
      else if (this.state.tab === 'liberacion') this.renderLiberacion(body, d.release_list || []);
      else if (this.state.tab === 'pagos') this.renderPagos(body, d.payment_calendar || []);
      else if (this.state.tab === 'aprobacion') this.renderAprobacion(body);
    },

    renderResumen(el, cats) {
      if (!cats.length) {
        el.innerHTML = '<div class="empty-state"><div class="empty-state-title">Sin categorías de presupuesto</div></div>';
        return;
      }

      const selected = cats.find((x) => x.category === this.state.selectedCategory) || cats[0];
      const steps = selected.steps || {};

      el.innerHTML = `
        <div class="stack-lg">
          <div class="three-col-grid" id="bud-cat-cards">
            ${cats
              .map((cat) => {
                const st = cat.steps || {};
                const cap = Number(st.available ?? cat.cap ?? 0);
                const usedPct = Number(cat.used_pct ?? 0);
                const col = window.UI.semColor((cat.semaphore && cat.semaphore.color) || (cap < 0 || usedPct > 100 ? 'rojo' : usedPct >= 80 ? 'ambar' : 'verde'));
                const isSel = cat.category === selected.category;
                return `<div class="card js-cat-card" data-cat="${window.UI.esc(cat.category)}" style="cursor:pointer;${isSel ? 'border-color:var(--accent);box-shadow:0 0 0 2px var(--accent-soft);' : ''}">
                  <div class="row-between" style="margin-bottom:8px;">
                    <strong>${window.UI.esc(cat.category)}</strong>
                    ${window.UI.semBadge(col, col === 'rojo' ? 'Excedido' : col === 'ambar' ? '80% a 100%' : 'Menos de 80%')}
                  </div>
                  <div class="progress-track" style="margin-bottom:10px;">
                    <div class="progress-fill ${col}" style="width:${Math.min(100, Math.max(0, usedPct))}%;"></div>
                  </div>
                  <div class="kv-grid" style="grid-template-columns:1fr 1fr;">
                    <div class="kv-item"><div class="kv-label">Tope / Disponible</div><div class="kv-value money">${window.UI.money(cap, 'costo')}</div></div>
                    <div class="kv-item"><div class="kv-label">Pedido en curso</div><div class="kv-value money">${window.UI.money(cat.used_cost ?? cat.draft_order_cost ?? 0, 'costo')}</div></div>
                    <div class="kv-item"><div class="kv-label">Comprometido</div><div class="kv-value money">${window.UI.money(st.C ?? cat.committed_cost ?? 0, 'costo')}</div></div>
                    <div class="kv-item"><div class="kv-label">Usado</div><div class="kv-value num">${window.UI.pct(usedPct, 1)}</div></div>
                  </div>
                  ${cat.novelty_reserve ? `<div class="muted" style="margin-top:8px;">Reserva novedades: ${window.UI.moneyInline(cat.novelty_reserve, 'costo')}</div>` : ''}
                  ${col === 'rojo' ? `<div style="margin-top:10px;"><button type="button" class="btn btn-xs btn-danger js-goto-release" data-cat="${window.UI.esc(cat.category)}">Ver lista de liberación</button></div>` : ''}
                </div>`;
              })
              .join('')}
          </div>

          <!-- Cálculo paso a paso A–G -->
          <div class="card">
            <div class="card-header">
              <h3 class="card-title">Cálculo paso a paso · ${window.UI.esc(selected.category)}</h3>
              <button type="button" class="btn btn-xs" id="bud-open-panel">Abrir en Panel maestro</button>
            </div>
            <div>
              ${['A', 'B', 'C', 'D', 'E', 'F', 'G']
                .map(
                  (code) => `<div class="step-row">
                    <div class="step-code">${code}</div>
                    <div>${window.UI.esc(STEP_LABELS[code])}</div>
                    <div class="money"><strong>${window.UI.money(steps[code], 'costo')}</strong></div>
                  </div>`
                )
                .join('')}
              <div class="step-row step-total">
                <div class="step-code">=</div>
                <div>Disponible para comprar (F + G − E)</div>
                <div class="money" style="${Number(steps.available) < 0 ? 'color:var(--red);' : ''}"><strong>${window.UI.money(steps.available, 'costo')}</strong></div>
              </div>
            </div>
          </div>
        </div>
      `;

      el.querySelectorAll('.js-cat-card').forEach((card) => {
        card.addEventListener('click', (e) => {
          if (e.target.closest('.js-goto-release')) return;
          this.state.selectedCategory = card.getAttribute('data-cat');
          this.renderAll();
        });
      });

      el.querySelectorAll('.js-goto-release').forEach((btn) => {
        btn.addEventListener('click', (e) => {
          e.stopPropagation();
          this.state.selectedCategory = btn.getAttribute('data-cat');
          this.state.tab = 'liberacion';
          this.renderAll();
        });
      });

      const openPanelBtn = el.querySelector('#bud-open-panel');
      if (openPanelBtn) {
        openPanelBtn.addEventListener('click', () => {
          window.App.navigate('panel_maestro', { category: selected.category });
        });
      }
    },

    renderSimulador(el) {
      const sp = this.state.simParams;
      const canApply = window.App.canApproveRole('direccion');
      const sim = this.state.simResult;
      const simCats = (sim && sim.categories) || (this.state.data && this.state.data.categories) || [];

      el.innerHTML = `
        <div class="stack-md">
          <div class="card">
            <div class="card-header">
              <h3 class="card-title">Simulador en memoria</h3>
              <div class="row-gap">
                <button type="button" class="btn btn-sm" id="sim-run">Simular</button>
                ${canApply ? '<button type="button" class="btn btn-sm btn-primary" id="sim-apply">Aplicar</button>' : ''}
              </div>
            </div>
            <div class="three-col-grid">
              <div class="field-group">
                <label for="sim-days">Días de inventario objetivo</label>
                <input type="number" id="sim-days" value="${window.UI.esc(sp.target_days)}" min="15" max="180" step="5">
              </div>
              <div class="field-group">
                <label for="sim-growth">Crecimiento esperado (%)</label>
                <input type="number" id="sim-growth" value="${window.UI.esc(sp.growth_pct)}" min="-30" max="60" step="1">
              </div>
              <div class="field-group">
                <label for="sim-scenario">Escenario</label>
                <select id="sim-scenario">
                  <option value="conservador" ${sp.scenario === 'conservador' ? 'selected' : ''}>Conservador</option>
                  <option value="base" ${sp.scenario === 'base' ? 'selected' : ''}>Base</option>
                  <option value="optimista" ${sp.scenario === 'optimista' ? 'selected' : ''}>Optimista</option>
                </select>
              </div>
            </div>
            <div class="muted" style="margin-top:8px;">Nada se guarda hasta pulsar Aplicar.</div>
          </div>

          <div class="card">
            <div class="card-header">
              <h3 class="card-title">Resultado por categoría</h3>
            </div>
            <div class="data-table-wrap">
              <table class="data-table">
                <thead>
                  <tr>
                    <th>Categoría</th>
                    <th class="money">Disponible simulado (costo sin IVA)</th>
                    <th class="money">Pedido en curso (costo sin IVA)</th>
                    <th class="num">Uso (%)</th>
                  </tr>
                </thead>
                <tbody>
                  ${simCats
                    .map((cat) => {
                      const avail = cat.steps ? cat.steps.available : cat.available;
                      return `<tr>
                        <td><strong>${window.UI.esc(cat.category)}</strong></td>
                        <td class="money" style="${Number(avail) < 0 ? 'color:var(--red);' : ''}">${window.UI.money(avail, 'costo')}</td>
                        <td class="money">${window.UI.money(cat.used_cost ?? 0, 'costo')}</td>
                        <td class="num">${window.UI.pct(cat.used_pct, 1)}</td>
                      </tr>`;
                    })
                    .join('')}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      `;

      const readInputs = () => {
        this.state.simParams = {
          target_days: Number(el.querySelector('#sim-days').value) || 60,
          growth_pct: Number(el.querySelector('#sim-growth').value) || 0,
          scenario: el.querySelector('#sim-scenario').value || 'base',
        };
        return this.state.simParams;
      };

      el.querySelector('#sim-run').addEventListener('click', async () => {
        const p = readInputs();
        try {
          this.state.simResult = await window.API.simulateBudget({
            scenario: p.scenario,
            growth_pct: p.growth_pct,
            overrides: { target_inventory_days: p.target_days },
          });
          this.renderAll();
        } catch (err) {
          window.App.toast(err.message, 'error');
        }
      });

      const applyBtn = el.querySelector('#sim-apply');
      if (applyBtn) {
        applyBtn.addEventListener('click', async () => {
          const p = readInputs();
          const auth = await window.App.promptProtectedAction({
            title: 'Aplicar parámetros del simulador',
            summaryHtml: `Se guardarán: días objetivo <strong>${p.target_days}</strong>, crecimiento <strong>${p.growth_pct}%</strong>, escenario <strong>${window.UI.esc(p.scenario)}</strong>.`,
            confirmLabel: 'Aplicar',
          });
          if (!auth) return;
          try {
            await window.API.applyBudgetSimulator({
              growth_pct: p.growth_pct,
              overrides: { target_inventory_days: p.target_days, scenario: p.scenario },
              password: auth.password,
              reason: auth.reason,
            });
            window.App.toast('Parámetros de presupuesto aplicados.', 'success');
            this.state.data = await window.API.getBudget();
            this.state.simResult = null;
            this.renderAll();
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      }
    },

    renderLiberacion(el, list) {
      el.innerHTML = `
        <div class="card">
          <div class="card-header">
            <h3 class="card-title">Lista de liberación</h3>
            <button type="button" class="btn btn-sm btn-primary" id="btn-send-promos">Enviar a Promociones</button>
          </div>
          ${
            list.length
              ? `<div class="data-table-wrap">
                  <table class="data-table">
                    <thead>
                      <tr>
                        <th>Producto</th>
                        <th>Categoría</th>
                        <th class="num">Cobertura</th>
                        <th class="money">Dinero detenido (costo sin IVA)</th>
                        <th class="num">Descuento vigente</th>
                        <th class="num">Descuento sugerido</th>
                      </tr>
                    </thead>
                    <tbody>
                      ${list
                        .map(
                          (it) => `<tr>
                            <td>
                              <div class="row-gap">
                                ${window.UI.dualPhotos(it.photo_product_url, it.photo_finish_url, it.name, it.product_id || it.id, { hideFinish: true })}
                                <div>
                                  <button type="button" class="prod-name-btn js-lib-prod js-name-trigger" data-pid="${window.UI.esc(it.product_id || it.id)}" data-product-id="${window.UI.esc(it.product_id || it.id)}">${window.UI.esc(it.name)}</button>
                                  <div class="prod-sku">${window.UI.esc(it.sku || '')}</div>
                                </div>
                              </div>
                            </td>
                            <td>${window.UI.esc(it.category || '')}</td>
                            <td class="num">${window.UI.months(it.coverage_months)}</td>
                            <td class="money">${window.UI.money(it.trapped_cost ?? it.inventory_cost, 'costo')}</td>
                            <td class="num">${window.UI.pct(it.current_discount_pct)}</td>
                            <td class="num"><strong>${window.UI.pct(it.suggested_discount_pct)}</strong></td>
                          </tr>`
                        )
                        .join('')}
                    </tbody>
                  </table>
                </div>`
              : '<div class="empty-state"><div class="empty-state-title">Sin productos en lista de liberación</div></div>'
          }
        </div>
      `;

      el.querySelector('#btn-send-promos').addEventListener('click', () => {
        window.App.navigate('promociones', { from: 'liberacion' });
      });
      el.querySelectorAll('.js-lib-prod').forEach((b) => {
        b.addEventListener('click', () => window.App.openProductDrawer(b.getAttribute('data-pid'), []));
      });
      const libMap = new Map(list.map((it) => [String(it.product_id || it.id), Object.assign({ id: it.product_id || it.id }, it)]));
      window.App.bindQuickViewHover(el, libMap);
    },

    renderPagos(el, calendar) {
      const weeks = Array.isArray(calendar) ? calendar : (calendar && calendar.weeks) || [];
      const freightBreakdown = (calendar && calendar.freight_breakdown) || (this.state.data && this.state.data.freight_breakdown) || null;
      const maxTotal = Math.max(
        1,
        ...weeks.map((w) => (Number(w.committed) || 0) + (Number(w.draft) || 0) + (Number(w.freight_and_duties ?? w.freight) || 0))
      );

      const LABELS_FB = {
        nacional_flete: 'Flete nacional',
        importado_total: 'Gastos de traída importados',
        flete_maritimo: 'Flete marítimo',
        arancel: 'Arancel',
        agente_aduanal: 'Agente aduanal',
        logistica_nacional: 'Logística nacional',
        total_gastos_traida: 'Total gastos de traída',
      };

      const renderBreakdown = (fb) => {
        if (!fb || typeof fb !== 'object') return '';
        const flat = [];
        if (Array.isArray(fb)) {
          fb.forEach((it) => flat.push({ label: it.label || it.concept || it.name || '', amount: it.amount ?? it.cost ?? it.value }));
        } else {
          Object.entries(fb).forEach(([k, v]) => {
            if (v && typeof v === 'object' && !Array.isArray(v)) {
              Object.entries(v).forEach(([sk, sv]) => flat.push({ label: LABELS_FB[sk] || sk, amount: sv }));
            } else {
              flat.push({ label: LABELS_FB[k] || k, amount: v });
            }
          });
        }
        if (!flat.length) return '';
        return `<div class="kv-grid" style="margin-top:14px;">
          ${flat
            .map((it) => `<div class="kv-item"><div class="kv-label">${window.UI.esc(it.label)}</div><div class="kv-value money">${typeof it.amount === 'number' ? window.UI.money(it.amount, 'costo') : window.UI.esc(it.amount ?? '—')}</div></div>`)
            .join('')}
        </div>`;
      };

      el.innerHTML = `
        <div class="card">
          <div class="card-header">
            <h3 class="card-title">Calendario semanal de pagos (costo sin IVA)</h3>
            <div class="chart-legend" style="margin:0;">
              <span class="legend-item"><span class="legend-swatch" style="background:#a38251;"></span>Comprometido</span>
              <span class="legend-item"><span class="legend-swatch" style="background:#e1dbc5;"></span>Pedido en curso</span>
              <span class="legend-item"><span class="legend-swatch" style="background:#e09577;"></span>Gastos de traída</span>
            </div>
          </div>
          ${
            weeks.length
              ? `<div class="cashflow-bars">
                  ${weeks
                    .map((w) => {
                      const comm = Number(w.committed) || 0;
                      const dr = Number(w.draft) || 0;
                      const fr = Number(w.freight_and_duties ?? w.freight) || 0;
                      const tot = comm + dr + fr;
                      const wkFb = w.freight_breakdown && typeof w.freight_breakdown === 'object'
                        ? Object.entries(w.freight_breakdown).map(([k, v]) => `${k}: ${window.UI.moneyInline(v)}`).join(' · ')
                        : '';
                      return `<div class="cashflow-row">
                        <div><strong>${window.UI.esc(w.week || w.label)}</strong></div>
                        <div class="cashflow-track" title="Comprometido: ${window.UI.moneyInline(comm)} · Pedido: ${window.UI.moneyInline(dr)} · Traída: ${window.UI.moneyInline(fr)}${wkFb ? ' (' + wkFb + ')' : ''}">
                          <div class="cashflow-committed" style="width:${(comm / maxTotal) * 100}%;"></div>
                          <div class="cashflow-draft" style="width:${(dr / maxTotal) * 100}%;"></div>
                          <div class="cashflow-freight" style="width:${(fr / maxTotal) * 100}%;"></div>
                        </div>
                        <div class="money"><strong>${window.UI.money(tot, 'costo')}</strong></div>
                      </div>`;
                    })
                    .join('')}
                </div>`
              : '<div class="empty-state"><div class="empty-state-title">Sin pagos programados en el calendario</div></div>'
          }
          ${renderBreakdown(freightBreakdown)}
        </div>
      `;
    },

    renderAprobacion(el) {
      const pv = this.state.previewData;
      const canApprove = window.App.canApproveRole('direccion');
      const canConfirmPo = window.App.hasRole(['direccion', 'compras']);
      const draftPos = Array.isArray(this.state.data && this.state.data.draft_pos) ? this.state.data.draft_pos : [];

      const renderDraftPosCard = () => {
        if (!draftPos.length) return '';
        return `<div class="card" id="draft-pos-card">
          <div class="card-header">
            <h3 class="card-title">OC en borrador (${draftPos.length})</h3>
          </div>
          <div class="data-table-wrap">
            <table class="data-table">
              <thead>
                <tr>
                  <th>OC borrador</th>
                  <th>Proveedor</th>
                  <th>Categoría</th>
                  <th class="num">Líneas</th>
                  <th class="num">Piezas</th>
                  <th class="money">Subtotal sin IVA</th>
                  <th>Ventana de corte</th>
                  ${canConfirmPo ? '<th>Acción</th>' : ''}
                </tr>
              </thead>
              <tbody>
                ${draftPos
                  .map(
                    (po) => `<tr>
                      <td><strong>${window.UI.esc(po.po_number)}</strong></td>
                      <td>${window.UI.esc(po.supplier_name)}</td>
                      <td>${window.UI.esc(po.category || '—')}</td>
                      <td class="num">${window.UI.num(po.lines_count, 0)}</td>
                      <td class="num">${window.UI.num(po.total_units, 0)}</td>
                      <td class="money">${window.UI.money(po.subtotal_no_iva, 'costo')}</td>
                      <td>${window.UI.esc(po.cut_window_until || '—')}</td>
                      ${
                        canConfirmPo
                          ? `<td><button type="button" class="btn btn-xs btn-primary js-confirm-draft-po" data-po-id="${po.id}" data-po-num="${window.UI.esc(po.po_number)}">Confirmar OC</button></td>`
                          : ''
                      }
                    </tr>`
                  )
                  .join('')}
              </tbody>
            </table>
          </div>
        </div>`;
      };

      const bindDraftPoButtons = () => {
        el.querySelectorAll('.js-confirm-draft-po').forEach((btn) => {
          btn.addEventListener('click', async () => {
            const poId = Number(btn.getAttribute('data-po-id'));
            const poNum = btn.getAttribute('data-po-num') || `#${poId}`;
            const auth = await window.App.promptProtectedAction({
              title: `Confirmar OC · ${poNum}`,
              summaryHtml: `La OC en borrador <strong>${window.UI.esc(poNum)}</strong> pasará a <strong>OC confirmada</strong> y sus líneas quedarán cerradas en bitácora.`,
              confirmLabel: 'Confirmar OC',
            });
            if (!auth) return;
            try {
              await window.API.confirmDraftPo(poId, {
                password: auth.password,
                reason: auth.reason,
              });
              window.App.toast(`OC ${poNum} confirmada.`, 'success');
              this.state.data = await window.API.getBudget();
              await this.loadPreview(this.state.requestedProposalId);
              this.renderAll();
            } catch (err) {
              window.App.toast(err.message, 'error');
            }
          });
        });
      };

      if (!pv || !pv.proposal) {
        el.innerHTML = `<div class="stack-md">
          <div class="empty-state">
            <div class="empty-state-title">Sin pedidos pendientes de aprobación</div>
            <div>Compras envía el pedido desde el Panel maestro con "Enviar a aprobación".</div>
          </div>
          ${renderDraftPosCard()}
        </div>`;
        bindDraftPoButtons();
        return;
      }

      const prop = pv.proposal;
      const lines = Array.isArray(pv.lines) ? pv.lines : (prop.lines || []);
      const supplierGroups = Array.isArray(pv.suppliers) ? pv.suppliers : [];
      const exceptions = lines.filter((l) => l.out_of_budget || l.edited_by_compras || Number(l.final_qty) !== Number(l.suggested_qty));
      const isPendingDecision = String(prop.status || '').toLowerCase() === 'enviado';

      const renderLinesTable = (grpLines) => `
        <div class="data-table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>Producto</th>
                <th class="num">Sugerido</th>
                <th class="num">Cantidad propuesta</th>
                <th class="num">Mín / Múlt</th>
                <th class="money">Costo sin IVA</th>
                <th class="money">Costo con IVA</th>
                <th>Excepción / OC</th>
                ${canApprove && isPendingDecision ? '<th>Decisión por línea</th>' : ''}
              </tr>
            </thead>
            <tbody>
              ${grpLines
                .map(
                  (l) => `<tr>
                    <td>
                      <div class="row-gap">
                        ${window.UI.dualPhotos(l.photo_product_url, l.photo_finish_url, l.product_name || l.name, l.product_id, { hideFinish: true })}
                        <div>
                          <strong>${window.UI.esc(l.product_name || l.name)}</strong>
                          <div class="prod-sku">${window.UI.esc(l.sku || '')}</div>
                        </div>
                      </div>
                    </td>
                    <td class="num muted">${window.UI.num(l.suggested_qty, 0)}</td>
                    <td class="num">
                      ${canApprove && isPendingDecision ? `<input type="number" class="cell-inline-input js-line-qty" data-lid="${window.UI.esc(l.id || l.product_id)}" value="${window.UI.esc(l.final_qty ?? l.qty)}" min="0">` : window.UI.num(l.final_qty ?? l.qty, 0)}
                    </td>
                    <td class="num">${window.UI.num(l.min_order_qty ?? 1, 0)} / ${window.UI.num(l.order_multiple ?? 1, 0)} ${l.min_multiple_ok === false ? '<span class="pill pill-amber">Revisar</span>' : ''}</td>
                    <td class="money">${window.UI.money(l.line_cost_no_iva ?? l.line_cost ?? l.cost, 'costo')}</td>
                    <td class="money">${window.UI.money(l.line_cost_with_iva ?? l.line_cost ?? l.cost, 'costo_iva')}</td>
                    <td>
                      ${l.is_exhibition_line || l.for_exhibition ? `<span class="pill pill-accent">Para exhibición${l.target_store_name ? ' · ' + window.UI.esc(l.target_store_name) : ''}</span>` : ''}
                      ${l.out_of_budget ? window.UI.semBadge('rojo', 'Fuera de presupuesto') : ''}
                      ${Number(l.final_qty ?? l.qty) !== Number(l.suggested_qty) ? '<span class="pill pill-accent">Cambiado por Compras</span>' : ''}
                      ${l.odoo_rfq_ref ? `<span class="pill pill-green">${window.UI.esc(l.odoo_rfq_ref)}</span>` : ''}
                    </td>
                    ${
                      canApprove && isPendingDecision
                        ? `<td>
                            <select class="js-line-dec" data-lid="${window.UI.esc(l.id || l.product_id)}">
                              <option value="aprobar">Aprobar</option>
                              <option value="ajustar">Ajustar</option>
                              <option value="rechazar">Rechazar</option>
                            </select>
                          </td>`
                        : ''
                    }
                  </tr>`
                )
                .join('')}
            </tbody>
          </table>
        </div>
      `;

      el.innerHTML = `
        <div class="stack-md">
          <div class="card">
            <div class="card-header">
              <div>
                <h3 class="card-title">Previsualización de aprobación · Pedido #${window.UI.esc(prop.id)} · ${window.UI.esc(prop.category || '')}</h3>
                <div class="muted">Estado: ${window.UI.esc(prop.status || 'Enviado')} · Enviado por: ${window.UI.esc(prop.created_by || 'Compras')}${prop.return_comment ? ` · Devuelto: ${window.UI.esc(prop.return_comment)}` : ''}</div>
              </div>
              ${
                canApprove && isPendingDecision
                  ? `<div class="row-gap">
                      <button type="button" class="btn btn-primary btn-sm" id="prop-approve-all">Aprobar</button>
                      <button type="button" class="btn btn-sm" id="prop-adjust-all">Ajustar</button>
                      <button type="button" class="btn btn-sm" id="prop-return-all">Devolver con comentario</button>
                      <button type="button" class="btn btn-danger btn-sm" id="prop-reject-all">Rechazar</button>
                    </div>`
                  : ''
              }
            </div>

            <div class="kpi-grid" style="margin-bottom:0;">
              <div class="kpi-card"><div class="kpi-label">Costo sin IVA</div><div class="kpi-value num">${window.UI.moneyInline(pv.total_cost_no_iva ?? pv.total_cost ?? prop.total_cost)}</div></div>
              <div class="kpi-card"><div class="kpi-label">Costo con IVA</div><div class="kpi-value num">${window.UI.moneyInline(pv.total_cost_with_iva ?? pv.total_cost ?? prop.total_cost)}</div></div>
              <div class="kpi-card"><div class="kpi-label">Piezas / CBM</div><div class="kpi-value num">${window.UI.num(pv.total_units ?? prop.total_units, 0)} · ${window.UI.num(pv.total_cbm ?? prop.total_cbm, 2)} m³</div></div>
              <div class="kpi-card"><div class="kpi-label">Excepciones / Cambios</div><div class="kpi-value num" style="${exceptions.length ? 'color:var(--red);' : ''}">${window.UI.num(exceptions.length, 0)}</div></div>
            </div>
          </div>

          ${
            supplierGroups.length
              ? supplierGroups
                  .map(
                    (sg) => `<div class="card">
                      <div class="card-header" style="flex-wrap:wrap;gap:8px;">
                        <div>
                          <h3 class="card-title">${window.UI.esc(sg.supplier_name)} (${window.UI.esc(sg.origin === 'importado' ? 'Importación' : 'Nacional')})</h3>
                          <div class="muted">
                            Subtotal sin IVA: <strong>${window.UI.moneyInline(sg.subtotal_no_iva)}</strong> ·
                            Flete (${window.UI.num(sg.freight_pct, 1)}%): <strong>${window.UI.moneyInline(sg.freight_amount)}</strong> ·
                            CBM: <strong>${window.UI.num(sg.total_cbm, 2)} m³</strong> (${window.UI.pct(sg.container_fill_pct, 1)}) ·
                            ${window.UI.esc(sg.payment_terms_label || '')}
                          </div>
                        </div>
                        ${
                          sg.mergeable_draft_po && canApprove && isPendingDecision
                            ? `<div class="row-gap">
                                <select class="js-merge-sel" data-sid="${sg.supplier_id}">
                                  <option value="${sg.mergeable_draft_po.po_id}">Sumar a OC en borrador (${window.UI.esc(sg.mergeable_draft_po.po_number)} · ${window.UI.esc((sg.mergeable_draft_po.categories || []).join(', '))})</option>
                                  <option value="new">Crear OC nueva</option>
                                </select>
                              </div>`
                            : ''
                        }
                      </div>
                      ${renderLinesTable(sg.lines || [])}
                    </div>`
                  )
                  .join('')
              : `<div class="card"><div class="card-header"><h3 class="card-title">Líneas por proveedor</h3></div>${renderLinesTable(lines)}</div>`
          }
          ${renderDraftPosCard()}
        </div>
      `;
      bindDraftPoButtons();

      const runDecision = async (decision) => {
        if (decision === 'devolver') {
          const auth = await window.App.promptProtectedAction({
            title: 'Devolver con comentario',
            summaryHtml: `Las líneas del pedido #${window.UI.esc(prop.id)} regresarán a Compras en estado Seleccionado para ajuste.`,
            confirmLabel: 'Devolver con comentario',
          });
          if (!auth) return;
          try {
            await window.API.returnProposal(prop.id, {
              password: auth.password,
              comment: auth.reason,
            });
            window.App.toast('Pedido devuelto a Compras con comentario.', 'success');
            this.state.data = await window.API.getBudget();
            await this.loadPreview(prop.id);
            this.renderAll();
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
          return;
        }

        const lineDecisions = [];
        el.querySelectorAll('.js-line-dec').forEach((sel) => {
          const lid = sel.getAttribute('data-lid');
          const lidEsc = typeof CSS !== 'undefined' && typeof CSS.escape === 'function' ? CSS.escape(String(lid ?? '')) : String(lid ?? '').replace(/["\\]/g, '\\$&');
          const qtyInp = el.querySelector(`.js-line-qty[data-lid="${lidEsc}"]`);
          lineDecisions.push({
            line_id: lid,
            decision: decision === 'rechazar' ? 'rechazar' : sel.value,
            qty: qtyInp ? Number(qtyInp.value) : undefined,
          });
        });

        const mergeDecisions = {};
        el.querySelectorAll('.js-merge-sel').forEach((sel) => {
          if (sel.value && sel.value !== 'new') {
            mergeDecisions[sel.getAttribute('data-sid')] = Number(sel.value);
          }
        });

        const labelMap = { aprobar: 'Aprobar', ajustar: 'Ajustar', rechazar: 'Rechazar' };
        const auth = await window.App.promptProtectedAction({
          title: labelMap[decision],
          summaryHtml: `Al confirmar (${decision}) sobre el pedido #${window.UI.esc(prop.id)}, el sistema registrará el resultado en bitácora y creará o actualizará la OC en borrador por proveedor.`,
          confirmLabel: labelMap[decision],
          danger: decision === 'rechazar',
        });
        if (!auth) return;
        try {
          await window.API.decideProposal(prop.id, {
            decision,
            line_decisions: lineDecisions,
            merge_decisions: mergeDecisions,
            password: auth.password,
            reason: auth.reason,
          });
          window.App.toast(`Pedido ${decision === 'rechazar' ? 'rechazado' : 'procesado'} correctamente.`, 'success');
          this.state.data = await window.API.getBudget();
          await this.loadPreview(prop.id);
          this.renderAll();
        } catch (err) {
          window.App.toast(err.message, 'error');
        }
      };

      const btnApp = el.querySelector('#prop-approve-all');
      const btnAdj = el.querySelector('#prop-adjust-all');
      const btnRet = el.querySelector('#prop-return-all');
      const btnRej = el.querySelector('#prop-reject-all');
      if (btnApp) btnApp.addEventListener('click', () => runDecision('aprobar'));
      if (btnAdj) btnAdj.addEventListener('click', () => runDecision('ajustar'));
      if (btnRet) btnRet.addEventListener('click', () => runDecision('devolver'));
      if (btnRej) btnRej.addEventListener('click', () => runDecision('rechazar'));
      const lineMap = new Map(lines.map((l) => [String(l.product_id || l.id), Object.assign({ id: l.product_id || l.id, name: l.product_name || l.name }, l)]));
      window.App.bindQuickViewHover(el, lineMap);
    },
  };

  window.PresupuestoView = PresupuestoView;
})(window);
