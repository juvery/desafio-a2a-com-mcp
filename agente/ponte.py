"""A ponte: o `input_required` do MCP vira `TASK_STATE_INPUT_REQUIRED`, e a resposta volta.

Aqui não há regra de sala. O agente não sabe o que é conflito nem calcula alternativa:
ele repassa o que o servidor MCP ofereceu e devolve o que o cliente A2A escolheu.
"""

import json
import logging
import re
from dataclasses import dataclass

from a2a.helpers.proto_helpers import new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.types.a2a_pb2 import Task, TaskState, TaskStatus
from mcp_types import INVALID_PARAMS, CallToolResult, ElicitResult, InputRequiredResult, TextContent, Tool

from cliente_mcp import CentralDeSalas, MCPError, trace_de

logger = logging.getLogger("agente")

_PEDIDO = re.compile(
    r"reservar\s+sala=(?P<sala>\S+)\s+inicio=(?P<inicio>\S+)\s+fim=(?P<fim>\S+)\s+responsavel=(?P<responsavel>\S.*)"
)
_ESCOLHA = re.compile(r"escolha=(\S+)")
FORMATO = "reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>"
RETOMADA_IMPOSSIVEL = "Não foi possível retomar a reserva. Envie um novo pedido."


class PedidoRecusado(Exception):
    """Termina a Task em FAILED com este texto."""


@dataclass(frozen=True)
class Pausa:
    """O que liga uma Task parada ao request MCP que ficou sem resposta.

    `request_state` é opaco: entra e sai daqui sem ser aberto, e não aparece em nenhuma
    mensagem, artifact ou log.
    """

    tool: str
    argumentos: dict[str, str]
    politica: str
    trace: tuple[str, str] | None
    request_state: str | None
    chave: str
    campo: str
    opcoes: list[str]

    @property
    def pergunta(self) -> str:
        return f"alternativas: {', '.join(self.opcoes)}"


def _estado_recusado(erro: MCPError) -> bool:
    """O servidor MCP não aceitou o `requestState`: venceu, ou não confere com a chave atual.

    O SDK não distingue os dois casos. O motivo vem em `data`, porque -32602 sozinho
    também cobre outros erros de parâmetro.
    """
    return (
        erro.code == INVALID_PARAMS
        and isinstance(erro.data, dict)
        and erro.data.get("reason") == "invalid_request_state"
    )


def _tool_de_reserva(tools: list[Tool], campos: set[str]) -> str:
    """Escolhe, entre as tools descobertas, a que exige exatamente os campos do pedido."""
    for tool in tools:
        if set(tool.input_schema.get("required", [])) == campos:
            return tool.name
    raise PedidoRecusado("Nenhuma tool do servidor MCP aceita este pedido")


def _ler_pergunta(resultado: InputRequiredResult) -> tuple[str, str, list[str]]:
    """Tira da elicitation a chave do servidor, o campo do formulário e as opções, na ordem."""
    chave, pedido = next(iter((resultado.input_requests or {}).items()))
    campo, schema = next(iter(pedido.params.requested_schema["properties"].items()))
    # Com uma opção só, alguns geradores de schema emitem `const` no lugar de `enum`.
    return chave, campo, schema.get("enum") or [schema["const"]]


class Ponte(AgentExecutor):
    def __init__(self, central: CentralDeSalas) -> None:
        self._central = central
        self._pausas: dict[str, Pausa] = {}

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = TaskUpdater(event_queue, context.task_id, context.context_id)
        texto = context.get_user_input().strip()
        trace = trace_de(context.call_context.state["headers"].get("traceparent"))
        pausa = self._pausas.get(context.task_id)
        try:
            if pausa is None:
                await event_queue.enqueue_event(
                    Task(
                        id=context.task_id,
                        context_id=context.context_id,
                        status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
                        history=[context.message],
                    )
                )
                await self._abrir(task, texto, trace)
            else:
                await self._continuar(task, pausa, texto, trace)
        except PedidoRecusado as recusa:
            await self._terminar(task, TaskState.TASK_STATE_FAILED, str(recusa))
        except MCPError as erro:
            logger.warning("task %s: erro do servidor MCP %s: %s", context.task_id, erro.code, erro)
            texto_do_erro = f"A chamada ao servidor de salas falhou ({erro.code}): {erro}"
            if pausa is not None and _estado_recusado(erro):
                texto_do_erro = RETOMADA_IMPOSSIVEL
            await self._terminar(task, TaskState.TASK_STATE_FAILED, texto_do_erro)
        except Exception:
            logger.exception("task %s: falha inesperada", context.task_id)
            await self._terminar(task, TaskState.TASK_STATE_FAILED, "Falha ao falar com o servidor de salas")

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = TaskUpdater(event_queue, context.task_id, context.context_id)
        await self._terminar(task, TaskState.TASK_STATE_CANCELED, "Pedido cancelado")

    async def _abrir(self, task: TaskUpdater, texto: str, trace: tuple[str, str] | None) -> None:
        await task.start_work()
        pedido = _PEDIDO.fullmatch(texto)
        if pedido is None:
            raise PedidoRecusado(f"Pedido fora do formato: {FORMATO}")
        argumentos = pedido.groupdict()
        tool = _tool_de_reserva(await self._central.descobrir_tools(trace), set(argumentos))
        politica = await self._central.versao_da_politica(trace)
        resultado = await self._central.chamar(tool, argumentos, trace)
        await self._traduzir(task, resultado, tool, argumentos, politica, trace)

    async def _continuar(
        self, task: TaskUpdater, pausa: Pausa, texto: str, trace: tuple[str, str] | None
    ) -> None:
        escolha = _ESCOLHA.fullmatch(texto)
        valor = escolha[1] if escolha else None
        if valor == "recusar":
            resposta = ElicitResult(action="decline")
        elif valor in pausa.opcoes:
            resposta = ElicitResult(action="accept", content={pausa.campo: valor})
        else:
            await self._perguntar(task, pausa)
            return

        await task.start_work()
        # Sem header na continuação, vale o trace com que a Task começou.
        trace = trace or pausa.trace
        # PONTE, volta: o mesmo tools/call, com id novo, a chave do servidor e o
        # requestState ecoado como chegou.
        resultado = await self._central.chamar(
            pausa.tool,
            pausa.argumentos,
            trace,
            respostas={pausa.chave: resposta},
            request_state=pausa.request_state,
        )
        await self._traduzir(task, resultado, pausa.tool, pausa.argumentos, pausa.politica, trace)

    async def _traduzir(
        self,
        task: TaskUpdater,
        resultado: CallToolResult | InputRequiredResult,
        tool: str,
        argumentos: dict[str, str],
        politica: str,
        trace: tuple[str, str] | None,
    ) -> None:
        """Converte o desfecho do MCP no estado A2A correspondente."""
        if isinstance(resultado, InputRequiredResult):
            # PONTE, ida: o servidor MCP terminou a resposta pedindo informação. A Task
            # para aqui, e o requestState fica guardado sob o id dela.
            chave, campo, opcoes = _ler_pergunta(resultado)
            pausa = Pausa(tool, argumentos, politica, trace, resultado.request_state, chave, campo, opcoes)
            self._pausas[task.task_id] = pausa
            await self._perguntar(task, pausa)
            return

        if resultado.is_error:
            raise PedidoRecusado(" ".join(c.text for c in resultado.content if isinstance(c, TextContent)))

        dados = resultado.structured_content or {}
        if not dados.get("reservado"):
            await self._terminar(task, TaskState.TASK_STATE_CANCELED, "Reserva nao realizada: alternativas recusadas")
            return

        reserva = {k: v for k, v in dados.items() if k not in ("reservado", "motivo")}
        reserva["politica"] = politica
        await task.add_artifact([new_text_part(json.dumps(reserva, ensure_ascii=False))], name="reserva")
        await self._terminar(
            task, TaskState.TASK_STATE_COMPLETED, f"Reserva {reserva['reserva']} confirmada na {reserva['sala']}."
        )

    async def _perguntar(self, task: TaskUpdater, pausa: Pausa) -> None:
        await task.requires_input(task.new_agent_message([new_text_part(pausa.pergunta)]))

    async def _terminar(self, task: TaskUpdater, estado: TaskState, texto: str) -> None:
        """Publica o estado terminal com a mensagem também no histórico da Task.

        O SDK só move a mensagem de status para `history` na transição seguinte, e um
        estado terminal não tem seguinte. Por isso ela passa antes por WORKING.
        """
        self._pausas.pop(task.task_id, None)
        mensagem = task.new_agent_message([new_text_part(texto)])
        await task.start_work(mensagem)
        await task.update_status(estado, mensagem)
