#!/usr/bin/env python3
"""Port an existing (production) config onto the newest example config.

Every repo release can add settings to its example configs. Re-applying your
production values to each new example by hand is the chore this removes:

    python tools/port_config.py CURRENT EXAMPLE [-o OUT | --in-place] [--diff]

The result is the NEW EXAMPLE, with every setting your CURRENT file sets copied
onto it:

  * a setting in both files takes YOUR value (the example's is overwritten);
  * a setting only in the example is left exactly as the example has it -- these
    are the new settings, listed in the report for you to review;
  * a setting you set that the example only shows commented out is written
    directly under that commented-out line;
  * a setting you set that the example does not mention at all is NOT dropped:
    it is kept at the end of its section under a marker comment, and reported,
    because it is either retired (delete it) or renamed (move its value).

The example's comments, ordering and documentation are what you end up with, so
the file stays in step with the repo. Nothing is written unless you pass -o or
--in-place; --in-place keeps a timestamped .bak of the file it replaces.

EXAMPLE is a path, or one of the preset names below (resolved inside this repo).

Formats: dotenv (.env), INI (Soularr's config.ini), PowerShell data files
(.psd1) and YAML (beets, rotator). YAML and INI sections are merged per nested
key; a list or a multi-line value is one setting and is taken whole. Standard
library only, Python 3.8+, so it runs on any host that has a python3.
"""

from __future__ import annotations

import argparse
import datetime
import difflib
import os
import re
import shutil
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# name -> (example path relative to the repo root, what it configures)
PRESETS: Dict[str, Tuple[str, str]] = {
    "seekr-env": ("env.example", "Seekr server .env"),
    "soularr": ("soularr/config.ini", "Soularr config.ini (every download stack)"),
    "beets": ("soularr/beets/config.yaml",
              "Soularr's beets config (the stack's /data/beets/config.yaml)"),
    "music-server-beets": ("tools/beets-plugs/music-server-beets-config.yml",
                           "music-server beets config.yaml"),
    "pn": ("tools/pn-pipeline/config.example.psd1", "PN pipeline config.psd1"),
    "rotator": ("tools/ip-rotator/manager/config.yaml", "ip-rotator manager config.yaml"),
}

FORMATS = ("env", "ini", "psd1", "yaml")

# Keys whose example value the report does not echo.
SECRETISH = re.compile(r"token|key|pass|secret|credential|auth", re.IGNORECASE)

CARRIED_MARKER = ("port_config: kept from your previous config -- not in the current "
                  "example (retired or renamed? check, then delete)")


class ConfigError(Exception):
    pass


@dataclass(eq=False)
class Node:
    """One setting (leaf) or one group of settings (map) and the lines it spans."""
    key: str
    kind: str                      # "leaf" | "map"
    start: int                     # first line: the key line, or a section header
    end: int                       # one past the last line of the node
    path: Tuple[str, ...] = ()
    indent: int = 0
    body_start: int = 0            # where a first child goes when a map has none
    child_indent: Optional[int] = None
    children: Dict[str, "Node"] = field(default_factory=dict)   # normalised key -> node
    commented: Dict[str, int] = field(default_factory=dict)     # normalised key -> line after it

    def insert_at(self) -> int:
        """End of the group's content: after its last setting, or after a
        commented-out example that follows it."""
        return max([c.end for c in self.children.values()] + list(self.commented.values()),
                   default=self.body_start)


Warn = Callable[[str], None]


def _add(parent: Node, nkey: str, node: Node, warn: Warn) -> None:
    node.path = parent.path + (node.key,)
    if nkey in parent.children:
        warn(f"{'.'.join(node.path)} is set more than once; the last one counts")
    parent.children[nkey] = node


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


# --------------------------------------------------------------------------- dotenv

ENV_KEY = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s*=(.*)$")
ENV_COMMENTED = re.compile(r"^\s*#\s?(?:export\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s*=")


def _env_value_end(lines: List[str], i: int, value: str) -> int:
    """A quoted value may run over several lines (docker compose allows it)."""
    v = value.lstrip()
    if not v or v[0] not in "\"'":
        return i + 1
    quote, rest, k = v[0], v[1:], i
    while True:
        j = 0
        while j < len(rest):
            if quote == '"' and rest[j] == "\\":
                j += 2
                continue
            if rest[j] == quote:
                return k + 1
            j += 1
        k += 1
        if k >= len(lines):
            return i + 1          # never closed: treat it as one line
        rest = lines[k]


def parse_env(lines: List[str], warn: Warn) -> Node:
    root = Node("", "map", 0, len(lines))
    i = 0
    while i < len(lines):
        m = ENV_KEY.match(lines[i])
        if m:
            end = _env_value_end(lines, i, m.group(2))
            _add(root, m.group(1), Node(m.group(1), "leaf", i, end), warn)
            i = end
            continue
        m = ENV_COMMENTED.match(lines[i])
        if m:
            root.commented.setdefault(m.group(1), i + 1)
        i += 1
    return root


# --------------------------------------------------------------------------- INI
# Mirrors configparser: sections are case-sensitive, option names are not, and an
# indented line continues the option above it (comment lines between do not end it).

INI_SECTION = re.compile(r"^\[([^\]]+)\]\s*(?:[#;].*)?$")
INI_OPTION = re.compile(r"^([^\s#;\[=:][^=:]*?)\s*[=:]")
INI_COMMENTED = re.compile(r"^[#;]\s?([A-Za-z_][A-Za-z0-9_.\-]*)\s*=(?!=)")


def parse_ini(lines: List[str], warn: Warn) -> Node:
    n = len(lines)
    root = Node("", "map", 0, n)
    sect = root
    i = 0
    while i < n:
        line, s = lines[i], lines[i].strip()
        if not s:
            i += 1
            continue
        if s[0] in "#;":
            m = INI_COMMENTED.match(s)
            if m:
                sect.commented.setdefault(m.group(1).lower(), i + 1)
            i += 1
            continue
        m = INI_SECTION.match(s)
        if m and not line[0].isspace():
            sect = Node(m.group(1), "map", i, i + 1, body_start=i + 1)
            _add(root, m.group(1), sect, warn)
            i += 1
            continue
        m = INI_OPTION.match(s)
        if m and not line[0].isspace():
            end, j = i + 1, i + 1
            while j < n:
                t = lines[j]
                ts = t.strip()
                if not ts or ts[0] in "#;":
                    j += 1
                    continue
                if t[0].isspace():
                    end = j = j + 1
                    continue
                break
            key = m.group(1).strip()
            _add(sect, key.lower(), Node(key, "leaf", i, end), warn)
            if sect is not root:
                sect.end = end
            i = end
            continue
        i += 1
    return root


# --------------------------------------------------------------------------- PowerShell .psd1

PS_KEY = re.compile(r"""^\s*(?:'([^']+)'|"([^"]+)"|([A-Za-z_]\w*))\s*=""")
PS_COMMENTED = re.compile(r"^\s*#\s?([A-Za-z_]\w*)\s*=")


def _ps_scan(lines: List[str]):
    """Bracket depth and string/comment state at the start and end of each line."""
    depth, state = 0, None      # state: None | sq | dq | hsq | hdq | block
    starts, ends = [], []
    for line in lines:
        starts.append((depth, state))
        i, n = 0, len(line)
        if state in ("hsq", "hdq"):
            if line.startswith("'@" if state == "hsq" else '"@'):
                state, i = None, 2
            else:
                ends.append((depth, state))
                continue
        while i < n:
            c = line[i]
            if state == "block":
                if line.startswith("#>", i):
                    state, i = None, i + 2
                    continue
            elif state == "sq":
                if c == "'":
                    if line.startswith("''", i):
                        i += 2
                        continue
                    state = None
            elif state == "dq":
                if c == "`":
                    i += 2
                    continue
                if c == '"':
                    if line.startswith('""', i):
                        i += 2
                        continue
                    state = None
            elif c == "#":
                break
            elif line.startswith("<#", i):
                state, i = "block", i + 2
                continue
            elif line.startswith("@'", i) and not line[i + 2:].strip():
                state = "hsq"
                break
            elif line.startswith('@"', i) and not line[i + 2:].strip():
                state = "hdq"
                break
            elif c == "'":
                state = "sq"
            elif c == '"':
                state = "dq"
            elif c in "({[":
                depth += 1
            elif c in ")}]":
                depth -= 1
            i += 1
        ends.append((depth, state))
    return starts, ends


def _ps_commented_end(lines: List[str], i: int) -> int:
    """A commented-out example can span lines (`# Sources = @(` ... `# )`)."""
    texts: List[str] = []
    for k in range(i, min(len(lines), i + 200)):
        m = re.match(r"^\s*#(.*)$", lines[k])
        if not m:
            break
        texts.append(m.group(1))
        _, ends = _ps_scan(texts)
        if ends[-1][1] is None and ends[-1][0] <= 0:
            return k + 1
    return i + 1


def parse_psd1(lines: List[str], warn: Warn) -> Node:
    n = len(lines)
    starts, ends = _ps_scan(lines)
    open_line = next((i for i in range(n) if starts[i] == (0, None)
                      and ends[i][1] is None and ends[i][0] >= 1), None)
    if open_line is None:
        raise ConfigError("no top-level @{ ... } hashtable found")
    root = Node("", "map", open_line, n, body_start=open_line + 1)
    i = open_line + 1
    while i < n:
        if starts[i] != (1, None):
            i += 1
            continue
        m = PS_KEY.match(lines[i])
        if m:
            key = next(g for g in m.groups() if g)
            j = i
            while j < n - 1 and ends[j] != (1, None) and ends[j][0] >= 1:
                j += 1
            _add(root, key.lower(), Node(key, "leaf", i, j + 1), warn)
            i = j + 1
            continue
        m = PS_COMMENTED.match(lines[i])
        if m:
            root.commented.setdefault(m.group(1).lower(), _ps_commented_end(lines, i))
        i += 1
    return root


# --------------------------------------------------------------------------- YAML
# Line-based on purpose: a YAML library would drop every comment in the example.
# Mappings nest by indentation; anything else under a key (a scalar, a list in
# either style, a block scalar, a flow mapping) is one leaf and is taken whole.

YAML_KEY = re.compile(
    r"""^(\s*)("(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^\s#'"\-?:{}\[\],&*!|>%@`][^:#]*?"""
    r"""|-[^\s:#][^:#]*?)\s*:(?:[ \t]+(.*))?$""")
YAML_COMMENTED = re.compile(r"^(\s*)#\s?([A-Za-z_][\w.\-]*)\s*:(?:\s|$)")
YAML_PROPS_ONLY = re.compile(r"^(?:[&!]\S*\s*)+(?:#.*)?$")


def _yaml_structural(line: str) -> bool:
    s = line.strip()
    return bool(s) and not s.startswith("#")


def _yaml_unquote(key: str) -> str:
    if len(key) >= 2 and key[0] == key[-1] and key[0] in "\"'":
        return key[1:-1]
    return key


def _yaml_next_structural(lines: List[str], i: int) -> Optional[int]:
    for k in range(i, len(lines)):
        if _yaml_structural(lines[k]):
            return k
    return None


def _yaml_extent(lines: List[str], i: int, ind: int, seq_at_ind: bool) -> int:
    """End of the leaf whose key is on line i: its more-indented lines (plus
    `- ` items at the key's own indent for a sequence). Trailing comments are
    left out -- they document whatever comes next."""
    last = i + 1
    for j in range(i + 1, len(lines)):
        t = lines[j]
        if not _yaml_structural(t):
            continue
        li = _indent(t)
        if li > ind or (seq_at_ind and li == ind and t.lstrip().startswith("-")):
            last = j + 1
            continue
        break
    return last


def _yaml_block_extent(lines: List[str], i: int, ind: int) -> int:
    last = i + 1
    for j in range(i + 1, len(lines)):
        t = lines[j]
        if not t.strip():
            continue
        if _indent(t) > ind:        # a '#' in here is content, not a comment
            last = j + 1
            continue
        break
    return last


def _yaml_commented_end(lines: List[str], i: int) -> int:
    """`# key:` followed by `#   sub: x` lines is one commented-out example."""
    m = YAML_COMMENTED.match(lines[i])
    hash_col, key_col = len(m.group(1)), m.start(2)
    k = i + 1
    while k < len(lines):
        c = re.match(r"^(\s*)#(\s*)\S", lines[k])
        if not c or len(c.group(1)) != hash_col or c.end(2) <= key_col:
            break
        k += 1
    return k


def _yaml_parse_map(lines: List[str], i: int, ind: int, node: Node, warn: Warn) -> int:
    n = len(lines)
    while i < n:
        line = lines[i]
        s = line.strip()
        if not s or s.startswith("#"):
            m = YAML_COMMENTED.match(line)
            if m and len(m.group(1)) == ind:
                node.commented.setdefault(m.group(2), _yaml_commented_end(lines, i))
            i += 1
            continue
        li = _indent(line)
        if li < ind:
            break
        if s in ("---", "..."):
            if node.path or node.children:
                raise ConfigError(f"line {i + 1}: multi-document YAML is not supported")
            i += 1
            continue
        m = YAML_KEY.match(line)
        if li > ind or not m:
            raise ConfigError(f"line {i + 1}: expected a `key: value` at indent {ind}: {s!r}")
        key = _yaml_unquote(m.group(2))
        value = (m.group(3) or "").strip()
        if value.startswith("#") or YAML_PROPS_ONLY.match(value):
            value = ""
        bare = re.sub(r"^(?:[&!]\S*\s+)+", "", value)
        if bare[:1] in ("|", ">"):
            child = Node(key, "leaf", i, _yaml_block_extent(lines, i, ind), indent=ind)
        elif value:
            child = Node(key, "leaf", i, _yaml_extent(lines, i, ind, False), indent=ind)
        else:
            k = _yaml_next_structural(lines, i + 1)
            nxt = lines[k] if k is not None else ""
            if (k is not None and _indent(nxt) > ind and YAML_KEY.match(nxt)
                    and not nxt.lstrip().startswith("- ")):
                child = Node(key, "map", i, i + 1, indent=ind, body_start=i + 1,
                             child_indent=_indent(nxt))
                _add(node, key, child, warn)
                i = _yaml_parse_map(lines, i + 1, _indent(nxt), child, warn)
                child.end = child.insert_at()
                continue
            if k is not None and (_indent(nxt) > ind or
                                  (_indent(nxt) == ind and nxt.lstrip().startswith("-"))):
                child = Node(key, "leaf", i, _yaml_extent(lines, i, ind, True), indent=ind)
            else:
                child = Node(key, "leaf", i, i + 1, indent=ind)   # an empty (null) value
        _add(node, key, child, warn)
        i = child.end
    return i


def parse_yaml(lines: List[str], warn: Warn) -> Node:
    root = Node("", "map", 0, len(lines), child_indent=0)
    first = _yaml_next_structural(lines, 0)
    if first is not None and _indent(lines[first]) != 0:
        raise ConfigError(f"line {first + 1}: the top level must start at column 0")
    _yaml_parse_map(lines, 0, 0, root, warn)
    return root


PARSERS = {"env": parse_env, "ini": parse_ini, "psd1": parse_psd1, "yaml": parse_yaml}


# --------------------------------------------------------------------------- merge

@dataclass
class Report:
    fmt: str
    kept_same: List[Tuple[str, ...]] = field(default_factory=list)
    kept_changed: List[Tuple[Tuple[str, ...], str]] = field(default_factory=list)
    uncommented: List[Tuple[str, ...]] = field(default_factory=list)
    carried: List[Tuple[str, ...]] = field(default_factory=list)
    conflicts: List[Tuple[str, ...]] = field(default_factory=list)
    new: List[Tuple[Tuple[str, ...], int, bool]] = field(default_factory=list)  # path, n, is_map
    warnings: List[str] = field(default_factory=list)

    def name(self, path: Tuple[str, ...]) -> str:
        if self.fmt == "ini" and path:
            return f"[{path[0]}] {' '.join(path[1:])}".rstrip()
        return ".".join(path)


def _norm(lines: List[str]) -> str:
    return "\n".join(" ".join(ln.split()) for ln in lines if ln.strip())


def _strip_trailing_comment(fmt: str, line: str) -> str:
    """`Key = 'x'   # doc` -> `Key = 'x'`, for the formats where that is a comment.
    dotenv and INI are left alone: there a `#` after the value can be part of it."""
    if fmt not in ("psd1", "yaml"):
        return line
    quote = None
    for i, c in enumerate(line):
        if quote:
            if c == quote:
                quote = None
        elif c in "'\"":
            quote = c
        elif c == "#" and (fmt == "psd1" or i == 0 or line[i - 1] in " \t"):
            return line[:i]
    return line


def _same_setting(fmt: str, a: List[str], b: List[str]) -> bool:
    if _norm(a) == _norm(b):
        return True
    if len(a) == 1 and len(b) == 1:
        return _norm([_strip_trailing_comment(fmt, a[0])]) == _norm(
            [_strip_trailing_comment(fmt, b[0])])
    return False


def _reindent(lines: List[str], delta: int) -> List[str]:
    if delta > 0:
        return [(" " * delta + ln) if ln.strip() else ln for ln in lines]
    if delta < 0:
        return [ln[min(-delta, _indent(ln)):] for ln in lines]
    return list(lines)


def _count_leaves(node: Node) -> int:
    if node.kind == "leaf":
        return 1
    return sum(_count_leaves(c) for c in node.children.values())


def _leaves(node: Node):
    for c in node.children.values():
        if c.kind == "leaf":
            yield c
        else:
            yield from _leaves(c)


def merge(fmt: str, cur_lines: List[str], ex_lines: List[str], report: Report) -> List[str]:
    parse = PARSERS[fmt]
    cur = parse(cur_lines, lambda m: report.warnings.append(f"your config: {m}"))
    ex = parse(ex_lines, lambda m: report.warnings.append(f"example: {m}"))
    yaml = fmt == "yaml"

    replace: Dict[int, Tuple[int, List[str]]] = {}
    inserts: Dict[int, Dict[str, List[List[str]]]] = defaultdict(
        lambda: {"uncommented": [], "carried": []})

    def block(cn: Node, target: int) -> List[str]:
        lines = cur_lines[cn.start:cn.end]
        return _reindent(lines, target - cn.indent) if yaml else list(lines)

    def child_target(en: Node, cn: Node, cparent: Node) -> int:
        if en.child_indent is not None:
            return en.child_indent
        step = (cparent.child_indent or 0) - cparent.indent
        return en.indent + (step if step > 0 else 2)

    def walk(c: Node, e: Node) -> None:
        for k, cn in c.children.items():
            en = e.children.get(k)
            if en is None:
                target = child_target(e, cn, c)
                if k in e.commented:
                    inserts[e.commented[k]]["uncommented"].append(block(cn, target))
                    report.uncommented.append(cn.path)
                else:
                    lines = block(cn, target)
                    if cn.kind == "map" and fmt == "ini":
                        lines = [""] + lines
                    inserts[e.insert_at()]["carried"].append(lines)
                    report.carried.append(cn.path)
                continue
            if cn.kind == "map" and en.kind == "map":
                walk(cn, en)
                continue
            if cn.kind != en.kind:
                report.conflicts.append(cn.path)
            new = block(cn, en.indent)
            old = ex_lines[en.start:en.end]
            if _same_setting(fmt, new, old):
                report.kept_same.append(cn.path)
            else:
                replace[en.start] = (en.end, new)
                report.kept_changed.append((cn.path, old[0].strip() if old else ""))
        for k, en in e.children.items():
            if k not in c.children:
                report.new.append((en.path, _count_leaves(en), en.kind == "map"))

    walk(cur, ex)

    for pos in inserts:
        for start, (end, _) in replace.items():
            if start < pos < end:
                raise ConfigError(f"internal: insertion at line {pos + 1} lands inside a "
                                  f"replaced setting (lines {start + 1}-{end})")

    out: List[str] = []
    i, n = 0, len(ex_lines)
    while True:
        if i in inserts:
            for chunk in inserts[i]["uncommented"]:
                out.extend(chunk)
            carried = inserts[i]["carried"]
            if carried:
                first = next((ln for ln in carried[0] if ln.strip()), "")
                if out and out[-1].strip():
                    out.append("")
                out.append(" " * _indent(first) + "# " + CARRIED_MARKER)
                for chunk in carried:
                    out.extend(chunk)
        if i >= n:
            break
        if i in replace:
            end, new = replace[i]
            out.extend(new)
            i = end
            continue
        out.append(ex_lines[i])
        i += 1

    _self_check(fmt, cur, cur_lines, out)
    return out


def _self_check(fmt: str, cur: Node, cur_lines: List[str], out: List[str]) -> None:
    """Every setting of the current file must come out of the merge unchanged."""
    merged = PARSERS[fmt](out, lambda m: None)
    for leaf in _leaves(cur):
        node, nkeys = merged, _norm_path(fmt, leaf.path)
        for nk in nkeys:
            node = node.children.get(nk) if node is not None else None
        if node is None:
            raise ConfigError(f"self-check: {'.'.join(leaf.path)} is missing from the result")
        if node.kind == "map" or not _same_setting(
                fmt, out[node.start:node.end], cur_lines[leaf.start:leaf.end]):
            raise ConfigError(f"self-check: {'.'.join(leaf.path)} does not carry your value")
    if fmt == "ini":
        import configparser
        try:
            configparser.RawConfigParser().read_string("\n".join(cur_lines))
        except configparser.Error:
            return                                  # it was already unreadable
        try:
            configparser.RawConfigParser().read_string("\n".join(out))
        except configparser.Error as exc:
            raise ConfigError(f"self-check: the result is not valid INI: {exc}")
    if fmt == "yaml":
        try:
            import yaml
        except ImportError:
            return
        try:
            before = yaml.safe_load("\n".join(cur_lines))
        except yaml.YAMLError:
            return                                  # it was already unreadable
        try:
            after = yaml.safe_load("\n".join(out))
        except yaml.YAMLError as exc:
            raise ConfigError(f"self-check: the result is not valid YAML: {exc}")
        for leaf in _leaves(cur):
            a, b = before, after
            for k in leaf.path:
                a = a.get(k) if isinstance(a, dict) else None
                b = b.get(k) if isinstance(b, dict) else None
            if a != b:
                raise ConfigError(f"self-check: {'.'.join(leaf.path)} loads differently")


def _norm_path(fmt: str, path: Tuple[str, ...]) -> Tuple[str, ...]:
    if fmt == "ini":
        return tuple(p if i == 0 and len(path) > 1 else p.lower() for i, p in enumerate(path))
    if fmt == "psd1":
        return tuple(p.lower() for p in path)
    return path


# --------------------------------------------------------------------------- files

@dataclass
class TextFile:
    lines: List[str]
    encoding: str
    bom: bool
    newline: str
    final_newline: bool


def read_text(path: str) -> TextFile:
    with open(path, "rb") as fh:
        raw = fh.read()
    bom = raw.startswith(b"\xef\xbb\xbf")
    if bom:
        raw = raw[3:]
    try:
        text, enc = raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        text, enc = raw.decode("cp1252", errors="replace"), "cp1252"
    newline = "\r\n" if "\r\n" in text else "\n"
    text = text.replace("\r\n", "\n")
    final = text.endswith("\n")
    if final:
        text = text[:-1]
    return TextFile(text.split("\n") if text else [], enc, bom, newline, final)


def render(lines: List[str], like: TextFile, final_newline: bool) -> str:
    text = like.newline.join(lines)
    return text + like.newline if final_newline and lines else text


def encode(text: str, like: TextFile, fmt: str, report: Report) -> bytes:
    bom = like.bom
    if fmt == "psd1" and not bom and not text.isascii():
        # Windows PowerShell 5.1 reads a BOM-less file as ANSI and would garble it.
        bom = True
        report.warnings.append("added a UTF-8 BOM: the result has non-ASCII text and "
                               "Windows PowerShell 5.1 needs the BOM to read it")
    try:
        data = text.encode(like.encoding)
    except UnicodeEncodeError:
        data = text.encode("utf-8")
        report.warnings.append(f"wrote UTF-8: the result does not fit {like.encoding}")
    return (b"\xef\xbb\xbf" if bom else b"") + data


def detect_format(path: str) -> Optional[str]:
    name = os.path.basename(path).lower()
    if name.endswith(".psd1"):
        return "psd1"
    if name.endswith((".yml", ".yaml")):
        return "yaml"
    if name.endswith(".ini"):
        return "ini"
    if name.startswith(".env") or name.endswith(".env") or "env" in name.split("."):
        return "env"
    return None


def resolve_example(arg: str) -> str:
    if arg in PRESETS and not os.path.isfile(arg):
        return os.path.join(REPO_ROOT, PRESETS[arg][0])
    return arg


def write_atomic(path: str, data: bytes, mode_from: Optional[str]) -> None:
    folder = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".port_config-", dir=folder)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if mode_from and os.path.exists(mode_from):
            shutil.copymode(mode_from, tmp)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


# --------------------------------------------------------------------------- report

def print_report(r: Report) -> None:
    kept = len(r.kept_same) + len(r.kept_changed) + len(r.uncommented)
    print(f"  Your settings kept:       {kept + len(r.carried)}"
          f"  ({len(r.kept_changed)} differ from the example's value)")
    new_total = sum(c for _, c, _ in r.new)
    print(f"  New in the example:       {new_total}  (left at the example's value)")

    def section(title: str, items: List[str]) -> None:
        if items:
            print(f"\n  {title}")
            for it in items:
                print(f"    {it}")

    def group(c: int) -> str:
        return "   (new section)" if not c else \
            f"   (new section, {c} setting{'s' if c > 1 else ''})"

    section("NEW -- review these, they are at the example's value:",
            [r.name(p) + (group(c) if is_map else "") for p, c, is_map in r.new])
    section("NOT IN THE EXAMPLE -- kept under a marker comment; retired or renamed?",
            [r.name(p) for p in r.carried])
    section("SHAPE CHANGED -- your value replaced a setting the example now structures "
            "differently; check it:", [r.name(p) for p in r.conflicts])
    section("Set by you, only commented out in the example -- written under that line:",
            [r.name(p) for p in r.uncommented])
    width = max((len(r.name(p)) for p, _ in r.kept_changed), default=0)
    section("Your value kept where the example's differs (example's line shown):",
            [f"{r.name(p).ljust(width)}   example: "
             + ("(hidden)" if SECRETISH.search(p[-1]) else ex[:80])
             for p, ex in r.kept_changed])
    section("Warnings:", r.warnings)


# --------------------------------------------------------------------------- main

def main(argv: Optional[List[str]] = None) -> int:
    presets = "\n".join(f"  {k:<20} {v[0]:<50} {v[1]}" for k, v in PRESETS.items())
    ap = argparse.ArgumentParser(
        description="Copy the settings of an existing config onto the newest example "
                    "config. Dry run unless -o or --in-place is given.",
        epilog=f"presets for EXAMPLE:\n{presets}\n\n"
               "examples:\n"
               "  python tools/port_config.py /srv/seekr/.env seekr-env --diff\n"
               "  python tools/port_config.py /srv/soularr/data/config.ini soularr --in-place\n"
               "  python tools/port_config.py config.psd1 pn -o config.new.psd1",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("current", help="your existing config (production values)")
    ap.add_argument("example", help="the new example config: a path or a preset name")
    ap.add_argument("--format", choices=FORMATS, help="override format detection")
    out = ap.add_mutually_exclusive_group()
    out.add_argument("-o", "--output", help="write the result here")
    out.add_argument("--in-place", action="store_true",
                     help="replace CURRENT with the result, keeping CURRENT.bak-<timestamp>")
    ap.add_argument("--diff", action="store_true",
                    help="print a unified diff from CURRENT to the result")
    args = ap.parse_args(argv)

    example = resolve_example(args.example)
    for label, p in (("current", args.current), ("example", example)):
        if not os.path.isfile(p):
            ap.error(f"{label} config not found: {p}"
                     + (f" (presets: {', '.join(PRESETS)})" if label == "example" else ""))
    if os.path.samefile(args.current, example):
        ap.error("CURRENT and EXAMPLE are the same file")
    if args.output and os.path.exists(args.output) and os.path.samefile(args.output, example):
        ap.error("refusing to overwrite the example itself; pick another --output")

    fmt = args.format or detect_format(example) or detect_format(args.current)
    if fmt is None:
        ap.error("cannot tell the format from the file names; pass --format")
    other = detect_format(args.current)
    if not args.format and other and other != fmt:
        ap.error(f"CURRENT looks like {other} but EXAMPLE looks like {fmt}; pass --format "
                 "if that is really intended")

    cur_f, ex_f = read_text(args.current), read_text(example)
    report = Report(fmt)
    try:
        merged = merge(fmt, cur_f.lines, ex_f.lines, report)
    except ConfigError as exc:
        print(f"port_config: {exc}", file=sys.stderr)
        return 1

    text = render(merged, cur_f, ex_f.final_newline or cur_f.final_newline)
    data = encode(text, cur_f, fmt, report)

    print(f"port_config ({fmt})\n  current: {args.current}\n  example: {example}\n")
    print_report(report)

    if args.diff:
        before = render(cur_f.lines, cur_f, cur_f.final_newline).splitlines(keepends=True)
        after = text.splitlines(keepends=True)
        sys.stdout.writelines(difflib.unified_diff(
            before, after, fromfile=args.current, tofile="result"))

    if args.in_place:
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = f"{args.current}.bak-{stamp}"
        shutil.copy2(args.current, backup)
        write_atomic(args.current, data, args.current)
        print(f"\n  Wrote {args.current}  (previous version: {backup})")
    elif args.output:
        write_atomic(args.output, data, args.current)
        print(f"\n  Wrote {args.output}")
    else:
        print("\n  Dry run: nothing written. Use -o FILE or --in-place.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
