"""The one-file installer a person downloads to put iris-sync on a computer.

Made for someone who never opened a terminal: it carries iris-sync inside it
(no second download, no certificate trouble), gets Python on Windows when it is
missing (winget), signs the computer in with a one-time setup code instead of a
password, and leaves iris-sync starting with the computer. The server is
recognised by its identity code, also carried inside, so nothing is asked.
"""
from __future__ import annotations

import base64
import re
import textwrap
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "desktop" / "iris_sync.py"
MARKER = "__IRIS_SYNC_BASE64__"

# Values go into a shell script: only characters that need no quoting there.
_SERVER = re.compile(r"^https?://[A-Za-z0-9._~:/\[\]@+,=-]+$")
_TOKEN = re.compile(r"^[A-Za-z0-9_-]*$")


def _payload() -> str:
    return "\n".join(textwrap.wrap(base64.b64encode(SCRIPT.read_bytes()).decode(), 76))


WINDOWS = r"""@echo off
chcp 65001 >nul
setlocal
title Instalando o Iris no computador
set "IRIS_SERVER={server}"
set "IRIS_CODE={code}"
set "IRIS_IDENTITY={identity}"
set "DEST=%LOCALAPPDATA%\IrisSync"
echo.
echo   Instalando o Iris neste computador. Isso leva um minuto.
echo.
set "PY="
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1 && set "PY=py -3"
if not defined PY python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1 && set "PY=python"
if not defined PY (
  echo   Instalando o Python, que o Iris usa. Pode levar alguns minutos...
  winget install -e --id Python.Python.3.12 --scope user --silent --accept-package-agreements --accept-source-agreements >nul
  if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set PY="%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
)
if not defined PY (
  echo.
  echo   Nao consegui instalar o Python sozinho.
  echo   Instale pela loja Microsoft Store ^(procure "Python 3.12"^) e abra este arquivo de novo.
  pause
  exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -Command "$t=[IO.File]::ReadAllText('%~f0'); $i=$t.LastIndexOf('{marker}'); $b=($t.Substring($i+{marker_len}) -replace '\s',''); New-Item -ItemType Directory -Force -Path $env:DEST | Out-Null; [IO.File]::WriteAllBytes((Join-Path $env:DEST 'iris_sync.py'), [Convert]::FromBase64String($b))"
if errorlevel 1 (
  echo   Nao consegui copiar o Iris Sync para %DEST%.
  pause
  exit /b 1
)
%PY% "%DEST%\iris_sync.py" setup "%IRIS_SERVER%" "%IRIS_CODE%" --identity "%IRIS_IDENTITY%" --device-name "%COMPUTERNAME%"
if errorlevel 1 (
  pause
  exit /b 1
)
%PY% "%DEST%\iris_sync.py" install-service --enable >nul
%PY% "%DEST%\iris_sync.py" shortcut >nul 2>&1
echo.
echo   Pronto! Este computador ja aparece no Iris.
echo   Volte ao navegador para escolher as pastas. Pode fechar esta janela.
echo   Depois, o atalho "Iris" na area de trabalho abre o controle deste computador.
echo.
pause
exit /b 0
{marker}
{payload}
"""

LINUX = """#!/bin/sh
# Installs Iris Sync on this computer: run it with `sh` (or open it from the file manager).
set -e
IRIS_SERVER='{server}'
IRIS_CODE='{code}'
IRIS_IDENTITY='{identity}'
echo
echo "  Instalando o Iris neste computador..."
PY=$(command -v python3 || true)
if [ -z "$PY" ] || ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
  echo "  O Iris precisa do Python 3.11 ou mais novo. Instale o pacote python3 e rode de novo."
  exit 1
fi
DEST="${{XDG_DATA_HOME:-$HOME/.local/share}}/iris-sync"
mkdir -p "$DEST"
sed '1,/^{marker}$/d' "$0" | base64 -d > "$DEST/iris_sync.py"
"$PY" "$DEST/iris_sync.py" setup "$IRIS_SERVER" "$IRIS_CODE" --identity "$IRIS_IDENTITY" --device-name "$(hostname)"
"$PY" "$DEST/iris_sync.py" install-service --enable >/dev/null
"$PY" "$DEST/iris_sync.py" shortcut >/dev/null 2>&1 || true
echo
echo "  Pronto! Este computador ja aparece no Iris. Volte ao navegador para escolher as pastas."
exit 0
{marker}
{payload}
"""


def build(os_name: str, server: str, code: str, identity: str) -> tuple[str, str]:
    """The installer for ``os_name`` ("windows" or "linux"): (file name, contents)."""
    server = server.rstrip("/")
    if not _SERVER.match(server):
        raise ValueError("Endereço do servidor inválido")
    if not code or not _TOKEN.match(code) or not _TOKEN.match(identity):
        raise ValueError("Código inválido")
    fields = {"server": server, "code": code, "identity": identity, "marker": MARKER, "payload": _payload()}
    if os_name == "windows":
        text = WINDOWS.format(marker_len=len(MARKER), **fields)
        # Windows' cmd reads its batch files best with CRLF line ends.
        return "Instalar Iris no computador.cmd", text.replace("\r\n", "\n").replace("\n", "\r\n")
    if os_name == "linux":
        return "instalar-iris.sh", LINUX.format(**fields)
    raise ValueError("Sistema não suportado")
