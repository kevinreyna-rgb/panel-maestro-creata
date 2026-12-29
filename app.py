"""Entrypoint Flask del Panel Maestro CREATA (puerto 5050 por defecto).

Características de producción y fluidez:
1. Inicialización idempotente rápida de BD (`db.init_db`, `seed_data.seed_all`).
2. Precalentamiento no bloqueante al arrancar: índice de fotos (GitHub + Cotizacipón RAM)
   y cachés de lectura del pipeline en RAM.
3. Compresión `gzip` automática para JSON/HTML/CSS/JS/SVG/CSV y `Cache-Control` largo
   + cache-busting (`asset_version`) para estáticos.
4. `ProxyFix` + cookie `Secure` dinámica para túnel público HTTPS / Render.
5. Servidor WSGI multihilo de producción en ejecución local (`waitress` si está disponible,
   o servidor WSGI con `ThreadPoolExecutor` de 12 hilos y HTTP/1.1 keep-alive).
"""

from __future__ import annotations

import gzip
import hashlib
import os
import secrets
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Optional

from flask import Flask, jsonify, render_template, request
from flask.sessions import SecureCookieSessionInterface
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.serving import BaseWSGIServer, WSGIRequestHandler

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from db import DEFAULT_DB_PATH, get_connection, init_db
from routes import invalidate_caches, register_blueprints, warm_caches
from seed_data import seed_all
from services.github_photos import get_photo_index

COMPRESSIBLE_MIMETYPES = {
    "application/json",
    "text/html",
    "text/css",
    "application/javascript",
    "text/javascript",
    "image/svg+xml",
    "text/plain",
    "text/csv",
}
MIN_GZIP_BYTES = 512

_EXPAND_USER_ENV_VARS = (
    "GOOGLE_SERVICE_ACCOUNT_PATH",
    "PANEL_MAESTRO_DB_PATH",
    "SMUEBLERIA_ENV_PATH",
    "PANEL_MAESTRO_LPPT_CSV_PATH",
    "PANEL_MAESTRO_LOCAL_PHOTOS_DIR",
)


def load_project_dotenv(env_path: Optional[Path] = None) -> bool:
    """Carga `panel_maestro/.env` si existe y `python-dotenv` está instalado (`override=False`).

    Las variables de entorno ya definidas (Codespaces, Render, shell) siempre tienen prioridad.
    También expande `~` en variables de ruta para compatibilidad con Linux / PythonAnywhere.
    """
    target = Path(env_path) if env_path is not None else (BASE_DIR / ".env")
    loaded = False
    try:
        if target.is_file():
            from dotenv import load_dotenv

            loaded = bool(load_dotenv(target, override=False))
    except Exception:
        loaded = False

    for var in _EXPAND_USER_ENV_VARS:
        val = (os.environ.get(var) or "").strip()
        if val.startswith("~"):
            os.environ[var] = os.path.expanduser(val)
    return loaded


class _DynamicSecureSessionInterface(SecureCookieSessionInterface):
    """Activa el flag Secure en la cookie de sesión cuando llega por HTTPS (o proxy HTTPS)."""

    def get_cookie_secure(self, app: Flask) -> bool:
        if app.config.get("SESSION_COOKIE_SECURE"):
            return True
        return bool(request.is_secure)


class _KeepAliveRequestHandler(WSGIRequestHandler):
    protocol_version = "HTTP/1.1"


class _ThreadPoolWSGIServer(BaseWSGIServer):
    """Servidor WSGI multihilo con pool fijo de hilos y HTTP/1.1 keep-alive."""

    request_queue_size = 128
    multithread = True
    multiprocess = False

    def __init__(self, host: str, port: int, app: Flask, threads: int = 12):
        self._pool = ThreadPoolExecutor(max_workers=max(8, threads), thread_name_prefix="creata-wsgi")
        super().__init__(host, port, app, handler=_KeepAliveRequestHandler)

    def process_request(self, request_sock, client_address) -> None:
        self._pool.submit(self._handle_pooled_request, request_sock, client_address)

    def _handle_pooled_request(self, request_sock, client_address) -> None:
        try:
            self.finish_request(request_sock, client_address)
        except Exception:
            self.handle_error(request_sock, client_address)
        finally:
            self.shutdown_request(request_sock)

    def server_close(self) -> None:
        super().server_close()
        self._pool.shutdown(wait=False)


def _compute_asset_version() -> str:
    """Genera un token corto de versión basado en los archivos en `static/` para cache-busting."""
    static_dir = BASE_DIR / "static"
    latest_mtime = 0
    file_count = 0
    try:
        for p in static_dir.rglob("*"):
            if p.is_file():
                file_count += 1
                mt = int(p.stat().st_mtime)
                if mt > latest_mtime:
                    latest_mtime = mt
    except OSError:
        pass
    raw = f"{latest_mtime}-{file_count}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:10]


def _start_background_warmup(db_path: str, *, warm_pipeline: bool = True) -> None:
    def _photo_worker() -> None:
        try:
            idx = get_photo_index()
            if idx.is_drive_configured():
                idx.start_drive_background_scan(only_when_no_local=False)
            else:
                idx.start_local_background_scan()
            # Cargar en RAM fotos/acabados de respaldo de MCP-REPOCITORIO (0 copias en disco)
            idx.sync_github_and_mcp_index(force=False)
        except Exception:
            pass

    threading.Thread(target=_photo_worker, name="drive-photo-sync", daemon=True).start()

    if warm_pipeline:
        threading.Thread(
            target=warm_caches,
            args=(db_path,),
            name="pipeline-cache-warmup",
            daemon=True,
        ).start()


def _start_cloud_data_sync_background(db_path: str) -> threading.Thread:
    """Sincroniza fuentes externas (100% solo lectura) en segundo plano al iniciar en nube/Codespaces."""

    def _cloud_worker() -> None:
        try:
            from connectors.live_sync import sync_all_sources
            from engines.pipeline import recompute_all

            sync_all_sources(db_path=db_path, triggered_by="cloud_startup")
            conn = get_connection(db_path, reuse=False)
            try:
                recompute_all(conn, write_cache=True, include_heavy_detail=False)
            finally:
                conn.close()
            invalidate_caches(db_path)
            warm_caches(db_path)
        except Exception:
            pass

    t = threading.Thread(target=_cloud_worker, name="cloud-readonly-sync", daemon=True)
    t.start()
    return t


def _start_cloud_drive_photo_refresh_or_warmup(
    db_path: str,
    *,
    cache_exists: bool,
    warm_when_clean: bool = True,
) -> threading.Thread:
    """Verifica en segundo plano si una BD existente en nube/Codespaces requiere:
    1) Enriquecimiento no destructivo desde `MCP-REPOCITORIO` (medidas, CBM, características,
       salas modulares y 2ª foto de tela/acabado sin llamar a SMueblería ni borrar nada), y/o
    2) Actualización de fotos Google Drive (`1OZIssxbDxu001aO_iLeyvWHaHnWlqDmg`) en `panel_cache`,
    recalculando el caché automáticamente sin bloquear `/api/health`."""

    def _refresh_worker() -> None:
        try:
            idx = get_photo_index()
            drive_configured = idx.is_drive_configured()

            needs_drive_recompute = not cache_exists
            needs_mcp_enrichment = False

            conn_chk = get_connection(db_path, reuse=False)
            try:
                row = conn_chk.execute(
                    """
                    SELECT
                        EXISTS(
                            SELECT 1 FROM panel_cache
                            WHERE metrics_json LIKE '%/api/photos/drive/%'
                        ) AS has_drive_photos,
                        (SELECT COUNT(*) FROM products WHERE archived = 0) AS active_prods,
                        (SELECT COUNT(*) FROM products WHERE archived = 0 AND TRIM(COALESCE(dimensions, '')) <> '') AS dim_prods,
                        EXISTS(
                            SELECT 1 FROM products
                            WHERE archived = 0 AND COALESCE(characteristics_json, '[]') NOT IN ('', '[]')
                        ) AS has_chars,
                        EXISTS(
                            SELECT 1 FROM sync_runs
                            WHERE summary_json LIKE '%"mcp_repositorio"%'
                        ) AS has_mcp_sync_run
                    """
                ).fetchone()
                if row:
                    has_drive_photos = bool(row[0])
                    active_prods = int(row[1] or 0)
                    dim_prods = int(row[2] or 0)
                    has_chars = bool(row[3])
                    has_mcp_sync_run = bool(row[4])
                    if drive_configured and not has_drive_photos:
                        needs_drive_recompute = True
                    if active_prods > 0 and not has_mcp_sync_run and (
                        not has_chars or (active_prods > 1000 and dim_prods < 500)
                    ):
                        needs_mcp_enrichment = True
            finally:
                conn_chk.close()

            if needs_drive_recompute or needs_mcp_enrichment:
                import json as _json
                from connectors.live_sync import enrich_existing_products_from_mcp
                from connectors.mcp_repositorio_readonly import get_mcp_repositorio_client
                from db import now_iso
                from engines.pipeline import recompute_all

                mcp_data = None
                try:
                    mcp_data = get_mcp_repositorio_client().fetch_mcp_catalog(force=False)
                except Exception:
                    mcp_data = None

                if drive_configured:
                    idx.sync_drive_index(force=needs_drive_recompute)
                idx.sync_github_and_mcp_index(force=False, mcp_catalog=mcp_data)
                if hasattr(idx, "persist_to_db"):
                    try:
                        idx.persist_to_db(db_path)
                    except Exception:
                        pass

                conn = get_connection(db_path, reuse=False)
                try:
                    if needs_mcp_enrichment and mcp_data is not None:
                        started = now_iso()
                        mcp_counts = enrich_existing_products_from_mcp(conn, mcp_data)
                        finished = now_iso()
                        run_summary = {
                            "status": "ok",
                            "mode": "solo_lectura_enriquecimiento_mcp",
                            "triggered_by": "cloud_mcp_enrichment",
                            "preserved_existing_smuebleria_snapshot": True,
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
                            },
                        }
                        conn.execute(
                            "INSERT INTO sync_runs (started_at, finished_at, status, triggered_by, summary_json) VALUES (?, ?, 'ok', 'cloud_mcp_enrichment', ?)",
                            (started, finished, _json.dumps(run_summary, ensure_ascii=False)),
                        )
                        conn.commit()
                    recompute_all(conn, write_cache=True, include_heavy_detail=False)
                finally:
                    conn.close()
                invalidate_caches(db_path)
                warm_caches(db_path)
            elif warm_when_clean:
                if drive_configured:
                    idx.sync_drive_index(force=False)
                else:
                    idx.sync_local_index(force=False)
                idx.sync_github_and_mcp_index(force=False)
                if hasattr(idx, "persist_to_db"):
                    try:
                        idx.persist_to_db(db_path)
                    except Exception:
                        pass
                warm_caches(db_path)
        except Exception:
            pass

    t = threading.Thread(target=_refresh_worker, name="cloud-drive-photo-refresh", daemon=True)
    t.start()
    return t


def _resolve_secret_key(*, testing: bool) -> str:
    """Resuelve SECRET_KEY de forma segura: obligatoria en producción, efímera segura en dev/test."""
    configured = (os.environ.get("PANEL_MAESTRO_SECRET_KEY") or "").strip()
    if configured:
        return configured
    env_mode = (os.environ.get("PANEL_MAESTRO_ENV") or "").strip().lower()
    is_production = (
        bool(os.environ.get("RENDER"))
        or bool(os.environ.get("DYNO"))
        or env_mode in ("production", "prod")
    )
    if is_production and not testing:
        raise RuntimeError(
            "PANEL_MAESTRO_SECRET_KEY es obligatoria en entorno de producción."
        )
    return secrets.token_hex(32)


def _build_allowed_cors_origins() -> set[str]:
    """Construye conjunto de orígenes CORS permitidos por igualdad exacta."""
    port = (os.environ.get("PORT") or os.environ.get("PANEL_MAESTRO_PORT") or "5050").strip()
    origins = {
        "http://127.0.0.1",
        "http://localhost",
        "http://127.0.0.1:5050",
        "http://localhost:5050",
    }
    if port.isdigit():
        origins.add(f"http://127.0.0.1:{port}")
        origins.add(f"http://localhost:{port}")
    extra = os.environ.get("PANEL_MAESTRO_CORS_ORIGINS") or ""
    for raw in extra.split(","):
        cleaned = raw.strip().rstrip("/")
        if cleaned:
            origins.add(cleaned)
    return origins


def create_app(
    *,
    db_path: Optional[str | Path] = None,
    seed: bool = True,
    run_initial_pipeline: bool = True,
    sync_photos_async: bool = True,
    testing: bool = False,
) -> Flask:
    """Fábrica de aplicación Flask para Panel Maestro CREATA."""
    load_project_dotenv()

    app = Flask(
        __name__,
        template_folder=str(BASE_DIR / "templates"),
        static_folder=str(BASE_DIR / "static"),
    )

    env_db = os.environ.get("PANEL_MAESTRO_DB_PATH")
    resolved_db = Path(db_path) if db_path is not None else (Path(env_db) if env_db else DEFAULT_DB_PATH)
    app.config["DB_PATH"] = str(resolved_db)
    app.config["TESTING"] = testing
    app.config["SECRET_KEY"] = _resolve_secret_key(testing=testing)
    app.config["MAX_CONTENT_LENGTH"] = int(
        os.environ.get("PANEL_MAESTRO_MAX_CONTENT_LENGTH") or (64 * 1024 * 1024)
    )
    app.config["JSON_AS_ASCII"] = False
    app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 31536000
    app.config["ASSET_VERSION"] = _compute_asset_version()
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=12)
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = os.environ.get(
        "PANEL_MAESTRO_COOKIE_SECURE", ""
    ).strip().lower() in ("1", "true", "yes")
    app.session_interface = _DynamicSecureSessionInterface()
    allowed_cors_origins = _build_allowed_cors_origins()

    # Soporte para operar detrás de proxy inverso HTTPS (túnel público / Render)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

    @app.context_processor
    def inject_asset_version():
        return {"asset_version": app.config["ASSET_VERSION"]}

    # Inicialización idempotente de BD y datos (rápida si la BD ya está poblada)
    init_db(resolved_db)
    # Hidratar metadatos de índice de fotos desde SQLite local (<50ms, 0 llamadas de red,
    # incluso cuando sync_photos_async=False como en PythonAnywhere uWSGI).
    try:
        _photo_idx = get_photo_index()
        if hasattr(_photo_idx, "hydrate_from_db"):
            _photo_idx.hydrate_from_db(resolved_db)
    except Exception:
        pass
    conn_init = get_connection(resolved_db)
    try:
        prod_count = int(conn_init.execute("SELECT COUNT(*) FROM products").fetchone()[0])
        archived_count = int(conn_init.execute("SELECT COUNT(*) FROM products WHERE archived = 1").fetchone()[0])
        sales_smuebleria_count = int(
            conn_init.execute(
                "SELECT COUNT(*) FROM sales_history WHERE source IN ('smuebleria', 'paso2_ventas')"
            ).fetchone()[0]
        )
        cache_exists = conn_init.execute("SELECT 1 FROM panel_cache LIMIT 1").fetchone() is not None
        real_users_count = int(
            conn_init.execute("SELECT COUNT(*) FROM users WHERE active = 1 AND username LIKE '%@%'").fetchone()[0]
        )
    finally:
        conn_init.close()

    auto_cloud_sync = os.environ.get("PANEL_MAESTRO_AUTO_CLOUD_SYNC", "").strip() == "1"

    # En modo nube real (`PANEL_MAESTRO_AUTO_CLOUD_SYNC=1`), NUNCA poblar datos ficticios de `seed_data.py`:
    # inicializar únicamente estructura base (tiendas, ubicaciones, capacidades, parámetros, vistas)
    # y extraer/migrar usuarios + catálogo/inventario/ventas + fotos Drive reales en solo lectura.
    if auto_cloud_sync and not testing:
        from connectors.live_sync import bootstrap_structural_data

        conn_boot = get_connection(resolved_db)
        try:
            bootstrap_structural_data(conn_boot)
            conn_boot.commit()
        finally:
            conn_boot.close()

        if real_users_count == 0:
            try:
                from connectors.users_sheet_readonly import sync_users_from_sheet

                sync_users_from_sheet(db_path=resolved_db)
                invalidate_caches(str(resolved_db))
            except Exception:
                pass

        needs_full_cloud_sync = (
            prod_count == 0
            or real_users_count == 0
            or archived_count > 0
            or sales_smuebleria_count == 0
        )
        if needs_full_cloud_sync:
            # Extraer catálogo/precios/inventario/ventas/OC y purgar seed en hilo no bloqueante (mantiene /api/health 200 inmediato)
            app.extensions["cloud_startup_thread"] = _start_cloud_data_sync_background(str(resolved_db))
        else:
            # BD ya poblada: verificar/migrar fotos Google Drive en `panel_cache` y precalentar en segundo plano
            app.extensions["cloud_startup_thread"] = _start_cloud_drive_photo_refresh_or_warmup(
                str(resolved_db),
                cache_exists=cache_exists,
                warm_when_clean=sync_photos_async,
            )
    else:
        if seed and prod_count == 0:
            seed_all(resolved_db)
            cache_exists = False

        if run_initial_pipeline and not cache_exists:
            try:
                from engines.pipeline import recompute_all

                conn = get_connection(resolved_db)
                try:
                    recompute_all(conn)
                finally:
                    conn.close()
            except ImportError:
                pass

    if sync_photos_async and not testing and not auto_cloud_sync:
        _start_background_warmup(str(resolved_db), warm_pipeline=True)

    # Registro de blueprints REST y manejadores de error
    register_blueprints(app)

    # Headers JSON, CORS local por igualdad exacta, seguridad HTTP, Cache-Control de estáticos y compresión gzip automática
    @app.after_request
    def finalize_response(response):
        origin = (request.headers.get("Origin") or "").strip()
        if origin and origin in allowed_cors_origins:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Credentials"] = "true"
            response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Requested-With"
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
            vary = response.headers.get("Vary", "")
            if "origin" not in vary.lower():
                response.headers["Vary"] = f"{vary}, Origin".strip(", ")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")

        # Cache-Control largo para estáticos (immutable cuando lleva ?v=...)
        if request.path.startswith("/static/") and response.status_code == 200:
            if request.args.get("v"):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers["Cache-Control"] = "public, max-age=3600"

        # Compresión gzip para JSON, HTML, CSS, JS, SVG, CSV (>= 512 bytes)
        if (
            response.status_code == 200
            and not response.direct_passthrough
            and "Content-Encoding" not in response.headers
            and "gzip" in (request.headers.get("Accept-Encoding") or "").lower()
            and response.mimetype in COMPRESSIBLE_MIMETYPES
        ):
            body = response.get_data()
            if len(body) >= MIN_GZIP_BYTES:
                compressed = gzip.compress(body, compresslevel=5)
                if len(compressed) < len(body):
                    response.set_data(compressed)
                    response.headers["Content-Encoding"] = "gzip"
                    response.headers["Content-Length"] = str(len(compressed))
                    vary = response.headers.get("Vary", "")
                    if "accept-encoding" not in vary.lower():
                        response.headers["Vary"] = f"{vary}, Accept-Encoding".strip(", ")
        elif (
            response.status_code == 200
            and response.direct_passthrough
            and request.path.startswith("/static/")
            and "Content-Encoding" not in response.headers
            and "gzip" in (request.headers.get("Accept-Encoding") or "").lower()
            and response.mimetype in COMPRESSIBLE_MIMETYPES
        ):
            response.direct_passthrough = False
            body = response.get_data()
            if len(body) >= MIN_GZIP_BYTES:
                compressed = gzip.compress(body, compresslevel=5)
                if len(compressed) < len(body):
                    response.set_data(compressed)
                    response.headers["Content-Encoding"] = "gzip"
                    response.headers["Content-Length"] = str(len(compressed))
                    vary = response.headers.get("Vary", "")
                    if "accept-encoding" not in vary.lower():
                        response.headers["Vary"] = f"{vary}, Accept-Encoding".strip(", ")

        return response

    @app.route("/api/health", methods=["GET"])
    def health():
        return jsonify(
            {
                "ok": True,
                "service": "panel_maestro",
                "sandbox_mode": True,
                "asset_version": app.config["ASSET_VERSION"],
            }
        )

    @app.route("/", methods=["GET"])
    def index():
        resp = app.make_response(render_template("index.html"))
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    return app


def main() -> None:
    port = int(os.environ.get("PORT") or os.environ.get("PANEL_MAESTRO_PORT") or "5050")
    default_host = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
    host = os.environ.get("PANEL_MAESTRO_HOST", default_host)
    debug = os.environ.get("PANEL_MAESTRO_DEBUG", "0") == "1"
    threads = int(os.environ.get("PANEL_MAESTRO_THREADS", "12"))
    app = create_app()

    if debug:
        app.run(host=host, port=port, debug=True, threaded=True, use_reloader=False)
        return

    try:
        from waitress import serve as waitress_serve

        print(f"Panel Maestro CREATA escuchando en http://{host}:{port} (waitress, {threads} hilos)")
        waitress_serve(app, host=host, port=port, threads=threads, channel_timeout=120)
        return
    except ImportError:
        pass

    print(f"Panel Maestro CREATA escuchando en http://{host}:{port} (WSGI ThreadPool, {threads} hilos)")
    server = _ThreadPoolWSGIServer(host, port, app, threads=threads)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
