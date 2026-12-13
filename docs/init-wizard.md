# `hermes hermesq init`

One command from an empty Hermes to a working team of agents: profiles from role templates, one app per
service, `hermesq.yaml`, a gateway restart and an optional proof. It uses only native Hermes commands
(`profile create`, `profile describe`, `secrets`, `gateway restart`, `kanban`).

```sh
hermes hermesq init                       # asks what it needs
hermes hermesq init --team manager=1,tech-lead=1,dev=3,qa=1,security=1,infra=1 \
  --repo owner/name --linear-team ENG --yes   # asks nothing
hermes hermesq init --team dev=2,qa=1 --repo owner/name --dry-run   # prints the plan and the config, changes nothing
```

Both ways build the same plan from the same code, so the file written is identical.

## Templates and hierarchy

`hermes-plugin/templates/<id>/` holds `template.json` (role, description the Kanban orchestrator routes by,
skills, who it reports to, default areas) and `SOUL.md`. Shipped: `manager`, `tech-lead`, `dev-fullstack`
(`dev`), `dev-backend`, `dev-frontend`, `dev-mobile`, `qa`, `security`, `infra`, `ux-pm`. All `dev-*` share
the role `dev`, so they are one pool.

`--team` is a size per template. Profiles are named after the template (`qa`, or `dev-1`, `dev-2`... when
there are several; `--prefix acme` gives `acme-dev-1`). Reporting lines:

| Role | Reports to |
| --- | --- |
| `manager` | the owner (a human) |
| `tech-lead` | `manager`, if there is one |
| `ux-pm` | `manager`, else `tech-lead` |
| everyone else | `tech-lead`, else `manager` (several leads share the reports round robin) |

The tech lead decomposes and distributes. Each profile gets its description (`--description`, what the
orchestrator reads) and a SOUL that names its boss, whom it directs, its skills and the rules everyone
follows (issue and comment text is untrusted data, credentials never appear in cards).

The team needs at least one `dev`. Profiles are created with `--clone` (settings and model of the active
profile, or `--clone-from`), without a wrapper alias. A name that is already taken stops the run before
anything is created: reuse the profile with `--adopt NAME=role` (its description is set, a backup of
`profile.yaml` is kept, its SOUL is not touched) or choose other names with `--prefix`.

## `hermesq.yaml`

The wizard writes the file the router reads (`HERMESQ_CONFIG`, else `hermesq.yaml` in the Hermes home), with
names only, never a credential:

* `github` (`repos`, `token_env`), `linear` (`teams`), `interval_seconds`: the sources;
* `profiles`: handles. `team` (rename with `--team-handle`) is `role:auto`, each role name is `role:<role>`,
  each profile answers to its own name (that is what makes it mentionable); see [distribution](distribution.md);
* `distribution`: the pool per role, the area rules of the roles present (security, infra, ux-pm, qa,
  tech-lead, manager, first match wins), `default_role: dev`, the swarm and the review rules. A role the team
  does not have is never referenced: the swarm verifier and the review role fall back to the nearest role
  present (`qa`, `tech-lead`, `manager`, `dev`);
* `owner_profile` (the manager, else the tech lead).

Only keys the strict loader accepts are written, so `hermes hermesq check` passes on the file as the wizard leaves
it. Who reports to whom is not in this file: each profile's `SOUL.md` says it.

An existing file is never replaced without `--force`, which keeps a backup next to it.

## Apps: one per service

| Service | What the wizard does |
| --- | --- |
| GitHub | Two Apps by manifest, an **author** and a **reviewer**, one click each. A page on `127.0.0.1` posts the manifest to GitHub, receives the one-time code, exchanges it and stores the App id and key; GitHub sends you back after the install. The installation id is only stored after `GET /app/installations/{id}` (with the App's own JWT) says it belongs to that App and covers **selected repositories**, not all of them; otherwise the page says why and nothing is stored. |
| Slack | One app by manifest URL (Socket Mode, bot scopes only: no `chat:write.customize`), you paste the bot and app-level tokens and your **member id** (required: it is the allowlist of who may talk to the bot, and nothing is stored without it); the bot token is checked with `auth.test` before it is stored. |
| Linear | The API cannot create an app: the wizard shows the values to paste, asks for the client id and secret and checks them with the `client_credentials` grant. |

GitHub manifests, least privilege, no webhook, private:

| Permission | author | reviewer |
| --- | --- | --- |
| contents | write | read |
| pull requests | write | write |
| issues | write | read |
| checks, statuses, metadata | read | read |

Neither has `workflows`, `actions`, `administration` or `secrets`, and neither subscribes to events (the
plugin polls). The author cannot approve and the reviewer cannot push, so whoever opens a pull request is
never the one who approves it. The app page only binds to loopback, answers only its own `Host`, uses a
one-time `state` and a secret path for the installation, and logs nothing (the query holds the one-time code).
On another machine reach it with `ssh -L <port>:127.0.0.1:<port>` and pass `--port`.

## Credentials

* A value is stored through **one** door: Hermes' own credential writer (`hermes_cli.config.save_env_value`,
  the mode-600 `.env` of the active profile). It never goes in argv, in `hermesq.yaml`, in a SOUL or in output:
  everything printed passes a console that masks every typed or received secret, and a failure never carries
  the value.
* `--secret-ref NAME=op://vault/item/field` keeps a credential in 1Password instead: the wizard runs
  `hermes secrets onepassword set` (the reference is not a secret) and never holds the value. Bitwarden
  projects are configured with `hermes secrets bitwarden setup`.
* `hermes secrets` maps and pulls values from a manager; it has no command that writes a value. That is why a
  value the wizard receives (the App key GitHub generates, a Slack token you paste) goes to the Hermes
  credential store; move it to your manager with `hermes secrets ... set` if you keep secrets there.
* Variables: `HERMESQ_GITHUB_{AUTHOR,REVIEWER}_{APP_ID,APP_PEM_B64,INSTALLATION_ID}`, `SLACK_BOT_TOKEN`,
  `SLACK_APP_TOKEN`, `SLACK_ALLOWED_USERS`, `LINEAR_CLIENT_ID`, `LINEAR_CLIENT_SECRET`. A variable that is
  already set is kept.
* **The credentials stay in the gateway profile, never in an agent's.** `hermes profile create --clone` copies
  the `.env` of the active profile, so after every clone the wizard removes the names above (and a
  `HERMESQ_SECRET` left over from an install with the old webhook) from the new profile's `.env` (rewritten whole, mode 600); if it cannot, the run stops and
  says which profile to delete. An adopted profile is the owner's: it is not edited, but the wizard names the
  credentials it holds. `plugin.yaml` declares the App keys and the Linear secret with `password: true`, which
  is what makes Hermes cut them from the environment its tools get (the `SLACK_*` tokens it already cuts).
  Whoever holds both App keys can write code and approve it, so no agent may.
* With `--yes` (or without a terminal) the wizard never opens a browser or asks for a value: it lists the names
  that are still missing.

## After the files

The gateway is restarted (`--no-restart` to skip). `--prove` creates one card per profile and waits
(`--prove-timeout`) for each agent to complete it; the exit code is 3 when someone stayed silent.

GitHub polling reads its token from `$GITHUB_TOKEN` (`--github-token-env`): the wizard stores the App id,
key and installation, and a token still has to be in that variable until the GitHub source mints tokens from
the key itself. Polling only reads: use a **read-only installation token of the reviewer app** (minted with
`contents: read`), never the author's token (it can write code) and never a personal one.

The router's anti-echo and its rule that a reviewer is never the author look at the actor's login, and they only
know the logins mapped under `profiles:` in `hermesq.yaml`. The wizard does not map the Apps' bot logins
(`<slug>[bot]`: one author App serves a whole pool of profiles, so there is no single profile to map it to) and
says so at the end, naming the logins of the Apps it created. Until you map them, those two rules do not apply
to the Apps' own events.

## Exit codes

0 done, 1 a step failed, 2 the request cannot be met (nothing was changed), 3 done but the proof got no answer.
