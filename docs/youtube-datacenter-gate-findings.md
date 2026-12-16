# YouTube from a datacenter IP: what OAuth, PoToken, and IP egress actually do

**Date:** 2026-11-22
**Context:** empirical testing done while validating the account pool (`docs/superpowers/specs/2026-11-22-account-pool-design.md`) and the two-node split (`DESIGN-two-node-split.md`).
**Bottom line:** On a datacenter IP, the gate that blocks age/login-restricted
YouTube content sits at the **resolve/load** step and is **IP-reputation based**.
Neither a donated **OAuth account** nor a **PoToken** clears it on its own, and
because stream URLs are **bound to the resolving IP**, you cannot resolve on a
good IP and stream from a datacenter IP. What a gated track needs varies by
track. Some load anonymously from a clean residential IP (Yonkers did here).
In the **worst case YouTube requires all three: a signed-in account, a
PoToken, and a clean residential IP that carries the media bytes**. Donated
accounts are therefore **necessary but not sufficient**: they cover one of the
three, and from a datacenter IP they clear nothing. Datacenter IPv6 rotation
is not a substitute for the residential IP.

---

## 1. Why we tested this

Three beliefs motivated the account pool, and testing dismantled all three:

1. **"Explicit-title search returns nothing for unauthenticated clients."**
   This was the original cracktunes symptom (e.g. `ytsearch:Show Me Your
   Genitals Jon Lajoie` → 0 results). **Disproven:** the same search returns 0
   results *signed in* too, on a residential IP. Search filtering is not
   authentication-related.
2. **"A signed-in (OAuth) account unlocks content anonymous clients can't get."**
   **Not on its own:** from a datacenter IP the account does not clear the gate
   (this document). It is one of the three things the strictest tracks need
   (account, PoToken, clean residential IP), not the whole answer.
3. **"Resolve on good IPs, stream from datacenter IPs"** (the two-node split's
   premise). **Broken by stream-URL IP-binding** (section 4).

## 2. Setup

| | Residential | Datacenter |
|---|---|---|
| Host | dev workstation | AWS EC2 `t3.medium`, `us-east-1`, Debian 12 |
| Public IP (at test time) | `<residential IP, redacted>` | `3.234.215.213` |
| Stack | yt-dlp `2026.11.15` for raw resolves; local lavalink-ops for load probes | lavalink-ops `master`: Lavalink 4, youtube-source `1.18.2`, bgutil-pot `v0.8.1`, yt-cipher |

**Probe content:**
- **Gated:** Tyler, The Creator — "Yonkers" (`XSbZidsgMfw`), age/login-restricted.
- **Control (normal):** Rick Astley (`dQw4w9WgXcQ`).
- **Search:** `ytsearch:WAP Cardi B` (control), explicit-title searches.

**Probe method:** Lavalink `GET /v4/loadtracks?identifier=...` with the full
`causeStackTrace` read out, so each client's failure reason is visible. Stream
bytes tested with ranged `curl` against the resolved `googlevideo` URL.

## 3. Test matrix — load / resolve

What happens when a node tries to **load** (resolve metadata for) a track.
"loads" = `loadType: track`; "requires login" = `AllClientsFailedException`
with WEB/ANDROID_VR reporting `This video requires login`.

| IP | PoToken | OAuth | TV loading? | Normal video | **Gated video (Yonkers)** | Search |
|----|:-------:|:-----:|:-----------:|:------------:|:-------------------------:|:------:|
| **Residential** | off | off | n/a | ✅ loads | ✅ **loads** | ✅ 20 results |
| **Datacenter** | off | off | no | ✅ loads | ❌ **requires login** | ✅ 20 results |
| **Datacenter** | **on** | off | no | ✅ loads | ❌ **requires login** | — |
| **Datacenter** | on | **on** | no (TV playback-only) | ✅ loads | ❌ **requires login** | ✅ 20 results |
| **Datacenter** | off | **on** | **yes (TV first, videoLoading)** | ✅ loads | ❌ **requires login** | — |

**Reading the matrix:**
- The only cell where the gated video loads is **residential + anonymous**. No
  amount of auth makes the datacenter cells pass.
- The gate is the IP, not the account: the *same video, same anonymous client*
  loads on residential and fails on datacenter.
- In the last row, with TV forced to be the first loading client **and** OAuth
  live, the error still comes from WEB/WEB_EMBEDDED/IOS — **TV never appears in
  the failed-client list**, because TV's "Metadata Support" is `None`: it
  returns nothing usable for the load, so the request falls through to the
  non-OAuth clients that hit the gate.

### The gated-video error, verbatim (datacenter, anonymous)

```
dev.lavalink.youtube.AllClientsFailedException: All clients failed to load the item.
  Client [WEB] failed: This video requires login.
  Client [WEB_EMBEDDED_PLAYER] failed: This video is unavailable
  Client [IOS] failed: Invalid status code for player api response: 400
  Client [ANDROID_VR] failed: This video requires login.
```

## 4. Test matrix — stream URL IP-binding

The second half of the two-node premise: can a datacenter node **stream** a URL
that a good IP **resolved**? We resolved Yonkers' audio URL on the residential
host (yt-dlp) and fetched it (ranged GET) from each IP.

Resolved URL contained: `...&ip=<residential IP, redacted>&expire=...` — the resolving IP is
embedded in the URL.

| Fetch origin | vs resolving IP | Result |
|---|---|---|
| Residential (`<residential IP, redacted>`) | same | ✅ `206 Partial Content`, 100 KB served |
| Datacenter (`3.234.215.213`), follow redirects | different | ❌ 2 redirects → **`403`**, 0 bytes |

**Conclusion:** `googlevideo` stream URLs are **hard-bound to the IP that
resolved them**. A URL resolved elsewhere cannot be streamed from a datacenter
IP. The resolve and the byte-fetch must share an egress IP.

## 5. Why — the youtube-source client model

Confirmed against the youtube-source README (client capability table) and the
observed behavior:

- **OAuth attaches to exactly one client: TV.** Every other client (WEB,
  WEBEMBEDDED, ANDROID, ANDROID_VR, IOS, MUSIC, …) is "OAuth: No".
- **TV's "Metadata Support" is `None`.** TV can do *playback* ("Age-restriction
  Support: With OAuth", "Playback requires sign-in") but cannot perform the
  *video metadata load* (`getPlayabilityStatus` / `loadTrackInfoFromInnertube`).
- The age-gated failure happens **at the load step**, which runs on the
  non-OAuth clients. So the OAuth token never touches the request that fails.
  There is no configuration that routes the gated load through OAuth — we tried
  making TV the first loading client with `videoLoading: true` and it changed
  nothing.
- **PoToken only applies to the WEB & WEBEMBEDDED clients**, and bgutil's
  PoToken did not satisfy YouTube from the datacenter IP for the gated video.
- The README's own note — *"you do not need a poToken if using OAuth, and vice
  versa"* — plus "this is NOT a silver bullet … worst case could get your
  account terminated" are consistent with what we measured.

## 6. What this means for the two-node split

`DESIGN-two-node-split.md` proposed: a **resolver** on proxy/IPv6 egress (OAuth
off) that absorbs the bot-flaggy search traffic, and a **streamer** on
datacenter IPs (OAuth on) that takes an **encoded-track handoff** and streams.

The findings refine its limits:

- The handoff is an **encoded track** (video id + metadata), not a resolved
  stream URL — which is correct, because a resolved URL is IP-bound (section 4)
  and could not be handed across IPs anyway.
- But that means the **streamer re-resolves the stream URL from its own
  datacenter IP** at play time. For **non-gated** content this works (the URL
  binds to the streamer's own IP and fetches fine). For **gated** content the
  streamer's own resolve hits the datacenter gate — and OAuth/PoToken don't
  clear it.
- Therefore **gated content cannot be served from a datacenter streamer at
  all**, by any combination tested. It needs **residential egress for both the
  resolve and the byte-fetch** (they can't be split), and for the strictest
  tracks **a signed-in account and a PoToken as well**.

This is also why cracktunes works today: the bot runs on a **residential IP**
(issue #398), doing resolve *and* stream from that one residential IP. Moving
YouTube onto a datacenter breaks exactly the step measured here.

## 7. Where each lever actually lands

| Lever | Fixes the datacenter gate? | Notes |
|---|---|---|
| **Donated OAuth account pool** | **Not alone** (necessary, not sufficient) | TV-only, playback-only; from a datacenter IP it never touches the gated load. Worst-case tracks need it alongside a PoToken and residential egress. Mechanism works. |
| **PoToken (bgutil)** | **Not alone** (necessary, not sufficient) | WEB/WEBEMBEDDED only. From a datacenter it did not clear the gate for Yonkers; worst-case tracks need it alongside an account and residential egress. Also helps bot-flagging/rate-limits. |
| **Datacenter IPv6 /64 rotation** (RoutePlanner) | **Unlikely** (untested) | Still datacenter reputation. Helps rate-limiting, not the reputation gate. |
| **Residential/mobile proxy egress carrying stream bytes** | **Not alone** (necessary, not sufficient) | The only thing proven to clear the IP gate, and enough on its own for some gated tracks (Yonkers). Must be clean and carry the media bytes, not just resolve. Worst-case tracks also need an account and a PoToken. |

## 8. Decision

- **Hold the donor-facing app (account-pool tasks 7–9) until residential
  egress exists.** Accounts are necessary but not sufficient: without a clean
  residential IP (and, for the strictest tracks, a PoToken) they cannot
  deliver age-gated tracks from a datacenter.
- **Keep the pool code.** Tasks 1–6 (the `pool/` service and the admin pool
  client) are complete, reviewed, and tested (110 pool tests, 188 admin tests)
  on branch `feat/account-pool`. The device-flow / lease / revoke mechanism is
  proven end-to-end against real Google, including the gate's bug fix (the
  device-flow poll returning HTTP 200 with `authorization_pending`).
- **If cloud YouTube is still wanted, add residential-proxy egress alongside
  the account pool and PoToken** — a pool of clean residential/mobile IPs
  that carries the stream, paired with signed-in accounts and bgutil's
  PoToken, so the worst case is covered. Datacenter IP rotation replaces none
  of them.

## 9. Not tested (honesty / next steps)

- **Which tracks need which combination, measured.** In this run Yonkers
  loaded anonymously on the residential host, a single sample. Operating
  experience is that it varies by track and that the worst case needs a
  signed-in account, a PoToken and a clean residential IP together, which is
  what the conclusion above rests on. A matrix of several gated tracks on
  residential, across OAuth on/off and PoToken on/off, would show how often
  each combination is required.
- **Datacenter IPv6 RoutePlanner** against the reputation gate. Inferred
  negative; not measured.
- **Residential-proxy egress carrying stream bytes** (the recommended
  direction). Not built.
- **End-to-end playback through a voice connection.** We used `loadtracks` +
  direct ranged URL fetch as a faithful proxy for load + stream.

## 10. Reproduction

```bash
# Resolve a gated video's stream URL on a residential host; note the ip= param:
yt-dlp -f bestaudio -g "https://www.youtube.com/watch?v=XSbZidsgMfw" | grep -oE 'ip=[0-9.]+'

# Fetch from the resolving IP (works) vs a datacenter IP (403):
curl -s -o /dev/null -r 0-100000 -w '%{http_code}\n' "<url>"            # residential -> 206
ssh admin@<datacenter> "curl -sL -o /dev/null -r 0-100000 -w '%{http_code}' '<url>'"  # -> 403

# Load probe on a datacenter Lavalink, reading the real cause:
curl -s -H "Authorization: $LAVALINK_PASSWORD" \
  "http://127.0.0.1:2333/v4/loadtracks?identifier=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3DXSbZidsgMfw" \
  | python3 -m json.tool   # -> causeStackTrace: "This video requires login."
```
