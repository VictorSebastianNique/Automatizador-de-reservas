#!/usr/bin/env python3
"""
Entrypoint de Producción para Amazon Bedrock AgentCore Runtime.

Expone el Supervisor Deep Agent Multimarca y Multisede dentro de microVMs aisladas
por sesión (`BedrockAgentCoreApp`):
- Aislamiento de sesión por `thread_id = "{marca_id}:{sede_id}:{session_id}"`.
- Persistencia de checkpoints con Amazon Bedrock AgentCore Memory (`AGENTCORE_MEMORY_ID`)
  y fallback automático a `InMemorySaver` en desarrollo local.
- Integración de herramientas FastMCP a través de Amazon Bedrock AgentCore Gateway
  (`AGENTCORE_GATEWAY_URL`) usando `MultiServerMCPClient`.
- Observabilidad dual: logs estructurados JSON para Amazon CloudWatch + trazas LangSmith.
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from typing import Any, Dict, Optional

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

try:
    from bedrock_agentcore.runtime import BedrockAgentCoreApp

    AGENTCORE_SDK_AVAILABLE = True
except ImportError:
    AGENTCORE_SDK_AVAILABLE = False

    class BedrockAgentCoreApp:  # type: ignore[no-redef]
        """Shim liviano para pruebas locales si `bedrock-agentcore` no está instalado."""

        def __init__(self) -> None:
            self._handler = None

        def entrypoint(self, fn):
            self._handler = fn
            return fn

        def run(self, host: str = "0.0.0.0", port: int = 8080) -> None:
            raise RuntimeError(
                "Instale 'bedrock-agentcore' (pip install bedrock-agentcore) para ejecutar el runtime AWS."
            )

from langgraph.checkpoint.memory import InMemorySaver

import mcp_multimarca_server as mcp_srv
from orquestador_deep_agent_multimarca import (
    cargar_herramientas_mcp_gateway,
    ejecutar_turno_supervisor,
)

# ==============================================================================
# OBSERVABILIDAD DUAL: CLOUDWATCH (JSON ESTRUCTURADO) + LANGSMITH
# ==============================================================================
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(message)s")
cw_logger = logging.getLogger("agentcore.multimarca")


def _emit_cloudwatch_metric(event: str, **fields: Any) -> None:
    record = {
        "service": "plataforma-reservas-multimarca",
        "runtime": "bedrock-agentcore",
        "event": event,
        "aws_region": os.getenv("AWS_REGION", "us-east-1"),
        "langsmith_project": os.getenv("LANGCHAIN_PROJECT", "Plataforma-Multimarca-DeepAgent-MCP"),
        **fields,
    }
    cw_logger.info(json.dumps(record, ensure_ascii=False))


def _configure_langsmith_env() -> bool:
    api_key = os.getenv("LANGSMITH_API_KEY", "").strip()
    if api_key and api_key != "tu_langsmith_key_aqui":
        os.environ.setdefault("LANGCHAIN_TRACING_V2", "true")
        os.environ.setdefault("LANGSMITH_TRACING", "true")
        os.environ.setdefault("LANGCHAIN_PROJECT", "Plataforma-Multimarca-DeepAgent-MCP")
        return True
    return False


# ==============================================================================
# CHECKPOINTER PERSISTENTE: BEDROCK AGENTCORE MEMORY (CON FALLBACK LOCAL)
# ==============================================================================
def construir_checkpointer_agentcore() -> Any:
    """
    Inicializa el checkpointer persistente de Amazon Bedrock AgentCore Memory
    cuando `AGENTCORE_MEMORY_ID` está configurado; en desarrollo local usa `InMemorySaver`.
    """
    memory_id = os.getenv("AGENTCORE_MEMORY_ID", "").strip()
    region = os.getenv("AWS_REGION", "us-east-1")
    if not memory_id:
        return InMemorySaver()

    try:
        from langgraph_checkpoint_aws.agentcore.saver import AgentCoreMemorySaver  # type: ignore[import-not-found]

        return AgentCoreMemorySaver(memory_id=memory_id, region_name=region)
    except Exception as exc:
        _emit_cloudwatch_metric(
            "checkpointer_fallback",
            memory_id=memory_id,
            reason=f"AgentCoreMemorySaver no disponible ({exc}); usando InMemorySaver",
        )
        return InMemorySaver()


app = BedrockAgentCoreApp()
_CHECKPOINTER = construir_checkpointer_agentcore()
_LANGSMITH_ENABLED = _configure_langsmith_env()


def _resolve_session_id(payload: Dict[str, Any], context: Any) -> str:
    ctx_session = getattr(context, "session_id", None)
    if ctx_session:
        return str(ctx_session)
    if payload.get("session_id"):
        return str(payload["session_id"])
    return uuid.uuid4().hex[:12]


@app.entrypoint
async def invoke(payload: Dict[str, Any], context: Any = None) -> Dict[str, Any]:
    """
    Punto de entrada principal del microVM en Bedrock AgentCore Runtime.

    Payload esperado:
    {
      "marca_id": "dona-fresia",
      "sede_id": "san-andres",            # opcional
      "mensaje": "Cotiza 15 cubiertos...",
      "session_id": "sess-001",           # opcional (fallback a context.session_id)
      "thread_id": "...",                 # opcional (default: "{marca_id}:{sede_id}:{session_id}")
      "resume_decision": {"approved": true} # opcional para reanudar pausas HITL 1 / HITL 2
    }
    """
    t0 = time.perf_counter()
    marca_id = str(payload.get("marca_id", "")).strip()
    if not marca_id:
        return {"status": "error", "error": "El campo obligatorio `marca_id` no fue proporcionado."}

    store = mcp_srv._load_store()
    try:
        marca_cfg = mcp_srv._validar_marca(store, marca_id)
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}

    marca_slug = marca_cfg["marca_id"]
    sedes = list(store["sedes"].get(marca_slug, {}).values())
    sede_id = str(payload.get("sede_id") or (sedes[0]["sede_id"] if sedes else "general")).strip()
    session_id = _resolve_session_id(payload, context)
    thread_id = payload.get("thread_id") or f"{marca_slug}:{sede_id}:{session_id}"
    mensaje = str(payload.get("mensaje", "")).strip()
    resume_decision: Optional[Dict[str, Any]] = payload.get("resume_decision")

    _emit_cloudwatch_metric(
        "invoke_started",
        marca_id=marca_slug,
        sede_id=sede_id,
        session_id=session_id,
        thread_id=thread_id,
        gateway_configured=bool(os.getenv("AGENTCORE_GATEWAY_URL", "").strip()),
        memory_configured=bool(os.getenv("AGENTCORE_MEMORY_ID", "").strip()),
        langsmith_enabled=_LANGSMITH_ENABLED,
    )

    tools = await cargar_herramientas_mcp_gateway(os.getenv("AGENTCORE_GATEWAY_URL"))
    result = await ejecutar_turno_supervisor(
        marca_id=marca_slug,
        sede_id=sede_id,
        session_id=session_id,
        thread_id=thread_id,
        mensaje=mensaje,
        all_tools=tools,
        checkpointer=_CHECKPOINTER,
        resume_decision=resume_decision,
        habilitar_hitl=bool(payload.get("habilitar_hitl", True)),
    )

    latency_ms = round((time.perf_counter() - t0) * 1000, 2)
    _emit_cloudwatch_metric(
        "invoke_completed",
        marca_id=marca_slug,
        sede_id=sede_id,
        session_id=session_id,
        thread_id=thread_id,
        status=result.get("status"),
        mode=result.get("mode"),
        latency_ms=latency_ms,
    )

    return {
        "respuesta": result.get("respuesta", ""),
        "thread_id": result.get("thread_id", thread_id),
        "marca_id": marca_slug,
        "sede_id": sede_id,
        "status": result.get("status", "ok"),
        "mode": result.get("mode"),
        "todos": result.get("todos", []),
        "hitl_interrupt": result.get("hitl_interrupt"),
        "observabilidad": {
            "cloudwatch_logged": True,
            "langsmith_enabled": _LANGSMITH_ENABLED,
            "latency_ms": latency_ms,
        },
    }


if __name__ == "__main__":
    app.run()
