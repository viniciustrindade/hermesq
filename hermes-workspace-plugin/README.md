# hermesQ workspace plugin

A small sibling of the [hermesQ plugin](../hermes-plugin/README.md), for the profiles whose Kanban workers run on
Hermes' Docker backend. It does one thing: when a worker starts, it registers **the worker's own card folder** as the
session's workspace, so the container Hermes creates for that session gets the folder mounted at `/workspace`
instead of an empty directory.

It carries none of the hermesQ plugin: no platform adapter, no router, no command, no `hermesq.yaml`, and no variable
or secret of any kind. Installing it asks for nothing.

## Why a separate plugin

The hermesQ plugin is `kind: platform` and belongs to the profile that runs the gateway. Putting this hook in it would
mean installing it, with its settings and credentials, in every profile that only runs workers. This one is
`kind: standalone`, has no settings, and is installed per profile by [`scripts/install-workspace-plugin.ts`](../scripts/install-workspace-plugin.ts).

## What it does, exactly

With the Docker backend and `container_persistent: false`, Hermes bind-mounts a host folder at `/workspace` only if
`tools.terminal_tool.register_task_env_overrides(<key>, {"cwd": <folder>, "cwd_source": "session"})` ran for the
session's key before the container exists, and `terminal.docker_mount_cwd_to_workspace` is on. A Kanban worker never
calls it. The plugin does, from three hooks (all return `None`, so Hermes reads no directive from them):

| Hook | Key it registers | Why |
|---|---|---|
| `on_session_start` | `session_id` | The first moment of a session. |
| `pre_llm_call` | `task_id` and `session_id` | `task_id` is the key the terminal tool names its container after (`hermes-task-id`); a turn started without one gets a fresh uuid, which is not the session id. |
| `pre_tool_call` | `task_id` and `session_id` | Right before any tool runs, hence before the first terminal call creates the container, whichever way the turn started. |

Each key is registered once per process. Hermes failing to register, or lacking the function, is logged once and
retried by the next hook; it never reaches the session.

The folder is `HERMES_KANBAN_WORKSPACE`, the card's real folder, which the Kanban dispatcher always sets in the
worker's environment (it is also the path the worker's prompt tells it to use), and **only** that. It must be named
after the card (`HERMES_KANBAN_TASK`, set by the dispatcher too). Anything else, and the hook does nothing and raises
nothing:

- `HERMES_KANBAN_TASK` is not exactly `t_` plus eight lowercase hex digits (no newline, no other script's digits);
- `HERMES_KANBAN_WORKSPACE` is unset, empty, relative, or not made of plain parts (no `.`, `..`, empty parts, so no
  trailing or doubled slash), or its last part is not exactly `HERMES_KANBAN_TASK` (another card's folder, the card's
  parent, a subfolder: all refused);
- the path does not exist, is not a directory, or is a symlink (even to a real directory);
- any component on the way is a symlink (the folder's real path must equal its path).

`HERMES_KANBAN_WORKSPACES_ROOT` is **not** read, as a source or as a condition. It is the board's workspaces root, and
on a worker whose card folder lives elsewhere (the real case: root under the Hermes home, card folder under
`<root allowed by the sandbox gate>/`) it is not the card's parent folder, so deriving the folder from it found nothing
and the container kept its empty `/workspace`. The folder may be anywhere: Hermes' sandbox gate still refuses a mount
outside `<root allowed by the sandbox gate>/<card>`, so a path outside it fails closed when the run starts.

The override holds only `cwd` and `cwd_source`. It replaces any other override registered under the same key (a
Kanban worker has none).

## Install, per profile

The installer takes the Hermes home of each profile (the directory that holds its `config.yaml`). It copies this
directory (without `tests/` and caches) to `<home>/plugins/hermesq-workspace/` and runs
`HERMES_HOME=<home> hermes plugins enable hermesq-workspace`, so **Hermes itself edits `plugins.enabled`**; the
installer never writes `config.yaml` or `.env`. Needs Node 22.6 or newer.

```sh
S="node --experimental-strip-types scripts/install-workspace-plugin.ts"
$S install --dry-run <home> [<home>...]          # what it would do; touches nothing
$S install <home> [<home>...]                    # or: $S install --all-in <profiles dir>
$S status  --all-in <profiles dir>               # not-installed | current | outdated, from the files alone
```

- **Idempotent.** A second run finds the files identical, changes nothing and prints `unchanged` (it still asks
  Hermes to enable, which heals a plugin that was copied but turned off). A changed source or an edited or added file
  in the installed copy prints `updated`.
- **Per profile, and transactional.** Each profile is done on its own. If Hermes refuses to enable, that profile is put
  back as it was (the previous version, or no plugin directory at all), it prints `FAILED <reason>`, the others are
  still done, and the exit code is 1.
- It refuses a path with no `config.yaml` (a typo creates nothing), a source with no `plugin.yaml`, and a plugin
  directory that is a symlink.
- The worker loads it the next time it starts; no gateway restart is involved. A running worker keeps what it loaded.
- The one precondition the plugin cannot fix: the profile's terminal settings must have the Docker backend,
  `container_persistent: false` and `docker_mount_cwd_to_workspace` on. With the flag off Hermes mounts nothing and the
  hook is harmless.

## Roll back, per profile

```sh
$S rollback --dry-run <home> [<home>...]
$S rollback <home> [<home>...]                    # or: --all-in <profiles dir>
```

It runs `hermes plugins disable hermesq-workspace` for the profile and **then** removes
`<home>/plugins/hermesq-workspace/`, nothing else. If Hermes refuses to disable, the directory is kept (a plugin must
not stay enabled without its files) and the profile reports `FAILED`. With no directory it is a no-op (`absent`).
Running it twice is safe.

Pass `--hermes <binary>` to either command when `hermes` is not the one on `PATH` for the user that runs it.

## Prove it on a real profile

The tests in this directory use a double of Hermes; they cannot show that a real container mounts the folder. Do this
once on one profile before rolling out:

1. `$S install <home>`, then start a worker on a card in that profile.
2. In that session, run any terminal command, then on the host find the session's container (label
   `hermes-task-id=<id>`) and list its mounts:
   `docker ps --filter label=hermes-task-id --format '{{.ID}} {{.Label "hermes-task-id"}}'` then
   `docker inspect --format '{{range .Mounts}}{{.Source}} -> {{.Destination}}{{"\n"}}{{end}}' <container>`.
   Expected: `<HERMES_KANBAN_WORKSPACE> -> /workspace` (the card's own folder, e.g.
   `<root allowed by the sandbox gate>/<card>`), and nothing from the other cards' folders.
3. Inside the session, `pwd` is `/workspace` and the card's files are there.
4. Run `$S install <home>` again: `unchanged`. Run `$S rollback <home>`, start a worker: no mount at `/workspace`, as before.

## Tests

From the repository root: `npm run test:workspace` (Python standard library and Node only; part of `npm run test:package`,
which CI runs). The Python tests drive the three hooks against a double of `tools.terminal_tool` and of the rule
Hermes applies to a registered folder; the Node tests drive the installer against throwaway homes and a double of the
`hermes` command.
