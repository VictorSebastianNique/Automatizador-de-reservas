#!/usr/bin/env python3
"""
Suite de Pruebas End-to-End del Sistema Multimarca y Multisede:
Valida:
1. Dos marcas en paralelo (`dona-fresia` con 3 sedes y `la-mar-brava` con carta CSV) sin colisiones.
2. Aislamiento estricto multi-tenant y multisede (choques por sede/salón, bloqueo de cotizaciones cruzadas).
3. Emisión de contratos PDF distintos con ReportLab y branding propio de cada marca.
4. Orquestador Supervisor Deep Agent parametrizado (3 subagentes aislados + HITL 1 y HITL 2).
5. Entrypoint de Amazon Bedrock AgentCore Runtime (`agentcore_entrypoint.py`).
6. Endpoints REST de FastAPI (`app_fastapi_multimarca.py`) incluyendo descarga de PDF y chat.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import mcp_multimarca_server as mcp_srv
from agentcore_entrypoint import invoke as agentcore_invoke
from orquestador_deep_agent_multimarca import (
    cargar_herramientas_mcp_locales,
    construir_supervisor_deep_agent_multimarca,
)


def _assert_pdf_valido(pdf_path_str: str) -> None:
    pdf_path = Path(pdf_path_str)
    assert pdf_path.exists(), f"No se encontró el PDF esperado: {pdf_path}"
    raw = pdf_path.read_bytes()
    assert raw.startswith(b"%PDF-"), f"El archivo {pdf_path} no tiene cabecera PDF válida."
    assert len(raw) > 1024, f"El PDF {pdf_path} parece incompleto ({len(raw)} bytes)."


def ejecutar_demo_multimarca() -> None:
    if mcp_srv.STORE_PATH.exists():
        mcp_srv.STORE_PATH.unlink()

    print("=" * 88)
    print(" PRUEBA E2E MULTIMARCA & MULTISEDE — DEEP AGENT + FASTMCP + FASTAPI + AGENTCORE")
    print("=" * 88)

    # --------------------------------------------------------------------------
    # 1. MARCA 1: EL MOCHICA DE DOÑA FRESIA (3 SEDES EN TRUJILLO)
    # --------------------------------------------------------------------------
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
        ["Salón San Martín - SA"],
    )
    mcp_srv.registrar_sede_y_salon(
        "dona-fresia",
        "centro",
        "Sede Centro Histórico",
        "Jr. Independencia 610",
        ["Salón Doña Fresia", "Salón Sol y Luna"],
    )
    mcp_srv.registrar_sede_y_salon(
        "dona-fresia",
        "la-merced",
        "Sede Urb. La Merced",
        "Calle Santa Mariana 146",
        ["Salón Dama de Cao"],
    )
    mcp_srv.subir_carta_marca(
        "dona-fresia",
        platos_json=[
            {
                "codigo_plato": "CUB-001",
                "nombre_plato": "Cubierto #01 (Causita, Asado de Res, Chicha)",
                "categoria": "Cubierto Corporativo",
                "precio_unitario": 52.50,
            },
            {
                "codigo_plato": "CUB-003",
                "nombre_plato": "Cubierto #03 (Pisco Sour, Leche de Tigre, Cabrito, Chicha)",
                "categoria": "Cubierto Corporativo",
                "precio_unitario": 55.50,
            },
        ],
    )

    store = mcp_srv._load_store()
    assert len(store["sedes"]["dona-fresia"]) == 3, "dona-fresia debe tener exactamente 3 sedes."
    print("[OK] Marca 1 'dona-fresia' registrada con 3 sedes y carta JSON.")

    # --------------------------------------------------------------------------
    # 2. MARCA 2: CEVICHERÍA LA MAR BRAVA (ONBOARDING CON CARGA MASIVA CSV)
    # --------------------------------------------------------------------------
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

    csv_mar_brava = (
        "codigo_plato,nombre_plato,categoria,precio_unitario,descripcion,disponible\n"
        "MAR-01,Menú Marino Ejecutivo (Ceviche + Arroz con Mariscos + Chicha),Paquete Corporativo,62.00,Incluye entrada y bebida,true\n"
        "MAR-02,Trío Norteño Premium (Ceviche + Chicharrón + Causa),Paquete Corporativo,74.50,Ideal eventos empresariales,true\n"
    )
    res_csv = mcp_srv.subir_carta_marca("la-mar-brava", carta_csv=csv_mar_brava)
    assert res_csv["platos_cargados"] == 2
    print(f"[OK] Marca 2 'la-mar-brava' registrada con carta CSV ({res_csv['platos_cargados']} platos).")

    # --------------------------------------------------------------------------
    # 3. FLUJO PARALELO EN LA MISMA FECHA/HORA SIN COLISIONES + 2 PDFs DISTINTOS
    # --------------------------------------------------------------------------
    local_tools = cargar_herramientas_mcp_locales()
    assert len(local_tools) == 12, f"Se esperaban 12 herramientas MCP, se encontraron {len(local_tools)}."

    cotizaciones_emitidas = {}
    pdfs_emitidos = {}
    for marca_id, sede_id, salon, cod, cant, cliente in [
        ("dona-fresia", "san-andres", "Salón San Martín - SA", "CUB-003", 15, "SRA. JESSICA URQUIZO"),
        ("la-mar-brava", "huanchaco", "Terraza Muelle", "MAR-01", 20, "EMPRESA PESQUERA DEL NORTE SAC"),
    ]:
        store = mcp_srv._load_store()
        sup = construir_supervisor_deep_agent_multimarca(
            marca_config=store["marcas"][marca_id],
            sedes_marca=list(store["sedes"][marca_id].values()),
            all_tools=local_tools,
        )
        if isinstance(sup, dict):
            assert sup["marca_id"] == marca_id
            assert set(sup["subagents"]) == {
                "agente_onboarding_carta",
                "agente_cotizador_multimarca",
                "agente_reservas_y_contratos",
            }
            assert sup["interrupt_on"] == {
                "registrar_reserva_multimarca": True,
                "emitir_pdf_contrato_multimarca": True,
            }

        cot_resp = mcp_srv.generar_cotizacion_multimarca(
            marca_id=marca_id,
            sede_id=sede_id,
            nombre_cliente=cliente,
            documento_identidad="20600112233",
            telefono_contacto="948000111",
            cantidad_comensales=cant,
            items_solicitados=[{"codigo_plato": cod, "cantidad": cant}],
            notas_especiales="Reserva corporativa validada por E2E.",
        )
        assert cot_resp["status"] == "ok", cot_resp
        cot = cot_resp["cotizacion"]
        cotizaciones_emitidas[marca_id] = cot

        disp = mcp_srv.verificar_disponibilidad_multisede(
            marca_id=marca_id,
            sede_id=sede_id,
            salon=salon,
            dia_reserva="2026-12-12",
            hora_inicio="13:00",
            hora_fin="16:30",
        )
        assert disp["disponible"] is True, f"No debería existir conflicto para {marca_id}/{sede_id}."

        res_resp = mcp_srv.registrar_reserva_multimarca(
            marca_id=marca_id,
            id_cotizacion=cot["id_cotizacion"],
            sede_id=sede_id,
            salon=salon,
            dia_reserva="2026-12-12",
            hora_inicio="13:00",
            hora_fin="16:30",
        )
        assert res_resp["status"] == "ok", res_resp
        res = res_resp["reserva"]

        pdf = mcp_srv.emitir_pdf_contrato_multimarca(
            marca_id=marca_id,
            id_cotizacion=cot["id_cotizacion"],
            plazo_horas_adelanto=24,
        )
        assert pdf["status"] == "ok", pdf
        _assert_pdf_valido(pdf["archivo_pdf"])
        pdfs_emitidos[marca_id] = pdf["archivo_pdf"]

        print(
            f" -> [{marca_id}] Sede '{res['sede_nombre']}' | Salón '{salon}' | "
            f"Total: S/ {cot['total_cotizacion']:.2f} | Adelanto: S/ {cot['monto_adelanto']:.2f} | "
            f"PDF: {pdf['archivo_pdf']} | DeepAgent: {type(sup).__name__}"
        )

    assert pdfs_emitidos["dona-fresia"] != pdfs_emitidos["la-mar-brava"]

    # --------------------------------------------------------------------------
    # 4. VALIDACIONES DE AISLAMIENTO MULTI-TENANT Y MULTISEDE
    # --------------------------------------------------------------------------
    # 4a. Mismo día/hora en OTRA sede de dona-fresia -> DISPONIBLE (sin interferencia)
    disp_otra_sede = mcp_srv.verificar_disponibilidad_multisede(
        "dona-fresia", "la-merced", "Salón Dama de Cao", "2026-12-12", "13:00", "16:30"
    )
    assert disp_otra_sede["disponible"] is True, "Otra sede de la misma marca debe estar libre."

    # 4b. Mismo día/hora en la MISMA sede y MISMO salón -> CONFLICTO BLOQUEADO
    disp_choque = mcp_srv.verificar_disponibilidad_multisede(
        "dona-fresia", "san-andres", "Salón San Martín - SA", "2026-12-12", "14:00", "17:00"
    )
    assert disp_choque["disponible"] is False and len(disp_choque["conflictos"]) == 1

    # 4c. Cotización cruzada entre marcas -> RECHAZADA
    cross_tenant = mcp_srv.registrar_reserva_multimarca(
        marca_id="la-mar-brava",
        id_cotizacion=cotizaciones_emitidas["dona-fresia"]["id_cotizacion"],
        sede_id="larco",
        salon="Salón Coral",
        dia_reserva="2026-12-15",
        hora_inicio="13:00",
        hora_fin="16:00",
    )
    assert cross_tenant["status"] == "error", "Una marca no puede reservar usando id_cotizacion de otra marca."

    # 4d. Plato de otra marca en cotización -> RECHAZADO
    cross_dish = mcp_srv.generar_cotizacion_multimarca(
        marca_id="la-mar-brava",
        sede_id="larco",
        nombre_cliente="Test Cross",
        documento_identidad="12345678",
        telefono_contacto="999000111",
        cantidad_comensales=5,
        items_solicitados=[{"codigo_plato": "CUB-003", "cantidad": 5}],
    )
    assert cross_dish["status"] == "error", "No debe permitir cotizar platos de otra marca."
    print("[OK] Aislamiento multi-tenant y multisede verificado (colisiones y cotizaciones cruzadas).")

    # --------------------------------------------------------------------------
    # 4e. VALIDACIÓN DE COMPILACIÓN REAL DE `create_deep_agent` (LangGraph)
    # --------------------------------------------------------------------------
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage
    from langgraph.graph.state import CompiledStateGraph

    store_now = mcp_srv._load_store()
    fake_llm = GenericFakeChatModel(messages=iter([AIMessage(content="ok")]))
    compiled_graph = construir_supervisor_deep_agent_multimarca(
        marca_config=store_now["marcas"]["dona-fresia"],
        sedes_marca=list(store_now["sedes"]["dona-fresia"].values()),
        all_tools=local_tools,
        model=fake_llm,
    )
    assert isinstance(compiled_graph, CompiledStateGraph), "Debe compilar un CompiledStateGraph real."
    assert compiled_graph.name == "supervisor_dona-fresia"
    print(f"[OK] Supervisor Deep Agent compilado como {type(compiled_graph).__name__} ({compiled_graph.name}).")

    # --------------------------------------------------------------------------
    # 5. VALIDACIÓN DE AMAZON BEDROCK AGENTCORE RUNTIME ENTRYPOINT
    # --------------------------------------------------------------------------
    ac_resp = asyncio.run(
        agentcore_invoke(
            payload={"marca_id": "dona-fresia", "sede_id": "centro", "mensaje": "Muéstrame la carta disponible"},
            context=SimpleNamespace(session_id="microvm-test-01"),
        )
    )
    assert ac_resp["thread_id"] == "dona-fresia:centro:microvm-test-01"
    assert ac_resp["observabilidad"]["cloudwatch_logged"] is True
    print(f"[OK] Bedrock AgentCore entrypoint validado (thread_id={ac_resp['thread_id']}).")

    # --------------------------------------------------------------------------
    # 6. VALIDACIÓN DE ENDPOINTS FASTAPI REST + DESCARGA PDF + CHAT
    # --------------------------------------------------------------------------
    from fastapi.testclient import TestClient

    from app_fastapi_multimarca import app as fastapi_app

    client = TestClient(fastapi_app)

    r_health = client.get("/health")
    assert r_health.status_code == 200 and r_health.json()["marcas_registradas"] == 2

    # POST /api/marcas -> crea nueva marca dinámica
    r_new_brand = client.post(
        "/api/marcas",
        json={
            "marca_id": "don-carlos-grill",
            "nombre_comercial": "Parrilladas Don Carlos",
            "ruc": "20611223344",
            "color_primario": "#1E3A8A",
            "color_acento": "#EA580C",
            "porcentaje_adelanto_default": 0.50,
            "cuenta_bancaria_default": "Interbank Soles 898-3001122334",
        },
    )
    assert r_new_brand.status_code == 200 and r_new_brand.json()["marca"]["marca_id"] == "don-carlos-grill"

    r_new_sede = client.post(
        "/api/marcas/don-carlos-grill/sedes",
        json={
            "sede_id": "golf",
            "nombre_sede": "Sede El Golf",
            "direccion": "Av. El Golf 310, Trujillo",
            "salones": ["Salón Parrillero VIP"],
            "zona_horaria": "America/Lima",
        },
    )
    assert r_new_sede.status_code == 200

    # POST /api/marcas/{marca_id}/carta/importar (CSV) -> reflejado en GET /carta
    r_csv = client.post(
        "/api/marcas/don-carlos-grill/carta/importar",
        json={
            "carta_csv": (
                "codigo_plato,nombre_plato,categoria,precio_unitario,descripcion,disponible\n"
                "PAR-01,Parrilla Ejecutiva 4 Cortes,Corporativo,78.00,Incluye chicha,true\n"
            )
        },
    )
    assert r_csv.status_code == 200 and r_csv.json()["platos_cargados"] == 1

    r_carta = client.get("/api/marcas/don-carlos-grill/carta")
    assert r_carta.status_code == 200 and len(r_carta.json()["platos"]) == 1

    # Cotizar -> Reservar en misma hora que dona-fresia (0 interferencia) -> Emitir y Descargar PDF
    r_cot = client.post(
        "/api/marcas/don-carlos-grill/cotizaciones",
        json={
            "sede_id": "golf",
            "nombre_cliente": "CONSTRUCTORA NORTE SAC",
            "documento_identidad": "20605556667",
            "telefono_contacto": "949111222",
            "cantidad_comensales": 12,
            "items_solicitados": [{"codigo_plato": "PAR-01", "cantidad": 12}],
        },
    )
    assert r_cot.status_code == 200
    cot_id_3 = r_cot.json()["cotizacion"]["id_cotizacion"]

    r_res = client.post(
        "/api/marcas/don-carlos-grill/reservas",
        json={
            "id_cotizacion": cot_id_3,
            "sede_id": "golf",
            "salon": "Salón Parrillero VIP",
            "dia_reserva": "2026-12-12",
            "hora_inicio": "13:00",
            "hora_fin": "16:30",
        },
    )
    assert r_res.status_code == 200

    r_pdf_emit = client.post(f"/api/marcas/don-carlos-grill/contratos/{cot_id_3}/pdf")
    assert r_pdf_emit.status_code == 200

    r_pdf_dl = client.get(f"/api/contratos/pdf/don-carlos-grill/{cot_id_3}")
    assert r_pdf_dl.status_code == 200
    assert r_pdf_dl.headers["content-type"] == "application/pdf"
    assert r_pdf_dl.content.startswith(b"%PDF-")

    r_chat = client.post(
        "/api/marcas/don-carlos-grill/chat",
        json={"mensaje": "¿Qué sedes tienen disponibles?", "sede_id": "golf", "session_id": "test-rest"},
    )
    assert r_chat.status_code == 200 and r_chat.json()["thread_id"] == "don-carlos-grill:golf:test-rest"

    # --------------------------------------------------------------------------
    # 7. VALIDACIÓN DE MÚLTIPLES AMBIENTES, CSV PROFORMA + COMPONENTES Y CUBIERTO PERSONALIZADO
    # --------------------------------------------------------------------------
    r_seed = client.post("/api/demo/seed")
    assert r_seed.status_code == 200

    # Agregar ambiente extra a un local existente
    r_amb = client.put(
        "/api/marcas/dona-fresia/sedes/san-andres/salones",
        json={"salones": ["Salón Privado Directorio - SA"], "reemplazar": False},
    )
    assert r_amb.status_code == 200
    assert "Salón Privado Directorio - SA" in r_amb.json()["sede"]["salones"]

    # Verificar carta oficial (12 cubiertos + 11 adicionales = 23) y 22 componentes
    r_df_carta = client.get("/api/marcas/dona-fresia/carta")
    assert r_df_carta.status_code == 200 and len(r_df_carta.json()["platos"]) == 23

    r_df_comp = client.get("/api/marcas/dona-fresia/componentes")
    assert r_df_comp.status_code == 200 and len(r_df_comp.json()["componentes"]) == 22

    # Calcular cubierto personalizado: APE-02 (9.00) + ENT-04 (13.00) + FON-06 (32.00) + BEB-01 (4.50) = 58.50
    r_calc = client.post(
        "/api/marcas/dona-fresia/componentes/calcular",
        json={
            "codigos_componentes": ["APE-02", "ENT-04", "FON-06", "BEB-01"],
            "nombre_personalizado": "Cubierto Personalizado Gerencia",
            "cantidad": 30,
        },
    )
    assert r_calc.status_code == 200
    cp = r_calc.json()["cubierto_personalizado"]
    assert cp["precio_unitario"] == 58.50 and cp["importe_total"] == 1755.00

    # Cotización mixta: CUB-03 (75 @ 55.50) + Personalizado (30 @ 58.50) + ADD-07 DJ (1 @ 400.00)
    r_mix = client.post(
        "/api/marcas/dona-fresia/cotizaciones",
        json={
            "sede_id": "la-merced",
            "nombre_cliente": "SRA. MARÍA VÁSQUEZ / DEYNER OCAS",
            "documento_identidad": "20481122334",
            "telefono_contacto": "973 415 533",
            "cantidad_comensales": 105,
            "motivo_evento": "CENA CORPORATIVA CLÍNICA SÁNCHEZ FERRER / SANNA",
            "notas_especiales": "PLATO BASE DORADO, MÚSICA DE FONDO,\nMESA PRINCIPAL POR DEFINIR\nMICRÓFONO INALÁMBRICO. MESA DE APOYO",
            "items_solicitados": [
                {"codigo_plato": "CUB-03", "cantidad": 75},
                {
                    "es_personalizado": True,
                    "nombre_personalizado": "Cubierto Personalizado Gerencia",
                    "codigos_componentes": ["APE-02", "ENT-04", "FON-06", "BEB-01"],
                    "cantidad": 30,
                },
                {"codigo_plato": "ADD-07", "cantidad": 1},
            ],
        },
    )
    assert r_mix.status_code == 200
    cot_mix = r_mix.json()["cotizacion"]
    assert cot_mix["total_cotizacion"] == round(75 * 55.50 + 30 * 58.50 + 400.00, 2)

    r_res_mix = client.post(
        "/api/marcas/dona-fresia/reservas",
        json={
            "id_cotizacion": cot_mix["id_cotizacion"],
            "sede_id": "la-merced",
            "salon": "Salón Eventos – LM",
            "dia_reserva": "2026-05-08",
            "hora_inicio": "12:00",
            "hora_fin": "17:00",
        },
    )
    assert r_res_mix.status_code == 200
    r_pdf_mix = client.post(f"/api/marcas/dona-fresia/contratos/{cot_mix['id_cotizacion']}/pdf")
    assert r_pdf_mix.status_code == 200
    _assert_pdf_valido(r_pdf_mix.json()["archivo_pdf"])
    print(f"[OK] Cubierto personalizado + predefinido + adicional validado -> PDF: {r_pdf_mix.json()['archivo_pdf']}")

    print("[OK] Todos los endpoints FastAPI (marcas, sedes, CSV, cotización, reserva, PDF, chat) pasaron con 0 errores.")
    print("=" * 88)
    print(" SUITE E2E COMPLETADA EXITOSAMENTE — 0 ERRORES")
    print("=" * 88)


if __name__ == "__main__":
    ejecutar_demo_multimarca()
