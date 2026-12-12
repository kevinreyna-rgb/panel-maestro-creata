/* ==========================================================================
   views/inicio.js — Inicio ("¿qué tengo que hacer hoy?")
   ========================================================================== */

(function (window) {
  'use strict';

  const SEVERITY_ORDER = { rojo: 0, red: 0, ambar: 1, amber: 1, gris: 2, gray: 2, verde: 3, green: 3 };

  const InicioView = {
    async render(container, params, navToken) {
      if (!window.API.getCached('/api/inicio', null, 300000)) {
        container.innerHTML = window.UI.skeleton('cards');
      }
      await window.API.fetchSWR('space', '/api/inicio', null, {
        onData: (data) => {
          if (navToken && !window.App.isCurrentNav(navToken)) return;
          this.renderWithData(container, data);
        },
        onError: (err) => {
          if (navToken && !window.App.isCurrentNav(navToken)) return;
          container.innerHTML = `<div class="empty-state"><div class="empty-state-title">No se pudo cargar Inicio</div><div>${window.UI.esc(err.message)}</div></div>`;
        },
      });
    },

    renderWithData(container, data) {
      const isStore = window.App.isStoreManager();
      const kpis = data.kpis || {};
      const cards = Array.isArray(data.cards) ? data.cards.slice() : [];
      const overdue = Array.isArray(data.overdue_orders) ? data.overdue_orders : [];

      // Rojas primero (Manual Sec. 4)
      cards.sort((a, b) => {
        const sa = SEVERITY_ORDER[window.UI.semColor(a.severity)] ?? 9;
        const sb = SEVERITY_ORDER[window.UI.semColor(b.severity)] ?? 9;
        if (sa !== sb) return sa - sb;
        return (Number(b.count) || 0) - (Number(a.count) || 0);
      });

      const sections = [];

      // 4 indicadores de salud arriba + porcentaje de datos certificados + órdenes vencidas
      if (!isStore) {
        const budgetPct = kpis.budget_used_pct;
        const budgetColor = budgetPct > 100 ? 'rojo' : budgetPct >= 80 ? 'ambar' : 'verde';
        const certPct = kpis.certified_data_pct;
        const overdueCount = kpis.overdue_orders_count ?? overdue.length;
        const overdue90 = kpis.overdue_90_orders_count ?? overdue.filter((o) => o.over_90_days).length;
        const unexRedDays = kpis.unexhibited_red_days ?? 60;
        const unexCount = kpis.unexhibited_60d_count ?? 0;
        const unexCost = kpis.unexhibited_60d_cost_mxn;

        sections.push(`
          <section class="kpi-grid" aria-label="Indicadores de salud">
            <div class="kpi-card">
              <div class="kpi-label">Inventario a costo</div>
              <div class="kpi-value num">${window.UI.moneyInline(kpis.total_inventory_cost)}</div>
              <div class="kpi-sub">Costo sin IVA</div>
            </div>
            <div class="kpi-card">
              <div class="kpi-label">Días de inventario</div>
              <div class="kpi-value num">${kpis.inventory_days !== undefined ? window.UI.num(kpis.inventory_days, 0) + ' días' : (kpis.products_in_red !== undefined ? window.UI.num(kpis.products_in_red, 0) + ' en rojo' : '—')}</div>
              <div class="kpi-sub">${kpis.products_in_red !== undefined ? `${window.UI.num(kpis.products_in_red, 0)} en rojo` : ''}</div>
            </div>
            <div class="kpi-card">
              <div class="kpi-label">Presupuesto usado</div>
              <div class="kpi-value num">${window.UI.pct(budgetPct, 1)}</div>
              <div class="kpi-sub">${window.UI.semBadge(budgetColor, budgetPct > 100 ? 'Excedido' : budgetPct >= 80 ? '80% a 100%' : 'Menos de 80%')}</div>
            </div>
            <div class="kpi-card">
              <div class="kpi-label">Días con los Top disponibles</div>
              <div class="kpi-value num">${kpis.top_availability_pct !== undefined ? window.UI.pct(kpis.top_availability_pct, 1) : (kpis.top_stockout_count !== undefined ? window.UI.num(kpis.top_stockout_count, 0) + ' en quiebre' : '—')}</div>
              <div class="kpi-sub">${kpis.top_stockout_count !== undefined ? `${window.UI.num(kpis.top_stockout_count, 0)} Top en quiebre` : ''}</div>
            </div>
            <div class="kpi-card">
              <div class="kpi-label">Datos certificados</div>
              <div class="kpi-value num">${window.UI.pct(certPct, 1)}</div>
            </div>
            <div class="kpi-card">
              <div class="kpi-label">Órdenes vencidas</div>
              <div class="kpi-value num" style="${overdueCount > 0 ? 'color:var(--red);' : ''}">${window.UI.num(overdueCount, 0)}</div>
              <div class="kpi-sub">
                ${kpis.overdue_orders_cost !== undefined ? `${window.UI.moneyInline(kpis.overdue_orders_cost, 'costo')} · ` : ''}
                ${overdue90 > 0 ? `${window.UI.num(overdue90, 0)} vencidas más de 90 días · Meta: 0` : 'Meta: 0'}
              </div>
            </div>
            <button type="button" class="kpi-card" id="kpi-unexhibited-60d" style="text-align:left;cursor:pointer;font-family:var(--font-sans);">
              <div class="kpi-label">Sin exhibirse (${window.UI.num(unexRedDays, 0)} días o más)</div>
              <div class="kpi-value num" style="${unexCount > 0 ? 'color:var(--red);' : ''}">${window.UI.num(unexCount, 0)}</div>
              <div class="kpi-sub">${unexCost !== undefined && unexCost !== null ? window.UI.moneyInline(unexCost, 'costo') : ''}</div>
            </button>
          </section>
        `);
      }

      // Inicio propio del Gerente de tienda (Manual Sec. 3)
      if (isStore && data.store_home) {
        const sh = data.store_home;
        sections.push(`
          <section class="stack-md" style="margin-bottom:20px;">
            <div class="kpi-grid">
              <div class="kpi-card">
                <div class="kpi-label">Sucursal</div>
                <div class="kpi-value" style="">${window.UI.esc(sh.store_name || (window.App.state.user && window.App.state.user.store_name) || '')}</div>
                <div class="kpi-sub">${sh.on_floor_count !== undefined ? `${window.UI.num(sh.on_floor_count, 0)} en piso` : ''}</div>
              </div>
              <div class="kpi-card">
                <div class="kpi-label">Entra esta semana</div>
                <div class="kpi-value num">${window.UI.num((sh.entering_this_week || []).length, 0)}</div>
              </div>
              <div class="kpi-card">
                <div class="kpi-label">Sale esta semana</div>
                <div class="kpi-value num">${window.UI.num((sh.leaving_this_week || []).length, 0)}</div>
              </div>
              <div class="kpi-card">
                <div class="kpi-label">Sin respaldo en bodega</div>
                <div class="kpi-value num" style="${(sh.without_backup || []).length > 0 ? 'color:var(--red);' : ''}">${window.UI.num((sh.without_backup || []).length, 0)}</div>
              </div>
            </div>

            <div class="two-col-grid">
              <div class="card">
                <div class="card-header">
                  <h3 class="card-title">Entra y sale esta semana</h3>
                  <button type="button" class="btn btn-sm btn-primary" id="btn-go-tiendas">Tiendas</button>
                </div>
                ${this.renderStoreMiniList(sh.entering_this_week || [], 'Entra')}
                ${this.renderStoreMiniList(sh.leaving_this_week || [], 'Sale')}
              </div>
              <div class="card">
                <div class="card-header">
                  <h3 class="card-title">Sin respaldo y cambios de precio recientes</h3>
                </div>
                ${this.renderStoreMiniList(sh.without_backup || [], 'Sin respaldo')}
                ${this.renderStoreMiniList(sh.recent_price_changes || [], 'Cambio de descuento')}
              </div>
            </div>
          </section>
        `);
      }

      // Tarjetas por rol (rojas primero)
      sections.push(`
        <section class="stack-md">
          <div class="action-cards-grid" id="inicio-cards">
            ${cards
              .map((c, idx) => {
                const col = window.UI.semColor(c.severity);
                return `<button type="button" class="action-card card-${col}" data-card-idx="${idx}">
                  <div class="action-card-top">
                    <span class="action-card-title">${window.UI.esc(c.title)}</span>
                    ${window.UI.semBadge(col, c.severity_label || window.UI.semDefaultWord(col), c.icon)}
                  </div>
                  <div class="action-card-count">${window.UI.num(c.count, 0)}</div>
                  ${c.detail ? `<div class="action-card-desc">${window.UI.esc(c.detail)}</div>` : ''}
                </button>`;
              })
              .join('')}
          </div>
        </section>
      `);

      // Órdenes vencidas (con acciones Cancelar orden y Exigir fecha al proveedor)
      if (!isStore && overdue.length > 0) {
        const canManageOrders = window.App.hasRole(['compras', 'direccion']);
        sections.push(`
          <section class="card" style="margin-top:20px;">
            <div class="card-header">
              <h3 class="card-title">Órdenes vencidas</h3>
              ${window.UI.semBadge('rojo', `${window.UI.num(overdue.length, 0)} vencidas`)}
            </div>
            <div class="data-table-wrap">
              <table class="data-table">
                <thead>
                  <tr>
                    <th>Orden</th>
                    <th>Proveedor</th>
                    <th>Producto</th>
                    <th>Fecha compromiso</th>
                    <th class="num">Días atraso</th>
                    <th class="num">Piezas</th>
                    <th>Estado</th>
                    ${canManageOrders ? '<th>Acción</th>' : ''}
                  </tr>
                </thead>
                <tbody>
                  ${overdue
                    .map(
                      (o) => {
                        const oid = o.po_id ?? o.id;
                        const qtyVal = o.qty_pending ?? o.qty ?? o.qty_ordered;
                        return `<tr>
                        <td><strong>${window.UI.esc(o.po_number || oid)}</strong></td>
                        <td>${window.UI.esc(o.supplier_name)}</td>
                        <td>
                          <button type="button" class="prod-name-btn js-open-product" data-product-id="${window.UI.esc(o.product_id)}">${window.UI.esc(o.product_name || o.sku)}</button>
                          <span class="prod-sku">${window.UI.esc(o.sku || '')}</span>
                        </td>
                        <td>${window.UI.esc(o.expected_date || o.promised_date || '—')}</td>
                        <td class="num" style="color:var(--red);font-weight:600;">${window.UI.num(o.days_overdue, 0)}</td>
                        <td class="num">${window.UI.num(qtyVal, 0)}</td>
                        <td>${window.UI.semBadge('rojo', o.over_90_days ? 'Orden vencida más de 90 días' : 'Atrasada')}</td>
                        ${
                          canManageOrders
                            ? `<td>
                                <div class="row-gap">
                                  <button type="button" class="btn btn-xs btn-danger js-cancel-order" data-order-id="${window.UI.esc(oid)}" data-po="${window.UI.esc(o.po_number || oid)}">Cancelar orden</button>
                                  <button type="button" class="btn btn-xs js-req-date" data-order-id="${window.UI.esc(oid)}" data-po="${window.UI.esc(o.po_number || oid)}">Exigir fecha al proveedor</button>
                                </div>
                              </td>`
                            : ''
                        }
                      </tr>`;
                      }
                    )
                    .join('')}
                </tbody>
              </table>
            </div>
          </section>
        `);
      }

      container.innerHTML = sections.join('');

      // Eventos de tarjetas
      container.querySelectorAll('#inicio-cards .action-card').forEach((btn) => {
        btn.addEventListener('click', () => {
          const card = cards[Number(btn.getAttribute('data-card-idx'))];
          if (!card) return;
          const target = card.target_view || 'panel_maestro';
          window.App.navigate(target, card.filter_params || {});
        });
      });

      const goTiendas = container.querySelector('#btn-go-tiendas');
      if (goTiendas) goTiendas.addEventListener('click', () => window.App.navigate('tiendas', {}));

      const kpiUnex = container.querySelector('#kpi-unexhibited-60d');
      if (kpiUnex) {
        kpiUnex.addEventListener('click', () => {
          window.App.navigate('panel_maestro', {
            unexhibited_only: 1,
            sort_by: 'days_without_display',
            sort_dir: 'desc',
          });
        });
      }

      container.querySelectorAll('.js-open-product').forEach((btn) => {
        btn.addEventListener('click', () => {
          const pid = btn.getAttribute('data-product-id');
          if (pid) window.App.openProductDrawer(pid, []);
        });
      });

      container.querySelectorAll('.js-cancel-order').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const oid = btn.getAttribute('data-order-id');
          const po = btn.getAttribute('data-po');
          const auth = await window.App.promptProtectedAction({
            title: 'Cancelar orden',
            summaryHtml: `Se cancelará la orden <strong>${window.UI.esc(po)}</strong> y dejará de mostrarse como vencida.`,
            confirmLabel: 'Cancelar orden',
            danger: true,
          });
          if (!auth) return;
          try {
            await window.API.cancelOrder(oid, auth);
            window.App.toast('Orden cancelada.', 'success');
            this.render(container);
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      });

      container.querySelectorAll('.js-req-date').forEach((btn) => {
        btn.addEventListener('click', () => {
          const oid = btn.getAttribute('data-order-id');
          const po = btn.getAttribute('data-po');
          this.openRequestDateModal(oid, po, () => this.render(container));
        });
      });
    },

    renderStoreMiniList(items, label) {
      if (!items.length) {
        return `<div class="muted" style="margin-bottom:8px;">${window.UI.esc(label)}: sin registros</div>`;
      }
      return `<div class="stack-sm" style="margin-bottom:10px;">
        ${items
          .slice(0, 6)
          .map(
            (it) => `<div class="row-between" style="padding:6px 8px;border:1px solid var(--border);border-radius:6px;">
              <div>
                <span class="pill">${window.UI.esc(label)}</span>
                <strong style="margin-left:6px;">${window.UI.esc(it.name || it.product_name || it.sku)}</strong>
                ${it.reason || it.detail ? `<div class="muted" style="">${window.UI.esc(it.reason || it.detail)}</div>` : ''}
              </div>
              ${it.new_discount_pct !== undefined ? `<span class="pill pill-accent">${window.UI.pct(it.new_discount_pct)}</span>` : ''}
            </div>`
          )
          .join('')}
      </div>`;
    },

    openRequestDateModal(orderId, poNumber, onDone) {
      window.App.openModal({
        title: `Exigir fecha al proveedor · ${poNumber}`,
        bodyHtml: `
          <div class="field-group">
            <label for="req-new-date">Nueva fecha compromiso</label>
            <input type="date" id="req-new-date" required>
          </div>
          <div class="field-group">
            <label for="req-note">Comentario de seguimiento</label>
            <input type="text" id="req-note" required>
          </div>
          <div id="req-err" class="form-error hidden"></div>
        `,
        footerHtml: `
          <button type="button" class="btn" id="req-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="req-save">Guardar fecha</button>
        `,
        onBind: (dialog) => {
          dialog.querySelector('#req-cancel').addEventListener('click', () => window.App.closeModal());
          dialog.querySelector('#req-save').addEventListener('click', async () => {
            const newDate = dialog.querySelector('#req-new-date').value;
            const note = (dialog.querySelector('#req-note').value || '').trim();
            const errEl = dialog.querySelector('#req-err');
            if (!newDate) {
              errEl.textContent = 'Indica la nueva fecha compromiso.';
              errEl.classList.remove('hidden');
              return;
            }
            try {
              await window.API.requestOrderDate(orderId, { new_expected_date: newDate, note });
              window.App.closeModal();
              window.App.toast('Fecha compromiso actualizada.', 'success');
              if (onDone) onDone();
            } catch (err) {
              errEl.textContent = err.message;
              errEl.classList.remove('hidden');
            }
          });
        },
      });
    },
  };

  window.InicioView = InicioView;
})(window);
