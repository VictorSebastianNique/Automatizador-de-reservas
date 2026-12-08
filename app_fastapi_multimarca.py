#!/usr/bin/env python3
"""
API REST Multi-Tenant (FastAPI) para la Plataforma Multimarca y Multisede.
Permite dar de alta nuevas marcas, registrar sedes, subir cartas (CSV o JSON),
ejecutar el flujo automatizado de cotización, disponibilidad, reserva y contrato PDF,
descargar los PDFs y conversar con el Supervisor Deep Agent aislado por marca y sede.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import mcp_multimarca_server as mcp_srv
from orquestador_deep_agent_multimarca import (
    DEEPAGENTS_SDK_AVAILABLE,
    ejecutar_turno_supervisor,
)

BASE_DIR = Path(__file__).resolve().parent
FRONTEND_HTML_PATH = BASE_DIR / "panel_multimarca_multisede.html"


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    store = mcp_srv._load_store()
    if not store.get("marcas"):
        seed_demo()
    yield


app = FastAPI(
    title="Plataforma SaaS Multimarca & Multisede — Deep Agents + FastMCP",
    description=(
        "Automatización de cartas, cotizaciones, reservas por sede, contratos PDF "
        "y Supervisor Deep Agent para cualquier marca gastronómica."
    ),
    version="2.2.0",
    lifespan=_lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

STATIC_DIR = BASE_DIR / "static"
if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ==============================================================================
# MODELOS PYDANTIC
# ==============================================================================
class MarcaCreate(BaseModel):
    marca_id: str = Field(..., examples=["la-mar-brava"])
    nombre_comercial: str = Field(..., examples=["Cevichería La Mar Brava"])
    ruc: str = Field(..., examples=["20601234567"])
    color_primario: str = Field(default="#0F4C81")
    color_acento: str = Field(default="#0284C7")
    porcentaje_adelanto_default: float = Field(default=0.50, ge=0.05, le=1.0)
    igv_porcentaje: float = Field(default=0.18, ge=0.0, le=0.50)
    moneda: str = Field(default="PEN (S/)")
    cuenta_bancaria_default: str = Field(default="BCP Soles 570-99887766-0-01")
    telefono_central: str = Field(default="944000111")
    logo_path: str = Field(default="")


class SedeCreate(BaseModel):
    sede_id: str = Field(..., examples=["huanchaco"])
    nombre_sede: str = Field(..., examples=["Sede Balneario Huanchaco"])
    direccion: str = Field(..., examples=["Av. La Ribera 420, Huanchaco"])
    salones: List[str] = Field(..., examples=[["Salón Frente al Mar", "Terraza Muelle"]])
    calendar_id: str = Field(default="primary")
    zona_horaria: str = Field(default="America/Lima")


class CartaUpload(BaseModel):
    platos_json: Optional[List[Dict[str, Any]]] = None
    carta_csv: Optional[str] = None
    reemplazar_carta: bool = False


class ComponentesUpload(BaseModel):
    componentes_json: Optional[List[Dict[str, Any]]] = None
    componentes_csv: Optional[str] = None
    reemplazar_componentes: bool = False


class CubiertoPersonalizadoRequest(BaseModel):
    codigos_componentes: List[str] = Field(..., min_length=1)
    nombre_personalizado: str = Field(default="Cubierto Personalizado")
    cantidad: int = Field(default=1, gt=0)


class SalonesUpdate(BaseModel):
    salones: List[str] = Field(..., min_length=1)
    reemplazar: bool = False


class CotizacionRequest(BaseModel):
    sede_id: str
    nombre_cliente: str
    documento_identidad: str
    telefono_contacto: str
    cantidad_comensales: int = Field(..., gt=0)
    items_solicitados: List[Dict[str, Any]]
    notas_especiales: str = ""
    motivo_evento: str = ""


class DisponibilidadRequest(BaseModel):
    sede_id: str
    salon: str
    dia_reserva: str
    hora_inicio: str
    hora_fin: str


class ReservaRequest(BaseModel):
    id_cotizacion: str
    sede_id: str
    salon: str
    dia_reserva: str
    hora_inicio: str
    hora_fin: str


class ContratoPdfRequest(BaseModel):
    plazo_horas_adelanto: int = Field(default=24, ge=1, le=720)


class ChatSupervisorRequest(BaseModel):
    mensaje: str = Field(..., min_length=1)
    sede_id: Optional[str] = None
    session_id: str = Field(default="web-session")
    thread_id: Optional[str] = None
    resume_decision: Optional[Dict[str, Any]] = None


# ==============================================================================
# FRONTEND & SALUD
# ==============================================================================
@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def serve_panel():
    if FRONTEND_HTML_PATH.exists():
        return HTMLResponse(
            content=FRONTEND_HTML_PATH.read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-cache"},
        )
    return HTMLResponse(
        content="<h1>Plataforma Multimarca &amp; Multisede</h1><p>Visite <a href='/docs'>/docs</a>.</p>"
    )


@app.get("/manifest.webmanifest", include_in_schema=False)
def serve_manifest():
    manifest_path = STATIC_DIR / "manifest.webmanifest"
    if not manifest_path.is_file():
        raise HTTPException(status_code=404, detail="Manifest PWA no encontrado.")
    return FileResponse(
        path=str(manifest_path),
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/sw.js", include_in_schema=False)
def serve_service_worker():
    sw_path = STATIC_DIR / "sw.js"
    if not sw_path.is_file():
        raise HTTPException(status_code=404, detail="Service Worker PWA no encontrado.")
    return FileResponse(
        path=str(sw_path),
        media_type="application/javascript",
        headers={
            "Service-Worker-Allowed": "/",
            "Cache-Control": "no-cache, no-store, must-revalidate",
        },
    )


@app.get("/favicon.ico", include_in_schema=False)
def serve_favicon():
    fav_path = STATIC_DIR / "favicon.svg"
    if fav_path.is_file():
        return FileResponse(path=str(fav_path), media_type="image/svg+xml")
    raise HTTPException(status_code=404)


@app.get("/health", tags=["0. Sistema"])
def health() -> Dict[str, Any]:
    store = mcp_srv._load_store()
    return {
        "status": "ok",
        "deepagents_sdk_available": DEEPAGENTS_SDK_AVAILABLE,
        "marcas_registradas": len(store.get("marcas", {})),
        "reservas_totales": len(store.get("reservas", [])),
        "persistencia": mcp_srv.obtener_estado_persistencia(),
    }


@app.post("/api/demo/seed", tags=["0. Sistema"])
def seed_demo() -> Dict[str, Any]:
    """Carga 2 marcas de demostración (`dona-fresia` con 3 sedes y `la-mar-brava` con 2 sedes)."""
    mcp_srv.registrar_marca_restaurante(
        marca_id="dona-fresia",
        nombre_comercial="El Mochica de Doña Fresia",
        ruc="20481122334",
        color_primario="#7A0C0C",
        color_acento="#B45309",
        porcentaje_adelanto_default=0.50,
        igv_porcentaje=0.18,
        cuenta_bancaria_default="BCP Soles 570-12345678-0-99 / Yape 948293141",
        telefono_central="044-293141",
    )
    mcp_srv.registrar_sede_y_salon(
        "dona-fresia",
        "san-andres",
        "Sede Urb. San Andrés",
        "Calle San Martín de Porres 154",
        ["Salón San Martín - SA", "Salón Eventos Principal - SA", "Terraza Criolla - SA"],
    )
    mcp_srv.registrar_sede_y_salon(
        "dona-fresia",
        "centro",
        "Sede Centro Histórico",
        "Jr. Independencia 610",
        ["Salón Doña Fresia", "Salón Sol y Luna", "Salón Patio Colonial"],
    )
    mcp_srv.registrar_sede_y_salon(
        "dona-fresia",
        "la-merced",
        "Sede Urb. La Merced",
        "Calle Santa Mariana 146",
        ["Salón Dama de Cao", "Salón Eventos – LM", "Terraza Jardín – LM"],
    )
    datos_dir = BASE_DIR / "datos_iniciales"
    proforma_csv_path = datos_dir / "proforma_cubiertos_dona_fresia.csv"
    componentes_csv_path = datos_dir / "componentes_cubiertos_dona_fresia.csv"
    if proforma_csv_path.is_file():
        mcp_srv.subir_carta_marca(
            "dona-fresia",
            carta_csv=proforma_csv_path.read_text(encoding="utf-8-sig"),
            reemplazar_carta=True,
        )
    else:
        mcp_srv.subir_carta_marca(
            "dona-fresia",
            platos_json=[
                {
                    "codigo_plato": "CUB-01",
                    "nombre_plato": "Cubierto #01",
                    "categoria": "Almuerzos Criollos Corporativos",
                    "precio_unitario": 52.50,
                },
                {
                    "codigo_plato": "CUB-03",
                    "nombre_plato": "Cubierto #03",
                    "categoria": "Almuerzos Criollos Corporativos",
                    "precio_unitario": 55.50,
                },
            ],
            reemplazar_carta=True,
        )
    if componentes_csv_path.is_file():
        mcp_srv.subir_componentes_marca(
            "dona-fresia",
            componentes_csv=componentes_csv_path.read_text(encoding="utf-8-sig"),
            reemplazar_componentes=True,
        )

    mcp_srv.registrar_marca_restaurante(
        marca_id="la-mar-brava",
        nombre_comercial="Cevichería La Mar Brava",
        ruc="20609988776",
        color_primario="#0F4C81",
        color_acento="#0284C7",
        porcentaje_adelanto_default=0.40,
        igv_porcentaje=0.18,
        cuenta_bancaria_default="BBVA Soles 0011-0234-0100055667 / Plin 944887766",
        telefono_central="044-441200",
    )
    mcp_srv.registrar_sede_y_salon(
        "la-mar-brava",
        "huanchaco",
        "Sede Balneario Huanchaco",
        "Av. La Ribera 420, Huanchaco",
        ["Terraza Muelle", "Salón Pacífico"],
    )
    mcp_srv.registrar_sede_y_salon(
        "la-mar-brava",
        "larco",
        "Sede Av. Larco",
        "Av. Víctor Larco Herrera 880",
        ["Salón Coral"],
    )
    mcp_srv.subir_carta_marca(
        "la-mar-brava",
        carta_csv=(
            "codigo_plato,nombre_plato,categoria,precio_unitario,descripcion,disponible\n"
            "MAR-01,Menú Marino Ejecutivo (Ceviche + Arroz con Mariscos + Chicha),Paquete Corporativo,62.00,Incluye entrada y bebida,true\n"
            "MAR-02,Trío Norteño Premium (Ceviche + Chicharrón + Causa),Paquete Corporativo,74.50,Ideal eventos empresariales,true\n"
        ),
    )
    return mcp_srv.listar_marcas_y_sedes()


# ==============================================================================
# 1. ONBOARDING MULTIMARCA
# ==============================================================================
@app.get("/api/marcas", tags=["1. Onboarding Multimarca"])
def listar_marcas() -> Dict[str, Any]:
    return mcp_srv.listar_marcas_y_sedes()


@app.post("/api/marcas", tags=["1. Onboarding Multimarca"])
def crear_marca(payload: MarcaCreate) -> Dict[str, Any]:
    try:
        return mcp_srv.registrar_marca_restaurante(**payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ==============================================================================
# 2. GESTIÓN MULTISEDE
# ==============================================================================
@app.post("/api/marcas/{marca_id}/sedes", tags=["2. Gestión Multisede"])
def crear_sede(marca_id: str, payload: SedeCreate) -> Dict[str, Any]:
    try:
        return mcp_srv.registrar_sede_y_salon(marca_id=marca_id, **payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.put("/api/marcas/{marca_id}/sedes/{sede_id}/salones", tags=["2. Gestión Multisede"])
def gestionar_salones(marca_id: str, sede_id: str, payload: SalonesUpdate) -> Dict[str, Any]:
    try:
        return mcp_srv.actualizar_salones_sede(
            marca_id=marca_id,
            sede_id=sede_id,
            salones=payload.salones,
            reemplazar=payload.reemplazar,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


# ==============================================================================
# 3. CARGA DE CARTA Y COMPONENTES PARA CUBIERTOS PERSONALIZADOS
# ==============================================================================
@app.post("/api/marcas/{marca_id}/carta/importar", tags=["3. Carga de Carta"])
def importar_carta(marca_id: str, payload: CartaUpload) -> Dict[str, Any]:
    try:
        return mcp_srv.subir_carta_marca(
            marca_id=marca_id,
            platos_json=payload.platos_json,
            carta_csv=payload.carta_csv,
            reemplazar_carta=payload.reemplazar_carta,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/api/marcas/{marca_id}/carta", tags=["3. Carga de Carta"])
def ver_carta(marca_id: str, categoria: Optional[str] = None) -> Dict[str, Any]:
    try:
        return mcp_srv.listar_carta_marca(marca_id=marca_id, categoria=categoria)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/api/marcas/{marca_id}/componentes/importar", tags=["3. Carga de Carta"])
def importar_componentes(marca_id: str, payload: ComponentesUpload) -> Dict[str, Any]:
    try:
        return mcp_srv.subir_componentes_marca(
            marca_id=marca_id,
            componentes_json=payload.componentes_json,
            componentes_csv=payload.componentes_csv,
            reemplazar_componentes=payload.reemplazar_componentes,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/api/marcas/{marca_id}/componentes", tags=["3. Carga de Carta"])
def ver_componentes(
    marca_id: str,
    tiempo_categoria: Optional[str] = None,
    solo_ninos: bool = False,
) -> Dict[str, Any]:
    try:
        return mcp_srv.listar_componentes_marca(
            marca_id=marca_id,
            tiempo_categoria=tiempo_categoria,
            solo_ninos=solo_ninos,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/api/marcas/{marca_id}/componentes/calcular", tags=["3. Carga de Carta"])
def calcular_personalizado(marca_id: str, payload: CubiertoPersonalizadoRequest) -> Dict[str, Any]:
    try:
        resp = mcp_srv.calcular_cubierto_personalizado(
            marca_id=marca_id,
            codigos_componentes=payload.codigos_componentes,
            nombre_personalizado=payload.nombre_personalizado,
            cantidad=payload.cantidad,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    if resp.get("status") == "error":
        raise HTTPException(status_code=400, detail=resp["mensaje"])
    return resp


# ==============================================================================
# 4. AUTOMATIZACIÓN POR MARCA (COTIZACIÓN, DISPONIBILIDAD, RESERVA, PDF)
# ==============================================================================
@app.get("/api/marcas/{marca_id}/cotizaciones", tags=["4. Automatización por Marca"])
def listar_cotizaciones(marca_id: str) -> Dict[str, Any]:
    try:
        return mcp_srv.listar_cotizaciones_marca(marca_id=marca_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/api/marcas/{marca_id}/cotizaciones", tags=["4. Automatización por Marca"])
def cotizar(marca_id: str, payload: CotizacionRequest) -> Dict[str, Any]:
    try:
        resp = mcp_srv.generar_cotizacion_multimarca(marca_id=marca_id, **payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    if resp.get("status") == "error":
        raise HTTPException(status_code=400, detail=resp["mensaje"])
    return resp


@app.post("/api/marcas/{marca_id}/disponibilidad", tags=["4. Automatización por Marca"])
def disponibilidad(marca_id: str, payload: DisponibilidadRequest) -> Dict[str, Any]:
    try:
        resp = mcp_srv.verificar_disponibilidad_multisede(marca_id=marca_id, **payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    if resp.get("status") == "error":
        raise HTTPException(status_code=400, detail=resp["mensaje"])
    return resp


@app.get("/api/marcas/{marca_id}/reservas", tags=["4. Automatización por Marca"])
def listar_reservas(marca_id: str, sede_id: Optional[str] = None) -> Dict[str, Any]:
    try:
        return mcp_srv.listar_reservas_marca(marca_id=marca_id, sede_id=sede_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/api/marcas/{marca_id}/reservas", tags=["4. Automatización por Marca"])
def reservar(marca_id: str, payload: ReservaRequest) -> Dict[str, Any]:
    try:
        resp = mcp_srv.registrar_reserva_multimarca(marca_id=marca_id, **payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    if resp.get("status") == "error":
        raise HTTPException(status_code=400, detail=resp["mensaje"])
    return resp


@app.post("/api/marcas/{marca_id}/contratos/{id_cotizacion}/pdf", tags=["4. Automatización por Marca"])
def emitir_pdf(
    marca_id: str,
    id_cotizacion: str,
    payload: Optional[ContratoPdfRequest] = None,
) -> Dict[str, Any]:
    plazo = payload.plazo_horas_adelanto if payload else 24
    try:
        resp = mcp_srv.emitir_pdf_contrato_multimarca(
            marca_id=marca_id,
            id_cotizacion=id_cotizacion,
            plazo_horas_adelanto=plazo,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    if resp.get("status") == "error":
        raise HTTPException(status_code=400, detail=resp["mensaje"])
    return resp


@app.get("/api/contratos/pdf/{marca_id}/{id_cotizacion}", tags=["4. Automatización por Marca"])
def descargar_pdf(marca_id: str, id_cotizacion: str):
    store = mcp_srv._load_store()
    cot = store.get("cotizaciones", {}).get(id_cotizacion)
    marca_slug = mcp_srv._slugify(marca_id)
    if not cot or cot.get("marca_id") != marca_slug or not cot.get("pdf_contrato_path"):
        raise HTTPException(status_code=404, detail="Contrato PDF no encontrado.")
    pdf_path = Path(cot["pdf_contrato_path"])
    if not pdf_path.exists():
        raise HTTPException(status_code=404, detail="Archivo PDF no encontrado en disco.")
    return FileResponse(path=str(pdf_path), media_type="application/pdf", filename=pdf_path.name)


# ==============================================================================
# 5. CHAT CON SUPERVISOR DEEP AGENT (AISLADO POR MARCA Y SEDE)
# ==============================================================================
@app.post("/api/marcas/{marca_id}/chat", tags=["5. Supervisor Deep Agent"])
async def chat_supervisor(marca_id: str, payload: ChatSupervisorRequest) -> Dict[str, Any]:
    try:
        return await ejecutar_turno_supervisor(
            marca_id=marca_id,
            sede_id=payload.sede_id,
            session_id=payload.session_id,
            thread_id=payload.thread_id,
            mensaje=payload.mensaje,
            resume_decision=payload.resume_decision,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
