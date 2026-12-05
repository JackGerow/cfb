#!/usr/bin/env python3
"""Download the Sports Reference college football tables listed in sr-links.txt.

Each line is a page URL, then the CSV to write. The URL fragment
(`#all_passing_standard`) selects the table on that page. When the fragment
wraps several tables with the same columns, their rows are stacked and a
Group column records each table heading.

Repeated labels such as Yds and TD keep the group shown above them on the
page, so the files contain Passing Yds and Rushing Yds instead of two columns
with the same name. School and player ids are written in columns ending in
-additional.

Files are written to `data/raw`. The site blocks plain downloads, so this
opens a Chrome window. Complete the security check there if it appears.
Later runs reuse that browser profile. Pages load a few seconds apart.

    pip install playwright
    python scripts/fetch_sr_tables.py
"""

from __future__ import annotations

import argparse
import csv
import time
from pathlib import Path
from urllib.parse import urlparse

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
DEFAULT_LINKS = REPO_ROOT / "data" / "raw" / "sr-links.txt"
DEFAULT_OUTPUT = REPO_ROOT / "data" / "raw"
BROWSER_PROFILE = REPO_ROOT / ".sr-browser"
PAGE_DELAY = 5.0

REVEAL_TABLES = r"""
() => {
  const comments = [];
  const walker = document.createTreeWalker(document.body || document, NodeFilter.SHOW_COMMENT);
  while (walker.nextNode()) comments.push(walker.currentNode);
  for (const comment of comments) {
    const html = comment.nodeValue || "";
    if (!html.includes("<table")) continue;
    const parent = comment.parentNode;
    if (!parent) continue;
    if (parent.querySelector && parent.querySelector("table")) continue;
    const holder = document.createElement("div");
    holder.innerHTML = html;
    parent.replaceChild(holder, comment);
  }
}
"""

EXTRACT_TABLES = r"""
() => {
  const clean = (value) => (value || "").replace(/\s+/g, " ").trim();
  const columnName = (cell, counts, group) => {
    const text = clean(cell.innerText);
    const stat = cell.getAttribute("data-stat") || "";
    const over = cell.getAttribute("data-over-header") || group || "";
    const label = text || stat;
    // Short labels such as Tot and Pass are only meaningful with their group.
    const grouped = new Set(["Tot", "TO", "No.", "Pass", "Pen", "Fum", "Int", "Off", "Def"]);
    const rushFirstDowns = text === "Rush" && over === "First Downs";
    if ((counts[label] || 0) < 2 && !(over && grouped.has(text)) && !rushFirstDowns) return label;
    if (over && text) {
      const shown = over === "Turnovers" && text === "TO" ? "Tot" : text;
      const lastWord = over.toLowerCase().split(/\s+/).at(-1);
      if (lastWord === shown.toLowerCase()) return over;
      return `${over} ${shown}`;
    }
    if (stat.endsWith("_points") && text) {
      const side = stat.slice(0, -"_points".length).replace(/_/g, " ");
      const titled = side.replace(/\b\w/g, (letter) => letter.toUpperCase());
      return `${titled} ${text}`;
    }
    return stat || label;
  };
  const entityId = (cell) => {
    const marked = cell.getAttribute("data-append-csv")
      || cell.querySelector("[data-append-csv]")?.getAttribute("data-append-csv")
      || "";
    if (marked) return marked;
    const hrefs = [...cell.querySelectorAll("a[href]")].map((link) => link.getAttribute("href") || "");
    for (const href of hrefs) {
      const schoolOrPlayer = href.match(/\/cfb\/(?:schools|players)\/([^/]+)/);
      if (schoolOrPlayer) return schoolOrPlayer[1];
    }
    const stat = cell.getAttribute("data-stat") || "";
    if (stat.includes("conf")) {
      for (const href of hrefs) {
        const conference = href.match(/\/cfb\/conferences\/([^/]+)/);
        if (conference) return conference[1];
      }
    }
    return "";
  };
  return [...document.querySelectorAll("table.stats_table")].map((table) => {
    const wrap = table.closest("[id^='all_']");
    const heading = clean(wrap?.querySelector("h2")?.innerText) || table.id;
    const headRows = [...table.querySelectorAll("thead tr")];
    const headerCells = [...(headRows.at(-1)?.children || [])];
    const groups = [];
    if (headRows.length > 1) {
      for (const cell of headRows.at(-2).children) {
        const text = clean(cell.innerText);
        for (let extra = 0; extra < (cell.colSpan || 1); extra += 1) groups.push(text);
      }
    }
    const counts = {};
    for (const cell of headerCells) {
      const label = clean(cell.innerText) || cell.getAttribute("data-stat") || "";
      counts[label] = (counts[label] || 0) + 1;
    }
    const header = headerCells.map((cell, index) => columnName(cell, counts, groups[index] || ""));
    const width = header.length;
    const hasId = Array(width).fill(false);
    const rows = [];
    const rowIds = [];
    for (const tr of table.querySelectorAll("tbody tr, tfoot tr")) {
      if (tr.classList.contains("thead") || tr.classList.contains("over_header") || tr.classList.contains("spacer")) {
        continue;
      }
      const values = [];
      const ids = Array(width).fill("");
      let col = 0;
      for (const cell of tr.querySelectorAll("th, td")) {
        const span = cell.colSpan || 1;
        values.push(clean(cell.innerText));
        const marker = entityId(cell);
        if (marker && col < width) {
          ids[col] = marker;
          hasId[col] = true;
        }
        for (let extra = 1; extra < span; extra += 1) values.push("");
        col += span;
      }
      while (values.length < width) values.push("");
      if (values.every((value) => value === "")) continue;
      if (width > 1 && values[0] === header[0] && values[1] === header[1]) continue;
      rows.push(values.slice(0, width));
      rowIds.push(ids);
    }
    const idIndexes = hasId.flatMap((present, index) => (present ? [index] : []));
    for (const index of idIndexes) header.push(`${header[index] || "id"}-additional`);
    rowIds.forEach((ids, rowIndex) => {
      for (const index of idIndexes) rows[rowIndex].push(ids[index] || "");
    });
    return { id: table.id, wrap: wrap ? wrap.id : "", heading, header, rows };
  });
}
"""


def parse_links(path: Path) -> list[tuple[str, str, list[str]]]:
    pages = []
    for line_number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        url, _, rest = line.partition(" ")
        names = [part.strip() for part in rest.split(",") if part.strip()]
        if not url.startswith("http") or not names:
            raise SystemExit(f"{path}:{line_number}: expected a URL and at least one CSV name")
        pages.append((url, urlparse(url).fragment, names))
    if not pages:
        raise SystemExit(f"No table links in {path}")
    return pages


def combine_tables(tables: list[dict]) -> dict:
    """Stack tables that share a column layout, tagging each row with its heading."""
    header = list(tables[0]["header"])
    headings = {table["heading"] for table in tables}
    grouped = len(headings) > 1
    rows = []
    for table in tables:
        if table["header"] != tables[0]["header"]:
            names = ", ".join(f"{item['heading']} ({item['id']})" for item in tables)
            raise SystemExit(f"Refusing to stack tables with different columns: {names}")
        for row in table["rows"]:
            rows.append([table["heading"], *row] if grouped else list(row))
    if grouped:
        header = ["Group", *header]
    heading = tables[0]["heading"] if not grouped else f"{len(tables)} tables"
    return {**tables[0], "heading": heading, "header": header, "rows": rows}


def assign_tables(tables: list[dict], filenames: list[str], fragment: str) -> list[tuple[str, dict]]:
    """Pair the destination file with the table selected by the URL fragment."""
    if len(filenames) != 1 or not fragment:
        names = ", ".join(table["heading"] for table in tables) or "none"
        raise SystemExit(f"Each link needs one CSV name and a #fragment. Headings on the page: {names}")

    matched = [
        table
        for table in tables
        if table["wrap"] == fragment or table["id"] == fragment.removeprefix("all_")
    ]
    if not matched:
        names = ", ".join(f"{table['heading']} [#{table['wrap'] or table['id']}]" for table in tables) or "none"
        raise SystemExit(f"No table for #{fragment}. Tables on the page: {names}")
    if len(matched) == 1:
        chosen = matched[0]
    else:
        chosen = combine_tables(matched)
    if not chosen["rows"]:
        raise SystemExit(f"#{fragment} ({chosen['heading']}) had no data rows")
    return [(filenames[0], chosen)]


def destination(name: str, output_dir: Path) -> Path:
    path = Path(name)
    if path.is_absolute():
        return path
    if len(path.parts) > 1:
        return REPO_ROOT / path
    return output_dir / path.name


def write_table(path: Path, table: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(table["header"])
        writer.writerows(table["rows"])


def launch_browser(playwright):
    kwargs = {
        "user_data_dir": str(BROWSER_PROFILE),
        "headless": False,
        "viewport": {"width": 1280, "height": 900},
        "args": ["--disable-blink-features=AutomationControlled"],
        "ignore_default_args": ["--enable-automation"],
    }
    # Prefer an installed browser. This machine has Edge when Chrome is absent.
    last_error = None
    for channel in ("chrome", "msedge"):
        try:
            return playwright.chromium.launch_persistent_context(channel=channel, **kwargs)
        except Exception as exc:
            last_error = exc
    try:
        return playwright.chromium.launch_persistent_context(**kwargs)
    except Exception as exc:
        raise SystemExit(f"Could not open a browser. Last error: {last_error or exc}") from exc


def fetch_pages(pages: list[tuple[str, str, list[str]]], output_dir: Path, delay: float) -> None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise SystemExit("Install the browser library first: pip install playwright") from exc

    print("Opening Chrome. Complete the security check in that window if it appears.", flush=True)
    with sync_playwright() as playwright:
        context = launch_browser(playwright)
        page = context.pages[0] if context.pages else context.new_page()
        try:
            for index, (url, fragment, filenames) in enumerate(pages):
                if index:
                    time.sleep(delay)
                print(f"Loading {url.split('#')[0]}", flush=True)
                page.goto(url.split("#")[0], wait_until="domcontentloaded", timeout=120000)
                deadline = time.time() + 180
                selector = "table.stats_table"
                if fragment:
                    table_id = fragment.removeprefix("all_")
                    selector = f"#{fragment} table.stats_table, table#{table_id}"
                while time.time() < deadline:
                    page.evaluate(REVEAL_TABLES)
                    if page.query_selector(selector):
                        break
                    title = page.title()
                    if any(word in title.lower() for word in ("moment", "security", "verify", "just a")):
                        print(
                            "  Waiting for the security check. Complete it in the Chrome window if it is waiting on you.",
                            flush=True,
                        )
                    time.sleep(3)
                else:
                    raise SystemExit(
                        f"The stats table did not appear ({page.title()}). Complete the security "
                        "check in the browser window, then run the script again."
                    )
                tables = page.evaluate(EXTRACT_TABLES)
                for filename, table in assign_tables(tables, filenames, fragment):
                    path = destination(filename, output_dir)
                    write_table(path, table)
                    print(
                        f"  {table['heading']} -> {path.relative_to(REPO_ROOT)} ({len(table['rows'])} rows)",
                        flush=True,
                    )
        finally:
            context.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--links", type=Path, default=DEFAULT_LINKS)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--delay", type=float, default=PAGE_DELAY, help="Seconds to wait between pages")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    fetch_pages(parse_links(args.links), args.output, args.delay)


if __name__ == "__main__":
    main()
