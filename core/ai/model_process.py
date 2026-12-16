"""A model in a child process of its own, so its memory leaves with it.

A model loaded in the server's process never really gives its memory back:
torch and its libraries stay imported (an extension module cannot be
unimported), and what the allocations leave behind stays in the process's
heap however it is trimmed. Measured with a search tower and the query
translator, the process kept about 170 MB more than before the load, plus
about 150 MB for having imported torch at all; on an idle server that is most
of its memory, and the kernel then pages it out.

``Child`` starts a Python process that builds one object (a tower encoder, the
translator, the AI pipeline) from a factory named as ``"module:attribute"``
and answers calls to its methods; ``close`` ends the process, and every byte
the model used goes back to the system. The server's process never imports
torch for it. Arguments and results cross a socket as pickles: numpy arrays,
strings, paths, PIL images and plain dicts; the child is this program, started
by it, so what it sends is trusted like the rest of the program.

The child ends when its socket closes, so a server that dies leaves no model
process behind.
"""

from __future__ import annotations

import importlib
import logging
import os
import pickle
import socket
import subprocess
import sys
import threading
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

logger = logging.getLogger("iris")

_PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ChildDied(RuntimeError):
    """The model's process ended (killed for memory, crashed) before it answered."""


class Child:
    """One object built and used in a process of its own; thread-safe, one call at a time."""

    def __init__(self, factory: str, *args: Any, **kwargs: Any):
        self.factory = factory
        parent_end, child_end = socket.socketpair()
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(_PROJECT_ROOT), env.get("PYTHONPATH")]))
        try:
            self._process = subprocess.Popen(
                [sys.executable, "-m", "core.ai.model_process", str(child_end.fileno())],
                pass_fds=(child_end.fileno(),),
                cwd=_PROJECT_ROOT,
                env=env,
            )
        finally:
            child_end.close()
        self._connection = Connection(parent_end.detach())
        self._lock = threading.Lock()
        self._closed = False
        try:
            self._exchange((factory, args, kwargs))
        except BaseException:
            self.close()
            raise

    @property
    def pid(self) -> int:
        return self._process.pid

    @property
    def alive(self) -> bool:
        return not self._closed and self._process.poll() is None

    def call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        """The result of ``method(*args, **kwargs)`` on the object; its exception if it raised."""
        return self._exchange((method, args, kwargs))

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *args, **kwargs: self.call(name, *args, **kwargs)

    def _exchange(self, message: tuple) -> Any:
        with self._lock:
            if self._closed:
                raise ChildDied(f"{self.factory}: closed")
            try:
                self._connection.send(message)
                status, value = self._connection.recv()
            except (EOFError, OSError) as exc:
                self._closed = True
                self._process.poll()
                raise ChildDied(f"{self.factory}: the model process ended ({self._process.returncode})") from exc
        if status == "error":
            raise value
        return value

    def close(self) -> None:
        """End the process: what the model held goes back to the system.

        Returns at once. The process finishes a call already running, sees its
        end of the socket closed and exits; a thread collects its exit status
        so it does not linger as a zombie.
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._connection.send(None)
            except OSError:
                pass
            self._connection.close()
        threading.Thread(target=self._process.wait, name="model-process-reaper", daemon=True).start()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:  # noqa: BLE001 - interpreter shutdown, half-built object
            pass


def _answer(value: Any) -> tuple[str, Any]:
    try:
        pickle.dumps(value)
    except Exception as exc:  # noqa: BLE001
        return "error", TypeError(f"the model process cannot send a {type(value).__name__}: {exc}")
    return "ok", value


def _failure(exc: BaseException) -> tuple[str, BaseException]:
    try:
        pickle.dumps(exc)
    except Exception:  # noqa: BLE001
        return "error", RuntimeError(f"{type(exc).__name__}: {exc}")
    return "error", exc


def _serve(fd: int) -> None:
    connection = Connection(fd)
    try:
        factory, args, kwargs = connection.recv()
    except EOFError:
        return
    module, _, attribute = factory.partition(":")
    try:
        target = getattr(importlib.import_module(module), attribute)(*args, **kwargs)
    except BaseException as exc:  # noqa: BLE001 - reported to the parent
        connection.send(_failure(exc))
        return
    connection.send(("ok", None))
    while True:
        try:
            message = connection.recv()
        except EOFError:
            return  # the server's end closed: it ended or let the model go
        if message is None:
            return
        method, args, kwargs = message
        try:
            reply = _answer(getattr(target, method)(*args, **kwargs))
        except BaseException as exc:  # noqa: BLE001 - reported to the parent
            reply = _failure(exc)
        connection.send(reply)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    _serve(int(sys.argv[1]))
