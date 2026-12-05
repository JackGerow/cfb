#!/usr/bin/env python3
"""Download the Covers college football injury report listed in injuries-links.txt.

Each line is a page URL, then the CSV to write. The page lists every school
and, under it, each injured player with position, status, and a note. Status
text such as "Questionable - Undisclosed (Sun, Oct 18)" is split into Status,
Injury, and Updated.

School-additional uses the same ids as the Sports Reference tables when the
school name matches data/raw/standings.csv. Team-additional is the Covers
team slug from the page URL.

    python scripts/fetch_covers_injuries.py
"""

from __future__ import annotations

import argparse
import csv
import html
import re
import urllib.request
from datetime import date
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
DEFAULT_LINKS = REPO_ROOT / "data" / "raw" / "injuries-links.txt"
DEFAULT_OUTPUT = REPO_ROOT / "data" / "raw"
STANDINGS = REPO_ROOT / "data" / "raw" / "standings.csv"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

COLUMNS = [
    "School",
    "Player",
    "POS",
    "Status",
    "Injury",
    "Updated",
    "Comment",
    "School-additional",
    "Team-additional",
]

TEAM_RE = re.compile(
    r'covers-CoversMatchups-teamName">\s*'
    r'<a[^>]+href="/sport/football/ncaaf/teams/main/(?P<slug>[^"]+)"[^>]*>\s*'
    r"(?P<school>.*?)<br>\s*<span>(?P<nickname>.*?)</span>",
    re.S,
)
PLAYER_RE = re.compile(
    r"<span class='player-link'>\s*(?P<player>.*?)\s*</span>\s*</td>\s*"
    r"<td>(?P<pos>.*?)</td>\s*"
    r"<td>(?P<status_html>.*?)</td>\s*"
    r"<td>.*?</td>\s*</tr>\s*"
    r'<tr[^>]*>\s*<td[^>]*>\s*<div class="col-xs-12 covers-CoversMatchups-injuryCopy">\s*'
    r"(?P<comment>.*?)\s*</div>",
    re.S,
)
STATUS_RE = re.compile(
    r"<b>(?P<label>.*?)</b>(?:<br>\(\s*(?P<updated>.*?)\))?",
    re.S,
)
SEASON_RE = re.compile(r"(20\d\d)-20\d\d")

# Covers abbreviates these schools. The value is the Sports Reference school id.
COVERS_SLUGS = {
    "hawai-i-rainbow-warriors": "hawaii",
    "middle-tennessee-blue-raiders": "middle-tennessee-state",
    "southern-miss-golden-eagles": "southern-mississippi",
    "tcu-horned-frogs": "texas-christian",
    "uconn-huskies": "connecticut",
    "umass-minutemen": "massachusetts",
    "unlv-rebels": "nevada-las-vegas",
}


def clean(value: str) -> str:
    text = html.unescape(value)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def parse_links(path: Path) -> list[tuple[str, str]]:
    pages = []
    for line_number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        url, _, name = line.partition(" ")
        name = name.strip()
        if not url.startswith("http") or not name:
            raise SystemExit(f"{path}:{line_number}: expected a URL and a CSV name")
        pages.append((url, name))
    if not pages:
        raise SystemExit(f"No injury links in {path}")
    return pages


def fetch_html(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read().decode("utf-8", "replace")
    except urllib.error.URLError as exc:
        raise SystemExit(f"Could not download {url}: {exc}") from exc


def load_school_ids(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    with path.open(encoding="utf-8", newline="") as handle:
        return {
            row["School"]: row["School-additional"]
            for row in csv.DictReader(handle)
            if row.get("School") and row.get("School-additional")
        }


def school_id_for(school: str, slug: str, school_ids: dict[str, str]) -> str:
    """Match a Covers school to the id used in the Sports Reference tables."""
    if school in school_ids:
        return school_ids[school]
    if slug in COVERS_SLUGS:
        return COVERS_SLUGS[slug]
    # Covers slugs look like "air-force-falcons"; the reference id is the school portion.
    prefixes = [
        school_id
        for school_id in set(school_ids.values())
        if slug == school_id or slug.startswith(school_id + "-")
    ]
    if prefixes:
        return max(prefixes, key=len)
    return ""


def season_start(page_html: str) -> int:
    match = SEASON_RE.search(page_html)
    if match:
        return int(match.group(1))
    return date.today().year


MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}


def updated_date(text: str, start_year: int) -> str:
    cleaned = clean(text)
    match = re.search(r"([A-Za-z]{3})\s+(\d{1,2})", cleaned)
    if not match:
        return cleaned
    month = MONTHS.get(match.group(1).lower())
    if month is None:
        return cleaned
    # The report covers one season. Fall dates belong to the first year.
    year = start_year if month >= 8 else start_year + 1
    return date(year, month, int(match.group(2))).isoformat()


def split_status(status_html: str, start_year: int) -> tuple[str, str, str]:
    match = STATUS_RE.search(status_html)
    if not match:
        return clean(status_html), "", ""
    label = clean(match.group("label"))
    status, separator, injury = label.partition(" - ")
    if not separator:
        injury = ""
    updated = updated_date(match.group("updated") or "", start_year)
    return status, injury, updated


def parse_injuries(page_html: str, school_ids: dict[str, str]) -> tuple[list[dict], list[str]]:
    start_year = season_start(page_html)
    blocks = page_html.split("covers-CoversSeasonInjuries-blockContainer")[1:]
    if not blocks:
        raise SystemExit("The injury report was not on the page. The Covers layout may have changed.")

    rows = []
    unmatched = []
    for block in blocks:
        team = TEAM_RE.search(block)
        if not team:
            raise SystemExit("A team block had no school name.")
        school = clean(team.group("school"))
        slug = team.group("slug")
        school_id = school_id_for(school, slug, school_ids)
        if school and not school_id and school not in unmatched:
            unmatched.append(school)
        players = list(PLAYER_RE.finditer(block))
        if block.count("player-link") != len(players):
            raise SystemExit(f"Could not read every injury row for {school}.")
        for player in players:
            status, injury, updated = split_status(player.group("status_html"), start_year)
            rows.append(
                {
                    "School": school,
                    "Player": clean(player.group("player")),
                    "POS": clean(player.group("pos")),
                    "Status": status,
                    "Injury": injury,
                    "Updated": updated,
                    "Comment": clean(player.group("comment")),
                    "School-additional": school_id,
                    "Team-additional": slug,
                }
            )
    if not rows:
        raise SystemExit("The injury report had no players.")
    return rows, unmatched


def destination(name: str, output_dir: Path) -> Path:
    path = Path(name)
    if path.is_absolute():
        return path
    if len(path.parts) > 1:
        return REPO_ROOT / path
    return output_dir / path.name


def write_rows(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def fetch_pages(pages: list[tuple[str, str]], output_dir: Path) -> None:
    school_ids = load_school_ids(STANDINGS)
    for url, filename in pages:
        print(f"Loading {url}", flush=True)
        rows, unmatched = parse_injuries(fetch_html(url), school_ids)
        path = destination(filename, output_dir)
        write_rows(path, rows)
        print(f"  {len(rows)} injuries -> {path.relative_to(REPO_ROOT)}", flush=True)
        if unmatched:
            print("  No standings id for: " + ", ".join(unmatched), flush=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--links", type=Path, default=DEFAULT_LINKS)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    fetch_pages(parse_links(args.links), args.output)


if __name__ == "__main__":
    main()
