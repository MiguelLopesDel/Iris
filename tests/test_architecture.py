"""The module rules of docs/architecture.md hold, and the checker catches each break."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import check_architecture as checker  # noqa: E402


def test_the_code_follows_the_rules():
    problems = checker.check(checker.load_config())
    assert problems == [], "\n".join(problems)


def _project(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = tmp_path / "pkg" / f"{name}.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tmp_path


def _config(api: list[str], exceptions: dict | None = None, cycles: list | None = None) -> dict:
    return {"scan": {"paths": ["pkg"]}, "layers": {"api": api},
            "exceptions": exceptions or {}, "cycles": {"allowed": cycles or []}}


def test_each_rule_is_enforced(tmp_path):
    root = _project(tmp_path, {
        "contract": "from pkg import shapes\n",            # API → API
        "shapes": "X = 1\n",
        "store": "from pkg.contract import X\n",           # implementation → API: fine
        "service": "import pkg.store\n",                   # implementation → implementation
        "typed": ("from typing import TYPE_CHECKING\n"
                  "if TYPE_CHECKING:\n    from pkg import store\n"),   # annotations only: fine
    })
    problems = checker.check(_config(["pkg.contract", "pkg.shapes"]), root)
    assert len(problems) == 2
    assert "pkg.contract → pkg.shapes: API importa outra API" in problems[0]
    assert "pkg.service → pkg.store: implementação importa outra implementação" in problems[1]


def test_exceptions_allow_what_existed_and_only_shrink(tmp_path):
    root = _project(tmp_path, {"service": "import pkg.store\n", "store": "Y = 2\n"})
    assert checker.check(_config([], {"pkg.service": ["pkg.store"]}), root) == []
    # Once the import goes, its exception must go too.
    (root / "pkg" / "service.py").write_text("Z = 3\n")
    [stale] = checker.check(_config([], {"pkg.service": ["pkg.store"]}), root)
    assert "não é mais necessária: pkg.service → pkg.store" in stale


def test_utilities_may_be_imported_but_import_nothing_of_the_project(tmp_path):
    root = _project(tmp_path, {
        "helper": "import hashlib\n",                     # utility: stdlib only
        "service": "from pkg import helper\n",            # implementation → utility: fine
        "contract": "from pkg import helper\n",           # API → utility: fine
    })
    config = _config(["pkg.contract"])
    config["layers"]["util"] = ["pkg.helper"]
    assert checker.check(config, root) == []
    # A utility that starts importing the project is no longer one.
    (root / "pkg" / "helper.py").write_text("from pkg import service\n")
    problems = checker.check(config, root)
    assert any("pkg.helper → pkg.service: utilitário importa o projeto" in p for p in problems)


def test_the_composition_root_imports_anything_and_nothing_imports_it(tmp_path):
    root = _project(tmp_path, {
        "main": "from pkg import service, store\n",       # composition root → implementations
        "service": "X = 1\n",
        "store": "Y = 2\n",
    })
    config = _config([])
    config["layers"]["composition"] = ["pkg.main"]
    assert checker.check(config, root) == []
    (root / "pkg" / "store.py").write_text("from pkg import main\n")
    problems = checker.check(config, root)
    assert any("pkg.store → pkg.main: importa a raiz de composição" in p for p in problems)


def test_a_package_without_code_is_not_a_module(tmp_path):
    root = _project(tmp_path, {
        "__init__": '"""The package."""\n',
        "contract": "X = 1\n",
        "service": "from pkg import contract\n",          # names pkg, depends on pkg.contract
    })
    assert checker.check(_config(["pkg.contract"]), root) == []
    # A package __init__ that runs code is a module like any other.
    (root / "pkg" / "__init__.py").write_text("import pkg.contract\n")
    assert "pkg" in checker.discover(["pkg"], root)


def test_cycles_are_found_even_through_lazy_imports(tmp_path):
    root = _project(tmp_path, {
        "a": "import pkg.b\n",
        "b": "def later():\n    from pkg import a\n",
    })
    problems = checker.check(_config(["pkg.a"]), root)  # a is API, b implementation: no layer issue
    assert problems == ["Ciclo de imports: pkg.a ↔ pkg.b. Quebre-o (mova o que é compartilhado para um "
                        "módulo que os dois importam, ou inverta a dependência com uma interface)."]
    assert checker.check(_config(["pkg.a"], cycles=[["pkg.b", "pkg.a"]]), root) == []


def test_an_owned_operation_stays_with_its_owner(tmp_path):
    root = _project(tmp_path, {
        "owner": 'Q = "SELECT id FROM media WHERE content_hash = ?"\n',
        "copies": 'Q = (f"SELECT id FROM media "\n     "WHERE content_hash = ?")\n',
        "speaks": '"""Never SELECT id FROM media WHERE content_hash = ? here."""\n',
        "deletes": "def drop(path):\n    path.unlink(missing_ok=True)\n",
    })
    rules = [
        {"what": "consulta", "owner": "pkg.owner", "sql": "FROM media WHERE content_hash", "instead": "Pergunte."},
        {"what": "remoção", "owner": "pkg.owner", "calls": ["unlink"], "instead": "Peça.",
         "exceptions": {"pkg.speaks": "motivo"}},
    ]
    problems = checker.check(_config([]) | {"owned": rules}, root)
    assert [problem.split(".")[1].split(":")[0] for problem in problems[:2]] == ["copies", "deletes"]
    assert "não é mais necessária: pkg.speaks" in problems[2]
    assert len(problems) == 3
