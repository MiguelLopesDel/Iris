"""The web interface's strings: every language complete, every key used defined."""

from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "static"
LANGUAGES = ("pt", "en")
PAGES = [ROOT / "templates" / "index.html", STATIC / "login.html", STATIC / "setup.html", STATIC / "ai_preview.html"]
PLACEHOLDER = re.compile(r"\{(\w+)\}")


def _strings(lang: str) -> dict[str, str]:
    text = (STATIC / "locales" / f"{lang}.js").read_text(encoding="utf-8")
    marker = f").{lang} = "
    return json.loads(text[text.index(marker) + len(marker): text.rindex("}") + 1])


def _scripts() -> list[Path]:
    return sorted(p for p in STATIC.glob("*.js") if p.name != "i18n.js")


def _plural_base(key: str) -> str:
    return key.rsplit(".", 1)[0] if key.endswith((".one", ".other")) else key


@pytest.fixture(scope="module")
def strings() -> dict[str, dict[str, str]]:
    return {lang: _strings(lang) for lang in LANGUAGES}


def test_every_language_has_the_same_keys(strings):
    pt, en = set(strings["pt"]), set(strings["en"])
    assert not pt - en, f"missing in en: {sorted(pt - en)}"
    assert not en - pt, f"missing in pt: {sorted(en - pt)}"


def test_translations_keep_the_placeholders(strings):
    for key, text in strings["pt"].items():
        assert set(PLACEHOLDER.findall(text)) == set(PLACEHOLDER.findall(strings["en"][key])), key


def test_no_translation_is_left_empty(strings):
    for lang, table in strings.items():
        assert not [k for k, v in table.items() if not v.strip()], lang


def test_every_key_in_the_markup_is_defined(strings):
    defined = set(strings["pt"])
    for page in PAGES:
        html = page.read_text(encoding="utf-8")
        used = set(re.findall(r'data-i18n(?:-html)?="([^"]+)"', html))
        for attrs in re.findall(r'data-i18n-attr="([^"]+)"', html):
            used |= {pair.split(":", 1)[1].strip() for pair in attrs.split(";") if ":" in pair}
        assert not used - defined, f"{page.name}: {sorted(used - defined)}"


def test_every_key_in_the_scripts_is_defined(strings):
    defined = set(strings["pt"])
    plural_bases = {_plural_base(k) for k in defined if k.endswith(".other")}
    for script in _scripts():
        code = script.read_text(encoding="utf-8")
        singles = set(re.findall(r"\bt\(\s*'([\w.]+)'", code))
        plurals = set(re.findall(r"\btn\(\s*'([\w.]+)'", code))
        assert not singles - defined, f"{script.name}: {sorted(singles - defined)}"
        assert not plurals - plural_bases, f"{script.name}: {sorted(plurals - plural_bases)}"


def test_the_markup_shows_the_portuguese_text_before_scripts_run(strings):
    """The text written in the page is the Portuguese entry, so the two never drift."""
    pt = strings["pt"]
    for page in PAGES:
        html = page.read_text(encoding="utf-8")
        for key, text in re.findall(r'data-i18n="([^"]+)"[^>]*>([^<]*)<', html):
            if text.strip():
                assert " ".join(text.split()) == " ".join(pt[key].split()), f"{page.name}: {key}"


# ── No text written into the code ────────────────────────────────────────────
#
# A heuristic, tuned to this codebase: it reads every string and template
# chunk of the scripts and every text node and labelled attribute of the pages,
# and flags what reads as words for a person. A line that must keep a literal
# (a log message, a key name) can say so with an ``i18n-ignore`` comment.

_ACCENT = re.compile(r"[À-ÖØ-öø-ÿ]")
_WORD = re.compile(r"(?<![\w-])[A-Za-zÀ-ÿ]{2,}(?![\w-])")
_TAG = re.compile(r"<[^<>]*>")
_LABEL_ATTR = re.compile(r'\b(?:title|aria-label|placeholder|alt)="([^"]*)(?:"|$)')
_NOT_TEXT = {"Iris", "IRIS", "use strict", "Escape", "Enter", "Delete", "Backspace", "Tab", "Accept", "Bearer",
             "Authorization", "Range", "Android", "SHA", "HTTP", "Score", "OK", "None",
             "video, audio", "Iris Sync", "worker", "Windows", "Linux", "sh ~/Downloads/instalar-iris.sh", "Files"}
_CAPITAL_WORD = re.compile(r"[A-ZÀ-Ý][a-zß-ÿ]{2,}[.!?…:]*")
_KEYISH = re.compile(r"^[\w./?=&:#%@+,-]*$")


def _segments(code: str):
    """(line, text) for every string literal and template chunk, comments skipped."""
    i, n, line = 0, len(code), 1
    stack: list[int] = []  # brace depth of each open ${...}
    depth = 0
    prev = ""  # last significant char, to tell a regex from a division
    while i < n:
        c = code[i]
        if c == "\n":
            line += 1
            i += 1
            continue
        if c in " \t\r":
            i += 1
            continue
        if code.startswith("//", i):
            while i < n and code[i] != "\n":
                i += 1
            continue
        if code.startswith("/*", i):
            end = code.find("*/", i + 2)
            end = n if end < 0 else end + 2
            line += code.count("\n", i, end)
            i = end
            continue
        if c == "/" and (prev == "" or prev in "(,=:[!&|?{};+-*%<>~^"):
            j = i + 1
            klass = False
            while j < n and code[j] != "\n":
                if code[j] == "\\":
                    j += 2
                    continue
                if code[j] == "[":
                    klass = True
                elif code[j] == "]":
                    klass = False
                elif code[j] == "/" and not klass:
                    break
                j += 1
            i, prev = j + 1, "r"
            continue
        if c in "'\"":
            j, start = i + 1, line
            buf = []
            while j < n and code[j] != c:
                if code[j] == "\\":
                    buf.append(code[j + 1] if j + 1 < n else "")
                    j += 2
                    continue
                if code[j] == "\n":
                    line += 1
                buf.append(code[j])
                j += 1
            yield start, "".join(buf)
            i, prev = j + 1, "s"
            continue
        if c == "`" or (c == "}" and stack and depth == stack[-1]):
            if c == "}":
                stack.pop()
            j, start, buf = i + 1, line, []
            while j < n:
                if code[j] == "\\":
                    buf.append(code[j + 1] if j + 1 < n else "")
                    j += 2
                    continue
                if code[j] == "`":
                    j += 1
                    break
                if code.startswith("${", j):
                    stack.append(depth)
                    j += 2
                    break
                if code[j] == "\n":
                    line += 1
                buf.append(code[j])
                j += 1
            yield start, "".join(buf) + " "
            i, prev = j, "s"
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
        prev = c
        i += 1


def _looks_like_text(fragment: str) -> bool:
    fragment = re.sub(r"&[#\w]+;", " ", fragment)
    fragment = re.sub(r"^[^\wÀ-ÿ]+|[^\wÀ-ÿ.!?…:]+$", "", fragment)  # icons and punctuation around a word
    if not fragment or fragment in _NOT_TEXT:
        return False
    words = _WORD.findall(fragment)
    if not words:
        return False
    if _ACCENT.search(fragment):
        return True
    if len(words) >= 2 and not re.search(r"[{};]|:\s*\w+\(|=>", fragment):
        return True
    return bool(_CAPITAL_WORD.fullmatch(fragment))


def _hardcoded_in_script(code: str) -> list[tuple[int, str]]:
    found = []
    lines = code.split("\n")
    for line, raw in _segments(code):
        context = lines[line - 1] if line - 1 < len(lines) else ""
        if "i18n-ignore" in context or "console." in context:
            continue
        if _KEYISH.match(raw.strip()) and not _ACCENT.search(raw) and not _CAPITAL_WORD.fullmatch(raw.strip()):
            continue  # an identifier, key, class or path
        if re.fullmatch(r"[\w.#\[\]=\"' :>*,()-]+", raw) and ("[" in raw or raw.startswith((".", "#"))):
            continue  # a CSS selector
        texts = [m for m in _LABEL_ATTR.findall(raw)]
        # Attribute syntax is markup, not text; only the labelled ones were kept above.
        raw = re.sub(r'[\w-]+="[^"]*"', " ", raw)
        raw = re.sub(r'[\w-]+="[^"]*$', " ", raw)
        raw = re.sub(r'^\s*"', " ", raw)
        if "<" in raw or ">" in raw:
            no_attrs = _TAG.sub("\n", raw)
            no_attrs = re.sub(r"^[^<>\n]*>|<[^<>\n]*$", "\n", no_attrs)  # tag halves split by ${}
            texts += no_attrs.split("\n")
            if not texts:
                continue
            hits = [x.strip() for x in texts if x.strip() and _WORD.search(x) and x.strip() not in _NOT_TEXT]
            hits = [h for h in hits if _looks_like_text(h) or re.fullmatch(r"[a-zà-ÿ]{3,}", h)]
        else:
            hits = [raw.strip()] if _looks_like_text(raw) else []
            hits += [x for x in texts if _looks_like_text(x)]
        found += [(line, h[:80]) for h in hits]
    return found


@pytest.mark.parametrize("script", _scripts(), ids=lambda p: p.name)
def test_scripts_have_no_text_outside_the_dictionaries(script):
    found = _hardcoded_in_script(script.read_text(encoding="utf-8"))
    assert not found, "\n".join(f"{script.name}:{line}: {text}" for line, text in found)


class _UnkeyedText(HTMLParser):
    """Text nodes and labelled attributes of a page that no i18n key covers."""

    VOID = {"input", "img", "br", "hr", "meta", "link", "source", "wbr"}
    SKIP = {"script", "style", "code", "pre", "svg", "textarea"}
    LABELS = ("title", "aria-label", "placeholder", "alt")
    ALLOWED = {"Iris", "IRIS", "XXXX-XXXX"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, bool]] = []
        self.found: list[tuple[int, str]] = []

    def _is_text(self, value: str) -> bool:
        value = " ".join(value.split())
        return bool(value) and bool(_WORD.search(value)) and value not in self.ALLOWED

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        covered = bool(self.stack and self.stack[-1][1]) or "data-i18n" in a or "data-i18n-html" in a
        covered = covered or tag in self.SKIP
        mapped = a.get("data-i18n-attr") or ""
        for name in self.LABELS:
            if self._is_text(a.get(name) or "") and f"{name}:" not in mapped:
                self.found.append((self.getpos()[0], f"{name}={a[name]}"))
        if tag not in self.VOID:
            self.stack.append((tag, covered))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        if self._is_text(data) and not (self.stack and self.stack[-1][1]):
            self.found.append((self.getpos()[0], " ".join(data.split())[:80]))


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_pages_have_no_text_outside_the_dictionaries(page):
    scan = _UnkeyedText()
    scan.feed(page.read_text(encoding="utf-8"))
    assert not scan.found, "\n".join(f"{page.name}:{line}: {text}" for line, text in scan.found)


# Keys a script builds at run time from data rather than writing out.
_DYNAMIC_PREFIXES = ("concepts.category_", "desktop.hours_", "lang.")


def test_every_key_is_used(strings):
    sources = "\n".join(p.read_text(encoding="utf-8") for p in [*PAGES, *STATIC.glob("*.js")])
    used = set(re.findall(r"(?<![\w.])([a-z]+\.[\w.]+)(?![\w.])", sources))
    unused = [
        key for key in strings["pt"]
        if _plural_base(key) not in used and not key.startswith(_DYNAMIC_PREFIXES)
    ]
    assert not unused, f"keys no page or script uses: {unused}"
