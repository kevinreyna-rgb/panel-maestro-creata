/* ==========================================================================
   views/configuracion.js — Parámetros (con vista previa de impacto),
   Permisos y suplentes, Bitácora inalterable, Carga masiva Excel, Bandeja de
   datos pendientes / Sin certificar y Estado sandbox / fotos MCP-REPOCITORIO
   ========================================================================== */

(function (window) {
  'use strict';

  const ConfiguracionView = {
    container: null,
    state: {
      tab: 'parametros', // parametros | permisos | bitacora | carga | pendientes | sandbox
      auditFilters: { username: '', field: '', date_from: '', date_to: '' },
    },

    async render(container, params, navToken) {
      this.container = container;
      this._navToken = navToken;
      if (params && params.tab) this.state.tab = params.tab;
      this.renderShell();
      await this.loadActiveTab();
    },

    renderShell() {
      const c = this.container;
      c.innerHTML = `
        <div class="tabs-bar" id="cfg-tabs">
          <button type="button" class="tab-btn ${this.state.tab === 'parametros' ? 'active' : ''}" data-tab="parametros">Parámetros</button>
          <button type="button" class="tab-btn ${this.state.tab === 'permisos' ? 'active' : ''}" data-tab="permisos">Permisos y suplentes</button>
          <button type="button" class="tab-btn ${this.state.tab === 'bitacora' ? 'active' : ''}" data-tab="bitacora">Bitácora</button>
          <button type="button" class="tab-btn ${this.state.tab === 'carga' ? 'active' : ''}" data-tab="carga">Carga masiva</button>
          <button type="button" class="tab-btn ${this.state.tab === 'pendientes' ? 'active' : ''}" data-tab="pendientes">Datos pendientes / Sin certificar</button>
          <button type="button" class="tab-btn ${this.state.tab === 'sandbox' ? 'active' : ''}" data-tab="sandbox">Modo sandbox y fotos</button>
        </div>
        <div id="cfg-body">${window.UI.skeleton('table')}</div>
      `;

      c.querySelectorAll('#cfg-tabs .tab-btn').forEach((btn) => {
        btn.addEventListener('click', () => {
          this.state.tab = btn.getAttribute('data-tab');
          this.renderShell();
          this.loadActiveTab();
        });
      });
    },

    async loadActiveTab() {
      window.API.abort('cfg_tab');
      const body = this.container.querySelector('#cfg-body');
      try {
        if (this.state.tab === 'parametros') await this.renderParametros(body);
        else if (this.state.tab === 'permisos') await this.renderPermisos(body);
        else if (this.state.tab === 'bitacora') await this.renderBitacora(body);
        else if (this.state.tab === 'carga') this.renderCargaMasiva(body);
        else if (this.state.tab === 'pendientes') await this.renderPendientes(body);
        else if (this.state.tab === 'sandbox') await this.renderSandbox(body);
      } catch (err) {
        if (window.API.isAbortError(err)) return;
        body.innerHTML = `<div class="form-error">${window.UI.esc(err.message)}</div>`;
      }
    },

    /* ---- 1. Parámetros ---- */
    async renderParametros(el) {
      const res = await window.API.getParameters('cfg_tab');
      const params = Array.isArray(res) ? res : (res && res.parameters) || [];
      const canEdit = window.App.canApproveRole('direccion');

      el.innerHTML = `
        <div class="card">
          <div class="card-header">
            <h3 class="card-title">Parámetros del sistema</h3>
            <span class="pill">${params.length} parámetros</span>
          </div>
          <div class="data-table-wrap">
            <table class="data-table">
              <thead>
                <tr>
                  <th>Parámetro</th>
                  <th>Alcance</th>
                  <th>Explicación</th>
                  <th class="num">Valor</th>
                  ${canEdit ? '<th>Acción</th>' : ''}
                </tr>
              </thead>
              <tbody>
                ${params
                  .map(
                    (p) => `<tr>
                      <td><strong>${window.UI.esc(p.label || p.key)}</strong><div class="prod-sku">${window.UI.esc(p.key)}</div></td>
                      <td><span class="pill">${window.UI.esc(p.scope_type === 'global' ? 'Global' : `${p.scope_type}: ${p.scope_value}`)}</span></td>
                      <td style="max-width:340px;font-size:12.5px;">${window.UI.esc(p.description || '')}</td>
                      <td class="num">
                        ${canEdit ? `<input type="text" class="js-param-val" data-key="${window.UI.esc(p.key)}" data-st="${window.UI.esc(p.scope_type || 'global')}" data-sv="${window.UI.esc(p.scope_value || '')}" value="${window.UI.esc(p.value)}" style="width:110px;text-align:right;">` : `<strong>${window.UI.esc(p.value)}</strong>`}
                      </td>
                      ${
                        canEdit
                          ? `<td><div class="row-gap">
                              <button type="button" class="btn btn-xs js-param-prev" data-key="${window.UI.esc(p.key)}" data-st="${window.UI.esc(p.scope_type || 'global')}" data-sv="${window.UI.esc(p.scope_value || '')}">Vista previa</button>
                              <button type="button" class="btn btn-xs btn-primary js-param-save" data-key="${window.UI.esc(p.key)}" data-st="${window.UI.esc(p.scope_type || 'global')}" data-sv="${window.UI.esc(p.scope_value || '')}">Guardar</button>
                            </div></td>`
                          : ''
                      }
                    </tr>`
                  )
                  .join('')}
              </tbody>
            </table>
          </div>
        </div>
      `;

      const findInput = (btn) =>
        el.querySelector(`.js-param-val[data-key="${btn.getAttribute('data-key')}"][data-st="${btn.getAttribute('data-st')}"][data-sv="${btn.getAttribute('data-sv')}"]`);

      el.querySelectorAll('.js-param-prev').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const inp = findInput(btn);
          try {
            const prev = await window.API.previewParameter({
              key: btn.getAttribute('data-key'),
              scope_type: btn.getAttribute('data-st'),
              scope_value: btn.getAttribute('data-sv'),
              new_value: inp ? inp.value : '',
            });
            window.App.showHowCalculatedModal(`Vista previa de impacto · ${btn.getAttribute('data-key')}`, prev);
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      });

      el.querySelectorAll('.js-param-save').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const inp = findInput(btn);
          const key = btn.getAttribute('data-key');
          const scope_type = btn.getAttribute('data-st');
          const scope_value = btn.getAttribute('data-sv');
          const new_value = inp ? inp.value : '';
          let prevSummary = '';
          try {
            const prev = await window.API.previewParameter({ key, scope_type, scope_value, new_value });
            if (prev && prev.affected_products !== undefined) {
              prevSummary = `<div>Productos que cambiarían de sugerido: <strong>${window.UI.num(prev.affected_products, 0)}</strong></div>`;
            }
          } catch (_) {}

          const auth = await window.App.promptProtectedAction({
            title: `Guardar parámetro · ${key}`,
            summaryHtml: `Nuevo valor: <strong>${window.UI.esc(new_value)}</strong>.${prevSummary}`,
            confirmLabel: 'Guardar parámetro',
          });
          if (!auth) return;
          try {
            await window.API.updateParameter({ key, scope_type, scope_value, new_value, password: auth.password, reason: auth.reason });
            window.App.toast('Parámetro actualizado y motores recalculados.', 'success');
            this.renderParametros(el);
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      });
    },

    /* ---- 2. Permisos y suplentes ---- */
    async renderPermisos(el) {
      const [uRes, dRes] = await Promise.all([
        window.API.getUsers().catch(() => ({ users: [] })),
        window.API.getDelegates().catch(() => ({ delegates: [] })),
      ]);
      const users = Array.isArray(uRes) ? uRes : (uRes && uRes.users) || [];
      const delegates = Array.isArray(dRes) ? dRes : (dRes && dRes.delegates) || [];
      const canDelegate = window.App.hasRole(['direccion', 'gerente_comercial', 'administrador']);

      el.innerHTML = `
        <div class="stack-lg">
          <div class="card">
            <div class="card-header"><h3 class="card-title">Usuarios y roles</h3></div>
            <div class="data-table-wrap">
              <table class="data-table">
                <thead><tr><th>Usuario</th><th>Nombre</th><th>Rol</th><th>Tienda</th><th>Estado</th></tr></thead>
                <tbody>
                  ${users
                    .map(
                      (u) => `<tr>
                        <td><strong>${window.UI.esc(u.username)}</strong></td>
                        <td>${window.UI.esc(u.full_name || '')}</td>
                        <td><span class="pill">${window.UI.esc(u.role_label || u.role)}</span></td>
                        <td>${window.UI.esc(u.store_name || 'Todas')}</td>
                        <td>${u.active !== false ? window.UI.semBadge('verde', 'Activo') : window.UI.semBadge('gris', 'Inactivo')}</td>
                      </tr>`
                    )
                    .join('')}
                </tbody>
              </table>
            </div>
          </div>

          <div class="card">
            <div class="card-header"><h3 class="card-title">Suplentes de aprobación</h3></div>
            ${
              canDelegate
                ? `<div class="three-col-grid" style="margin-bottom:14px;">
                    <div class="field-group">
                      <label for="del-user">Suplente</label>
                      <select id="del-user">
                        ${users.map((u) => `<option value="${window.UI.esc(u.id)}">${window.UI.esc(u.full_name || u.username)} (${window.UI.esc(u.role_label || u.role)})</option>`).join('')}
                      </select>
                    </div>
                    <div class="field-group"><label for="del-from">Vigencia inicio</label><input type="date" id="del-from"></div>
                    <div class="field-group"><label for="del-to">Vigencia fin</label><input type="date" id="del-to"></div>
                  </div>
                  <div style="margin-bottom:14px;"><button type="button" class="btn btn-primary btn-sm" id="btn-add-delegate">Nombrar suplente</button></div>`
                : ''
            }
            <div class="data-table-wrap">
              <table class="data-table">
                <thead><tr><th>Aprobador</th><th>Suplente</th><th>Inicio</th><th>Fin</th><th>Estado</th></tr></thead>
                <tbody>
                  ${
                    delegates.length
                      ? delegates
                          .map(
                            (dl) => `<tr>
                              <td>${window.UI.esc(dl.delegator_name || dl.delegator_username)}</td>
                              <td><strong>${window.UI.esc(dl.delegate_name || dl.delegate_username)}</strong></td>
                              <td>${window.UI.esc(dl.start_date)}</td>
                              <td>${window.UI.esc(dl.end_date)}</td>
                              <td>${dl.active ? window.UI.semBadge('verde', 'Vigente') : window.UI.semBadge('gris', 'Inactivo')}</td>
                            </tr>`
                          )
                          .join('')
                      : '<tr><td colspan="5" class="muted">Sin suplentes registrados.</td></tr>'
                  }
                </tbody>
              </table>
            </div>
          </div>
        </div>
      `;

      const addDel = el.querySelector('#btn-add-delegate');
      if (addDel) {
        addDel.addEventListener('click', async () => {
          const delegate_user_id = el.querySelector('#del-user').value;
          const start_date = el.querySelector('#del-from').value;
          const end_date = el.querySelector('#del-to').value;
          if (!start_date || !end_date) {
            window.App.toast('Indica fechas de vigencia.', 'error');
            return;
          }
          const auth = await window.App.promptProtectedAction({
            title: 'Nombrar suplente de aprobación',
            summaryHtml: `Lo que apruebe el suplente del ${window.UI.esc(start_date)} al ${window.UI.esc(end_date)} quedará registrado a su nombre en la bitácora.`,
            confirmLabel: 'Guardar suplente',
          });
          if (!auth) return;
          try {
            await window.API.saveDelegate({ delegate_user_id, start_date, end_date, password: auth.password, reason: auth.reason });
            window.App.toast('Suplente guardado.', 'success');
            this.renderPermisos(el);
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      }
    },

    /* ---- 3. Bitácora inalterable ---- */
    async renderBitacora(el) {
      const f = this.state.auditFilters;
      const res = await window.API.getAuditLog(f, 'cfg_tab');
      const logs = Array.isArray(res) ? res : (res && (res.logs || res.entries || res.rows)) || [];

      el.innerHTML = `
        <div class="card">
          <div class="card-header">
            <h3 class="card-title">Bitácora inalterable</h3>
            <div class="row-gap">
              <a class="btn btn-xs" href="${window.API.exportAuditLogUrl(f, 'csv')}" target="_blank" rel="noopener">Exportar CSV</a>
              <a class="btn btn-xs" href="${window.API.exportAuditLogUrl(f, 'xlsx')}" target="_blank" rel="noopener">Exportar Excel</a>
            </div>
          </div>

          <div class="toolbar-row" style="margin-bottom:12px;">
            <input type="text" id="aud-user" placeholder="Usuario" value="${window.UI.esc(f.username)}">
            <input type="text" id="aud-field" placeholder="Campo" value="${window.UI.esc(f.field)}">
            <input type="date" id="aud-from" value="${window.UI.esc(f.date_from)}">
            <input type="date" id="aud-to" value="${window.UI.esc(f.date_to)}">
            <button type="button" class="btn btn-sm btn-primary" id="aud-filter-btn">Filtrar</button>
          </div>

          <div class="data-table-wrap">
            <table class="data-table">
              <thead>
                <tr>
                  <th>Fecha y hora</th>
                  <th>Usuario</th>
                  <th>Producto</th>
                  <th>Campo</th>
                  <th>Valor anterior</th>
                  <th>Valor nuevo</th>
                  <th>Motivo</th>
                </tr>
              </thead>
              <tbody>
                ${
                  logs.length
                    ? logs
                        .map(
                          (l) => `<tr>
                            <td style="white-space:nowrap;">${window.UI.esc(l.created_at || l.timestamp)}</td>
                            <td><strong>${window.UI.esc(l.username)}</strong></td>
                            <td>${window.UI.esc(l.product_sku || l.product_id || '—')}</td>
                            <td>${window.UI.esc(l.field || l.action)}</td>
                            <td>${window.UI.esc(l.old_value ?? '—')}</td>
                            <td><strong>${window.UI.esc(l.new_value ?? '—')}</strong></td>
                            <td>${window.UI.esc(l.reason || '—')}</td>
                          </tr>`
                        )
                        .join('')
                    : '<tr><td colspan="7" class="muted">Sin registros en la bitácora para estos filtros.</td></tr>'
                }
              </tbody>
            </table>
          </div>
        </div>
      `;

      el.querySelector('#aud-filter-btn').addEventListener('click', () => {
        this.state.auditFilters = {
          username: el.querySelector('#aud-user').value.trim(),
          field: el.querySelector('#aud-field').value.trim(),
          date_from: el.querySelector('#aud-from').value,
          date_to: el.querySelector('#aud-to').value,
        };
        this.renderBitacora(el);
      });
    },

    /* ---- 4. Carga masiva desde Excel ---- */
    renderCargaMasiva(el) {
      const canImport = window.App.hasRole(['compras', 'direccion', 'gerente_comercial', 'administrador']);
      el.innerHTML = `
        <div class="card">
          <div class="card-header"><h3 class="card-title">Carga masiva de datos maestros desde Excel</h3></div>
          ${
            canImport
              ? `<div class="stack-md" style="max-width:480px;">
                  <div class="field-group">
                    <label for="imp-file">Archivo Excel (.xlsx)</label>
                    <input type="file" id="imp-file" accept=".xlsx">
                  </div>
                  <div class="field-group">
                    <label for="imp-reason">Motivo (una línea, obligatorio)</label>
                    <input type="text" id="imp-reason" required>
                  </div>
                  <div class="field-group">
                    <label for="imp-pass">Contraseña personal</label>
                    <input type="password" id="imp-pass" required>
                  </div>
                  <div id="imp-result"></div>
                  <div><button type="button" class="btn btn-primary btn-sm" id="imp-submit">Importar archivo</button></div>
                </div>`
              : '<div class="muted">Tu rol no tiene permiso para carga masiva.</div>'
          }
        </div>
      `;

      const btn = el.querySelector('#imp-submit');
      if (btn) {
        btn.addEventListener('click', async () => {
          const file = el.querySelector('#imp-file').files[0];
          const reason = el.querySelector('#imp-reason').value.trim();
          const password = el.querySelector('#imp-pass').value;
          const resBox = el.querySelector('#imp-result');
          if (!file || !reason || !password) {
            resBox.innerHTML = '<div class="form-error">Selecciona un archivo .xlsx y captura motivo y contraseña.</div>';
            return;
          }
          try {
            const res = await window.API.importExcel(file, password, reason);
            resBox.innerHTML = `<div class="card" style="background:var(--green-soft);border-color:var(--green-border);padding:10px;">Importación completada: ${window.UI.num(res.updated ?? res.imported ?? 0, 0)} registros actualizados.</div>`;
            window.App.toast('Carga masiva aplicada.', 'success');
          } catch (err) {
            resBox.innerHTML = `<div class="form-error">${window.UI.esc(err.message)}</div>`;
          }
        });
      }
    },

    /* ---- 5. Bandeja de Datos pendientes / Sin certificar ---- */
    async renderPendientes(el) {
      const res = await window.API.getCertifications('cfg_tab');
      const items = Array.isArray(res) ? res : (res && (res.items || res.pending || res.products)) || [];
      const canCertify = window.App.hasRole(['compras', 'direccion', 'gerente_comercial']);

      el.innerHTML = `
        <div class="card">
          <div class="card-header">
            <h3 class="card-title">Datos pendientes / Sin certificar</h3>
            ${window.UI.semBadge(items.length ? 'gris' : 'verde', `${items.length} pendientes`)}
          </div>
          ${
            items.length
              ? `<div class="data-table-wrap"><table class="data-table">
                  <thead>
                    <tr>
                      <th>Producto</th>
                      <th>Proveedor</th>
                      <th>Campos faltantes o sin certificar</th>
                      ${canCertify ? '<th>Acción</th>' : ''}
                    </tr>
                  </thead>
                  <tbody>
                    ${items
                      .map(
                        (it) => `<tr>
                          <td><strong>${window.UI.esc(it.name || it.product_name)}</strong> <span class="prod-sku">${window.UI.esc(it.sku || '')}</span></td>
                          <td>${window.UI.esc(it.supplier_name || '')}</td>
                          <td>${(it.missing_fields || it.uncertified_fields || []).map((f) => `<span class="pill">${window.UI.esc(f)}</span>`).join(' ')}</td>
                          ${
                            canCertify
                              ? `<td><button type="button" class="btn btn-xs btn-primary js-cert-btn" data-pid="${window.UI.esc(it.product_id || it.id)}" data-name="${window.UI.esc(it.name || it.sku)}" data-fields="${window.UI.esc((it.missing_fields || it.uncertified_fields || []).join(','))}">Certificar</button></td>`
                              : ''
                          }
                        </tr>`
                      )
                      .join('')}
                  </tbody>
                </table></div>`
              : '<div class="empty-state"><div class="empty-state-title">Todos los datos maestros están certificados</div></div>'
          }
        </div>
      `;

      el.querySelectorAll('.js-cert-btn').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const pid = btn.getAttribute('data-pid');
          const name = btn.getAttribute('data-name');
          const fields = (btn.getAttribute('data-fields') || '').split(',').filter(Boolean);
          const auth = await window.App.promptProtectedAction({
            title: `Certificar datos · ${name}`,
            summaryHtml: `Se certificarán los campos: <strong>${window.UI.esc(fields.join(', ') || 'Todos')}</strong> con tu usuario y fecha.`,
            confirmLabel: 'Certificar',
          });
          if (!auth) return;
          try {
            await window.API.certifyProduct({ product_id: pid, fields, password: auth.password, reason: auth.reason });
            window.App.toast('Datos certificados.', 'success');
            this.renderPendientes(el);
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      });
    },

    /* ---- 6. Modo sandbox, conexiones solo lectura y fotos ---- */
    async renderSandbox(el) {
      const [syncRes, sbRes] = await Promise.all([
        window.API.getSyncStatus('cfg_sync').catch(() => null),
        window.API.getSandboxLog('cfg_tab').catch(() => ({})),
      ]);
      const syncStatus = syncRes || (sbRes && sbRes.connections_status) || {};
      const conns = syncStatus.connections || {};
      const lastRun = syncStatus.last_sync_run || null;
      const stats = (lastRun && lastRun.summary && lastRun.summary.stats) || {};
      const ps = (sbRes && sbRes.photos_sync) || {};
      const docs = Array.isArray(sbRes && sbRes.docs) ? sbRes.docs : [];
      const canExtract = window.App.hasRole(['direccion', 'compras', 'administrador']);

      const connRows = [
        {
          name: (conns.smuebleria && conns.smuebleria.name) || 'SMueblería ERP',
          status: (conns.smuebleria && conns.smuebleria.status) || 'sin_datos',
          detail: conns.smuebleria && conns.smuebleria.distinct_skus
            ? `${window.UI.num(conns.smuebleria.distinct_skus, 0)} claves · ${conns.smuebleria.last_sync_at || ''}`
            : (conns.smuebleria && conns.smuebleria.operation) || '—',
        },
        {
          name: (conns.lppt_sheets && conns.lppt_sheets.name) || 'LPPT PROVEDORES (Google Sheets + CSV)',
          status: (conns.lppt_sheets && conns.lppt_sheets.status) || 'sin_datos',
          detail: conns.lppt_sheets && conns.lppt_sheets.principal_rows !== undefined
            ? `${window.UI.num(conns.lppt_sheets.principal_rows, 0)} líneas OC · ${window.UI.num(conns.lppt_sheets.price_list_skus || 0, 0)} precios`
            : '—',
        },
        {
          name: (conns.github_photos && conns.github_photos.name) || 'GitHub MCP-REPOCITORIO (fotos)',
          status: (conns.github_photos && conns.github_photos.status) || 'pendiente',
          detail: `${window.UI.esc((conns.github_photos && conns.github_photos.repo) || ps.repo || 'ikerreyna3942-debug/MCP-REPOCITORIO')} · ${window.UI.num((conns.github_photos && conns.github_photos.indexed_files) || ps.indexed_count || 0, 0)} archivos`,
        },
        {
          name: (conns.cotizacion_photos && conns.cotizacion_photos.name) || 'Carpeta local Cotizacipón (RAM)',
          status: (conns.cotizacion_photos && conns.cotizacion_photos.status) || 'listo',
          detail: `${window.UI.num((conns.cotizacion_photos && conns.cotizacion_photos.indexed_files) || ps.local_indexed_files || 0, 0)} archivos en RAM · ${window.UI.num(stats.photos_matched_local_cotizacion || 0, 0)} claves empatadas`,
        },
        {
          name: 'Odoo 19',
          status: (conns.odoo19 && conns.odoo19.status) || 'sin_credenciales',
          detail: (conns.odoo19 && conns.odoo19.message) || 'Sin credenciales configuradas',
        },
      ];

      const statusBadge = (st) => {
        const s = String(st || '').toLowerCase();
        if (s === 'conectado' || s === 'ok' || s === 'listo') return window.UI.semBadge('verde', st);
        if (s === 'pendiente') return window.UI.semBadge('ambar', st);
        if (s === 'error') return window.UI.semBadge('rojo', st);
        return window.UI.semBadge('gris', st === 'sin_credenciales' ? 'Sin credenciales' : st || 'Sin datos');
      };

      el.innerHTML = `
        <div class="stack-lg">
          <div class="card">
            <div class="card-header">
              <div>
                <h3 class="card-title">Conexiones en solo lectura y modo sandbox</h3>
                <div class="muted" style="font-size:12px;">Extracción externa en solo lectura · Escrituras externas bloqueadas (sandbox local)</div>
              </div>
              <div class="row-gap">
                ${canExtract ? '<button type="button" class="btn btn-sm btn-primary" id="sb-extract-live">Extraer datos en vivo</button>' : ''}
                <button type="button" class="btn btn-sm" id="sb-sync-photos">Refrescar fotos</button>
              </div>
            </div>

            <div class="kv-grid" style="margin-bottom:14px;">
              <div class="kv-item"><div class="kv-label">Productos activos en BD</div><div class="kv-value num">${window.UI.num(syncStatus.active_products_in_db ?? stats.products_synced ?? 0, 0)}</div></div>
              <div class="kv-item"><div class="kv-label">Líneas OC abiertas (LPPT)</div><div class="kv-value num">${window.UI.num(stats.lppt_po_lines ?? 0, 0)}</div></div>
              <div class="kv-item"><div class="kv-label">OC vencidas &gt; 90 días</div><div class="kv-value num" style="${(stats.lppt_po_overdue_90d_lines || 0) > 0 ? 'color:var(--red);' : ''}">${window.UI.num(stats.lppt_po_overdue_90d_lines ?? 0, 0)}</div></div>
              <div class="kv-item"><div class="kv-label">Última extracción</div><div class="kv-value">${window.UI.esc((lastRun && lastRun.finished_at) || '—')}</div></div>
            </div>

            <div class="data-table-wrap">
              <table class="data-table">
                <thead>
                  <tr>
                    <th>Fuente</th>
                    <th>Modo</th>
                    <th>Estado</th>
                    <th>Detalle</th>
                  </tr>
                </thead>
                <tbody>
                  ${connRows
                    .map(
                      (r) => `<tr>
                        <td><strong>${window.UI.esc(r.name)}</strong></td>
                        <td><span class="pill">Solo lectura</span></td>
                        <td>${statusBadge(r.status)}</td>
                        <td style="font-size:12.5px;">${window.UI.esc(r.detail)}</td>
                      </tr>`
                    )
                    .join('')}
                </tbody>
              </table>
            </div>
          </div>

          <div class="card">
            <div class="card-header"><h3 class="card-title">Documentos generados en modo sandbox</h3></div>
            ${
              docs.length
                ? `<div class="data-table-wrap"><table class="data-table">
                    <thead><tr><th>Fecha</th><th>Tipo</th><th>Referencia</th><th>Usuario</th><th>Detalle</th></tr></thead>
                    <tbody>${docs
                      .map(
                        (d) => `<tr>
                          <td style="white-space:nowrap;">${window.UI.esc(d.created_at || '')}</td>
                          <td><span class="pill">${window.UI.esc(d.doc_type || d.type)}</span></td>
                          <td><strong>${window.UI.esc(d.ref || d.id)}</strong></td>
                          <td>${window.UI.esc(d.username || '')}</td>
                          <td style="font-size:12px;">${window.UI.esc(typeof d.payload === 'string' ? d.payload : JSON.stringify(d.summary || d.payload || ''))}</td>
                        </tr>`
                      )
                      .join('')}</tbody>
                  </table></div>`
                : '<div class="muted">Sin documentos simulados registrados aún.</div>'
            }
          </div>
        </div>
      `;

      const extBtn = el.querySelector('#sb-extract-live');
      if (extBtn) {
        extBtn.addEventListener('click', async () => {
          extBtn.disabled = true;
          extBtn.textContent = 'Extrayendo…';
          try {
            const r = await window.API.extractLiveData();
            window.App.toast(`Extracción completada (${window.UI.num(r.recomputed_products ?? 0, 0)} productos recalculados).`, 'success');
            await this.renderSandbox(el);
          } catch (err) {
            window.App.toast(err.message, 'error');
            extBtn.disabled = false;
            extBtn.textContent = 'Extraer datos en vivo';
          }
        });
      }

      el.querySelector('#sb-sync-photos').addEventListener('click', async () => {
        try {
          const r = await window.API.syncPhotos();
          window.App.toast(
            `Fotos sincronizadas: ${window.UI.num(r.matched_products ?? 0, 0)} productos (${window.UI.num(r.matched_github ?? 0, 0)} GitHub · ${window.UI.num(r.matched_local ?? 0, 0)} Cotizacipón).`,
            'success'
          );
          await this.renderSandbox(el);
        } catch (err) {
          window.App.toast(err.message, 'error');
        }
      });
    },
  };

  window.ConfiguracionView = ConfiguracionView;
})(window);
