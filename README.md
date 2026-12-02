# Plataforma SaaS Multimarca y Multisede — Deep Agents + FastMCP + Bedrock AgentCore

Plataforma multi-tenant para automatización de cartas, cotizaciones, verificación de disponibilidad multisede, reservas de salones con pausas Human-in-the-Loop (HITL 1 y HITL 2) y emisión de contratos PDF personalizados con el branding de cada marca gastronómica.

## Arquitectura del Proyecto

```
├── agentcore_entrypoint.py               # Entrypoint Amazon Bedrock AgentCore Runtime (microVMs + Memory + Gateway)
├── app_fastapi_multimarca.py             # API REST FastAPI + Swagger (/docs) + Panel Web (/)
├── mcp_multimarca_server.py              # Servidor FastMCP multi-tenant (PostgreSQL / Google Sheets / Calendar / ReportLab PDF)
├── orquestador_deep_agent_multimarca.py  # Supervisor Deep Agent (`create_deep_agent`) + 3 Subagentes aislados + HITL
├── panel_multimarca_multisede.html       # Frontend minimalista conectado en tiempo real a la API REST
├── probar_sistema_multimarca.py          # Suite E2E multimarca, multisede, PDF, AgentCore y FastAPI
├── requirements.txt                      # Dependencias Python
└── .env.example                          # Plantilla de variables de entorno
```

## Configuración Rápida

1. Copie `.env.example` a `.env` y complete sus claves (`GOOGLE_API_KEY`, `LANGSMITH_API_KEY`, credenciales opcionales de Google Workspace / PostgreSQL / AWS Bedrock AgentCore).
2. Instale dependencias en un entorno virtual Python 3.11+:
   ```bash
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```
3. Ejecute la suite de verificación E2E:
   ```bash
   python probar_sistema_multimarca.py
   ```
4. Levante la API REST + Panel Web + Swagger UI:
   ```bash
   uvicorn app_fastapi_multimarca:app --reload --port 8000
   ```
   - Panel Web Multimarca: `http://localhost:8000/`
   - Swagger UI: `http://localhost:8000/docs`
   - Healthcheck: `http://localhost:8000/health`

## Endpoints Clave

| Método | Ruta | Descripción |
| :--- | :--- | :--- |
| `GET` | `/api/marcas` | Lista todas las marcas activas con sus sedes y conteo de platos. |
| `POST` | `/api/marcas` | Registra o actualiza una marca gastronómica (RUC, colores, IGV, adelanto, cuenta). |
| `POST` | `/api/marcas/{marca_id}/sedes` | Registra una sede física con salones, `calendar_id` y zona horaria. |
| `POST` | `/api/marcas/{marca_id}/carta/importar` | Importa la carta en JSON o CSV (`reemplazar_carta` opcional). |
| `GET` | `/api/marcas/{marca_id}/carta` | Retorna los platos activos pertenecientes exclusivamente a `marca_id`. |
| `POST` | `/api/marcas/{marca_id}/cotizaciones` | Genera `id_cotizacion` con subtotal, IGV, total y adelanto. |
| `POST` | `/api/marcas/{marca_id}/disponibilidad` | Valida choques horarios aislados por `marca_id + sede_id + salon`. |
| `POST` | `/api/marcas/{marca_id}/reservas` | Bloquea el salón exigiendo un `id_cotizacion` válido (HITL 1). |
| `POST` | `/api/marcas/{marca_id}/contratos/{id_cotizacion}/pdf` | Emite el contrato PDF con ReportLab y branding de la marca (HITL 2). |
| `GET` | `/api/contratos/pdf/{marca_id}/{id_cotizacion}` | Descarga el PDF generado. |
| `POST` | `/api/marcas/{marca_id}/chat` | Interactúa con el Supervisor Deep Agent aislado por `thread_id`. |

## Despliegue en Amazon Bedrock AgentCore Runtime

Configure `AWS_REGION`, `AGENTCORE_MEMORY_ID` y `AGENTCORE_GATEWAY_URL`, y ejecute `agentcore_entrypoint.py` mediante `BedrockAgentCoreApp`. Cada sesión queda aislada por `thread_id = "{marca_id}:{sede_id}:{session_id}"` con trazabilidad dual en Amazon CloudWatch y LangSmith.
