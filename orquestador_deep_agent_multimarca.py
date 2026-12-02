#!/usr/bin/env python3
"""
Orquestador Deep Agent Multimarca y Multisede (`create_deep_agent` + LangGraph + FastMCP).

Generaliza la arquitectura del Supervisor Deep Agent para operar con cualquier marca
registrada (`marca_id`) y cualquiera de sus sedes (`sede_id`):
- `create_deep_agent` (`deepagents` SDK)
- `TodoListMiddleware` (`write_todos`)
- `StateBackend` (`ls`, `read_file`, `write_file`)
- `SubAgentMiddleware` (`task` con `mode="isolated"`) para 3 subagentes especializados:
  1. `agente_onboarding_carta`
  2. `agente_cotizador_multimarca`
  3. `agente_reservas_y_contratos`
- `interrupt_on` para HITL 1 (aprobación de cotización antes de bloquear salón) y
  HITL 2 (validación del adelanto antes de emitir PDF).
- Compatible con checkpointer local (`InMemorySaver`) y productivo (`AgentCore Memory`).
"""

from __future__ import annotations

import inspect
import logging
import os
from typing import Any, Dict, List, Optional

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

logger = logging.getLogger("orquestador_deep_agent_multimarca")

try:
    from langchain_core.messages import HumanMessage
    from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder, PromptTemplate
    from langchain_core.tools import StructuredTool
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command

    LANGCHAIN_CORE_AVAILABLE = True
except ImportError:
    LANGCHAIN_CORE_AVAILABLE = False

    class HumanMessage:  # type: ignore[no-redef]
        def __init__(self, content: str) -> None:
            self.content = content

    class PromptTemplate:  # type: ignore[no-redef]
        def __init__(self, template: str) -> None:
            self.template = template

        @classmethod
        def from_template(cls, template: str) -> "PromptTemplate":
            return cls(template=template)

        def format(self, **kwargs: Any) -> str:
            return self.template.format(**kwargs)

    class MessagesPlaceholder:  # type: ignore[no-redef]
        def __init__(self, variable_name: str, optional: bool = False) -> None:
            self.variable_name = variable_name
            self.optional = optional

    class ChatPromptTemplate:  # type: ignore[no-redef]
        def __init__(self, messages: List[Any]) -> None:
            self.messages = messages

        @classmethod
        def from_messages(cls, messages: List[Any]) -> "ChatPromptTemplate":
            return cls(messages=messages)

        def format(self, **kwargs: Any) -> str:
            return "\n".join(
                f"[{m[0].upper()}]: {m[1].format(**kwargs)}"
                for m in self.messages
                if isinstance(m, tuple) and len(m) == 2
            )

    class StructuredTool:  # type: ignore[no-redef]
        def __init__(self, name: str, func: Any, description: str = "") -> None:
            self.name = name
            self.func = func
            self.description = description

        @classmethod
        def from_function(cls, func: Any, name: Optional[str] = None, description: Optional[str] = None) -> "StructuredTool":
            return cls(name=name or func.__name__, func=func, description=description or (func.__doc__ or ""))

    class InMemorySaver:  # type: ignore[no-redef]
        pass

    class Command:  # type: ignore[no-redef]
        def __init__(self, resume: Any = None) -> None:
            self.resume = resume


try:
    from deepagents import create_deep_agent
    from deepagents.backends import StateBackend

    try:
        from langchain.agents.middleware import TodoListMiddleware
    except ImportError:
        try:
            from deepagents.middleware import TodoListMiddleware  # type: ignore[attr-defined]
        except ImportError:
            TodoListMiddleware = None  # type: ignore[assignment]

    try:
        from deepagents.middleware.subagents import SubAgentMiddleware
    except ImportError:
        SubAgentMiddleware = None  # type: ignore[assignment]

    DEEPAGENTS_SDK_AVAILABLE = True
except ImportError:
    DEEPAGENTS_SDK_AVAILABLE = False
    TodoListMiddleware = None  # type: ignore[assignment]
    SubAgentMiddleware = None  # type: ignore[assignment]


DEFAULT_MODEL = os.getenv("LANGCHAIN_LLM_MODEL", "google_genai:gemini-2.5-pro")

# ==============================================================================
# PLANTILLAS DE PROMPTS PARAMETRIZADAS PARA CUALQUIER MARCA Y SEDE
# ==============================================================================
PROMPT_TEMPLATE_SUPERVISOR_MULTIMARCA = PromptTemplate.from_template(
    "Eres el Supervisor Deep Agent de la marca gastronómica '{nombre_comercial}' (ID: {marca_id}, RUC: {ruc}).\n"
    "Moneda: {moneda} | IGV: {igv_porcentaje}% | Regla de adelanto: {porcentaje_adelanto}% a la firma.\n"
    "Cuenta bancaria oficial: {cuenta_bancaria}\n"
    "Sedes y salones habilitados:\n{sedes_resumen}\n\n"
    "Reglas de aislamiento multi-tenant:\n"
    "- NUNCA mezcles platos, tarifas, sedes ni agendas de otra marca distinta a `{marca_id}`.\n"
    "- Usa `write_todos` para planificar y hacer seguimiento del flujo completo.\n"
    "- Usa los archivos efímeros del `StateBackend` (`ls`, `read_file`, `write_file`) para guardar borradores de cotizaciones.\n\n"
    "Flujo obligatorio:\n"
    "1. Planifica con `write_todos` (cotización -> HITL 1 -> reserva de sede/salón -> HITL 2 -> contrato PDF).\n"
    "2. Delega en `agente_onboarding_carta` (`task`, modo `isolated`) si el usuario desea registrar marcas, sedes o subir/actualizar cartas (CSV/JSON).\n"
    "3. Delega en `agente_cotizador_multimarca` (`task`, modo `isolated`) para consultar la carta y emitir `id_cotizacion` usando solo platos de `{marca_id}`.\n"
    "4. Delega en `agente_reservas_y_contratos` (`task`, modo `isolated`) para verificar disponibilidad en la sede elegida, bloquear "
    "el salón tras la aprobación del cliente (pausa HITL 1 en `registrar_reserva_multimarca`) y emitir el Contrato PDF con branding de `{nombre_comercial}` "
    "tras validar el adelanto (pausa HITL 2 en `emitir_pdf_contrato_multimarca`)."
)

CHAT_PROMPT_SUBAGENTE_CARTA = ChatPromptTemplate.from_messages([
    (
        "system",
        "Eres el Subagente de Onboarding y Cartas (`agente_onboarding_carta`) para la marca `{marca_id}` ({nombre_comercial}). "
        "Puedes registrar nuevas marcas (`registrar_marca_restaurante`), agregar sedes y salones (`registrar_sede_y_salon`), "
        "listar tenants (`listar_marcas_y_sedes`) y cargar cartas completas en JSON o CSV (`subir_carta_marca`). "
        "Valida siempre que los precios sean numéricos y el `marca_id` coincida con el tenant solicitado.",
    ),
    MessagesPlaceholder(variable_name="messages", optional=True),
])

CHAT_PROMPT_SUBAGENTE_COTIZADOR_MULTI = ChatPromptTemplate.from_messages([
    (
        "system",
        "Eres el Subagente Cotizador Multimarca (`agente_cotizador_multimarca`) para la marca `{marca_id}` ({nombre_comercial}). "
        "Consulta exclusivamente la carta activa (`listar_carta_marca`) y el desglose de componentes (`listar_componentes_marca`) de `{marca_id}`. "
        "Si el cliente desea un cubierto a medida, calcula su precio exacto con `calcular_cubierto_personalizado`. "
        "Genera cotizaciones formales (`generar_cotizacion_multimarca`) combinando cubiertos predefinidos, cubiertos personalizados y servicios adicionales, "
        "respetando la sede, moneda ({moneda}), IGV y porcentaje de adelanto propios de la marca. "
        "Devuelve siempre el `id_cotizacion`, el desglose de ítems, subtotal, IGV, total y adelanto.",
    ),
    MessagesPlaceholder(variable_name="messages", optional=True),
])

CHAT_PROMPT_SUBAGENTE_RESERVAS_MULTI = ChatPromptTemplate.from_messages([
    (
        "system",
        "Eres el Subagente de Reservas Multisede y Contratos (`agente_reservas_y_contratos`) para la marca `{marca_id}` ({nombre_comercial}). "
        "1) Verifica disponibilidad aislada por `marca_id` + `sede_id` + `salon` (`verificar_disponibilidad_multisede`). "
        "2) Registra la reserva (`registrar_reserva_multimarca`) exigiendo siempre un `id_cotizacion` válido (protegida por HITL 1). "
        "3) Emite el Contrato PDF con la identidad visual y RUC de `{nombre_comercial}` (`emitir_pdf_contrato_multimarca`, protegida por HITL 2).",
    ),
    MessagesPlaceholder(variable_name="messages", optional=True),
])

HITL_INTERRUPT_MAP: Dict[str, bool] = {
    "registrar_reserva_multimarca": True,
    "emitir_pdf_contrato_multimarca": True,
}


# ==============================================================================
# CARGADORES DE HERRAMIENTAS MCP (LOCAL Y AGENTCORE GATEWAY / REMOTO)
# ==============================================================================
def cargar_herramientas_mcp_locales() -> List[Any]:
    """Envuelve las herramientas FastMCP locales como LangChain StructuredTools."""
    import mcp_multimarca_server as mcp_srv

    funciones = [
        mcp_srv.registrar_marca_restaurante,
        mcp_srv.registrar_sede_y_salon,
        mcp_srv.subir_carta_marca,
        mcp_srv.subir_componentes_marca,
        mcp_srv.listar_marcas_y_sedes,
        mcp_srv.listar_carta_marca,
        mcp_srv.listar_componentes_marca,
        mcp_srv.calcular_cubierto_personalizado,
        mcp_srv.generar_cotizacion_multimarca,
        mcp_srv.verificar_disponibilidad_multisede,
        mcp_srv.registrar_reserva_multimarca,
        mcp_srv.emitir_pdf_contrato_multimarca,
    ]
    return [StructuredTool.from_function(func=fn, name=fn.__name__, description=(fn.__doc__ or fn.__name__)) for fn in funciones]


async def cargar_herramientas_mcp_gateway(gateway_url: Optional[str] = None) -> List[Any]:
    """
    Carga herramientas desde Amazon Bedrock AgentCore Gateway (streamable_http/sse)
    mediante `langchain-mcp-adapters`. Si no está configurado o falla, hace fallback
    limpio a las herramientas locales de `mcp_multimarca_server.py`.
    """
    url = (gateway_url or os.getenv("AGENTCORE_GATEWAY_URL", "")).strip()
    if not url:
        return cargar_herramientas_mcp_locales()

    try:
        from langchain_mcp_adapters.client import MultiServerMCPClient

        client = MultiServerMCPClient(
            {
                "restaurante_multimarca": {
                    "url": url,
                    "transport": "streamable_http",
                }
            }
        )
        tools = await client.get_tools()
        if tools:
            return tools
    except Exception as exc:
        logger.warning("Fallback desde AgentCore Gateway (%s) a herramientas MCP locales: %s", url, exc)

    return cargar_herramientas_mcp_locales()


# ==============================================================================
# CONSTRUCCIÓN DE SUBAGENTES Y SUPERVISOR DEEP AGENT
# ==============================================================================
def construir_subagentes_multimarca(
    all_tools: List[Any],
    marca_config: Optional[Dict[str, Any]] = None,
    habilitar_hitl: bool = True,
) -> List[Dict[str, Any]]:
    """Construye la especificación de los 3 subagentes aislados (`mode='isolated'`)."""
    tools_by_name = {getattr(t, "name", getattr(t, "__name__", "")): t for t in all_tools}
    ctx = {
        "marca_id": (marca_config or {}).get("marca_id", "tenant"),
        "nombre_comercial": (marca_config or {}).get("nombre_comercial", "Marca Gastronómica"),
        "moneda": (marca_config or {}).get("moneda", "PEN (S/)"),
    }

    subagente_reservas: Dict[str, Any] = {
        "name": "agente_reservas_y_contratos",
        "description": "Verifica disponibilidad por sede/salón, bloquea agenda y emite el PDF de la marca.",
        "mode": "isolated",
        "system_prompt": CHAT_PROMPT_SUBAGENTE_RESERVAS_MULTI.format(**ctx),
        "tools": [
            tools_by_name[n]
            for n in ("verificar_disponibilidad_multisede", "registrar_reserva_multimarca", "emitir_pdf_contrato_multimarca")
            if n in tools_by_name
        ],
    }
    if habilitar_hitl:
        subagente_reservas["interrupt_on"] = dict(HITL_INTERRUPT_MAP)

    return [
        {
            "name": "agente_onboarding_carta",
            "description": "Registra marcas, sedes/salones y sube cartas completas en CSV o JSON.",
            "mode": "isolated",
            "system_prompt": CHAT_PROMPT_SUBAGENTE_CARTA.format(**ctx),
            "tools": [
                tools_by_name[n]
                for n in (
                    "registrar_marca_restaurante",
                    "registrar_sede_y_salon",
                    "subir_carta_marca",
                    "subir_componentes_marca",
                    "listar_marcas_y_sedes",
                )
                if n in tools_by_name
            ],
        },
        {
            "name": "agente_cotizador_multimarca",
            "description": "Consulta la carta/componentes, calcula cubiertos personalizados y genera el `id_cotizacion`.",
            "mode": "isolated",
            "system_prompt": CHAT_PROMPT_SUBAGENTE_COTIZADOR_MULTI.format(**ctx),
            "tools": [
                tools_by_name[n]
                for n in (
                    "listar_carta_marca",
                    "listar_componentes_marca",
                    "calcular_cubierto_personalizado",
                    "generar_cotizacion_multimarca",
                )
                if n in tools_by_name
            ],
        },
        subagente_reservas,
    ]


def _has_llm_credentials(model_name: Any) -> bool:
    if not isinstance(model_name, str):
        return True
    if model_name.startswith("google_genai:") or "gemini" in model_name.lower():
        key = os.getenv("GOOGLE_API_KEY", "").strip()
        return bool(key and key != "tu_api_key_aqui")
    if model_name.startswith("openai:") or "gpt" in model_name.lower():
        return bool(os.getenv("OPENAI_API_KEY", "").strip())
    if model_name.startswith("anthropic:") or "claude" in model_name.lower():
        return bool(os.getenv("ANTHROPIC_API_KEY", "").strip())
    if model_name.startswith("bedrock") or "bedrock" in model_name.lower():
        return bool(os.getenv("AWS_REGION", "").strip())
    return bool(os.getenv("GOOGLE_API_KEY") or os.getenv("OPENAI_API_KEY") or os.getenv("ANTHROPIC_API_KEY"))


def _build_state_backend() -> Any:
    """Instancia `StateBackend` respetando la firma de la versión instalada de `deepagents`."""
    try:
        sig = inspect.signature(StateBackend.__init__)
        params = [p for name, p in sig.parameters.items() if name != "self" and p.default is inspect.Parameter.empty]
        if params:
            return lambda runtime: StateBackend(runtime)
        return StateBackend()
    except Exception:
        return lambda runtime: StateBackend(runtime)


def construir_supervisor_deep_agent_multimarca(
    marca_config: Dict[str, Any],
    sedes_marca: List[Dict[str, Any]],
    all_tools: Optional[List[Any]] = None,
    habilitar_hitl: bool = True,
    checkpointer: Any = None,
    model: Optional[str] = None,
):
    """Instancia un Supervisor Deep Agent configurado dinámicamente para cualquier marca y sus sedes."""
    resolved_tools = cargar_herramientas_mcp_locales() if all_tools is None else all_tools
    selected_model = model or os.getenv("LANGCHAIN_LLM_MODEL", DEFAULT_MODEL)

    sedes_txt = "\n".join(
        f"- {s['nombre_sede']} (`{s['sede_id']}`): {s['direccion']} | Salones: {', '.join(s['salones'])} | TZ: {s.get('zona_horaria', 'America/Lima')}"
        for s in sedes_marca
    ) or "- Sin sedes registradas aún."

    system_prompt = PROMPT_TEMPLATE_SUPERVISOR_MULTIMARCA.format(
        nombre_comercial=marca_config["nombre_comercial"],
        marca_id=marca_config["marca_id"],
        ruc=marca_config["ruc"],
        moneda=marca_config["moneda"],
        igv_porcentaje=int(round(float(marca_config.get("igv_porcentaje", 0.18)) * 100)),
        porcentaje_adelanto=int(round(float(marca_config.get("porcentaje_adelanto_default", 0.50)) * 100)),
        cuenta_bancaria=marca_config.get("cuenta_bancaria_default", "Por configurar"),
        sedes_resumen=sedes_txt,
    )
    subagents = construir_subagentes_multimarca(
        resolved_tools,
        marca_config=marca_config,
        habilitar_hitl=habilitar_hitl,
    )
    interrupt_cfg = dict(HITL_INTERRUPT_MAP) if habilitar_hitl else None

    if not DEEPAGENTS_SDK_AVAILABLE or not _has_llm_credentials(selected_model):
        return {
            "status": "local_preview_ready" if DEEPAGENTS_SDK_AVAILABLE else "sdk_not_installed_preview",
            "deepagents_sdk_available": DEEPAGENTS_SDK_AVAILABLE,
            "llm_credentials_configured": _has_llm_credentials(selected_model),
            "model": selected_model,
            "agent_name": f"supervisor_{marca_config['marca_id']}",
            "marca_id": marca_config["marca_id"],
            "system_prompt": system_prompt,
            "subagents": [s["name"] for s in subagents],
            "subagent_modes": {s["name"]: s["mode"] for s in subagents},
            "tools_loaded": [getattr(t, "name", str(t)) for t in resolved_tools],
            "interrupt_on": interrupt_cfg,
            "checkpointer": type(checkpointer).__name__ if checkpointer is not None else "InMemorySaver",
        }

    middlewares: List[Any] = []
    if TodoListMiddleware is not None:
        middlewares.append(TodoListMiddleware())

    kwargs: Dict[str, Any] = {
        "model": selected_model,
        "system_prompt": system_prompt,
        "subagents": subagents,
        "backend": _build_state_backend(),
        "interrupt_on": interrupt_cfg,
        "checkpointer": checkpointer if checkpointer is not None else InMemorySaver(),
        "name": f"supervisor_{marca_config['marca_id']}",
    }
    if middlewares:
        kwargs["middleware"] = middlewares

    # Pasar únicamente parámetros aceptados por la versión instalada de create_deep_agent
    accepted = inspect.signature(create_deep_agent).parameters
    filtered_kwargs = {k: v for k, v in kwargs.items() if k in accepted}
    return create_deep_agent(**filtered_kwargs)


# ==============================================================================
# EJECUCIÓN DE TURNOS CON AISLAMIENTO POR THREAD_ID Y SOPORTE HITL
# ==============================================================================
async def ejecutar_turno_supervisor(
    marca_id: str,
    mensaje: str,
    sede_id: Optional[str] = None,
    session_id: str = "default",
    thread_id: Optional[str] = None,
    all_tools: Optional[List[Any]] = None,
    checkpointer: Any = None,
    resume_decision: Optional[Dict[str, Any]] = None,
    habilitar_hitl: bool = True,
) -> Dict[str, Any]:
    """
    Ejecuta un turno conversacional del Supervisor Deep Agent aislado por
    `thread_id = "{marca_id}:{sede_id}:{session_id}"`.
    """
    import mcp_multimarca_server as mcp_srv

    store = mcp_srv._load_store()
    marca_cfg = mcp_srv._validar_marca(store, marca_id)
    marca_slug = marca_cfg["marca_id"]
    sedes = list(store["sedes"].get(marca_slug, {}).values())
    sede_scope = sede_id or (sedes[0]["sede_id"] if sedes else "general")
    resolved_thread_id = thread_id or f"{marca_slug}:{sede_scope}:{session_id}"

    agent = construir_supervisor_deep_agent_multimarca(
        marca_config=marca_cfg,
        sedes_marca=sedes,
        all_tools=all_tools,
        habilitar_hitl=habilitar_hitl,
        checkpointer=checkpointer,
    )

    # Modo preview local determinista cuando no hay API key de LLM configurada
    if isinstance(agent, dict):
        platos = store["cartas"].get(marca_slug, [])
        reservas = [r for r in store["reservas"] if r["marca_id"] == marca_slug]
        msg_lower = mensaje.lower()
        plan = [
            {"paso": 1, "tarea": f"Consultar carta aislada de {marca_cfg['nombre_comercial']}", "estado": "completado"},
            {"paso": 2, "tarea": "Generar cotización formal (id_cotizacion)", "estado": "pendiente"},
            {"paso": 3, "tarea": "HITL 1: Aprobar cotización y bloquear salón en sede", "estado": "pendiente"},
            {"paso": 4, "tarea": "HITL 2: Validar adelanto y emitir Contrato PDF", "estado": "pendiente"},
        ]

        if any(k in msg_lower for k in ("carta", "menu", "menú", "plato", "precio")):
            resumen_platos = "\n".join(
                f"- [{p['codigo_plato']}] {p['nombre_plato']} ({p['categoria']}): {marca_cfg['moneda']} {p['precio_unitario']:.2f}"
                for p in platos[:10]
            ) or "No hay platos registrados todavía."
            texto = (
                f"Supervisor `{marca_cfg['nombre_comercial']}` (modo local sin LLM API Key).\n"
                f"Carta vigente ({len(platos)} platos):\n{resumen_platos}"
            )
        elif any(k in msg_lower for k in ("sede", "salon", "salón", "direccion", "dirección")):
            resumen_sedes = "\n".join(
                f"- {s['nombre_sede']} ({s['sede_id']}): {s['direccion']} | Salones: {', '.join(s['salones'])}"
                for s in sedes
            ) or "Sin sedes registradas."
            texto = (
                f"Supervisor `{marca_cfg['nombre_comercial']}` — Sedes configuradas ({len(sedes)}):\n{resumen_sedes}"
            )
        elif any(k in msg_lower for k in ("reserva", "agenda", "disponibilidad")):
            texto = (
                f"Supervisor `{marca_cfg['nombre_comercial']}` — Reservas activas registradas: {len(reservas)}. "
                f"Para bloquear un salón se requiere primero un `id_cotizacion` y confirmación HITL 1."
            )
        else:
            texto = (
                f"Supervisor Deep Agent de **{marca_cfg['nombre_comercial']}** (`{marca_slug}`, RUC {marca_cfg['ruc']}) listo.\n"
                f"Sedes activas: {len(sedes)} | Platos en carta: {len(platos)} | Adelanto: {int(marca_cfg['porcentaje_adelanto_default']*100)}%.\n"
                f"Subagentes configurados: {', '.join(agent['subagents'])}.\n"
                f"Nota: Configure `GOOGLE_API_KEY` en `.env` para ejecutar el modelo `{agent['model']}` en modo autónomo completo, "
                f"o utilice las pestañas de Automatización y Carta para operar las herramientas MCP directamente."
            )

        return {
            "status": "ok",
            "mode": agent["status"],
            "marca_id": marca_slug,
            "sede_id": sede_scope,
            "thread_id": resolved_thread_id,
            "respuesta": texto,
            "todos": plan,
            "hitl_interrupt": None,
            "subagents": agent["subagents"],
        }

    # Invocación real de LangGraph / Deep Agents con trazabilidad LangSmith
    config = {
        "configurable": {"thread_id": resolved_thread_id},
        "tags": [f"marca:{marca_slug}", f"sede:{sede_scope}", "deepagents-multimarca"],
        "metadata": {
            "marca_id": marca_slug,
            "sede_id": sede_scope,
            "session_id": session_id,
        },
    }
    graph_input: Any = (
        Command(resume=resume_decision)
        if resume_decision is not None
        else {"messages": [HumanMessage(content=mensaje)]}
    )

    result = await agent.ainvoke(graph_input, config=config)
    messages = result.get("messages", [])
    last_content = messages[-1].content if messages else ""
    if isinstance(last_content, list):
        last_content = "\n".join(
            part.get("text", str(part)) if isinstance(part, dict) else str(part) for part in last_content
        )

    interrupts = result.get("__interrupt__")
    return {
        "status": "interrupted" if interrupts else "ok",
        "mode": "deep_agent_live",
        "marca_id": marca_slug,
        "sede_id": sede_scope,
        "thread_id": resolved_thread_id,
        "respuesta": str(last_content),
        "todos": result.get("todos", []),
        "hitl_interrupt": [str(i) for i in interrupts] if interrupts else None,
        "subagents": ["agente_onboarding_carta", "agente_cotizador_multimarca", "agente_reservas_y_contratos"],
    }
