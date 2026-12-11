/* ==========================================================================
   views/analisis.js — Resumen mensual (5 hallazgos) y los 11 reportes de
   Análisis + clasificación de picos de venta
   ========================================================================== */

(function (window) {
  'use strict';

  const REPORT_META = [
    { key: 'patrones_tienda', label: 'Patrones por tienda' },
    { key: 'sensibilidad_precio', label: 'Sensibilidad al precio' },
    { key: 'efecto_descuento', label: 'Efecto del descuento' },
    { key: 'picos_proyectos', label: 'Picos y proyectos' },
    { key: 'nuevo_contra_viejo', label: 'Nuevo contra viejo' },
    { key: 'antiguedad_inventario', label: 'Antigüedad del inventario' },
    { key: 'rentabilidad_gmroi', label: 'Rentabilidad del inventario' },
    { key: 'venta_perdida_top', label: 'Venta perdida' },
    { key: 'desempeno_proveedores', label: 'Desempeño de proveedores' },
    { key: 'calidad_sugerido', label: 'Calidad del sugerido' },
    { key: 'productos_juntos', label: 'Productos que se venden juntos' },
  ];

  const AnalisisView = {
    container: null,
    state: {
      activeReport: 'patrones_tienda',
      data: null,
      peaks: [],
    },

    async render(container, params, navToken) {
      this.container = container;
      this._navToken = navToken;
      if (params && params.report) this.state.activeReport = params.report;

      const cachedAn = window.API.getCached('/api/analytics', null, 300000);
      const cachedPk = window.API.getCached('/api/peaks', null, 300000);
      if (cachedAn) {
        this.state.data = cachedAn;
        this.state.peaks = Array.isArray(cachedPk) ? cachedPk : (cachedPk && cachedPk.peaks) || [];
        this.renderAll();
      } else {
        container.innerHTML = window.UI.skeleton('cards');
      }

      const [analyticsRes, peaksRes] = await Promise.all([
        window.API.getAnalytics(null, 'space').catch((err) => {
          if (window.API.isAbortError(err)) return null;
          if (!cachedAn) throw err;
          return null;
        }),
        window.API.getPeaks('peaks').catch(() => null),
      ]);
      if (navToken && !window.App.isCurrentNav(navToken)) return;
      if (analyticsRes) this.state.data = analyticsRes;
      if (peaksRes) this.state.peaks = Array.isArray(peaksRes) ? peaksRes : (peaksRes && peaksRes.peaks) || [];
      if (analyticsRes || peaksRes) this.renderAll();
    },

    renderAll() {
      const c = this.container;
      const d = this.state.data || {};
      const summary = d.monthly_summary || {};
      const findings = Array.isArray(summary.findings) ? summary.findings : [];
      const reports = d.reports || {};
      const curRep = reports[this.state.activeReport] || {};
      const curMeta = REPORT_META.find((r) => r.key === this.state.activeReport) || REPORT_META[0];

      c.innerHTML = `
        <div class="stack-lg">
          <!-- Resumen mensual: 5 hallazgos -->
          <section class="card">
            <div class="card-header">
              <h3 class="card-title">Resumen mensual${summary.period ? ` · ${window.UI.esc(summary.period)}` : ''}</h3>
              <span class="pill">5 hallazgos</span>
            </div>
            ${
              findings.length
                ? `<div class="stack-sm">
                    ${findings
                      .slice(0, 5)
                      .map(
                        (f, i) => `<div style="padding:10px 12px;border:1px solid var(--border);border-radius:8px;background:var(--bg-canvas);">
                          <div class="row-between">
                            <strong>${i + 1}. ${window.UI.esc(f.title || f.finding || f.headline || '')}</strong>
                            ${f.metric ? `<span class="pill pill-accent">${window.UI.esc(f.metric)}</span>` : ''}
                          </div>
                          ${f.detail || f.text ? `<div style="margin-top:4px;font-size:13px;">${window.UI.esc(f.detail || f.text)}</div>` : ''}
                          ${f.recommendation ? `<div style="margin-top:4px;font-size:12.5px;color:var(--accent);"><strong>Recomendación:</strong> ${window.UI.esc(f.recommendation)}</div>` : ''}
                        </div>`
                      )
                      .join('')}
                  </div>`
                : '<div class="muted">Sin hallazgos generados para este periodo.</div>'
            }
          </section>

          <!-- Selector de los 11 reportes -->
          <div class="tabs-bar" id="an-tabs">
            ${REPORT_META.map(
              (r) => `<button type="button" class="tab-btn ${this.state.activeReport === r.key ? 'active' : ''}" data-rep="${r.key}">${window.UI.esc(r.label)}</button>`
            ).join('')}
          </div>

          <!-- Reporte activo -->
          <section class="card" id="an-report-card">
            <div class="card-header">
              <div>
                <h3 class="card-title">${window.UI.esc(curRep.title || curMeta.label)}</h3>
                ${curRep.question ? `<div class="muted" style="font-size:12.5px;">${window.UI.esc(curRep.question)}</div>` : ''}
              </div>
              <button type="button" class="btn btn-sm btn-primary" id="an-open-panel">Abrir en Panel maestro</button>
            </div>

            ${curRep.recommendation ? `<div class="card" style="background:var(--accent-soft);border-color:var(--accent-border);padding:10px 14px;margin-bottom:14px;"><strong>Recomendación:</strong> ${window.UI.esc(curRep.recommendation)}</div>` : ''}

            ${this.renderReportBody(curRep)}

            ${this.state.activeReport === 'picos_proyectos' ? this.renderPeaksClassifier() : ''}
          </section>
        </div>
      `;

      c.querySelectorAll('#an-tabs .tab-btn').forEach((btn) => {
        btn.addEventListener('click', () => {
          this.state.activeReport = btn.getAttribute('data-rep');
          this.renderAll();
        });
      });

      const openBtn = c.querySelector('#an-open-panel');
      if (openBtn) {
        openBtn.addEventListener('click', () => {
          window.App.navigate('panel_maestro', curRep.panel_filter || curRep.filter_params || {});
        });
      }

      // Clasificación de picos
      c.querySelectorAll('.js-classify-peak').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const peakId = btn.getAttribute('data-peak-id');
          const cls = btn.getAttribute('data-cls');
          const clsLabel = btn.textContent.trim();
          const auth = await window.App.promptProtectedAction({
            title: `Clasificar pico · ${clsLabel}`,
            summaryHtml: `Se clasificará el pico #${window.UI.esc(peakId)} como <strong>${window.UI.esc(clsLabel)}</strong> y se recalculará la estadística.`,
            confirmLabel: 'Clasificar',
          });
          if (!auth) return;
          try {
            await window.API.classifyPeak(peakId, {
              classification: cls,
              password: auth.password,
              reason: auth.reason,
            });
            window.App.toast('Pico clasificado.', 'success');
            const peaksRes = await window.API.getPeaks();
            this.state.peaks = Array.isArray(peaksRes) ? peaksRes : (peaksRes && peaksRes.peaks) || [];
            this.renderAll();
          } catch (err) {
            window.App.toast(err.message, 'error');
          }
        });
      });
    },

    formatReportValue(val, col) {
      if (val === null || val === undefined || val === '') return '—';
      if (col.type === 'currency') return window.UI.money(val, col.kind || 'costo');
      if (col.type === 'percent') return window.UI.pct(val, 1);
      if (typeof val === 'number') return window.UI.num(val, Number.isInteger(val) ? 0 : 1);
      if (typeof val === 'boolean') return val ? 'Sí' : 'No';
      if (Array.isArray(val)) {
        if (!val.length) return '—';
        return val
          .map((item) => {
            if (item === null || item === undefined) return '';
            if (typeof item === 'object') {
              const label = item.name || item.category || item.characteristic || item.store || item.label || item.key || '';
              const metric = item.units !== undefined ? `${window.UI.num(item.units, 0)} pzas` : item.count !== undefined ? window.UI.num(item.count, 0) : item.value !== undefined ? item.value : '';
              if (label && metric !== '') return `<span class="pill">${window.UI.esc(label)}: ${window.UI.esc(metric)}</span>`;
              if (label) return `<span class="pill">${window.UI.esc(label)}</span>`;
              return `<span class="pill">${window.UI.esc(Object.entries(item).map(([k, v]) => `${k}: ${v}`).join(', '))}</span>`;
            }
            return `<span class="pill">${window.UI.esc(item)}</span>`;
          })
          .filter(Boolean)
          .join(' ');
      }
      if (typeof val === 'object') {
        const entries = Object.entries(val);
        if (!entries.length) return '—';
        return entries
          .map(([k, v]) => `<span class="pill">${window.UI.esc(k)}: ${window.UI.esc(typeof v === 'number' ? window.UI.num(v, Number.isInteger(v) ? 0 : 1) : v)}</span>`)
          .join(' ');
      }
      return window.UI.esc(val);
    },

    renderReportBody(rep) {
      const rows = Array.isArray(rep.rows) ? rep.rows : Array.isArray(rep.items) ? rep.items : Array.isArray(rep) ? rep : [];
      if (!rows.length) {
        return '<div class="empty-state"><div class="empty-state-title">Sin registros en este reporte</div></div>';
      }
      const cols = Array.isArray(rep.columns) && rep.columns.length
        ? rep.columns
        : Object.keys(rows[0]).filter((k) => !k.startsWith('_') && k !== 'product_id').map((k) => ({ key: k, label: k }));

      return `
        <div class="data-table-wrap">
          <table class="data-table">
            <thead>
              <tr>${cols.map((col) => `<th class="${col.align === 'right' ? 'num' : ''}">${window.UI.esc(col.label || col.key)}</th>`).join('')}</tr>
            </thead>
            <tbody>
              ${rows
                .map(
                  (r) => `<tr>${cols
                    .map((col) => {
                      const val = r[col.key];
                      const isNum = typeof val === 'number';
                      const disp = this.formatReportValue(val, col);
                      return `<td class="${col.align === 'right' || isNum || col.type === 'currency' ? 'num' : ''}">${disp}</td>`;
                    })
                    .join('')}</tr>`
                )
                .join('')}
            </tbody>
          </table>
        </div>
      `;
    },

    renderPeaksClassifier() {
      const canClassify = window.App.canApproveRole('gerente_comercial');
      if (!this.state.peaks.length) return '';
      return `
        <div style="margin-top:18px;">
          <h4 style="margin:0 0 10px;">Picos por clasificar</h4>
          <div class="data-table-wrap">
            <table class="data-table">
              <thead>
                <tr>
                  <th>Producto</th>
                  <th>Periodo</th>
                  <th>Folio</th>
                  <th class="num">Unidades / Monto</th>
                  <th>Motivo de detección</th>
                  <th>Clasificación</th>
                  ${canClassify ? '<th>Clasificar</th>' : ''}
                </tr>
              </thead>
              <tbody>
                ${this.state.peaks
                  .map(
                    (pk) => `<tr>
                      <td><strong>${window.UI.esc(pk.product_name || pk.sku)}</strong></td>
                      <td>${window.UI.esc(pk.period || pk.month || '')}</td>
                      <td>${window.UI.esc(pk.order_ref || pk.folio || '—')}</td>
                      <td class="num">${window.UI.num(pk.units ?? pk.magnitude, 0)}${pk.amount ? ` · ${window.UI.moneyInline(pk.amount)}` : ''}</td>
                      <td>${window.UI.esc(pk.detection_reason || pk.reason || '')}</td>
                      <td><span class="pill">${window.UI.esc(pk.classification || 'Sin clasificar')}</span></td>
                      ${
                        canClassify
                          ? `<td><div class="row-gap">
                              <button type="button" class="btn btn-xs js-classify-peak" data-peak-id="${window.UI.esc(pk.id)}" data-cls="proyecto">Proyecto</button>
                              <button type="button" class="btn btn-xs js-classify-peak" data-peak-id="${window.UI.esc(pk.id)}" data-cls="promocion">Promoción</button>
                              <button type="button" class="btn btn-xs js-classify-peak" data-peak-id="${window.UI.esc(pk.id)}" data-cls="tendencia">Tendencia</button>
                              <button type="button" class="btn btn-xs js-classify-peak" data-peak-id="${window.UI.esc(pk.id)}" data-cls="atipico">Atípico</button>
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
    },
  };

  window.AnalisisView = AnalisisView;
})(window);
