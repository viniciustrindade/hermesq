# GitHub source

The plugin reads GitHub by polling the REST API with the token you already use for the agent. No webhook, no
workflow in your repos, no extra credential.

## Config (`hermesq.yaml`, section `github`)

```yaml
github:
  repos: [owner/name, owner/other]   # owner/name only; anything else is ignored with a warning
  token_env: HERMESQ_GITHUB_TOKEN     # NAME of the variable that holds the token (default GITHUB_TOKEN). The strict loader
                                      # accepts only HERMESQ_GITHUB_TOKEN, GITHUB_TOKEN or GH_TOKEN, the names Hermes keeps
                                      # out of the agents' tools, and refuses anything shaped like a token without printing it
  trusted_actors: [my-review-bot[bot]] # logins treated as trusted whatever their association (see "Who wrote it")
  # app: {}                            # INSTEAD of token_env: the plugin mints read-only tokens from a GitHub App
```

With `app` the token comes from `app_token.AppTokens` (README, "GitHub App instead of a token"): one token per owner,
asked once per poll, replaced when it has less than 10 minutes left and once more on a `401` (the poll then starts
again from the same cursor). An owner whose token cannot be minted fails only its repositories for that poll, with
one log line that names the repository and the HTTP status. `app` together with `token_env` is a config error.

The cadence is the router's (`interval_seconds`). The router builds the source with `from_config(get, handles, raw)`,
which hands this section to `from_env(get, github_section)`; it returns the source, or `None` with
one log line when no repo is valid or the variable is empty. The variable is read again at every poll, so a host
that rotates an installation token needs no restart.

Needed permissions, all read-only: Pull requests (also covers `pulls/N/files`), Checks, Metadata. The Issues
permission is only needed for comments on plain issues: the repo-wide `issues/events` feed requires it, so the
source reads the per-pull feed `issues/N/events` instead (checked against the real API: it accepts
`pull_requests=read`).

Use the narrowest token that works: an installation token of a read-only app, or one minted with reduced
`permissions` (`pull_requests`, `issues`, `checks`, `metadata`, all `read`). Do not reuse an app that can write
contents just to poll.

## What one poll reads, per repo

| Request | Event kinds |
|---|---|
| `issues/comments?since=` | `comment`, `mention` |
| `pulls/comments?since=` | `comment`, `mention` (line comments) |
| `pulls?state=all`, then per pull updated since the floor: `issues/N/events` | `review_requested`, `merged`, `closed` (a merge is not also reported as closed) |
| same pulls: `pulls/N/reviews` | `changes_requested`, `comment`, `mention` |
| `pulls?state=open` then `commits/SHA/check-runs` | `ci_failed` (`failure` or `timed_out`) |

`mention` replaces `comment` when the text has an `@login`. `thread_key` is `github:<owner>/<repo>#<n>`.
`Event.id` is `<owner>/<repo>:<ic|rc|rv|ev|cr>:<GitHub id>`, unique per source and stable between reads (the router
dedupes on it).
`assigned` is not produced here. Events of plain issues (no pull request) are limited to their comments.

## Who wrote it, and what it touches

Every event carries `trusted`, `paths` and `labels`.

* **`trusted`** is true when the text comes from someone with write-level standing: `author_association` is
  `OWNER`, `MEMBER` or `COLLABORATOR` (comments, line comments, reviews), or the login is in `trusted_actors`.
  Apps report `NONE`, so bots you rely on go in `trusted_actors` (compared case-insensitively). A missing
  association is not trusted. Requesting a review and merging take write access, so those events are trusted; an
  author closing their own pull, and `ci_failed` (the check output can quote the pull's head), follow the pull
  author's standing. The router ignores `trusted=false` events: no card, no hand-over, no reopen, no count, and the
  text never reaches a card. (`Event.trusted` defaults to true for sources whose authors are already vetted; this
  source always sets it.)
* **`paths`** are the files of the pull request (`pulls/N/files`, both names of a rename, at most 300) and
  **`labels`** its labels, for every event of a pull that has news. They exist so a sensitive-area rule can match
  on what the change touches, not only on its title. The files are read only when there is an event for the pull,
  without ETag (a 304 would carry no list). Plain issues have neither. If the files request fails, the repo is
  retried whole on the next poll.

## Behaviour

* **ETag/304.** Every first page is requested with `If-None-Match`. A 304 yields no event and costs no quota.
* **`since`.** The state keeps a floor that trails the clock by 2 minutes. An outage is recovered from the floor,
  paging up to 10 pages per endpoint per poll (the rest comes on the next poll); an item seen twice is emitted once.
  The first poll of a repo starts at "now" and does not replay history.
* **Rate limit.** A 403/429 that says the quota is gone, or a `Retry-After`, stops the poll. With nothing read yet it
  raises `SourceError(retry_after=wait)` (capped at one hour) and the cursor stays as it was; if an earlier repo
  already produced events they are returned first and the limited repo is retried next poll. Nothing is lost.
* **Failures.** A repo that errors keeps its state and is retried from the same floor; the others still run.
  HTTP 401 raises `GitHubAuthError` (the message never contains the token).
* **Token scope.** The token is sent only to `https://api.github.com/`: a `Link: rel="next"` pointing anywhere
  else fails the repo, and the default transport refuses redirects (a 3xx is an error), so `Authorization` is
  never replayed to another origin.
* **Untrusted text.** `excerpt` is the first 500 characters of the body, unchanged. Treat it as data.

## Cursor

`poll(cursor)` takes and returns an opaque JSON string: per repo `floor`, `seen` (ids since the floor), `etags`,
`behind`. `None` (or a cursor this module did not write) starts every repo at "now". The router keeps it in SQLite.
