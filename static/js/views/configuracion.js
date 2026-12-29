/* ==========================================================================
   views/configuracion.js — Parámetros (con vista previa de impacto),
   Permisos y suplentes, Bitácora inalterable, Carga masiva Excel, Bandeja de
   datos pendientes / Sin certificar y Estado sandbox / fotos MCP-REPOCITORIO
   ========================================================================== */

(function (window) {
  'use strict';

  const cssEsc = (v) => (typeof CSS !== 'undefined' && typeof CSS.escape === 'function' ? CSS.escape(String(v ?? '')) : String(v ?? '').replace(/["\\]/g, '\\$&'));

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
      if (this.state.tab === 'sandbox' && !window.App.isSystemOwner()) {
        this.state.tab = 'parametros';
      }
      this.renderShell();
      await this.loadActiveTab();
    },

    renderShell() {
      const c = this.container;
      const isOwner = window.App.isSystemOwner();
      c.innerHTML = `
        <div class="tabs-bar" id="cfg-tabs">
          <button type="button" class="tab-btn ${this.state.tab === 'parametros' ? 'active' : ''}" data-tab="parametros">Parámetros</button>
          <button type="button" class="tab-btn ${this.state.tab === 'permisos' ? 'active' : ''}" data-tab="permisos">Permisos y suplentes</button>
          <button type="button" class="tab-btn ${this.state.tab === 'bitacora' ? 'active' : ''}" data-tab="bitacora">Bitácora</button>
          <button type="button" class="tab-btn ${this.state.tab === 'carga' ? 'active' : ''}" data-tab="carga">Carga masiva</button>
          <button type="button" class="tab-btn ${this.state.tab === 'pendientes' ? 'active' : ''}" data-tab="pendientes">Datos pendientes / Sin certificar</button>
          <button type="button" class="tab-btn ${this.state.tab === 'proveedores' ? 'active' : ''}" data-tab="proveedores">Proveedores</button>
          <button type="button" class="tab-btn ${this.state.tab === 'catalogos' ? 'active' : ''}" data-tab="catalogos">Catálogos y comunicados</button>
          ${isOwner ? `<button type="button" class="tab-btn ${this.state.tab === 'sandbox' ? 'active' : ''}" data-tab="sandbox">Modo sandbox y fotos</button>` : ''}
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
        else if (this.state.tab === 'proveedores') await this.renderProveedores(body);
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
                      <td style="max-width:340px;">${window.UI.esc(p.description || '')}</td>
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
        el.querySelector(`.js-param-val[data-key="${cssEsc(btn.getAttribute('data-key'))}"][data-st="${cssEsc(btn.getAttribute('data-st'))}"][data-sv="${cssEsc(btn.getAttribute('data-sv'))}"]`);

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
          } catch (err) {
            if (!window.API.isAbortError(err)) {
              window.App.toast(err.message || 'No se pudo previsualizar el impacto del parámetro.', 'error');
            }
          }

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

    /* ---- 2. Permisos, cuentas, roles y suplentes ---- */
    async renderPermisos(el) {
      const canManageAccounts = window.App.canManageAccounts();
      const [uRes, dRes, rRes] = await Promise.all([
        canManageAccounts ? window.API.getUsers().catch(() => ({ users: [], roles: [], stores: [] })) : Promise.resolve(null),
        window.API.getDelegates().catch(() => ({ delegates: [] })),
        canManageAccounts ? window.API.getRolePermissions('cfg_roles').catch(() => null) : Promise.resolve(null),
      ]);
      const users = (uRes && uRes.users) || [];
      const roles = (uRes && uRes.roles) || [
        { key: 'direccion', label: 'Dirección' },
        { key: 'compras', label: 'Compras' },
        { key: 'gerente_comercial', label: 'Gerente comercial' },
        { key: 'gerente_tienda', label: 'Gerente de tienda' },
        { key: 'almacen', label: 'Almacén' },
        { key: 'administrador', label: 'Administrador del sistema' },
        { key: 'asesor_ventas', label: 'Asesor de ventas' },
      ];
      const stores = (uRes && uRes.stores) || [];
      const delegates = Array.isArray(dRes) ? dRes : (dRes && dRes.delegates) || [];
      const canManageUsers = Boolean(canManageAccounts && (!uRes || uRes.can_manage_accounts !== false));
      const canDelegate = window.App.hasRole(['direccion', 'gerente_comercial']) || canManageUsers;

      const rolePermsList = (rRes && rRes.roles) || [];
      const catalog = (rRes && rRes.catalog) || { spaces: [], fields: [], actions: [], locked_fields: [] };
      const selectedRoleKey = this.state.selectedRoleKey || (rolePermsList[0] && rolePermsList[0].role) || 'compras';
      const selectedRoleObj = rolePermsList.find((x) => x.role === selectedRoleKey) || rolePermsList[0] || null;
      const usersById = new Map(users.map((u) => [String(u.id), u]));

      el.innerHTML = `
        <div class="stack-lg">
          ${
            canManageUsers
              ? `<div class="card">
                  <div class="card-header">
                    <h3 class="card-title">Usuarios y cuentas</h3>
                    <button type="button" class="btn btn-sm btn-primary" id="btn-new-user">Nuevo usuario</button>
                  </div>
                  <div class="data-table-wrap">
                    <table class="data-table">
                      <thead><tr><th>Correo</th><th>Nombre</th><th>Rol</th><th>Tienda</th><th>Estado</th><th>Acción</th></tr></thead>
                      <tbody>
                        ${users
                          .map(
                            (u) => `<tr>
                              <td>
                                <strong>${window.UI.esc(u.username)}</strong>
                                ${u.alt_email ? `<div class="prod-sku">${window.UI.esc(u.alt_email)}</div>` : ''}
                                ${u.must_change_password ? '<span class="pill">Cambio pendiente</span>' : ''}
                              </td>
                              <td>${window.UI.esc(u.full_name || '')}</td>
                              <td><select class="js-u-role" data-uid="${window.UI.esc(u.id)}">${roles.map((ro) => `<option value="${window.UI.esc(ro.key)}" ${u.role === ro.key ? 'selected' : ''}>${window.UI.esc(ro.label)}</option>`).join('')}</select></td>
                              <td><select class="js-u-store" data-uid="${window.UI.esc(u.id)}"><option value="">Todas</option>${stores.map((s) => `<option value="${window.UI.esc(s.id)}" ${String(u.store_id || '') === String(s.id) ? 'selected' : ''}>${window.UI.esc(s.name)}</option>`).join('')}</select></td>
                              <td><select class="js-u-active" data-uid="${window.UI.esc(u.id)}"><option value="1" ${u.active !== false ? 'selected' : ''}>Activo</option><option value="0" ${u.active === false ? 'selected' : ''}>Inactivo</option></select></td>
                              <td><div class="row-gap">
                                <button type="button" class="btn btn-xs btn-primary js-save-user" data-uid="${window.UI.esc(u.id)}" data-uname="${window.UI.esc(u.username)}">Guardar</button>
                                <button type="button" class="btn btn-xs js-edit-user" data-uid="${window.UI.esc(u.id)}">Editar cuenta</button>
                                <button type="button" class="btn btn-xs js-reset-pass" data-uid="${window.UI.esc(u.id)}" data-uname="${window.UI.esc(u.username)}">Restablecer clave</button>
                                <button type="button" class="btn btn-xs js-user-perms" data-uid="${window.UI.esc(u.id)}">Permisos</button>
                              </div></td>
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
            canManageUsers && selectedRoleObj
              ? this.renderRolePermissionsCard(rolePermsList, selectedRoleObj, catalog)
              : ''
          }

          <div class="card">
            <div class="card-header"><h3 class="card-title">Suplentes de aprobación</h3></div>
            ${
              canDelegate && users.length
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

      const newUserBtn = el.querySelector('#btn-new-user');
      if (newUserBtn) {
        newUserBtn.addEventListener('click', () => this.openNewUserModal(roles, stores, () => this.renderPermisos(el)));
      }

      el.querySelectorAll('.js-edit-user').forEach((btn) => {
        btn.addEventListener('click', () => {
          const u = usersById.get(String(btn.getAttribute('data-uid')));
          if (u) this.openEditUserModal(u, roles, stores, () => this.renderPermisos(el));
        });
      });

      el.querySelectorAll('.js-save-user').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const uid = btn.getAttribute('data-uid');
          const uname = btn.getAttribute('data-uname');
          const uidEsc = cssEsc(uid);
          const role = el.querySelector(`.js-u-role[data-uid="${uidEsc}"]`).value;
          const storeVal = el.querySelector(`.js-u-store[data-uid="${uidEsc}"]`).value;
          const active = el.querySelector(`.js-u-active[data-uid="${uidEsc}"]`).value === '1';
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

      el.querySelectorAll('.js-reset-pass').forEach((btn) => {
        btn.addEventListener('click', () => {
          this.openResetPasswordModal(btn.getAttribute('data-uid'), btn.getAttribute('data-uname'), () => this.renderPermisos(el));
        });
      });

      el.querySelectorAll('.js-user-perms').forEach((btn) => {
        btn.addEventListener('click', () => {
          const u = usersById.get(String(btn.getAttribute('data-uid')));
          if (u) this.openUserCustomPermissionsModal(u, catalog, () => this.renderPermisos(el));
        });
      });

      const roleSel = el.querySelector('#rp-role-select');
      if (roleSel) {
        roleSel.addEventListener('change', () => {
          this.state.selectedRoleKey = roleSel.value;
          this.renderPermisos(el);
        });
      }

      const saveRoleBtn = el.querySelector('#rp-save-btn');
      if (saveRoleBtn && selectedRoleObj) {
        saveRoleBtn.addEventListener('click', async () => {
          const spaces = Array.from(el.querySelectorAll('.js-rp-space:checked')).map((c) => c.value);
          const fields = Array.from(el.querySelectorAll('.js-rp-field:checked')).map((c) => c.value);
          const actions = Array.from(el.querySelectorAll('.js-rp-action:checked')).map((c) => c.value);
          const capabilities = {
            fields,
            actions,
            can_access_panel: Boolean(el.querySelector('#rp-flag-panel') && el.querySelector('#rp-flag-panel').checked),
            hide_financials: Boolean(el.querySelector('#rp-flag-fin') && el.querySelector('#rp-flag-fin').checked),
            own_store_only: Boolean(el.querySelector('#rp-flag-store') && el.querySelector('#rp-flag-store').checked),
          };
          const auth = await window.App.promptProtectedAction({
            title: `Guardar permisos del rol · ${selectedRoleObj.role_label || selectedRoleObj.role}`,
            summaryHtml: `Espacios: <strong>${spaces.length}</strong> · Campos: <strong>${fields.length}</strong> · Acciones: <strong>${actions.length}</strong>.`,
            confirmLabel: 'Guardar permisos',
          });
          if (!auth) return;
          try {
            await window.API.saveRolePermissions({
              role: selectedRoleObj.role,
              spaces,
              capabilities,
              password: auth.password,
              reason: auth.reason,
            });
            window.App.toast('Permisos del rol actualizados.', 'success');
            this.renderPermisos(el);
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      }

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

    renderRolePermissionsCard(rolePermsList, roleObj, catalog) {
      const caps = roleObj.capabilities || {};
      const spSet = new Set(roleObj.spaces || []);
      const fldSet = new Set(caps.fields || []);
      const actSet = new Set(caps.actions || []);
      const lockedSet = new Set(catalog.locked_fields || []);
      const itemKey = (it) => (typeof it === 'object' && it ? (it.key || it.id || it.name) : String(it));
      const itemLabel = (it) => (typeof it === 'object' && it ? (it.label || it.name || it.key) : String(it));

      return `
        <div class="card">
          <div class="card-header">
            <h3 class="card-title">Permisos por rol</h3>
            <div class="row-gap">
              <select id="rp-role-select">
                ${rolePermsList.map((r) => `<option value="${window.UI.esc(r.role)}" ${r.role === roleObj.role ? 'selected' : ''}>${window.UI.esc(r.role_label || r.role)}</option>`).join('')}
              </select>
              <button type="button" class="btn btn-sm btn-primary" id="rp-save-btn">Guardar permisos</button>
            </div>
          </div>

          <div class="row-gap" style="margin-bottom:14px;">
            <label class="col-picker-item"><input type="checkbox" id="rp-flag-panel" ${caps.can_access_panel !== false ? 'checked' : ''}><span>Acceso al panel</span></label>
            <label class="col-picker-item"><input type="checkbox" id="rp-flag-fin" ${caps.hide_financials ? 'checked' : ''}><span>Ocultar información financiera</span></label>
            <label class="col-picker-item"><input type="checkbox" id="rp-flag-store" ${caps.own_store_only ? 'checked' : ''}><span>Solo su propia tienda</span></label>
          </div>

          <div class="stack-md">
            <div>
              <div style="font-weight:600;margin-bottom:6px;">Espacios</div>
              <div class="col-picker-grid">
                ${(catalog.spaces || []).map((s) => {
                  const k = itemKey(s);
                  return `<label class="col-picker-item"><input type="checkbox" class="js-rp-space" value="${window.UI.esc(k)}" ${spSet.has(k) ? 'checked' : ''}><span>${window.UI.esc(itemLabel(s))}</span></label>`;
                }).join('')}
              </div>
            </div>
            <div>
              <div style="font-weight:600;margin-bottom:6px;">Campos editables</div>
              <div class="col-picker-grid">
                ${(catalog.fields || []).filter((f) => !lockedSet.has(itemKey(f))).map((f) => {
                  const k = itemKey(f);
                  return `<label class="col-picker-item"><input type="checkbox" class="js-rp-field" value="${window.UI.esc(k)}" ${fldSet.has(k) ? 'checked' : ''}><span>${window.UI.esc(itemLabel(f))}</span></label>`;
                }).join('')}
              </div>
            </div>
            <div>
              <div style="font-weight:600;margin-bottom:6px;">Acciones</div>
              <div class="col-picker-grid">
                ${(catalog.actions || []).map((a) => {
                  const k = itemKey(a);
                  return `<label class="col-picker-item"><input type="checkbox" class="js-rp-action" value="${window.UI.esc(k)}" ${actSet.has(k) ? 'checked' : ''}><span>${window.UI.esc(itemLabel(a))}</span></label>`;
                }).join('')}
              </div>
            </div>
          </div>
        </div>
      `;
    },

    openNewUserModal(roles, stores, onDone) {
      window.App.openModal({
        title: 'Nuevo usuario',
        wide: true,
        bodyHtml: `
          <div class="two-col-grid" style="grid-template-columns:1fr 1fr;gap:10px;">
            <div class="field-group"><label>Correo *</label><input type="text" id="nu-user" required></div>
            <div class="field-group"><label>Nombre completo *</label><input type="text" id="nu-name" required></div>
            <div class="field-group"><label>Correo alterno</label><input type="text" id="nu-alt"></div>
            <div class="field-group"><label>Rol *</label><select id="nu-role">${roles.map((r) => `<option value="${window.UI.esc(r.key)}">${window.UI.esc(r.label)}</option>`).join('')}</select></div>
            <div class="field-group"><label>Tienda</label><select id="nu-store"><option value="">Todas</option>${stores.map((s) => `<option value="${window.UI.esc(s.id)}">${window.UI.esc(s.name)}</option>`).join('')}</select></div>
            <div class="field-group"><label for="nu-pass">Contraseña temporal *</label>${window.UI.passwordInput('nu-pass', 'value="" autocomplete="new-password" required')}</div>
          </div>
          <label style="display:inline-flex;align-items:center;gap:6px;"><input type="checkbox" id="nu-must-change" checked> Exigir cambio de contraseña al iniciar</label>
          <div class="field-group"><label for="nu-reason">Motivo (una línea, obligatorio)</label><input type="text" id="nu-reason" required></div>
          <div class="field-group"><label for="nu-admin-pass">Tu contraseña personal</label>${window.UI.passwordInput('nu-admin-pass', 'autocomplete="current-password" required')}</div>
          <div id="nu-err" class="form-error hidden"></div>
        `,
        footerHtml: `
          <button type="button" class="btn" id="nu-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="nu-save">Crear usuario</button>
        `,
        onBind: (d) => {
          d.querySelector('#nu-cancel').addEventListener('click', () => window.App.closeModal());
          d.querySelector('#nu-save').addEventListener('click', async () => {
            const payload = {
              username: d.querySelector('#nu-user').value.trim().toLowerCase(),
              full_name: d.querySelector('#nu-name').value.trim(),
              alt_email: d.querySelector('#nu-alt').value.trim().toLowerCase() || null,
              role: d.querySelector('#nu-role').value,
              store_id: d.querySelector('#nu-store').value ? Number(d.querySelector('#nu-store').value) : null,
              new_password: d.querySelector('#nu-pass').value,
              must_change_password: d.querySelector('#nu-must-change').checked,
              reason: d.querySelector('#nu-reason').value.trim(),
              password: d.querySelector('#nu-admin-pass').value,
            };
            const errEl = d.querySelector('#nu-err');
            if (!payload.username || !payload.full_name || !payload.new_password || !payload.reason || !payload.password) {
              errEl.textContent = 'Completa todos los campos obligatorios.';
              errEl.classList.remove('hidden');
              return;
            }
            try {
              await window.API.saveUser(payload);
              window.App.closeModal();
              window.App.toast('Usuario creado.', 'success');
              if (onDone) onDone();
            } catch (err) {
              errEl.textContent = err.message;
              errEl.classList.remove('hidden');
            }
          });
        },
      });
    },

    openEditUserModal(u, roles, stores, onDone) {
      window.App.openModal({
        title: `Editar cuenta · ${u.username}`,
        wide: true,
        bodyHtml: `
          <div class="two-col-grid" style="grid-template-columns:1fr 1fr;gap:10px;">
            <div class="field-group"><label for="eu-user">Correo *</label><input type="text" id="eu-user" value="${window.UI.esc(u.username)}" required></div>
            <div class="field-group"><label for="eu-name">Nombre completo *</label><input type="text" id="eu-name" value="${window.UI.esc(u.full_name || '')}" required></div>
            <div class="field-group"><label for="eu-alt">Correo alterno</label><input type="text" id="eu-alt" value="${window.UI.esc(u.alt_email || '')}"></div>
            <div class="field-group"><label for="eu-role">Rol *</label><select id="eu-role">${roles.map((r) => `<option value="${window.UI.esc(r.key)}" ${u.role === r.key ? 'selected' : ''}>${window.UI.esc(r.label)}</option>`).join('')}</select></div>
            <div class="field-group"><label for="eu-store">Tienda</label><select id="eu-store"><option value="">Todas</option>${stores.map((s) => `<option value="${window.UI.esc(s.id)}" ${String(u.store_id || '') === String(s.id) ? 'selected' : ''}>${window.UI.esc(s.name)}</option>`).join('')}</select></div>
            <div class="field-group"><label for="eu-active">Estado</label><select id="eu-active"><option value="1" ${u.active !== false ? 'selected' : ''}>Activo</option><option value="0" ${u.active === false ? 'selected' : ''}>Inactivo</option></select></div>
            <div class="field-group"><label for="eu-pass">Nueva contraseña (opcional)</label>${window.UI.passwordInput('eu-pass', 'autocomplete="new-password"')}</div>
          </div>
          <label style="display:inline-flex;align-items:center;gap:6px;"><input type="checkbox" id="eu-must-change" ${u.must_change_password ? 'checked' : ''}> Exigir cambio de contraseña al iniciar</label>
          <div class="field-group"><label for="eu-reason">Motivo (una línea, obligatorio)</label><input type="text" id="eu-reason" required></div>
          <div class="field-group"><label for="eu-admin-pass">Tu contraseña personal</label>${window.UI.passwordInput('eu-admin-pass', 'autocomplete="current-password" required')}</div>
          <div id="eu-err" class="form-error hidden"></div>
        `,
        footerHtml: `
          <button type="button" class="btn" id="eu-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="eu-save">Guardar cambios</button>
        `,
        onBind: (d) => {
          d.querySelector('#eu-cancel').addEventListener('click', () => window.App.closeModal());
          d.querySelector('#eu-save').addEventListener('click', async () => {
            const payload = {
              id: Number(u.id),
              username: d.querySelector('#eu-user').value.trim().toLowerCase(),
              full_name: d.querySelector('#eu-name').value.trim(),
              alt_email: d.querySelector('#eu-alt').value.trim().toLowerCase(),
              role: d.querySelector('#eu-role').value,
              store_id: d.querySelector('#eu-store').value ? Number(d.querySelector('#eu-store').value) : null,
              active: d.querySelector('#eu-active').value === '1',
              must_change_password: d.querySelector('#eu-must-change').checked,
              reason: d.querySelector('#eu-reason').value.trim(),
              password: d.querySelector('#eu-admin-pass').value,
            };
            const np = d.querySelector('#eu-pass').value;
            if (np) payload.new_password = np;
            const errEl = d.querySelector('#eu-err');
            if (!payload.username || !payload.full_name || !payload.reason || !payload.password) {
              errEl.textContent = 'Completa correo, nombre, motivo y tu contraseña personal.';
              errEl.classList.remove('hidden');
              return;
            }
            try {
              await window.API.saveUser(payload);
              window.App.closeModal();
              window.App.toast('Cuenta actualizada.', 'success');
              if (onDone) onDone();
            } catch (err) {
              errEl.textContent = err.message;
              errEl.classList.remove('hidden');
            }
          });
        },
      });
    },

    openResetPasswordModal(uid, uname, onDone) {
      window.App.openModal({
        title: `Restablecer contraseña · ${uname}`,
        bodyHtml: `
          <div class="field-group"><label for="rst-temp">Nueva contraseña temporal</label>${window.UI.passwordInput('rst-temp', 'value="" autocomplete="new-password" required')}</div>
          <label style="display:inline-flex;align-items:center;gap:6px;"><input type="checkbox" id="rst-must" checked> Exigir cambio de contraseña al iniciar</label>
          <div class="field-group"><label for="rst-reason">Motivo (una línea, obligatorio)</label><input type="text" id="rst-reason" required></div>
          <div class="field-group"><label for="rst-admin-pass">Tu contraseña personal</label>${window.UI.passwordInput('rst-admin-pass', 'autocomplete="current-password" required')}</div>
          <div id="rst-err" class="form-error hidden"></div>
        `,
        footerHtml: `
          <button type="button" class="btn" id="rst-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="rst-ok">Restablecer</button>
        `,
        onBind: (d) => {
          d.querySelector('#rst-cancel').addEventListener('click', () => window.App.closeModal());
          d.querySelector('#rst-ok').addEventListener('click', async () => {
            const temp_password = d.querySelector('#rst-temp').value;
            const must_change_password = d.querySelector('#rst-must').checked;
            const reason = d.querySelector('#rst-reason').value.trim();
            const password = d.querySelector('#rst-admin-pass').value;
            const errEl = d.querySelector('#rst-err');
            if (!temp_password || !reason || !password) {
              errEl.textContent = 'Completa contraseña temporal, motivo y tu contraseña personal.';
              errEl.classList.remove('hidden');
              return;
            }
            try {
              await window.API.resetUserPassword(uid, { temp_password, must_change_password, password, reason });
              window.App.closeModal();
              window.App.toast('Contraseña restablecida.', 'success');
              if (onDone) onDone();
            } catch (err) {
              errEl.textContent = err.message;
              errEl.classList.remove('hidden');
            }
          });
        },
      });
    },

    openUserCustomPermissionsModal(u, catalog, onDone) {
      const cp = (u && u.custom_permissions) || {};
      const addSpaces = new Set(cp.spaces_add || cp.spaces || []);
      const addFields = new Set(cp.fields_add || cp.fields || []);
      const addActions = new Set(cp.actions_add || cp.actions || []);
      const lockedSet = new Set(catalog.locked_fields || []);
      const itemKey = (it) => (typeof it === 'object' && it ? (it.key || it.id || it.name) : String(it));
      const itemLabel = (it) => (typeof it === 'object' && it ? (it.label || it.name || it.key) : String(it));

      window.App.openModal({
        title: `Permisos específicos · ${u.username}`,
        wide: true,
        bodyHtml: `
          <div class="stack-md">
            <div>
              <div style="font-weight:600;margin-bottom:6px;">Espacios adicionales</div>
              <div class="col-picker-grid">
                ${(catalog.spaces || []).map((s) => {
                  const k = itemKey(s);
                  return `<label class="col-picker-item"><input type="checkbox" class="js-ucp-space" value="${window.UI.esc(k)}" ${addSpaces.has(k) ? 'checked' : ''}><span>${window.UI.esc(itemLabel(s))}</span></label>`;
                }).join('')}
              </div>
            </div>
            <div>
              <div style="font-weight:600;margin-bottom:6px;">Campos adicionales</div>
              <div class="col-picker-grid">
                ${(catalog.fields || []).filter((f) => !lockedSet.has(itemKey(f))).map((f) => {
                  const k = itemKey(f);
                  return `<label class="col-picker-item"><input type="checkbox" class="js-ucp-field" value="${window.UI.esc(k)}" ${addFields.has(k) ? 'checked' : ''}><span>${window.UI.esc(itemLabel(f))}</span></label>`;
                }).join('')}
              </div>
            </div>
            <div>
              <div style="font-weight:600;margin-bottom:6px;">Acciones adicionales</div>
              <div class="col-picker-grid">
                ${(catalog.actions || []).map((a) => {
                  const k = itemKey(a);
                  return `<label class="col-picker-item"><input type="checkbox" class="js-ucp-action" value="${window.UI.esc(k)}" ${addActions.has(k) ? 'checked' : ''}><span>${window.UI.esc(itemLabel(a))}</span></label>`;
                }).join('')}
              </div>
            </div>
            <div class="field-group"><label>Motivo (una línea, obligatorio)</label><input type="text" id="ucp-reason" required></div>
            <div class="field-group"><label for="ucp-pass">Tu contraseña personal</label>${window.UI.passwordInput('ucp-pass', 'autocomplete="current-password" required')}</div>
            <div id="ucp-err" class="form-error hidden"></div>
          </div>
        `,
        footerHtml: `
          <button type="button" class="btn" id="ucp-clear">Restablecer a rol</button>
          <button type="button" class="btn" id="ucp-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="ucp-save">Guardar permisos</button>
        `,
        onBind: (d) => {
          d.querySelector('#ucp-cancel').addEventListener('click', () => window.App.closeModal());
          const submit = async (custom_permissions) => {
            const reason = d.querySelector('#ucp-reason').value.trim();
            const password = d.querySelector('#ucp-pass').value;
            const errEl = d.querySelector('#ucp-err');
            if (!reason || !password) {
              errEl.textContent = 'Captura motivo y contraseña personal.';
              errEl.classList.remove('hidden');
              return;
            }
            try {
              await window.API.saveUser({ id: Number(u.id), custom_permissions, password, reason });
              window.App.closeModal();
              window.App.toast('Permisos del usuario actualizados.', 'success');
              if (onDone) onDone();
            } catch (err) {
              errEl.textContent = err.message;
              errEl.classList.remove('hidden');
            }
          };
          d.querySelector('#ucp-clear').addEventListener('click', () => submit({}));
          d.querySelector('#ucp-save').addEventListener('click', () => {
            const spaces_add = Array.from(d.querySelectorAll('.js-ucp-space:checked')).map((c) => c.value);
            const fields_add = Array.from(d.querySelectorAll('.js-ucp-field:checked')).map((c) => c.value);
            const actions_add = Array.from(d.querySelectorAll('.js-ucp-action:checked')).map((c) => c.value);
            submit({ spaces_add, fields_add, actions_add });
          });
        },
      });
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
                    ${window.UI.passwordInput('imp-pass', 'autocomplete="current-password" required')}
                  </div>
                  <div id="imp-result"></div>
                  <div><button type="button" class="btn btn-primary btn-sm" id="imp-submit">Importar archivo</button></div>
                </div>`
              : '<div class="muted">Tu rol no tiene permiso para carga masiva.</div>'
          }
        </div>
        <div id="so-card"></div>
      `;
      this.renderImportStockOrder(el.querySelector('#so-card'));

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

    /* ---- 4b. Importar PEDIDO DE STOCK (vista previa dry_run=1 y aplicar dry_run=0) ---- */
    renderImportStockOrder(box) {
      if (!box) return;
      const canImport = window.App.isSystemOwner() || window.App.hasRole(['direccion', 'compras']);
      if (!canImport) return;
      const esc = window.UI.esc;
      let file = null;

      box.innerHTML = `
        <div class="card" style="margin-top:16px;">
          <div class="row-gap">
            <input type="file" id="so-file" accept=".xlsx,.csv" class="hidden">
            <button type="button" class="btn btn-primary btn-sm" id="so-pick">Importar PEDIDO DE STOCK</button>
          </div>
          <div id="so-preview" class="stack-md"></div>
        </div>
      `;

      const fileInput = box.querySelector('#so-file');
      const preview = box.querySelector('#so-preview');
      box.querySelector('#so-pick').addEventListener('click', () => fileInput.click());

      const buildForm = (dry, auth) => {
        const fd = new FormData();
        fd.append('file', file);
        fd.append('dry_run', dry ? '1' : '0');
        if (auth) {
          fd.append('password', auth.password);
          fd.append('reason', auth.reason);
        }
        return fd;
      };

      const renderPreview = (res) => {
        const byStatus = res.by_status && typeof res.by_status === 'object' ? Object.entries(res.by_status) : [];
        const unmatched = Array.isArray(res.unmatched_skus) ? res.unmatched_skus : [];
        const sample = Array.isArray(res.sample) ? res.sample : [];
        const sampleName = (r) => r.name || r.product_name || '';
        const sampleStatus = (r) => r.status ?? r.to_status ?? r.new_status ?? '';
        const sampleFormats = (r) => {
          const f = r.allowed_formats ?? r.formats ?? '';
          return Array.isArray(f) ? f.join(', ') : f;
        };
        const hasTop = sample.some((r) => r.is_top_manual !== undefined && r.is_top_manual !== null);
        const hasName = sample.some((r) => sampleName(r));
        const hasStatus = sample.some((r) => sampleStatus(r));
        const hasFormats = sample.some((r) => sampleFormats(r));
        const wouldUpdate = Number(res.would_update) || 0;
        preview.innerHTML = `
          <div class="row-gap">
            <span class="pill">Coincidencias: ${window.UI.num(res.matched || 0, 0)}</span>
            <span class="pill pill-accent">Cambiarían: ${window.UI.num(wouldUpdate, 0)}</span>
            ${unmatched.length ? `<span class="pill">No encontrados: ${window.UI.num(unmatched.length, 0)}</span>` : ''}
          </div>
          ${
            byStatus.length
              ? `<div class="data-table-wrap"><table class="data-table">
                  <thead><tr><th>Estatus</th><th class="num">Cantidad</th></tr></thead>
                  <tbody>${byStatus.map(([k, v]) => `<tr><td>${esc(k)}</td><td class="num">${window.UI.num(v, 0)}</td></tr>`).join('')}</tbody>
                </table></div>`
              : ''
          }
          ${
            unmatched.length
              ? `<div class="row-gap">${unmatched.map((s) => `<span class="pill">${esc(s)}</span>`).join(' ')}</div>`
              : ''
          }
          ${
            sample.length
              ? `<div class="data-table-wrap"><table class="data-table">
                  <thead><tr>
                    <th>SKU</th>
                    ${hasName ? '<th>Producto</th>' : ''}
                    ${hasStatus ? '<th>Estatus</th>' : ''}
                    ${hasFormats ? '<th>Formato</th>' : ''}
                    ${hasTop ? '<th>Top</th>' : ''}
                  </tr></thead>
                  <tbody>${sample
                    .map(
                      (r) => `<tr>
                        <td><span class="prod-sku">${esc(r.sku || '')}</span></td>
                        ${hasName ? `<td>${esc(sampleName(r))}</td>` : ''}
                        ${hasStatus ? `<td>${esc(sampleStatus(r))}</td>` : ''}
                        ${hasFormats ? `<td>${esc(sampleFormats(r))}</td>` : ''}
                        ${hasTop ? `<td>${r.is_top_manual ? 'Sí' : 'No'}</td>` : ''}
                      </tr>`
                    )
                    .join('')}</tbody>
                </table></div>`
              : ''
          }
          ${wouldUpdate > 0 ? '<div><button type="button" class="btn btn-primary btn-sm" id="so-apply">Aplicar</button></div>' : ''}
        `;

        const applyBtn = preview.querySelector('#so-apply');
        if (applyBtn) {
          applyBtn.addEventListener('click', async () => {
            const auth = await window.App.promptProtectedAction({
              title: 'Importar PEDIDO DE STOCK',
              summaryHtml: `Coincidencias: <strong>${window.UI.num(res.matched || 0, 0)}</strong> · Cambiarían: <strong>${window.UI.num(wouldUpdate, 0)}</strong>`,
              confirmLabel: 'Aplicar',
            });
            if (!auth) return;
            applyBtn.disabled = true;
            try {
              await window.API.importStockOrder(buildForm(false, auth));
              window.App.toast('Carga masiva aplicada.', 'success');
              preview.innerHTML = '';
              fileInput.value = '';
              file = null;
            } catch (err) {
              applyBtn.disabled = false;
              window.App.toast(err.message, 'error');
            }
          });
        }
      };

      fileInput.addEventListener('change', async () => {
        file = fileInput.files[0] || null;
        preview.innerHTML = '';
        if (!file) return;
        try {
          const res = await window.API.importStockOrder(buildForm(true, null));
          renderPreview(res || {});
        } catch (err) {
          preview.innerHTML = `<div class="form-error">${esc(err.message)}</div>`;
        }
      });
    },

    /* ---- 5. Bandeja de Datos pendientes / Sin certificar ---- */
    async renderPendientes(el) {
      const res = await window.API.getCertifications('cfg_tab');
      const items = Array.isArray(res) ? res : (res && (res.items || res.pending || res.products)) || [];
      const canCertify = window.App.hasRole(['compras', 'direccion', 'gerente_comercial']);
      const canApproveOnboarding = window.App.canApproveRole('direccion');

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
                      ${canCertify || canApproveOnboarding ? '<th>Acción</th>' : ''}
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
                            canCertify || canApproveOnboarding
                              ? `<td><div class="row-gap">
                                  ${canCertify ? `<button type="button" class="btn btn-xs btn-primary js-cert-btn" data-pid="${window.UI.esc(it.product_id || it.id)}" data-name="${window.UI.esc(it.name || it.sku)}" data-fields="${window.UI.esc((it.missing_fields || it.uncertified_fields || []).join(','))}">Certificar</button>` : ''}
                                  ${canApproveOnboarding ? `<button type="button" class="btn btn-xs js-approve-onb-btn" data-pid="${window.UI.esc(it.product_id || it.id)}" data-name="${window.UI.esc(it.name || it.sku)}">Aprobar alta</button>` : ''}
                                </div></td>`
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

      el.querySelectorAll('.js-approve-onb-btn').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const pid = btn.getAttribute('data-pid');
          const name = btn.getAttribute('data-name');
          const auth = await window.App.promptProtectedAction({
            title: `Aprobar alta · ${name}`,
            summaryHtml: `Se aprobará el alta del producto <strong>${window.UI.esc(name)}</strong> para activar su análisis y resurtido.`,
            confirmLabel: 'Aprobar alta',
          });
          if (!auth) return;
          try {
            await window.API.approveProductOnboarding({ product_id: Number(pid), password: auth.password, reason: auth.reason });
            window.App.toast('Alta aprobada.', 'success');
            this.renderPendientes(el);
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      });
    },

    /* ---- 5a. Proveedores y condiciones comerciales (Paso 2 — 69 proveedores reales) ---- */
    async renderProveedores(el) {
      const res = await window.API.getSuppliers('cfg_sup');
      this.paintProveedores(el, res);
    },

    paintProveedores(el, res) {
      const allSuppliers = Array.isArray(res) ? res : (res && res.suppliers) || [];
      const flagPending = (s) => (s.is_pending !== undefined ? Boolean(s.is_pending) : String(s.conditions_status || '').toUpperCase() !== 'OK');
      const flagNoCurrency = (s) => Boolean(s.is_imported_without_currency);
      const flagNoFreight = (s) => Boolean(s.freight_not_certified);
      const cnt = (res && !Array.isArray(res) && res.counts) || {};
      const counts = {
        todos: allSuppliers.length,
        pendientes: cnt.pending ?? allSuppliers.filter(flagPending).length,
        sin_moneda: cnt.imported_without_currency ?? allSuppliers.filter(flagNoCurrency).length,
        sin_flete: cnt.freight_not_certified ?? allSuppliers.filter(flagNoFreight).length,
      };
      const filterKey = this.state.supFilter || 'todos';
      const suppliers = allSuppliers.filter((s) => {
        if (filterKey === 'pendientes') return flagPending(s);
        if (filterKey === 'sin_moneda') return flagNoCurrency(s);
        if (filterKey === 'sin_flete') return flagNoFreight(s);
        return true;
      });
      const chips = [
        ['todos', 'Todos'],
        ['pendientes', 'Pendientes'],
        ['sin_moneda', 'Importados sin moneda'],
        ['sin_flete', 'Sin flete certificado'],
      ];
      const canEdit = Boolean((res && res.can_edit) || window.App.isSystemOwner() || window.App.hasRole(['compras', 'direccion']));
      const dash = (v) => (v === null || v === undefined || v === '' ? '<span class="muted">—</span>' : window.UI.esc(v));
      const pctOrDash = (v) => (v === null || v === undefined || v === '' ? '<span class="muted">—</span>' : window.UI.pct(v, 0));
      const numOrDash = (v) => (v === null || v === undefined || v === '' ? '<span class="muted">—</span>' : window.UI.num(v, 0));
      const supById = new Map(suppliers.map((s) => [String(s.id), s]));

      el.innerHTML = `
        <div class="card">
          <div class="card-header">
            <h3 class="card-title">Proveedores y condiciones comerciales</h3>
            <span class="pill">${window.UI.num(suppliers.length, 0)} proveedores</span>
          </div>
          <div class="row-gap" id="sup-filters" style="margin-bottom:10px;">
            ${chips.map(([k, label]) => `<button type="button" class="block-chip ${filterKey === k ? 'open' : ''}" data-sup-filter="${k}">${label} (${window.UI.num(counts[k], 0)})</button>`).join('')}
          </div>
          <div class="data-table-wrap">
            <table class="data-table">
              <thead>
                <tr>
                  <th>Proveedor</th>
                  <th>Tipo</th>
                  <th>Origen</th>
                  <th class="num">% Anticipo</th>
                  <th class="num">% Liquidación</th>
                  <th class="num">% Crédito</th>
                  <th class="num">Días crédito</th>
                  <th>Evento</th>
                  <th class="num">Días prod. respaldo</th>
                  <th class="num">% Gastos traída</th>
                  <th class="num">Días flete</th>
                  <th>Flete certificado</th>
                  <th>Moneda</th>
                  <th>Validación</th>
                  ${canEdit ? '<th>Acción</th>' : ''}
                </tr>
              </thead>
              <tbody>
                ${
                  suppliers.length
                    ? suppliers
                        .map((s) => {
                          const isOk = String(s.conditions_status || '').toUpperCase() === 'OK';
                          return `<tr>
                            <td>
                              <strong>${window.UI.esc(s.name)}</strong>
                              ${s.sales_system_name && s.sales_system_name !== s.name ? `<div class="prod-sku">${window.UI.esc(s.sales_system_name)}</div>` : ''}
                            </td>
                            <td>${dash(s.supplier_type)}</td>
                            <td>${dash(s.origin)}</td>
                            <td class="num">${pctOrDash(s.payment_advance_pct)}</td>
                            <td class="num">${pctOrDash(s.payment_delivery_pct)}</td>
                            <td class="num">${pctOrDash(s.payment_credit_pct)}</td>
                            <td class="num">${numOrDash(s.credit_days)}</td>
                            <td>${dash(s.credit_event_label)}</td>
                            <td class="num">${numOrDash(s.production_days_backup)}</td>
                            <td class="num">${pctOrDash(s.freight_pct)}</td>
                            <td class="num">${numOrDash(s.freight_days)}</td>
                            <td>${s.freight_certified ? window.UI.semBadge('verde', 'Sí') : window.UI.semBadge('gris', 'No')}</td>
                            <td>${dash(s.currency)}</td>
                            <td>${isOk ? window.UI.semBadge('verde', 'OK') : window.UI.semBadge('ambar', s.conditions_status || 'Pendiente')}</td>
                            ${canEdit ? `<td><button type="button" class="btn btn-xs js-edit-sup" data-sid="${window.UI.esc(s.id)}">Editar</button></td>` : ''}
                          </tr>`;
                        })
                        .join('')
                    : `<tr><td colspan="${canEdit ? 15 : 14}" class="muted">Sin proveedores registrados.</td></tr>`
                }
              </tbody>
            </table>
          </div>
        </div>
      `;

      el.querySelectorAll('#sup-filters .block-chip').forEach((chip) => {
        chip.addEventListener('click', () => {
          this.state.supFilter = chip.getAttribute('data-sup-filter');
          this.paintProveedores(el, res);
        });
      });

      el.querySelectorAll('.js-edit-sup').forEach((btn) => {
        btn.addEventListener('click', () => {
          const s = supById.get(String(btn.getAttribute('data-sid')));
          if (s) this.openEditSupplierModal(s, () => this.renderProveedores(el));
        });
      });
    },

    openEditSupplierModal(s, onDone) {
      const valOrEmpty = (v) => (v === null || v === undefined ? '' : String(v));
      const events = ['', 'Factura emitida', 'Entregada a la fletera', 'Recibida en CEDIS', 'Producción terminada', 'Día 28 del mes de la operación'];
      window.App.openModal({
        title: `Proveedor · ${s.name}`,
        wide: true,
        bodyHtml: `
          <div class="two-col-grid" style="grid-template-columns:1fr 1fr;gap:10px;">
            <div class="field-group"><label for="sp-origin">Origen</label><select id="sp-origin"><option value="">—</option><option value="nacional" ${s.origin === 'nacional' ? 'selected' : ''}>Nacional</option><option value="importado" ${s.origin === 'importado' ? 'selected' : ''}>Importado</option></select></div>
            <div class="field-group"><label for="sp-curr">Moneda</label><select id="sp-curr"><option value="">—</option><option value="MXN" ${s.currency === 'MXN' ? 'selected' : ''}>MXN</option><option value="USD" ${s.currency === 'USD' ? 'selected' : ''}>USD</option></select></div>
            <div class="field-group"><label for="sp-adv">% Anticipo</label><input type="number" id="sp-adv" min="0" max="100" step="1" value="${window.UI.esc(valOrEmpty(s.payment_advance_pct))}"></div>
            <div class="field-group"><label for="sp-del">% Liquidación</label><input type="number" id="sp-del" min="0" max="100" step="1" value="${window.UI.esc(valOrEmpty(s.payment_delivery_pct))}"></div>
            <div class="field-group"><label for="sp-cred">% Crédito</label><input type="number" id="sp-cred" min="0" max="100" step="1" value="${window.UI.esc(valOrEmpty(s.payment_credit_pct))}"></div>
            <div class="field-group"><label for="sp-cdays">Días de crédito</label><input type="number" id="sp-cdays" min="0" step="1" value="${window.UI.esc(valOrEmpty(s.credit_days))}"></div>
            <div class="field-group"><label for="sp-evt">Evento</label><select id="sp-evt">${events.map((ev) => `<option value="${window.UI.esc(ev)}" ${s.credit_event_label === ev ? 'selected' : ''}>${window.UI.esc(ev || '—')}</option>`).join('')}</select></div>
            <div class="field-group"><label for="sp-pdays">Días prod. respaldo</label><input type="number" id="sp-pdays" min="0" step="1" value="${window.UI.esc(valOrEmpty(s.production_days_backup))}"></div>
            <div class="field-group"><label for="sp-fpct">% Gastos de traída</label><input type="number" id="sp-fpct" min="0" max="200" step="0.5" value="${window.UI.esc(valOrEmpty(s.freight_pct))}"></div>
            <div class="field-group"><label for="sp-fdays">Días flete</label><input type="number" id="sp-fdays" min="0" step="1" value="${window.UI.esc(valOrEmpty(s.freight_days))}"></div>
            <div class="field-group"><label for="sp-status">Validación</label><select id="sp-status"><option value="OK" ${s.conditions_status === 'OK' ? 'selected' : ''}>OK</option><option value="Pendiente" ${s.conditions_status !== 'OK' ? 'selected' : ''}>Pendiente</option></select></div>
            <div class="field-group"><label style="margin-top:22px;display:inline-flex;align-items:center;gap:6px;"><input type="checkbox" id="sp-fcert" ${s.freight_certified ? 'checked' : ''}> Flete certificado</label></div>
          </div>
          <div class="field-group"><label for="sp-reason">Motivo (una línea, obligatorio)</label><input type="text" id="sp-reason" required></div>
          <div class="field-group"><label for="sp-pass">Contraseña personal</label>${window.UI.passwordInput('sp-pass', 'autocomplete="current-password" required')}</div>
          <div id="sp-err" class="form-error hidden"></div>
        `,
        footerHtml: `
          <button type="button" class="btn" id="sp-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="sp-save">Guardar</button>
        `,
        onBind: (d) => {
          d.querySelector('#sp-cancel').addEventListener('click', () => window.App.closeModal());
          d.querySelector('#sp-save').addEventListener('click', async () => {
            const numOrNull = (id) => {
              const raw = d.querySelector(id).value.trim();
              return raw === '' ? null : Number(raw);
            };
            const payload = {
              id: Number(s.id),
              origin: d.querySelector('#sp-origin').value || null,
              currency: d.querySelector('#sp-curr').value || null,
              payment_advance_pct: numOrNull('#sp-adv'),
              payment_delivery_pct: numOrNull('#sp-del'),
              payment_credit_pct: numOrNull('#sp-cred'),
              credit_days: numOrNull('#sp-cdays'),
              credit_event_label: d.querySelector('#sp-evt').value || null,
              production_days_backup: numOrNull('#sp-pdays'),
              freight_pct: numOrNull('#sp-fpct'),
              freight_days: numOrNull('#sp-fdays'),
              freight_certified: d.querySelector('#sp-fcert').checked,
              conditions_status: d.querySelector('#sp-status').value,
              reason: d.querySelector('#sp-reason').value.trim(),
              password: d.querySelector('#sp-pass').value,
            };
            const errEl = d.querySelector('#sp-err');
            if (!payload.reason || !payload.password) {
              errEl.textContent = 'Captura motivo y contraseña personal.';
              errEl.classList.remove('hidden');
              return;
            }
            try {
              await window.API.saveSupplier(payload);
              window.App.closeModal();
              window.App.toast('Proveedor actualizado.', 'success');
              if (onDone) onDone();
            } catch (err) {
              errEl.textContent = err.message;
              errEl.classList.remove('hidden');
            }
          });
        },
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
          const top_size = Number(el.querySelector(`.js-top-size[data-scid="${cssEsc(scid)}"]`).value);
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
            const chk = el.querySelector(`.js-comm-chk[data-ekey="${cssEsc(pf.event_key)}"]`);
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

    /* ---- 6. Modo sandbox, conexiones solo lectura y fotos (exclusivo propietario técnico) ---- */
    async renderSandbox(el) {
      if (!window.App.isSystemOwner()) {
        el.innerHTML = '<div class="empty-state"><div class="empty-state-title">Acceso restringido</div></div>';
        return;
      }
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
      const canExtract = window.App.isSystemOwner();

      const dp = conns.drive_photos || ps.drive_photos || {};
      const mcp = conns.mcp_repositorio || {};
      const mcpLast = mcp.last_extract || {};
      const mcpSkus = Number(mcp.total_skus || mcpLast.catalog_skus || 0);
      const mcpMatched = Number(mcpLast.matched_active_skus || 0);
      const mcpDims = Number(mcpLast.enriched_dimensions || mcp.skus_with_dimensions || 0);
      const mcpFinish = Number(mcp.skus_with_finish_photos || 0);
      const mcpStatus = mcp.status === 'error'
        ? 'error'
        : (mcpSkus > 0 || mcpMatched > 0 || mcpLast.connected ? 'conectado' : (mcp.status || 'listo'));
      const mcpDetailParts = [mcp.repo || 'ikerreyna3942-debug/MCP-REPOCITORIO'];
      if (mcpSkus > 0) mcpDetailParts.push(`${window.UI.num(mcpSkus, 0)} claves`);
      if (mcpMatched > 0) mcpDetailParts.push(`${window.UI.num(mcpMatched, 0)} empatadas`);
      if (mcpDims > 0) mcpDetailParts.push(`${window.UI.num(mcpDims, 0)} con medidas cm`);
      if (mcpFinish > 0) mcpDetailParts.push(`${window.UI.num(mcpFinish, 0)} fotos tela`);

      const connRows = [
        {
          name: 'Fotos (Google Drive Cotizacipón)',
          status: dp.status || (ps.drive_configured ? 'conectado' : 'pendiente'),
          detail: `Carpeta ${dp.folder_id || ps.drive_folder_id || '1OZIssxbDxu001aO_iLeyvWHaHnWlqDmg'} · ${window.UI.num(dp.indexed_files ?? ps.drive_indexed_files ?? 0, 0)} archivos · ${window.UI.num(dp.indexed_skus ?? ps.drive_indexed_skus ?? 0, 0)} claves`,
        },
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
          name: 'App de cotización (MCP-REPOCITORIO)',
          status: mcpStatus,
          detail: mcpDetailParts.join(' · '),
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
                <div class="muted">Extracción externa en solo lectura · Escrituras externas bloqueadas (sandbox local)</div>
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
                        <td>${window.UI.esc(r.detail)}</td>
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
                          <td>${window.UI.esc(typeof d.payload === 'string' ? d.payload : JSON.stringify(d.summary || d.payload || ''))}</td>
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
            `Fotos sincronizadas: ${window.UI.num(r.matched_products ?? 0, 0)} productos (${window.UI.num(r.matched_drive ?? 0, 0)} Google Drive Cotizacipón).`,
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
