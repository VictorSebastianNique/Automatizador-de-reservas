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
        "componentes": {},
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
        pg_data.setdefault("componentes", {})
        return pg_data

    if STORE_PATH.exists():
        data = json.loads(STORE_PATH.read_text(encoding="utf-8"))
        data.setdefault("componentes", {})
        return data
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
    logo_path: str = "",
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
        "logo_path": logo_path.strip(),
        "creado_en": datetime.now().isoformat(),
    }
    store["sedes"].setdefault(marca_slug, {})
    store["cartas"].setdefault(marca_slug, [])
    store["componentes"].setdefault(marca_slug, [])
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


def actualizar_salones_sede(
    marca_id: str,
    sede_id: str,
    salones: List[str],
    reemplazar: bool = False,
) -> Dict[str, Any]:
    """Agrega o reemplaza ambientes (salones) de una sede física existente."""
    store = _load_store()
    marca_slug = _validar_marca(store, marca_id)["marca_id"]
    sede_slug = _slugify(sede_id)
    sede = store["sedes"].get(marca_slug, {}).get(sede_slug)
    if not sede:
        raise ValueError(f"Sede '{sede_id}' no encontrada en la marca '{marca_slug}'.")
    nuevos = [s.strip() for s in salones if s and s.strip()]
    if not nuevos:
        raise ValueError("Debe proporcionar al menos un ambiente/salón válido.")
    if reemplazar:
        sede["salones"] = list(dict.fromkeys(nuevos))
    else:
        actuales = list(sede.get("salones", []))
        for s in nuevos:
            if s not in actuales:
                actuales.append(s)
        sede["salones"] = actuales
    _save_store(store)
    return {"status": "ok", "sede": sede}


def _limpiar_componente_curso(valor: Optional[str]) -> Optional[str]:
    if not valor:
        return None
    txt = str(valor).strip()
    if not txt or txt.lower() in {"no aplica", "n/a", "na", "-", "ninguno", "ninguna"}:
        return None
    return txt


def _parse_csv_platos(carta_csv: str) -> List[Dict[str, Any]]:
    raw = carta_csv.lstrip("\ufeff").strip()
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
            norm = {
                k.lstrip("\ufeff").strip().lower(): (v.strip() if isinstance(v, str) else v)
                for k, v in row.items()
                if k
            }
            cod = norm.get("codigo_plato") or norm.get("codigo")
            nom = norm.get("nombre_plato") or norm.get("nombre")
            precio = norm.get("precio_unitario") or norm.get("precio")
            if not cod or not nom or precio in (None, ""):
                continue

            cod_up = str(cod).strip().upper()
            categoria = str(norm.get("categoria") or "General").strip()
            aperitivo = _limpiar_componente_curso(norm.get("aperitivo"))
            entrada = _limpiar_componente_curso(norm.get("entrada"))
            plato_fondo = _limpiar_componente_curso(norm.get("plato_fondo") or norm.get("fondo"))
            bebida = _limpiar_componente_curso(norm.get("bebida"))
            componentes = [c for c in (aperitivo, entrada, plato_fondo, bebida) if c]

            descripcion = str(norm.get("descripcion_completa") or norm.get("descripcion") or "").strip()
            if not descripcion and componentes:
                descripcion = " | ".join(componentes)

            es_adicional = ("adicional" in categoria.lower()) or cod_up.startswith("ADD-")
            items.append(
                {
                    "codigo_plato": cod_up,
                    "nombre_plato": str(nom).strip(),
                    "categoria": categoria,
                    "precio_unitario": round(float(precio), 2),
                    "descripcion": descripcion,
                    "unidad": str(norm.get("unidad") or "Persona").strip(),
                    "incluye_igv": str(norm.get("incluye_igv", "si")).strip().lower()
                    in {"true", "1", "si", "sí", "yes"},
                    "notas": str(norm.get("notas") or "").strip(),
                    "aperitivo": aperitivo or "",
                    "entrada": entrada or "",
                    "plato_fondo": plato_fondo or "",
                    "bebida": bebida or "",
                    "componentes": componentes,
                    "es_servicio_adicional": es_adicional,
                    "disponible": str(norm.get("disponible", "true")).strip().lower()
                    in {"true", "1", "si", "sí", "yes"},
                }
            )
    else:
        reader_rows = csv.reader(io.StringIO(raw))
        for parts in reader_rows:
            if len(parts) < 4:
                continue
            cod_up = parts[0].strip().upper()
            cat = parts[2].strip() or "General"
            items.append(
                {
                    "codigo_plato": cod_up,
                    "nombre_plato": parts[1].strip(),
                    "categoria": cat,
                    "precio_unitario": round(float(parts[3].strip()), 2),
                    "descripcion": parts[4].strip() if len(parts) > 4 else "",
                    "unidad": "Persona",
                    "incluye_igv": True,
                    "notas": "",
                    "componentes": [],
                    "es_servicio_adicional": ("adicional" in cat.lower()) or cod_up.startswith("ADD-"),
                    "disponible": (
                        parts[5].strip().lower() in {"true", "1", "si", "sí", "yes"}
                        if len(parts) > 5
                        else True
                    ),
                }
            )
    return items


def _orden_tiempo_categoria(tiempo: str) -> int:
    t = tiempo.strip().lower()
    if "aperitivo" in t or "coctel" in t or "cóctel" in t:
        return 0
    if "entrada" in t:
        return 1
    if "fondo" in t or "plato" in t:
        return 2
    if "postre" in t:
        return 3
    if "bebida" in t:
        return 4
    return 5


def _parse_csv_componentes(componentes_csv: str) -> List[Dict[str, Any]]:
    raw = componentes_csv.lstrip("\ufeff").strip()
    if not raw:
        return []
    reader = csv.DictReader(io.StringIO(raw))
    items: List[Dict[str, Any]] = []
    for row in reader:
        norm = {
            k.lstrip("\ufeff").strip().lower(): (v.strip() if isinstance(v, str) else v)
            for k, v in row.items()
            if k
        }
        cod = norm.get("codigo") or norm.get("codigo_componente")
        tiempo = norm.get("tiempo_categoria") or norm.get("categoria") or norm.get("tiempo") or "General"
        nom = norm.get("nombre") or norm.get("nombre_componente")
        precio = norm.get("precio_unitario") or norm.get("precio")
        if not cod or not nom or precio in (None, ""):
            continue
        items.append(
            {
                "codigo": str(cod).strip().upper(),
                "tiempo_categoria": str(tiempo).strip(),
                "nombre": str(nom).strip(),
                "moneda": str(norm.get("moneda") or "PEN").strip(),
                "precio_unitario": round(float(precio), 2),
                "incluye_igv": str(norm.get("incluye_igv", "si")).strip().lower()
                in {"true", "1", "si", "sí", "yes"},
                "aplica_ninos": str(norm.get("aplica_ninos", "si")).strip().lower()
                in {"true", "1", "si", "sí", "yes"},
                "disponible": str(norm.get("disponible", "true")).strip().lower()
                in {"true", "1", "si", "sí", "yes"},
            }
        )
    return items


@mcp.tool()
def subir_componentes_marca(
    marca_id: str,
    componentes_json: Optional[List[Dict[str, Any]]] = None,
    componentes_csv: Optional[str] = None,
    reemplazar_componentes: bool = False,
) -> Dict[str, Any]:
    """
    Carga el catálogo de componentes individuales por tiempo de servicio
    (Aperitivo, Entrada, Plato de Fondo, Bebida) para armar cubiertos personalizados.
    Columnas CSV esperadas: Codigo,Tiempo_Categoria,Nombre,Moneda,Precio_Unitario,Incluye_IGV,Aplica_Ninos
    """
    store = _load_store()
    marca_slug = _validar_marca(store, marca_id)["marca_id"]

    nuevos: List[Dict[str, Any]] = []
    if componentes_csv:
        nuevos.extend(_parse_csv_componentes(componentes_csv))
    if componentes_json:
        for c_item in componentes_json:
            cod = c_item.get("codigo") or c_item.get("codigo_componente")
            nom = c_item.get("nombre") or c_item.get("nombre_componente")
            precio = c_item.get("precio_unitario") if "precio_unitario" in c_item else c_item.get("precio")
            if not cod or not nom or precio is None:
                continue
            nuevos.append(
                {
                    "codigo": str(cod).strip().upper(),
                    "tiempo_categoria": str(c_item.get("tiempo_categoria", "General")).strip(),
                    "nombre": str(nom).strip(),
                    "moneda": str(c_item.get("moneda", "PEN")).strip(),
                    "precio_unitario": round(float(precio), 2),
                    "incluye_igv": bool(c_item.get("incluye_igv", True)),
                    "aplica_ninos": bool(c_item.get("aplica_ninos", True)),
                    "disponible": bool(c_item.get("disponible", True)),
                }
            )

    actuales = [] if reemplazar_componentes else list(store["componentes"].get(marca_slug, []))
    por_codigo = {c["codigo"]: c for c in actuales}
    for item in nuevos:
        por_codigo[item["codigo"]] = item

    ordenados = sorted(por_codigo.values(), key=lambda x: (_orden_tiempo_categoria(x["tiempo_categoria"]), x["codigo"]))
    store["componentes"][marca_slug] = ordenados
    _save_store(store)
    return {
        "status": "ok",
        "marca_id": marca_slug,
        "componentes_cargados": len(nuevos),
        "total_componentes": len(ordenados),
    }


@mcp.tool()
def listar_componentes_marca(
    marca_id: str,
    tiempo_categoria: Optional[str] = None,
    solo_ninos: bool = False,
) -> Dict[str, Any]:
    """Lista los componentes individuales disponibles para personalizar cubiertos en `marca_id`."""
    store = _load_store()
    marca_slug = _validar_marca(store, marca_id)["marca_id"]
    comps = [c for c in store["componentes"].get(marca_slug, []) if c.get("disponible", True)]
    if tiempo_categoria:
        comps = [c for c in comps if c["tiempo_categoria"].lower() == tiempo_categoria.strip().lower()]
    if solo_ninos:
        comps = [c for c in comps if c.get("aplica_ninos", False)]

    por_tiempo: Dict[str, List[Dict[str, Any]]] = {}
    for c_item in comps:
        por_tiempo.setdefault(c_item["tiempo_categoria"], []).append(c_item)
    return {
        "status": "ok",
        "marca_id": marca_slug,
        "componentes": comps,
        "por_tiempo": por_tiempo,
    }


@mcp.tool()
def calcular_cubierto_personalizado(
    marca_id: str,
    codigos_componentes: List[str],
    nombre_personalizado: str = "Cubierto Personalizado",
    cantidad: int = 1,
) -> Dict[str, Any]:
    """
    Calcula el precio final de un cubierto armado a medida seleccionando componentes
    individuales (Aperitivo, Entrada, Plato de Fondo, Bebida) de la marca.
    """
    store = _load_store()
    marca = _validar_marca(store, marca_id)
    marca_slug = marca["marca_id"]
    comp_idx = {c["codigo"]: c for c in store["componentes"].get(marca_slug, []) if c.get("disponible", True)}
    if not comp_idx:
        return {"status": "error", "mensaje": f"La marca '{marca_slug}' aún no tiene componentes cargados."}
    if not codigos_componentes:
        return {"status": "error", "mensaje": "Debe seleccionar al menos un componente para el cubierto."}
    if int(cantidad) <= 0:
        return {"status": "error", "mensaje": "La cantidad debe ser mayor a cero."}

    seleccionados: List[Dict[str, Any]] = []
    for raw_cod in codigos_componentes:
        cod = str(raw_cod).strip().upper()
        if not cod:
            continue
        if cod not in comp_idx:
            return {"status": "error", "mensaje": f"Componente '{cod}' no existe en la marca '{marca_slug}'."}
        seleccionados.append(comp_idx[cod])

    if not seleccionados:
        return {"status": "error", "mensaje": "No se encontraron códigos de componentes válidos."}

    seleccionados.sort(key=lambda x: (_orden_tiempo_categoria(x["tiempo_categoria"]), x["codigo"]))
    precio_unitario = round(sum(float(x["precio_unitario"]) for x in seleccionados), 2)
    importe_total = round(precio_unitario * int(cantidad), 2)
    igv_rate = float(marca.get("igv_porcentaje", 0.18))
    subtotal_sin_igv = round(importe_total / (1.0 + igv_rate), 2)
    igv_monto = round(importe_total - subtotal_sin_igv, 2)
    nombres_comp = [x["nombre"] for x in seleccionados]

    return {
        "status": "ok",
        "marca_id": marca_slug,
        "moneda": marca["moneda"],
        "cubierto_personalizado": {
            "nombre_personalizado": nombre_personalizado.strip() or "Cubierto Personalizado",
            "codigos_componentes": [x["codigo"] for x in seleccionados],
            "detalle_componentes": seleccionados,
            "componentes": nombres_comp,
            "descripcion": " | ".join(f"{x['tiempo_categoria']}: {x['nombre']}" for x in seleccionados),
            "precio_unitario": precio_unitario,
            "cantidad": int(cantidad),
            "subtotal_sin_igv": subtotal_sin_igv,
            "igv_monto": igv_monto,
            "importe_total": importe_total,
            "aplica_ninos": all(x.get("aplica_ninos", False) for x in seleccionados),
        },
    }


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
                "total_componentes": len(store["componentes"].get(mid, [])),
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
    motivo_evento: str = "",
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
    comp_idx = {c["codigo"]: c for c in store["componentes"].get(marca_slug, []) if c.get("disponible", True)}
    if not carta_idx and not comp_idx:
        return {"status": "error", "mensaje": f"La marca '{marca_slug}' aún no tiene platos ni componentes en su carta."}

    if not items_solicitados:
        return {"status": "error", "mensaje": "Debe especificar al menos un plato o cubierto en `items_solicitados`."}

    detalle = []
    total_con_igv = 0.0
    custom_counter = 0
    for req in items_solicitados:
        cant = int(req.get("cantidad", 0))
        if cant <= 0:
            return {"status": "error", "mensaje": "La cantidad de cada ítem debe ser mayor a cero."}

        es_personalizado = bool(req.get("es_personalizado")) or bool(req.get("codigos_componentes"))
        if es_personalizado:
            codigos_comp = req.get("codigos_componentes") or []
            if not codigos_comp:
                return {"status": "error", "mensaje": "Un cubierto personalizado requiere `codigos_componentes`."}
            seleccionados: List[Dict[str, Any]] = []
            for raw_c in codigos_comp:
                c_up = str(raw_c).strip().upper()
                if not c_up:
                    continue
                if c_up not in comp_idx:
                    return {
                        "status": "error",
                        "mensaje": f"El componente '{c_up}' no existe en el desglose de '{marca_slug}'.",
                    }
                seleccionados.append(comp_idx[c_up])
            if not seleccionados:
                return {"status": "error", "mensaje": "Seleccione al menos un componente válido."}
            seleccionados.sort(key=lambda x: (_orden_tiempo_categoria(x["tiempo_categoria"]), x["codigo"]))
            custom_counter += 1
            precio_unit = round(sum(float(x["precio_unitario"]) for x in seleccionados), 2)
            importe = round(precio_unit * cant, 2)
            total_con_igv += importe
            nombres_comp = [x["nombre"] for x in seleccionados]
            nombre_pers = str(req.get("nombre_personalizado") or f"Cubierto Personalizado #{custom_counter:02d}").strip()
            detalle.append(
                {
                    "codigo_plato": f"PERS-{custom_counter:02d}",
                    "nombre_plato": nombre_pers,
                    "cantidad": cant,
                    "precio_unitario": precio_unit,
                    "importe": importe,
                    "componentes": nombres_comp,
                    "codigos_componentes": [x["codigo"] for x in seleccionados],
                    "es_personalizado": True,
                    "es_servicio_adicional": False,
                }
            )
            continue

        cod = str(req.get("codigo_plato", "")).strip().upper()
        if cod not in carta_idx:
            return {"status": "error", "mensaje": f"El código '{cod}' no existe en la carta de '{marca_slug}'."}
        plato = carta_idx[cod]
        importe = round(plato["precio_unitario"] * cant, 2)
        total_con_igv += importe
        es_adic = bool(plato.get("es_servicio_adicional")) or ("adicional" in str(plato.get("categoria", "")).lower()) or cod.startswith("ADD-")
        detalle.append(
            {
                "codigo_plato": cod,
                "nombre_plato": plato["nombre_plato"],
                "cantidad": cant,
                "precio_unitario": plato["precio_unitario"],
                "importe": importe,
                "componentes": list(plato.get("componentes", [])),
                "es_personalizado": False,
                "es_servicio_adicional": es_adic,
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
        "motivo_evento": motivo_evento.strip(),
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


_DIAS_ES = ["LUNES", "MARTES", "MIÉRCOLES", "JUEVES", "VIERNES", "SÁBADO", "DOMINGO"]
_MESES_ES = [
    "",
    "ENERO",
    "FEBRERO",
    "MARZO",
    "ABRIL",
    "MAYO",
    "JUNIO",
    "JULIO",
    "AGOSTO",
    "SEPTIEMBRE",
    "OCTUBRE",
    "NOVIEMBRE",
    "DICIEMBRE",
]


def _registrar_fuentes_pdf() -> Dict[str, str]:
    """Registra Calibri / Georgia si existen en Windows; fallback seguro a Helvetica / Times."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    fonts = {
        "regular": "Helvetica",
        "bold": "Helvetica-Bold",
        "italic": "Helvetica-Oblique",
        "serif_bold": "Times-Bold",
        "serif_italic": "Times-Italic",
    }
    candidates = [
        # Windows (Calibri / Georgia)
        ("Calibri", "regular", Path(r"C:\Windows\Fonts\calibri.ttf")),
        ("Calibri-Bold", "bold", Path(r"C:\Windows\Fonts\calibrib.ttf")),
        ("Calibri-Italic", "italic", Path(r"C:\Windows\Fonts\calibrii.ttf")),
        ("Georgia-Bold", "serif_bold", Path(r"C:\Windows\Fonts\georgiab.ttf")),
        ("Georgia-Italic", "serif_italic", Path(r"C:\Windows\Fonts\georgiai.ttf")),
        # Linux / Render (DejaVu fallback)
        ("DejaVuSans", "regular", Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")),
        ("DejaVuSans-Bold", "bold", Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")),
        ("DejaVuSans-Oblique", "italic", Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf")),
        ("DejaVuSerif-Bold", "serif_bold", Path("/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf")),
        ("DejaVuSerif-Italic", "serif_italic", Path("/usr/share/fonts/truetype/dejavu/DejaVuSerif-Italic.ttf")),
    ]
    registered = set(pdfmetrics.getRegisteredFontNames())
    assigned_slots = set()
    for font_name, slot, path in candidates:
        if slot in assigned_slots:
            continue
        if path.is_file():
            try:
                if font_name not in registered:
                    pdfmetrics.registerFont(TTFont(font_name, str(path)))
                    registered.add(font_name)
                fonts[slot] = font_name
                assigned_slots.add(slot)
            except Exception:
                pass
    return fonts


def _sigla_sede(sede_id: str, sede_nombre: str) -> str:
    """Genera sigla corta de sede (ej. 'san-andres' -> 'SA', 'la-merced' -> 'LM', 'centro' -> 'CH')."""
    mapa_conocido = {
        "san-andres": "SA",
        "la-merced": "LM",
        "centro": "CH",
        "huanchaco": "HU",
        "larco": "LA",
        "golf": "GF",
    }
    if sede_id in mapa_conocido:
        return mapa_conocido[sede_id]
    parts = [p for p in re.split(r"[\s\-_]+", sede_id.strip()) if p]
    if len(parts) >= 2:
        return (parts[0][0] + parts[1][0]).upper()
    clean = re.sub(r"[^A-Za-z0-9]", "", sede_nombre or sede_id).upper()
    return clean[:2] or "SD"


def _formato_hora_12h(hhmm: str) -> str:
    dt = datetime.strptime(hhmm.strip(), "%H:%M")
    return dt.strftime("%I:%M %p")


def _tipo_servicio_por_hora(hora_inicio: str) -> str:
    hour = int(hora_inicio.split(":")[0])
    if hour < 11:
        return "DESAYUNO"
    if hour < 17:
        return "ALMUERZO"
    return "CENA"


def _simbolo_moneda(moneda: str) -> str:
    m = (moneda or "PEN (S/)").upper()
    if "S/" in m or "PEN" in m or "SOL" in m:
        return "S/"
    if "USD" in m or "$" in m:
        return "$"
    if "EUR" in m or "€" in m:
        return "€"
    return moneda.strip() + " "


def _etiqueta_corta_liquidacion(item: Dict[str, Any], idx: int) -> str:
    """Formatea la etiqueta del ítem para LIQUIDACIÓN (ej. 'CUB N°1', 'CUB PERS N°1', 'DJ')."""
    cod = str(item.get("codigo_plato", "")).strip().upper()
    if item.get("es_servicio_adicional") or cod.startswith("ADD-"):
        return str(item.get("nombre_plato", cod)).strip().upper()
    if item.get("es_personalizado") or cod.startswith("PERS-"):
        m_p = re.match(r"^PERS[-_\s]?0*(\d+)$", cod)
        return f"CUB PERS N°{int(m_p.group(1))}" if m_p else "CUB PERS"
    m = re.match(r"^CUB[-_\s]?0*(\d+)$", cod)
    if m:
        return f"CUB N°{int(m.group(1))}"
    if cod == "CUB-VEG":
        return "CUB VEGETARIANO"
    if cod == "CUB-NIN":
        return "CUB NIÑOS"
    return cod or f"ALT N°{idx}"


def _extraer_bullets_menu(detalle_items: List[Dict[str, Any]]) -> List[str]:
    """
    Expande los componentes de cada plato/cubierto en viñetas en mayúsculas,
    intercalando por tiempo de servicio (aperitivo -> entradas -> fondos -> bebidas)
    y sumando componentes idénticos entre alternativas (p. ej. 75 + 51 -> 126 PISCO SOUR).
    """
    listas_por_item: List[tuple[int, List[str]]] = []
    max_len = 0

    for it in detalle_items:
        cant = int(it["cantidad"])
        if isinstance(it.get("componentes"), list) and it["componentes"]:
            componentes = [str(x).strip() for x in it["componentes"] if str(x).strip()]
        else:
            nombre = str(it["nombre_plato"]).strip()
            m = re.search(r"\(([^()]+)\)", nombre)
            if m:
                inner = m.group(1)
                sep_pattern = r"[;|+]" if any(ch in inner for ch in (";", "|", "+")) else r"[,]"
                componentes = [p.strip() for p in re.split(sep_pattern, inner) if p.strip()]
            else:
                componentes = [nombre]
        listas_por_item.append((cant, componentes))
        max_len = max(max_len, len(componentes))

    agregados: List[List[Any]] = []
    idx_por_clave: Dict[str, int] = {}

    for slot in range(max_len):
        for cant, comps in listas_por_item:
            if slot >= len(comps):
                continue
            comp_up = comps[slot].upper()
            clave = re.sub(r"\s+", " ", comp_up)
            if clave in idx_por_clave:
                agregados[idx_por_clave[clave]][0] += cant
            else:
                idx_por_clave[clave] = len(agregados)
                agregados.append([cant, comp_up])

    return [f"{cant} {texto}" for cant, texto in agregados]


def _wrap_text_to_width(text: str, font_name: str, font_size: float, max_width: float) -> List[str]:
    from reportlab.pdfbase import pdfmetrics

    words = text.split()
    if not words:
        return []
    lines: List[str] = []
    current = words[0]
    for w in words[1:]:
        candidate = f"{current} {w}"
        if pdfmetrics.stringWidth(candidate, font_name, font_size) <= max_width:
            current = candidate
        else:
            lines.append(current)
            current = w
    lines.append(current)
    return lines


def _dibujar_logo_marca(
    c: Any,
    marca: Dict[str, Any],
    fonts: Dict[str, str],
    primary_col: Any,
    left_x: float,
    top_y: float,
) -> float:
    """
    Dibuja el logo de la marca en la esquina superior izquierda (imagen si `logo_path` existe,
    o emblema tipográfico con la identidad de la marca en `color_primario`).
    Retorna el extremo derecho X ocupado por el logo.
    """
    from reportlab.lib import colors

    logo_path = str(marca.get("logo_path", "")).strip()
    if logo_path and Path(logo_path).is_file():
        try:
            c.drawImage(
                logo_path,
                left_x,
                top_y - 78,
                width=168,
                height=78,
                preserveAspectRatio=True,
                mask="auto",
            )
            return left_x + 174
        except Exception:
            pass

    nombre = marca.get("nombre_comercial", "RESTAURANTE").strip()
    m_split = re.split(r"\s+de\s+", nombre, maxsplit=1, flags=re.IGNORECASE)
    if len(m_split) == 2:
        main_title = m_split[0].strip().upper()
        sub_title = m_split[1].strip()
        connector = "de:"
    else:
        palabras = nombre.split()
        if len(palabras) >= 3:
            main_title = " ".join(palabras[:2]).upper()
            sub_title = " ".join(palabras[2:])
            connector = ""
        else:
            main_title = nombre.upper()
            sub_title = f"RUC {marca.get('ruc', '')}"
            connector = ""

    # Icono minimalista / monograma en el borde izquierdo
    badge_x = left_x
    badge_y = top_y - 68
    c.saveState()
    c.setStrokeColor(primary_col)
    c.setLineWidth(1.6)
    c.roundRect(badge_x, badge_y + 12, 34, 52, 10, stroke=1, fill=0)
    c.setFillColor(primary_col)
    c.setFont(fonts["serif_bold"], 18)
    iniciales = "".join(w[0] for w in main_title.split()[:2] if w).upper() or "R"
    c.drawCentredString(badge_x + 17, badge_y + 32, iniciales)

    # Wordmark principal + línea divisoria + subtítulo en cursiva (estilo referencia)
    text_x = badge_x + 44
    c.setFillColor(primary_col)
    main_size = 19 if len(main_title) <= 13 else 15
    c.setFont(fonts["serif_bold"], main_size)
    c.drawString(text_x, top_y - 38, main_title)
    title_w = c.stringWidth(main_title, fonts["serif_bold"], main_size)

    # Línea horizontal negra debajo del título principal
    rule_end_x = text_x + min(max(title_w * 0.42, 48), 86)
    c.setStrokeColor(colors.black)
    c.setLineWidth(1.8)
    c.line(badge_x + 36, top_y - 50, rule_end_x, top_y - 50)

    if connector:
        c.setFillColor(colors.black)
        c.setFont(fonts["regular"], 9)
        c.drawString(rule_end_x + 5, top_y - 49, connector)

    c.setFillColor(colors.black)
    c.setFont(fonts["serif_italic"], 13)
    sub_x = rule_end_x + (22 if connector else 6)
    c.drawString(sub_x, top_y - 62, sub_title)
    sub_end_x = sub_x + c.stringWidth(sub_title, fonts["serif_italic"], 13)
    c.restoreState()

    return max(text_x + title_w, sub_end_x) + 12


@mcp.tool()
def emitir_pdf_contrato_multimarca(
    marca_id: str,
    id_cotizacion: str,
    plazo_horas_adelanto: int = 24,
) -> Dict[str, Any]:
    """
    Genera el PDF de contrato/orden de evento en formato horizontal (A4 Landscape)
    con el diseño corporativo de la marca: logo, título subrayado con fecha y sede,
    cabecera de 2 columnas, sección ALTERNATIVA con viñetas en negrita, LIQUIDACIÓN
    con guías de puntos alineadas, DETALLES y pie contractual con RUC y cuenta bancaria.
    """
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfgen import canvas as rl_canvas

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

    fonts = _registrar_fuentes_pdf()
    page_w, page_h = landscape(A4)  # 841.89 x 595.28 pt
    left_x = 34.0
    right_x = page_w - 34.0
    top_y = page_h - 18.0
    primary_col = colors.HexColor(marca.get("color_primario", "#7A0C0C"))

    res = cot["reserva"]
    fecha_dt = datetime.strptime(res["dia_reserva"], "%Y-%m-%d")
    dia_semana = _DIAS_ES[fecha_dt.weekday()]
    mes_es = _MESES_ES[fecha_dt.month]
    sede_sigla = _sigla_sede(res["sede_id"], res.get("sede_nombre", ""))
    servicio_lbl = _tipo_servicio_por_hora(res["hora_inicio"])
    titulo_evento = f"{servicio_lbl} {dia_semana} {fecha_dt.day:02d} DE {mes_es} – {sede_sigla}"

    hora_texto = f"{_formato_hora_12h(res['hora_inicio'])} – {_formato_hora_12h(res['hora_fin'])}"
    motivo = (cot.get("motivo_evento") or f"EVENTO / RESERVA CORPORATIVA — {cot['nombre_cliente']}").strip().upper()
    salon_txt = res["salon"].strip().upper()
    if f"– {sede_sigla}" not in salon_txt and f"- {sede_sigla}" not in salon_txt:
        salon_display = f"{salon_txt} – {sede_sigla}"
    else:
        salon_display = salon_txt

    c = rl_canvas.Canvas(str(pdf_path), pagesize=landscape(A4))
    c.setTitle(f"{marca['nombre_comercial']} — {titulo_evento} ({id_cotizacion})")
    c.setAuthor(marca["nombre_comercial"])

    def _draw_underlined_heading(text: str, x: float, y: float, font: str, size: float, lw: float = 1.1) -> None:
        c.setFont(font, size)
        c.setFillColor(colors.black)
        c.drawString(x, y, text)
        w = pdfmetrics.stringWidth(text, font, size)
        c.setStrokeColor(colors.black)
        c.setLineWidth(lw)
        c.line(x, y - 2.5, x + w, y - 2.5)

    # 1. CABECERA: LOGO MARCA (IZQ) + TÍTULO EVENTO SUBRAYADO (DERECHA/CENTRO)
    logo_right_x = _dibujar_logo_marca(c, marca, fonts, primary_col, left_x, top_y)
    title_size = 20.0
    max_title_w = right_x - logo_right_x - 8
    while title_size > 13.0 and pdfmetrics.stringWidth(titulo_evento, fonts["bold"], title_size) > max_title_w:
        title_size -= 0.5
    title_w = pdfmetrics.stringWidth(titulo_evento, fonts["bold"], title_size)
    title_x = max(logo_right_x + 4, min((page_w - title_w) / 2.0 + 20, right_x - title_w))
    title_y = top_y - 72
    _draw_underlined_heading(titulo_evento, title_x, title_y, fonts["bold"], title_size, lw=1.6)

    # 2. BLOQUE DE METADATOS EN 2 COLUMNAS (ATENCIÓN / HORA / CANTIDAD / MOTIVO | CELULAR / SALÓN)
    meta_y = title_y - 30
    row_step = 17.5
    label_font_size = 10.5
    colon_x = left_x + 70
    val_x = colon_x + 8
    right_col_x = 536.0

    meta_left = [
        ("ATENCIÓN", cot["nombre_cliente"].upper()),
        ("HORA", hora_texto),
        ("CANTIDAD", f"{cot['cantidad_comensales']} PERSONAS"),
        ("MOTIVO", motivo),
    ]
    for idx, (lbl, val) in enumerate(meta_left):
        ry = meta_y - idx * row_step
        c.setFillColor(colors.black)
        c.setFont(fonts["bold"], label_font_size)
        c.drawString(left_x, ry, lbl)
        c.setFont(fonts["regular"], label_font_size)
        c.drawString(colon_x, ry, ":")
        max_w = (right_col_x - val_x - 16) if idx < 2 else (right_x - val_x)
        val_clean = val
        while len(val_clean) > 10 and pdfmetrics.stringWidth(val_clean, fonts["regular"], label_font_size) > max_w:
            val_clean = val_clean[:-2].rstrip() + "…"
        c.drawString(val_x, ry, val_clean)

    # Columna derecha: CELULAR y SALÓN
    c.setFont(fonts["bold"], label_font_size)
    c.drawString(right_col_x, meta_y, "CELULAR:")
    cel_w = pdfmetrics.stringWidth("CELULAR: ", fonts["bold"], label_font_size)
    c.setFont(fonts["regular"], label_font_size)
    c.drawString(right_col_x + cel_w, meta_y, cot.get("telefono_contacto", "").strip())

    c.setFont(fonts["bold"], label_font_size)
    c.drawString(right_col_x, meta_y - row_step, "SALÓN:")
    sal_w = pdfmetrics.stringWidth("SALÓN: ", fonts["bold"], label_font_size)
    c.setFont(fonts["bold"], label_font_size)
    c.drawString(right_col_x + sal_w, meta_y - row_step, salon_display)

    # Línea divisoria horizontal sólida de ancho completo
    divider_y = meta_y - (len(meta_left) - 1) * row_step - 9
    c.setStrokeColor(colors.black)
    c.setLineWidth(1.6)
    c.line(left_x, divider_y, right_x, divider_y)

    # 3. SECCIÓN ALTERNATIVA + VIÑETAS EN NEGRITA (separa cubiertos/menú de servicios adicionales)
    items_menu = [
        it for it in cot["detalle_items"]
        if not (it.get("es_servicio_adicional") or str(it.get("codigo_plato", "")).upper().startswith("ADD-"))
    ]
    items_adicionales = [
        it for it in cot["detalle_items"]
        if (it.get("es_servicio_adicional") or str(it.get("codigo_plato", "")).upper().startswith("ADD-"))
    ]

    cursor_y = divider_y - 20
    if items_menu:
        alt_parts = []
        for i, it in enumerate(items_menu, start=1):
            if it.get("es_personalizado") or str(it.get("codigo_plato", "")).upper().startswith("PERS-"):
                alt_parts.append(f"PERS. N° {i:02d} ({it['cantidad']})")
            else:
                alt_parts.append(f"N° {i:02d} ({it['cantidad']})")
        alt_heading = f"ALTERNATIVA {' – '.join(alt_parts)}:"
        _draw_underlined_heading(alt_heading, left_x, cursor_y, fonts["bold"], 13.5, lw=1.1)

        bullets = _extraer_bullets_menu(items_menu)
        compact_layout = (len(bullets) + len(cot["detalle_items"])) >= 9
        bullet_font_size = 13.5 if (len(bullets) <= 7 and not compact_layout) else (12.0 if len(bullets) <= 9 else 10.5)
        bullet_step = 19.0 if compact_layout else (21.5 if len(bullets) <= 6 else 17.5)
        cursor_y -= 21 if compact_layout else 23

        for b_text in bullets:
            wrapped = _wrap_text_to_width(b_text, fonts["bold"], bullet_font_size, right_x - (left_x + 42))
            for line_i, line_txt in enumerate(wrapped):
                if cursor_y < 145:
                    c.showPage()
                    cursor_y = page_h - 42
                c.setFillColor(colors.black)
                if line_i == 0:
                    c.setFont(fonts["bold"], bullet_font_size + 1)
                    c.drawString(left_x + 20, cursor_y, "•")
                c.setFont(fonts["bold"], bullet_font_size)
                c.drawString(left_x + 36, cursor_y, line_txt)
                cursor_y -= bullet_step

    # 4. SECCIÓN LIQUIDACIÓN CON GUÍAS DE PUNTOS ALINEADAS
    cursor_y -= 6
    if cursor_y < 120:
        c.showPage()
        cursor_y = page_h - 42

    _draw_underlined_heading("LIQUIDACIÓN:", left_x, cursor_y, fonts["bold"], 13.5, lw=1.1)
    cursor_y -= 22

    sym = _simbolo_moneda(cot.get("moneda", "PEN (S/)"))
    liq_font_size = 13.0 if len(cot["detalle_items"]) <= 3 else 11.5
    liq_step = 19.0 if len(cot["detalle_items"]) <= 3 else 16.0
    amount_x = 526.0
    dot_w = pdfmetrics.stringWidth(".", fonts["regular"], liq_font_size)

    def _draw_dotted_row(left_text: str, right_text: str, y_pos: float, bold_row: bool = False) -> None:
        fnt = fonts["bold"] if bold_row else fonts["regular"]
        c.setFillColor(colors.black)
        c.setFont(fnt, liq_font_size)
        c.drawString(left_x, y_pos, left_text)
        lw_txt = pdfmetrics.stringWidth(left_text, fnt, liq_font_size)
        dots_start = left_x + lw_txt + 2
        if dots_start < amount_x - 2:
            n_dots = max(2, int((amount_x - 1 - dots_start) / max(dot_w, 1.0)))
            c.setFont(fonts["regular"], liq_font_size)
            c.drawString(dots_start, y_pos, "." * n_dots)
        c.setFont(fnt, liq_font_size)
        c.drawString(amount_x, y_pos, right_text)

    for idx, it in enumerate(cot["detalle_items"], start=1):
        etiqueta = _etiqueta_corta_liquidacion(it, idx)
        left_line = f"{it['cantidad']} {etiqueta} x {sym}{it['precio_unitario']:,.2f}"
        right_line = f"{sym}{it['importe']:,.2f}"
        _draw_dotted_row(left_line, right_line, cursor_y)
        cursor_y -= liq_step

    _draw_dotted_row("TOTAL", f"{sym}{cot['total_cotizacion']:,.2f}", cursor_y, bold_row=False)
    cursor_y -= 24

    # 5. SECCIÓN DETALLES
    if cursor_y < 76:
        c.showPage()
        cursor_y = page_h - 42

    _draw_underlined_heading("DETALLES:", left_x, cursor_y, fonts["bold"], 13.5, lw=1.1)
    cursor_y -= 19

    notas_raw = (cot.get("notas_especiales") or "").strip()
    if notas_raw:
        raw_lines = [ln.strip().upper() for ln in notas_raw.splitlines() if ln.strip()]
    else:
        raw_lines = [
            f"SEDE: {res['sede_nombre'].upper()} ({res.get('sede_direccion', '').upper()})",
            f"ADELANTO ({int(round(cot['porcentaje_adelanto'] * 100))}%): {sym}{cot['monto_adelanto']:,.2f} — SALDO ({plazo_horas_adelanto}H ANTES): {sym}{cot['saldo_pendiente']:,.2f}",
            f"CUENTA DE PAGO: {marca['cuenta_bancaria_default'].upper()}",
        ]
    if items_adicionales:
        adic_resumen = ", ".join(f"{it['cantidad']}x {it['nombre_plato'].upper()}" for it in items_adicionales)
        raw_lines.append(f"SERVICIOS ADICIONALES: {adic_resumen}")

    det_font_size = 12.5 if len(raw_lines) <= 4 else 11.5
    det_step = 17.5 if len(raw_lines) <= 4 else 15.0
    for rline in raw_lines:
        for wline in _wrap_text_to_width(rline, fonts["regular"], det_font_size, right_x - left_x):
            if cursor_y < 32:
                c.showPage()
                cursor_y = page_h - 42
            c.setFillColor(colors.black)
            c.setFont(fonts["regular"], det_font_size)
            c.drawString(left_x, cursor_y, wline)
            cursor_y -= det_step

    # 6. PIE CONTRACTUAL DISCRETO (CONSERVA BRANDING, RUC, ID COTIZACIÓN, ADELANTO Y CUENTA)
    adelanto_pct = int(round(float(cot["porcentaje_adelanto"]) * 100))
    footer_y = 14.0
    c.setStrokeColor(primary_col)
    c.setLineWidth(0.75)
    c.line(left_x, footer_y + 11, right_x, footer_y + 11)
    c.setFillColor(colors.HexColor("#4B5563"))
    c.setFont(fonts["regular"], 8.0)
    footer_txt = (
        f"{marca['nombre_comercial']}  •  RUC: {marca['ruc']}  •  ID: {id_cotizacion}  •  "
        f"Adelanto ({adelanto_pct}%): {sym}{cot['monto_adelanto']:,.2f} | Saldo ({plazo_horas_adelanto}h antes): {sym}{cot['saldo_pendiente']:,.2f}  •  "
        f"Pago: {marca['cuenta_bancaria_default']}"
    )
    max_footer_w = right_x - left_x
    while len(footer_txt) > 20 and pdfmetrics.stringWidth(footer_txt, fonts["regular"], 8.0) > max_footer_w:
        footer_txt = footer_txt[:-2].rstrip() + "…"
    c.drawString(left_x, footer_y, footer_txt)

    c.save()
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
