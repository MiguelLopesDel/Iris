# Regras de módulos (Python)

Verificadas na CI por `scripts/check_architecture.py`, com a configuração em
`architecture.toml`. Rode antes do PR:

```bash
python scripts/check_architecture.py
```

## API e implementação

Todo módulo de `core/`, `routers/`, `desktop/` e o `server.py` é de um de dois tipos:

- **API**: um contrato. Interface (`ABC`/`Protocol`), o formato dos dados que a
  API devolve, constantes que outros programas leem. Listados em
  `architecture.toml` (`[layers] api`).
- **Implementação**: todo o resto.

Três regras, sobre os imports que rodam (os de `if TYPE_CHECKING:` só servem às
anotações e não contam):

1. **Um módulo de API não importa outro módulo de API.** Cada contrato fica de pé
   sozinho; tipos de outro contrato entram só nas anotações, via `TYPE_CHECKING`.
2. **Um módulo de implementação não importa outro de implementação.** Ele
   depende de APIs e recebe a implementação por **injeção** (parâmetro, atributo)
   ou de uma **factory**.
3. **Sem ciclos**, nem por import tardio dentro de função.

Fora das duas camadas ficam os **utilitários** (`[layers] util`): auxiliares
autocontidos, que não importam nenhum módulo do Iris (o cache HTTP com `304`, o
hash de arquivo, a tradução de consultas). Qualquer módulo pode importá-los, e
o verificador falha se um deles passar a importar o projeto: aí ele deixou de
ser utilitário e volta a valer a regra 2.

A **raiz de composição** (`[layers] composition`, o `server.py`) monta o
programa a partir das peças: pode importar qualquer módulo, e nenhum módulo pode
importá-la. É o "código de bootstrap" da regra 2, declarado de uma vez em vez de
uma exceção por import.

Um pacote cujo `__init__.py` não tem código (vazio ou só docstring) não conta
como módulo: `from core.features import faces` depende de `core.features.faces`, não de
`core.features`.

## Como cumprir

O exemplo do projeto: as rotas precisam de uma biblioteca para buscar.

- `core/search/search_backend.py` (API) define `SearchBackend`: o que as rotas usam.
- `core/search/backend.py` (implementação) tem `LocalBackend` e a factory `create_backend()`.
- O `server.py` guarda um `SearchBackend` criado pela factory e só chama os
  métodos do contrato. Trocar a implementação é mudar a factory.

Ao escrever código novo que precisa de outro módulo de implementação:

1. Se já existe um contrato para aquilo, importe o módulo de API.
2. Se não existe, crie: um módulo com a interface (e os tipos que ela expõe),
   liste-o em `[layers] api`, faça a implementação herdar dela e receba-a por
   parâmetro ou de uma factory.
3. Se não fizer sentido (código de bootstrap que monta as peças, por exemplo),
   registre a exceção em `[exceptions]` **com o motivo** num comentário. Quem
   revisa o PR aprova ou não.

## Operações com um dono só

Algumas perguntas têm consequência: "esta foto já está aqui?" decide se um
arquivo é recusado ou apagado. Quando cada chamador a respondia com uma
consulta própria, um deles confundiu "o catálogo lista" com "a biblioteca tem",
e o único original de uma foto podia ser apagado como cópia de si mesmo.

Cada operação dessas tem um módulo dono, em `[[owned]]` de `architecture.toml`.
O verificador falha quando a consulta ou a chamada aparece em outro módulo sem
uma exceção com o motivo.

## A lista de exceções só diminui

Quando a regra entrou, o código já tinha 300 imports entre implementações e um
ciclo (`sync_ingest` ↔ `sync_upload_service`). Eles estão em `architecture.toml`
como ponto de partida. O verificador falha também quando uma exceção deixa de
ser necessária, para que ela saia da lista: cada refatoração que separa um
contrato encolhe o débito, e nada novo entra sem aparecer no diff.

## Fora do alcance (por enquanto)

O app Android (Kotlin) ainda não passa por esta verificação. O equivalente
seria separar módulos Gradle de API e de implementação, ou uma regra com
Konsist/ArchUnit no teste.
