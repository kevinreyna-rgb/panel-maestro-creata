/* ==========================================================================
   views/tiendas.js — Exhibición, Mi piso (móvil/tableta), Poner en piso,
   Pasar a bodega, Notificar producto sin stock, Intercambios y Comparar tiendas
   ========================================================================== */

(function (window) {
  'use strict';

  const TiendasView = {
    container: null,
    state: {
      selectedStoreId: null,
      tab: 'mi_piso', // mi_piso | sugeridos | intercambios | comparar
      preselectInProductId: null,
      inSearch: '',
      data: null,
      compareData: null,
    },

    async render(container, params, navToken) {
      this.container = container;
      this._navToken = navToken;
      if (params && params.store_id) this.state.selectedStoreId = params.store_id;
      if (params && params.tab) this.state.tab = params.tab;
      if (params && params.in_product_id) this.state.preselectInProductId = params.in_product_id;
      await this.loadStoreData();
    },

    async loadStoreData() {
      const p = this.state.selectedStoreId ? { store_id: this.state.selectedStoreId } : null;
      if (!window.API.getCached('/api/stores', p, 300000) && this.container) {
        this.container.innerHTML = window.UI.skeleton('cards');
      }
      await window.API.fetchSWR('space', '/api/stores', p, {
        onData: async (data) => {
          if (this._navToken && !window.App.isCurrentNav(this._navToken)) return;
          this.state.data = data;
          if (data && data.selected_store) {
            this.state.selectedStoreId = data.selected_store.id;
          }
          if (this.state.tab === 'comparar' && !window.App.isStoreManager()) {
            try {
              this.state.compareData = await window.API.compareStores('stores_compare');
            } catch (_) {
              this.state.compareData = null;
            }
            if (this._navToken && !window.App.isCurrentNav(this._navToken)) return;
          }
          this.renderAll();
        },
        onError: (err) => {
          if (this._navToken && !window.App.isCurrentNav(this._navToken)) return;
          if (this.container) {
            this.container.innerHTML = `<div class="empty-state"><div class="empty-state-title">No se pudo cargar Tiendas</div><div>${window.UI.esc(err.message)}</div></div>`;
          }
        },
      });
    },

    renderAll() {
      const c = this.container;
      const d = this.state.data || {};
      const isStore = window.App.isStoreManager();
      const stores = Array.isArray(d.stores) ? d.stores : [];
      const selStore = d.selected_store || stores[0] || {};
      const occ = Array.isArray(d.occupation) ? d.occupation : [];
      const myFloor = Array.isArray(d.my_floor) ? d.my_floor : [];
      const sugOut = Array.isArray(d.suggested_out) ? d.suggested_out : [];
      const sugIn = Array.isArray(d.suggested_in) ? d.suggested_in : [];
      const topMissing = Array.isArray(d.top_missing) ? d.top_missing : [];
      const exchanges = Array.isArray(d.exchange_requests) ? d.exchange_requests : [];
      const cedisAvail = Array.isArray(d.cedis_available) ? d.cedis_available : [];

      const capRows = this.capacityRows(selStore, occ);
      const canValidateCap = Boolean(
        selStore.id !== undefined && (window.App.isStoreManager() || window.App.isSystemOwner() || window.App.hasRole(['gerente_comercial', 'direccion']))
      );
      const capPending = capRows.filter((r) => !r.validated_by).length;

      window.App.setTopbarActions(
        !isStore && stores.length
          ? `<select id="store-selector" aria-label="Seleccionar tienda">
              ${stores.map((s) => `<option value="${window.UI.esc(s.id)}" ${String(s.id) === String(selStore.id) ? 'selected' : ''}>${window.UI.esc(s.name)}</option>`).join('')}
            </select>`
          : `<span class="pill">${window.UI.esc(selStore.name || '')}</span>`,
        (el) => {
          const sel = el.querySelector('#store-selector');
          if (sel) {
            sel.addEventListener('change', () => {
              this.state.selectedStoreId = sel.value;
              this.loadStoreData();
            });
          }
        }
      );

      c.innerHTML = `
        <!-- Ocupación del piso vs capacidad -->
        <section class="card" style="margin-bottom:16px;">
          <div class="card-header">
            <h3 class="card-title">Ocupación del piso · ${window.UI.esc(selStore.name || '')}</h3>
            <div class="row-gap">
              ${selStore.floor_sale_pct !== undefined ? `<span class="pill">Venta surtida desde piso: ${window.UI.pct(selStore.floor_sale_pct, 1)}</span>` : ''}
              ${capPending > 0 && canValidateCap ? window.UI.semBadge('ambar', String(capPending)) : ''}
              ${canValidateCap ? '<button type="button" class="btn btn-xs" id="btn-validate-capacity">Validar capacidad de exhibición</button>' : ''}
            </div>
          </div>
          ${
            occ.length
              ? `<div class="three-col-grid">
                  ${occ
                    .map((o) => {
                      const cap = Number(o.capacity) || 1;
                      const used = Number(o.occupied ?? o.on_floor ?? 0);
                      const pct = Math.min(100, Math.round((used / cap) * 100));
                      const col = used > cap ? 'rojo' : pct >= 85 ? 'ambar' : 'verde';
                      return `<div style="padding:10px 12px;border:1px solid var(--border);border-radius:8px;">
                        <div class="row-between" style="margin-bottom:6px;">
                          <strong>${window.UI.esc(o.category)}</strong>
                          <span class="num">${used} de ${cap}</span>
                        </div>
                        <div class="progress-track"><div class="progress-fill ${col}" style="width:${pct}%;"></div></div>
                      </div>`;
                    })
                    .join('')}
                </div>`
              : '<div class="muted">Sin datos de capacidad configurados.</div>'
          }
        </section>

        <div class="tabs-bar" id="st-tabs">
          <button type="button" class="tab-btn ${this.state.tab === 'mi_piso' ? 'active' : ''}" data-tab="mi_piso">Mi piso <span class="tab-count">${myFloor.length}</span></button>
          <button type="button" class="tab-btn ${this.state.tab === 'sugeridos' ? 'active' : ''}" data-tab="sugeridos">Sugeridos Sale / Entra <span class="tab-count">${sugOut.length + sugIn.length}</span></button>
          <button type="button" class="tab-btn ${this.state.tab === 'intercambios' ? 'active' : ''}" data-tab="intercambios">Solicitudes de intercambio <span class="tab-count">${exchanges.length}</span></button>
          ${!isStore ? `<button type="button" class="tab-btn ${this.state.tab === 'comparar' ? 'active' : ''}" data-tab="comparar">Comparar tiendas</button>` : ''}
        </div>

        <div id="st-body"></div>
      `;

      const capBtn = c.querySelector('#btn-validate-capacity');
      if (capBtn) capBtn.addEventListener('click', () => this.openCapacityModal(selStore));

      c.querySelectorAll('#st-tabs .tab-btn').forEach((btn) => {
        btn.addEventListener('click', async () => {
          this.state.tab = btn.getAttribute('data-tab');
          if (this.state.tab === 'comparar' && !this.state.compareData) {
            await this.loadStoreData();
            return;
          }
          this.renderAll();
        });
      });

      const body = c.querySelector('#st-body');
      const bodegaUnex = Array.isArray(d.store_bodega_unexhibited) ? d.store_bodega_unexhibited : [];
      if (this.state.tab === 'mi_piso') this.renderMiPiso(body, myFloor, cedisAvail, selStore, bodegaUnex);
      else if (this.state.tab === 'sugeridos') this.renderSugeridos(body, sugOut, sugIn, topMissing, selStore);
      else if (this.state.tab === 'intercambios') this.renderIntercambios(body, exchanges, myFloor, cedisAvail, selStore, d.unattended_red_unexhibited_count);
      else if (this.state.tab === 'comparar') this.renderComparar(body);
    },

    capacityRows(selStore, occ) {
      const own = selStore && Array.isArray(selStore.capacities) ? selStore.capacities : [];
      const byCat = new Map();
      (Array.isArray(occ) ? occ : []).forEach((o) => byCat.set(String(o.category), Object.assign({}, o)));
      own.forEach((o) => byCat.set(String(o.category), Object.assign(byCat.get(String(o.category)) || {}, o)));
      return Array.from(byCat.values()).map((o) => ({
        category: o.category,
        capacity_pieces: o.capacity_pieces !== undefined && o.capacity_pieces !== null ? o.capacity_pieces : o.capacity,
        validated_by: o.validated_by || null,
        validated_at: o.validated_at || null,
      }));
    },

    openCapacityModal(selStore) {
      const d = this.state.data || {};
      const store = d.selected_store || selStore || {};
      const rows = this.capacityRows(store, Array.isArray(d.occupation) ? d.occupation : []);
      const esc = window.UI.esc;
      const when = (v) => String(v || '').replace('T', ' ').slice(0, 16);
      window.App.openModal({
        title: `Validar capacidad de exhibición · ${store.name || ''}`,
        wide: true,
        bodyHtml: `
          <div class="data-table-wrap"><table class="data-table">
            <thead><tr><th>Categoría</th><th class="num">Capacidad (piezas)</th><th>Estado</th><th></th></tr></thead>
            <tbody>
              ${rows
                .map(
                  (r, i) => `<tr>
                    <td><strong>${esc(r.category)}</strong></td>
                    <td class="num"><input type="number" min="0" step="1" data-cap-input="${i}" value="${esc(r.capacity_pieces ?? '')}" style="max-width:110px;"></td>
                    <td>${
                      r.validated_by
                        ? `${window.UI.semBadge('verde', 'Validada')} <span class="muted">${esc(r.validated_by)} · ${esc(when(r.validated_at))}</span>`
                        : window.UI.semBadge('ambar', 'Sin validar')
                    }</td>
                    <td><button type="button" class="btn btn-xs btn-primary" data-cap-validate="${i}">Validar</button></td>
                  </tr>`
                )
                .join('')}
            </tbody>
          </table></div>
        `,
        footerHtml: '',
        onBind: (dialog) => {
          dialog.querySelectorAll('[data-cap-validate]').forEach((btn) => {
            btn.addEventListener('click', async () => {
              const i = Number(btn.getAttribute('data-cap-validate'));
              const row = rows[i];
              const raw = dialog.querySelector(`[data-cap-input="${i}"]`).value.trim();
              const newCap = raw === '' ? null : Number(raw);
              const changed = newCap !== null && Number(newCap) !== Number(row.capacity_pieces);
              const payload = { store_id: store.id, category: row.category };
              if (newCap !== null) payload.capacity_pieces = newCap;
              if (changed) {
                const auth = await window.App.promptProtectedAction({
                  title: `Capacidad · ${row.category}`,
                  summaryHtml: `${esc(row.category)}: <strong>${esc(row.capacity_pieces ?? '—')}</strong> → <strong>${esc(newCap)}</strong>`,
                  confirmLabel: 'Validar',
                });
                if (!auth) {
                  this.openCapacityModal(store);
                  return;
                }
                payload.password = auth.password;
                payload.reason = auth.reason;
              }
              try {
                await window.API.validateStoreCapacity(payload);
                window.App.toast('Capacidad validada.', 'success');
                await this.loadStoreData();
              } catch (err) {
                window.App.toast(err.message, 'error');
              }
              this.openCapacityModal(store);
            });
          });
        },
      });
    },

    renderMiPiso(el, myFloor, cedisAvail, selStore, bodegaUnex) {
      const canMove = window.App.hasRole(['gerente_tienda', 'gerente_comercial', 'direccion', 'almacen']);
      const isStore = window.App.isStoreManager();
      const bodList = Array.isArray(bodegaUnex) ? bodegaUnex : [];
      el.innerHTML = `
        <div class="stack-md">
          <div class="row-between">
            <h3 class="card-title">Productos en piso</h3>
            <div class="row-gap">
              ${canMove ? '<button type="button" class="btn btn-sm btn-primary" id="btn-put-on-floor">Poner en piso</button>' : ''}
              <button type="button" class="btn btn-sm" id="btn-notify-oos">Notificar producto sin stock</button>
            </div>
          </div>

          ${
            myFloor.length
              ? `<div class="two-col-grid">
                  ${myFloor
                    .map((p) => {
                      const pid = p.product_id || p.id;
                      const tagCol = p.tag === '100 días sin venta' || p.tag === 'Sin respaldo' ? 'rojo' : p.tag === 'En prueba' ? 'ambar' : 'verde';
                      return `<div class="floor-card">
                        ${window.UI.dualPhotos(p.photo_product_url, p.photo_finish_url, p.name, pid)}
                        <div class="floor-card-body">
                          <div class="row-between">
                            <button type="button" class="prod-name-btn js-st-open" data-pid="${window.UI.esc(pid)}">${window.UI.esc(p.name)}</button>
                            ${p.tag ? window.UI.semBadge(tagCol, p.tag) : ''}
                          </div>
                          <div class="prod-sku">${window.UI.esc(p.sku || '')}</div>
                          <div class="row-gap" style="margin-top:6px;">
                            <span>Días en piso: <strong>${window.UI.num(p.days_on_floor, 0)}</strong></span>
                            <span>Venta tienda: <strong>${window.UI.num(p.store_sales_units ?? p.sales_6m_units ?? 0, 0)}</strong></span>
                            <span>Descuento: <strong>${window.UI.pct(p.current_discount_pct)}</strong></span>
                            <span>Respaldo bodega/CEDIS: <strong>${window.UI.num(p.backup_qty ?? 0, 0)}</strong></span>
                            ${p.store_bodega_unexhibited_days !== undefined && p.store_bodega_unexhibited_days !== null && Number(p.store_bodega_unexhibited_days) > 0 ? `<span>En bodega sin pasar a piso: <strong>${window.UI.num(p.store_bodega_unexhibited_days, 0)} días</strong></span>` : ''}
                          </div>
                          ${
                            canMove
                              ? `<div class="floor-card-actions">
                                  <button type="button" class="btn btn-xs js-move-bodega" data-pid="${window.UI.esc(pid)}" data-name="${window.UI.esc(p.name)}">Pasar a bodega</button>
                                  <button type="button" class="btn btn-xs js-notify-item-oos" data-pid="${window.UI.esc(pid)}" data-name="${window.UI.esc(p.name)}">Notificar producto sin stock</button>
                                </div>`
                              : ''
                          }
                        </div>
                      </div>`;
                    })
                    .join('')}
                </div>`
              : '<div class="empty-state"><div class="empty-state-title">Sin productos registrados en piso</div></div>'
          }

          ${
            bodList.length
              ? `<div class="card">
                  <div class="card-header">
                    <h3 class="card-title">En bodega de tienda sin pasar a piso</h3>
                    <span class="pill">${window.UI.num(bodList.length, 0)} productos</span>
                  </div>
                  <div class="data-table-wrap">
                    <table class="data-table">
                      <thead>
                        <tr>
                          <th>Producto</th>
                          <th class="num">Piezas en bodega</th>
                          <th class="num">Días en bodega sin pasar a piso</th>
                          ${!isStore ? '<th class="money">Dinero detenido (costo sin IVA)</th>' : ''}
                          ${canMove ? '<th>Acción</th>' : ''}
                        </tr>
                      </thead>
                      <tbody>
                        ${bodList
                          .map((b) => {
                            const bpid = b.product_id || b.id;
                            const bdays = b.store_bodega_unexhibited_days ?? b.days_in_store_bodega ?? b.days_without_display;
                            const bCol = window.UI.semColor(b.unexhibited_color || (Number(bdays) >= 60 ? 'rojo' : Number(bdays) >= 30 ? 'ambar' : 'verde'));
                            return `<tr>
                              <td>
                                <button type="button" class="prod-name-btn js-st-open" data-pid="${window.UI.esc(bpid)}">${window.UI.esc(b.name || b.product_name || b.sku)}</button>
                                <div class="prod-sku">${window.UI.esc(b.sku || '')}</div>
                              </td>
                              <td class="num">${window.UI.num(b.bodega_qty ?? b.qty ?? 0, 0)}</td>
                              <td class="num">${window.UI.semBadge(bCol, `${window.UI.num(bdays, 0)} días${b.unexhibited_variant ? ' · ' + b.unexhibited_variant : ''}`)}</td>
                              ${!isStore ? `<td class="money">${window.UI.money(b.store_bodega_unexhibited_money_stopped ?? b.unexhibited_money_stopped, 'costo')}</td>` : ''}
                              ${canMove ? `<td><button type="button" class="btn btn-xs btn-primary js-bod-put-floor" data-pid="${window.UI.esc(bpid)}" data-name="${window.UI.esc(b.name || b.sku)}">Poner en piso</button></td>` : ''}
                            </tr>`;
                          })
                          .join('')}
                      </tbody>
                    </table>
                  </div>
                </div>`
              : ''
          }
        </div>
      `;

      el.querySelectorAll('.js-bod-put-floor').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const pid = btn.getAttribute('data-pid');
          const name = btn.getAttribute('data-name');
          const ok = await window.App.confirmIrreversible({
            title: 'Poner en piso',
            summaryHtml: `Se creará el traslado interno de Bodega a Piso para <strong>${window.UI.esc(name)}</strong> en ${window.UI.esc(selStore.name)}.`,
            confirmLabel: 'Poner en piso',
          });
          if (!ok) return;
          try {
            await window.API.moveFloor({ product_id: pid, store_id: selStore.id, action: 'poner_en_piso', qty: 1, reason: 'Entrada a exhibición desde bodega de tienda' });
            window.App.toast('Producto puesto en piso.', 'success');
            this.loadStoreData();
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      });

      el.querySelectorAll('.js-st-open').forEach((b) => {
        b.addEventListener('click', () => window.App.openProductDrawer(b.getAttribute('data-pid'), []));
      });
      const floorMap = new Map(myFloor.map((p) => [String(p.product_id || p.id), Object.assign({ id: p.product_id || p.id }, p)]));
      window.App.bindQuickViewHover(el, floorMap);

      const putBtn = el.querySelector('#btn-put-on-floor');
      if (putBtn) {
        putBtn.addEventListener('click', () => this.openPutOnFloorModal(cedisAvail, selStore));
      }

      const oosBtn = el.querySelector('#btn-notify-oos');
      if (oosBtn) {
        oosBtn.addEventListener('click', () => this.openStockoutNoticeModal(myFloor.concat(cedisAvail), selStore, null));
      }

      el.querySelectorAll('.js-move-bodega').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const pid = btn.getAttribute('data-pid');
          const name = btn.getAttribute('data-name');
          const ok = await window.App.confirmIrreversible({
            title: 'Pasar a bodega',
            summaryHtml: `Se creará el traslado interno de Piso a Bodega para <strong>${window.UI.esc(name)}</strong> en ${window.UI.esc(selStore.name)}.`,
            confirmLabel: 'Pasar a bodega',
          });
          if (!ok) return;
          try {
            await window.API.moveFloor({ product_id: pid, store_id: selStore.id, action: 'pasar_a_bodega', qty: 1, reason: 'Movimiento registrado desde Tiendas' });
            window.App.toast('Traslado a bodega registrado.', 'success');
            this.loadStoreData();
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      });

      el.querySelectorAll('.js-notify-item-oos').forEach((btn) => {
        btn.addEventListener('click', () => {
          this.openStockoutNoticeModal(myFloor.concat(cedisAvail), selStore, btn.getAttribute('data-pid'));
        });
      });
    },

    openPutOnFloorModal(cedisAvail, selStore) {
      window.App.openModal({
        title: `Poner en piso · ${selStore.name || ''}`,
        bodyHtml: `
          <div class="field-group">
            <label for="pf-prod">Producto disponible en bodega o CEDIS</label>
            <select id="pf-prod">
              ${cedisAvail.map((p) => `<option value="${window.UI.esc(p.product_id || p.id)}">${window.UI.esc(p.name)} (${window.UI.esc(p.sku)}) · Disp: ${window.UI.num(p.available_qty ?? p.cedis_qty, 0)}</option>`).join('')}
            </select>
          </div>
          <div class="field-group"><label for="pf-reason">Nota</label><input type="text" id="pf-reason" value="Entrada a exhibición en piso"></div>
          <div id="pf-err" class="form-error hidden"></div>
        `,
        footerHtml: `
          <button type="button" class="btn" id="pf-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="pf-ok">Poner en piso</button>
        `,
        onBind: (d) => {
          d.querySelector('#pf-cancel').addEventListener('click', () => window.App.closeModal());
          d.querySelector('#pf-ok').addEventListener('click', async () => {
            const product_id = d.querySelector('#pf-prod').value;
            const reason = d.querySelector('#pf-reason').value.trim();
            try {
              await window.API.moveFloor({ product_id, store_id: selStore.id, action: 'poner_en_piso', qty: 1, reason });
              window.App.closeModal();
              window.App.toast('Producto puesto en piso.', 'success');
              this.loadStoreData();
            } catch (err) {
              d.querySelector('#pf-err').textContent = err.message;
              d.querySelector('#pf-err').classList.remove('hidden');
            }
          });
        },
      });
    },

    openStockoutNoticeModal(products, selStore, preselectedId) {
      const unique = [];
      const seen = new Set();
      products.forEach((p) => {
        const id = p.product_id || p.id;
        if (id && !seen.has(String(id))) {
          seen.add(String(id));
          unique.push(p);
        }
      });

      window.App.openModal({
        title: 'Notificar producto sin stock',
        bodyHtml: `
          <div class="field-group">
            <label for="oos-prod">Producto solicitado por cliente</label>
            <select id="oos-prod">
              ${unique.map((p) => {
                const id = p.product_id || p.id;
                return `<option value="${window.UI.esc(id)}" ${String(id) === String(preselectedId) ? 'selected' : ''}>${window.UI.esc(p.name)} (${window.UI.esc(p.sku)})</option>`;
              }).join('')}
            </select>
          </div>
          <div class="field-group"><label for="oos-note">Nota para Compras y Comercial</label><input type="text" id="oos-note" required></div>
          <div id="oos-err" class="form-error hidden"></div>
        `,
        footerHtml: `
          <button type="button" class="btn" id="oos-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="oos-ok">Notificar producto sin stock</button>
        `,
        onBind: (d) => {
          d.querySelector('#oos-cancel').addEventListener('click', () => window.App.closeModal());
          d.querySelector('#oos-ok').addEventListener('click', async () => {
            const product_id = d.querySelector('#oos-prod').value;
            const note = d.querySelector('#oos-note').value.trim();
            try {
              await window.API.notifyStockout({ product_id, store_id: selStore.id, note });
              window.App.closeModal();
              window.App.toast('Notificación enviada a Compras y Comercial.', 'success');
            } catch (err) {
              d.querySelector('#oos-err').textContent = err.message;
              d.querySelector('#oos-err').classList.remove('hidden');
            }
          });
        },
      });
    },

    renderSugeridos(el, sugOut, sugIn, topMissing) {
      const isStore = window.App.isStoreManager();
      el.innerHTML = `
        <div class="stack-md">
          <div class="two-col-grid">
            <div class="card">
              <div class="card-header"><h3 class="card-title">Sale</h3></div>
              ${
                sugOut.length
                  ? `<div class="stack-sm">${sugOut
                      .map(
                        (it) => `<div style="padding:10px;border:1px solid var(--border);border-radius:8px;">
                          <div class="row-gap">
                            ${window.UI.dualPhotos(it.photo_product_url, it.photo_finish_url, it.name, it.product_id || it.id)}
                            <div>
                              <strong>${window.UI.esc(it.name)}</strong>
                              <div class="muted">${window.UI.esc(it.reason || '')}</div>
                            </div>
                          </div>
                        </div>`
                      )
                      .join('')}</div>`
                  : '<div class="muted">Sin sugeridos de salida esta semana.</div>'
              }
            </div>

            <div class="card">
              <div class="card-header"><h3 class="card-title">Entra</h3></div>
              ${
                sugIn.length
                  ? `<div class="stack-sm">${sugIn
                      .map((it) => {
                        const dwd = it.days_without_display;
                        const uCol = window.UI.semColor(it.unexhibited_color || 'verde');
                        const bodDays = it.store_bodega_unexhibited_days;
                        return `<div style="padding:10px;border:1px solid var(--border);border-radius:8px;">
                          <div class="row-gap">
                            ${window.UI.dualPhotos(it.photo_product_url, it.photo_finish_url, it.name, it.product_id || it.id)}
                            <div style="flex:1;min-width:0;">
                              <div class="row-between">
                                <strong>${window.UI.esc(it.name)}</strong>
                                ${dwd !== null && dwd !== undefined ? window.UI.semBadge(uCol, `${window.UI.num(dwd, 0)} días sin exhibirse${it.unexhibited_variant ? ' · ' + it.unexhibited_variant : ''}`) : ''}
                              </div>
                              <div class="muted">${window.UI.esc(it.reason || '')}</div>
                              <div class="row-gap" style="margin-top:4px;">
                                ${bodDays !== null && bodDays !== undefined ? `<span class="pill">Bodega tienda: ${window.UI.num(bodDays, 0)} días</span>` : ''}
                                ${!isStore && it.unexhibited_money_stopped !== undefined && it.unexhibited_money_stopped !== null ? `<span class="pill">${window.UI.moneyInline(it.unexhibited_money_stopped, 'costo')}</span>` : ''}
                              </div>
                            </div>
                          </div>
                        </div>`;
                      })
                      .join('')}</div>`
                  : '<div class="muted">Sin sugeridos de entrada esta semana.</div>'
              }
            </div>
          </div>

          <div class="card">
            <div class="card-header">
              <h3 class="card-title">Top que faltan en piso</h3>
              ${topMissing.length ? window.UI.semBadge('rojo', `${topMissing.length} faltantes`) : window.UI.semBadge('verde', 'Completo')}
            </div>
            ${
              topMissing.length
                ? `<div class="data-table-wrap"><table class="data-table">
                    <thead><tr><th>Producto</th><th>Categoría</th><th class="num">Disponible en CEDIS</th></tr></thead>
                    <tbody>${topMissing
                      .map(
                        (t) => `<tr>
                          <td><strong>${window.UI.esc(t.name)}</strong> <span class="prod-sku">${window.UI.esc(t.sku || '')}</span></td>
                          <td>${window.UI.esc(t.category || '')}</td>
                          <td class="num">${window.UI.num(t.cedis_qty ?? t.available_today, 0)}</td>
                        </tr>`
                      )
                      .join('')}</tbody>
                  </table></div>`
                : '<div class="muted">Todos los Top permitidos están exhibidos.</div>'
            }
          </div>
        </div>
      `;

      if (!this._sugRowMap) this._sugRowMap = new Map();
      this._sugRowMap.clear();
      sugOut.concat(sugIn).forEach((it) => {
        const id = it.product_id || it.id;
        if (id) this._sugRowMap.set(String(id), Object.assign({ id }, it));
      });
      if (el.dataset.sugQvBound !== '1') {
        el.dataset.sugQvBound = '1';
        window.App.bindQuickViewHover(el, this._sugRowMap);
      }
    },

    renderIntercambios(el, exchanges, myFloor, cedisAvail, selStore, unattendedRedCount) {
      const canSubmit = window.App.hasRole(['gerente_tienda', 'gerente_comercial', 'direccion']);
      const canApprove =
        window.App.hasAction('exchange_approve') ||
        window.App.canApproveRole('gerente_comercial');
      const formatInOption = (p) => {
        const dwd = p.days_without_display;
        const dwdTxt = dwd !== null && dwd !== undefined ? ` · ${window.UI.num(dwd, 0)} d sin exhibirse${p.unexhibited_variant ? ' (' + p.unexhibited_variant + ')' : ''}` : '';
        const bodTxt = p.store_bodega_unexhibited_days !== null && p.store_bodega_unexhibited_days !== undefined ? ` · Bodega: ${window.UI.num(p.store_bodega_unexhibited_days, 0)} d` : '';
        return `${p.name} (${p.sku})${dwdTxt}${bodTxt}`;
      };

      const renderInOptions = (query) => {
        const q = (query || '').trim().toLowerCase();
        const filtered = q
          ? cedisAvail.filter((p) => `${p.name || ''} ${p.sku || ''}`.toLowerCase().includes(q))
          : cedisAvail;
        return filtered
          .map((p) => {
            const pid = p.product_id || p.id;
            const sel = this.state.preselectInProductId && String(pid) === String(this.state.preselectInProductId) ? 'selected' : '';
            return `<option value="${window.UI.esc(pid)}" ${sel}>${window.UI.esc(formatInOption(p))}</option>`;
          })
          .join('');
      };

      el.innerHTML = `
        <div class="stack-md">
          ${
            canSubmit
              ? `<div class="card">
                  <div class="card-header">
                    <h3 class="card-title">Nueva solicitud de intercambio</h3>
                    ${
                      unattendedRedCount !== undefined && unattendedRedCount !== null
                        ? window.UI.semBadge(unattendedRedCount > 0 ? 'rojo' : 'verde', `${window.UI.num(unattendedRedCount, 0)} en rojo sin exhibirse sin atender`)
                        : ''
                    }
                  </div>
                  <div class="three-col-grid">
                    <div class="field-group">
                      <label for="ex-out">Sale de piso</label>
                      <select id="ex-out">
                        <option value="">Ninguno</option>
                        ${myFloor.map((p) => `<option value="${window.UI.esc(p.product_id || p.id)}">${window.UI.esc(p.name)} (${window.UI.esc(p.sku)})</option>`).join('')}
                      </select>
                    </div>
                    <div class="field-group">
                      <label for="ex-in-search">Buscar producto que entra</label>
                      <input type="search" id="ex-in-search" value="${window.UI.esc(this.state.inSearch || '')}">
                      <label for="ex-in" style="margin-top:6px;">Entra a piso (días en almacén sin exhibirse)</label>
                      <select id="ex-in">${renderInOptions(this.state.inSearch)}</select>
                    </div>
                    <div class="field-group">
                      <label for="ex-reason">Motivo</label>
                      <input type="text" id="ex-reason" required>
                    </div>
                  </div>
                  <div style="margin-top:12px;">
                    <button type="button" class="btn btn-primary btn-sm" id="btn-submit-ex">Enviar solicitud</button>
                  </div>
                </div>`
              : ''
          }

          <div class="card">
            <div class="card-header"><h3 class="card-title">Solicitudes de intercambio</h3></div>
            ${
              exchanges.length
                ? `<div class="data-table-wrap"><table class="data-table">
                    <thead><tr><th>Folio</th><th>Tienda</th><th>Sale</th><th>Entra</th><th>Motivo</th><th class="num">Rojos sin atender</th><th>Estado</th>${canApprove ? '<th>Acción</th>' : ''}</tr></thead>
                    <tbody>${exchanges
                      .map((ex) => {
                        const isPending = ['enviada', 'pendiente', 'submitted'].includes(String(ex.status || '').toLowerCase());
                        const unatt = ex.unattended_red_unexhibited_count;
                        return `<tr>
                          <td>#${window.UI.esc(ex.id)}</td>
                          <td>${window.UI.esc(ex.store_name || '')}</td>
                          <td>${window.UI.esc(ex.out_product_name || '—')}</td>
                          <td>${window.UI.esc(ex.in_product_name || '—')}</td>
                          <td>${window.UI.esc(ex.reason || '')}</td>
                          <td class="num">${unatt !== undefined && unatt !== null ? (unatt > 0 ? window.UI.semBadge('rojo', String(unatt)) : window.UI.semBadge('verde', '0')) : '—'}</td>
                          <td><span class="pill">${window.UI.esc(ex.status)}</span></td>
                          ${
                            canApprove
                              ? `<td>${
                                  isPending
                                    ? `<div class="row-gap">
                                        <button type="button" class="btn btn-xs btn-primary js-ex-dec" data-id="${window.UI.esc(ex.id)}" data-dec="aprobar">Aprobar</button>
                                        <button type="button" class="btn btn-xs btn-danger js-ex-dec" data-id="${window.UI.esc(ex.id)}" data-dec="rechazar">Rechazar</button>
                                      </div>`
                                    : '—'
                                }</td>`
                              : ''
                          }
                        </tr>`;
                      })
                      .join('')}</tbody>
                  </table></div>`
                : '<div class="empty-state"><div class="empty-state-title">Sin solicitudes de intercambio</div></div>'
            }
          </div>
        </div>
      `;

      const inSearchEl = el.querySelector('#ex-in-search');
      const inSelEl = el.querySelector('#ex-in');
      if (inSearchEl && inSelEl) {
        inSearchEl.addEventListener('input', () => {
          this.state.inSearch = inSearchEl.value;
          inSelEl.innerHTML = renderInOptions(this.state.inSearch);
        });
      }

      const subBtn = el.querySelector('#btn-submit-ex');
      if (subBtn) {
        subBtn.addEventListener('click', async () => {
          const out_product_id = el.querySelector('#ex-out').value || null;
          const in_product_id = el.querySelector('#ex-in').value || null;
          const reason = (el.querySelector('#ex-reason').value || '').trim();
          if (!in_product_id || !reason) {
            window.App.toast('Selecciona producto de entrada y captura el motivo.', 'error');
            return;
          }
          try {
            await window.API.submitExchange({ store_id: selStore.id, out_product_id, in_product_id, reason });
            window.App.toast('Solicitud de intercambio enviada.', 'success');
            this.loadStoreData();
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      }

      el.querySelectorAll('.js-ex-dec').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const id = btn.getAttribute('data-id');
          const decision = btn.getAttribute('data-dec');
          const auth = await window.App.promptProtectedAction({
            title: decision === 'aprobar' ? 'Aprobar intercambio' : 'Rechazar intercambio',
            summaryHtml: `Solicitud #${window.UI.esc(id)}. Al aprobar se crean los traslados internos en borrador.`,
            confirmLabel: decision === 'aprobar' ? 'Aprobar' : 'Rechazar',
            danger: decision === 'rechazar',
          });
          if (!auth) return;
          try {
            await window.API.approveExchange(id, { decision, password: auth.password, reason: auth.reason });
            window.App.toast('Solicitud actualizada.', 'success');
            this.loadStoreData();
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      });
    },

    renderComparar(el) {
      const cd = this.state.compareData;
      const rows = (cd && (cd.stores || cd.matrix || cd.rows)) || [];
      el.innerHTML = `
        <div class="card">
          <div class="card-header"><h3 class="card-title">Comparar tiendas</h3></div>
          ${
            rows.length
              ? `<div class="data-table-wrap"><table class="data-table">
                  <thead>
                    <tr>
                      <th>Tienda</th>
                      <th>Formato</th>
                      <th class="num">En piso</th>
                      <th class="num">Venta 6 m (pzas)</th>
                      <th class="num">Venta por set exhibido</th>
                      <th class="num">Descuento promedio venta</th>
                      <th class="num">Venta desde piso</th>
                    </tr>
                  </thead>
                  <tbody>
                    ${rows
                      .map(
                        (s) => `<tr>
                          <td><strong>${window.UI.esc(s.store_name || s.name)}</strong></td>
                          <td>${window.UI.esc(s.format || '')}</td>
                          <td class="num">${window.UI.num(s.on_floor_count, 0)}</td>
                          <td class="num">${window.UI.num(s.sales_6m_units ?? s.total_units, 0)}</td>
                          <td class="num">${window.UI.num(s.sales_per_exhibited_set, 1)}</td>
                          <td class="num">${window.UI.pct(s.avg_discount_pct, 1)}</td>
                          <td class="num">${window.UI.pct(s.floor_sale_pct, 1)}</td>
                        </tr>`
                      )
                      .join('')}
                  </tbody>
                </table></div>`
              : '<div class="empty-state"><div class="empty-state-title">Sin datos comparativos disponibles</div></div>'
          }
        </div>
      `;
    },
  };

  window.TiendasView = TiendasView;
})(window);
