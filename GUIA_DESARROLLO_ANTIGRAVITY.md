# Especificación Técnica y Handoff para Antigravity — Plataforma Multimarca y Multisede (Deep Agents + FastMCP + Bedrock AgentCore)

Este documento contiene toda la especificación, estructura de archivos, contratos de herramientas, dependencias y el prompt maestro listo para entregar a **Antigravity** y ejecutar el desarrollo completo del sistema.

## 1. Prompt Maestro para Antigravity (Copiar y Pegar)

```
Actúa como Arquitecto Senior de IA y Backend Python. Vamos a construir y desplegar la plataforma SaaS Multimarca y Multisede de automatización de cotizaciones, reservas de salones y emisión de contratos PDF usando LangChain Deep Agents (`create_deep_agent`), FastMCP, FastAPI y Amazon Bedrock AgentCore Runtime.

Usa como base los archivos del paquete `sistema_reservas_multimarca_multisede.zip` (si están en el workspace) o créalos siguiendo exactamente esta arquitectura:

1. Servidor FastMCP Multi-Tenant (`mcp_multimarca_server.py`):
   - Aislamiento estricto por `marca_id` y `sede_id`.
   - Onboarding de marcas (`registrar_marca_restaurante`) con RUC, colores hexadecimales, moneda, % de adelanto, IGV y cuenta bancaria.
   - Gestión multisede (`registrar_sede_y_salon`) con dirección, lista de salones, `calendar_id` y zona horaria (`America/Lima`).
   - Carga masiva de cartas en JSON o CSV (`subir_carta_marca`).
   - Flujo transaccional: `generar_cotizacion_multimarca` -> `verificar_disponibilidad_multisede` -> `registrar_reserva_multimarca` (exige `id_cotizacion` previo) -> `emitir_pdf_contrato_multimarca` (PDF con ReportLab usando el branding de la marca).
   - Conectar persistencia productiva con Google Sheets API v4 / PostgreSQL y Google Calendar API v3 (manteniendo fallback local JSON para desarrollo).

2. Orquestador Supervisor Deep Agent (`orquestador_deep_agent_multimarca.py`):
   - Implementar con `create_deep_agent` (`deepagents` SDK), `TodoListMiddleware` (`write_todos`), `StateBackend` (`ls`, `read_file`, `write_file`), `SubAgentMiddleware` (`task` con `mode="isolated"`) y `interrupt_on` para HITL 1 (aprobación de cotización antes de bloquear salón) y HITL 2 (validación del adelanto antes de emitir PDF).
   - Parametrizar `PROMPT_TEMPLATE_SUPERVISOR_MULTIMARCA` y los `ChatPromptTemplate` de los 3 subagentes (`agente_onboarding_carta`, `agente_cotizador_multimarca`, `agente_reservas_y_contratos`).

3. Backend API REST (`app_fastapi_multimarca.py`) y Frontend Web (`panel_multimarca_multisede.html`):
   - Endpoints REST para alta de marcas, sedes, importación CSV de cartas, cotización, reserva, descarga de PDF y chat con el Supervisor Deep Agent.
   - Conectar el frontend minimalista con la API REST para que al cambiar de marca se actualice el tema visual, las sedes y la carta en tiempo real.

4. Despliegue en Amazon Bedrock AgentCore Runtime (`agentcore_entrypoint.py`):
   - Exponer el Supervisor Deep Agent mediante `BedrockAgentCoreApp` aislando cada `thread_id` (`{marca_id}:{sede_id}:{session_id}`) en su microVM.
   - Integrar `AgentCore Memory` como checkpointer persistente y `AgentCore Gateway` para el servidor FastMCP, manteniendo observabilidad dual con CloudWatch y LangSmith.

5. Verificación:
   - Ejecutar `probar_sistema_multimarca.py` validando 2 marcas distintas en paralelo (`dona-fresia` con 3 sedes y `la-mar-brava` con carta cargada por CSV) sin colisiones de agenda y generando sus respectivos contratos PDF.

```

## 2. Estructura de Carpetas del Proyecto

```
plataforma-reservas-multimarca/
├── agentcore_entrypoint.py               # Entrypoint para Amazon Bedrock AgentCore Runtime
├── app_fastapi_multimarca.py             # API REST FastAPI + Swagger (/docs)
├── mcp_multimarca_server.py              # Servidor FastMCP multi-tenant (Sheets, Calendar, PDF)
├── orquestador_deep_agent_multimarca.py  # Supervisor Deep Agent + 3 Subagentes + Prompts
├── panel_multimarca_multisede.html       # Frontend minimalista con tema dinámico por marca
├── probar_sistema_multimarca.py          # Suite de pruebas E2E multimarca y multisede
├── requirements.txt                      # Dependencias Python fijadas
└── .env.example                          # Variables de entorno (LLM, AWS, Google, LangSmith)

```

## 3. Dependencias (`requirements.txt`) y Entorno (`.env.example`)

### `requirements.txt`

```
langchain>=0.3.20
langchain-core>=0.3.40
langgraph>=0.3.0
deepagents>=0.1.0
langchain-mcp-adapters>=0.1.0
mcp>=1.3.0
fastapi>=0.115.0
uvicorn[standard]>=0.32.0
pydantic>=2.9.0
reportlab>=4.2.0
langsmith>=0.3.0
gspread>=6.1.0
google-api-python-client>=2.150.0
google-auth>=2.35.0
boto3>=1.35.0
bedrock-agentcore>=0.1.0

```

### `.env.example`

```
# Modelo LLM principal
LANGCHAIN_LLM_MODEL=google_genai:gemini-2.5-pro
GOOGLE_API_KEY=tu_api_key_aqui

# Observabilidad LangSmith
LANGCHAIN_TRACING_V2=true
LANGSMITH_TRACING=true
LANGCHAIN_PROJECT=Plataforma-Multimarca-DeepAgent-MCP
LANGCHAIN_ENDPOINT=https://api.smith.langchain.com
LANGSMITH_API_KEY=tu_langsmith_key_aqui

# Google Workspace (Opcional en modo local; obligatorio en producción)
GOOGLE_APPLICATION_CREDENTIALS=./service_account.json
GOOGLE_SHEET_ID=
GOOGLE_CALENDAR_ID=primary

# Amazon Bedrock AgentCore Runtime (Producción AWS)
AWS_REGION=us-east-1
AGENTCORE_MEMORY_ID=
AGENTCORE_GATEWAY_URL=

```

## 4. Contratos de Herramientas MCP (`mcp_multimarca_server.py`)

| Herramienta MCP | Subagente Consumidor | Parámetros Clave | Regla de Negocio / Salida | 
| ----- | ----- | ----- | ----- | 
| `registrar_marca_restaurante` | `agente_onboarding_carta` | `marca_id`, `nombre_comercial`, `ruc`, `color_primario`, `porcentaje_adelanto_default`, `cuenta_bancaria_default` | Crea o actualiza el tenant de marca y su configuración fiscal y visual. | 
| `registrar_sede_y_salon` | `agente_onboarding_carta` | `marca_id`, `sede_id`, `nombre_sede`, `direccion`, `salones`, `zona_horaria` | Asocia locales físicos, salones y calendarios independientes por marca. | 
| `subir_carta_marca` | `agente_onboarding_carta` | `marca_id`, `platos_json`, `carta_csv`, `reemplazar_carta` | Importa platos individuales o cartas completas desde CSV/JSON. | 
| `listar_carta_marca` | `agente_cotizador_multimarca` | `marca_id`, `categoria` | Retorna únicamente los platos activos pertenecientes a `marca_id`. | 
| `generar_cotizacion_multimarca` | `agente_cotizador_multimarca` | `marca_id`, `sede_id`, `nombre_cliente`, `cantidad_comensales`, `items_solicitados` | Calcula subtotal, IGV, total y adelanto según reglas de la marca; emite `id_cotizacion`. | 
| `verificar_disponibilidad_multisede` | `agente_reservas_y_contratos` | `marca_id`, `sede_id`, `salon`, `dia_reserva`, `hora_inicio`, `hora_fin` | Valida choques de horario filtrando por `marca_id + sede_id + salon`. | 
| `registrar_reserva_multimarca` | `agente_reservas_y_contratos` | `marca_id`, `id_cotizacion`, `sede_id`, `salon`, `dia_reserva`, `hora_inicio`, `hora_fin` | Protegida por **HITL 1** (`interrupt_on`); exige `id_cotizacion` válido. | 
| `emitir_pdf_contrato_multimarca` | `agente_reservas_y_contratos` | `marca_id`, `id_cotizacion`, `plazo_horas_adelanto` | Protegida por **HITL 2** (`interrupt_on`); genera PDF ReportLab con el color y RUC de la marca. | 

## 5. Adaptación a Amazon Bedrock AgentCore Runtime (`agentcore_entrypoint.py`)

Para ejecutar el orquestador en AWS sobre microVMs aisladas por sesión, Antigravity debe crear `agentcore_entrypoint.py` siguiendo este patrón:

```
from bedrock_agentcore.runtime import BedrockAgentCoreApp
from langchain_core.messages import HumanMessage
from orquestador_deep_agent_multimarca import construir_supervisor_deep_agent_multimarca
import mcp_multimarca_server as mcp_srv

app = BedrockAgentCoreApp()

@app.entrypoint
async def invoke(payload: dict, context):
    marca_id = payload["marca_id"]
    thread_id = payload.get("thread_id", f"{marca_id}:{context.session_id}")
    store = mcp_srv._load_store()
    marca_cfg = store["marcas"][marca_id]
    sedes = list(store["sedes"].get(marca_id, {}).values())

    # En producción, obtener `tools` vía AgentCore Gateway / MultiServerMCPClient
    agent = construir_supervisor_deep_agent_multimarca(marca_cfg, sedes, all_tools=[])
    result = await agent.ainvoke(
        {"messages": [HumanMessage(content=payload["mensaje"])]},
        config={"configurable": {"thread_id": thread_id}},
    )
    return {"respuesta": result["messages"][-1].content, "thread_id": thread_id}

if __name__ == "__main__":
    app.run()

```

## 6. Comandos de Arranque y Criterios de Aceptación

1. **Prueba automatizada multimarca (debe pasar con 0 errores y emitir 2 PDFs distintos):**

   ```
   python3 probar_sistema_multimarca.py
   
   ```

2. **Levantar API REST + Swagger UI:**

   ```
   uvicorn app_fastapi_multimarca:app --reload --port 8000
   
   ```

3. **Validar endpoints clave:**

   * `POST /api/marcas` crea cualquier nueva marca y la devuelve activa.

   * `POST /api/marcas/{marca_id}/carta/importar` carga una carta en CSV y la refleja de inmediato en `GET /api/marcas/{marca_id}/carta`.

   * `POST /api/marcas/{marca_id}/reservas` bloquea horarios por sede sin interferir con otras marcas ni otras sedes de la misma marca.