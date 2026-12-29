/* ==========================================================================
   tour.js — Guía interactiva tipo spotlight (Driver.js local) por pantalla y rol
   ========================================================================== */

(function (window) {
  'use strict';

  const DRIVER_JS_PATH = '/static/vendor/driver/driver.js.iife.js';
  const DRIVER_CSS_PATH = '/static/vendor/driver/driver.css';
  const STORAGE_PREFIX = 'pm_tour_seen_v1_';

  const SPACE_STEPS = {
    inicio: [
      {
        element: '#main-nav',
        mobileSidebar: true,
        popover: {
          title: 'Menú principal',
          description: 'Cambia entre Inicio, Panel maestro, Presupuesto, Promociones, Tiendas, Análisis y Configuración según tu rol.',
          side: 'right',
        },
      },
      {
        element: '#view-container .kpi-grid',
        popover: {
          title: 'Indicadores del día',
          description: 'Muestra el resumen operativo diario con alertas y pendientes prioritarios.',
          side: 'bottom',
        },
      },
      {
        element: '#topbar-help-btn',
        popover: {
          title: 'Guía rápida (?)',
          description: 'Haz clic en este botón en cualquier pantalla para volver a ver la explicación paso a paso.',
          side: 'left',
        },
      },
    ],
    panel_maestro: [
      {
        element: '#main-nav',
        mobileSidebar: true,
        popover: {
          title: 'Espacios del sistema',
          description: 'Usa este menú para navegar entre el Panel maestro, Promociones, Presupuesto, Tiendas y Análisis.',
          side: 'right',
        },
      },
      {
        element: '#pm-tabs',
        popover: {
          title: 'Pestañas del catálogo',
          description: 'Filtra rápidamente entre Panel maestro, Candidatos y nuevos, Rezagados y Bajas.',
          side: 'bottom',
        },
      },
      {
        element: '#pm-views-select',
        popover: {
          title: 'Vistas rápidas por área',
          description: 'Cambia las columnas visibles según tu enfoque (Compras, Comercial, Dirección, Tienda, Sin exhibir o Completa).',
          side: 'bottom',
        },
      },
      {
        element: '#pm-blocks',
        popover: {
          title: 'Bloques de columnas',
          description: 'Activa o desactiva bloques completos: Exhibición, Venta, Inventario, Resurtido y Precio.',
          side: 'bottom',
        },
      },
      {
        element: '#pm-search',
        popover: {
          title: 'Buscador inmediato',
          description: 'Busca por nombre, clave SKU, proveedor o número de set.',
          side: 'bottom',
        },
      },
      {
        element: '#pm-cols-picker',
        popover: {
          title: 'Selector de columnas',
          description: 'Elige exactamente qué columnas mostrar u ocultar en la tabla.',
          side: 'bottom',
        },
      },
      {
        element: '#pm-row-height',
        popover: {
          title: 'Tamaño de foto en fila',
          description: 'Alterna entre vista compacta e imagen más grande para inspeccionar productos.',
          side: 'bottom',
        },
      },
      {
        element: '#pm-table-wrap .js-photo-trigger',
        popover: {
          title: 'Vista rápida con tela y especificaciones',
          description: 'Pasa el cursor sobre la foto o el nombre para ver la tela y métricas clave; haz clic para abrir la ficha completa.',
          side: 'right',
        },
      },
      {
        element: '#pm-table-wrap td[data-field="order_qty"][data-editable="1"]',
        popover: {
          title: 'Cantidad a pedir editable',
          description: 'Haz doble clic para modificar la cantidad a pedir; puedes regresar al sugerido en cualquier momento.',
          side: 'left',
        },
      },
      {
        element: '#pm-table-wrap td[data-field="next_discount_pct"][data-editable="1"]',
        popover: {
          title: 'Descuento a asignar editable',
          description: 'Haz doble clic para ajustar el descuento dentro de la escalera permitida; valida topes de Maestra y recalcula el precio final.',
          side: 'left',
        },
      },
      {
        element: '#pm-open-session',
        popover: {
          title: 'Abrir sesión de compra',
          description: 'Abre la sesión de compra por categoría con selección explícita para enviar líneas a aprobación.',
          side: 'bottom',
        },
      },
      {
        element: '#pm-undo-btn',
        popover: {
          title: 'Deshacer',
          description: 'Revierte el último cambio normal realizado en la tabla durante tu sesión.',
          side: 'bottom',
        },
      },
      {
        element: '#pm-export-excel',
        popover: {
          title: 'Exportar a Excel',
          description: 'Descarga la vista filtrada actual en formato Excel.',
          side: 'bottom',
        },
      },
      {
        element: '#topbar-help-btn',
        popover: {
          title: 'Repetir guía (?)',
          description: 'Presiona este botón cuando quieras repasar las funciones de esta pantalla.',
          side: 'left',
        },
      },
    ],
    promociones: [
      {
        element: '#promo-tabs',
        popover: {
          title: 'Secciones de promociones',
          description: 'Cambia entre Siguiente promoción, Ajustes en curso, Reloj de rezagados, Calendario y Resultado anterior.',
          side: 'bottom',
        },
      },
      {
        element: '#promo-content .js-photo-trigger',
        popover: {
          title: 'Foto del producto y tela al pasar el cursor',
          description: 'Pasa el cursor sobre la foto para ver la muestra de tela y detalles sin salir de la lista.',
          side: 'right',
        },
      },
      {
        element: '#promo-content .js-promo-disc',
        popover: {
          title: 'Selector de descuento',
          description: 'Ajusta el descuento por producto; el precio final, margen y alertas de tope se recalculan al instante.',
          side: 'left',
        },
      },
      {
        element: '#btn-schedule-promo',
        popover: {
          title: 'Programar lote de descuentos',
          description: 'Guarda y programa las fechas del lote de descuentos en la aplicación con motivo y contraseña personal.',
          side: 'left',
        },
      },
      {
        element: '#topbar-help-btn',
        popover: {
          title: 'Repetir guía (?)',
          description: 'Usa este botón para relanzar esta explicación cuando la necesites.',
          side: 'left',
        },
      },
    ],
    presupuesto: [
      {
        element: '#view-container .kpi-grid',
        popover: {
          title: 'Resumen de presupuesto',
          description: 'Muestra el presupuesto asignado, el costo del pedido en curso y el saldo disponible.',
          side: 'bottom',
        },
      },
      {
        element: '#topbar-help-btn',
        popover: {
          title: 'Guía rápida (?)',
          description: 'Haz clic aquí para volver a ver el recorrido de esta pantalla.',
          side: 'left',
        },
      },
    ],
    tiendas: [
      {
        element: '#view-container',
        popover: {
          title: 'Gestión por tienda',
          description: 'Consulta ocupación en piso, capacidades por categoría e intercambios entre bodega y piso.',
          side: 'top',
        },
      },
      {
        element: '#topbar-help-btn',
        popover: {
          title: 'Guía rápida (?)',
          description: 'Haz clic aquí para relanzar la guía cuando lo necesites.',
          side: 'left',
        },
      },
    ],
    analisis: [
      {
        element: '#view-container',
        popover: {
          title: 'Reportes analíticos',
          description: 'Explora los reportes de inventario, ventas, antigüedad, margen y clasificación de picos.',
          side: 'top',
        },
      },
      {
        element: '#topbar-help-btn',
        popover: {
          title: 'Guía rápida (?)',
          description: 'Haz clic aquí para relanzar la guía cuando lo necesites.',
          side: 'left',
        },
      },
    ],
    configuracion: [
      {
        element: '#view-container',
        popover: {
          title: 'Configuración y bitácora',
          description: 'Administra parámetros del sistema, usuarios, permisos por rol, suplentes y la bitácora inalterable.',
          side: 'top',
        },
      },
      {
        element: '#topbar-help-btn',
        popover: {
          title: 'Guía rápida (?)',
          description: 'Haz clic aquí para relanzar la guía cuando lo necesites.',
          side: 'left',
        },
      },
    ],
  };

  const ProductTour = {
    _cssLoaded: false,
    _activeDriver: null,

    _storageKey() {
      const uid = (window.App && window.App.state.user && window.App.state.user.id) || 'anon';
      return `${STORAGE_PREFIX}${uid}`;
    },

    _readLocalSeen() {
      try {
        const raw = window.localStorage.getItem(this._storageKey());
        const parsed = raw ? JSON.parse(raw) : {};
        return parsed && typeof parsed === 'object' ? parsed : {};
      } catch (_) {
        return {};
      }
    },

    _writeLocalSeen(space) {
      try {
        const map = this._readLocalSeen();
        map[space] = true;
        window.localStorage.setItem(this._storageKey(), JSON.stringify(map));
      } catch (_) {}
    },

    hasSeen(space) {
      const user = window.App && window.App.state.user;
      const srvSeen = user && user.tour_state && user.tour_state.seen;
      if (srvSeen && srvSeen[space]) return true;
      const loc = this._readLocalSeen();
      return Boolean(loc[space]);
    },

    markSeen(space) {
      this._writeLocalSeen(space);
      const user = window.App && window.App.state.user;
      if (user) {
        if (!user.tour_state || typeof user.tour_state !== 'object') user.tour_state = {};
        if (!user.tour_state.seen || typeof user.tour_state.seen !== 'object') user.tour_state.seen = {};
        user.tour_state.seen[space] = true;
      }
      if (window.API && typeof window.API.saveUiState === 'function') {
        window.API.saveUiState({ seen_space: space }).catch(() => {});
      }
    },

    _ensureCss() {
      if (this._cssLoaded) return;
      this._cssLoaded = true;
      const link = document.createElement('link');
      link.rel = 'stylesheet';
      link.href = window.App._versionedUrl(DRIVER_CSS_PATH);
      document.head.appendChild(link);
    },

    async _ensureDriver() {
      this._ensureCss();
      if (!(window.driver && window.driver.js && typeof window.driver.js.driver === 'function')) {
        await window.App.loadScript(DRIVER_JS_PATH);
      }
      return window.driver && window.driver.js && window.driver.js.driver;
    },

    _isElementVisible(el) {
      if (!el) return false;
      const style = window.getComputedStyle(el);
      if (style.display === 'none' || style.visibility === 'hidden') return false;
      const rect = el.getBoundingClientRect();
      return rect.width > 0 && rect.height > 0;
    },

    _buildSteps(space) {
      const rawSteps = SPACE_STEPS[space] || SPACE_STEPS.inicio;
      const isMobile = window.innerWidth <= 960;
      const steps = [];
      for (const st of rawSteps) {
        if (st.mobileSidebar && isMobile) {
          steps.push({
            element: '#mobile-menu-btn',
            popover: st.popover,
          });
          continue;
        }
        const el = document.querySelector(st.element);
        if (this._isElementVisible(el)) {
          steps.push({
            element: st.element,
            popover: st.popover,
          });
        }
      }
      return steps;
    },

    destroy() {
      if (this._activeDriver && typeof this._activeDriver.destroy === 'function') {
        try {
          this._activeDriver.destroy();
        } catch (_) {}
      }
      this._activeDriver = null;
    },

    async start(space, { manual = false } = {}) {
      const targetSpace = space || (window.App && window.App.state.currentSpace) || 'inicio';
      if (!manual && this.hasSeen(targetSpace)) return;

      const steps = this._buildSteps(targetSpace);
      if (!steps.length) {
        if (manual && window.App) {
          window.App.toast('No hay pasos de guía disponibles en esta vista.', 'info');
        }
        return;
      }

      const driverFn = await this._ensureDriver();
      if (typeof driverFn !== 'function') return;

      this.destroy();
      const drv = driverFn({
        showProgress: true,
        allowClose: true,
        overlayOpacity: 0.62,
        stagePadding: 6,
        stageRadius: 8,
        nextBtnText: 'Siguiente',
        prevBtnText: 'Anterior',
        doneBtnText: 'Entendido',
        progressText: '{{current}} de {{total}}',
        steps,
        onDestroyed: () => {
          this._activeDriver = null;
          this.markSeen(targetSpace);
        },
      });
      this._activeDriver = drv;
      drv.drive();
    },
  };

  window.ProductTour = ProductTour;
})(window);
