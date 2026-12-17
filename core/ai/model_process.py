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

Starting a child costs seconds of imports (torch, transformers, the model
classes) before any weight is read. A template process pays them once: started
on the first model request, it imports those modules (no weight loaded, no
tensor made, no torch thread started, CUDA untouched, so a fork of it is a
clean copy) and then forks a child for each ``Child``. The server sends it the
child's end of the socket (SCM_RIGHTS); the forked child serves it exactly as a
started one does, and its end gives back all of its memory as before. The
template stays until the server ends it (``end_template``: memory short, every
model let go) and the next request starts another. The template is the first
process the kernel kills when memory runs out (``oom_score_adj`` 1000): it is
only a shortcut, and losing it costs the next load its imports. The models
come next (500), before the server. It ignores
SIGCHLD, so the kernel reaps the children it forked. Without fork (or with a
template that cannot start) a child is started directly, as before.
"""

from __future__ import annotations

import contextlib
import importlib
import logging
import os
import pickle
import select
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import warnings
from collections.abc import Callable, Iterable
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

logger = logging.getLogger("iris")

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
# Protocol of the template's control socket: a pid, as a signed 64-bit integer.
_PID = struct.Struct("!q")
# Whom the kernel kills first when memory runs out (Linux /proc/<pid>/oom_score_adj,
# -1000..1000): the template, then a model, before the server or anything else
# on the machine. Both are disposable: the next request loads them again (a
# search whose model died is tried once more; a job of the server's AI keeps
# its other attempts). An order between processes, not a tuning value.
_OOM_FIRST = 1000
_OOM_MODEL = 500
# How long a template has gone without forking (a seam for tests).
_clock = time.monotonic


class ChildDied(RuntimeError):
    """The model's process ended (killed for memory, crashed) before it answered."""


class Child:
    """One object built and used in a process of its own; thread-safe, one call at a time."""

    def __init__(self, factory: str, *args: Any, **kwargs: Any):
        self.factory = factory
        parent_end, child_end = socket.socketpair()
        try:
            self._process: subprocess.Popen | _Forked = _fork(parent_end, child_end) or _start(child_end)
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
        if isinstance(self._process, _Forked):
            self._process.hang_up()  # the template's SIGCHLD rule reaps it
            return
        threading.Thread(target=self._process.wait, name="model-process-reaper", daemon=True).start()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:  # noqa: BLE001 - interpreter shutdown, half-built object
            pass


def _start(child_end: socket.socket) -> subprocess.Popen:
    """A fresh Python running ``_serve`` on ``child_end``: the path without a template."""
    return subprocess.Popen(
        [sys.executable, "-m", "core.ai.model_process", str(child_end.fileno())],
        pass_fds=(child_end.fileno(),),
        cwd=_PROJECT_ROOT,
        env=_child_environment(),
    )


def _child_environment() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(_PROJECT_ROOT), env.get("PYTHONPATH")]))
    # A checkpoint stored only as pytorch_model.bin (the query translator's)
    # made transformers look on the Hub for a safetensors conversion at every
    # load, even when loading from the local copy: requests that slowed the
    # load and fail offline. The models are read as they were downloaded.
    env.setdefault("DISABLE_SAFETENSORS_CONVERSION", "1")
    return env


class _Forked:
    """A child forked by the template: not this process's child, so watched through its socket.

    Its end of the socket closes only when it ends (the template keeps no copy),
    so a readable watch with nothing owed to us means it ended. Its exit status
    goes to the template, which lets the kernel reap it; ``returncode`` only
    says that it ended (0), not how.
    """

    def __init__(self, pid: int, parent_end: socket.socket):
        self.pid = pid
        self._watch = parent_end.dup()
        self.returncode: int | None = None

    def poll(self) -> int | None:
        if self.returncode is None and self._peer_closed(0):
            self.returncode = 0
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None and not self._peer_closed(timeout):
            raise subprocess.TimeoutExpired(f"model process {self.pid}", timeout or 0)
        self.returncode = 0
        return self.returncode

    def kill(self) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.kill(self.pid, signal.SIGKILL)

    def hang_up(self) -> None:
        """Tell the child it is let go even if the goodbye was lost: it reads end of input."""
        with contextlib.suppress(OSError):
            self._watch.shutdown(socket.SHUT_WR)

    def _peer_closed(self, timeout: float | None) -> bool:
        if self._watch.fileno() < 0:
            return True
        readable, _, _ = select.select([self._watch], [], [], timeout)
        if not readable:
            return False
        try:
            # The calls are answered on the Child's connection; once that is
            # closed, anything still readable here is the end of the stream.
            ended = self._watch.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) == b""
        except BlockingIOError:
            return False
        except OSError:
            ended = True
        if ended:
            self._watch.close()
        return ended

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self._watch.close()


# ── The template that forks the children ────────────────────────────────────

_template_modules: tuple[str, ...] = ()
_template_lock = threading.Lock()
_template: _Template | None = None
# The template exited with an error before it was ready (not killed): it would
# fail again, so children are started directly for the rest of the process.
_template_broken = False
_on_template_start: Callable[[], None] | None = None


def warm_in_template(names: Iterable[str]) -> None:
    """Modules the template imports for its children: ``"module"`` or ``"module:attribute"``.

    Only imports: whatever a name runs at import must not load weights, make
    tensors or start threads (see the module's docstring). Takes effect for the
    next template.
    """
    global _template_modules
    with _template_lock:
        _template_modules = tuple(dict.fromkeys((*_template_modules, *names)))


def on_template_start(callback: Callable[[], None] | None) -> None:
    """Called when a template starts (core/ai/model_host watches memory to end it)."""
    global _on_template_start
    _on_template_start = callback


def template_pid() -> int | None:
    """The running template's pid, None when there is none."""
    with _template_lock:
        return _template.pid if _template is not None and _template.alive else None


def end_template(idle_for: float = 0.0) -> bool:
    """End the template unless it forked a child within ``idle_for`` seconds; children it forked go on.

    Its imports' memory goes back; the next ``Child`` starts another. A
    template forking a child right now is never ended under it. True if one
    was ended.
    """
    global _template
    with _template_lock:
        template = _template
        if template is None or not template.idle_for(idle_for):
            return False
        _template = None
    template.close()
    logger.info("model template ended")
    return True


def _can_fork() -> bool:
    return hasattr(os, "fork") and hasattr(socket, "send_fds") and sys.platform.startswith("linux")


def _fork(parent_end: socket.socket, child_end: socket.socket) -> _Forked | None:
    """A child forked by the template, or None when there is no usable template."""
    global _template, _template_broken
    if not _can_fork() or _template_broken:
        return None
    started = False
    with _template_lock:
        template = _template
        if template is None or not template.alive:
            try:
                template = _template = _Template(_template_modules)
            except OSError:
                logger.exception("model template could not start; starting the model directly")
                return None
            started = True
    if started and _on_template_start is not None:
        _on_template_start()
    try:
        pid = template.fork(child_end)
    except (OSError, EOFError, ValueError) as exc:
        with _template_lock:
            if _template is template:
                _template = None
        if isinstance(exc, EOFError) and not template.was_ready and template.exited_with_error():
            _template_broken = True
        template.close()
        logger.warning("model template unusable (%s); starting the model directly", exc)
        return None
    return _Forked(pid, parent_end)


class _Template:
    """The server's side of the template process: one fork request at a time."""

    def __init__(self, modules: tuple[str, ...]):
        parent_end, child_end = socket.socketpair()
        try:
            self._process = subprocess.Popen(
                [sys.executable, "-m", "core.ai.model_process", "template", str(child_end.fileno()), *modules],
                pass_fds=(child_end.fileno(),),
                cwd=_PROJECT_ROOT,
                env=_child_environment(),
            )
        except BaseException:
            parent_end.close()
            raise
        finally:
            child_end.close()
        self._socket = parent_end
        self._lock = threading.Lock()
        self.was_ready = False
        self._last_used = _clock()

    @property
    def pid(self) -> int:
        return self._process.pid

    @property
    def alive(self) -> bool:
        return self._process.poll() is None and self._socket.fileno() >= 0

    def exited_with_error(self) -> bool:
        """Whether the template exited with an error, once its socket said it ended.

        Its end of the socket closes as it exits: unless the server closed its
        own end (``close``), the exit status follows at once.
        """
        if self._socket.fileno() >= 0:
            self._process.wait()
        code = self._process.poll()
        return code is not None and code > 0

    def idle_for(self, seconds: float) -> bool:
        """Whether no fork ran or was asked for within ``seconds`` (False while one runs)."""
        if not self._lock.acquire(blocking=False):
            return False
        try:
            return _clock() - self._last_used >= seconds
        finally:
            self._lock.release()

    def fork(self, child_end: socket.socket) -> int:
        """Pid of a child forked to serve ``child_end``; waits for the template's imports the first time."""
        self._last_used = _clock()
        with self._lock:
            self._last_used = _clock()
            if not self.was_ready:
                self._receive_pid()  # sent once its imports are done
                self.was_ready = True
            socket.send_fds(self._socket, [b"F"], [child_end.fileno()])
            return self._receive_pid()

    def _receive_pid(self) -> int:
        data = b""
        while len(data) < _PID.size:
            chunk = self._socket.recv(_PID.size - len(data))
            if not chunk:
                raise EOFError("the model template ended")
            data += chunk
        return _PID.unpack(data)[0]

    def close(self) -> None:
        """End of input for the template: it exits; a thread collects its status."""
        with contextlib.suppress(OSError):
            self._socket.shutdown(socket.SHUT_RDWR)
        self._socket.close()
        threading.Thread(target=self._process.wait, name="model-template-reaper", daemon=True).start()


def _oom_score_adj() -> str | None:
    try:
        return Path("/proc/self/oom_score_adj").read_text().strip()
    except OSError:
        return None


def _set_oom_score_adj(value: str | int) -> None:
    # Best effort: not Linux, or a sandbox that forbids it.
    with contextlib.suppress(OSError):
        Path("/proc/self/oom_score_adj").write_text(f"{value}\n")


def _prefer_killing_models(original: str | None) -> None:
    """A model process: killed for memory before the server, never protected more than it was."""
    try:
        current = int(original) if original is not None else 0
    except ValueError:
        current = 0
    _set_oom_score_adj(max(current, _OOM_MODEL))


def _warm(names: Iterable[str]) -> None:
    for name in names:
        module, _, attribute = name.partition(":")
        try:
            loaded = importlib.import_module(module)
            if attribute:
                getattr(loaded, attribute)
        except Exception as exc:  # noqa: BLE001 - a missing optional package: its children import it themselves
            logger.info("model template: %s not imported (%s)", name, type(exc).__name__)


def _template_main(fd: int, modules: list[str]) -> None:
    control = socket.socket(fileno=fd)
    original_oom = _oom_score_adj()
    _set_oom_score_adj(_OOM_FIRST)
    # Should an import ask whether CUDA exists, NVML answers without creating a
    # CUDA context, so a fork can still use the GPU. The children ask as usual.
    nvml_check = "PYTORCH_NVML_BASED_CUDA_CHECK" not in os.environ
    if nvml_check:
        os.environ["PYTORCH_NVML_BASED_CUDA_CHECK"] = "1"
    _warm(modules)
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)  # the kernel reaps the forked children
    control.sendall(_PID.pack(os.getpid()))
    while True:
        try:
            _, fds, _, _ = socket.recv_fds(control, 1, 1)
        except OSError:
            return
        if not fds:
            return  # the server let the template go, or ended
        for extra in fds[1:]:
            os.close(extra)
        sys.stdout.flush()
        sys.stderr.flush()
        with warnings.catch_warnings():
            # Native libraries' idle pools (BLAS) are fork-safe; no Python thread runs.
            warnings.simplefilter("ignore", DeprecationWarning)
            pid = os.fork()
        if pid == 0:
            code = 0
            try:
                control.close()
                signal.signal(signal.SIGCHLD, signal.SIG_DFL)
                _prefer_killing_models(original_oom)
                if nvml_check:
                    os.environ.pop("PYTORCH_NVML_BASED_CUDA_CHECK", None)
                _serve(fds[0])
            except BaseException:  # noqa: BLE001 - the parent sees the socket close
                code = 1
            finally:
                sys.stdout.flush()
                sys.stderr.flush()
                os._exit(code)
        os.close(fds[0])
        try:
            control.sendall(_PID.pack(pid))
        except OSError:
            return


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
    if sys.argv[1] == "template":
        _template_main(int(sys.argv[2]), sys.argv[3:])
    else:
        _prefer_killing_models(_oom_score_adj())
        _serve(int(sys.argv[1]))
