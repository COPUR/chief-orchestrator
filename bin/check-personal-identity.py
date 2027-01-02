#!/usr/bin/env python3
"""Fail CI when tracked files expose the repository owner's personal identity."""
from __future__ import annotations

import argparse
import collections
import hashlib
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASELINE = ROOT / "bin" / "personal-identity-baseline.json"


def word(*parts):
    return "".join(parts)


FIRST = word("a", "li")
LAST = word("co", "pur")
LAST_TR = word("ço", "pur")
CITIES = [
    word("du", "bai"),
    word("is", "tanbul"),
    word("abu", " dhabi"),
    word("abu", "-dhabi"),
    word("abu", "_dhabi"),
    word("lon", "don"),
]
LETTERS = r"a-zçğıöşü"


def folded(text):
    # Keep Turkish dotless ı distinct: it occurs in unrelated Turkish words.
    return text.replace("İ", "i").replace("I", "i").lower()


HANDLE = re.compile(
    "(?:" + LAST + r"[._-]?" + FIRST + "|" + FIRST + r"[._-]?" + LAST + ")"
)
NAME = re.compile("(?<![" + LETTERS + "0-9])" + FIRST + "(?![" + LETTERS + "0-9])")
SURNAME = re.compile("(?:" + LAST + "|" + LAST_TR + ")")
LOCATION = re.compile(
    "(?<![" + LETTERS + "])(?:" + "|".join(re.escape(c) for c in CITIES) + ")(?![" + LETTERS + "])"
)


def find(line):
    low = folded(line)
    # Case conversion can change length for a few Unicode characters.
    if len(low) != len(line):
        low = "".join(folded(c) if len(folded(c)) == 1 else c for c in line)
    hits = []

    def add(a, b):
        if not any(a < y and b > x for x, y in hits):
            hits.append((a, b))

    for m in HANDLE.finditer(low):
        add(*m.span())
    for m in NAME.finditer(low):
        add(*m.span())
    for m in SURNAME.finditer(low):
        a, b = m.span()
        token = line[a:b]
        before, after = low[:a], low[b:]
        # Preserve the public GitHub account and its infrastructure labels.
        if token == LAST.upper():
            continue
        if re.match(r"[-_](?:free|portfolio|runner)", after):
            continue
        if before.endswith("com.") or after.startswith(("/", ".github.io")):
            continue
        add(a, b)
    for m in LOCATION.finditer(low):
        a, b = m.span()
        before, after = low[:a], low[b:]
        if re.search(r"(?:europe|asia)/$", before):
            continue
        if m.group() == CITIES[1] and (
            re.search(r"ignore", after[:25]) or "v8" in before or "coverage" in before
        ):
            continue
        # London and other widely used city names can also be unrelated business data.
        # Every occurrence is still checked; known pre-existing exceptions are baselined.
        add(a, b)
    return [line[a:b] for a, b in sorted(hits)]


def scan(root):
    raw = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"], check=True, capture_output=True
    ).stdout
    findings = collections.defaultdict(list)

    def record(fn, line_no, line, category):
        tokens = find(line)
        if not tokens:
            return
        digest = hashlib.sha256((category + "\0" + line).encode("utf-8", "surrogatepass")).hexdigest()
        findings[fn + ":" + digest].append((fn, line_no, len(tokens)))

    for entry in raw.split(b"\0"):
        if not entry:
            continue
        fn = entry.decode("utf-8", "surrogateescape")
        record(fn, 0, fn, "path")
        path = root / fn
        if path.is_symlink():
            data = os.readlink(path).encode()
        elif path.is_file():
            data = path.read_bytes()
        else:
            continue
        parts = []
        if path.suffix.lower() in (".docx", ".xlsx", ".pptx"):
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                for info in archive.infolist():
                    if info.filename.endswith((".xml", ".rels")):
                        parts.append(archive.read(info).decode("utf-8", "replace"))
        elif b"\0" not in data[:8192]:
            parts.append(data.decode("utf-8", "replace"))
        for part in parts:
            for n, line in enumerate(part.splitlines(), 1):
                record(fn, n, line, "content")
    return findings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=pathlib.Path, default=ROOT)
    parser.add_argument("--baseline", type=pathlib.Path)
    args = parser.parse_args()
    baseline_path = args.baseline or args.root / "bin" / "personal-identity-baseline.json"
    baseline = json.loads(baseline_path.read_text()) if baseline_path.exists() else {}
    failures = []
    for key, occurrences in scan(args.root).items():
        allowed = baseline.get(key, 0)
        if len(occurrences) > allowed:
            for fn, n, _ in occurrences[allowed:]:
                failures.append(f"{fn}:{n}" if n else f"{fn}: path")
    if failures:
        print("Personal identity or location found in tracked content:")
        for failure in sorted(set(failures)):
            print("  " + failure)
        print("Use a neutral reference to the owner and remove personal locations.")
        return 1
    print("Personal identity hygiene check passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
