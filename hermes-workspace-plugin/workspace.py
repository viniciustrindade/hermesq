"""Registers the Kanban card's own folder as the session's workspace, so Hermes' Docker backend mounts it.

Hermes mounts a host folder at /workspace for a session only when `tools.terminal_tool.register_task_env_overrides`
was called for that session's key with `{"cwd": <folder>, "cwd_source": "session"}` before the container is created.
A Kanban worker never registers one, so its container gets none. The hooks in `__init__.py` do it, from the two
variables the dispatcher always sets in the worker's environment: `HERMES_KANBAN_WORKSPACE` (the card's folder) and
`HERMES_KANBAN_TASK` (the card id the folder must be named after).

The key is the one the terminal tool will look up: the `task_id` that `pre_llm_call` and `pre_tool_call` carry (the
container is named after it) and, for the hook that only has one, the `session_id`. Both are registered, once each.

Every check below is strict and every failure is silent: this is a best-effort hook inside the worker, and a worker
that cannot get its folder mounted must still run exactly as it did before the plugin was installed.
"""

import logging
import os
import re
import stat
import threading

LOG = logging.getLogger("hermesq_workspace")

# Fixed shape of a card id (`t_` and eight lowercase hex digits). `fullmatch`, never `match` or `$`: a trailing newline
# must not pass, and the class is spelled out so no other script's digits do.
_CARD_ID = re.compile(r"t_[0-9a-f]{8}")

_lock = threading.Lock()
_registered = set()
_warned = False


def _reset() -> None:
    """Forget what this process registered (tests)."""
    global _warned
    with _lock:
        _registered.clear()
        _warned = False


def card_folder(environ=None):
    """The absolute path of this worker's own card folder, or None.

    The path is `HERMES_KANBAN_WORKSPACE`, which the dispatcher always sets to the card's real folder. It is returned
    only when `HERMES_KANBAN_TASK` is a card id; the path is absolute and made of plain parts (no empty, `.` or `..`
    part, so no trailing or doubled slash); its last part is exactly that card id; and it is a directory that is not
    itself a symlink whose real path is the path (no symlink on the way). `HERMES_KANBAN_WORKSPACES_ROOT` is not read:
    it is the board's root, which on the real worker is not the folder the card lives in.
    """
    env = os.environ if environ is None else environ
    folder, card = env.get("HERMES_KANBAN_WORKSPACE"), env.get("HERMES_KANBAN_TASK")
    if not isinstance(folder, str) or not isinstance(card, str):
        return None
    if _CARD_ID.fullmatch(card) is None:
        return None
    if not folder.startswith("/") or "\0" in folder:
        return None
    parts = folder[1:].split("/")
    if len(parts) < 2 or any(part in ("", ".", "..") for part in parts) or parts[-1] != card:
        return None
    try:
        if not stat.S_ISDIR(os.lstat(folder).st_mode):
            return None
        if os.path.realpath(folder) != folder:
            return None
    except (OSError, ValueError):
        return None
    return folder


def ensure_registered(*keys) -> None:
    """Registers the card folder under each key not registered yet. Never raises (Ctrl-C and exit still do)."""
    wanted = []
    for key in keys:  # a hook argument is whatever Hermes passes: only non-empty text is a key
        if isinstance(key, str) and key and key not in wanted:
            wanted.append(key)
    with _lock:
        pending = [key for key in wanted if key not in _registered]
        if not pending:
            return
        folder = card_folder()
        if folder is None:
            return
        try:
            from tools.terminal_tool import register_task_env_overrides
        except Exception as exc:  # no such module or name: a Hermes this hook does not know
            _warn_once(exc)
            return
        for key in pending:
            try:
                register_task_env_overrides(key, {"cwd": folder, "cwd_source": "session"})
            except Exception as exc:
                _warn_once(exc)
                continue
            _registered.add(key)


def _warn_once(exc: BaseException) -> None:
    global _warned
    if _warned:
        return
    _warned = True
    LOG.warning("could not register the card folder as the session workspace (%s); the session runs without it",
                type(exc).__name__)
