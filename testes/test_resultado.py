"""O que o agente diz quando a resposta da reserva não chega.

    python -m unittest discover -s testes -b -v
"""

import json
import unittest
from unittest import mock

import httpx2
from apoio import FIM, INICIO, RESERVA_NAO_FEITA, RESULTADO_DESCONHECIDO, AmbienteTest, textos
from mcp import ConnectionClosedError, MCPError, RequestTimeoutError

from cliente_mcp import CentralDeSalas

PEDIDO_NA_MIRANTE = f"reservar sala=sala-mirante inicio={INICIO} fim={FIM} responsavel=Marty"


def conexao_encerrada(causa: Exception | None) -> ConnectionClosedError:
    """O mesmo erro que o SDK entrega, com a exceção de rede em `__cause__`."""
    erro = ConnectionClosedError(-32000, f"HTTP request failed: {type(causa).__name__}")
    erro.__cause__ = causa
    return erro


def resposta_perdida() -> ConnectionClosedError:
    return conexao_encerrada(httpx2.RemoteProtocolError("Server disconnected without sending a response."))


def falha_ao_conectar() -> ConnectionClosedError:
    return conexao_encerrada(httpx2.ConnectError("All connection attempts failed"))


class ResultadoDaReservaTest(AmbienteTest):
    def conferir_encerrada(self, resposta: dict, mensagem: str, chamadas: int) -> None:
        """A Task falhou com `mensagem`, sem pausa, e nenhuma chamada foi repetida."""
        task_id = resposta["result"]["task"]["id"]
        self.conferir_falha(task_id, resposta, mensagem)
        for task in (resposta["result"]["task"], self.obter(task_id)):
            self.assertEqual(textos(task["history"]).count(mensagem), 1)
        self.assertNotIn(task_id, self.pausas)
        self.assertIn("terminal", self.enviar("escolha=sala-mirante", task_id)["error"]["message"])
        self.assertEqual(self.chamadas, chamadas)

    def test_retomada_com_resposta_perdida(self) -> None:
        task_id = self.pausar()
        self.falha_na_resposta = resposta_perdida()

        resposta = self.enviar("escolha=sala-mirante", task_id)

        self.conferir_encerrada(resposta, RESULTADO_DESCONHECIDO, chamadas=2)
        self.assertEqual(len(self.reservas_na_mirante()), 1)
        self.assertIn("RemoteProtocolError", "\n".join(self.log.linhas))
        self.conferir_privacidade()

    def test_primeira_chamada_com_resposta_perdida(self) -> None:
        self.falha_na_resposta = resposta_perdida()

        resposta = self.enviar(PEDIDO_NA_MIRANTE)

        self.conferir_encerrada(resposta, RESULTADO_DESCONHECIDO, chamadas=1)
        self.assertEqual(len(self.reservas_na_mirante()), 1)

    def test_retomada_com_tempo_esgotado(self) -> None:
        task_id = self.pausar()
        self.falha_na_resposta = RequestTimeoutError(-32001, "Request 'tools/call' timed out")

        resposta = self.enviar("escolha=sala-mirante", task_id)

        self.conferir_encerrada(resposta, RESULTADO_DESCONHECIDO, chamadas=2)
        self.assertEqual(len(self.reservas_na_mirante()), 1)

    def test_retomada_com_o_servidor_parado(self) -> None:
        """Falha de rede de verdade: confirma que o SDK entrega o que os outros testes simulam."""
        task_id = self.pausar()
        self.parar_mcp()

        resposta = self.enviar("escolha=sala-mirante", task_id)

        self.conferir_encerrada(resposta, RESERVA_NAO_FEITA, chamadas=2)
        self.assertEqual(self.agenda.conflitos("sala-mirante", INICIO, FIM), [])
        self.assertIn("ConnectError", "\n".join(self.log.linhas))

    def test_primeira_chamada_sem_conexao(self) -> None:
        causas = {
            "conexão recusada": httpx2.ConnectError("All connection attempts failed"),
            "tempo esgotado ao conectar": httpx2.ConnectTimeout("timed out"),
        }
        for chamadas, (nome, causa) in enumerate(causas.items(), start=1):
            with self.subTest(nome):
                self.falha_antes_do_envio = conexao_encerrada(causa)

                resposta = self.enviar(PEDIDO_NA_MIRANTE)

                self.conferir_encerrada(resposta, RESERVA_NAO_FEITA, chamadas)
                self.assertEqual(self.reservas_na_mirante(), [])

    def test_falha_antes_da_reserva_mantem_a_mensagem_anterior(self) -> None:
        for operacao in ("descobrir_tools", "versao_da_politica"):
            for erro in (resposta_perdida(), falha_ao_conectar()):
                with self.subTest(f"{operacao}, {erro}"):

                    async def falhar(*_, erro=erro):
                        raise erro

                    with mock.patch.object(CentralDeSalas, operacao, falhar):
                        resposta = self.enviar(PEDIDO_NA_MIRANTE)

                    self.conferir_encerrada(
                        resposta, f"A chamada ao servidor de salas falhou (-32000): {erro}", chamadas=0
                    )

    def test_recusa_com_resposta_perdida_nao_fala_em_reserva_a_confirmar(self) -> None:
        task_id = self.pausar()
        erro = self.falha_na_resposta = resposta_perdida()

        resposta = self.enviar("escolha=recusar", task_id)

        self.conferir_encerrada(resposta, f"A chamada ao servidor de salas falhou (-32000): {erro}", chamadas=2)
        self.assertEqual(self.reservas_na_mirante(), [])

    def test_conexao_encerrada_sem_causa_conhecida(self) -> None:
        task_id = self.pausar()
        self.falha_na_resposta = conexao_encerrada(None)

        resposta = self.enviar("escolha=sala-mirante", task_id)

        self.conferir_encerrada(resposta, RESULTADO_DESCONHECIDO, chamadas=2)

    def test_erro_do_servidor_com_o_mesmo_codigo_mantem_a_mensagem_anterior(self) -> None:
        """Um `MCPError` simples é resposta do servidor, mesmo com o código de conexão ou de tempo."""
        for codigo in (-32000, -32001):
            with self.subTest(codigo):
                self.falha_na_retomada = None
                task_id = self.pausar()
                self.falha_na_retomada = MCPError(codigo, "recusado")
                resposta = self.enviar("escolha=sala-mirante", task_id)
                self.conferir_falha(
                    task_id, resposta, f"A chamada ao servidor de salas falhou ({codigo}): recusado"
                )

    def test_falha_de_uma_task_nao_afeta_a_pausa_de_outra(self) -> None:
        perdida, outra = self.pausar(), self.pausar()
        self.falha_na_resposta = resposta_perdida()
        resposta = self.enviar("escolha=sala-mirante", perdida)
        self.falha_na_resposta = None

        self.conferir_encerrada(resposta, RESULTADO_DESCONHECIDO, chamadas=3)
        self.assertEqual(self.obter(outra)["status"]["state"], "TASK_STATE_INPUT_REQUIRED")

        task = self.enviar("escolha=sala-fusca", outra)["result"]["task"]
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertEqual(json.loads(task["artifacts"][0]["parts"][0]["text"])["sala"], "sala-fusca")
        self.assertEqual(len(self.reservas_na_mirante()), 1)


if __name__ == "__main__":
    unittest.main()
