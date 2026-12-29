/* ==========================================================================
   views/ficha_producto.js — Vista rápida (hover 0.5 s / 1 toque) y Ficha
   completa en panel lateral con gráfica 24 meses SVG y navegación ant/sig.
   ========================================================================== */

(function (window) {
  'use strict';

  const FichaProducto = {
    hoverTimer: null,
    activeQuickId: null,
    drawerProductId: null,
    drawerIdList: [],
    lastTapId: null,
    lastTapTime: 0,

    isOpen() {
      const el = document.getElementById('product-drawer');
      return el && !el.classList.contains('hidden');
    },

    /* ---- Vista rápida (350 ms hover en escritorio; 1er toque en móvil/tableta) ---- */
    scheduleQuickView(rowData, anchorEl) {
      this.cancelQuickViewTimer();
      this.hoverTimer = setTimeout(() => {
        this.showQuickView(rowData, anchorEl);
      }, 350);
    },

    cancelQuickViewTimer() {
      if (this.hoverTimer) {
        clearTimeout(this.hoverTimer);
        this.hoverTimer = null;
      }
    },

    showQuickView(p, anchorEl) {
      const pop = document.getElementById('quick-view-popover');
      if (!pop || !p) return;
      this.activeQuickId = p.id;

      const isStore = window.App.isStoreManager();
      const sales3m = Array.isArray(p.sales_6m)
        ? p.sales_6m.slice(-3).reduce((acc, m) => acc + (Number(m.units) || 0), 0)
        : (p.avg_monthly_sales !== undefined ? Math.round((Number(p.avg_monthly_sales) || 0) * 3) : null);

      const safeProdUrl = window.UI.safeImgUrl(p.photo_product_url);
      const safeFinUrl = window.UI.safeImgUrl(p.photo_finish_url);
      const prodImg = safeProdUrl
        ? `<img src="${window.UI.esc(safeProdUrl)}" alt="${window.UI.esc(p.name)}" width="210" height="130" loading="lazy" decoding="async" data-fallback="Sin foto">`
        : '<div class="thumb-missing">Sin foto</div>';
      const finImg = safeFinUrl
        ? `<img src="${window.UI.esc(safeFinUrl)}" alt="Tela o acabado" width="150" height="130" loading="lazy" decoding="async" data-fallback="Sin tela">`
        : '<div class="thumb-missing">Sin tela</div>';

      // Leer geometría del ancla antes de escribir el DOM
      const rect = anchorEl ? anchorEl.getBoundingClientRect() : { right: 260, left: 40, top: 120, bottom: 160 };

      pop.innerHTML = `
        <div class="qv-photos">
          <div class="qv-photo-box">${prodImg}</div>
          <div class="qv-photo-box">${finImg}</div>
        </div>
        <div class="row-between" style="margin-bottom:4px;">
          <div>
            <strong>${window.UI.esc(p.name)}</strong>
            <div class="prod-sku">${window.UI.esc(p.sku)} · ${window.UI.esc(p.supplier_name || '')}</div>
          </div>
          <span class="pill">${window.UI.esc(p.status || '—')}</span>
        </div>
        <div class="qv-grid">
          <div class="kv-item">
            <div class="kv-label">Disponible hoy</div>
            <div class="kv-value num">${window.UI.num(p.available_today, 0)}</div>
          </div>
          <div class="kv-item">
            <div class="kv-label">Por llegar</div>
            <div class="kv-value num">${window.UI.num(p.incoming_qty, 0)} ${p.next_arrival_date ? `<span class="muted">(${window.UI.esc(p.next_arrival_date)})</span>` : ''}</div>
          </div>
          <div class="kv-item">
            <div class="kv-label">Venta 3 meses</div>
            <div class="kv-value num">${sales3m !== null ? window.UI.num(sales3m, 0) : '—'}</div>
          </div>
          <div class="kv-item">
            <div class="kv-label">Descuento vigente</div>
            <div class="kv-value num">${window.UI.pct(p.current_discount_pct)}</div>
          </div>
          ${
            !isStore
              ? `<div class="kv-item">
                  <div class="kv-label">Margen</div>
                  <div class="kv-value num">${window.UI.pct(p.margin_pct, 1)}</div>
                </div>`
              : ''
          }
          <div class="kv-item">
            <div class="kv-label">Cobertura</div>
            <div class="kv-value num">${window.UI.months(p.coverage_months)}</div>
          </div>
        </div>
        ${
          p.analysis_short
            ? `<div style="background:var(--bg-canvas);padding:8px 10px;border-radius:6px;">
                ${p.analysis_label ? `<strong>${window.UI.esc(p.analysis_label)}:</strong> ` : ''}${window.UI.esc(p.analysis_short)}
              </div>`
            : ''
        }
        <div style="margin-top:8px;text-align:right;">
          <button type="button" class="btn btn-xs btn-primary" id="qv-open-full">Abrir ficha completa</button>
        </div>
      `;

      pop.style.visibility = 'hidden';
      pop.classList.remove('hidden');
      const popW = pop.offsetWidth || 400;
      const popH = pop.offsetHeight || 348;
      let left = rect.right + 12;
      if (left + popW > window.innerWidth - 12) left = Math.max(12, rect.left - popW - 12);
      let top = rect.top;
      if (top + popH > window.innerHeight - 12) top = Math.max(12, window.innerHeight - popH - 12);
      pop.style.transform = `translate3d(${Math.round(left)}px, ${Math.round(top)}px, 0)`;
      pop.style.visibility = '';

      pop.onmouseenter = () => this.cancelQuickViewTimer();
      pop.onmouseleave = () => this.hideQuickView();
      const openBtn = pop.querySelector('#qv-open-full');
      if (openBtn) {
        openBtn.addEventListener('click', () => {
          this.hideQuickView();
          this.openDrawer(p.id, window.App.state.visibleProductIds || []);
        });
      }
    },

    hideQuickView(delayMs) {
      this.cancelQuickViewTimer();
      if (delayMs) {
        this.hoverTimer = setTimeout(() => {
          const pop = document.getElementById('quick-view-popover');
          if (pop) pop.classList.add('hidden');
          this.activeQuickId = null;
        }, delayMs);
      } else {
        const pop = document.getElementById('quick-view-popover');
        if (pop) pop.classList.add('hidden');
        this.activeQuickId = null;
      }
    },

    /**
     * En tableta/celular: 1 toque abre Vista rápida, 2do toque abre Ficha completa.
     */
    handleTouchOrClick(rowData, anchorEl, isTouchDevice) {
      if (!isTouchDevice) {
        this.hideQuickView();
        this.openDrawer(rowData.id, window.App.state.visibleProductIds || []);
        return;
      }
      const now = Date.now();
      if (this.lastTapId === rowData.id && now - this.lastTapTime < 2500) {
        this.hideQuickView();
        this.lastTapId = null;
        this.openDrawer(rowData.id, window.App.state.visibleProductIds || []);
      } else {
        this.lastTapId = rowData.id;
        this.lastTapTime = now;
        this.showQuickView(rowData, anchorEl);
      }
    },

    /* ---- Ficha completa (Panel lateral derecho fijo con SWR + AbortController) ---- */
    async openDrawer(productId, idList) {
      this.hideQuickView();
      this.drawerProductId = productId;
      if (Array.isArray(idList) && idList.length) {
        this.drawerIdList = idList.slice();
      }
      const drawer = document.getElementById('product-drawer');
      drawer.classList.remove('hidden');

      const prodUrl = `/api/products/${encodeURIComponent(productId)}`;
      const cached = window.API.getCached(prodUrl);
      if (cached) {
        this.renderDrawer(drawer, cached);
      } else {
        drawer.innerHTML = `
          <div class="drawer-header">
            <strong>Ficha de producto</strong>
            <button type="button" class="icon-btn" id="drawer-close-loading" aria-label="Cerrar">✕</button>
          </div>
          <div class="drawer-body">${window.UI.skeleton('drawer')}</div>
        `;
        drawer.querySelector('#drawer-close-loading').addEventListener('click', () => this.closeDrawer());
      }

      try {
        const data = await window.API.getProduct(productId, null, 'product_drawer');
        if (String(this.drawerProductId) !== String(productId)) return;
        this.renderDrawer(drawer, data);
        this.prefetchNeighbor(data);
      } catch (err) {
        if (window.API.isAbortError(err)) return;
        if (!cached) {
          const body = drawer.querySelector('.drawer-body');
          if (body) body.innerHTML = `<div class="form-error">${window.UI.esc(err.message)}</div>`;
        }
      }
    },

    prefetchNeighbor(data) {
      const p = (data && data.product) || {};
      const idx = this.drawerIdList.indexOf(p.id);
      const nextId = idx >= 0 && idx < this.drawerIdList.length - 1 ? this.drawerIdList[idx + 1] : data && data.next_id;
      if (nextId && !window.API.getCached(`/api/products/${encodeURIComponent(nextId)}`)) {
        window.API.getProduct(nextId).catch(() => {});
      }
    },

    closeDrawer() {
      window.API.abort('product_drawer');
      const drawer = document.getElementById('product-drawer');
      if (drawer) drawer.classList.add('hidden');
      this.drawerProductId = null;
    },

    renderDrawer(drawer, data) {
      const p = data.product || {};
      const isStore = window.App.isStoreManager();
      const canFeedback = window.App.hasRole(['gerente_comercial', 'direccion']);
      const canManageOrders = window.App.hasRole(['compras', 'direccion']);
      const canEditSet = window.App.isSystemOwner() || window.App.hasRole(['compras', 'direccion']);
      const setNumber = p.set_number ?? p.set_code ?? null;
      const setSiblings = Array.isArray(data.set_siblings) ? data.set_siblings : [];

      const idx = this.drawerIdList.indexOf(p.id);
      const prevId = idx > 0 ? this.drawerIdList[idx - 1] : data.prev_id;
      const nextId = idx >= 0 && idx < this.drawerIdList.length - 1 ? this.drawerIdList[idx + 1] : data.next_id;

      const invLoc = Array.isArray(data.inventory_by_location) ? data.inventory_by_location : [];
      const openOrders = Array.isArray(data.open_orders) ? data.open_orders : [];
      const storePerf = Array.isArray(data.store_performance) ? data.store_performance : [];
      const subst = data.substitute_comparison || null;
      const analysis = data.commercial_analysis || null;
      const history = Array.isArray(data.history) ? data.history : [];
      const comments = Array.isArray(data.comments) ? data.comments : [];
      const floorEvents = Array.isArray(data.floor_display_events) ? data.floor_display_events : [];
      const exhReturnFlags = Array.isArray(data.exhibition_return_flags) ? data.exhibition_return_flags : [];
      const relatedFabrics = Array.isArray(data.related_fabrics) ? data.related_fabrics : [];
      const productFabricsMeta = Array.isArray(data.product_fabrics_meta) ? data.product_fabrics_meta : [];
      const rawHistPrices = data.historical_list_prices;
      const histPricesMeta = rawHistPrices && !Array.isArray(rawHistPrices) && typeof rawHistPrices === 'object' ? rawHistPrices : null;
      const histPrices = Array.isArray(rawHistPrices)
        ? rawHistPrices
        : (histPricesMeta && Array.isArray(histPricesMeta.series) ? histPricesMeta.series : []);
      const listPriceChanged = Boolean(p.list_price_changed || (histPricesMeta && histPricesMeta.changed));
      const sellThrough = data.sell_through || p.sell_through || null;
      const sem = p.semaphore || {};
      const ccat = p.creata_category || '';
      const propCat = p.proposed_category || '';
      const propStatus = p.proposed_category_status || '';
      const hasPendingCat = propCat && propCat !== ccat && ['pendiente_comercial', 'pendiente_direccion'].includes(propStatus);

      drawer.innerHTML = `
        <div class="drawer-header">
          <div style="min-width:0;">
            <div class="row-gap">
              <strong>${window.UI.esc(p.name || 'Producto')}</strong>
              ${ccat ? `<span class="pill pill-accent">${window.UI.esc(ccat)}${p.category_pinned ? ' (Fija)' : ''}</span>` : ''}
              ${hasPendingCat ? `<span class="pill pill-amber">Propuesta: ${window.UI.esc(propCat)}</span>` : ''}
              ${p.is_top ? '<span class="pill pill-top">Top</span>' : ''}
              ${exhReturnFlags.length ? `<span class="pill pill-amber">Estuvo en exhibición (${window.UI.num(exhReturnFlags[0].floor_days || 0, 0)} días en piso)</span>` : ''}
              ${window.UI.semBadge(sem.color, sem.label, sem.icon)}
            </div>
            <div class="prod-sku">${window.UI.esc(p.sku || '')} · ${window.UI.esc(p.supplier_name || '')}</div>
          </div>
          <div class="drawer-nav">
            <button type="button" class="btn btn-xs" id="drawer-prev" ${prevId ? '' : 'disabled'}>← Anterior</button>
            <button type="button" class="btn btn-xs" id="drawer-next" ${nextId ? '' : 'disabled'}>Siguiente →</button>
            <button type="button" class="icon-btn" id="drawer-close" aria-label="Cerrar">✕</button>
          </div>
        </div>

        <div class="drawer-body">
          <!-- Foto del producto (muestra foto de tela/acabado solo si existe imagen propia) -->
          ${(() => {
            const safeDrawerProd = window.UI.safeImgUrl(p.photo_product_url);
            const safeDrawerFin = window.UI.safeImgUrl(p.photo_finish_url);
            return `<div class="drawer-photos ${safeDrawerFin ? '' : 'drawer-photos-single'}">
            <div class="drawer-photo-card">
              ${safeDrawerProd ? `<img src="${window.UI.esc(safeDrawerProd)}" alt="${window.UI.esc(p.name)}" width="340" height="180" loading="lazy" decoding="async">` : '<div style="height:180px;display:flex;align-items:center;justify-content:center;" class="muted">Sin foto del producto</div>'}
              <div class="drawer-photo-caption">Foto del producto</div>
            </div>
            ${
              safeDrawerFin
                ? `<div class="drawer-photo-card">
                    <img src="${window.UI.esc(safeDrawerFin)}" alt="Tela o acabado" width="220" height="180" loading="lazy" decoding="async">
                    <div class="drawer-photo-caption">Foto de la tela o acabado</div>
                  </div>`
                : ''
            }
          </div>`;
          })()}

          <!-- Telas, maderas y acabados del producto (reubicados desde el panel principal hacia la ficha) -->
          ${(() => {
            if (['telas', 'tela'].includes(String(p.category || '').trim().toLowerCase())) return '';
            const KIND_LABELS = {
              tela: 'Tela',
              madera: 'Madera',
              acabado: 'Acabado',
              material: 'Material',
              tela_madera: 'Tela y madera',
            };
            const hasMixedFinishes =
              relatedFabrics.some((f) => f && f.kind && String(f.kind).toLowerCase() !== 'tela') ||
              productFabricsMeta.some((m) => /^(madera|acabado|material)\s*:/i.test(String(m || '').trim()));
            const sectionTitle = hasMixedFinishes ? 'Telas, maderas y acabados' : 'Telas del producto';
            const emptyText = hasMixedFinishes ? 'Sin muestra vinculada' : 'Sin tela vinculada';

            return `<div class="drawer-section" id="drawer-fabrics-section">
              <div class="row-between" style="margin-bottom:8px;">
                <h4 style="margin:0;">${sectionTitle}</h4>
                ${productFabricsMeta.length ? `<span class="pill">${window.UI.esc(productFabricsMeta.join(' · '))}</span>` : ''}
              </div>
              ${
                relatedFabrics.length
                  ? `<div class="fabric-grid">
                      ${relatedFabrics
                        .map((f) => {
                          const safeFabUrl = window.UI.safeImgUrl(f.photo_url);
                          const kindKey = String((f && f.kind) || '').trim().toLowerCase();
                          const kindLabel = KIND_LABELS[kindKey] || (f && f.kind ? String(f.kind) : '');
                          const subParts = [f.sku, f.supplier_name].filter(Boolean);
                          const metaParts = [];
                          if (isStore) {
                            if (f.own_store_stock !== undefined && f.own_store_stock !== null) {
                              metaParts.push(`<span>Existencia tienda: <strong>${window.UI.num(f.own_store_stock, 0)}</strong></span>`);
                            }
                          } else {
                            if (f.stock_available_total !== undefined && f.stock_available_total !== null) {
                              metaParts.push(`<span>Existencia: <strong>${window.UI.num(f.stock_available_total, 0)}</strong></span>`);
                            }
                            if (f.supplier_cost !== undefined) {
                              metaParts.push(`<span>Costo: <strong>${window.UI.moneyInline(f.supplier_cost)}</strong></span>`);
                            }
                          }
                          return `<div class="fabric-card">
                            ${
                              safeFabUrl
                                ? `<img class="fabric-thumb" src="${window.UI.esc(safeFabUrl)}" alt="${window.UI.esc(f.name)}" width="56" height="56" loading="lazy" decoding="async" data-fallback="Sin foto" data-fallback-class="fabric-thumb fabric-thumb-empty">`
                                : '<div class="fabric-thumb fabric-thumb-empty">Sin foto</div>'
                            }
                            <div class="fabric-card-info">
                              <div class="row-gap">
                                <span class="fabric-card-name">${window.UI.esc(f.name)}</span>
                                ${kindLabel ? `<span class="pill">${window.UI.esc(kindLabel)}</span>` : ''}
                              </div>
                              ${subParts.length ? `<div class="prod-sku">${window.UI.esc(subParts.join(' · '))}</div>` : ''}
                              ${metaParts.length ? `<div class="fabric-card-meta">${metaParts.join('<span> · </span>')}</div>` : ''}
                            </div>
                          </div>`;
                        })
                        .join('')}
                    </div>`
                  : `<div class="muted">${emptyText}</div>`
              }
            </div>`;
          })()}

          <!-- Datos maestros -->
          <div class="drawer-section">
            <div class="row-between" style="margin-bottom:10px;">
              <h4 style="margin:0;">Datos del producto</h4>
              <div class="row-gap">
                ${canEditSet ? '<button type="button" class="btn btn-xs" id="btn-drawer-set">Editar set modular</button>' : ''}
                <button type="button" class="btn btn-xs" id="btn-drawer-cat-history">Historial categoría</button>
                <button type="button" class="btn btn-xs" id="btn-drawer-how">Cómo se calculó</button>
              </div>
            </div>
            <div class="kv-grid">
              <div class="kv-item"><div class="kv-label">Categoría</div><div class="kv-value">${window.UI.esc(p.category || '—')}</div></div>
              <div class="kv-item"><div class="kv-label">Subcategoría</div><div class="kv-value">${window.UI.esc(p.subcategory || '—')}</div></div>
              <div class="kv-item"><div class="kv-label">Modelo</div><div class="kv-value">${window.UI.esc(p.model || '—')}</div></div>
              <div class="kv-item"><div class="kv-label">Estatus</div><div class="kv-value">${window.UI.esc(p.status || '—')}</div></div>
              <div class="kv-item"><div class="kv-label">Formato de tienda</div><div class="kv-value">${window.UI.esc(p.format || '—')}</div></div>
              <div class="kv-item"><div class="kv-label">Ciudad</div><div class="kv-value">${window.UI.esc(p.city || 'Todas')}</div></div>
              <div class="kv-item"><div class="kv-label">Medidas</div><div class="kv-value">${window.UI.esc(p.dimensions || p.measures || '—')}</div></div>
              <div class="kv-item"><div class="kv-label">CBM</div><div class="kv-value num">${window.UI.num(p.cbm, 2)}</div></div>
              <div class="kv-item"><div class="kv-label">Número de set</div><div class="kv-value">${window.UI.esc(setNumber || '—')}</div></div>
              <div class="kv-item"><div class="kv-label">Pieza</div><div class="kv-value">${window.UI.esc(p.set_role || '—')}</div></div>
              <div class="kv-item"><div class="kv-label">Cantidad por set</div><div class="kv-value num">${p.set_qty_per_set !== null && p.set_qty_per_set !== undefined ? window.UI.num(p.set_qty_per_set, 0) : '—'}</div></div>
              <div class="kv-item"><div class="kv-label">Modular</div><div class="kv-value">${p.is_modular === null || p.is_modular === undefined ? '—' : (p.is_modular ? 'Sí' : 'No')}</div></div>
              ${
                setSiblings.length
                  ? `<div class="kv-item"><div class="kv-label">Piezas del set</div><div class="kv-value">${setSiblings
                      .map((s) => `${window.UI.esc(s.sku || '')}${s.set_role ? ` · ${window.UI.esc(s.set_role)}` : ''}${s.set_qty_per_set ? ` × ${window.UI.num(s.set_qty_per_set, 0)}` : ''}`)
                      .join('<br>')}</div></div>`
                  : ''
              }
              <div class="kv-item"><div class="kv-label">Etiqueta de desempeño</div><div class="kv-value">${window.UI.esc(p.performance_label || 'Sin clasificar')}</div></div>
              <div class="kv-item"><div class="kv-label">Etiqueta de rotación</div><div class="kv-value">${window.UI.esc(p.rotation_label || '—')}</div></div>
              <div class="kv-item"><div class="kv-label">Sensibilidad al precio</div><div class="kv-value">${window.UI.esc(p.price_sensitivity || 'Sin datos')}${p.price_sensitivity_is_estimate ? ' <span class="pill">estimación</span>' : ''}</div></div>
              ${
                exhReturnFlags.length
                  ? `<div class="kv-item"><div class="kv-label">Historial de exhibición en CEDIS</div><div class="kv-value">${exhReturnFlags
                      .map((fl) => `Estuvo en exhibición (${window.UI.num(fl.floor_days || 0, 0)} días en piso${fl.origin_store_name ? `, ${window.UI.esc(fl.origin_store_name)}` : ''}) · ${window.UI.num(fl.qty || 1, 0)} pza`)
                      .join('<br>')}</div></div>`
                  : ''
              }
              <div class="kv-item"><div class="kv-label">Descuento vigente</div><div class="kv-value num">${window.UI.pct(p.current_discount_pct)}</div></div>
              ${
                p.days_without_display !== null && p.days_without_display !== undefined
                  ? `<div class="kv-item"><div class="kv-label">Días en almacén sin exhibirse</div><div class="kv-value">${window.UI.num(p.days_without_display, 0)} días${p.unexhibited_variant ? ` · ${window.UI.esc(p.unexhibited_variant)}` : ''}${!isStore && p.unexhibited_money_stopped !== undefined ? ` · ${window.UI.moneyInline(p.unexhibited_money_stopped, 'costo')}` : ''}</div></div>`
                  : ''
              }
              ${
                !isStore
                  ? `<div class="kv-item"><div class="kv-label">Costo proveedor sin IVA</div><div class="kv-value num">${window.UI.moneyInline(p.supplier_cost)}</div></div>
                     <div class="kv-item"><div class="kv-label">Costo puesto sin IVA</div><div class="kv-value num">${window.UI.moneyInline(p.landed_cost)}</div></div>
                     <div class="kv-item"><div class="kv-label">Precio de lista sin IVA</div><div class="kv-value num">${window.UI.moneyInline(p.list_price)}</div></div>
                     <div class="kv-item"><div class="kv-label">Margen</div><div class="kv-value num">${window.UI.pct(p.margin_pct, 1)}</div></div>
                     <div class="kv-item"><div class="kv-label">Margen real (costo registrado)</div><div class="kv-value num">${window.UI.pct(p.real_margin_after_discount_pct, 1)}</div></div>
                     <div class="kv-item"><div class="kv-label">Margen real (costo puesto CEDIS)</div><div class="kv-value num">${window.UI.pct(p.real_margin_landed_pct, 1)}</div></div>`
                  : `<div class="kv-item"><div class="kv-label">Precio de lista sin IVA</div><div class="kv-value num">${window.UI.moneyInline(p.list_price)}</div></div>`
              }
            </div>
          </div>

          <!-- Análisis comercial -->
          ${
            analysis
              ? `<div class="drawer-section">
                  <div class="row-between" style="margin-bottom:8px;">
                    <h4 style="margin:0;">Análisis comercial</h4>
                    <div class="row-gap">
                      <span class="pill pill-accent">${window.UI.esc(analysis.label || '—')}</span>
                      ${analysis.confidence ? `<span class="pill">Confianza: ${window.UI.esc(analysis.confidence)}</span>` : ''}
                    </div>
                  </div>
                  <p style="margin:0 0 8px;">${window.UI.esc(analysis.full_text || analysis.short_text || '')}</p>
                  ${analysis.recommended_action ? `<div><strong>Acción sugerida:</strong> ${window.UI.esc(analysis.recommended_action)}</div>` : ''}
                  ${
                    canFeedback
                      ? `<div class="row-gap" style="margin-top:10px;">
                          <button type="button" class="btn btn-xs js-analysis-fb" data-useful="1">De acuerdo</button>
                          <button type="button" class="btn btn-xs js-analysis-fb" data-useful="0">No aplica</button>
                        </div>`
                      : ''
                  }
                </div>`
              : ''
          }

          <!-- Gráfica de 24 meses -->
          <div class="drawer-section">
            <h4>Gráfica de 24 meses</h4>
            <div class="chart-24m-wrap">${this.renderChart24mSvg(data.chart_24m || [])}</div>
            <div class="chart-legend">
              <span class="legend-item"><span class="legend-swatch" style="background:#a38251;"></span>Venta mensual limpia</span>
              <span class="legend-item"><span class="legend-swatch" style="background:#dc2626;height:3px;"></span>Descuento vigente (%)</span>
              <span class="legend-item"><span class="legend-swatch" style="background:#fee2e2;border:1px solid #fecaca;"></span>Sin existencia o sin exhibición</span>
              <span class="legend-item"><span class="legend-swatch" style="background:#e09577;border-radius:50%;"></span>Pico de venta</span>
            </div>
          </div>

          <!-- Existencia por ubicación -->
          <div class="drawer-section">
            <h4>Existencia por ubicación</h4>
            ${
              invLoc.length
                ? `<div class="data-table-wrap"><table class="data-table">
                    <thead><tr><th>Ubicación</th><th class="num">Física</th><th class="num">Apartada</th><th class="num">Disponible</th></tr></thead>
                    <tbody>${invLoc
                      .map(
                        (loc) => `<tr>
                          <td>${window.UI.esc(loc.location_name || loc.location)}</td>
                          <td class="num">${window.UI.num(loc.qty_physical ?? loc.physical_qty ?? loc.qty, 0)}</td>
                          <td class="num">${window.UI.num(loc.qty_reserved ?? loc.reserved_qty ?? 0, 0)}</td>
                          <td class="num"><strong>${window.UI.num(loc.qty_available ?? loc.available_qty ?? loc.qty, 0)}</strong></td>
                        </tr>`
                      )
                      .join('')}</tbody>
                  </table></div>`
                : '<div class="muted">Sin existencias registradas.</div>'
            }
          </div>

          <!-- Órdenes por llegar -->
          <div class="drawer-section">
            <h4>Órdenes por llegar</h4>
            ${
              openOrders.length
                ? `<div class="data-table-wrap"><table class="data-table">
                    <thead><tr><th>Orden</th><th>Fecha compromiso</th><th class="num">Piezas</th><th>Estado</th>${canManageOrders ? '<th>Acción</th>' : ''}</tr></thead>
                    <tbody>${openOrders
                      .map((o) => {
                        const oid = o.po_id ?? o.id;
                        const qtyVal = o.qty_pending ?? o.qty ?? o.qty_ordered;
                        const isOver = Number(o.days_overdue) > 0;
                        const is90 = Boolean(o.over_90_days || Number(o.days_overdue) > 90);
                        return `<tr>
                          <td><strong>${window.UI.esc(o.po_number || oid)}</strong></td>
                          <td>${window.UI.esc(o.expected_date || o.promised_date || '—')}</td>
                          <td class="num">${window.UI.num(qtyVal, 0)}</td>
                          <td>${is90 ? window.UI.semBadge('rojo', 'Orden vencida más de 90 días') : isOver ? window.UI.semBadge('rojo', `Atrasada (${o.days_overdue} d)`) : window.UI.semBadge('verde', 'En tiempo')}</td>
                          ${
                            canManageOrders && isOver
                              ? `<td><div class="row-gap">
                                  <button type="button" class="btn btn-xs btn-danger js-drawer-cancel-po" data-oid="${window.UI.esc(oid)}" data-po="${window.UI.esc(o.po_number || oid)}">Cancelar orden</button>
                                  <button type="button" class="btn btn-xs js-drawer-date-po" data-oid="${window.UI.esc(oid)}" data-po="${window.UI.esc(o.po_number || oid)}">Exigir fecha al proveedor</button>
                                </div></td>`
                              : canManageOrders
                                ? '<td>—</td>'
                                : ''
                          }
                        </tr>`;
                      })
                      .join('')}</tbody>
                  </table></div>`
                : '<div class="muted">Sin órdenes abiertas por llegar.</div>'
            }
          </div>

          <!-- Venta y días en piso por tienda + Venta sobre recibido 30/60/90 -->
          <div class="drawer-section">
            <h4>Venta y días en piso por tienda</h4>
            ${
              storePerf.length
                ? `<div class="data-table-wrap"><table class="data-table">
                    <thead><tr><th>Tienda</th><th>Estado</th><th class="num">Días en piso</th><th class="num">Piezas / mes exhibido</th><th class="num">Venta 6 m</th></tr></thead>
                    <tbody>${storePerf
                      .map((s) => {
                        const stState = s.exhibition_state || s.exhibition_status || s.status || '—';
                        const rateVal = s.avg_monthly ?? s.units_per_exhibited_month;
                        const ins = s.sample_insufficient || rateVal === 'muestra insuficiente';
                        return `<tr>
                          <td>${window.UI.esc(s.store_name || s.store)}</td>
                          <td><span class="pill">${window.UI.esc(stState)}</span></td>
                          <td class="num">${window.UI.num(s.days_on_floor, 0)}</td>
                          <td class="num">${ins ? '<span class="muted">muestra insuficiente</span>' : window.UI.num(rateVal, 1)}</td>
                          <td class="num">${window.UI.num(s.sales_6m_units ?? s.units_6m ?? s.units_6m_clean, 0)}</td>
                        </tr>`;
                      })
                      .join('')}</tbody>
                  </table></div>`
                : '<div class="muted">Sin registros de exhibición por tienda.</div>'
            }
            ${
              sellThrough
                ? `<div class="kv-grid" style="margin-top:10px;">
                    <div class="kv-item"><div class="kv-label">Venta sobre recibido 30 d</div><div class="kv-value num">${window.UI.pct(sellThrough.d30_pct ?? sellThrough['30d'] ?? sellThrough.d30 ?? sellThrough.days_30, 1)}</div></div>
                    <div class="kv-item"><div class="kv-label">Venta sobre recibido 60 d</div><div class="kv-value num">${window.UI.pct(sellThrough.d60_pct ?? sellThrough['60d'] ?? sellThrough.d60 ?? sellThrough.days_60, 1)}</div></div>
                    <div class="kv-item"><div class="kv-label">Venta sobre recibido 90 d</div><div class="kv-value num">${window.UI.pct(sellThrough.d90_pct ?? sellThrough['90d'] ?? sellThrough.d90 ?? sellThrough.days_90, 1)}</div></div>
                  </div>`
                : ''
            }
          </div>

          <!-- Historial de entradas y salidas de piso (Complemento 11 dic Sec. 2) -->
          <div class="drawer-section">
            <h4>Historial de entradas y salidas de piso</h4>
            ${
              floorEvents.length
                ? `<div class="data-table-wrap"><table class="data-table">
                    <thead><tr><th>Fecha</th><th>Tienda</th><th>Evento</th><th class="num">Piezas después</th></tr></thead>
                    <tbody>${floorEvents
                      .map((ev) => {
                        const evMap = {
                          entrada_piso: 'Entrada a piso',
                          salida_piso: 'Salida de piso',
                          recepcion_inicial: 'Recepción inicial',
                          arranque_sin_historia: 'Arranque sin historia previa',
                        };
                        return `<tr>
                          <td style="white-space:nowrap;">${window.UI.esc(ev.event_date || '')}</td>
                          <td>${window.UI.esc(ev.store_name || 'Red / CEDIS')}</td>
                          <td><span class="pill">${window.UI.esc(evMap[ev.event_type] || ev.event_type || '—')}</span></td>
                          <td class="num">${window.UI.num(ev.qty_after, 0)}</td>
                        </tr>`;
                      })
                      .join('')}</tbody>
                  </table></div>`
                : '<div class="muted">Sin movimientos de piso registrados.</div>'
            }
          </div>

          <!-- Precio de lista histórico (Complemento 11 dic Sec. 3) -->
          ${
            histPrices.length
              ? `<div class="drawer-section">
                  <div class="row-between" style="margin-bottom:8px;">
                    <h4 style="margin:0;">Precio de lista histórico</h4>
                    ${listPriceChanged ? `<span class="pill pill-accent">Cambio de precio de lista${histPricesMeta && histPricesMeta.change_pct !== undefined && histPricesMeta.change_pct !== null ? ' (' + window.UI.pct(histPricesMeta.change_pct, 1) + ')' : ''}</span>` : ''}
                  </div>
                  ${
                    histPricesMeta
                      ? `<div class="kv-grid" style="margin-bottom:10px;">
                          <div class="kv-item"><div class="kv-label">Primero</div><div class="kv-value num">${window.UI.moneyInline(histPricesMeta.first_price, 'precio')}</div></div>
                          <div class="kv-item"><div class="kv-label">Último</div><div class="kv-value num">${window.UI.moneyInline(histPricesMeta.latest_price, 'precio')}</div></div>
                          <div class="kv-item"><div class="kv-label">Mínimo</div><div class="kv-value num">${window.UI.moneyInline(histPricesMeta.min_price, 'precio')}</div></div>
                          <div class="kv-item"><div class="kv-label">Máximo</div><div class="kv-value num">${window.UI.moneyInline(histPricesMeta.max_price, 'precio')}</div></div>
                        </div>`
                      : ''
                  }
                  <div class="data-table-wrap"><table class="data-table">
                    <thead><tr><th>Periodo / Fecha</th><th class="money">Precio de lista sin IVA</th><th class="num">Descuento promedio</th></tr></thead>
                    <tbody>${histPrices
                      .slice(0, 12)
                      .map(
                        (hp) => `<tr>
                          <td>${window.UI.esc(hp.month || hp.date || hp.period || '—')}</td>
                          <td class="money">${window.UI.money(hp.list_price ?? hp.list_price_unit, 'precio')}</td>
                          <td class="num">${hp.avg_discount_pct !== undefined ? window.UI.pct(hp.avg_discount_pct, 1) : '—'}</td>
                        </tr>`
                      )
                      .join('')}</tbody>
                  </table></div>
                </div>`
              : ''
          }

          <!-- Comparativa contra sustituto -->
          ${
            subst
              ? `<div class="drawer-section">
                  <div class="row-between" style="margin-bottom:8px;">
                    <h4 style="margin:0;">Comparativa contra producto sustituido</h4>
                    ${subst.verdict || subst.rating ? `<span class="pill pill-accent">${window.UI.esc(subst.verdict || subst.rating)}</span>` : ''}
                  </div>
                  <div class="kv-grid">
                    <div class="kv-item"><div class="kv-label">Sustituye a</div><div class="kv-value">${window.UI.esc(subst.old_product_name || subst.replaced_name || '—')}</div></div>
                    <div class="kv-item"><div class="kv-label">Piezas / mes exhibido (nuevo vs anterior)</div><div class="kv-value num">${window.UI.num(subst.new_rate, 1)} vs ${window.UI.num(subst.old_rate, 1)}</div></div>
                    <div class="kv-item"><div class="kv-label">Descuento promedio (nuevo vs anterior)</div><div class="kv-value num">${window.UI.pct(subst.new_discount_pct)} vs ${window.UI.pct(subst.old_discount_pct)}</div></div>
                  </div>
                </div>`
              : ''
          }

          <!-- Comentarios y tareas -->
          <div class="drawer-section">
            <h4>Comentarios y tareas</h4>
            <div class="stack-sm" style="margin-bottom:10px;">
              ${
                comments.length
                  ? comments
                      .map(
                        (c) => `<div style="padding:8px 10px;border:1px solid var(--border);border-radius:6px;background:var(--bg-canvas);">
                          <div class="row-between" style="margin-bottom:3px;">
                            <strong>${window.UI.esc(c.author || c.username || '')}</strong>
                            <span class="muted">${window.UI.esc(c.created_at || '')}</span>
                          </div>
                          <div>${window.UI.esc(c.body || c.text)}</div>
                          ${c.is_task ? `<div style="margin-top:4px;"><span class="pill pill-accent">Tarea</span> ${(c.assigned_to || c.assigned_role) ? `Responsable: ${window.UI.esc(c.assigned_to || c.assigned_role)}` : ''} ${c.due_date ? `· Compromiso: ${window.UI.esc(c.due_date)}` : ''}</div>` : ''}
                        </div>`
                      )
                      .join('')
                  : '<div class="muted">Sin comentarios ni tareas.</div>'
              }
            </div>
            <form id="drawer-comment-form" class="stack-sm">
              <textarea id="comment-body" rows="2" placeholder="Agregar comentario o tarea…" required></textarea>
              <div class="row-gap">
                <label style="display:inline-flex;align-items:center;gap:4px;">
                  <input type="checkbox" id="comment-is-task"> Tarea
                </label>
                <select id="comment-role" style="padding:4px 7px;">
                  <option value="">Responsable</option>
                  <option value="compras">Compras</option>
                  <option value="gerente_comercial">Gerente comercial</option>
                  <option value="direccion">Dirección</option>
                  <option value="almacen">Almacén</option>
                </select>
                <input type="date" id="comment-due" style="padding:4px 7px;">
                <button type="submit" class="btn btn-xs btn-primary">Guardar</button>
              </div>
            </form>
          </div>

          <!-- Historial completo (Bitácora del producto) -->
          <div class="drawer-section">
            <h4>Historial completo</h4>
            ${
              history.length
                ? `<div class="data-table-wrap"><table class="data-table">
                    <thead><tr><th>Fecha</th><th>Usuario</th><th>Campo</th><th>Anterior</th><th>Nuevo</th><th>Motivo</th></tr></thead>
                    <tbody>${history
                      .map(
                        (h) => `<tr>
                          <td style="white-space:nowrap;">${window.UI.esc(h.created_at || h.timestamp || '')}</td>
                          <td>${window.UI.esc(h.username || h.user || '')}</td>
                          <td>${window.UI.esc(h.field || h.action || '')}</td>
                          <td>${window.UI.esc(h.old_value ?? '—')}</td>
                          <td><strong>${window.UI.esc(h.new_value ?? '—')}</strong></td>
                          <td>${window.UI.esc(h.reason || '—')}</td>
                        </tr>`
                      )
                      .join('')}</tbody>
                  </table></div>`
                : '<div class="muted">Sin cambios registrados en bitácora.</div>'
            }
          </div>
        </div>
      `;

      // Bindings
      drawer.querySelector('#drawer-close').addEventListener('click', () => this.closeDrawer());
      if (prevId) drawer.querySelector('#drawer-prev').addEventListener('click', () => this.openDrawer(prevId, this.drawerIdList));
      if (nextId) drawer.querySelector('#drawer-next').addEventListener('click', () => this.openDrawer(nextId, this.drawerIdList));

      const setBtn = drawer.querySelector('#btn-drawer-set');
      if (setBtn) {
        setBtn.addEventListener('click', () => this.openSetModal(p, setNumber));
      }

      const catHistBtn = drawer.querySelector('#btn-drawer-cat-history');
      if (catHistBtn) {
        catHistBtn.addEventListener('click', () => this.openCategoryHistoryModal(p));
      }

      const howBtn = drawer.querySelector('#btn-drawer-how');
      if (howBtn) {
        howBtn.addEventListener('click', () => {
          window.App.showHowCalculatedModal(`Cómo se calculó · ${p.name || p.sku}`, data.how_calculated || p.why_replenish);
        });
      }

      drawer.querySelectorAll('.js-analysis-fb').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const useful = btn.getAttribute('data-useful') === '1';
          const note = window.prompt(useful ? 'Comentario (opcional):' : 'Indica por qué no aplica:') || '';
          try {
            await window.API.sendAnalysisFeedback(p.id, { useful, note });
            window.App.toast('Retroalimentación guardada.', 'success');
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      });

      const commentForm = drawer.querySelector('#drawer-comment-form');
      if (commentForm) {
        commentForm.addEventListener('submit', async (e) => {
          e.preventDefault();
          const body = (drawer.querySelector('#comment-body').value || '').trim();
          if (!body) return;
          try {
            await window.API.addComment(p.id, {
              body,
              is_task: drawer.querySelector('#comment-is-task').checked,
              assigned_role: drawer.querySelector('#comment-role').value || null,
              due_date: drawer.querySelector('#comment-due').value || null,
            });
            window.App.toast('Comentario guardado.', 'success');
            this.openDrawer(p.id, this.drawerIdList);
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      }

      drawer.querySelectorAll('.js-drawer-cancel-po').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const oid = btn.getAttribute('data-oid');
          const po = btn.getAttribute('data-po');
          const auth = await window.App.promptProtectedAction({
            title: 'Cancelar orden',
            summaryHtml: `Cancelar orden <strong>${window.UI.esc(po)}</strong>.`,
            confirmLabel: 'Cancelar orden',
            danger: true,
          });
          if (!auth) return;
          try {
            await window.API.cancelOrder(oid, auth);
            window.App.toast('Orden cancelada.', 'success');
            this.openDrawer(p.id, this.drawerIdList);
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      });

      drawer.querySelectorAll('.js-drawer-date-po').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const oid = btn.getAttribute('data-oid');
          const po = btn.getAttribute('data-po');
          const iv = await window.App.ensureSpaceLoaded('inicio');
          if (iv) iv.openRequestDateModal(oid, po, () => this.openDrawer(p.id, this.drawerIdList));
        });
      });
    },

    async openCategoryHistoryModal(p) {
      const esc = window.UI.esc;
      try {
        const res = await window.API.getCategoryHistory(p.id);
        const hist = Array.isArray(res && res.history) ? res.history : [];
        const curCat = (res && res.creata_category) || p.creata_category || '—';
        const curLbl = (res && res.creata_category_label) || curCat;
        const propCat = res && res.proposed_category;
        const propSt = (res && res.proposed_category_status) || '';
        const pinned = Boolean(res && res.category_pinned);

        window.App.openModal({
          title: `Historial categoría · ${res.name || p.name || p.sku || ''}`,
          wide: true,
          bodyHtml: `
            <div class="kv-grid">
              <div class="kv-item">
                <div class="kv-label">Categoría vigente</div>
                <div class="kv-value">${esc(curCat)} — ${esc(curLbl)}</div>
              </div>
              <div class="kv-item">
                <div class="kv-label">Fijada manualmente</div>
                <div class="kv-value">${pinned ? `Sí (revisión: ${esc(res.category_review_date || '—')})` : 'No'}</div>
              </div>
              <div class="kv-item">
                <div class="kv-label">Propuesta actual</div>
                <div class="kv-value">${propCat ? `${esc(propCat)}${propSt ? ` (${esc(propSt)})` : ''}` : 'Sin propuesta'}</div>
              </div>
              <div class="kv-item">
                <div class="kv-label">Último cambio</div>
                <div class="kv-value">${esc(res.category_last_changed_at || '—')}</div>
              </div>
            </div>
            ${res.proposed_category_reason ? `<div class="muted">Motivo propuesta: ${esc(res.proposed_category_reason)}</div>` : ''}
            ${
              hist.length
                ? `<div class="data-table-wrap"><table class="data-table">
                    <thead><tr><th>Fecha</th><th>Anterior</th><th>Nueva</th><th>Propuesto</th><th>Confirmó</th><th>Aprobó</th><th>Origen</th><th>Motivo</th></tr></thead>
                    <tbody>${hist
                      .map(
                        (h) => `<tr>
                          <td style="white-space:nowrap;">${esc(h.changed_at || h.created_at || '')}</td>
                          <td><span class="pill">${esc(h.old_category || '—')}</span></td>
                          <td><span class="pill pill-accent">${esc(h.new_category || '—')}</span></td>
                          <td>${esc(h.proposed_by || '—')}</td>
                          <td>${esc(h.confirmed_by || '—')}</td>
                          <td>${esc(h.approved_by || '—')}</td>
                          <td>${esc(h.change_source || '—')}</td>
                          <td>${esc(h.reason || '')}</td>
                        </tr>`
                      )
                      .join('')}</tbody>
                  </table></div>`
                : '<div class="empty-state"><div class="empty-state-title">Sin cambios de categoría registrados</div></div>'
            }
          `,
          footerHtml: '<button type="button" class="btn" id="cat-hist-close">Cerrar</button>',
          onBind: (d) => {
            d.querySelector('#cat-hist-close').addEventListener('click', () => window.App.closeModal());
          },
        });
      } catch (err) {
        window.App.toast(err.message || 'No se pudo cargar el historial de categoría.', 'error');
      }
    },

    openSetModal(p, setNumber) {
      const esc = window.UI.esc;
      window.App.openModal({
        title: `Editar set modular · ${p.name || p.sku || ''}`,
        bodyHtml: `
          <div class="field-group"><label for="set-number">Número de set</label><input type="text" id="set-number" maxlength="40" value="${esc(setNumber || '')}"></div>
          <div class="field-group"><label for="set-role">Pieza</label><input type="text" id="set-role" value="${esc(p.set_role || '')}"></div>
          <div class="field-group"><label for="set-qty">Cantidad por set</label><input type="number" id="set-qty" min="1" step="1" value="${esc(p.set_qty_per_set ?? 1)}"></div>
          <div class="field-group"><label for="set-modular">Modular</label><select id="set-modular"><option value="1" ${p.is_modular ? 'selected' : ''}>Sí</option><option value="0" ${p.is_modular ? '' : 'selected'}>No</option></select></div>
        `,
        footerHtml: `
          <button type="button" class="btn" id="set-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="set-save">Guardar</button>
        `,
        onBind: (d) => {
          d.querySelector('#set-cancel').addEventListener('click', () => window.App.closeModal());
          d.querySelector('#set-save').addEventListener('click', async () => {
            const qty = Number(d.querySelector('#set-qty').value);
            if (!Number.isInteger(qty) || qty < 1) {
              d.querySelector('#set-qty').focus();
              return;
            }
            const payload = {
              set_number: d.querySelector('#set-number').value.trim() || null,
              set_role: d.querySelector('#set-role').value.trim() || null,
              set_qty_per_set: qty,
              is_modular: Number(d.querySelector('#set-modular').value),
            };
            const auth = await window.App.promptProtectedAction({
              title: `Editar set modular · ${p.name || p.sku || ''}`,
              confirmLabel: 'Guardar',
            });
            if (!auth) return;
            try {
              await window.API.saveProductSet(p.id, Object.assign(payload, { password: auth.password, reason: auth.reason }));
              window.App.toast('Set modular actualizado.', 'success');
              this.openDrawer(p.id, this.drawerIdList);
            } catch (err) {
              window.App.toast(err.message, 'error');
            }
          });
        },
      });
    },

    renderChart24mSvg(points) {
      if (!Array.isArray(points) || !points.length) {
        return '<div class="muted">Sin datos de 24 meses.</div>';
      }
      const W = 576;
      const H = 200;
      const padL = 34;
      const padR = 34;
      const padT = 18;
      const padB = 34;
      const plotW = W - padL - padR;
      const plotH = H - padT - padB;
      const n = points.length;
      const step = plotW / Math.max(n, 1);
      const barW = Math.max(6, Math.min(16, step * 0.58));

      const maxUnits = Math.max(
        1,
        ...points.map((d) => (Number(d.units_clean) || 0) + (Number(d.units_excluded) || 0))
      );
      const maxDisc = 60;

      const els = [];

      // Líneas horizontales guía
      [0, 0.5, 1].forEach((frac) => {
        const y = padT + plotH * (1 - frac);
        const val = Math.round(maxUnits * frac);
        els.push(`<line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="#e4e7ec" stroke-width="1"/>`);
        els.push(`<text x="${padL - 5}" y="${(y + 3).toFixed(1)}" text-anchor="end" font-size="9.5" fill="#667085">${val}</text>`);
      });

      // Eje derecho descuento %
      [0, 30, 60].forEach((dv) => {
        const y = padT + plotH * (1 - dv / maxDisc);
        els.push(`<text x="${W - padR + 4}" y="${(y + 3).toFixed(1)}" text-anchor="start" font-size="9.5" fill="#b91c1c">${dv}%</text>`);
      });

      const discCoords = [];

      points.forEach((d, i) => {
        const cx = padL + i * step + step / 2;
        const xLeft = padL + i * step;

        // Sombreado sin existencia o sin exhibición
        if (d.no_stock || d.no_exhibition) {
          els.push(
            `<rect x="${xLeft.toFixed(1)}" y="${padT}" width="${step.toFixed(1)}" height="${plotH}" fill="#fee2e2" opacity="0.6"><title>${window.UI.esc(d.month)}: ${d.no_stock ? 'Sin existencia' : 'Sin exhibición'}</title></rect>`
          );
        }

        // Barra venta limpia
        const uClean = Number(d.units_clean) || 0;
        const hClean = (uClean / maxUnits) * plotH;
        const yClean = padT + plotH - hClean;
        els.push(
          `<rect x="${(cx - barW / 2).toFixed(1)}" y="${yClean.toFixed(1)}" width="${barW.toFixed(1)}" height="${hClean.toFixed(1)}" rx="2" fill="#a38251"><title>${window.UI.esc(d.month)} · Venta limpia: ${uClean} pzas · Descuento: ${d.discount_pct ?? 0}%</title></rect>`
        );

        // Barra venta excluida (picos)
        const uExcl = Number(d.units_excluded) || 0;
        if (uExcl > 0) {
          const hExcl = (uExcl / maxUnits) * plotH;
          const yExcl = yClean - hExcl;
          els.push(
            `<rect x="${(cx - barW / 2).toFixed(1)}" y="${yExcl.toFixed(1)}" width="${barW.toFixed(1)}" height="${hExcl.toFixed(1)}" rx="2" fill="#e1dbc5" opacity="0.9"><title>${window.UI.esc(d.month)} · Venta excluida: ${uExcl} pzas</title></rect>`
          );
        }

        // Marca de pico
        if (d.has_peak) {
          els.push(
            `<circle cx="${cx.toFixed(1)}" cy="${Math.max(padT + 5, yClean - 6).toFixed(1)}" r="4" fill="#e09577" stroke="#ffffff" stroke-width="1.2"><title>Pico: ${window.UI.esc(d.peak_label || 'Por clasificar')}</title></circle>`
          );
        }

        // Punto línea de descuento
        if (d.discount_pct !== null && d.discount_pct !== undefined) {
          const dy = padT + plotH * (1 - Math.min(maxDisc, Number(d.discount_pct) || 0) / maxDisc);
          discCoords.push(`${cx.toFixed(1)},${dy.toFixed(1)}`);
        }

        // Etiqueta mes (cada 3 meses)
        if (i % 3 === 0 || i === n - 1) {
          const lbl = String(d.month || '').slice(2);
          els.push(`<text x="${cx.toFixed(1)}" y="${H - 12}" text-anchor="middle" font-size="9.5" fill="#667085">${window.UI.esc(lbl)}</text>`);
        }
      });

      if (discCoords.length > 1) {
        els.push(`<polyline fill="none" stroke="#dc2626" stroke-width="1.8" points="${discCoords.join(' ')}"/>`);
      }

      return `<svg viewBox="0 0 ${W} ${H}" width="100%" height="200" role="img" aria-label="Gráfica de 24 meses">${els.join('')}</svg>`;
    },
  };

  window.FichaProducto = FichaProducto;
})(window);
