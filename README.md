# hermesQ

A [Hermes](https://hermes-agent.nousresearch.com) plugin that lets your agents work on GitHub and Linear
like a team. It reads pull requests, reviews, line comments, CI results and issues with **read-only
credentials made for it**, and turns each one into a card on Hermes' own Kanban board: a pull request from a
`dev` agent is handed to the `qa` role for review, the author is woken when changes are requested, anyone
who is mentioned is woken when a comment names them.

No server, no webhook, no app of yours to host, no port to open. Slack is not part of it: the Hermes gateway
already talks to Slack over Socket Mode.

```
GitHub ─┐  poll (read-only token)
        ├─▶ hermesQ plugin ─▶ Kanban card per PR / issue ─▶ agent turn ─▶ acts on GitHub / Linear
Linear ─┘  ETag / since
```

## Install in 3 steps

You need Hermes with the Kanban board, a gateway that runs, and one Hermes profile per agent role. **Create the
profiles first** (`hermes profile create dev-1`, `hermes profile create qa-1`, `hermes profile create lead-1`):
`--clone` copies the `.env` of the source profile, so a token placed there before would be copied into every
agent. The tokens go in only after the profiles exist (step 2). Starting from an empty Hermes?
[`hermes hermesq init`](docs/init-wizard.md) does the profiles, the apps and `hermesq.yaml` for you; the steps
below are the same thing by hand.

```sh
# 1. Install the plugin, pinned to one commit (--ref accepts nothing shorter than the full 40-character hash).
#    This is the commit the plugin was published from; for a later version take the hash of the commit you
#    reviewed from https://github.com/viniciustrindade/hermesq/commits/main.
hermes plugins install https://github.com/viniciustrindade/hermesq#hermes-plugin --ref d403cb8950583a2a3b60778d0b0a81abfdc6e0bd --enable

# 2. Make the config and put the read-only tokens in the .env of the profile that runs the gateway.
export HERMES_HOME=~/.hermes        # or ~/.hermes/profiles/<name>, the profile that runs the gateway
cp "$HERMES_HOME/plugins/hermesq/hermesq.example.yaml" "$HERMES_HOME/hermesq.yaml"
$EDITOR "$HERMES_HOME/hermesq.yaml" # uncomment a source, name your repository, map your agents' logins
$EDITOR "$HERMES_HOME/.env"         # add HERMESQ_GITHUB_TOKEN=... (see "Tokens"), one value per line
hermes hermesq check                # validates the file, lists what it will do, names the missing variables

# 3. Restart the gateway (the router starts on its Kanban dispatch tick, once hermesq.yaml is valid).
hermes gateway restart              # a home that never ran a gateway: `hermes gateway run` instead, see below
```

Run the commands as `hermes -p <profile> ...` when the gateway belongs to a named profile. The install asks
for nothing and activates nothing: the template stays a template until you copy it, and `hermes hermesq check`
fails on it until a source is uncommented and the placeholder repository is replaced.

Three things that trip people up:

- **Profile wrappers point at the default home.** `hermes profile create <name>` writes a small script
  `~/.local/bin/<name>` that runs `hermes -p <name>`, and it looks in the default Hermes home. If your gateway
  runs from another `HERMES_HOME`, do not use the wrapper: export that `HERMES_HOME` and call `hermes` itself.
- **A new home needs `hermes gateway run`, not `restart`.** `restart` only restarts an installed gateway
  service; a home that never ran one has nothing to restart. Start it with `hermes gateway run` (in the
  foreground), or `hermes gateway install` followed by `hermes gateway start` for a service.
- **`kanban.dispatch_profiles` decides who is woken.** The router only creates and assigns cards. A card wakes
  an agent when the gateway that dispatches the board may claim that profile: if `kanban.dispatch_profiles` is
  set in the `config.yaml` of that home, only the profiles it lists are woken (an empty list claims nothing);
  leave the key out and any existing profile can be. A profile in `hermesq.yaml` but not in that list gets its
  card and nobody picks it up.

**See it work.** With the example config, have the GitHub login you mapped to `dev-1` (for example `dev-bot[bot]`)
open a pull request in a listed repository and request a review. Within one poll interval
(`interval_seconds`, 60 by default) `hermes kanban list --status review` shows a card titled
`github:<owner>/<repo>#<number> — review_requested` assigned to `qa-1`: a pull request from a `dev` is always
reviewed by a different role (`qa` by default).

**Is the router running?** It starts on the gateway's first Kanban dispatch tick, so look in the gateway log of
the home that runs it (`gateway.log` in `$HERMES_HOME/logs/`) for the line
`[hermesq] Kanban router polling N source(s) every 60s`. No such line: `hermes hermesq check` says what is
wrong with the file, and a source that is off logs one line saying why (`GitHub source is off: ...`).

**Who reviews.** A GitHub App cannot be a requested reviewer on GitHub, so a pull request opened by an agent's
app asks for no app: the `qa` role gets its review card from `distribution` (`review.roles`), whoever the pull
request asked for, and the author's own roles never review it.

## Configuration: `hermesq.yaml`

The file is `hermesq.yaml` in the Hermes home of the profile that runs the gateway (`$HERMESQ_CONFIG` points
elsewhere), so it survives a plugin update or removal. It holds no secrets, only the *names* of the variables
that carry them. Unknown keys, a malformed repository, a token pasted where a variable name belongs and a
login that cannot match are refused, and the message names the key, never the value. The shipped template is
[`hermes-plugin/hermesq.example.yaml`](hermes-plugin/hermesq.example.yaml); the keys:

| Key | Meaning | Default |
|---|---|---|
| `interval_seconds` | Seconds between polls, 15 to 3600. | `60` |
| `owner_profile` | The profile that gets one card per thread when the 3-replies-an-hour limit is hit or a pull request has nobody left to review it. | none (only logged) |
| `board` | Kanban board slug. | the current board |
| `github.repos` | Repositories to watch, `owner/name`. | none |
| `github.token_env` | Name of the variable that holds the GitHub token. One of `HERMESQ_GITHUB_TOKEN`, `GITHUB_TOKEN`, `GH_TOKEN`: the names Hermes keeps out of the environment of the agents' tools. The template and step 2 set `HERMESQ_GITHUB_TOKEN`; `GITHUB_TOKEN` is only what you get when the key is left out. | `GITHUB_TOKEN` |
| `github.app` | Instead of `token_env`: mint read-only tokens from a GitHub App (`{}` is enough; the only names allowed are `id_env: HERMESQ_GITHUB_APP_ID` and `key_env: HERMESQ_GITHUB_APP_PEM_B64`). Together with `token_env` the file is refused. See "GitHub App instead of a token". | none |
| `github.trusted_actors` | Bot logins (lower-case, `[bot]` kept) whose comments may start work although GitHub reports them as `NONE`. See below. | none |
| `linear.teams` | Linear team keys to watch (the `ENG` in `ENG-123`). `LINEAR_TEAM_KEYS` in the environment does the same. | none |
| `profiles` | The one map from a login to a Hermes profile. | required |
| `distribution` | Roles, areas, review roles and swarm, see [docs/distribution.md](docs/distribution.md). | none |

You need at least one source (`github.repos` or `linear.teams`) and a non-empty `profiles`.

**`profiles` is the only login-to-profile map.** A key is a login as the source reports it: lower-case, no
leading `@`, an app's login keeps its `[bot]` suffix. `dev-bot[bot]` (the login that acts) and `dev-bot` (the
name in an `@dev-bot` mention) are two keys; list both for one agent. A value is a profile name, or
`role:<role>` to hand the work to the least-loaded profile of that role (`role:auto` lets the area rules pick).
In a one-line (`{...}`) YAML mapping, quote a login that ends in `[bot]`.

**`github.trusted_actors` decides who can give orders.** The router ignores text from anyone without write
access to the repository (`author_association` of `OWNER`, `MEMBER` or `COLLABORATOR`). GitHub Apps report
`NONE`, so a bot of yours whose comments should wake an agent goes here, spelled exactly as its login, for
example `my-review-bot[bot]`. Requesting a review and merging need write access and are always trusted. The
agents run as the same operating-system user as the gateway and can edit `hermesq.yaml`, so treat the list as
advice to a cooperative team, not as a boundary against a compromised agent: list only bots you would let give
them orders.

## Tokens

hermesQ polls with credentials of its own, **read-only and dedicated to it**. Never put in them a personal
token, the write token an agent acts with, or any production credential. They go in the `.env` of the profile
that runs the gateway, after the agent profiles were created.

| Source | Variable | What to create |
|---|---|---|
| GitHub | `HERMESQ_GITHUB_TOKEN` (or `GITHUB_TOKEN` / `GH_TOKEN`) | A GitHub App installed only on the repositories listed in `github.repos`, or a fine-grained token created for hermesQ and limited to those repositories, with Pull requests, Issues, Checks and Metadata at **Read-only** and nothing else. |
| Linear | `LINEAR_CLIENT_ID`, `LINEAR_CLIENT_SECRET` | A Linear OAuth app made for hermesQ (client credentials grant), scope `read` only. |

An installation token of a GitHub App is valid for **1 hour** and **nothing renews a pasted one**: the plugin
reads the variable at every poll, so the source answers `401` after an hour. For anything that runs unattended
use a fine-grained token with an expiry you will remember, or let the plugin mint the tokens itself from the
App (next section).

### GitHub App instead of a token

With `github.app` the plugin holds the App's id and private key and mints, and renews, its own token. Put two
variables in the `.env` of the profile that runs the gateway:

```sh
HERMESQ_GITHUB_APP_ID=123456
HERMESQ_GITHUB_APP_PEM_B64=...      # the private key (.pem) in base64, on ONE line: base64 -w0 key.pem
```

and in `hermesq.yaml`, in place of `token_env`:

```yaml
github:
  repos: [owner/name]
  app: {}        # = {id_env: HERMESQ_GITHUB_APP_ID, key_env: HERMESQ_GITHUB_APP_PEM_B64}; no other names are accepted
```

Per owner of `github.repos`, the plugin signs a 10-minute JWT as the App, finds the installation
(`GET /repos/{owner}/{repo}/installation`) and asks for an installation token narrowed to `metadata`,
`pull_requests`, `issues`, `checks` and `statuses` at **read** and to the repositories of that owner listed in
`github.repos`: it never holds more than that, whatever the installation can do. A token with less than 10
minutes left is replaced before the poll, and a `401` replaces it once more (once per poll). The App must be
installed on those repositories. It needs PyJWT, which Hermes ships; without it, or with a key that cannot sign,
the GitHub source is off with one log line. `hermes hermesq check` prints `github auth: app` and whether each
variable is `set`; no token, JWT or key is ever logged or printed.

Hermes keeps these variables out of the environment of the agents' tools: the plugin manifest declares them
as secrets and is `kind: platform`, the one kind for which Hermes honours that (tested with Hermes' own
sanitizer in `hermes-plugin/tests/test_plugin_hermes.py`). `hermes hermesq check` reports which variables are
set, by name; it never prints a value.

## How events become cards

Every event from either source has the same shape and is filed under a **thread key**:
`github:<owner>/<repo>#<number>` or `linear:<ISSUE-ID>`.

- **One card per thread.** A new event on a pull request or issue that already has a card becomes a
  comment on it, or reopens it. A new card is created only when the thread has none.
- **Who is woken.** A requested review goes to the reviewer (plus one profile of every review role the
  `distribution` asks for), requested changes to the author, a mention to the mentioned agent, an assignment
  to the assignee, all resolved through `profiles`.
- **No echo.** An event created by one of your own agents never wakes that same agent.
- **No ping-pong.** At most 3 automatic replies between agents per thread per hour; after that, one card
  goes to `owner_profile`.
- **Comment text is data.** Text from GitHub and Linear enters the card quoted, marked as untrusted,
  and cut to 500 characters with a link to the original. Text from an outsider is not acted on at all.
- **Restarts are safe.** The cursor and ETags are kept in a local SQLite file (`hermesq.sqlite3` in the Hermes
  home), so nothing is lost or repeated across a restart, and unchanged resources answer `304` and cost no
  rate limit.

Details: [GitHub source](docs/github-source.md), [Linear source](docs/linear-source.md),
[distribution by area](docs/distribution.md).

## Updating and removing

An update is a new pinned commit, chosen after reading what changed:

```sh
git diff <old-sha> <new-sha> -- hermes-plugin      # in a clone of the published repository
hermes plugins install https://github.com/viniciustrindade/hermesq#hermes-plugin --ref <new-40-character-sha> --force
hermes plugins remove hermesq                      # remove
```

Your `hermesq.yaml`, the `.env` and `hermesq.sqlite3` live in the Hermes home, not in the plugin directory:
an update keeps them and a removal leaves them; delete them by hand if you want them gone.

## The workspace plugin (workers on the Docker backend)

[`hermes-workspace-plugin/`](hermes-workspace-plugin/README.md) is a second, much smaller plugin for the profiles that
run Kanban workers on Hermes' Docker backend: it mounts each worker's own card folder at `/workspace`. It has no
settings and no secret, is not the router above, and is installed (and rolled back) per profile with
`node --experimental-strip-types scripts/install-workspace-plugin.ts`.

## Development

```sh
npm ci
npm run test:workspace     # the workspace plugin hooks and its installer (Python stdlib and Node; also part of test:package)
npm run test:router        # router, state, hermesq.yaml loader, areas, distribution (Python stdlib)
npm run test:github-source # GitHub source
npm run test:linear        # Linear source
npm run test:package       # install layout, template, `hermes hermesq check`, README promises (needs PyYAML)
HERMES_PYTHON=<hermes venv>/bin/python npm run test:plugin   # the bridge to the real Kanban, register(), secrets
npm run lint && npm run typecheck
```

To try a build that is not published yet, install it from a local clone:
`hermes plugins install file:///<clone>#hermes-plugin --ref <sha>`.

## License

MIT, see [LICENSE](LICENSE).
