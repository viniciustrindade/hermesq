from .workspace import ensure_registered


def on_session_start(session_id="", **_kwargs):
    """First turn of a new session, before its first tool call. Observer: the return value is ignored."""
    ensure_registered(session_id)


def pre_llm_call(session_id="", task_id="", **_kwargs):
    """Once per turn, before the tool loop. `task_id` is the key the terminal tool names its container after.
    Returns None on purpose: a string would be injected into the user message."""
    ensure_registered(task_id, session_id)


def pre_tool_call(tool_name="", args=None, task_id="", session_id="", **_kwargs):
    """Right before any tool runs, so before the terminal creates its container, whatever the turn started with.
    Returns None on purpose: a dict would block or rewrite the call."""
    ensure_registered(task_id, session_id)


def register(ctx) -> None:
    """What Hermes calls on load: three hooks, nothing else (no command, tool, platform or credential)."""
    ctx.register_hook("on_session_start", on_session_start)
    ctx.register_hook("pre_llm_call", pre_llm_call)
    ctx.register_hook("pre_tool_call", pre_tool_call)


__all__ = ["register", "on_session_start", "pre_llm_call", "pre_tool_call"]
