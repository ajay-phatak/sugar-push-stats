"""scoring.dance as a second results source, limited to West Coast Swing.

The site also hosts bachata, zouk, salsa, ceroc and country events, and some
WCS events run side contests in other dances, so filtering happens twice: by
event (the site's own council flags) and by division name.
"""

import json
import re
from datetime import date

from bs4 import BeautifulSoup

from .models import Event, EventPage
from .parser import CompetitorRow, Division

BASE_URL = "https://scoring.dance/enUS"
INDEX_PATH = "recent"  # every past event, as JSON embedded in a script tag
SLUG_PREFIX = "sd-"

_WCS_NAME = re.compile(r"\bwcs\b|west coast swing|westie", re.I)
_OTHER_DANCE = re.compile(
    r"country|(two|2)[\s-]*step|\bc2s|\bnc2|night\s*club|hustle|line\s*dance"
    r"|\bshag\b|lindy|balboa|\bblues\b|bachata|zouk|salsa|kizomba|ceroc|\bsilc\b"
    r"|swedish fox|tango|waltz|\bcha[\s-]?cha|ballroom|triple challenge",
    re.I,
)
_ROUND_LABELS = {
    "prelim": ("prelims", "Prelims"),
    "quarter": ("prelims", "Quarters"),
    "semi": ("prelims", "Semis"),
    "final": ("finals", "Finals"),
}


def _is_wcs_event(e: dict) -> bool:
    name = e.get("name") or ""
    if _OTHER_DANCE.search(name):
        return False
    if e.get("is_wsdc") == "1" or _WCS_NAME.search(name):
        return True
    # Older WCS events predate the flags and have them all unset. An explicit
    # "0" means the organizer said it isn't a WSDC event (ceroc, salsa, ...).
    other_council = any(
        e.get(k) == "1" for k in ("is_bzdc", "is_bachatacouncil", "is_country")
    )
    return e.get("is_wsdc") is None and not other_council


def is_wcs_division(name: str) -> bool:
    if re.search(r"triple challenge.*\bwcs\b", name, re.I):
        return True
    return not _OTHER_DANCE.search(name)


def _format_dates(start: date, end: date) -> str:
    """Match eepro's style: "July 9-12, 2026" / "July 30-Aug 2, 2026"."""
    first = f"{start:%B} {start.day}"
    if start == end:
        return f"{first}, {end.year}"
    if start.month == end.month:
        return f"{first}-{end.day}, {end.year}"
    return f"{first}-{end:%b} {end.day}, {end.year}"


def _clean_name(name: str, year: int) -> str:
    # The UI always shows the year next to the name; "2026/27" is left alone.
    return re.sub(rf"(\s+-)?\s+{year}(?![\d/])", "", name).strip()


def parse_index(html: str, year: int) -> list[Event]:
    """WCS events of `year` with published results (pages not filled in)."""
    start = html.find('[{"')
    if start < 0:
        raise ValueError("scoring.dance event list not found in page")
    raw, _ = json.JSONDecoder().raw_decode(html[start:])
    events = []
    for e in raw:
        if not e["dt_event_from"].startswith(str(year)):
            continue
        if not e.get("dt_publish") or not _is_wcs_event(e):
            continue
        first = date.fromisoformat(e["dt_event_from"][:10])
        last = date.fromisoformat(e["dt_event_to"][:10])
        events.append(Event(
            slug=f"{SLUG_PREFIX}{e['id']}",
            name=_clean_name(e["name"], year),
            dates=_format_dates(first, last),
            pages=[],
            source="scoring.dance",
            start=first,
            end=last,
        ))
    return events


def parse_event_rounds(html: str) -> list[EventPage]:
    """WCS rounds linked from an event's results page."""
    soup = BeautifulSoup(html, "html.parser")
    pages: dict[str, EventPage] = {}
    for a in soup.select('a[href*="/results/"]'):
        m = re.search(r"/results/(\d+\.html)$", a["href"])
        label = a.get_text(" ", strip=True)
        if m and is_wcs_division(label):
            pages.setdefault(m.group(1), EventPage(file=m.group(1), label=label))
    return list(pages.values())


def parse_round_page(html: str, label: str) -> list[Division]:
    """One page is one round: a single table, or two for Jack & Jill callback
    rounds, where leaders are listed first and followers second."""
    m = re.search(r"^(.*?)\s+(prelim|quarter|semi|final)$", label, re.I)
    base, suffix = (m.group(1), m.group(2).lower()) if m else (label, "final")
    round_, round_label = _ROUND_LABELS[suffix]
    # Chart labels are cut to ~20 characters on phones: keep names short enough
    # that the role stays visible.
    base = re.sub(r"^WCS\s+(?=[A-Z][a-z])", "", base)
    base = re.sub(r"Jack\s*&\s*Jill", "J&J", base, flags=re.I)

    # The results are a small part of the page; parsing only them is much faster.
    start, end = html.find("<table"), html.rfind("</table>")
    if start < 0 or end < 0:
        return []
    tables = BeautifulSoup(html[start:end + 8], "html.parser").find_all("table")

    divisions = []
    for i, table in enumerate(tables):
        role = ""
        if len(tables) == 2 and round_ == "prelims":
            role = "Leader " if i == 0 else "Follower "
        name = f"{base} {role}{round_label}"
        div = _parse_table(table, name, round_)
        if div is not None:
            divisions.append(div)
    return divisions


def _parse_table(table, name: str, round_: str) -> Division | None:
    header = table.find("tr")
    if header is None:
        return None
    judge_cols: dict[int, str] = {}
    place_col = None
    for i, th in enumerate(header.find_all("th")):
        title = (th.get("title") or "").strip()
        # The chief judge only breaks ties: their column is blank or holds raw
        # scores on a different scale, so it can't be compared with the panel.
        if title and "(chiefjudge)" not in title.lower():
            judge_cols[i] = title
        elif th.find("img", alt="Placement"):
            place_col = i
    if not judge_cols:
        return None
    first_judge = min(judge_cols)

    kind = "ordinal" if round_ == "finals" else "callback"
    rows = []
    for tr in table.find_all("tr", attrs={"data-state": True}):
        if "is_scratched" in tr.get("class", []):
            continue
        cells = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        # Column 0 is the bib; the rest before the judges are dancer names.
        competitor = " and ".join(c for c in cells[1:first_judge] if c)
        # "No" is always written out here, so a blank is a judge who didn't
        # score this competitor and must not count as a mark.
        marks = {j: cells[i] for i, j in judge_cols.items() if i < len(cells) and cells[i]}
        if not competitor or not marks:
            continue
        place = promoted = None
        if kind == "ordinal":
            m = re.match(r"\d+", cells[place_col]) if place_col is not None else None
            if m is None:
                continue
            place = int(m.group())
        else:
            promoted = tr["data-state"] == "CB"
            # Violation flags are appended to the mark ("No SV"); keep the mark.
            marks = {j: v.split()[0] for j, v in marks.items()}
        rows.append(CompetitorRow(competitor=competitor, place=place, promoted=promoted, marks=marks))

    # Without any callbacks recorded there is no outcome to compare against.
    if not rows or (kind == "callback" and not any(r.promoted for r in rows)):
        return None
    scored = {j for r in rows for j in r.marks}
    judges = [j for j in judge_cols.values() if j in scored]
    return Division(name=name, kind=kind, round=round_, judges=judges, rows=rows)
