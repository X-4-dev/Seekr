# Seekr

[![tests](https://github.com/X-4-dev/Seekr/actions/workflows/test.yml/badge.svg)](https://github.com/X-4-dev/Seekr/actions/workflows/test.yml)

Seekr is a self-hosted system for building and running a music library. It tracks the artists you
follow, lists the albums you're missing, downloads them from Soulseek, masters, tags and files them,
and lets you play the result in the browser.

**Built with [Claude Code](https://claude.com/claude-code)**: see [How it was built](#how-it-was-built).

![An artist page with owned and wanted albums](docs/screenshots/artist.png)

<details>
<summary>More screenshots</summary>

![The library](docs/screenshots/library.png)
![The queue of wanted albums](docs/screenshots/queue.png)

The artists shown are made up.
</details>

## How it fits together

```mermaid
flowchart LR
    A[Discogs, MusicBrainz, Deezer] -->|through the IP rotator| B[Seekr]
    B -->|wanted albums| C[Soularr]
    C -->|Soulseek downloads| D[Platinum Notes pipeline]
    D -->|mastered audio| E[Autotag: beets, genres, lyrics]
    E --> F[Music library]
    F -->|collection scan| B
```

Each part is optional. Seekr also works on its own as a collection tracker.

| Part | What it does |
|---|---|
| **Seekr** (top level) | Merges discographies from three sources, tells apart artists who share a name, scans your collection, and shows what you own and what's missing. Web interface, JSON API, user accounts, in-browser player |
| **[Soularr](soularr/README.md)** | Downloads wanted albums from Soulseek through slskd. Picks the best peer, replaces stalled transfers, answers peers' chat captchas and imports with beets. Several instances can share one queue |
| **[IP rotator](tools/ip-rotator/README.md)** | Spreads requests over up to 15 IP addresses, so a large sync isn't held to one address's rate limit. Monitors WireGuard VPN endpoints, ranks them and swaps out failing ones |
| **[Platinum Notes pipeline](tools/pn-pipeline/README.md)** | Collects finished albums from the download servers, masters them in batches on Windows and sends them back |
| **[Autotag](tools/music-server-scripts/autotag/README.md)** | Tags genres, imports into beets, fetches lyrics and tells Seekr what to scan |
| **[beets plugins](tools/beets-plugs/README.md)** | Faster metadata lookups, safer imports, and lyrics from several sources |
| **[MusicBrainz forwarder](forwarder/README.md)** | Answers MusicBrainz requests from a private mirror and sends only the rest to the public service |
| **[LRCLIB mirror](tools/lrclib-server/README.md)** | A private copy of the LRCLIB lyrics database, for tagging a large library |
| **[Collection agent](collection-agent/README.md)** | Lets Seekr scan and play a library stored on another machine |

## Quick start

You need Docker and a free [Discogs token](https://www.discogs.com/settings/developers).

```bash
git clone https://github.com/X-4-dev/Seekr.git
cd Seekr
cp env.example .env
mkdir data                    # on Linux, user id 1000 must be able to write to it
```

In `.env`, set:

| Setting | Value |
|---|---|
| `DISCOGS_TOKEN` | Your Discogs token |
| `SEEKR_API_KEY` | A long random string, for example from `openssl rand -base64 36` |
| `SEEKR_UI_PASSWORD` | The password for the `admin` account |
| `SEEKR_INSECURE_COOKIES` | `1`, only for testing without HTTPS |

Then start it and open <http://localhost:8000/ui>:

```bash
docker compose up -d --build
```

The [manual](docs/manual.md) covers every setting, the API, deployment and troubleshooting.

`test-environment/` is a Docker stack for testing Seekr and Soularr together.

## Tests

```bash
python -m venv .venv
. .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
python -m pytest
```

The tests need no network access. `soularr/` and `tools/ip-rotator/` have their own suites, which
also run on GitHub.

## How it was built

The code was written by [Claude Code](https://claude.com/claude-code), Anthropic's coding agent.
X-4-dev directed the work and decided what to build. `soularr/` started as a fork of
[mrusse/soularr](https://github.com/mrusse/soularr), whose authors wrote the original.

The commit history shows how it was developed. Internal notes and private details were removed from
it before publishing.

## License

[MIT](LICENSE), except `soularr/`, which is [GPL-3.0](soularr/LICENSE) like the project it was forked
from. Bundled third-party code is listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
