# CrowdSec for seekr

Edge banning for the **public** Caddy site only (see the repo's `Caddyfile`).

| File | Install to |
|---|---|
| `acquis.d/seekr.yaml` | `/etc/crowdsec/acquis.d/seekr.yaml` |
| `scenarios/seekr-login-bf.yaml` | `/etc/crowdsec/scenarios/seekr-login-bf.yaml` (put your public domain in its `target_fqdn` pattern first) |
| `scenarios/seekr-reset-bf.yaml` | `/etc/crowdsec/scenarios/seekr-reset-bf.yaml` (same domain edit) |
| `scenarios/seekr-reset-token-bf.yaml` | `/etc/crowdsec/scenarios/seekr-reset-token-bf.yaml` (same domain edit) |

```sh
cscli collections install crowdsecurity/caddy
sudo cp scenarios/seekr-*.yaml /etc/crowdsec/scenarios/   # then edit each target_fqdn
sudo systemctl reload crowdsec
cscli scenarios list | grep seekr          # seekr/http-login-bf, seekr/http-reset-bf,
                                           # seekr/http-reset-token-bf, all enabled
cscli metrics show acquisition             # seekr-access.log lines being read
```

Decisions are enforced by a bouncer. With Caddy on the host (or Docker
`network_mode: host`, which the Caddyfile requires), the stock
`crowdsec-firewall-bouncer` blocks banned IPs before they reach Caddy.

## What it bans

`seekr/http-login-bf` counts `POST /login` answered `401` or `429` on the
public hostname, per source IP: 6 inside the leak window is a ban. How long
the ban lasts is set by your profiles (`/etc/crowdsec/profiles.yaml`; the stock
profile bans for **4h**), not by the scenario: its `blackhole: 10m` only stops
the same IP from raising a second alert for 10 minutes. To give this scenario a
shorter ban, add a profile above the default that matches
`Alert.GetScenario() == 'seekr/http-login-bf'`.

The host and path are matched case-insensitively, with any port, query string
or percent-encoding allowed, because Caddy and seekr route them that way. An
exact compare let `Host: SEEKR.EXAMPLE.COM:443` or `POST /login?x=1` reach the
login form without ever being counted.

A `429` can come from the in-app *global* window (50 failures across all
usernames in 5 minutes), which every public sign-in hits while a spray is in
progress. A downloader who keeps retrying during a spray is counted, and can be
banned, like the sprayer. Counting `429` is still necessary: without it, a
guesser who sticks to one username gets 5 `401`s and then only `429`s, and the
bucket never overflows.

On the public site, a correct **admin/user** password is refused with the same
`401` as a wrong one (seekr's public listener admits downloaders only), so
someone holding a stolen admin password burns the same budget as a guesser,
and the page never confirms they had a valid password.

The stock caddy collection also brings `LePresidente/http-generic-401-bf`,
which counts any 401 on any host. It overlaps on the public site, which is
harmless. It is also the reason for the next section.

## Password reset abuse

Two more scenarios cover the forgot-password flow (only offered when mail is
configured, see the main README). Same loose host/path matching, same
`blackhole`, bans as long as your profiles say.

- `seekr/http-reset-bf` counts `POST /forgot-password` answered `429`. seekr
  answers every forgot request `200` with the same text whatever the account,
  so only the `429` carries a signal: the in-app window (30 requests per 15
  minutes for the whole public listener, not per IP) is full and this source
  keeps sending. Capacity 5, leak 2m: 6 inside the window is a ban. As with
  sign-in, a downloader who retries during a spray can be counted too.
- `seekr/http-reset-token-bf` counts `GET` and `POST /reset-password`
  answered `400`: a bad, used or expired token (the GET shows the
  invalid-link page), or a too-short / mismatched new password. GET counts
  because probing tokens by fetching the link works as well as submitting
  the form. Capacity 10, leak 2m, roomier than sign-in because a real user
  with a good link can mistype the new password a few times; a mail scanner
  re-fetching a link after it was used can add a count or two too, which is
  acceptable at that capacity. Tokens are 32 random bytes, so this caps the
  noise, not a realistic guess.

### Reset tokens in the access log

The emailed link is `GET /reset-password?token=...`, and Caddy's access log
records the request URI as sent, query string included. A token in a log
file works until it is used or expires (60 minutes), and the public log is
read by CrowdSec (and shared with its central API if you enable `context`).
The repo's `Caddyfile` masks it: its `seekr_access_log` snippet carries

```caddyfile
format filter {
	wrap json
	fields {
		request>headers>X-Api-Key replace REDACTED
		request>uri query {
			replace token REDACTED
		}
	}
}
```

If your deployed Caddyfile predates this, add the `request>uri query` block
and reload Caddy. Check with a dummy link:
`curl -s 'https://seekr.example.com/reset-password?token=canary' >/dev/null;
grep -c canary /var/log/caddy/seekr-access.log` should print 0. seekr's own
uvicorn access log already redacts the token, and the reset pages send
`Referrer-Policy: no-referrer`, so the token doesn't reach a `Referer` header
either. The token in the form POST rides in the body, which Caddy never logs.

## Why the private site is not acquired

The private (tailnet) site writes `/var/log/caddy/seekr-private-access.log`,
and **nothing here reads it**. That's deliberate:

- Tailscale ACLs gate that site; `bind` + the `remote_ip` guard in the
  Caddyfile keep the internet off it entirely.
- Its clients are your admins and users. Fed to CrowdSec, a few mistyped
  passwords would trip `http-generic-401-bf` (verified in a replay), and
  an admin's Library polling would eventually trip `http-crawl-non_statics`.
  Either one bans a tailnet address and locks an admin out, while stopping
  nobody.

If you want visibility there, read that log yourself. Don't add it to
acquisition.

## What leaves the box, and what could be turned against you

- **Central API sharing.** An enrolled or online CrowdSec sends each alert
  (attacker IP, scenario name, timestamps) to CrowdSec's central API. Custom
  scenarios like this one are shared by default. Request context (hostname,
  path, user agent) goes only if the console's `context` sharing is on. Check
  with `cscli console status`, and use `cscli console disable custom` /
  `disable context` if you'd rather keep them local. The private hostname
  and tailnet addresses never reach CrowdSec at all, because the private log
  isn't acquired.
- **The API key isn't in the logs.** Caddy redacts `Cookie`,
  `Set-Cookie` and `Authorization` by default, but logged `X-API-Key` in plain
  text. The Caddyfile's `seekr_access_log` filter masks it in both logs.
  Re-check after a Caddy upgrade: `grep -c "$SEEKR_API_KEY" /var/log/caddy/seekr*.log`
  should print 0 for every file.
- **No framing other IPs.** Bans key on Caddy's `client_ip`, which is the TCP
  peer because the Caddyfile sets no `trusted_proxies`. Don't add one with
  broad ranges: then a forged `X-Forwarded-For` picks whose IP gets banned,
  and a ban on your own home IP also drops Tailscale's direct path to this
  host (it falls back to DERP relays).

## Verified

Replayed against `crowdsecurity/crowdsec:latest` with the caddy collection
(2026-10-07): eight failed public sign-ins from one IP produced
`performed 'seekr/http-login-bf' (6 events over 10s)`. The same pattern sent
to the private hostname, GETs of `/login`, and successful `303` sign-ins did
not trigger this scenario. After loosening the host/path match (same image,
same day), `Host: SEEKR.EXAMPLE.COM:443`, `/login?x=1` and `/%6Cogin` are
counted and a burst of them overflows; the private hostname, `/loginx`,
`/login/`, GETs and `303`s still are not.
