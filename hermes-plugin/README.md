# hermesQ Hermes plugin

This directory is the plugin. Install it pinned to a commit, copy `hermesq.example.yaml` to `hermesq.yaml` in
the Hermes home, put the read-only tokens in the `.env` and restart the gateway; the
[root README](../README.md) has the three steps, the tokens and the full configuration reference.

| File | Purpose |
|---|---|
| `plugin.yaml` | Manifest: `kind: platform` so Hermes keeps the declared secrets away from the agents' tools; no required environment variables. |
| `__init__.py` | `register(ctx)`: the `hermes hermesq` command and the router hook (`on_kanban_dispatch_tick`). |
| `hermesq.example.yaml` | The template. Not active and not copied by the install; it fails `hermes hermesq check` until edited. |
| `config.py` | `RouterConfig` (the router's keys) and the strict loader of `hermesq.yaml`: one pass, one `profiles` map, `github.trusted_actors`, `github.token_env` limited to the names Hermes cuts from the tools. |
| `cli.py` | `hermes hermesq check`: validates the file, lists what it configures, reports which credential variables are set (names only). |
| `kanban_bridge.py` | The router against the native Kanban, started by the dispatch tick; builds the sources from the validated file. |
| `router.py`, `state.py`, `events.py`, `areas.py` | Routing, local SQLite state, the event contract, distribution by area. |
| `app_token.py` | `github.app`: mints and renews read-only installation tokens (one per owner) from a GitHub App's id and key. |
| `github_source.py`, `linear_source.py` | The sources. Each exposes `from_config(get, handles, raw)` (the router's entry point) and `from_env`. |

Tests, from the repository root: `npm run test:router`, `test:github-source`, `test:linear`, `test:package` and, under
the Hermes interpreter, `HERMES_PYTHON=<hermes venv>/bin/python npm run test:plugin`.
