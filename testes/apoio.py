"""Ambiente comum aos testes: servidor MCP e agente reais, por HTTP, com o tempo simulado.

Há dois relógios independentes. `atraso` adianta o do SDK, que carimba e confere o
`requestState`. `atraso_do_agente` adianta o da ponte, que conta o prazo das pausas.
"""

import asyncio
import json
import logging
import secrets
import socket
import sys
import threading
import time
import types
import unittest
import urllib.request
from collections.abc import Callable
from pathlib import Path
from unittest import mock

RAIZ = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(RAIZ / "servidor-mcp"), str(RAIZ / "agente")]

import mcp.server.request_state as estado_do_sdk  # noqa: E402
import uvicorn  # noqa: E402
from mcp import MCPError  # noqa: E402

import agente  # noqa: E402
import ponte  # noqa: E402
import servidor  # noqa: E402
from cliente_mcp import CentralDeSalas  # noqa: E402

ORIENTACAO = "Não foi possível retomar a reserva. Envie um novo pedido."
RESULTADO_DESCONHECIDO = (
    "Não foi possível confirmar se a reserva foi feita. Confira a sala antes de enviar um novo pedido."
)
RESERVA_NAO_FEITA = "O servidor de salas não respondeu e a reserva não foi feita. Envie um novo pedido mais tarde."
INICIO, FIM = "2026-11-03T14:00:00-03:00", "2026-11-03T15:00:00-03:00"
PEDIDO = f"reservar sala=sala-garagem inicio={INICIO} fim={FIM} responsavel=Marty"
VERSAO = "io.modelcontextprotocol/protocolVersion"
CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"


def porta_livre() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def textos(mensagens: list[dict]) -> list[str]:
    return [parte["text"] for m in mensagens for parte in m["parts"]]


class Coletor(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.linhas: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.linhas.append(record.getMessage())


class AmbienteTest(unittest.TestCase):
    intervalo_da_limpeza = 0.02

    def setUp(self) -> None:
        self.atraso = 0.0
        self.atraso_do_agente = 0.0
        self.estados: list[str] = []
        self.respostas: list[str] = []
        self.falha_na_retomada: MCPError | None = None
        self.falha_antes_do_envio: MCPError | None = None  # o servidor MCP não chega a receber a chamada
        self.falha_na_resposta: MCPError | None = None  # o servidor MCP executa, e a resposta se perde
        self.chamadas = 0  # `tools/call` feitos pelo agente
        self.liberar_retomada: threading.Event | None = None
        self.retomada_chegou = threading.Event()

        # Os relógios só andam quando o teste manda: 899 e 900 segundos são exatos.
        agora, agora_do_agente = time.time(), time.monotonic()
        relogio = types.SimpleNamespace(time=lambda: agora + self.atraso)
        self._trocar(estado_do_sdk, "time", relogio)
        relogio_do_agente = types.SimpleNamespace(monotonic=lambda: agora_do_agente + self.atraso_do_agente)
        self._trocar(ponte, "time", relogio_do_agente)
        self._trocar(ponte, "INTERVALO_DA_LIMPEZA", self.intervalo_da_limpeza)
        self._observar_chamadas()
        self._observar_ponte()
        self.log = Coletor()
        logging.getLogger("agente").addHandler(self.log)
        self.addCleanup(logging.getLogger("agente").removeHandler, self.log)

        self.segredo = secrets.token_hex(32)
        porta_mcp, porta_agente = porta_livre(), porta_livre()
        self.url_mcp = f"http://127.0.0.1:{porta_mcp}/mcp"
        self.url_a2a = f"http://127.0.0.1:{porta_agente}{agente.CAMINHO_A2A}"
        self._trocar(agente, "URL_MCP", self.url_mcp)
        self.agenda = servidor.Agenda(servidor.PASTA_DADOS)
        mcp = servidor.criar_servidor(self.agenda, self.segredo)
        self.parar_mcp = self._subir(mcp.streamable_http_app(json_response=True, stateless_http=True), porta_mcp)
        self._subir(agente.criar_app(), porta_agente)

    # --- apoio

    def _trocar(self, alvo: object, nome: str, valor: object) -> None:
        troca = mock.patch.object(alvo, nome, valor)
        troca.start()
        self.addCleanup(troca.stop)

    def _observar_chamadas(self) -> None:
        """Guarda os estados emitidos, para procurar vazamento, e injeta a falha pedida pelo teste."""
        original = CentralDeSalas.chamar

        async def chamar(central, *args, **kwargs):
            self.chamadas += 1
            if self.falha_antes_do_envio is not None:
                raise self.falha_antes_do_envio
            if kwargs.get("request_state") is not None and self.falha_na_retomada is not None:
                raise self.falha_na_retomada
            resultado = await original(central, *args, **kwargs)
            if estado := getattr(resultado, "request_state", None):
                self.estados.append(estado)
            if self.falha_na_resposta is not None:
                raise self.falha_na_resposta
            if kwargs.get("request_state") is not None and self.liberar_retomada is not None:
                # O servidor MCP já respondeu, mas o agente ainda não recebeu.
                self.retomada_chegou.set()
                while not self.liberar_retomada.is_set():
                    await asyncio.sleep(0.01)
            return resultado

        self._trocar(CentralDeSalas, "chamar", chamar)

    def _observar_ponte(self) -> None:
        """Dá acesso à ponte criada pela aplicação, para contar as pausas guardadas."""
        original = agente.Ponte

        def criar(*args, **kwargs):
            self.ponte = original(*args, **kwargs)
            return self.ponte

        self._trocar(agente, "Ponte", criar)

    @property
    def pausas(self) -> dict:
        return self.ponte._pausas

    def esperar(self, condicao, motivo: str, limite: float = 5) -> None:
        fim = time.monotonic() + limite
        while not condicao():
            self.assertLess(time.monotonic(), fim, motivo)
            time.sleep(0.01)

    def avisar_entrada(self, metodo: str) -> threading.Event:
        """Sinaliza quando o SDK chama `execute` ou `cancel` da ponte.

        Daí até a disputa pela trava não há `await`: ao receber o sinal, a chamada já espera.
        """
        original, entrou = getattr(self.ponte, metodo), threading.Event()

        async def avisar(*args):
            entrou.set()
            await original(*args)

        self._trocar(self.ponte, metodo, avisar)
        return entrou

    def esperar_rodadas(self) -> None:
        """Deixa a limpeza agendada rodar algumas vezes."""
        time.sleep(self.intervalo_da_limpeza * 8)

    def _subir(self, app: object, porta: int) -> Callable[[], None]:
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=porta, log_level="error"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()

        def parar() -> None:
            server.should_exit = True
            thread.join(10)

        self.addCleanup(parar)
        limite = time.monotonic() + 10
        while not server.started:
            self.assertLess(time.monotonic(), limite, "o servidor não subiu")
            time.sleep(0.02)
        return parar

    def _post(self, url: str, metodo: str, params: dict, headers: dict | None = None) -> dict:
        corpo = json.dumps({"jsonrpc": "2.0", "id": secrets.token_hex(4), "method": metodo, "params": params})
        cabecalhos = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        pedido = urllib.request.Request(url, corpo.encode(), {**cabecalhos, **(headers or {})})
        with urllib.request.urlopen(pedido, timeout=15) as resposta:
            return json.load(resposta)

    def _a2a(self, metodo: str, params: dict) -> dict:
        resposta = self._post(self.url_a2a, metodo, params)
        self.respostas.append(json.dumps(resposta))
        return resposta

    def enviar(self, texto: str, task_id: str | None = None) -> dict:
        mensagem = {"messageId": secrets.token_hex(4), "role": "ROLE_USER", "parts": [{"text": texto}]}
        if task_id:
            mensagem["taskId"] = task_id
        return self._a2a("SendMessage", {"message": mensagem})

    def pausar(self) -> str:
        task = self.enviar(PEDIDO)["result"]["task"]
        self.assertEqual(task["status"]["state"], "TASK_STATE_INPUT_REQUIRED")
        return task["id"]

    def obter(self, task_id: str) -> dict:
        return self._a2a("GetTask", {"id": task_id})["result"]

    def reservas_na_mirante(self) -> list[dict]:
        params = {
            "name": "consultar_disponibilidade",
            "arguments": {"sala": "sala-mirante", "inicio": INICIO, "fim": FIM},
            "_meta": {VERSAO: "2026-07-28", CAPABILITIES: {}},
        }
        headers = {
            "MCP-Protocol-Version": "2026-07-28",
            "Mcp-Method": "tools/call",
            "Mcp-Name": "consultar_disponibilidade",
        }
        return self._post(self.url_mcp, "tools/call", params, headers)["result"]["structuredContent"]["conflitos"]

    def conferir_falha(self, task_id: str, resposta: dict, mensagem: str) -> None:
        for task in (resposta["result"]["task"], self.obter(task_id)):
            self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
            self.assertEqual(textos([task["status"]["message"]]), [mensagem])
            self.assertIn(mensagem, textos(task["history"]))
            self.assertFalse(task.get("artifacts"))

    def conferir_privacidade(self) -> None:
        self.assertTrue(self.estados)
        saida = "\n".join(self.respostas + self.log.linhas)
        for valor in (*self.estados, self.segredo):
            self.assertNotIn(valor, saida)
