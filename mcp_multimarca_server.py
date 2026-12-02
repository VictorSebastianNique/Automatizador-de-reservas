#!/usr/bin/env python3
"""
Servidor FastMCP Multimarca y Multisede (Multi-Tenant) para Automatización de Restaurantes.

Características principales:
- Aislamiento estricto por `marca_id` y `sede_id`.
- Onboarding de marcas (`registrar_marca_restaurante`) con RUC, colores hexadecimales,
  moneda, % de adelanto, IGV y cuenta bancaria.
- Gestión multisede (`registrar_sede_y_salon`) con dirección, lista de salones,
  `calendar_id` y zona horaria (`America/Lima`).
- Carga masiva de cartas en JSON o CSV (`subir_carta_marca`).
- Flujo transaccional:
  `generar_cotizacion_multimarca` -> `verificar_disponibilidad_multisede`
  -> `registrar_reserva_multimarca` (exige `id_cotizacion` previo)
  -> `emitir_pdf_contrato_multimarca` (PDF con ReportLab usando el branding de la marca).
- Persistencia productiva opcional con PostgreSQL (`DATABASE_URL`), Google Sheets API v4
  (`GOOGLE_SHEET_ID`) y Google Calendar API v3 (`GOOGLE_APPLICATION_CREDENTIALS`),
  manteniendo fallback automático a almacenamiento local JSON para desarrollo.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import uuid
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

try:
    from mcp.server.fastmcp import FastMCP
except ImportError:
    class FastMCP:  # type: ignore[no-redef]
        def __init__(self, name: str) -> None:
            self.name = name

        def tool(self):
            def decorator(fn):
                return fn
            return decorator

        def run(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("Instale 'mcp' (pip install mcp) para ejecutar el servidor.")

logger = logging.getLogger("mcp_multimarca_server")

mcp = FastMCP("RestauranteMultimarcaMultisedeMCP")

STORE_PATH = Path(os.getenv("MULTIMARCA_STORE_PATH", "./multimarca_store.json"))
PDF_OUTPUT_DIR = Path(os.getenv("PDF_OUTPUT_DIR", "./contratos_multimarca_pdf"))
PDF_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)


# ==============================================================================
# UTILIDADES DE NORMALIZACIÓN Y ZONA HORARIA
# ==============================================================================
def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", value.strip().lower()).strip("-")
    if not slug:
        raise ValueError(f"Identificador inválido: '{value}'")
    return slug


def _get_tz(zona_horaria: str = "America/Lima") -> tzinfo:
    try:
        return ZoneInfo(zona_horaria)
    except (ZoneInfoNotFoundError, Exception):
        if zona_horaria in {"America/Lima", "America/Bogota", "America/Guayaquil"}:
            return timezone(timedelta(hours=-5))
        return timezone.utc


def _empty_store() -> Dict[str, Any]:
    return {
        "marcas": {},
        "sedes": {},
        "cartas": {},
        "cotizaciones": {},
        "reservas": [],
    }


# ==============================================================================
# ADAPTADORES DE PERSISTENCIA (POSTGRESQL / GOOGLE SHEETS v4 / JSON LOCAL)
# Y GOOGLE CALENDAR API v3
# ==============================================================================
def _has_google_credentials() -> bool:
    creds_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    return bool(creds_path and Path(creds_path).is_file())


def _postgres_load() -> Optional[Dict[str, Any]]:
    db_url = os.getenv("DATABASE_URL", "").strip()
    if not db_url:
        return None
    try:
        import psycopg

        with psycopg.connect(db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS multimarca_store_snapshot (
                        store_key TEXT PRIMARY KEY,
                        payload JSONB NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
                cur.execute(
                    "SELECT payload FROM multimarca_store_snapshot WHERE store_key = %s",
                    ("primary",),
                )
                row = cur.fetchone()
                conn.commit()
                if row and isinstance(row[0], dict):
                    return row[0]
                return _empty_store()
    except Exception as exc:
        logger.warning("Fallback desde PostgreSQL a almacenamiento local: %s", exc)
        return None


def _postgres_save(data: Dict[str, Any]) -> bool:
    db_url = os.getenv("DATABASE_URL", "").strip()
    if not db_url:
        return False
    try:
        import psycopg

        with psycopg.connect(db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS multimarca_store_snapshot (
                        store_key TEXT PRIMARY KEY,
                        payload JSONB NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
                cur.execute(
                    """
                    INSERT INTO multimarca_store_snapshot (store_key, payload, updated_at)
                    VALUES (%s, %s::jsonb, NOW())
                    ON CONFLICT (store_key)
                    DO UPDATE SET payload = EXCLUDED.payload, updated_at = NOW()
                    """,
                    ("primary", json.dumps(data, ensure_ascii=False)),
                )
                conn.commit()
        return True
    except Exception as exc:
        logger.warning("No se pudo persistir en PostgreSQL (fallback local activo): %s", exc)
        return False


def _google_sheets_sync(data: Dict[str, Any]) -> bool:
    sheet_id = os.getenv("GOOGLE_SHEET_ID", "").strip()
    if not sheet_id or not _has_google_credentials():
        return False
    try:
        import gspread
        from google.oauth2.service_account import Credentials

        scopes = [
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive",
        ]
        creds = Credentials.from_service_account_file(
            os.environ["GOOGLE_APPLICATION_CREDENTIALS"], scopes=scopes
        )
        client = gspread.authorize(creds)
        sh = client.open_by_key(sheet_id)

        def _upsert_sheet(title: str, headers: List[str], rows: List[List[Any]]) -> None:
            try:
                ws = sh.worksheet(title)
            except gspread.WorksheetNotFound:
                ws = sh.add_worksheet(title=title, rows=max(100, len(rows) + 10), cols=len(headers))
            ws.clear()
            ws.update([headers] + rows)

        _upsert_sheet(
            "marcas",
            [
                "marca_id",
                "nombre_comercial",
                "ruc",
                "color_primario",
                "color_acento",
                "porcentaje_adelanto_default",
                "igv_porcentaje",
                "moneda",
                "cuenta_bancaria_default",
                "telefono_central",
            ],
            [
                [
                    m["marca_id"],
                    m["nombre_comercial"],
                    m["ruc"],
                    m["color_primario"],
                    m["color_acento"],
                    m["porcentaje_adelanto_default"],
                    m["igv_porcentaje"],
                    m["moneda"],
                    m["cuenta_bancaria_default"],
                    m.get("telefono_central", ""),
                ]
                for m in data["marcas"].values()
            ],
        )

        sede_rows = []
        for mid, sedes_map in data["sedes"].items():
            for s in sedes_map.values():
                sede_rows.append(
                    [
                        mid,
                        s["sede_id"],
                        s["nombre_sede"],
                        s["direccion"],
                        ", ".join(s["salones"]),
                        s.get("calendar_id", "primary"),
                        s.get("zona_horaria", "America/Lima"),
                    ]
                )
        _upsert_sheet(
            "sedes",
            ["marca_id", "sede_id", "nombre_sede", "direccion", "salones", "calendar_id", "zona_horaria"],
            sede_rows,
        )

        carta_rows = []
        for mid, platos in data["cartas"].items():
            for p in platos:
                carta_rows.append(
                    [
                        mid,
                        p["codigo_plato"],
                        p["nombre_plato"],
                        p["categoria"],
                        p["precio_unitario"],
                        p.get("descripcion", ""),
                        str(p.get("disponible", True)),
                    ]
                )
        _upsert_sheet(
            "cartas",
            ["marca_id", "codigo_plato", "nombre_plato", "categoria", "precio_unitario", "descripcion", "disponible"],
            carta_rows,
        )

        _upsert_sheet(
            "cotizaciones",
            [
                "id_cotizacion",
                "marca_id",
                "sede_id",
                "nombre_cliente",
                "documento_identidad",
                "cantidad_comensales",
                "total_cotizacion",
                "monto_adelanto",
                "estado",
            ],
            [
                [
                    c["id_cotizacion"],
                    c["marca_id"],
                    c["sede_id"],
                    c["nombre_cliente"],
                    c["documento_identidad"],
                    c["cantidad_comensales"],
                    c["total_cotizacion"],
                    c["monto_adelanto"],
                    c["estado"],
                ]
                for c in data["cotizaciones"].values()
            ],
        )

        _upsert_sheet(
            "reservas",
            [
                "calendar_event_id",
                "marca_id",
                "sede_id",
                "salon",
                "dia_reserva",
                "hora_inicio",
                "hora_fin",
                "id_cotizacion",
            ],
            [
                [
                    r["calendar_event_id"],
                    r["marca_id"],
                    r["sede_id"],
                    r["salon"],
                    r["dia_reserva"],
                    r["hora_inicio"],
                    r["hora_fin"],
                    r["id_cotizacion"],
                ]
                for r in data["reservas"]
            ],
        )
        return True
    except Exception as exc:
        logger.warning("No se pudo sincronizar con Google Sheets v4 (fallback local activo): %s", exc)
        return False


def _get_google_calendar_service():
    if not _has_google_credentials():
        return None
    try:
        from google.oauth2.service_account import Credentials
        from googleapiclient.discovery import build

        scopes = ["https://www.googleapis.com/auth/calendar"]
        creds = Credentials.from_service_account_file(
            os.environ["GOOGLE_APPLICATION_CREDENTIALS"], scopes=scopes
        )
        return build("calendar", "v3", credentials=creds, cache_discovery=False)
    except Exception as exc:
        logger.warning("Google Calendar API v3 no disponible (usando agenda local): %s", exc)
        return None


def _gcal_check_conflicts(
    calendar_id: str,
    marca_id: str,
    sede_id: str,
    salon: str,
    req_start: datetime,
    req_end: datetime,
) -> List[Dict[str, Any]]:
    service = _get_google_calendar_service()
    if service is None:
        return []
    try:
        resp = (
            service.events()
            .list(
                calendarId=calendar_id,
                timeMin=req_start.isoformat(),
                timeMax=req_end.isoformat(),
                singleEvents=True,
                orderBy="startTime",
            )
            .execute()
        )
        conflicts: List[Dict[str, Any]] = []
        for item in resp.get("items", []):
            priv = item.get("extendedProperties", {}).get("private", {})
            if priv.get("marca_id") == marca_id and priv.get("sede_id") == sede_id and priv.get("salon") == salon:
                conflicts.append(
                    {
                        "source": "google_calendar",
                        "calendar_event_id": item.get("id"),
                        "summary": item.get("summary", ""),
                        "start": item.get("start"),
                        "end": item.get("end"),
                    }
                )
        return conflicts
    except Exception as exc:
        logger.warning("Error consultando Google Calendar v3 (%s): %s", calendar_id, exc)
        return []


def _gcal_create_event(
    calendar_id: str,
    marca: Dict[str, Any],
    sede: Dict[str, Any],
    cot: Dict[str, Any],
    salon: str,
    req_start: datetime,
    req_end: datetime,
) -> Optional[str]:
    service = _get_google_calendar_service()
    if service is None:
        return None
    try:
        tz_name = sede.get("zona_horaria", "America/Lima")
        body = {
            "summary": f"[{marca['nombre_comercial']}] {salon} — {cot['nombre_cliente']} ({cot['cantidad_comensales']} pax)",
            "location": f"{sede['nombre_sede']} - {sede['direccion']}",
            "description": (
                f"Cotización: {cot['id_cotizacion']}\n"
                f"Marca: {marca['nombre_comercial']} (RUC {marca['ruc']})\n"
                f"Cliente: {cot['nombre_cliente']} ({cot['documento_identidad']})\n"
                f"Teléfono: {cot['telefono_contacto']}\n"
                f"Total: {cot['moneda']} {cot['total_cotizacion']:.2f} | Adelanto: {cot['monto_adelanto']:.2f}"
            ),
            "start": {"dateTime": req_start.isoformat(), "timeZone": tz_name},
            "end": {"dateTime": req_end.isoformat(), "timeZone": tz_name},
            "extendedProperties": {
                "private": {
                    "marca_id": marca["marca_id"],
                    "sede_id": sede["sede_id"],
                    "salon": salon,
                    "id_cotizacion": cot["id_cotizacion"],
                }
            },
        }
        created = service.events().insert(calendarId=calendar_id, body=body).execute()
        return created.get("id")
    except Exception as exc:
        logger.warning("Error creando evento en Google Calendar v3 (%s): %s", calendar_id, exc)
        return None


def _load_store() -> Dict[str, Any]:
    pg_data = _postgres_load()
    if pg_data is not None:
        return pg_data

    if STORE_PATH.exists():
        return json.loads(STORE_PATH.read_text(encoding="utf-8"))
    data = _empty_store()
    STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STORE_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return data


def _save_store(data: Dict[str, Any]) -> None:
    STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STORE_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    _postgres_save(data)
    _google_sheets_sync(data)


def obtener_estado_persistencia() -> Dict[str, Any]:
    """Reporta qué backends de persistencia y calendario están activos."""
    return {
        "json_local_path": str(STORE_PATH.resolve()),
        "postgresql_enabled": bool(os.getenv("DATABASE_URL", "").strip()),
        "google_sheets_enabled": bool(os.getenv("GOOGLE_SHEET_ID", "").strip() and _has_google_credentials()),
        "google_calendar_enabled": _has_google_credentials(),
        "pdf_output_dir": str(PDF_OUTPUT_DIR.resolve()),
    }


def _validar_marca(store: Dict[str, Any], marca_id: str) -> Dict[str, Any]:
    marca_slug = _slugify(marca_id)
    marca = store["marcas"].get(marca_slug)
    if not marca:
        raise ValueError(
            f"La marca '{marca_id}' no está registrada. Regístrela primero con `registrar_marca_restaurante`."
        )
    return marca


# ==============================================================================
# 1. ONBOARDING MULTIMARCA Y MULTISEDE
# ==============================================================================
@mcp.tool()
def registrar_marca_restaurante(
    marca_id: str,
    nombre_comercial: str,
    ruc: str,
    color_primario: str = "#7A0C0C",
    color_acento: str = "#B45309",
    porcentaje_adelanto_default: float = 0.50,
    igv_porcentaje: float = 0.18,
    moneda: str = "PEN (S/)",
    cuenta_bancaria_default: str = "Por configurar",
    telefono_central: str = "",
) -> Dict[str, Any]:
    """Registra o actualiza una marca gastronómica en la plataforma SaaS multimarca."""
    store = _load_store()
    marca_slug = _slugify(marca_id)
    store["marcas"][marca_slug] = {
        "marca_id": marca_slug,
        "nombre_comercial": nombre_comercial.strip(),
        "ruc": ruc.strip(),
        "color_primario": color_primario.strip(),
        "color_acento": color_acento.strip(),
        "porcentaje_adelanto_default": float(porcentaje_adelanto_default),
        "igv_porcentaje": float(igv_porcentaje),
        "moneda": moneda.strip(),
        "cuenta_bancaria_default": cuenta_bancaria_default.strip(),
        "telefono_central": telefono_central.strip(),
        "creado_en": datetime.now().isoformat(),
    }
    store["sedes"].setdefault(marca_slug, {})
    store["cartas"].setdefault(marca_slug, [])
    _save_store(store)
    return {
        "status": "ok",
        "mensaje": f"Marca '{nombre_comercial.strip()}' registrada.",
        "marca": store["marcas"][marca_slug],
    }


@mcp.tool()
def registrar_sede_y_salon(
    marca_id: str,
    sede_id: str,
    nombre_sede: str,
    direccion: str,
    salones: List[str],
    calendar_id: str = "primary",
    zona_horaria: str = "America/Lima",
) -> Dict[str, Any]:
    """Agrega una sede física y sus salones disponibles a una marca existente."""
    store = _load_store()
    marca_slug = _validar_marca(store, marca_id)["marca_id"]
    sede_slug = _slugify(sede_id)
    salones_limpios = [s.strip() for s in salones if s and s.strip()]
    if not salones_limpios:
        raise ValueError("Debe registrar al menos un salón para la sede.")
    store["sedes"].setdefault(marca_slug, {})[sede_slug] = {
        "sede_id": sede_slug,
        "marca_id": marca_slug,
        "nombre_sede": nombre_sede.strip(),
        "direccion": direccion.strip(),
        "salones": salones_limpios,
        "calendar_id": calendar_id.strip() or os.getenv("GOOGLE_CALENDAR_ID", "primary"),
        "zona_horaria": zona_horaria.strip() or "America/Lima",
    }
    _save_store(store)
    return {"status": "ok", "sede": store["sedes"][marca_slug][sede_slug]}


def _parse_csv_platos(carta_csv: str) -> List[Dict[str, Any]]:
    raw = carta_csv.strip()
    if not raw:
        return []

    first_line = raw.splitlines()[0].lower()
    has_header = any(
        token in first_line
        for token in ("codigo_plato", "nombre_plato", "precio_unitario", "codigo", "precio")
    )

    items: List[Dict[str, Any]] = []
    if has_header:
        reader = csv.DictReader(io.StringIO(raw))
        for row in reader:
            norm = {k.strip().lower(): (v.strip() if isinstance(v, str) else v) for k, v in row.items() if k}
            cod = norm.get("codigo_plato") or norm.get("codigo")
            nom = norm.get("nombre_plato") or norm.get("nombre")
            precio = norm.get("precio_unitario") or norm.get("precio")
            if not cod or not nom or precio in (None, ""):
                continue
            items.append(
                {
                    "codigo_plato": str(cod).strip().upper(),
                    "nombre_plato": str(nom).strip(),
                    "categoria": str(norm.get("categoria") or "General").strip(),
                    "precio_unitario": round(float(precio), 2),
                    "descripcion": str(norm.get("descripcion") or "").strip(),
                    "disponible": str(norm.get("disponible", "true")).strip().lower()
                    in {"true", "1", "si", "sí", "yes"},
                }
            )
    else:
        reader_rows = csv.reader(io.StringIO(raw))
        for parts in reader_rows:
            if len(parts) < 4:
                continue
            items.append(
                {
                    "codigo_plato": parts[0].strip().upper(),
                    "nombre_plato": parts[1].strip(),
                    "categoria": parts[2].strip() or "General",
                    "precio_unitario": round(float(parts[3].strip()), 2),
                    "descripcion": parts[4].strip() if len(parts) > 4 else "",
                    "disponible": (
                        parts[5].strip().lower() in {"true", "1", "si", "sí", "yes"}
                        if len(parts) > 5
                        else True
                    ),
                }
            )
    return items


@mcp.tool()
def subir_carta_marca(
    marca_id: str,
    platos_json: Optional[List[Dict[str, Any]]] = None,
    carta_csv: Optional[str] = None,
    reemplazar_carta: bool = False,
) -> Dict[str, Any]:
    """
    Permite a cualquier marca subir su carta completa en lote (vía JSON o texto CSV).
    Columnas CSV esperadas: codigo_plato,nombre_plato,categoria,precio_unitario,descripcion,disponible
    """
    store = _load_store()
    marca_slug = _validar_marca(store, marca_id)["marca_id"]

    items_nuevos: List[Dict[str, Any]] = []
    if carta_csv:
        items_nuevos.extend(_parse_csv_platos(carta_csv))
    if platos_json:
        for p in platos_json:
            cod = p.get("codigo_plato") or p.get("codigo")
            nom = p.get("nombre_plato") or p.get("nombre")
            precio = p.get("precio_unitario") if "precio_unitario" in p else p.get("precio")
            if not cod or not nom or precio is None:
                continue
            items_nuevos.append(
                {
                    "codigo_plato": str(cod).strip().upper(),
                    "nombre_plato": str(nom).strip(),
                    "categoria": str(p.get("categoria", "General")).strip(),
                    "precio_unitario": round(float(precio), 2),
                    "descripcion": str(p.get("descripcion", "")).strip(),
                    "disponible": bool(p.get("disponible", True)),
                }
            )

    carta_actual = [] if reemplazar_carta else list(store["cartas"].get(marca_slug, []))
    por_codigo = {item["codigo_plato"]: item for item in carta_actual}
    for item in items_nuevos:
        por_codigo[item["codigo_plato"]] = item

    store["cartas"][marca_slug] = list(por_codigo.values())
    _save_store(store)
    return {
        "status": "ok",
        "marca_id": marca_slug,
        "platos_cargados": len(items_nuevos),
        "total_en_carta": len(store["cartas"][marca_slug]),
    }


@mcp.tool()
def listar_marcas_y_sedes() -> Dict[str, Any]:
    """Lista todas las marcas activas en la plataforma junto con sus sedes y conteo de platos."""
    store = _load_store()
    resumen = []
    for mid, mdata in store["marcas"].items():
        resumen.append(
            {
                **mdata,
                "sedes": list(store["sedes"].get(mid, {}).values()),
                "total_platos": len(store["cartas"].get(mid, [])),
            }
        )
    return {"status": "ok", "marcas": resumen}


@mcp.tool()
def listar_carta_marca(marca_id: str, categoria: Optional[str] = None) -> Dict[str, Any]:
    """Devuelve únicamente los platos activos pertenecientes a `marca_id`."""
    store = _load_store()
    marca_slug = _validar_marca(store, marca_id)["marca_id"]
    platos = [p for p in store["cartas"].get(marca_slug, []) if p.get("disponible", True)]
    if categoria:
        platos = [p for p in platos if p["categoria"].lower() == categoria.strip().lower()]
    return {"status": "ok", "marca_id": marca_slug, "platos": platos}


def listar_cotizaciones_marca(marca_id: str) -> Dict[str, Any]:
    """Retorna todas las cotizaciones aisladas para `marca_id`."""
    store = _load_store()
    marca_slug = _validar_marca(store, marca_id)["marca_id"]
    cots = [c for c in store["cotizaciones"].values() if c["marca_id"] == marca_slug]
    return {"status": "ok", "marca_id": marca_slug, "cotizaciones": cots}


def listar_reservas_marca(marca_id: str, sede_id: Optional[str] = None) -> Dict[str, Any]:
    """Retorna todas las reservas aisladas para `marca_id` (y opcionalmente `sede_id`)."""
    store = _load_store()
    marca_slug = _validar_marca(store, marca_id)["marca_id"]
    sede_slug = _slugify(sede_id) if sede_id else None
    reservas = [
        r
        for r in store["reservas"]
        if r["marca_id"] == marca_slug and (sede_slug is None or r["sede_id"] == sede_slug)
    ]
    return {"status": "ok", "marca_id": marca_slug, "reservas": reservas}


# ==============================================================================
# 2. COTIZACIÓN, DISPONIBILIDAD MULTISEDE, RESERVA Y CONTRATO PDF POR MARCA
# ==============================================================================
@mcp.tool()
def generar_cotizacion_multimarca(
    marca_id: str,
    sede_id: str,
    nombre_cliente: str,
    documento_identidad: str,
    telefono_contacto: str,
    cantidad_comensales: int,
    items_solicitados: List[Dict[str, Any]],
    notas_especiales: str = "",
) -> Dict[str, Any]:
    """Genera una cotización personalizada usando la carta y reglas fiscales de la marca indicada."""
    store = _load_store()
    marca = _validar_marca(store, marca_id)
    marca_slug = marca["marca_id"]
    sede_slug = _slugify(sede_id)
    sede = store["sedes"].get(marca_slug, {}).get(sede_slug)
    if not sede:
        return {"status": "error", "mensaje": f"La sede '{sede_id}' no existe para la marca '{marca_slug}'."}

    carta_idx = {p["codigo_plato"]: p for p in store["cartas"].get(marca_slug, []) if p.get("disponible", True)}
    if not carta_idx:
        return {"status": "error", "mensaje": f"La marca '{marca_slug}' aún no tiene platos en su carta."}

    if not items_solicitados:
        return {"status": "error", "mensaje": "Debe especificar al menos un plato en `items_solicitados`."}

    detalle = []
    total_con_igv = 0.0
    for req in items_solicitados:
        cod = str(req["codigo_plato"]).strip().upper()
        cant = int(req["cantidad"])
        if cant <= 0:
            return {"status": "error", "mensaje": f"La cantidad para '{cod}' debe ser mayor a cero."}
        if cod not in carta_idx:
            return {"status": "error", "mensaje": f"El código '{cod}' no existe en la carta de '{marca_slug}'."}
        plato = carta_idx[cod]
        importe = round(plato["precio_unitario"] * cant, 2)
        total_con_igv += importe
        detalle.append(
            {
                "codigo_plato": cod,
                "nombre_plato": plato["nombre_plato"],
                "cantidad": cant,
                "precio_unitario": plato["precio_unitario"],
                "importe": importe,
            }
        )

    total_con_igv = round(total_con_igv, 2)
    igv_rate = float(marca.get("igv_porcentaje", 0.18))
    subtotal_sin_igv = round(total_con_igv / (1.0 + igv_rate), 2)
    igv_monto = round(total_con_igv - subtotal_sin_igv, 2)
    pct_adelanto = float(marca.get("porcentaje_adelanto_default", 0.50))
    adelanto = round(total_con_igv * pct_adelanto, 2)
    saldo = round(total_con_igv - adelanto, 2)

    id_cot = f"COT-{marca_slug[:4].upper()}-{datetime.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:5].upper()}"
    cot_obj = {
        "id_cotizacion": id_cot,
        "marca_id": marca_slug,
        "marca_nombre": marca["nombre_comercial"],
        "sede_id": sede_slug,
        "sede_nombre": sede["nombre_sede"],
        "sede_direccion": sede["direccion"],
        "nombre_cliente": nombre_cliente.strip(),
        "documento_identidad": documento_identidad.strip(),
        "telefono_contacto": telefono_contacto.strip(),
        "cantidad_comensales": int(cantidad_comensales),
        "detalle_items": detalle,
        "moneda": marca["moneda"],
        "igv_porcentaje": igv_rate,
        "subtotal_sin_igv": subtotal_sin_igv,
        "igv_monto": igv_monto,
        "total_cotizacion": total_con_igv,
        "porcentaje_adelanto": pct_adelanto,
        "monto_adelanto": adelanto,
        "saldo_pendiente": saldo,
        "notas_especiales": notas_especiales.strip(),
        "estado": "COTIZADO",
        "creado_en": datetime.now().isoformat(),
    }
    store["cotizaciones"][id_cot] = cot_obj
    _save_store(store)
    return {"status": "ok", "cotizacion": cot_obj}


@mcp.tool()
def verificar_disponibilidad_multisede(
    marca_id: str,
    sede_id: str,
    salon: str,
    dia_reserva: str,
    hora_inicio: str,
    hora_fin: str,
) -> Dict[str, Any]:
    """Verifica disponibilidad de salón sin cruzar agendas entre distintas marcas o sedes."""
    store = _load_store()
    marca_slug = _validar_marca(store, marca_id)["marca_id"]
    sede_slug = _slugify(sede_id)
    sede = store["sedes"].get(marca_slug, {}).get(sede_slug)
    if not sede:
        return {"status": "error", "disponible": False, "mensaje": f"Sede '{sede_id}' no encontrada en '{marca_slug}'."}
    if salon not in sede["salones"]:
        return {
            "status": "error",
            "disponible": False,
            "mensaje": f"Salón '{salon}' no pertenece a '{sede['nombre_sede']}'. Opciones: {sede['salones']}",
        }

    tz = _get_tz(sede.get("zona_horaria", "America/Lima"))
    try:
        req_start = datetime.strptime(f"{dia_reserva} {hora_inicio}", "%Y-%m-%d %H:%M").replace(tzinfo=tz)
        req_end = datetime.strptime(f"{dia_reserva} {hora_fin}", "%Y-%m-%d %H:%M").replace(tzinfo=tz)
    except ValueError as exc:
        return {"status": "error", "disponible": False, "mensaje": f"Formato de fecha/hora inválido: {exc}"}

    if req_end <= req_start:
        return {
            "status": "error",
            "disponible": False,
            "mensaje": "La hora de fin debe ser posterior a la hora de inicio.",
        }

    conflictos = []
    for ev in store["reservas"]:
        if (
            ev["marca_id"] == marca_slug
            and ev["sede_id"] == sede_slug
            and ev["salon"] == salon
            and ev["dia_reserva"] == dia_reserva
        ):
            ev_s = datetime.fromisoformat(ev["inicio_iso"])
            ev_e = datetime.fromisoformat(ev["fin_iso"])
            if req_start < ev_e and req_end > ev_s:
                conflictos.append(ev)

    gcal_conflicts = _gcal_check_conflicts(
        calendar_id=sede.get("calendar_id", "primary"),
        marca_id=marca_slug,
        sede_id=sede_slug,
        salon=salon,
        req_start=req_start,
        req_end=req_end,
    )
    conflictos.extend(gcal_conflicts)

    return {
        "status": "ok",
        "disponible": len(conflictos) == 0,
        "marca_id": marca_slug,
        "sede_id": sede_slug,
        "salon": salon,
        "zona_horaria": sede.get("zona_horaria", "America/Lima"),
        "conflictos": conflictos,
    }


@mcp.tool()
def registrar_reserva_multimarca(
    marca_id: str,
    id_cotizacion: str,
    sede_id: str,
    salon: str,
    dia_reserva: str,
    hora_inicio: str,
    hora_fin: str,
) -> Dict[str, Any]:
    """Registra la reserva en la agenda de la sede seleccionada exigiendo una cotización previa."""
    store = _load_store()
    marca = _validar_marca(store, marca_id)
    marca_slug = marca["marca_id"]
    sede_slug = _slugify(sede_id)

    cot = store["cotizaciones"].get(id_cotizacion)
    if not cot or cot["marca_id"] != marca_slug:
        return {
            "status": "error",
            "mensaje": f"Cotización '{id_cotizacion}' inválida para la marca '{marca_slug}'.",
        }

    disp = verificar_disponibilidad_multisede(marca_slug, sede_slug, salon, dia_reserva, hora_inicio, hora_fin)
    if not disp.get("disponible"):
        return {"status": "error", "mensaje": disp.get("mensaje", "Horario ocupado en esa sede y salón.")}

    sede = store["sedes"][marca_slug][sede_slug]
    tz = _get_tz(sede.get("zona_horaria", "America/Lima"))
    req_start = datetime.strptime(f"{dia_reserva} {hora_inicio}", "%Y-%m-%d %H:%M").replace(tzinfo=tz)
    req_end = datetime.strptime(f"{dia_reserva} {hora_fin}", "%Y-%m-%d %H:%M").replace(tzinfo=tz)

    gcal_event_id = _gcal_create_event(
        calendar_id=sede.get("calendar_id", "primary"),
        marca=marca,
        sede=sede,
        cot=cot,
        salon=salon,
        req_start=req_start,
        req_end=req_end,
    )
    cal_id = gcal_event_id or f"CAL-{marca_slug[:4].upper()}-{sede_slug[:4].upper()}-{uuid.uuid4().hex[:6].upper()}"

    reserva = {
        "calendar_event_id": cal_id,
        "google_calendar_synced": gcal_event_id is not None,
        "calendar_id": sede.get("calendar_id", "primary"),
        "marca_id": marca_slug,
        "sede_id": sede_slug,
        "sede_nombre": sede["nombre_sede"],
        "sede_direccion": sede["direccion"],
        "salon": salon,
        "dia_reserva": dia_reserva,
        "hora_inicio": hora_inicio,
        "hora_fin": hora_fin,
        "inicio_iso": req_start.isoformat(),
        "fin_iso": req_end.isoformat(),
        "id_cotizacion": id_cotizacion,
        "nombre_cliente": cot["nombre_cliente"],
        "cantidad_comensales": cot["cantidad_comensales"],
    }
    store["reservas"].append(reserva)
    cot["estado"] = "RESERVADO"
    cot["reserva"] = reserva
    _save_store(store)
    return {"status": "ok", "reserva": reserva}


@mcp.tool()
def emitir_pdf_contrato_multimarca(
    marca_id: str,
    id_cotizacion: str,
    plazo_horas_adelanto: int = 24,
) -> Dict[str, Any]:
    """Genera un PDF de cotización y contrato con los colores, RUC, sede y cuenta bancaria de la marca."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    store = _load_store()
    marca = _validar_marca(store, marca_id)
    marca_slug = marca["marca_id"]
    cot = store["cotizaciones"].get(id_cotizacion)
    if not cot or cot["marca_id"] != marca_slug:
        return {"status": "error", "mensaje": f"Cotización '{id_cotizacion}' no encontrada para '{marca_slug}'."}
    if "reserva" not in cot:
        return {"status": "error", "mensaje": "Debe registrar la reserva de salón antes de emitir el contrato PDF."}

    PDF_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    pdf_path = PDF_OUTPUT_DIR / f"Contrato_{marca_slug}_{id_cotizacion}.pdf"
    doc = SimpleDocTemplate(
        str(pdf_path),
        pagesize=A4,
        rightMargin=36,
        leftMargin=36,
        topMargin=32,
        bottomMargin=32,
        title=f"Contrato {marca['nombre_comercial']} - {id_cotizacion}",
        author=marca["nombre_comercial"],
    )
    styles = getSampleStyleSheet()
    primary_hex = marca.get("color_primario", "#7A0C0C")
    accent_hex = marca.get("color_acento", "#B45309")
    primary_col = colors.HexColor(primary_hex)
    accent_col = colors.HexColor(accent_hex)

    banner_title = ParagraphStyle(
        "BannerTitle",
        parent=styles["Heading1"],
        textColor=colors.white,
        fontSize=15,
        leading=19,
        spaceAfter=2,
    )
    banner_sub = ParagraphStyle(
        "BannerSub",
        parent=styles["Normal"],
        textColor=colors.HexColor("#F3F4F6"),
        fontSize=9,
        leading=12,
    )
    section_style = ParagraphStyle(
        "SectionTitle",
        parent=styles["Heading2"],
        textColor=primary_col,
        fontSize=11,
        spaceBefore=10,
        spaceAfter=6,
    )
    body_style = ParagraphStyle(
        "BodyCompact",
        parent=styles["Normal"],
        fontSize=9.5,
        leading=13.5,
        textColor=colors.HexColor("#1F2937"),
    )

    res = cot["reserva"]
    header_table = Table(
        [
            [
                Paragraph(f"{marca['nombre_comercial']} — CONTRATO DE RESERVACIÓN", banner_title),
            ],
            [
                Paragraph(
                    f"RUC: {marca['ruc']} &bull; Sede: {res['sede_nombre']} ({res.get('sede_direccion', '')})"
                    + (f" &bull; Tel: {marca['telefono_central']}" if marca.get("telefono_central") else ""),
                    banner_sub,
                ),
            ],
        ],
        colWidths=[523],
    )
    header_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), primary_col),
                ("LEFTPADDING", (0, 0), (-1, -1), 14),
                ("RIGHTPADDING", (0, 0), (-1, -1), 14),
                ("TOPPADDING", (0, 0), (0, 0), 12),
                ("BOTTOMPADDING", (0, 1), (0, 1), 10),
            ]
        )
    )

    meta_table = Table(
        [
            [
                Paragraph(f"<b>ID Cotización:</b> {id_cotizacion}", body_style),
                Paragraph(f"<b>Agenda ID:</b> {res['calendar_event_id']}", body_style),
            ],
            [
                Paragraph(f"<b>Cliente:</b> {cot['nombre_cliente']} ({cot['documento_identidad']})", body_style),
                Paragraph(f"<b>Teléfono:</b> {cot['telefono_contacto']}", body_style),
            ],
            [
                Paragraph(f"<b>Salón:</b> {res['salon']}", body_style),
                Paragraph(
                    f"<b>Fecha y Horario:</b> {res['dia_reserva']} ({res['hora_inicio']} - {res['hora_fin']} hrs)",
                    body_style,
                ),
            ],
            [
                Paragraph(f"<b>Comensales:</b> {cot['cantidad_comensales']} personas", body_style),
                Paragraph(f"<b>Moneda:</b> {cot['moneda']}", body_style),
            ],
        ],
        colWidths=[265, 258],
    )
    meta_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
                ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#CBD5E1")),
                ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#E2E8F0")),
                ("PADDING", (0, 0), (-1, -1), 7),
            ]
        )
    )

    story = [
        header_table,
        HRFlowable(width="100%", thickness=2.5, color=accent_col, spaceBefore=0, spaceAfter=12),
        meta_table,
        Spacer(1, 12),
        Paragraph("1. Detalle del Servicio Gastronómico", section_style),
    ]

    filas = [["Código", "Descripción del Ítem", "Cant.", "P. Unit.", "Importe"]]
    for it in cot["detalle_items"]:
        filas.append(
            [
                it["codigo_plato"],
                it["nombre_plato"],
                str(it["cantidad"]),
                f"{it['precio_unitario']:.2f}",
                f"{it['importe']:.2f}",
            ]
        )
    tabla = Table(filas, colWidths=[68, 255, 45, 75, 80])
    tabla.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), primary_col),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#D1D5DB")),
                ("ALIGN", (2, 1), (-1, -1), "RIGHT"),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("PADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    story.append(tabla)
    story.append(Spacer(1, 12))

    igv_pct_label = int(round(float(cot.get("igv_porcentaje", marca.get("igv_porcentaje", 0.18))) * 100))
    adelanto_pct_label = int(round(float(cot["porcentaje_adelanto"]) * 100))
    resumen_financiero = Table(
        [
            ["Subtotal (sin IGV)", f"{cot['moneda']} {cot['subtotal_sin_igv']:.2f}"],
            [f"IGV ({igv_pct_label}%)", f"{cot['moneda']} {cot['igv_monto']:.2f}"],
            ["TOTAL COTIZACIÓN", f"{cot['moneda']} {cot['total_cotizacion']:.2f}"],
            [f"Adelanto requerido ({adelanto_pct_label}%)", f"{cot['moneda']} {cot['monto_adelanto']:.2f}"],
            [f"Saldo pendiente ({plazo_horas_adelanto}h antes del evento)", f"{cot['moneda']} {cot['saldo_pendiente']:.2f}"],
        ],
        colWidths=[343, 180],
    )
    resumen_financiero.setStyle(
        TableStyle(
            [
                ("ALIGN", (1, 0), (1, -1), "RIGHT"),
                ("FONTNAME", (0, 2), (-1, 2), "Helvetica-Bold"),
                ("BACKGROUND", (0, 2), (-1, 2), colors.HexColor("#F1F5F9")),
                ("TEXTCOLOR", (0, 2), (-1, 2), primary_col),
                ("FONTNAME", (0, 3), (-1, 3), "Helvetica-Bold"),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
                ("FONTSIZE", (0, 0), (-1, -1), 9.5),
                ("PADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    story.append(Paragraph("2. Liquidación Económica y Condiciones de Pago", section_style))
    story.append(resumen_financiero)
    story.append(Spacer(1, 10))
    story.append(
        Paragraph(
            f"<b>Cuenta de Pago Autorizada:</b> {marca['cuenta_bancaria_default']}<br/>"
            f"<b>Condición de Confirmación:</b> La reserva del salón <b>{res['salon']}</b> queda confirmada "
            f"con el abono del adelanto del {adelanto_pct_label}% ({cot['moneda']} {cot['monto_adelanto']:.2f}). "
            f"El saldo deberá cancelarse como máximo {plazo_horas_adelanto} horas antes de la fecha del evento.",
            body_style,
        )
    )
    if cot.get("notas_especiales"):
        story.append(Spacer(1, 8))
        story.append(Paragraph(f"<b>Notas Especiales:</b> {cot['notas_especiales']}", body_style))

    story.append(Spacer(1, 24))
    firmas = Table(
        [
            ["_______________________________", "_______________________________"],
            [f"Por {marca['nombre_comercial']}", f"Cliente: {cot['nombre_cliente']}"],
            [f"RUC: {marca['ruc']}", f"Doc.: {cot['documento_identidad']}"],
        ],
        colWidths=[260, 263],
    )
    firmas.setStyle(
        TableStyle(
            [
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                ("FONTSIZE", (0, 0), (-1, -1), 8.5),
                ("TEXTCOLOR", (0, 1), (-1, -1), colors.HexColor("#4B5563")),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    story.append(firmas)

    doc.build(story)
    cot["estado"] = "CONTRATO_EMITIDO"
    cot["plazo_horas_adelanto"] = int(plazo_horas_adelanto)
    cot["pdf_contrato_path"] = str(pdf_path.resolve())
    _save_store(store)
    return {
        "status": "ok",
        "archivo_pdf": str(pdf_path.resolve()),
        "marca": marca["nombre_comercial"],
        "marca_id": marca_slug,
        "id_cotizacion": id_cotizacion,
    }


if __name__ == "__main__":
    mcp.run()
