"""tools/port_config.py: porting an existing config onto a newer example."""

import os

import pytest

from tools import port_config as pc


def port(fmt, current, example):
    report = pc.Report(fmt)
    out = pc.merge(fmt, current.split("\n"), example.split("\n"), report)
    return "\n".join(out), report


# --------------------------------------------------------------------------- env

ENV_EXAMPLE = """\
# header
DISCOGS_TOKEN=
# doc for a
A=1
# NEW_KEY docs
NEW_KEY=default
# OPTIONAL_KEY=
# trailing docs"""


def test_env_overwrites_existing_and_leaves_new_keys():
    out, r = port("env", "DISCOGS_TOKEN=secret\nA=5\n", ENV_EXAMPLE)
    assert "DISCOGS_TOKEN=secret" in out
    assert "\nA=5\n" in out
    assert "NEW_KEY=default" in out
    assert "# doc for a" in out and "# trailing docs" in out
    assert [p for p, _, _ in r.new] == [("NEW_KEY",)]


def test_env_value_set_to_blank_in_current_still_wins():
    out, _ = port("env", "A=\n", ENV_EXAMPLE)
    assert "\nA=\n" in out and "A=1" not in out


def test_env_commented_example_gets_value_under_it():
    out, r = port("env", "OPTIONAL_KEY=x\n", ENV_EXAMPLE)
    assert "# OPTIONAL_KEY=\nOPTIONAL_KEY=x\n# trailing docs" in out
    assert r.uncommented == [("OPTIONAL_KEY",)]


def test_env_unknown_key_is_kept_under_a_marker():
    out, r = port("env", "RETIRED=1\n", ENV_EXAMPLE)
    lines = out.split("\n")
    i = lines.index("RETIRED=1")
    assert pc.CARRIED_MARKER in lines[i - 1]
    assert lines.index("# OPTIONAL_KEY=") < i < lines.index("# trailing docs")
    assert r.carried == [("RETIRED",)]


def test_env_duplicate_last_wins_and_warns():
    out, r = port("env", "A=1\nA=2\n", ENV_EXAMPLE)
    assert "\nA=2\n" in out
    assert any("more than once" in w for w in r.warnings)


def test_env_multiline_quoted_value_is_one_setting():
    out, _ = port("env", 'A="line1\nline2"\n', ENV_EXAMPLE)
    assert '\nA="line1\nline2"\n# NEW_KEY docs' in out


# --------------------------------------------------------------------------- ini

INI_EXAMPLE = """\
[Seekr]
# The URL.
host_url = http://example:8001
# api_key = your_seekr_api_key
# worker_name = soularr

[Import]
use_beets = False
title_blacklist = a,
    b
new_opt = 3

[New]
thing = 1"""


def test_ini_merges_per_section_and_is_case_insensitive_on_options():
    cur = "[Seekr]\nHOST_URL = http://prod:8001\n[Import]\nuse_beets = True\n"
    out, r = port("ini", cur, INI_EXAMPLE)
    assert "HOST_URL = http://prod:8001" in out and "http://example" not in out
    assert "use_beets = True" in out
    assert {p for p, _, _ in r.new} == {("Import", "title_blacklist"),
                                         ("Import", "new_opt"), ("New",)}


def test_ini_continuation_lines_travel_with_their_option():
    cur = "[Import]\ntitle_blacklist = x,\n    y,\n    z\n"
    out, _ = port("ini", cur, INI_EXAMPLE)
    assert "title_blacklist = x,\n    y,\n    z\nnew_opt = 3" in out
    assert "    b" not in out


def test_ini_commented_option_is_filled_in_its_own_section():
    out, _ = port("ini", "[Seekr]\napi_key = k\n", INI_EXAMPLE)
    assert "# api_key = your_seekr_api_key\napi_key = k\n# worker_name" in out


def test_ini_unknown_section_is_appended_whole():
    cur = "[Legacy]\n# note\nold = 1\nolder = 2\n"
    out, r = port("ini", cur, INI_EXAMPLE)
    assert out.endswith("thing = 1\n\n# " + pc.CARRIED_MARKER + "\n\n[Legacy]\n# note\n"
                        "old = 1\nolder = 2")
    assert r.carried == [("Legacy",)]
    import configparser
    configparser.RawConfigParser().read_string(out)


def test_ini_unknown_option_goes_to_the_end_of_its_section():
    out, _ = port("ini", "[Import]\ngone = 1\n", INI_EXAMPLE)
    assert "new_opt = 3\n\n# " + pc.CARRIED_MARKER + "\ngone = 1\n\n[New]" in out


# --------------------------------------------------------------------------- psd1

PSD1_EXAMPLE = """\
# PN config
@{
    Root                 = 'D:\\pn-pipeline'
    SshProtocol          = 'Sftp'          # Sftp | Scp
    # SeekrUrl            = 'http://100.64.10.10:8001'
    # Destination = @{
    #     SshHost = 'store.example'
    # }
    # after destination
    NewKey               = 5
    Text = @'
not a key = 1
'@
}"""


def test_psd1_overwrites_case_insensitively_and_keeps_new():
    out, r = port("psd1", "@{\n  root = 'E:\\x'\n}\n", PSD1_EXAMPLE)
    assert "  root = 'E:\\x'" in out and "D:\\pn-pipeline" not in out
    assert "NewKey               = 5" in out
    assert ("Text",) in [p for p, _, _ in r.new]
    assert ("not a key",) not in [p for p, _, _ in r.new]


def test_psd1_multiline_value_goes_under_its_whole_commented_block():
    cur = "@{\n    Destination = @{\n        SshHost = 'prod'\n    }\n}\n"
    out, r = port("psd1", cur, PSD1_EXAMPLE)
    assert ("    # }\n    Destination = @{\n        SshHost = 'prod'\n    }\n"
            "    # after destination") in out
    assert r.uncommented == [("Destination",)]


def test_psd1_same_value_keeps_the_examples_formatting():
    out, r = port("psd1", "@{\nSshProtocol = 'Sftp'\n}", PSD1_EXAMPLE)
    assert out == PSD1_EXAMPLE
    assert r.kept_same == [("SshProtocol",)]


def test_psd1_value_with_a_different_trailing_comment_is_still_replaced():
    out, _ = port("psd1", "@{\nSshProtocol = 'Scp'  # mine\n}", PSD1_EXAMPLE)
    assert "SshProtocol = 'Scp'  # mine" in out and "'Sftp'" not in out


def test_psd1_hash_inside_a_string_is_not_a_comment():
    ex = "@{\n    Url = 'https://ntfy.sh/#a'  # doc\n}"
    out, _ = port("psd1", "@{\nUrl = 'https://ntfy.sh/#b'\n}", ex)
    assert "Url = 'https://ntfy.sh/#b'" in out


def test_psd1_unknown_key_lands_inside_the_hashtable():
    out, _ = port("psd1", "@{\n    Old = 1\n}", PSD1_EXAMPLE)
    assert out.endswith("'@\n\n    # " + pc.CARRIED_MARKER + "\n    Old = 1\n}")


def test_psd1_without_a_hashtable_is_an_error():
    with pytest.raises(pc.ConfigError):
        port("psd1", "Root = 1", PSD1_EXAMPLE)


# --------------------------------------------------------------------------- yaml

YAML_EXAMPLE = """\
directory: /processed
plugins: a b c
import:
  move: yes              # doc
  quiet: yes
  # log: /x.log
match:
  distance_weights:
    artist: 0.6
    album: 1.0
lyrics:
  sources: [a, b]
paths:
  default: $albumartist/$album
"""


def test_yaml_nested_keys_merge_individually():
    cur = ("import:\n    move: no\nmatch:\n    distance_weights:\n        artist: 0.9\n")
    out, r = port("yaml", cur, YAML_EXAMPLE)
    assert "  move: no\n  quiet: yes" in out          # re-indented to the example's 2
    assert "    artist: 0.9\n    album: 1.0" in out
    assert ("lyrics",) in [p for p, _, _ in r.new]


def test_yaml_lists_are_one_setting_taken_whole():
    cur = "lyrics:\n  sources:\n  - z\n  - y\n"
    out, _ = port("yaml", cur, YAML_EXAMPLE)
    assert "lyrics:\n  sources:\n  - z\n  - y\npaths:" in out


def test_yaml_commented_key_and_unknown_key():
    cur = "import:\n  log: /data/l.log\n  retired: 1\nextra:\n  a: 1\n"
    out, r = port("yaml", cur, YAML_EXAMPLE)
    assert "  # log: /x.log\n  log: /data/l.log\n\n  # " + pc.CARRIED_MARKER + \
        "\n  retired: 1\nmatch:" in out
    assert out.rstrip().endswith("# " + pc.CARRIED_MARKER + "\nextra:\n  a: 1")
    assert r.carried == [("import", "retired"), ("extra",)]


def test_yaml_shape_change_takes_yours_and_reports_it():
    out, r = port("yaml", "plugins:\n  - a\n  - b\nlyrics: off\n", YAML_EXAMPLE)
    assert "plugins:\n  - a\n  - b\nimport:" in out
    assert "lyrics: off\npaths:" in out
    assert r.conflicts == [("lyrics",)]


def test_yaml_block_scalar_keeps_its_hash_lines():
    ex = "a: 1\nscript: |\n  echo hi\nb: 2\n"
    out, _ = port("yaml", "script: |\n  # not a comment\n  run\n", ex)
    assert out == "a: 1\nscript: |\n  # not a comment\n  run\nb: 2\n"


@pytest.mark.parametrize("fmt, text", [
    ("env", ENV_EXAMPLE), ("ini", INI_EXAMPLE), ("psd1", PSD1_EXAMPLE),
    ("yaml", YAML_EXAMPLE)])
def test_porting_an_example_onto_itself_changes_nothing(fmt, text):
    out, r = port(fmt, text, text)
    assert out == text
    assert not r.new and not r.carried and not r.kept_changed


@pytest.mark.parametrize("preset", sorted(pc.PRESETS))
def test_shipped_examples_parse_and_round_trip(preset):
    path = os.path.join(pc.REPO_ROOT, pc.PRESETS[preset][0])
    f = pc.read_text(path)
    fmt = pc.detect_format(path)
    report = pc.Report(fmt)
    assert pc.merge(fmt, f.lines, f.lines, report) == f.lines
    assert not report.warnings


# --------------------------------------------------------------------------- CLI

def test_cli_in_place_keeps_backup_line_endings_and_bom(tmp_path, capsys):
    cur = tmp_path / "config.psd1"
    cur.write_bytes(b"\xef\xbb\xbf@{\r\n    Root = 'E:\\x'\r\n}\r\n")
    ex = tmp_path / "config.example.psd1"
    ex.write_text(PSD1_EXAMPLE + "\n", encoding="utf-8", newline="\n")
    assert pc.main([str(cur), str(ex), "--in-place"]) == 0
    data = cur.read_bytes()
    assert data.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" in data and b"\n" not in data.replace(b"\r\n", b"")
    assert b"Root = 'E:\\x'" in data and b"NewKey" in data
    backups = [p for p in tmp_path.iterdir() if ".bak-" in p.name]
    assert len(backups) == 1 and backups[0].read_bytes().startswith(b"\xef\xbb\xbf@{")


def test_cli_dry_run_writes_nothing(tmp_path, capsys):
    cur = tmp_path / ".env"
    cur.write_text("A=5\n")
    ex = tmp_path / "env.example"
    ex.write_text(ENV_EXAMPLE + "\n")
    assert pc.main([str(cur), str(ex)]) == 0
    assert cur.read_text() == "A=5\n"
    assert "Dry run" in capsys.readouterr().out


def test_cli_refuses_to_overwrite_the_example(tmp_path):
    cur = tmp_path / ".env"
    cur.write_text("A=5\n")
    ex = tmp_path / "env.example"
    ex.write_text(ENV_EXAMPLE)
    with pytest.raises(SystemExit):
        pc.main([str(cur), str(ex), "-o", str(ex)])
    assert ex.read_text() == ENV_EXAMPLE


def test_cli_rejects_mismatched_formats(tmp_path):
    cur = tmp_path / "config.ini"
    cur.write_text("[a]\nb = 1\n")
    ex = tmp_path / "config.yaml"
    ex.write_text("b: 1\n")
    with pytest.raises(SystemExit):
        pc.main([str(cur), str(ex)])
