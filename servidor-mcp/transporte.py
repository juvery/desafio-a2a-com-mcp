"""Camada HTTP em volta do endpoint do SDK: registro em stderr e recusa do modo com sessão.

O registro fica aqui, e não num middleware do SDK, porque um request sem `_meta` é
recusado antes de chegar aos middlewares, e o enunciado pede o registro de todos.
"""

import json
import sys
from typing import Any

from mcp.shared.inbound import ERROR_CODE_HTTP_STATUS, InboundLadderRejection, classify_inbound_request
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


def _registrar(corpo: Any) -> None:
    corpo = corpo if isinstance(corpo, dict) else {}
    params = corpo.get("params") if isinstance(corpo.get("params"), dict) else {}
    meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
    cliente = meta.get("io.modelcontextprotocol/clientInfo")
    campos = {
        "metodo": corpo.get("method"),
        "id": corpo.get("id"),
        "traceparent": meta.get("traceparent"),
        "nome": params.get("name") or params.get("uri"),
        "retry": "requestState" in params,
        "cliente": cliente.get("name") if isinstance(cliente, dict) else None,
    }
    # json.dumps escapa quebras de linha: valor vindo do cliente não forja outra linha de log.
    print("[mcp] " + " ".join(f"{k}={json.dumps(v)}" for k, v in campos.items()), file=sys.stderr, flush=True)


class RegistroESemSessao:
    """Registra cada request e impede o SDK de cair no protocolo antigo, que tem sessão.

    Sem o header `MCP-Protocol-Version`, ou com uma versão anterior, o SDK atende pelo
    handshake `initialize` e infere o que falta. Aqui o request passa pela mesma
    validação da revisão 2026-07-28, que responde -32602 quando falta o `_meta`.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            await self._app(scope, receive, send)
            return

        mensagens: list[Message] = []
        while True:
            mensagem = await receive()
            mensagens.append(mensagem)
            if mensagem["type"] != "http.request" or not mensagem.get("more_body"):
                break
        bruto = b"".join(m.get("body", b"") for m in mensagens)
        try:
            corpo = json.loads(bruto)
        except ValueError:
            corpo = None
        _registrar(corpo)

        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        versao = headers.get("mcp-protocol-version")
        if isinstance(corpo, dict) and (versao is None or versao in HANDSHAKE_PROTOCOL_VERSIONS):
            recusa = classify_inbound_request(corpo, headers=headers)
            if isinstance(recusa, InboundLadderRejection):
                erro = {"code": recusa.code, "message": recusa.message}
                if recusa.data is not None:
                    erro["data"] = recusa.data
                await JSONResponse(
                    {"jsonrpc": "2.0", "id": corpo.get("id"), "error": erro},
                    status_code=ERROR_CODE_HTTP_STATUS.get(recusa.code, 400),
                )(scope, receive, send)
                return

        async def reler() -> Message:
            return mensagens.pop(0) if mensagens else await receive()

        await self._app(scope, reler, send)
