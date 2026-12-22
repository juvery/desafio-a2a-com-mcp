"""Regressão da retomada de uma reserva pausada (apontamento P3 da revisão).

    python -m unittest discover -s testes -b -v
"""

import json
import unittest

from apoio import ORIENTACAO, AmbienteTest
from mcp import MCPError


class RetomadaTest(AmbienteTest):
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
