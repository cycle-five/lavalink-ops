# Account Pool and Donor App Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A public `pool` service where donors attach throwaway Google accounts, and a pool client in the admin panel that keeps a Lavalink node signed in with an account leased from it.

**Architecture:** `pool/` is a new FastAPI service with two listeners in one process: donor pages (Discord login, device flow, statistics, removal) and a private lease API for nodes. Accounts, leases and failures live in SQLite; refresh tokens are encrypted at rest. `admin/` gains a `pool_client` that leases an account, pushes it into Lavalink with `POST /youtube`, heartbeats, and rotates. The two share nothing but HTTP.

**Tech Stack:** Python 3.12, FastAPI, Jinja2 + htmx, httpx, stdlib `sqlite3`, `cryptography` (Fernet), APScheduler, pydantic-settings, pytest + pytest-asyncio.

**Spec:** `docs/superpowers/specs/2026-11-22-account-pool-design.md`. Read it first; this plan argues from it.

## Global Constraints

- `pool/` imports nothing from `admin/`; `admin/` imports nothing from `pool/`.
- A refresh token, or any part of one, never appears in a log line, an exception message, a template, a donor-facing response or `repr()`. Wrap tokens in a type whose `__repr__` is `"<token>"` wherever they are passed around.
- No test reaches the network. Google, Discord, Lavalink and the pool are faked with `httpx.MockTransport` (or `monkeypatch` on the service function, as `admin/tests` does).
- All times are integer Unix seconds. Every function that needs the time takes `now: int`; nothing in `pool/app` calls `time.time()` except `clock.now()` in `pool/app/clock.py`, which tests replace.
- Plugin constants, copied from youtube-source 1.18.2 `YoutubeOauth2Handler`:
  - `CLIENT_ID = "861556708454-d6dlm3lh05idd8npek18k6be8ba3oc68.apps.googleusercontent.com"`
  - `CLIENT_SECRET = "SboVhoG9s0rNafixCSGGKXAT"`
  - `SCOPES = "http://gdata.youtube.com https://www.googleapis.com/auth/youtube"`
  - device code: `POST https://www.youtube.com/o/oauth2/device/code`, JSON body `client_id`, `scope`, `device_id` (uuid4 hex), `device_model: "ytlr::"`
  - token: `POST https://www.youtube.com/o/oauth2/token`, JSON body; device grant type `http://oauth.net/grant_type/device/1.0` with `code`; refresh grant type `refresh_token`
- Defaults (all settings): lease 6 h (`0` = hold until failure), heartbeat 60 s, lease expires after 3 missed heartbeats, expired-lease rest 600 s, idle check every 12 h, 3 strikes in 24 h rest the account 24 h, 3 accounts per donor, 1 pending device code per donor.
- Account states are exactly: `attaching`, `idle`, `leased`, `resting`, `retired`, `removed`.
- Failure kinds are exactly: `refresh_refused`, `login_required`, `bot_check`, `other`.
- Follow `admin/`'s style: pydantic `Settings`, `httpx.AsyncClient` singleton, HMAC-signed cookie, tests per module in `tests/test_<module>.py`.
- Commits end with the trailer `Co-Authored-By: Claude & Lothrop (cycle.five@proton.me)` and no other co-author line.
- Run tests from the service directory: `cd pool && python -m pytest -q`, `cd admin && python -m pytest -q`. CI also runs `python -m pyflakes app tests`.

## Review Focus

1. **A donor abandons an attach** (closes the tab, lets the code expire, or denies at Google). The `attaching` row must end as deleted, must stop counting against the 3-account cap and the 1-pending-code limit, and must never become leasable. (Task 2, Task 8)
2. **The pool is unreachable from a node** (down, slow, 5xx). The node keeps the token it has and keeps playing; it does not sign out, and it does not crash the panel. (Task 5)
3. **A node restarts mid-lease, or Lavalink does.** A second `POST /lease` from the same node ends its old lease and gives it one; a Lavalink restart leaves the plugin with an empty token and the panel pushes its token again. (Task 2, Task 5)
4. **A donor acts on an account that is not theirs or not there** (a guessed id, a double-clicked Remove, Remove during attach). 404 for someone else's id, and a second Remove is harmless. (Task 2, Task 8)
5. **Google or Discord misbehaves** (5xx, timeout, HTML instead of JSON, the donor cancels Discord login). No account changes state on anything but an explicit `invalid_grant`; the donor sees a plain page, not a stack trace. (Task 3, Task 7, Task 9)

---

## File Structure

```
pool/
  pyproject.toml            package "lavalink-pool"
  Dockerfile                python:3.12-slim, uid 1001, CMD python -m app.main
  app/
    clock.py                now() -> int
    config.py               Settings
    crypto.py               Token, TokenBox
    db.py                   connect(), SCHEMA, tx()
    accounts.py             account rows and their state machine
    leases.py               lease / heartbeat / release / expiry
    nodes.py                node bearer tokens
    google.py               device flow, refresh, revoke
    discord.py              OAuth login
    session.py              signed cookie, current owner
    attach.py               device-flow orchestration and polling
    health.py               idle-account checks
    deauth.py               the de-authorise sequence
    node_app.py             FastAPI app: /api/node/*
    donor_app.py            FastAPI app: donor pages
    main.py                 runs both apps
    cli.py                  `python -m app.cli node add|list|revoke`
    templates/              base, landing, accounts, attach, partials
  tests/
  scripts/first_proof.py    the gate script (Task 6)
admin/app/services/pool_client.py     new
admin/app/services/log_watcher.py     failure patterns
admin/app/config.py, main.py, routers/tokens.py, templates/partials/tokens_content.html
docker-compose.yml, .env.example, setup.sh, .github/workflows/ci.yml, README.md, docs/DESIGN.md
```

---

### Task 1: Pool package, settings, token encryption, schema

**Files:**
- Create: `pool/pyproject.toml`, `pool/app/__init__.py`, `pool/app/clock.py`, `pool/app/config.py`, `pool/app/crypto.py`, `pool/app/db.py`, `pool/tests/__init__.py`, `pool/tests/conftest.py`, `pool/tests/test_crypto.py`, `pool/tests/test_db.py`
- Modify: `.github/workflows/ci.yml` (add a `pool-tests` job that mirrors `admin-tests` with `working-directory: pool`)

**Interfaces:**
- Produces:
  - `clock.now() -> int`
  - `config.Settings` with fields (env names upper-cased): `pool_public_url: str`, `pool_secret_key: str`, `pool_token_key: str`, `discord_client_id: str`, `discord_client_secret: str`, `pool_db_path: str = "/data/pool.db"`, `pool_bind_host: str = "127.0.0.1"`, `pool_port: int = 8090`, `pool_node_bind_host: str = "127.0.0.1"`, `pool_node_port: int = 8091`, `pool_cookie_secure: bool = True`, `pool_lease_hours: float = 6`, `pool_heartbeat_seconds: int = 60`, `pool_expired_lease_rest_seconds: int = 600`, `pool_check_interval_hours: float = 12`, `pool_strikes: int = 3`, `pool_strike_window_hours: float = 24`, `pool_rest_hours: float = 24`, `pool_max_accounts_per_donor: int = 3`; and `config.get_settings()` (lru_cached)
  - `crypto.Token(value: str)`: frozen dataclass, `.reveal() -> str`, `__repr__`/`__str__` return `"<token>"`
  - `crypto.TokenBox(key: str)`: `.seal(token: Token) -> bytes`, `.open(blob: bytes) -> Token`; `crypto.generate_key() -> str` (a Fernet key)
  - `db.connect(path: str) -> sqlite3.Connection` (creates the schema, `row_factory = sqlite3.Row`, WAL, `isolation_level=None`, foreign keys on); `db.tx(conn)` context manager doing `BEGIN IMMEDIATE` / `COMMIT` / `ROLLBACK`
  - Tables:
    - `accounts(id INTEGER PRIMARY KEY, owner TEXT, label TEXT, state TEXT NOT NULL, token BLOB, google_id TEXT, attached_at INTEGER, state_changed_at INTEGER NOT NULL, resting_until INTEGER, last_check_ok_at INTEGER, last_released_at INTEGER, retired_reason TEXT, lease_count INTEGER NOT NULL DEFAULT 0, leased_seconds INTEGER NOT NULL DEFAULT 0, playing_minutes REAL NOT NULL DEFAULT 0)`
    - `device_flows(account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE, device_code BLOB NOT NULL, user_code TEXT NOT NULL, verification_url TEXT NOT NULL, interval INTEGER NOT NULL, expires_at INTEGER NOT NULL)`
    - `failures(id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE, kind TEXT NOT NULL, at INTEGER NOT NULL, source TEXT NOT NULL)` (`source` is `node` or `check`)
    - `nodes(id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, token_hash TEXT NOT NULL, created_at INTEGER NOT NULL, revoked_at INTEGER)`
    - `leases(id TEXT PRIMARY KEY, account_id INTEGER NOT NULL REFERENCES accounts(id), node_id INTEGER NOT NULL REFERENCES nodes(id), started_at INTEGER NOT NULL, last_heartbeat_at INTEGER NOT NULL, rotate_at INTEGER, ended_at INTEGER, end_reason TEXT)`
    - a partial unique index: one open lease per account (`ON leases(account_id) WHERE ended_at IS NULL`) and one per node (`ON leases(node_id) WHERE ended_at IS NULL`)

- [ ] **Step 1: Write the failing tests**

`tests/conftest.py` sets env defaults before any `app` import (as `admin/tests/conftest.py` does): `POOL_PUBLIC_URL=http://testserver`, `POOL_SECRET_KEY`, `POOL_TOKEN_KEY` (a real Fernet key literal), `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`; and provides fixtures `conn` (`db.connect(":memory:")`) and `box` (`TokenBox(settings.pool_token_key)`).

```python
# tests/test_crypto.py
def test_round_trip(box):
    assert box.open(box.seal(Token("1//secret"))).reveal() == "1//secret"

def test_sealed_blob_does_not_contain_the_token(box):
    assert b"1//secret" not in box.seal(Token("1//secret"))

def test_token_never_prints():
    t = Token("1//secret")
    assert "secret" not in repr(t) and "secret" not in str(t) and "secret" not in f"{t}"

def test_wrong_key_cannot_open(box):
    other = TokenBox(generate_key())
    with pytest.raises(Exception):
        other.open(box.seal(Token("x")))

# tests/test_db.py
def test_schema_has_every_table(conn):
    names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"accounts", "device_flows", "failures", "nodes", "leases"} <= names

def test_one_open_lease_per_account(conn):
    # insert an account, two nodes, an open lease; a second open lease on the
    # same account raises sqlite3.IntegrityError; after ending the first, it succeeds.

def test_one_open_lease_per_node(conn):
    # same shape, two accounts and one node.

def test_tx_rolls_back_on_error(conn):
    # insert inside `with tx(conn)`, raise, assert the row is gone.
```

- [ ] **Step 2: Run them and see them fail**

Run: `cd pool && pip install -e '.[dev]' && python -m pytest -q`
Expected: collection errors, `app.crypto` / `app.db` not found.

- [ ] **Step 3: Implement the modules listed under Produces**

`pyproject.toml` dependencies: `fastapi>=0.115.0`, `uvicorn[standard]>=0.30.0`, `jinja2>=3.1.0`, `python-multipart>=0.0.9`, `httpx>=0.27.0`, `apscheduler>=3.10.0`, `pydantic-settings>=2.5.0`, `cryptography>=43.0.0`; dev: `pytest>=8.0`, `pytest-asyncio>=0.24.0`, `pytest-cov>=5.0`. Same `[tool.pytest.ini_options]` as `admin/pyproject.toml`.

- [ ] **Step 4: Run the tests and pyflakes**

Run: `cd pool && python -m pytest -q && python -m pyflakes app tests`
Expected: all pass, pyflakes silent.

- [ ] **Step 5: Commit**

```bash
git add pool .github/workflows/ci.yml
git commit -m "pool: package, settings, token encryption, schema"
```

---

### Task 2: Accounts and leases (the rules)

All the pool's rules live here as plain functions over a connection. No HTTP.

**Files:**
- Create: `pool/app/accounts.py`, `pool/app/leases.py`, `pool/tests/test_accounts.py`, `pool/tests/test_leases.py`

**Interfaces:**
- Consumes: `db.tx`, `crypto.Token`, `crypto.TokenBox`, `config.Settings`
- Produces, in `accounts.py`:
  - `begin_attach(conn, owner: str, label: str, device_code: bytes, user_code: str, verification_url: str, interval: int, expires_at: int, now: int, max_accounts: int) -> int`: inserts an `attaching` account and its `device_flows` row; raises `AttachLimit("accounts")` if the owner has `max_accounts` rows not in `removed`, `AttachLimit("pending")` if they already have an `attaching` row
  - `finish_attach(conn, account_id: int, sealed_token: bytes, google_id: str | None, now: int) -> None`: `attaching` → `idle`, deletes the flow row, sets `attached_at`; raises `DuplicateAccount` if `google_id` is not None and another non-removed account has it (and deletes the attaching row)
  - `abandon_attach(conn, account_id: int) -> None`: deletes an `attaching` row; no-op otherwise
  - `expire_attaches(conn, now: int) -> int`: deletes `attaching` rows whose flow has expired
  - `settle(conn, now: int) -> None`: `resting` rows with `resting_until <= now` → `idle`
  - `record_failure(conn, account_id: int, kind: str, source: str, now: int, s: Settings) -> str`: inserts the failure and returns the resulting state. `refresh_refused` retires (`retired_reason = "Google refused the token"`). Otherwise, if failures in the last `pool_strike_window_hours` reach `pool_strikes`, the account rests for `pool_rest_hours`. Ends any open lease on the account with `end_reason = "failed"` when the state changes.
  - `mark_removed(conn, account_id: int, owner: str, now: int) -> bytes | None`: returns the sealed token and sets state `removed`; raises `NotFound` if the id is not that owner's; returns `None` if already removed
  - `scrub(conn, account_id: int) -> None`: sets `owner`, `label`, `token`, `google_id` to NULL
  - `list_for_owner(conn, owner: str) -> list[sqlite3.Row]`; `recent_failures(conn, account_id: int, limit: int = 10) -> list[sqlite3.Row]`
  - `flag(row, failures_last_7d: int) -> str`: `"red"` if retired; `"amber"` if resting or `failures_last_7d > 0`; else `"green"`
  - exceptions `AttachLimit(reason)`, `DuplicateAccount`, `NotFound`
- Produces, in `leases.py`:
  - `@dataclass Lease: id: str; account_id: int; sealed_token: bytes; rotate_at: int | None`
  - `acquire(conn, node_id: int, now: int, s: Settings) -> Lease | None`: in one transaction: `expire_stale`, `settle`, end this node's open lease if any (`end_reason = "rotated"`, account → `idle`, `last_released_at = now`), then pick the `idle` account with a token and the smallest `COALESCE(last_released_at, 0)` (ties by id), set it `leased`, bump `lease_count`, insert the lease (`id = uuid4().hex`, `rotate_at = now + lease_hours*3600`, or NULL when `pool_lease_hours == 0`)
  - `heartbeat(conn, lease_id: str, node_id: int, playing_minutes: float, failures: list[tuple[str, int]], new_sealed_token: bytes | None, now: int, s: Settings) -> str`: returns `"keep"` or `"release"`. Unknown, ended, or another node's lease → `"release"`. Otherwise updates `last_heartbeat_at`, adds `playing_minutes`, stores `new_sealed_token` if given, records each failure through `accounts.record_failure`; returns `"release"` if the account is no longer `leased` or `rotate_at` has passed.
  - `release(conn, lease_id: str, node_id: int, reason: str, kind: str | None, now: int, s: Settings) -> None`: ends the lease. `rotated`/`shutdown` → account `idle`. `failed` → `record_failure(kind or "other")`, and the account is `idle` unless that retired or rested it. Idempotent.
  - `expire_stale(conn, now: int, s: Settings) -> int`: open leases with `last_heartbeat_at < now - 3*heartbeat_seconds` end with `end_reason = "expired"`; their accounts go `resting` for `pool_expired_lease_rest_seconds`
  - Whenever a lease ends, `leased_seconds += ended_at - started_at` on the account.

- [ ] **Step 1: Write the failing tests**

Use a helper `add_idle(conn, box, owner="u1", label="a", now=0) -> int` and `add_node(conn, name) -> int` in `tests/conftest.py`, and a `settings` fixture.

```python
# tests/test_leases.py (the names are the spec; each asserts what its name says)
def test_no_account_gives_no_lease(conn, settings): assert acquire(conn, n1, 0, settings) is None
def test_an_account_is_never_on_two_nodes(conn, box, settings):
    a = add_idle(conn, box); l1 = acquire(conn, n1, 0, settings)
    assert l1.account_id == a and acquire(conn, n2, 1, settings) is None
def test_least_recently_used_goes_first(...):      # a released at 100, b at 50, c never -> c, then b, then a
def test_reacquire_ends_the_nodes_old_lease(...):  # two accounts; n1 acquires twice; first lease ended "rotated", first account idle
def test_single_account_comes_back_to_the_same_node(...):  # one account; n1 acquires twice; same account_id both times
def test_heartbeat_keeps_until_rotate_at(...):     # keep at rotate_at-1, release at rotate_at
def test_lease_hours_zero_never_rotates(...):      # rotate_at is None; heartbeat far in the future keeps
def test_heartbeat_for_another_nodes_lease_says_release_and_changes_nothing(...)
def test_heartbeat_adds_playing_minutes_and_stores_a_new_token(...)
def test_missed_heartbeats_expire_the_lease_and_rest_the_account(...):  # at 3*60+1 s: ended "expired", account resting; after 600 s more, acquire gets it
def test_release_failed_three_times_in_a_day_rests_the_account_for_a_day(...)
def test_refresh_refused_retires_and_it_is_never_leased_again(...)
def test_release_twice_is_harmless(...)
def test_leased_seconds_accumulate(...)

# tests/test_accounts.py
def test_attaching_account_is_not_leasable(...)
def test_fourth_account_is_refused(...):           # AttachLimit("accounts"), removed ones do not count
def test_second_pending_code_is_refused(...):      # AttachLimit("pending")
def test_expired_attach_is_deleted_and_frees_the_limits(...)
def test_abandon_attach_deletes_only_attaching_rows(...)
def test_same_google_id_twice_is_refused(...):     # DuplicateAccount, and no attaching row is left behind
def test_mark_removed_ends_nothing_itself_but_heartbeat_then_says_release(...)
def test_mark_removed_on_someone_elses_account_is_not_found(...)
def test_mark_removed_twice_returns_none(...)
def test_scrub_clears_owner_label_token_and_keeps_counters(...)
def test_flag(...):                                # red / amber (resting) / amber (failure in 7 d) / green
def test_removed_account_is_never_leased(...)
```

- [ ] **Step 2: Run them and see them fail**

Run: `cd pool && python -m pytest tests/test_leases.py tests/test_accounts.py -q`
Expected: import errors.

- [ ] **Step 3: Implement `accounts.py` and `leases.py`**

Every public function that writes does so inside one `db.tx(conn)`. Nested use is avoided by having `leases.py` call the underscore-prefixed, transaction-free halves of `accounts.py` where it is already inside a transaction.

- [ ] **Step 4: Run the tests and pyflakes**

Run: `cd pool && python -m pytest -q && python -m pyflakes app tests`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add pool
git commit -m "pool: account state machine and lease rules"
```

---

### Task 3: Google client

**Files:**
- Create: `pool/app/google.py`, `pool/tests/test_google.py`

**Interfaces:**
- Consumes: `crypto.Token`
- Produces:
  - `@dataclass DeviceFlow: device_code: str; user_code: str; verification_url: str; interval: int; expires_in: int`
  - `class GoogleClient(http: httpx.AsyncClient)` with
    - `async start_device_flow() -> DeviceFlow` (raises `GoogleUnavailable` on transport error, non-2xx, or a body that is not the expected JSON)
    - `async poll(device_code: str) -> Token | str`: a `Token` on success, otherwise one of `"pending"`, `"slow_down"`, `"expired"`, `"denied"`; raises `GoogleUnavailable` on anything else
    - `async refresh(token: Token) -> RefreshResult`, where `RefreshResult` is `Ok(new_token: Token | None, access_token: Token)`, `Refused` (the body's `error` is `invalid_grant`) or `Unknown` (transport error, 5xx, non-JSON, any other error)
    - `async revoke(token: Token) -> bool`: `POST https://oauth2.googleapis.com/revoke` form-encoded `token=<refresh token>`; `True` on 200. `True` also on 400 with `error: invalid_token` (already revoked). Never raises.
    - `async identify(access_token: Token) -> str | None`: `GET https://www.googleapis.com/youtube/v3/channels?part=id&mine=true` with `Authorization: Bearer`; the first item's `id`, or `None` on any failure. Never raises.
  - `GoogleUnavailable(Exception)`: its message never includes a response body.

- [ ] **Step 1: Write the failing tests** with `httpx.MockTransport`

```python
def test_device_flow_sends_the_plugins_constants():
    # captured request: URL, JSON client_id == CLIENT_ID, scope == SCOPES,
    # device_model == "ytlr::", device_id is 32 hex chars
def test_poll_maps_each_answer():
    # authorization_pending -> "pending"; slow_down -> "slow_down";
    # expired_token -> "expired"; access_denied -> "denied";
    # {"refresh_token": "r", ...} -> Token with reveal() == "r"
def test_poll_sends_the_device_grant_type():
def test_refresh_ok_carries_a_rotated_token_when_google_sends_one():
def test_refresh_ok_without_rotation_has_no_new_token():
def test_refresh_invalid_grant_is_refused():
def test_refresh_5xx_timeout_and_html_are_unknown():   # three cases, none is Refused
def test_revoke_true_on_200_and_on_already_revoked_false_on_500_and_on_timeout():
def test_identify_returns_the_channel_id_or_none():
def test_errors_never_carry_the_response_body():
    # body contains "1//leak"; str(exc) and repr(exc) do not
```

- [ ] **Step 2: Run them and see them fail**

Run: `cd pool && python -m pytest tests/test_google.py -q`
Expected: import error.

- [ ] **Step 3: Implement `google.py`**

- [ ] **Step 4: Run the tests and pyflakes**

Run: `cd pool && python -m pytest -q && python -m pyflakes app tests`

- [ ] **Step 5: Commit**

```bash
git add pool
git commit -m "pool: Google device flow, refresh, revoke"
```

---

### Task 4: Node tokens, lease API, the process

**Files:**
- Create: `pool/app/nodes.py`, `pool/app/cli.py`, `pool/app/node_app.py`, `pool/app/donor_app.py` (only `GET /healthz` in this task), `pool/app/main.py`, `pool/app/deps.py`, `pool/Dockerfile`, `pool/tests/test_nodes.py`, `pool/tests/test_node_app.py`, `pool/tests/test_cli.py`

**Interfaces:**
- Consumes: Task 1, Task 2
- Produces:
  - `nodes.create(conn, name: str, now: int) -> str` (returns the bearer token `secrets.token_urlsafe(32)`; stores only its SHA-256 hex); `nodes.authenticate(conn, bearer: str) -> int | None` (constant-time compare; revoked nodes fail); `nodes.revoke(conn, name: str, now: int) -> bool`; `nodes.list_all(conn)`
  - `python -m app.cli node add <name>` prints the token once; `node list`; `node revoke <name>`
  - `deps.get_conn()`, `deps.get_box()`, `deps.get_google()`, `deps.get_http()`: process singletons with `set_*` functions for tests
  - `node_app.app` (FastAPI) under `/api/node`, every route requiring `Authorization: Bearer <node token>` (401 otherwise):
    - `POST /api/node/lease` → 200 `{"lease_id", "refresh_token", "heartbeat_seconds", "rotate_at"}` or 204
    - `POST /api/node/lease/{lease_id}/heartbeat`, body `{"playing_minutes": float, "failures": [{"kind", "at"}], "refresh_token"?: str}` → `{"action": "keep" | "release"}`. An unknown `kind` is stored as `other`. `playing_minutes` below 0 or above `heartbeat_seconds * 100 / 60` is a 422.
    - `POST /api/node/lease/{lease_id}/release`, body `{"reason": "rotated" | "failed" | "shutdown", "kind"?: str}` → 204
    - `GET /api/node/healthz` (no auth) → `{"status": "ok"}`
  - `main.py`: `python -m app.main` runs `donor_app.app` on `pool_bind_host:pool_port` and `node_app.app` on `pool_node_bind_host:pool_node_port` as two `uvicorn.Server`s under one `asyncio.gather`; opens the DB and the shared `httpx.AsyncClient` first.
  - `Dockerfile`: as `admin/Dockerfile` without gcc/docker deps; `EXPOSE 8090 8091`; `CMD ["python", "-m", "app.main"]`; uid 1001.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_node_app.py, with TestClient(node_app.app) and deps pointed at an in-memory DB
def test_no_bearer_is_401_on_every_route():
def test_revoked_node_is_401():
def test_lease_returns_the_token_once_decrypted():      # refresh_token equals what was sealed
def test_lease_with_empty_pool_is_204():
def test_second_node_gets_204_while_the_first_holds_the_only_account():
def test_heartbeat_keep_then_release_after_rotate_at():  # clock.now patched
def test_heartbeat_reports_failures_and_three_rest_the_account():
def test_heartbeat_with_a_new_refresh_token_replaces_the_stored_one():
def test_heartbeat_rejects_absurd_playing_minutes():     # 422
def test_release_failed_refresh_refused_retires():
def test_another_nodes_lease_id_gets_release_and_no_change():
def test_no_response_body_or_log_record_contains_a_token_except_the_lease(caplog):
# tests/test_nodes.py
def test_token_is_stored_hashed():                       # the raw token is nowhere in the nodes table
def test_authenticate_accepts_only_the_exact_token():
# tests/test_cli.py
def test_node_add_prints_a_token_that_authenticates(tmp_path, capsys):
```

- [ ] **Step 2: Run them and see them fail**

Run: `cd pool && python -m pytest tests/test_node_app.py tests/test_nodes.py tests/test_cli.py -q`

- [ ] **Step 3: Implement the modules**

- [ ] **Step 4: Run everything, then start the process by hand**

Run: `cd pool && python -m pytest -q && python -m pyflakes app tests`
Then: `POOL_DB_PATH=/tmp/p.db POOL_PUBLIC_URL=http://localhost:8090 POOL_SECRET_KEY=x POOL_TOKEN_KEY=$(python -c 'from app.crypto import generate_key; print(generate_key())') DISCORD_CLIENT_ID=x DISCORD_CLIENT_SECRET=x python -m app.main & sleep 2; curl -s localhost:8090/healthz; curl -s localhost:8091/api/node/healthz; kill %1`
Expected: `{"status":"ok"}` twice.

- [ ] **Step 5: Commit**

```bash
git add pool
git commit -m "pool: node tokens, lease API, two-listener process"
```

---

### Task 5: Pool client in the admin panel

**Files:**
- Create: `admin/app/services/pool_client.py`, `admin/tests/test_pool_client.py`
- Modify: `admin/app/config.py` (settings), `admin/app/main.py` (lifespan), `admin/app/services/log_watcher.py` (failure patterns), `admin/app/routers/tokens.py` and `admin/app/templates/partials/tokens_content.html` (pool status), `admin/tests/test_log_watcher.py`, `admin/tests/test_tokens_router.py`

**Interfaces:**
- Consumes: the lease API of Task 4 (HTTP only); `yaml_manager.read_config/set_nested/get_nested/write_config_to_disk`; `get_http_client`, `get_settings`, `get_config_lock`
- Produces:
  - `Settings.pool_url: str = ""`, `Settings.pool_node_token: str = ""`, property `pool_enabled -> bool` (both non-empty)
  - `log_watcher.POOL_FAILURES: deque[tuple[str, int]]` (maxlen 100) and `log_watcher.classify_failure(line: str) -> str | None`, mapping: a line containing `Refreshing access token returned error` or `Refreshing YouTube access token failed` → `refresh_refused`; `Sign in to confirm you` → `bot_check`; `This video requires login` or `Please sign in` → `login_required`. `process_log_line` appends `(kind, int(time.time()))` when it matches.
  - `pool_client.ensure_pool_config() -> bool`: under the config lock, makes `plugins.youtube.oauth` read `enabled: true`, `refreshToken: ""`, `skipInitialization: true`; returns whether it wrote
  - `class PoolClient` with attributes `lease_id: str | None`, `rotate_at: int | None`, `connected: bool`, `last_error: str | None`, `heartbeat_seconds: int = 60`, and
    - `async tick() -> None`: one cycle (below); never raises
    - `async run() -> None`: `ensure_pool_config()`, then `tick()` and sleep `heartbeat_seconds` forever; on cancellation calls `shutdown()`
    - `async shutdown() -> None`: releases the lease with reason `shutdown`, best effort
    - `status() -> dict`: `{"connected", "has_lease", "rotate_at", "last_error"}`, with no token in it
  - `pool_client.get_pool_client() -> PoolClient` (singleton)

`tick()`:
1. No lease: `POST {pool_url}/api/node/lease`. 204 → push `""` if the node currently has a token, done. 200 → remember the lease, push the token.
2. Has a lease: `GET {lavalink_url}/youtube`. If its `refreshToken` is empty or null, push ours again (Lavalink restarted). If it is non-empty and differs from ours, the plugin was issued a new one: adopt it and send it as `refresh_token` in this heartbeat.
3. `GET /v4/stats`; `playing_minutes = playingPlayers * heartbeat_seconds / 60`. Drain `POOL_FAILURES`.
4. `POST .../heartbeat`. `keep` → done. `release` → go to step 1's request (which swaps accounts in one call); a 204 there pushes `""`.
5. Any pool error (transport, timeout, 5xx): set `connected = False` and `last_error` to the exception's class name, keep the current lease and token, put the drained failures back, and return. A 401 is recorded the same way.

Pushing is `POST {lavalink_url}/youtube` with `{"refreshToken": <token or "">, "skipInitialization": true}` and the Lavalink password header. If the push fails, the lease is kept and the push is retried next tick.

The token is held only on the `PoolClient` instance. It is not written to `application.yml`, `state.json`, or any log.

- [ ] **Step 1: Write the failing tests**

Fake the pool and Lavalink with one `httpx.MockTransport` that records requests.

```python
def test_pool_disabled_by_default():                     # Settings().pool_enabled is False
def test_first_tick_leases_and_pushes_the_token():
def test_empty_pool_leaves_the_node_signed_out_and_retries_next_tick():
def test_heartbeat_reports_playing_minutes_from_stats(): # playingPlayers 3, 60 s -> 3.0
def test_failures_from_the_log_are_reported_once():      # drained; not resent on the next tick
def test_release_swaps_to_the_next_account_in_one_request():
    # heartbeat -> release; then exactly one POST /lease; the new token is pushed;
    # no POST /youtube with "" in between
def test_release_with_an_empty_pool_signs_the_node_out():
def test_pool_unreachable_keeps_the_token_and_requeues_failures():
    # transport raises ConnectError: no POST /youtube, lease_id unchanged,
    # connected False, POOL_FAILURES restored
def test_pool_5xx_is_treated_like_unreachable():
def test_lavalink_restart_gets_the_token_pushed_again(): # GET /youtube -> {"refreshToken": null}
def test_a_rotated_token_from_the_plugin_is_sent_to_the_pool():
def test_tick_never_raises():                            # Lavalink and pool both down
def test_shutdown_releases_the_lease():
def test_ensure_pool_config_blanks_an_operator_token_and_is_idempotent(tmp_path):
def test_token_is_never_logged_or_written(tmp_path, caplog):
    # after a tick: the token string is in neither caplog.text, application.yml, nor state.json
# tests/test_log_watcher.py
def test_classify_failure():                             # each pattern, and an ordinary line -> None
# tests/test_tokens_router.py
def test_pool_mode_shows_status_and_hides_rotate_oauth(): # with pool_enabled patched True
def test_without_pool_the_tokens_page_is_unchanged():
```

- [ ] **Step 2: Run them and see them fail**

Run: `cd admin && pip install -e '.[dev]' && python -m pytest tests/test_pool_client.py -q`

- [ ] **Step 3: Implement**

In `main.py`'s lifespan: if `settings.pool_enabled`, `app.state.pool_task = asyncio.create_task(get_pool_client().run())`, cancelled and awaited on shutdown. `POST /tokens/rotate-oauth` returns the error partial "OAuth is managed by the pool" in pool mode.

- [ ] **Step 4: Run the whole admin suite and pyflakes**

Run: `cd admin && python -m pytest -q && python -m pyflakes app tests`
Expected: all pass, including every pre-existing test.

- [ ] **Step 5: Commit**

```bash
git add admin
git commit -m "admin: lease the node's account from the pool"
```

---

### Task 6: Compose service, setup, and the first-proof script

**Files:**
- Create: `pool/scripts/first_proof.py`
- Modify: `docker-compose.yml`, `.env.example`, `setup.sh`

**Interfaces:**
- Consumes: Tasks 1 to 5
- Produces:
  - compose service `pool`: `profiles: ["pool"]`, built from `./pool`, `network_mode: host`, the same hardening as `admin` (`no-new-privileges`, `cap_drop: ALL`, `read_only`, tmpfs `/tmp`), volume `./data/pool:/data`, every `POOL_*`/`DISCORD_*` variable passed with a default so `docker compose config -q` renders with no `.env`. The `init` service also creates and chowns `./data/pool` to 1001.
  - `admin` service passes `POOL_URL=${POOL_URL:-}` and `POOL_NODE_TOKEN=${POOL_NODE_TOKEN:-}`.
  - `setup.sh` generates `POOL_SECRET_KEY` and `POOL_TOKEN_KEY` (a Fernet key: 32 random bytes, urlsafe base64) into `.env` and creates `data/pool`.
  - `first_proof.py`, run inside the pool container (`docker compose --profile pool run --rm pool python scripts/first_proof.py <step>`):
    - `attach`: starts a device flow, prints the URL and code, polls, stores the account as `idle` with owner `proof` and label `first-proof`; prints `attached account <id>` and whether an identity was returned.
    - `revoke <id>`: refreshes (expects ok), revokes, refreshes again; prints `REVOKED: refresh now refused` or `NOT REVOKED: refresh still works`, and exits non-zero on the second. Scrubs the row on success.
  - Neither step prints a token.

- [ ] **Step 1: Make the compose and setup changes; write the script**

- [ ] **Step 2: Verify**

Run: `docker compose config -q && docker compose --profile pool config -q && bash -n setup.sh`
Expected: silent.
Run: `cd pool && python -m pyflakes app tests scripts`

- [ ] **Step 3: Commit**

```bash
git add docker-compose.yml .env.example setup.sh pool/scripts
git commit -m "pool: compose service, setup, first-proof script"
```

- [ ] **Step 4: GATE. Stop here and run the first proof with the owner**

This needs a real throwaway Google account and a person to enter a code. On a machine with the stack up (`./setup.sh`, `docker compose --profile pool up --build -d`):

1. `first_proof.py attach`; the owner enters the code as the throwaway account.
2. `python -m app.cli node add local`; put the token and `POOL_URL=http://127.0.0.1:8091` in `.env`; restart `admin`.
3. Tokens page shows a lease held. Track Tester loads an age-gated video that failed signed out.
4. `first_proof.py revoke <id>` prints `REVOKED`.

Record the results in the spec under "The first proof". If step 3 fails the design is wrong. If step 4 prints `NOT REVOKED` for every endpoint tried, stop and return to the owner. Do not start Task 7 before this gate passes.

---

### Task 7: Sessions and Discord login

**Files:**
- Create: `pool/app/session.py`, `pool/app/discord.py`, `pool/app/templates/base.html`, `pool/app/templates/landing.html`, `pool/app/templates/message.html`, `pool/tests/test_session.py`, `pool/tests/test_login.py`
- Modify: `pool/app/donor_app.py`

**Interfaces:**
- Consumes: `Settings`, `deps.get_http`
- Produces:
  - `@dataclass Owner: id: str; name: str`
  - `session.sign(owner: Owner, now: int, key: str) -> str`; `session.verify(cookie: str, now: int, key: str) -> Owner | None` (7-day lifetime, rejects future-dated and tampered values)
  - `session.current_owner(request) -> Owner | None`: the one function that answers "who is this"; `session.require_owner` FastAPI dependency that redirects to `/` when signed out
  - `discord.authorize_url(state: str, s: Settings) -> str` (scope `identify`, redirect `{pool_public_url}/auth/callback`); `async discord.exchange(code: str, s: Settings, http) -> Owner` raising `DiscordError`
  - Routes: `GET /` (landing; signed in → redirect `/accounts`), `GET /auth/login` (sets a random `state` cookie, redirects), `GET /auth/callback`, `POST /auth/logout`
  - A middleware rejecting any `POST` whose `Origin` header is present and does not match `pool_public_url`'s origin (403).
  - Session cookie `pool_session`: `HttpOnly`, `SameSite=Lax`, `Secure` per `pool_cookie_secure`.

Landing page copy, fixed by the spec. The warning sits above the sign-in button:

> **Upcycle your old Google account into music.**
>
> **Read this first. This is destructive.**
> An account you attach here will be used to play YouTube for other people's music bots. That breaks YouTube's rules. Google may suspend or terminate the account, and everything in it, at any time and without warning. Only ever attach an account you are prepared to lose completely.
>
> We promise one thing: you can withdraw the account whenever you like, and when you do we revoke our access. We promise nothing else.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_session.py
def test_round_trip(): def test_tampered_is_rejected(): def test_expired_after_seven_days():
def test_future_dated_is_rejected(): def test_a_different_key_is_rejected():
# tests/test_login.py
def test_landing_shows_the_warning_before_the_sign_in_button():
    # index of "This is destructive" < index of the /auth/login link
def test_login_redirects_to_discord_with_identify_only_and_sets_state():
def test_callback_with_a_wrong_state_is_refused_and_sets_no_session():
def test_callback_when_the_donor_cancelled_shows_a_plain_page():   # ?error=access_denied -> 200, no traceback text
def test_callback_when_discord_is_down_shows_a_plain_page():
def test_callback_sets_a_session_and_redirects_to_accounts():
def test_signed_out_accounts_redirects_to_landing():
def test_cross_site_post_is_refused():                 # Origin: https://evil.example -> 403
def test_logout_clears_the_session():
```

- [ ] **Step 2: Run them and see them fail**

Run: `cd pool && python -m pytest tests/test_session.py tests/test_login.py -q`

- [ ] **Step 3: Implement**

Templates follow `admin/app/templates/base.html` (Tailwind and htmx from the same CDNs). `message.html` is the one plain page used for every "something went wrong" case: a heading, one sentence, a link home.

- [ ] **Step 4: Run the tests and pyflakes**

Run: `cd pool && python -m pytest -q && python -m pyflakes app tests`

- [ ] **Step 5: Commit**

```bash
git add pool
git commit -m "pool: Discord login and the landing page"
```

---

### Task 8: Attach, my accounts, remove

**Files:**
- Create: `pool/app/attach.py`, `pool/app/deauth.py`, `pool/app/templates/accounts.html`, `pool/app/templates/attach.html`, `pool/app/templates/partials/attach_status.html`, `pool/tests/test_attach.py`, `pool/tests/test_deauth.py`, `pool/tests/test_accounts_pages.py`
- Modify: `pool/app/donor_app.py`

**Interfaces:**
- Consumes: Task 2 (`accounts.*`), Task 3 (`GoogleClient`), Task 7 (`require_owner`)
- Produces:
  - `async attach.start(conn, box, google, owner: Owner, label: str, now: int, s) -> int`: starts the device flow and calls `accounts.begin_attach` (the device code is stored sealed); raises `AttachLimit` before calling Google
  - `async attach.poll_once(conn, box, google, account_id: int, now: int) -> str`: returns `"pending"`, `"done"`, `"expired"`, `"denied"`, `"duplicate"`, or `"gone"`. On a token: `google.refresh` for an access token, `google.identify`, `accounts.finish_attach`. On `expired`/`denied`: `accounts.abandon_attach`. `GoogleUnavailable` is `"pending"`.
  - `@dataclass Removal: removed: bool; revoked: bool`; `async deauth.remove(conn, box, google, account_id: int, owner: Owner, now: int) -> Removal`: in this order: `accounts.mark_removed`, `google.revoke`, `accounts.scrub`. An account still `attaching` is abandoned and reported as `Removal(True, True)`. The token is scrubbed whether or not revocation succeeded.
  - Routes (all `require_owner`):
    - `GET /accounts`: the list
    - `GET /attach`: the form; `POST /attach` with `label` and three checkboxes `throwaway`, `may_be_terminated`, `full_youtube_control`; all three must be `on` or the form is shown again with a message and nothing is started
    - `GET /attach/{id}/status` (htmx, polled at the flow's interval): calls `poll_once`; a `"done"` response carries `HX-Redirect: /accounts`
    - `POST /accounts/{id}/remove` → the list again, with a notice

Fixed copy. The three statements on the attach form:

> - This is a throwaway account. I do not need it or anything in it.
> - I understand Google may suspend or terminate this account because of how it is used here.
> - I understand I am giving full control of this account's YouTube side: its playlists, comments, uploads and history. Nothing else in the Google account is included.

On the accounts page, under the list: *"These flags only report what we have seen. Google gives no warning before it acts on an account."* and *"We store your Discord user ID, the label you chose, the encrypted token and the usage counters. Nothing else."* If `google.identify` is unavailable (the first proof decides), also: *"Do not attach the same account twice."*

When removal could not revoke: *"The account is out of the pool and we have deleted our copy of its token, but Google did not confirm the revocation. To be certain, remove 'YouTube on TV' at myaccount.google.com/permissions while signed in as that account."*

Each account row shows: label, state, flag, attached date, total time in service (from `leased_seconds`), times leased, playing-minutes, last successful check, and its recent failures with times.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_attach.py (fake GoogleClient object with scripted answers)
def test_start_stores_the_device_code_sealed_and_shows_the_user_code():
def test_limits_are_checked_before_google_is_called():          # fake records zero calls
def test_poll_pending_then_done_makes_the_account_idle():
def test_poll_expired_deletes_the_row():
def test_poll_denied_deletes_the_row():
def test_poll_when_google_is_down_is_pending_and_keeps_the_row():
def test_poll_for_a_duplicate_account_reports_duplicate_and_leaves_no_row():
def test_poll_after_the_row_is_gone_is_gone():
# tests/test_deauth.py
def test_order_is_mark_then_revoke_then_scrub():                # fake revoke asserts state == "removed" and token still present when called
def test_failed_revocation_still_scrubs_and_reports_revoked_false():
def test_removing_a_leased_account_makes_the_next_heartbeat_release():
def test_removing_an_attaching_account_abandons_it():
def test_removing_twice_is_harmless():
def test_removing_someone_elses_account_is_not_found():
# tests/test_accounts_pages.py
def test_attach_requires_all_three_boxes():                     # two ticked -> no row, no Google call
def test_attach_page_shows_the_code_and_the_verification_url():
def test_fourth_attach_shows_the_limit_message():
def test_accounts_page_lists_only_my_accounts():
def test_status_and_remove_on_someone_elses_id_are_404():
def test_no_page_contains_a_token(…):                           # render every route for an owner with a leased, an idle and a retired account; the token string appears in no response body
def test_failed_revocation_shows_the_manual_instructions():
def test_flag_text_and_the_what_we_store_line_are_on_the_page():
```

- [ ] **Step 2: Run them and see them fail**

Run: `cd pool && python -m pytest tests/test_attach.py tests/test_deauth.py tests/test_accounts_pages.py -q`

- [ ] **Step 3: Implement**

- [ ] **Step 4: Run the tests and pyflakes**

Run: `cd pool && python -m pytest -q && python -m pyflakes app tests`

- [ ] **Step 5: Commit**

```bash
git add pool
git commit -m "pool: attach, my accounts, remove"
```

---

### Task 9: Health checks and housekeeping

**Files:**
- Create: `pool/app/health.py`, `pool/tests/test_health.py`
- Modify: `pool/app/main.py`

**Interfaces:**
- Consumes: `accounts.*`, `leases.expire_stale`, `GoogleClient.refresh`
- Produces:
  - `async health.check_idle(conn, box, google, now: int, s) -> dict[str, int]`: for each `idle` account whose `COALESCE(last_check_ok_at, attached_at) <= now - check_interval`, refresh it. `Ok` → `last_check_ok_at = now`, and store a rotated token if one came back. `Refused` → `record_failure(..., "refresh_refused", "check", ...)`. `Unknown` → nothing. Returns counts `{"ok", "retired", "unknown"}`. An account leased since the list was read is skipped.
  - `health.housekeeping(conn, now: int, s) -> None`: `accounts.expire_attaches`, `leases.expire_stale`, `accounts.settle`
  - `main.py` schedules `housekeeping` every 60 s and `check_idle` every 30 minutes with up to 5 minutes of jitter (APScheduler), both wrapped so an exception is logged and the job continues.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_healthy_idle_account_gets_its_check_time():
def test_a_refused_account_is_retired_with_a_failure_from_check():
def test_unknown_changes_nothing():                    # 5xx, timeout: state idle, no failure row, last_check_ok_at unchanged
def test_recently_checked_and_leased_accounts_are_skipped():   # fake google records which tokens it saw
def test_a_rotated_token_replaces_the_stored_one():
def test_housekeeping_expires_attaches_and_stale_leases_and_wakes_rested_accounts():
```

- [ ] **Step 2: Run them and see them fail**

Run: `cd pool && python -m pytest tests/test_health.py -q`

- [ ] **Step 3: Implement**

- [ ] **Step 4: Run the tests and pyflakes**

Run: `cd pool && python -m pytest -q && python -m pyflakes app tests`

- [ ] **Step 5: Commit**

```bash
git add pool
git commit -m "pool: idle-account checks and housekeeping"
```

---

### Task 10: Documentation

**Files:**
- Modify: `README.md`, `docs/DESIGN.md`, `.env.example`

- [ ] **Step 1: Write the documentation**

`README.md`: a "Account pool" section: what it is, the warning that it solicits accounts and what that means for the operator, how to turn it on (`docker compose --profile pool up -d`, Discord application with redirect `{POOL_PUBLIC_URL}/auth/callback`, `python -m app.cli node add`, `POOL_URL` and `POOL_NODE_TOKEN`), and the exposure rule: put only port 8090 behind a TLS reverse proxy or tunnel; port 8091 is never public. Add the pool to the Components table.

`docs/DESIGN.md`: a short section describing the two listeners, the lease cycle and where tokens live, linking to the spec. Update the file tree and the environment table.

`.env.example`: every `POOL_*` and `DISCORD_*` variable with a one-line comment.

- [ ] **Step 2: Verify**

Run: `docker compose config -q && docker compose --profile pool config -q`
Run: `grep -c "POOL_" .env.example` (expect every setting from Task 1 that has no safe default, plus the tunables)

- [ ] **Step 3: Commit**

```bash
git add README.md docs/DESIGN.md .env.example
git commit -m "docs: the account pool"
```
