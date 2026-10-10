"""Build the live-drive corpus: real releases from the MusicBrainz mirror (via the
forwarder), written as silent MP3s with the release's exact track lengths and
real tags. Categories exercise the paths the new plugins touch.

    python build_corpus.py <out_dir>

Writes <out_dir>/<category>/<Artist - Album (Year)>/NN title.mp3 and
<out_dir>/manifest.json (what each album really is, and how it was tagged).
"""
import json
import os
import random
import re
import sys
import time
import urllib.parse
import urllib.request

import mediafile

MB = "http://100.64.10.3:5001/ws/2"
UA = "seekr-test/2.0 (beets live drive)"
FRAME = bytes([0xFF, 0xF3, 0x18, 0xC0]) + bytes(32)  # MPEG-2 L3 8 kbps 16 kHz mono, 36 ms

SEEDS = {
    "clean": [
        ("Nirvana", "Nevermind"), ("Radiohead", "OK Computer"), ("Daft Punk", "Discovery"),
        ("Portishead", "Dummy"), ("Massive Attack", "Mezzanine"), ("Björk", "Homogenic"),
        ("Pink Floyd", "The Dark Side of the Moon"), ("Fleetwood Mac", "Rumours"),
        ("Michael Jackson", "Thriller"), ("Miles Davis", "Kind of Blue"),
        ("The Beatles", "Abbey Road"), ("Kraftwerk", "Computer World"),
        ("Aphex Twin", "Selected Ambient Works 85-92"),
        ("Boards of Canada", "Music Has the Right to Children"),
        ("The Prodigy", "The Fat of the Land"), ("Amy Winehouse", "Back to Black"),
        ("Arcade Fire", "Funeral"), ("LCD Soundsystem", "Sound of Silver"),
        ("Sigur Rós", "Ágætis byrjun"), ("Kendrick Lamar", "To Pimp a Butterfly"),
        ("Air", "Moon Safari"), ("Bonobo", "Black Sands"), ("Burial", "Untrue"),
        ("Moderat", "II"),
    ],
    "mbid": [
        ("Radiohead", "In Rainbows"), ("Queen", "A Night at the Opera"),
        ("David Bowie", "Low"), ("Beck", "Odelay"), ("Blur", "Parklife"),
        ("Röyksopp", "Melody A.M."),
    ],
    "degraded": [
        ("Coldplay", "Parachutes"), ("Oasis", "Definitely Maybe"),
        ("The Strokes", "Is This It"), ("Moby", "Play"), ("Gorillaz", "Demon Days"),
        ("Tame Impala", "Currents"),
    ],
    "va": [
        ("Various Artists", "Pulp Fiction: Music From the Motion Picture"),
        ("Various Artists", "Trainspotting: Music From the Motion Picture"),
    ],
    "multidisc": [
        ("The Beatles", "The Beatles"), ("Pink Floyd", "The Wall"),
    ],
    # fastart: spelt differently on iTunes ("&", "+", EP, punctuation), where
    # fetchart's exact test missed and it took iTunes' first result.
    "artnames": [
        ("Simon & Garfunkel", "Bridge Over Troubled Water"), ("Bon Iver", "Blood Bank"),
        ("Florence + the Machine", "Lungs"), ("The xx", "xx"),
        ("Arctic Monkeys", "Who the Fuck Are Arctic Monkeys?"),
        ("Earth, Wind & Fire", "I Am"),
    ],
    # fastart: albums from the music server's 2026-10-09 import, where art
    # coverage depends on the country's own iTunes store and the smaller sources.
    "intl": [
        ("Leevi and the Leavings", "Suuteleminen kielletty"), ("Estopa", "Allenrok"),
        ("Shy’m", "Héros"), ("Louise", "Elbow Beach"), ("Francis Lalanne", "Tendresses"),
        ("Jeroen van der Boom", "Overal waar ik ga"), ("サニーデイ・サービス", "MUGEN"),
        ("Алёна Апина", "Лимита"), ("Middle of the Road", "A New Chapter"),
        ("Lucio Battisti", "Le origini, volume 1"), ("Voice of the Beehive", "Sex & Misery"),
        ("Laban", "Caught by Surprise"), ("Malika Ayane", "E se poi"),
        ("Alexia", "Ale & c."),
    ],
    # fastart: files carrying a front cover, as Soularr's downloads often do. A
    # flat colour per album (EMBEDDED_COLOURS), so a run shows whose art it kept.
    "embedded": [
        ("Underworld", "Second Toughest in the Infants"), ("Orbital", "Orbital 2"),
        ("Leftfield", "Leftism"), ("The Chemical Brothers", "Dig Your Own Hole"),
    ],
}
EMBEDDED_COLOURS = [(250, 0, 0), (0, 250, 0), (0, 0, 250), (250, 250, 0)]


def cover_png(colour):
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (600, 600), colour).save(buf, "PNG")
    return buf.getvalue()


def get(path, **params):
    params["fmt"] = "json"
    url = f"{MB}/{path}?{urllib.parse.urlencode(params)}"
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except Exception as exc:
            if attempt == 3:
                raise
            print(f"  retry {url}: {exc}", file=sys.stderr)
            time.sleep(2)


def lucene(s):
    return re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])', r"\\\1", s)


def pick_release(artist, album, want_discs):
    q = f'release:"{lucene(album)}" AND status:official AND format:CD'
    if artist != "Various Artists":
        q += f' AND artist:"{lucene(artist)}"'
    found = get("release", query=q, limit=25).get("releases", [])
    for rel in found:
        if int(rel.get("score", 0)) < 90:
            continue
        discs = [m for m in rel.get("media", []) if m.get("format") == "CD"]
        if len(discs) != len(rel.get("media", [])) or len(discs) != want_discs:
            continue
        full = get(f"release/{rel['id']}", inc="recordings artist-credits release-groups")
        tracks = [t for m in full["media"] for t in m.get("tracks", [])]
        if tracks and all(t.get("length") for t in tracks):
            return full
    return None


def credit(ac):
    return "".join(c["name"] + c.get("joinphrase", "") for c in ac)


def safe(name):
    return re.sub(r'[<>:"/\\|?*]', "_", name).strip(" .")


def write_mp3(path, seconds):
    with open(path, "wb") as fh:
        fh.write(FRAME * max(1, round(seconds / 0.036)))


def garble(title, rng):
    words = title.split()
    if len(words) > 1:
        rng.shuffle(words)
        return " ".join(words)
    return title[::-1]


def main(out):
    rng = random.Random(20261009)
    manifest = []
    for category, seeds in SEEDS.items():
        for artist, album in seeds:
            discs = 2 if category == "multidisc" else 1
            rel = pick_release(artist, album, discs)
            if rel is None:
                print(f"SKIP {category}: {artist} - {album}: no usable release")
                continue
            albumartist = credit(rel["artist-credit"])
            year = (rel.get("date") or "")[:4]
            folder = os.path.join(out, category, safe(f"{albumartist} - {rel['title']}"
                                                      + (f" ({year})" if year else "")))
            os.makedirs(folder, exist_ok=True)
            tag_album = rel["title"]
            if category == "degraded":
                # A misspelt album title: no exact search hit, still a findable album.
                tag_album = tag_album.replace("e", "a", 1) + " (Deluxe)"
            tracks_out = []
            all_tracks = [(m["position"], t) for m in rel["media"] for t in m["tracks"]]
            garbled = set(rng.sample(range(len(all_tracks)), k=min(2, len(all_tracks)))) \
                if category == "degraded" else set()
            for i, (disc, t) in enumerate(all_tracks):
                seconds = t["length"] / 1000.0
                title = t["title"]
                if i in garbled:
                    title = garble(title, rng)
                    seconds += rng.choice((-14, 14))
                path = os.path.join(folder, f"{disc}-{t['position']:02d} {safe(title)[:80]}.mp3")
                write_mp3(path, seconds)
                f = mediafile.MediaFile(path)
                f.title = title
                f.artist = credit(t["artist-credit"])
                f.albumartist = albumartist
                f.album = tag_album
                f.track = t["position"]
                f.tracktotal = len([1 for m in rel["media"] if m["position"] == disc
                                    for _ in m["tracks"]])
                f.disc = disc
                f.disctotal = len(rel["media"])
                if year:
                    f.year = int(year)
                if category == "va":
                    f.comp = True
                if category == "embedded":
                    colour = EMBEDDED_COLOURS[seeds.index((artist, album)) % 4]
                    f.images = [mediafile.Image(cover_png(colour),
                                                type=mediafile.ImageType.front)]
                if category == "mbid":
                    f.mb_albumid = rel["id"]
                    f.mb_trackid = t["recording"]["id"]
                    f.mb_releasetrackid = t["id"]
                f.save()
                tracks_out.append({"file": os.path.basename(path), "title": t["title"],
                                   "recording": t["recording"]["id"],
                                   "garbled": i in garbled})
            manifest.append({"category": category, "folder": os.path.relpath(folder, out),
                             "release": rel["id"], "release_group": rel["release-group"]["id"],
                             "albumartist": albumartist, "album": rel["title"],
                             "tagged_album": tag_album, "year": year,
                             "tracks": tracks_out})
            print(f"{category:9} {len(tracks_out):3} tracks  {albumartist} - {rel['title']}"
                  f"  [{rel['id']}]")
    with open(os.path.join(out, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=1, ensure_ascii=False)
    print(f"{len(manifest)} albums, {sum(len(a['tracks']) for a in manifest)} tracks")


if __name__ == "__main__":
    main(sys.argv[1])
