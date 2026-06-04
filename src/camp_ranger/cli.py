from __future__ import annotations

import argparse
import calendar
import re
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Iterable
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup, Tag
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.table import Table
from rich.text import Text

from .reserve_california import (
    LA_AREA_PARKS as RDR_LA_AREA_PARKS,
    GRID_CHUNK_DAYS as RDR_GRID_CHUNK_DAYS,
    ReserveCaliforniaClient,
    parse_facility_grid,
)
from .storage import CampRangerStore

BASE_URL = "https://www.parks.ca.gov/AvailabilityInfo"
DEFAULT_PAGE_ID = 644
DEFAULT_PARK_NAME = "Crystal Cove SP"
DEFAULT_START = date(2026, 6, 8)
DEFAULT_END = date(2026, 12, 31)
DEFAULT_NIGHTS = 1
DEFAULT_DELAY_SECONDS = 0.25
GRID_WINDOW_DAYS = 8

LA_AREA_PARKS = [
    (614, "Malibu Creek SP"),
    (616, "Leo Carrillo SP"),
    (630, "Point Mugu SP"),
    (628, "Castaic Lake SRA"),
    (648, "Chino Hills SP"),
    (651, "Lake Perris SRA"),
    (650, "Silverwood Lake SRA"),
    (644, "Crystal Cove SP"),
    (645, "Doheny SB"),
    (646, "San Clemente SB"),
    (647, "San Onofre SB"),
    (660, "South Carlsbad SB"),
    (662, "San Elijo SB"),
    (599, "Carpinteria SB"),
    (601, "El Capitan SB"),
    (603, "Refugio SB"),
    (606, "Gaviota SP"),
    (604, "Emma Wood SB"),
    (607, "McGrath SB"),
    (642, "Bolsa Chica SB"),
]


@dataclass(frozen=True)
class Opening:
    date: date
    unit: str
    campground: str | None = None
    booking_url: str | None = None


@dataclass
class DayResult:
    date: date
    available: bool | None = None
    source: str | None = None
    openings: list[Opening] = field(default_factory=list)


@dataclass
class SiteSummary:
    park_id: int
    park_name: str
    campground: str | None
    unit: str
    hits: int = 0


class AvailabilityClient:
    def __init__(self, delay_seconds: float) -> None:
        self.delay_seconds = max(delay_seconds, 0.0)
        self.last_request_at = 0.0
        self.client = httpx.Client(
            follow_redirects=True,
            timeout=httpx.Timeout(30.0),
            headers={
                "User-Agent": (
                    "camp-ranger/0.1 personal campsite availability checker "
                    "(https://www.parks.ca.gov/AvailabilityInfo)"
                )
            },
        )

    def close(self) -> None:
        self.client.close()

    def get_availability_html(self, page_id: int, arrival: date, nights: int) -> str:
        self._wait_for_rate_limit()
        params = {
            "arrival_date": arrival.isoformat(),
            "length": str(nights),
            "page_id": str(page_id),
        }
        last_error: Exception | None = None
        for attempt in range(1, 4):
            try:
                response = self.client.get(BASE_URL, params=params)
                response.raise_for_status()
                return response.text
            except (httpx.HTTPError, httpx.TimeoutException) as exc:
                last_error = exc
                if attempt < 3:
                    time.sleep(float(attempt))
        raise RuntimeError(f"failed to fetch {BASE_URL} for {arrival}: {last_error}")

    def get_search_html(self) -> str:
        self._wait_for_rate_limit()
        response = self.client.get(BASE_URL)
        response.raise_for_status()
        return response.text

    def _wait_for_rate_limit(self) -> None:
        elapsed = time.monotonic() - self.last_request_at
        if elapsed < self.delay_seconds:
            time.sleep(self.delay_seconds - elapsed)
        self.last_request_at = time.monotonic()


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in {"near-la", "near_la"}:
        return run_near_la(argv[1:])
    if argv and argv[0] == "check":
        argv = argv[1:]

    args = parse_single_args(argv)
    console = Console()

    try:
        start = parse_iso_date(args.start)
        end = parse_iso_date(args.end)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        return 2

    if start > end:
        console.print("[red]--start must be before or equal to --end[/red]")
        return 2
    if args.nights < 1:
        console.print("[red]--nights must be at least 1[/red]")
        return 2

    client = AvailabilityClient(delay_seconds=args.delay)
    try:
        page_id, park_name = resolve_target_park(client, args, console)
        results = check_range(
            client=client,
            page_id=page_id,
            start=start,
            end=end,
            nights=args.nights,
            campground_filter=args.campground,
            daily_only=args.daily_only,
            backfill_missing=True,
            console=console,
        )
    except KeyboardInterrupt:
        console.print("\n[yellow]Stopped.[/yellow]")
        return 130
    except Exception as exc:
        console.print(f"[red]Error: {exc}[/red]")
        return 1
    finally:
        client.close()

    render_report(
        console=console,
        park_name=park_name,
        page_id=page_id,
        start=start,
        end=end,
        nights=args.nights,
        results=results,
        show_sites=args.show_sites,
    )
    return 0


def run_near_la(argv: list[str]) -> int:
    args = parse_near_la_args(argv)
    console = Console()
    parks = RDR_LA_AREA_PARKS
    if args.exclude_crystal_cove:
        parks = [park for park in parks if park.place_id != 635]

    store = CampRangerStore()
    client = ReserveCaliforniaClient(delay_seconds=args.delay)
    site_summaries: list[SiteSummary] = []
    try:
        console.print(f"[bold]Loading existing sites for {len(parks)} LA-area parks[/bold]")
        for index, park in enumerate(parks, start=1):
            console.print(f"[dim]{index:02d}/{len(parks)}[/dim] {park.name}")
            facilities = client.get_facilities(park, DEFAULT_START)
            for facility in facilities:
                raw = None if args.refresh else store.get_grid(facility.facility_id, DEFAULT_START)
                if raw is None:
                    raw = client.get_grid_raw(
                        facility.facility_id,
                        DEFAULT_START,
                        DEFAULT_START + timedelta(days=RDR_GRID_CHUNK_DAYS - 1),
                    )
                    store.put_grid(facility.facility_id, DEFAULT_START, raw)
                grid = parse_facility_grid(raw, facility)
                for unit_availability in grid.units:
                    site_summaries.append(
                        SiteSummary(
                            park_id=park.place_id,
                            park_name=park.name,
                            campground=facility.name,
                            unit=unit_availability.unit.name,
                        )
                    )
    except KeyboardInterrupt:
        console.print("\n[yellow]Stopped.[/yellow]")
        return 130
    except Exception as exc:
        console.print(f"[red]Error: {exc}[/red]")
        return 1
    finally:
        client.close()

    render_near_la_site_table(console, sorted(
        site_summaries,
        key=lambda summary: (
            summary.park_name,
            summary.campground or "",
            natural_sort_key(summary.unit),
        ),
    ))
    return 0


def parse_single_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="camp-ranger",
        description="Check California State Parks campsite availability.",
    )
    parser.add_argument(
        "command",
        nargs="?",
        choices=["check"],
        help=argparse.SUPPRESS,
    )
    parser.add_argument("--page-id", type=int, help="parks.ca.gov page_id to check.")
    parser.add_argument(
        "--park-name",
        help=(
            "Park name to resolve from the State Parks availability dropdown. "
            "If --page-id is also set, this is only used as the display name."
        ),
    )
    parser.add_argument("--start", default=DEFAULT_START.isoformat())
    parser.add_argument("--end", default=DEFAULT_END.isoformat())
    parser.add_argument("--nights", type=int, default=DEFAULT_NIGHTS)
    parser.add_argument(
        "--campground",
        help="Optional campground/table substring filter, for example 'Moro'.",
    )
    parser.add_argument(
        "--daily-only",
        action="store_true",
        help="Check each arrival date directly instead of trying 8-day grids first.",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY_SECONDS,
        help="Seconds to wait between requests. Default: 0.25.",
    )
    parser.add_argument(
        "--show-sites",
        action="store_true",
        help="Print individual campsite openings when the grid exposes them.",
    )
    return parser.parse_args(argv)


def parse_near_la_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="camp-ranger near-la",
        description="List existing ReserveCalifornia sites for nearby LA-area parks.",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY_SECONDS,
        help="Seconds to wait between requests. Default: 0.25.",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Ignore cached inventory grid payloads and fetch fresh data.",
    )
    parser.add_argument(
        "--exclude-crystal-cove",
        action="store_true",
        help="Omit Crystal Cove SP from the LA-area scan.",
    )
    return parser.parse_args(argv)


def parse_iso_date(value: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"invalid date {value!r}; expected YYYY-MM-DD") from exc


def resolve_target_park(
    client: AvailabilityClient, args: argparse.Namespace, console: Console
) -> tuple[int, str]:
    if args.page_id is not None:
        return args.page_id, args.park_name or f"page_id={args.page_id}"

    if args.park_name:
        console.print(f"Resolving park name: [bold]{args.park_name}[/bold]")
        parks = parse_park_options(client.get_search_html())
        page_id, park_name = find_park(parks, args.park_name)
        return page_id, park_name

    return DEFAULT_PAGE_ID, DEFAULT_PARK_NAME


def parse_park_options(html: str) -> dict[int, str]:
    soup = BeautifulSoup(html, "html.parser")
    parks: dict[int, str] = {}
    for option in soup.select("select#page_id option, select[name='page_id'] option"):
        value = option.get("value")
        name = option.get_text(" ", strip=True)
        if not value or not name:
            continue
        try:
            parks[int(value)] = name
        except ValueError:
            continue
    if not parks:
        raise RuntimeError("could not find park options on the availability page")
    return parks


def find_park(parks: dict[int, str], query: str) -> tuple[int, str]:
    normalized_query = normalize_text(query)
    exact = [
        (page_id, name)
        for page_id, name in parks.items()
        if normalize_text(name) == normalized_query
    ]
    if len(exact) == 1:
        return exact[0]

    partial = [
        (page_id, name)
        for page_id, name in parks.items()
        if normalized_query in normalize_text(name)
    ]
    if len(partial) == 1:
        return partial[0]
    if partial:
        matches = ", ".join(f"{name} ({page_id})" for page_id, name in partial[:10])
        raise RuntimeError(f"park name is ambiguous. Matches: {matches}")
    raise RuntimeError(f"no park matched {query!r}")


def normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", value.casefold()).strip()


def check_range(
    *,
    client: AvailabilityClient,
    page_id: int,
    start: date,
    end: date,
    nights: int,
    campground_filter: str | None,
    daily_only: bool,
    backfill_missing: bool,
    console: Console,
) -> dict[date, DayResult]:
    results = {day: DayResult(date=day) for day in iter_dates(start, end)}

    if not daily_only:
        weekly_starts = list(iter_grid_starts(start, end))
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            console=console,
            transient=True,
        ) as progress:
            task = progress.add_task(
                f"Checking {len(weekly_starts)} 8-day availability grids...",
                total=None,
            )
            for grid_start in weekly_starts:
                html = client.get_availability_html(page_id, grid_start, nights)
                merge_grid_results(
                    results,
                    parse_grid(html, start, end, campground_filter),
                )
                summary = parse_summary_availability(html)
                if results[grid_start].available is None and summary is not None:
                    results[grid_start].available = summary
                    results[grid_start].source = "summary"
                progress.update(task, advance=1)

    missing = [
        day
        for day, result in results.items()
        if result.available is None and (backfill_missing or daily_only)
    ]
    if missing:
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            console=console,
            transient=True,
        ) as progress:
            task = progress.add_task(
                f"Backfilling {len(missing)} daily checks...",
                total=None,
            )
            for day in missing:
                html = client.get_availability_html(page_id, day, nights)
                summary = parse_summary_availability(html)
                results[day].available = bool(summary)
                results[day].source = "summary"
                progress.update(task, advance=1)

    return results


def parse_grid(
    html: str,
    start: date,
    end: date,
    campground_filter: str | None,
) -> dict[date, DayResult]:
    soup = BeautifulSoup(html, "html.parser")
    parsed: dict[date, DayResult] = {}
    campground_query = normalize_text(campground_filter) if campground_filter else None

    for table in soup.select("table.campground-table"):
        campground_name = find_campground_name(table)
        if campground_query and campground_query not in normalize_text(campground_name):
            continue

        headers = [
            parse_state_parks_date(th.get_text(" ", strip=True))
            for th in table.select("thead th")[1:]
        ]
        rows = table.select("tbody tr")
        for day in headers:
            if day is not None and start <= day <= end:
                parsed.setdefault(day, DayResult(date=day, available=False, source="grid"))

        for row in rows:
            cells = row.find_all("td", recursive=False)
            if len(cells) < 2:
                continue
            unit = cells[0].get_text(" ", strip=True)
            for day, cell in zip(headers, cells[1:], strict=False):
                if day is None or day < start or day > end:
                    continue
                day_result = parsed.setdefault(
                    day, DayResult(date=day, available=False, source="grid")
                )
                if cell_has_availability(cell):
                    day_result.available = True
                    day_result.source = "grid"
                    day_result.openings.append(
                        Opening(
                            date=day,
                            unit=unit,
                            campground=campground_name or None,
                            booking_url=find_cell_link(cell),
                        )
                    )

    return parsed


def find_campground_name(table: Tag) -> str:
    card = find_parent_with_class(table, "card")
    if card is not None:
        header = card.find(class_=re.compile(r"\bcard-header\b"))
        if header is not None:
            return clean_campground_name(header.get_text(" ", strip=True))
    heading = table.find_previous(["h2", "h3", "h4"])
    if heading is not None:
        return clean_campground_name(heading.get_text(" ", strip=True))
    return ""


def clean_campground_name(value: str) -> str:
    value = re.sub(r"\s+", " ", value).strip()
    value = re.sub(
        r"\s*Book your campsite at ReserveCalifornia(?:\.com)?\s*$",
        "",
        value,
        flags=re.IGNORECASE,
    )
    return value


def find_parent_with_class(tag: Tag, class_name: str) -> Tag | None:
    current = tag.parent
    while isinstance(current, Tag):
        classes = current.get("class", [])
        if class_name in classes:
            return current
        current = current.parent
    return None


def parse_state_parks_date(value: str) -> date | None:
    value = value.strip()
    for fmt in ("%m/%d/%Y", "%-m/%-d/%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def cell_has_availability(cell: Tag) -> bool:
    classes = set(cell.get("class", []))
    if "availability" in classes:
        return True
    title = " ".join(span.get("title", "") for span in cell.find_all(title=True))
    return "available" in title.casefold() and "unavailable" not in title.casefold()


def find_cell_link(cell: Tag) -> str | None:
    link = cell.find("a", href=True)
    if link is None:
        return None
    return urljoin(BASE_URL, str(link["href"]))


def merge_grid_results(
    results: dict[date, DayResult],
    grid_results: dict[date, DayResult],
) -> None:
    seen_openings: set[tuple[date, str, str | None]] = set()
    for day, day_result in results.items():
        for opening in day_result.openings:
            seen_openings.add((opening.date, opening.unit, opening.campground))

    for day, grid_result in grid_results.items():
        existing = results[day]
        if grid_result.available:
            existing.available = True
            existing.source = "grid"
        elif existing.available is None:
            existing.available = False
            existing.source = "grid"

        for opening in grid_result.openings:
            key = (opening.date, opening.unit, opening.campground)
            if key not in seen_openings:
                existing.openings.append(opening)
                seen_openings.add(key)


def parse_summary_availability(html: str) -> bool | None:
    text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True)
    match = re.search(r"\bAvailability:\s*(Yes|No)\b", text, re.IGNORECASE)
    if not match:
        return None
    return match.group(1).casefold() == "yes"


def render_report(
    *,
    console: Console,
    park_name: str,
    page_id: int,
    start: date,
    end: date,
    nights: int,
    results: dict[date, DayResult],
    show_sites: bool,
) -> None:
    available_days = [day for day, result in results.items() if result.available]
    unavailable_days = [day for day, result in results.items() if result.available is False]
    unknown_days = [day for day, result in results.items() if result.available is None]

    console.print()
    console.print(
        f"[bold]{park_name}[/bold] ([cyan]page_id={page_id}[/cyan]), "
        f"{nights} night{'s' if nights != 1 else ''}, "
        f"{start.isoformat()} to {end.isoformat()}"
    )
    console.print(
        f"[green]+ available[/green]  [red]- unavailable[/red]  "
        f"[yellow]? unknown[/yellow]"
    )
    console.print()
    render_calendars(console, start, end, results)

    console.print()
    console.print(
        f"[bold]Summary:[/bold] {len(available_days)} available, "
        f"{len(unavailable_days)} unavailable, {len(unknown_days)} unknown"
    )
    if available_days:
        console.print("[bold green]Available dates:[/bold green]")
        render_available_dates(console, available_days)
    else:
        console.print("[bold yellow]No available dates found in this range.[/bold yellow]")

    if show_sites:
        render_site_details(console, results)


def render_calendars(
    console: Console,
    start: date,
    end: date,
    results: dict[date, DayResult],
) -> None:
    current = date(start.year, start.month, 1)
    last_month = date(end.year, end.month, 1)
    while current <= last_month:
        table = Table(title=current.strftime("%B %Y"), show_header=True, box=None)
        for day_name in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"):
            table.add_column(day_name, justify="center", no_wrap=True)

        for week in calendar.Calendar(firstweekday=calendar.MONDAY).monthdatescalendar(
            current.year, current.month
        ):
            table.add_row(
                *[calendar_cell(day, current.month, start, end, results) for day in week]
            )
        console.print(table)
        current = add_month(current)


def calendar_cell(
    day: date,
    month: int,
    start: date,
    end: date,
    results: dict[date, DayResult],
) -> Text:
    if day.month != month:
        return Text("   ", style="dim")
    if day < start or day > end:
        return Text(f"{day.day:02d}.", style="dim")

    result = results.get(day)
    if result is None or result.available is None:
        return Text(f"{day.day:02d}?", style="yellow")
    if result.available:
        return Text(f"{day.day:02d}+", style="bold green")
    return Text(f"{day.day:02d}-", style="red")


def render_available_dates(console: Console, available_days: list[date]) -> None:
    grouped: dict[str, list[str]] = defaultdict(list)
    for day in available_days:
        grouped[day.strftime("%B %Y")].append(day.strftime("%Y-%m-%d"))
    for month, days in grouped.items():
        console.print(f"  [bold]{month}:[/bold] {', '.join(days)}")


def render_site_details(console: Console, results: dict[date, DayResult]) -> None:
    console.print()
    console.print("[bold]Site details:[/bold]")
    printed_any = False
    for day in sorted(results):
        result = results[day]
        if not result.available:
            continue
        printed_any = True
        if not result.openings:
            console.print(f"  {day.isoformat()}: availability reported by summary")
            continue
        console.print(f"  [bold]{day.isoformat()}[/bold]")
        for opening in result.openings:
            label = opening.unit
            if opening.campground:
                label = f"{opening.campground} - {label}"
            if opening.booking_url:
                console.print(f"    {label}: {opening.booking_url}")
            else:
                console.print(f"    {label}")
    if not printed_any:
        console.print("  No site-level openings to show.")


def natural_sort_key(value: str) -> list[tuple[int, int | str]]:
    return [
        (0, int(part)) if part.isdigit() else (1, part.casefold())
        for part in re.split(r"(\d+)", value)
        if part
    ]


def render_near_la_site_table(
    console: Console,
    site_summaries: list[SiteSummary],
) -> None:
    console.print(f"[bold green]Available sites ({len(site_summaries)}):[/bold green]")
    table = Table(show_header=True)
    table.add_column("Park", overflow="fold")
    table.add_column("Campground", overflow="fold")
    table.add_column("Site", overflow="fold")
    for summary in site_summaries:
        table.add_row(
            summary.park_name,
            summary.campground or "-",
            summary.unit,
        )
    console.print(table)


def nights_label(nights: int) -> str:
    return f"{nights} night{'s' if nights != 1 else ''}"


def iter_dates(start: date, end: date) -> Iterable[date]:
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def iter_grid_starts(start: date, end: date) -> Iterable[date]:
    current = start
    while current <= end:
        yield current
        current += timedelta(days=GRID_WINDOW_DAYS)


def add_month(value: date) -> date:
    if value.month == 12:
        return date(value.year + 1, 1, 1)
    return date(value.year, value.month + 1, 1)


if __name__ == "__main__":
    sys.exit(main())
