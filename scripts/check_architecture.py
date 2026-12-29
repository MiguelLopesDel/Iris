#!/usr/bin/env python3
"""Enforce the module rules of docs/architecture.md on the Python code.

Modules are API (contracts: interfaces, the API's data shapes, constants;
listed in ``architecture.toml``) or implementation (everything else). Three
rules, over the imports that run (``if TYPE_CHECKING:`` ones are only for
annotations and do not count):

1. an API module does not import another API module;
2. an implementation module does not import another implementation module
   (it depends on API modules, and gets implementations injected or from a
   factory);
3. no module imports itself back through others (no cycles).

Utility modules (``[layers] util``) sit outside both layers: self-contained
helpers that import no module of the project (an HTTP cache helper, a file
digest). Anyone may import them, and the checker fails if one starts to
import the project.

The composition root (``[layers] composition``, the server) builds the
program from its parts: it may import any module, and no module may import it.

A package whose ``__init__.py`` holds no code (empty, or a docstring) is not a
module here: ``from core.features import faces`` depends on
``core.features.faces``, not on ``core.features``.

Some operations have one owner (``[[owned]]``): a query or a call that only the
module answering for it may contain, so that a decision with consequences (is
this file a copy? may it be deleted?) is not taken again, slightly differently,
in each caller.

What already broke a rule when it was introduced is listed in
``architecture.toml`` with a reason, and only shrinks: an exception that is no
longer needed fails too, so it gets removed.

  python scripts/check_architecture.py            # check (CI)
  python scripts/check_architecture.py --graph    # print the import graph
"""
from __future__ import annotations

import argparse
import ast
import re
import sys
import tomllib
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "architecture.toml"


def load_config(path: Path = CONFIG) -> dict:
    with path.open("rb") as handle:
        return tomllib.load(handle)


def _holds_no_code(file: Path) -> bool:
    """True for a file that is empty or only a docstring."""
    body = ast.parse(file.read_text(encoding="utf-8"), str(file)).body
    return not body or (len(body) == 1 and isinstance(body[0], ast.Expr)
                        and isinstance(body[0].value, ast.Constant)
                        and isinstance(body[0].value.value, str))


def discover(paths: list[str], root: Path = ROOT) -> dict[str, Path]:
    """Module name → file, for every Python file under ``paths``.

    A package's ``__init__.py`` that holds no code is left out (see the module
    docstring).
    """
    modules: dict[str, Path] = {}
    for entry in paths:
        target = root / entry
        files = [target] if target.is_file() else sorted(target.rglob("*.py"))
        for file in files:
            if "__pycache__" in file.parts:
                continue
            relative = file.relative_to(root).with_suffix("")
            parts = list(relative.parts)
            if parts[-1] == "__init__":
                if _holds_no_code(file):
                    continue
                parts = parts[:-1]
            modules[".".join(parts)] = file
    return modules


def _type_checking_only(node: ast.If) -> bool:
    test = node.test
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def runtime_imports(tree: ast.AST) -> list[str]:
    """Every module name an import that runs refers to (``from a import b`` gives a and a.b)."""
    found: list[str] = []

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.If) and _type_checking_only(node):
            for child in node.orelse:
                visit(child)
            return
        if isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.append(node.module)
            found.extend(f"{node.module}.{alias.name}" for alias in node.names)
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    return found


def build_graph(modules: dict[str, Path], aliases: dict[str, str]) -> dict[str, set[str]]:
    """importer → the scanned modules it imports at run time."""
    graph: dict[str, set[str]] = defaultdict(set)
    for name, file in modules.items():
        for imported in runtime_imports(ast.parse(file.read_text(encoding="utf-8"), str(file))):
            imported = aliases.get(imported, imported)
            if imported in modules and imported != name:
                graph[name].add(imported)
    return graph


def cycles(graph: dict[str, set[str]]) -> list[list[str]]:
    """The groups of modules that import each other, directly or through others (Tarjan)."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    groups: list[list[str]] = []
    counter = 0
    sys.setrecursionlimit(max(10_000, sys.getrecursionlimit()))

    def connect(node: str) -> None:
        nonlocal counter
        index[node] = low[node] = counter
        counter += 1
        stack.append(node)
        on_stack.add(node)
        for target in sorted(graph.get(node, ())):
            if target not in index:
                connect(target)
                low[node] = min(low[node], low[target])
            elif target in on_stack:
                low[node] = min(low[node], index[target])
        if low[node] == index[node]:
            group = []
            while True:
                member = stack.pop()
                on_stack.discard(member)
                group.append(member)
                if member == node:
                    break
            if len(group) > 1:
                groups.append(sorted(group))

    for node in sorted(set(graph) | {t for targets in graph.values() for t in targets}):
        if node not in index:
            connect(node)
    return sorted(groups)


def layer_violations(graph: dict[str, set[str]], api: set[str],
                     util: frozenset[str] = frozenset(),
                     composition: frozenset[str] = frozenset()) -> dict[str, set[str]]:
    """importer → imported, for every API→API and implementation→implementation import.

    Importing a utility module is never a violation; a utility importing the
    project is reported by :func:`check`.
    """
    out: dict[str, set[str]] = defaultdict(set)
    for importer, targets in graph.items():
        if importer in util or importer in composition:
            continue
        for imported in targets:
            if imported in util:
                continue
            if (importer in api) == (imported in api):
                out[importer].add(imported)
    return out


def _texts(tree: ast.AST) -> list[str]:
    """The program's strings, as they are once adjacent literals are joined; docstrings aside."""
    documentation = {
        id(node.body[0].value) for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body and isinstance(node.body[0], ast.Expr)
    }
    texts = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            texts.append("".join(
                part.value if isinstance(part, ast.Constant) else "?" for part in node.values
            ))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in documentation:
            texts.append(node.value)
    return [re.sub(r"\s+", " ", text) for text in texts]


def _calls(tree: ast.AST) -> set[str]:
    """Names called: ``path.unlink()`` is ``unlink``, ``os.remove()`` is also ``os.remove``."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            names.add(node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", ""))
            names.add(ast.unparse(node.func))
    return names


def owned_problems(rules: list[dict], modules: dict[str, Path]) -> list[str]:
    """Uses of an owned operation outside its owner, and exceptions no longer needed."""
    problems = []
    for rule in rules:
        users = set()
        for name, file in modules.items():
            if "modules" in rule and not any(
                name == scope or name.startswith(f"{scope}.") for scope in rule["modules"]
            ):
                continue
            tree = ast.parse(file.read_text(encoding="utf-8"), str(file))
            if ("sql" in rule and any(re.search(rule["sql"], text) for text in _texts(tree))) or (
                _calls(tree) & set(rule.get("calls", []))
            ):
                users.add(name)
        excused = set(rule.get("exceptions", {}))
        for name in sorted(users - excused - {rule["owner"]}):
            problems.append(
                f"{name}: {rule['what']} fora de {rule['owner']}. {rule['instead']} Se não der, "
                "registre a exceção com o motivo em architecture.toml."
            )
        for name in sorted(excused - users):
            problems.append(
                f"Exceção que não é mais necessária: {name} ({rule['what']}). Tire-a de architecture.toml."
            )
    return problems


def check(config: dict, root: Path = ROOT) -> list[str]:
    """The problems to fix; empty when the code follows the rules."""
    modules = discover(config["scan"]["paths"], root)
    aliases = config["scan"].get("aliases", {})
    graph = build_graph(modules, aliases)
    api = set(config["layers"]["api"])
    util = frozenset(config["layers"].get("util", []))
    composition = frozenset(config["layers"].get("composition", []))
    problems: list[str] = []
    for name in sorted(api - set(modules)):
        problems.append(f"architecture.toml lista o módulo de API {name}, que não existe")
    for name in sorted(util - set(modules)):
        problems.append(f"architecture.toml lista o utilitário {name}, que não existe")
    for name in sorted(util & api):
        problems.append(f"{name} está listado como API e como utilitário em architecture.toml")
    for name in sorted(composition - set(modules)):
        problems.append(f"architecture.toml lista a raiz de composição {name}, que não existe")
    for name in sorted(composition & (api | util)):
        problems.append(f"{name} está em [layers] composition e em outra camada de architecture.toml")
    for importer in sorted(graph):
        for imported in sorted(graph[importer] & composition):
            problems.append(
                f"{importer} → {imported}: importa a raiz de composição. Ela monta o programa e "
                "ninguém depende dela; receba o que precisa por injeção."
            )
    for name in sorted(util & set(graph)):
        problems.append(
            f"{name} → {', '.join(sorted(graph[name]))}: utilitário importa o projeto. Um utilitário "
            "não depende de nenhum módulo do Iris; tire-o de [layers] util ou remova o import."
        )

    allowed = {k: set(v) for k, v in config.get("exceptions", {}).items()}
    found = layer_violations(graph, api, util, composition)
    for importer in sorted(found):
        for imported in sorted(found[importer] - allowed.get(importer, set())):
            kind = "API importa outra API" if importer in api else "implementação importa outra implementação"
            problems.append(
                f"{importer} → {imported}: {kind}. Dependa de um módulo de API (interface, tipos) e "
                "receba a implementação por injeção ou de uma factory; se não der, registre a exceção "
                "com o motivo em architecture.toml."
            )
    for importer in sorted(allowed):
        for imported in sorted(allowed[importer] - found.get(importer, set())):
            problems.append(
                f"Exceção que não é mais necessária: {importer} → {imported}. Tire-a de architecture.toml."
            )

    allowed_cycles = {tuple(sorted(group)) for group in config.get("cycles", {}).get("allowed", [])}
    present = {tuple(group) for group in cycles(graph)}
    for group in sorted(present - allowed_cycles):
        problems.append(f"Ciclo de imports: {' ↔ '.join(group)}. Quebre-o (mova o que é compartilhado "
                        "para um módulo que os dois importam, ou inverta a dependência com uma interface).")
    for group in sorted(allowed_cycles - present):
        problems.append(f"Ciclo permitido que não existe mais: {' ↔ '.join(group)}. Tire-o de architecture.toml.")
    return problems + owned_problems(config.get("owned", []), modules)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--graph", action="store_true", help="mostrar o grafo de imports")
    args = parser.parse_args(argv)
    config = load_config()
    if args.graph:
        graph = build_graph(discover(config["scan"]["paths"]), config["scan"].get("aliases", {}))
        for importer in sorted(graph):
            print(f"{importer}: {', '.join(sorted(graph[importer]))}")
        return 0
    problems = check(config)
    for problem in problems:
        print(f"✗ {problem}")
    if problems:
        print(f"\n{len(problems)} problema(s) de arquitetura. Regras: docs/architecture.md", file=sys.stderr)
        return 1
    print("Arquitetura: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
