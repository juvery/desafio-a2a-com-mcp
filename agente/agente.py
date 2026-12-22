"""Servidor A2A 1.0 da central de salas: Agent Card, SendMessage e GetTask."""

import asyncio
import logging
import os
from contextlib import asynccontextmanager, suppress

import uvicorn
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes.agent_card_routes import create_agent_card_routes
from a2a.server.routes.common import DefaultServerCallContextBuilder
from a2a.server.routes.jsonrpc_routes import create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from a2a.types.a2a_pb2 import AgentCapabilities, AgentCard, AgentInterface, AgentProvider, AgentSkill
from starlette.applications import Starlette
from starlette.requests import Request

from cliente_mcp import CentralDeSalas, criar_cliente
from ponte import PRAZO_DA_PAUSA, Ponte

HOST = "127.0.0.1"
PORTA = int(os.environ.get("AGENTE_PORTA", "7300"))
URL_MCP = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")
CAMINHO_A2A = "/a2a"
VERSAO_A2A = "1.0"


def agent_card() -> AgentCard:
    return AgentCard(
        name="Central de Salas",
        description="Reserva salas de reuniao da Hill Valley Tech.",
        provider=AgentProvider(organization="Hill Valley Tech", url="https://hillvalley.example"),
        version="1.0.0",
        supported_interfaces=[
            AgentInterface(
                url=f"http://{HOST}:{PORTA}{CAMINHO_A2A}",
                protocol_binding="JSONRPC",
                protocol_version=VERSAO_A2A,
            )
        ],
        capabilities=AgentCapabilities(streaming=False, push_notifications=False, extended_agent_card=False),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[
            AgentSkill(
                id="reservar-sala",
                name="Reservar sala",
                description="Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar.",
                tags=["salas", "agenda"],
                input_modes=["text/plain"],
                output_modes=["text/plain"],
                examples=[
                    "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 "
                    "fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
                ],
            )
        ],
    )


class ContextoComVersaoPadrao(DefaultServerCallContextBuilder):
    """Sem o header `A2A-Version`, assume 1.0, a única versão que o card declara.

    O SDK assumiria 0.3 e recusaria o request, e o validador do desafio não envia o header.
    """

    def build(self, request: Request) -> ServerCallContext:
        contexto = super().build(request)
        contexto.state["headers"].setdefault("a2a-version", VERSAO_A2A)
        return contexto


def criar_app() -> Starlette:
    cliente = criar_cliente(URL_MCP)
    card = agent_card()
    tasks = InMemoryTaskStore()
    ponte = Ponte(CentralDeSalas(cliente), tasks)
    handler = DefaultRequestHandler(
        agent_executor=ponte,
        task_store=tasks,
        agent_card=card,
        # Cada Task parada mantém rotinas do SDK em memória; isto as libera após o mesmo prazo.
        interrupted_task_timeout=PRAZO_DA_PAUSA,
    )

    @asynccontextmanager
    async def ciclo_de_vida(_: Starlette):
        async with cliente:
            limpeza = asyncio.create_task(ponte.limpar_periodicamente(), name="limpeza-de-pausas")
            try:
                yield
            finally:
                limpeza.cancel()
                with suppress(asyncio.CancelledError):
                    await limpeza
                await handler.aclose()

    return Starlette(
        routes=[
            *create_agent_card_routes(card),
            *create_jsonrpc_routes(handler, CAMINHO_A2A, context_builder=ContextoComVersaoPadrao()),
        ],
        lifespan=ciclo_de_vida,
    )


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    uvicorn.run(criar_app(), host=HOST, port=PORTA, log_level="info", access_log=False)


if __name__ == "__main__":
    main()
