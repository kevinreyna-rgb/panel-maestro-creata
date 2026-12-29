#!/usr/bin/env python3
"""CLI de sincronización 100% SOLO LECTURA y recálculo para Panel Maestro CREATA.

Pensado para consola Bash y Scheduled Tasks de PythonAnywhere (y uso local/nube):
  --users      Sincroniza usuarios reales desde Google Sheets `LINCENCIAS ODOO` (solo lectura).
  --sources    Ejecuta extracción completa solo lectura (SMueblería + LPPT + MCP-REPOCITORIO + Drive).
  --mcp-only   Enriquece campos faltantes desde `MCP-REPOCITORIO` + fotos Drive sin llamar a SMueblería.
  --photos     Refresca índices en RAM de Google Drive `Cotizacipón` + `MCP-REPOCITORIO` (0 copias).
  --recompute  Recalcula `panel_cache` y `budget_cache` en SQLite.
  --all        Equivale a `--users --sources --recompute`.

Reglas de seguridad:
- 100% SOLO LECTURA hacia todos los sistemas externos (0 escrituras en SMueblería/Google/GitHub/Odoo).
- 0 copias de fotos ni archivos externos en disco.
- 0 secretos impresos en salida estándar o bitácora.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

PROJECT_DIR = Path(__file__).resolve().parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from app import load_project_dotenv
from db import DEFAULT_DB_PATH, get_connection, init_db, now_iso


_PROXY_OR_NET_HINTS = (
    "proxyerror",
    "tunnel connection failed",
    "403 forbidden",
    "cannot connect to proxy",
    "readtimeout",
    "connecttimeout",
    "connectionerror",
    "max retries exceeded",
    "name or service not known",
    "failed to establish a new connection",
)


def _looks_like_smuebleria_proxy_or_timeout(errors: List[Dict[str, Any]]) -> bool:
    for err in errors:
        src = str(err.get("source") or "").lower()
        msg = str(err.get("error") or "").lower()
        if "smuebleria" in src and any(tok in msg for tok in _PROXY_OR_NET_HINTS):
            return True
    return False


def _resolve_db_path(cli_db: Optional[str]) -> Path:
    if cli_db:
        return Path(os.path.expanduser(cli_db)).resolve()
    env_db = (os.environ.get("PANEL_MAESTRO_DB_PATH") or "").strip()
    if env_db:
        return Path(os.path.expanduser(env_db)).resolve()
    return DEFAULT_DB_PATH


def _ensure_structural_bootstrap(db_path: Path) -> None:
    from connectors.live_sync import bootstrap_structural_data

    init_db(db_path)
    conn = get_connection(db_path, reuse=False)
    try:
        bootstrap_structural_data(conn)
        conn.commit()
    finally:
        conn.close()


def _refresh_photos_in_ram(
    *,
    force: bool = True,
    mcp_catalog: Optional[Dict[str, Any]] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    from services.github_photos import get_photo_index

    idx = get_photo_index()
    if idx.is_drive_configured():
        idx.sync_drive_index(force=force)
    elif idx.get_status().get("local_fallback_available"):
        idx.sync_local_index(force=force)

    try:
        idx.sync_github_and_mcp_index(force=force, mcp_catalog=mcp_catalog)
    except Exception:
        pass
    if db_path is not None and hasattr(idx, "persist_to_db"):
        try:
            init_db(db_path)
            idx.persist_to_db(db_path)
        except Exception:
            pass
    return idx.get_status()


def _step_users(db_path: Path) -> Dict[str, Any]:
    from connectors.users_sheet_readonly import sync_users_from_sheet

    t0 = time.monotonic()
    _ensure_structural_bootstrap(db_path)
    res = sync_users_from_sheet(db_path=db_path, triggered_by="sync_cli")
    return {
        "status": res.get("status", "ok"),
        "total_imported": int(res.get("total_imported", 0)),
        "inserted": int(res.get("inserted", 0)),
        "updated": int(res.get("updated", 0)),
        "deactivated_demo_users": int(res.get("deactivated_demo_users", 0)),
        "counts_by_role": res.get("counts_by_role", {}),
        "elapsed_sec": round(time.monotonic() - t0, 2),
    }


def _step_sources(db_path: Path) -> Dict[str, Any]:
    from connectors.live_sync import sync_all_sources
    from services.github_photos import get_photo_index

    t0 = time.monotonic()
    _ensure_structural_bootstrap(db_path)
    summary = sync_all_sources(
        db_path=db_path,
        triggered_by="sync_cli",
        include_drive_photos=True,
        include_local_photos=True,
        include_github_photos=True,
        include_mcp_catalog=True,
    )
    try:
        idx = get_photo_index()
        if hasattr(idx, "persist_to_db"):
            idx.persist_to_db(db_path)
    except Exception:
        pass
    errors = summary.get("errors") or []
    sm_blocked = _looks_like_smuebleria_proxy_or_timeout(errors)
    return {
        "status": summary.get("status", "ok"),
        "active_products_in_db": int(summary.get("active_products_in_db", 0)),
        "preserved_existing_smuebleria_snapshot": bool(summary.get("preserved_existing_smuebleria_snapshot", False)),
        "smuebleria_proxy_or_timeout": sm_blocked,
        "sources": summary.get("sources", {}),
        "errors": errors,
        "elapsed_sec": round(time.monotonic() - t0, 2),
    }


def _step_lppt_only(db_path: Path) -> Dict[str, Any]:
    from connectors.live_sync import apply_lppt_to_existing_db
    from connectors.lppt_readonly import get_lppt_client

    t0 = time.monotonic()
    started = now_iso()
    _ensure_structural_bootstrap(db_path)

    lppt_data = get_lppt_client().fetch_all()
    conn = get_connection(db_path, reuse=False)
    try:
        lppt_counts = apply_lppt_to_existing_db(conn, lppt_data)
        active_prods = int(conn.execute("SELECT COUNT(*) FROM products WHERE archived = 0").fetchone()[0])
        finished = now_iso()
        run_summary = {
            "status": "ok",
            "mode": "solo_lectura_lppt",
            "triggered_by": "sync_cli_lppt",
            "preserved_existing_smuebleria_snapshot": True,
            "active_products_in_db": active_prods,
            "stats": lppt_counts,
            "sources": {
                "lppt": {
                    "connected": True,
                    "principal_rows": ((lppt_data or {}).get("purchase_orders") or {}).get("rows_count", 0),
                    "price_list_skus": (lppt_data or {}).get("price_list_count", 0),
                    "csv_metadata_skus": (lppt_data or {}).get("csv_metadata_count", 0),
                    "elapsed_sec": (lppt_data or {}).get("elapsed_sec", 0),
                },
            },
        }
        conn.execute(
            "INSERT INTO sync_runs (started_at, finished_at, status, triggered_by, summary_json) VALUES (?, ?, 'ok', 'sync_cli_lppt', ?)",
            (started, finished, json.dumps(run_summary, ensure_ascii=False)),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "status": "ok",
        "active_products_in_db": active_prods,
        "lppt_stats": lppt_counts,
        "elapsed_sec": round(time.monotonic() - t0, 2),
    }


def _step_mcp_only(db_path: Path) -> Dict[str, Any]:
    from connectors.live_sync import enrich_existing_products_from_mcp
    from connectors.mcp_repositorio_readonly import get_mcp_repositorio_client

    t0 = time.monotonic()
    started = now_iso()
    _ensure_structural_bootstrap(db_path)

    mcp_data = get_mcp_repositorio_client().fetch_mcp_catalog(force=True)
    photo_status = _refresh_photos_in_ram(force=True, mcp_catalog=mcp_data, db_path=db_path)

    conn = get_connection(db_path, reuse=False)
    try:
        active_prods = int(conn.execute("SELECT COUNT(*) FROM products WHERE archived = 0").fetchone()[0])
        mcp_counts = enrich_existing_products_from_mcp(conn, mcp_data)
        finished = now_iso()
        run_summary = {
            "status": "ok",
            "mode": "solo_lectura_enriquecimiento_mcp",
            "triggered_by": "sync_cli_mcp",
            "preserved_existing_smuebleria_snapshot": True,
            "active_products_in_db": active_prods,
            "stats": mcp_counts,
            "sources": {
                "mcp_repositorio": {
                    "connected": True,
                    "readonly": True,
                    "zero_disk_copies": True,
                    "repo": mcp_data.get("repo", "ikerreyna3942-debug/MCP-REPOCITORIO"),
                    "branch": mcp_data.get("branch", "main"),
                    "catalog_skus": (mcp_data.get("stats") or {}).get("total_skus", 0),
                    "matched_active_skus": mcp_counts.get("mcp_matched_skus", 0),
                    "enriched_dimensions": mcp_counts.get("mcp_enriched_dimensions", 0),
                    "enriched_cbm": mcp_counts.get("mcp_enriched_cbm", 0),
                    "enriched_model_name": mcp_counts.get("mcp_enriched_model_name", 0),
                    "enriched_characteristics": mcp_counts.get("mcp_enriched_characteristics", 0),
                    "enriched_modular_sets": mcp_counts.get("mcp_enriched_modular_sets", 0),
                    "enriched_cost": mcp_counts.get("mcp_enriched_cost", 0),
                    "enriched_list_price": mcp_counts.get("mcp_enriched_list_price", 0),
                },
                "photos": {
                    "primary_source": photo_status.get("primary_source"),
                    "drive_files": photo_status.get("drive_indexed_files", 0),
                    "drive_skus": photo_status.get("drive_indexed_skus", 0),
                    "drive_finish_files": photo_status.get("drive_finish_files", 0),
                    "github_files": photo_status.get("github_indexed_files", 0),
                },
            },
        }
        conn.execute(
            "INSERT INTO sync_runs (started_at, finished_at, status, triggered_by, summary_json) VALUES (?, ?, 'ok', 'sync_cli_mcp', ?)",
            (started, finished, json.dumps(run_summary, ensure_ascii=False)),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "status": "ok",
        "active_products_in_db": active_prods,
        "mcp_stats": mcp_counts,
        "drive_indexed_files": int(photo_status.get("drive_indexed_files", 0)),
        "drive_indexed_skus": int(photo_status.get("drive_indexed_skus", 0)),
        "elapsed_sec": round(time.monotonic() - t0, 2),
    }


def _step_paso2(
    db_path: Path,
    *,
    suppliers_file: Optional[str] = None,
    sales_file: Optional[str] = None,
) -> Dict[str, Any]:
    from connectors.paso2_readonly import load_paso2_all

    t0 = time.monotonic()
    _ensure_structural_bootstrap(db_path)
    res = load_paso2_all(
        db_path=db_path,
        suppliers_xlsx_path=suppliers_file,
        sales_source_path=sales_file,
        triggered_by="sync_cli_paso2",
    )
    res["elapsed_sec"] = round(time.monotonic() - t0, 2)
    return res


def _step_photos(db_path: Optional[Path] = None) -> Dict[str, Any]:
    t0 = time.monotonic()
    st = _refresh_photos_in_ram(force=True, db_path=db_path)
    return {
        "status": "ok" if not st.get("last_error") else "partial",
        "primary_source": st.get("primary_source"),
        "mode": st.get("mode"),
        "drive_folder_id": st.get("drive_folder_id"),
        "drive_configured": bool(st.get("drive_configured")),
        "drive_indexed_files": int(st.get("drive_indexed_files", 0)),
        "drive_indexed_skus": int(st.get("drive_indexed_skus", 0)),
        "drive_finish_files": int(st.get("drive_finish_files", 0)),
        "github_indexed_files": int(st.get("github_indexed_files", 0)),
        "swatches_by_folder": st.get("swatches_by_folder") or {},
        "persisted_to_db": db_path is not None,
        "last_error": st.get("last_error"),
        "elapsed_sec": round(time.monotonic() - t0, 2),
    }


def _step_recompute(db_path: Path, *, warm_photos: bool = True) -> Dict[str, Any]:
    from engines.pipeline import recompute_all
    from routes import invalidate_caches
    from services.github_photos import get_photo_index

    t0 = time.monotonic()
    _ensure_structural_bootstrap(db_path)
    if warm_photos:
        try:
            _refresh_photos_in_ram(force=False, db_path=db_path)
        except Exception:
            pass
    else:
        try:
            idx = get_photo_index()
            if hasattr(idx, "hydrate_from_db"):
                idx.hydrate_from_db(db_path)
        except Exception:
            pass

    conn = get_connection(db_path, reuse=False)
    try:
        res = recompute_all(conn, write_cache=True, include_heavy_detail=False)
        rows = res.get("panel_rows") or []
        drive_photos = sum(1 for r in rows if str(r.get("photo_product_url") or "").startswith("/api/photos/drive/"))
        any_product_photo = sum(1 for r in rows if r.get("photo_product_url"))
        any_finish_photo = sum(1 for r in rows if r.get("photo_finish_url"))
    finally:
        conn.close()

    try:
        invalidate_caches(str(db_path))
    except Exception:
        pass

    return {
        "status": "ok",
        "products_recomputed": len(rows),
        "products_with_photo": any_product_photo,
        "products_with_drive_photo": drive_photos,
        "products_with_finish_photo": any_finish_photo,
        "elapsed_sec": round(time.monotonic() - t0, 2),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sync_cli.py",
        description="Sincronización 100% solo lectura y recálculo del Panel Maestro CREATA (PythonAnywhere / CLI).",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Ruta alternativa de la base SQLite (por defecto usa PANEL_MAESTRO_DB_PATH o data/panel_maestro.db).",
    )
    parser.add_argument(
        "--users",
        action="store_true",
        help="Sincroniza usuarios reales (solo lectura) desde Google Sheets LINCENCIAS ODOO.",
    )
    parser.add_argument(
        "--sources",
        action="store_true",
        help="Ejecuta extracción completa solo lectura (SMueblería + LPPT + MCP-REPOCITORIO + fotos Drive).",
    )
    parser.add_argument(
        "--mcp-only",
        action="store_true",
        help="Enriquece campos faltantes desde MCP-REPOCITORIO y fotos Drive sin llamar a SMueblería.",
    )
    parser.add_argument(
        "--lppt-only",
        action="store_true",
        help="Extrae en solo lectura OC abiertas y lista de precios de LPPT PROVEDORES sin llamar a SMueblería.",
    )
    parser.add_argument(
        "--paso2",
        action="store_true",
        help="Carga 100%% solo lectura de Paso 2 (69 proveedores reales + historia de ventas con descuento).",
    )
    parser.add_argument(
        "--paso2-sales-file",
        default=None,
        help="Ruta opcional (.xlsx/.csv) para ventas Paso 2 (si se omite, lee Google Sheets readonly).",
    )
    parser.add_argument(
        "--paso2-suppliers-file",
        default=None,
        help="Ruta opcional (.xlsx) para proveedores Paso 2 (por defecto usa Referencias/Paso 2).",
    )
    parser.add_argument(
        "--import-kardex",
        default=None,
        help="Ruta (.xlsx/.csv) de Kárdex 2024 (solo lectura) para precalcular antigüedad en exhibición (`floor_tenure`).",
    )
    parser.add_argument(
        "--kardex-grace-days",
        type=int,
        default=7,
        help="Días de tolerancia para salidas breves de piso sin reiniciar la racha de exhibición (default: 7).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simula la importación de Kárdex sin escribir en la base SQLite.",
    )
    parser.add_argument(
        "--photos",
        action="store_true",
        help="Refresca los índices en RAM de Google Drive Cotizacipón y MCP-REPOCITORIO (0 copias).",
    )
    parser.add_argument(
        "--backfill-smuebleria",
        action="store_true",
        help="Llena temporalmente estatus (sin certificar), tiendas permitidas y alta en productos con actividad real de SMueblería.",
    )
    parser.add_argument(
        "--recompute",
        action="store_true",
        help="Recalcula panel_cache y budget_cache sobre la base SQLite.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Ejecuta el ciclo completo: --users --sources --recompute.",
    )
    parser.add_argument(
        "--no-photos",
        action="store_true",
        help="Al usar --recompute aislado, omite el pre-escaneo remoto de fotos.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Imprime el resumen final únicamente en formato JSON.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    load_project_dotenv(PROJECT_DIR / ".env")
    parser = build_parser()
    args = parser.parse_args(argv)

    run_users = bool(args.users or args.all)
    run_sources = bool(args.sources or args.all)
    run_lppt_only = bool(args.lppt_only and not run_sources)
    run_mcp_only = bool(args.mcp_only and not run_sources)
    run_paso2 = bool(args.paso2 or args.paso2_sales_file or args.paso2_suppliers_file)
    run_kardex = bool(args.import_kardex)
    run_backfill_sm = bool(args.backfill_smuebleria)
    run_photos = bool(args.photos)
    run_recompute = bool(args.recompute or args.all)

    if not any((run_users, run_sources, run_lppt_only, run_mcp_only, run_paso2, run_kardex, run_backfill_sm, run_photos, run_recompute)):
        parser.print_help()
        return 2

    db_path = _resolve_db_path(args.db)
    t_total = time.monotonic()
    report: Dict[str, Any] = {
        "db_path": str(db_path),
        "readonly_external_extraction": True,
        "external_writes_allowed": False,
        "steps": {},
        "warnings": [],
        "errors": [],
    }
    has_fatal_error = False
    photos_warmed = False

    def _log(msg: str) -> None:
        if not args.json:
            print(msg, flush=True)

    _log(f"[sync_cli] Base de datos: {db_path}")

    if run_users:
        _log("[sync_cli] 1/4 Sincronizando usuarios reales (LINCENCIAS ODOO, solo lectura)...")
        try:
            u_res = _step_users(db_path)
            report["steps"]["users"] = u_res
            _log(
                f"  OK: {u_res['total_imported']} usuarios reales "
                f"(nuevos={u_res['inserted']}, actualizados={u_res['updated']}, {u_res['elapsed_sec']}s)"
            )
        except Exception as exc:
            err_msg = f"users: {type(exc).__name__}: {str(exc)[:220]}"
            report["errors"].append(err_msg)
            report["steps"]["users"] = {"status": "error", "error": err_msg}
            has_fatal_error = True
            _log(f"  ERROR en --users: {err_msg}")

    if run_sources:
        _log("[sync_cli] 2/4 Extrayendo fuentes externas (SMueblería + LPPT + MCP-REPOCITORIO + Drive, solo lectura)...")
        try:
            s_res = _step_sources(db_path)
            report["steps"]["sources"] = s_res
            photos_warmed = True
            if s_res.get("smuebleria_proxy_or_timeout"):
                warn = (
                    "SMueblería ERP no respondió o fue bloqueado por el proxy de salida "
                    "(en el plan gratuito Beginner de PythonAnywhere, sistema.smuebleria.com está restringido). "
                    "Tus datos existentes fueron protegidos sin pérdida. "
                    "Opciones: sube tu data/panel_maestro.db desde tu PC y usa "
                    "`python sync_cli.py --users --mcp-only --recompute`, o utiliza el plan Hacker ($5 USD/mes)."
                )
                report["warnings"].append(warn)
                _log(f"  AVISO: {warn}")
            if s_res.get("status") == "error":
                has_fatal_error = True
                report["errors"].append(f"sources: {s_res.get('errors')}")
                _log(f"  ERROR en --sources: {s_res.get('errors')}")
            else:
                _log(
                    f"  OK ({s_res['status']}): {s_res['active_products_in_db']} productos activos en BD "
                    f"(snapshot_preservado={s_res['preserved_existing_smuebleria_snapshot']}, {s_res['elapsed_sec']}s)"
                )
        except Exception as exc:
            err_msg = f"sources: {type(exc).__name__}: {str(exc)[:220]}"
            report["errors"].append(err_msg)
            report["steps"]["sources"] = {"status": "error", "error": err_msg}
            if _looks_like_smuebleria_proxy_or_timeout([{"source": "smuebleria", "error": err_msg}]):
                warn = (
                    "SMueblería ERP no respondió o fue bloqueado por el proxy de salida "
                    "(en el plan gratuito Beginner de PythonAnywhere, sistema.smuebleria.com está restringido). "
                    "Opciones: sube tu data/panel_maestro.db desde tu PC y usa "
                    "`python sync_cli.py --users --mcp-only --recompute`, o utiliza el plan Hacker ($5 USD/mes)."
                )
                report["warnings"].append(warn)
                _log(f"  AVISO: {warn}")
            has_fatal_error = True
            _log(f"  ERROR en --sources: {err_msg}")

    if run_lppt_only:
        _log("[sync_cli] 2/4 Extrayendo OC abiertas y precios de LPPT PROVEDORES (solo lectura, sin SMueblería)...")
        try:
            l_res = _step_lppt_only(db_path)
            report["steps"]["lppt_only"] = l_res
            ls_st = l_res.get("lppt_stats") or {}
            _log(
                f"  OK: {ls_st.get('lppt_po_headers', 0)} OC / {ls_st.get('lppt_po_lines', 0)} líneas "
                f"(inventario={ls_st.get('lppt_po_inventory_lines', 0)}, cliente={ls_st.get('lppt_po_customer_lines', 0)}, "
                f"vencidas>90d={ls_st.get('lppt_po_overdue_90d_lines', 0)}), "
                f"lista precios empatada={ls_st.get('lppt_matched_pricelist_skus', 0)} "
                f"(+precio={ls_st.get('lppt_enriched_list_price', 0)}, +costo={ls_st.get('lppt_enriched_cost', 0)}, "
                f"+cbm={ls_st.get('lppt_enriched_cbm', 0)}, +días prod={ls_st.get('lppt_enriched_production_days', 0)}, "
                f"+medidas={ls_st.get('lppt_enriched_dimensions', 0)}) ({l_res['elapsed_sec']}s)"
            )
        except Exception as exc:
            err_msg = f"lppt_only: {type(exc).__name__}: {str(exc)[:220]}"
            report["errors"].append(err_msg)
            report["steps"]["lppt_only"] = {"status": "error", "error": err_msg}
            has_fatal_error = True
            _log(f"  ERROR en --lppt-only: {err_msg}")

    if run_mcp_only:
        _log("[sync_cli] 2/4 Enriqueciendo campos faltantes desde MCP-REPOCITORIO y fotos Drive (sin SMueblería)...")
        try:
            m_res = _step_mcp_only(db_path)
            report["steps"]["mcp_only"] = m_res
            photos_warmed = True
            ms = m_res.get("mcp_stats") or {}
            _log(
                f"  OK: {m_res['active_products_in_db']} productos activos · "
                f"empatados MCP={ms.get('mcp_matched_skus', 0)}, medidas={ms.get('mcp_enriched_dimensions', 0)}, "
                f"características={ms.get('mcp_enriched_characteristics', 0)}, "
                f"fotos Drive={m_res['drive_indexed_files']} ({m_res['elapsed_sec']}s)"
            )
        except Exception as exc:
            err_msg = f"mcp_only: {type(exc).__name__}: {str(exc)[:220]}"
            report["errors"].append(err_msg)
            report["steps"]["mcp_only"] = {"status": "error", "error": err_msg}
            has_fatal_error = True
            _log(f"  ERROR en --mcp-only: {err_msg}")

    if run_paso2:
        _log("[sync_cli] Paso 2: cargando 69 proveedores reales e historia de ventas con descuento (solo lectura)...")
        try:
            p2_res = _step_paso2(
                db_path,
                suppliers_file=args.paso2_suppliers_file,
                sales_file=args.paso2_sales_file,
            )
            report["steps"]["paso2"] = p2_res
            sup_s = p2_res.get("suppliers") or {}
            sal_s = p2_res.get("sales") or {}
            _log(
                f"  OK: {sup_s.get('total_loaded', 0)} proveedores "
                f"(OK={sup_s.get('ok_count', 0)}, Pendiente={sup_s.get('pending_count', 0)}) · "
                f"{sal_s.get('loaded_rows', 0)} ventas Paso 2 "
                f"(${sal_s.get('loaded_sum_precio', 0):,.2f}, {p2_res['elapsed_sec']}s)"
            )
        except Exception as exc:
            err_msg = f"paso2: {type(exc).__name__}: {str(exc)[:220]}"
            report["errors"].append(err_msg)
            report["steps"]["paso2"] = {"status": "error", "error": err_msg}
            has_fatal_error = True
            _log(f"  ERROR en --paso2: {err_msg}")

    if run_kardex:
        _log(f"[sync_cli] Importando Kárdex 2024 (solo lectura) desde {args.import_kardex}...")
        try:
            from connectors.kardex_import import import_kardex_to_db

            k_res = import_kardex_to_db(
                db_path,
                args.import_kardex,
                brief_exit_grace_days=max(0, int(args.kardex_grace_days)),
                dry_run=bool(args.dry_run),
            )
            report["steps"]["kardex"] = k_res
            _log(
                f"  OK: eventos={k_res['events_parsed']} (insertados={k_res['events_inserted']}, "
                f"duplicados={k_res['events_skipped_duplicate']}), floor_tenure={k_res['tenure_rows_updated']}, "
                f"SKUs sin empatar={k_res['unmatched_skus_count']}"
            )
        except Exception as exc:
            err_msg = f"kardex: {type(exc).__name__}: {str(exc)[:220]}"
            report["errors"].append(err_msg)
            report["steps"]["kardex"] = {"status": "error", "error": err_msg}
            has_fatal_error = True
            _log(f"  ERROR en --import-kardex: {err_msg}")

    if run_backfill_sm:
        _log("[sync_cli] Llenando datos comerciales temporales desde actividad real de SMueblería (solo lectura)...")
        try:
            from connectors.live_sync import backfill_commercial_defaults_from_smuebleria

            t_bf = time.monotonic()
            _ensure_structural_bootstrap(db_path)
            conn_bf = get_connection(db_path, reuse=False)
            try:
                bf_res = backfill_commercial_defaults_from_smuebleria(conn_bf)
                conn_bf.commit()
            finally:
                conn_bf.close()
            bf_res["elapsed_sec"] = round(time.monotonic() - t_bf, 2)
            report["steps"]["backfill_smuebleria"] = bf_res
            _log(
                f"  OK: {bf_res['total_products_updated']} productos actualizados "
                f"(estatus={bf_res['updated_status_temporal']}, formatos={bf_res['updated_allowed_formats']}, "
                f"alta={bf_res['updated_onboarding_approved']}, {bf_res['elapsed_sec']}s)"
            )
        except Exception as exc:
            err_msg = f"backfill_smuebleria: {type(exc).__name__}: {str(exc)[:220]}"
            report["errors"].append(err_msg)
            report["steps"]["backfill_smuebleria"] = {"status": "error", "error": err_msg}
            has_fatal_error = True
            _log(f"  ERROR en --backfill-smuebleria: {err_msg}")

    if run_photos:
        _log("[sync_cli] 3/4 Refrescando índice de fotos en RAM (Google Drive Cotizacipón + MCP-REPOCITORIO)...")
        try:
            p_res = _step_photos(db_path)
            report["steps"]["photos"] = p_res
            photos_warmed = True
            _log(
                f"  OK: fuente={p_res['primary_source']}, Drive={p_res['drive_indexed_files']} archivos "
                f"({p_res['drive_indexed_skus']} SKUs, {p_res['drive_finish_files']} acabados), "
                f"MCP/GitHub={p_res['github_indexed_files']} ({p_res['elapsed_sec']}s)"
            )
        except Exception as exc:
            err_msg = f"photos: {type(exc).__name__}: {str(exc)[:220]}"
            report["errors"].append(err_msg)
            report["steps"]["photos"] = {"status": "error", "error": err_msg}
            has_fatal_error = True
            _log(f"  ERROR en --photos: {err_msg}")

    if run_recompute:
        _log("[sync_cli] 4/4 Recalculando panel_cache y budget_cache...")
        try:
            r_res = _step_recompute(db_path, warm_photos=(not photos_warmed and not args.no_photos))
            report["steps"]["recompute"] = r_res
            _log(
                f"  OK: {r_res['products_recomputed']} productos recalculados · "
                f"fotos producto={r_res['products_with_photo']} (Drive={r_res['products_with_drive_photo']}), "
                f"2ª foto acabado={r_res['products_with_finish_photo']} ({r_res['elapsed_sec']}s)"
            )
        except Exception as exc:
            err_msg = f"recompute: {type(exc).__name__}: {str(exc)[:220]}"
            report["errors"].append(err_msg)
            report["steps"]["recompute"] = {"status": "error", "error": err_msg}
            has_fatal_error = True
            _log(f"  ERROR en --recompute: {err_msg}")

    report["elapsed_total_sec"] = round(time.monotonic() - t_total, 2)
    report["ok"] = not has_fatal_error

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status_txt = "COMPLETADO" if report["ok"] else "COMPLETADO CON ERRORES"
        _log(f"[sync_cli] {status_txt} en {report['elapsed_total_sec']}s.")

    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
