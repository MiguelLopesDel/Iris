"""Which versions of Iris's programs work together.

Four programs talk over the API: the server, the Android app, iris-sync (a
computer's folders) and the AI worker; the web page is served by the server, so
it always matches. They are released together but run apart, so any mix can
meet: a phone that was not updated, a computer that slept for months, a server
updated before its clients.

Every client says what it is on every request (``X-Iris-Client: <kind>/<version>;
protocol=<n>``) and every answer says what the server is (``X-Iris-Server``).
The protocol is one integer for the whole API: raise ``PROTOCOL`` when a change
would break a client that does not know it, and raise ``MIN_PROTOCOL`` only when
the server stops serving clients older than that. A request from a client below
``MIN_PROTOCOL`` gets 426 with a plain message, never a half-working answer.
A client checks the server's protocol the same way, against its own minimum.

The rules for raising each number are in docs/compatibility.md.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# The API this server speaks.
PROTOCOL = 2
# The oldest client protocol still served. A client sending no header is from
# before this existed and speaks protocol 1.
MIN_PROTOCOL = 1
# How many protocols behind the current one are always served, both ways: a
# server never refuses a client that far behind, and a client never refuses a
# server that far behind. So updating any one program, in any order, never cuts
# it off from the others; only a gap larger than this can. Enforced by
# tests/test_compat.py, so MIN_PROTOCOL cannot jump past the window by mistake.
COMPAT_WINDOW = 1

CLIENT_HEADER = "X-Iris-Client"
SERVER_HEADER = "X-Iris-Server"
KINDS = ("android", "iris-sync", "ai-worker", "web")

# What a person is told to do, per program, when theirs is too old.
UPDATE_HINTS = {
    "android": "Atualize o app Iris no celular (Configurações do app › Atualizações).",
    "iris-sync": "Atualize o Iris Sync deste computador: baixe o instalador de novo no Iris (Computadores).",
    "ai-worker": "Atualize o worker de IA: puxe a versão nova do Iris neste computador.",
    "web": "Recarregue a página.",
}

_HEADER = re.compile(r"^\s*(?P<kind>[a-z-]+)/(?P<version>[0-9A-Za-z.+-]{1,32})\s*(?:;\s*protocol=(?P<protocol>\d{1,4}))?\s*$")


@dataclass(frozen=True)
class Client:
    kind: str
    version: str
    protocol: int


def parse_client(header: str | None) -> Client | None:
    """The client a request says it is; None when it does not say (an older one) or says nonsense."""
    match = _HEADER.match(header or "")
    if not match or match["kind"] not in KINDS:
        return None
    return Client(match["kind"], match["version"], int(match["protocol"] or 1))


def server_header(version: str | None) -> str:
    return f"iris/{version or '0'}; protocol={PROTOCOL}; min-protocol={MIN_PROTOCOL}"


def refusal(client: Client) -> dict | None:
    """What to answer a client too old for this server, or None when it is served."""
    if client.protocol >= MIN_PROTOCOL:
        return None
    return {
        "detail": f"Esta versão ({client.kind} {client.version}) é antiga demais para este servidor Iris. "
                  + UPDATE_HINTS.get(client.kind, "Atualize-a."),
        "code": "client_too_old",
        "client_protocol": client.protocol,
        "min_protocol": MIN_PROTOCOL,
    }


def describe() -> dict:
    """For /api/version and /healthz: what this server speaks and still serves."""
    return {"protocol": PROTOCOL, "min_protocol": MIN_PROTOCOL}
