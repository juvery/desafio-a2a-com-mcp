"""Regressão da retomada de uma reserva pausada (apontamento P3 da revisão).

Sobe o servidor MCP e o agente reais, cada um na sua porta, e fala com eles por HTTP. O
tempo é simulado só aqui, no módulo do SDK que carimba e confere o `requestState`.

    python -m unittest discover -s testes -v
"""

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
from pathlib import Path
from unittest import mock

RAIZ = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(RAIZ / "servidor-mcp"), str(RAIZ / "agente")]

import mcp.server.request_state as estado_do_sdk  # noqa: E402
import uvicorn  # noqa: E402
from mcp import MCPError  # noqa: E402

import agente  # noqa: E402
import servidor  # noqa: E402
from cliente_mcp import CentralDeSalas  # noqa: E402

ORIENTACAO = "Não foi possível retomar a reserva. Envie um novo pedido."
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


class RetomadaTest(unittest.TestCase):
    def setUp(self) -> None:
        self.atraso = 0.0
        self.estados: list[str] = []
        self.respostas: list[str] = []
        self.falha_na_retomada: MCPError | None = None

        relogio = types.SimpleNamespace(time=lambda: time.time() + self.atraso)
        self._trocar(estado_do_sdk, "time", relogio)
        self._observar_chamadas()
        self.log = Coletor()
        logging.getLogger("agente").addHandler(self.log)
        self.addCleanup(logging.getLogger("agente").removeHandler, self.log)

        self.segredo = secrets.token_hex(32)
        porta_mcp, porta_agente = porta_livre(), porta_livre()
        self.url_mcp = f"http://127.0.0.1:{porta_mcp}/mcp"
        self.url_a2a = f"http://127.0.0.1:{porta_agente}{agente.CAMINHO_A2A}"
        self._trocar(agente, "URL_MCP", self.url_mcp)
        mcp = servidor.criar_servidor(servidor.Agenda(servidor.PASTA_DADOS), self.segredo)
        self._subir(mcp.streamable_http_app(json_response=True, stateless_http=True), porta_mcp)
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
            if kwargs.get("request_state") is not None and self.falha_na_retomada is not None:
                raise self.falha_na_retomada
            resultado = await original(central, *args, **kwargs)
            if estado := getattr(resultado, "request_state", None):
                self.estados.append(estado)
            return resultado

        self._trocar(CentralDeSalas, "chamar", chamar)

    def _subir(self, app: object, porta: int) -> None:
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

    # --- casos

    def test_estado_vencido_orienta_a_enviar_novo_pedido(self) -> None:
        task_id = self.pausar()
        self.assertEqual(self.reservas_na_mirante(), [])

        self.atraso = 901
        resposta = self.enviar("escolha=sala-mirante", task_id)

        self.conferir_falha(task_id, resposta, ORIENTACAO)
        self.assertEqual(self.reservas_na_mirante(), [])
        self.assertIn("terminal", self.enviar("escolha=sala-mirante", task_id)["error"]["message"])
        self.conferir_privacidade()

    def test_estado_dentro_do_prazo_conclui_a_reserva(self) -> None:
        task_id = self.pausar()

        self.atraso = 899
        task = self.enviar("escolha=sala-mirante", task_id)["result"]["task"]

        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertEqual([a["name"] for a in task["artifacts"]], ["reserva"])
        reserva = json.loads(task["artifacts"][0]["parts"][0]["text"])
        self.assertEqual((reserva["sala"], reserva["politica"]), ("sala-mirante", "2026-11-01"))
        self.assertEqual([r["id"] for r in self.reservas_na_mirante()], [reserva["reserva"]])
        self.conferir_privacidade()

    def test_falha_de_uma_task_nao_afeta_a_pausa_de_outra(self) -> None:
        vencida = self.pausar()
        self.atraso = 901
        valida = self.pausar()

        self.conferir_falha(vencida, self.enviar("escolha=sala-mirante", vencida), ORIENTACAO)
        self.assertEqual(self.obter(valida)["status"]["state"], "TASK_STATE_INPUT_REQUIRED")

        self.atraso = 1800
        task = self.enviar("escolha=sala-mirante", valida)["result"]["task"]
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertEqual(len(self.reservas_na_mirante()), 1)

    def test_outros_erros_na_retomada_mantem_a_mensagem_anterior(self) -> None:
        casos = {
            "outro motivo": MCPError(-32602, "parametro ruim", {"reason": "outro"}),
            "sem data": MCPError(-32602, "parametro ruim"),
            "data em outro formato": MCPError(-32602, "parametro ruim", "invalid_request_state"),
            "outro codigo": MCPError(-32603, "parametro ruim", {"reason": "invalid_request_state"}),
        }
        for nome, erro in casos.items():
            with self.subTest(nome):
                self.falha_na_retomada = None
                task_id = self.pausar()
                self.falha_na_retomada = erro
                resposta = self.enviar("escolha=sala-mirante", task_id)
                esperada = f"A chamada ao servidor de salas falhou ({erro.code}): parametro ruim"
                self.conferir_falha(task_id, resposta, esperada)


if __name__ == "__main__":
    unittest.main()
