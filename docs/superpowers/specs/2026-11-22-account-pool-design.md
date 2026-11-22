# Account pool and donor app ("upcycle")

Status: design, awaiting the owner's approval. Nothing is built.

## Intent

A Lavalink node plays YouTube better signed in: age-gated videos load, and
searches an anonymous client gets nothing for return results. Today a node
holds one refresh token, obtained by an operator through the Tokens page.
Google terminates such accounts, so the single account is both precious and
fragile.

The idea: let people hand over a Google account they no longer want. The
pitch is "upcycle your old or throwaway Google account into music". The
process is destructive and the product says so in no uncertain terms. The
donated accounts form a pool, and nodes draw from it. An account becomes a
consumable with a supply behind it, not a thing to protect.

This is entirely upstream of any bot. It has nothing to do with CrackTunes.

## What the owner decided

- A donor signs in to a web app, attaches an account, and sees statistics on
  how that account has been used and warning flags for how endangered it is.
- A donor can de-authorise at any time. No other promise or guarantee is made.
- The app login is **Discord**. Going from a login to anonymous later is
  mostly removing things; the other direction is more work.
- **Approach C** (below): the pool is its own service and nodes lease from it.
- It lives in `lavalink-ops` for now and will probably be split into its own
  repository later.
- Scope is the pool and the donor app. Done means a lavalink-ops node running
  on donated accounts, proven with the admin panel's own track tester.

## Goals

1. A donor can attach a throwaway Google account in a few minutes without
   operator help, having been told plainly what will happen to it.
2. A node with the pool configured always holds a live account while the pool
   has one, with no operator action and no Lavalink restart.
3. No account is in use on two nodes at once.
4. A donor can see what their account has done and can remove it, and removal
   really ends our access.
5. The admin panel stays private. Nothing in this work exposes it.

## Non-goals

- A public Lavalink endpoint for donors, or any reward for donating. Deferred
  until there is a pool to reward from. The design must leave room for it.
- Any CrackTunes change, including playing through Lavalink (cracktunes#398).
- Feeding yt-dlp. It takes cookies, not this kind of token.
- Discord DMs to donors. The stats page is the only notice in this version.
- The Discord `guilds` scope. It is only needed for a per-server reward.
- Anonymous donation. Not built, but see "Room to remove the login".
- The two-node split itself. This design must fit it (the pool client belongs
  to whichever node has OAuth on, the streamer) but does not implement it.

## Anti-goals

These make the work a failure even if everything functions:

- A donor who came away believing their account is safe.
- A refresh token visible in any log, page, API response to a donor, or error
  message, or stored unencrypted.
- A de-authorise that removes the account from our pool but leaves our token
  valid at Google.
- The admin panel, the Lavalink password or the Docker proxy reachable from
  the public app.

## Constraints and facts

Checked against youtube-source 1.18.2 (the pinned plugin) on 2026-11-22:

- **The device flow needs no Lavalink.** `YoutubeOauth2Handler` POSTs JSON to
  `https://www.youtube.com/o/oauth2/device/code` with `client_id`, `scope`,
  a random `device_id` and `device_model: "ytlr::"`, then polls
  `https://www.youtube.com/o/oauth2/token` with `client_id`, `client_secret`,
  the device `code` and `grant_type: "http://oauth.net/grant_type/device/1.0"`,
  honouring `authorization_pending`, `slow_down`, `expired_token` and
  `access_denied`. The client ID and secret are constants in the plugin. A
  token is only usable by the plugin if it was issued to that client, so the
  pool must use the same constants. A "Sign in with Google" button cannot
  produce one.
- **The grant is YouTube-wide, not Google-wide.** Scopes are
  `http://gdata.youtube.com https://www.googleapis.com/auth/youtube`: full
  management of the YouTube account, nothing of Gmail or Drive.
- **A token can be swapped into a running node.** `POST /youtube` with
  `{"refreshToken": "<token>", "skipInitialization": true}` calls
  `useOauth2`, which refreshes at once. The value `"x"` leaves OAuth alone,
  which is how the panel's PoToken refresh already uses this route.
- **A token can be checked without a node.** Refreshing is one POST to the
  token URL with `grant_type: "refresh_token"`. The pool can do this itself.
- **One node holds one account.** The pool is a queue of spares used in
  turn. It adds capacity only as nodes are added.
- **The plugin logs tokens** at DEBUG, and at INFO when its own device flow
  succeeds. In pool mode the plugin never runs the device flow, and the
  handler's log level must stay at INFO or above.
- **The admin panel is loopback-only by design** and holds the Lavalink
  password and the right to restart containers.
- This use breaks YouTube's terms and borrows client credentials that belong
  to YouTube's TV app. Soliciting accounts in public raises the operator's
  exposure over privately using their own. The owner accepts this; the donor
  page must not understate it.

## Approaches

**A. Grow the admin panel.** Add the pool and the donor pages to the existing
FastAPI app and expose it. Least code. Rejected: it puts the most privileged
process in the stack in front of strangers.

**B. A public donor app beside the panel, sharing a database on the node.**
Simple, and the donor app never sees the Lavalink password. Rejected: the
pool lives on one node, so a second node or the split means moving it, and a
public web app shares a machine with the streamer.

**C. The pool is its own service and nodes lease from it. Chosen.** One public
service holds the donor app and the pool. Each node's admin panel asks it for
an account, pushes the token into its own Lavalink, and reports back. "One
account, one node" becomes a rule the pool enforces. Any number of nodes can
draw from it. The Lavalink password never leaves the node. The cost is a small
authenticated API and tokens crossing the network.

```
donor ──Discord login──▶ pool service ◀──lease / heartbeat── admin panel ──POST /youtube──▶ Lavalink
        device code       (accounts,                          (each node,
                           leases, stats)                      loopback only)
```

## Design

### Layout

A new top-level directory `pool/`, a sibling of `admin/`, with its own
`pyproject.toml`, Dockerfile, tests and README section. It imports nothing
from `admin/`, and `admin/` imports nothing from it: the only contract between
them is the HTTP API below. That is what keeps a later split into its own
repository a matter of moving a directory.

Stack (the builder's inherited defaults, chosen to match `admin/`): Python
3.12, FastAPI, Jinja2 with htmx, httpx, pytest. Storage is SQLite in a
bind-mounted data directory.

### Accounts and their states

An account belongs to one owner (a Discord user ID stored as an opaque
string) and has a donor-chosen label. Its refresh token is stored encrypted.

```
attaching ──▶ idle ◀──▶ leased
                │  ▲       │
                ▼  │       ▼
             resting     retired          (any state) ──▶ removed
```

- **attaching**: a device code has been issued and is being polled.
- **idle**: healthy and available.
- **leased**: held by exactly one node.
- **resting**: withheld for a while after failures, then idle again.
- **retired**: Google refused the token. Terminal. The donor sees why.
- **removed**: the donor de-authorised. The token is revoked and deleted.

### Donor app

1. **Landing page**, signed out. The pitch and, above the fold, the warning:
   the account will be used to play YouTube for other people's bots, this
   breaks YouTube's rules, Google may suspend or terminate the account and
   everything in it, and we promise nothing except that you can withdraw.
2. **Discord login**, scope `identify` only.
3. **Attach an account.** The donor must tick each statement separately
   before the button enables: it is a throwaway; they understand it may be
   terminated; they understand the grant is full control of that account's
   YouTube side. The app then starts the device flow, shows the code and the
   verification URL, and polls. On success the account goes to idle.
4. **My accounts.** For each: label, state, attached date, total time in
   service, number of times leased, playing-minutes served, last successful
   check, and the failures observed with times. A flag summarises it:
   - green: last check passed and no failure in 7 days;
   - amber: a failure in the last 7 days, or resting;
   - red: retired.
   The page says these flags report only what we have observed. Google gives
   no advance warning.
5. **Remove.** One confirmation. See "De-authorise".

No page, response or log line ever contains a token or any part of one.

### Lease API (pool ↔ node)

Each node has a bearer token issued by the pool operator from a CLI in
`pool/`. The pool stores only a hash. All routes are under `/api/node`.

**The lease API is not public (design call).** The pool listens on two ports:
one for the donor pages, one for the lease API. Only the donor port goes
behind the public proxy. A node reaches the lease port over loopback when it
shares a host with the pool, and over a private link (a tunnel or a private
network) when it does not. So a stolen node token is useless from the
internet. "Done" and the first proof are the pool and one node on one host.
Opening the lease API to nodes run by other people belongs with the deferred
reward work and would need its own design.

- `POST /lease` → an account for this node: `{lease_id, refresh_token,
  heartbeat_seconds, rotate_at}`, or `204` if the pool has none. Selection is
  least recently used among idle accounts. If the node already holds a lease,
  that lease is ended first.
- `POST /lease/{id}/heartbeat` with `{playing_minutes, failures: [{kind,
  at}], refresh_token?}` → `{action: "keep" | "release"}`. `refresh_token`
  is sent only if the plugin was issued a new one, and replaces the pool's
  copy. The builder may extend this contract where a finding requires it, as
  long as `pool/` and `admin/` still share nothing but HTTP. The pool answers `release` when
  the donor removed the account or `rotate_at` has passed.
- `POST /lease/{id}/release` with `{reason: "rotated" | "failed" |
  "shutdown", kind?}`.

A lease with no heartbeat for three intervals expires on its own, and the
account rests briefly before becoming idle, so a crashed node cannot strand
an account or leave it apparently in use.

### Rotation and health

- **Accounts take turns (design call, shown to the owner, who did not
  object).** A lease lasts a configurable period (default 6 hours), then the
  node is told to release and takes the next account. With one account in the
  pool it simply gets the same one back. Rotation is wanted for its own sake,
  to spread the traffic, not only as a lease timeout. Whether taking turns or
  holding one account until it fails is kinder to accounts is not known; the
  per-account statistics this design collects are what will answer it, and
  setting the period to zero must mean "hold until failure".
- **Idle accounts are checked** by the pool on a slow, jittered schedule
  (default every 12 hours) with a plain refresh. `invalid_grant` retires the
  account. A network error or 5xx changes nothing.
- **Failures a node reports** count as strikes. Three in 24 hours rest the
  account for 24 hours. A refresh refusal reported by a node retires it.
- The numbers above are defaults in settings, not decisions.

### Node side (the admin panel)

Pool mode is on when `POOL_URL` and `POOL_NODE_TOKEN` are set, off otherwise.
With it off, nothing about the panel changes.

**Pool mode replaces the manual token entirely (design call).** On start-up
in pool mode the panel makes sure `application.yml` has OAuth enabled, an
empty `refreshToken` and `skipInitialization: true`, so the plugin neither
loads an old operator token nor starts its own device flow at boot (which
would log a token). A token an operator attached by hand earlier is not used
as a fallback; the operator can donate that account to the pool instead.

- A `pool_client` service and a scheduler job: lease on start-up, push the
  token with `POST /youtube`, heartbeat, and on `release` take the next lease
  and push it **before** releasing the old one so the node is never signed
  out in between.
- **The leased token lives in memory only.** It is never written to
  `application.yml` or `state.json`. After a panel restart the panel leases
  again; after a Lavalink restart the panel pushes the token it holds again.
- **Usage** is sampled from `/v4/stats`: `playingPlayers` each heartbeat
  interval, reported as playing-minutes. Lavalink does not expose a count of
  tracks loaded, so the donor's statistic is playing-minutes, not tracks.
- **Failures** come from the log watcher, extended to recognise the plugin's
  OAuth refresh errors and YouTube's sign-in refusals.
- The Tokens page shows pool mode: connected or not, whether a lease is held,
  when it rotates. The manual "rotate OAuth" control is hidden in pool mode.
- **When the pool is empty** the node runs signed out and retries the lease
  on a backoff.

### De-authorise

In order, and the page reports honestly if a step fails:

1. Mark the account removed, so no new lease can take it and the holding
   node's next heartbeat is answered `release`.
2. Revoke the token at Google.
3. Delete the stored token and the label.

The usage counters are kept without the owner or label, so pool totals
survive. If revocation fails, the donor is told so and shown how to remove
the access themselves from their Google account's security page.

### Secrets

- Refresh tokens: encrypted at rest with a key from the environment
  (`POOL_TOKEN_KEY`), generated by `setup.sh`. Decrypted only to answer a
  lease, a health check or a revocation.
- Node bearer tokens: stored hashed.
- Sessions: a signed cookie, as the admin panel does it. State-changing
  routes are protected against cross-site requests.
- The Discord client ID and secret and the session key come from the
  environment.

### Deployment

A `pool` service in `docker-compose.yml`, off by default (a compose profile),
bound to loopback like everything else in the stack. Putting it on the
internet is done with a reverse proxy or tunnel in front, documented in the
README. The Terraform modules are not changed.

### Room to remove the login

Ownership is one opaque string per account and one function that answers
"who is making this request". Replacing Discord with a private manage link
per account would change that function and the login pages, and nothing in
the pool, the lease API or the node.

### Testing

pytest, in `pool/tests` and `admin/tests`. Google and Discord are faked at
the HTTP layer; no test reaches the network. The state machine, lease
exclusivity, lease expiry and the de-authorise order are the parts that must
be covered by tests that fail when the rule is broken.

## Left to the builder

- Whether Google returns anything identifying the account (a channel ID) for
  this client. If so, refuse attaching the same account twice. If not, the
  label is all there is and the risk is accepted: the same account attached
  twice would be two tokens that could sit on two nodes. The page then asks
  donors not to attach an account twice.
- How to sign a running node out cleanly when its last account goes. In
  1.18.2 `setRefreshToken("")` clears the token but does not reset the
  handler's `enabled` flag; a Lavalink restart is the fallback.
- Whether the plugin ever receives a new refresh token on refresh (the code
  allows for it). If it can, the node must report it so the pool's copy does
  not go stale.
- The exact log lines the watcher matches for failures.
- Schema, module boundaries, page design and wording beyond the warnings
  above.
- Rate limits on login and attach.

## Limits and what is stored (design calls)

- A donor may have at most 3 accounts that are not removed, and one device
  code pending at a time. Both are settings.
- Of the donor, the pool stores the Discord user ID and nothing else. The
  name shown in the page header comes from the login session. The donor page
  says in one line what is stored: that ID, the label, the encrypted token
  and the usage counters.

## The first proof

Before the pages are built, with one real throwaway account and a script:

1. Attach it through the pool's device flow, lease it to a local node, and
   load an age-gated video with the panel's track tester.
2. Revoke the token at Google and show that a refresh is then refused.

Both are gates. If the first fails the design is wrong.

## The first proof — RESULT (2026-11-22, run live on the dev host)

Run end to end against real Google with a real throwaway account.

- **Attach: PASS.** The device flow yielded a working refresh token (`post-attach refresh: ok`); the account was sealed and stored `idle`. `identify` returned no channel (the account has no YouTube channel) — the design allows this.
- **Lease + push: PASS.** The admin pool client leased the account and pushed the token into Lavalink (`POST /youtube` 204); `GET /youtube` then showed the refresh token present. Playback works with the account's auth applied.
- **Revoke: PASS.** `first_proof.py revoke` printed `REVOKED: refresh now refused` (refresh ok → revoke accepted → refresh refused), and the row was scrubbed to `state=removed`, no token, no owner/label. The donor promise holds.

### Bug the gate caught (fixed)

`poll()` assumed the device-flow token endpoint returns a 4xx while pending. Real Google returns **HTTP 200 with `{"error":"authorization_pending"}`**, so `poll()` failed on the first poll before the user authorized. Fixed to read the body's `error` regardless of status (matching the reference plugin), with a regression test. `refresh()` was correct (real Google returns 400 `invalid_grant`).

### Strategic finding — OAuth's marginal value is narrow here

With **bgutil-pot (PoToken) and yt-cipher already running**, the node plays most YouTube content — including normally age-restricted videos like Tyler, The Creator "Yonkers" — **without** OAuth. The donated-account token only adds value for content that still requires login even with a PoToken, which is a narrow and shifting set; a clean "fails without, works with" contrast could not be exhibited on currently-available content during the proof.

Separately, the original motivating theory — that explicit-title **search** returns nothing for unauthenticated clients — was **disproven**: `ytsearch:Show Me Your Genitals Jon Lajoie` returns 0 results *signed in* too, so that filtering is not auth-related. The owner should weigh this before the donor-facing app (tasks 7-9) is built.
 If no revocation
call works for this client's tokens, the one promise made to donors cannot be
kept, and the work stops and returns to the owner before any donor page is
built. In either case this document is revised first.
