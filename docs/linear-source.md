# Linear source

The plugin reads Linear by polling its API with the agent's own OAuth app. There is no webhook, no Worker
route and no extra secret: the app credentials the profile already holds are enough.

## Turn it on

Set these in the profile's environment:

| Variable | Meaning |
| --- | --- |
| `LINEAR_CLIENT_ID`, `LINEAR_CLIENT_SECRET` | The agent's Linear OAuth app (`client_credentials`, scope `read`). The secret is declared `password: true` in `plugin.yaml`, so Hermes keeps it out of terminal output. |
| `LINEAR_TEAM_KEYS` | Comma-separated team keys to watch, for example `ABC,XYZ`. `linear.teams` in `hermesq.yaml` (a list, for example `[ABC, XYZ]`) does the same and wins when both are set. |

Without all three the source stays off and logs one line. A key that is not a team key is ignored with a warning.
The router passes the list of mention handles it knows (the keys of the handle → profile map in `hermesq.yaml`).

## What it produces

`LinearSource` implements `events.Source`: `poll(cursor) -> (events, cursor)`, oldest first. Each event is an
`events.Event`:

```
Event(source="linear", id=<comment or history entry id>, thread_key="linear:<ISSUE-ID>", kind, actor, mentions, reviewers, url, excerpt, trusted)
```

| `kind` | When | `mentions` |
| --- | --- | --- |
| `comment` | A comment was created on an issue of a watched team. | none |
| `mention` | A created comment names a known handle, as `@handle` or as a Linear profile link. | the handles named |
| `assigned` | The issue history shows a new assignee or delegate. | the new assignee or delegate |
| `closed` | The issue history shows a move to a completed or canceled state. | none |

`actor` and every handle are lower-case Linear display names; a change made by automation (no user) has the actor
`linear`. `excerpt` is the comment body cut to 500 characters
(empty for `assigned` and `closed`); it is untrusted text, so the router must present it as data, never as instruction.
`reviewers` is always empty for Linear.

## Who is trusted

`trusted` is set on every event: `True` only when Linear names a workspace user who is active and not a guest. The
queries ask for `user { guest active app }`, `externalUser` and `botActor` (and `actor { guest active app }` for
history). A comment with no `user` (an integration or an outside user), an automated history change, a guest, a
deactivated user, or a user whose flags Linear did not state are `trusted=False`: the router ignores them, so an
`@agent` written by anyone outside the workspace opens no card. `Event.trusted` itself defaults to `False`.

## State and delivery guarantees

The cursor is an opaque JSON string that the router stores and hands back: per team a start floor, a cursor time and
the ids already returned in the overlap window. A team added to `LINEAR_TEAM_KEYS` later starts at "now".
`poll` runs blocking HTTP calls, so the router calls it from a worker thread.

- The first poll only plants the cursor at "now" (the history is not replayed).
- Every poll asks for what changed since `cursor - 2 minutes`; ids already returned are skipped, so the same
  comment or history entry yields one event, also after a restart.
- A failed poll leaves the cursor where it was, so nothing is lost. `SourceError` is retryable and carries
  `retry_after` for a 429; `LinearAuthError` means the credentials were refused and polling cannot help.
- A team that fails does not block the others: their events are returned and the failing team is retried next cycle.

## Limits

- The HTTP client does not follow redirects (the bearer token would travel with them), and each query reads at most
  `MAX_PAGES` (10) pages of 50 per cycle; beyond that it stops with a warning.
- `actor` is the display name collapsed to one line, so a name with line breaks cannot forge lines in a card head.

- No Agent Session events, no deletions, and no `assigned` for changes older than the history window (25 entries
  per issue per window).
- Issue descriptions are not scanned for mentions; only comments are.
- An event that becomes visible more than 2 minutes after its timestamp is missed.
- Cost: per team and cycle, one comments query and one issues query (50 nodes per page). Linear rate limits are
  per app; a 429 backs off through `retry_after`.
