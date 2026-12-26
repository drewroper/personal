#!/usr/bin/env python3
"""
Build the data and covers for drewroper.com/drewey-decimal, and bring the books in /log up to date.

    python3 scripts/build-drewey.py <export folder> [--new-sources-ok]

The export folder is a copy of the library's own files:
  books.json      every book, the subjects, and the sizes of the sheets
  c/ s/ t/        the cover, spine and thumbnail sheets
  edits.ndjson    edits made since, one {"id": ..., "data": {...}} per line (empty if there are none)
  shelves.json    the subjects, only if they've been edited: {"list": [{"k", "n", "c"}]}
  <image id>.jpg  covers added by hand

Only books on the shelves are published, and only the fields in KEEP. Everything else stays behind, so
a new field is left out until it's added here. A source that isn't on the page yet stops the build until
someone has read it: shops are fine, people aren't. This whole repo is public: keep the export folder
out of it.
"""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

from PIL import Image

OUT = Path(__file__).resolve().parent.parent / "drewey-decimal"
LOG = OUT.parent / "data" / "life-log.json"

KEEP = (
    "id t u a cr p pl y s cut sum pg sz isbn fx ed fe url "   # the book
    "d ap f hw pv "                                           # when and where it came from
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


def merged(src: Path, base: list[dict]) -> tuple[list[dict], list[dict]]:
    """The books with the later edits laid over them: the ones on the shelves, and the rest."""
    books = {b["id"]: b for b in base}
    edits = src / "edits.ndjson"
    if not edits.exists():
        sys.exit("No edits.ndjson in the export, nothing written. If there are no edits, put an empty one there.")
    for line in edits.read_text(encoding="utf-8").splitlines():
        if not line.startswith("{"):
            continue
        e = json.loads(line)
        books[e["id"]] = {**books.get(e["id"], {}), **e["data"], "id": e["id"]}
    off = lambda b: bool(b.get("w") or b.get("del"))
    return [b for b in books.values() if not off(b)], [b for b in books.values() if off(b)]


def public(b: dict) -> dict:
    b = {k: b[k] for k in KEEP if b.get(k)}
    if b.get("hw") == "g" or GIFT.search(b.get("f", "")):   # a gift says so, and the month (or Christmas)
        b["hw"] = "g"
        day, christmas = b.get("d", ""), b.get("d", "").endswith("-12-25")
        b["f"] = "Christmas gift" if christmas or "christmas" in b.get("f", "").lower() else "Gift"
        if day and not christmas and not b.get("ap"):
            b["d"] = day[:7]
    if b.get("url") and "://" not in b["url"]:   # typed without it, the link would lead back to this site
        b["url"] = "https://" + b["url"]
    if not BACKED.fullmatch(b.get("pv", "")):
        b.pop("pv", None)
    for k in TEXT:
        if k in b:
            b[k] = curl(b[k])
            if MONEY.search(b[k]):
                sys.exit(f"{b['id']}: money in {k!r}, nothing written: {b[k]}")
    return b


def copy_sheets(src: Path, books: list[dict], rest: list[dict]) -> None:
    """The sheets these books use. A cover on them from any other book is painted over."""
    for sheet, key in (("c", "ci"), ("s", "si"), ("t", "ti")):
        shutil.rmtree(OUT / sheet, ignore_errors=True)
        (OUT / sheet).mkdir(parents=True)
        for n in sorted({b[key][0] for b in books if key in b}):
            f = f"{sheet}/{n:02}.webp"
            other = [b[key][1:] for b in rest if b.get(key) and b[key][0] == n]
            if not other:
                shutil.copyfile(src / f, OUT / f)
                continue
            # 3: each cover's edge is repeated around it. ffmpeg, not Pillow: it keeps the colors as they're stored.
            paint = ",".join(f"drawbox={x - 3}:{y - 3}:{w + 6}:{h + 6}:gray:fill" for x, y, w, h in other)
            subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", src / f, "-vf", paint, "-c:v", "libwebp",
                            "-pix_fmt", "yuv420p", "-quality", "98", "-compression_level", "6", OUT / f], check=True)


def words(s: str) -> set[str]:
    return set(re.findall(r"\w+", s.casefold()))


def log_entry(b: dict, old: dict) -> dict:
    """A book as /log shows it: just the month if the day is a guess, and a subtitle only if the log already had one."""
    day, title, sub = b["d"], b["t"], b.get("u", "")
    if b.get("ap"):
        day = day[:7]
    elif old.get("date", "").startswith(day):   # some books come with only a month: keep the day if the log has it
        day = old["date"]
    extra = words(sub) - words(title)
    if len(extra & words(old.get("title", ""))) > len(extra) * .6 and not words(sub) <= words(b.get("a", "")):
        title += (" " if sub.startswith("&") else ": ") + sub
    e = {"source": "books", "id": "books-" + b["id"], "date": day, "title": title, "author": b.get("a"),
         "publisher": b.get("p"), "year": str(b.get("y", "")), "url": b.get("url")}
    return {k: v for k, v in e.items() if v}


def update_log(books: list[dict], rest: list[dict]) -> str:
    """Same order and format as scripts/fetch-life-log.py, which leaves books alone."""
    log = {e["id"]: e for e in json.loads(LOG.read_text(encoding="utf-8"))}
    before = dict(log)
    for b in rest:
        log.pop("books-" + b["id"], None)
    for b in books:
        old = log.pop("books-" + b["id"], {})
        if b.get("d"):   # no date, no place in the log
            log["books-" + b["id"]] = log_entry(b, old)
    entries = sorted(log.values(), key=lambda e: (e.get("date") or "", e.get("id") or ""), reverse=True)
    LOG.write_text(json.dumps(entries, separators=(",", ":")) + "\n", encoding="utf-8")
    changed = sum(1 for k in log if k in before and log[k] != before[k])
    came = [f"\n  + {e['title']}" for k, e in log.items() if k not in before]
    went = [f"\n  - {e['title']}" for k, e in before.items() if k not in log]
    return f"{len(came)} added, {changed} changed, {len(went)} removed" + "".join(came + went)


def main() -> None:
    args = [a for a in sys.argv[1:] if a != "--new-sources-ok"]
    if len(args) != 1:
        sys.exit(__doc__)
    src = Path(args[0])
    lib = json.loads((src / "books.json").read_text(encoding="utf-8"))
    shelves = lib["shelves"]
    if (src / "shelves.json").exists():
        shelves = [[x["k"], x["n"], x.get("c", "")] for x in json.loads((src / "shelves.json").read_text(encoding="utf-8"))["list"]]
    owned, rest = merged(src, lib["books"])
    books = [public(b) for b in owned]

    live = OUT / "books.json"
    known = {b.get("f") for b in json.loads(live.read_text(encoding="utf-8"))["books"]} if live.exists() else set()
    new = sorted({b["f"] for b in books if "f" in b} - known)
    if new and "--new-sources-ok" not in sys.argv:
        sys.exit(f"New sources, nothing written: {', '.join(new)}\nIf none of them is a person, run it again with --new-sources-ok.")
    for b in books:
        photo = src / f"{b.get('img')}.jpg"
        if "img" in b and {m for m, _ in Image.open(photo).applist} - {"APP0"}:   # location, comments
            sys.exit(f"{b['id']}: strip the metadata from {photo.name} first, nothing written")

    copy_sheets(src, books, rest)
    for b in books:
        if "img" in b:
            photo, b["img"] = src / f"{b['img']}.jpg", f"c/{b['id']}.jpg"
            shutil.copyfile(photo, OUT / b["img"])

    row = lambda v: json.dumps(v, ensure_ascii=False, separators=(",", ":"))
    head = ",\n".join(f'"{k}":{row(v)}' for k, v in (("shelves", shelves), ("t", lib["t"]), ("c", lib["c"]), ("z", lib["z"])))
    (OUT / "books.json").write_text("{" + head + ',\n"books":[\n' + ",\n".join(map(row, books)) + "\n]}\n", encoding="utf-8")
    print(f"{len(books)} books -> {OUT / 'books.json'}")
    print(f"/log: {update_log(books, rest)}")


if __name__ == "__main__":
    main()
