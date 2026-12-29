/* ==========================================================================
   views/analisis_inventario.js — 8.º espacio: Análisis de inventario
   (Complemento 15 dic / Complemento 2 — Secciones 1 a 14, 100% local sin Odoo)
   ========================================================================== */

(function (window) {
  'use strict';

  const VALUATION_LABELS = {
    por_renglon: 'Valuación por renglón',
    costo_clave: 'Valuación con costo único por clave',
    mixto: 'Valuación mixta (renglón + clave)',
  };

  const MOVEMENT_CLASS = {
    'Regresa a CEDIS': 'pill-amber',
    'Completa set en otra tienda': 'pill-top',
    'Sale': 'pill-red',
    'Remate en la tienda': 'pill-red',
    'Vigilar': 'pill',
    'Entra de CEDIS': 'pill-green',
    'Llega de otra tienda': 'pill-green',
  };

  function prodCell(r) {
    const safePhotoUrl = window.UI.safeImgUrl(r.photo_product_url);
    const img = safePhotoUrl
      ? `<img src="${window.UI.esc(safePhotoUrl)}" alt="${window.UI.esc(r.name || r.model_name || '')}" class="inv-thumb" width="44" height="44" loading="lazy" decoding="async" data-fallback="Sin foto" data-fallback-class="inv-thumb inv-thumb-empty">`
      : '<div class="inv-thumb inv-thumb-empty">Sin foto</div>';
    return `<div class="inv-prod-cell">
      <button type="button" class="inv-prod-link js-open-product" data-product-id="${window.UI.esc(r.product_id || r.primary_product_id || '')}">
        ${img}
        <div class="inv-prod-meta">
          <strong>${window.UI.esc(r.name || r.model_name || '')}</strong>
          <div class="prod-sku">${window.UI.esc(r.sku || '')}${r.category ? ` · ${window.UI.esc(r.category)}` : ''}</div>
        </div>
      </button>
    </div>`;
  }

  function deltaTag(kpi) {
    if (!kpi || kpi.delta === null || kpi.delta === undefined) return '';
    const d = Number(kpi.delta);
    const arrow = d > 0 ? '▲' : (d < 0 ? '▼' : '•');
    const sign = d > 0 ? '+' : '';
    const pctStr = kpi.delta_pct !== null && kpi.delta_pct !== undefined ? ` (${sign}${window.UI.num(kpi.delta_pct, 1)}%)` : '';
    return `<span class="inv-delta inv-delta-${window.UI.esc(kpi.trend || 'neutral')}">${arrow} ${sign}${window.UI.money(d)}${pctStr} vs corte anterior</span>`;
  }

  const AnalisisInventarioView = {
    state: {
      filters: { store_id: '', category: '', supplier_id: '', rotation_cut: false },
      data: null,
      activeStoreId: null,
      previewOverrides: null,
      selectedDiscounts: new Set(),
      viewingCut: null,
    },

    async render(container, params, navToken) {
      this._container = container;
      this._navToken = navToken;
      if (params && params.store_id) {
        this.state.filters.store_id = String(params.store_id);
      }
      await this.loadAndDraw();
    },

    async loadAndDraw() {
      const container = this._container;
      if (!container) return;
      try {
        let data;
        if (this.state.previewOverrides) {
          data = await window.API.previewInventoryAnalysis({
            param_overrides: this.state.previewOverrides,
            store_id: this.state.filters.store_id || null,
            category: this.state.filters.category || null,
            supplier_id: this.state.filters.supplier_id || null,
            is_rotation_cut: this.state.filters.rotation_cut,
          });
        } else {
          data = await window.API.getInventoryAnalysis(
            {
              store_id: this.state.filters.store_id || undefined,
              category: this.state.filters.category || undefined,
              supplier_id: this.state.filters.supplier_id || undefined,
              rotation_cut: this.state.filters.rotation_cut ? 1 : undefined,
            },
            'analisis_inventario_main'
          );
        }
        if (this._navToken && !window.App.isCurrentNav(this._navToken)) return;
        this.state.data = data;
        const stores = data.stores || [];
        if (!this.state.activeStoreId || !stores.some((s) => String(s.id) === String(this.state.activeStoreId))) {
          this.state.activeStoreId = stores.length ? String(stores[0].id) : null;
        }
        this.draw();
      } catch (err) {
        if (window.API.isAbortError(err)) return;
        container.innerHTML = `<div class="empty-state">
          <div class="empty-state-title">No se pudo cargar Análisis de inventario</div>
          <div>${window.UI.esc(err.message || 'Error de conexión')}</div>
        </div>`;
      }
    },

    draw() {
      const container = this._container;
      const d = this.state.data;
      if (!container || !d) return;

      const perms = d.permissions || {};
      const isStoreMgr = d.role_view === 'gerente_tienda';
      const blocks = d.blocks || {};

      const planUrl = window.API.exportDoc5PlanUrl({ store_id: this.state.filters.store_id || undefined });
      const discUrl = window.API.exportDoc5DiscountsUrl({});
      const topBtns = [
        '<button type="button" class="btn btn-sm" id="ia-doc5-summary">Resumen DOC 5</button>',
        `<a class="btn btn-sm" id="ia-doc5-plan-xlsx" href="${window.UI.esc(planUrl)}" target="_blank" rel="noopener">Excel Plan DOC 5</a>`,
        `<a class="btn btn-sm" id="ia-doc5-disc-xlsx" href="${window.UI.esc(discUrl)}" target="_blank" rel="noopener">Excel Descuentos DOC 5</a>`,
      ];
      if (perms.can_save_cut) {
        topBtns.push('<button type="button" class="btn btn-sm btn-primary" id="ia-save-cut">Guardar corte</button>');
      }
      if (perms.can_rotation_cut) {
        const activeCls = this.state.filters.rotation_cut ? 'btn-danger-solid' : '';
        const lbl = this.state.filters.rotation_cut ? 'Salir de corte de rotación' : 'Corte de rotación (sin piso de margen)';
        topBtns.push(`<button type="button" class="btn btn-sm ${activeCls}" id="ia-toggle-rotation">${window.UI.esc(lbl)}</button>`);
      }
      if (perms.can_confirm_params) {
        topBtns.push('<button type="button" class="btn btn-sm" id="ia-open-params">Parámetros</button>');
      }
      if (perms.can_migrate_discounts) {
        topBtns.push('<button type="button" class="btn btn-sm" id="ia-migrate-5">Migrar descuentos a múltiplos de 5</button>');
      }
      window.App.setTopbarActions(topBtns.join(''), (el) => {
        const bDoc5 = el.querySelector('#ia-doc5-summary');
        if (bDoc5) bDoc5.addEventListener('click', () => this.openDoc5SummaryModal());
        const bSave = el.querySelector('#ia-save-cut');
        if (bSave) bSave.addEventListener('click', () => this.onSaveCut());
        const bRot = el.querySelector('#ia-toggle-rotation');
        if (bRot) bRot.addEventListener('click', () => this.onToggleRotationCut());
        const bPar = el.querySelector('#ia-open-params');
        if (bPar) bPar.addEventListener('click', () => this.openParamsModal());
        const bMig = el.querySelector('#ia-migrate-5');
        if (bMig) bMig.addEventListener('click', () => this.onMigrateDiscounts5());
      });

      const sections = [];

      // 1. Franja de contexto del corte + estado local sin Odoo
      sections.push(this.renderStatusBar(d));

      if (this.state.previewOverrides) {
        sections.push(`<div class="inv-preview-banner">
          <div><strong>Vista previa en vivo</strong> — Los parámetros editados aún no se guardan.</div>
          <div class="row-gap">
            <button type="button" class="btn btn-xs" id="ia-discard-preview">Descartar vista previa</button>
            ${perms.can_confirm_params ? '<button type="button" class="btn btn-xs btn-primary" id="ia-confirm-preview">Confirmar parámetros</button>' : ''}
          </div>
        </div>`);
      }

      // 2. Encabezado 4 KPIs (oculto para gerente de tienda)
      if (!isStoreMgr && d.header) {
        sections.push(this.renderHeaderKpis(d.header));
      }

      // 3. Filtros globales y selector de cortes guardados
      sections.push(this.renderFiltersBar(d, isStoreMgr));

      // 4. Si se está inspeccionando un corte guardado inmutable
      if (this.state.viewingCut) {
        sections.push(this.renderSavedCutViewer(this.state.viewingCut));
      }

      // 5. Resumen periódico de 8 puntos (oculto para gerente de tienda)
      if (!isStoreMgr && d.summary) {
        sections.push(this.renderPeriodicSummary(d.summary, d.summary_text));
      }

      // 6. Bloques desplegables (según rol)
      if (!isStoreMgr) {
        if (blocks.where_is_inventory) sections.push(this.renderBlockWhere(blocks.where_is_inventory));
        if (blocks.slow_in_stores) sections.push(this.renderBlockSlow(blocks.slow_in_stores));
        if (blocks.unexhibited_warehouse) sections.push(this.renderBlockUnexhibited(blocks.unexhibited_warehouse));
        if (blocks.winners_by_store) sections.push(this.renderBlockWinners(blocks.winners_by_store));
        if (blocks.incoherent_orders) sections.push(this.renderBlockOrders(blocks.incoherent_orders, d.active_po_bets || [], perms));
        if (blocks.suggested_discounts) sections.push(this.renderBlockDiscounts(blocks.suggested_discounts, perms));
      }

      // 7. Vista unificada por tienda
      if (d.store_views && Object.keys(d.store_views).length) {
        sections.push(this.renderStoreUnifiedView(d, perms, isStoreMgr));
      }

      // 8. Revisiones de regreso a CEDIS (Sec. 14) y traslados locales
      if (
        (d.pending_cedis_inspections && d.pending_cedis_inspections.length) ||
        (d.recent_exchanges && d.recent_exchanges.length) ||
        (!isStoreMgr && d.return_indicators)
      ) {
        sections.push(this.renderReturnsAndExchanges(d, perms, isStoreMgr));
      }

      container.innerHTML = `<div class="stack-md">${sections.join('')}</div>`;
      this.bindEvents(container);
    },

    renderStatusBar(d) {
      const valLabel = d.valuation_mode ? (VALUATION_LABELS[d.valuation_mode] || d.valuation_mode) : '';
      return `<div class="card inv-status-bar">
        <div class="row-gap">
          <span class="pill">Corte: ${window.UI.esc(d.cut_date || '—')}</span>
          ${valLabel ? `<span class="pill">${window.UI.esc(valLabel)}</span>` : ''}
          ${d.is_rotation_cut ? '<span class="pill pill-red">Corte de rotación sin piso de margen</span>' : ''}
          <span class="pill pill-amber">Operación local activa · Conexión con Odoo pendiente</span>
        </div>
      </div>`;
    },

    renderHeaderKpis(header) {
      const order = [
        header.inventory_total_cost,
        header.slow_in_stores_cost,
        header.cedis_unexhibited_cost,
        header.incoherent_orders_cost,
      ].filter(Boolean);

      return `<div class="inv-kpi-grid">${order
        .map((k) => {
          const meta = [];
          if (k.pieces !== undefined) meta.push(`${window.UI.num(k.pieces, 0)} piezas`);
          if (k.count !== undefined) meta.push(`${window.UI.num(k.count, 0)} registros`);
          if (k.count_150_plus !== undefined) meta.push(`${window.UI.num(k.count_150_plus, 0)} de 150+ días`);
          return `<div class="card inv-kpi-card">
            <div class="row-between">
              <span class="muted">${window.UI.esc(k.label)}</span>
              ${window.UI.semBadge(k.semaphore, k.semaphore)}
            </div>
            <div class="inv-kpi-value num">${window.UI.money(k.value, 'costo')}</div>
            <div class="muted">${window.UI.esc(meta.join(' · '))}</div>
            ${deltaTag(k)}
          </div>`;
        })
        .join('')}</div>`;
    },

    renderFiltersBar(d, isStoreMgr) {
      const opts = d.filter_options || {};
      const f = this.state.filters;
      const cuts = d.saved_cuts || [];

      return `<div class="card inv-filter-bar">
        <div class="inv-filter-row">
          ${
            !isStoreMgr
              ? `<label class="inv-filter-field">
                  <span>Tienda</span>
                  <select id="ia-f-store">
                    <option value="">Todas</option>
                    ${(opts.stores || []).map((s) => `<option value="${s.id}" ${String(f.store_id) === String(s.id) ? 'selected' : ''}>${window.UI.esc(s.name)}</option>`).join('')}
                  </select>
                </label>`
              : ''
          }
          <label class="inv-filter-field">
            <span>Categoría</span>
            <select id="ia-f-cat">
              <option value="">Todas</option>
              ${(opts.categories || []).map((c) => `<option value="${window.UI.esc(c)}" ${f.category === c ? 'selected' : ''}>${window.UI.esc(c)}</option>`).join('')}
            </select>
          </label>
          ${
            !isStoreMgr && (opts.suppliers || []).length
              ? `<label class="inv-filter-field">
                  <span>Proveedor</span>
                  <select id="ia-f-sup">
                    <option value="">Todos</option>
                    ${(opts.suppliers || []).map((s) => `<option value="${s.id}" ${String(f.supplier_id) === String(s.id) ? 'selected' : ''}>${window.UI.esc(s.name)}</option>`).join('')}
                  </select>
                </label>`
              : ''
          }
          ${
            cuts.length
              ? `<label class="inv-filter-field">
                  <span>Cortes guardados</span>
                  <select id="ia-saved-cut-sel">
                    <option value="">Corte en vivo (${window.UI.esc(d.cut_date)})</option>
                    ${cuts
                      .map(
                        (c) => `<option value="${c.id}" ${this.state.viewingCut && String(this.state.viewingCut.id) === String(c.id) ? 'selected' : ''}>#${c.id} · ${window.UI.esc(c.cut_date)} (${window.UI.esc(c.cut_type)})${c.is_rotation_cut ? ' [Rotación]' : ''}</option>`
                      )
                      .join('')}
                  </select>
                </label>`
              : ''
          }
          <button type="button" class="btn btn-sm" id="ia-f-reset">Limpiar filtros</button>
        </div>
      </div>`;
    },

    renderSavedCutViewer(cut) {
      const items = cut.items || [];
      return `<div class="card inv-saved-cut">
        <div class="row-between">
          <div>
            <strong>Corte guardado #${cut.id} · ${window.UI.esc(cut.cut_date)} (${window.UI.esc(cut.cut_type)})</strong>
            <div class="muted">Creado por ${window.UI.esc(cut.created_by || '')} el ${window.UI.esc(cut.created_at || '')}</div>
          </div>
          <button type="button" class="btn btn-xs" id="ia-close-saved-cut">Volver al corte en vivo</button>
        </div>
        ${cut.summary_text ? `<pre class="inv-summary-pre">${window.UI.esc(cut.summary_text)}</pre>` : ''}
        ${
          items.length
            ? `<div class="data-table-wrap">
                <table class="data-table">
                  <thead>
                    <tr>
                      <th>Producto</th>
                      <th>Tienda</th>
                      <th>Movimiento</th>
                      <th>Estado</th>
                      <th>Motivo</th>
                      <th>Seguimiento</th>
                    </tr>
                  </thead>
                  <tbody>
                    ${items
                      .slice(0, 120)
                      .map(
                        (it) => `<tr>
                          <td><strong>${window.UI.esc(it.product_name || '')}</strong><div class="prod-sku">${window.UI.esc(it.sku || '')}</div></td>
                          <td>${window.UI.esc(it.store_name || '—')}</td>
                          <td>${window.UI.esc(it.movement || '')}</td>
                          <td><span class="pill">${window.UI.esc(it.status)}</span></td>
                          <td>${window.UI.esc(it.status_reason || it.reason || '')}</td>
                          <td>
                            <div class="row-gap">
                              <button type="button" class="btn btn-xs js-cut-item-status" data-item-id="${it.id}" data-status="aceptada">Aceptada</button>
                              <button type="button" class="btn btn-xs js-cut-item-status" data-item-id="${it.id}" data-status="rechazada">Rechazada</button>
                              <button type="button" class="btn btn-xs js-cut-item-status" data-item-id="${it.id}" data-status="ejecutada">Ejecutada</button>
                            </div>
                          </td>
                        </tr>`
                      )
                      .join('')}
                  </tbody>
                </table>
              </div>`
            : '<div class="muted">Sin sugerencias registradas en este corte.</div>'
        }
      </div>`;
    },

    renderPeriodicSummary(summary, summaryText) {
      const secs = summary.sections || [];
      return `<div class="card">
        <div class="row-between">
          <h3 class="inv-section-title">Resumen periódico (${window.UI.esc(summary.cut_date || '')})</h3>
          <span class="pill">${window.UI.esc(summary.suggested_cut_type || 'manual')}</span>
        </div>
        <div class="inv-summary-grid">
          ${secs
            .map((s) => {
              let body = '';
              if (s.text) body = `<div>${window.UI.esc(s.text)}</div>`;
              else if (s.locations) {
                body = s.locations.map((l) => `${window.UI.esc(l.label)}: ${window.UI.money(l.cost_value)} (${window.UI.num(l.pieces, 0)} pzas)`).join(' · ');
              } else if (s.stores) {
                body = s.stores
                  .map((st) => `${window.UI.esc(st.store_name)}: ${st.slow_total} lentos, ${st.return_cedis} regresan a CEDIS, ${st.enter_from_cedis} entran`)
                  .join(' · ');
              } else if (s.levels) {
                body = s.levels.length
                  ? s.levels.map((lv) => `${lv.discount_pct}%: ${lv.count} (${window.UI.money(lv.cost_value)})`).join(' · ')
                  : 'Sin descuentos sugeridos.';
              } else if (s.limits) {
                body = `<ul class="inv-list">${s.limits.map((l) => `<li>${window.UI.esc(l)}</li>`).join('')}</ul>`;
              } else if (s.incoherent_orders_count !== undefined) {
                body = `${s.incoherent_orders_count} órdenes sin coherencia (${window.UI.money(s.incoherent_orders_cost)}) · ${s.price_review_count} con Revisar precio`;
              } else if (s.below_cost_count !== undefined) {
                body = `${s.below_cost_count} bajo costo · ${s.no_discount_count} en No descontar · ${s.price_review_count} con Revisar precio`;
              }
              return `<div class="inv-summary-item">
                <strong>${s.number}. ${window.UI.esc(s.title)}</strong>
                <div>${body}</div>
              </div>`;
            })
            .join('')}
        </div>
      </div>`;
    },

    renderBlockWhere(blk) {
      const locs = blk.locations || [];
      const out = blk.out_of_analysis || [];
      return `<details class="card inv-block" open>
        <summary class="inv-block-summary">
          <strong>1. Dónde está el inventario</strong>
          <span class="muted">${window.UI.money(blk.total_cost, 'costo')} · ${window.UI.num(blk.total_pieces, 0)} piezas · En CEDIS Revisión: ${window.UI.num(blk.in_cedis_revision_pieces || 0, 0)} pzas</span>
        </summary>
        <div class="inv-block-body">
          <div class="data-table-wrap">
            <table class="data-table">
              <thead><tr><th>Ubicación</th><th class="num">Piezas</th><th class="money">Valor a costo</th></tr></thead>
              <tbody>
                ${locs
                  .map(
                    (l) => `<tr><td>${window.UI.esc(l.label)}</td><td class="num">${window.UI.num(l.pieces, 0)}</td><td class="money">${window.UI.money(l.cost_value)}</td></tr>`
                  )
                  .join('')}
              </tbody>
            </table>
          </div>
          ${
            out.length
              ? `<details class="inv-subdetails">
                  <summary>Fuera del análisis (${out.length} productos · ${window.UI.money(blk.out_of_analysis_cost, 'costo')})</summary>
                  <div class="data-table-wrap">
                    <table class="data-table">
                      <thead><tr><th>Producto</th><th>Categoría</th><th class="num">Piezas</th><th class="money">Costo</th><th>Motivo</th></tr></thead>
                      <tbody>
                        ${out
                          .slice(0, 100)
                          .map(
                            (o) => `<tr>
                              <td>${window.UI.esc(o.name)}<div class="prod-sku">${window.UI.esc(o.sku)}</div></td>
                              <td>${window.UI.esc(o.category || '')}</td>
                              <td class="num">${window.UI.num(o.pieces, 2)}</td>
                              <td class="money">${window.UI.money(o.cost_value)}</td>
                              <td>${window.UI.esc(o.reason || '')}</td>
                            </tr>`
                          )
                          .join('')}
                      </tbody>
                    </table>
                  </div>
                </details>`
              : ''
          }
        </div>
      </details>`;
    },

    renderBlockSlow(blk) {
      const rows = blk.rows || [];
      return `<details class="card inv-block">
        <summary class="inv-block-summary">
          <strong>2. Lentos en tienda</strong>
          <span class="muted">${blk.count} combinaciones (${blk.count_150_plus} de 150+ días · ${blk.returns_to_cedis_count} regresan a CEDIS · ${window.UI.money(blk.cost_value, 'costo')})</span>
        </summary>
        <div class="inv-block-body">
          ${
            rows.length
              ? `<div class="data-table-wrap">
                  <table class="data-table">
                    <thead>
                      <tr>
                        <th>Producto</th>
                        <th>Tienda</th>
                        <th class="num">Piezas</th>
                        <th class="num">Días sin venta</th>
                        <th class="num">Venta 12m (tienda / red)</th>
                        <th>Decisión</th>
                        <th class="num">Descuento</th>
                        <th>Explicación</th>
                      </tr>
                    </thead>
                    <tbody>
                      ${rows
                        .slice(0, 200)
                        .map((r) => {
                          const mvCls = MOVEMENT_CLASS[r.movement_short] || 'pill';
                          return `<tr>
                            <td>${prodCell(r)}</td>
                            <td>${window.UI.esc(r.store_name)}</td>
                            <td class="num">${window.UI.num(r.pieces, 0)}</td>
                            <td class="num">${window.UI.esc(r.days_label)}</td>
                            <td class="num">${window.UI.num(r.own_sales_12m, 0)} / ${window.UI.num(r.network_sales_12m, 0)}</td>
                            <td><span class="pill ${mvCls}">${window.UI.esc(r.movement)}</span>${r.is_approximate_set ? '<div class="muted">Set aproximado</div>' : ''}</td>
                            <td class="num">${window.UI.pct(r.suggested_discount_pct)}</td>
                            <td>${window.UI.esc(r.movement_explanation)}</td>
                          </tr>`;
                        })
                        .join('')}
                    </tbody>
                  </table>
                </div>`
              : '<div class="muted">Sin lentos en tienda con los filtros actuales.</div>'
          }
        </div>
      </details>`;
    },

    renderBlockUnexhibited(blk) {
      const rows = blk.rows || [];
      return `<details class="card inv-block">
        <summary class="inv-block-summary">
          <strong>3. Almacén sin exhibir</strong>
          <span class="muted">${blk.count} productos · ${blk.pieces} pzas · ${window.UI.money(blk.cost_value, 'costo')} · Con pareja: ${blk.paired_count} (${window.UI.money(blk.paired_cost)})</span>
        </summary>
        <div class="inv-block-body">
          ${
            rows.length
              ? `<div class="data-table-wrap">
                  <table class="data-table">
                    <thead>
                      <tr>
                        <th>Producto</th>
                        <th>Grupo</th>
                        <th class="num">CEDIS</th>
                        <th class="money">Costo</th>
                        <th>Tienda ideal</th>
                        <th>Pareja</th>
                        <th>Estado</th>
                      </tr>
                    </thead>
                    <tbody>
                      ${rows
                        .slice(0, 200)
                        .map(
                          (u) => `<tr>
                            <td>${prodCell(u)}</td>
                            <td><span class="pill">${window.UI.esc(u.group)}</span></td>
                            <td class="num">${window.UI.num(u.cedis_pieces, 0)}</td>
                            <td class="money">${window.UI.money(u.cost_value)}</td>
                            <td><strong>${window.UI.esc(u.assigned_store_name || u.ideal_store_name || '—')}</strong><div class="muted">${window.UI.esc(u.ideal_reason || '')}</div></td>
                            <td>${u.paired_exit_name ? `${window.UI.esc(u.paired_exit_name)}<div class="prod-sku">${window.UI.esc(u.paired_exit_sku || '')}</div>` : '—'}</td>
                            <td><span class="pill ${u.pairing_status === 'Con pareja' ? 'pill-green' : ''}">${window.UI.esc(u.pairing_status)}</span></td>
                          </tr>`
                        )
                        .join('')}
                    </tbody>
                  </table>
                </div>`
              : '<div class="muted">Sin productos en almacén sin exhibir con los filtros actuales.</div>'
          }
        </div>
      </details>`;
    },

    renderBlockWinners(blk) {
      const rows = blk.rows || [];
      return `<details class="card inv-block">
        <summary class="inv-block-summary">
          <strong>4. Ganadores por tienda</strong>
          <span class="muted">Top ${blk.count} modelos de mueble</span>
        </summary>
        <div class="inv-block-body">
          ${
            rows.length
              ? `<div class="data-table-wrap">
                  <table class="data-table">
                    <thead>
                      <tr>
                        <th>#</th>
                        <th>Modelo</th>
                        <th>Categoría</th>
                        <th class="num">Venta 12m</th>
                        <th>Mejor tienda</th>
                        <th>Falta exhibir en</th>
                        <th>Lectura</th>
                      </tr>
                    </thead>
                    <tbody>
                      ${rows
                        .map(
                          (w) => `<tr>
                            <td class="num">${w.rank}</td>
                            <td>${prodCell(w)}</td>
                            <td>${window.UI.esc(w.broad_category)}</td>
                            <td class="num">${window.UI.num(w.sales_12m_total, 0)}</td>
                            <td>${window.UI.esc(w.best_store_name || '—')} (${window.UI.num(w.best_store_sales_12m, 0)})</td>
                            <td>${(w.missing_stores || []).length ? window.UI.esc(w.missing_stores.join(', ')) : 'Completo'}</td>
                            <td>${window.UI.esc(w.reading)}</td>
                          </tr>`
                        )
                        .join('')}
                    </tbody>
                  </table>
                </div>`
              : '<div class="muted">Sin ganadores para los filtros seleccionados.</div>'
          }
        </div>
      </details>`;
    },

    renderBlockOrders(blk, activeBets, perms) {
      const rows = blk.rows || [];
      return `<details class="card inv-block">
        <summary class="inv-block-summary">
          <strong>5. Órdenes sin coherencia</strong>
          <span class="muted">${blk.count} productos · ${blk.pieces} pzas por llegar · ${window.UI.money(blk.cost_value, 'costo')}</span>
        </summary>
        <div class="inv-block-body">
          ${
            rows.length
              ? `<div class="data-table-wrap">
                  <table class="data-table">
                    <thead>
                      <tr>
                        <th>Producto</th>
                        <th>Orden</th>
                        <th class="num">Stock</th>
                        <th class="num">Por llegar</th>
                        <th class="money">Costo por llegar</th>
                        <th class="num">Venta 12m</th>
                        <th class="num">Cobertura</th>
                        <th>Lectura</th>
                        <th>Acciones</th>
                      </tr>
                    </thead>
                    <tbody>
                      ${rows
                        .slice(0, 150)
                        .map(
                          (o) => `<tr>
                            <td>${prodCell(o)}</td>
                            <td>${window.UI.esc(o.primary_po_number || '—')}</td>
                            <td class="num">${window.UI.num(o.stock_qty, 0)}</td>
                            <td class="num">${window.UI.num(o.incoming_qty, 0)}</td>
                            <td class="money">${window.UI.money(o.incoming_cost)}</td>
                            <td class="num">${window.UI.num(o.sales_12m, 0)}</td>
                            <td class="num">${window.UI.months(o.coverage_months)}</td>
                            <td>${window.UI.esc(o.reading)}</td>
                            <td>
                              <div class="row-gap">
                                ${perms.can_po_action ? `<button type="button" class="btn btn-xs js-po-action" data-action="pausar" data-po-id="${o.primary_po_id || ''}" data-product-id="${o.product_id}" data-sku="${window.UI.esc(o.sku)}">Pausar</button>` : ''}
                                ${perms.can_po_action ? `<button type="button" class="btn btn-xs js-po-action" data-action="reducir" data-po-id="${o.primary_po_id || ''}" data-product-id="${o.product_id}" data-sku="${window.UI.esc(o.sku)}">Reducir</button>` : ''}
                                ${perms.can_cancel_po ? `<button type="button" class="btn btn-xs js-po-action" data-action="cancelar" data-po-id="${o.primary_po_id || ''}" data-product-id="${o.product_id}" data-sku="${window.UI.esc(o.sku)}">Cancelar</button>` : ''}
                                ${perms.can_po_bet ? `<button type="button" class="btn btn-xs js-po-bet" data-po-id="${o.primary_po_id || ''}" data-product-id="${o.product_id}" data-sku="${window.UI.esc(o.sku)}">Apuesta</button>` : ''}
                              </div>
                            </td>
                          </tr>`
                        )
                        .join('')}
                    </tbody>
                  </table>
                </div>`
              : '<div class="muted">Sin órdenes sin coherencia con los filtros actuales.</div>'
          }
          ${
            activeBets.length
              ? `<details class="inv-subdetails">
                  <summary>Órdenes marcadas como apuesta vigentes (${activeBets.length})</summary>
                  <div class="data-table-wrap">
                    <table class="data-table">
                      <thead><tr><th>Producto</th><th>Orden</th><th>Fecha revisión</th><th>Motivo</th><th>Autorizó</th></tr></thead>
                      <tbody>
                        ${activeBets
                          .map(
                            (b) => `<tr>
                              <td>${window.UI.esc(b.product_name || '')}<div class="prod-sku">${window.UI.esc(b.sku || '')}</div></td>
                              <td>${window.UI.esc(b.po_number || 'Producto completo')}</td>
                              <td>${window.UI.esc(b.review_date)}</td>
                              <td>${window.UI.esc(b.reason)}</td>
                              <td>${window.UI.esc(b.created_by)}</td>
                            </tr>`
                          )
                          .join('')}
                      </tbody>
                    </table>
                  </div>
                </details>`
              : ''
          }
        </div>
      </details>`;
    },

    renderBlockDiscounts(blk, perms) {
      const rows = blk.rows || [];
      const noDisc = blk.no_discount_rows || [];
      return `<details class="card inv-block">
        <summary class="inv-block-summary">
          <strong>6. Descuentos sugeridos</strong>
          <span class="muted">${blk.count} productos · ${window.UI.money(blk.cost_value, 'costo')} · Bajo costo: ${blk.below_cost_count} · No descontar: ${blk.no_discount_count}</span>
        </summary>
        <div class="inv-block-body">
          ${
            perms.can_convert_actions && rows.length
              ? `<div class="row-between" style="margin-bottom:10px;">
                  <span class="muted">Descuentos en múltiplos de 5 (10% a 60%).</span>
                  <button type="button" class="btn btn-sm btn-primary" id="ia-send-discount-batch">Agregar seleccionados a lote de descuentos</button>
                </div>`
              : ''
          }
          ${
            rows.length
              ? `<div class="data-table-wrap">
                  <table class="data-table">
                    <thead>
                      <tr>
                        ${perms.can_convert_actions ? '<th><input type="checkbox" id="ia-disc-check-all" aria-label="Seleccionar todos"></th>' : ''}
                        <th>Producto</th>
                        <th>Estatus</th>
                        <th class="num">Actual</th>
                        <th class="num">Sugerido</th>
                        <th class="money">Precio lista</th>
                        <th class="money">Precio final</th>
                        <th class="num">Margen</th>
                        <th>Regla</th>
                      </tr>
                    </thead>
                    <tbody>
                      ${rows
                        .slice(0, 200)
                        .map((r) => {
                          const rowCls = r.below_cost ? 'inv-row-danger' : '';
                          const checked = this.state.selectedDiscounts.has(String(r.product_id)) ? 'checked' : '';
                          return `<tr class="${rowCls}">
                            ${perms.can_convert_actions ? `<td><input type="checkbox" class="js-disc-chk" value="${r.product_id}" ${checked}></td>` : ''}
                            <td>${prodCell(r)}</td>
                            <td>${window.UI.esc(r.status)}</td>
                            <td class="num">${window.UI.pct(r.current_discount_pct)}</td>
                            <td class="num"><strong>${window.UI.pct(r.suggested_discount_pct)}</strong></td>
                            <td class="money">${window.UI.money(r.list_price)}</td>
                            <td class="money">${r.price_review_flag ? '<span class="pill pill-red">Revisar precio</span>' : window.UI.money(r.discounted_price)}</td>
                            <td class="num">${r.price_review_flag ? '—' : window.UI.pct(r.margin_after_pct, 1)}${r.below_cost ? ' <span class="pill pill-red">Bajo costo</span>' : ''}</td>
                            <td>${window.UI.esc(r.reason)}</td>
                          </tr>`;
                        })
                        .join('')}
                    </tbody>
                  </table>
                </div>`
              : '<div class="muted">Sin descuentos sugeridos con los filtros actuales.</div>'
          }
          ${
            noDisc.length
              ? `<details class="inv-subdetails">
                  <summary>No descontar (${noDisc.length} productos)</summary>
                  <div class="data-table-wrap">
                    <table class="data-table">
                      <thead><tr><th>Producto</th><th class="num">Venta 12m</th><th class="num">Cobertura</th><th>Motivo</th></tr></thead>
                      <tbody>
                        ${noDisc
                          .slice(0, 100)
                          .map(
                            (n) => `<tr>
                              <td>${prodCell(n)}</td>
                              <td class="num">${window.UI.num(n.sales_12m, 0)}</td>
                              <td class="num">${window.UI.months(n.coverage_months)}</td>
                              <td>${window.UI.esc(n.reason)}</td>
                            </tr>`
                          )
                          .join('')}
                      </tbody>
                    </table>
                  </div>
                </details>`
              : ''
          }
        </div>
      </details>`;
    },

    renderStoreUnifiedView(d, perms, isStoreMgr) {
      const stores = d.stores || [];
      const activeSid = String(this.state.activeStoreId || (stores[0] ? stores[0].id : ''));
      const rows = (d.store_views || {})[activeSid] || [];
      const activeStore = stores.find((s) => String(s.id) === activeSid);

      return `<div class="card">
        <div class="row-between">
          <h3 class="inv-section-title">Vista por tienda${activeStore ? ` — ${window.UI.esc(activeStore.name)}` : ''}</h3>
          <div class="row-gap">
            ${
              activeSid
                ? `<a class="btn btn-sm" href="${window.UI.esc(window.API.storeComunicadoUrl(activeSid, 'html'))}" target="_blank" rel="noopener">Etiquetas imprimibles</a>
                   <a class="btn btn-sm" href="${window.UI.esc(window.API.storeComunicadoUrl(activeSid, 'xlsx'))}">Descargar Excel</a>`
                : ''
            }
            ${
              perms.can_accept_store && rows.length
                ? `<button type="button" class="btn btn-sm btn-primary" id="ia-accept-store-moves" data-store-id="${window.UI.esc(activeSid)}">Aceptar movimientos de la tienda</button>`
                : ''
            }
          </div>
        </div>
        ${
          !isStoreMgr && stores.length > 1
            ? `<div class="row-gap inv-store-tabs">
                ${stores
                  .map((s) => {
                    const cnt = ((d.store_views || {})[String(s.id)] || []).length;
                    const cls = String(s.id) === activeSid ? 'btn-primary' : '';
                    return `<button type="button" class="btn btn-xs ${cls} js-store-tab" data-store-id="${s.id}">${window.UI.esc(s.name)} (${cnt})</button>`;
                  })
                  .join('')}
              </div>`
            : ''
        }
        ${
          rows.length
            ? `<div class="data-table-wrap">
                <table class="data-table">
                  <thead>
                    <tr>
                      <th>Producto</th>
                      <th>Movimiento</th>
                      <th class="num">Piezas</th>
                      <th class="num">Días sin venta</th>
                      <th class="num">Descuento</th>
                      <th class="money">Precio final</th>
                      <th>Ventas 12m por tienda</th>
                      <th>Explicación</th>
                      <th>Acción</th>
                    </tr>
                  </thead>
                  <tbody>
                    ${rows
                      .map((r, idx) => {
                        const mvCls = MOVEMENT_CLASS[r.movement] || 'pill';
                        const compHtml = (r.comparative_store_sales || [])
                          .map((c) => `${window.UI.esc(c.store_code)}: ${window.UI.num(c.sold_12m, 0)}`)
                          .join(' · ');
                        return `<tr>
                          <td>${prodCell(r)}</td>
                          <td><span class="pill ${mvCls}">${window.UI.esc(r.movement)}</span><div class="muted">${window.UI.esc(r.movement_detail || '')}</div></td>
                          <td class="num">${window.UI.num(r.pieces, 0)}</td>
                          <td class="num">${window.UI.esc(r.days_label || '—')}</td>
                          <td class="num">${window.UI.pct(r.suggested_discount_pct)}</td>
                          <td class="money">${r.price_review_flag ? '<span class="pill pill-red">Revisar precio</span>' : window.UI.money(r.discounted_price)}</td>
                          <td>${compHtml || '—'}</td>
                          <td>${window.UI.esc(r.movement_explanation || '')}</td>
                          <td>
                            ${
                              r.requires_return_inspection && perms.can_inspect_store
                                ? `<button type="button" class="btn btn-xs btn-primary js-inspect-store" data-store-id="${window.UI.esc(activeSid)}" data-row-idx="${idx}">Revisión de salida (2+ fotos)</button>`
                                : '—'
                            }
                          </td>
                        </tr>`;
                      })
                      .join('')}
                  </tbody>
                </table>
              </div>`
            : '<div class="muted">Sin movimientos sugeridos para esta tienda en el corte actual.</div>'
        }
      </div>`;
    },

    renderReturnsAndExchanges(d, perms, isStoreMgr) {
      const pending = d.pending_cedis_inspections || [];
      const exchanges = d.recent_exchanges || [];
      const retInd = d.return_indicators || null;

      return `<div class="card">
        <h3 class="inv-section-title">Regresos a CEDIS y traslados locales</h3>
        ${
          pending.length
            ? `<div class="stack-sm">
                <strong>Piezas en CEDIS Revisión pendientes de dictamen (${pending.length})</strong>
                <div class="data-table-wrap">
                  <table class="data-table">
                    <thead>
                      <tr>
                        <th>Producto</th>
                        <th>Tienda origen</th>
                        <th class="num">Piezas</th>
                        <th class="num">Días en piso</th>
                        <th>Fotos de salida</th>
                        <th>Revisó tienda</th>
                        <th>Dictamen CEDIS</th>
                      </tr>
                    </thead>
                    <tbody>
                      ${pending
                        .map(
                          (insp) => `<tr>
                            <td><strong>${window.UI.esc(insp.product_name)}</strong><div class="prod-sku">${window.UI.esc(insp.sku)}</div></td>
                            <td>${window.UI.esc(insp.store_name)}</td>
                            <td class="num">${window.UI.num(insp.qty, 0)}</td>
                            <td class="num">${window.UI.num(insp.floor_days_at_return, 0)}</td>
                            <td>
                              <div class="row-gap">
                                ${(insp.photos || [])
                                  .map((ph) => {
                                    const safeUrl = window.UI.safeImgUrl(ph.url);
                                    return safeUrl
                                      ? `<a href="${window.UI.esc(safeUrl)}" target="_blank" rel="noopener"><img src="${window.UI.esc(safeUrl)}" alt="${window.UI.esc(ph.filename)}" class="inv-thumb" width="44" height="44"></a>`
                                      : '';
                                  })
                                  .join('')}
                              </div>
                            </td>
                            <td>${window.UI.esc(insp.inspected_by)}</td>
                            <td>
                              ${
                                perms.can_inspect_cedis
                                  ? `<button type="button" class="btn btn-xs btn-primary js-inspect-cedis" data-insp-id="${insp.id}">Dictaminar recepción</button>`
                                  : '<span class="pill pill-amber">Pendiente Almacén</span>'
                              }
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
        ${
          !isStoreMgr && retInd && retInd.inspection_history && retInd.inspection_history.length
            ? `<details class="inv-subdetails">
                <summary>Indicadores de regreso a CEDIS por tienda</summary>
                <div class="data-table-wrap">
                  <table class="data-table">
                    <thead><tr><th>Tienda</th><th class="num">Dictaminadas</th><th class="num">Buen estado</th><th class="num">% buen estado</th><th class="num">Vendidas en 60d</th></tr></thead>
                    <tbody>
                      ${retInd.inspection_history
                        .map(
                          (h) => `<tr>
                            <td>${window.UI.esc(h.store_name)}</td>
                            <td class="num">${window.UI.num(h.total_inspected, 0)}</td>
                            <td class="num">${window.UI.num(h.good_count, 0)}</td>
                            <td class="num">${h.good_pct !== null ? window.UI.pct(h.good_pct, 1) : '—'}</td>
                            <td class="num">${window.UI.num(h.sold_60d_after, 0)}</td>
                          </tr>`
                        )
                        .join('')}
                    </tbody>
                  </table>
                </div>
              </details>`
            : ''
        }
        ${
          exchanges.length
            ? `<details class="inv-subdetails" open>
                <summary>Solicitudes de movimiento locales (${exchanges.length})</summary>
                <div class="data-table-wrap">
                  <table class="data-table">
                    <thead><tr><th>#</th><th>Tienda</th><th>Fecha</th><th>Estado</th><th class="num">Líneas</th><th>Acción local</th></tr></thead>
                    <tbody>
                      ${exchanges
                        .map(
                          (ex) => `<tr>
                            <td class="num">#${ex.id}</td>
                            <td>${window.UI.esc(ex.store_name)}</td>
                            <td>${window.UI.esc(ex.cut_date)}</td>
                            <td><span class="pill">${window.UI.esc(ex.status)}</span></td>
                            <td class="num">${(ex.lines || []).length}</td>
                            <td>
                              ${
                                ex.status !== 'realizada' && (perms.can_convert_actions || perms.can_inspect_cedis)
                                  ? `<button type="button" class="btn btn-xs js-complete-exchange" data-req-id="${ex.id}">Confirmar ejecución local</button>`
                                  : '—'
                              }
                            </td>
                          </tr>`
                        )
                        .join('')}
                    </tbody>
                  </table>
                </div>
              </details>`
            : ''
        }
      </div>`;
    },

    bindEvents(container) {
      // Abrir ficha completa de producto
      container.querySelectorAll('.js-open-product').forEach((btn) => {
        btn.addEventListener('click', () => {
          const pid = btn.getAttribute('data-product-id');
          if (pid) window.App.openProductDrawer(pid, []);
        });
      });

      // Filtros globales
      const fStore = container.querySelector('#ia-f-store');
      if (fStore) {
        fStore.addEventListener('change', () => {
          this.state.filters.store_id = fStore.value;
          if (fStore.value) this.state.activeStoreId = fStore.value;
          this.loadAndDraw();
        });
      }
      const fCat = container.querySelector('#ia-f-cat');
      if (fCat) {
        fCat.addEventListener('change', () => {
          this.state.filters.category = fCat.value;
          this.loadAndDraw();
        });
      }
      const fSup = container.querySelector('#ia-f-sup');
      if (fSup) {
        fSup.addEventListener('change', () => {
          this.state.filters.supplier_id = fSup.value;
          this.loadAndDraw();
        });
      }
      const fReset = container.querySelector('#ia-f-reset');
      if (fReset) {
        fReset.addEventListener('click', () => {
          this.state.filters = { store_id: '', category: '', supplier_id: '', rotation_cut: false };
          this.state.viewingCut = null;
          this.loadAndDraw();
        });
      }

      // Selector de cortes guardados
      const cutSel = container.querySelector('#ia-saved-cut-sel');
      if (cutSel) {
        cutSel.addEventListener('change', async () => {
          const cid = cutSel.value;
          if (!cid) {
            this.state.viewingCut = null;
            this.draw();
            return;
          }
          try {
            this.state.viewingCut = await window.API.getInventoryAnalysisCut(cid);
            this.draw();
          } catch (err) {
            window.App.toast(err.message || 'No se pudo cargar el corte.', 'error');
          }
        });
      }
      const closeCutBtn = container.querySelector('#ia-close-saved-cut');
      if (closeCutBtn) {
        closeCutBtn.addEventListener('click', () => {
          this.state.viewingCut = null;
          this.draw();
        });
      }

      // Seguimiento de ítems en corte guardado
      container.querySelectorAll('.js-cut-item-status').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const itemId = btn.getAttribute('data-item-id');
          const status = btn.getAttribute('data-status');
          let reason = '';
          if (status === 'rechazada') {
            reason = window.prompt('Motivo obligatorio del rechazo:') || '';
            if (!reason.trim()) return;
          }
          try {
            await window.API.updateInventoryCutItemStatus(itemId, { status, reason });
            window.App.toast(`Sugerencia marcada como ${status}.`, 'success');
            if (this.state.viewingCut) {
              this.state.viewingCut = await window.API.getInventoryAnalysisCut(this.state.viewingCut.id);
              this.draw();
            }
          } catch (err) {
            window.App.toast(err.message || 'Error al actualizar estado.', 'error');
          }
        });
      });

      // Vista previa de parámetros
      const discPrev = container.querySelector('#ia-discard-preview');
      if (discPrev) {
        discPrev.addEventListener('click', () => {
          this.state.previewOverrides = null;
          this.loadAndDraw();
        });
      }
      const confPrev = container.querySelector('#ia-confirm-preview');
      if (confPrev) {
        confPrev.addEventListener('click', () => this.confirmPreviewParams());
      }

      // Tabs de tienda
      container.querySelectorAll('.js-store-tab').forEach((btn) => {
        btn.addEventListener('click', () => {
          this.state.activeStoreId = btn.getAttribute('data-store-id');
          this.draw();
        });
      });

      // Aceptar movimientos de la tienda
      const accBtn = container.querySelector('#ia-accept-store-moves');
      if (accBtn) {
        accBtn.addEventListener('click', () => this.onAcceptStoreMovements(accBtn.getAttribute('data-store-id')));
      }

      // Revisión de salida en tienda (Sec. 14 Momento 1)
      container.querySelectorAll('.js-inspect-store').forEach((btn) => {
        btn.addEventListener('click', () => {
          const sid = btn.getAttribute('data-store-id');
          const idx = Number(btn.getAttribute('data-row-idx'));
          const row = ((this.state.data.store_views || {})[sid] || [])[idx];
          if (row) this.openStoreInspectionModal(sid, row);
        });
      });

      // Dictamen recepción CEDIS (Sec. 14 Momento 2)
      container.querySelectorAll('.js-inspect-cedis').forEach((btn) => {
        btn.addEventListener('click', () => {
          const inspId = Number(btn.getAttribute('data-insp-id'));
          const insp = (this.state.data.pending_cedis_inspections || []).find((x) => Number(x.id) === inspId);
          if (insp) this.openCedisInspectionModal(insp);
        });
      });

      // Completar intercambio local
      container.querySelectorAll('.js-complete-exchange').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const reqId = btn.getAttribute('data-req-id');
          try {
            await window.API.completeLocalExchange(reqId);
            window.App.toast('Movimiento ejecutado localmente.', 'success');
            await this.loadAndDraw();
          } catch (err) {
            window.App.toast(err.message || 'No se pudo completar el movimiento.', 'error');
          }
        });
      });

      // Acciones sobre órdenes sin coherencia
      container.querySelectorAll('.js-po-action').forEach((btn) => {
        btn.addEventListener('click', () => {
          this.onPoAction({
            action: btn.getAttribute('data-action'),
            po_id: btn.getAttribute('data-po-id') || null,
            product_id: btn.getAttribute('data-product-id'),
            sku: btn.getAttribute('data-sku'),
          });
        });
      });
      container.querySelectorAll('.js-po-bet').forEach((btn) => {
        btn.addEventListener('click', () => {
          this.openPoBetModal({
            po_id: btn.getAttribute('data-po-id') || null,
            product_id: btn.getAttribute('data-product-id'),
            sku: btn.getAttribute('data-sku'),
          });
        });
      });

      // Checkboxes de descuentos y lote
      const chkAll = container.querySelector('#ia-disc-check-all');
      if (chkAll) {
        chkAll.addEventListener('change', () => {
          const boxes = container.querySelectorAll('.js-disc-chk');
          boxes.forEach((b) => {
            b.checked = chkAll.checked;
            if (chkAll.checked) this.state.selectedDiscounts.add(b.value);
            else this.state.selectedDiscounts.delete(b.value);
          });
        });
      }
      container.querySelectorAll('.js-disc-chk').forEach((b) => {
        b.addEventListener('change', () => {
          if (b.checked) this.state.selectedDiscounts.add(b.value);
          else this.state.selectedDiscounts.delete(b.value);
        });
      });
      const sendDisc = container.querySelector('#ia-send-discount-batch');
      if (sendDisc) {
        sendDisc.addEventListener('click', () => this.onSendDiscountBatch());
      }
    },

    async onSaveCut() {
      try {
        let auth = { password: '', reason: '' };
        if (this.state.filters.rotation_cut) {
          auth = await window.App.promptProtectedAction({
            title: 'Guardar corte de rotación sin piso de margen',
            summaryHtml: 'Este corte ignora el piso de margen en artículos Maestra y queda guardado como inmutable en bitácora.',
            confirmLabel: 'Guardar corte',
            danger: true,
          });
          if (!auth) return;
        }
        const res = await window.API.createInventoryAnalysisCut({
          cut_type: 'manual',
          is_rotation_cut: this.state.filters.rotation_cut,
          password: auth.password,
          reason: auth.reason,
        });
        window.App.toast(`Corte #${res.cut.cut_id} guardado (${res.cut.items_saved} movimientos).`, 'success');
        await this.loadAndDraw();
      } catch (err) {
        window.App.toast(err.message || 'No se pudo guardar el corte.', 'error');
      }
    },

    async onToggleRotationCut() {
      this.state.filters.rotation_cut = !this.state.filters.rotation_cut;
      await this.loadAndDraw();
    },

    async onMigrateDiscounts5() {
      const auth = await window.App.promptProtectedAction({
        title: 'Migrar descuentos vigentes a múltiplos de 5',
        summaryHtml: 'Redondea al múltiplo de 5 más cercano (tope 60%) todos los descuentos actuales que no estén en múltiplos de 5 y guarda el reporte.',
        confirmLabel: 'Ejecutar migración',
      });
      if (!auth) return;
      try {
        const rep = await window.API.migrateDiscountsTo5(auth);
        window.App.toast(`Migración completada: ${rep.migrated_count} productos ajustados.`, 'success');
        await this.loadAndDraw();
      } catch (err) {
        window.App.toast(err.message || 'Error en la migración.', 'error');
      }
    },

    openParamsModal() {
      const d = this.state.data;
      if (!d || !d.params) return;
      const p = Object.assign({}, d.params, this.state.previewOverrides || {});
      const whMap = Object.assign({}, p.store_warehouse_reliable_by_store || {});
      const stores = d.stores || [];

      const fields = [
        ['inv_analysis_slow_vigilar_days', 'Días lento en tienda (Vigilar)'],
        ['inv_analysis_slow_remate_days', 'Días lento en tienda (Remate)'],
        ['inv_analysis_slow_200_days', 'Días lento en tienda (Remate 50%)'],
        ['inv_analysis_new_store_days', 'Días tienda nueva sin lentos'],
        ['inv_analysis_move_min_sales_12m', 'Mín. ventas 12m para mover entre tiendas'],
        ['inv_analysis_return_cedis_min_sales_12m', 'Mín. ventas 12m red para regresar a CEDIS'],
        ['inv_analysis_incoherent_po_cov_months', 'Cobertura máxima coherente de orden (meses)'],
        ['inv_analysis_no_discount_min_sales_12m', 'No descontar: ventas mínimas 12m'],
        ['inv_analysis_no_discount_max_cov_months', 'No descontar: cobertura máxima (meses)'],
        ['inv_analysis_min_price_cost_ratio', 'Relación mínima precio/costo (Revisar precio)'],
        ['inv_analysis_max_discount_pct', 'Tope máximo de descuento (%)'],
      ];

      window.App.openModal({
        title: 'Parámetros de Análisis de inventario',
        wide: true,
        bodyHtml: `
          <div class="stack-sm">
            <strong>Bodega de tienda confiable (por tienda)</strong>
            <div class="row-gap">
              ${stores
                .map(
                  (s) => `<label class="inv-check-pill">
                    <input type="checkbox" class="js-param-wh" data-store-code="${window.UI.esc(s.code)}" ${whMap[s.code] ? 'checked' : ''}>
                    <span>${window.UI.esc(s.name)} (${window.UI.esc(s.code)})</span>
                  </label>`
                )
                .join('')}
            </div>
            <div class="inv-param-grid">
              ${fields
                .map(
                  ([key, label]) => `<div class="field-group">
                    <label for="iap-${key}">${window.UI.esc(label)}</label>
                    <input type="number" step="any" id="iap-${key}" data-param-key="${key}" value="${window.UI.esc(p[key] !== undefined ? p[key] : '')}">
                  </div>`
                )
                .join('')}
            </div>
          </div>
        `,
        footerHtml: `
          <button type="button" class="btn" id="iap-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="iap-preview">Previsualizar en vivo</button>
        `,
        onBind: (dialog) => {
          dialog.querySelector('#iap-cancel').addEventListener('click', () => window.App.closeModal());
          dialog.querySelector('#iap-preview').addEventListener('click', async () => {
            const nextWh = {};
            dialog.querySelectorAll('.js-param-wh').forEach((chk) => {
              nextWh[chk.getAttribute('data-store-code')] = chk.checked;
            });
            const overrides = { store_warehouse_reliable_by_store: nextWh };
            dialog.querySelectorAll('[data-param-key]').forEach((inp) => {
              const k = inp.getAttribute('data-param-key');
              if (inp.value !== '') overrides[k] = Number(inp.value);
            });
            this.state.previewOverrides = overrides;
            window.App.closeModal();
            await this.loadAndDraw();
          });
        },
      });
    },

    async confirmPreviewParams() {
      if (!this.state.previewOverrides) return;
      const auth = await window.App.promptProtectedAction({
        title: 'Confirmar parámetros de Análisis de inventario',
        summaryHtml: 'Los cambios quedarán guardados en el sistema y registrados en la bitácora.',
        confirmLabel: 'Confirmar parámetros',
      });
      if (!auth) return;
      try {
        await window.API.confirmInventoryAnalysisParams({
          param_overrides: this.state.previewOverrides,
          password: auth.password,
          reason: auth.reason,
        });
        this.state.previewOverrides = null;
        window.App.toast('Parámetros confirmados y aplicados.', 'success');
        await this.loadAndDraw();
      } catch (err) {
        window.App.toast(err.message || 'No se pudieron guardar los parámetros.', 'error');
      }
    },

    async onAcceptStoreMovements(storeId) {
      const rows = ((this.state.data && this.state.data.store_views) || {})[String(storeId)] || [];
      if (!rows.length) return;
      try {
        const res = await window.API.acceptStoreMovements({
          store_id: Number(storeId),
          items: rows,
        });
        window.App.toast(`Solicitud local #${res.exchange_request_id} creada (${res.lines_count} movimientos).`, 'success');
        await this.loadAndDraw();
      } catch (err) {
        window.App.toast(err.message || 'No se pudo aceptar los movimientos.', 'error');
      }
    },

    async onSendDiscountBatch() {
      const rows = ((this.state.data && this.state.data.blocks && this.state.data.blocks.suggested_discounts) || {}).rows || [];
      const selected = rows.filter((r) => this.state.selectedDiscounts.has(String(r.product_id)));
      if (!selected.length) {
        window.App.toast('Selecciona al menos un producto de la tabla de descuentos.', 'error');
        return;
      }
      let auth = { password: '', reason: 'Lote de descuentos desde Análisis de inventario' };
      if (this.state.filters.rotation_cut) {
        auth = await window.App.promptProtectedAction({
          title: 'Autorizar lote de descuentos (corte de rotación)',
          summaryHtml: `Se crearán ${selected.length} líneas de descuento local sin piso de margen en Maestra.`,
          confirmLabel: 'Crear lote',
          danger: true,
        });
        if (!auth) return;
      }
      try {
        const res = await window.API.addAnalysisDiscountBatch({
          items: selected,
          is_rotation_cut: this.state.filters.rotation_cut,
          password: auth.password,
          reason: auth.reason,
        });
        this.state.selectedDiscounts.clear();
        window.App.toast(`Lote local #${res.batch_id} programado (${res.lines_count} productos).`, 'success');
        await this.loadAndDraw();
      } catch (err) {
        window.App.toast(err.message || 'No se pudo crear el lote de descuentos.', 'error');
      }
    },

    async onPoAction({ action, po_id, product_id, sku }) {
      try {
        let payload;
        if (action === 'cancelar') {
          const auth = await window.App.promptProtectedAction({
            title: `Solicitar cancelación de orden (${sku})`,
            summaryHtml: 'Se agregará nota a la orden y tarea para Compras. La orden no se modifica sola.',
            confirmLabel: 'Registrar cancelación',
            danger: true,
          });
          if (!auth) return;
          payload = { action, po_id, product_id, password: auth.password, reason: auth.reason };
        } else {
          const note = window.prompt(`Motivo para ${action} la orden de ${sku}:`);
          if (!note || !note.trim()) return;
          payload = { action, po_id, product_id, reason: note.trim() };
        }
        const res = await window.API.recordAnalysisPoAction(payload);
        window.App.toast(`Tarea #${res.task_id} registrada para Compras (la orden no se modifica sola).`, 'success');
        await this.loadAndDraw();
      } catch (err) {
        window.App.toast(err.message || 'No se pudo registrar la acción.', 'error');
      }
    },

    openPoBetModal({ po_id, product_id, sku }) {
      window.App.openModal({
        title: `Marcar orden como apuesta (${sku})`,
        bodyHtml: `
          <div class="field-group">
            <label for="bet-review-date">Fecha de revisión (AAAA-MM-DD)</label>
            <input type="date" id="bet-review-date" required>
          </div>
          <div class="muted">A continuación se solicitará contraseña personal de Dirección y motivo obligatorio.</div>
        `,
        footerHtml: `
          <button type="button" class="btn" id="bet-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="bet-next">Continuar</button>
        `,
        onBind: (dialog) => {
          dialog.querySelector('#bet-cancel').addEventListener('click', () => window.App.closeModal());
          dialog.querySelector('#bet-next').addEventListener('click', async () => {
            const reviewDate = (dialog.querySelector('#bet-review-date').value || '').trim();
            if (!reviewDate) {
              window.App.toast('Selecciona la fecha de revisión.', 'error');
              return;
            }
            const auth = await window.App.promptProtectedAction({
              title: `Autorizar apuesta (${sku})`,
              summaryHtml: `Fecha de revisión: <strong>${window.UI.esc(reviewDate)}</strong>. Las piezas siguen sumando a cobertura pero salen de Órdenes sin coherencia hasta esa fecha.`,
              confirmLabel: 'Guardar apuesta',
            });
            if (!auth) return;
            try {
              await window.API.markAnalysisPoBet({
                po_id,
                product_id,
                review_date: reviewDate,
                password: auth.password,
                reason: auth.reason,
              });
              window.App.toast('Orden marcada como apuesta.', 'success');
              await this.loadAndDraw();
            } catch (err) {
              window.App.toast(err.message || 'No se pudo marcar como apuesta.', 'error');
            }
          });
        },
      });
    },

    openStoreInspectionModal(storeId, row) {
      const schema = (this.state.data && this.state.data.checklist_schema) || [];
      window.App.openModal({
        title: `Revisión de salida a CEDIS — ${row.name}`,
        wide: true,
        bodyHtml: `
          <div class="stack-sm">
            <div class="muted">Clave: ${window.UI.esc(row.sku)} · Piezas: ${window.UI.num(row.pieces, 0)} · Al confirmar se mueve localmente a CEDIS Revisión (no vendible).</div>
            <div class="inv-param-grid">
              ${schema
                .map(
                  (f) => `<div class="field-group">
                    <label for="chk-${f.key}">${window.UI.esc(f.label)}</label>
                    <select id="chk-${f.key}" data-chk-key="${f.key}">
                      <option value="OK">Buen estado</option>
                      <option value="Detalle menor">Detalle menor</option>
                      <option value="Daño">Daño / faltante</option>
                    </select>
                  </div>`
                )
                .join('')}
            </div>
            <div class="field-group">
              <label for="insp-photos">Fotos obligatorias (mínimo 2 fotos)</label>
              <input type="file" id="insp-photos" accept="image/*" multiple required>
            </div>
            <div class="field-group">
              <label for="insp-notes">Observaciones</label>
              <input type="text" id="insp-notes" maxlength="240">
            </div>
            <div id="insp-error" class="form-error hidden"></div>
          </div>
        `,
        footerHtml: `
          <button type="button" class="btn" id="insp-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="insp-submit">Enviar a CEDIS Revisión</button>
        `,
        onBind: (dialog) => {
          dialog.querySelector('#insp-cancel').addEventListener('click', () => window.App.closeModal());
          dialog.querySelector('#insp-submit').addEventListener('click', async () => {
            const files = dialog.querySelector('#insp-photos').files;
            const errEl = dialog.querySelector('#insp-error');
            if (!files || files.length < 2) {
              errEl.textContent = 'Adjunta al menos 2 fotos obligatorias antes de enviar a CEDIS.';
              errEl.classList.remove('hidden');
              return;
            }
            const checklist = {};
            dialog.querySelectorAll('[data-chk-key]').forEach((sel) => {
              checklist[sel.getAttribute('data-chk-key')] = sel.value;
            });
            const fd = new FormData();
            fd.append(
              'payload',
              JSON.stringify({
                product_id: row.product_id,
                origin_store_id: Number(storeId),
                qty: row.pieces || 1,
                floor_days_at_return: row.days_no_sale || 0,
                checklist,
                notes: (dialog.querySelector('#insp-notes').value || '').trim(),
              })
            );
            for (let i = 0; i < files.length; i += 1) {
              fd.append('photos', files[i]);
            }
            try {
              await window.API.inspectReturnStore(fd);
              window.App.closeModal();
              window.App.toast('Pieza enviada a CEDIS Revisión con fotos registradas.', 'success');
              await this.loadAndDraw();
            } catch (err) {
              errEl.textContent = err.message || 'No se pudo registrar la revisión.';
              errEl.classList.remove('hidden');
            }
          });
        },
      });
    },

    openCedisInspectionModal(insp) {
      window.App.openModal({
        title: `Dictamen de recepción CEDIS — ${insp.product_name}`,
        wide: true,
        bodyHtml: `
          <div class="stack-sm">
            <div class="muted">Tienda origen: ${window.UI.esc(insp.store_name)} · Piezas: ${window.UI.num(insp.qty, 0)} · Días en piso: ${window.UI.num(insp.floor_days_at_return, 0)}</div>
            <div class="row-gap">
              ${(insp.photos || [])
                .map((ph) => {
                  const safeUrl = window.UI.safeImgUrl(ph.url);
                  return safeUrl
                    ? `<a href="${window.UI.esc(safeUrl)}" target="_blank" rel="noopener"><img src="${window.UI.esc(safeUrl)}" alt="" class="inv-thumb-lg" width="96" height="96"></a>`
                    : '';
                })
                .join('')}
            </div>
            <div class="field-group">
              <label for="cedis-match">¿Coincide con lo declarado por tienda?</label>
              <select id="cedis-match">
                <option value="1">Sí, coincide</option>
                <option value="0">No coincide</option>
              </select>
            </div>
            <div class="field-group">
              <label for="cedis-verdict">Dictamen de recepción</label>
              <select id="cedis-verdict">
                <option value="buen_estado">Buen estado → pasa a CEDIS vendible (marca "estuvo en exhibición")</option>
                <option value="detalle_reparable">Detalle reparable → pasa a Reparaciones</option>
                <option value="no_apta">No apta → pasa a Outlet / liquidación</option>
              </select>
            </div>
            <div class="field-group">
              <label for="cedis-notes">Notas de almacén</label>
              <input type="text" id="cedis-notes" maxlength="240">
            </div>
          </div>
        `,
        footerHtml: `
          <button type="button" class="btn" id="cedis-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="cedis-save">Confirmar dictamen</button>
        `,
        onBind: (dialog) => {
          dialog.querySelector('#cedis-cancel').addEventListener('click', () => window.App.closeModal());
          dialog.querySelector('#cedis-save').addEventListener('click', async () => {
            try {
              await window.API.inspectReturnCedis({
                store_inspection_id: insp.id,
                matches_store_declaration: dialog.querySelector('#cedis-match').value === '1',
                verdict: dialog.querySelector('#cedis-verdict').value,
                notes: (dialog.querySelector('#cedis-notes').value || '').trim(),
              });
              window.App.closeModal();
              window.App.toast('Dictamen registrado y existencia actualizada localmente.', 'success');
              await this.loadAndDraw();
            } catch (err) {
              window.App.toast(err.message || 'No se pudo registrar el dictamen.', 'error');
            }
          });
        },
      });
    },

    async openDoc5SummaryModal() {
      const esc = window.UI.esc;
      const isStoreMgr = this.state.data && this.state.data.role_view === 'gerente_tienda';
      let res;
      try {
        res = await window.API.getDoc5Summary(
          { store_id: this.state.filters.store_id || undefined },
          'doc5_summary'
        );
      } catch (err) {
        if (window.API.isAbortError(err)) return;
        window.App.toast(err.message || 'No se pudo cargar el resumen DOC 5.', 'error');
        return;
      }

      const prot = res.protected_display || {};
      const protSum = prot.summary || {};
      const bedsMap = prot.beds_by_store_size || {};
      const kitBoard = res.bed_kit_board || [];
      const kitTransfers = res.kit_transfer_suggestions || [];
      const dispProt = res.display_protected || [];

      const disc = res.doc5_discounts || {};
      const discSum = disc.summary || {};
      const discRows = disc.discounts_by_product || [];
      const topExcess = disc.top_with_excess || [];
      const newEval = disc.new_in_evaluation || [];

      const red = res.doc5_redistribution || {};
      const redSum = red.summary || {};
      const slowByStore = red.slow_by_store || {};
      const unexRows = red.unexhibited_warehouse || [];
      const pairsRows = red.enter_exit_pairs || [];
      const incOrders = red.incoherent_orders || [];

      const qval = res.quarterly_threshold_validation || {};
      const stores = res.stores || [];
      const canSeeFinancials = !isStoreMgr && discSum.below_cost_count !== undefined;

      const renderKitTab = () => {
        const bedRows = stores
          .map((s) => {
            const bm = bedsMap[String(s.id)] || {};
            return `<tr>
              <td><strong>${esc(s.name)}</strong></td>
              <td class="num">${window.UI.num(bm.king || 0, 0)}</td>
              <td class="num">${window.UI.num(bm.queen_matrimonial || 0, 0)}</td>
              <td class="num">${window.UI.num(bm.individual || 0, 0)}</td>
            </tr>`;
          })
          .join('');

        return `<div class="stack-md">
          <div class="kv-grid">
            <div class="kv-item"><div class="kv-label">Camas exhibidas</div><div class="kv-value num">${window.UI.num(protSum.total_beds_exhibited ?? 0, 0)}</div></div>
            <div class="kv-item"><div class="kv-label">Piezas protegidas</div><div class="kv-value num">${window.UI.num(protSum.protected_pieces_total ?? 0, 0)}</div></div>
            <div class="kv-item"><div class="kv-label">Faltantes kit</div><div class="kv-value num">${window.UI.num(protSum.kit_shortage_total ?? 0, 0)}</div></div>
            <div class="kv-item"><div class="kv-label">Desde CEDIS</div><div class="kv-value num">${window.UI.num(protSum.kit_from_cedis_count ?? 0, 0)}</div></div>
            <div class="kv-item"><div class="kv-label">Traslados entre tiendas</div><div class="kv-value num">${window.UI.num(protSum.kit_transfers_count ?? 0, 0)}</div></div>
            <div class="kv-item"><div class="kv-label">Compras sugeridas</div><div class="kv-value num">${window.UI.num(protSum.kit_buy_count ?? 0, 0)}</div></div>
          </div>
          ${stores.length ? `<div class="data-table-wrap"><table class="data-table">
            <thead><tr><th>Tienda (camas exhibidas)</th><th class="num">King</th><th class="num">Queen / Mat.</th><th class="num">Individual</th></tr></thead>
            <tbody>${bedRows}</tbody>
          </table></div>` : ''}
          ${
            kitBoard.length
              ? `<div class="data-table-wrap"><table class="data-table">
                  <thead><tr><th>Tienda</th><th>Componente</th><th>Medida</th><th class="num">Camas</th><th class="num">Req.</th><th class="num">Cubierto</th><th class="num">Faltante</th><th class="num">Excedente</th><th class="num">CEDIS</th></tr></thead>
                  <tbody>${kitBoard
                    .filter((b) => (b.required_qty || 0) > 0 || (b.surplus_in_store_qty || 0) > 0)
                    .map(
                      (b) => `<tr class="${(b.shortage_qty || 0) > 0 ? 'inv-row-danger' : ''}">
                        <td>${esc(b.store_name)}</td>
                        <td>${esc(b.kit_component_label || b.kit_component)}</td>
                        <td>${esc(b.kit_size_label || b.kit_size)}</td>
                        <td class="num">${window.UI.num(b.beds_exhibited, 0)}</td>
                        <td class="num">${window.UI.num(b.required_qty, 0)}</td>
                        <td class="num">${window.UI.num(b.covered_qty, 0)}</td>
                        <td class="num">${window.UI.num(b.shortage_qty, 0)}</td>
                        <td class="num">${window.UI.num(b.surplus_in_store_qty, 0)}</td>
                        <td class="num">${window.UI.num(b.cedis_available_qty, 0)}</td>
                      </tr>`
                    )
                    .join('')}</tbody>
                </table></div>`
              : '<div class="muted">Sin registros en tablero de kit de camas.</div>'
          }
          ${
            kitTransfers.length
              ? `<div class="data-table-wrap"><table class="data-table">
                  <thead><tr><th>Acción</th><th>SKU / Producto</th><th>Origen</th><th>Destino</th><th class="num">Piezas</th><th>Motivo</th></tr></thead>
                  <tbody>${kitTransfers
                    .map(
                      (t) => `<tr>
                        <td><span class="pill ${t.action === 'comprar' ? 'pill-amber' : 'pill-green'}">${esc(t.action)}</span></td>
                        <td><strong>${esc(t.sku || '—')}</strong> · ${esc(t.name || '')}</td>
                        <td>${esc(t.from_location || '—')}</td>
                        <td>${esc(t.to_store_name || '—')}</td>
                        <td class="num">${window.UI.num(t.qty, 0)}</td>
                        <td>${esc(t.reason || '')}</td>
                      </tr>`
                    )
                    .join('')}</tbody>
                </table></div>`
              : ''
          }
          ${
            dispProt.length
              ? `<div class="data-table-wrap"><table class="data-table">
                  <thead><tr><th>SKU / Producto</th><th>Tienda</th><th>Tipo</th><th class="num">Piso</th><th class="num">Protegidas</th><th class="num">Libres</th><th>Motivo</th></tr></thead>
                  <tbody>${dispProt
                    .map(
                      (dp) => `<tr>
                        <td><strong>${esc(dp.sku)}</strong> · ${esc(dp.name)}</td>
                        <td>${esc(dp.store_name)}</td>
                        <td><span class="pill pill-accent">${esc(dp.protected_type)}</span></td>
                        <td class="num">${window.UI.num(dp.total_store_qty, 0)}</td>
                        <td class="num">${window.UI.num(dp.protected_qty, 0)}</td>
                        <td class="num">${window.UI.num(dp.unprotected_store_qty, 0)}</td>
                        <td>${esc(dp.reason || '')}</td>
                      </tr>`
                    )
                    .join('')}</tbody>
                </table></div>`
              : ''
          }
        </div>`;
      };

      const renderDiscountsTab = () => `<div class="stack-md">
        <div class="kv-grid">
          <div class="kv-item"><div class="kv-label">Evaluados</div><div class="kv-value num">${window.UI.num(discSum.total_evaluated ?? 0, 0)}</div></div>
          <div class="kv-item"><div class="kv-label">Con descuento</div><div class="kv-value num">${window.UI.num(discSum.with_discount_count ?? 0, 0)}</div></div>
          ${canSeeFinancials ? `<div class="kv-item"><div class="kv-label">Bajo costo (sin piso margen)</div><div class="kv-value num" style="${(discSum.below_cost_count || 0) > 0 ? 'color:var(--red);' : ''}">${window.UI.num(discSum.below_cost_count ?? 0, 0)}</div></div>` : ''}
          <div class="kv-item"><div class="kv-label">Sugerir outlet</div><div class="kv-value num">${window.UI.num(discSum.suggest_outlet_count ?? 0, 0)}</div></div>
          <div class="kv-item"><div class="kv-label">TOP con exceso &gt;8m</div><div class="kv-value num">${window.UI.num(discSum.top_with_excess_count ?? 0, 0)}</div></div>
          <div class="kv-item"><div class="kv-label">Nuevos &lt;60d</div><div class="kv-value num">${window.UI.num(discSum.new_in_evaluation_count ?? 0, 0)}</div></div>
        </div>
        ${
          discRows.length
            ? `<div class="data-table-wrap"><table class="data-table">
                <thead>
                  <tr>
                    <th>SKU / Producto</th>
                    <th>Cat.</th>
                    <th>Familia</th>
                    <th class="num">Lista</th>
                    <th class="num">Vigente</th>
                    <th class="num">Sugerido</th>
                    <th class="num">P. desc.</th>
                    ${canSeeFinancials ? '<th class="num">Costo</th><th class="num">Margen</th><th>Alerta costo</th>' : ''}
                    <th>Outlet</th>
                    <th>Regla (14 pasos)</th>
                  </tr>
                </thead>
                <tbody>${discRows
                  .map(
                    (r) => `<tr class="${canSeeFinancials && r.below_cost ? 'inv-row-danger' : ''}">
                      <td><strong>${esc(r.sku)}</strong><div class="muted">${esc(r.name)}</div></td>
                      <td><span class="pill">${esc(r.creata_category || '—')}</span></td>
                      <td>${esc(r.family || '—')}</td>
                      <td class="num">${window.UI.moneyInline(r.list_price)}</td>
                      <td class="num">${window.UI.pct(r.current_discount_pct)}</td>
                      <td class="num"><strong>${window.UI.pct(r.suggested_discount_pct)}</strong>${r.exmae_capped ? ' <span class="pill">Tope 35%</span>' : ''}</td>
                      <td class="num">${r.discounted_price !== null && r.discounted_price !== undefined ? window.UI.moneyInline(r.discounted_price) : '—'}</td>
                      ${
                        canSeeFinancials
                          ? `<td class="num">${window.UI.moneyInline(r.unit_cost)}</td>
                             <td class="num">${r.margin_after_pct !== null && r.margin_after_pct !== undefined ? window.UI.pct(r.margin_after_pct, 1) : '—'}</td>
                             <td>${r.below_cost ? '<span class="pill pill-red">Bajo costo</span>' : '—'}</td>`
                          : ''
                      }
                      <td>${r.suggest_outlet ? '<span class="pill pill-amber">Outlet</span>' : '—'}</td>
                      <td>#${esc(r.rule_step)} · ${esc(r.reason || '')}</td>
                    </tr>`
                  )
                  .join('')}</tbody>
              </table></div>`
            : '<div class="muted">Sin descuentos sugeridos activos.</div>'
        }
        ${
          topExcess.length
            ? `<div class="card">
                <h4 class="inv-section-title" style="margin-bottom:8px;">TOP con exceso (&gt; 8 meses cobertura)</h4>
                <div class="data-table-wrap"><table class="data-table">
                  <thead><tr><th>SKU / Producto</th><th class="num">Piezas</th><th class="num">Cobertura</th><th class="num">Vta/mes aj.</th><th>Motivo</th></tr></thead>
                  <tbody>${topExcess
                    .map(
                      (r) => `<tr>
                        <td><strong>${esc(r.sku)}</strong> · ${esc(r.name)}</td>
                        <td class="num">${window.UI.num(r.pieces, 0)}</td>
                        <td class="num">${window.UI.months(r.coverage_months)}</td>
                        <td class="num">${window.UI.num(r.adjusted_monthly_sales, 1)}</td>
                        <td>${esc(r.reason || '')}</td>
                      </tr>`
                    )
                    .join('')}</tbody>
                </table></div>
              </div>`
            : ''
        }
        ${
          newEval.length
            ? `<div class="card">
                <h4 class="inv-section-title" style="margin-bottom:8px;">Nuevos en evaluación (&lt; 60d, sin descuento)</h4>
                <div class="data-table-wrap"><table class="data-table">
                  <thead><tr><th>SKU / Producto</th><th class="num">Días disp.</th><th class="num">Piezas</th><th class="num">Vta/mes aj.</th><th>Motivo</th></tr></thead>
                  <tbody>${newEval
                    .map(
                      (r) => `<tr>
                        <td><strong>${esc(r.sku)}</strong> · ${esc(r.name)}</td>
                        <td class="num">${window.UI.num(r.days_available, 0)}</td>
                        <td class="num">${window.UI.num(r.pieces, 0)}</td>
                        <td class="num">${window.UI.num(r.adjusted_monthly_sales, 1)}</td>
                        <td>${esc(r.reason || '')}</td>
                      </tr>`
                    )
                    .join('')}</tbody>
                </table></div>
              </div>`
            : ''
        }
      </div>`;

      const renderRedistributionTab = () => {
        const slowFlat = [];
        stores.forEach((s) => {
          (slowByStore[String(s.id)] || []).forEach((r) => slowFlat.push(r));
        });
        return `<div class="stack-md">
          <div class="kv-grid">
            <div class="kv-item"><div class="kv-label">Lentos en tienda</div><div class="kv-value num">${window.UI.num(redSum.slow_total_rows ?? slowFlat.length, 0)}</div></div>
            <div class="kv-item"><div class="kv-label">Emparejamientos Entra/Sale</div><div class="kv-value num">${window.UI.num(redSum.enter_exit_pairs_count ?? pairsRows.length, 0)}</div></div>
            ${!isStoreMgr ? `<div class="kv-item"><div class="kv-label">Almacén sin exhibir</div><div class="kv-value num">${window.UI.num(redSum.unexhibited_count ?? unexRows.length, 0)}</div></div>` : ''}
            ${!isStoreMgr ? `<div class="kv-item"><div class="kv-label">Órdenes sin coherencia</div><div class="kv-value num">${window.UI.num(redSum.incoherent_orders_count ?? incOrders.length, 0)}${canSeeFinancials && redSum.incoherent_orders_cost !== undefined ? ` · ${window.UI.moneyInline(redSum.incoherent_orders_cost)}` : ''}</div></div>` : ''}
          </div>
          ${
            slowFlat.length
              ? `<div class="data-table-wrap"><table class="data-table">
                  <thead><tr><th>Tienda</th><th>SKU / Producto</th><th class="num">Piezas</th><th class="num">Días s/vta</th><th>Acción</th><th>Destino</th><th class="num">Desc. sug.</th><th>Explicación</th></tr></thead>
                  <tbody>${slowFlat
                    .map(
                      (r) => `<tr>
                        <td>${esc(r.store_name)}</td>
                        <td><strong>${esc(r.sku)}</strong> · ${esc(r.name)}</td>
                        <td class="num">${window.UI.num(r.pieces, 0)}</td>
                        <td class="num">${window.UI.num(r.days_no_sale, 0)}</td>
                        <td><span class="pill ${r.action_code === 'SALE_REMATAR' || r.action_code === 'REMATE_EN_PISO' ? 'pill-red' : 'pill-amber'}">${esc(r.action_label)}</span></td>
                        <td>${esc(r.target_store_name || '—')}</td>
                        <td class="num">${window.UI.pct(r.suggested_discount_pct)}</td>
                        <td>${esc(r.explanation || '')}</td>
                      </tr>`
                    )
                    .join('')}</tbody>
                </table></div>`
              : '<div class="muted">Sin lentos en tienda en el alcance actual.</div>'
          }
          ${
            pairsRows.length
              ? `<div class="card">
                  <h4 class="inv-section-title" style="margin-bottom:8px;">Emparejamiento ENTRA / SALE</h4>
                  <div class="data-table-wrap"><table class="data-table">
                    <thead><tr><th>Tienda</th><th>Categoría</th><th>Sale</th><th>Entra</th><th>Motivo</th></tr></thead>
                    <tbody>${pairsRows
                      .map(
                        (pr) => `<tr>
                          <td>${esc(pr.store_name)}</td>
                          <td>${esc(pr.broad_category)}</td>
                          <td><strong>${esc(pr.exit_sku)}</strong> · ${esc(pr.exit_name)}</td>
                          <td><strong>${esc(pr.enter_sku)}</strong> · ${esc(pr.enter_name)}${pr.enter_is_new ? ' <span class="pill pill-green">Recién llegado</span>' : ''}</td>
                          <td>${esc(pr.reason || '')}</td>
                        </tr>`
                      )
                      .join('')}</tbody>
                  </table></div>
                </div>`
              : ''
          }
          ${
            !isStoreMgr && unexRows.length
              ? `<div class="card">
                  <h4 class="inv-section-title" style="margin-bottom:8px;">Almacén sin exhibir (Casa Creata ref. 70% PC)</h4>
                  <div class="data-table-wrap"><table class="data-table">
                    <thead><tr><th>SKU / Producto</th><th>Grupo</th><th class="num">CEDIS</th><th>Tienda ideal</th><th>Motivo</th></tr></thead>
                    <tbody>${unexRows
                      .map(
                        (u) => `<tr>
                          <td><strong>${esc(u.sku)}</strong> · ${esc(u.name)}</td>
                          <td><span class="pill">${esc(u.group_label)}</span></td>
                          <td class="num">${window.UI.num(u.cedis_qty, 0)}</td>
                          <td>${esc(u.ideal_store_name || '—')}</td>
                          <td>${esc(u.ideal_store_reason || '')}</td>
                        </tr>`
                      )
                      .join('')}</tbody>
                  </table></div>
                </div>`
              : ''
          }
          ${
            !isStoreMgr && incOrders.length
              ? `<div class="card">
                  <h4 class="inv-section-title" style="margin-bottom:8px;">Órdenes sin coherencia</h4>
                  <div class="data-table-wrap"><table class="data-table">
                    <thead><tr><th>SKU / Producto</th><th>Cat.</th><th class="num">OC abiertas</th>${canSeeFinancials ? '<th class="num">Costo OC</th>' : ''}<th class="num">Años cubiertos</th><th class="num">Cobertura</th><th>Motivo</th></tr></thead>
                    <tbody>${incOrders
                      .map(
                        (o) => `<tr>
                          <td><strong>${esc(o.sku)}</strong> · ${esc(o.name)}</td>
                          <td><span class="pill">${esc(o.creata_category || '—')}</span></td>
                          <td class="num">${window.UI.num(o.open_po_qty, 0)}</td>
                          ${canSeeFinancials ? `<td class="num">${window.UI.moneyInline(o.open_po_cost)}</td>` : ''}
                          <td class="num">${o.years_covered !== null && o.years_covered !== undefined ? window.UI.num(o.years_covered, 1) : '—'}</td>
                          <td class="num">${window.UI.months(o.coverage_months)}</td>
                          <td>${esc(o.reason || '')}</td>
                        </tr>`
                      )
                      .join('')}</tbody>
                  </table></div>
                </div>`
              : ''
          }
        </div>`;
      };

      const renderQuarterlyTab = () => {
        const totPct = qval.total_first_sale_pct_by_day || {};
        const byFam = qval.by_family || {};
        const famLabels = { accessories: 'Accesorios', decor: 'Decoración', furniture: 'Muebles' };
        return `<div class="stack-md">
          <div class="row-gap">
            <span class="pill pill-accent">Solo lectura · No modifica parámetros</span>
            <span class="pill">Cohorte &gt; ${window.UI.num(qval.min_age_days ?? 240, 0)} días (${window.UI.num(qval.total_cohort_size ?? 0, 0)} productos)</span>
          </div>
          <div class="kv-grid">
            <div class="kv-item"><div class="kv-label">1ª venta ≤ 30d</div><div class="kv-value num">${window.UI.pct(totPct.d30_pct, 1)}</div></div>
            <div class="kv-item"><div class="kv-label">1ª venta ≤ 60d</div><div class="kv-value num">${window.UI.pct(totPct.d60_pct, 1)}</div></div>
            <div class="kv-item"><div class="kv-label">1ª venta ≤ 90d</div><div class="kv-value num">${window.UI.pct(totPct.d90_pct, 1)}</div></div>
            <div class="kv-item"><div class="kv-label">1ª venta ≤ 120d</div><div class="kv-value num">${window.UI.pct(totPct.d120_pct, 1)}</div></div>
            <div class="kv-item"><div class="kv-label">1ª venta ≤ 180d</div><div class="kv-value num">${window.UI.pct(totPct.d180_pct, 1)}</div></div>
            <div class="kv-item"><div class="kv-label">Sin venta al plazo → vendió +90d</div><div class="kv-value num">${window.UI.pct(qval.total_sold_in_next_90d_pct, 1)}</div></div>
          </div>
          <div class="data-table-wrap"><table class="data-table">
            <thead>
              <tr><th>Familia</th><th class="num">Plazo actual</th><th class="num">Cohorte</th><th class="num">30d</th><th class="num">60d</th><th class="num">90d</th><th class="num">120d</th><th class="num">150d</th><th class="num">180d</th><th class="num">240d</th><th class="num">Sin venta al plazo</th><th class="num">Vendió +90d</th></tr>
            </thead>
            <tbody>
              ${['accessories', 'decor', 'furniture']
                .map((fk) => {
                  const f = byFam[fk] || {};
                  const fp = f.first_sale_pct_by_day || {};
                  return `<tr>
                    <td><strong>${esc(famLabels[fk] || fk)}</strong></td>
                    <td class="num">${window.UI.num(f.current_slow_days ?? 0, 0)} d</td>
                    <td class="num">${window.UI.num(f.cohort_size ?? 0, 0)}</td>
                    <td class="num">${window.UI.pct(fp.d30_pct, 1)}</td>
                    <td class="num">${window.UI.pct(fp.d60_pct, 1)}</td>
                    <td class="num">${window.UI.pct(fp.d90_pct, 1)}</td>
                    <td class="num">${window.UI.pct(fp.d120_pct, 1)}</td>
                    <td class="num">${window.UI.pct(fp.d150_pct, 1)}</td>
                    <td class="num">${window.UI.pct(fp.d180_pct, 1)}</td>
                    <td class="num">${window.UI.pct(fp.d240_pct, 1)}</td>
                    <td class="num">${window.UI.num(f.reached_threshold_unsold_count ?? 0, 0)}</td>
                    <td class="num">${window.UI.pct(f.sold_in_next_90d_pct, 1)}</td>
                  </tr>`;
                })
                .join('')}
            </tbody>
          </table></div>
        </div>`;
      };

      const tabRenderers = {
        kit: renderKitTab,
        discounts: renderDiscountsTab,
        redistribution: renderRedistributionTab,
        quarterly: renderQuarterlyTab,
      };
      let activeTab = 'kit';

      window.App.openModal({
        title: `Resumen DOC 5 · ${res.as_of || ''}`,
        wide: true,
        bodyHtml: `
          <div class="tabs-bar" id="doc5-tabs">
            <button type="button" class="tab-btn active" data-doc5-tab="kit">Display protegido y Kit</button>
            <button type="button" class="tab-btn" data-doc5-tab="discounts">Descuentos 14 pasos</button>
            <button type="button" class="tab-btn" data-doc5-tab="redistribution">Redistribución y OC</button>
            <button type="button" class="tab-btn" data-doc5-tab="quarterly">Validación trimestral</button>
          </div>
          <div id="doc5-tab-content">${tabRenderers[activeTab]()}</div>
        `,
        footerHtml: '<button type="button" class="btn" id="doc5-close">Cerrar</button>',
        onBind: (dialog) => {
          dialog.querySelector('#doc5-close').addEventListener('click', () => window.App.closeModal());
          const contentEl = dialog.querySelector('#doc5-tab-content');
          dialog.querySelectorAll('[data-doc5-tab]').forEach((btn) => {
            btn.addEventListener('click', () => {
              const nextTab = btn.getAttribute('data-doc5-tab');
              if (!tabRenderers[nextTab]) return;
              activeTab = nextTab;
              dialog.querySelectorAll('[data-doc5-tab]').forEach((b) => {
                b.classList.toggle('active', b.getAttribute('data-doc5-tab') === activeTab);
              });
              contentEl.innerHTML = tabRenderers[activeTab]();
            });
          });
        },
      });
    },
  };

  window.AnalisisInventarioView = AnalisisInventarioView;
})(window);
