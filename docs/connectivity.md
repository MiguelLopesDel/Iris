# Conectividade: como os aparelhos chegam ao servidor

Este guia descreve como o app Android e o navegador alcançam um servidor Iris, que
garantias cada forma de acesso oferece e como o app decide em quem confiar. Ele vale
para qualquer instalação: domínio público, malha privada, proxy reverso com
certificado próprio ou rede local.

## O modelo

O servidor Iris atende HTTP em `127.0.0.1` (porta `8501` por padrão) e não abre
nenhuma porta na rede por conta própria (ou HTTPS, se você ligar o
[`IRIS_TLS`](#https-servido-pelo-próprio-iris-iris_tls)). Entre os aparelhos e ele sempre existe
alguma coisa que transporta o tráfego e, quase sempre, cuida do TLS:

```
aparelho ──(HTTPS ou rede privada)──► proxy / túnel / malha ──(HTTP local)──► Iris :8501
```

Quem escolhe essa peça é o administrador. O Iris não depende de nenhuma em
particular, e o app se adapta a cada uma pelas opções de confiança descritas abaixo.

## HTTPS servido pelo próprio Iris (`IRIS_TLS`)

A interface web fica **sempre em HTTP** na porta de sempre (`IRIS_PORT`), como em outros
servidores de mídia auto-hospedados: instalar e usar o Iris no navegador nunca mostra
aviso de certificado. Para os aparelhos, o Iris pode atender também **HTTPS numa
segunda porta** (`IRIS_TLS_PORT`, 8443 por padrão):

| `IRIS_TLS` | HTTPS para os aparelhos | Como o app confia |
|---|---|---|
| `off` (padrão) | nenhum; um proxy/malha na frente pode fazer TLS | conforme o proxy (tabela abaixo) |
| `self` | certificado da [chave de identidade](#identidade-do-servidor), emitido por uma autoridade local do próprio servidor | pela chave que veio no QR; nada a configurar |
| `custom` | o seu certificado: `cert.pem` (cadeia completa) e `key.pem` em `data/tls/`, ou os caminhos em `IRIS_TLS_CERT` e `IRIS_TLS_KEY` | conforme a autoridade que o emitiu, mais a identidade |

- Com `self` ou `custom`, **o código de pareamento leva os aparelhos para o HTTPS** sozinho:
  mesmo aberto por `http://host:8501`, o QR oferece `https://host:8443`. Endereços já
  `https://` (um domínio atrás de um proxy) ficam como estão.
- **`self`** nomeia no certificado os endereços de pareamento configurados, os nomes extras
  de `IRIS_TLS_NAMES` e `localhost`, e é reemitido sozinho quando esses nomes mudam ou o
  prazo se aproxima do fim, sempre com a mesma chave: os aparelhos pareados não precisam
  parear de novo. O app confia pela chave, então o nome no certificado não o impede de
  usar outro endereço.
- **Computadores com `self`:** o certificado é emitido por uma **autoridade local** que o
  servidor cria para si (`data/tls/local-ca.crt`, chave em `local-ca.key`). Em
  **Sistema → Abrir com HTTPS sem aviso**, qualquer pessoa com conta baixa essa autoridade
  (`/api/tls/ca.crt`), confere o código e a impressão digital e confia nela uma vez no
  computador; daí em diante o navegador abre o HTTPS do Iris sem aviso. A autoridade só
  pode emitir para os nomes do certificado (*name constraints*): quem copiasse a chave
  dela não conseguiria se passar por outro site naquele computador. Por isso, quando os
  nomes mudam, ela é refeita com outra chave e cada computador confia de novo; uma
  renovação de rotina mantém a mesma autoridade.
- **Proxy na frente com `self`:** o arquivo `data/tls/self-signed.crt` traz a cadeia
  (certificado e autoridade), então um proxy pode servir o mesmo certificado com a chave
  `data/identity_key.pem` e o app continua conferindo a identidade. O Iris troca o
  arquivo inteiro ao reemiti-lo; um proxy que o monta como arquivo único (bind mount do
  Docker) continua vendo o antigo até ser reiniciado.
- **`custom`** é conferido antes de o servidor subir: arquivo ausente, certificado vencido
  ou chave que não corresponde param a subida com uma mensagem que diz qual. Renovar é
  trocar os arquivos e reiniciar o container.
- A porta HTTP continua aberta: a senha digitada **no navegador** viaja sem criptografia,
  como em outros servidores do tipo. Numa rede que não seja de confiança, use o navegador
  por um proxy com HTTPS (ou mantenha `IRIS_BIND` numa rede privada); o app está
  protegido de qualquer jeito.

## Cenários e o que cada um exige

| Cenário | Certificado apresentado ao aparelho | O que configurar no app |
|---|---|---|
| Domínio público com proxy reverso (Let's Encrypt, ZeroSSL, Cloudflare) | emitido por autoridade pública | nada |
| Malha privada com HTTPS próprio (por exemplo `tailscale serve`, que usa nomes `*.ts.net` com certificado público) | emitido por autoridade pública | nada |
| Proxy reverso com autoridade privada (CA interna do proxy, step-ca, CA da empresa) | emitido por uma CA que só os seus aparelhos conhecem | confiar nessa CA |
| Certificado autoassinado | o próprio certificado, sem autoridade | confiar nesse certificado |
| HTTP dentro de uma rede já protegida (malha WireGuard, VPN, rede local) | nenhum | permitir HTTP para esse servidor |

O certificado precisa **nomear o endereço** que o aparelho usa. Um certificado
emitido para `iris.exemplo` não serve para `https://192.168.1.10`, nem o contrário.
Nenhuma opção de confiança contorna isso: se o servidor é acessado por IP, o
certificado precisa incluir esse IP (`subjectAltName = IP:...`).

## Confiança no app

O app guarda uma política **por servidor**, identificada por host e porta. Nada é
global: confiar numa CA para um servidor não faz o app confiar nela para outro.

### Padrão: só autoridades públicas

Sem nenhuma configuração, o app aceita apenas certificados de autoridades públicas,
como o Android faz por padrão, e recusa HTTP para endereços novos. Quando a conexão
falha por causa disso, o app explica o motivo e oferece as opções abaixo.

### Certificado de uma autoridade privada ou autoassinado

Ao encontrar um certificado que não reconhece, o app mostra o certificado do
servidor e quem o emitiu, cada um com a **impressão digital SHA-256**. Antes de
aceitar, compare com a do servidor. Por exemplo:

```bash
# Impressão digital de um certificado em arquivo (CA raiz, intermediária ou autoassinado)
openssl x509 -in root.crt -noout -fingerprint -sha256

# O que o servidor está apresentando agora
openssl s_client -connect iris.exemplo:443 -servername iris.exemplo </dev/null 2>/dev/null \
  | openssl x509 -noout -fingerprint -sha256
```

São três formas de confiar, cada uma para um caso:

1. **Usar autoridades instaladas no aparelho.** O app passa a aceitar, para esse
   servidor, também as CAs que o dono do aparelho instalou (Configurações do Android
   → Segurança → Certificados). Por padrão o Android não deixa apps usarem essas CAs;
   esta opção libera isso só para o servidor escolhido. O app avisa quando a CA do
   servidor já está instalada.

2. **Importar o certificado da autoridade.** Você escolhe o arquivo da CA raiz
   (`.crt`, `.pem` ou `.der`), e o app passa a aceitar, para esse servidor, **apenas**
   cadeias que levam a ela. O app recusa o arquivo se ele não for a autoridade que
   emitiu o certificado atual do servidor. Esta é a opção recomendada para CAs
   privadas, porque não depende do armazenamento de certificados do Android.

3. **Confiar neste certificado.** Só aparece quando o topo da cadeia apresentada é
   autoassinado: um certificado autoassinado ou um servidor que envia a própria CA
   raiz. O app fixa esse certificado para o servidor.

O app sempre fixa a **autoridade**, nunca o certificado final. CAs privadas costumam
emitir certificados finais e intermediários de vida curta (horas ou dias) e não
enviam a raiz no handshake. Fixar o que chega pela rede quebraria a cada renovação.
Por isso, quando o topo da cadeia é um intermediário, a opção 3 não aparece: use a
1 ou a 2.

Onde encontrar a CA raiz depende do proxy. Alguns exemplos: proxies com CA interna
costumam gravá-la no próprio diretório de dados (no Caddy, `pki/authorities/local/root.crt`
dentro do diretório de dados dele), o step-ca a mostra com `step ca root`, e uma CA
corporativa é distribuída pela equipe que a administra.

### HTTP sem criptografia

Para usar `http://`, o app pede uma confirmação por servidor. O aviso muda conforme
o endereço:

- **Endereço de rede privada:** loopback, `10.0.0.0/8`, `172.16.0.0/12`,
  `192.168.0.0/16`, `100.64.0.0/10` (a faixa usada por malhas como Tailscale),
  link-local, IPv6 local (`fc00::/7`, `fe80::/10`) e nomes `.local`, `.lan`,
  `.home.arpa` e `.internal`. O aviso lembra que só faz sentido numa rede de
  confiança ou que já criptografa o tráfego.
- **Qualquer outro endereço:** o aviso diz que o tráfego pode passar por redes de
  terceiros e recomenda HTTPS.

A classificação é feita pelo endereço digitado, sem consultar DNS.

No navegador, o cookie de sessão segue a conexão: com `IRIS_SESSION_HTTPS_ONLY=auto`
(o padrão) ele é marcado `Secure` quando a requisição chega por HTTPS, direto ou por
um proxy que informe `X-Forwarded-Proto: https`, e o login funciona também por HTTP
numa rede privada. Com `true`, o navegador só faz login por HTTPS.

Servidores que já eram usados por HTTP antes de esta confirmação existir continuam
funcionando sem perguntar, sincronização em segundo plano incluída. Só endereços
configurados depois disso pedem a confirmação.

### Ver, revogar e restaurar

Em **Configurações do servidor → Segurança da conexão**, o app mostra a política do
servidor atual: modo de confiança, impressões digitais fixadas e se HTTP está
permitido. **Restaurar o padrão para este servidor** volta a aceitar apenas
autoridades públicas e recusar HTTP. A mudança vale na hora: o app encerra todas as
conexões que abriu, inclusive as que estão em uso (um vídeo tocando se reconecta), e
descarta as sessões TLS em cache, de modo que nenhuma conexão aceita pela política
antiga carrega outra requisição.

A política é conferida em cada requisição que sai pela rede, não só na primeira:
um redirecionamento para HTTP não autorizado é recusado, e uma conexão reaproveitada
(inclusive multiplexada em HTTP/2) só é usada se ainda satisfizer a política atual.

## Diagnóstico

| Mensagem no app | O que significa | O que fazer |
|---|---|---|
| "Conexão sem criptografia" | o endereço é `http://` e ainda não foi autorizado | permitir, se a rede for de confiança, ou usar HTTPS |
| "Certificado não reconhecido" | a cadeia não leva a uma autoridade confiável para este servidor | conferir a impressão digital e escolher uma das três opções |
| "não foi emitido para *endereço*" | o certificado é confiável, mas não nomeia o endereço usado | usar o nome que consta no certificado ou emitir um que inclua o endereço |
| "respondeu, mas não com HTTPS" | algo atende nessa porta, mas fala HTTP | conferir a porta ou usar `http://` |
| "Failed to connect" / tempo esgotado | nada atende nesse endereço e porta | conferir se o proxy, o túnel ou a malha estão no ar; o Iris sozinho não atende na rede |

## Escutar direto numa rede privada

Sem proxy nem túnel, o servidor pode escutar num endereço do host, por exemplo o
da interface de uma malha privada: `./scripts/server.sh listen <endereço>`. O guia
de instalação do servidor descreve o comando e os cuidados (tráfego em HTTP,
ordem de subida da interface em relação ao Docker, `0.0.0.0`).

## Endereço na rede local (app)

Quando o celular chega ao servidor por uma VPN cuja criptografia roda no próprio
aparelho, o túnel vira o limite da primeira sincronização. Em **Configurações →
Conexão**, o campo opcional **Endereço na rede local** recebe o endereço do servidor
na rede de casa (o servidor precisa escutar nessa interface, veja acima).

- O endereço principal continua sendo a origem da sessão: o token é anexado para
  ele, e o pedido só é desviado para o endereço local depois que o app confirma que
  quem responde lá é o mesmo servidor. Num servidor pareado por código, isso é a
  prova da chave de identidade, que exige HTTPS no endereço local. Num pareamento
  antigo, é o `instance_id` do `/healthz` igual ao da sessão. Outra máquina no
  endereço local nunca recebe o token.
- A confirmação roda ao salvar, no início de cada sincronização e a cada troca de
  rede. Se uma conexão ao endereço local falha, o mesmo pedido vai para o endereço
  principal, e o desvio fica desligado até a próxima confirmação.
- Ao salvar, o endereço local recebe a mesma política de conexão do principal
  (consentimento de HTTP, modo de confiança, certificados fixados e chave de
  identidade). Um endereço local em HTTP só funciona se o principal também tiver o
  HTTP consentido.

## Pareamento por código

Em vez de digitar o endereço e conferir certificados no celular, uma sessão do
navegador gera um código de pareamento: **Sistema → Dispositivos conectados →
Conectar um celular**. O código é um QR e também um link de texto
(`iris://pair?...`) que leva:

- **o identificador da instalação**, para o app reconhecer o mesmo servidor em
  qualquer endereço;
- **os endereços que o celular pode usar**, em ordem: primeiro o endereço pelo
  qual a página foi aberta (se não for local, como `127.0.0.1`), depois os
  cadastrados pelo administrador em **Sistema → Pareamento**;
- **opcionalmente, a impressão digital de uma autoridade de certificado**, que o
  administrador envia no mesmo lugar (por exemplo, a CA interna do proxy).

No celular, o código pode ser aberto pela câmera ou por qualquer leitor de QR (o
link abre o Iris), pelo leitor do próprio app ou colando o texto em
**Configurações → Parear com código**. Antes de mudar qualquer coisa, o app mostra
os endereços e a impressão digital e pede confirmação. Ao confirmar:

1. Se o código traz uma autoridade, o app baixa o certificado dela de
   `/api/pairing/ca.pem` e só o aceita se o SHA-256 for o do código. O download não
   envia credencial nenhuma, e a impressão digital veio de uma tela em que você já
   confiava, então um intermediário na rede não consegue trocar o certificado.
2. O app tenta os endereços em ordem. Cada um é testado com a política que
   receberia (a autoridade do código, para `https://`; HTTP permitido, para
   `http://`, conforme o aviso da confirmação) sem que ela seja gravada.
3. O primeiro que responder com o mesmo identificador de instalação é o usado, e
   só ele recebe essa política. Um endereço em que outro servidor responde, ou que
   não responde, fica exatamente como estava.

Endereços com usuário e senha embutidos (`https://usuario:senha@host`) são
recusados, no servidor e no app: as credenciais iriam para quem respondesse.

O código não é segredo e não dá acesso a nada: endereços, identificador e
certificado de autoridade são públicos por natureza. Depois do pareamento, entrar
na conta continua exigindo usuário e senha.

## Identidade do servidor

O endereço não prova quem está atendendo: outro computador pode assumir o mesmo IP, e
o `instance_id` do `/healthz` é público, então qualquer um pode repeti-lo. Por isso
cada instalação tem uma **chave de identidade** (ECDSA P-256), criada na primeira
subida em `<dados>/identity_key.pem`, legível só pelo usuário do servidor.

- O código de pareamento leva a impressão digital da chave pública (`k=`, SHA-256 da
  chave em hexadecimal). Ela vem da tela de uma sessão já autenticada, então a
  confiança não depende da primeira conexão.
- Antes de enviar token ou senha, o app pede ao servidor que assine um desafio novo:
  `GET /api/identity?nonce=<aleatório>&address=<esquema://host:porta usado>`. A
  resposta traz a chave pública e a assinatura de
  `iris-identity-v1 \n instance_id \n nonce \n address`. O app confere que a chave é a
  do pareamento e que a assinatura vale. Quem não tem a chave privada não consegue
  responder.
- A rota é pública: o app pergunta antes de entrar, e nada nela é segredo.
- Por HTTP sem criptografia, a assinatura barra uma máquina que tomou o endereço, mas
  não um intermediário ativo que repasse o desafio ao servidor verdadeiro. Contra
  esse caso, só HTTPS.
- A chave fica junto do `instance_id` e do `secret_key` no diretório de dados e não
  entra nos backups do catálogo. Perder o diretório de dados faz desta instalação um
  servidor novo para todos os aparelhos, que precisam parear de novo.

## Próximas etapas

- **Troca automática de endereço:** o app já usa um endereço local configurado à
  mão (acima). Falta o pareamento trazer os endereços do servidor, para que o app
  escolha sozinho o primeiro que responder em cada momento.
