from __future__ import annotations

import argparse
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo

from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.table import Table

from .notify import NotifierConfigError, TwilioSmsNotifier
from .reserve_california import (
    DEFAULT_LATITUDE,
    DEFAULT_LONGITUDE,
    GRID_CHUNK_DAYS,
    LA_AREA_PARKS,
    FacilityRef,
    ParkRef,
    ReserveCaliforniaClient,
    UnitAvailability,
    UnitRef,
    parse_facility_grid,
)
from .storage import AvailabilityState, CampRangerStore


PACIFIC = ZoneInfo("America/Los_Angeles")
DEFAULT_MONITOR_NAME = "crystal-cove-moro"
DEFAULT_END = date(2026, 12, 31)
DEFAULT_NIGHTS = 1
DEFAULT_DELAY_SECONDS = 0.25
DEFAULT_PARK = LA_AREA_PARKS[0]
BOOKING_URL_TEMPLATE = "https://www.reservecalifornia.com/Web/#!park/{place_id}"


@dataclass(frozen=True)
class MonitorResult:
    park: ParkRef
    facilities: list[FacilityRef]
    observed: dict[str, dict[str, object]]


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    console = Console()

    if args.test_sms:
        return send_test_sms(args, console)

    if args.dry_run and args.prime_state:
        console.print("[red]Use either --dry-run or --prime-state, not both.[/red]")
        return 2

    try:
        start = parse_date_arg(args.start) if args.start else pacific_today()
        end = parse_date_arg(args.end)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        return 2

    if start > end:
        console.print("[red]--start must be before or equal to --end[/red]")
        return 2
    if args.nights < 1:
        console.print("[red]--nights must be at least 1[/red]")
        return 2

    park = park_from_args(args)
    store = CampRangerStore(args.state_path)
    client = ReserveCaliforniaClient(delay_seconds=args.delay)
    try:
        result = collect_availability(
            client=client,
            store=store,
            park=park,
            start=start,
            end=end,
            nights=args.nights,
            facility_filters=args.facility,
            site_filters=args.site,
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

    if args.dry_run:
        new_states = diff_new_states(store, args.monitor_name, result.observed)
    else:
        new_states = store.replace_present_availability(
            args.monitor_name,
            result.observed,
        )

    render_summary(
        console=console,
        result=result,
        monitor_name=args.monitor_name,
        start=start,
        end=end,
        nights=args.nights,
        new_states=new_states,
        dry_run=args.dry_run,
        prime_state=args.prime_state,
    )

    if not new_states:
        return 0
    if args.prime_state:
        console.print("[green]Seen-opening state primed. No SMS sent.[/green]")
        return 0

    message = format_alert_message(
        result.park,
        new_states,
        total_observed=len(result.observed),
    )
    if args.dry_run:
        console.print()
        console.print("[bold]Dry-run SMS body:[/bold]")
        console.print(message)
        return 0

    try:
        response = TwilioSmsNotifier.from_env().send(message)
    except NotifierConfigError as exc:
        console.print(f"[red]{exc}[/red]")
        return 2
    except Exception as exc:
        console.print(f"[red]Twilio send failed: {exc}[/red]")
        return 1

    console.print(f"[green]SMS sent.[/green] Twilio SID: {response.get('sid', '-')}")
    return 0


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="camp-ranger-monitor",
        description=(
            "Run one fresh ReserveCalifornia availability check and send an SMS "
            "for openings that were not present in the previous monitor run."
        ),
    )
    parser.add_argument(
        "--place-id",
        type=int,
        help=(
            "ReserveCalifornia place id. Defaults to Crystal Cove SP Moro "
            f"Campground ({DEFAULT_PARK.place_id})."
        ),
    )
    parser.add_argument(
        "--park-name",
        help="Display name for --place-id. Defaults to the Crystal Cove target.",
    )
    parser.add_argument("--latitude", type=float, help="Park latitude for RDR search.")
    parser.add_argument("--longitude", type=float, help="Park longitude for RDR search.")
    parser.add_argument(
        "--facility",
        action="append",
        help=(
            "Facility/campground substring to include. Can be repeated. "
            "Default: all facilities returned for the place."
        ),
    )
    parser.add_argument(
        "--site",
        action="append",
        help="Site/unit substring to include. Can be repeated. Default: all sites.",
    )
    parser.add_argument(
        "--start",
        help="Arrival start date, YYYY-MM-DD. Default: today in America/Los_Angeles.",
    )
    parser.add_argument(
        "--end",
        default=DEFAULT_END.isoformat(),
        help=f"Arrival end date, YYYY-MM-DD. Default: {DEFAULT_END.isoformat()}.",
    )
    parser.add_argument("--nights", type=int, default=DEFAULT_NIGHTS)
    parser.add_argument("--monitor-name", default=DEFAULT_MONITOR_NAME)
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY_SECONDS,
        help=f"Seconds to wait between ReserveCalifornia requests. Default: {DEFAULT_DELAY_SECONDS}.",
    )
    parser.add_argument(
        "--state-path",
        type=Path,
        help="Override the SQLite cache/state path. Default: ~/.camp_ranger/camp_ranger.sqlite.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the SMS that would be sent and do not update seen-opening state.",
    )
    parser.add_argument(
        "--prime-state",
        action="store_true",
        help="Update seen-opening state without sending SMS. Useful before enabling cron.",
    )
    parser.add_argument(
        "--test-sms",
        action="store_true",
        help="Send a test SMS using Twilio environment variables and exit.",
    )
    return parser.parse_args(argv)


def send_test_sms(args: argparse.Namespace, console: Console) -> int:
    body = (
        "Camp Ranger test SMS for "
        f"{args.monitor_name} at {datetime.now(PACIFIC).strftime('%Y-%m-%d %H:%M %Z')}."
    )
    if args.dry_run:
        console.print(body)
        return 0
    try:
        response = TwilioSmsNotifier.from_env().send(body)
    except NotifierConfigError as exc:
        console.print(f"[red]{exc}[/red]")
        return 2
    except Exception as exc:
        console.print(f"[red]Twilio send failed: {exc}[/red]")
        return 1
    console.print(f"[green]Test SMS sent.[/green] Twilio SID: {response.get('sid', '-')}")
    return 0


def collect_availability(
    *,
    client: ReserveCaliforniaClient,
    store: CampRangerStore,
    park: ParkRef,
    start: date,
    end: date,
    nights: int,
    facility_filters: list[str] | None,
    site_filters: list[str] | None,
    console: Console,
) -> MonitorResult:
    facilities = filter_facilities(
        client.get_facilities(park, start),
        facility_filters,
    )
    if not facilities:
        raise RuntimeError("no facilities matched the selected park/filter")

    observed: dict[str, dict[str, object]] = {}
    chunks = list(iter_chunks(start, end))
    total_steps = len(facilities) * len(chunks)
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        console=console,
        transient=True,
    ) as progress:
        task = progress.add_task(
            f"Checking {len(facilities)} facilities across {len(chunks)} chunks...",
            total=total_steps,
        )
        for arrival_start, arrival_end in chunks:
            data_end = arrival_end + timedelta(days=nights - 1)
            for facility in facilities:
                progress.update(
                    task,
                    description=(
                        f"{facility.name}: {arrival_start.isoformat()} "
                        f"to {arrival_end.isoformat()}"
                    ),
                )
                raw = client.get_grid_raw(
                    facility.facility_id,
                    arrival_start,
                    data_end,
                )
                store.put_grid(facility.facility_id, arrival_start, raw)
                grid = parse_facility_grid(raw, facility)
                observed.update(
                    extract_available_stays(
                        grid.units,
                        park=park,
                        facility=grid.facility,
                        start=arrival_start,
                        end=arrival_end,
                        nights=nights,
                        site_filters=site_filters,
                    )
                )
                progress.update(task, advance=1)

    return MonitorResult(park=park, facilities=facilities, observed=observed)


def extract_available_stays(
    units: list[UnitAvailability],
    *,
    park: ParkRef,
    facility: FacilityRef,
    start: date,
    end: date,
    nights: int,
    site_filters: list[str] | None,
) -> dict[str, dict[str, object]]:
    observed: dict[str, dict[str, object]] = {}
    selected_units = [
        unit_availability
        for unit_availability in units
        if matches_unit(unit_availability.unit, site_filters)
    ]
    name_counts = Counter(
        unit_availability.unit.name for unit_availability in selected_units
    )
    for arrival in iter_dates(start, end):
        for unit_availability in selected_units:
            stay_slices = [
                unit_availability.slices.get(arrival + timedelta(days=offset))
                for offset in range(nights)
            ]
            if any(slice_availability is None for slice_availability in stay_slices):
                continue
            if not all(
                slice_availability.is_available
                for slice_availability in stay_slices
                if slice_availability is not None
            ):
                continue
            unit = unit_availability.unit
            key = (
                f"{arrival.isoformat()}|{nights}|"
                f"{facility.facility_id}|{unit.unit_id}"
            )
            observed[key] = {
                "date": arrival.isoformat(),
                "nights": nights,
                "park": park.name,
                "place_id": park.place_id,
                "facility": facility.name,
                "facility_id": facility.facility_id,
                "unit": format_unit_label(unit, name_counts),
                "unit_name": unit.name,
                "unit_short_name": unit.short_name,
                "unit_id": unit.unit_id,
                "booking_url": BOOKING_URL_TEMPLATE.format(place_id=park.place_id),
            }
    return observed


def filter_facilities(
    facilities: list[FacilityRef],
    filters: list[str] | None,
) -> list[FacilityRef]:
    return [facility for facility in facilities if matches_any(facility.name, filters)]


def matches_any(value: str, filters: list[str] | None) -> bool:
    if not filters:
        return True
    normalized = value.casefold()
    return any(filter_value.casefold() in normalized for filter_value in filters)


def matches_unit(unit: UnitRef, filters: list[str] | None) -> bool:
    if not filters:
        return True
    search_text = " ".join(
        value
        for value in (unit.name, unit.short_name or "", str(unit.unit_id))
        if value
    ).casefold()
    return any(filter_value.casefold() in search_text for filter_value in filters)


def format_unit_label(unit: UnitRef, name_counts: Counter[str]) -> str:
    label = unit.name
    short_name = (unit.short_name or "").strip()
    if short_name and short_name.casefold() not in label.casefold():
        label = f"{label} ({short_name})"
    if name_counts[unit.name] > 1:
        label = f"{label} [unit {unit.unit_id}]"
    return label


def diff_new_states(
    store: CampRangerStore,
    monitor_name: str,
    observed: dict[str, dict[str, object]],
) -> list[AvailabilityState]:
    previous = store.get_present_availability(monitor_name)
    return [
        AvailabilityState(key=key, details=observed[key])
        for key in sorted(set(observed) - set(previous))
    ]


def render_summary(
    *,
    console: Console,
    result: MonitorResult,
    monitor_name: str,
    start: date,
    end: date,
    nights: int,
    new_states: list[AvailabilityState],
    dry_run: bool,
    prime_state: bool,
) -> None:
    console.print()
    console.print(
        f"[bold]{monitor_name}[/bold]: {result.park.name}, "
        f"{start.isoformat()} to {end.isoformat()}, {nights_label(nights)}"
    )
    console.print(
        f"Facilities checked: {len(result.facilities)}. "
        f"Current openings: {len(result.observed)}. "
        f"New openings: {len(new_states)}."
    )
    if dry_run:
        console.print("[yellow]Dry run: seen-opening state was not updated.[/yellow]")
    if prime_state:
        console.print("[yellow]Prime state: SMS sending is disabled for this run.[/yellow]")
    if new_states:
        table = Table(show_header=True)
        table.add_column("Arrival", no_wrap=True)
        table.add_column("Facility", overflow="fold")
        table.add_column("Site", overflow="fold")
        table.add_column("Unit ID", no_wrap=True)
        for state in sorted(new_states, key=availability_sort_key)[:20]:
            details = state.details
            table.add_row(
                str(details["date"]),
                str(details["facility"]),
                str(details["unit"]),
                str(details["unit_id"]),
            )
        console.print(table)
        if len(new_states) > 20:
            console.print(f"[dim]+{len(new_states) - 20} more[/dim]")


def format_alert_message(
    park: ParkRef,
    new_states: list[AvailabilityState],
    *,
    total_observed: int,
) -> str:
    first = new_states[0].details
    nights = int(first["nights"])
    lines = [
        (
            f"Camp Ranger: {len(new_states)} new {park.name} "
            f"opening{'s' if len(new_states) != 1 else ''} "
            f"({nights_label(nights)})."
        )
    ]

    for state in sorted(new_states, key=availability_sort_key)[:8]:
        details = state.details
        arrival = date.fromisoformat(str(details["date"]))
        facility = truncate(str(details["facility"]), 26)
        unit = format_sms_unit(details)
        lines.append(f"{format_short_date(arrival)}: {facility} / {unit}")

    remaining = len(new_states) - 8
    if remaining > 0:
        lines.append(f"+{remaining} more new openings")
    if total_observed > len(new_states):
        lines.append(f"{total_observed} current openings total")
    lines.append(BOOKING_URL_TEMPLATE.format(place_id=park.place_id))
    return "\n".join(lines)


def availability_sort_key(state: AvailabilityState) -> tuple[str, str, str]:
    details = state.details
    return (
        str(details["date"]),
        str(details["facility"]).casefold(),
        str(details["unit"]).casefold(),
    )


def format_sms_unit(details: dict[str, object]) -> str:
    unit_id = details.get("unit_id")
    unit_name = str(details.get("unit_name") or details["unit"])
    if "[unit " in str(details["unit"]):
        return f"{truncate(unit_name, 13)} #{unit_id}"
    return truncate(str(details["unit"]), 22)


def truncate(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    if limit <= 1:
        return value[:limit]
    return value[: limit - 1].rstrip() + "~"


def format_short_date(value: date) -> str:
    return f"{value.strftime('%b')} {value.day}"


def nights_label(nights: int) -> str:
    return f"{nights} night{'s' if nights != 1 else ''}"


def park_from_args(args: argparse.Namespace) -> ParkRef:
    if args.place_id is None:
        return DEFAULT_PARK
    return ParkRef(
        place_id=args.place_id,
        name=args.park_name or f"ReserveCalifornia place {args.place_id}",
        latitude=args.latitude if args.latitude is not None else DEFAULT_LATITUDE,
        longitude=args.longitude if args.longitude is not None else DEFAULT_LONGITUDE,
    )


def pacific_today() -> date:
    return datetime.now(PACIFIC).date()


def parse_date_arg(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"invalid date {value!r}; expected YYYY-MM-DD") from exc


def iter_dates(start: date, end: date) -> Iterable[date]:
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def iter_chunks(start: date, end: date) -> Iterable[tuple[date, date]]:
    current = start
    while current <= end:
        chunk_end = min(end, current + timedelta(days=GRID_CHUNK_DAYS - 1))
        yield current, chunk_end
        current = chunk_end + timedelta(days=1)


if __name__ == "__main__":
    sys.exit(main())
