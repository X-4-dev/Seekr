"""Seed a throwaway Seekr instance for the player / boost-shell drive.

Unlike the rest of the browser-driven tests here, this pair does NOT need the
docker stack: it builds its own DB and music root in a scratch directory and
is driven on the HOST against system Edge. That is deliberate — the three
defects it covers live in `login.html`, `base.html` and `player.js`, none of
which needs a collection, a source API or slskd, and a self-contained
instance is what makes the pre-fix control run (see test_player_shell.py)
cheap enough to actually do.

The audio is generated, not sampled: three real 30-second WAVs, because the
player's progress bar can only be tested against audio that actually decodes
and advances `currentTime`.

    ./.venv/Scripts/python.exe test-environment/e2e-harness/seed_player_scratch.py <dir>

Then start the server against it. Neither env var below is optional:
SEEKR_INSECURE_COOKIES=1 because the session cookie is otherwise `Secure` and
a plain-http client drops it (every request then 303s to /login and you get
HTTP 200 with the sign-in page body -- see the `verify` skill), and
SEEKR_API_KEY because startup ABORTS without it
("JSON API is unauthenticated", RuntimeError from _assert_api_protected).

    SEEKR_DB_PATH=<dir>/seekr.db SEEKR_API_KEY=verifykey \\
      SEEKR_INSECURE_COOKIES=1 SEEKR_SESSION_SECRET=verifysecret \\
      ./.venv/Scripts/python.exe -m uvicorn main:app --host 127.0.0.1 --port 8765
"""
import math
import struct
import sys
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import db as dbmod                                    # noqa: E402
from webauth import ROLE_ADMIN, ROLE_DOWNLOADER, hash_password  # noqa: E402

USERNAME = "admin"
PASSWORD = "test-password"
ARTIST = "Portishead"
ALBUM_REL = "Portishead/Dummy (1994)"
TRACKS = ["01 Mysterons.wav", "02 Sour Times.wav", "03 Strangers.wav"]
DL_USERNAME = "dl"
# Albums 2 and 3 are short: the v2 checks (test_player_v2.py) wait on
# `ended` to drive loop and auto-continue, and 30 s tracks would make each of
# those checks take minutes.
SHORT_S = 4.0


def make_wav(path: Path, seconds: float = 30.0, freq: float = 220.0) -> None:
    """A real, decodable mono WAV. The drive needs audio that genuinely
    plays: `timeupdate` is what writes the progress bar, and it only fires
    while `currentTime` is advancing."""
    path.parent.mkdir(parents=True, exist_ok=True)
    rate = 8000
    with wave.open(str(path), "w") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(
            struct.pack("<h", int(12000 * math.sin(2 * math.pi * freq * i / rate)))
            for i in range(int(rate * seconds))
        ))


def add_short_album(d, music: Path, artist_id: int, artist_name: str,
                    title: str, year: int, rel: str,
                    names: list[str]) -> int:
    """An owned, scanned and indexed album of SHORT_S-second WAVs."""
    rows = d.upsert_local_albums(artist_id, [
        {"title": title, "year": year, "path": rel, "release_type": "Album"}])
    album_id = rows[0]["id"]
    d.set_owned_bulk([(album_id, rel)])
    files = []
    for i, name in enumerate(names):
        path = music / rel / name
        make_wav(path, seconds=SHORT_S, freq=330.0 + 90 * i)
        st = path.stat()
        files.append((name, st.st_size, st.st_mtime))
    d.set_album_files_bulk([(album_id, files)])
    d.set_album_track_tags_bulk([(album_id, [
        (name, Path(name).stem[3:], artist_name, 1, i + 1, int(SHORT_S))
        for i, name in enumerate(names)])])
    return album_id


def main(scratch: Path) -> int:
    scratch.mkdir(parents=True, exist_ok=True)
    db_path = scratch / "seekr.db"
    music = scratch / "music"

    # Start clean, WAL siblings included -- a half-dropped DB is the kind of
    # thing that reads as a code defect in the drive output.
    for p in (db_path, Path(str(db_path) + "-wal"), Path(str(db_path) + "-shm")):
        if p.exists():
            p.unlink()

    d = dbmod.Database(str(db_path))
    d.init()
    d.create_user(USERNAME, hash_password(PASSWORD), ROLE_ADMIN, "Admin")

    artist_id, _ = d.add_local_artist(ARTIST)
    rows = d.upsert_local_albums(artist_id, [
        {"title": "Dummy", "year": 1994, "path": ALBUM_REL,
         "release_type": "Album"}])
    album_id = rows[0]["id"]
    d.set_owned_bulk([(album_id, ALBUM_REL)])

    for i, name in enumerate(TRACKS):
        make_wav(music / ALBUM_REL / name, seconds=30.0, freq=220.0 + 60 * i)

    files = []
    for name in TRACKS:
        st = (music / ALBUM_REL / name).stat()
        files.append((name, st.st_size, st.st_mtime))
    d.set_album_files_bulk([(album_id, files)])
    # Indexed (m041) so the queue rows carry real titles and durations.
    d.set_album_track_tags_bulk([(album_id, [
        (TRACKS[0], "Mysterons", ARTIST, 1, 1, 30),
        (TRACKS[1], "Sour Times", ARTIST, 1, 2, 30),
        (TRACKS[2], "Strangers", ARTIST, 1, 3, 30),
    ])])

    # Player v2 (spec 2026-09-24): a second album by the same artist, so
    # auto-continue has a "next by year"; a similar artist with one album,
    # so it has somewhere to go when the discography runs out; and a
    # downloader, because a save that 403s for non-admins is the bug class
    # this player has shipped before.
    second = add_short_album(d, music, artist_id, ARTIST, "Portishead", 1997,
                             "Portishead/Portishead (1997)",
                             ["01 Cowboys.wav", "02 All Mine.wav"])
    other_id, _ = d.add_local_artist("Massive Attack")
    third = add_short_album(d, music, other_id, "Massive Attack", "Mezzanine",
                            1998, "Massive Attack/Mezzanine (1998)",
                            ["01 Angel.wav", "02 Teardrop.wav"])
    d.replace_artist_similar(artist_id,
                             [{"name": "Massive Attack", "mbid": None}])
    d.create_user(DL_USERNAME, hash_password(PASSWORD), ROLE_DOWNLOADER,
                  "Downie")

    # A DB-override setting, which beats the env var -- see the verify skill.
    d.set_setting("config.SEEKR_MUSIC_ROOT", str(music))

    print(f"db        : {db_path}")
    print(f"music     : {music}")
    print(f"artist_id : {artist_id}")
    print(f"album_id  : {album_id}")
    print(f"login     : {USERNAME} / {PASSWORD}")
    print(f"album ids : {album_id} Dummy, {second} Portishead, {third} Mezzanine")
    print(f"downloader: {DL_USERNAME} / {PASSWORD}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        raise SystemExit(2)
    raise SystemExit(main(Path(sys.argv[1])))
