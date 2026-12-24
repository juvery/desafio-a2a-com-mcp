# A Ponte: um agente A2A com MCP por dentro

Reserva de salas da Hill Valley Tech em dois processos Python:

- `servidor-mcp/`: servidor MCP em Streamable HTTP, com três tools, um resource e o ciclo de MRTR.
- `agente/`: host MCP por dentro e servidor A2A 1.0 por fora. Não usa LLM e não conhece regra de sala.

```
cliente A2A ──SendMessage──▶ agente (7300) ──tools/call──▶ servidor MCP (7301)
            ◀─INPUT_REQUIRED─  guarda o    ◀─input_required─  sela o pedido
            ──escolha=...───▶  requestState ──retry, id novo──▶  no requestState
```

## Como rodar

Requisitos: Python 3.11 ou superior (exigência do pacote `mcp` 2.4.0) e as portas 7300 e 7301 livres.
Os comandos partem da raiz do repositório.

### Linux e macOS

Instalação:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install .
```

Terminal 1, servidor MCP. O log de cada request sai no stderr deste terminal:

```bash
export REQUEST_STATE_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
.venv/bin/python servidor-mcp/servidor.py
```

Terminal 2, agente:

```bash
.venv/bin/python agente/agente.py
```

Terminal 3, validador:

```bash
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

### Windows (PowerShell)

Instalação:

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install .
```

Terminal 1, servidor MCP:

```powershell
$env:REQUEST_STATE_SECRET = python -c "import secrets; print(secrets.token_hex(32))"
.venv\Scripts\python servidor-mcp\servidor.py
```

Terminal 2, agente:

```powershell
.venv\Scripts\python agente\agente.py
```

Terminal 3, validador:

```powershell
python validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

No Windows, cada chamada a `localhost` pode levar cerca de 2 segundos, porque o sistema tenta `::1`
antes de `127.0.0.1`. Com `http://127.0.0.1:7300` e `http://127.0.0.1:7301` o validador termina em
cerca de 1 segundo.

### Observações

- **Reinicie os dois processos antes de cada execução do validador.** As reservas ficam em memória, e
  as de uma execução mudam o resultado da seguinte.
- **Para testar o retry depois de reiniciar o servidor MCP, suba-o de novo no mesmo terminal**, com a
  mesma `REQUEST_STATE_SECRET`. Com outra chave, o estado antigo é recusado, como deve ser.
- A chave precisa de 32 bytes ou mais. Sem ela, o servidor não sobe e mostra o comando que a gera.
- As versões estão travadas no `pyproject.toml`. O `uv.lock` trava também as dependências indiretas:
  com `uv`, use `uv sync --frozen` no lugar dos dois comandos de instalação. Ele também baixa um
  Python compatível quando o da máquina é anterior ao 3.11.
- **Os testes manuais com `curl` também partem de processos recém-iniciados.** Depois do validador, várias
  salas já estão ocupadas às 14h, e as respostas mudam.
- No stderr do servidor MCP, as linhas do agente terminam com `cliente="agente-central-de-salas"`, e as de uma
  retomada trazem `retry=true`. As linhas com `cliente=null` são do validador. Os
  corpos de `exemplos/wire/`, quando enviados com `curl`, levam o mesmo nome do agente:

```
[mcp] metodo="tools/list" id=1 traceparent="00-<trace-id>-<span-id>-01" nome=null retry=false cliente="agente-central-de-salas"
```
- **Testes da retomada, da limpeza das pausas e da perda de resposta**, com os relógios simulados: com o Python do
  ambiente virtual, rode `python -m unittest discover -s testes -b -v`. Eles usam portas próprias e não dependem dos dois processos.
- Variáveis opcionais: `MCP_PORTA` (7301), `AGENTE_PORTA` (7300) e `MCP_URL` (`http://127.0.0.1:7301/mcp`).

## Onde a ponte acontece

A ponte fica em [`agente/ponte.py`](agente/ponte.py), nos dois pontos marcados com o comentário `PONTE`.
**Na ida**, em `Ponte._traduzir`, um `InputRequiredResult` vindo do servidor MCP vira uma `Pausa`,
guardada sob o id da Task com o `requestState`, a chave da elicitation e as opções. Em seguida a Task vai
para `TASK_STATE_INPUT_REQUIRED` com a linha `alternativas: ...`. **Na volta**, em `Ponte._continuar`, o
`SendMessage` com `escolha=...` recupera a `Pausa` daquela Task e repete o mesmo `tools/call` com um id
novo, levando `inputResponses` com a chave do servidor e o `requestState` como chegou. Do outro lado, em
[`servidor-mcp/servidor.py`](servidor-mcp/servidor.py), `pedir_escolha` termina a resposta com a pergunta
e `retomar` conclui o pedido a partir do que veio selado.

## Decisões técnicas

### Proteção do `requestState`

- **Cifra:** AES-256-GCM, pelo `RequestStateSecurity` do SDK, com a chave derivada de
  `REQUEST_STATE_SECRET`. O estado fica ilegível para o cliente, e qualquer alteração gera `-32602`.
- **Validade:** 15 minutos. Depois disso, `-32602`. Nesse caso o agente termina a Task em
  `TASK_STATE_FAILED`, com uma mensagem que orienta a enviar um novo pedido, e nada é reservado.
- **Conteúdo:** o pedido inteiro (sala, início, fim, responsável) e as alternativas oferecidas. O servidor
  não guarda nada entre a pergunta e o retry, por isso o retry funciona depois de um reinício.
- **Argumentos do retry:** não são usados. O SDK recusa o estado quando eles divergem do que foi selado.

### Fluxo manual de MRTR, e não `Resolve`

O SDK Python também oferece `Resolve(...)`, que pergunta e retoma sozinho. Ele roda a verificação de
conflito de novo no retry (`mcp/server/mcpserver/resolve.py`, linhas 13 e 14: `Resolver bodies may re-run on every
round`). Se o conflito vinha de uma reserva em memória e o servidor reiniciou, não há mais
pergunta a fazer, e a tool reservaria a sala original mesmo que o usuário tivesse recusado. Com o fluxo
manual, o retry obedece ao que foi perguntado e respondido.

Se a sala escolhida for ocupada durante a pausa, o servidor pergunta de novo com a lista atualizada, e a
Task continua em `TASK_STATE_INPUT_REQUIRED`.

### Estado das Tasks

- As Tasks ficam em memória, no `InMemoryTaskStore` do SDK A2A.
- As pausas ficam em um dicionário por id de Task dentro do agente, separadas da Task. Assim o
  `requestState` não aparece em nenhuma resposta A2A.
- Se o agente reiniciar, Tasks e pausas se perdem.

### Limpeza das pausas abandonadas

- **Prazo:** 15 minutos a partir do recebimento da pergunta, o mesmo do `requestState`. O estado é opaco, então o
  prazo é uma constante do agente (`PRAZO_DA_PAUSA`) e precisa acompanhar a do servidor MCP
  (`VALIDADE_DO_ESTADO`). Escolha inválida e `GetTask` não renovam o prazo. Uma pergunta nova do servidor
  recebe prazo próprio.
- **Intervalo:** o agente verifica as pausas a cada 30 segundos, mesmo sem tráfego. Uma Task abandonada termina
  entre 15 minutos e 15 minutos e 30 segundos, em `TASK_STATE_FAILED`, com a orientação de enviar um novo
  pedido no status e no histórico. Ela continua disponível em `GetTask`.
- **Continuação tardia:** vencido o prazo e antes da limpeza, a própria continuação encerra a Task com a mesma
  orientação. Depois da limpeza, ela é recusada com erro.
- **Coordenação:** execução, cancelamento e limpeza usam uma trava por Task. A limpeza não interrompe uma
  retomada em andamento, e o cancelamento espera o desfecho dela: se a reserva saiu, a Task termina concluída.
- **Memória:** cada Task parada mantém rotinas do SDK A2A vivas. `interrupted_task_timeout` as libera após 15
  minutos sem atividade. As Tasks encerradas ficam em memória até o agente parar.

### Reserva sem resposta do servidor MCP

Se a conexão falha na chamada que grava a reserva, a Task termina em `TASK_STATE_FAILED`, no pedido inicial ou
na retomada, e a mensagem diz o que se sabe:

| Falha | Mensagem |
|---|---|
| A resposta se perdeu ou o tempo se esgotou | `Não foi possível confirmar se a reserva foi feita. Confira a sala antes de enviar um novo pedido.` |
| A conexão não chegou a ser aberta | `O servidor de salas não respondeu e a reserva não foi feita. Envie um novo pedido mais tarde.` |

- **Na dúvida, resultado desconhecido:** só a falha ao conectar (`ConnectError` ou `ConnectTimeout`) garante que o
  servidor não recebeu o pedido. O agente decide pelo tipo da exceção e pela causa, porque resposta
  perdida e falha ao conectar chegam com o mesmo código.
- **Sem repetição automática:** se a reserva já existe, o servidor acusaria conflito com ela, e a nova escolha
  criaria outra.
- **Fora desse tratamento:** `tools/list`, `resources/read` e `escolha=recusar` não gravam reserva e mantêm a
  mensagem de erro da chamada. O detalhe técnico fica no log do agente.
- **Conferir a sala:** o agente não tem comando de consulta. A conferência é feita no servidor MCP, com a tool
  `consultar_disponibilidade`.

### Agente como host MCP

- **Descoberta:** a cada pedido novo, o agente chama `tools/list` e usa a tool que exige exatamente os campos
  do pedido. O nome da tool não está no código.
- **Pausa visível:** as chamadas usam `client.session.call_tool(..., allow_input_required=True)`, que devolve o
  `input_required` cru. O `client.call_tool` responderia por callback, e a Task nunca pausaria.
- **Id do retry:** um único cliente MCP vive durante todo o processo. A contagem de ids não recomeça, então
  o retry sempre tem um id diferente do inicial.
- **Trace:** o trace-id do header `traceparent` vai em todos os requests MCP da Task, com um span-id novo em
  cada um. Se a continuação vier sem o header, vale o trace-id com que a Task começou.

### Onde os SDKs pediram ajuste

- **MCP, protocolo antigo:** sem o header `MCP-Protocol-Version`, o SDK atende pelo handshake antigo, com
  versão inferida. Em `mcp/server/streamable_http_manager.py`, linha 193: `header-only era-routing for now`.
  [`servidor-mcp/transporte.py`](servidor-mcp/transporte.py) aplica nesses casos a mesma
  validação da revisão 2026-07-28. O registro em stderr também fica ali, para incluir os requests recusados.
- **A2A, versão:** sem o header `A2A-Version`, o SDK assume 0.3 e recusa o request. Em
  `a2a/utils/version_validator.py`, linha 27: `If the header is missing or empty, it is interpreted as
  constants.PROTOCOL_VERSION_0_3`. O validador não envia esse
  header, então o agente assume 1.0, a única versão que o card declara.
- **A2A, histórico:** o SDK só copia a mensagem de status para `history` na transição seguinte, que não existe
  em estado terminal. Em `a2a/server/tasks/task_manager.py`, linha 281: `if task.status.HasField('message'):
  task.history.append(task.status.message)`, executado antes de gravar o status novo. Por isso a mensagem final passa por `TASK_STATE_WORKING` antes, e o erro da tool fica
  visível no histórico.
- **MCP, prefixo:** as mensagens de erro da tool chegam com o prefixo `Error executing tool <nome>:`, posto
  pelo SDK e aceito pelo enunciado.

## Saída do validador

```
trace-id desta execucao: 3d825f5e710f6ce2a0f3fdee4fce0d03
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```
