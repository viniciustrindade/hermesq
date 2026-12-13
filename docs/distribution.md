# Distribution by area

hermesQ can place the work it routes by *area of expertise* instead of by name, so the
whole team works in parallel and nobody sits idle while another agent is buried. It is
optional: without a `distribution:` section in `hermesq.yaml` the router behaves as before.

## The idea

* A **role** (`dev`, `qa`, `security`, `infra`, `tech-lead`...) is a **pool** of Hermes profiles.
* An **area rule** maps a label, a repository path or a keyword to a role. The first match wins.
* Work goes to the pool's **least-loaded** profile (cards `running` + `ready`), never above
  `max_per_profile`. A full pool makes the work **wait** (it never falls to another role) and
  starts as soon as a profile of that role frees a slot.
* **Big** work (label `swarm`, or an estimate at or above `min_estimate`) becomes a native
  `hermes kanban swarm`: workers from the pool, a verifier from `qa`, a synthesizer from
  `tech-lead`.
* Work no area claims (and no `default_role`) goes to the **triage** column, where the native
  `specify`/`decompose` sweep takes it.
* A pull request is always **reviewed by another role** (`qa` by default), plus the
  `sensitive` role when the diff touches auth, secrets or infra. The author's own roles never
  review it, and the author is never its own reviewer. When the source does not know the files
  of a pull request, it counts as sensitive (fails closed). An author that is a role handle or a
  profile outside every pool is not a known person: it is no assignee and no implementer (its
  role handle still excludes that role from review). When every review role is the author's
  own, nobody can review it: the event goes to the owner card (`owner_profile`), never to silence.

## Configuration

```yaml
profiles:                       # login -> profile, as before; a value can also be a role handle
  team-bot: "role:auto"         # work for this handle is classified by the area rules
  dev-pool: "role:dev"          # work for this handle always goes to the dev pool

distribution:
  max_per_profile: 2            # cards running+ready per profile (default 2)
  roles:
    dev: [dev-1, dev-2, dev-3]
    qa: [qa-1]
    security: [sec-1]
    infra: [ops-1]
    tech-lead: [lead-1]
  areas:                        # first match wins; labels, paths and keywords are alternatives
    - {role: security, labels: [security], keywords: [CVE]}
    - {role: infra, paths: ["deploy/", "Dockerfile"]}
  default_role: dev             # empty: unclaimed work goes to triage
  swarm: {label: swarm, min_estimate: L, workers: 3, verifier: qa, synthesizer: tech-lead}
  review:
    roles: [qa]
    sensitive: {role: security, paths: ["auth/", "secrets/", "deploy/"], keywords: [password]}
```

`role:auto` and `role:<role>` are the only entry points to the distribution: a handle that maps
to a plain profile is an explicit request and is never rebalanced. `hermesq.yaml` holds profile
and role names only; no agent is named in the code.

## What a source provides

The router reads three optional hints from each `Event`: `labels`, `paths` (the files a pull
request touches) and `estimate` (a t-shirt size: `XS`, `S`, `M`, `L`, `XL`, `XXL`). A source that
does not know them leaves them empty; work then falls to `default_role`.

## Safety notes

* Keywords match the text of the thread, which is **untrusted**. They can steer work between
  pools or add a review; nothing in the text can remove a reviewer, pick a profile or start a
  swarm (that takes a label or an estimate).
* Parked work is bounded (100 threads); beyond that new work is dropped with a warning.
* Review requests of a thread are idempotent per role: replays never duplicate the extra card.
