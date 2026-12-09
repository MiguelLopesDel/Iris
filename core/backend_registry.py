"""Bounded, thread-safe cache of private-library backends."""
from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

from core import compute_device
from core.backend import create_backend
from core.indexer_db import init_db
from core.model_migration import library_model
from core.polite import make_current_thread_polite
from core.search_backend import SearchBackend
from core.users_db import IrisUser, get_user_by_id

logger = logging.getLogger(__name__)


class BackendRegistry:
    """Create one backend per account and retain only recently used instances.

    A backend loads the whole catalog, which takes seconds on a large library,
    so it is built once and then follows the catalogue: what changed is
    applied to it, item by item (IrisEngine.catch_up).

    - :meth:`catch_up` applies the changes now. For changes the person just
      made and expects to see at once.
    - :meth:`refresh` applies them in the background, shortly after. For
      changes arriving on their own (a phone syncing, AI results): a burst of
      them is applied in one go, and no request waits for it.
    - :meth:`invalidate` drops the backend, so the next request builds a new
      one: for what a catalogue's changes cannot say (another model).
    """

    def __init__(
        self,
        users_db_path,
        *,
        cache_size: int = 1,
        load_model: bool = True,
        on_new_backend: Callable[[Path], None] | None = None,
        refresh_delay: float = 2.0,
        on_refresh: Callable[[int], None] | None = None,
    ):
        self.users_db_path = users_db_path
        self.cache_size = max(1, cache_size)
        self.load_model = load_model
        # Told the library's database path whenever a backend is built for it,
        # so caches keyed by that path drop what the previous backend saw.
        self._on_new_backend = on_new_backend
        # Told the account whenever its library changed (an upload was catalogued):
        # the AI dispatcher hands the new items out at once (ADR 0003).
        self._on_refresh = on_refresh
        self._backends: OrderedDict[int, SearchBackend] = OrderedDict()
        self._lock = threading.RLock()
        # Waits this long after a refresh before rebuilding, so the uploads of
        # one sync batch share a rebuild.
        self.refresh_delay = refresh_delay
        # Accounts whose backend is outdated and is (or will be) rebuilt.
        self._stale: set[int] = set()
        self._refreshing: set[int] = set()
        # Accounts a preload is building now, set when it is done: their
        # first request waits for it rather than loading a second catalogue
        # alongside (twice the memory and the work, one copy thrown away).
        self._preloading: dict[int, threading.Event] = {}
        # Bumped by invalidate(): a background build started before it may
        # miss what the person just did, so it is discarded.
        self._epochs: dict[int, int] = {}
        # The embedding model each rebuild would otherwise read from disk again
        # (a large file, often on a busy disk), per checkpoint and device.
        self._encoders: dict[tuple[str, str], object] = {}

    def get_user(self, user_id: int) -> IrisUser | None:
        return get_user_by_id(self.users_db_path, user_id)

    def get(self, user_id: int) -> SearchBackend:
        while True:
            with self._lock:
                existing = self._backends.pop(user_id, None)
                if existing is not None:
                    self._backends[user_id] = existing
                    return existing
                pending = self._preloading.get(user_id)
                if pending is None:
                    epoch = self._epochs.get(user_id, 0)
                    done = self._preloading[user_id] = threading.Event()
                    break
            # Outside the lock, so other accounts are served meanwhile. A
            # preload that failed or was invalidated installs nothing: the
            # next turn builds here.
            pending.wait()

        try:
            user = self.get_user(user_id)
            if user is None:
                raise KeyError(user_id)
            backend = self._build(user)
            with self._lock:
                if self._epochs.get(user_id, 0) == epoch and user_id not in self._backends:
                    self._install(user_id, user, backend)
                    return backend
                existing = self._backends.get(user_id)
                if existing is not None:
                    return existing
                return backend
        finally:
            with self._lock:
                self._preloading.pop(user_id, None)
            done.set()

    def _build(self, user: IrisUser) -> SearchBackend:
        # Bring the library's schema and data repairs up to date before the
        # backend reads it: the gallery is often the first thing to open an
        # account after an upgrade, and the catalog it loads is cached.
        init_db(user.db_path).close()
        model_name = library_model(user.db_path, user.model_name)
        if not self.load_model:
            return create_backend(
                db_path=str(user.db_path), media_root=str(user.media_root),
                model_name=model_name, load_model=False,
            )
        device = compute_device.resolve("auto")
        key = (model_name, device)
        with self._lock:
            encoder = self._encoders.get(key)
        backend = create_backend(
            db_path=str(user.db_path), media_root=str(user.media_root),
            model_name=model_name, device=device, load_model=True, encoder=encoder,
        )
        loaded = getattr(getattr(backend, "engine", None), "model", None)
        if encoder is None and loaded is not None:
            with self._lock:
                # A model for another device is stale (the GPU choice changed).
                self._encoders = {k: v for k, v in self._encoders.items() if k[1] == device}
                self._encoders[key] = loaded
        return backend

    def _install(self, user_id: int, user: IrisUser, backend: SearchBackend) -> None:
        if self._on_new_backend is not None:
            self._on_new_backend(user.db_path)
        self._backends.pop(user_id, None)
        self._backends[user_id] = backend
        while len(self._backends) > self.cache_size:
            # Do not manually close here. A request that already holds the object
            # may still be searching; Python releases the evicted backend safely
            # when the final request reference is gone.
            evicted, _ = self._backends.popitem(last=False)
            self._stale.discard(evicted)

    def catch_up(self, user_id: int) -> None:
        """Apply what changed in this account's catalogue to its backend, now."""
        with self._lock:
            backend = self._backends.get(user_id)
            epoch = self._epochs.get(user_id, 0)
        if backend is None:
            return  # nothing cached: the next request builds a fresh one
        user = self.get_user(user_id)
        if user is None:
            return
        self._follow(user_id, user, backend, epoch)

    def _follow(self, user_id: int, user: IrisUser, backend: SearchBackend, epoch: int) -> None:
        """Bring ``backend`` up to date: its changes applied, or a new one built."""
        engine = getattr(backend, "engine", None)
        model = library_model(user.db_path, user.model_name)
        if engine is not None and getattr(engine, "model_name", model) == model:
            try:
                followed = getattr(engine, "_loaded_version", None) is not None
                if followed:
                    # The same backend, a newer catalogue state: what is derived
                    # from it follows the state (core/catalog_views), so nothing
                    # is dropped here, only when a backend replaces another.
                    engine.catch_up()
                    return
            except Exception:
                logger.exception("applying the library's changes failed; it is read again")
        rebuilt = self._build(user)
        with self._lock:
            # Dropped meanwhile (invalidated, evicted): the next request builds its own.
            if self._epochs.get(user_id, 0) == epoch and user_id in self._backends:
                self._install(user_id, user, rebuilt)

    def refresh(self, user_id: int) -> None:
        """Apply this account's changes in the background, serving the current backend meanwhile."""
        if self._on_refresh is not None:
            try:
                self._on_refresh(user_id)
            except Exception:
                logger.exception("a library-change listener failed")
        with self._lock:
            if user_id not in self._backends:
                return  # nothing cached: the next request builds a fresh one
            self._stale.add(user_id)
            if user_id in self._refreshing:
                return  # the running rebuild sees the flag and goes again
            self._refreshing.add(user_id)
        threading.Thread(
            target=self._refresh_loop, args=(user_id,), name=f"iris-backend-refresh-{user_id}", daemon=True
        ).start()

    def _refresh_loop(self, user_id: int) -> None:
        # The current catalogue is served meanwhile: the rebuild can yield.
        make_current_thread_polite()
        try:
            while True:
                time.sleep(self.refresh_delay)
                with self._lock:
                    if user_id not in self._stale or user_id not in self._backends:
                        self._stale.discard(user_id)
                        return
                    self._stale.discard(user_id)
                    epoch = self._epochs.get(user_id, 0)
                    current = self._backends[user_id]
                user = self.get_user(user_id)
                if user is None:
                    return
                self._follow(user_id, user, current, epoch)
        except Exception:
            logger.exception("background rebuild of the library failed; it is rebuilt on next use")
            self.invalidate(user_id)
        finally:
            with self._lock:
                self._refreshing.discard(user_id)
                again = user_id in self._stale
            if again:
                self.refresh(user_id)

    def preload(self, user_ids) -> None:
        """Build these accounts' backends ahead of their first request.

        Built outside the lock, like a refresh: a request for another account
        is served meanwhile, and one for this account waits for the build
        instead of making its own.
        """
        for user_id in list(user_ids)[: self.cache_size]:
            with self._lock:
                if user_id in self._backends or user_id in self._preloading:
                    continue
                epoch = self._epochs.get(user_id, 0)
                done = self._preloading[user_id] = threading.Event()
            try:
                user = self.get_user(user_id)
                if user is None:
                    continue
                try:
                    backend = self._build(user)
                except Exception:
                    logger.exception("preloading the library failed; it is built on first use")
                    continue
                with self._lock:
                    if self._epochs.get(user_id, 0) == epoch and user_id not in self._backends:
                        self._install(user_id, user, backend)
            finally:
                with self._lock:
                    self._preloading.pop(user_id, None)
                done.set()

    def records_of(self, user_id: int):
        """The account's cached catalogue for background work, or None.

        Never builds one: loading a whole catalogue for background work cost
        as much memory as the account being browsed, and evicted it when the
        cache holds one. Without it the caller reads what it needs from the
        database.
        """
        with self._lock:
            cached = self._backends.get(user_id)
        return None if cached is None else cached.get_all_records()

    def invalidate(self, user_id: int) -> None:
        with self._lock:
            self._backends.pop(user_id, None)
            self._stale.discard(user_id)
            self._epochs[user_id] = self._epochs.get(user_id, 0) + 1

    def clear(self) -> None:
        with self._lock:
            self._backends.clear()
            self._encoders.clear()
