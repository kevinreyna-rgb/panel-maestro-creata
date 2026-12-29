/* ==========================================================================
   views/panel_maestro.js — Tabla principal del Panel Maestro CREATA
   ========================================================================== */

(function (window) {
  'use strict';

  const EMPTY_FILTER_TOKEN = '__vacio__';

  const FILTER_FUNNEL_SVG = '<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 3.5h12l-4.5 5v4l-3 1.5v-5.5L2 3.5z"/></svg>';

  const BLOCKS = [
    { id: 'Producto', label: 'Producto', alwaysOpen: true },
    { id: 'Exhibición', label: 'Exhibición' },
    { id: 'Venta', label: 'Venta' },
    { id: 'Inventario', label: 'Inventario' },
    { id: 'Resurtido', label: 'Resurtido' },
    { id: 'Precio', label: 'Precio' },
  ];

  const TABS = [
    { id: 'panel_maestro', label: 'Panel maestro' },
    { id: 'sesion_compra', label: 'Sesión de compra' },
    { id: 'candidatos', label: 'Candidatos y nuevos' },
    { id: 'rezagados', label: 'Rezagados' },
    { id: 'bajas', label: 'Bajas' },
  ];

  const ROLE_PRESET_VIEWS = {
    Compras: { blocks: ['Producto', 'Venta', 'Inventario', 'Resurtido'], sort: [{ key: 'supplier_name', dir: 'asc' }] },
    Comercial: { blocks: ['Producto', 'Exhibición', 'Venta', 'Precio'], sort: [{ key: 'coverage_months', dir: 'desc' }] },
    Tienda: { blocks: ['Producto', 'Exhibición', 'Inventario'], sort: [{ key: 'name', dir: 'asc' }] },
    Dirección: { blocks: ['Producto', 'Venta', 'Inventario', 'Resurtido', 'Precio'], sort: [{ key: 'inventory_cost', dir: 'desc' }] },
    Completa: { blocks: ['Producto', 'Exhibición', 'Venta', 'Inventario', 'Resurtido', 'Precio'], sort: [{ key: 'name', dir: 'asc' }] },
    'Sin exhibir': { blocks: ['Producto', 'Exhibición', 'Inventario'], sort: [{ key: 'days_without_display', dir: 'desc' }], unexhibitedOnly: true },
  };

  // Definición base de las 23 columnas iniciales (Manual Sec. 15) + columnas extendidas
  const DEFAULT_COLUMNS_SPEC = [
    // Producto (6 columnas iniciales)
    { key: 'photos', label: 'Fotos', block: 'Producto', default_visible: true, sticky: 1 },
    { key: 'name', label: 'Producto y clave', block: 'Producto', default_visible: true, sticky: 2 },
    { key: 'supplier_name', label: 'Proveedor', block: 'Producto', default_visible: true },
    { key: 'is_top', label: 'Top', block: 'Producto', default_visible: true, protected: true, edit_field: 'is_top_manual' },
    { key: 'alerts', label: 'Alertas y semáforo', block: 'Producto', default_visible: true },
    // Exhibición (4 iniciales: incluye Días en almacén sin exhibirse — Complemento 11 dic)
    { key: 'exhibition_stores_allowed', label: 'Tiendas permitidas', block: 'Exhibición', default_visible: true, protected: true, edit_field: 'format' },
    { key: 'status', label: 'Estatus', block: 'Exhibición', default_visible: true, protected: true, edit_field: 'status' },
    { key: 'days_on_floor_no_sale', label: 'Días en piso', block: 'Exhibición', default_visible: true, align: 'right' },
    { key: 'days_without_display', label: 'Días en almacén sin exhibirse', block: 'Exhibición', default_visible: true, align: 'right' },
    // Venta (4 iniciales)
    { key: 'sales_6m', label: 'Venta últimos 6 meses y promedio', block: 'Venta', default_visible: true, align: 'right' },
    { key: 'units_per_exhibited_month', label: 'Piezas / mes exhibido', block: 'Venta', default_visible: true, align: 'right' },
    { key: 'avg_sale_discount_pct', label: 'Descuento promedio venta', block: 'Venta', default_visible: true, align: 'right' },
    { key: 'analysis_short', label: 'Análisis comercial', block: 'Venta', default_visible: true },
    // Inventario (4 iniciales)
    { key: 'available_today', label: 'Disponible hoy', block: 'Inventario', default_visible: true, align: 'right' },
    { key: 'incoming_qty', label: 'Por llegar para inventario', block: 'Inventario', default_visible: true, align: 'right' },
    { key: 'total_to_sell', label: 'Total para vender', block: 'Inventario', default_visible: true, align: 'right' },
    { key: 'coverage_months', label: 'Cobertura (meses)', block: 'Inventario', default_visible: true, align: 'right' },
    // Resurtido (3 iniciales)
    { key: 'suggested_order_qty', label: 'Sugerido', block: 'Resurtido', default_visible: true, align: 'right', is_suggested: true },
    { key: 'order_qty', label: 'Cantidad a pedir', block: 'Resurtido', default_visible: true, align: 'right', editable: true, edit_field: 'order_qty' },
    { key: 'why_replenish', label: 'Por qué (resurtido)', block: 'Resurtido', default_visible: true },
    // Precio (3 iniciales)
    { key: 'current_discount_pct', label: 'Descuento vigente', block: 'Precio', default_visible: true, align: 'right' },
    { key: 'margin_pct', label: 'Margen', block: 'Precio', default_visible: true, align: 'right', hide_for_store: true },
    { key: 'next_discount_pct', label: 'Nuevo descuento', block: 'Precio', default_visible: true, align: 'right', editable: true, edit_field: 'next_discount_pct' },
  ];

  const EXTRA_COLUMNS_SPEC = [
    { key: 'category', label: 'Categoría', block: 'Producto' },
    { key: 'subcategory', label: 'Subcategoría', block: 'Producto' },
    { key: 'top_subcategory', label: 'Subcategoría de Top', block: 'Producto' },
    { key: 'model', label: 'Modelo', block: 'Producto' },
    { key: 'collection', label: 'Colección', block: 'Producto' },
    { key: 'set_code', label: 'Número de set', block: 'Producto' },
    { key: 'characteristics', label: 'Características', block: 'Producto' },
    { key: 'supplier_type', label: 'Nacional o importado', block: 'Producto' },
    { key: 'payment_terms', label: 'Condición de pago', block: 'Producto', protected: true, edit_field: 'payment_terms' },
    { key: 'production_days', label: 'Días de producción', block: 'Producto', align: 'right', protected: true, edit_field: 'production_days' },
    { key: 'lead_time_days', label: 'Tiempo de entrega (días)', block: 'Producto', align: 'right' },
    { key: 'measures', label: 'Medidas', block: 'Producto' },
    { key: 'cbm', label: 'CBM pieza', block: 'Producto', align: 'right', protected: true, edit_field: 'cbm' },
    { key: 'performance_label', label: 'Etiqueta de desempeño', block: 'Producto' },
    { key: 'certified', label: 'Dato certificado', block: 'Producto' },
    { key: 'format', label: 'Formato de tienda', block: 'Exhibición', protected: true, edit_field: 'format' },
    { key: 'city', label: 'Ciudad', block: 'Exhibición', protected: true, edit_field: 'city' },
    { key: 'replaces_product_sku', label: 'Sustituye a', block: 'Exhibición', protected: true, edit_field: 'replaces_product_id' },
    { key: 'first_exhibition_date', label: 'Fecha primera exhibición', block: 'Exhibición' },
    { key: 'sales_base_discount_units', label: 'Venta descuento base', block: 'Venta', align: 'right' },
    { key: 'sales_aggressive_discount_units', label: 'Venta descuento agresivo', block: 'Venta', align: 'right' },
    { key: 'margin_generated_12m', label: 'Margen generado (sin IVA)', block: 'Venta', align: 'right', hide_for_store: true },
    { key: 'rotation_label', label: 'Etiqueta de rotación', block: 'Venta' },
    { key: 'analysis_label', label: 'Etiqueta análisis comercial', block: 'Venta' },
    { key: 'peaks_count', label: 'Picos', block: 'Venta', align: 'right' },
    { key: 'cedis_qty', label: 'Existencia en CEDIS', block: 'Inventario', align: 'right' },
    { key: 'stores_qty', label: 'Existencia en tiendas', block: 'Inventario', align: 'right' },
    { key: 'reserved_qty', label: 'Apartado', block: 'Inventario', align: 'right' },
    { key: 'next_arrival_date', label: 'Próxima llegada', block: 'Inventario' },
    { key: 'promo_at_arrival', label: 'Promoción en fecha de llegada', block: 'Inventario' },
    { key: 'target_level', label: 'Nivel objetivo', block: 'Resurtido', align: 'right' },
    { key: 'order_cost', label: 'Costo del pedido (sin IVA)', block: 'Resurtido', align: 'right', hide_for_store: true },
    { key: 'order_cbm', label: 'CBM del pedido', block: 'Resurtido', align: 'right' },
    { key: 'min_order_qty', label: 'Mínimo de compra', block: 'Resurtido', align: 'right', editable: true, edit_field: 'min_order_qty' },
    { key: 'order_multiple', label: 'Múltiplo de compra', block: 'Resurtido', align: 'right', editable: true, edit_field: 'order_multiple' },
    { key: 'supplier_cost', label: 'Costo proveedor (sin IVA)', block: 'Precio', align: 'right', protected: true, edit_field: 'supplier_cost', hide_for_store: true },
    { key: 'landed_cost', label: 'Costo puesto (sin IVA)', block: 'Precio', align: 'right', hide_for_store: true },
    { key: 'list_price', label: 'Precio de lista (sin IVA)', block: 'Precio', align: 'right' },
    { key: 'markup', label: 'Markup', block: 'Precio', align: 'right', hide_for_store: true },
    { key: 'suggested_discount_pct', label: 'Sugerido de descuento', block: 'Precio', align: 'right', is_suggested: true },
    { key: 'dynamic_discount_pct', label: 'Sugerido dinámico', block: 'Precio', align: 'right' },
    { key: 'real_margin_after_discount_pct', label: 'Margen real (costo registrado)', block: 'Precio', align: 'right', hide_for_store: true },
    { key: 'real_margin_landed_pct', label: 'Margen real (costo puesto)', block: 'Precio', align: 'right', hide_for_store: true },
    { key: 'price_sensitivity', label: 'Sensibilidad al precio', block: 'Precio' },
    { key: 'why_discount', label: 'Por qué (descuento)', block: 'Precio' },
  ];

  const PanelMaestroView = {
    container: null,
    state: {
      tab: 'panel_maestro',
      search: '',
      onlyRed: false,
      category: '',
      supplier: '',
      store_id: '',
      status: '',
      is_top: '',
      alert: '',
      price_sensitivity: '',
      rotation_label: '',
      performance_label: '',
      has_substitute: '',
      edited_only: '',
      is_set: '',
      unexhibitedOnly: false,
      unexhibitedColor: '',
      groupBy: '',
      sort: [], // [{ key, dir }]
      colFilters: {},
      colWidths: {},
      openBlocks: new Set(['Producto', 'Exhibición', 'Venta', 'Inventario', 'Resurtido', 'Precio']),
      visibleCols: new Set(DEFAULT_COLUMNS_SPEC.map((c) => c.key)),
      tallRows: false,
      selectedIds: new Set(),
      selectedCell: null, // { productId, field, value }
      clipboardVal: null,
      activePreset: null,
      savedViews: [],
      apiColumns: [],
      rawRows: [],
      topBar: {},
      filterOptions: {},
      canUndo: false,
      lastUndoToken: null,
      page: 1,
      pageSize: 100,
      totalCount: 0,
      hasMore: false,
      searchTimer: null,
    },
    _renderGen: 0,
    _rafHandle: null,
    _rowById: new Map(),
    _currentRows: [],
    _activeCols: [],

    initRoleDefaults() {
      if (this.state.activePreset) return;
      const role = window.App.state.user && window.App.state.user.role;
      let presetName = 'Completa';
      if (role === 'compras') presetName = 'Compras';
      else if (role === 'gerente_comercial') presetName = 'Comercial';
      else if (role === 'gerente_tienda') presetName = 'Tienda';
      else if (role === 'direccion') presetName = 'Dirección';
      this.applyPreset(presetName, true);
    },

    applyPreset(name, silent) {
      const preset = ROLE_PRESET_VIEWS[name];
      if (!preset) return;
      this.state.activePreset = name;
      this.state.openBlocks = new Set(preset.blocks);
      this.state.sort = preset.sort.slice();
      this.state.unexhibitedOnly = Boolean(preset.unexhibitedOnly);
      if (!silent) {
        this.state.page = 1;
        this.loadData();
      }
    },

    async render(container, params, navToken) {
      this.container = container;
      this._navToken = navToken;
      this.initRoleDefaults();

      // Aplicar filtros que vengan desde Inicio / Presupuesto / Análisis
      if (params && Object.keys(params).length) {
        this.state.tab = params.tab || 'panel_maestro';
        this.state.onlyRed = Boolean(params.only_red || params.semaphore === 'rojo' || params.semaphore === 'red');
        this.state.category = params.category || '';
        this.state.supplier = params.supplier || '';
        this.state.status = params.status || '';
        this.state.is_top = params.is_top !== undefined && params.is_top !== '' ? String(params.is_top) : '';
        this.state.alert = params.alert || '';
        this.state.search = params.search || '';
        this.state.price_sensitivity = params.price_sensitivity || '';
        this.state.rotation_label = params.rotation_label || '';
        this.state.performance_label = params.performance_label || '';
        this.state.has_substitute = params.has_substitute !== undefined && params.has_substitute !== '' ? String(params.has_substitute) : '';
        this.state.edited_only = params.edited_only !== undefined && params.edited_only !== '' ? String(params.edited_only) : '';
        this.state.is_set = params.is_set !== undefined && params.is_set !== '' ? String(params.is_set) : '';
        this.state.unexhibitedOnly = Boolean(params.unexhibited_only);
        this.state.unexhibitedColor = params.unexhibited_color || '';
        if (this.state.unexhibitedOnly) {
          this.state.openBlocks.add('Exhibición');
          this.state.visibleCols.add('days_without_display');
          this.state.activePreset = 'Sin exhibir';
        }
        if (params.sort_by) {
          this.state.sort = [{ key: params.sort_by, dir: params.sort_dir === 'desc' ? 'desc' : 'asc' }];
        }
        this.state.page = 1;
      }

      this.bindKeyboardOnce();
      await this.loadData();
      this.loadSavedViews();
    },

    bindKeyboardOnce() {
      if (this._kbBound) return;
      this._kbBound = true;
      const cssEsc = (v) => (typeof CSS !== 'undefined' && typeof CSS.escape === 'function' ? CSS.escape(String(v ?? '')) : String(v ?? '').replace(/["\\]/g, '\\$&'));
      document.addEventListener('keydown', (e) => {
        if (window.App.state.currentSpace !== 'panel_maestro') return;
        if (e.defaultPrevented) return;
        const tag = (e.target && e.target.tagName || '').toLowerCase();
        if (tag === 'input' || tag === 'textarea' || tag === 'select') return;
        if (e.target && e.target.closest && e.target.closest('.js-photo-trigger, button, a')) return;
        const sc = this.state.selectedCell;
        if (!sc) return;

        if (e.key === 'Enter') {
          e.preventDefault();
          const td = this.container && this.container.querySelector(`td[data-pid="${cssEsc(sc.productId)}"][data-field="${cssEsc(sc.field)}"]`);
          if (td) this.startCellEdit(td, sc.productId, sc.field);
        } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'c') {
          this.state.clipboardVal = sc.value;
          window.App.toast('Valor copiado.', 'success');
        } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'v') {
          if (this.state.clipboardVal !== null && this.state.clipboardVal !== undefined) {
            e.preventDefault();
            this.commitEdit([{ product_id: sc.productId, field: sc.field, value: this.state.clipboardVal }]);
          }
        }
      });
    },

    async loadSavedViews() {
      try {
        const res = await window.API.getViews();
        this.state.savedViews = Array.isArray(res) ? res : (res && res.views) || [];
        this.renderViewsDropdown();
      } catch (err) {
        if (!window.API.isAbortError(err)) {
          window.App.toast(err.message || 'No se pudieron cargar las vistas guardadas.', 'error');
        }
      }
    },

    async loadData(forceFresh) {
      if (this.state.tab === 'sesion_compra') {
        this.renderTopbarActions();
        this.renderAll();
        return;
      }
      const reqParams = { tab: this.state.tab };
      if (this.state.category) reqParams.category = this.state.category;
      if (this.state.supplier) reqParams.supplier = this.state.supplier;
      if (this.state.store_id) reqParams.store_id = this.state.store_id;
      if (this.state.status) reqParams.status = this.state.status;
      if (this.state.is_top) reqParams.is_top = this.state.is_top;
      if (this.state.alert) reqParams.alert = this.state.alert;
      if (this.state.price_sensitivity) reqParams.price_sensitivity = this.state.price_sensitivity;
      if (this.state.rotation_label) reqParams.rotation_label = this.state.rotation_label;
      if (this.state.performance_label) reqParams.performance_label = this.state.performance_label;
      if (this.state.has_substitute) reqParams.has_substitute = this.state.has_substitute;
      if (this.state.edited_only) reqParams.edited_only = this.state.edited_only;
      if (this.state.is_set) reqParams.is_set = this.state.is_set;
      if (this.state.unexhibitedOnly) reqParams.unexhibited_only = 1;
      if (this.state.unexhibitedColor) reqParams.unexhibited_color = this.state.unexhibitedColor;
      if (this.state.sort && this.state.sort.length === 1) {
        reqParams.sort_by = this.state.sort[0].key;
        reqParams.sort_dir = this.state.sort[0].dir;
      }
      if (this.state.onlyRed) reqParams.only_red = 1;
      if (this.state.search && this.state.search.trim()) reqParams.search = this.state.search.trim();
      if (this.state.pageSize > 0) {
        reqParams.page = this.state.page;
        reqParams.page_size = this.state.pageSize;
      }

      const applyResponse = (data) => {
        if (this._navToken && !window.App.isCurrentNav(this._navToken)) return;
        this.state.rawRows = Array.isArray(data.rows) ? data.rows : [];
        this.state.topBar = data.top_bar || {};
        this.state.filterOptions = data.filter_options || {};
        this.state.canUndo = Boolean(data.can_undo);
        this.state.totalCount = data.total_count !== undefined ? Number(data.total_count) : this.state.rawRows.length;
        this.state.hasMore = Boolean(data.has_more);
        if (Array.isArray(data.columns) && data.columns.length) {
          this.state.apiColumns = data.columns;
        }
        this.renderTopbarActions();
        this.renderAll();
      };

      if (forceFresh) {
        try {
          const data = await window.API.getPanel(reqParams, 'panel_rows');
          applyResponse(data);
        } catch (err) {
          if (!window.API.isAbortError(err)) throw err;
        }
        return;
      }

      const hasCached = Boolean(window.API.getCached('/api/panel', reqParams, 300000));
      if (!hasCached && this.container && !this.container.querySelector('#pm-table-wrap')) {
        this.container.innerHTML = window.UI.skeleton('table');
      }

      await window.API.fetchSWR('panel_rows', '/api/panel', reqParams, {
        onData: (data) => applyResponse(data),
        onError: (err) => {
          if (this.container) {
            this.container.innerHTML = `<div class="empty-state"><div class="empty-state-title">No se pudo cargar Panel maestro</div><div>${window.UI.esc(err.message)}</div></div>`;
          }
        },
      });
    },

    getAllColumnDefs() {
      const isStore = window.App.isStoreManager();
      const map = new Map();
      DEFAULT_COLUMNS_SPEC.concat(EXTRA_COLUMNS_SPEC).forEach((c) => {
        if (isStore && c.hide_for_store) return;
        map.set(c.key, Object.assign({}, c));
      });
      // Fusionar columnas dinámicas que entregue el servidor (>60 cols)
      (this.state.apiColumns || []).forEach((ac) => {
        if (!ac || !ac.key) return;
        if (isStore && ['supplier_cost', 'landed_cost', 'margin_pct', 'order_cost', 'markup', 'margin_generated_12m'].includes(ac.key)) return;
        if (map.has(ac.key)) {
          const cur = map.get(ac.key);
          if (ac.can_edit !== undefined) cur.can_edit = ac.can_edit;
          if (ac.protected !== undefined) cur.protected = ac.protected;
          if (ac.editable !== undefined) cur.editable = ac.editable;
        } else {
          map.set(ac.key, {
            key: ac.key,
            label: ac.label || ac.key,
            block: ac.block || 'Producto',
            default_visible: Boolean(ac.default_visible),
            align: ac.align || (ac.type === 'number' || ac.type === 'currency' ? 'right' : 'left'),
            editable: Boolean(ac.editable),
            protected: Boolean(ac.protected),
            can_edit: ac.can_edit,
            edit_field: ac.key,
          });
        }
      });
      return Array.from(map.values());
    },

    canUserEditCol(col) {
      if (col.can_edit !== undefined) return Boolean(col.can_edit);
      const role = window.App.state.user && window.App.state.user.role;
      if (!role || role === 'almacen' || role === 'administrador' || role === 'gerente_tienda') return false;
      const f = col.edit_field || col.key;
      const secKey = f === 'order_qty' ? 'manual_order_qty' : f === 'next_discount_pct' ? 'manual_discount_pct' : f;
      if (window.App.hasFieldEdit(secKey)) return true;
      if (['order_qty', 'manual_order_qty'].includes(f)) return role === 'compras' || role === 'direccion' || window.App.canApproveRole('direccion');
      if (['min_order_qty', 'order_multiple', 'supplier_cost', 'cost', 'cbm', 'production_days', 'payment_terms', 'supplier_payment_terms'].includes(f)) return role === 'compras';
      if (['next_discount_pct', 'manual_discount_pct'].includes(f)) {
        return role === 'gerente_comercial' || role === 'direccion' || window.App.canApproveRole('gerente_comercial');
      }
      if (['status', 'format', 'allowed_formats_json', 'city', 'allowed_cities_json', 'is_top_manual', 'replaces_product_id'].includes(f)) {
        return role === 'gerente_comercial' || window.App.canApproveRole('gerente_comercial');
      }
      return false;
    },

    renderTopbarActions() {
      const canSubmit = window.App.hasRole(['compras', 'direccion']);
      const canCreate = window.App.hasRole(['compras', 'gerente_comercial', 'direccion']);
      const canManageCategories =
        window.App.isSystemOwner() ||
        window.App.hasRole(['gerente_comercial', 'direccion']) ||
        window.App.hasAction('category_proposal_confirm') ||
        window.App.hasAction('category_proposal_approve_top_exmae') ||
        window.App.canApproveRole('gerente_comercial') ||
        window.App.canApproveRole('direccion');
      const isStore = window.App.isStoreManager();
      const isOwner = window.App.isSystemOwner();

      window.App.setTopbarActions(
        `
          ${canSubmit ? '<button type="button" class="btn btn-primary btn-sm" id="pm-open-session" title="Abre la sesión de compra por categoría con selección explícita">Abrir sesión</button>' : ''}
          ${canManageCategories ? '<button type="button" class="btn btn-sm" id="pm-categories-doc4">Categorías DOC 4</button>' : ''}
          ${canCreate ? '<button type="button" class="btn btn-sm" id="pm-new-product" title="Registra un nuevo producto en el catálogo">Alta de producto</button>' : ''}
          <button type="button" class="btn btn-sm" id="pm-undo-btn" title="Revierte el último cambio normal de esta sesión" ${this.state.canUndo ? '' : 'disabled'}>Deshacer</button>
          ${isOwner ? '<button type="button" class="btn btn-sm" id="pm-sync-photos" title="Actualiza el índice de fotos de productos y telas">Refrescar fotos</button>' : ''}
          ${!isStore ? '<button type="button" class="btn btn-sm" id="pm-export-excel" title="Descarga la tabla filtrada actual en Excel">Exportar a Excel</button>' : ''}
        `,
        (el) => {
          const openSess = el.querySelector('#pm-open-session');
          if (openSess) {
            openSess.addEventListener('click', () => {
              this.state.tab = 'sesion_compra';
              this.renderTopbarActions();
              this.renderAll();
            });
          }
          const cat4Btn = el.querySelector('#pm-categories-doc4');
          if (cat4Btn) cat4Btn.addEventListener('click', () => this.openCategoriesDoc4Modal());
          const nw = el.querySelector('#pm-new-product');
          if (nw) nw.addEventListener('click', () => this.openNewProductModal());
          const undo = el.querySelector('#pm-undo-btn');
          if (undo) undo.addEventListener('click', () => this.handleUndo());
          const sync = el.querySelector('#pm-sync-photos');
          if (sync) sync.addEventListener('click', () => this.handleSyncPhotos());
          const exp = el.querySelector('#pm-export-excel');
          if (exp) {
            exp.addEventListener('click', () => {
              const url = window.API.exportExcelUrl({
                tab: this.state.tab,
                category: this.state.category,
                supplier: this.state.supplier,
                status: this.state.status,
                only_red: this.state.onlyRed ? 1 : '',
                search: this.state.search,
              });
              window.open(url, '_blank');
            });
          }
        }
      );
    },

    alertText(a) {
      if (a && typeof a === 'object') return String(a.name || a.label || a.title || '');
      return a !== null && a !== undefined ? String(a) : '';
    },

    normFilterText(s) {
      return String(s || '')
        .normalize('NFD')
        .replace(/[\u0300-\u036f]/g, '')
        .toLowerCase()
        .trim();
    },

    getFilterTokens(r, key) {
      if (key === 'alerts') {
        const out = [];
        const semLbl = r.semaphore && r.semaphore.label ? String(r.semaphore.label).trim() : '';
        if (semLbl) out.push({ token: semLbl, label: semLbl });
        (Array.isArray(r.alerts) ? r.alerts : []).forEach((a) => {
          const t = this.alertText(a).trim();
          if (t) out.push({ token: t, label: t });
        });
        return out.length ? out : [{ token: EMPTY_FILTER_TOKEN, label: '(Vacíos)' }];
      }
      if (key === 'exhibition_stores_allowed') {
        const list = Array.isArray(r.exhibition_stores_allowed)
          ? r.exhibition_stores_allowed
          : String(r.exhibition_stores_allowed || '')
              .split(',')
              .map((x) => x.trim())
              .filter(Boolean);
        return list.length
          ? list.map((x) => ({ token: String(x), label: String(x) }))
          : [{ token: EMPTY_FILTER_TOKEN, label: '(Vacíos)' }];
      }
      if (key === 'is_top') {
        const t = r.is_top ? 'Top' : 'No';
        return [{ token: t, label: t }];
      }
      if (key === 'certified') {
        const t = r.certified ? 'Certificado' : 'Sin certificar';
        return [{ token: t, label: t }];
      }
      if (key === 'sales_6m') {
        const v = r.avg_monthly_sales;
        if (v === null || v === undefined || v === '') return [{ token: EMPTY_FILTER_TOKEN, label: '(Vacíos)' }];
        const n = Number(v);
        const lbl = Number.isNaN(n) ? String(v) : window.UI.num(n, 1);
        return [{ token: String(Number.isNaN(n) ? v : n), label: lbl, sortNum: Number.isNaN(n) ? null : n }];
      }
      const raw = r[key];
      if (raw === null || raw === undefined || raw === '' || (Array.isArray(raw) && raw.length === 0)) {
        return [{ token: EMPTY_FILTER_TOKEN, label: '(Vacíos)' }];
      }
      if (Array.isArray(raw)) {
        return raw.map((x) => ({ token: String(x), label: String(x) }));
      }
      if (typeof raw === 'number' && !Number.isNaN(raw)) {
        return [{ token: String(raw), label: String(raw), sortNum: raw }];
      }
      const strVal = String(raw).trim();
      if (!strVal) return [{ token: EMPTY_FILTER_TOKEN, label: '(Vacíos)' }];
      return [{ token: strVal, label: strVal }];
    },

    hasActiveColFilter(key) {
      const f = this.state.colFilters[key];
      if (!f) return false;
      if (typeof f === 'string') return Boolean(f.trim());
      return Boolean((f.text && f.text.trim()) || (f.values instanceof Set));
    },

    matchesColFilter(r, key, fObj) {
      if (!fObj) return true;
      if (typeof fObj === 'string') {
        const fv = this.normFilterText(fObj);
        if (!fv) return true;
        return this.normFilterText(this.getCellSearchText(r, key)).includes(fv);
      }
      const txt = this.normFilterText(fObj.text || '');
      if (txt && !this.normFilterText(this.getCellSearchText(r, key)).includes(txt)) {
        return false;
      }
      if (fObj.values instanceof Set) {
        const toks = this.getFilterTokens(r, key);
        return toks.some((t) => fObj.values.has(t.token));
      }
      return true;
    },

    getRowsFilteredIgnoringCol(ignoreColKey) {
      const s = this.state;
      const q = (s.search || '').trim().toLowerCase();
      let rows = s.rawRows.slice();

      if (q) {
        rows = rows.filter((r) => {
          const hay = [r.sku, r.name, r.model, r.supplier_name, r.category, r.subcategory, r.set_code, r.status, r.analysis_short]
            .filter(Boolean)
            .join(' ')
            .toLowerCase();
          return hay.includes(q);
        });
      }

      if (s.onlyRed) {
        rows = rows.filter((r) => window.UI.semColor(r.semaphore && r.semaphore.color) === 'rojo');
      }

      if (s.alert) {
        rows = rows.filter((r) => {
          const alerts = Array.isArray(r.alerts) ? r.alerts : [];
          return alerts.some((a) => this.alertText(a).toLowerCase().includes(s.alert.toLowerCase()));
        });
      }

      Object.keys(s.colFilters).forEach((k) => {
        if (k === ignoreColKey) return;
        const fObj = s.colFilters[k];
        if (!fObj) return;
        rows = rows.filter((r) => this.matchesColFilter(r, k, fObj));
      });
      return rows;
    },

    getFilteredSortedRows() {
      const s = this.state;
      const rows = this.getRowsFilteredIgnoringCol(null);

      // Ordenamiento: Top en rojo sube al principio si no hay orden manual o como desempate inicial
      const sortSpec = s.sort;
      rows.sort((a, b) => {
        const aTopRed = a.is_top && window.UI.semColor(a.semaphore && a.semaphore.color) === 'rojo' ? 0 : 1;
        const bTopRed = b.is_top && window.UI.semColor(b.semaphore && b.semaphore.color) === 'rojo' ? 0 : 1;
        if (aTopRed !== bTopRed) return aTopRed - bTopRed;

        for (let i = 0; i < sortSpec.length; i++) {
          const { key, dir } = sortSpec[i];
          const av = this.getSortVal(a, key);
          const bv = this.getSortVal(b, key);
          if (key === 'days_without_display') {
            if (av === null && bv === null) continue;
            if (av === null) return 1;
            if (bv === null) return -1;
          }
          let cmp = 0;
          if (typeof av === 'number' && typeof bv === 'number') cmp = av - bv;
          else cmp = String(av).localeCompare(String(bv), 'es-MX', { numeric: true });
          if (cmp !== 0) return dir === 'desc' ? -cmp : cmp;
        }
        return String(a.name || '').localeCompare(String(b.name || ''), 'es-MX');
      });

      window.App.state.visibleProductIds = rows.map((r) => r.id);
      return rows;
    },

    getCellSearchText(r, key) {
      if (key === 'alerts') return (r.alerts || []).map((a) => this.alertText(a)).join(' ') + ' ' + ((r.semaphore && r.semaphore.label) || '');
      if (key === 'is_top') return r.is_top ? 'Top' : 'No';
      if (key === 'exhibition_stores_allowed') return Array.isArray(r.exhibition_stores_allowed) ? r.exhibition_stores_allowed.join(' ') : (r.exhibition_stores_allowed || '');
      if (key === 'sales_6m') return `${r.avg_monthly_sales ?? ''}`;
      return r[key] !== undefined && r[key] !== null ? r[key] : '';
    },

    getSortVal(r, key) {
      if (key === 'sales_6m') return Number(r.avg_monthly_sales) || 0;
      if (key === 'days_without_display') {
        const v = r.days_without_display;
        return v === null || v === undefined ? null : Number(v);
      }
      if (key === 'alerts') {
        const ord = { rojo: 0, ambar: 1, gris: 2, verde: 3 };
        return ord[window.UI.semColor(r.semaphore && r.semaphore.color)] ?? 9;
      }
      const v = r[key];
      if (typeof v === 'number') return v;
      if (v === null || v === undefined) return '';
      return v;
    },

    computeLiveTopBar(rows) {
      const tb = Object.assign({}, this.state.topBar);
      const isPaginated = this.state.pageSize > 0 && this.state.totalCount > rows.length;
      const orderCost = isPaginated && tb.total_order_cost !== undefined
        ? Number(tb.total_order_cost)
        : rows.reduce((s, r) => s + (Number(r.order_qty) || 0) * (Number(r.landed_cost ?? r.supplier_cost) || 0), 0);
      const orderUnits = isPaginated && tb.total_order_units !== undefined
        ? Number(tb.total_order_units)
        : rows.reduce((s, r) => s + (Number(r.order_qty) || 0), 0);
      const orderCbm = isPaginated && tb.total_cbm !== undefined
        ? Number(tb.total_cbm)
        : rows.reduce((s, r) => s + (Number(r.order_qty) || 0) * (Number(r.cbm) || 0), 0);
      const outBudgetRows = rows.filter((r) => r.out_of_budget || (r.why_replenish && String(r.why_replenish).toLowerCase().includes('fuera de presupuesto')));
      return {
        budget_remaining: tb.budget_remaining !== undefined ? tb.budget_remaining : null,
        budget_total: tb.budget_total,
        order_cost: orderCost,
        order_units: orderUnits,
        order_cbm: orderCbm,
        out_of_budget_count: isPaginated ? (tb.out_of_budget_top_count || 0) : (outBudgetRows.length || tb.out_of_budget_top_count || 0),
        red_count: isPaginated && tb.red_count !== undefined
          ? Number(tb.red_count)
          : rows.filter((r) => window.UI.semColor(r.semaphore && r.semaphore.color) === 'rojo').length,
      };
    },

    renderAll() {
      const container = this.container;
      if (!container) return;

      const isStore = window.App.isStoreManager();
      const canSeePurchaseTab = window.App.hasRole(['compras', 'direccion', 'gerente_comercial', 'administrador']);
      const visibleTabs = TABS.filter((t) => t.id !== 'sesion_compra' || canSeePurchaseTab);
      if (this.state.tab === 'sesion_compra' && !canSeePurchaseTab) {
        this.state.tab = 'panel_maestro';
      }

      if (this.state.tab === 'sesion_compra') {
        container.innerHTML = `
          <div class="tabs-bar" id="pm-tabs">
            ${visibleTabs.map(
              (t) => `<button type="button" class="tab-btn ${this.state.tab === t.id ? 'active' : ''}" data-tab="${t.id}">${window.UI.esc(t.label)}</button>`
            ).join('')}
          </div>
          <div id="pm-sesion-host"></div>
        `;
        container.querySelectorAll('#pm-tabs .tab-btn').forEach((btn) => {
          btn.addEventListener('click', () => {
            this.state.tab = btn.getAttribute('data-tab');
            this.state.page = 1;
            this.state.selectedIds.clear();
            this.loadData();
          });
        });
        const host = container.querySelector('#pm-sesion-host');
        const mountSesion = () => {
          if (window.SesionCompraView && host) {
            window.SesionCompraView.mount(host, { category: this.state.category || '' });
          }
        };
        if (window.SesionCompraView) {
          mountSesion();
        } else {
          host.innerHTML = window.UI.skeleton('table');
          window.App.loadScript('/static/js/views/sesion_compra.js')
            .then(mountSesion)
            .catch((err) => {
              host.innerHTML = `<div class="empty-state"><div class="empty-state-title">${window.UI.esc(err.message)}</div></div>`;
            });
        }
        return;
      }

      const rows = this.getFilteredSortedRows();
      const live = this.computeLiveTopBar(rows);
      const fo = this.state.filterOptions || {};
      const cats = fo.categories || [...new Set(this.state.rawRows.map((r) => r.category).filter(Boolean))];
      const sups = fo.suppliers || [...new Set(this.state.rawRows.map((r) => r.supplier_name).filter(Boolean))];
      const statuses = fo.statuses || ['Candidato', 'Prueba', 'Maestra', 'Complemento', 'Bajo pedido', 'Rezagado', 'Outlet', 'Sustituto', 'Baja', 'Sin definir'];
      const alertsList = fo.alerts || ['Top en quiebre', 'Quiebre próximo', 'Sobrestock', 'Candidato a rezagado', 'No exhibido', 'Orden vencida más de 90 días', 'Sin datos', 'Sin foto'];

      const allCols = this.getAllColumnDefs();
      const activeCols = allCols.filter((c) => this.state.openBlocks.has(c.block) && this.state.visibleCols.has(c.key));

      // Construir barra de pestañas + barra viva + filtros + tabla
      container.innerHTML = `
        <div class="tabs-bar" id="pm-tabs">
          ${visibleTabs.map(
            (t) => `<button type="button" class="tab-btn ${this.state.tab === t.id ? 'active' : ''}" data-tab="${t.id}">${window.UI.esc(t.label)}</button>`
          ).join('')}
        </div>

        ${
          !isStore
            ? `<div class="live-summary-bar" id="pm-live-bar">
                <div class="live-metrics">
                  <div class="live-metric">
                    <span class="live-metric-label">Disponible de presupuesto (costo sin IVA)</span>
                    <span class="live-metric-value ${live.budget_remaining !== null && live.budget_remaining < 0 ? 'danger' : 'ok'}" id="live-budget-rem">${live.budget_remaining !== null ? window.UI.moneyInline(live.budget_remaining) : '—'}</span>
                  </div>
                  <div class="live-metric">
                    <span class="live-metric-label">Costo del pedido en curso (sin IVA)</span>
                    <span class="live-metric-value" id="live-order-cost">${window.UI.moneyInline(live.order_cost)}</span>
                  </div>
                  <div class="live-metric">
                    <span class="live-metric-label">CBM acumulado</span>
                    <span class="live-metric-value" id="live-order-cbm">${window.UI.num(live.order_cbm, 2)} m³</span>
                  </div>
                  <div class="live-metric">
                    <span class="live-metric-label">Líneas fuera de presupuesto</span>
                    <span class="live-metric-value ${live.out_of_budget_count > 0 ? 'danger' : ''}" id="live-oob-count">${window.UI.num(live.out_of_budget_count, 0)}</span>
                  </div>
                </div>
                <div class="row-gap">
                  <span class="pill">${window.UI.num(this.state.totalCount || rows.length, 0)} productos</span>
                  ${live.red_count > 0 ? window.UI.semBadge('rojo', `${live.red_count} en rojo`) : window.UI.semBadge('verde', '0 en rojo')}
                </div>
              </div>`
            : ''
        }

        <div class="panel-toolbar">
          <div class="toolbar-row">
            <input type="search" id="pm-search" placeholder="Buscar clave, nombre, modelo, proveedor…" value="${window.UI.esc(this.state.search)}" style="min-width:230px;">
            <select id="pm-filter-cat">
              <option value="">Categoría: todas</option>
              ${cats.map((c) => `<option value="${window.UI.esc(c)}" ${this.state.category === c ? 'selected' : ''}>${window.UI.esc(c)}</option>`).join('')}
            </select>
            <select id="pm-filter-sup">
              <option value="">Proveedor: todos</option>
              ${sups.map((c) => `<option value="${window.UI.esc(c)}" ${this.state.supplier === c ? 'selected' : ''}>${window.UI.esc(c)}</option>`).join('')}
            </select>
            <select id="pm-filter-status">
              <option value="">Estatus: todos</option>
              ${statuses.map((c) => `<option value="${window.UI.esc(c)}" ${this.state.status === c ? 'selected' : ''}>${window.UI.esc(c)}</option>`).join('')}
            </select>
            <select id="pm-filter-top">
              <option value="">Top: todos</option>
              <option value="1" ${this.state.is_top === '1' ? 'selected' : ''}>Solo Top</option>
              <option value="0" ${this.state.is_top === '0' ? 'selected' : ''}>No Top</option>
            </select>
            <select id="pm-filter-alert">
              <option value="">Alerta: todas</option>
              ${alertsList.map((a) => `<option value="${window.UI.esc(a)}" ${this.state.alert === a ? 'selected' : ''}>${window.UI.esc(a)}</option>`).join('')}
            </select>
            <button type="button" id="pm-only-red" class="btn btn-sm ${this.state.onlyRed ? 'btn-danger-solid' : 'btn-danger'}">Solo rojos</button>
            <select id="pm-group-by">
              <option value="">Sin agrupar</option>
              <option value="supplier_name" ${this.state.groupBy === 'supplier_name' ? 'selected' : ''}>Agrupar por proveedor</option>
              <option value="category" ${this.state.groupBy === 'category' ? 'selected' : ''}>Agrupar por categoría</option>
              <option value="model" ${this.state.groupBy === 'model' ? 'selected' : ''}>Agrupar por modelo</option>
              <option value="set_code" ${this.state.groupBy === 'set_code' ? 'selected' : ''}>Agrupar por set</option>
            </select>
          </div>

          <div class="toolbar-row" style="justify-content:space-between;">
            <div class="block-toggles" id="pm-blocks">
              ${BLOCKS.map(
                (b) => `<button type="button" class="block-chip ${this.state.openBlocks.has(b.id) ? 'open' : ''}" data-block="${b.id}" ${b.alwaysOpen ? 'disabled' : ''}>${this.state.openBlocks.has(b.id) ? '▾' : '▸'} ${window.UI.esc(b.label)}</button>`
              ).join('')}
            </div>
            <div class="row-gap">
              <select id="pm-views-select" title="Vistas guardadas"></select>
              <button type="button" class="btn btn-xs" id="pm-save-view" title="Guarda los filtros, bloques y orden actuales">Guardar vista</button>
              <button type="button" class="btn btn-xs" id="pm-cols-picker" title="Selecciona qué columnas mostrar u ocultar">Columnas (${activeCols.length}/${allCols.length})</button>
              <button type="button" class="btn btn-xs" id="pm-row-height" title="Cambia el tamaño de las fotos en la tabla">${this.state.tallRows ? 'Fila compacta' : 'Imagen grande'}</button>
            </div>
          </div>
        </div>

        <div id="pm-bulk-bar" class="bulk-bar ${this.state.selectedIds.size ? '' : 'hidden'}">
          <div><strong id="pm-bulk-count">${this.state.selectedIds.size}</strong> seleccionados</div>
          <div class="row-gap">
            ${window.App.hasRole(['compras', 'direccion']) ? '<button type="button" class="btn btn-xs btn-primary" id="bulk-accept-suggested" title="Aplica la cantidad sugerida a las filas seleccionadas">Aceptar sugeridos</button>' : ''}
            ${(window.App.hasFieldEdit('manual_discount_pct') || window.App.hasRole(['gerente_comercial', 'direccion'])) ? '<button type="button" class="btn btn-xs btn-primary" id="bulk-apply-discount" title="Asigna el mismo descuento a todas las filas seleccionadas">Aplicar descuento</button>' : ''}
            ${(window.App.hasFieldEdit('status') || window.App.hasFieldEdit('cost') || window.App.hasRole(['gerente_comercial', 'compras'])) ? '<button type="button" class="btn btn-xs" id="bulk-protected-edit" title="Modifica un campo protegido en bloque con motivo y contraseña">Editar campo protegido</button>' : ''}
            <button type="button" class="btn btn-xs" id="bulk-clear" title="Quita la selección actual de filas">Limpiar selección</button>
          </div>
        </div>

        <div class="table-scroll-wrap" id="pm-table-wrap"></div>

        <div class="row-between" style="margin-top:8px;" id="pm-pagination">
          <div class="muted">
            ${this.renderRangeText(rows.length)}
          </div>
          <div class="row-gap">
            <select id="pm-page-size" style="padding:4px 7px;">
              <option value="100" ${this.state.pageSize === 100 ? 'selected' : ''}>100 por página</option>
              <option value="250" ${this.state.pageSize === 250 ? 'selected' : ''}>250 por página</option>
              <option value="500" ${this.state.pageSize === 500 ? 'selected' : ''}>500 por página</option>
              <option value="0" ${this.state.pageSize === 0 ? 'selected' : ''}>Todos</option>
            </select>
            ${
              this.state.pageSize > 0
                ? `<button type="button" class="btn btn-xs" id="pm-prev-page" ${this.state.page <= 1 ? 'disabled' : ''}>← Anterior</button>
                   <span>Página ${this.state.page}</span>
                   <button type="button" class="btn btn-xs" id="pm-next-page" ${this.state.hasMore ? '' : 'disabled'}>Siguiente →</button>`
                : ''
            }
          </div>
        </div>
      `;

      this.renderViewsDropdown();
      this.bindToolbarEvents();
      this.mountTable(activeCols, rows);
    },

    renderViewsDropdown() {
      const sel = this.container && this.container.querySelector('#pm-views-select');
      if (!sel) return;
      const presetOpts = Object.keys(ROLE_PRESET_VIEWS)
        .map((k) => `<option value="preset:${k}" ${this.state.activePreset === k ? 'selected' : ''}>Vista ${k}</option>`)
        .join('');
      const savedOpts = (this.state.savedViews || [])
        .map((v) => `<option value="saved:${window.UI.esc(v.id)}">${window.UI.esc(v.name)}</option>`)
        .join('');
      sel.innerHTML = `<optgroup label="Vistas por rol">${presetOpts}</optgroup>${savedOpts ? `<optgroup label="Mis vistas">${savedOpts}</optgroup>` : ''}`;
    },

    cancelRowStream() {
      this._renderGen += 1;
      if (this._rafHandle) {
        cancelAnimationFrame(this._rafHandle);
        this._rafHandle = null;
      }
    },

    buildBodyRowItems(cols, rows) {
      const items = [];
      if (this.state.groupBy) {
        const groups = new Map();
        rows.forEach((r) => {
          const gKey = r[this.state.groupBy] || 'Sin asignar';
          if (!groups.has(gKey)) groups.set(gKey, []);
          groups.get(gKey).push(r);
        });
        const isStore = window.App.isStoreManager();
        groups.forEach((gRows, gName) => {
          const gUnits = gRows.reduce((s, r) => s + (Number(r.order_qty) || 0), 0);
          const gCost = gRows.reduce((s, r) => s + (Number(r.order_qty) || 0) * (Number(r.landed_cost ?? r.supplier_cost) || 0), 0);
          const gCbm = gRows.reduce((s, r) => s + (Number(r.order_qty) || 0) * (Number(r.cbm) || 0), 0);
          items.push({
            type: 'group',
            html: `<tr class="group-header-row"><td colspan="${cols.length + 1}">${window.UI.esc(gName)} · ${gRows.length} productos · Pedido: ${window.UI.num(gUnits, 0)} pzas${!isStore ? ` · ${window.UI.moneyInline(gCost, 'costo')}` : ''} · ${window.UI.num(gCbm, 2)} CBM</td></tr>`,
          });
          gRows.forEach((r) => items.push({ type: 'row', row: r }));
        });
      } else {
        rows.forEach((r) => items.push({ type: 'row', row: r }));
      }
      return items;
    },

    /**
     * Renderizado progresivo por lotes (rAF): pinta las primeras 60 filas al
     * instante y transmite el resto en bloques de 60 sin bloquear el hilo UI.
     */
    mountTable(cols, rows) {
      const wrap = this.container && this.container.querySelector('#pm-table-wrap');
      if (!wrap) return;
      this.cancelRowStream();
      const gen = this._renderGen;
      this._currentRows = rows;
      this._activeCols = cols;
      this._rowById = new Map(rows.map((r) => [String(r.id), r]));

      if (!rows.length) {
        wrap.innerHTML = `<div class="empty-state" style="margin:24px;">
          <div class="empty-state-title">Sin productos que coincidan con los filtros</div>
          <div>Ajusta los filtros activos o verifica si faltan datos por capturar.</div>
        </div>`;
        return;
      }

      const items = this.buildBodyRowItems(cols, rows);
      const CHUNK = 60;
      const firstSlice = items.slice(0, CHUNK);
      const firstHtml = firstSlice
        .map((it) => (it.type === 'group' ? it.html : this.renderRowHtml(it.row, cols)))
        .join('');

      wrap.innerHTML = this.renderTableShellHtml(cols, rows, firstHtml);
      this.bindDelegatedTableEvents(wrap);

      if (items.length > CHUNK) {
        const tbody = wrap.querySelector('tbody');
        let cursor = CHUNK;
        const pump = () => {
          if (gen !== this._renderGen || !tbody || !tbody.isConnected) return;
          const end = Math.min(items.length, cursor + CHUNK);
          const chunkHtml = [];
          for (let i = cursor; i < end; i++) {
            const it = items[i];
            chunkHtml.push(it.type === 'group' ? it.html : this.renderRowHtml(it.row, cols));
          }
          tbody.insertAdjacentHTML('beforeend', chunkHtml.join(''));
          cursor = end;
          if (cursor < items.length) {
            this._rafHandle = requestAnimationFrame(pump);
          } else {
            this._rafHandle = null;
          }
        };
        this._rafHandle = requestAnimationFrame(pump);
      }
    },

    renderTableShellHtml(cols, rows, initialBodyHtml) {
      // Agrupar encabezados por bloque
      const blockSpans = [];
      cols.forEach((c) => {
        const last = blockSpans[blockSpans.length - 1];
        if (last && last.block === c.block) last.span += 1;
        else blockSpans.push({ block: c.block, span: 1 });
      });

      const allSelected = rows.length > 0 && rows.every((r) => this.state.selectedIds.has(r.id));

      const thead = `
        <thead>
          <tr class="group-row">
            <th class="sticky-left-0" style="width:34px;text-align:center;">
              <input type="checkbox" id="pm-select-all" ${allSelected ? 'checked' : ''} aria-label="Seleccionar todo">
            </th>
            ${blockSpans
              .map((bs, idx) => `<th colspan="${bs.span}" class="${idx === 0 ? 'sticky-left-1' : ''}">${window.UI.esc(bs.block)}</th>`)
              .join('')}
          </tr>
          <tr class="col-row">
            <th class="sticky-left-0 th-no-filter" style="width:34px;"></th>
            ${cols
              .map((c) => {
                const sEntry = this.state.sort.find((x) => x.key === c.key);
                const arrow = sEntry ? (sEntry.dir === 'asc' ? ' ▲' : ' ▼') : '';
                const stickyCls = c.sticky === 1 ? 'sticky-left-1' : c.sticky === 2 ? 'sticky-left-2' : '';
                const alignCls = c.align === 'right' ? 'num' : '';
                const customW = this.state.colWidths[c.key];
                const wStyle = customW ? ` style="width:${customW}px;min-width:${customW}px;"` : '';
                const noFilter = c.key === 'photos';
                const filterActive = !noFilter && this.hasActiveColFilter(c.key);
                const filterBtn = noFilter
                  ? ''
                  : `<button type="button" class="th-filter-btn ${filterActive ? 'is-active' : ''}" data-filter-key="${window.UI.esc(c.key)}" title="Filtrar u ordenar ${window.UI.esc(c.label)}" aria-label="Filtrar ${window.UI.esc(c.label)}">${FILTER_FUNNEL_SVG}</button>`;
                return `<th class="${stickyCls} ${alignCls} ${noFilter ? 'th-no-filter' : ''}" data-sort-key="${window.UI.esc(c.key)}"${wStyle} title="Clic para ordenar · Shift+clic orden múltiple"><span class="th-label-txt">${window.UI.esc(c.label)}${arrow}</span>${filterBtn}<span class="col-resize-handle" data-resize-key="${window.UI.esc(c.key)}" title="Ajustar ancho"></span></th>`;
              })
              .join('')}
          </tr>
        </thead>
      `;

      // Fila de totales de lo filtrado
      const isStore = window.App.isStoreManager();
      const totAvail = rows.reduce((s, r) => s + (Number(r.available_today) || 0), 0);
      const totInc = rows.reduce((s, r) => s + (Number(r.incoming_qty) || 0), 0);
      const totSell = rows.reduce((s, r) => s + (Number(r.total_to_sell) || 0), 0);
      const totSug = rows.reduce((s, r) => s + (Number(r.suggested_order_qty) || 0), 0);
      const totOrd = rows.reduce((s, r) => s + (Number(r.order_qty) || 0), 0);
      const totCost = rows.reduce((s, r) => s + (Number(r.order_qty) || 0) * (Number(r.landed_cost ?? r.supplier_cost) || 0), 0);
      const totCbm = rows.reduce((s, r) => s + (Number(r.order_qty) || 0) * (Number(r.cbm) || 0), 0);

      const tfoot = `
        <tfoot>
          <tr>
            <td class="sticky-left-0"></td>
            ${cols
              .map((c, idx) => {
                const stickyCls = c.sticky === 1 ? 'sticky-left-1' : c.sticky === 2 ? 'sticky-left-2' : '';
                if (idx === 0) return `<td class="${stickyCls}">Totales</td>`;
                if (c.key === 'name') return `<td class="${stickyCls}">${window.UI.num(rows.length, 0)} filas</td>`;
                if (c.key === 'available_today') return `<td class="num">${window.UI.num(totAvail, 0)}</td>`;
                if (c.key === 'incoming_qty') return `<td class="num">${window.UI.num(totInc, 0)}</td>`;
                if (c.key === 'total_to_sell') return `<td class="num">${window.UI.num(totSell, 0)}</td>`;
                if (c.key === 'suggested_order_qty') return `<td class="num">${window.UI.num(totSug, 0)}</td>`;
                if (c.key === 'order_qty') return `<td class="num">${window.UI.num(totOrd, 0)}</td>`;
                if (c.key === 'order_cost' && !isStore) return `<td class="money">${window.UI.money(totCost, 'costo')}</td>`;
                if (c.key === 'order_cbm') return `<td class="num">${window.UI.num(totCbm, 2)}</td>`;
                return '<td></td>';
              })
              .join('')}
          </tr>
        </tfoot>
      `;

      return `<table class="pm-table ${this.state.tallRows ? 'row-tall' : ''}">${thead}<tbody>${initialBodyHtml}</tbody>${tfoot}</table>`;
    },

    renderRowHtml(r, cols) {
      const checked = this.state.selectedIds.has(r.id);
      const sem = r.semaphore || {};
      const semCol = window.UI.semColor(sem.color);

      const tds = cols.map((c) => this.renderCellHtml(r, c, semCol)).join('');
      return `<tr data-row-id="${window.UI.esc(r.id)}" class="${checked ? 'selected-row' : ''}">
        <td class="sticky-left-0" style="text-align:center;">
          <input type="checkbox" class="js-row-check" data-pid="${window.UI.esc(r.id)}" ${checked ? 'checked' : ''} aria-label="Seleccionar ${window.UI.esc(r.name)}">
        </td>
        ${tds}
      </tr>`;
    },

    getLastAuditTitle(r, field) {
      const a = (r.last_audit && (r.last_audit[field] || r.last_audit[field === 'order_qty' ? 'manual_order_qty' : field === 'next_discount_pct' ? 'manual_discount_pct' : field])) || null;
      const ov = (r.overrides && r.overrides[field]) || null;
      const src = a || ov;
      if (!src || typeof src !== 'object') return '';
      const who = src.user || src.username || src.by || '';
      const when = src.at || src.created_at || src.updated_at || '';
      const parts = [];
      if (who || when) parts.push(`Último cambio: ${[who, when].filter(Boolean).join(' · ')}`);
      if (src.old_value !== undefined && src.new_value !== undefined) parts.push(`${src.old_value} → ${src.new_value}`);
      if (src.reason) parts.push(`Motivo: ${src.reason}`);
      return parts.join(' | ');
    },

    renderCellHtml(r, col, semCol) {
      const stickyCls = col.sticky === 1 ? 'sticky-left-1' : col.sticky === 2 ? 'sticky-left-2' : '';
      const alignCls = col.align === 'right' ? 'num' : '';
      const canEdit = this.canUserEditCol(col);
      const field = col.edit_field || col.key;
      const isSelected = this.state.selectedCell && this.state.selectedCell.productId === r.id && this.state.selectedCell.field === field;

      // 1. Foto del producto en tabla (las telas viven dentro de la ficha del producto y en vista rápida)
      if (col.key === 'photos') {
        return `<td class="${stickyCls}">${window.UI.dualPhotos(r.photo_product_url, r.photo_finish_url, r.name, r.id, { hideFinish: true })}</td>`;
      }

      // 2. Producto y clave (con punto de semáforo y acceso a vista rápida / ficha)
      if (col.key === 'name') {
        return `<td class="${stickyCls} prod-identity">
          <div style="display:flex;align-items:flex-start;gap:7px;">
            <span class="sem-dot ${semCol}" style="margin-top:5px;" title="${window.UI.esc(semCol)}"></span>
            <div style="min-width:0;">
              <button type="button" class="prod-name-btn js-name-trigger" data-product-id="${window.UI.esc(r.id)}">${window.UI.esc(r.name)}</button>
              <div class="prod-sku">${window.UI.esc(r.sku)}${r.set_code ? ` · <a href="#" class="js-set-group" data-set="${window.UI.esc(r.set_code)}">Set ${window.UI.esc(r.set_code)}</a>` : ''}</div>
            </div>
          </div>
        </td>`;
      }

      // 3. Top (protegida)
      if (col.key === 'is_top') {
        const cls = [col.protected && canEdit ? 'cell-protected' : '', isSelected ? 'cell-selected' : ''].join(' ');
        return `<td class="${cls}" data-pid="${window.UI.esc(r.id)}" data-field="is_top_manual" data-protected="${col.protected && canEdit ? '1' : '0'}">
          ${r.is_top ? '<span class="pill pill-top">Top</span>' : '<span class="muted">—</span>'}
          ${col.protected && canEdit ? '<span class="lock-icon" title="Celda protegida">🔒</span>' : ''}
        </td>`;
      }

      // 4. Alertas + Semáforo con palabra, ícono y botón de acción en rojo
      if (col.key === 'alerts') {
        const sem = r.semaphore || {};
        const alerts = Array.isArray(r.alerts) ? r.alerts : [];
        const actionBtn =
          semCol === 'rojo' && sem.action
            ? `<button type="button" class="btn btn-xs btn-danger js-row-action" data-pid="${window.UI.esc(r.id)}" data-action="${window.UI.esc(sem.action)}">${window.UI.esc(sem.action)}</button>`
            : '';
        return `<td class="cell-sem-${semCol}" style="min-width:190px;">
          <div class="stack-sm" style="gap:4px;">
            <div class="row-gap">
              ${window.UI.semBadge(semCol, sem.label || sem.reason, sem.icon)}
              ${actionBtn}
            </div>
            ${alerts.length ? `<div class="row-gap">${alerts.slice(0, 3).map((a) => `<span class="pill" title="${window.UI.esc((a && a.detail) || '')}">${window.UI.esc(this.alertText(a))}</span>`).join('')}</div>` : ''}
          </div>
        </td>`;
      }

      // 5. Tiendas permitidas con indicador de exhibido (soporta objeto {store_name, state} y string)
      if (col.key === 'exhibition_stores_allowed') {
        const stMap = r.exhibition_status_by_store || {};
        const allowed = Array.isArray(r.exhibition_stores_allowed) ? r.exhibition_stores_allowed : [];
        const stateToClass = (stVal) => {
          const s = String(stVal || '').toLowerCase();
          if (s === 'en piso') return 'en-piso';
          if (s === 'falta') return 'falta';
          if (s === 'sin stock') return 'sin-stock';
          if (s === 'no aplica') return 'no-aplica';
          return 'sin-espacio';
        };
        const chips = Object.keys(stMap).length
          ? Object.keys(stMap)
              .map((sn) => {
                const raw = stMap[sn];
                const storeLabel = (raw && typeof raw === 'object' ? (raw.store_name || raw.store_code) : null) || sn;
                const stVal = (raw && typeof raw === 'object' ? (raw.state || raw.status) : raw) || '—';
                const cls = stateToClass(stVal);
                return `<span class="store-chip ${cls}" title="${window.UI.esc(storeLabel)}: ${window.UI.esc(stVal)}">${window.UI.esc(storeLabel)}: ${window.UI.esc(stVal)}</span>`;
              })
              .join('')
          : allowed.map((sn) => `<span class="store-chip">${window.UI.esc(sn)}</span>`).join('') || '<span class="muted">—</span>';
        const protCls = canEdit ? 'cell-protected' : '';
        const auditTip = this.getLastAuditTitle(r, 'format');
        return `<td class="${protCls}" data-pid="${window.UI.esc(r.id)}" data-field="format" data-protected="${canEdit ? '1' : '0'}"${auditTip ? ` title="${window.UI.esc(auditTip)}"` : ''}><div class="store-chips">${chips}${canEdit ? '<span class="lock-icon">🔒</span>' : ''}</div></td>`;
      }

      // 5b. Días en almacén sin exhibirse (Complemento 11 dic Sec. 2)
      if (col.key === 'days_without_display') {
        const dwd = r.days_without_display;
        if (dwd === null || dwd === undefined) {
          return '<td class="num"><span class="muted">—</span></td>';
        }
        const onFloor =
          Number(dwd) === 0 &&
          (r.unexhibited_applies === false || (!r.unexhibited_variant && !(Number(r.unexhibited_qty) > 0)));
        if (onFloor) {
          return `<td class="num cell-sem-verde" style="min-width:150px;">
            <div class="row-gap" style="justify-content:flex-end;">
              <strong>0 días</strong>
              ${window.UI.semBadge('verde', 'En piso')}
            </div>
          </td>`;
        }
        const isStore = window.App.isStoreManager();
        const uCol = window.UI.semColor(r.unexhibited_color || (r.unexhibited_semaphore && r.unexhibited_semaphore.color) || 'verde');
        const variant = r.unexhibited_variant || (r.unexhibited_no_prior_history ? 'sin historia previa' : '');
        const moneyHtml = !isStore && r.unexhibited_money_stopped !== undefined && r.unexhibited_money_stopped !== null
          ? `<div class="muted">${window.UI.moneyInline(r.unexhibited_money_stopped, 'costo')}</div>`
          : '';
        const actionHtml = uCol === 'rojo'
          ? `<div style="margin-top:4px;"><button type="button" class="btn btn-xs btn-danger js-exhibir-btn" data-pid="${window.UI.esc(r.id)}">Exhibir</button></div>`
          : uCol === 'ambar'
            ? `<div class="muted" style="margin-top:3px;">Proponer en el siguiente intercambio</div>`
            : '';
        return `<td class="num cell-sem-${uCol}" style="min-width:170px;">
          <div class="row-gap" style="justify-content:flex-end;">
            <strong>${window.UI.num(dwd, 0)} días</strong>
            ${window.UI.semBadge(uCol, variant || (uCol === 'rojo' ? '60 o más' : uCol === 'ambar' ? '30 a 59' : 'Menos de 30'))}
          </div>
          ${moneyHtml}
          ${actionHtml}
        </td>`;
      }

      // 6. Venta 6 meses + promedio mensual (NUNCA venta diaria)
      if (col.key === 'sales_6m') {
        const s6 = Array.isArray(r.sales_6m) ? r.sales_6m : [];
        const list = s6.map((m) => (m.out_of_stock_full_month ? `<span class="muted" title="Mes completo sin existencia">${m.units}*</span>` : m.units)).join(' · ');
        return `<td class="num" style="min-width:155px;">
          <div><strong>${window.UI.num(r.avg_monthly_sales, 1)}</strong> <span class="muted">/ mes</span></div>
          ${list ? `<div class="muted">${list}</div>` : ''}
        </td>`;
      }

      // 7. Piezas por mes exhibido
      if (col.key === 'units_per_exhibited_month') {
        const v = r.units_per_exhibited_month;
        if (v === null || v === undefined || v === 'muestra insuficiente') {
          return `<td class="num"><span class="muted">muestra insuficiente</span></td>`;
        }
        return `<td class="num">${window.UI.num(v, 1)}</td>`;
      }

      // 8. Cobertura en meses (1 decimal)
      if (col.key === 'coverage_months') {
        const indCov = r.indicators && r.indicators.exceso ? window.UI.semColor(r.indicators.exceso.color) : '';
        return `<td class="num ${indCov ? 'cell-sem-' + indCov : ''}">${window.UI.months(r.coverage_months)}</td>`;
      }

      // 9. Disponible hoy (tooltip desglose)
      if (col.key === 'available_today') {
        const tip = r.inventory_breakdown_text || `CEDIS: ${r.cedis_qty ?? 0} · Tiendas: ${r.stores_qty ?? 0} · Apartado: ${r.reserved_qty ?? 0}`;
        return `<td class="num" title="${window.UI.esc(tip)}"><strong>${window.UI.num(r.available_today, 0)}</strong></td>`;
      }

      // 10. Por llegar para inventario
      if (col.key === 'incoming_qty') {
        const badge90 = r.has_overdue_90 ? `<div>${window.UI.semBadge('rojo', `Orden vencida >90d (${r.overdue_90_qty})`)}</div>` : '';
        return `<td class="num">
          <div>${window.UI.num(r.incoming_qty, 0)}</div>
          ${r.next_arrival_date ? `<div class="muted">${window.UI.esc(r.next_arrival_date)}</div>` : ''}
          ${badge90}
        </td>`;
      }

      // 11. Sugerido (texto gris con ícono, clic muestra "por qué" / cómo se calculó)
      if (col.is_suggested) {
        const v = r[col.key];
        const disp = col.key.includes('discount') ? window.UI.pct(v) : window.UI.num(v, 0);
        const why = col.key.includes('discount') ? r.why_discount : r.why_replenish;
        return `<td class="num cell-suggested js-show-why" data-pid="${window.UI.esc(r.id)}" data-why-type="${col.key.includes('discount') ? 'discount' : 'replenish'}" title="${window.UI.esc(why || 'Ver cómo se calculó')}">
          <span class="suggest-icon" aria-hidden="true">✦</span>${disp}
        </td>`;
      }

      // 12. Cantidad a pedir (editable normal + estado editada con sugerido original y 1 clic regresar)
      if (col.key === 'order_qty') {
        const edited = Boolean(r.order_qty_edited);
        const cls = [
          'num',
          canEdit ? 'cell-editable' : '',
          edited ? 'cell-edited' : '',
          isSelected ? 'cell-selected' : '',
        ].join(' ');
        const lastInfo = this.getLastAuditTitle(r, 'order_qty');
        return `<td class="${cls}" data-pid="${window.UI.esc(r.id)}" data-field="order_qty" data-editable="${canEdit ? '1' : '0'}" title="${window.UI.esc(lastInfo)}">
          <div><strong>${window.UI.num(r.order_qty, 0)}</strong>${canEdit ? '<span class="edit-hint">✎</span>' : ''}</div>
          ${
            edited
              ? `<div class="cell-orig-sub"><span>Sug: ${window.UI.num(r.suggested_order_qty, 0)}</span>${canEdit ? `<button type="button" class="revert-btn js-revert-cell" data-pid="${window.UI.esc(r.id)}" data-field="order_qty">Regresar</button>` : ''}</div>`
              : ''
          }
        </td>`;
      }

      // 13. Nuevo descuento (editable por Gerente comercial y Dirección con recálculo inmediato de precio final)
      if (col.key === 'next_discount_pct') {
        const edited = Boolean(r.discount_edited);
        const cls = [
          'num',
          canEdit ? 'cell-editable' : '',
          edited ? 'cell-edited' : '',
          isSelected ? 'cell-selected' : '',
        ].join(' ');
        const lastInfo = this.getLastAuditTitle(r, 'next_discount_pct');
        const nextNet = r.next_net_price !== undefined && r.next_net_price !== null
          ? Number(r.next_net_price)
          : (r.list_price ? Math.round(Number(r.list_price) * (1 - Number(r.next_discount_pct || 0) / 100) * 100) / 100 : null);
        return `<td class="${cls}" data-pid="${window.UI.esc(r.id)}" data-field="next_discount_pct" data-editable="${canEdit ? '1' : '0'}" title="${window.UI.esc(lastInfo)}">
          <div><strong>${window.UI.pct(r.next_discount_pct)}</strong>${canEdit ? '<span class="edit-hint">✎</span>' : ''}</div>
          ${nextNet !== null && nextNet > 0 ? `<div class="muted">${window.UI.moneyInline(nextNet)}</div>` : ''}
          ${
            edited
              ? `<div class="cell-orig-sub"><span>Sug: ${window.UI.pct(r.suggested_discount_pct)}</span>${canEdit ? `<button type="button" class="revert-btn js-revert-cell" data-pid="${window.UI.esc(r.id)}" data-field="next_discount_pct">Regresar</button>` : ''}</div>`
              : ''
          }
        </td>`;
      }

      // 14. Columnas monetarias
      if (['supplier_cost', 'landed_cost', 'order_cost', 'margin_generated_12m'].includes(col.key)) {
        const prot = col.protected && canEdit;
        const lastInfo = this.getLastAuditTitle(r, field);
        return `<td class="money ${prot ? 'cell-protected' : ''}" data-pid="${window.UI.esc(r.id)}" data-field="${window.UI.esc(field)}" data-protected="${prot ? '1' : '0'}"${lastInfo ? ` title="${window.UI.esc(lastInfo)}"` : ''}>
          ${window.UI.money(r[col.key], col.key === 'margin_generated_12m' ? 'margen' : 'costo')}
          ${prot ? '<span class="lock-icon">🔒</span>' : ''}
        </td>`;
      }
      if (col.key === 'list_price') {
        return `<td class="money">${window.UI.money(r.list_price, 'precio')}</td>`;
      }

      // 15. Porcentajes
      if (['current_discount_pct', 'avg_sale_discount_pct', 'margin_pct', 'dynamic_discount_pct', 'real_margin_after_discount_pct', 'real_margin_landed_pct'].includes(col.key)) {
        const mInd = col.key === 'margin_pct' && r.indicators ? (r.indicators.margen_maestra || r.indicators.margen) : null;
        const indM = mInd ? window.UI.semColor(mInd.color) : '';
        return `<td class="num ${indM ? 'cell-sem-' + indM : ''}">${window.UI.pct(r[col.key], col.key.includes('margin') ? 1 : 0)}</td>`;
      }

      // 15b. Sensibilidad al precio (marca "estimación" hasta acumular 90 días de foto diaria)
      if (col.key === 'price_sensitivity') {
        const val = r.price_sensitivity || 'Sin datos';
        return `<td>${window.UI.esc(val)}${r.price_sensitivity_is_estimate ? ' <span class="pill">estimación</span>' : ''}</td>`;
      }

      // 16. Celda genérica (informativa, editable o protegida)
      const val = r[col.key];
      const dispVal =
        col.key === 'certified'
          ? val ? window.UI.semBadge('verde', 'Certificado') : window.UI.semBadge('gris', 'Sin certificar')
          : Array.isArray(val)
            ? val.join(', ')
            : val !== undefined && val !== null && val !== ''
              ? window.UI.esc(val)
              : '<span class="muted">—</span>';

      const prot = col.protected && canEdit;
      const edit = col.editable && !col.protected && canEdit;
      const cls = [alignCls, prot ? 'cell-protected' : edit ? 'cell-editable' : '', isSelected ? 'cell-selected' : ''].join(' ');
      const lastInfo = this.getLastAuditTitle(r, field);
      return `<td class="${cls}" data-pid="${window.UI.esc(r.id)}" data-field="${window.UI.esc(field)}" data-protected="${prot ? '1' : '0'}" data-editable="${edit ? '1' : '0'}"${lastInfo ? ` title="${window.UI.esc(lastInfo)}"` : ''}>
        ${dispVal}${prot ? '<span class="lock-icon" title="Celda protegida">🔒</span>' : edit ? '<span class="edit-hint">✎</span>' : ''}
      </td>`;
    },

    renderRangeText(visibleLen) {
      const total = this.state.totalCount || visibleLen;
      if (!total) return '0 productos';
      if (this.state.pageSize <= 0) return `Mostrando ${window.UI.num(visibleLen, 0)} de ${window.UI.num(total, 0)} productos`;
      const start = (this.state.page - 1) * this.state.pageSize + 1;
      const end = Math.min(total, start + visibleLen - 1);
      return `Mostrando ${window.UI.num(start, 0)}–${window.UI.num(end, 0)} de ${window.UI.num(total, 0)} productos`;
    },

    bindToolbarEvents() {
      const c = this.container;
      c.querySelectorAll('#pm-tabs .tab-btn').forEach((btn) => {
        btn.addEventListener('click', () => {
          this.state.tab = btn.getAttribute('data-tab');
          this.state.page = 1;
          this.state.selectedIds.clear();
          this.loadData();
        });
      });

      const bindSel = (id, key, reload) => {
        const el = c.querySelector(id);
        if (!el) return;
        el.addEventListener('change', () => {
          this.state[key] = el.value;
          if (reload) {
            this.state.page = 1;
            this.loadData();
          } else {
            this.renderAll();
          }
        });
      };
      bindSel('#pm-filter-cat', 'category', true);
      bindSel('#pm-filter-sup', 'supplier', true);
      bindSel('#pm-filter-status', 'status', true);
      bindSel('#pm-filter-top', 'is_top', true);
      bindSel('#pm-filter-alert', 'alert', true);
      bindSel('#pm-group-by', 'groupBy', false);

      const searchInput = c.querySelector('#pm-search');
      if (searchInput) {
        searchInput.addEventListener('input', () => {
          this.state.search = searchInput.value;
          if (this.state.pageSize > 0) {
            if (this.state.searchTimer) clearTimeout(this.state.searchTimer);
            this.state.searchTimer = setTimeout(() => {
              this.state.page = 1;
              this.loadData();
            }, 260);
          } else {
            this.refreshTableOnly();
          }
        });
      }

      const redBtn = c.querySelector('#pm-only-red');
      if (redBtn) {
        redBtn.addEventListener('click', () => {
          this.state.onlyRed = !this.state.onlyRed;
          this.state.page = 1;
          this.loadData();
        });
      }

      const pageSizeSel = c.querySelector('#pm-page-size');
      if (pageSizeSel) {
        pageSizeSel.addEventListener('change', () => {
          this.state.pageSize = Number(pageSizeSel.value) || 0;
          this.state.page = 1;
          this.loadData();
        });
      }
      const prevBtn = c.querySelector('#pm-prev-page');
      if (prevBtn) {
        prevBtn.addEventListener('click', () => {
          if (this.state.page > 1) {
            this.state.page -= 1;
            this.loadData();
          }
        });
      }
      const nextBtn = c.querySelector('#pm-next-page');
      if (nextBtn) {
        nextBtn.addEventListener('click', () => {
          if (this.state.hasMore) {
            this.state.page += 1;
            this.loadData();
          }
        });
      }

      c.querySelectorAll('#pm-blocks .block-chip').forEach((btn) => {
        btn.addEventListener('click', () => {
          const b = btn.getAttribute('data-block');
          if (b === 'Producto') return;
          if (this.state.openBlocks.has(b)) this.state.openBlocks.delete(b);
          else this.state.openBlocks.add(b);
          this.renderAll();
        });
      });

      const viewsSel = c.querySelector('#pm-views-select');
      if (viewsSel) {
        viewsSel.addEventListener('change', () => {
          const val = viewsSel.value || '';
          if (val.startsWith('preset:')) {
            this.applyPreset(val.slice(7));
          } else if (val.startsWith('saved:')) {
            const vid = val.slice(6);
            const found = this.state.savedViews.find((v) => String(v.id) === String(vid));
            if (found) {
              if (Array.isArray(found.columns) && found.columns.length) this.state.visibleCols = new Set(found.columns);
              if (found.group_by !== undefined) this.state.groupBy = found.group_by || '';
              if (Array.isArray(found.sort)) this.state.sort = found.sort;
              else if (found.sort_by) this.state.sort = [{ key: found.sort_by, dir: found.sort_dir === 'desc' ? 'desc' : 'asc' }];
              this.state.unexhibitedOnly = Boolean(found.filters && found.filters.unexhibited_only);
              if (this.state.unexhibitedOnly) {
                this.state.openBlocks.add('Exhibición');
                this.state.visibleCols.add('days_without_display');
              }
              this.state.page = 1;
              this.loadData();
            }
          }
        });
      }

      const saveViewBtn = c.querySelector('#pm-save-view');
      if (saveViewBtn) saveViewBtn.addEventListener('click', () => this.openSaveViewModal());

      const colPickerBtn = c.querySelector('#pm-cols-picker');
      if (colPickerBtn) colPickerBtn.addEventListener('click', () => this.openColumnPickerModal());

      const rowHBtn = c.querySelector('#pm-row-height');
      if (rowHBtn) {
        rowHBtn.addEventListener('click', () => {
          this.state.tallRows = !this.state.tallRows;
          this.renderAll();
        });
      }

      // Acciones en bloque
      const bClear = c.querySelector('#bulk-clear');
      if (bClear) bClear.addEventListener('click', () => { this.state.selectedIds.clear(); this.renderAll(); });

      const bAcc = c.querySelector('#bulk-accept-suggested');
      if (bAcc) {
        bAcc.addEventListener('click', async () => {
          const ids = Array.from(this.state.selectedIds);
          const edits = ids.map((pid) => {
            const row = this.state.rawRows.find((r) => r.id === pid);
            return { product_id: pid, field: 'order_qty', value: row ? row.suggested_order_qty : 0, revert_to_suggested: true };
          });
          await this.commitEdit(edits);
        });
      }

      const bDisc = c.querySelector('#bulk-apply-discount');
      if (bDisc) {
        bDisc.addEventListener('click', async () => {
          const valStr = window.prompt('Nuevo descuento (%) para las filas seleccionadas (20, 25, 30, 35, 40, 45, 50, 55, 60):');
          if (valStr === null) return;
          const val = Number(valStr);
          if (Number.isNaN(val)) return;
          const edits = Array.from(this.state.selectedIds).map((pid) => ({
            product_id: pid,
            field: 'next_discount_pct',
            value: val,
          }));
          await this.commitEdit(edits);
        });
      }

      const bProt = c.querySelector('#bulk-protected-edit');
      if (bProt) bProt.addEventListener('click', () => this.openBulkProtectedModal());
    },

    refreshTableOnly() {
      const wrap = this.container && this.container.querySelector('#pm-table-wrap');
      if (!wrap) return;
      const rows = this.getFilteredSortedRows();
      const allCols = this.getAllColumnDefs();
      const activeCols = allCols.filter((c) => this.state.openBlocks.has(c.block) && this.state.visibleCols.has(c.key));
      this.mountTable(activeCols, rows);
      this.updateLiveBarValues(rows);
    },

    updateLiveBarValues(rows) {
      const live = this.computeLiveTopBar(rows);
      const elCost = this.container.querySelector('#live-order-cost');
      const elCbm = this.container.querySelector('#live-order-cbm');
      const elOob = this.container.querySelector('#live-oob-count');
      if (elCost) elCost.textContent = window.UI.moneyInline(live.order_cost);
      if (elCbm) elCbm.textContent = `${window.UI.num(live.order_cbm, 2)} m³`;
      if (elOob) elOob.textContent = window.UI.num(live.out_of_budget_count, 0);
    },

    closeExcelFilterPopover() {
      const existing = document.getElementById('pm-excel-filter-popover');
      if (existing) existing.remove();
      if (this._excelOutsideHandler) {
        document.removeEventListener('mousedown', this._excelOutsideHandler);
        this._excelOutsideHandler = null;
      }
      if (this._excelKeyHandler) {
        document.removeEventListener('keydown', this._excelKeyHandler);
        this._excelKeyHandler = null;
      }
      if (this._excelResizeHandler) {
        window.removeEventListener('resize', this._excelResizeHandler);
        this._excelResizeHandler = null;
      }
      this._activeFilterKey = null;
    },

    openExcelFilterPopover(colKey, anchorBtn) {
      if (this._activeFilterKey === colKey && document.getElementById('pm-excel-filter-popover')) {
        this.closeExcelFilterPopover();
        return;
      }
      this.closeExcelFilterPopover();
      this._activeFilterKey = colKey;

      const colMeta = this.getAllColumnDefs().find((c) => c.key === colKey) || { key: colKey, label: colKey };
      const isNum = colMeta.align === 'right' || colMeta.type === 'number' || colMeta.type === 'currency' || colMeta.type === 'percent';
      const baseRows = this.getRowsFilteredIgnoringCol(colKey);

      const countMap = new Map();
      baseRows.forEach((r) => {
        const seenInRow = new Set();
        this.getFilterTokens(r, colKey).forEach((t) => {
          if (seenInRow.has(t.token)) return;
          seenInRow.add(t.token);
          const prev = countMap.get(t.token);
          if (prev) prev.count += 1;
          else countMap.set(t.token, { token: t.token, label: t.label, sortNum: t.sortNum ?? null, count: 1 });
        });
      });

      const allOpts = Array.from(countMap.values()).sort((a, b) => {
        if (a.token === EMPTY_FILTER_TOKEN) return 1;
        if (b.token === EMPTY_FILTER_TOKEN) return -1;
        if (a.sortNum !== null && b.sortNum !== null) return a.sortNum - b.sortNum;
        return a.label.localeCompare(b.label, 'es-MX', { numeric: true });
      });

      const curFilter = this.state.colFilters[colKey];
      const curText = typeof curFilter === 'string' ? curFilter : ((curFilter && curFilter.text) || '');
      const selectedSet =
        curFilter && curFilter.values instanceof Set
          ? new Set(curFilter.values)
          : new Set(allOpts.map((o) => o.token));

      const sortEntry = this.state.sort.find((x) => x.key === colKey);
      const ascLbl = isNum ? 'Menor → Mayor' : 'Ordenar A → Z';
      const descLbl = isNum ? 'Mayor → Menor' : 'Ordenar Z → A';

      const pop = document.createElement('div');
      pop.id = 'pm-excel-filter-popover';
      pop.className = 'pm-excel-popover';
      pop.setAttribute('role', 'dialog');
      pop.setAttribute('aria-label', `Filtro ${colMeta.label}`);
      pop.innerHTML = `
        <div class="pm-excel-pop-head">
          <span class="pm-excel-pop-title">${window.UI.esc(colMeta.label)}</span>
          <button type="button" class="icon-btn js-xf-close" aria-label="Cerrar">✕</button>
        </div>
        <div class="pm-excel-sort-row">
          <button type="button" class="pm-excel-sort-btn ${sortEntry && sortEntry.dir === 'asc' ? 'is-active' : ''}" data-dir="asc">${ascLbl}</button>
          <button type="button" class="pm-excel-sort-btn ${sortEntry && sortEntry.dir === 'desc' ? 'is-active' : ''}" data-dir="desc">${descLbl}</button>
        </div>
        <input type="text" class="pm-excel-search" id="pm-xf-search" value="${window.UI.esc(curText)}" placeholder="Buscar en ${window.UI.esc(colMeta.label)}..." autocomplete="off">
        <div class="pm-excel-quick-row">
          <div class="row-gap">
            <button type="button" class="pm-excel-link-btn" id="pm-xf-all">Seleccionar todo</button>
            <span>·</span>
            <button type="button" class="pm-excel-link-btn" id="pm-xf-none">Borrar</button>
          </div>
          <span id="pm-xf-count" class="muted"></span>
        </div>
        <div class="pm-excel-list" id="pm-xf-list"></div>
        <div class="pm-excel-pop-foot">
          <button type="button" class="btn btn-xs" id="pm-xf-clear">Limpiar filtro</button>
          <button type="button" class="btn btn-xs btn-primary" id="pm-xf-apply">Aplicar</button>
        </div>
      `;

      document.body.appendChild(pop);

      const rect = anchorBtn.getBoundingClientRect();
      const popW = pop.offsetWidth || 280;
      const popH = pop.offsetHeight || 360;
      const left = Math.max(8, Math.min(rect.left, window.innerWidth - popW - 8));
      const top = rect.bottom + 6 + popH > window.innerHeight - 8
        ? Math.max(8, rect.top - popH - 6)
        : rect.bottom + 6;
      pop.style.left = `${Math.round(left)}px`;
      pop.style.top = `${Math.round(top)}px`;

      const searchInp = pop.querySelector('#pm-xf-search');
      const listEl = pop.querySelector('#pm-xf-list');
      const countEl = pop.querySelector('#pm-xf-count');

      let visibleOpts = allOpts;
      const renderList = () => {
        const q = this.normFilterText(searchInp.value);
        visibleOpts = q
          ? allOpts.filter((o) => this.normFilterText(o.label).includes(q))
          : allOpts;
        const shown = visibleOpts.slice(0, 300);
        if (!shown.length) {
          listEl.innerHTML = '<div class="muted" style="padding:8px;text-align:center;">Sin coincidencias</div>';
        } else {
          listEl.innerHTML = shown
            .map(
              (o) => `<label class="pm-excel-opt">
                <input type="checkbox" class="js-xf-chk" value="${window.UI.esc(o.token)}" ${selectedSet.has(o.token) ? 'checked' : ''}>
                <span class="pm-excel-opt-lbl" title="${window.UI.esc(o.label)}">${window.UI.esc(o.label)}</span>
                <span class="pm-excel-opt-cnt">(${o.count})</span>
              </label>`
            )
            .join('');
        }
        const checkedVis = visibleOpts.filter((o) => selectedSet.has(o.token)).length;
        countEl.textContent = `${checkedVis}/${visibleOpts.length}`;
      };

      renderList();

      listEl.addEventListener('change', (e) => {
        const chk = e.target.closest('.js-xf-chk');
        if (!chk) return;
        if (chk.checked) selectedSet.add(chk.value);
        else selectedSet.delete(chk.value);
        const checkedVis = visibleOpts.filter((o) => selectedSet.has(o.token)).length;
        countEl.textContent = `${checkedVis}/${visibleOpts.length}`;
      });

      let sTimer = null;
      searchInp.addEventListener('input', () => {
        if (sTimer) clearTimeout(sTimer);
        sTimer = setTimeout(renderList, 120);
      });

      const applyFilter = () => {
        const q = searchInp.value.trim();
        const allSelectedNow = allOpts.length > 0 && allOpts.every((o) => selectedSet.has(o.token));
        if (!q && allSelectedNow) {
          delete this.state.colFilters[colKey];
        } else {
          this.state.colFilters[colKey] = {
            text: q,
            values: allSelectedNow ? null : new Set(selectedSet),
          };
        }
        this.closeExcelFilterPopover();
        this.refreshTableOnly();
      };

      searchInp.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          applyFilter();
        }
      });

      pop.querySelector('.js-xf-close').addEventListener('click', () => this.closeExcelFilterPopover());
      pop.querySelector('#pm-xf-all').addEventListener('click', () => {
        visibleOpts.forEach((o) => selectedSet.add(o.token));
        renderList();
      });
      pop.querySelector('#pm-xf-none').addEventListener('click', () => {
        visibleOpts.forEach((o) => selectedSet.delete(o.token));
        renderList();
      });
      pop.querySelector('#pm-xf-clear').addEventListener('click', () => {
        delete this.state.colFilters[colKey];
        this.closeExcelFilterPopover();
        this.refreshTableOnly();
      });
      pop.querySelector('#pm-xf-apply').addEventListener('click', applyFilter);

      pop.querySelectorAll('.pm-excel-sort-btn').forEach((btn) => {
        btn.addEventListener('click', () => {
          this.state.sort = [{ key: colKey, dir: btn.getAttribute('data-dir') }];
          this.closeExcelFilterPopover();
          this.refreshTableOnly();
        });
      });

      this._excelOutsideHandler = (e) => {
        if (!pop.contains(e.target) && !e.target.closest('.th-filter-btn')) {
          this.closeExcelFilterPopover();
        }
      };
      this._excelKeyHandler = (e) => {
        if (e.key === 'Escape') this.closeExcelFilterPopover();
      };
      this._excelResizeHandler = () => this.closeExcelFilterPopover();

      setTimeout(() => {
        document.addEventListener('mousedown', this._excelOutsideHandler);
        document.addEventListener('keydown', this._excelKeyHandler);
        window.addEventListener('resize', this._excelResizeHandler);
      }, 0);
      searchInp.focus();
    },

    /** Delegación única de eventos sobre #pm-table-wrap (cero listeners por fila/celda) */
    bindDelegatedTableEvents(wrap) {
      if (wrap.dataset.delegated === '1') return;
      wrap.dataset.delegated = '1';
      const canHover = window.App.canHoverPointer();
      const isTouch = !canHover;

      wrap.addEventListener('scroll', () => {
        if (this._activeFilterKey) this.closeExcelFilterPopover();
      }, { passive: true });

      wrap.addEventListener('change', (e) => {
        const selAll = e.target.closest('#pm-select-all');
        if (selAll) {
          this._currentRows.forEach((r) => {
            if (selAll.checked) this.state.selectedIds.add(r.id);
            else this.state.selectedIds.delete(r.id);
          });
          this.renderAll();
          return;
        }
        const chk = e.target.closest('.js-row-check');
        if (chk) {
          const row = this._rowById.get(String(chk.getAttribute('data-pid')));
          if (!row) return;
          if (chk.checked) this.state.selectedIds.add(row.id);
          else this.state.selectedIds.delete(row.id);
          const bulkBar = this.container.querySelector('#pm-bulk-bar');
          const bulkCnt = this.container.querySelector('#pm-bulk-count');
          if (bulkBar) bulkBar.classList.toggle('hidden', this.state.selectedIds.size === 0);
          if (bulkCnt) bulkCnt.textContent = String(this.state.selectedIds.size);
          const tr = chk.closest('tr');
          if (tr) tr.classList.toggle('selected-row', chk.checked);
        }
      });

      if (canHover) {
        wrap.addEventListener('mouseover', (e) => {
          const trig = e.target.closest('.js-photo-trigger, .js-name-trigger');
          if (!trig) return;
          if (e.relatedTarget && trig.contains(e.relatedTarget)) return;
          const row = this._rowById.get(String(trig.getAttribute('data-product-id')));
          if (!row) return;
          if (window.FichaProducto) {
            window.FichaProducto.scheduleQuickView(row, trig);
          } else {
            window.App.ensureFichaLoaded().then((fp) => {
              if (fp && trig.matches(':hover')) fp.scheduleQuickView(row, trig);
            }).catch((err) => {
              if (!window.API.isAbortError(err)) {
                window.App.toast(err.message || 'No se pudo cargar la ficha del producto.', 'error');
              }
            });
          }
        });
        wrap.addEventListener('mouseout', (e) => {
          const trig = e.target.closest('.js-photo-trigger, .js-name-trigger');
          if (!trig || !window.FichaProducto) return;
          if (e.relatedTarget && trig.contains(e.relatedTarget)) return;
          window.FichaProducto.hideQuickView(180);
        });
      }

      wrap.addEventListener('keydown', async (e) => {
        const trig = e.target.closest('.js-photo-trigger');
        if (!trig) return;
        if (e.key === ' ') {
          e.preventDefault();
        } else if (e.key === 'Enter') {
          e.preventDefault();
          const row = this._rowById.get(String(trig.getAttribute('data-product-id')));
          if (!row) return;
          const fp = await window.App.ensureFichaLoaded();
          if (fp) fp.handleTouchOrClick(row, trig, isTouch);
        }
      });

      wrap.addEventListener('keyup', async (e) => {
        if (e.key !== ' ') return;
        const trig = e.target.closest('.js-photo-trigger');
        if (!trig) return;
        e.preventDefault();
        const row = this._rowById.get(String(trig.getAttribute('data-product-id')));
        if (!row) return;
        const fp = await window.App.ensureFichaLoaded();
        if (fp) fp.handleTouchOrClick(row, trig, isTouch);
      });

      wrap.addEventListener('mousedown', (e) => {
        const handle = e.target.closest('.col-resize-handle');
        if (!handle) return;
        e.preventDefault();
        e.stopPropagation();
        const th = handle.closest('th');
        const colKey = handle.getAttribute('data-resize-key');
        if (!th || !colKey) return;
        const startX = e.clientX;
        const startW = th.getBoundingClientRect().width;
        this._justResized = true;
        const onMove = (ev) => {
          const nextW = Math.max(72, Math.min(480, Math.round(startW + (ev.clientX - startX))));
          this.state.colWidths[colKey] = nextW;
          th.style.width = `${nextW}px`;
          th.style.minWidth = `${nextW}px`;
        };
        const onUp = () => {
          document.removeEventListener('mousemove', onMove);
          document.removeEventListener('mouseup', onUp);
          setTimeout(() => { this._justResized = false; }, 60);
        };
        document.addEventListener('mousemove', onMove);
        document.addEventListener('mouseup', onUp);
      });

      wrap.addEventListener('click', async (e) => {
        if (this._justResized || e.target.closest('.col-resize-handle')) return;
        const fBtn = e.target.closest('.th-filter-btn');
        if (fBtn) {
          e.stopPropagation();
          const fk = fBtn.getAttribute('data-filter-key');
          if (fk) this.openExcelFilterPopover(fk, fBtn);
          return;
        }
        const th = e.target.closest('thead tr.col-row th[data-sort-key]');
        if (th) {
          const key = th.getAttribute('data-sort-key');
          if (!key || key === 'photos') return;
          const idx = this.state.sort.findIndex((s) => s.key === key);
          if (e.shiftKey) {
            if (idx >= 0) this.state.sort[idx].dir = this.state.sort[idx].dir === 'asc' ? 'desc' : 'asc';
            else this.state.sort.push({ key, dir: 'asc' });
          } else {
            const nextDir = idx >= 0 && this.state.sort[idx].dir === 'asc' ? 'desc' : 'asc';
            this.state.sort = [{ key, dir: nextDir }];
          }
          this.refreshTableOnly();
          return;
        }

        const setLink = e.target.closest('.js-set-group');
        if (setLink) {
          e.preventDefault();
          this.state.groupBy = 'set_code';
          this.state.search = setLink.getAttribute('data-set') || '';
          this.state.page = 1;
          this.loadData();
          return;
        }

        const revBtn = e.target.closest('.js-revert-cell');
        if (revBtn) {
          e.stopPropagation();
          const pid = revBtn.getAttribute('data-pid');
          const field = revBtn.getAttribute('data-field');
          const row = this._rowById.get(String(pid));
          if (!row) return;
          const origVal = field === 'order_qty' ? row.suggested_order_qty : row.suggested_discount_pct;
          await this.commitEdit([{ product_id: row.id, field, value: origVal, revert_to_suggested: true }]);
          return;
        }

        const exhibirBtn = e.target.closest('.js-exhibir-btn');
        if (exhibirBtn) {
          const pid = exhibirBtn.getAttribute('data-pid');
          await this.openExhibirOptionsModal(pid);
          return;
        }

        const actBtn = e.target.closest('.js-row-action');
        if (actBtn) {
          const row = this._rowById.get(String(actBtn.getAttribute('data-pid')));
          if (!row) return;
          const lower = (actBtn.getAttribute('data-action') || '').toLowerCase();
          if (lower.includes('pedir')) {
            await this.commitEdit([{ product_id: row.id, field: 'order_qty', value: row.suggested_order_qty || 1 }]);
          } else if (lower.includes('liberaci') || lower.includes('precio') || lower.includes('descuento')) {
            window.App.navigate('promociones', { product_id: row.id });
          } else if (lower === 'exhibir') {
            await this.openExhibirOptionsModal(row.id);
          } else if (lower.includes('exhibir') || lower.includes('mover')) {
            window.App.navigate('tiendas', { product_id: row.id });
          } else {
            window.App.openProductDrawer(row.id, this._currentRows.map((r) => r.id));
          }
          return;
        }

        const trig = e.target.closest('.js-photo-trigger, .js-name-trigger');
        if (trig) {
          e.preventDefault();
          const row = this._rowById.get(String(trig.getAttribute('data-product-id')));
          if (!row) return;
          const fp = await window.App.ensureFichaLoaded();
          if (fp) fp.handleTouchOrClick(row, trig, isTouch);
          return;
        }

        const whyTd = e.target.closest('.js-show-why');
        if (whyTd) {
          const pid = whyTd.getAttribute('data-pid');
          const row = this._rowById.get(String(pid));
          const type = whyTd.getAttribute('data-why-type');
          try {
            const detail = await window.API.getProduct(pid);
            const how = type === 'discount' ? (detail.how_calculated && detail.how_calculated.discount) || row.why_discount : detail.how_calculated || row.why_replenish;
            window.App.showHowCalculatedModal(`Cómo se calculó · ${(row && row.name) || pid}`, how);
          } catch (_) {
            window.App.showHowCalculatedModal(`Cómo se calculó · ${(row && row.name) || pid}`, type === 'discount' ? row.why_discount : row.why_replenish);
          }
          return;
        }

        const editTd = e.target.closest('td[data-editable="1"], td[data-protected="1"]');
        if (editTd) {
          const row = this._rowById.get(String(editTd.getAttribute('data-pid')));
          if (!row) return;
          const field = editTd.getAttribute('data-field');
          wrap.querySelectorAll('td.cell-selected').forEach((x) => x.classList.remove('cell-selected'));
          editTd.classList.add('cell-selected');
          this.state.selectedCell = { productId: row.id, field, value: row[field] };
        }
      });

      wrap.addEventListener('dblclick', (e) => {
        const editTd = e.target.closest('td[data-editable="1"], td[data-protected="1"]');
        if (!editTd) return;
        const row = this._rowById.get(String(editTd.getAttribute('data-pid')));
        if (!row) return;
        const field = editTd.getAttribute('data-field');
        if (editTd.getAttribute('data-protected') === '1') {
          this.editProtectedSingle(row, field);
        } else {
          this.startCellEdit(editTd, row.id, field);
        }
      });
    },

    startCellEdit(td, productId, field) {
      if (td.querySelector('input')) return;
      const row = this.state.rawRows.find((r) => String(r.id) === String(productId));
      if (!row) return;
      const curVal = row[field] !== undefined && row[field] !== null ? row[field] : '';
      const origHtml = td.innerHTML;
      const maxAttr = field === 'next_discount_pct' ? ' max="100"' : '';
      td.innerHTML = `<input type="number" class="cell-inline-input" value="${window.UI.esc(curVal)}" step="1" min="0"${maxAttr}>`;
      const inp = td.querySelector('input');
      inp.focus();
      inp.select();

      let done = false;
      const cancel = () => {
        if (done) return;
        done = true;
        td.innerHTML = origHtml;
      };
      const save = async () => {
        if (done) return;
        done = true;
        const val = Number(inp.value);
        if (Number.isNaN(val) || val === Number(curVal)) {
          td.innerHTML = origHtml;
          return;
        }
        try {
          await this.commitEdit([{ product_id: row.id, field, value: val }]);
        } catch (_) {
          td.innerHTML = origHtml;
        }
      };

      inp.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') save();
        else if (e.key === 'Escape') cancel();
      });
      inp.addEventListener('blur', save);
    },

    async editProtectedSingle(row, field) {
      const choices = {
        status: ['Candidato', 'Prueba', 'Maestra', 'Complemento', 'Bajo pedido', 'Rezagado', 'Outlet', 'Sustituto', 'Baja'],
        format: ['Creata', 'Living', 'Casa', 'Creata, Living', 'Creata, Living, Casa'],
        city: ['Todas', 'Cancún', 'Playa del Carmen'],
        is_top_manual: ['true', 'false'],
      };
      const cur = row[field] !== undefined && row[field] !== null ? row[field] : '';
      const opts = choices[field];
      const fieldInputHtml = opts
        ? `<select id="prot-new-val">${opts.map((o) => `<option value="${window.UI.esc(o)}" ${String(cur) === String(o) ? 'selected' : ''}>${window.UI.esc(o)}</option>`).join('')}</select>`
        : `<input type="text" id="prot-new-val" value="${window.UI.esc(cur)}" required>`;

      window.App.openModal({
        title: `Celda protegida · ${row.name}`,
        bodyHtml: `
          <div class="field-group">
            <label for="prot-new-val">Nuevo valor (${window.UI.esc(field)})</label>
            ${fieldInputHtml}
          </div>
          <div class="field-group">
            <label for="prot-one-reason">Motivo (una línea, obligatorio)</label>
            <input type="text" id="prot-one-reason" maxlength="240" required>
          </div>
          <div class="field-group">
            <label for="prot-one-pass">Contraseña personal</label>
            ${window.UI.passwordInput('prot-one-pass', 'autocomplete="current-password" required')}
          </div>
          <div id="prot-one-err" class="form-error hidden"></div>
        `,
        footerHtml: `
          <button type="button" class="btn" id="prot-one-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="prot-one-save">Guardar cambio</button>
        `,
        onBind: (d) => {
          d.querySelector('#prot-one-cancel').addEventListener('click', () => window.App.closeModal());
          d.querySelector('#prot-one-save').addEventListener('click', async () => {
            let val = d.querySelector('#prot-new-val').value;
            if (field === 'is_top_manual') val = val === 'true';
            const reason = (d.querySelector('#prot-one-reason').value || '').trim();
            const password = d.querySelector('#prot-one-pass').value || '';
            const errEl = d.querySelector('#prot-one-err');
            if (!reason || !password) {
              errEl.textContent = 'Captura motivo y contraseña personal.';
              errEl.classList.remove('hidden');
              return;
            }
            try {
              await this.commitEdit([{ product_id: row.id, field, value: val }], password, reason);
              window.App.closeModal();
            } catch (err) {
              errEl.textContent = err.message;
              errEl.classList.remove('hidden');
            }
          });
        },
      });
    },

    openBulkProtectedModal() {
      const ids = Array.from(this.state.selectedIds);
      if (!ids.length) return;
      const role = window.App.state.user && window.App.state.user.role;
      const allProtected = [
        { k: 'status', sec: 'status', l: 'Estatus', roles: ['gerente_comercial'] },
        { k: 'format', sec: 'allowed_formats_json', l: 'Formato de tienda', roles: ['gerente_comercial'] },
        { k: 'city', sec: 'allowed_cities_json', l: 'Ciudad', roles: ['gerente_comercial'] },
        { k: 'is_top_manual', sec: 'is_top_manual', l: 'Top fijado a mano', roles: ['gerente_comercial'] },
        { k: 'supplier_cost', sec: 'cost', l: 'Costo proveedor sin IVA', roles: ['compras'] },
        { k: 'cbm', sec: 'cbm', l: 'CBM', roles: ['compras'] },
        { k: 'production_days', sec: 'production_days', l: 'Días de producción', roles: ['compras'] },
      ];
      const fields = allProtected.filter(
        (f) => window.App.hasFieldEdit(f.sec) || f.roles.includes(role)
      );
      if (!fields.length) return;

      window.App.openModal({
        title: `Edición en bloque (${ids.length} productos)`,
        bodyHtml: `
          <div class="field-group">
            <label for="bp-field">Campo protegido</label>
            <select id="bp-field">${fields.map((f) => `<option value="${f.k}">${window.UI.esc(f.l)}</option>`).join('')}</select>
          </div>
          <div class="field-group">
            <label for="bp-val">Nuevo valor</label>
            <input type="text" id="bp-val" required>
          </div>
          <div class="field-group">
            <label for="bp-reason">Motivo único para las ${ids.length} filas</label>
            <input type="text" id="bp-reason" maxlength="240" required>
          </div>
          <div class="field-group">
            <label for="bp-pass">Contraseña personal</label>
            ${window.UI.passwordInput('bp-pass', 'autocomplete="current-password" required')}
          </div>
          <div id="bp-err" class="form-error hidden"></div>
        `,
        footerHtml: `
          <button type="button" class="btn" id="bp-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="bp-save">Aplicar a ${ids.length} filas</button>
        `,
        onBind: (d) => {
          d.querySelector('#bp-cancel').addEventListener('click', () => window.App.closeModal());
          d.querySelector('#bp-save').addEventListener('click', async () => {
            const field = d.querySelector('#bp-field').value;
            let value = d.querySelector('#bp-val').value;
            if (field === 'is_top_manual') value = value === 'true' || value === '1';
            const reason = (d.querySelector('#bp-reason').value || '').trim();
            const password = d.querySelector('#bp-pass').value || '';
            const errEl = d.querySelector('#bp-err');
            if (!reason || !password) {
              errEl.textContent = 'Motivo y contraseña personal obligatorios.';
              errEl.classList.remove('hidden');
              return;
            }
            const edits = ids.map((pid) => ({ product_id: pid, field, value }));
            try {
              await this.commitEdit(edits, password, reason);
              window.App.closeModal();
            } catch (err) {
              errEl.textContent = err.message;
              errEl.classList.remove('hidden');
            }
          });
        },
      });
    },

    async commitEdit(edits, password, reason) {
      try {
        const res = await window.API.editPanel({ edits, password, reason });
        if (res.top_bar) this.state.topBar = res.top_bar;
        if (res.undo_token) {
          this.state.lastUndoToken = res.undo_token;
          this.state.canUndo = true;
        }
        if (Array.isArray(res.rows) && res.rows.length) {
          const updatedMap = new Map(res.rows.map((u) => [String(u.id), u]));
          this.state.rawRows = this.state.rawRows.map((r) => updatedMap.get(String(r.id)) || r);
        } else {
          await this.loadData();
          window.App.toast('Cambio guardado en bitácora.', 'success');
          return;
        }
        this.renderTopbarActions();
        this.refreshTableOnly();
        window.App.toast('Cambio guardado en bitácora.', 'success');
      } catch (err) {
        window.App.toast(err.message, 'error');
        throw err;
      }
    },

    async handleUndo() {
      try {
        await window.API.undoPanel(this.state.lastUndoToken);
        this.state.lastUndoToken = null;
        window.App.toast('Último cambio deshecho.', 'success');
        await this.loadData();
      } catch (err) {
        window.App.toast(err.message, 'error');
      }
    },

    async handleSyncPhotos() {
      try {
        const res = await window.API.syncPhotos();
        window.App.toast(
          `Fotos sincronizadas: ${res.matched_products ?? 0} productos (${res.matched_drive ?? 0} Google Drive Cotizacipón).`,
          'success'
        );
        await this.loadData(true);
      } catch (err) {
        window.App.toast(err.message, 'error');
      }
    },

    openColumnPickerModal() {
      const allCols = this.getAllColumnDefs();
      window.App.openModal({
        title: 'Columnas visibles',
        wide: true,
        bodyHtml: `
          <div class="row-gap" style="margin-bottom:8px;">
            <button type="button" class="btn btn-xs" id="cp-default">23 iniciales</button>
            <button type="button" class="btn btn-xs" id="cp-all">Mostrar todas (${allCols.length})</button>
          </div>
          <div class="col-picker-grid">
            ${allCols
              .map(
                (c) => `<label class="col-picker-item">
                  <input type="checkbox" class="js-cp-chk" value="${window.UI.esc(c.key)}" ${this.state.visibleCols.has(c.key) ? 'checked' : ''} ${c.key === 'photos' || c.key === 'name' ? 'disabled' : ''}>
                  <span><strong>${window.UI.esc(c.label)}</strong> <span class="muted">(${window.UI.esc(c.block)})</span></span>
                </label>`
              )
              .join('')}
          </div>
        `,
        footerHtml: `
          <button type="button" class="btn" id="cp-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="cp-apply">Aplicar</button>
        `,
        onBind: (d) => {
          d.querySelector('#cp-cancel').addEventListener('click', () => window.App.closeModal());
          d.querySelector('#cp-default').addEventListener('click', () => {
            const defSet = new Set(DEFAULT_COLUMNS_SPEC.map((x) => x.key));
            d.querySelectorAll('.js-cp-chk').forEach((ch) => { ch.checked = defSet.has(ch.value); });
          });
          d.querySelector('#cp-all').addEventListener('click', () => {
            d.querySelectorAll('.js-cp-chk').forEach((ch) => { ch.checked = true; });
          });
          d.querySelector('#cp-apply').addEventListener('click', () => {
            const next = new Set(['photos', 'name']);
            d.querySelectorAll('.js-cp-chk:checked').forEach((ch) => next.add(ch.value));
            this.state.visibleCols = next;
            window.App.closeModal();
            this.renderAll();
          });
        },
      });
    },

    openSaveViewModal() {
      window.App.openModal({
        title: 'Guardar vista',
        bodyHtml: `
          <div class="field-group">
            <label for="sv-name">Nombre de la vista</label>
            <input type="text" id="sv-name" required>
          </div>
          <div id="sv-err" class="form-error hidden"></div>
        `,
        footerHtml: `
          <button type="button" class="btn" id="sv-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="sv-ok">Guardar</button>
        `,
        onBind: (d) => {
          d.querySelector('#sv-cancel').addEventListener('click', () => window.App.closeModal());
          d.querySelector('#sv-ok').addEventListener('click', async () => {
            const name = (d.querySelector('#sv-name').value || '').trim();
            if (!name) return;
            try {
              await window.API.saveView({
                name,
                scope: 'personal',
                columns: Array.from(this.state.visibleCols),
                filters: { category: this.state.category, supplier: this.state.supplier, status: this.state.status, onlyRed: this.state.onlyRed },
                sort: this.state.sort,
                group_by: this.state.groupBy,
              });
              window.App.closeModal();
              window.App.toast('Vista guardada.', 'success');
              this.loadSavedViews();
            } catch (err) {
              d.querySelector('#sv-err').textContent = err.message;
              d.querySelector('#sv-err').classList.remove('hidden');
            }
          });
        },
      });
    },

    async openExhibirOptionsModal(productId) {
      try {
        const res = await window.API.getProductExhibirOptions(productId);
        const stores = Array.isArray(res && res.eligible_stores) ? res.eligible_stores : [];
        const canExchange = window.App.hasRole(['gerente_tienda', 'gerente_comercial', 'direccion']);
        window.App.openModal({
          title: `Exhibir · ${res.name || res.sku || productId}`,
          bodyHtml: `
            <div class="row-gap" style="margin-bottom:8px;">
              ${res.days_without_display !== undefined && res.days_without_display !== null ? `<strong>${window.UI.num(res.days_without_display, 0)} días sin exhibirse</strong>` : ''}
              ${res.unexhibited_variant ? `<span class="pill">${window.UI.esc(res.unexhibited_variant)}</span>` : ''}
              ${res.unexhibited_qty !== undefined ? `<span class="pill">Existencia: ${window.UI.num(res.unexhibited_qty, 0)}</span>` : ''}
            </div>
            ${
              stores.length
                ? `<div class="data-table-wrap"><table class="data-table">
                    <thead><tr><th>Tienda</th><th>Regla</th><th class="num">Espacio libre</th>${canExchange ? '<th>Acción</th>' : ''}</tr></thead>
                    <tbody>${stores
                      .map((st) => `<tr>
                        <td><strong>${window.UI.esc(st.store_name || st.name)}</strong></td>
                        <td><span class="pill">${window.UI.esc(st.obligation || st.requirement || st.rule || (st.is_mandatory ? 'Obligatoria' : 'Permitida'))}</span></td>
                        <td class="num">${window.UI.num(st.free_slots ?? st.available_space ?? 0, 0)}</td>
                        ${canExchange ? `<td><button type="button" class="btn btn-xs btn-primary js-exh-go-store" data-sid="${window.UI.esc(st.store_id || st.id)}">Proponer en intercambio</button></td>` : ''}
                      </tr>`)
                      .join('')}</tbody>
                  </table></div>`
                : '<div class="empty-state"><div class="empty-state-title">Sin tiendas con espacio disponible</div></div>'
            }
          `,
          footerHtml: '<button type="button" class="btn" id="exh-close">Cerrar</button>',
          onBind: (d) => {
            d.querySelector('#exh-close').addEventListener('click', () => window.App.closeModal());
            d.querySelectorAll('.js-exh-go-store').forEach((btn) => {
              btn.addEventListener('click', () => {
                const sid = btn.getAttribute('data-sid');
                window.App.closeModal();
                window.App.navigate('tiendas', { store_id: sid, tab: 'intercambios', in_product_id: productId });
              });
            });
          },
        });
      } catch (err) {
        window.App.toast(err.message, 'error');
      }
    },

    openNewProductModal() {
      window.App.openModal({
        title: 'Alta de producto / Candidato',
        wide: true,
        bodyHtml: `
          <div class="two-col-grid" style="grid-template-columns:1fr 1fr;gap:10px;">
            <div class="field-group"><label>Clave *</label><input type="text" id="np-sku" required></div>
            <div class="field-group"><label>Nombre *</label><input type="text" id="np-name" required></div>
            <div class="field-group"><label>Modelo *</label><input type="text" id="np-model" required></div>
            <div class="field-group"><label>Categoría *</label><input type="text" id="np-cat" value="Salas" required></div>
            <div class="field-group"><label>Costo proveedor sin IVA *</label><input type="number" id="np-cost" min="0" step="1"></div>
            <div class="field-group"><label>Precio de lista sin IVA *</label><input type="number" id="np-price" min="0" step="1"></div>
            <div class="field-group"><label>Medidas *</label><input type="text" id="np-dims"></div>
            <div class="field-group"><label>CBM *</label><input type="number" id="np-cbm" min="0" step="0.01"></div>
            <div class="field-group"><label>Días de producción *</label><input type="number" id="np-days" min="0" step="1"></div>
            <div class="field-group"><label>Mínimo de compra *</label><input type="number" id="np-min" min="1" step="1" value="1"></div>
            <div class="field-group"><label>Formato de tienda *</label><select id="np-format"><option value="Creata">Creata</option><option value="Living">Living</option><option value="Casa">Casa</option><option value="Creata, Living">Creata, Living</option></select></div>
            <div class="field-group"><label>Número de set</label><input type="text" id="np-set"></div>
            <div class="field-group" style="grid-column:1 / -1;"><label>Sustituye a (clave o ID opcional)</label><input type="text" id="np-replaces"></div>
          </div>
          <div class="muted">Requisitos de alta: imagen, clave, categoría, costo, precio, medidas, CBM, días de producción, mínimo de compra, tiendas permitidas, set y sustituye a. Sin lista completa queda en bandeja de datos pendientes.</div>
          <div id="np-err" class="form-error hidden"></div>
        `,
        footerHtml: `
          <button type="button" class="btn" id="np-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="np-save">Guardar</button>
        `,
        onBind: (d) => {
          d.querySelector('#np-cancel').addEventListener('click', () => window.App.closeModal());
          d.querySelector('#np-save').addEventListener('click', async () => {
            const payload = {
              sku: d.querySelector('#np-sku').value.trim(),
              name: d.querySelector('#np-name').value.trim(),
              model: d.querySelector('#np-model').value.trim(),
              category: d.querySelector('#np-cat').value.trim(),
              supplier_cost: Number(d.querySelector('#np-cost').value) || 0,
              list_price: Number(d.querySelector('#np-price').value) || 0,
              dimensions: d.querySelector('#np-dims').value.trim(),
              cbm: Number(d.querySelector('#np-cbm').value) || 0,
              production_days: Number(d.querySelector('#np-days').value) || 0,
              min_order_qty: Number(d.querySelector('#np-min').value) || 1,
              format: d.querySelector('#np-format').value,
              set_code: d.querySelector('#np-set').value.trim() || null,
              replaces_product_sku: d.querySelector('#np-replaces').value.trim() || null,
              status: 'Candidato',
            };
            try {
              await window.API.createProduct(payload);
              window.App.closeModal();
              window.App.toast('Producto creado.', 'success');
              this.loadData(true);
            } catch (err) {
              d.querySelector('#np-err').textContent = err.message;
              d.querySelector('#np-err').classList.remove('hidden');
            }
          });
        },
      });
    },

    async openCategoriesDoc4Modal(statusFilter = '') {
      const esc = window.UI.esc;
      const canApproveDireccion =
        window.App.isSystemOwner() ||
        window.App.hasRole(['direccion']) ||
        window.App.hasAction('category_proposal_approve_top_exmae') ||
        window.App.canApproveRole('direccion');

      const queryParams = {};
      if (statusFilter === 'review_due') queryParams.only_review_due = 1;
      else if (statusFilter) queryParams.status = statusFilter;

      let res;
      try {
        res = await window.API.getCategoryProposals(queryParams);
      } catch (err) {
        window.App.toast(err.message || 'No se pudieron cargar las propuestas de categoría.', 'error');
        return;
      }

      const proposals = Array.isArray(res && res.proposals) ? res.proposals : [];
      const itemById = new Map(proposals.map((it) => [String(it.product_id), it]));
      const statusLabels = {
        pendiente_comercial: 'Pendiente Comercial',
        pendiente_direccion: 'Pendiente Dirección',
        rechazada: 'Rechazada',
        aprobada: 'Aprobada',
      };

      const renderRows = () => {
        if (!proposals.length) {
          return '<div class="empty-state"><div class="empty-state-title">Sin propuestas pendientes para este filtro</div></div>';
        }
        return `<div class="data-table-wrap"><table class="data-table">
          <thead>
            <tr>
              <th>SKU</th>
              <th>Actual → Propuesta</th>
              <th>Motivo</th>
              <th>Estado</th>
              <th class="num">Existencia</th>
              <th>Acciones</th>
            </tr>
          </thead>
          <tbody>
            ${proposals
              .map((it) => {
                const pst = it.proposed_category_status || '';
                const stText = statusLabels[pst] || (it.review_due ? 'Revisión vencida' : 'Propuesta');
                const canConfirmNew =
                  it.proposed_category &&
                  (it.proposed_category !== it.current_category || pst === 'pendiente_comercial');
                const stockInfo =
                  it.inventory_value !== undefined
                    ? `${window.UI.num(it.stock_qty, 0)} · ${window.UI.moneyInline(it.inventory_value)}`
                    : window.UI.num(it.stock_qty, 0);
                return `<tr>
                  <td>
                    <strong>${esc(it.sku)}</strong>
                    <div class="muted">${esc(it.name || '')}</div>
                    ${it.category_pinned ? `<span class="pill">Fijada (${esc(it.category_review_date || 'sin fecha')})</span>` : ''}
                  </td>
                  <td>
                    <span class="pill">${esc(it.current_category)}</span>
                    →
                    <span class="pill pill-accent">${esc(it.proposed_category)}</span>
                    ${it.requires_direccion_approval ? '<div style="margin-top:4px;"><span class="pill pill-amber">Requiere Dirección</span></div>' : ''}
                  </td>
                  <td>${esc(it.proposed_category_reason || it.category_pin_reason || '—')}</td>
                  <td>
                    <span class="pill ${pst === 'pendiente_direccion' ? 'pill-amber' : ''}">${esc(stText)}</span>
                    ${it.review_due ? '<div style="margin-top:4px;"><span class="pill pill-red">Revisión vencida</span></div>' : ''}
                  </td>
                  <td class="num">${esc(stockInfo)}</td>
                  <td>
                    <div class="row-gap">
                      ${
                        pst === 'pendiente_direccion'
                          ? canApproveDireccion
                            ? `<button type="button" class="btn btn-xs btn-primary js-cat4-act" data-act="approve_direccion" data-pid="${esc(it.product_id)}">Aprobar Dirección</button>`
                            : '<span class="pill pill-amber">Solo Dirección</span>'
                          : canConfirmNew
                            ? `<button type="button" class="btn btn-xs btn-primary js-cat4-act" data-act="confirm" data-pid="${esc(it.product_id)}">Confirmar</button>`
                            : ''
                      }
                      ${
                        it.proposed_category && pst !== 'rechazada'
                          ? `<button type="button" class="btn btn-xs btn-danger js-cat4-act" data-act="reject" data-pid="${esc(it.product_id)}">Rechazar</button>`
                          : ''
                      }
                      <button type="button" class="btn btn-xs js-cat4-act" data-act="pin" data-pid="${esc(it.product_id)}">Fijar</button>
                      ${
                        it.category_pinned
                          ? `<button type="button" class="btn btn-xs js-cat4-act" data-act="unpin" data-pid="${esc(it.product_id)}">Soltar</button>`
                          : ''
                      }
                    </div>
                  </td>
                </tr>`;
              })
              .join('')}
          </tbody>
        </table></div>`;
      };

      window.App.openModal({
        title: `Categorías DOC 4 (${proposals.length})`,
        wide: true,
        bodyHtml: `
          <div class="row-between">
            <div class="row-gap">
              <select id="cat4-status-filter" aria-label="Filtrar propuestas">
                <option value="" ${statusFilter === '' ? 'selected' : ''}>Pendientes y revisiones</option>
                <option value="pendiente_comercial" ${statusFilter === 'pendiente_comercial' ? 'selected' : ''}>Pendiente Comercial</option>
                <option value="pendiente_direccion" ${statusFilter === 'pendiente_direccion' ? 'selected' : ''}>Pendiente Dirección</option>
                <option value="review_due" ${statusFilter === 'review_due' ? 'selected' : ''}>Revisión vencida</option>
                <option value="all" ${statusFilter === 'all' ? 'selected' : ''}>Todas (incl. rechazadas)</option>
              </select>
              <select id="cat4-mode" aria-label="Modo de recálculo">
                <option value="stable">Régimen estable (6 pasos)</option>
                <option value="initial_10step">Cascada inicial (10 pasos)</option>
              </select>
              <button type="button" class="btn btn-sm btn-primary" id="cat4-recalc-btn">Recalcular propuestas</button>
            </div>
            <div class="row-gap">
              <input type="file" id="cat4-xlsx-file" accept=".xlsx" class="hidden">
              <button type="button" class="btn btn-sm" id="cat4-import-btn">Importar Excel inicial</button>
            </div>
          </div>
          ${renderRows()}
        `,
        footerHtml: '<button type="button" class="btn" id="cat4-close">Cerrar</button>',
        onBind: (d) => {
          d.querySelector('#cat4-close').addEventListener('click', () => window.App.closeModal());

          const fSel = d.querySelector('#cat4-status-filter');
          if (fSel) {
            fSel.addEventListener('change', () => this.openCategoriesDoc4Modal(fSel.value));
          }

          const recalcBtn = d.querySelector('#cat4-recalc-btn');
          if (recalcBtn) {
            recalcBtn.addEventListener('click', async () => {
              const mode = (d.querySelector('#cat4-mode') && d.querySelector('#cat4-mode').value) || 'stable';
              recalcBtn.disabled = true;
              try {
                const r = await window.API.recalculateCategories({ mode, write_proposals: true });
                window.App.toast(
                  `Recálculo (${r.mode}): ${window.UI.num(r.proposals_count ?? 0, 0)} propuestas generadas.`,
                  'success'
                );
                await this.openCategoriesDoc4Modal(statusFilter);
              } catch (err) {
                recalcBtn.disabled = false;
                window.App.toast(err.message || 'Error al recalcular propuestas.', 'error');
              }
            });
          }

          const importBtn = d.querySelector('#cat4-import-btn');
          const fileInput = d.querySelector('#cat4-xlsx-file');
          if (importBtn && fileInput) {
            importBtn.addEventListener('click', () => fileInput.click());
            fileInput.addEventListener('change', async () => {
              const file = fileInput.files && fileInput.files[0];
              if (!file) return;
              importBtn.disabled = true;
              try {
                const r = await window.API.importInitialCategoriesExcel(file, false);
                window.App.toast(
                  `Excel importado: ${window.UI.num(r.matched ?? 0, 0)} empatados, ${window.UI.num(r.applied_proposals ?? 0, 0)} propuestas cargadas.`,
                  'success'
                );
                await this.openCategoriesDoc4Modal(statusFilter);
              } catch (err) {
                window.App.toast(err.message || 'No se pudo importar el Excel.', 'error');
              } finally {
                fileInput.value = '';
                importBtn.disabled = false;
              }
            });
          }

          d.querySelectorAll('.js-cat4-act').forEach((btn) => {
            btn.addEventListener('click', async () => {
              const act = btn.getAttribute('data-act');
              const pid = btn.getAttribute('data-pid');
              const item = itemById.get(String(pid));
              if (!item) return;

              if (act === 'pin') {
                this.openPinCategoryModal(item, () => this.openCategoriesDoc4Modal(statusFilter));
                return;
              }

              const titles = {
                confirm: `Confirmar categoría · ${item.sku}`,
                approve_direccion: `Aprobar categoría (Dirección) · ${item.sku}`,
                reject: `Rechazar propuesta · ${item.sku}`,
                unpin: `Soltar fijación · ${item.sku}`,
              };
              const confirmLabels = {
                confirm: 'Confirmar',
                approve_direccion: 'Aprobar',
                reject: 'Rechazar',
                unpin: 'Soltar',
              };
              const summaryHtml =
                act === 'unpin'
                  ? `Se quitará la fijación manual de <strong>${esc(item.current_category)}</strong>.`
                  : `<strong>${esc(item.current_category)}</strong> → <strong>${esc(item.proposed_category)}</strong>`;

              const auth = await window.App.promptProtectedAction({
                title: titles[act] || `Decisión de categoría · ${item.sku}`,
                summaryHtml,
                confirmLabel: confirmLabels[act] || 'Confirmar',
                danger: act === 'reject',
              });
              if (!auth) {
                this.openCategoriesDoc4Modal(statusFilter);
                return;
              }

              try {
                const r = await window.API.decideCategory({
                  product_id: item.product_id,
                  action: act,
                  password: auth.password,
                  reason: auth.reason,
                });
                if (r && r.requires_direccion_approval && !r.applied) {
                  window.App.toast('Confirmado por Comercial; enviado a aprobación de Dirección.', 'success');
                } else {
                  window.App.toast('Decisión de categoría registrada.', 'success');
                }
                this.loadData(true).catch((e) => {
                  if (!window.API.isAbortError(e)) window.App.toast(e.message || 'Error al refrescar panel.', 'error');
                });
              } catch (err) {
                window.App.toast(err.message || 'No se pudo aplicar la decisión.', 'error');
              }
              this.openCategoriesDoc4Modal(statusFilter);
            });
          });
        },
      });
    },

    openPinCategoryModal(item, onDone) {
      const esc = window.UI.esc;
      const cats = ['TOP', 'EXMAE', 'LINE', 'NEW', 'DESCON', 'SPEC', 'PROJECT', 'SERV', 'TALLER', 'ARCHIVADO'];
      window.App.openModal({
        title: `Fijar categoría · ${item.sku}`,
        bodyHtml: `
          <div class="field-group">
            <label for="pin-cat">Categoría DOC 4</label>
            <select id="pin-cat">
              ${cats.map((c) => `<option value="${esc(c)}" ${c === item.current_category ? 'selected' : ''}>${esc(c)}</option>`).join('')}
            </select>
          </div>
          <div class="field-group ${item.current_category === 'SPEC' ? '' : 'hidden'}" id="pin-base-wrap">
            <label for="pin-base-id">ID producto base (obligatorio en SPEC)</label>
            <input type="number" id="pin-base-id" min="1" step="1" value="${esc(item.base_product_id || '')}">
          </div>
          <div class="field-group">
            <label for="pin-review-date">Fecha de revisión (obligatoria)</label>
            <input type="date" id="pin-review-date" value="${esc(item.category_review_date || '')}" required>
          </div>
          <div class="field-group">
            <label for="pin-reason">Motivo (una línea, obligatorio)</label>
            <input type="text" id="pin-reason" maxlength="240" required>
          </div>
          <div class="field-group">
            <label for="pin-pass">Contraseña personal</label>
            ${window.UI.passwordInput('pin-pass', 'autocomplete="current-password" required')}
          </div>
          <div id="pin-err" class="form-error hidden"></div>
        `,
        footerHtml: `
          <button type="button" class="btn" id="pin-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="pin-save">Fijar categoría</button>
        `,
        onBind: (d) => {
          const catSel = d.querySelector('#pin-cat');
          const baseWrap = d.querySelector('#pin-base-wrap');
          catSel.addEventListener('change', () => {
            baseWrap.classList.toggle('hidden', catSel.value !== 'SPEC');
          });
          d.querySelector('#pin-cancel').addEventListener('click', () => {
            window.App.closeModal();
            if (onDone) onDone();
          });
          d.querySelector('#pin-save').addEventListener('click', async () => {
            const new_category = catSel.value;
            const review_date = (d.querySelector('#pin-review-date').value || '').trim();
            const reason = (d.querySelector('#pin-reason').value || '').trim();
            const password = d.querySelector('#pin-pass').value || '';
            const baseRaw = d.querySelector('#pin-base-id').value;
            const errEl = d.querySelector('#pin-err');

            if (!review_date || !reason || !password) {
              errEl.textContent = 'Completa fecha de revisión, motivo y contraseña personal.';
              errEl.classList.remove('hidden');
              return;
            }
            if (new_category === 'SPEC' && !baseRaw) {
              errEl.textContent = 'SPEC requiere el ID del producto base.';
              errEl.classList.remove('hidden');
              return;
            }

            try {
              await window.API.decideCategory({
                product_id: item.product_id,
                action: 'pin',
                new_category,
                review_date,
                base_product_id: new_category === 'SPEC' ? Number(baseRaw) : undefined,
                reason,
                password,
              });
              window.App.closeModal();
              window.App.toast('Categoría fijada correctamente.', 'success');
              this.loadData(true).catch((e) => {
                if (!window.API.isAbortError(e)) window.App.toast(e.message || 'Error al refrescar panel.', 'error');
              });
              if (onDone) onDone();
            } catch (err) {
              errEl.textContent = err.message || 'No se pudo fijar la categoría.';
              errEl.classList.remove('hidden');
            }
          });
        },
      });
    },
  };

  window.PanelMaestroView = PanelMaestroView;
})(window);
