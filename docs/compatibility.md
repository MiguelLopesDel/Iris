# Compatibilidade entre as partes do Iris

Quatro programas conversam pela API: o **servidor**, o **app Android**, o
**iris-sync** (pastas de um computador) e o **worker de IA**. A página web vem do
próprio servidor e sempre combina com ele. Os quatro saem juntos em cada release,
mas rodam separados, então qualquer mistura acontece na prática: um celular que
não atualizou, um computador que ficou meses desligado, um servidor atualizado
antes dos clientes.

## Como eles se reconhecem

- Todo cliente diz quem é em toda requisição:
  `X-Iris-Client: <tipo>/<versão>; protocol=<n>` (`android`, `iris-sync`, `ai-worker`).
- Toda resposta diz qual servidor é:
  `X-Iris-Server: iris/<versão>; protocol=<n>; min-protocol=<m>`.
- `GET /api/version` e `GET /healthz` (públicos) dizem o mesmo, mais a versão do
  iris-sync que o servidor distribui.
- Cliente sem o cabeçalho é anterior a tudo isso e conta como protocolo 1.

## Os números (`core/instance/compat.py`)

| constante | onde | significa |
|---|---|---|
| `PROTOCOL` | servidor | a API que este servidor fala |
| `MIN_PROTOCOL` | servidor | o cliente mais antigo que ainda é atendido |
| `PROTOCOL` | `ServerCompat.kt`, `iris_sync.py` | a API que o cliente fala |
| `MIN_SERVER_PROTOCOL` | `ServerCompat.kt` | o servidor mais antigo com que o app funciona |

## A faixa compatível

Cada lado atende uma faixa, não uma versão exata: o servidor atende clientes de
`MIN_PROTOCOL` até `PROTOCOL`, e o app aceita servidores a partir de
`MIN_SERVER_PROTOCOL`. O número da versão (0.15.0, 0.16.0…) não entra na
conta, só o protocolo, e ele só sobe quando uma mudança quebraria quem não a
conhece.

`COMPAT_WINDOW` (hoje 1) garante o mínimo da faixa: nenhum lado recusa o outro
por estar até esse tanto de protocolos atrás. O teste
`test_each_side_keeps_serving_the_previous_protocols` falha se `MIN_PROTOCOL`
ou `MIN_SERVER_PROTOCOL` subirem além disso. Assim, atualizar um programa
qualquer, em qualquer ordem, nunca o separa dos outros; só um atraso maior que a
janela pode, e mesmo assim a atualização do app e a do iris-sync continuam
sendo servidas.

## Quando subir cada um

- **Nada muda para clientes antigos** (rota nova, campo novo opcional na
  resposta): nenhum número sobe. O cliente novo trata a ausência num servidor
  antigo (404, campo faltando) e desliga só aquela função.
- **Mudança que um cliente antigo não entenderia** (campo obrigatório novo,
  formato diferente, rota removida): suba `PROTOCOL` no servidor e nos clientes
  que já falam a versão nova. Mantenha o comportamento antigo para os clientes
  que mandam o protocolo anterior enquanto `MIN_PROTOCOL` permitir.
- **Deixar de atender clientes antigos**: suba `MIN_PROTOCOL`. Eles recebem
  **426** com uma mensagem que diz o que atualizar, nunca uma resposta pela
  metade. Faça isso só numa release *major* (mudança incompatível em SemVer) e
  diga nas notas.
- **O app precisa de algo novo do servidor**: suba `MIN_SERVER_PROTOCOL` no app.
  Num servidor mais antigo, o app mostra "o servidor precisa ser atualizado".

## O que cada cliente faz

- **App**: mostra no topo da galeria "Atualize o app" (com a mensagem do
  servidor) ou "o servidor precisa ser atualizado". A verificação de atualização
  do app continua funcionando mesmo para uma versão recusada.
- **iris-sync**: atualiza-se sozinho a partir do servidor (a cada 6 horas e ao
  iniciar). Se o servidor o recusar antes disso, registra o motivo e tenta se
  atualizar de hora em hora.
- **Worker de IA**: roda de uma cópia do repositório; recusado, avisa para dar
  `git pull` e tenta de novo com espera longa.

`tests/test_compat.py` garante que o que sai junto numa release é compatível.
