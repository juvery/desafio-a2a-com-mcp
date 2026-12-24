"""O agente como host MCP: descobre tools, lê a política e chama, sempre por HTTP.

Usa `client.session`, e não `client.call_tool`, de propósito. O segundo responde a
elicitation sozinho, por callback, e a Task nunca pausaria. O primeiro devolve o
`InputRequiredResult` cru, que é o que a ponte precisa enxergar.
"""

import re
import secrets
from typing import Any

import httpx2
from mcp import ConnectionClosedError, MCPError, RequestTimeoutError
from mcp.client.client import Client
from mcp_types import (
    CallToolResult,
    ElicitationCapability,
    ElicitResult,
    ErrorData,
    FormElicitationCapability,
    Implementation,
    InputRequiredResult,
    PaginatedRequestParams,
    TextResourceContents,
    Tool,
)

VERSAO_DO_PROTOCOLO = "2026-07-28"
URI_DA_POLITICA = "politica://uso"
_TRACEPARENT = re.compile(r"00-(?!0{32})([0-9a-f]{32})-(?!0{16})[0-9a-f]{16}-([0-9a-f]{2})")


def trace_de(traceparent: str | None) -> tuple[str, str] | None:
    """Extrai (trace-id, flags) de um header W3C. Header malformado é ignorado, como manda o W3C."""
    achado = _TRACEPARENT.fullmatch(traceparent or "")
    return (achado[1], achado[2]) if achado else None


def _meta(trace: tuple[str, str] | None) -> dict[str, Any] | None:
    """`_meta` com o mesmo trace-id da Task e um span-id novo por request."""
    if trace is None:
        return None
    trace_id, flags = trace
    return {"traceparent": f"00-{trace_id}-{secrets.token_hex(8)}-{flags}"}


async def _elicitation_fora_da_ponte(*_: Any) -> ErrorData:
    """Existe só para o SDK declarar a capability. Com `client.session` ela nunca é chamada."""
    raise RuntimeError("a elicitation deve ser respondida pelo cliente A2A, nunca aqui")


def criar_cliente(url: str) -> Client:
    """Um cliente para a vida do processo.

    A versão fixa dispensa handshake. O cliente único mantém a contagem de ids do
    JSON-RPC, e é isso que garante um id novo no retry.
    """
    return Client(
        url,
        mode=VERSAO_DO_PROTOCOLO,
        client_info=Implementation(name="agente-central-de-salas", version="1.0.0"),
        elicitation_callback=_elicitation_fora_da_ponte,
        elicitation_capabilities=ElicitationCapability(form=FormElicitationCapability()),
        cache=None,
        keep_open_on_network_error=True,
        read_timeout_seconds=30,
    )


def ficou_sem_resposta(erro: MCPError) -> bool:
    """A resposta não chegou, e o servidor pode ter executado a chamada.

    Vale o tipo, e não o código: um erro enviado pelo servidor com o mesmo código é um `MCPError` simples.
    """
    return isinstance(erro, (ConnectionClosedError, RequestTimeoutError))


def nao_conectou(erro: MCPError) -> bool:
    """A conexão não chegou a ser aberta, então o servidor não recebeu a chamada.

    Depende de o servidor responder em JSON, como o deste projeto. Com SSE retomável, o SDK
    também põe aqui a falha de uma reconexão, feita depois de o pedido ter sido entregue.
    """
    return isinstance(erro, ConnectionClosedError) and isinstance(
        erro.__cause__, (httpx2.ConnectError, httpx2.ConnectTimeout)
    )


class CentralDeSalas:
    """As três operações MCP de que o agente precisa, com o trace da Task em todas."""

    def __init__(self, cliente: Client) -> None:
        self._cliente = cliente

    async def descobrir_tools(self, trace: tuple[str, str] | None) -> list[Tool]:
        tools: list[Tool] = []
        cursor: str | None = None
        while True:
            pagina = await self._cliente.session.list_tools(
                params=PaginatedRequestParams(cursor=cursor, _meta=_meta(trace))
            )
            tools.extend(pagina.tools)
            cursor = pagina.next_cursor
            if not cursor:
                return tools

    async def versao_da_politica(self, trace: tuple[str, str] | None) -> str:
        lido = await self._cliente.session.read_resource(URI_DA_POLITICA, meta=_meta(trace))
        texto = next(c.text for c in lido.contents if isinstance(c, TextResourceContents))
        return texto.splitlines()[0].removeprefix("versao:").strip()

    async def chamar(
        self,
        tool: str,
        argumentos: dict[str, str],
        trace: tuple[str, str] | None,
        respostas: dict[str, ElicitResult] | None = None,
        request_state: str | None = None,
    ) -> CallToolResult | InputRequiredResult:
        return await self._cliente.session.call_tool(
            tool,
            argumentos,
            input_responses=respostas,
            request_state=request_state,
            meta=_meta(trace),
            allow_input_required=True,
        )


__all__ = ["CentralDeSalas", "MCPError", "criar_cliente", "ficou_sem_resposta", "nao_conectou", "trace_de"]
