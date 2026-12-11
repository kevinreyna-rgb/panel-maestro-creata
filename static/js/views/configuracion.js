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
          <button type="button" class="tab-btn ${this.state.tab === 'catalogos' ? 'active' : ''}" data-tab="catalogos">Catálogos y comunicados</button>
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
        else if (this.state.tab === 'catalogos') await this.renderCatalogos(body);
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
      const [uRes, dRes, stRes] = await Promise.all([
        window.API.getUsers().catch(() => ({ users: [], roles: [] })),
        window.API.getDelegates().catch(() => ({ delegates: [] })),
        window.API.getStoreExceptions().catch(() => ({ stores: [] })),
      ]);
      const users = Array.isArray(uRes) ? uRes : (uRes && uRes.users) || [];
      const roles = (uRes && uRes.roles) || [
        { key: 'direccion', label: 'Dirección' },
        { key: 'compras', label: 'Compras' },
        { key: 'gerente_comercial', label: 'Gerente comercial' },
        { key: 'gerente_tienda', label: 'Gerente de tienda' },
        { key: 'almacen', label: 'Almacén' },
        { key: 'administrador', label: 'Administrador del sistema' },
        { key: 'asesor_ventas', label: 'Asesor de ventas' },
      ];
      const stores = (stRes && stRes.stores) || [];
      const delegates = Array.isArray(dRes) ? dRes : (dRes && dRes.delegates) || [];
      const canManageUsers = window.App.hasRole(['administrador']);
      const canDelegate = window.App.hasRole(['direccion', 'gerente_comercial', 'administrador']);

      el.innerHTML = `
        <div class="stack-lg">
          <div class="card">
            <div class="card-header"><h3 class="card-title">Usuarios y roles</h3></div>
            <div class="data-table-wrap">
              <table class="data-table">
                <thead><tr><th>Usuario</th><th>Nombre</th><th>Rol</th><th>Tienda</th><th>Estado</th>${canManageUsers ? '<th>Acción</th>' : ''}</tr></thead>
                <tbody>
                  ${users
                    .map(
                      (u) => `<tr>
                        <td><strong>${window.UI.esc(u.username)}</strong></td>
                        <td>${window.UI.esc(u.full_name || '')}</td>
                        <td>
                          ${
                            canManageUsers
                              ? `<select class="js-u-role" data-uid="${window.UI.esc(u.id)}">${roles.map((ro) => `<option value="${window.UI.esc(ro.key)}" ${u.role === ro.key ? 'selected' : ''}>${window.UI.esc(ro.label)}</option>`).join('')}</select>`
                              : `<span class="pill">${window.UI.esc(u.role_label || u.role)}</span>`
                          }
                        </td>
                        <td>
                          ${
                            canManageUsers
                              ? `<select class="js-u-store" data-uid="${window.UI.esc(u.id)}"><option value="">Todas</option>${stores.map((s) => `<option value="${window.UI.esc(s.id)}" ${String(u.store_id || '') === String(s.id) ? 'selected' : ''}>${window.UI.esc(s.name)}</option>`).join('')}</select>`
                              : window.UI.esc(u.store_name || 'Todas')
                          }
                        </td>
                        <td>
                          ${
                            canManageUsers
                              ? `<select class="js-u-active" data-uid="${window.UI.esc(u.id)}"><option value="1" ${u.active !== false ? 'selected' : ''}>Activo</option><option value="0" ${u.active === false ? 'selected' : ''}>Inactivo</option></select>`
                              : (u.active !== false ? window.UI.semBadge('verde', 'Activo') : window.UI.semBadge('gris', 'Inactivo'))
                          }
                        </td>
                        ${
                          canManageUsers
                            ? `<td><button type="button" class="btn btn-xs btn-primary js-save-user" data-uid="${window.UI.esc(u.id)}" data-uname="${window.UI.esc(u.username)}">Guardar</button></td>`
                            : ''
                        }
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
                        ${users.filter((u) => u.active !== false).map((u) => `<option value="${window.UI.esc(u.id)}">${window.UI.esc(u.full_name || u.username)} (${window.UI.esc(u.role_label || u.role)})</option>`).join('')}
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
                <thead><tr><th>Aprobador</th><th>Suplente</th><th>Inicio</th><th>Fin</th><th>Estado</th>${canDelegate ? '<th>Acción</th>' : ''}</tr></thead>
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
                              ${
                                canDelegate
                                  ? `<td>${dl.active ? `<button type="button" class="btn btn-xs btn-danger js-deact-del" data-did="${window.UI.esc(dl.id)}">Desactivar</button>` : '—'}</td>`
                                  : ''
                              }
                            </tr>`
                          )
                          .join('')
                      : `<tr><td colspan="${canDelegate ? 6 : 5}" class="muted">Sin suplentes registrados.</td></tr>`
                  }
                </tbody>
              </table>
            </div>
          </div>
        </div>
      `;

      el.querySelectorAll('.js-save-user').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const uid = btn.getAttribute('data-uid');
          const uname = btn.getAttribute('data-uname');
          const role = el.querySelector(`.js-u-role[data-uid="${uid}"]`).value;
          const storeVal = el.querySelector(`.js-u-store[data-uid="${uid}"]`).value;
          const active = el.querySelector(`.js-u-active[data-uid="${uid}"]`).value === '1';
          const auth = await window.App.promptProtectedAction({
            title: `Actualizar usuario · ${uname}`,
            summaryHtml: `Rol: <strong>${window.UI.esc(role)}</strong> · Estado: <strong>${active ? 'Activo' : 'Inactivo'}</strong>.`,
            confirmLabel: 'Guardar',
          });
          if (!auth) return;
          try {
            await window.API.saveUser({
              id: Number(uid),
              role,
              store_id: storeVal ? Number(storeVal) : null,
              active,
              password: auth.password,
              reason: auth.reason,
            });
            window.App.toast('Usuario actualizado.', 'success');
            this.renderPermisos(el);
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      });

      el.querySelectorAll('.js-deact-del').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const did = btn.getAttribute('data-did');
          const auth = await window.App.promptProtectedAction({
            title: 'Desactivar suplente',
            summaryHtml: `Se desactivará la suplencia #${window.UI.esc(did)}.`,
            confirmLabel: 'Desactivar',
            danger: true,
          });
          if (!auth) return;
          try {
            await window.API.saveDelegate({ id: Number(did), action: 'deactivate', password: auth.password, reason: auth.reason });
            window.App.toast('Suplente desactivado.', 'success');
            this.renderPermisos(el);
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      });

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

    /* ---- 5b. Catálogos controlados y comunicados automáticos ---- */
    async renderCatalogos(el) {
      const [charRes, topRes, excRes, commRes] = await Promise.all([
        window.API.getCharacteristics('cfg_char').catch(() => ({ characteristics: [], can_edit: false })),
        window.API.getTopSubcategories('cfg_top').catch(() => ({ subcategories: [], can_edit: false })),
        window.API.getStoreExceptions('cfg_exc').catch(() => ({ exceptions: [], stores: [], can_edit: false })),
        window.API.getCommunications('cfg_comm').catch(() => ({ communications: [], preferences: [], can_edit: false })),
      ]);

      const chars = charRes.characteristics || [];
      const canEditChar = Boolean(charRes.can_edit);
      const topSubs = topRes.subcategories || [];
      const canEditTop = Boolean(topRes.can_edit);
      const excs = excRes.exceptions || [];
      const stores = excRes.stores || [];
      const canEditExc = Boolean(excRes.can_edit);
      const prefs = commRes.preferences || [];
      const comms = commRes.communications || [];
      const canEditComm = Boolean(commRes.can_edit);

      el.innerHTML = `
        <div class="stack-lg">
          <!-- Catálogo de características -->
          <div class="card">
            <div class="card-header"><h3 class="card-title">Catálogo de características del producto</h3></div>
            ${
              canEditChar
                ? `<div class="toolbar-row" style="margin-bottom:12px;">
                    <input type="text" id="cat-char-name" placeholder="Nombre de característica">
                    <input type="text" id="cat-char-desc" placeholder="Descripción">
                    <button type="button" class="btn btn-sm btn-primary" id="btn-add-char">Agregar</button>
                  </div>`
                : ''
            }
            <div class="data-table-wrap">
              <table class="data-table">
                <thead><tr><th>Característica</th><th>Descripción</th><th>Estado</th>${canEditChar ? '<th>Acción</th>' : ''}</tr></thead>
                <tbody>
                  ${
                    chars.length
                      ? chars
                          .map(
                            (ch) => `<tr>
                              <td><strong>${window.UI.esc(ch.name)}</strong></td>
                              <td>${window.UI.esc(ch.description || '—')}</td>
                              <td>${ch.active ? window.UI.semBadge('verde', 'Activa') : window.UI.semBadge('gris', 'Inactiva')}</td>
                              ${canEditChar ? `<td>${ch.active ? `<button type="button" class="btn btn-xs btn-danger js-deact-char" data-cid="${window.UI.esc(ch.id)}">Desactivar</button>` : '—'}</td>` : ''}
                            </tr>`
                          )
                          .join('')
                      : `<tr><td colspan="${canEditChar ? 4 : 3}" class="muted">Sin características registradas.</td></tr>`
                  }
                </tbody>
              </table>
            </div>
          </div>

          <!-- Subcategorías de Top -->
          <div class="card">
            <div class="card-header"><h3 class="card-title">Subcategorías de Top (tamaño 2 a 8)</h3></div>
            <div class="data-table-wrap">
              <table class="data-table">
                <thead><tr><th>Categoría</th><th>Subcategoría de Top</th><th class="num">Propuesto</th><th class="num">Tamaño Top</th>${canEditTop ? '<th>Acción</th>' : ''}</tr></thead>
                <tbody>
                  ${
                    topSubs.length
                      ? topSubs
                          .map(
                            (sc) => `<tr>
                              <td>${window.UI.esc(sc.category || '')}</td>
                              <td><strong>${window.UI.esc(sc.name)}</strong></td>
                              <td class="num muted">${window.UI.num(sc.auto_proposed_size, 0)}</td>
                              <td class="num">
                                ${canEditTop ? `<input type="number" class="js-top-size" data-scid="${window.UI.esc(sc.id)}" value="${window.UI.esc(sc.top_size)}" min="2" max="8" style="width:70px;text-align:right;">` : window.UI.num(sc.top_size, 0)}
                              </td>
                              ${canEditTop ? `<td><button type="button" class="btn btn-xs btn-primary js-save-top-size" data-scid="${window.UI.esc(sc.id)}" data-name="${window.UI.esc(sc.name)}">Guardar</button></td>` : ''}
                            </tr>`
                          )
                          .join('')
                      : `<tr><td colspan="${canEditTop ? 5 : 4}" class="muted">Sin subcategorías de Top configuradas.</td></tr>`
                  }
                </tbody>
              </table>
            </div>
          </div>

          <!-- Excepciones por tienda -->
          <div class="card">
            <div class="card-header"><h3 class="card-title">Excepciones por tienda</h3></div>
            ${
              canEditExc
                ? `<div class="toolbar-row" style="margin-bottom:12px;">
                    <input type="text" id="exc-sku" placeholder="Clave de producto">
                    <select id="exc-store">${stores.map((s) => `<option value="${window.UI.esc(s.id)}">${window.UI.esc(s.name)}</option>`).join('')}</select>
                    <select id="exc-type"><option value="include">Incluir</option><option value="exclude">Excluir</option></select>
                    <input type="date" id="exc-exp" title="Fecha de vencimiento">
                    <button type="button" class="btn btn-sm btn-primary" id="btn-add-exc">Guardar excepción</button>
                  </div>`
                : ''
            }
            <div class="data-table-wrap">
              <table class="data-table">
                <thead><tr><th>Producto</th><th>Tienda</th><th>Tipo</th><th>Vencimiento</th><th>Motivo</th><th>Estado</th>${canEditExc ? '<th>Acción</th>' : ''}</tr></thead>
                <tbody>
                  ${
                    excs.length
                      ? excs
                          .map(
                            (ex) => `<tr>
                              <td><strong>${window.UI.esc(ex.product_name || ex.sku)}</strong> <span class="prod-sku">${window.UI.esc(ex.sku || '')}</span></td>
                              <td>${window.UI.esc(ex.store_name || ex.store_code)}</td>
                              <td><span class="pill">${ex.exception_type === 'include' ? 'Incluir' : 'Excluir'}</span></td>
                              <td>${window.UI.esc(ex.expires_at || 'Sin vencimiento')}</td>
                              <td>${window.UI.esc(ex.reason || '—')}</td>
                              <td>${ex.active ? window.UI.semBadge('verde', 'Vigente') : window.UI.semBadge('gris', 'Inactiva')}</td>
                              ${canEditExc ? `<td>${ex.active ? `<button type="button" class="btn btn-xs btn-danger js-deact-exc" data-eid="${window.UI.esc(ex.id)}">Desactivar</button>` : '—'}</td>` : ''}
                            </tr>`
                          )
                          .join('')
                      : `<tr><td colspan="${canEditExc ? 7 : 6}" class="muted">Sin excepciones por tienda registradas.</td></tr>`
                  }
                </tbody>
              </table>
            </div>
          </div>

          <!-- Comunicados automáticos (7 eventos) -->
          <div class="card">
            <div class="card-header">
              <h3 class="card-title">Comunicados automáticos</h3>
              ${canEditComm ? '<button type="button" class="btn btn-sm btn-primary" id="btn-save-comm-prefs">Guardar preferencias</button>' : ''}
            </div>
            <div class="data-table-wrap">
              <table class="data-table">
                <thead><tr><th>Evento</th><th>Destinatarios</th><th>Activo</th></tr></thead>
                <tbody>
                  ${prefs
                    .map(
                      (pf) => `<tr>
                        <td><strong>${window.UI.esc(pf.label || pf.event_key)}</strong></td>
                        <td>${(pf.recipients_roles || []).map((r) => `<span class="pill">${window.UI.esc(r)}</span>`).join(' ')}</td>
                        <td><input type="checkbox" class="js-comm-chk" data-ekey="${window.UI.esc(pf.event_key)}" ${pf.enabled ? 'checked' : ''} ${canEditComm ? '' : 'disabled'}></td>
                      </tr>`
                    )
                    .join('')}
                </tbody>
              </table>
            </div>
            ${
              comms.length
                ? `<div style="margin-top:14px;">
                    <h4 style="margin:0 0 8px;">Comunicados recientes</h4>
                    <div class="data-table-wrap"><table class="data-table">
                      <thead><tr><th>Fecha</th><th>Evento</th><th>Destinatarios</th><th>Asunto</th></tr></thead>
                      <tbody>${comms
                        .slice(0, 15)
                        .map(
                          (cm) => `<tr>
                            <td style="white-space:nowrap;">${window.UI.esc(cm.created_at || '')}</td>
                            <td><span class="pill">${window.UI.esc(cm.event_type || cm.channel || '—')}</span></td>
                            <td>${window.UI.esc(cm.recipients || '—')}</td>
                            <td>${window.UI.esc(cm.subject || cm.title || '—')}</td>
                          </tr>`
                        )
                        .join('')}</tbody>
                    </table></div>
                  </div>`
                : ''
            }
          </div>
        </div>
      `;

      // Bindings Catálogo de características
      const addChar = el.querySelector('#btn-add-char');
      if (addChar) {
        addChar.addEventListener('click', async () => {
          const name = (el.querySelector('#cat-char-name').value || '').trim();
          const description = (el.querySelector('#cat-char-desc').value || '').trim();
          if (!name) return;
          try {
            await window.API.saveCharacteristic({ name, description });
            window.App.toast('Característica guardada.', 'success');
            this.renderCatalogos(el);
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      }
      el.querySelectorAll('.js-deact-char').forEach((btn) => {
        btn.addEventListener('click', async () => {
          try {
            await window.API.saveCharacteristic({ id: Number(btn.getAttribute('data-cid')), action: 'deactivate' });
            window.App.toast('Característica desactivada.', 'success');
            this.renderCatalogos(el);
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      });

      // Bindings Subcategorías de Top
      el.querySelectorAll('.js-save-top-size').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const scid = btn.getAttribute('data-scid');
          const name = btn.getAttribute('data-name');
          const top_size = Number(el.querySelector(`.js-top-size[data-scid="${scid}"]`).value);
          const auth = await window.App.promptProtectedAction({
            title: `Tamaño Top · ${name}`,
            summaryHtml: `Nuevo tamaño Top para <strong>${window.UI.esc(name)}</strong>: <strong>${top_size}</strong>.`,
            confirmLabel: 'Guardar',
          });
          if (!auth) return;
          try {
            await window.API.saveTopSubcategory({ id: Number(scid), top_size, password: auth.password, reason: auth.reason });
            window.App.toast('Tamaño Top actualizado.', 'success');
            this.renderCatalogos(el);
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      });

      // Bindings Excepciones por tienda
      const addExc = el.querySelector('#btn-add-exc');
      if (addExc) {
        addExc.addEventListener('click', async () => {
          const sku = (el.querySelector('#exc-sku').value || '').trim();
          const store_id = Number(el.querySelector('#exc-store').value);
          const exception_type = el.querySelector('#exc-type').value;
          const expires_at = el.querySelector('#exc-exp').value || null;
          if (!sku) {
            window.App.toast('Captura la clave del producto.', 'error');
            return;
          }
          const auth = await window.App.promptProtectedAction({
            title: 'Excepción por tienda',
            summaryHtml: `Clave <strong>${window.UI.esc(sku)}</strong> · Tipo: <strong>${exception_type === 'include' ? 'Incluir' : 'Excluir'}</strong>.`,
            confirmLabel: 'Guardar excepción',
          });
          if (!auth) return;
          try {
            await window.API.saveStoreException({ sku, store_id, exception_type, expires_at, password: auth.password, reason: auth.reason });
            window.App.toast('Excepción guardada.', 'success');
            this.renderCatalogos(el);
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      }
      el.querySelectorAll('.js-deact-exc').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const eid = Number(btn.getAttribute('data-eid'));
          const auth = await window.App.promptProtectedAction({
            title: 'Desactivar excepción por tienda',
            summaryHtml: `Se desactivará la excepción #${eid}.`,
            confirmLabel: 'Desactivar',
            danger: true,
          });
          if (!auth) return;
          try {
            await window.API.saveStoreException({ id: eid, action: 'deactivate', password: auth.password, reason: auth.reason });
            window.App.toast('Excepción desactivada.', 'success');
            this.renderCatalogos(el);
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      });

      // Bindings Comunicados automáticos
      const saveComm = el.querySelector('#btn-save-comm-prefs');
      if (saveComm) {
        saveComm.addEventListener('click', async () => {
          const updatedPrefs = prefs.map((pf) => {
            const chk = el.querySelector(`.js-comm-chk[data-ekey="${pf.event_key}"]`);
            return {
              event_key: pf.event_key,
              enabled: chk ? chk.checked : Boolean(pf.enabled),
              recipients_roles: pf.recipients_roles || [],
            };
          });
          const auth = await window.App.promptProtectedAction({
            title: 'Guardar preferencias de comunicados',
            summaryHtml: 'Se actualizarán las preferencias de los 7 eventos de comunicados automáticos.',
            confirmLabel: 'Guardar preferencias',
          });
          if (!auth) return;
          try {
            await window.API.saveCommunications({ preferences: updatedPrefs, password: auth.password, reason: auth.reason });
            window.App.toast('Preferencias de comunicados guardadas.', 'success');
            this.renderCatalogos(el);
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      }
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
