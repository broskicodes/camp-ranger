from __future__ import annotations

import time
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import httpx

RDR_BASE_URL = (
    "https://california-rdr.prod.cali.rd12.recreation-management.tylerapp.com/rdr/"
)
DEFAULT_LATITUDE = 34.0522
DEFAULT_LONGITUDE = -118.2437
GRID_CHUNK_DAYS = 21


@dataclass(frozen=True)
class ParkRef:
    place_id: int
    name: str
    page_id: int | None = None
    latitude: float = DEFAULT_LATITUDE
    longitude: float = DEFAULT_LONGITUDE


@dataclass(frozen=True)
class FacilityRef:
    facility_id: int
    place_id: int
    park_name: str
    name: str
    category: str | None = None


@dataclass(frozen=True)
class UnitRef:
    unit_id: int
    facility_id: int
    place_id: int
    park_name: str
    facility_name: str
    name: str
    short_name: str | None = None
    is_ada: bool = False
    vehicle_length: int | None = None
    unit_type_id: int | None = None


@dataclass(frozen=True)
class SliceAvailability:
    date: date
    is_available: bool
    is_blocked: bool = False
    is_walkin: bool = False
    reservation_id: int = 0


@dataclass
class UnitAvailability:
    unit: UnitRef
    slices: dict[date, SliceAvailability] = field(default_factory=dict)


@dataclass
class FacilityGrid:
    facility: FacilityRef
    start_date: date
    end_date: date
    units: list[UnitAvailability]
    raw: dict[str, Any]


LA_AREA_PARKS: list[ParkRef] = [
    ParkRef(635, "Crystal Cove SP Moro Campground", 644, 33.5745, -117.8404),
    ParkRef(670, "Malibu Creek SP", 614, 34.1008, -118.7113),
    ParkRef(665, "Leo Carrillo SP", 616, 34.0442, -118.9383),
    ParkRef(694, "Point Mugu SP", 630, 34.1054, -119.0649),
    ParkRef(627, "Chino Hills SP", 648, 33.9534, -117.7062),
    ParkRef(663, "Lake Perris SRA", 651, 33.8725, -117.1631),
    ParkRef(716, "Silverwood Lake SRA", 650, 34.2890, -117.3340),
    ParkRef(639, "Doheny SB", 645, 33.4620, -117.6876),
    ParkRef(707, "San Clemente SB", 646, 33.4036, -117.6044),
    ParkRef(712, "San Onofre SB", 647, 33.3726, -117.5646),
    ParkRef(720, "South Carlsbad SB", 660, 33.1024, -117.3188),
    ParkRef(709, "San Elijo SB", 662, 33.0234, -117.2848),
    ParkRef(6, "Carpinteria SB", 599, 34.3928, -119.5219),
    ParkRef(8, "El Capitan SB", 601, 34.4600, -120.0240),
    ParkRef(699, "Refugio SB", 603, 34.4642, -120.0704),
    ParkRef(646, "Gaviota SP", 606, 34.4708, -120.2299),
    ParkRef(642, "Emma Wood SB", 604, 34.2818, -119.3170),
    ParkRef(619, "Bolsa Chica SB", 642, 33.6950, -118.0469),
]


class ReserveCaliforniaClient:
    def __init__(self, delay_seconds: float = 0.2) -> None:
        self.delay_seconds = max(delay_seconds, 0.0)
        self.last_request_at = 0.0
        self.client = httpx.Client(
            base_url=RDR_BASE_URL,
            follow_redirects=True,
            timeout=httpx.Timeout(45.0),
            headers={
                "User-Agent": "camp-ranger/0.1 personal campsite search",
                "Content-Type": "application/json",
            },
        )

    def close(self) -> None:
        self.client.close()

    def search_place(self, park: ParkRef, start: date, nights: int = 1) -> dict[str, Any]:
        payload = {
            "PlaceId": park.place_id,
            "Latitude": park.latitude,
            "Longitude": park.longitude,
            "Nights": nights,
            "CustomerId": 0,
            "StartDate": start.isoformat(),
            "UnitCategoryId": 0,
            "SleepingUnitId": 0,
            "MinVehicleLength": 0,
            "UnitTypesGroupIds": [],
            "Sort": "Distance",
            "IsADA": False,
            "RestrictADA": False,
            "NearbyLimit": 100,
            "isSearchAllParks": False,
            "CountNearby": False,
            "CountUnits": True,
            "HighlightedPlaceId": 0,
        }
        return self._post_json("search/place", payload)

    def get_facilities(self, park: ParkRef, start: date) -> list[FacilityRef]:
        data = self.search_place(park, start)
        selected = data.get("SelectedPlace") or {}
        park_name = selected.get("Name") or park.name
        facilities = selected.get("Facilities") or {}
        refs: list[FacilityRef] = []
        for facility in facilities.values():
            facility_id = int(facility.get("FacilityId") or 0)
            if facility_id <= 0:
                continue
            refs.append(
                FacilityRef(
                    facility_id=facility_id,
                    place_id=park.place_id,
                    park_name=park_name,
                    name=str(facility.get("Name") or f"Facility {facility_id}"),
                    category=facility.get("Category"),
                )
            )
        return sorted(refs, key=lambda facility: natural_sort_key(facility.name))

    def get_grid(
        self,
        facility: FacilityRef,
        start: date,
        end: date | None = None,
    ) -> FacilityGrid:
        raw = self.get_grid_raw(facility.facility_id, start, end)
        return parse_facility_grid(raw, facility)

    def get_grid_raw(
        self,
        facility_id: int,
        start: date,
        end: date | None = None,
    ) -> dict[str, Any]:
        payload = {
            "FacilityId": facility_id,
            "UnitSort": "unitname",
            "StartDate": start.isoformat(),
            "EndDate": (end or start).isoformat(),
            "InSeasonOnly": True,
            "WebOnly": True,
            "UnitCategoryId": 0,
            "SleepingUnitId": 0,
            "MinVehicleLength": 0,
            "UnitTypesGroupIds": [],
            "CustomerId": 0,
            "AvailableUnitsOnly": False,
        }
        return self._post_json("search/grid", payload)

    def _post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        self._wait()
        response = self.client.post(path, json=payload)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise RuntimeError(f"unexpected response from {path}")
        return data

    def _wait(self) -> None:
        elapsed = time.monotonic() - self.last_request_at
        if elapsed < self.delay_seconds:
            time.sleep(self.delay_seconds - elapsed)
        self.last_request_at = time.monotonic()


def parse_facility_grid(raw: dict[str, Any], fallback_facility: FacilityRef) -> FacilityGrid:
    facility_raw = raw.get("Facility") or {}
    facility = FacilityRef(
        facility_id=int(facility_raw.get("FacilityId") or fallback_facility.facility_id),
        place_id=fallback_facility.place_id,
        park_name=fallback_facility.park_name,
        name=str(facility_raw.get("Name") or fallback_facility.name),
        category=fallback_facility.category,
    )
    start = parse_date(raw.get("StartDate")) or date.today()
    end = parse_date(raw.get("EndDate")) or start
    units: list[UnitAvailability] = []
    for unit_raw in (facility_raw.get("Units") or {}).values():
        unit = UnitRef(
            unit_id=int(unit_raw.get("UnitId") or 0),
            facility_id=facility.facility_id,
            place_id=facility.place_id,
            park_name=facility.park_name,
            facility_name=facility.name,
            name=str(unit_raw.get("Name") or unit_raw.get("ShortName") or "Unnamed site"),
            short_name=unit_raw.get("ShortName"),
            is_ada=bool(unit_raw.get("IsAda")),
            vehicle_length=unit_raw.get("VehicleLength"),
            unit_type_id=unit_raw.get("UnitTypeId"),
        )
        if unit.unit_id <= 0:
            continue
        slices: dict[date, SliceAvailability] = {}
        for slice_raw in (unit_raw.get("Slices") or {}).values():
            slice_date = parse_date(slice_raw.get("Date"))
            if slice_date is None:
                continue
            is_blocked = bool(slice_raw.get("IsBlocked"))
            is_walkin = bool(slice_raw.get("IsWalkin"))
            reservation_id = int(slice_raw.get("ReservationId") or 0)
            is_available = (
                bool(slice_raw.get("IsFree"))
                and not is_blocked
                and not is_walkin
                and reservation_id == 0
            )
            slices[slice_date] = SliceAvailability(
                date=slice_date,
                is_available=is_available,
                is_blocked=is_blocked,
                is_walkin=is_walkin,
                reservation_id=reservation_id,
            )
        units.append(UnitAvailability(unit=unit, slices=slices))
    return FacilityGrid(
        facility=facility,
        start_date=start,
        end_date=end,
        units=sorted(units, key=lambda unit_avail: natural_sort_key(unit_avail.unit.name)),
        raw=raw,
    )


def parse_date(value: Any) -> date | None:
    if not value:
        return None
    if isinstance(value, date):
        return value
    text = str(value).split("T", 1)[0]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def natural_sort_key(value: str) -> list[tuple[int, int | str]]:
    return [
        (0, int(part)) if part.isdigit() else (1, part.casefold())
        for part in re.split(r"(\d+)", value)
        if part
    ]
