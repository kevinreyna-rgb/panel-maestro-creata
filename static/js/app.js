/* ==========================================================================
   app.js — Router de los 8 espacios con carga diferida de vistas JS,
   navegación instantánea, AbortController y modales globales
   ========================================================================== */

(function (window) {
  'use strict';

  const SPACES = {
    inicio: { title: 'Inicio', script: '/static/js/views/inicio.js', skeleton: 'cards', getView: () => window.InicioView },
    panel_maestro: { title: 'Panel maestro', script: '/static/js/views/panel_maestro.js', skeleton: 'table', getView: () => window.PanelMaestroView },
    presupuesto: { title: 'Presupuesto', script: '/static/js/views/presupuesto.js', skeleton: 'cards', getView: () => window.PresupuestoView },
    promociones: { title: 'Promociones', script: '/static/js/views/promociones.js', skeleton: 'table', getView: () => window.PromocionesView },
    tiendas: { title: 'Tiendas', script: '/static/js/views/tiendas.js', skeleton: 'cards', getView: () => window.TiendasView },
    analisis: { title: 'Análisis', script: '/static/js/views/analisis.js', skeleton: 'cards', getView: () => window.AnalisisView },
    analisis_inventario: { title: 'Análisis de inventario', script: '/static/js/views/analisis_inventario.js', skeleton: 'cards', getView: () => window.AnalisisInventarioView },
    configuracion: { title: 'Configuración', script: '/static/js/views/configuracion.js', skeleton: 'table', getView: () => window.ConfiguracionView },
  };

  const FICHA_SCRIPT = '/static/js/views/ficha_producto.js';
  const TOUR_SCRIPT = '/static/js/tour.js';
  const TOUR_ENABLED = false;

  const App = {
    state: {
      user: null,
      sandboxMode: true,
      photosSync: null,
      currentSpace: 'inicio',
      spaceParams: {},
      visibleProductIds: [],
    },
    _navToken: 0,
    _scriptPromises: new Map(),

    async init() {
      this.bindShellEvents();
      await this.checkSession();
    },

    _versionedUrl(path) {
      const v = document.documentElement.getAttribute('data-asset-v') || '';
      if (!v) return path;
      return `${path}${path.includes('?') ? '&' : '?'}v=${encodeURIComponent(v)}`;
    },

    loadScript(path) {
      if (this._scriptPromises.has(path)) return this._scriptPromises.get(path);
      const p = new Promise((resolve, reject) => {
        const s = document.createElement('script');
        s.src = this._versionedUrl(path);
        s.async = true;
        s.onload = () => resolve();
        s.onerror = () => {
          this._scriptPromises.delete(path);
          reject(new Error(`No se pudo cargar ${path}`));
        };
        document.head.appendChild(s);
      });
      this._scriptPromises.set(path, p);
      return p;
    },

    async ensureSpaceLoaded(space) {
      const spec = SPACES[space];
      if (!spec) return null;
      if (!spec.getView()) {
        await this.loadScript(spec.script);
      }
      return spec.getView();
    },

    async ensureFichaLoaded() {
      if (!window.FichaProducto) {
        await this.loadScript(FICHA_SCRIPT);
      }
      return window.FichaProducto;
    },

    async ensureTourLoaded() {
      if (!window.ProductTour) {
        await this.loadScript(TOUR_SCRIPT);
      }
      return window.ProductTour;
    },

    async startTour({ manual = true } = {}) {
      if (!TOUR_ENABLED) return;
      try {
        const tour = await this.ensureTourLoaded();
        if (tour) await tour.start(this.state.currentSpace, { manual });
      } catch (err) {
        if (manual) this.toast(err.message || 'No se pudo iniciar la guía.', 'error');
      }
    },

    scheduleAutoTour(space, navToken) {
      if (!TOUR_ENABLED || !this.state.user) return;
      const seenSrv = this.state.user.tour_state && this.state.user.tour_state.seen && this.state.user.tour_state.seen[space];
      if (seenSrv) return;
      try {
        const raw = window.localStorage.getItem(`pm_tour_seen_v1_${this.state.user.id || 'anon'}`);
        const parsed = raw ? JSON.parse(raw) : {};
        if (parsed && parsed[space]) return;
      } catch (_) {}
      setTimeout(() => {
        if (!this.isCurrentNav(navToken) || !this.state.user) return;
        const modalOpen = !document.getElementById('modal-overlay').classList.contains('hidden');
        if (modalOpen) return;
        this.startTour({ manual: false });
      }, 650);
    },

    async openProductDrawer(productId, idList) {
      try {
        const fp = await this.ensureFichaLoaded();
        if (fp) fp.openDrawer(productId, idList || []);
      } catch (err) {
        this.toast(err.message, 'error');
      }
    },

    prefetchIdleViews() {
      const work = () => {
        if (!this.state.user) return;
        this.loadScript(FICHA_SCRIPT).catch(() => {});
        this.loadScript(SPACES.panel_maestro.script).catch(() => {});
      };
      if (typeof window.requestIdleCallback === 'function') {
        window.requestIdleCallback(work, { timeout: 1200 });
      } else {
        setTimeout(work, 600);
      }
    },

    isCurrentNav(token) {
      return token === this._navToken;
    },

    bindShellEvents() {
      const loginForm = document.getElementById('login-form');
      if (loginForm) {
        loginForm.addEventListener('submit', async (e) => {
          e.preventDefault();
          await this.handleLogin();
        });
      }

      const logoutBtn = document.getElementById('logout-btn');
      const doLogout = async () => {
        window.API.abortAll();
        window.API.invalidateCache();
        try { await window.API.logout(); } catch (_) {}
        this.state.user = null;
        this.showLogin();
      };
      if (logoutBtn) logoutBtn.addEventListener('click', doLogout);

      const cpLogout = document.getElementById('cp-logout');
      if (cpLogout) cpLogout.addEventListener('click', doLogout);

      const cpForm = document.getElementById('change-password-form');
      if (cpForm) {
        cpForm.addEventListener('submit', async (e) => {
          e.preventDefault();
          await this.handleForcePasswordSubmit();
        });
      }

      const changePassBtn = document.getElementById('change-pass-btn');
      if (changePassBtn) {
        changePassBtn.addEventListener('click', () => this.openVoluntaryChangePasswordModal());
      }

      document.querySelectorAll('#main-nav .nav-item').forEach((btn) => {
        btn.addEventListener('click', () => {
          const space = btn.getAttribute('data-space');
          this.closeMobileMenu();
          this.navigate(space, {});
        });
      });

      const mobileMenuBtn = document.getElementById('mobile-menu-btn');
      const sidebarCloseBtn = document.getElementById('sidebar-close-btn');
      const sidebarBackdrop = document.getElementById('sidebar-backdrop');
      if (mobileMenuBtn) mobileMenuBtn.addEventListener('click', () => this.toggleMenu());
      if (sidebarCloseBtn) sidebarCloseBtn.addEventListener('click', () => this.closeMobileMenu());
      if (sidebarBackdrop) sidebarBackdrop.addEventListener('click', () => this.closeMobileMenu());
      try {
        if (window.localStorage.getItem('creata_sidebar_collapsed') === '1') {
          const sh = document.getElementById('app-shell');
          if (sh) sh.classList.add('sidebar-collapsed');
        }
      } catch (_) {}

      const helpBtn = document.getElementById('topbar-help-btn');
      if (helpBtn) helpBtn.addEventListener('click', () => this.startTour({ manual: true }));

      const modalClose = document.getElementById('modal-close-btn');
      const modalOverlay = document.getElementById('modal-overlay');
      if (modalClose) modalClose.addEventListener('click', () => this.closeModal());
      if (modalOverlay) {
        modalOverlay.addEventListener('click', (e) => {
          if (e.target === modalOverlay) this.closeModal();
        });
      }

      document.addEventListener('click', (e) => {
        const toggleBtn = e.target.closest('.password-toggle-btn');
        if (!toggleBtn) return;
        const targetId = toggleBtn.getAttribute('data-target');
        const input = targetId
          ? document.getElementById(targetId)
          : toggleBtn.closest('.password-field') && toggleBtn.closest('.password-field').querySelector('input');
        if (!input) return;
        const showing = input.type === 'text';
        input.type = showing ? 'password' : 'text';
        toggleBtn.setAttribute('aria-pressed', showing ? 'false' : 'true');
        toggleBtn.setAttribute('aria-label', showing ? 'Mostrar contraseña' : 'Ocultar contraseña');
        toggleBtn.innerHTML = showing ? window.UI.EYE_OPEN_SVG : window.UI.EYE_OFF_SVG;
        input.focus();
      });

      document.addEventListener('error', (e) => {
        const img = e.target;
        if (!img || img.tagName !== 'IMG') return;
        const fallback = img.getAttribute('data-fallback');
        if (!fallback) return;
        const div = document.createElement('div');
        div.className = img.getAttribute('data-fallback-class') || 'thumb-missing';
        div.textContent = fallback;
        img.replaceWith(div);
      }, true);

      document.addEventListener('keydown', (e) => {
        const overlay = document.getElementById('modal-overlay');
        const modalOpen = overlay && !overlay.classList.contains('hidden');
        if (e.key === 'Escape') {
          if (modalOpen) {
            this.closeModal();
          } else if (window.FichaProducto && window.FichaProducto.isOpen()) {
            window.FichaProducto.closeDrawer();
          }
          return;
        }
        if (e.key === 'Tab' && modalOpen) {
          this._trapModalTab(e, overlay);
        }
      });
    },

    toggleMenu() {
      if (window.innerWidth <= 960) {
        const sb = document.getElementById('sidebar');
        if (sb && sb.classList.contains('open')) this.closeMobileMenu();
        else this.openMobileMenu();
        return;
      }
      const shell = document.getElementById('app-shell');
      if (!shell) return;
      const collapsed = shell.classList.toggle('sidebar-collapsed');
      try {
        window.localStorage.setItem('creata_sidebar_collapsed', collapsed ? '1' : '0');
      } catch (_) {}
    },

    openMobileMenu() {
      document.getElementById('sidebar').classList.add('open');
      document.getElementById('sidebar-backdrop').classList.remove('hidden');
    },

    closeMobileMenu() {
      document.getElementById('sidebar').classList.remove('open');
      document.getElementById('sidebar-backdrop').classList.add('hidden');
    },

    async checkSession() {
      try {
        const me = await window.API.me();
        if (me && me.authenticated && me.user) {
          this.onAuthenticated(me.user, me.sandbox_mode, me.photos_sync);
          return;
        }
      } catch (_) {}
      this.showLogin();
    },

    onUnauthorized() {
      window.API.abortAll();
      window.API.invalidateCache();
      this.state.user = null;
      this.showLogin();
    },

    _resetPasswordFields(rootEl) {
      if (!rootEl) return;
      rootEl.querySelectorAll('.password-field input').forEach((inp) => { inp.type = 'password'; });
      rootEl.querySelectorAll('.password-toggle-btn').forEach((btn) => {
        btn.setAttribute('aria-pressed', 'false');
        btn.setAttribute('aria-label', 'Mostrar contraseña');
        btn.innerHTML = window.UI.EYE_OPEN_SVG;
      });
    },

    showLogin() {
      document.getElementById('app-shell').classList.add('hidden');
      const cpScreen = document.getElementById('change-password-screen');
      if (cpScreen) cpScreen.classList.add('hidden');
      const loginScreen = document.getElementById('login-screen');
      loginScreen.classList.remove('hidden');
      this._resetPasswordFields(loginScreen);
      const errEl = document.getElementById('login-error');
      errEl.classList.add('hidden');
      errEl.textContent = '';
    },

    showForcePasswordChange() {
      window.API.abortAll();
      document.getElementById('app-shell').classList.add('hidden');
      document.getElementById('login-screen').classList.add('hidden');
      const cpScreen = document.getElementById('change-password-screen');
      if (cpScreen) {
        cpScreen.classList.remove('hidden');
        this._resetPasswordFields(cpScreen);
        const errEl = document.getElementById('cp-error');
        if (errEl) {
          errEl.classList.add('hidden');
          errEl.textContent = '';
        }
        ['cp-current', 'cp-new', 'cp-confirm'].forEach((id) => {
          const inp = document.getElementById(id);
          if (inp) inp.value = '';
        });
        const cur = document.getElementById('cp-current');
        if (cur) setTimeout(() => cur.focus(), 40);
      }
    },

    async handleForcePasswordSubmit() {
      const cur = (document.getElementById('cp-current').value || '');
      const nw = (document.getElementById('cp-new').value || '');
      const conf = (document.getElementById('cp-confirm').value || '');
      const errEl = document.getElementById('cp-error');
      errEl.classList.add('hidden');

      if (!cur || !nw || !conf) {
        errEl.textContent = 'Completa todos los campos.';
        errEl.classList.remove('hidden');
        return;
      }
      if (nw.length < 6) {
        errEl.textContent = 'La nueva contraseña debe tener al menos 6 caracteres.';
        errEl.classList.remove('hidden');
        return;
      }
      if (nw !== conf) {
        errEl.textContent = 'La confirmación no coincide con la nueva contraseña.';
        errEl.classList.remove('hidden');
        return;
      }
      const btn = document.getElementById('cp-submit');
      btn.disabled = true;
      try {
        const res = await window.API.changePassword(cur, nw, conf);
        const updatedUser = (res && res.user) || Object.assign({}, this.state.user, { must_change_password: false });
        updatedUser.must_change_password = false;
        this.toast('Contraseña actualizada.', 'success');
        this.onAuthenticated(updatedUser, this.state.sandboxMode, this.state.photosSync);
      } catch (err) {
        errEl.textContent = err.message || 'No se pudo cambiar la contraseña.';
        errEl.classList.remove('hidden');
      } finally {
        btn.disabled = false;
      }
    },

    openVoluntaryChangePasswordModal() {
      this.openModal({
        title: 'Cambiar contraseña',
        bodyHtml: `
          <div class="field-group"><label for="vcp-cur">Contraseña actual</label>${window.UI.passwordInput('vcp-cur', 'autocomplete="current-password" required')}</div>
          <div class="field-group"><label for="vcp-new">Nueva contraseña (mínimo 6 caracteres)</label>${window.UI.passwordInput('vcp-new', 'autocomplete="new-password" minlength="6" required')}</div>
          <div class="field-group"><label for="vcp-conf">Confirmar nueva contraseña</label>${window.UI.passwordInput('vcp-conf', 'autocomplete="new-password" minlength="6" required')}</div>
          <div id="vcp-err" class="form-error hidden"></div>
        `,
        footerHtml: `
          <button type="button" class="btn" id="vcp-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="vcp-save">Guardar contraseña</button>
        `,
        onBind: (d) => {
          d.querySelector('#vcp-cancel').addEventListener('click', () => this.closeModal());
          d.querySelector('#vcp-save').addEventListener('click', async () => {
            const cur = d.querySelector('#vcp-cur').value || '';
            const nw = d.querySelector('#vcp-new').value || '';
            const conf = d.querySelector('#vcp-conf').value || '';
            const errEl = d.querySelector('#vcp-err');
            if (!cur || nw.length < 6 || nw !== conf) {
              errEl.textContent = nw !== conf ? 'La confirmación no coincide.' : 'Captura contraseña actual y nueva (mínimo 6 caracteres).';
              errEl.classList.remove('hidden');
              return;
            }
            try {
              const res = await window.API.changePassword(cur, nw, conf);
              if (res && res.user) this.state.user = res.user;
              this.closeModal();
              this.toast('Contraseña actualizada.', 'success');
            } catch (err) {
              errEl.textContent = err.message;
              errEl.classList.remove('hidden');
            }
          });
        },
      });
    },

    async handleLogin() {
      const username = (document.getElementById('login-username').value || '').trim();
      const password = document.getElementById('login-password').value || '';
      const errEl = document.getElementById('login-error');
      errEl.classList.add('hidden');

      if (!username || !password) {
        errEl.textContent = 'Ingresa correo y contraseña.';
        errEl.classList.remove('hidden');
        return;
      }

      const btn = document.getElementById('login-submit');
      btn.disabled = true;
      try {
        const res = await window.API.login(username, password);
        window.API.invalidateCache();
        this.onAuthenticated(res.user, res.sandbox_mode, res.photos_sync);
      } catch (err) {
        errEl.textContent = err.message || 'No se pudo iniciar sesión.';
        errEl.classList.remove('hidden');
      } finally {
        btn.disabled = false;
      }
    },

    onAuthenticated(user, sandboxMode, photosSync) {
      this.state.user = user;
      this.state.sandboxMode = sandboxMode !== false;
      this.state.photosSync = photosSync || null;

      if (user && user.must_change_password) {
        this.showForcePasswordChange();
        return;
      }

      const cpScreen = document.getElementById('change-password-screen');
      if (cpScreen) cpScreen.classList.add('hidden');
      document.getElementById('login-screen').classList.add('hidden');
      document.getElementById('app-shell').classList.remove('hidden');

      document.getElementById('user-display-name').textContent = user.full_name || user.username;
      const roleText = (user.role_label || user.role) + (user.store_name ? ` · ${user.store_name}` : '');
      document.getElementById('user-display-role').textContent = roleText;

      const sbPill = document.getElementById('sandbox-pill');
      if (this.state.sandboxMode && this.isSystemOwner()) sbPill.classList.remove('hidden');
      else sbPill.classList.add('hidden');

      this.applyRoleVisibility();
      const allowed = this.getAllowedSpaces();
      const firstSpace = allowed.includes('inicio') ? 'inicio' : (allowed[0] || 'inicio');
      this.navigate(firstSpace, {});
      this.prefetchIdleViews();
    },

    isSystemOwner() {
      return Boolean(this.state.user && this.state.user.is_system_owner);
    },

    canManageAccounts() {
      return Boolean(this.state.user && this.state.user.can_manage_accounts);
    },

    getAllowedSpaces() {
      const u = this.state.user;
      if (!u) return [];
      if (Array.isArray(u.allowed_spaces) && u.allowed_spaces.length) return u.allowed_spaces;
      if (u.permissions && Array.isArray(u.permissions.spaces) && u.permissions.spaces.length) return u.permissions.spaces;
      if (this.isStoreManager()) return ['inicio', 'panel_maestro', 'promociones', 'tiendas'];
      return Object.keys(SPACES);
    },

    isStoreManager() {
      return this.state.user && this.state.user.role === 'gerente_tienda';
    },

    hasRole(roles) {
      if (!this.state.user) return false;
      return roles.includes(this.state.user.role);
    },

    hasFieldEdit(fieldName) {
      const perms = this.state.user && this.state.user.permissions;
      if (perms && perms.fields && perms.fields[fieldName]) {
        return Boolean(perms.fields[fieldName].editable);
      }
      return false;
    },

    hasAction(actionName) {
      const perms = this.state.user && this.state.user.permissions;
      if (perms && perms.actions && perms.actions[actionName]) {
        return Boolean(perms.actions[actionName].allowed);
      }
      return false;
    },

    canHoverPointer() {
      if (typeof window.matchMedia === 'function') {
        return window.matchMedia('(hover: hover) and (pointer: fine)').matches;
      }
      return !('ontouchstart' in window);
    },

    bindQuickViewHover(rootEl, rowMap) {
      if (!rootEl || !rowMap) return;
      const canHover = this.canHoverPointer();
      const isTouch = !canHover;

      if (canHover) {
        rootEl.addEventListener('mouseover', (e) => {
          const trig = e.target.closest('.js-photo-trigger, .js-name-trigger');
          if (!trig) return;
          if (e.relatedTarget && trig.contains(e.relatedTarget)) return;
          const pid = trig.getAttribute('data-product-id') || trig.getAttribute('data-pid');
          const row = rowMap.get(String(pid));
          if (!row) return;
          if (window.FichaProducto) {
            window.FichaProducto.scheduleQuickView(row, trig);
          } else {
            this.ensureFichaLoaded().then((fp) => {
              if (fp && trig.matches(':hover')) fp.scheduleQuickView(row, trig);
            }).catch((err) => {
              if (!window.API.isAbortError(err)) {
                this.toast(err.message || 'No se pudo cargar la ficha del producto.', 'error');
              }
            });
          }
        });
        rootEl.addEventListener('mouseout', (e) => {
          const trig = e.target.closest('.js-photo-trigger, .js-name-trigger');
          if (!trig || !window.FichaProducto) return;
          if (e.relatedTarget && trig.contains(e.relatedTarget)) return;
          window.FichaProducto.hideQuickView(180);
        });
      }

      const activateTrigger = async (trig) => {
        const pid = trig.getAttribute('data-product-id') || trig.getAttribute('data-pid');
        const row = rowMap.get(String(pid));
        if (!row) return;
        const fp = await this.ensureFichaLoaded();
        if (fp) fp.handleTouchOrClick(row, trig, isTouch);
      };

      rootEl.addEventListener('click', async (e) => {
        const trig = e.target.closest('.js-photo-trigger');
        if (!trig) return;
        e.preventDefault();
        await activateTrigger(trig);
      });

      rootEl.addEventListener('keydown', async (e) => {
        const trig = e.target.closest('.js-photo-trigger');
        if (!trig) return;
        if (e.key === ' ') {
          e.preventDefault();
        } else if (e.key === 'Enter') {
          e.preventDefault();
          await activateTrigger(trig);
        }
      });

      rootEl.addEventListener('keyup', async (e) => {
        if (e.key !== ' ') return;
        const trig = e.target.closest('.js-photo-trigger');
        if (!trig) return;
        e.preventDefault();
        await activateTrigger(trig);
      });
    },

    canApproveRole(targetRole) {
      if (!this.state.user) return false;
      if (this.state.user.role === targetRole) return true;
      const dels = this.state.user.active_delegations || [];
      return dels.some(
        (d) => d.scope_role === targetRole || d.delegator_role === targetRole || d.role === targetRole
      );
    },

    applyRoleVisibility() {
      const allowed = new Set(this.getAllowedSpaces());
      document.querySelectorAll('#main-nav .nav-item').forEach((btn) => {
        const sp = btn.getAttribute('data-space');
        btn.classList.toggle('hidden', !allowed.has(sp));
      });
    },

    async navigate(space, params) {
      const target = SPACES[space] ? space : 'inicio';
      const navToken = ++this._navToken;
      window.API.abort('space');
      window.API.abort('panel_rows');

      this.state.currentSpace = target;
      this.state.spaceParams = params || {};
      if (window.ProductTour && typeof window.ProductTour.destroy === 'function') {
        window.ProductTour.destroy();
      }
      if (window.PanelMaestroView && typeof window.PanelMaestroView.closeExcelFilterPopover === 'function') {
        window.PanelMaestroView.closeExcelFilterPopover();
      }

      document.querySelectorAll('#main-nav .nav-item').forEach((btn) => {
        btn.classList.toggle('active', btn.getAttribute('data-space') === target);
      });

      document.getElementById('space-title').textContent = SPACES[target].title;
      document.getElementById('topbar-actions').innerHTML = '';

      const container = document.getElementById('view-container');
      container.classList.toggle('panel-mode', target === 'panel_maestro');

      const alreadyLoaded = Boolean(SPACES[target].getView());
      if (!alreadyLoaded) {
        container.innerHTML = window.UI.skeleton(SPACES[target].skeleton);
      }

      try {
        const viewObj = await this.ensureSpaceLoaded(target);
        if (!this.isCurrentNav(navToken)) return;
        if (target === 'panel_maestro') {
          this.ensureFichaLoaded().catch(() => {});
        }
        if (viewObj && typeof viewObj.render === 'function') {
          await viewObj.render(container, this.state.spaceParams, navToken);
        }
        if (this.isCurrentNav(navToken)) {
          this.scheduleAutoTour(target, navToken);
        }
      } catch (err) {
        if (window.API.isAbortError(err) || !this.isCurrentNav(navToken)) return;
        container.innerHTML = `<div class="empty-state">
          <div class="empty-state-title">No se pudo cargar ${window.UI.esc(SPACES[target].title)}</div>
          <div>${window.UI.esc(err.message || 'Error de conexión')}</div>
        </div>`;
      }
    },

    setTopbarActions(html, bindFn) {
      const el = document.getElementById('topbar-actions');
      el.innerHTML = html || '';
      if (typeof bindFn === 'function') bindFn(el);
    },

    toast(message, type) {
      const wrap = document.getElementById('toast-container');
      const el = document.createElement('div');
      el.className = 'toast' + (type ? ` toast-${type}` : '');
      el.textContent = message;
      wrap.appendChild(el);
      setTimeout(() => {
        el.remove();
      }, 4000);
    },

    /* ======================================================================
       Modales reutilizables
       ====================================================================== */

    _getModalFocusables(modalEl) {
      if (!modalEl) return [];
      const selector = 'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
      return Array.from(modalEl.querySelectorAll(selector)).filter((el) => {
        if (el.closest('.hidden')) return false;
        const st = window.getComputedStyle(el);
        return st.display !== 'none' && st.visibility !== 'hidden';
      });
    },

    _trapModalTab(e, modalOverlay) {
      const dialog = document.getElementById('modal-dialog') || modalOverlay;
      const focusables = this._getModalFocusables(dialog);
      if (!focusables.length) {
        e.preventDefault();
        return;
      }
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const active = document.activeElement;
      if (e.shiftKey) {
        if (active === first || !dialog.contains(active)) {
          e.preventDefault();
          last.focus();
        }
      } else if (active === last || !dialog.contains(active)) {
        e.preventDefault();
        first.focus();
      }
    },

    openModal({ title, bodyHtml, footerHtml, wide, onBind, onClose }) {
      const overlay = document.getElementById('modal-overlay');
      const dialog = document.getElementById('modal-dialog');
      if (overlay.classList.contains('hidden')) {
        const active = document.activeElement;
        this._lastModalTrigger = active && active !== document.body ? active : null;
      }
      this._onModalClose = typeof onClose === 'function' ? onClose : null;
      dialog.classList.toggle('modal-wide', Boolean(wide));
      document.getElementById('modal-title').textContent = title || '';
      document.getElementById('modal-body').innerHTML = bodyHtml || '';
      document.getElementById('modal-footer').innerHTML = footerHtml || '';
      overlay.classList.remove('hidden');
      if (typeof onBind === 'function') onBind(dialog);
      if (!dialog.contains(document.activeElement)) {
        const focusables = this._getModalFocusables(dialog);
        if (focusables.length) focusables[0].focus();
      }
    },

    closeModal() {
      const overlay = document.getElementById('modal-overlay');
      if (overlay) overlay.classList.add('hidden');
      const trigger = this._lastModalTrigger;
      this._lastModalTrigger = null;
      if (trigger && trigger.isConnected && trigger !== document.body && typeof trigger.focus === 'function') {
        try { trigger.focus(); } catch (_) {}
      }
      const cb = this._onModalClose;
      this._onModalClose = null;
      if (typeof cb === 'function') cb();
    },

    promptProtectedAction({ title, summaryHtml, confirmLabel, danger }) {
      return new Promise((resolve) => {
        let resolved = false;
        const finish = (val) => {
          if (resolved) return;
          resolved = true;
          this._onModalClose = null;
          this.closeModal();
          resolve(val);
        };

        this.openModal({
          title: title || 'Confirmación protegida',
          onClose: () => finish(null),
          bodyHtml: `
            ${summaryHtml ? `<div class="card" style="background:var(--bg-canvas);padding:12px 14px;">${summaryHtml}</div>` : ''}
            <div class="field-group">
              <label for="prot-reason">Motivo (una línea, obligatorio)</label>
              <input type="text" id="prot-reason" maxlength="240" required>
            </div>
            <div class="field-group">
              <label for="prot-password">Contraseña personal</label>
              ${window.UI.passwordInput('prot-password', 'autocomplete="current-password" required')}
            </div>
            <div id="prot-error" class="form-error hidden"></div>
          `,
          footerHtml: `
            <button type="button" id="prot-cancel" class="btn">Cancelar</button>
            <button type="button" id="prot-confirm" class="btn ${danger ? 'btn-danger-solid' : 'btn-primary'}">${window.UI.esc(confirmLabel || 'Confirmar')}</button>
          `,
          onBind: (dialog) => {
            const reasonInput = dialog.querySelector('#prot-reason');
            const passInput = dialog.querySelector('#prot-password');
            const errEl = dialog.querySelector('#prot-error');
            const submit = () => {
              const reason = (reasonInput.value || '').trim();
              const password = passInput.value || '';
              if (!reason) {
                errEl.textContent = 'Captura el motivo en una línea.';
                errEl.classList.remove('hidden');
                reasonInput.focus();
                return;
              }
              if (!password) {
                errEl.textContent = 'Captura tu contraseña personal.';
                errEl.classList.remove('hidden');
                passInput.focus();
                return;
              }
              finish({ password, reason });
            };

            dialog.querySelector('#prot-cancel').addEventListener('click', () => finish(null));
            dialog.querySelector('#prot-confirm').addEventListener('click', submit);
            passInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') submit(); });
            setTimeout(() => reasonInput.focus(), 40);
          },
        });
      });
    },

    confirmIrreversible({ title, summaryHtml, confirmLabel, danger }) {
      return new Promise((resolve) => {
        let resolved = false;
        const finish = (ok) => {
          if (resolved) return;
          resolved = true;
          this._onModalClose = null;
          this.closeModal();
          resolve(ok);
        };
        this.openModal({
          title: title || 'Confirmar',
          onClose: () => finish(false),
          bodyHtml: summaryHtml || '',
          footerHtml: `
            <button type="button" id="conf-cancel" class="btn">Cancelar</button>
            <button type="button" id="conf-ok" class="btn ${danger ? 'btn-danger-solid' : 'btn-primary'}">${window.UI.esc(confirmLabel || 'Confirmar')}</button>
          `,
          onBind: (dialog) => {
            dialog.querySelector('#conf-cancel').addEventListener('click', () => finish(false));
            dialog.querySelector('#conf-ok').addEventListener('click', () => finish(true));
          },
        });
      });
    },

    showHowCalculatedModal(title, data) {
      let body = '';
      if (!data) {
        body = '<div class="muted">Sin detalle disponible.</div>';
      } else if (typeof data === 'string') {
        body = `<div>${window.UI.esc(data)}</div>`;
      } else if (Array.isArray(data)) {
        body = data
          .map(
            (step) => `<div class="step-row">
              <div class="step-code">${window.UI.esc(step.code || step.step || '•')}</div>
              <div>
                <div><strong>${window.UI.esc(step.label || step.name || '')}</strong></div>
                ${step.detail || step.formula ? `<div class="muted">${window.UI.esc(step.detail || step.formula)}</div>` : ''}
              </div>
              <div class="num"><strong>${window.UI.esc(step.display_value !== undefined ? step.display_value : step.value)}</strong></div>
            </div>`
          )
          .join('');
      } else {
        const rows = [];
        if (data.summary || data.why) {
          rows.push(`<div class="card" style="background:var(--bg-canvas);padding:10px 12px;">${window.UI.esc(data.summary || data.why)}</div>`);
        }
        const steps = data.steps || data.adjustments || [];
        if (Array.isArray(steps) && steps.length) {
          rows.push(
            steps
              .map(
                (s, i) => `<div class="step-row">
                  <div class="step-code">${window.UI.esc(s.code || s.step || i + 1)}</div>
                  <div>
                    <div><strong>${window.UI.esc(s.label || s.name || s.rule || '')}</strong></div>
                    ${s.formula || s.detail || s.note ? `<div class="muted">${window.UI.esc(s.formula || s.detail || s.note)}</div>` : ''}
                  </div>
                  <div class="num"><strong>${window.UI.esc(s.display_value !== undefined ? s.display_value : s.value !== undefined ? s.value : '')}</strong></div>
                </div>`
              )
              .join('')
          );
        }
        const SECTION_LABELS = {
          demand: 'Demanda y ventas (últimos 6 meses)',
          lead_time: 'Tiempos de entrega y horizonte',
          inventory_position: 'Posición de inventario',
          target_and_adjustments: 'Nivel objetivo y sugerido de compra',
          costs_without_iva: 'Costos del pedido (sin IVA)',
        };
        const FIELD_LABELS = {
          sku: 'Clave (SKU)',
          product_name: 'Producto',
          category: 'Categoría',
          sell_from_store_rule: 'Regla de inventario disponible',
          avg_monthly_clean: 'Promedio mensual limpio',
          weighted_monthly_model_share: 'Venta mensual ponderada por modelo',
          monthly_sales_adjusted: 'Venta mensual ajustada',
          model_share_pct: 'Participación en el modelo (%)',
          seasonality_index: 'Índice de estacionalidad',
          commercial_adjustment: 'Ajuste comercial',
          demand_source: 'Fuente de demanda',
          production_days: 'Días de producción',
          freight_days: 'Días de flete',
          total_days: 'Tiempo total de entrega (días)',
          target_inventory_days: 'Inventario objetivo (días)',
          coverage_horizon_months: 'Horizonte total (meses)',
          source: 'Origen del tiempo',
          cedis_available: 'Disponible en CEDIS',
          store_warehouse_available: 'Disponible en bodega de tiendas',
          store_floor_physical: 'Exhibido en piso de tiendas',
          reserved_total: 'Apartado',
          available_today: 'Disponible hoy',
          incoming_for_inventory: 'Por llegar para inventario',
          incoming_for_customer_excluded: 'Por llegar pedido cliente (excluido)',
          overdue_90_excluded_d2: 'OC vencida >90 días (excluida)',
          total_to_sell: 'Total para vender',
          coverage_months: 'Cobertura actual (meses)',
          exhibition_pieces_added: 'Piezas agregadas para exhibición',
          target_level: 'Nivel objetivo (piezas)',
          raw_need: 'Faltante bruto (piezas)',
          qty_before_budget: 'Cantidad antes de presupuesto',
          suggested_order_qty: 'Sugerido de compra (piezas)',
          out_of_budget: 'Fuera de presupuesto',
          supplier_name: 'Proveedor',
          origin: 'Origen',
          supplier_cost: 'Costo proveedor (sin IVA)',
          merchandise_cost: 'Costo mercancía (sin IVA)',
          freight_pct: 'Porcentaje de flete',
          freight_cost: 'Flete por pieza (sin IVA)',
          landed_unit_cost: 'Costo puesto en CEDIS (sin IVA)',
          order_cost_landed: 'Costo total sugerido puesto CEDIS',
          order_cbm: 'Volumen total (CBM)',
          supplier_container_warning: 'Alerta de contenedor',
          uncertified_fields: 'Datos temporales sin certificar',
        };
        const MONEY_KEYS = new Set([
          'supplier_cost', 'merchandise_cost', 'freight_cost', 'landed_unit_cost', 'order_cost_landed',
        ]);
        const PCT_KEYS = new Set(['freight_pct', 'model_share_pct']);
        const VALUE_TEXT_MAP = {
          propia_modelo: 'Venta propia y del modelo',
          produccion_mas_flete: 'Producción + flete',
          nacional: 'Nacional',
          importado: 'Importado',
        };
        const fmtVal = (k, v) => {
          if (v === null || v === undefined || v === '') return '—';
          if (typeof v === 'boolean') return v ? 'Sí' : 'No';
          if (MONEY_KEYS.has(k) && typeof v === 'number') return window.UI.moneyInline(v);
          if (PCT_KEYS.has(k) && typeof v === 'number') return window.UI.pct(v, 1);
          if (typeof v === 'number') {
            return Number.isInteger(v) ? window.UI.num(v, 0) : window.UI.num(v, 2);
          }
          if (typeof v === 'string' && VALUE_TEXT_MAP[v]) return VALUE_TEXT_MAP[v];
          if (Array.isArray(v)) {
            if (!v.length) return 'Ninguno';
            return v.map((it) => (typeof it === 'object' ? JSON.stringify(it) : String(it))).join(', ');
          }
          return String(v);
        };

        const isStore = this.isStoreManager();
        const headerKeys = ['product_name', 'sku', 'category', 'sell_from_store_rule'].filter((k) => data[k] !== undefined && data[k] !== null && data[k] !== '');
        if (headerKeys.length) {
          rows.push(
            `<div class="kv-grid">${headerKeys
              .map((k) => `<div class="kv-item"><div class="kv-label">${window.UI.esc(FIELD_LABELS[k] || k)}</div><div class="kv-value">${window.UI.esc(fmtVal(k, data[k]))}</div></div>`)
              .join('')}</div>`
          );
        }

        const sectionOrder = ['demand', 'inventory_position', 'lead_time', 'target_and_adjustments', 'costs_without_iva'];
        sectionOrder.forEach((secKey) => {
          if (isStore && secKey === 'costs_without_iva') return;
          const secObj = data[secKey];
          if (!secObj || typeof secObj !== 'object' || Array.isArray(secObj)) return;
          let monthsHtml = '';
          if (secKey === 'demand' && Array.isArray(secObj.sales_6m_monthly) && secObj.sales_6m_monthly.length) {
            monthsHtml = `<div class="row-gap" style="flex-wrap:wrap;margin-bottom:8px;">
              ${secObj.sales_6m_monthly
                .map((m) => `<span class="pill">${window.UI.esc(m.month)}: <strong>${window.UI.num(m.units ?? 0, 0)} pza</strong>${m.out_of_stock_full_month ? ' (sin stock)' : ''}</span>`)
                .join('')}
            </div>`;
          }
          const subKeys = Object.keys(secObj).filter((sk) => sk !== 'sales_6m_monthly' && sk !== 'adjustments' && secObj[sk] !== null && secObj[sk] !== undefined);
          if (!subKeys.length && !monthsHtml) return;
          rows.push(
            `<div class="card" style="padding:12px 14px;background:var(--bg-canvas);">
              <div style="font-weight:600;margin-bottom:8px;">${window.UI.esc(SECTION_LABELS[secKey] || secKey)}</div>
              ${monthsHtml}
              <div class="kv-grid">
                ${subKeys
                  .map((sk) => `<div class="kv-item"><div class="kv-label">${window.UI.esc(FIELD_LABELS[sk] || sk)}</div><div class="kv-value">${window.UI.esc(fmtVal(sk, secObj[sk]))}</div></div>`)
                  .join('')}
              </div>
            </div>`
          );
        });

        if (Array.isArray(data.uncertified_fields) && data.uncertified_fields.length) {
          rows.push(
            `<div class="card" style="padding:10px 14px;background:var(--amber-soft);border-color:var(--amber-border);">
              <strong>Datos temporales sin certificar:</strong> ${window.UI.esc(data.uncertified_fields.join(', '))}
            </div>`
          );
        }

        const handled = new Set(['steps', 'adjustments', 'summary', 'why', ...headerKeys, ...sectionOrder, 'uncertified_fields']);
        const restKeys = Object.keys(data).filter((k) => !handled.has(k) && data[k] !== null && data[k] !== undefined);
        if (restKeys.length) {
          rows.push(
            `<div class="kv-grid">${restKeys
              .map((k) => `<div class="kv-item"><div class="kv-label">${window.UI.esc(FIELD_LABELS[k] || k)}</div><div class="kv-value">${window.UI.esc(fmtVal(k, data[k]))}</div></div>`)
              .join('')}</div>`
          );
        }
        body = `<div class="stack-md">${rows.join('')}</div>`;
      }

      this.openModal({
        title: title || 'Cómo se calculó',
        wide: true,
        bodyHtml: body,
        footerHtml: '<button type="button" class="btn btn-primary" id="how-close">Cerrar</button>',
        onBind: (d) => d.querySelector('#how-close').addEventListener('click', () => this.closeModal()),
      });
    },
  };

  window.App = App;
  document.addEventListener('DOMContentLoaded', () => App.init());
})(window);
