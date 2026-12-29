# Servidor privado Iris

Este guia instala o Iris como biblioteca privada no seu próprio servidor. Ele não
abre uma porta para a Internet: o Docker atende somente em `127.0.0.1`.

O Iris não escolhe como você alcança esse endereço de outros aparelhos, e não
depende de nenhuma rede em particular. Ele expõe HTTP em `127.0.0.1` e trata
todo cliente igual; quem publica esse endereço é uma camada à sua escolha —
Tailscale, ZeroTier, Nebula, um túnel WireGuard próprio, um proxy reverso com
TLS, ou exposição direta se você souber o que está fazendo. Os exemplos abaixo
usam Tailscale por ser o caminho mais curto para quem não quer administrar
certificado, mas nada no servidor sabe disso.

## Pré-requisitos

- Linux x86_64 com Docker Engine, Docker Compose v2, `git` e `curl`. Não é
  preciso Python, PyTorch nem CUDA no host: tudo vem na imagem
  `ghcr.io/miguellopesdel/iris`;
- opcional, para GPU NVIDIA: placa RTX 20 ou mais nova, driver >= 580 e o
  [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/install-guide.html);
- uma forma de alcançar `127.0.0.1:8501` do host a partir dos seus aparelhos
  (ver "Acesso remoto"); o guia usa Tailscale como exemplo, mas qualquer VPN,
  malha ou proxy reverso serve;
- disco local com espaço para mídia, banco, índices e cache dos modelos;
- um backup externo. RAID não substitui backup.

## Instalação

Em resumo, são quatro passos: instalar, criar a conta administradora
(["Ativar contas"](#ativar-contas)), escolher como seus aparelhos chegam ao
servidor (["Acesso remoto privado"](#acesso-remoto-privado)) e conferir o destino
dos backups (["Backup, restauração e atualização"](#backup-restauração-e-atualização)).

```bash
git clone https://github.com/MiguelLopesDel/Iris.git
cd Iris
./scripts/server.sh install
```

O instalador verifica Docker Compose, cria `.env` com o UID/GID do usuário atual,
prepara `data/` e `media/` (ou os caminhos de `IRIS_DATA_DIR` e
`IRIS_MEDIA_DIR`, ver ["Biblioteca em outro disco"](#biblioteca-em-outro-disco))
com permissão `0700`, baixa a imagem publicada
(`ghcr.io/miguellopesdel/iris`) e espera o health check. Se a versão pedida em
`IRIS_VERSION` não tiver imagem publicada, ele a constrói a partir do checkout.
O container roda com o UID/GID do `.env`, então `data/` e `media/` continuam
pertencendo ao seu usuário.

**GPU NVIDIA:** o instalador detecta sozinho. Se a máquina tem o driver NVIDIA e
o Docker consegue usá-lo (NVIDIA Container Toolkit), ele grava
`COMPOSE_FILE=docker-compose.yml:docker-compose.gpu.yml` no `.env` e todos os
comandos seguintes (`status`, `update`, `backup`…) usam a imagem `-cuda` com
acesso à GPU. Sem GPU, ou com GPU que o Docker não alcança, ele usa a imagem
CPU e explica o motivo. Usar ou não a GPU é então uma opção do administrador em
**Sistema → Instalação → Processamento**, que vale na hora, sem reinstalar
(`IRIS_GPU=off` no `.env` muda o padrão). `install --gpu` e `install --cpu`
forçam a escolha da imagem. Os modelos de IA (~10 GB) são baixados no primeiro
uso e ficam em volumes do Docker, preservados entre atualizações.

Uma instalação nova grava também um `COMPOSE_PROJECT_NAME` derivado do caminho
da pasta: duas instalações em pastas de mesmo nome (por exemplo um teste em
`/tmp/Iris` e a de uso em `~/Iris`) não comandam o mesmo container. Para configuração avançada, edite `.env` antes ou depois da instalação.

O mesmo `.env` define os limites por conta. Os padrões são deliberadamente altos:
32 GiB por arquivo, 10 TiB por biblioteca e 500 milhões de pixels por imagem.
O envio pela interface web usa o mesmo protocolo retomável do app (arquivo por
arquivo, em pedaços), então não tem limite de quantidade; o limite de 10.000
arquivos (`IRIS_MAX_UPLOAD_FILES`) vale só para o endpoint antigo `/api/import`. Ajuste-os ao espaço disponível no servidor; eles existem para
evitar que um upload acidental esgote disco, RAM ou CPU.

As variáveis `IRIS_MAX_SEARCH_TOP_K` e `IRIS_MAX_SEARCH_CANDIDATES` também
limitam consultas excepcionalmente grandes (os padrões são 1.000 e 20.000). Elas
protegem a CPU/RAM sem restringir a busca normal da galeria.

Use `./scripts/server.sh status` e `./scripts/server.sh logs` para acompanhar o serviço.

### Biblioteca em outro disco

Por padrão a biblioteca fica dentro da pasta clonada: `data/` (contas,
catálogos, fotos enviadas, espaços compartilhados) e `media/`. Para deixar o
código num disco pequeno e as fotos num disco grande, aponte as duas no `.env`
antes de instalar:

```bash
IRIS_DATA_DIR=/mnt/fotos/iris/data
IRIS_MEDIA_DIR=/mnt/fotos/iris/media
```

O `docker-compose.yml` monta esses caminhos, e o `server.sh` usa os mesmos em
`install`, `restore` e nas instruções de configuração. Mantenha as duas no
**mesmo sistema de arquivos**: os espaços compartilhados copiam entre elas com
reflink, que não atravessa sistemas de arquivos (o instalador avisa quando
estão em discos diferentes). O destino dos backups (`IRIS_BACKUP_DIR`) pode e
deve ficar em outro disco.

Para mudar uma biblioteca que já existe: `docker compose stop iris`, mova as
duas pastas, ajuste o `.env` e rode `./scripts/server.sh update`.

### Memória do modelo de busca

Com `IRIS_LOAD_MODEL=1`, o modelo de busca não fica mais carregado o tempo todo.
Uma busca por texto carrega só a metade de texto do modelo (no CLIP ViT-L/14, cerca
de 0,5 GB das quase 2 GB do modelo inteiro); uma busca por imagem, só a metade de
imagem. Cada metade é liberada depois de alguns minutos sem uso, quando a memória
fica apertada ou quando o processo está sendo mandado para a swap naquele momento:
carregar de novo é mais rápido que trazer o modelo de volta da swap a cada busca. O
que o processo já tem na swap não conta: com swap comprimida (zram), o sistema guarda
lá páginas paradas de propósito, mesmo com memória sobrando. Antes de carregar, o
servidor confere a memória livre; sem espaço, a busca responde com o motivo em vez
de empurrar a máquina para a swap.

A escolha fica em Configurações › IA e busca (ou `IRIS_SEARCH_MODEL`): sob demanda
(`auto`, o padrão), sempre pronto (`always`: a metade de texto e o tradutor ficam carregados, e os
vetores da biblioteca ficam no cache de arquivos do sistema enquanto houver memória) ou
desligado (`off`, sem busca pelo conteúdo, sem reiniciar nada). O botão "Liberar a
memória agora" descarrega o que estiver carregado.

Na primeira vez que o texto do SigLIP é carregado na CPU, o Iris mede se ele roda mais rápido no PyTorch
ou no ONNX Runtime e guarda a resposta em `data/model_precision.json`. O modelo exportado para essa
medição fica em `data/model_runtimes/` (algumas centenas de MB); pode ser apagado, e é refeito.
Se a exportação for morta no meio (falta de memória, por exemplo), o texto fica no PyTorch e o Iris só tenta
de novo depois de um dia.

### Tradução das anotações

O modelo de legendas anota cada foto em inglês. Com `IRIS_LOAD_MODEL=1`, o servidor
traduz essas anotações, em segundo plano e com prioridade mínima, para o idioma de
cada conta (o da interface, até a conta escolher outro em Configurações › IA e busca),
e a busca por palavras passa a achá-las nos dois idiomas. Só as anotações novas ou
alteradas entram na fila; trocar o idioma traduz a biblioteca da conta de novo. A
tradução respeita a IA desligada ou pausada da conta e o modo `off` da instância.

O tradutor (`IRIS_ANNOTATION_TRANSLATOR`) é o MarianMT `opus-mt-en-ROMANCE` (`marian`,
o padrão: cerca de 300 MB; português, espanhol, francês, italiano e romeno) ou o NLLB
`nllb-200-distilled-600M` (`nllb`: cerca de 200 idiomas, uns 2,4 GB e várias vezes
mais lento). Ele é baixado no primeiro uso e fica na memória enquanto ela está livre; sai quando
a memória aperta e ele está parado.

### Sinônimos nas anotações

Desligado por padrão. Ligado em Configurações › IA e busca (ou
`IRIS_ANNOTATION_SYNONYMS=on`, com `IRIS_LOAD_MODEL=1`), o servidor guarda o sentido de
cada anotação num vetor pequeno (384 bytes por item) e compara com ele o que se digita,
em qualquer idioma: "carinha sorrindo" acha "a smiley face". O modo Anotações do Iris
passa a usar esses vetores, mesmo com o modelo de busca desligado, e a busca Rápida
mostra, abaixo do que achou por palavras, os itens de sentido parecido. As buscas
Completa e Cena não mudam.

O modelo (`paraphrase-multilingual-MiniLM-L12-v2`, versão compacta, 118 MB) roda só no
processador, é baixado quando a opção é ligada e sai da memória quando ela aperta e ele está
parado. A biblioteca é preparada uma vez, em segundo
plano e com prioridade mínima; até terminar, a busca continua como antes. Depois, só
anotações novas ou alteradas. Desligar mantém os vetores: ligar de novo retoma de onde
parou.

### Uploads do celular e a IA

O servidor sempre recebe o original, verifica o hash, registra a mídia no
catálogo da conta e a deixa visível na galeria sem calcular embeddings, descrições
ou dados faciais. Miniaturas são geradas quando solicitadas pela interface. Isso
mantém o backup e a navegação básicos disponíveis em servidores modestos; busca
semântica e recursos que dependem de embeddings só funcionam para itens já
analisados.

A análise vem depois, de uma fila com os itens da galeria que ainda não a têm. Quem a
processa se escolhe em Configurações › IA e busca (ou `IRIS_AI_PROCESSING`): computadores
de processamento (`worker`, o padrão), este servidor (`server`), automático (`auto`) ou
ninguém (`off`). Em `server`, que exige `IRIS_LOAD_MODEL=1`, o servidor analisa um item por
vez, com prioridade baixa e o limite de núcleos escolhido, começando pelos mais novos; os
itens antigos sem análise, ou sem descrição quando as descrições estão ligadas, também
entram na fila. `IRIS_SYNC_AI_PROCESSING=1`, de versões antigas, equivale a `server`.
Reinicie o serviço após alterar variáveis de ambiente:

```bash
docker compose up -d --force-recreate iris
```

### Armazenamento dos espaços compartilhados

Um item adicionado a um espaço compartilhado ganha uma cópia própria, para que
apagar a foto da biblioteca pessoal não quebre o espaço (e vice-versa). O modo
dessa cópia é escolhido em `IRIS_SPACE_STORAGE`:

| Valor | Efeito | Quando usar |
| --- | --- | --- |
| `auto` (padrão) | reflink se o sistema de arquivos de `data/` suportar; senão cópia comum | quase sempre |
| `reflink` | exige reflink; o servidor não inicia sem suporte | para garantir que nada seja duplicado |
| `hardlink` | não ocupa espaço em nenhum sistema de arquivos, mas os dois nomes são o mesmo arquivo: editar um no lugar altera o outro | só se você entende o risco |
| `copy` | sempre cópia byte a byte | discos que não suportam nada melhor, ou por preferência |

Reflink é uma cópia independente que compartilha os blocos no disco até que um
dos lados mude: em btrfs, XFS formatado com `reflink=1`, bcachefs e ZFS 2.2+ com
block cloning, compartilhar uma foto não ocupa espaço extra. Em ext4 o modo
`auto` usa cópia comum. O Iris não confia no nome do sistema de arquivos: ele
testa a operação de verdade em `data/spaces/`. Para ver o resultado:

```bash
./scripts/server.sh storage
```

O mesmo relatório aparece ao fim do `install` e no log de início do servidor.
Arquivos de uma biblioteca antiga fora de `data/` (outro disco) são copiados
normalmente, mesmo no modo `reflink`, porque reflink não atravessa sistemas de
arquivos. Mantenha `data/` inteiro no mesmo volume para aproveitar o recurso.

`IRIS_SPACE_QUOTA_BYTES` limita cada espaço (padrão 10 TiB; cada arquivo distinto
conta uma vez, inclusive o que está na lixeira). `IRIS_SPACE_TRASH_DAYS` (padrão
30) é o prazo em que um item removido do espaço pode ser restaurado; depois disso
o Iris libera os bytes.

As três opções também podem ser alteradas pela interface, por uma conta
administradora, em **Sistema → Instalação**. O valor salvo ali vale na hora, sem
reiniciar, e tem prioridade sobre o `.env`; cada campo mostra de onde vem o valor
atual (definido na interface, `.env` ou padrão) e permite voltar ao do instalador.
A tela só oferece reflink ou hard link se o disco os suportar, e o servidor testa
de novo antes de salvar. Se o disco mudar depois (por exemplo, `data/` movido
para ext4 com reflink escolhido na interface), o servidor inicia no modo
automático e a tela avisa o motivo; um `.env` inválido, ao contrário, impede o
início, porque é erro de instalação. Administrar essas opções não dá acesso às
fotos de nenhuma conta ou espaço.


## Ativar contas

O `install` termina mostrando um endereço e um **código de instalação** de uso único:

```
Finish setup in the browser: http://127.0.0.1:8501/setup
Installation code: K7QM-4XPA
```

Abra a página, digite o código e escolha usuário e senha do administrador. Quem
completa o setup vira administrador; o código prova que a pessoa consegue ler o
console ou a pasta `data/` do servidor, e não apenas alcançar a página. Ele também
aparece no log (`./scripts/server.sh logs`) e `./scripts/server.sh setup-code`
mostra de novo. Depois de 10 códigos errados em 10 minutos a página recusa novas
tentativas por um tempo. Assim que o administrador existe, o código é apagado, o
setup se fecha de vez, você entra na conta direto e o servidor passa a pedir login,
sem reiniciar. A conta administradora cria as demais pelo painel **Sistema**.

Se houver uma biblioteca Iris de antes das contas em `data/` e `media/`, a página
avisa e o setup a move para a conta do administrador (`data/users/1/`). Faça
backup de `data/` e `media/` antes.

Em servidores sem navegador, o terminal continua disponível; ele pede a senha e
faz a mesma migração:

```bash
./scripts/server.sh create-admin --username administrador --display-name "Seu nome"
```

### Trazer uma biblioteca antiga para uma conta já criada

Se o servidor já foi instalado e a biblioteca antiga está em outra máquina, copie
o catálogo (com os arquivos `-wal`, `.vec` e `.faiss` ao lado dele), a pasta
`data/library/` e a pasta `media/` para uma pasta dentro de `data/` do servidor.
Rodado na máquina antiga, a partir da pasta do projeto:

```bash
rsync -a --info=progress2 data/meme_compass_full_v1[._]* data/library media \
      usuario@servidor:~/Iris/data/import/
```

Depois, no servidor:

```bash
./scripts/server.sh attach-library --user seu-usuario --from data/import
```

O comando para o servidor, mostra quantos itens serão trazidos e pede
confirmação; a conta precisa estar vazia e usar o mesmo modelo de busca do
catálogo. A mídia já está no mesmo disco, então nada é copiado de novo: os
arquivos são movidos para a conta, com OCR, legendas, embeddings, álbuns e
pessoas como estavam. O catálogo vazio anterior da conta fica guardado em
`data/users/<id>/replaced-*` e, se algo falhar no meio, tudo volta ao lugar.
As miniaturas são geradas de novo conforme a galeria abre.

## Acesso remoto privado

O Iris usa a porta `8501` por padrão, mas ela é configurável no servidor. Por
padrão ela fica privada em `127.0.0.1`, sem acesso pela rede local ou pela
Internet (veja "Escutar numa rede privada" abaixo para mudar isso). Para trocar a
porta, use:

```bash
./scripts/server.sh port 8751
```

O comando atualiza `.env`, reinicia o Iris, verifica a saúde e mostra o endereço
resultante. Escolha uma porta livre entre 1024 e 65535. Não configure essa porta
pelo painel web: ela é uma decisão do host e um processo não pode trocar a própria
porta com segurança.

### Publicando o endereço para os seus aparelhos

O que o Iris exige é apenas isto: **algo tem que levar os seus aparelhos até
`127.0.0.1:8501` do host, e esse algo é responsável pela identidade e pelo TLS.**
O servidor não tem preferência. Três caminhos comuns:

**Malha privada (Tailscale, ZeroTier, Nebula).** O mais curto, porque a rede já
autentica o aparelho e cuida do certificado. Com Tailscale:

```bash
sudo tailscale serve --bg http://127.0.0.1:8501
tailscale serve status
```

Use o endereço `https://<servidor>.<tailnet>.ts.net` que ele mostrar, no
navegador ou como URL do servidor no app Android. O IP da malha seguido de `:8501`
só funciona se o Iris escutar nesse endereço (próxima seção). Em ZeroTier ou
Nebula, onde não há equivalente do `serve`, escutar na interface da malha é o
caminho: ali o alcance já está limitado a quem entrou na rede.

**Túnel próprio (WireGuard, SSH).** Encaminhe uma porta local do aparelho para
`127.0.0.1:8501` do servidor. Nada muda no Iris.

**Proxy reverso com TLS (Caddy, nginx, Traefik).** Necessário se você for expor
na Internet. Aí a autenticação de contas do Iris passa a ser a única barreira,
então trate como serviço público: certificado válido, rate limiting, e um plano
para quando aparecer tráfego indesejado. Não é o modo para o qual este guia foi
escrito.

### Escutar numa rede privada

Sem proxy nem túnel, o Iris pode escutar direto num endereço do host, por
exemplo o da interface de uma malha privada ou da rede local:

```bash
ip -4 addr                                  # os endereços deste host
./scripts/server.sh listen 100.101.102.103  # escutar só nesse endereço
./scripts/server.sh listen 127.0.0.1        # voltar ao padrão
```

O comando recusa um endereço que nenhuma interface do host tenha, grava
`IRIS_BIND` no `.env`, reinicia o Iris e confere a saúde nesse endereço. O que
muda:

- **O tráfego é HTTP puro.** Só faz sentido numa rede de confiança ou que já
  criptografa o tráfego, como uma malha WireGuard. O app Android pede confirmação
  para usar HTTP com o servidor (veja o guia de conectividade).
- **O login pelo navegador funciona por HTTP.** Com `IRIS_SESSION_HTTPS_ONLY=auto`,
  o padrão, o cookie de sessão é marcado `Secure` só quando a requisição chega por
  HTTPS, seja direto ou por um proxy que informe `X-Forwarded-Proto: https`. Com
  `true`, o navegador só faz login por HTTPS; o `listen` avisa quando é esse o caso.
- **O endereço precisa existir quando o Docker sobe.** Uma interface criada por
  um serviço (a de uma malha, por exemplo) pode aparecer depois do Docker na
  inicialização do host, e aí o container não sobe. Ordene os serviços (no
  systemd, `After=` e `Wants=` do serviço da malha num drop-in do `docker.service`)
  ou volte a `127.0.0.1` com um proxy ou túnel na frente.

Escutar em **todas** as redes (`0.0.0.0`) abre o Iris para a rede local inteira de
uma vez, e o comando exige `--all-interfaces` para isso. Só use com uma decisão
consciente por exposição, TLS e recuperação de incidentes.

Com certificado de uma autoridade privada, autoassinado ou com HTTP numa rede
privada, o app precisa ser orientado a confiar no servidor:
[docs/connectivity.md](connectivity.md) descreve as opções e como conferir as
impressões digitais.

## Backup, restauração e atualização

O Iris faz backup da instalação inteira sozinho, todo dia às 03:00 no fuso do
servidor (o `install` detecta o fuso do host). O destino é `IRIS_BACKUP_DIR` no
`.env`, por padrão `./backups`. Aponte para outro disco sempre que possível:
no mesmo disco, o backup protege contra exclusões por engano, mas não contra a
perda do disco, e o painel avisa disso.

Tudo pode ser ajustado por uma conta administradora em **Sistema → Backup**:
ligar ou desligar, horário, fuso e retenção. A mesma tela faz um backup na hora
(com a opção de guardá-lo para sempre) e lista os backups existentes com a data,
a versão do Iris e o commit que os gravou, o tamanho e a regra de retenção.

Pela linha de comando:

```bash
./scripts/server.sh backup              # agora, com a mesma retenção do agendado
./scripts/server.sh backup --pin        # agora, e nunca apagar este
./scripts/server.sh backups             # lista com versão e retenção
./scripts/server.sh verify-backup backups/iris-backup-20260923T060000Z
```

Um backup contém contas e dispositivos (`users.db`), o segredo das sessões
(`secret_key`), a biblioteca de cada conta, os espaços compartilhados e os
originais de `data/` e `media/`. Os bancos SQLite são copiados pela API de
backup do SQLite, então o Iris continua funcionando durante o backup. Fica de
fora só o que ele reconstrói sozinho: índices FAISS, vetores, miniaturas e
envios pela metade.

Depois de uma restauração, as miniaturas são refeitas em segundo plano, das
fotos mais novas para as mais antigas, um minuto depois de o servidor subir e
com prioridade baixa: a galeria fica rápida de novo sem esperar cada uma ser
pedida. `IRIS_THUMBNAIL_WARMUP=0` no `.env` desliga isso.

As miniaturas de cada biblioteca ficam num só arquivo, `thumbnails/pack.bin`,
com o índice em `thumbnails/pack.db` (os dois fora do backup): uma página da
galeria lê registros vizinhos em vez de abrir um arquivo por foto, o que num
disco rígido troca dezenas de buscas da cabeça por poucas. Miniaturas salvas
como arquivos por versões anteriores são lidas para o pacote na primeira vez
que são pedidas, sem refazer a imagem, e os arquivos ficam onde estavam.

O pacote só cresce: miniaturas de itens apagados ou refeitas continuam nele. Com
o servidor há 15 minutos sem uso, e no máximo uma vez por intervalo de
"Reorganizar o catálogo no disco", o Iris confere pelo índice se vale a pena
regravá-lo: quando um quarto dos bytes (e ao menos 64 MB) não é de ninguém, ou
quando uma página da galeria custa em média 8 buscas da cabeça ou mais. Nesse
caso grava `thumbnails/pack.1.bin` (depois `pack.2.bin`, e assim por diante) na
ordem da galeria, só com os itens que existem, os da lixeira do Iris incluídos, e
apaga o arquivo antigo. Precisa de espaço livre para duas cópias das miniaturas
em uso, roda com a menor prioridade, para quando alguém usa o Iris, quando um
backup começa ou enquanto o disco está ocupado, e continua depois de onde parou.
Uma versão do Iris anterior a esta não lê o arquivo regravado: voltando a ela, as
miniaturas são refeitas conforme são pedidas.

O Iris só publica o backup depois de conferir os arquivos, a integridade dos
bancos e os originais referenciados pelos catálogos. A execução aparece como
**falha** no painel, e não aciona a retenção, quando:

- um original catalogado não é encontrado em lugar nenhum: sumiu desde o backup
  anterior (apagado fora do Iris), um disco montou só em parte ou não montou, ou
  o arquivo já estava perdido antes (comum em catálogos antigos importados). O
  backup não tem como distinguir esses casos, então nunca aceita a ausência
  sozinho;
- um original está fora das raízes configuradas;
- bancos ou arquivos mudam durante a captura;
- arquivos continuam chegando depois de várias passadas.

Arquivos que chegam durante o backup (um celular sincronizando, por exemplo)
não fazem o backup falhar: os que chegam antes do fim da cópia dos bancos entram
neste backup, e os que chegam depois ficam para o próximo.

Os originais são conferidos antes de copiar qualquer arquivo, então a falha
aparece em segundos, com a quantidade e um exemplo. Se os arquivos já estavam
perdidos e você aceita backups sem eles:

```bash
./scripts/server.sh backup --accept-missing
```

Isso registra os ausentes **de agora** como aceitos (em `data/`, de modo que a
decisão entra no próprio backup) e conclui o backup com um aviso; os itens ficam
listados em `missing_originals` no `manifest.json`. Corrija o caminho ou tente novamente quando os envios terminarem.
Se `IRIS_SECRET_KEY` vier do ambiente, o backup guarda o valor efetivo como
`data/secret_key`; após restaurar, confira se o `.env` não o substitui por
outro valor. Proteja o destino do backup como protegeria as fotos e senhas.
O `.env` e os arquivos Compose do host não entram no snapshot; guarde uma cópia
separada dessas configurações para reconstruir a instalação após perda do host.

Cada backup é uma pasta completa, que dá para abrir sem o Iris. Ela contém:

- `data/` e `media/`: os arquivos, nas mesmas pastas da instalação;
- `files.jsonl.gz`: a lista de todos eles, um objeto JSON por linha comprimido
  com gzip (raiz, caminho, tamanho, data e SHA-256);
- `manifest.json`: data, versão do Iris que gravou, origem das raízes e o
  SHA-256 da lista. Uma lista danificada ou incompleta é recusada na verificação
  e na restauração;
- `summary.json`: o resumo usado para listar os backups.

A lista está inteira em cada backup: nenhum depende da lista de outro. Para
conferir os arquivos à mão, sem o Iris, dentro da pasta do backup:

```bash
sha256sum files.jsonl.gz   # compare com o valor em manifest.json
zcat files.jsonl.gz | jq -r 'select(.pages | not) | "\(.sha256)  \(.root)/\(.path)"' \
  | sha256sum --check --quiet
```

Até a versão 0.22.1 a lista ficava dentro do próprio `manifest.json`, sem
compressão. Esses backups continuam sendo listados, verificados, restaurados e
reaproveitados pelos seguintes. O contrário não vale: um Iris 0.22.1 ou anterior
recusa os backups novos com "formato de backup desconhecido: 3", sem alterar
nada, e não os mostra na lista. Para restaurar um deles, use a versão que o
gravou ou uma mais nova.

Uma foto que não mudou desde o backup anterior vira um hard link para
ele: ocupa o disco uma vez só. O reaproveitamento é pelo conteúdo, não só pelo
caminho: uma foto que mudou de pasta (uma biblioteca anexada a uma conta, por
exemplo) ou que duplica outra também vira hard link. Em discos sem hard link
(exFAT, FAT) o arquivo é copiado. Um backup interrompido fica como `.incomplete-*` e nunca é usado.

Os bancos também não são gravados inteiros a cada backup. Num disco com reflink
(btrfs, XFS) cada backup tem sua cópia do banco, que divide com a anterior os
blocos que não mudaram. Nos outros (ext4, NTFS, exFAT) os bancos ficam fora das
pastas dos backups, em `iris-db-pages/` no destino: uma cópia completa e, a cada
backup, só as páginas que mudaram desde o anterior (editar algumas legendas
grava dezenas de KB, não o catálogo de novo). O `files.jsonl.gz` de cada backup
lista a cadeia de que ele precisa; a verificação e a restauração remontam o banco
a partir dela e conferem o hash e a integridade antes de usar. A cadeia recomeça
com uma cópia completa a cada 14 backups, num backup completo, ou quando as
mudanças passam de metade do banco (como na reorganização semanal do catálogo).
Para abrir um desses backups sem o Iris, copie a pasta e rode
`python3 -m core.library.instance_backup databases <backup> --target data=<cópia>/data`.

### Retenção

Depois de cada backup, o Iris mantém o mais recente de cada um dos últimos 7
dias, 4 semanas e 6 meses (`IRIS_BACKUP_KEEP_DAILY`, `_WEEKLY`, `_MONTHLY`) e
apaga os demais. Zero nos três guarda todos. A limpeza só alcança backups
feitos sob essa política: os marcados para guardar para sempre e os feitos
antes de a política existir nunca são apagados. Apagar um backup não afeta os
outros, mesmo que compartilhem fotos por hard link; de `iris-db-pages/` só sai o
que nenhum backup restante lista (apagar uma pasta de backup à mão também não
quebra os outros). Não apague arquivos de `iris-db-pages/` à mão: um backup
cuja cadeia perdeu um elo falha na verificação, e o backup seguinte recomeça a
cadeia com uma cópia completa.

Para restaurar:

```bash
./scripts/server.sh restore /destino/iris-backup-20260923T140000Z
```

A restauração confere todos os hashes antes de mexer em qualquer coisa, pede
confirmação, para o container, monta a cópia ao lado da atual e só então troca
os diretórios. O estado anterior não é apagado: fica em
`data.before-restore-*` e `media.before-restore-*` até você decidir. Índices e
miniaturas são reconstruídos conforme o uso. `verify-backup` e `restore` rodam no
host com `python3`, sem as dependências do Iris. Depois da troca, o serviço é
recriado para montar os diretórios restaurados, em vez de reutilizar os mounts
dos diretórios anteriores.

Os backups antigos não são apagados automaticamente; remova-os quando quiser.

```bash
./scripts/server.sh update
./scripts/server.sh status
```

O update não faz backup: troca código e imagem, nunca os originais, e o backup
automático diário já cobre os dados. Para ter um antes de atualizar, rode
`./scripts/server.sh backup` (ou "Fazer backup agora" em Configurações).

O servidor roda sempre um **release**, nunca a `main`. Releases são as tags
`vX.Y.Z`: a `main` é onde as mudanças são integradas, e só o que recebe tag chega
a um servidor. O `install` e o `update` colocam o checkout na tag do release e usam
a imagem dessa mesma versão, de modo que scripts, `docker-compose.yml` e imagem
nunca ficam de versões diferentes. Com `IRIS_VERSION=latest` (o padrão) o alvo é
o release estável mais novo, uma tag exatamente `vX.Y.Z`; para controlar quando
atualizar, fixe uma versão (por exemplo `IRIS_VERSION=0.4.0`). Pré-lançamentos
(`v0.6.0-rc.1`) nunca são escolhidos sozinhos: rodam só quando fixados
explicitamente (`IRIS_VERSION=0.6.0-rc.1`). O update exige uma árvore Git limpa e baixa a imagem
**antes** de trocar o checkout: se o release acabou de receber a tag e a imagem
ainda está sendo publicada, nada muda e ele pede para tentar de novo em alguns
minutos. Para voltar,
fixe a versão anterior em `IRIS_VERSION`, execute `./scripts/server.sh update`
e, se o esquema dos dados tiver mudado, restaure o backup mais recente.

### Atualizar pelo navegador

O Iris consulta as tags publicadas no GitHub a cada seis horas, e a seção
**Configurações › Atualizações** mostra a versão em uso e a mais recente aos
administradores. Para desligar a consulta, use `IRIS_UPDATE_CHECK=0` no `.env`.

O botão **Atualizar agora** precisa do agente de atualização, que o
`./scripts/server.sh install` e o `./scripts/server.sh update` instalam sozinhos
quando ele falta (pedem a senha do `sudo` no terminal). Sem terminal e sem `sudo`
liberado, como num `update` agendado, eles só avisam o comando. Uma instalação
anterior a este recurso ganha o agente no segundo `update`, porque o primeiro
ainda roda o script da versão antiga. À mão:

```bash
./scripts/server.sh updater install     # ./scripts/server.sh updater uninstall para remover
```

Depois de um `uninstall`, o `update` não reinstala o agente; só um `updater install` o traz de volta.

O container não ganha acesso ao Docker. O botão só deixa um pedido em
`<dados>/updater/request.json`; uma unidade `systemd` do host vê o arquivo e roda
o mesmo `./scripts/server.sh update` de sempre, com conferência de saúde depois. O pedido não leva comando nem versão: o host atualiza para o que o
próprio `.env` escolhe, então uma versão fixada em `IRIS_VERSION` continua
fixada. O resultado fica em `<dados>/updater/status.json`, e a saída completa em
`<dados>/updater/last.log`.

O Iris mantém fotos em texto claro no servidor para gerar busca, pessoas e
duplicatas. Contas isolam pessoas entre si, mas quem controla o host/Docker pode
tecnicamente acessar os originais. Criptografia ponta a ponta não faz parte deste
modo de servidor.
