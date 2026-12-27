from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

from fastapi import FastAPI, HTTPException, Response
from fastapi.staticfiles import StaticFiles

from . import analysis, parser, scoringdance, scraper
from .models import AnalysisResponse, Event
from .parser import Division

app = FastAPI(title="sugar-push-stats")

STATIC_DIR = Path(__file__).resolve().parent.parent / "public"


def _cdn_cache(response: Response, settled: bool, complete: bool = True) -> None:
    """Let Vercel's CDN cache API responses: settled results are immutable,
    recent events are still being posted, and a response missing data because a
    fetch failed shouldn't stick at all. No effect when self-hosted."""
    if not complete:
        response.headers["Cache-Control"] = "no-store"
    elif settled:
        response.headers["Cache-Control"] = "s-maxage=604800, stale-while-revalidate=86400"
    else:
        response.headers["Cache-Control"] = "s-maxage=1800, stale-while-revalidate=86400"


def _fetch_sd(path: str, year: int, settled: bool = False) -> str:
    return scraper.fetch(path, year, base=scoringdance.BASE_URL,
                         cache_prefix="scoringdance_", settled=settled)


def _eepro_events(year: int) -> list[Event]:
    return parser.parse_year_index(scraper.fetch(f"{year}/", year), year)


def _scoringdance_events(year: int) -> list[Event]:
    # The index covers every year and keeps growing, so it's always "current".
    html = _fetch_sd(scoringdance.INDEX_PATH, date.today().year)
    try:
        return scoringdance.parse_index(html, year)
    except (ValueError, KeyError) as e:
        raise scraper.FetchError(f"Could not read the scoring.dance event list: {e}") from e


@app.get("/api/events", response_model=list[Event])
def list_events(year: int, response: Response) -> list[Event]:
    if not 2000 <= year <= 2100:
        raise HTTPException(400, "year out of range")
    # Either source alone is still useful, so only fail when both do.
    events, errors = [], []
    for load in (_eepro_events, _scoringdance_events):
        try:
            events.extend(load(year))
        except scraper.FetchError as e:
            errors.append(str(e))
    if not events:
        if errors:
            raise HTTPException(502, "; ".join(errors))
        raise HTTPException(404, f"No events found for {year}")
    events.sort(key=lambda e: e.start or date.min, reverse=True)
    _cdn_cache(response, settled=year < date.today().year, complete=not errors)
    return events


def _load_eepro(ev: Event, year: int) -> tuple[list[tuple[str, list[Division]]], list[str], bool]:
    loaded, warnings, complete = [], [], True
    for page in ev.pages:
        try:
            html = scraper.fetch(f"{ev.slug}/{page.file}", year)
        except scraper.FetchError as e:
            warnings.append(f"{page.label}: {e}")
            complete = False
            continue
        loaded.append((page.label, parser.parse_results_page(html)))
    return loaded, warnings, complete


def _load_scoringdance(ev: Event, year: int, settled: bool) -> tuple[list[tuple[str, list[Division]]], list[str], bool]:
    root = f"events/{ev.slug.removeprefix(scoringdance.SLUG_PREFIX)}/results"
    try:
        pages = scoringdance.parse_event_rounds(_fetch_sd(f"{root}/", year, settled))
    except scraper.FetchError as e:
        raise HTTPException(502, str(e))

    def load(page):
        try:
            return scoringdance.parse_round_page(_fetch_sd(f"{root}/{page.file}", year, settled), page.label)
        except scraper.FetchError as e:
            return e

    # One page per round means dozens per event: too slow one at a time.
    loaded, warnings, complete = [], [], True
    with ThreadPoolExecutor(max_workers=6) as pool:
        for page, result in zip(pages, pool.map(load, pages)):
            if isinstance(result, scraper.FetchError):
                warnings.append(f"{page.label}: {result}")
                complete = False
            else:
                loaded.append((page.label, result))
    return loaded, warnings, complete


@app.get("/api/analysis", response_model=AnalysisResponse)
def analyze_event(year: int, event: str, response: Response) -> AnalysisResponse:
    from_sd = event.startswith(scoringdance.SLUG_PREFIX)
    try:
        listed = _scoringdance_events(year) if from_sd else _eepro_events(year)
    except scraper.FetchError as e:
        raise HTTPException(502, str(e))
    ev = next((e for e in listed if e.slug == event), None)
    if ev is None:
        raise HTTPException(404, f"Event '{event}' not found in {year}")

    settled = year < date.today().year
    if from_sd:
        # Corrections happen in the days after an event, not weeks later.
        settled = ev.end is not None and date.today() - ev.end > timedelta(days=14)
        loaded, warnings, complete = _load_scoringdance(ev, year, settled)
    else:
        loaded, warnings, complete = _load_eepro(ev, year)

    divisions, deviations = [], []
    for label, parsed in loaded:
        if not parsed:
            warnings.append(f"{label}: no parseable division tables")
            continue
        for div in parsed:
            result, points, w = analysis.analyze_division(div, label)
            divisions.append(result)
            deviations.extend(points)
            warnings.extend(w)

    if not deviations:
        raise HTTPException(404, f"No judge marks could be parsed for '{ev.name}'")

    _cdn_cache(response, settled, complete)
    return AnalysisResponse(
        year=year,
        event=ev.slug,
        event_name=ev.name,
        divisions=divisions,
        deviations=deviations,
        warnings=warnings,
    )


# Local/self-hosted serving; on Vercel the CDN serves public/ directly and
# only /api/* reaches this app (and the directory may be absent from the
# function bundle, hence the guard).
if STATIC_DIR.is_dir():
    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
