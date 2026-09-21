"""The Add box's parser, and the one guard that makes it safe.

Artist, release and album ids are different id spaces that OVERLAP. A pasted
release URL matched by a lazy `/(\\d+)/` does not fail — it resolves to a
real artist, with a real name and a real thumbnail, and the operator adds the
wrong discography with nothing on screen to suggest it. Half the tests below
exist for that one failure mode.
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

import artistquery
import sourcelookup
from artistquery import SourceRef, parse_artist_query
from sourcelookup import InvalidSourceId
from sources import SourceUnavailable

_MBID = "5b11f4ce-a62d-471e-81fc-a69a8278c7da"


class NameQueryTest(unittest.TestCase):
    """None means 'this is a name' and the caller runs the search cascade."""

    def test_an_ordinary_name(self):
        self.assertIsNone(parse_artist_query("Nirvana"))

    def test_a_bare_integer_is_a_name_not_an_id(self):
        # Valid on BOTH Discogs and Deezer, and also a band: 1975, 311, 10cc.
        # Nothing in the string picks a winner, so the box does not guess.
        self.assertIsNone(parse_artist_query("1975"))
        self.assertIsNone(parse_artist_query("125246"))

    def test_a_name_containing_a_colon_is_still_a_name(self):
        self.assertIsNone(
            parse_artist_query("Godspeed You! Black Emperor: Lift Your Skinny"))

    def test_empty_and_whitespace(self):
        self.assertIsNone(parse_artist_query(""))
        self.assertIsNone(parse_artist_query("   "))
        self.assertIsNone(parse_artist_query(None))


class BareMbidTest(unittest.TestCase):
    def test_a_bare_uuid_needs_no_prefix(self):
        # Nothing else typeable into this box looks like a UUID, and this is
        # the form that arrives by paste from a beets tag.
        self.assertEqual(parse_artist_query(_MBID),
                         SourceRef("musicbrainz", _MBID))

    def test_case_and_surrounding_whitespace_are_tolerated(self):
        self.assertEqual(parse_artist_query(f"  {_MBID.upper()}  "),
                         SourceRef("musicbrainz", _MBID))


class PrefixTest(unittest.TestCase):
    def test_every_musicbrainz_spelling(self):
        for prefix in ("mb", "mbid", "musicbrainz", "MB", "MusicBrainz"):
            with self.subTest(prefix=prefix):
                self.assertEqual(parse_artist_query(f"{prefix}:{_MBID}"),
                                 SourceRef("musicbrainz", _MBID))

    def test_discogs_and_deezer(self):
        self.assertEqual(parse_artist_query("discogs:125246"),
                         SourceRef("discogs", "125246"))
        self.assertEqual(parse_artist_query("deezer:1424"),
                         SourceRef("deezer", "1424"))

    def test_whitespace_around_the_colon(self):
        self.assertEqual(parse_artist_query("deezer : 1424"),
                         SourceRef("deezer", "1424"))

    def test_a_malformed_payload_refuses_it_does_not_fall_back_to_a_name(self):
        # Searching Discogs for the literal string "discogs:abc" and rendering
        # the noise is worse than a refusal. The prefix is a statement of
        # intent; honour it or say why not.
        for query in ("discogs:abc", "deezer:12.5", "mb:not-a-uuid",
                      "discogs:", "deezer:12abc"):
            with self.subTest(query=query):
                with self.assertRaises(InvalidSourceId):
                    parse_artist_query(query)


class UrlTest(unittest.TestCase):
    def test_musicbrainz(self):
        self.assertEqual(
            parse_artist_query(f"https://musicbrainz.org/artist/{_MBID}"),
            SourceRef("musicbrainz", _MBID))

    def test_musicbrainz_with_a_trailing_path_or_query(self):
        for suffix in ("/aliases", "/releases?page=2", "#discography"):
            with self.subTest(suffix=suffix):
                self.assertEqual(
                    parse_artist_query(
                        f"https://musicbrainz.org/artist/{_MBID}{suffix}"),
                    SourceRef("musicbrainz", _MBID))

    def test_discogs_slug_ending_in_a_number(self):
        # "125246-Savage-2": the id is 125246. A capture that is not anchored
        # immediately after artist/ takes the disambiguating "2".
        self.assertEqual(
            parse_artist_query(
                "https://www.discogs.com/artist/125246-Savage-2"),
            SourceRef("discogs", "125246"))

    def test_locale_segments(self):
        self.assertEqual(
            parse_artist_query("https://www.deezer.com/en/artist/1424"),
            SourceRef("deezer", "1424"))
        self.assertEqual(
            parse_artist_query("https://www.discogs.com/de/artist/125246"),
            SourceRef("discogs", "125246"))

    def test_bare_host_without_a_scheme(self):
        self.assertEqual(parse_artist_query("deezer.com/artist/1424"),
                         SourceRef("deezer", "1424"))


class WrongEntityTest(unittest.TestCase):
    """THE guard. A release URL must never resolve to an artist."""

    def test_a_release_or_album_url_is_refused_by_name(self):
        for query in (
            "https://www.discogs.com/release/125246-Some-Album",
            "https://www.discogs.com/master/21070",
            f"https://musicbrainz.org/release-group/{_MBID}",
            f"https://musicbrainz.org/release/{_MBID}",
            "https://www.deezer.com/en/album/1424",
            "https://www.deezer.com/track/1424",
        ):
            with self.subTest(query=query):
                with self.assertRaises(InvalidSourceId):
                    parse_artist_query(query)

    def test_the_refusal_names_what_it_actually_is(self):
        with self.assertRaises(InvalidSourceId) as caught:
            parse_artist_query("https://www.discogs.com/release/125246")
        self.assertIn("release", str(caught.exception).lower())
        self.assertIn("Discogs", str(caught.exception))

    def test_a_recognised_host_that_parses_to_nothing_is_refused(self):
        # An API URL, a search page, a bare homepage: the host is a statement
        # of intent, so falling through to a name search on the URL text is
        # never the right answer.
        for query in ("https://musicbrainz.org/ws/2/artist/" + _MBID,
                      "https://www.discogs.com/search?q=savage",
                      "https://www.deezer.com/"):
            with self.subTest(query=query):
                with self.assertRaises(InvalidSourceId):
                    parse_artist_query(query)

    def test_an_artist_url_carrying_an_unusable_id_is_refused(self):
        with self.assertRaises(InvalidSourceId):
            parse_artist_query("https://musicbrainz.org/artist/not-a-uuid")
        with self.assertRaises(InvalidSourceId):
            parse_artist_query("https://www.discogs.com/artist/Savage")

    def test_a_lookalike_host_is_not_that_source(self):
        # "discogs.com/" as a bare substring also matches evil-discogs.com,
        # and the id it yields resolves to a REAL artist on the REAL Discogs
        # — the same silent-wrong-artist failure as a release URL, reached
        # from the other side. The host must start where a host can start.
        for query in ("https://evil-discogs.com/artist/1",
                      "https://notdeezer.com/artist/1",
                      "http://musicbrainz.org.example.invalid/artist/"
                      "5b11f4ce-a62d-471e-81fc-a69a8278c7da"):
            with self.subTest(query=query):
                self.assertIsNone(parse_artist_query(query))

    def test_a_name_that_merely_mentions_a_host_is_still_a_name(self):
        self.assertIsNone(parse_artist_query("Songs about discogs.com/artist/1"))

    def test_subdomains_and_a_missing_scheme_still_resolve(self):
        for query in ("https://www.discogs.com/artist/125246",
                      "discogs.com/artist/125246",
                      "www.discogs.com/artist/125246"):
            with self.subTest(query=query):
                self.assertEqual(parse_artist_query(query),
                                 SourceRef("discogs", "125246"))

    def test_a_link_wrapped_in_another_urls_query_still_resolves(self):
        # How a link arrives when it is copied out of a search result rather
        # than off the artist's own page. The artist it names is the one the
        # operator meant, so this one is matched on purpose.
        self.assertEqual(
            parse_artist_query(
                "https://www.example.com/url?q=https://www.discogs.com/"
                "artist/125246"),
            SourceRef("discogs", "125246"))

    def test_a_wrapped_link_with_the_wrapper_s_own_parameters_still_resolves(
            self):
        # The shape that actually arrives: a redirector never carries only
        # the one parameter. An id segment that ran on past `&` into `sa=U`
        # matched no id at all, so the case the test above exists to support
        # was refused for every real paste.
        self.assertEqual(
            parse_artist_query(
                "https://www.example.com/url?q=https://www.discogs.com/"
                "artist/125246&sa=U&ved=2ahUKEwi"),
            SourceRef("discogs", "125246"))
        self.assertEqual(
            parse_artist_query(
                f"https://www.example.com/url?q=https://musicbrainz.org/"
                f"artist/{_MBID}&sa=U"),
            SourceRef("musicbrainz", _MBID))

    def test_a_refusal_only_names_the_entity_when_it_is_one(self):
        # Discogs' legacy URL form puts the title first, so the slug lands in
        # the entity group: "That's a Discogs savage-tonight page" describes
        # nothing the operator can act on. Still refused either way -- this
        # pins the wording, not the guard.
        with self.assertRaises(InvalidSourceId) as caught:
            parse_artist_query(
                "https://www.discogs.com/Savage-Tonight/master/21070")
        self.assertNotIn("savage-tonight", str(caught.exception).lower())
        self.assertIn("doesn't look like a Discogs artist page",
                      str(caught.exception))

    def test_a_real_entity_is_still_named(self):
        with self.assertRaises(InvalidSourceId) as caught:
            parse_artist_query("https://www.discogs.com/master/21070")
        self.assertIn("master", str(caught.exception))

    def test_a_numeric_id_is_normalised_so_the_refusal_echoes_what_ran(self):
        # The ref's id is echoed in "Discogs has no artist X" while the lookup
        # goes out as int(X); un-normalised the two disagree.
        self.assertEqual(parse_artist_query("discogs:0125246"),
                         SourceRef("discogs", "125246"))
        self.assertEqual(
            parse_artist_query("https://www.deezer.com/artist/0001424"),
            SourceRef("deezer", "1424"))

    def test_a_locale_carrying_a_region_tag_still_resolves(self):
        # Discogs' language segments are not all two letters.
        self.assertEqual(
            parse_artist_query("https://www.discogs.com/zh-CN/artist/125246"),
            SourceRef("discogs", "125246"))


class LabelTest(unittest.TestCase):
    def test_the_three_display_names(self):
        self.assertEqual(artistquery.label("musicbrainz"), "MusicBrainz")
        self.assertEqual(artistquery.label("discogs"), "Discogs")
        self.assertEqual(artistquery.label("deezer"), "Deezer")

    def test_an_unknown_source_titlecases_rather_than_raising(self):
        # This mapping feeds a badge on a rendered page; an unexpected source
        # string must degrade to something readable, not 500 the partial.
        self.assertEqual(artistquery.label("bandcamp"), "Bandcamp")
        self.assertEqual(artistquery.label(""), "")


class _Sources:
    """Only ever reached through sourcelookup, which the tests patch."""


class LookupArtistTest(unittest.TestCase):
    def test_a_hit_becomes_a_result_row(self):
        found = {"id": 125246, "name": "Savage (2)", "thumb": "t.jpg",
                 "detail_parts": []}
        with patch.object(sourcelookup, "discogs_artist",
                          return_value=found) as lookup:
            row = artistquery.lookup_artist(
                _Sources(), SourceRef("discogs", "125246"))
        self.assertEqual(row, {
            "source": "discogs", "source_artist_id": "125246",
            "name": "Savage (2)", "thumb": "t.jpg", "detail_parts": [],
        })
        # Numeric sources take an int id, the way sourcelookup declares them.
        self.assertEqual(lookup.call_args.args[1], 125246)

    def test_the_id_comes_from_the_body_not_from_what_was_typed(self):
        # A source that answers an alias or a merged record normalises itself
        # into the Add form, so the artist is stored under the id the source
        # actually uses.
        found = {"id": "canonical-id", "name": "Nirvana", "thumb": None,
                 "detail_parts": ["Group"]}
        with patch.object(sourcelookup, "musicbrainz_artist",
                          return_value=found):
            row = artistquery.lookup_artist(
                _Sources(), SourceRef("musicbrainz", _MBID))
        self.assertEqual(row["source_artist_id"], "canonical-id")

    def test_a_miss_is_none(self):
        with patch.object(sourcelookup, "deezer_artist", return_value=None):
            self.assertIsNone(artistquery.lookup_artist(
                _Sources(), SourceRef("deezer", "1424")))

    def test_an_outage_propagates_rather_than_reading_as_a_miss(self):
        # The whole point of sourcelookup's get_strict contract. Swallowing
        # this here would tell the operator their id is wrong when the source
        # is merely down.
        with patch.object(sourcelookup, "deezer_artist",
                          side_effect=SourceUnavailable("down")):
            with self.assertRaises(SourceUnavailable):
                artistquery.lookup_artist(
                    _Sources(), SourceRef("deezer", "1424"))

    def test_missing_presentation_keys_default_rather_than_raising(self):
        with patch.object(sourcelookup, "deezer_artist",
                          return_value={"id": 1, "name": "Bare"}):
            row = artistquery.lookup_artist(
                _Sources(), SourceRef("deezer", "1"))
        self.assertIsNone(row["thumb"])
        self.assertEqual(row["detail_parts"], [])
