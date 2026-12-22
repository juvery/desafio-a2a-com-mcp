"""Servidor MCP da central de salas: três tools, um resource e o ciclo de MRTR.

O MRTR usa o fluxo manual do SDK: a tool devolve `InputRequiredResult` e termina. O
pedido inteiro viaja no `requestState`, que o SDK sela com AES-256-GCM na saída e
verifica na entrada. Nada fica guardado aqui entre a pergunta e o retry.
"""

import os
import sys
from pathlib import Path

import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.request_state import RequestStateSecurity
from mcp.shared.exceptions import MCPError
from mcp_types import (
    INVALID_PARAMS,
    MISSING_REQUIRED_CLIENT_CAPABILITY,
    ElicitRequest,
    ElicitRequestFormParams,
    ElicitResult,
    InputRequiredResult,
)
from pydantic import BaseModel

from dominio import Agenda, RegraViolada
from transporte import RegistroESemSessao

PASTA_DADOS = Path(__file__).resolve().parent.parent / "dados"
HOST = "127.0.0.1"
PORTA = int(os.environ.get("MCP_PORTA", "7301"))
VALIDADE_DO_ESTADO = 15 * 60  # segundos; o enunciado aceita de 5 a 30 minutos
# A mesma chave de exemplos/wire: os corpos de retry de lá funcionam aqui trocando só o requestState.
CHAVE_DA_ESCOLHA = "__main__:escolha_de_sala"


class SalaOut(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[SalaOut]


class ConflitoOut(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    livre: bool
    conflitos: list[ConflitoOut]


class ReservaOut(BaseModel):
    reserva: str | None = None
    reservado: bool = True
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


class EstadoDoPedido(BaseModel):
    """O que vai dentro do `requestState`: tudo que o retry precisa, e nada fora dele."""

    sala: str
    inicio: str
    fim: str
    responsavel: str
    alternativas: list[str] = []


def ler_politica() -> str:
    return (PASTA_DADOS / "politica-de-uso.md").read_text(encoding="utf-8")


def versao_da_politica() -> str:
    return ler_politica().splitlines()[0].removeprefix("versao:").strip()


def segredo_do_estado() -> str:
    segredo = os.environ.get("REQUEST_STATE_SECRET", "")
    if len(segredo.encode()) < 32:
        sys.exit(
            "REQUEST_STATE_SECRET ausente ou com menos de 32 bytes. Gere uma chave com:\n"
            '  python3 -c "import secrets; print(secrets.token_hex(32))"'
        )
    return segredo


def exigir_elicitation_em_formulario(ctx: Context) -> None:
    capabilities = ctx.client_capabilities
    elicitation = capabilities.elicitation if capabilities else None
    # `elicitation: {}` vale como form mode: é a forma anterior à separação em modos.
    if elicitation is not None and (elicitation.form is not None or elicitation.url is None):
        return
    raise MCPError(
        code=MISSING_REQUIRED_CLIENT_CAPABILITY,
        message="O cliente nao declarou a capability de elicitation em form mode",
        data={"requiredCapabilities": {"elicitation": {"form": {}}}},
    )


def criar_servidor(agenda: Agenda, segredo: str) -> MCPServer:
    mcp = MCPServer(
        "central-de-salas",
        version="1.0.0",
        request_state_security=RequestStateSecurity(keys=[segredo], ttl=VALIDADE_DO_ESTADO),
    )

    def validar(sala: str, inicio: str, fim: str) -> None:
        try:
            agenda.validar(sala, inicio, fim)
        except RegraViolada as regra:
            raise ToolError(str(regra)) from regra

    def confirmar(sala: str, pedido: EstadoDoPedido) -> ReservaOut:
        r = agenda.reservar(sala, pedido.inicio, pedido.fim, pedido.responsavel)
        return ReservaOut(
            reserva=r.id,
            sala=r.sala,
            inicio=r.inicio,
            fim=r.fim,
            responsavel=r.responsavel,
            politica=versao_da_politica(),
        )

    def pedir_escolha(pedido: EstadoDoPedido, ctx: Context) -> InputRequiredResult:
        """Termina a resposta com a pergunta. Quem volta é o cliente, com um request novo."""
        alternativas = agenda.alternativas(pedido.sala, pedido.inicio, pedido.fim)
        if not alternativas:
            raise ToolError("Sem alternativas disponiveis no intervalo")
        exigir_elicitation_em_formulario(ctx)
        pergunta = ElicitRequestFormParams(
            message="A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa.",
            requested_schema={
                "type": "object",
                "properties": {
                    "sala": {"type": "string", "description": "Sala alternativa escolhida", "enum": alternativas}
                },
                "required": ["sala"],
            },
        )
        return InputRequiredResult(
            input_requests={CHAVE_DA_ESCOLHA: ElicitRequest(params=pergunta)},
            request_state=pedido.model_copy(update={"alternativas": alternativas}).model_dump_json(),
        )

    def retomar(pedido: EstadoDoPedido, ctx: Context) -> ReservaOut | InputRequiredResult:
        """Segunda metade do MRTR: só usa o que veio selado, nunca os argumentos reenviados."""
        resposta = (ctx.input_responses or {}).get(CHAVE_DA_ESCOLHA)
        if not isinstance(resposta, ElicitResult):
            return pedir_escolha(pedido, ctx)
        if resposta.action != "accept":
            return ReservaOut(reservado=False, motivo="recusado" if resposta.action == "decline" else "cancelado")
        escolhida = (resposta.content or {}).get("sala")
        if escolhida not in pedido.alternativas:
            raise MCPError(code=INVALID_PARAMS, message="A sala escolhida nao esta entre as alternativas oferecidas")
        # Outro pedido pode ter ocupado a sala durante a pausa: nesse caso a pergunta se repete.
        if agenda.conflitos(escolhida, pedido.inicio, pedido.fim):
            return pedir_escolha(pedido, ctx)
        return confirmar(escolhida, pedido)

    # As tools são `async` para rodar no event loop: entre a consulta e a gravação não há
    # `await`, então nenhum outro request entra no meio.

    @mcp.tool()
    async def listar_salas() -> ListaDeSalas:
        """Lista todas as salas com capacidade e recursos."""
        return ListaDeSalas(salas=[SalaOut(**vars(s)) for s in agenda.salas()])

    @mcp.tool()
    async def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
        """Diz se uma sala esta livre no intervalo, e quais reservas conflitam."""
        validar(sala, inicio, fim)
        conflitos = [
            ConflitoOut(id=r.id, inicio=r.inicio, fim=r.fim, responsavel=r.responsavel)
            for r in agenda.conflitos(sala, inicio, fim)
        ]
        return Disponibilidade(sala=sala, livre=not conflitos, conflitos=conflitos)

    @mcp.tool()
    async def reservar_sala(
        sala: str, inicio: str, fim: str, responsavel: str, ctx: Context
    ) -> ReservaOut | InputRequiredResult:
        """Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar."""
        if ctx.request_state is not None:
            return retomar(EstadoDoPedido.model_validate_json(ctx.request_state), ctx)
        validar(sala, inicio, fim)
        pedido = EstadoDoPedido(sala=sala, inicio=inicio, fim=fim, responsavel=responsavel)
        if agenda.conflitos(sala, inicio, fim):
            return pedir_escolha(pedido, ctx)
        return confirmar(sala, pedido)

    @mcp.resource("politica://uso", mime_type="text/markdown")
    async def politica_de_uso() -> str:
        """Politica de uso das salas. A primeira linha declara a versao."""
        return ler_politica()

    return mcp


def main() -> None:
    servidor = criar_servidor(Agenda(PASTA_DADOS), segredo_do_estado())
    app = servidor.streamable_http_app(json_response=True, stateless_http=True, host=HOST)
    uvicorn.run(RegistroESemSessao(app), host=HOST, port=PORTA, log_level="info", access_log=False)


if __name__ == "__main__":
    main()
