from __future__ import annotations

import calendar
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from PyQt6.QtCore import QDate, Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication,
    QComboBox,
    QDateEdit,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QStatusBar,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .reserve_california import (
    GRID_CHUNK_DAYS,
    LA_AREA_PARKS,
    FacilityRef,
    ParkRef,
    ReserveCaliforniaClient,
    UnitRef,
    parse_facility_grid,
)
from .storage import CampRangerStore, SavedSearch

DEFAULT_APP_START = date(2026, 6, 8)
DEFAULT_APP_END = date(2026, 12, 31)

ROLE_KIND = int(Qt.ItemDataRole.UserRole)
ROLE_PARK_ID = ROLE_KIND + 1
ROLE_FACILITY_ID = ROLE_KIND + 2
ROLE_UNIT_ID = ROLE_KIND + 3


@dataclass
class ParkInventory:
    park: ParkRef
    facilities: list[tuple[FacilityRef, list[UnitRef]]]


@dataclass
class FacilitySelection:
    facility: FacilityRef
    unit_ids: set[int] | None


class InventoryWorker(QThread):
    park_loaded = pyqtSignal(object)
    message = pyqtSignal(str)
    error = pyqtSignal(str)

    def __init__(self, parks: list[ParkRef], refresh: bool = False) -> None:
        super().__init__()
        self.parks = parks
        self.refresh = refresh

    def run(self) -> None:
        store = CampRangerStore()
        client = ReserveCaliforniaClient()
        try:
            for park in self.parks:
                self.message.emit(f"Loading sites for {park.name}")
                facilities_with_units: list[tuple[FacilityRef, list[UnitRef]]] = []
                facilities = client.get_facilities(park, DEFAULT_APP_START)
                for facility in facilities:
                    raw = None
                    if not self.refresh:
                        raw = store.get_grid(facility.facility_id, DEFAULT_APP_START)
                    if raw is None:
                        raw = client.get_grid_raw(
                            facility.facility_id,
                            DEFAULT_APP_START,
                            DEFAULT_APP_START + timedelta(days=GRID_CHUNK_DAYS - 1),
                        )
                        store.put_grid(facility.facility_id, DEFAULT_APP_START, raw)
                    grid = parse_facility_grid(raw, facility)
                    units = [unit_availability.unit for unit_availability in grid.units]
                    facilities_with_units.append((facility, units))
                self.park_loaded.emit(ParkInventory(park=park, facilities=facilities_with_units))
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            client.close()


class CalendarWorker(QThread):
    chunk_loaded = pyqtSignal(object)
    message = pyqtSignal(str)
    error = pyqtSignal(str)
    done = pyqtSignal()

    def __init__(
        self,
        selections: list[FacilitySelection],
        start_date: date,
        end_date: date,
        nights: int,
        refresh: bool,
    ) -> None:
        super().__init__()
        self.selections = selections
        self.start_date = start_date
        self.end_date = end_date
        self.nights = nights
        self.refresh = refresh

    def run(self) -> None:
        store = CampRangerStore()
        client = ReserveCaliforniaClient()
        try:
            chunk_start = self.start_date
            while chunk_start <= self.end_date:
                if self.isInterruptionRequested():
                    return
                chunk_end = min(
                    self.end_date,
                    chunk_start + timedelta(days=GRID_CHUNK_DAYS - 1),
                )
                self.message.emit(
                    f"Loading {chunk_start.isoformat()} to {chunk_end.isoformat()}"
                )
                for selection in self.selections:
                    if self.isInterruptionRequested():
                        return
                    raw = None
                    if not self.refresh:
                        raw = store.get_grid(selection.facility.facility_id, chunk_start)
                    if raw is None:
                        raw = client.get_grid_raw(
                            selection.facility.facility_id,
                            chunk_start,
                            chunk_end,
                        )
                        store.put_grid(selection.facility.facility_id, chunk_start, raw)
                    grid = parse_facility_grid(raw, selection.facility)
                    self.chunk_loaded.emit(
                        summarize_grid(
                            grid,
                            selection.unit_ids,
                            chunk_start,
                            chunk_end,
                            self.nights,
                        )
                    )
                chunk_start = chunk_end + timedelta(days=1)
            self.done.emit()
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            client.close()


def summarize_grid(
    grid: Any,
    selected_unit_ids: set[int] | None,
    start_date: date,
    end_date: date,
    nights: int,
) -> dict[str, Any]:
    selected_units = [
        unit_availability
        for unit_availability in grid.units
        if selected_unit_ids is None
        or unit_availability.unit.unit_id in selected_unit_ids
    ]
    days: dict[str, dict[str, int]] = {}
    current = start_date
    while current <= end_date:
        available = 0
        with_data = 0
        for unit_availability in selected_units:
            stay_slices = [
                unit_availability.slices.get(current + timedelta(days=offset))
                for offset in range(nights)
            ]
            if any(slice_availability is None for slice_availability in stay_slices):
                continue
            with_data += 1
            if all(slice_availability.is_available for slice_availability in stay_slices if slice_availability):
                available += 1
        days[current.isoformat()] = {
            "available": available,
            "total": with_data or len(selected_units),
        }
        current += timedelta(days=1)
    return {
        "facility_id": grid.facility.facility_id,
        "facility_name": grid.facility.name,
        "park_name": grid.facility.park_name,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "days": days,
    }


class CampRangerWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Camp Ranger")
        self.resize(1280, 820)
        self.store = CampRangerStore()
        self.inventory_worker: InventoryWorker | None = None
        self.calendar_worker: CalendarWorker | None = None
        self.facilities: dict[int, FacilityRef] = {}
        self.units_by_facility: dict[int, dict[int, UnitRef]] = defaultdict(dict)
        self.park_items: dict[int, QTreeWidgetItem] = {}
        self.facility_items: dict[int, QTreeWidgetItem] = {}
        self.unit_items: dict[int, QTreeWidgetItem] = {}
        self.day_cells: dict[str, QLabel] = {}
        self.day_state: dict[str, dict[str, Any]] = {}
        self.expected_facilities: set[int] = set()
        self.pending_saved_selection: list[dict[str, Any]] | None = None
        self.updating_checks = False

        self._build_ui()
        self._build_calendar(DEFAULT_APP_START, DEFAULT_APP_END)
        self._load_saved_searches()
        self._start_inventory_load(refresh=False)

    def _build_ui(self) -> None:
        root = QWidget()
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(10, 10, 10, 10)
        root_layout.setSpacing(8)

        toolbar = QHBoxLayout()
        self.saved_combo = QComboBox()
        self.saved_combo.setMinimumWidth(220)
        self.load_saved_button = QPushButton("Load")
        self.save_search_button = QPushButton("Save Search")
        self.refresh_sites_button = QPushButton("Refresh Sites")
        self.start_edit = QDateEdit(QDate(DEFAULT_APP_START.year, DEFAULT_APP_START.month, DEFAULT_APP_START.day))
        self.start_edit.setCalendarPopup(True)
        self.end_edit = QDateEdit(QDate(DEFAULT_APP_END.year, DEFAULT_APP_END.month, DEFAULT_APP_END.day))
        self.end_edit.setCalendarPopup(True)
        self.nights_spin = QSpinBox()
        self.nights_spin.setRange(1, 30)
        self.nights_spin.setValue(1)
        self.search_button = QPushButton("Search Range")
        self.refresh_range_button = QPushButton("Refresh Range")
        self.refresh_date_edit = QDateEdit(self.start_edit.date())
        self.refresh_date_edit.setCalendarPopup(True)
        self.refresh_date_button = QPushButton("Refresh Date")

        toolbar.addWidget(QLabel("Saved"))
        toolbar.addWidget(self.saved_combo)
        toolbar.addWidget(self.load_saved_button)
        toolbar.addWidget(self.save_search_button)
        toolbar.addStretch(1)
        toolbar.addWidget(QLabel("Start"))
        toolbar.addWidget(self.start_edit)
        toolbar.addWidget(QLabel("End"))
        toolbar.addWidget(self.end_edit)
        toolbar.addWidget(QLabel("Nights"))
        toolbar.addWidget(self.nights_spin)
        toolbar.addWidget(self.search_button)
        toolbar.addWidget(self.refresh_range_button)
        toolbar.addWidget(QLabel("Date"))
        toolbar.addWidget(self.refresh_date_edit)
        toolbar.addWidget(self.refresh_date_button)
        toolbar.addWidget(self.refresh_sites_button)
        root_layout.addLayout(toolbar)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Parks & Sites"])
        self.tree.setMinimumWidth(340)
        self.tree.itemChanged.connect(self._on_item_changed)
        splitter.addWidget(self.tree)

        calendar_container = QWidget()
        calendar_layout = QVBoxLayout(calendar_container)
        calendar_layout.setContentsMargins(0, 0, 0, 0)
        legend = QLabel("Gray: not loaded   Yellow: loading   Green: available   Red: unavailable")
        legend.setStyleSheet("color: #dbe4ee; font-weight: 600;")
        calendar_layout.addWidget(legend)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.calendar_host = QWidget()
        self.calendar_host.setObjectName("calendarHost")
        self.calendar_grid = QGridLayout(self.calendar_host)
        self.calendar_grid.setContentsMargins(0, 0, 0, 0)
        self.calendar_grid.setSpacing(10)
        self.scroll.setWidget(self.calendar_host)
        calendar_layout.addWidget(self.scroll, 1)
        splitter.addWidget(calendar_container)
        splitter.setStretchFactor(1, 1)
        root_layout.addWidget(splitter, 1)

        self.setCentralWidget(root)
        self.setStatusBar(QStatusBar())

        self.search_button.clicked.connect(lambda: self._start_calendar_load(refresh=False))
        self.refresh_range_button.clicked.connect(lambda: self._start_calendar_load(refresh=True))
        self.refresh_date_button.clicked.connect(self._refresh_one_date)
        self.refresh_sites_button.clicked.connect(lambda: self._start_inventory_load(refresh=True))
        self.save_search_button.clicked.connect(self._save_search)
        self.load_saved_button.clicked.connect(self._load_selected_saved_search)

        self.setStyleSheet(
            """
            QMainWindow, QWidget {
                background: #0f172a;
                color: #e5edf7;
            }
            QLabel {
                color: #e5edf7;
            }
            QTreeWidget, QScrollArea, QComboBox, QDateEdit, QSpinBox {
                background: #111827;
                color: #f8fafc;
                border: 1px solid #334155;
                border-radius: 4px;
                selection-background-color: #245b7a;
                selection-color: white;
            }
            QTreeWidget::item {
                min-height: 22px;
                color: #f8fafc;
            }
            QTreeWidget::item:selected {
                background: #245b7a;
                color: white;
            }
            QTreeWidget::indicator {
                width: 14px;
                height: 14px;
                border-radius: 2px;
                border: 1px solid #94a3b8;
                background: #0b1220;
            }
            QTreeWidget::indicator:checked {
                background: #245b7a;
                border: 1px solid #7dd3fc;
            }
            QHeaderView::section {
                background: #1f2937;
                color: #f8fafc;
                border: 0;
                padding: 4px;
                font-weight: 600;
            }
            QComboBox QAbstractItemView {
                background: #111827;
                color: #f8fafc;
                border: 1px solid #334155;
                selection-background-color: #245b7a;
            }
            QPushButton {
                background: #245b7a;
                color: white;
                border: 0;
                padding: 6px 10px;
                border-radius: 4px;
            }
            QPushButton:hover { background: #1d4c67; }
            QPushButton:disabled {
                background: #475569;
                color: #cbd5e1;
            }
            QGroupBox {
                background: #111827;
                color: #f8fafc;
                border: 1px solid #334155;
                border-radius: 6px;
                margin-top: 18px;
                padding: 8px;
                font-weight: 600;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 8px;
                padding: 0 4px;
                color: #f8fafc;
                background: #0f172a;
            }
            QScrollArea QWidget#calendarHost {
                background: #0f172a;
            }
            QStatusBar {
                background: #0b1220;
                color: #e5edf7;
            }
            """
        )

    def _start_inventory_load(self, refresh: bool) -> None:
        if self.inventory_worker is not None and self.inventory_worker.isRunning():
            QMessageBox.information(self, "Inventory", "Site inventory is already loading.")
            return
        if refresh:
            self.tree.clear()
            self.park_items.clear()
            self.facility_items.clear()
            self.unit_items.clear()
            self.facilities.clear()
            self.units_by_facility.clear()
        self._seed_park_items()
        self.inventory_worker = InventoryWorker(LA_AREA_PARKS, refresh=refresh)
        self.inventory_worker.park_loaded.connect(self._on_park_loaded)
        self.inventory_worker.message.connect(self.statusBar().showMessage)
        self.inventory_worker.error.connect(self._show_error)
        self.inventory_worker.finished.connect(lambda: self.statusBar().showMessage("Site inventory loaded", 5000))
        self.inventory_worker.start()

    def _seed_park_items(self) -> None:
        if self.park_items:
            return
        for park in LA_AREA_PARKS:
            item = QTreeWidgetItem([park.name])
            item.setData(0, ROLE_KIND, "park")
            item.setData(0, ROLE_PARK_ID, park.place_id)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(
                0,
                Qt.CheckState.Checked if park.place_id == 635 else Qt.CheckState.Unchecked,
            )
            self.tree.addTopLevelItem(item)
            self.park_items[park.place_id] = item

    def _on_park_loaded(self, inventory: ParkInventory) -> None:
        park_item = self.park_items.get(inventory.park.place_id)
        if park_item is None:
            return
        self.updating_checks = True
        park_item.takeChildren()
        for facility, units in inventory.facilities:
            self.facilities[facility.facility_id] = facility
            facility_item = QTreeWidgetItem([facility.name])
            facility_item.setData(0, ROLE_KIND, "facility")
            facility_item.setData(0, ROLE_PARK_ID, inventory.park.place_id)
            facility_item.setData(0, ROLE_FACILITY_ID, facility.facility_id)
            facility_item.setFlags(facility_item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            facility_item.setCheckState(0, park_item.checkState(0))
            park_item.addChild(facility_item)
            self.facility_items[facility.facility_id] = facility_item
            for unit in units:
                self.units_by_facility[facility.facility_id][unit.unit_id] = unit
                unit_item = QTreeWidgetItem([unit.name])
                unit_item.setData(0, ROLE_KIND, "unit")
                unit_item.setData(0, ROLE_PARK_ID, inventory.park.place_id)
                unit_item.setData(0, ROLE_FACILITY_ID, facility.facility_id)
                unit_item.setData(0, ROLE_UNIT_ID, unit.unit_id)
                unit_item.setFlags(unit_item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                unit_item.setCheckState(0, facility_item.checkState(0))
                facility_item.addChild(unit_item)
                self.unit_items[unit.unit_id] = unit_item
        park_item.setExpanded(inventory.park.place_id == 635)
        self.updating_checks = False
        self._apply_pending_saved_selection()

    def _on_item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        if self.updating_checks or column != 0:
            return
        self.updating_checks = True
        state = item.checkState(0)
        for child_index in range(item.childCount()):
            self._set_check_recursive(item.child(child_index), state)
        self.updating_checks = False

    def _set_check_recursive(self, item: QTreeWidgetItem, state: Qt.CheckState) -> None:
        item.setCheckState(0, state)
        for child_index in range(item.childCount()):
            self._set_check_recursive(item.child(child_index), state)

    def _selected_facilities(self) -> list[FacilitySelection]:
        selected_by_facility: dict[int, set[int]] = defaultdict(set)
        checked_facilities: set[int] = set()
        for facility_id, item in self.facility_items.items():
            if item.checkState(0) == Qt.CheckState.Checked:
                checked_facilities.add(facility_id)
        for unit_id, item in self.unit_items.items():
            if item.checkState(0) == Qt.CheckState.Checked:
                facility_id = int(item.data(0, ROLE_FACILITY_ID))
                selected_by_facility[facility_id].add(unit_id)

        selections: list[FacilitySelection] = []
        if selected_by_facility:
            for facility_id, unit_ids in sorted(selected_by_facility.items()):
                facility = self.facilities.get(facility_id)
                if facility is not None:
                    selections.append(FacilitySelection(facility=facility, unit_ids=unit_ids))
            return selections

        for facility_id in checked_facilities:
            facility = self.facilities.get(facility_id)
            if facility is not None:
                selections.append(FacilitySelection(facility=facility, unit_ids=None))
        if selections:
            return selections

        for facility_id, facility in self.facilities.items():
            selections.append(FacilitySelection(facility=facility, unit_ids=None))
        return selections

    def _start_calendar_load(self, refresh: bool) -> None:
        start = qdate_to_date(self.start_edit.date())
        end = qdate_to_date(self.end_edit.date())
        if start > end:
            QMessageBox.warning(self, "Date range", "Start date must be before end date.")
            return
        selections = self._selected_facilities()
        if not selections:
            QMessageBox.information(self, "Sites", "No sites have loaded yet.")
            return
        self._build_calendar(start, end)
        self._run_calendar_worker(selections, start, end, refresh=refresh)

    def _refresh_one_date(self) -> None:
        selected_date = qdate_to_date(self.refresh_date_edit.date())
        selections = self._selected_facilities()
        if not selections:
            QMessageBox.information(self, "Sites", "No sites have loaded yet.")
            return
        if not self.day_cells or selected_date.isoformat() not in self.day_cells:
            self._build_calendar(selected_date, selected_date)
        else:
            self._reset_day_state(selected_date, selected_date)
        self._run_calendar_worker(selections, selected_date, selected_date, refresh=True)

    def _run_calendar_worker(
        self,
        selections: list[FacilitySelection],
        start: date,
        end: date,
        refresh: bool,
    ) -> None:
        if self.calendar_worker is not None and self.calendar_worker.isRunning():
            self.calendar_worker.requestInterruption()
            if not self.calendar_worker.wait(1500):
                QMessageBox.information(
                    self,
                    "Calendar",
                    "A previous calendar load is still stopping. Try again in a moment.",
                )
                return
        self.expected_facilities = {selection.facility.facility_id for selection in selections}
        self._reset_day_state(start, end)
        self.calendar_worker = CalendarWorker(
            selections,
            start,
            end,
            nights=self.nights_spin.value(),
            refresh=refresh,
        )
        self.calendar_worker.chunk_loaded.connect(self._on_calendar_chunk)
        self.calendar_worker.message.connect(self.statusBar().showMessage)
        self.calendar_worker.error.connect(self._show_error)
        self.calendar_worker.done.connect(lambda: self.statusBar().showMessage("Calendar loaded", 5000))
        self.calendar_worker.start()

    def _build_calendar(self, start: date, end: date) -> None:
        clear_layout(self.calendar_grid)
        self.day_cells.clear()
        current_month = date(start.year, start.month, 1)
        last_month = date(end.year, end.month, 1)
        row = 0
        col = 0
        while current_month <= last_month:
            month_box = self._month_widget(current_month, start, end)
            self.calendar_grid.addWidget(month_box, row, col)
            col += 1
            if col == 2:
                col = 0
                row += 1
            current_month = add_month(current_month)

    def _month_widget(self, month: date, start: date, end: date) -> QGroupBox:
        box = QGroupBox(month.strftime("%B %Y"))
        layout = QGridLayout(box)
        layout.setSpacing(4)
        for column, label in enumerate(("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")):
            header = QLabel(label)
            header.setAlignment(Qt.AlignmentFlag.AlignCenter)
            header.setStyleSheet("color: #dbe4ee; font-weight: 600;")
            layout.addWidget(header, 0, column)
        for week_index, week in enumerate(
            calendar.Calendar(firstweekday=calendar.MONDAY).monthdatescalendar(
                month.year,
                month.month,
            ),
            start=1,
        ):
            for column, day in enumerate(week):
                cell = QLabel("")
                cell.setAlignment(Qt.AlignmentFlag.AlignCenter)
                cell.setMinimumSize(86, 58)
                cell.setFrameShape(QFrame.Shape.StyledPanel)
                if day.month != month.month or day < start or day > end:
                    cell.setText(str(day.day) if day.month == month.month else "")
                    set_cell_style(cell, "outside")
                else:
                    cell.setText(f"{day.day}\nnot loaded")
                    set_cell_style(cell, "unknown")
                    self.day_cells[day.isoformat()] = cell
                layout.addWidget(cell, week_index, column)
        return box

    def _reset_day_state(self, start: date, end: date) -> None:
        current = start
        while current <= end:
            key = current.isoformat()
            self.day_state[key] = {
                "pending": set(self.expected_facilities),
                "available": 0,
                "total": 0,
            }
            cell = self.day_cells.get(key)
            if cell is not None:
                cell.setText(f"{current.day}\n...")
                set_cell_style(cell, "loading")
            current += timedelta(days=1)

    def _on_calendar_chunk(self, payload: dict[str, Any]) -> None:
        facility_id = int(payload["facility_id"])
        for day_key, counts in payload["days"].items():
            state = self.day_state.setdefault(
                day_key,
                {"pending": set(self.expected_facilities), "available": 0, "total": 0},
            )
            state["pending"].discard(facility_id)
            state["available"] += int(counts["available"])
            state["total"] += int(counts["total"])
            self._paint_day(day_key)

    def _paint_day(self, day_key: str) -> None:
        cell = self.day_cells.get(day_key)
        if cell is None:
            return
        state = self.day_state[day_key]
        day_num = date.fromisoformat(day_key).day
        available = int(state["available"])
        total = int(state["total"])
        pending = state["pending"]
        if available > 0:
            cell.setText(f"{day_num}\n{available} open")
            set_cell_style(cell, "available")
        elif pending:
            cell.setText(f"{day_num}\n...")
            set_cell_style(cell, "loading")
        elif total > 0:
            cell.setText(f"{day_num}\n0 open")
            set_cell_style(cell, "unavailable")
        else:
            cell.setText(f"{day_num}\nno data")
            set_cell_style(cell, "unknown")

    def _selection_payload(self) -> list[dict[str, Any]]:
        payload: list[dict[str, Any]] = []
        for unit_id, item in self.unit_items.items():
            if item.checkState(0) == Qt.CheckState.Checked:
                payload.append(
                    {
                        "park_id": int(item.data(0, ROLE_PARK_ID)),
                        "facility_id": int(item.data(0, ROLE_FACILITY_ID)),
                        "unit_id": unit_id,
                    }
                )
        if payload:
            return payload
        for facility_id, item in self.facility_items.items():
            if item.checkState(0) == Qt.CheckState.Checked:
                payload.append(
                    {
                        "park_id": int(item.data(0, ROLE_PARK_ID)),
                        "facility_id": facility_id,
                        "unit_id": None,
                    }
                )
        return payload

    def _save_search(self) -> None:
        name, ok = QInputDialog.getText(self, "Save Search", "Name")
        if not ok or not name.strip():
            return
        self.store.save_search(
            name=name.strip(),
            start_date=qdate_to_date(self.start_edit.date()),
            end_date=qdate_to_date(self.end_edit.date()),
            nights=self.nights_spin.value(),
            selection=self._selection_payload(),
        )
        self._load_saved_searches()
        self.statusBar().showMessage(f"Saved search: {name.strip()}", 5000)

    def _load_saved_searches(self) -> None:
        self.saved_combo.clear()
        self.saved_combo.addItem("Select a saved search", None)
        for saved_search in self.store.list_searches():
            self.saved_combo.addItem(saved_search.name, saved_search.search_id)

    def _load_selected_saved_search(self) -> None:
        search_id = self.saved_combo.currentData()
        if search_id is None:
            return
        saved_search = self.store.get_search(int(search_id))
        if saved_search is None:
            return
        self._apply_saved_search(saved_search)

    def _apply_saved_search(self, saved_search: SavedSearch) -> None:
        self.start_edit.setDate(date_to_qdate(saved_search.start_date))
        self.end_edit.setDate(date_to_qdate(saved_search.end_date))
        self.refresh_date_edit.setDate(date_to_qdate(saved_search.start_date))
        self.nights_spin.setValue(saved_search.nights)
        self.pending_saved_selection = saved_search.selection
        self._apply_pending_saved_selection()

    def _apply_pending_saved_selection(self) -> None:
        if self.pending_saved_selection is None:
            return
        loaded_unit_ids = set(self.unit_items)
        requested_unit_ids = {
            int(selection["unit_id"])
            for selection in self.pending_saved_selection
            if selection.get("unit_id") is not None
        }
        if requested_unit_ids and not requested_unit_ids.issubset(loaded_unit_ids):
            return

        self.updating_checks = True
        for index in range(self.tree.topLevelItemCount()):
            self._set_check_recursive(self.tree.topLevelItem(index), Qt.CheckState.Unchecked)
        for selection in self.pending_saved_selection:
            unit_id = selection.get("unit_id")
            facility_id = int(selection["facility_id"])
            if unit_id is not None and int(unit_id) in self.unit_items:
                self.unit_items[int(unit_id)].setCheckState(0, Qt.CheckState.Checked)
            elif facility_id in self.facility_items:
                self._set_check_recursive(self.facility_items[facility_id], Qt.CheckState.Checked)
        self.updating_checks = False
        self.pending_saved_selection = None

    def _show_error(self, message: str) -> None:
        self.statusBar().showMessage(message, 8000)
        QMessageBox.warning(self, "Camp Ranger", message)


def set_cell_style(cell: QLabel, status: str) -> None:
    styles = {
        "outside": "background: #0b1220; color: #64748b; border: 1px solid #1e293b;",
        "loading": "background: #433715; color: #fde68a; border: 1px solid #a16207;",
        "available": "background: #123524; color: #bbf7d0; border: 1px solid #22c55e; font-weight: 700;",
        "unavailable": "background: #3a171a; color: #fecaca; border: 1px solid #ef4444;",
        "unknown": "background: #1f2937; color: #dbe4ee; border: 1px solid #475569;",
    }
    cell.setStyleSheet(f"border-radius: 4px; padding: 4px; {styles[status]}")


def clear_layout(layout: QGridLayout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.deleteLater()


def qdate_to_date(value: QDate) -> date:
    return date(value.year(), value.month(), value.day())


def date_to_qdate(value: date) -> QDate:
    return QDate(value.year, value.month, value.day)


def add_month(value: date) -> date:
    if value.month == 12:
        return date(value.year + 1, 1, 1)
    return date(value.year, value.month + 1, 1)


def main() -> int:
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    window = CampRangerWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
