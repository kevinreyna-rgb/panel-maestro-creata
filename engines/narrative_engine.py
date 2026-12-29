"""Motor de narrativa determinista y Análisis comercial (PM Sec. 9.8, Regla 17.10).

Implementa:
- Cálculo de las 8 señales del Análisis comercial a partir de métricas puras.
- Selección de la etiqueta dominante (9 etiquetas oficiales de PM Sec. 9.8).
- `NarrativeAdapter` 100% determinista en español de México sin depender de API LLM,
  con hook opcional `llm_callable` y respaldo automático (Regla 17.10).
- Redacción de "por qué" de resurtido, "por qué" de descuento, análisis comercial
  (frase corta <= 20 palabras, análisis completo <= 3 frases, acción sugerida y confianza)
  y Resumen mensual de 5 hallazgos con cifras y recomendación.

Nota: Nunca muestra venta diaria; todas las ventas se expresan por mes y las
coberturas en meses con 1 decimal. Todo monto indica costo o precio sin IVA.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional, Tuple


_PREPOSITIVE_ABBREVS = frozenset({
    "mín", "min", "máx", "max", "aprox", "prom", "vs", "ej", "p.ej",
    "no", "núm", "num", "pág", "pag", "sec", "art", "cap", "ref",
    "dr", "dra", "sr", "sra", "lic", "ing", "arq", "av", "col", "cve", "tel",
})
_UNIT_OR_TRAILING_ABBREVS = frozenset({
    "pza", "pzas", "ud", "uds", "etc", "s.a", "c.v",
})
_SENTENCE_PUNCT_RE = re.compile(r"[.!?]+(?:[)\"'»\]]+)?(?=\s+|$)")
_PREV_TOKEN_RE = re.compile(r"([A-Za-zÁÉÍÓÚÜÑáéíóúüñ.]+)$")


COMMERCIAL_LABELS = (
    "Sin datos suficientes",
    "Limitado por existencia",
    "Limitado por exhibición",
    "Depende del descuento",
    "Sensible al precio",
    "Desplazado por uno nuevo",
    "Cae contra la categoría",
    "Bajo desempeño",
    "Ganador estable",
)

COMMERCIAL_ACTIONS = (
    "aumentar stock",
    "exhibir en otra tienda",
    "revisar precio",
    "ajustar descuento",
    "candidato a salida",
    "mantener",
)


def _fmt_money(amount: float) -> str:
    return f"${amount:,.0f}"


def _fmt_num(val: float, decimals: int = 1) -> str:
    if decimals == 0:
        return f"{val:,.0f}"
    return f"{val:,.{decimals}f}"


def _truncate_words(text: str, max_words: int) -> str:
    words = text.split()
    if len(words) <= max_words:
        return text.strip()
    trimmed = " ".join(words[:max_words]).rstrip(",;:")
    if not trimmed.endswith("."):
        trimmed += "."
    return trimmed


def _limit_sentences(text: str, max_sentences: int) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").replace("\n", " ")).strip()
    if not cleaned or max_sentences <= 0:
        return ""

    sentences: List[str] = []
    start_idx = 0
    n = len(cleaned)
    for match in _SENTENCE_PUNCT_RE.finditer(cleaned):
        end_idx = match.end()
        punct = match.group(0)
        if end_idx < n and punct.startswith("."):
            prev_m = _PREV_TOKEN_RE.search(cleaned[start_idx:match.start()])
            prev_w = prev_m.group(1).strip(".").lower() if prev_m else ""
            next_ch = cleaned[end_idx:].lstrip()[:1]
            if prev_w in _PREPOSITIVE_ABBREVS or (len(prev_w) == 1 and prev_w.isalpha()):
                continue
            if prev_w in _UNIT_OR_TRAILING_ABBREVS and next_ch and not (next_ch.isupper() or next_ch in "¿¡"):
                continue
            if next_ch and next_ch.islower():
                continue
        seg = cleaned[start_idx:end_idx].strip()
        if seg:
            sentences.append(seg)
            if len(sentences) >= max_sentences:
                start_idx = n
                break
        start_idx = end_idx

    if start_idx < n and len(sentences) < max_sentences:
        tail = cleaned[start_idx:].strip()
        if tail:
            sentences.append(tail)

    if not sentences:
        return ""
    out = " ".join(sentences[:max_sentences]).strip()
    if out and out[-1] not in ".!?\"'»)]":
        out += "."
    return out


def compute_commercial_signals(
    product_metrics: Dict[str, Any],
    subcat_metrics: Dict[str, Any],
    params: Callable[..., Any],
    category: Optional[str] = None,
) -> Dict[str, Any]:
    """Calcula las 8 señales de Análisis comercial (PM Sec. 9.8).

    `params` es una función `get_param(key, category=None, ...)` que lee de la BD.
    """
    days_on_floor = float(product_metrics.get("days_on_floor_total", 0) or 0)
    sales_last_3m_rate = float(product_metrics.get("pieces_per_month_exhibited_3m", 0) or 0)
    sales_prev_3m_rate = float(product_metrics.get("pieces_per_month_exhibited_prev3m", 0) or 0)

    # 1. Tendencia propia (últimos 3m vs 3m anteriores en piezas por mes exhibido)
    if sales_prev_3m_rate > 0:
        own_trend_pct = ((sales_last_3m_rate - sales_prev_3m_rate) / sales_prev_3m_rate) * 100.0
    elif sales_last_3m_rate > 0:
        own_trend_pct = 100.0
    else:
        own_trend_pct = 0.0

    # 2. Tendencia relativa (diferencia contra subcategoría de Top)
    subcat_last_3m = float(subcat_metrics.get("pieces_per_month_exhibited_3m", 0) or 0)
    subcat_prev_3m = float(subcat_metrics.get("pieces_per_month_exhibited_prev3m", 0) or 0)
    if subcat_prev_3m > 0:
        subcat_trend_pct = ((subcat_last_3m - subcat_prev_3m) / subcat_prev_3m) * 100.0
    else:
        subcat_trend_pct = 0.0
    relative_trend_pp = own_trend_pct - subcat_trend_pct

    # 3. Posición en la categoría (percentil en piezas/mes exhibido y margen generado)
    sales_percentile = float(product_metrics.get("sales_percentile", 50.0) or 0.0)
    margin_percentile = float(product_metrics.get("margin_percentile", 50.0) or 0.0)

    # 4. Efecto de precio (60d antes vs 60d después de cambio de precio/descuento, corregido por categoría)
    price_effect_pct = product_metrics.get("price_effect_pct")
    price_before_monthly = product_metrics.get("price_change_before_monthly")
    price_after_monthly = product_metrics.get("price_change_after_monthly")
    price_sensitivity = product_metrics.get("price_sensitivity", "Sin datos")
    price_change_month = product_metrics.get("last_price_change_label")

    # 5. Efecto de exhibición (exhibido vs no exhibido; tiendas donde rota vs permitidas)
    allowed_stores = product_metrics.get("allowed_stores") or []
    exhibited_stores = product_metrics.get("exhibited_stores") or []
    missing_stores = [s for s in allowed_stores if s not in exhibited_stores]
    best_store_name = product_metrics.get("best_store_name")
    best_store_rate = float(product_metrics.get("best_store_monthly_rate", 0) or 0)
    exhibited_rate_6m = float(product_metrics.get("pieces_per_month_exhibited_6m", 0) or 0)
    non_exhibited_rate_6m = float(product_metrics.get("pieces_per_month_non_exhibited_6m", 0) or 0)

    # 6. Disponibilidad (días en quiebre y venta perdida estimada)
    stockout_days = int(product_metrics.get("stockout_days_6m", 0) or 0)
    lost_sales_units = float(product_metrics.get("lost_sales_units_6m", 0) or 0)
    lost_sales_mxn = float(product_metrics.get("lost_sales_mxn_6m", 0) or 0)

    # 7. Dependencia de descuento (% venta a descuento agresivo >= umbral)
    aggressive_share_pct = float(product_metrics.get("aggressive_discount_share_pct", 0) or 0)
    base_share_pct = float(product_metrics.get("base_discount_share_pct", 0) or 0)

    # 8. Desplazamiento (caída coincidente con entrada de producto nuevo en misma subcategoría)
    displaced_by = product_metrics.get("displaced_by_product")
    displacement_drop_pct = float(product_metrics.get("displacement_drop_pct", 0) or 0)

    # 9. Días en almacén sin exhibirse (Complemento 11 dic Sec. 2 pág. 2)
    days_without_display = product_metrics.get("days_without_display")
    unexhibited_qty = int(product_metrics.get("unexhibited_qty") or 0)
    unexhibited_variant = product_metrics.get("unexhibited_variant")
    cedis_available = int(product_metrics.get("cedis_available") or 0)

    has_estimated_discount = bool(product_metrics.get("has_estimated_discount", False))
    monthly_avg = float(product_metrics.get("monthly_avg_clean", 0) or 0)

    return {
        "days_on_floor": days_on_floor,
        "monthly_avg_clean": monthly_avg,
        "own_trend_pct": round(own_trend_pct, 1),
        "subcat_trend_pct": round(subcat_trend_pct, 1),
        "relative_trend_pp": round(relative_trend_pp, 1),
        "sales_last_3m_rate": round(sales_last_3m_rate, 2),
        "sales_prev_3m_rate": round(sales_prev_3m_rate, 2),
        "sales_percentile": round(sales_percentile, 1),
        "margin_percentile": round(margin_percentile, 1),
        "price_effect_pct": round(float(price_effect_pct), 1) if price_effect_pct is not None else None,
        "price_before_monthly": round(float(price_before_monthly), 1) if price_before_monthly is not None else None,
        "price_after_monthly": round(float(price_after_monthly), 1) if price_after_monthly is not None else None,
        "price_sensitivity": price_sensitivity,
        "price_change_month": price_change_month,
        "allowed_stores_count": len(allowed_stores),
        "exhibited_stores_count": len(exhibited_stores),
        "missing_stores": missing_stores,
        "best_store_name": best_store_name,
        "best_store_rate": round(best_store_rate, 1),
        "exhibited_rate_6m": round(exhibited_rate_6m, 2),
        "non_exhibited_rate_6m": round(non_exhibited_rate_6m, 2),
        "stockout_days": stockout_days,
        "lost_sales_units": round(lost_sales_units, 1),
        "lost_sales_mxn": round(lost_sales_mxn, 2),
        "aggressive_share_pct": round(aggressive_share_pct, 1),
        "base_share_pct": round(base_share_pct, 1),
        "displaced_by": displaced_by,
        "displacement_drop_pct": round(displacement_drop_pct, 1),
        "days_without_display": days_without_display,
        "unexhibited_qty": unexhibited_qty,
        "unexhibited_variant": unexhibited_variant,
        "cedis_available": cedis_available,
        "has_estimated_discount": has_estimated_discount,
    }


def classify_commercial_label(
    signals: Dict[str, Any],
    params: Callable[..., Any],
    category: Optional[str] = None,
) -> Tuple[str, str, str]:
    """Determina (etiqueta_dominante, accion_sugerida, confianza) usando umbrales parametrizados."""
    min_floor_days = float(params("analysis_min_floor_days", category=category))
    stockout_threshold = float(params("analysis_stockout_days_threshold", category=category))
    aggressive_dep_pct = float(params("rotation_discount_driven_share_pct", category=category))
    drop_vs_cat_pp = float(params("analysis_drop_vs_cat_pp", category=category))
    low_perf_pct = float(params("rotation_slow_percentile", category=category))
    winner_pct = float(params("rotation_winner_percentile", category=category))
    winner_base_pct = float(params("rotation_winner_base_share_pct", category=category))
    displacement_drop_min = float(params("analysis_displacement_drop_pct", category=category))
    high_confidence_days = float(params("analysis_high_confidence_days", category=category))
    price_effect_min = float(params("analysis_price_effect_pct", category=category))

    days_on_floor = signals["days_on_floor"]
    d_unexh = signals.get("days_without_display")
    unexh_red = int(params("unexhibited_red_days", category=category))

    # Señal "Días en almacén sin exhibirse" (Complemento 11 dic pág. 2): aplica incluso si aún no suma 60d en piso
    if d_unexh is not None and d_unexh >= unexh_red and int(signals.get("unexhibited_qty") or 0) > 0:
        return "Limitado por exhibición", "exhibir en otra tienda", "alta" if days_on_floor >= high_confidence_days else "media"

    # Señal "Depende del descuento" disponible desde día 1 con historia de descuentos válidos (Complemento pág. 4)
    if signals["aggressive_share_pct"] >= aggressive_dep_pct and signals["monthly_avg_clean"] > 0:
        conf_d = "baja" if signals.get("has_estimated_discount") else ("alta" if days_on_floor >= high_confidence_days else "media")
        return "Depende del descuento", "ajustar descuento", conf_d

    if days_on_floor < min_floor_days:
        return "Sin datos suficientes", "mantener", "baja"

    # Confianza base por historia y si el descuento histórico fue estimado (PM Sec. 16 p. 29)
    if signals.get("has_estimated_discount"):
        confidence = "baja"
    elif days_on_floor >= high_confidence_days:
        confidence = "alta"
    else:
        confidence = "media"

    # Orden de prioridad de señal dominante
    # 1. Limitado por existencia
    if signals["stockout_days"] >= stockout_threshold and (
        signals["exhibited_rate_6m"] > 0 or signals["monthly_avg_clean"] > 0
    ):
        return "Limitado por existencia", "aumentar stock", confidence

    # 2. Limitado por exhibición
    if (
        len(signals["missing_stores"]) > 0
        and signals["exhibited_stores_count"] > 0
        and (signals["exhibited_rate_6m"] >= 1.0 or signals["sales_percentile"] >= low_perf_pct)
    ):
        return "Limitado por exhibición", "exhibir en otra tienda", confidence

    # 4. Sensible al precio
    price_eff = signals.get("price_effect_pct")
    sens = signals.get("price_sensitivity", "Sin datos")
    if (
        sens == "Alta"
        or (sens != "Baja" and price_eff is not None and abs(price_eff) >= price_effect_min)
    ):
        action = "revisar precio" if (price_eff is not None and price_eff < 0) else "ajustar descuento"
        return "Sensible al precio", action, confidence

    # 5. Desplazado por uno nuevo
    if signals.get("displaced_by") and signals["displacement_drop_pct"] >= displacement_drop_min:
        return "Desplazado por uno nuevo", "candidato a salida", confidence

    # 6. Cae contra la categoría
    if signals["relative_trend_pp"] <= -drop_vs_cat_pp and signals["own_trend_pct"] < 0:
        return "Cae contra la categoría", "ajustar descuento", confidence

    # 7. Bajo desempeño
    if signals["sales_percentile"] < low_perf_pct and signals["margin_percentile"] < low_perf_pct:
        return "Bajo desempeño", "candidato a salida", confidence

    # 8. Ganador estable
    if (
        signals["sales_percentile"] >= winner_pct
        and signals["base_share_pct"] >= winner_base_pct
        and signals["stockout_days"] < stockout_threshold
    ):
        return "Ganador estable", "mantener", confidence

    # Fallback neutro basado en desempeño
    if signals["sales_percentile"] < low_perf_pct:
        return "Bajo desempeño", "candidato a salida", confidence
    return "Ganador estable", "mantener", confidence


class NarrativeAdapter:
    """Adaptador de redacción determinista con hook opcional de LLM (Regla 17.10)."""

    def __init__(self, llm_callable: Optional[Callable[[str, Dict[str, Any]], str]] = None):
        self.llm_callable = llm_callable

    def _try_llm(
        self,
        task_type: str,
        payload: Dict[str, Any],
        fallback: str,
        max_words: Optional[int] = None,
        max_sentences: Optional[int] = None,
    ) -> str:
        if self.llm_callable is None:
            return fallback
        try:
            text = self.llm_callable(task_type, payload)
            if not text or not isinstance(text, str):
                return fallback
            text = " ".join(text.strip().split())
            if max_sentences is not None:
                text = _limit_sentences(text, max_sentences)
            if max_words is not None:
                text = _truncate_words(text, max_words)
            return text or fallback
        except Exception:
            return fallback

    def format_replenishment_why(
        self,
        data: Dict[str, Any],
        params: Callable[..., Any],
        category: Optional[str] = None,
    ) -> str:
        """Genera la frase "por qué" de resurtido con los números exactos del cálculo."""
        status = data.get("status", "")
        suggested = int(data.get("suggested_qty", 0) or 0)
        reason_code = data.get("zero_reason") or data.get("reason_code") or ""
        is_top = bool(data.get("is_top", False))
        cov_months = data.get("coverage_months")
        lead_days = int(data.get("lead_time_days", 0) or 0)
        target_days = int(data.get("target_inventory_days", 0) or 0)
        monthly_adj = float(data.get("monthly_sales_adjusted", 0) or 0)
        total_for_sale = int(round(float(data.get("total_to_sell", data.get("total_for_sale", 0)) or 0)))
        target_level = float(data.get("target_level", 0) or 0)
        out_of_budget = bool(data.get("out_of_budget", False))
        transfer_qty = int(data.get("transfer_suggested_qty", 0) or 0)
        exhibition_qty = int(data.get("exhibition_pieces_added", 0) or 0)
        uncertified = bool(data.get("has_uncertified_data", False))

        cov_txt = "sin venta" if cov_months is None else f"{cov_months:.1f} meses"
        lead_months = lead_days / 30.0 if lead_days else 0.0
        prefix = "Top, " if is_top else ""

        if reason_code == "datos_faltantes":
            missing = ", ".join(data.get("missing_required_fields") or [])
            base = f"Sin sugerido por datos faltantes ({missing})."
        elif reason_code == "estatus_no_pedir":
            base = f"Estatus {status}: no se resurtirá."
        elif reason_code == "sustituto_con_existencia_anterior":
            prev_qty = int(data.get("substituted_stock", 0) or 0)
            base = f"Sustituto: no se pide mientras queden {prev_qty} piezas del modelo anterior."
        elif reason_code == "sobrestock":
            over_days = int(params("overstock_days", category=category))
            over_m = over_days / 30.0
            po_qty = int(data.get("incoming_for_inventory", 0) or 0)
            extra = f" Pausar orden abierta de {po_qty} pzas." if po_qty > 0 else ""
            base = f"Sobrestock con cobertura de {cov_txt} (mayor a {over_m:.1f} meses); no se pide.{extra}"
        elif reason_code == "sin_presupuesto":
            raw_need = int(data.get("qty_before_budget", 0) or 0)
            base = (
                f"Sin presupuesto en la categoría (necesitaba {raw_need} pzas para "
                f"nivel objetivo {int(round(target_level))}); queda en 0."
            )
        elif reason_code == "mover_antes_de_comprar" and suggested == 0 and transfer_qty > 0:
            base = (
                f"Se cubre con traslado interno de {transfer_qty} pzas desde bodega con excedente; "
                f"no requiere compra."
            )
        elif suggested == 0:
            base = (
                f"{prefix}cobertura de {cov_txt} con {total_for_sale} pzas para vender "
                f"contra nivel objetivo de {int(round(target_level))}; no requiere pedido."
            )
        else:
            extra_parts = []
            if out_of_budget:
                extra_parts.append("fuera de presupuesto (requiere autorización de dirección)")
            if exhibition_qty > 0:
                extra_parts.append(f"incluye {exhibition_qty} para exhibición")
            if transfer_qty > 0:
                extra_parts.append(f"tras descontar {transfer_qty} por traslado")
            if data.get("set_adjusted"):
                extra_parts.append("ajustado por proporción de set/modular")
            if data.get("min_mult_adjusted"):
                extra_parts.append("redondeado a mínimo/múltiplo")
            if uncertified:
                extra_parts.append("con datos sin certificar")
            suffix = f" ({'; '.join(extra_parts)})" if extra_parts else ""
            base = (
                f"{prefix}venta ajustada {monthly_adj:.1f}/mes, cobertura {cov_txt} contra "
                f"{lead_months:.1f} meses de entrega; se sugieren {suggested} pzas para llegar a "
                f"{target_days / 30.0:.1f} meses al recibir{suffix}."
            )

        return self._try_llm("replenishment_why", data, base)

    def format_discount_why(
        self,
        data: Dict[str, Any],
        params: Callable[..., Any],
        category: Optional[str] = None,
    ) -> str:
        """Genera la frase "por qué" de descuento con los números exactos."""
        status = data.get("status", "")
        current_disc = int(round(float(data.get("current_discount", 0) or 0)))
        suggested_disc = int(round(float(data.get("suggested_discount", current_disc) or current_disc)))
        cov_months = data.get("coverage_months")
        cov_txt = "sin venta" if cov_months is None else f"{cov_months:.1f} meses"
        days_no_sale = int(data.get("days_on_floor_no_sale", 0) or 0)
        margin_pct = float(data.get("projected_margin_supplier_pct", 0) or 0)
        sensitivity = data.get("price_sensitivity", "Sin datos")
        reason = data.get("reason_code", "mantener")

        if reason == "sin_descuento_configurado":
            base = "Sin descuento vigente ni estatus definido en catálogo; definir estatus antes de sugerir descuento."
        elif reason == "sin_existencia":
            base = (
                f"Sin existencia ni unidades por llegar: regresar a descuento base de {suggested_disc}%."
            )
        elif reason == "no_exhibido":
            base = (
                f"Con inventario pero sin exhibir en piso: mantener {current_disc}% y alertar a comercial para exhibir."
            )
        elif reason == "reloj_rezagados":
            clock_day = int(data.get("rezagado_days", 0) or 0)
            base = (
                f"Reloj de rezagados día {clock_day}: corresponde {suggested_disc}% "
                f"(margen estimado {margin_pct:.1f}% sobre costo proveedor)."
            )
        elif reason == "sugerir_outlet":
            clock_day = int(data.get("rezagado_days", 0) or 0)
            base = (
                f"Rezagado día {clock_day} al tope de 50% sin agotar: sugerencia de envío a Outlet con {suggested_disc}%."
            )
        elif reason == "outlet_baja":
            base = (
                f"Estatus {status}: liquidación a {suggested_disc}% sin piso de margen para recuperar capital."
            )
        elif reason == "sugerencia_baja":
            base = (
                f"{days_no_sale} días en piso sin venta: sugerencia de baja y salida de exhibición maestra "
                f"(descuento {suggested_disc}%)."
            )
        elif reason == "candidato_rezagado":
            base = (
                f"{days_no_sale} días en piso sin venta: candidato a rezagado (al confirmar inicia reloj en 40%)."
            )
        elif reason == "sensibilidad_baja":
            base = (
                f"Cobertura {cov_txt} pero sensibilidad al precio Baja: mantener {current_disc}%, "
                f"revisar exhibición o salida en lugar de descontar."
            )
        elif reason == "top_riesgo_quiebre":
            base = (
                f"Top con cobertura baja ({cov_txt}): bajar de {current_disc}% a {suggested_disc}% "
                f"para proteger margen ({margin_pct:.1f}%) e inventario."
            )
        elif reason == "sobrestock_tope_maestra":
            base = (
                f"Sobrestock ({cov_txt}): subir a {suggested_disc}% (tope Maestra y piso de margen "
                f"{margin_pct:.1f}% sobre costo proveedor)."
            )
        elif reason == "sobrestock":
            base = (
                f"Sobrestock ({cov_txt}): subir un escalón de {current_disc}% a {suggested_disc}% "
                f"(margen {margin_pct:.1f}% s/costo proveedor; sensibilidad {sensitivity})."
            )
        elif reason == "dinamico_subir":
            ratio = float(data.get("sales_vs_expected_pct", 0) or 0)
            base = (
                f"Ajuste dinámico: venta 30d al {ratio:.0f}% de lo esperado y cobertura {cov_txt}; "
                f"subir a {suggested_disc}%."
            )
        elif reason == "dinamico_bajar":
            ratio = float(data.get("sales_vs_expected_pct", 0) or 0)
            base = (
                f"Ajuste dinámico: venta 30d al {ratio:.0f}% de lo esperado con cobertura {cov_txt} "
                f"menor al tiempo de entrega; bajar a {suggested_disc}%."
            )
        else:
            base = (
                f"Rotación sana con cobertura de {cov_txt}: mantener {suggested_disc}% "
                f"(margen {margin_pct:.1f}% sobre costo proveedor)."
            )

        return self._try_llm("discount_why", data, base)

    def format_commercial_analysis(
        self,
        signals: Dict[str, Any],
        label: str,
        suggested_action: str,
        confidence: str,
        params: Callable[..., Any],
        category: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Genera frase corta (<=20 palabras) y análisis completo (<=3 frases) con cifras."""
        max_words = int(params("analysis_short_max_words", category=category))
        max_sentences = int(params("analysis_full_max_sentences", category=category))

        days_floor = int(round(signals["days_on_floor"]))
        own_t = signals["own_trend_pct"]
        sub_t = signals["subcat_trend_pct"]
        s_pct = signals["sales_percentile"]
        m_pct = signals["margin_percentile"]
        stockout_d = signals["stockout_days"]
        lost_u = signals["lost_sales_units"]
        lost_mxn = signals["lost_sales_mxn"]
        agg_pct = signals["aggressive_share_pct"]
        base_pct = signals["base_share_pct"]
        exh_rate = signals["exhibited_rate_6m"]
        missing = signals["missing_stores"]
        best_store = signals.get("best_store_name") or "su tienda principal"
        best_rate = signals.get("best_store_rate", 0)

        if label == "Sin datos suficientes":
            if days_floor <= 0:
                short_raw = "Sin historial de días en piso todavía; aún no hay base para opinar."
                full_raw = (
                    "No cuenta con días acumulados en piso registrados en la foto diaria para evaluar tendencia. "
                    "Se mantiene en observación conforme se acumule el historial diario de exhibición."
                )
            else:
                dia_lbl = "día" if days_floor == 1 else "días"
                short_raw = f"Lleva {days_floor} {dia_lbl} exhibido; todavía no hay base para opinar."
                full_raw = (
                    f"Acumula {days_floor} {dia_lbl} en piso, por debajo del mínimo requerido para evaluar tendencia. "
                    f"Se mantiene en observación hasta completar el periodo de muestra."
                )
        elif label == "Limitado por existencia":
            short_raw = (
                f"Exhibido vende {exh_rate:.1f}/mes, pero estuvo {stockout_d} días sin inventario. "
                f"Sugerido: aumentar stock."
            )
            full_raw = (
                f"Cuando tiene exhibición rota a {exh_rate:.1f} piezas por mes exhibido, pero acumuló "
                f"{stockout_d} días en quiebre durante los últimos 6 meses. "
                f"La venta perdida estimada es de {lost_u:.1f} piezas ({_fmt_money(lost_mxn)} precio neto sin IVA). "
                f"Acción sugerida: aumentar stock para evitar nuevos quiebres."
            )
        elif label == "Depende del descuento":
            short_raw = (
                f"El {agg_pct:.0f}% de su venta fue a descuento agresivo; a base casi no se mueve."
            )
            full_raw = (
                f"El {agg_pct:.0f}% de sus unidades se vendió con descuento de 35% o más y solo "
                f"{base_pct:.0f}% a descuento base. "
                f"Su percentil en margen generado es {m_pct:.0f} dentro de su subcategoría. "
                f"Acción sugerida: ajustar descuento y moderar el resurtido."
            )
        elif label == "Limitado por exhibición":
            d_unexh = signals.get("days_without_display")
            unexh_qty = int(signals.get("unexhibited_qty") or 0)
            cedis_qty = int(signals.get("cedis_available") or unexh_qty)
            if d_unexh is not None and unexh_qty > 0 and signals["exhibited_stores_count"] == 0:
                loc_lbl = "en CEDIS" if cedis_qty > 0 else "en almacén"
                qty_show = cedis_qty if cedis_qty > 0 else unexh_qty
                hist_rate = exh_rate if exh_rate > 0 else signals["monthly_avg_clean"]
                if hist_rate > 0:
                    short_raw = (
                        f"Tiene {qty_show} piezas {loc_lbl} y lleva {d_unexh} días sin exhibirse; "
                        f"en piso vendió {hist_rate:.1f}/mes."
                    )
                    full_raw = (
                        f"Tiene {qty_show} piezas {loc_lbl} y lleva {d_unexh} días sin exhibirse "
                        f"({signals.get('unexhibited_variant') or 'en almacén'}). "
                        f"Cuando estuvo en piso vendió {hist_rate:.1f} al mes. "
                        f"Acción sugerida: exhibir en una tienda con espacio disponible."
                    )
                else:
                    short_raw = f"Tiene {qty_show} piezas {loc_lbl} y lleva {d_unexh} días sin exhibirse."
                    full_raw = (
                        f"Tiene {qty_show} piezas {loc_lbl} y lleva {d_unexh} días sin exhibirse "
                        f"({signals.get('unexhibited_variant') or 'en almacén'}). "
                        f"Acción sugerida: exhibir en una tienda permitida con espacio disponible."
                    )
            else:
                missing_txt = ", ".join(missing[:2])
                short_raw = (
                    f"Rota {best_rate:.1f}/mes en {best_store} y falta exhibir en {missing_txt}."
                )
                full_raw = (
                    f"Exhibido alcanza {exh_rate:.1f} piezas por mes exhibido (destacando {best_store} con "
                    f"{best_rate:.1f}/mes), pero solo está en piso en {signals['exhibited_stores_count']} de "
                    f"{signals['allowed_stores_count']} tiendas permitidas. "
                    f"Falta exhibirlo en {', '.join(missing)}. "
                    f"Acción sugerida: exhibir en otra tienda antes de modificar precio."
                )
        elif label == "Sensible al precio":
            before_m = signals.get("price_before_monthly")
            after_m = signals.get("price_after_monthly")
            month_lbl = signals.get("price_change_month") or "el último ajuste"
            if before_m is not None and after_m is not None:
                short_raw = (
                    f"Vendía {before_m:.1f}/mes; tras cambio en {month_lbl} vende {after_m:.1f}/mes."
                )
                full_raw = (
                    f"Antes del cambio de precio o descuento ({month_lbl}) vendía {before_m:.1f} piezas/mes "
                    f"y después pasó a {after_m:.1f} piezas/mes (efecto corregido {signals.get('price_effect_pct', 0):+.0f}%). "
                    f"Su sensibilidad al precio está clasificada como {signals.get('price_sensitivity', 'Alta')}. "
                    f"Acción sugerida: {suggested_action}."
                )
            else:
                short_raw = (
                    f"Sensibilidad al precio Alta; responde fuerte a cambios de descuento."
                )
                full_raw = (
                    f"Muestra sensibilidad al precio {signals.get('price_sensitivity', 'Alta')} con "
                    f"{exh_rate:.1f} piezas por mes exhibido. "
                    f"Acción sugerida: {suggested_action}."
                )
        elif label == "Desplazado por uno nuevo":
            rival = signals.get("displaced_by") or "un modelo nuevo"
            drop = signals.get("displacement_drop_pct", 0)
            short_raw = f"Cayó {drop:.0f}% desde que entró {rival} en su subcategoría."
            full_raw = (
                f"Su ritmo de venta bajó {drop:.0f}% coincidiendo con el ingreso de {rival} "
                f"en la misma subcategoría de Top. "
                f"Hoy se ubica en el percentil {s_pct:.0f} de venta y {m_pct:.0f} de margen. "
                f"Acción sugerida: candidato a salida si no recupera rotación."
            )
        elif label == "Cae contra la categoría":
            short_raw = (
                f"En 3 meses cayó {abs(own_t):.0f}% mientras su subcategoría varió {sub_t:+.0f}%."
            )
            full_raw = (
                f"Pasó de {signals['sales_prev_3m_rate']:.1f} a {signals['sales_last_3m_rate']:.1f} piezas "
                f"por mes exhibido ({own_t:+.0f}%), mientras su subcategoría cambió {sub_t:+.0f}% en el mismo periodo. "
                f"Acumula {signals['monthly_avg_clean']:.1f} piezas/mes promedio en los últimos 6 meses. "
                f"Acción sugerida: ajustar descuento o revisar exhibición."
            )
        elif label == "Bajo desempeño":
            short_raw = (
                f"En el {max(1, int(round(s_pct)))}% más bajo en venta y {max(1, int(round(m_pct)))}% en margen."
            )
            full_raw = (
                f"Está en el percentil {s_pct:.0f} de piezas por mes exhibido ({exh_rate:.1f}/mes) y en el "
                f"percentil {m_pct:.0f} de margen generado con exhibición en {signals['exhibited_stores_count']} tiendas. "
                f"Acción sugerida: candidato a salida para liberar espacio y capital."
            )
        else:  # Ganador estable
            short_raw = (
                f"Vende {exh_rate:.1f}/mes parejo a descuento base ({base_pct:.0f}%); mantener y cuidar stock."
            )
            full_raw = (
                f"Mantiene rotación sólida de {exh_rate:.1f} piezas por mes exhibido (percentil {s_pct:.0f}) "
                f"con {base_pct:.0f}% de su venta a descuento base y solo {stockout_d} días sin existencia. "
                f"Acción sugerida: mantener exhibición y cuidar disponibilidad."
            )

        short_phrase = _truncate_words(
            self._try_llm("commercial_short", {"label": label, "signals": signals}, short_raw, max_words=max_words),
            max_words,
        )
        full_analysis = _limit_sentences(
            self._try_llm(
                "commercial_full",
                {"label": label, "signals": signals},
                full_raw,
                max_sentences=max_sentences,
            ),
            max_sentences,
        )
        return {
            "label": label,
            "short_phrase": short_phrase,
            "full_analysis": full_analysis,
            "suggested_action": suggested_action,
            "confidence": confidence,
        }

    def format_monthly_summary(
        self,
        analytics_reports: Dict[str, Any],
        params: Callable[..., Any],
    ) -> List[Dict[str, Any]]:
        """Genera el Resumen mensual de 5 hallazgos con cifras y recomendación concreta."""
        target_count = int(params("monthly_summary_findings_count"))
        findings: List[Dict[str, Any]] = []

        # Hallazgo 1: Venta perdida por quiebres de Top
        lost = analytics_reports.get("venta_perdida") or {}
        lost_mxn = float(lost.get("total_lost_sales_mxn", 0) or 0)
        lost_tops = int(lost.get("affected_top_count", 0) or 0)
        top_example = (lost.get("items") or [{}])[0]
        if top_example.get("name"):
            if int(top_example.get("stockout_days") or 0) > 0:
                ex_suffix = f", encabezado por {top_example.get('name')} ({top_example.get('stockout_days', 0)} días en quiebre)."
            else:
                ex_suffix = f", encabezado por {top_example.get('name')} ({int(round(top_example.get('lost_units') or 0))} pzas reportadas sin stock)."
        else:
            ex_suffix = "."
        findings.append({
            "rank": 1,
            "title": "Quiebres en productos Top",
            "finding": (
                f"Se estiman {_fmt_money(lost_mxn)} (precio neto sin IVA) de venta perdida en "
                f"{lost_tops} productos Top afectados{ex_suffix}"
            ),
            "recommendation": "Priorizar aprobación de resurtido de Top en riesgo y seguimiento a órdenes atrasadas.",
            "report_key": "venta_perdida",
            "panel_filter": {"only_red": True, "is_top": True},
        })

        # Hallazgo 2: Antigüedad e inventario inmovilizado
        aging = analytics_reports.get("antiguedad_inventario") or {}
        old_mxn = float(aging.get("over_180_days_cost", 0) or 0)
        total_inv = float(aging.get("total_cost", 0) or 0)
        old_pct = (old_mxn / total_inv * 100.0) if total_inv > 0 else 0.0
        findings.append({
            "rank": 2,
            "title": "Capital detenido en inventario antiguo",
            "finding": (
                f"Hay {_fmt_money(old_mxn)} a costo sin IVA ({old_pct:.1f}% del inventario total de "
                f"{_fmt_money(total_inv)}) con más de 180 días de antigüedad."
            ),
            "recommendation": "Ejecutar la lista de liberación en Promociones y confirmar el reloj de rezagados.",
            "report_key": "antiguedad_inventario",
            "panel_filter": {"alert": "Sobrestock"},
        })

        # Hallazgo 3: Efecto del descuento y sensibilidad al precio
        eff = analytics_reports.get("efecto_descuento") or {}
        dep_count = int(eff.get("discount_dependent_count", 0) or 0)
        low_sens = int((analytics_reports.get("sensibilidad_precio") or {}).get("low_sensitivity_count", 0) or 0)
        findings.append({
            "rank": 3,
            "title": "Dependencia del descuento y sensibilidad",
            "finding": (
                f"{dep_count} productos venden 50% o más con descuento agresivo (≥35%) y "
                f"{low_sens} muestran sensibilidad baja al precio."
            ),
            "recommendation": "No incrementar descuento en productos de sensibilidad baja; revisar exhibición o salida.",
            "report_key": "efecto_descuento",
            "panel_filter": {"rotation_label": "Rota con descuento"},
        })

        # Hallazgo 4: Patrones por tienda y oportunidades de traslado
        patterns = analytics_reports.get("patrones_por_tienda") or {}
        opp_count = int(patterns.get("transfer_opportunities_count", 0) or 0)
        best_store = patterns.get("top_store_name") or "Puerto Cancún"
        best_store_sales = float(patterns.get("top_store_sales_mxn", 0) or 0)
        findings.append({
            "rank": 4,
            "title": "Rotación diferenciada por tienda",
            "finding": (
                f"{best_store} lidera con {_fmt_money(best_store_sales)} (precio neto sin IVA) en 12 meses; "
                f"se detectaron {opp_count} productos que rotan bien en una tienda y acumulan días sin venta en otra."
            ),
            "recommendation": "Aprobar intercambios internos entre tiendas antes de autorizar compras nuevas.",
            "report_key": "patrones_por_tienda",
            "panel_filter": {"alert": "Candidato a rezagado"},
        })

        # Hallazgo 5: Desempeño de proveedores y órdenes vencidas
        sup = analytics_reports.get("desempeno_proveedores") or {}
        overdue_cnt = int(sup.get("overdue_orders_count", 0) or 0)
        overdue_90 = int(sup.get("overdue_90_count", 0) or 0)
        on_time_pct = float(sup.get("avg_on_time_pct", 0) or 0)
        findings.append({
            "rank": 5,
            "title": "Cumplimiento de proveedores y órdenes vencidas",
            "finding": (
                f"El cumplimiento en fecha promedio es de {on_time_pct:.1f}%; existen {overdue_cnt} "
                f"órdenes atrasadas, de las cuales {overdue_90} superan 90 días vencidas."
            ),
            "recommendation": "Depurar órdenes vencidas más de 90 días (cancelar o exigir nueva fecha compromiso).",
            "report_key": "desempeno_proveedores",
            "panel_filter": {"alert": "Orden vencida más de 90 días"},
        })

        return findings[:target_count]
