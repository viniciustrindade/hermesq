"""The production bridge: the router against the native Kanban, driven by the
board dispatcher.

* :class:`HermesKanban` — the ``router.Kanban`` port over ``kanban_db``: one
  short-lived connection per call (WAL, busy-retrying), ``create_task``
  idempotent on ``thread_key``, native ``request_review`` / ``reopen_review_task``
  / ``add_comment`` moves, ``hermesq`` as the comment author.
* :class:`RouterLoop` — one daemon thread that polls every configured source on
  ``interval_seconds`` and routes what they return. Source ``poll`` calls block,
  which is why they run here and never on the dispatcher's thread.
* :func:`register_router` — the plugin hook. Opt-in and inert without
  ``hermesq.yaml`` in the Hermes home (``HERMESQ_CONFIG`` overrides the path,
  ``HERMESQ_STATE_PATH`` the state file): no file, no thread, no polls. The first
  dispatch tick that finds the file and a configured source starts the loop, once.
* Sources — the modules in :data:`SOURCE_MODULES` (next to this file), each
  exposing ``from_env(get, handles) -> Source | None``: ``get`` reads the profile's
  env, ``handles`` are the keys of the ``profiles`` map in ``hermesq.yaml`` (the
  logins that can be mentioned), and None means "not configured" (the module logs
  why). A module that is not installed is skipped.

Runs inside Hermes (``kanban_db`` and the YAML loader are Hermes' own); the
stdlib tests cover the router core, this bridge is exercised by
``test_kanban_bridge.py`` under the Hermes interpreter (``npm run test:plugin``).
"""

from __future__ import annotations

import importlib
import logging
import os
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Callable, Mapping, Optional

from . import events
from . import router as rt
from . import state as st
from .config import ConfigError, RouterConfig, config_path, hermes_home, load_config

logger = logging.getLogger(__name__)

PLUGIN_AUTHOR = "hermesq"
SOURCE_MODULES = ("linear_source", "github_source")


def state_path() -> Path:
    override = os.environ.get("HERMESQ_STATE_PATH", "").strip()
    return Path(override).expanduser() if override else hermes_home() / "hermesq.sqlite3"


class HermesKanban:
    """The ``router.Kanban`` port over the native Kanban DB."""

    def __init__(self, board: str = ""):
        self._board = board.strip() or None

    def _connect(self):
        from hermes_cli import kanban_db_connect

        return kanban_db_connect.connect(board=self._board)

    def _kb(self):
        from hermes_cli import kanban_db

        return kanban_db

    def create_card(self, *, title: str, body: str, assignee: Optional[str], thread_key: str,
                    triage: bool = False) -> str:
        with closing(self._connect()) as conn:
            # No initial_status (the default lands the card in ready, owned by the
            # dispatcher) and an explicit scratch workspace: a router card is a
            # plain queue entry, never a repo worktree. ``triage`` leaves it in the
            # triage column for the native specify/decompose sweep.
            return self._kb().create_task(
                conn, title=title, body=body, assignee=assignee or None,
                created_by=PLUGIN_AUTHOR, idempotency_key=thread_key,
                workspace_kind="scratch", board=self._board, triage=triage,
            )

    def load(self) -> dict:
        """Cards ``ready`` + ``running`` per assignee: the load the distribution balances."""
        with closing(self._connect()) as conn:
            by_assignee = self._kb().board_stats(conn)["by_assignee"]
        return {profile: counts.get("ready", 0) + counts.get("running", 0)
                for profile, counts in by_assignee.items()}

    def create_swarm(self, *, goal: str, workers: list, verifier: str, synthesizer: str,
                     thread_key: str) -> str:
        """The native ``kanban swarm``; the synthesizer card (open until the end) stands for the thread."""
        from hermes_cli import kanban_swarm

        specs = [kanban_swarm.SwarmWorkerSpec(profile=profile, title=title, body=goal)
                 for profile, title in workers]
        with closing(self._connect()) as conn:
            created = kanban_swarm.create_swarm(
                conn, goal=goal, workers=specs, verifier_assignee=verifier, synthesizer_assignee=synthesizer,
                created_by=PLUGIN_AUTHOR, idempotency_key=thread_key, workspace_kind="scratch",
            )
        return created.synthesizer_id

    def add_comment(self, task_id: str, body: str) -> None:
        with closing(self._connect()) as conn:
            self._kb().add_comment(conn, task_id, PLUGIN_AUTHOR, body)

    def request_review(self, task_id: str, reviewer: str, summary: Optional[str] = None) -> bool:
        with closing(self._connect()) as conn:
            ok = bool(self._kb().request_review(conn, task_id, reviewer=reviewer, summary=summary))
        if not ok:
            logger.warning("[hermesq] request_review refused for %s", task_id)
        return ok

    def reopen_review(self, task_id: str) -> bool:
        with closing(self._connect()) as conn:
            ok = bool(self._kb().reopen_review_task(conn, task_id))
        if not ok:
            logger.warning("[hermesq] reopen_review refused for %s", task_id)
        return ok

    def card_status(self, task_id: str) -> Optional[str]:
        with closing(self._connect()) as conn:
            task = self._kb().get_task(conn, task_id)
        return task.status if task else None


def build_sources(handles: tuple, get: Callable[[str], Optional[str]] = os.environ.get,
                  raw: Optional[Mapping] = None) -> list:
    """Every source module that is installed and configured, in a stable order.

    A module builds from the validated ``hermesq.yaml`` mapping (``raw``) when it has ``from_config(get, handles,
    raw)``, else from the environment alone with ``from_env(get, handles)``."""
    sources: list = []
    for name in SOURCE_MODULES:
        try:
            module = importlib.import_module(f".{name}", __package__)
        except ModuleNotFoundError as err:
            if err.name and err.name.rpartition(".")[2] != name:
                logger.exception("[hermesq] source module %s failed to import; skipped", name)
            continue
        except Exception:
            logger.exception("[hermesq] source module %s failed to import; skipped", name)
            continue
        try:
            from_config = getattr(module, "from_config", None)
            source = from_config(get, handles, raw or {}) if from_config else module.from_env(get, handles)
        except Exception:
            logger.exception("[hermesq] source module %s failed to build; skipped", name)
            continue
        if isinstance(source, events.Source):
            sources.append(source)
        elif source is not None:
            logger.warning("[hermesq] %s.from_env returned %r, not a Source; skipped", name, source)
    return sources


class RouterLoop:
    """Polls every configured source on the interval, on its own daemon thread."""

    def __init__(self, config: RouterConfig, sources: list, kanban: Optional[rt.Kanban] = None,
                 state: Optional[st.RouterState] = None, *, clock: Callable[[], float] = time.time):
        self._router = rt.Router(config, state or st.RouterState(state_path()),
                                 kanban or HermesKanban(config.board), clock=clock)
        self._interval = config.interval_seconds
        self._sources = sources
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def poll_all(self) -> int:
        routed = 0
        for source in self._sources:
            try:
                routed += self._router.poll(source)
            except Exception:
                logger.exception("[hermesq] poll of %s failed; the cursor stays, next tick retries",
                                 source.name)
        return routed

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="hermesq-kanban-router", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        logger.info("[hermesq] Kanban router polling %d source(s) every %ds",
                    len(self._sources), self._interval)
        while not self._stop.wait(self._interval):
            self.poll_all()
        logger.info("[hermesq] Kanban router thread stopped")


_LOOP: Optional[RouterLoop] = None
_LAST_INVALID: Optional[str] = None  # the tick retries every time; say why only when the reason changes


def _on_dispatch_tick(**_kwargs) -> None:
    """``on_kanban_dispatch_tick``: start the loop once, on the first tick that finds a
    ``hermesq.yaml`` and a configured source; every later tick is a no-op."""
    global _LOOP, _LAST_INVALID
    if _LOOP is not None:
        return
    path = config_path()
    if not path.is_file():
        return  # not configured here: no thread, no polls, retried next tick
    try:
        config = load_config(path)
        sources = build_sources(tuple(config.profiles), raw=config.raw)
    except ConfigError as err:  # the message names the key, never a value
        if _LAST_INVALID != str(err):
            _LAST_INVALID = str(err)
            logger.error("[hermesq] %s is invalid; the router stays off: %s", path, err)
        return
    except Exception:
        logger.exception("[hermesq] %s is unreadable; the router stays off", path)
        return
    if not sources:
        logger.info("[hermesq] %s configures no source; the router stays off", path)
        return
    _LOOP = RouterLoop(config.router, sources)
    _LOOP.start()


def register_router(ctx) -> None:
    ctx.register_hook("on_kanban_dispatch_tick", _on_dispatch_tick)
