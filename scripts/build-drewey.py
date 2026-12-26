#!/usr/bin/env python3
"""
Build the data and covers for drewroper.com/drewey-decimal.

    python3 scripts/build-drewey.py <export folder> [--new-sources-ok]

The export folder is a copy of the library's own files:
  books.json      every book, the subjects, and the sizes of the sheets
  c/ s/ t/        the cover, spine and thumbnail sheets
  edits.ndjson    edits made since, one {"id": ..., "data": {...}} per line
  shelves.json    the subjects, only if they've been edited: {"list": [{"k", "n", "c"}]}
  <image id>.jpg  covers added by hand

Only the fields in KEEP are published. Everything else stays behind, so a new field is left out
until it's added here. A source that isn't on the page yet stops the build until someone has read it:
shops are fine, people aren't. This whole repo is public: keep the export folder out of it.
"""
import json
import re
import shutil
import sys
from pathlib import Path

from PIL import Image

OUT = Path(__file__).resolve().parent.parent / "drewey-decimal"

KEEP = (
    "id t u a cr p pl y s cut sum pg sz isbn fx ed fe url "   # the book
    "d ap f hw pv w "                                         # when and where it came from, or wanted
    "h th ar si ti ci img sp sc sg tx tx2 dom st"             # how it's drawn
).split()
TEXT = "t u a cr p pl sum ed fx f pv".split()

MONEY = re.compile(r"[$£€¥]\s?\d|\d[\s-]?(US |U\.S\. )?([$£€¥]|(dollars?|euros?|pounds?|bucks|quid|yen|kron[aeo]r?|francs?)\b)|\b(USD|GBP|EUR|CHF|JPY)(\b|\d)", re.I)
GIFT = re.compile(r"\bgift(s|ed)?\b(?! (shop|store|card))", re.I)
BACKED = re.compile(r"Backed on Kickstarter on \w+ \d+, \d{4}\.( It shipped that \w+\.)?")


def curl(s: str) -> str:
    """Straight quotes to proper ones, the same way the library does it."""
    s = re.sub(r"'(?=\d\ds?\b)", "’", s)
    s = re.sub(r"(^|[\s(\[“])'", r"\1‘", s).replace("'", "’")
    s = re.sub(r'(^|[\s(\[‘])"', r"\1“", s)
    return re.sub(r'(\D)"', r"\1”", s)


def merged(src: Path, base: list[dict]) -> list[dict]:
    """The books with the later edits laid over them, like the library shows them."""
    books = {b["id"]: b for b in base}
    edits = src / "edits.ndjson"
    for line in edits.read_text(encoding="utf-8").splitlines() if edits.exists() else []:
        if not line.startswith("{"):
            continue
        e = json.loads(line)
        if e["data"].get("del"):
            books.pop(e["id"], None)
        else:
            books[e["id"]] = {**books.get(e["id"], {}), **e["data"], "id": e["id"]}
    owned = [b for b in books.values() if not b.get("w")]
    wanted = [b for b in books.values() if b.get("w")]
    wanted.sort(key=lambda b: (b.get("d") or "", b.get("at") or 0), reverse=True)
    return owned + wanted


def public(b: dict) -> dict:
    b = {k: b[k] for k in KEEP if b.get(k)}
    if b.get("hw") == "g" or GIFT.search(b.get("f", "")):   # a gift says so, and the month (or Christmas)
        b["hw"] = "g"
        day, christmas = b.get("d", ""), b.get("d", "").endswith("-12-25")
        b["f"] = "Christmas gift" if christmas or "christmas" in b.get("f", "").lower() else "Gift"
        if day and not christmas and not b.get("ap"):
            b["d"] = day[:7]
    if not BACKED.fullmatch(b.get("pv", "")):
        b.pop("pv", None)
    if b.get("w"):   # already in order, so the date it was added isn't needed
        for k in ("d", "ap", "f", "hw"):
            b.pop(k, None)
    for k in TEXT:
        if k in b:
            b[k] = curl(b[k])
            if MONEY.search(b[k]):
                sys.exit(f"{b['id']}: money in {k!r}, nothing written: {b[k]}")
    return b


def main() -> None:
    args = [a for a in sys.argv[1:] if a != "--new-sources-ok"]
    if len(args) != 1:
        sys.exit(__doc__)
    src = Path(args[0])
    lib = json.loads((src / "books.json").read_text(encoding="utf-8"))
    shelves = lib["shelves"]
    if (src / "shelves.json").exists():
        shelves = [[x["k"], x["n"], x.get("c", "")] for x in json.loads((src / "shelves.json").read_text(encoding="utf-8"))["list"]]
    books = [public(b) for b in merged(src, lib["books"])]

    live = OUT / "books.json"
    known = {b.get("f") for b in json.loads(live.read_text(encoding="utf-8"))["books"]} if live.exists() else set()
    new = sorted({b["f"] for b in books if "f" in b} - known)
    if new and "--new-sources-ok" not in sys.argv:
        sys.exit(f"New sources, nothing written: {', '.join(new)}\nIf none of them is a person, run it again with --new-sources-ok.")
    for b in books:
        photo = src / f"{b.get('img')}.jpg"
        if "img" in b and {m for m, _ in Image.open(photo).applist} - {"APP0"}:   # location, comments
            sys.exit(f"{b['id']}: strip the metadata from {photo.name} first, nothing written")

    for sheet in "cst":
        shutil.rmtree(OUT / sheet, ignore_errors=True)
        (OUT / sheet).mkdir(parents=True)
        for f in sorted((src / sheet).glob("*.webp")):
            shutil.copyfile(f, OUT / sheet / f.name)
    for b in books:
        if "img" in b:
            photo, b["img"] = src / f"{b['img']}.jpg", f"c/{b['id']}.jpg"
            shutil.copyfile(photo, OUT / b["img"])

    row = lambda v: json.dumps(v, ensure_ascii=False, separators=(",", ":"))
    head = ",\n".join(f'"{k}":{row(v)}' for k, v in (("shelves", shelves), ("t", lib["t"]), ("c", lib["c"]), ("z", lib["z"])))
    (OUT / "books.json").write_text("{" + head + ',\n"books":[\n' + ",\n".join(map(row, books)) + "\n]}\n", encoding="utf-8")
    wanted = sum(1 for b in books if b.get("w"))
    print(f"{len(books) - wanted} books, {wanted} wanted -> {OUT / 'books.json'}")


if __name__ == "__main__":
    main()
