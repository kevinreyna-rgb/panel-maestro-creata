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
      data: null,
      compareData: null,
    },

    async render(container, params, navToken) {
      this.container = container;
      this._navToken = navToken;
      if (params && params.store_id) this.state.selectedStoreId = params.store_id;
      if (params && params.tab) this.state.tab = params.tab;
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
            ${selStore.floor_sale_pct !== undefined ? `<span class="pill">Venta surtida desde piso: ${window.UI.pct(selStore.floor_sale_pct, 1)}</span>` : ''}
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
      if (this.state.tab === 'mi_piso') this.renderMiPiso(body, myFloor, cedisAvail, selStore);
      else if (this.state.tab === 'sugeridos') this.renderSugeridos(body, sugOut, sugIn, topMissing, selStore);
      else if (this.state.tab === 'intercambios') this.renderIntercambios(body, exchanges, myFloor, cedisAvail, selStore);
      else if (this.state.tab === 'comparar') this.renderComparar(body);
    },

    renderMiPiso(el, myFloor, cedisAvail, selStore) {
      const canMove = window.App.hasRole(['gerente_tienda', 'gerente_comercial', 'direccion', 'almacen']);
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
                          <div class="row-gap" style="margin-top:6px;font-size:12px;">
                            <span>Días en piso: <strong>${window.UI.num(p.days_on_floor, 0)}</strong></span>
                            <span>Venta tienda: <strong>${window.UI.num(p.store_sales_units ?? p.sales_6m_units ?? 0, 0)}</strong></span>
                            <span>Descuento: <strong>${window.UI.pct(p.current_discount_pct)}</strong></span>
                            <span>Respaldo bodega/CEDIS: <strong>${window.UI.num(p.backup_qty ?? 0, 0)}</strong></span>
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
        </div>
      `;

      el.querySelectorAll('.js-st-open').forEach((b) => {
        b.addEventListener('click', () => window.App.openProductDrawer(b.getAttribute('data-pid'), []));
      });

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
                              <div class="muted" style="font-size:12px;">${window.UI.esc(it.reason || '')}</div>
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
                      .map(
                        (it) => `<div style="padding:10px;border:1px solid var(--border);border-radius:8px;">
                          <div class="row-gap">
                            ${window.UI.dualPhotos(it.photo_product_url, it.photo_finish_url, it.name, it.product_id || it.id)}
                            <div>
                              <strong>${window.UI.esc(it.name)}</strong>
                              <div class="muted" style="font-size:12px;">${window.UI.esc(it.reason || '')}</div>
                            </div>
                          </div>
                        </div>`
                      )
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
    },

    renderIntercambios(el, exchanges, myFloor, cedisAvail, selStore) {
      const canSubmit = window.App.hasRole(['gerente_tienda', 'gerente_comercial', 'direccion']);
      const canApprove = window.App.canApproveRole('gerente_comercial');

      el.innerHTML = `
        <div class="stack-md">
          ${
            canSubmit
              ? `<div class="card">
                  <div class="card-header"><h3 class="card-title">Nueva solicitud de intercambio</h3></div>
                  <div class="three-col-grid">
                    <div class="field-group">
                      <label for="ex-out">Sale de piso</label>
                      <select id="ex-out">
                        <option value="">Ninguno</option>
                        ${myFloor.map((p) => `<option value="${window.UI.esc(p.product_id || p.id)}">${window.UI.esc(p.name)} (${window.UI.esc(p.sku)})</option>`).join('')}
                      </select>
                    </div>
                    <div class="field-group">
                      <label for="ex-in">Entra a piso (permitido con existencia)</label>
                      <select id="ex-in">
                        ${cedisAvail.map((p) => `<option value="${window.UI.esc(p.product_id || p.id)}">${window.UI.esc(p.name)} (${window.UI.esc(p.sku)})</option>`).join('')}
                      </select>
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
                    <thead><tr><th>Folio</th><th>Tienda</th><th>Sale</th><th>Entra</th><th>Motivo</th><th>Estado</th>${canApprove ? '<th>Acción</th>' : ''}</tr></thead>
                    <tbody>${exchanges
                      .map((ex) => {
                        const isPending = ['enviada', 'pendiente', 'submitted'].includes(String(ex.status || '').toLowerCase());
                        return `<tr>
                          <td>#${window.UI.esc(ex.id)}</td>
                          <td>${window.UI.esc(ex.store_name || '')}</td>
                          <td>${window.UI.esc(ex.out_product_name || '—')}</td>
                          <td>${window.UI.esc(ex.in_product_name || '—')}</td>
                          <td>${window.UI.esc(ex.reason || '')}</td>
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
            summaryHtml: `Solicitud #${window.UI.esc(id)}. Al aprobar se crean los traslados internos en borrador (modo sandbox).`,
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
