"""A ponte: o `input_required` do MCP vira `TASK_STATE_INPUT_REQUIRED`, e a resposta volta.

Aqui não há regra de sala. O agente não sabe o que é conflito nem calcula alternativa:
ele repassa o que o servidor MCP ofereceu e devolve o que o cliente A2A escolheu.
"""

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any
from weakref import WeakValueDictionary

from a2a.helpers.proto_helpers import new_text_message, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskStore, TaskUpdater
from a2a.types.a2a_pb2 import Task, TaskState, TaskStatus
from a2a.utils.constants import TERMINAL_TASK_STATES
from a2a.utils.errors import UnsupportedOperationError
from mcp_types import INVALID_PARAMS, CallToolResult, ElicitResult, InputRequiredResult, TextContent, Tool

from cliente_mcp import CentralDeSalas, MCPError, ficou_sem_resposta, nao_conectou, trace_de

logger = logging.getLogger("agente")

_PEDIDO = re.compile(
    r"reservar\s+sala=(?P<sala>\S+)\s+inicio=(?P<inicio>\S+)\s+fim=(?P<fim>\S+)\s+responsavel=(?P<responsavel>\S.*)"
)
_ESCOLHA = re.compile(r"escolha=(\S+)")
FORMATO = "reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>"
RETOMADA_IMPOSSIVEL = "Não foi possível retomar a reserva. Envie um novo pedido."
RESULTADO_DESCONHECIDO = (
    "Não foi possível confirmar se a reserva foi feita. Confira a sala antes de enviar um novo pedido."
)
RESERVA_NAO_FEITA = "O servidor de salas não respondeu e a reserva não foi feita. Envie um novo pedido mais tarde."

# O mesmo prazo do requestState no servidor MCP (VALIDADE_DO_ESTADO). O agente não pode
# lê-lo, porque o estado é opaco: se um mudar, o outro muda junto.
PRAZO_DA_PAUSA = 15 * 60  # segundos
INTERVALO_DA_LIMPEZA = 30  # segundos


class PedidoRecusado(Exception):
    """Termina a Task em FAILED com este texto."""


@dataclass(eq=False)
class Pausa:
    """O que liga uma Task parada ao request MCP que ficou sem resposta.

    `request_state` é opaco: entra e sai daqui sem ser aberto, e não aparece em nenhuma
    mensagem, artifact ou log.

    O prazo conta do recebimento da pergunta. Repeti-la por causa de uma escolha inválida
    não o renova; uma pergunta nova do servidor MCP cria outra `Pausa`, com outro prazo.
    """

    tool: str
    argumentos: dict[str, str]
    politica: str
    trace: tuple[str, str] | None
    request_state: str | None = field(repr=False)
    chave: str
    campo: str
    opcoes: list[str]
    contexto: ServerCallContext = field(repr=False)
    vence_em: float
    ultima_pergunta: str = ""  # id da última mensagem publicada com as alternativas

    @property
    def pergunta(self) -> str:
        return f"alternativas: {', '.join(self.opcoes)}"

    @property
    def vencida(self) -> bool:
        return time.monotonic() >= self.vence_em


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
    def __init__(self, central: CentralDeSalas, tasks: TaskStore) -> None:
        self._central = central
        self._tasks = tasks
        self._pausas: dict[str, Pausa] = {}
        # Uma trava por Task: execução, cancelamento e limpeza nunca se cruzam na mesma Task,
        # e uma Task lenta não segura as outras. Sem uso, a trava some do dicionário.
        self._travas: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def _trava(self, task_id: str) -> asyncio.Lock:
        return self._travas.setdefault(task_id, asyncio.Lock())

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        async with self._trava(context.task_id):
            await self._executar(context, event_queue)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        """Cancela uma Task pausada.

        Com uma chamada MCP em andamento, espera o desfecho dela. Se a reserva saiu, a Task
        termina concluída, porque cancelada ela diria o contrário do que aconteceu.
        """
        async with self._trava(context.task_id):
            if context.task_id in self._pausas:
                task = TaskUpdater(event_queue, context.task_id, context.context_id)
                await self._terminar(task, TaskState.TASK_STATE_CANCELED, "Pedido cancelado")

    async def limpar_periodicamente(self) -> None:
        """Encerra as pausas abandonadas enquanto o agente estiver no ar."""
        while True:
            await asyncio.sleep(INTERVALO_DA_LIMPEZA)
            try:
                await self.limpar_pausas_vencidas()
            except Exception:
                # Uma rodada com erro não pode encerrar a rotina: as pausas voltariam a se acumular.
                logger.exception("a rodada de limpeza falhou e a próxima segue normalmente")

    async def limpar_pausas_vencidas(self) -> None:
        for task_id, pausa in list(self._pausas.items()):
            if not pausa.vencida:
                continue
            trava = self._trava(task_id)
            if trava.locked():
                continue  # há uma retomada ou um cancelamento: a próxima rodada decide pelo desfecho
            async with trava:
                if self._pausas.get(task_id) is not pausa:
                    continue
                try:
                    encerrada = await self._encerrar_abandonada(task_id, pausa)
                except Exception:
                    logger.exception("task %s: a limpeza falhou e será repetida", task_id)
                    continue
                if encerrada:
                    self._pausas.pop(task_id, None)

    async def _encerrar_abandonada(self, task_id: str, pausa: Pausa) -> bool:
        """Grava o fim da Task direto no armazenamento, porque não há requisição ativa.

        Devolve False quando ainda não dá para encerrar, e a pausa fica para a próxima rodada.
        """
        task = await self._tasks.get(task_id, pausa.contexto)
        if task is None or task.status.state in TERMINAL_TASK_STATES:
            return True
        # O SDK grava os eventos depois que `execute` retorna. Enquanto a última pergunta não
        # estiver gravada, escrever aqui seria desfeito por ela.
        if task.status.message.message_id != pausa.ultima_pergunta:
            return False
        mensagem = new_text_message(RETOMADA_IMPOSSIVEL, context_id=task.context_id, task_id=task_id)
        task.history.append(task.status.message)
        task.history.append(mensagem)
        task.status.CopyFrom(TaskStatus(state=TaskState.TASK_STATE_FAILED, message=mensagem))
        task.status.timestamp.GetCurrentTime()
        await self._tasks.save(task, pausa.contexto)
        return True

    async def _executar(self, context: RequestContext, event_queue: EventQueue) -> None:
        atual = context.current_task
        if atual is not None and atual.status.state in TERMINAL_TASK_STATES:
            # Só chega aqui quando a limpeza encerrou a Task e o SDK ainda não a liberou.
            raise UnsupportedOperationError(
                message=f"Task {context.task_id} is in terminal state: {TaskState.Name(atual.status.state)}"
            )

        task = TaskUpdater(event_queue, context.task_id, context.context_id)
        texto = context.get_user_input().strip()
        trace = trace_de(context.call_context.state["headers"].get("traceparent"))
        pausa = self._pausas.get(context.task_id)
        try:
            if atual is None:
                await event_queue.enqueue_event(
                    Task(
                        id=context.task_id,
                        context_id=context.context_id,
                        status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
                        history=[context.message],
                    )
                )
                await self._abrir(task, texto, trace, context.call_context)
            elif pausa is None or pausa.vencida:
                # Uma Task que já existe nunca vira pedido novo, mesmo sem a pausa.
                raise PedidoRecusado(RETOMADA_IMPOSSIVEL)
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

    async def _abrir(
        self, task: TaskUpdater, texto: str, trace: tuple[str, str] | None, contexto: ServerCallContext
    ) -> None:
        await task.start_work()
        pedido = _PEDIDO.fullmatch(texto)
        if pedido is None:
            raise PedidoRecusado(f"Pedido fora do formato: {FORMATO}")
        argumentos = pedido.groupdict()
        tool = _tool_de_reserva(await self._central.descobrir_tools(trace), set(argumentos))
        politica = await self._central.versao_da_politica(trace)
        resultado = await self._reservar(task.task_id, tool, argumentos, trace)
        await self._traduzir(task, resultado, tool, argumentos, politica, trace, contexto)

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
        retomada = {"respostas": {pausa.chave: resposta}, "request_state": pausa.request_state}
        if resposta.action == "accept":
            resultado = await self._reservar(task.task_id, pausa.tool, pausa.argumentos, trace, **retomada)
        else:
            # A recusa nunca grava reserva, então não há resultado a confirmar.
            resultado = await self._central.chamar(pausa.tool, pausa.argumentos, trace, **retomada)
        await self._traduzir(
            task, resultado, pausa.tool, pausa.argumentos, pausa.politica, trace, pausa.contexto
        )

    async def _reservar(
        self,
        task_id: str,
        tool: str,
        argumentos: dict[str, str],
        trace: tuple[str, str] | None,
        **retomada: Any,
    ) -> CallToolResult | InputRequiredResult:
        """Faz a chamada que pode gravar a reserva e distingue "não foi feita" de "não se sabe".

        Sem resposta, a chamada não é repetida: se a reserva já existe, o servidor acusaria
        conflito com ela, e a nova escolha criaria outra.
        """
        try:
            return await self._central.chamar(tool, argumentos, trace, **retomada)
        except MCPError as erro:
            if not ficou_sem_resposta(erro):
                raise
            logger.warning("task %s: reserva sem resposta do servidor MCP %s: %s", task_id, erro.code, erro)
            raise PedidoRecusado(RESERVA_NAO_FEITA if nao_conectou(erro) else RESULTADO_DESCONHECIDO) from erro

    async def _traduzir(
        self,
        task: TaskUpdater,
        resultado: CallToolResult | InputRequiredResult,
        tool: str,
        argumentos: dict[str, str],
        politica: str,
        trace: tuple[str, str] | None,
        contexto: ServerCallContext,
    ) -> None:
        """Converte o desfecho do MCP no estado A2A correspondente."""
        if isinstance(resultado, InputRequiredResult):
            # PONTE, ida: o servidor MCP terminou a resposta pedindo informação. A Task
            # para aqui, e o requestState fica guardado sob o id dela.
            chave, campo, opcoes = _ler_pergunta(resultado)
            pausa = Pausa(
                tool=tool,
                argumentos=argumentos,
                politica=politica,
                trace=trace,
                request_state=resultado.request_state,
                chave=chave,
                campo=campo,
                opcoes=opcoes,
                contexto=contexto,
                vence_em=time.monotonic() + PRAZO_DA_PAUSA,
            )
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
        mensagem = task.new_agent_message([new_text_part(pausa.pergunta)])
        pausa.ultima_pergunta = mensagem.message_id
        await task.requires_input(mensagem)

    async def _terminar(self, task: TaskUpdater, estado: TaskState, texto: str) -> None:
        """Publica o estado terminal com a mensagem também no histórico da Task.

        O SDK só move a mensagem de status para `history` na transição seguinte, e um
        estado terminal não tem seguinte. Por isso ela passa antes por WORKING.
        """
        self._pausas.pop(task.task_id, None)
        mensagem = task.new_agent_message([new_text_part(texto)])
        await task.start_work(mensagem)
        await task.update_status(estado, mensagem)
