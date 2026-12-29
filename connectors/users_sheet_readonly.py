"""Conector 100% SOLO LECTURA para importar usuarios reales desde Google Sheets
(`1x48d9K7fF5O9c2_M3InLhlZKU0EYmioutCyv0beLyWc`, pestaña `'LINCENCIAS ODOO'`).

Reglas de seguridad:
- Scope estricto: `https://www.googleapis.com/auth/spreadsheets.readonly`.
- PROHIBIDO modificar, escribir o crear datos en Google Sheets.
- Lee credenciales de cuenta de servicio únicamente en tiempo de ejecución desde
  variables de entorno o `PROMOCION/.env` (sin loguear secretos).
- Mapeo estricto de roles según Decisión D3.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from dotenv import dotenv_values
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

from db import get_connection, init_db, now_iso
from security import hash_password, record_audit

SHEETS_READONLY_SCOPE = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
USERS_SPREADSHEET_ID = "1x48d9K7fF5O9c2_M3InLhlZKU0EYmioutCyv0beLyWc"
USERS_SHEET_NAME = "LINCENCIAS ODOO"
USERS_SHEET_RANGE = f"'{USERS_SHEET_NAME}'!A1:K500"

_PARENTS = Path(__file__).resolve().parents
ROOT_PROMOCION_ENV: Optional[Path] = (_PARENTS[2] / ".env") if len(_PARENTS) > 2 else None

DEMO_USERNAMES = (
    "direccion",
    "compras",
    "comercial",
    "tienda_pc",
    "tienda_col",
    "almacen",
    "admin",
    "asesor",
)


def _parse_service_account_json(raw: str) -> Dict[str, Any]:
    cleaned = raw.strip()
    try:
        info = json.loads(cleaned)
    except json.JSONDecodeError:
        info = json.loads(cleaned, strict=False)
    if isinstance(info, dict) and isinstance(info.get("private_key"), str):
        info["private_key"] = info["private_key"].replace("\\n", "\n")
    return info


def _norm_upper(text: str) -> str:
    cleaned = " ".join((text or "").strip().split())
    if not cleaned:
        return ""
    decomposed = unicodedata.normalize("NFD", cleaned)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn").upper()


def _clean_email(raw: str) -> str:
    val = " ".join((raw or "").strip().split()).lower()
    if "@" not in val or " " in val:
        return ""
    return val


def _title_case_name(raw: str) -> str:
    cleaned = " ".join((raw or "").strip().split())
    if not cleaned:
        return ""
    return " ".join(part.capitalize() if len(part) > 2 else part.upper() if part.upper() == "AC" else part.capitalize() for part in cleaned.split(" "))


def _resolve_store_from_section(section_text: str) -> Optional[str]:
    up = _norm_upper(section_text)
    if "COLOSIO" in up:
        return "COL"
    if "PUERTO" in up:
        return "PC"
    if "PLAYA" in up:
        return "PLA"
    if "CASA CREATA" in up:
        return "CC"
    return None


def _classify_role_and_store(
    full_name_up: str,
    odoo_role_up: str,
    perm_role_up: str,
    section_store: Optional[str],
) -> Tuple[str, Optional[str]]:
    """Mapeo estricto de roles (D3) a partir de los datos de 'LINCENCIAS ODOO'."""
    # Dirección
    if "PATRICIA GUIZA" in full_name_up or "SANTIAGO TORRES" in full_name_up or perm_role_up == "DIRECCION":
        return "direccion", None

    # Administrador (Implementación + Administración)
    if (
        "KEVIN REYNA" in full_name_up
        or perm_role_up in ("IMPLEMENTACION", "ADMINISTRACION")
    ):
        return "administrador", None

    # Gerente comercial
    if "MARIA VICTORIA GARCIA" in full_name_up or perm_role_up == "GERENTE COMERCIAL":
        return "gerente_comercial", None

    # Compras / Reabasto
    if perm_role_up in ("REABASTO", "COMPRAS"):
        return "compras", None

    # Almacén
    if perm_role_up == "ALMACEN":
        return "almacen", None

    # Gerente de tienda: Lupita Sánchez (Gerente en equipo de ventas Colosio)
    if (
        "LUPITA SANCHEZ" in full_name_up
        or (perm_role_up == "VENTAS" and "GERENTE" in odoo_role_up and section_store is not None)
    ):
        return "gerente_tienda", (section_store or "COL")

    # Ventas / Asesor interiorista de tienda (bloqueado 403 por defecto según D3)
    if perm_role_up in ("VENTAS", "ASESOR INTERIORISTA"):
        return "asesor_ventas", section_store

    # Resto (Atención al cliente, RRHH, Proyectos, Interiorista, Marketing, Web) -> asesor_ventas (403)
    return "asesor_ventas", None


class UsersSheetReadOnlyClient:
    """Cliente 100% SOLO LECTURA para leer la pestaña 'LINCENCIAS ODOO'."""

    def _resolve_sheet_target(
        self,
        spreadsheet_id: Optional[str] = None,
        cell_range: Optional[str] = None,
    ) -> Tuple[str, str, str]:
        env_id = os.getenv("USERS_SHEET_ID", "").strip()
        env_name = os.getenv("USERS_SHEET_NAME", "").strip()
        if (not env_id or not env_name) and ROOT_PROMOCION_ENV is not None and ROOT_PROMOCION_ENV.is_file():
            env_vals = dotenv_values(str(ROOT_PROMOCION_ENV))
            env_id = env_id or (env_vals.get("USERS_SHEET_ID") or "").strip()
            env_name = env_name or (env_vals.get("USERS_SHEET_NAME") or "").strip()
        resolved_id = (spreadsheet_id or env_id or USERS_SPREADSHEET_ID).strip()
        resolved_name = (env_name or USERS_SHEET_NAME).strip()
        resolved_range = cell_range or f"'{resolved_name}'!A1:K500"
        return resolved_id, resolved_name, resolved_range

    def _get_session(self) -> AuthorizedSession:
        sa_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
        sa_path = os.getenv("GOOGLE_SERVICE_ACCOUNT_PATH", "").strip()
        if not (sa_json or sa_path) and ROOT_PROMOCION_ENV is not None and ROOT_PROMOCION_ENV.is_file():
            env_vals = dotenv_values(str(ROOT_PROMOCION_ENV))
            sa_json = sa_json or (env_vals.get("GOOGLE_SERVICE_ACCOUNT_JSON") or "").strip()
            sa_path = sa_path or (env_vals.get("GOOGLE_SERVICE_ACCOUNT_PATH") or "").strip()

        if sa_json:
            creds = service_account.Credentials.from_service_account_info(
                _parse_service_account_json(sa_json),
                scopes=SHEETS_READONLY_SCOPE,
            )
        elif sa_path and os.path.isfile(sa_path):
            creds = service_account.Credentials.from_service_account_file(
                sa_path,
                scopes=SHEETS_READONLY_SCOPE,
            )
        else:
            raise RuntimeError("Faltan credenciales de Google Sheets (solo lectura) para leer usuarios.")

        return AuthorizedSession(creds)

    def fetch_parsed_users(
        self,
        spreadsheet_id: Optional[str] = None,
        cell_range: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Lee y parsea en solo lectura los usuarios reales de 'LINCENCIAS ODOO'."""
        resolved_id, resolved_name, resolved_range = self._resolve_sheet_target(spreadsheet_id, cell_range)
        session = self._get_session()
        encoded_range = quote(resolved_range, safe="")
        url = f"https://sheets.googleapis.com/v4/spreadsheets/{resolved_id}/values/{encoded_range}"
        r_http = session.get(url, timeout=20.0)
        r_http.raise_for_status()
        resp = r_http.json() if r_http.content else {}
        rows = resp.get("values", [])

        current_section_store: Optional[str] = None
        by_primary: Dict[str, Dict[str, Any]] = {}
        ordered_primaries: List[str] = []
        omitted_rows: List[Dict[str, Any]] = []
        deduplicated_rows: List[Dict[str, Any]] = []

        for row_num, r in enumerate(rows, start=1):
            if row_num <= 2:
                continue  # Encabezados
            if not any(str(c).strip() for c in r):
                continue

            col_a = str(r[0]).strip() if len(r) > 0 else ""
            col_c_name = str(r[2]).strip() if len(r) > 2 else ""
            col_d_perm = str(r[3]).strip() if len(r) > 3 else ""
            col_e_curr = str(r[4]).strip() if len(r) > 4 else ""
            col_g_new = str(r[6]).strip() if len(r) > 6 else ""

            # Detectar encabezados de sección (ej. 'EQUIPO DE VENTAS CREATA COLOSIO')
            if col_a and not col_c_name and not col_d_perm and not col_e_curr and not col_g_new:
                sec_store = _resolve_store_from_section(col_a)
                if sec_store:
                    current_section_store = sec_store
                continue

            if not col_c_name:
                continue

            name_up = _norm_upper(col_c_name)
            odoo_role_up = _norm_upper(col_a)
            perm_up = _norm_upper(col_d_perm)

            # Resetear sección de tienda al entrar a departamentos corporativos
            if perm_up in ("ATENCION AL CLIENTE", "ADMINISTRACION", "RECURSO HUMANOS", "ALMACEN", "PROYECTOS", "INTERIORISTA", "MARKETING", "WEB"):
                section_store_for_row = None
            else:
                section_store_for_row = current_section_store

            new_email = _clean_email(col_g_new)
            curr_email = _clean_email(col_e_curr)
            primary_email = new_email or curr_email
            candidate_alt = curr_email if (new_email and curr_email and curr_email != new_email) else ""

            if not primary_email:
                omitted_rows.append(
                    {
                        "row_num": row_num,
                        "name": col_c_name,
                        "sheet_role": col_d_perm,
                        "reason": "Sin correo electrónico en la hoja",
                    }
                )
                continue

            role, store_code = _classify_role_and_store(
                name_up, odoo_role_up, perm_up, section_store_for_row
            )
            full_name = _title_case_name(col_c_name)

            if primary_email in by_primary:
                prev = by_primary[primary_email]
                # Conservar nombre más completo y alt_email si la nueva fila lo trae
                if len(full_name) > len(prev["full_name"]):
                    prev["full_name"] = full_name
                if candidate_alt and not prev["candidate_alt_email"]:
                    prev["candidate_alt_email"] = candidate_alt
                deduplicated_rows.append(
                    {
                        "row_num": row_num,
                        "name": col_c_name,
                        "primary_email": primary_email,
                        "merged_into": prev["full_name"],
                    }
                )
                continue

            by_primary[primary_email] = {
                "row_num": row_num,
                "username": primary_email,
                "email": primary_email,
                "candidate_alt_email": candidate_alt,
                "alt_email": None,
                "full_name": full_name,
                "role": role,
                "store_code": store_code,
                "sheet_role": col_d_perm,
            }
            ordered_primaries.append(primary_email)

        # Segunda pasada: asignar alt_email SOLO si no pertenece como correo principal a otra persona
        # (evita asignar paula.duran@creatamuebles.com como alt_email de Viridiana Castellanos)
        all_primaries = set(by_primary.keys())
        claimed_alts: set[str] = set()
        skipped_alt_emails: List[Dict[str, str]] = []
        users_list: List[Dict[str, Any]] = []

        for prim in ordered_primaries:
            u = by_primary[prim]
            cand = u.pop("candidate_alt_email", "")
            if cand:
                if cand in all_primaries or cand in claimed_alts:
                    skipped_alt_emails.append(
                        {
                            "username": prim,
                            "full_name": u["full_name"],
                            "skipped_alt_email": cand,
                            "reason": "Pertenece a otra persona en la hoja",
                        }
                    )
                else:
                    u["alt_email"] = cand
                    claimed_alts.add(cand)
            users_list.append(u)

        return {
            "source": "google_sheets_readonly",
            "scope": SHEETS_READONLY_SCOPE[0],
            "spreadsheet_id": resolved_id,
            "sheet_name": resolved_name,
            "users": users_list,
            "omitted_rows": omitted_rows,
            "deduplicated_rows": deduplicated_rows,
            "skipped_alt_emails": skipped_alt_emails,
        }


def sync_users_from_sheet(
    db_path: Optional[str | Path] = None,
    *,
    temp_password: Optional[str] = None,
    deactivate_demo_users: bool = True,
    reset_existing_passwords: bool = False,
    triggered_by: str = "sistema",
) -> Dict[str, Any]:
    """Importa en solo lectura los usuarios reales a SQLite con `must_change_password = 1`
    y contraseña temporal aleatoria criptográfica por usuario, desactivando usuarios demo ficticios."""
    path = init_db(db_path)
    client = UsersSheetReadOnlyClient()
    parsed = client.fetch_parsed_users()
    users_data = parsed["users"]
    explicit_temp_pwd = (
        temp_password
        if temp_password is not None
        else (os.getenv("PANEL_MAESTRO_TEST_TEMP_PASSWORD") or None)
    )
    shared_pwd_hash = hash_password(explicit_temp_pwd) if explicit_temp_pwd is not None else None

    conn = get_connection(path)
    try:
        store_by_code = {
            r["code"]: int(r["id"])
            for r in conn.execute("SELECT id, code FROM stores").fetchall()
        }
        now = now_iso()

        def _next_pwd_hash() -> str:
            if shared_pwd_hash is not None:
                return shared_pwd_hash
            return hash_password(secrets.token_urlsafe(12))

        inserted = 0
        updated = 0
        by_role: Dict[str, int] = {}

        for u in users_data:
            store_id = store_by_code.get(u["store_code"]) if u.get("store_code") else None
            by_role[u["role"]] = by_role.get(u["role"], 0) + 1
            # Garantizar alias corporativo de Kevin Reyna (los 3 correos @creatamuebles/@grupoanipa/@grupoanipaa los resuelve security.py)
            alt_email = u["alt_email"]
            if u["username"] == "kevin.reyna@creatamuebles.com" and not alt_email:
                alt_email = "kevin.reyna@grupoanipa.com"

            existing = conn.execute(
                "SELECT id, password_hash, must_change_password FROM users WHERE LOWER(username) = LOWER(?)",
                (u["username"],),
            ).fetchone()
            if existing:
                if reset_existing_passwords or not existing["password_hash"]:
                    conn.execute(
                        """
                        UPDATE users
                        SET full_name = ?, email = ?, alt_email = ?, role = ?,
                            store_id = ?, password_hash = ?, must_change_password = 1, active = 1
                        WHERE id = ?
                        """,
                        (
                            u["full_name"],
                            u["email"],
                            alt_email,
                            u["role"],
                            store_id,
                            _next_pwd_hash(),
                            existing["id"],
                        ),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE users
                        SET full_name = ?, email = ?, alt_email = ?, role = ?,
                            store_id = ?, active = 1
                        WHERE id = ?
                        """,
                        (
                            u["full_name"],
                            u["email"],
                            alt_email,
                            u["role"],
                            store_id,
                            existing["id"],
                        ),
                    )
                updated += 1
            else:
                conn.execute(
                    """
                    INSERT INTO users (
                        username, full_name, email, alt_email, role,
                        store_id, password_hash, must_change_password, active, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, 1, ?)
                    """,
                    (
                        u["username"],
                        u["full_name"],
                        u["email"],
                        alt_email,
                        u["role"],
                        store_id,
                        _next_pwd_hash(),
                        now,
                    ),
                )
                inserted += 1

        deactivated_demo = 0
        if deactivate_demo_users:
            placeholders = ",".join("?" for _ in DEMO_USERNAMES)
            cur = conn.execute(
                f"UPDATE users SET active = 0 WHERE LOWER(username) IN ({placeholders}) AND active = 1",
                tuple(DEMO_USERNAMES),
            )
            deactivated_demo = cur.rowcount

        from db import ensure_santiago_full_permissions

        ensure_santiago_full_permissions(conn)

        record_audit(
            conn,
            user={"id": None, "username": triggered_by, "role": "sistema"},
            entity_type="users_sync",
            field_name="import_lincencias_odoo",
            old_value="",
            new_value=f"{len(users_data)} usuarios reales importados (nuevos={inserted}, actualizados={updated}, demo_desactivados={deactivated_demo})",
            reason="Carga en solo lectura de usuarios reales desde LINCENCIAS ODOO",
        )
        conn.commit()

        return {
            "status": "ok",
            "db_path": str(path),
            "total_imported": len(users_data),
            "inserted": inserted,
            "updated": updated,
            "deactivated_demo_users": deactivated_demo,
            "counts_by_role": by_role,
            "omitted_rows": parsed["omitted_rows"],
            "deduplicated_rows": parsed["deduplicated_rows"],
            "skipped_alt_emails": parsed["skipped_alt_emails"],
            "users": [
                {
                    "username": u["username"],
                    "alt_email": u["alt_email"],
                    "full_name": u["full_name"],
                    "role": u["role"],
                    "store_code": u["store_code"],
                }
                for u in users_data
            ],
        }
    finally:
        conn.close()


if __name__ == "__main__":
    result = sync_users_from_sheet(triggered_by="cli_sync")
    print(json.dumps(result, indent=2, ensure_ascii=False))
