"""Limpeza automática das pausas abandonadas.

    python -m unittest discover -s testes -b -v
"""

import asyncio
import json
import threading
import time
import unittest

from apoio import FIM, INICIO, ORIENTACAO, PEDIDO, AmbienteTest, textos

import agente


class LimpezaAgendadaTest(AmbienteTest):
    """A rotina agendada roda sozinha: nenhum teste desta classe chama o método de limpeza."""

    def conferir_encerrada(self, task_id: str) -> dict:
        task = self.obter(task_id)
        self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
        self.assertEqual(textos([task["status"]["message"]]), [ORIENTACAO])
        self.assertEqual(textos(task["history"]).count(ORIENTACAO), 1)
        self.assertFalse(task.get("artifacts"))
        return task

    def concluir(self, task_id: str, sala: str = "sala-mirante") -> dict:
        task = self.enviar(f"escolha={sala}", task_id)["result"]["task"]
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        return json.loads(task["artifacts"][0]["parts"][0]["text"])

    def test_pausa_abandonada_e_encerrada_sem_trafego(self) -> None:
        for idade in (900, 901):
            with self.subTest(idade=idade):
                self.atraso_do_agente = 0
                pausada = self.enviar(PEDIDO)["result"]["task"]
                self.assertEqual(len(self.pausas), 1)

                self.atraso_do_agente = idade
                # Nenhuma requisição daqui até a pausa sumir.
                self.esperar(lambda: not self.pausas, "a pausa vencida continua guardada")

                task = self.conferir_encerrada(pausada["id"])
                self.assertEqual(task["contextId"], pausada["contextId"])
                self.assertEqual(
                    textos(task["history"]), [PEDIDO, "alternativas: sala-fusca, sala-mirante", ORIENTACAO]
                )
                self.assertEqual(self.reservas_na_mirante(), [])
                self.assertIn("terminal", self.enviar("escolha=sala-mirante", pausada["id"])["error"]["message"])
                self.esperar_rodadas()
                self.assertEqual(self.obter(pausada["id"]), task)
        self.conferir_privacidade()

    def test_pausa_dentro_do_prazo_e_preservada(self) -> None:
        task_id = self.pausar()
        self.atraso_do_agente = 899
        self.esperar_rodadas()
        self.assertEqual(self.obter(task_id)["status"]["state"], "TASK_STATE_INPUT_REQUIRED")

        reserva = self.concluir(task_id)
        self.assertEqual([r["id"] for r in self.reservas_na_mirante()], [reserva["reserva"]])
        self.assertFalse(self.pausas)

    def test_escolha_invalida_e_consulta_nao_renovam_o_prazo(self) -> None:
        task_id = self.pausar()
        self.atraso_do_agente = 890
        resposta = self.enviar("escolha=sala-aquario", task_id)["result"]["task"]
        self.assertEqual(resposta["status"]["state"], "TASK_STATE_INPUT_REQUIRED")
        self.obter(task_id)

        self.atraso_do_agente = 900
        self.esperar(lambda: not self.pausas, "a escolha inválida renovou o prazo")
        self.conferir_encerrada(task_id)

    def test_nova_pergunta_do_mcp_recebe_prazo_proprio(self) -> None:
        primeira, segunda = self.pausar(), self.pausar()
        self.concluir(primeira, "sala-fusca")

        self.atraso_do_agente = 800
        resposta = self.enviar("escolha=sala-fusca", segunda)["result"]["task"]
        self.assertEqual(textos([resposta["status"]["message"]]), ["alternativas: sala-mirante"])

        self.atraso_do_agente = 1690
        self.esperar_rodadas()
        self.assertEqual(self.obter(segunda)["status"]["state"], "TASK_STATE_INPUT_REQUIRED")

        self.atraso_do_agente = 1701
        self.esperar(lambda: not self.pausas, "a segunda pausa não venceu")
        self.conferir_encerrada(segunda)

    def test_task_vencida_nao_afeta_outra_valida(self) -> None:
        vencida = self.pausar()
        self.atraso_do_agente = 100
        valida = self.pausar()

        self.atraso_do_agente = 950
        self.esperar(lambda: vencida not in self.pausas, "a pausa vencida continua guardada")
        self.conferir_encerrada(vencida)
        self.assertEqual(list(self.pausas), [valida])
        self.concluir(valida)
        self.assertEqual(len(self.reservas_na_mirante()), 1)

    def test_retomada_em_andamento_nao_e_encerrada(self) -> None:
        task_id = self.pausar()
        self.liberar_retomada = threading.Event()
        respostas: list[dict] = []
        envio = threading.Thread(target=lambda: respostas.append(self.enviar("escolha=sala-mirante", task_id)))
        envio.start()
        self.assertTrue(self.retomada_chegou.wait(5))

        self.atraso_do_agente = 901
        self.esperar_rodadas()
        self.assertIn(task_id, self.pausas)
        self.liberar_retomada.set()
        envio.join(10)

        self.assertEqual(respostas[0]["result"]["task"]["status"]["state"], "TASK_STATE_COMPLETED")
        self.esperar_rodadas()
        task = self.obter(task_id)
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertNotIn(ORIENTACAO, textos(task["history"]))
        self.assertEqual(len(self.reservas_na_mirante()), 1)

    def test_cancelamento_espera_a_retomada_em_andamento(self) -> None:
        task_id = self.pausar()
        self.liberar_retomada = threading.Event()
        cancelamentos: list[dict] = []
        envio = threading.Thread(target=self.enviar, args=("escolha=sala-mirante", task_id))
        envio.start()
        self.assertTrue(self.retomada_chegou.wait(5))
        cancelar = threading.Thread(
            target=lambda: cancelamentos.append(self._a2a("CancelTask", {"id": task_id}))
        )
        chegou = self.avisar_entrada("cancel")
        cancelar.start()
        self.assertTrue(chegou.wait(5))
        self.liberar_retomada.set()
        envio.join(10)
        cancelar.join(10)

        # A sala já tinha sido reservada: a Task não pode dizer que foi cancelada.
        self.assertFalse(envio.is_alive() or cancelar.is_alive())
        self.assertEqual(self.obter(task_id)["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertEqual(cancelamentos[0]["result"]["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertEqual(len(self.reservas_na_mirante()), 1)

    def test_cancelamento_de_task_pausada_libera_a_pausa(self) -> None:
        task_id = self.pausar()
        self._a2a("CancelTask", {"id": task_id})
        self.assertFalse(self.pausas)
        self.atraso_do_agente = 901
        self.esperar_rodadas()
        task = self.obter(task_id)
        self.assertEqual(task["status"]["state"], "TASK_STATE_CANCELED")
        self.assertNotIn(ORIENTACAO, textos(task["history"]))

    def test_falha_de_gravacao_e_repetida_sem_parar_as_demais(self) -> None:
        com_falha, outra = self.pausar(), self.pausar()
        gravar = self.ponte._tasks.save
        falhas: list[str] = []
        permitir = threading.Event()

        async def gravar_com_falha(task, contexto):
            if task.id == com_falha and not permitir.is_set():
                falhas.append(task.id)
                raise OSError("disco cheio")
            await gravar(task, contexto)

        self._trocar(self.ponte._tasks, "save", gravar_com_falha)
        self.atraso_do_agente = 901
        self.esperar(lambda: outra not in self.pausas, "a falha interrompeu as demais")
        self.conferir_encerrada(outra)
        self.esperar(lambda: len(falhas) >= 2, "a gravação não foi repetida")
        self.assertIn(com_falha, self.pausas)
        self.assertEqual(self.obter(com_falha)["status"]["state"], "TASK_STATE_INPUT_REQUIRED")

        permitir.set()
        self.esperar(lambda: not self.pausas, "a limpeza não se recuperou da falha")
        self.conferir_encerrada(com_falha)
        self.conferir_privacidade()

    def test_rodada_com_erro_inesperado_nao_encerra_a_rotina(self) -> None:
        limpar, falhou = self.ponte.limpar_pausas_vencidas, threading.Event()

        async def limpar_com_erro():
            if not falhou.is_set():
                falhou.set()
                raise RuntimeError("erro inesperado")
            await limpar()

        self._trocar(self.ponte, "limpar_pausas_vencidas", limpar_com_erro)
        task_id = self.pausar()
        self.assertTrue(falhou.wait(5))
        self.atraso_do_agente = 901
        self.esperar(lambda: not self.pausas, "a rotina parou depois do erro")
        self.conferir_encerrada(task_id)

    def test_escolha_que_chega_durante_a_limpeza(self) -> None:
        task_id = self.pausar()
        gravar = self.ponte._tasks.save
        gravando, liberar = threading.Event(), threading.Event()

        async def gravar_devagar(task, contexto):
            if not gravando.is_set():
                gravando.set()
                while not liberar.is_set():
                    await asyncio.sleep(0.01)
            await gravar(task, contexto)

        self._trocar(self.ponte._tasks, "save", gravar_devagar)
        self.atraso_do_agente = 901
        self.assertTrue(gravando.wait(5))
        respostas: list[dict] = []
        envio = threading.Thread(target=lambda: respostas.append(self.enviar("escolha=sala-mirante", task_id)))
        chegou = self.avisar_entrada("execute")
        envio.start()
        self.assertTrue(chegou.wait(5))
        liberar.set()
        envio.join(10)

        self.assertEqual(textos([respostas[0]["result"]["task"]["status"]["message"]]), [ORIENTACAO])
        self.conferir_encerrada(task_id)
        self.assertEqual(self.reservas_na_mirante(), [])


    def test_limpeza_espera_a_ultima_pergunta_ser_gravada(self) -> None:
        task_id = self.pausar()
        gravada = self.pausas[task_id].ultima_pergunta
        self.pausas[task_id].ultima_pergunta = "publicada-mas-ainda-nao-gravada"
        self.atraso_do_agente = 901
        self.esperar_rodadas()
        self.assertEqual(self.obter(task_id)["status"]["state"], "TASK_STATE_INPUT_REQUIRED")

        self.pausas[task_id].ultima_pergunta = gravada
        self.esperar(lambda: not self.pausas, "a pausa vencida continua guardada")
        self.conferir_encerrada(task_id)


class RotinasLiberadasTest(AmbienteTest):
    """Depois do prazo ocioso, o SDK descarta as rotinas da Task parada e a relê do armazenamento."""

    def setUp(self) -> None:
        self._trocar(agente, "PRAZO_DA_PAUSA", 0.05)
        super().setUp()

    def test_retomada_e_limpeza_funcionam_sem_as_rotinas_do_sdk(self) -> None:
        valida, vencida = self.pausar(), self.pausar()
        time.sleep(0.3)
        task = self.enviar("escolha=sala-mirante", valida)["result"]["task"]
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")

        self.atraso_do_agente = 900
        self.esperar(lambda: not self.pausas, "a pausa vencida continua guardada")
        self.assertEqual(textos([self.obter(vencida)["status"]["message"]]), [ORIENTACAO])
        self.assertIn("terminal", self.enviar("escolha=sala-fusca", vencida)["error"]["message"])


class AntesDaVarreduraTest(AmbienteTest):
    """Com a próxima varredura distante, quem trata o vencimento é a continuação."""

    intervalo_da_limpeza = 3600

    def test_continuacao_tardia_recebe_a_orientacao(self) -> None:
        for texto in ("escolha=sala-mirante", "escolha=recusar", "escolha=sala-aquario"):
            with self.subTest(texto):
                self.atraso_do_agente = 0
                task_id = self.pausar()
                self.atraso_do_agente = 900
                # O servidor MCP ainda aceitaria o estado: a recusa é do prazo do agente.
                self.conferir_falha(task_id, self.enviar(texto, task_id), ORIENTACAO)
                self.assertFalse(self.pausas)
                self.assertEqual(self.reservas_na_mirante(), [])

    def test_escolha_sem_pausa_nao_vira_pedido_novo(self) -> None:
        task_id = self.pausar()
        self.pausas.clear()
        self.conferir_falha(task_id, self.enviar("escolha=sala-mirante", task_id), ORIENTACAO)

        task_id = self.pausar()
        self.pausas.clear()
        outro = f"reservar sala=sala-mirante inicio={INICIO} fim={FIM} responsavel=Doc"
        self.conferir_falha(task_id, self.enviar(outro, task_id), ORIENTACAO)
        self.assertEqual(self.reservas_na_mirante(), [])


class CicloDeVidaTest(unittest.TestCase):
    def test_uma_rotina_por_agente_e_nenhuma_apos_o_desligamento(self) -> None:
        async def rodar() -> tuple[int, set]:
            antes = asyncio.all_tasks()
            app = agente.criar_app()
            async with app.router.lifespan_context(app):
                await asyncio.sleep(0)
                rotinas = [t for t in asyncio.all_tasks() if t.get_name() == "limpeza-de-pausas"]
            return len(rotinas), asyncio.all_tasks() - antes

        rotinas, restantes = asyncio.run(rodar())
        self.assertEqual(rotinas, 1)
        self.assertEqual(restantes, set())


if __name__ == "__main__":
    unittest.main()
