"""Regras de sala: o único lugar da entrega que conhece conflito, política e alternativas.

Não importa nada de MCP. As mensagens de erro são as do enunciado, sem mudança.
"""

import json
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

SAO_PAULO = timezone(timedelta(hours=-3))
ABERTURA = time(8, 0)
FECHAMENTO = time(20, 0)
DURACAO_MAXIMA = timedelta(hours=2)
MAXIMO_DE_ALTERNATIVAS = 3


class RegraViolada(Exception):
    """Pedido recusado por uma regra de negócio. O texto vai para o cliente."""


@dataclass(frozen=True)
class Sala:
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


@dataclass(frozen=True)
class Reserva:
    id: str
    sala: str
    inicio: str
    fim: str
    responsavel: str


def _instante(texto: str) -> datetime:
    try:
        instante = datetime.fromisoformat(texto)
    except ValueError:
        instante = None
    if instante is None or instante.tzinfo is None:
        raise RegraViolada(f"Data invalida: use ISO 8601 com fuso horario, recebido {texto}")
    return instante


class Agenda:
    """Salas fixas e reservas em memória, carregadas dos JSON do starter."""

    def __init__(self, pasta_dados: Path) -> None:
        salas = json.loads((pasta_dados / "salas.json").read_text(encoding="utf-8"))
        reservas = json.loads((pasta_dados / "reservas.json").read_text(encoding="utf-8"))
        self._salas = {s["id"]: Sala(**s) for s in salas}
        self._reservas = [Reserva(**r) for r in reservas]
        self._proximo = 1 + max((int(r.id.removeprefix("res-")) for r in self._reservas), default=0)

    def salas(self) -> list[Sala]:
        return list(self._salas.values())

    def validar(self, sala: str, inicio: str, fim: str) -> None:
        """Aplica as regras na ordem em que o enunciado as lista."""
        if sala not in self._salas:
            raise RegraViolada(f"Sala inexistente: {sala}")
        comeco, termino = _instante(inicio), _instante(fim)
        for instante in (comeco, termino):
            if not ABERTURA <= instante.astimezone(SAO_PAULO).time() <= FECHAMENTO:
                raise RegraViolada("Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00")
        if termino - comeco > DURACAO_MAXIMA:
            raise RegraViolada("Duracao acima do limite: a politica permite no maximo 2 horas")
        if termino <= comeco:
            raise RegraViolada("Intervalo invalido: fim deve ser posterior a inicio")

    def conflitos(self, sala: str, inicio: str, fim: str) -> list[Reserva]:
        comeco, termino = _instante(inicio), _instante(fim)
        return [
            r
            for r in self._reservas
            if r.sala == sala and _instante(r.inicio) < termino and comeco < _instante(r.fim)
        ]

    def alternativas(self, sala: str, inicio: str, fim: str) -> list[str]:
        """Salas livres com capacidade igual ou maior, da menor para a maior, no máximo três."""
        minima = self._salas[sala].capacidade
        livres = [
            s for s in self._salas.values() if s.capacidade >= minima and not self.conflitos(s.id, inicio, fim)
        ]
        livres.sort(key=lambda s: (s.capacidade, s.id))
        return [s.id for s in livres[:MAXIMO_DE_ALTERNATIVAS]]

    def reservar(self, sala: str, inicio: str, fim: str, responsavel: str) -> Reserva:
        reserva = Reserva(f"res-{self._proximo:04d}", sala, inicio, fim, responsavel)
        self._proximo += 1
        self._reservas.append(reserva)
        return reserva
