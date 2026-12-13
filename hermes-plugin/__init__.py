from .cli import register_cli
from .kanban_bridge import register_router


def register(ctx) -> None:
    """What Hermes calls on load: the `hermes hermesq` command and the router, which stays inert (no thread, no
    poll) until `hermesq.yaml` exists in the Hermes home and configures a source."""
    register_cli(ctx)
    register_router(ctx)


__all__ = ["register"]
