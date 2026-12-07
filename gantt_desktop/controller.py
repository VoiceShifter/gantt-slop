"""Qt-facing commands, visible rows, and file operations; scheduling stays in domain.py."""

from __future__ import annotations

import csv
import json
import math
import tempfile
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import (
    Property,
    QAbstractListModel,
    QByteArray,
    QCoreApplication,
    QDate,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    QSettings,
    Qt,
    Signal,
    Slot,
)
from PySide6.QtWidgets import QFileDialog, QMessageBox

from .critical_path import AnalysisError, CriticalPath, analyze
from .dialogs import NativeDialogs
from .domain import (
    FIELD_TYPES,
    PRIORITY_LABELS,
    STATUS_LABELS,
    CalendarException,
    CustomField,
    Project,
    ResourceException,
    ScheduleError,
    Task,
    TaskFilter,
    bottom_up_order,
    children_index,
    new_id,
    status_for_progress,
)
from .i18n import FIELD_TYPES_EN, I18n, get_i18n
from .sample import sample_project
from .settings_utils import read_bool_setting, read_str_setting, write_setting
from .workload import workload_rows

if TYPE_CHECKING:
    from .theme import AppTheme

MONTHS = (
    "Январь",
    "Февраль",
    "Март",
    "Апрель",
    "Май",
    "Июнь",
    "Июль",
    "Август",
    "Сентябрь",
    "Октябрь",
    "Ноябрь",
    "Декабрь",
)


def local_today() -> date:
    today = QDate.currentDate()
    return date(today.year(), today.month(), today.day())


def parse_number(value: str) -> float:
    try:
        number = float(value.replace(",", ".").replace("ч", "").strip())
    except ValueError as error:
        raise ScheduleError("Введите число, например 8 или 2,5.") from error
    if not math.isfinite(number):
        raise ScheduleError("Нужно конечное число.")
    return number


@dataclass
class _RowIndex:
    """Project-wide lookups reused for every row built in one refresh."""

    children: dict[str, list[Task]]
    spans: dict[str, tuple[datetime, datetime]]
    effort: dict[str, float]
    cost: dict[str, float]
    weight: dict[str, int]
    progress: dict[str, float]
    closed: dict[str, bool]
    leaf_count: dict[str, int]
    locked: set[str]


class TaskRows(QAbstractListModel):
    ROLE = Qt.ItemDataRole.UserRole + 1

    def __init__(self, parent: QObject):
        super().__init__(parent)
        self.records: list[dict] = []

    def roleNames(self) -> dict[int, QByteArray]:
        return {self.ROLE: QByteArray(b"rowData")}

    def rowCount(
        self, parent: QModelIndex | QPersistentModelIndex | None = None
    ) -> int:
        return 0 if parent is not None and parent.isValid() else len(self.records)

    def data(
        self,
        index: QModelIndex | QPersistentModelIndex,
        role: int = Qt.ItemDataRole.DisplayRole,
    ):
        if (
            index.isValid()
            and 0 <= index.row() < len(self.records)
            and role == self.ROLE
        ):
            return self.records[index.row()]
        return None

    def replace(self, records: list[dict]) -> None:
        self.beginResetModel()
        self.records = records
        self.endResetModel()


class Controller(QObject):
    viewChanged = Signal()
    selectionChanged = Signal()
    bulkChanged = Signal()
    historyChanged = Signal()
    fileChanged = Signal()
    projectLoaded = Signal()
    toast = Signal(str)
    inspectRequested = Signal()
    focusRequested = Signal(float)
    customFieldCreated = Signal(str)
    filterChanged = Signal()
    openLastFileChanged = Signal()
    milestoneEnterTopChanged = Signal()
    milestoneExitBottomChanged = Signal()

    def __init__(self, project: Project | None = None, settings: QSettings | None = None):
        super().__init__()
        if settings is None and QCoreApplication.instance() is not None:
            settings = QSettings()
        self._settings = settings
        self._open_last_file = read_bool_setting(settings, "General/open_last_file", False)
        self._last_edited_file = read_str_setting(settings, "General/last_edited_file", "")
        self._milestone_enter_top = read_bool_setting(settings, "General/milestone_enter_top", False)
        self._milestone_exit_bottom = read_bool_setting(settings, "General/milestone_exit_bottom", False)
        self._i18n: I18n = I18n(settings=settings, parent=self)
        self._i18n.changed.connect(self._on_i18n_changed)

        self.theme: AppTheme | None = None
        self.project = project or sample_project()
        self.dialogs = NativeDialogs(self)
        self._rows = TaskRows(self)
        self._selected = ""
        self._bulk_mode = False
        self._checked: set[str] = set()
        self._collapsed: set[str] = set()
        self._query = ""
        self._filter = "all"
        self._advanced = TaskFilter()
        self._critical_path = False
        self._critical: CriticalPath | None = None
        self._critical_error = ""
        self._baseline_range_warning = False
        self._baseline_range_id = ""
        self._path: Path | None = None
        self._history: list[tuple[str, dict]] = [("", self.project.to_dict())]
        self._history_index = 0
        self._clean_index = 0
        self._origin = local_today()
        self._day_count = 180
        self.reset_range()
        self.refresh()

    model = Property(QObject, lambda self: self._rows, constant=True)
    selectedId = Property(str, lambda self: self._selected, notify=selectionChanged)
    bulkMode = Property(bool, lambda self: self._bulk_mode, notify=bulkChanged)
    checkedIds = Property(
        list,
        lambda self: [key for key in self.project.tasks if key in self._checked],
        notify=bulkChanged,
    )
    checkedCount = Property(int, lambda self: len(self._checked), notify=bulkChanged)
    checkedLeafCount = Property(
        int,
        lambda self: sum(
            self.project.tasks[key].kind != "group" for key in self._checked
        ),
        notify=bulkChanged,
    )
    @property
    def i18n(self) -> I18n:
        if self._i18n is None:
            self._i18n = get_i18n()
        return self._i18n

    @i18n.setter
    def i18n(self, value: I18n | None) -> None:
        if self._i18n is not None:
            try:
                self._i18n.changed.disconnect(self._on_i18n_changed)
            except (RuntimeError, TypeError):
                pass
        self._i18n = value
        if value is not None:
            value.changed.connect(self._on_i18n_changed)

    def _on_i18n_changed(self) -> None:
        self.viewChanged.emit()
        self.selectionChanged.emit()
        if hasattr(self.dialogs, "on_language_changed"):
            self.dialogs.on_language_changed()

    @property
    def settings(self) -> QSettings | None:
        if self._settings is None and QCoreApplication.instance() is not None:
            self._settings = QSettings()
        return self._settings

    @settings.setter
    def settings(self, s: QSettings | None) -> None:
        self._settings = s
        if s is not None:
            self._open_last_file = read_bool_setting(s, "General/open_last_file", False)
            self._last_edited_file = read_str_setting(s, "General/last_edited_file", "")
            self._milestone_enter_top = read_bool_setting(s, "General/milestone_enter_top", False)
            self._milestone_exit_bottom = read_bool_setting(s, "General/milestone_exit_bottom", False)
            self.openLastFileChanged.emit()
            self.milestoneEnterTopChanged.emit()
            self.milestoneExitBottomChanged.emit()
        if hasattr(self, "_i18n") and self._i18n is not None:
            self._i18n.settings = s

    @property
    def open_last_file(self) -> bool:
        if self._settings is not None:
            return read_bool_setting(self._settings, "General/open_last_file", self._open_last_file)
        return self._open_last_file

    @property
    def last_edited_file(self) -> str:
        if self._settings is not None:
            return read_str_setting(self._settings, "General/last_edited_file", self._last_edited_file)
        return self._last_edited_file

    @Property(bool, notify=openLastFileChanged)
    def openLastFile(self) -> bool:
        return self.open_last_file

    @Slot(bool)
    def set_open_last_file(self, value: bool) -> None:
        if self.open_last_file == value:
            return
        self._open_last_file = value
        s = self._settings
        if s is None and QCoreApplication.instance() is not None:
            s = self._settings = QSettings()
        if s is not None:
            write_setting(s, "General/open_last_file", value)
        self.openLastFileChanged.emit()

    @property
    def milestone_enter_top(self) -> bool:
        if self._settings is not None:
            return read_bool_setting(self._settings, "General/milestone_enter_top", self._milestone_enter_top)
        return self._milestone_enter_top

    @milestone_enter_top.setter
    def milestone_enter_top(self, value: bool) -> None:
        self.set_milestone_enter_top(value)

    @Property(bool, notify=milestoneEnterTopChanged)
    def milestoneEnterTop(self) -> bool:
        return self.milestone_enter_top

    @Slot(bool)
    def set_milestone_enter_top(self, value: bool) -> None:
        if self.milestone_enter_top == value:
            return
        self._milestone_enter_top = value
        s = self._settings
        if s is None and QCoreApplication.instance() is not None:
            s = self._settings = QSettings()
        if s is not None:
            write_setting(s, "General/milestone_enter_top", value)
        self.milestoneEnterTopChanged.emit()
        self.viewChanged.emit()

    @property
    def milestone_exit_bottom(self) -> bool:
        if self._settings is not None:
            return read_bool_setting(self._settings, "General/milestone_exit_bottom", self._milestone_exit_bottom)
        return self._milestone_exit_bottom

    @milestone_exit_bottom.setter
    def milestone_exit_bottom(self, value: bool) -> None:
        self.set_milestone_exit_bottom(value)

    @Property(bool, notify=milestoneExitBottomChanged)
    def milestoneExitBottom(self) -> bool:
        return self.milestone_exit_bottom

    @Slot(bool)
    def set_milestone_exit_bottom(self, value: bool) -> None:
        if self.milestone_exit_bottom == value:
            return
        self._milestone_exit_bottom = value
        s = self._settings
        if s is None and QCoreApplication.instance() is not None:
            s = self._settings = QSettings()
        if s is not None:
            write_setting(s, "General/milestone_exit_bottom", value)
        self.milestoneExitBottomChanged.emit()
        self.viewChanged.emit()

    def record_last_edited_file(self, path: Path) -> None:
        resolved = str(path.resolve())
        self._last_edited_file = resolved
        s = self._settings
        if s is None and QCoreApplication.instance() is not None:
            s = self._settings = QSettings()
        if s is not None:
            write_setting(s, "General/last_edited_file", resolved)


    def apply_startup_project(self) -> None:
        if self.open_last_file and self.last_edited_file:
            path = Path(self.last_edited_file)
            if path.is_file() and self.load_path(path):
                return
        self.load_project(Project())

    bulkDeleteCount = Property(
        int, lambda self: len(self._bulk_delete_ids()), notify=bulkChanged
    )
    projectName = Property(str, lambda self: self.project.name, notify=viewChanged)
    rowCount = Property(int, lambda self: len(self._rows.records), notify=viewChanged)
    dayCount = Property(int, lambda self: self._day_count, notify=viewChanged)
    canUndo = Property(
        bool, lambda self: self._history_index > 0, notify=historyChanged
    )
    canRedo = Property(
        bool,
        lambda self: self._history_index + 1 < len(self._history),
        notify=historyChanged,
    )
    dirty = Property(
        bool,
        lambda self: self._history_index != self._clean_index,
        notify=historyChanged,
    )
    fileName = Property(
        str,
        lambda self: self._path.name if self._path else self.i18n.t("no_file"),
        notify=fileChanged,
    )
    taskCount = Property(
        int,
        lambda self: sum(t.kind != "group" for t in self.project.tasks.values()),
        notify=viewChanged,
    )

    filterActive = Property(
        bool,
        lambda self: bool(
            self._query or self._filter != "all" or self._advanced.extra_active
        ),
        notify=viewChanged,
    )
    filterQuery = Property(str, lambda self: self._query, notify=filterChanged)
    quickFilter = Property(str, lambda self: self._filter, notify=viewChanged)

    criticalPath = Property(bool, lambda self: self._critical_path, notify=viewChanged)
    criticalPathError = Property(
        str, lambda self: self._critical_error, notify=viewChanged
    )

    @Property(str, notify=viewChanged)
    def criticalPathInfo(self):
        if self._critical_error:
            if self.i18n.language == "en":
                return self.i18n.t("float_not_calculated") + self._critical_error
            return "Критический путь не рассчитан: " + self._critical_error
        if self._critical is None or self._critical.finish is None:
            if self.i18n.language == "en":
                return "No items to calculate critical path."
            return "Нет элементов для расчёта критического пути."
        if self.i18n.language == "en":
            return (
                f"Across entire current plan · zero float: {len(self._critical.critical_tasks)} items · "
                f"finish: {self._critical.finish:%d.%m.%Y %H:%M}. Float is in working time."
            )
        return (
            f"По всему текущему плану · нулевой резерв: {len(self._critical.critical_tasks)} элементов · "
            f"завершение: {self._critical.finish:%d.%m.%Y %H:%M}. Резерв — в рабочем времени."
        )

    @Slot(bool)
    def setCriticalPath(self, enabled):
        if self._critical_path != enabled:
            self._critical_path = enabled
            self.refresh()

    @Property(str, notify=viewChanged)
    def baselineName(self):
        baseline = self.project.baselines.get(self.project.active_baseline)
        return baseline.name if baseline else ""

    @Property(str, notify=viewChanged)
    def baselineInfo(self):
        baseline = self.project.baselines.get(self.project.active_baseline)
        if baseline is None:
            return ""
        saved, current = set(baseline.tasks), set(self.project.tasks)
        if self.i18n.language == "en":
            text = (
                f"Baseline: {baseline.name} · matches: {len(saved & current)} · "
                f"new: {len(current - saved)} · removed: {len(saved - current)}. Δ — calendar hours."
            )
            if self._baseline_range_warning:
                text += " Range over 100 years does not expand chart; dates are available in fields."
        else:
            text = (
                f"Базовый план: {baseline.name} · совпадает: {len(saved & current)} · "
                f"новых: {len(current - saved)} · удалённых: {len(saved - current)}. Δ — календарные часы."
            )
            if self._baseline_range_warning:
                text += " Диапазон больше 100 лет не расширяет диаграмму; даты доступны в полях."
        return text

    @Slot(str, result=str)
    def createBaseline(self, name):
        result = []

        def capture(project):
            result.append(project.capture_baseline(name, local_today()))

        return result[0] if self.edit("Создание базового плана", capture) else ""

    @Slot(str, result=bool)
    def selectBaseline(self, baseline_id):
        return self.edit(
            "Выбор базового плана", lambda p: p.select_baseline(baseline_id)
        )

    @Slot(str, result=bool)
    def removeBaseline(self, baseline_id):
        return self.edit(
            "Удаление базового плана", lambda p: p.remove_baseline(baseline_id)
        )

    def timeline_limits(
        self, spans: dict[str, tuple[datetime, datetime]] | None = None
    ) -> tuple[date, date]:
        spans = self.project.spans() if spans is None else spans
        first = min((a.date() for a, _b in spans.values()), default=local_today())
        last = max((b.date() for _a, b in spans.values()), default=first)
        self._baseline_range_warning = False
        baseline = self.project.baselines.get(self.project.active_baseline)
        if baseline is not None:
            entries = [
                entry
                for key, entry in baseline.tasks.items()
                if key in self.project.tasks
            ]
            start = min([first] + [entry.start.date() for entry in entries])
            end = max([last] + [entry.end.date() for entry in entries])
            if (end - start).days <= 36600:
                first, last = start, end
            else:
                self._baseline_range_warning = True
        return first, last

    def reset_range(self) -> None:
        start, _end = self.timeline_limits()
        self._origin = start - timedelta(
            days=min(start.toordinal() - 1, start.weekday() + 7)
        )

    def refresh(self) -> None:
        project = self.project
        self._critical = None
        self._critical_error = ""
        if self._critical_path:
            try:
                self._critical = analyze(project)
            except AnalysisError as error:
                self._critical_error = str(error)
        spans = project.spans()
        first, last = self.timeline_limits(spans)
        if (
            first < self._origin
            or self._baseline_range_id != project.active_baseline
            or self._baseline_range_warning
        ):
            self._origin = first - timedelta(
                days=min(first.toordinal() - 1, first.weekday() + 7)
            )
        self._baseline_range_id = project.active_baseline
        self._day_count = min(
            max(180, (last - self._origin).days + 60),
            (date.max - self._origin).days + 1,
        )
        matching = set()
        query_groups = {
            task.id
            for task in project.tasks.values()
            if self._query
            and task.kind == "group"
            and self._query in f"{task.name} {task.assignee} {task.notes}".casefold()
        }
        for task in project.tasks.values():
            text_match = (
                self._query in f"{task.name} {task.assignee} {task.notes}".casefold()
                or bool(query_groups & project.ancestors(task.id))
            )
            status_match = (
                self._filter == "all"
                or (self._filter == "incomplete" and task.progress < 100)
                or (self._filter == "complete" and task.progress >= 100)
                or (
                    self._filter == "overdue"
                    and task.progress < 100
                    and (
                        spans[task.id][1].date() < local_today()
                        or task.deadline is not None
                        and task.deadline < local_today()
                    )
                )
            )
            if text_match and status_match and self._advanced.matches(project, task):
                matching.add(task.id)
        included = set(matching)
        for task_id in matching:
            parent = project.tasks[task_id].parent
            while parent:
                included.add(parent)
                parent = project.tasks[parent].parent
        active_filter = self.filterActive
        records = []
        index = self._row_index(spans)
        leaves = [t for t in project.tasks.values() if t.kind != "group"]
        if leaves:
            start = min(spans[t.id][0] for t in leaves)
            end = max(spans[t.id][1] for t in leaves)
            records.append(
                {
                    "taskId": "__total__",
                    "rowKind": "total",
                    "name": "",
                    "startDay": (start.date() - self._origin).days,
                    "endDay": (end.date() - self._origin).days + 1,
                    "effort": f"{sum(t.effort for t in leaves):g}{self.i18n.t('hour_unit')}",
                    "cost": f"{sum(t.cost for t in leaves):,.2f}",
                    **self.custom_record(""),
                }
            )

        def visit(parent: str, level: int, prefix: str) -> None:
            for number, task in enumerate(index.children.get(parent, ()), 1):
                outline = f"{prefix}.{number}" if prefix else str(number)
                if task.id not in included:
                    continue
                record = self.record(task.id, index)
                record.update(
                    level=level,
                    outline=outline,
                    expanded=task.id not in self._collapsed or active_filter,
                )
                records.append(record)
                if task.kind == "group" and record["expanded"]:
                    visit(task.id, level + 1, outline)
                    if not active_filter:
                        records.append(
                            {
                                "taskId": "",
                                "parentId": task.id,
                                "rowKind": "add",
                                "level": level + 1,
                            }
                        )

        visit("", 0, "")
        if not active_filter:
            records.append({"taskId": "", "parentId": "", "rowKind": "add", "level": 0})
        self._checked.intersection_update(project.tasks)
        self._rows.replace(records)
        self._checked.intersection_update(self._selection_scope())
        if self._selected not in project.tasks:
            self._selected = ""
        self.viewChanged.emit()
        self.selectionChanged.emit()
        self.bulkChanged.emit()

    def _row_index(
        self, spans: dict[str, tuple[datetime, datetime]] | None = None
    ) -> _RowIndex:
        """Fold hierarchy, spans, leaf totals and move locks once for all rows."""
        project = self.project
        children = children_index(project.tasks)
        if spans is None:
            spans = project.spans(children)
        effort: dict[str, float] = {}
        cost: dict[str, float] = {}
        weight: dict[str, int] = {}
        progress: dict[str, float] = {}
        closed: dict[str, bool] = {}
        leaf_count: dict[str, int] = {}
        for task_id in bottom_up_order(project.tasks):
            task = project.tasks[task_id]
            kids = children.get(task_id)
            if kids:
                effort[task_id] = sum(effort[kid.id] for kid in kids)
                cost[task_id] = sum(cost[kid.id] for kid in kids)
                weight[task_id] = sum(weight[kid.id] for kid in kids)
                progress[task_id] = sum(progress[kid.id] for kid in kids)
                closed[task_id] = all(closed[kid.id] for kid in kids)
                leaf_count[task_id] = sum(leaf_count[kid.id] for kid in kids)
            elif task.kind == "group":
                effort[task_id] = cost[task_id] = weight[task_id] = progress[task_id] = 0
                closed[task_id] = True
                leaf_count[task_id] = 0
            else:
                effort[task_id] = task.effort
                cost[task_id] = task.cost
                weight[task_id] = task.duration
                progress[task_id] = task.progress * task.duration
                closed[task_id] = task.status == "closed"
                leaf_count[task_id] = 1
        return _RowIndex(
            children,
            spans,
            effort,
            cost,
            weight,
            progress,
            closed,
            leaf_count,
            self._locked_tasks(children, project.member_map(children)),
        )

    def _locked_tasks(
        self, children: dict[str, list[Task]], members: dict[str, set[str]]
    ) -> set[str]:
        """Rows whose move a dependency forbids: the inverse of ``Project.can_move``."""
        project = self.project
        blocked: set[str] = set()
        if not project.dependencies:
            return blocked
        subtree: dict[str, set[str]] = {}
        for task_id in bottom_up_order(project.tasks):
            kids = children.get(task_id)
            subtree[task_id] = (
                {task_id}.union(*(subtree[kid.id] for kid in kids))
                if kids
                else {task_id}
            )
        for link in project.dependencies:
            source = members[link.source]
            blocked.update(subtree[link.target] - {link.target})
            if source <= members[link.target]:
                continue
            blocked.add(link.target)
            parent = project.tasks[link.target].parent
            while parent:
                if not source <= members[parent]:
                    blocked.add(parent)
                parent = project.tasks[parent].parent
        return blocked

    def record(self, task_id: str, index: _RowIndex | None = None) -> dict:
        project = self.project
        index = index if index is not None else self._row_index()
        task = project.tasks[task_id]
        start, end = index.spans[task_id]
        summary = task.kind == "group"
        duration = project.calendar.between(start, end) if summary else task.duration
        weight = index.weight[task_id]
        effort = index.effort[task_id]
        cost = index.cost[task_id]
        progress = (
            index.progress[task_id] / weight if weight else 0
        ) if summary else task.progress
        status = (
            (
                "closed"
                if index.leaf_count[task_id] and index.closed[task_id]
                else status_for_progress(progress)
            )
            if summary
            else task.status
        )
        locked = task_id in index.locked
        baseline = project.baselines.get(project.active_baseline)
        saved = baseline.tasks.get(task_id) if baseline is not None else None
        start_delta = (
            (start - saved.start).total_seconds() / 3600 if saved is not None else None
        )
        end_delta = (
            (end - saved.end).total_seconds() / 3600 if saved is not None else None
        )
        return {
            "taskId": task.id,
            "rowKind": "task",
            "parentId": task.parent,
            "name": task.name,
            "summary": summary,
            "milestone": task.kind == "milestone",
            "color": task.color,
            "critical": self._critical is not None
            and self._critical.total_float.get(task_id) == 0,
            "totalFloat": self._critical.total_float.get(task_id)
            if self._critical is not None
            else None,
            "hasBaseline": saved is not None,
            "baselineKind": saved.kind if saved is not None else "",
            "baselineStart": saved.start.strftime("%d.%m.%Y %H:%M")
            if saved is not None
            else "",
            "baselineEnd": saved.end.strftime("%d.%m.%Y %H:%M")
            if saved is not None
            else "",
            "baselineStartDay": (saved.start.date() - self._origin).days
            if saved is not None
            else None,
            "baselineEndDay": (saved.end.date() - self._origin).days + 1
            if saved is not None
            else None,
            "startVariance": f"{start_delta:+g}"
            if start_delta
            else "0"
            if start_delta == 0
            else "",
            "endVariance": f"{end_delta:+g}"
            if end_delta
            else "0"
            if end_delta == 0
            else "",
            "startVarianceHours": start_delta,
            "endVarianceHours": end_delta,
            "startDay": (start.date() - self._origin).days,
            "endDay": (end.date() - self._origin).days + 1,
            "start": start.strftime("%d.%m.%Y"),
            "end": end.strftime("%d.%m.%Y"),
            "startTime": start.strftime("%H:%M"),
            "endTime": end.strftime("%H:%M"),
            "duration": duration / 60,
            "effortHours": effort,
            "costValue": cost,
            "effort": f"{effort:g}{self.i18n.t('hour_unit')}",
            "cost": f"{cost:,.2f}",
            "progress": progress,
            "assignee": task.assignee,
            "resourceIds": task.resource_ids,
            "resourceShares": task.resource_shares,
            "assigneeColor": self.project.resources[task.resource_ids[0]].color
            if task.resource_ids
            else "#829da7",
            "notes": task.notes,
            "canMove": not locked,
            "deadline": f"{task.deadline.day:02}.{task.deadline.month:02}.{task.deadline.year:04}"
            if task.deadline
            else "",
            "deadlineDay": (task.deadline - self._origin).days
            if task.deadline
            else None,
            "deadlineMissed": task.deadline is not None and end.date() > task.deadline,
            "deadlineOverdue": task.deadline is not None
            and progress < 100
            and task.deadline < local_today(),
            "canResizeStart": task.kind == "task"
            and not self.project.endpoint_locked(task_id, "S"),
            "canResizeEnd": task.kind == "task"
            and not self.project.endpoint_locked(task_id, "F"),
            "status": status,
            "statusText": self.i18n.statuses.get(status, STATUS_LABELS[status]),
            "priority": task.priority,
            "priorityText": "" if summary else self.i18n.priorities.get(task.priority, PRIORITY_LABELS[task.priority]),
            "hasChildren": bool(index.children.get(task.id)),
            "kind": task.kind,
            **self.custom_record(task_id),
        }

    def custom_record(self, task_id: str) -> dict:
        values = {
            key: self.project.custom_value(task_id, key)
            for key in self.project.custom_fields
        }
        return {
            "customValues": values,
            "customTexts": {
                key: definition.display(values[key], self.project.resources)
                for key, definition in self.project.custom_fields.items()
            },
        }

    @Property(list, notify=viewChanged)
    def customFields(self):
        return [
            {
                "id": f.id,
                "key": "custom:" + f.id,
                "name": f.name,
                "kind": f.kind,
                "typeLabel": (FIELD_TYPES_EN if self.i18n.language == "en" else FIELD_TYPES)[f.kind],
                "options": list(f.options),
                "aggregate": f.aggregate,
            }
            for f in self.project.custom_fields.values()
        ]

    def saveCustomField(
        self, field_id: str, name: str, kind: str, options: list[str], aggregate: str
    ) -> str:
        key = field_id or new_id()

        def apply(project: Project) -> None:
            if field_id and field_id not in project.custom_fields:
                raise ScheduleError("Поле уже удалено.")
            project.save_custom_field(
                CustomField(
                    key,
                    name.strip(),
                    kind,
                    [s.strip() for s in options if s.strip()],
                    aggregate if kind == "number" else "",
                )
            )

        if not self.edit("Изменить поле" if field_id else "Создать поле", apply):
            return ""
        if not field_id:
            self.customFieldCreated.emit(key)
        return key

    def removeCustomField(self, field_id: str) -> bool:
        return self.edit("Удалить поле", lambda p: p.remove_custom_field(field_id))

    def setCustomValue(self, task_id: str, field_id: str, value: object) -> bool:
        return self.edit(
            "Изменить значение поля",
            lambda p: p.set_custom_value(task_id, field_id, value),
        )

    @Slot(str, str, result=bool)
    def toggleCustomValue(self, task_id: str, field_id: str) -> bool:
        return self.edit(
            "Изменить флажок",
            lambda p: p.set_custom_value(
                task_id,
                field_id,
                p.tasks[task_id].custom_values.get(field_id) is not True,
            ),
        )

    @Property(dict, notify=selectionChanged)
    def selected(self):
        if self._selected not in self.project.tasks:
            return {}
        result = self.record(self._selected)
        result["dependencies"] = [
            {
                "id": d.id,
                "source": d.source,
                "target": d.target,
                "sourceName": self.project.tasks[d.source].name,
                "targetName": self.project.tasks[d.target].name,
                "kind": d.kind,
                "lag": d.lag / 60,
                "incoming": d.target == self._selected,
            }
            for d in self.project.dependencies
            if self._selected in (d.source, d.target)
        ]
        return result

    @Property(list, notify=viewChanged)
    def statusChoices(self):
        colors = {
            "open": "#999999",
            "in_progress": "#ff9800",
            "completed": "#50c7d6",
            "closed": "#13b64b",
        }
        labels = self.i18n.statuses
        return [
            {"value": key, "label": labels.get(key, label), "color": colors[key], "symbol": ""}
            for key, label in STATUS_LABELS.items()
        ]

    @Property(list, notify=viewChanged)
    def priorityChoices(self):
        colors = ("#e84a4a", "#ffa726", "#4f9347", "#777777", "#aaaaaa")
        symbols = ("↑", "↑", "↑", "↓", "↓")
        labels = self.i18n.priorities
        return [
            {"value": key, "label": labels.get(key, label), "color": color, "symbol": symbol}
            for (key, label), color, symbol in zip(
                PRIORITY_LABELS.items(), colors, symbols, strict=True
            )
        ]

    @Property(dict, notify=bulkChanged)
    def checkStates(self):
        states = {}
        for task_id in [*self.project.tasks, "__total__"]:
            members = self._check_members(task_id)
            states[task_id] = (
                2
                if members and members <= self._checked
                else 1
                if members & self._checked
                else 0
            )
        return states

    @Property(list, notify=viewChanged)
    def resourceCatalog(self):
        return [
            {
                "id": r.id,
                "name": r.name,
                "capacity": r.capacity,
                "workdays": sorted(r.workdays),
                "color": r.color,
                "taskCount": sum(
                    r.id in t.resource_ids for t in self.project.tasks.values()
                ),
            }
            for r in self.project.resources.values()
        ]

    @Property(list, notify=viewChanged)
    def workloadRows(self):
        return workload_rows(self.project, self._origin, self._day_count)

    @Property(list, notify=viewChanged)
    def projectWorkdays(self):
        return sorted(self.project.calendar.workdays)

    @Property(str, notify=viewChanged)
    def calendarLabel(self):
        count = len(self.project.calendar.holidays) + len(
            self.project.calendar.exceptions
        )
        if self.i18n.language == "en":
            if self.project.calendar.workdays == set(range(5)):
                base = "Mon–Fri · 8h/day"
            elif not self.project.calendar.weekly_periods:
                base = f"{len(self.project.calendar.workdays)} days/wk · 8h/day"
            else:
                base = f"{len(self.project.calendar.workdays)} days/wk · intervals from XML"
            return base + (f" · exceptions: {count}" if count else "")
        base = (
            "Пн–Пт · 8ч/день"
            if self.project.calendar.workdays == set(range(5))
            else f"{len(self.project.calendar.workdays)} дн/нед · 8ч/день"
        )
        if self.project.calendar.weekly_periods:
            base = f"{len(self.project.calendar.workdays)} дн/нед · интервалы из XML"
        return base + (f" · исключений: {count}" if count else "")

    @Slot(str, result=str)
    def createResource(self, name):
        return self.saveResource("", name, "8", list(range(5)))

    @Slot(str, str, str, "QVariantList", result=str)
    def saveResource(self, resource_id, name, capacity, workdays):
        result = []

        def save(project):
            key = resource_id
            if not key:
                if any(
                    r.name.casefold() == name.strip().casefold()
                    for r in project.resources.values()
                ):
                    raise ScheduleError("Ресурс с таким именем уже существует.")
                key = project.ensure_resource(name).id
            project.update_resource(key, name, parse_number(capacity), set(workdays))
            result.append(key)

        return result[0] if self.edit("Сохранение ресурса", save) else ""

    @Slot(str, str, str, "QVariantList", result=bool)
    def updateResource(self, resource_id, name, capacity, workdays):
        return self.edit(
            "Изменение ресурса",
            lambda p: p.update_resource(
                resource_id, name, parse_number(capacity), set(workdays)
            ),
        )

    @Slot(str, result=bool)
    def removeResource(self, resource_id):
        return self.edit("Удаление ресурса", lambda p: p.remove_resource(resource_id))

    @Slot(str, "QVariantList", "QVariantList", result=bool)
    def assignResources(self, task_id, ids, hours):
        return self.edit(
            "Назначение ресурсов",
            lambda p: p.assign_resources(
                task_id, list(ids), [parse_number(str(h)) for h in hours]
            ),
        )

    @Slot(str, list, result=bool)
    def chooseTaskResources(self, task_id, ids):
        def apply(project):
            task = project.tasks[task_id]
            if task.kind == "group":
                raise ScheduleError("Назначайте ресурсы задачам, а не сводной группе.")
            if len(ids) != len(task.resource_ids) or set(ids) != set(task.resource_ids):
                project.assign_resources(task_id, list(ids))

        return self.edit("Назначение ресурсов", apply)

    @Slot("QVariantList", result=bool)
    def setProjectWorkdays(self, days):
        return self.edit("Рабочие дни проекта", lambda p: p.set_workdays(set(days)))

    def saveCalendarException(
        self,
        resource_id: str,
        exception_id: str,
        name: str,
        start: str,
        end: str,
        periods: list,
        capacity: str,
        holiday: str = "",
    ) -> bool:
        def apply(project):
            calendar = deepcopy(project.calendar)
            items = (
                project.resources[resource_id].exceptions
                if resource_id
                else calendar.exceptions
            )
            if exception_id and not any(item.id == exception_id for item in items):
                raise ScheduleError("Исключение уже удалено. Откройте список заново.")
            if holiday:
                if (
                    resource_id
                    or exception_id
                    or date.fromisoformat(holiday) not in calendar.holidays
                ):
                    raise ScheduleError("Праздник уже удалён. Откройте список заново.")
                if (
                    start == end == holiday
                    and name.strip() == "Праздник"
                    and periods == []
                ):
                    return
                calendar.holidays.remove(date.fromisoformat(holiday))
            key = exception_id or new_id()
            common = (
                key,
                date.fromisoformat(start),
                date.fromisoformat(end),
                name.strip(),
            )
            item = (
                ResourceException(*common, parse_number(capacity))
                if resource_id
                else CalendarException(*common, deepcopy(periods))
            )
            updated = [item if current.id == key else current for current in items]
            if not exception_id:
                updated.append(item)
            if resource_id:
                project.resources[resource_id].exceptions = updated
            else:
                calendar.exceptions = updated
                project.set_calendar(calendar)

        return self.edit("Исключение календаря", apply)

    def removeCalendarException(
        self, resource_id: str, exception_id: str, holiday: str = ""
    ) -> bool:
        def remove(project):
            if resource_id:
                resource = project.resources[resource_id]
                if not any(item.id == exception_id for item in resource.exceptions):
                    raise ScheduleError("Исключение уже удалено.")
                resource.exceptions = [
                    item for item in resource.exceptions if item.id != exception_id
                ]
            else:
                calendar = deepcopy(project.calendar)
                if holiday:
                    calendar.holidays.remove(date.fromisoformat(holiday))
                elif any(item.id == exception_id for item in calendar.exceptions):
                    calendar.exceptions = [
                        item for item in calendar.exceptions if item.id != exception_id
                    ]
                else:
                    raise ScheduleError("Исключение уже удалено.")
                project.set_calendar(calendar)

        return self.edit("Удаление исключения календаря", remove)

    @Property(list, notify=viewChanged)
    def taskChoices(self):
        return [{"id": t.id, "name": t.name} for t in self.project.tasks.values()]

    @Property(list, notify=viewChanged)
    def groupChoices(self):
        return [{"id": "", "name": "Без группы"}] + [
            {"id": t.id, "name": t.name}
            for t in self.project.tasks.values()
            if t.kind == "group"
        ]

    @Property(list, notify=viewChanged)
    def days(self):
        return [
            {
                "offset": n,
                "number": day.day,
                "weekday": ("П", "В", "С", "Ч", "П", "С", "В")[day.weekday()],
                "weekend": not self.project.calendar.working_day(day),
                "monday": day.weekday() == 0,
                "week": day.isocalendar().week,
                "today": day == local_today(),
                "label": day.strftime("%d.%m.%Y"),
            }
            for n in range(self._day_count)
            for day in [self._origin + timedelta(days=n)]
        ]

    @Property(list, notify=viewChanged)
    def months(self):
        result = []
        day = self._origin
        while day < self._origin + timedelta(days=self._day_count):
            next_month = date(day.year + (day.month == 12), day.month % 12 + 1, 1)
            end = min(next_month, self._origin + timedelta(days=self._day_count))
            result.append(
                {
                    "offset": (day - self._origin).days,
                    "length": (end - day).days,
                    "label": f"{self.i18n.months[day.month - 1]} {day.year}",
                }
            )
            day = end
        return result

    @Property(list, notify=viewChanged)
    def links(self):
        rows = {
            r["taskId"]: (i, r)
            for i, r in enumerate(self._rows.records)
            if r["rowKind"] == "task"
        }

        def visible(task_id):
            while task_id not in rows and task_id in self.project.tasks:
                if self.filterActive:
                    return ""
                task_id = self.project.tasks[task_id].parent
            return task_id if task_id in rows else ""

        result = []
        for link in self.project.dependencies:
            source, target = visible(link.source), visible(link.target)
            if not source or not target or source == target:
                continue
            si, sr = rows[source]
            ti, tr = rows[target]
            source_finish, target_finish = link.kind[0] == "F", link.kind[1] == "F"
            sx = (
                sr["startDay"] + 0.5
                if sr["milestone"]
                else sr["endDay"]
                if source_finish
                else sr["startDay"]
            )
            tx = (
                tr["startDay"] + 0.5
                if tr["milestone"]
                else tr["endDay"]
                if target_finish
                else tr["startDay"]
            )
            result.append(
                {
                    "id": link.id,
                    "sx": sx,
                    "tx": tx,
                    "sourceRow": si,
                    "targetRow": ti,
                    "critical": self._critical is not None
                    and self._critical.link_float.get(link.id) == 0,
                    "sourceFinish": source_finish,
                    "targetFinish": target_finish,
                    "sourceSummary": sr["summary"],
                    "targetSummary": tr["summary"],
                    "sourceMilestone": sr["milestone"],
                    "targetMilestone": tr["milestone"],
                    "sourceSpan": sr["endDay"] - sr["startDay"],
                    "targetSpan": tr["endDay"] - tr["startDay"],
                    "label": f"{self.project.tasks[link.source].name} → {self.project.tasks[link.target].name} ({link.kind}, {link.lag / 60:g}ч)",
                }
            )
        return result

    def restore(self, value: dict, *, reset_view: bool = False) -> None:
        self._install(Project.from_dict(value), reset_view=reset_view)

    def _install(self, project: Project, *, reset_view: bool = False) -> None:
        previous = {
            name: getattr(self, name)
            for name in (
                "project",
                "_origin",
                "_day_count",
                "_critical",
                "_critical_error",
                "_baseline_range_warning",
                "_baseline_range_id",
                "_selected",
                "_bulk_mode",
                "_checked",
                "_collapsed",
                "_query",
                "_filter",
                "_advanced",
            )
        }
        previous["_checked"] = self._checked.copy()
        records = self._rows.records
        try:
            self.project = project
            if reset_view:
                self._selected = ""
                self._bulk_mode = False
                self._checked = set()
                self._collapsed = set()
                self._query, self._filter = "", "all"
                self._advanced = TaskFilter()
                self.reset_range()
            self.refresh()
        except (
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            OverflowError,
            RecursionError,
        ):
            for name, old_value in previous.items():
                setattr(self, name, old_value)
            if self._rows.records is not records:
                self._rows.replace(records)
            raise

    def edit(self, label: str, action: Callable[[Project], None]) -> bool:
        before = self.project.to_dict()
        try:
            draft = deepcopy(self.project)
            action(draft)
            draft.validate()
            after = draft.to_dict()
            if before != after:
                # Prepare the restored document/view before publishing history or a revision.
                self.restore(after)
        except (
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            OverflowError,
            RecursionError,
        ) as error:
            self.toast.emit(str(error))
            self.selectionChanged.emit()
            return False
        if before != after:
            if self._clean_index > self._history_index:
                self._clean_index = -1
            self._history = self._history[: self._history_index + 1] + [(label, after)]
            self._history_index += 1
            self.historyChanged.emit()
        return True

    @Slot(str)
    def select(self, task_id):
        if self._bulk_mode:
            if task_id in self.project.tasks:
                self.toggleChecked(task_id)
            return
        self._selected = task_id if task_id in self.project.tasks else ""
        self.selectionChanged.emit()

    def _selection_scope(self) -> set[str]:
        visible = {r["taskId"] for r in self._rows.records if r["rowKind"] == "task"}
        if not self.filterActive:
            index = children_index(self.project.tasks)
            pending = list(visible)
            while pending:
                for child in index.get(pending.pop(), ()):
                    if child.id not in visible:
                        visible.add(child.id)
                        pending.append(child.id)
        return visible

    def _check_members(self, task_id: str) -> set[str]:
        if task_id == "__total__":
            return self._selection_scope()
        if task_id not in self.project.tasks:
            return set()
        members = {task_id, *(t.id for t in self.project.descendants(task_id))}
        return members & self._selection_scope() if self.filterActive else members

    @Slot(bool)
    def setBulkMode(self, enabled):
        if enabled == self._bulk_mode:
            return
        self._bulk_mode = enabled
        self._checked.clear()
        self._selected = ""
        self.selectionChanged.emit()
        self.bulkChanged.emit()

    @Slot(str)
    def toggleChecked(self, task_id):
        if not self._bulk_mode:
            return
        members = self._check_members(task_id)
        if members <= self._checked:
            self._checked.difference_update(members)
        else:
            self._checked.update(members)
        self.bulkChanged.emit()

    @Slot(bool)
    def setAllChecked(self, checked):
        if not self._bulk_mode:
            return
        members = self._selection_scope()
        if checked:
            self._checked.update(members)
        else:
            self._checked.difference_update(members)
        self.bulkChanged.emit()

    @Slot(dict, result=bool)
    def applyBulk(self, changes):
        if not self._bulk_mode or not self._checked or not changes:
            return False
        allowed = {"assignee", "resourceIds", "status", "priority", "color"}
        ids = changes.get("resourceIds", [])
        if (
            set(changes) - allowed
            or any(
                not isinstance(value, str)
                for key, value in changes.items()
                if key != "resourceIds"
            )
            or not isinstance(ids, list)
            or any(
                not isinstance(key, str) or key not in self.project.resources
                for key in ids
            )
            or len(set(ids)) != len(ids)
            or ("assignee" in changes and "resourceIds" in changes)
        ):
            self.toast.emit("Некорректные поля массового изменения.")
            return False
        targets = set(self._checked)

        def apply(project):
            for task_id in targets:
                task = project.tasks[task_id]
                for field_name, value in changes.items():
                    if task.kind == "group" and field_name != "color":
                        continue
                    if field_name == "status":
                        task.set_status(value)
                    elif field_name == "assignee":
                        project.assign_name(task_id, value)
                    elif field_name == "resourceIds":
                        if len(value) != len(task.resource_ids) or set(value) != set(
                            task.resource_ids
                        ):
                            project.assign_resources(task_id, list(value))
                    else:
                        setattr(task, field_name, value)

        return self.edit("Массовое изменение задач", apply)

    def _bulk_delete_ids(self) -> set[str]:
        deleting = set()
        for task_id in self._checked:
            if task_id not in self.project.tasks:
                continue
            subtree = {task_id, *(t.id for t in self.project.descendants(task_id))}
            # A partial parent selection must never delete an unchecked child.
            if subtree <= self._checked:
                deleting.update(subtree)
        return deleting

    @Slot(result=bool)
    def deleteChecked(self):
        deleting = self._bulk_delete_ids()
        if not self._bulk_mode or not deleting:
            return False
        roots = [
            key for key in deleting if self.project.tasks[key].parent not in deleting
        ]

        def remove(project):
            for task_id in roots:
                project.remove(task_id)

        return self.edit("Удаление выбранных задач", remove)

    @Slot(str)
    def toggleGroup(self, task_id):
        if task_id in self._collapsed:
            self._collapsed.remove(task_id)
        else:
            self._collapsed.add(task_id)
        self.refresh()

    @Slot(bool)
    def expandAll(self, expanded):
        self._collapsed = (
            set()
            if expanded
            else {t.id for t in self.project.tasks.values() if t.kind == "group"}
        )
        self.refresh()

    def filter_state(self) -> TaskFilter:
        criteria = deepcopy(self._advanced)
        criteria.query, criteria.quick = self._query, self._filter
        return criteria

    def apply_filter(
        self, criteria: TaskFilter, saved: dict[str, TaskFilter] | None = None
    ) -> bool:
        try:
            criteria.validate()
        except (ValueError, TypeError) as error:
            self.toast.emit(str(error))
            return False
        if saved is not None and not self.edit(
            "Сохранённые фильтры",
            lambda p: setattr(p, "saved_filters", deepcopy(saved)),
        ):
            return False
        criteria = deepcopy(criteria)
        criteria.query = criteria.query.strip().casefold()
        if criteria != self.filter_state():
            self._checked.clear()
        self._query, self._filter, self._advanced = (
            criteria.query,
            criteria.quick,
            criteria,
        )
        self.refresh()
        self.filterChanged.emit()
        return True

    @Slot()
    def clearFilters(self):
        self.apply_filter(TaskFilter())

    @Slot(str)
    def search(self, query):
        query = query.strip().casefold()
        if query != self._query:
            self._checked.clear()
        self._query = query
        self.refresh()

    @Slot(str)
    def setFilter(self, value):
        if value in {"all", "incomplete", "complete", "overdue"}:
            if value != self._filter:
                self._checked.clear()
            self._filter = value
            self.refresh()

    @Slot(str, int, result=bool)
    def moveTask(self, task_id, days):
        if self._bulk_mode:
            return False
        return self.edit("Перемещение задачи", lambda p: p.move(task_id, days))

    @Slot(str, str, int, result=bool)
    def resizeTask(self, task_id, edge, days):
        if self._bulk_mode:
            return False
        return self.edit(
            "Изменение длительности", lambda p: p.resize(task_id, edge, days)
        )

    @Slot(str, str, int, result="QVariantMap")
    def preview(self, task_id, mode, days):
        project = Project.from_dict(self.project.to_dict())
        try:
            if mode == "move":
                project.move(task_id, days)
            else:
                project.resize(task_id, mode, days)
            start, end = project.span(task_id)
            return {
                "valid": True,
                "startDay": (start.date() - self._origin).days,
                "endDay": (end.date() - self._origin).days + 1,
                "hint": f"{start:%d.%m.%Y} — {end:%d.%m.%Y}",
            }
        except ScheduleError as error:
            return {"valid": False, "hint": str(error)}

    @Slot(str, str, result=str)
    def addTask(self, parent, kind):
        if self._bulk_mode:
            return ""
        task_id = new_id()
        start = (
            self.project.span(parent)[0]
            if parent in self.project.tasks
            else datetime.combine(self._origin + timedelta(days=7), time(9))
        )
        selected = self.project.tasks.get(self._selected)
        if selected and selected.parent == parent and selected.kind != "group":
            start = self.project.calendar.normalize(self.project.span(selected.id)[1])
        name = {
            "group": "Новая группа",
            "milestone": "Новая веха",
            "task": "Новая задача",
        }.get(kind, "Новая задача")

        def add(project):
            previous = project.group_anchors()
            project.tasks[task_id] = Task(
                task_id,
                name,
                start,
                480 if kind == "task" else 0,
                parent,
                kind,
                color="#d65ab1" if kind == "milestone" else "#50c7d6",
            )
            project.hierarchy_changed(project.ancestors(task_id), previous)

        if self.edit("Добавление задачи", add):
            self._collapsed.discard(parent)
            self.refresh()
            self.select(task_id)
            self.inspectRequested.emit()
            return task_id
        return ""

    @Slot(str, str, str, result=bool)
    def editField(self, task_id, field_name, value):
        def update(project):
            task = project.tasks[task_id]
            date_fields = {"start", "end", "startTime", "endTime", "duration"}
            previous = (
                project.group_anchors()
                if field_name in date_fields or field_name == "parent"
                else {}
            )
            parents = project.ancestors(task_id) if field_name == "parent" else set()
            if field_name == "deadline":
                task.deadline = (
                    date.fromisoformat(
                        value if "-" in value else "-".join(reversed(value.split(".")))
                    )
                    if value.strip()
                    else None
                )
            elif field_name == "assignee":
                project.assign_name(task_id, value)
            elif field_name in {"name", "notes", "color", "parent"}:
                if field_name == "parent" and value and value not in project.tasks:
                    raise ScheduleError("Неизвестная группа.")
                setattr(task, field_name, value)
            elif field_name in {"status", "priority"}:
                if task.kind == "group":
                    raise ScheduleError("Это поле редактируется у задач, не у группы.")
                if field_name == "status":
                    task.set_status(value)
                else:
                    task.priority = value
            elif field_name in {"effort", "cost", "progress", "duration"}:
                number = parse_number(value)
                if task.kind == "group":
                    raise ScheduleError("Значение группы вычисляется из её задач.")
                if field_name == "duration":
                    if task.kind == "milestone" or number <= 0:
                        raise ScheduleError(
                            "Длительность обычной задачи должна быть больше нуля."
                        )
                    task.duration = round(number * 60)
                    project.align(task_id)
                elif field_name == "progress":
                    task.set_progress(number)
                else:
                    setattr(task, field_name, number)
            elif field_name in {"start", "end", "startTime", "endTime"}:
                start, end = project.span(task_id)
                beginning = field_name.startswith("start")
                current = start if beginning else end
                if field_name.endswith("Time"):
                    parsed = time.fromisoformat(value)
                    if parsed.tzinfo is not None or parsed.second or parsed.microsecond:
                        raise ScheduleError(
                            "Время должно быть локальным, с минутной точностью."
                        )
                    changed = datetime.combine(current.date(), parsed)
                else:
                    parsed_date = date.fromisoformat(
                        value if "-" in value else "-".join(reversed(value.split(".")))
                    )
                    changed = datetime.combine(parsed_date, current.time())
                if beginning:
                    if task.kind == "group":
                        if changed.time() != start.time():
                            raise ScheduleError("Начало группы изменяется по дате.")
                        project.move(task_id, (changed.date() - start.date()).days)
                        return
                    if project.incoming(task_id):
                        raise ScheduleError("Начало закреплено предшественником.")
                    task.start = project.calendar.normalize(changed)
                elif task.kind != "task":
                    raise ScheduleError("Завершение группы или вехи вычисляется.")
                else:
                    if project.endpoint_locked(task_id, "F"):
                        raise ScheduleError("Завершение закреплено предшественником.")
                    duration = project.calendar.between(
                        start, project.calendar.normalize(changed, False)
                    )
                    if duration <= 0:
                        raise ScheduleError("Завершение должно быть позже начала.")
                    task.duration = duration
            else:
                raise ScheduleError("Неизвестное поле.")
            project.validate()
            if field_name == "parent":
                project.hierarchy_changed(
                    parents | project.ancestors(task_id), previous
                )
            elif field_name in date_fields:
                project.propagate({task_id}, previous)

        return self.edit("Изменение задачи", update)

    @Slot(str)
    def deleteTask(self, task_id):
        if task_id in self.project.tasks:
            self.edit("Удаление задачи", lambda p: p.remove(task_id))

    @Slot(str, int)
    def reorder(self, task_id, direction):
        if task_id in self.project.tasks and direction in {-1, 1}:
            self.edit("Порядок задач", lambda p: p.reorder(task_id, direction))

    @Slot(str, int, float, bool, result=dict)
    def rowDropPreview(self, task_id, row, fraction, allow_inside):
        if self._bulk_mode or not 0 <= row < len(self._rows.records):
            return {"valid": False, "hint": "Drop on a table row." if self.i18n.language == "en" else "Отпустите на строке таблицы."}
        target = self._rows.records[row]
        if target["rowKind"] == "total":
            return {"valid": False, "hint": "Total row cannot be moved." if self.i18n.language == "en" else "Итоговая строка не перемещается."}
        if target["rowKind"] == "add":
            target_id, placement = target["parentId"], "append"
        else:
            target_id = target["taskId"]
            placement = (
                "inside"
                if target["summary"] and allow_inside and 0.25 <= fraction <= 0.75
                else "before"
                if fraction < 0.5
                else "after"
            )
        project = Project.from_dict(self.project.to_dict())
        try:
            project.relocate(task_id, target_id, placement)
        except ScheduleError as error:
            return {"valid": False, "hint": str(error)}
        top_level = "top level" if self.i18n.language == "en" else "верхний уровень"
        label = self.project.tasks[target_id].name if target_id else top_level
        if self.i18n.language == "en":
            verb = {
                "before": "Before",
                "after": "After",
                "inside": "To group start",
                "append": "To end",
            }[placement]
        else:
            verb = {
                "before": "Перед",
                "after": "После",
                "inside": "В начало группы",
                "append": "В конец",
            }[placement]
        return {
            "valid": True,
            "target": target_id,
            "placement": placement,
            "row": row,
            "edge": -1 if placement == "before" else 0 if placement == "inside" else 1,
            "hint": f"{verb}: {label}",
        }

    @Slot(str, str, str, result=bool)
    def relocateRow(self, task_id, target_id, placement):
        if self._bulk_mode:
            return False
        if not self.edit(
            "Перемещение строки", lambda p: p.relocate(task_id, target_id, placement)
        ):
            return False
        if placement in {"inside", "append"} and target_id in self._collapsed:
            self._collapsed.discard(target_id)
            self.refresh()
        self.select(task_id)
        return True

    @Slot(str)
    def renameProject(self, name):
        self.edit("Название проекта", lambda p: setattr(p, "name", name))

    @Slot(str, str, str, str, result=bool)
    def addDependency(self, source, target, kind, lag):
        def add(project):
            minutes = round(parse_number(lag) * 60)
            project.add_link(source, target, kind, minutes)

        return self.edit("Создание зависимости", add)

    @Slot(str, str, str, str, str, result=bool)
    def updateDependency(self, link_id, source, target, kind, lag):
        def update(project):
            link = next((d for d in project.dependencies if d.id == link_id), None)
            if link is None:
                raise ScheduleError("Зависимость не найдена.")
            values = (source, target, kind, round(parse_number(lag) * 60))
            if (link.source, link.target, link.kind, link.lag) == values:
                return
            previous = project.group_anchors()
            link.source, link.target, link.kind, link.lag = values
            project.validate()
            project.propagate({target}, previous, align_changed=True)

        return self.edit("Изменение зависимости", update)

    @Slot(str)
    def removeDependency(self, link_id):
        self.edit(
            "Удаление зависимости",
            lambda p: setattr(
                p, "dependencies", [d for d in p.dependencies if d.id != link_id]
            ),
        )

    @Slot(str, result="QVariantMap")
    def linkDetails(self, link_id):
        link = next((d for d in self.project.dependencies if d.id == link_id), None)
        return (
            {
                "id": link.id,
                "source": link.source,
                "target": link.target,
                "kind": link.kind,
                "lag": link.lag / 60,
            }
            if link
            else {}
        )

    @Slot(str, str, float, int, float, result=bool)
    def linkAt(self, source, source_end, day, row, pixels_per_day=10):
        if not 0 <= row < len(self._rows.records):
            return False
        record = self._rows.records[row]
        if record["rowKind"] != "task":
            return False
        left = (
            record["startDay"] + (0.5 if record["milestone"] else 0)
        ) * pixels_per_day
        left -= 11 if record["milestone"] else 0
        right = left + (
            22
            if record["milestone"]
            else max(6, (record["endDay"] - record["startDay"]) * pixels_per_day)
        )
        x = day * pixels_per_day
        if x < left - 22 or x > right + 22:
            return False
        target_end = "F" if x > (left + right) / 2 else "S"
        return self.addDependency(
            source, record["taskId"], source_end + target_end, "0"
        )

    @Slot()
    def undo(self):
        if self._history_index > 0:
            self.restore(self._history[self._history_index - 1][1])
            self._history_index -= 1
            self.historyChanged.emit()

    @Slot()
    def redo(self):
        if self._history_index + 1 < len(self._history):
            self.restore(self._history[self._history_index + 1][1])
            self._history_index += 1
            self.historyChanged.emit()

    @Slot(str)
    def focusTask(self, task_id):
        if task_id in self.project.tasks:
            self.focusRequested.emit(self.record(task_id)["startDay"])

    @Slot(int, result=str)
    def dateLabel(self, day):
        return (self._origin + timedelta(days=day)).strftime("%d.%m.%Y")

    def confirm_discard(self) -> bool:
        if self._history_index == self._clean_index:
            return True
        answer = QMessageBox.question(
            None,
            "Несохранённый проект",
            "Сохранить изменения перед закрытием?",
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel,
        )
        if answer == QMessageBox.StandardButton.Save:
            return self.save()
        return answer == QMessageBox.StandardButton.Discard

    @Slot(result=bool)
    def confirmClose(self):
        return self.confirm_discard()

    @Slot()
    def newProject(self):
        if self.confirm_discard():
            self.load_project(Project())

    @Slot()
    def loadExample(self):
        if self.confirm_discard():
            self.load_project(sample_project())

    def load_project(self, project: Project, path: Path | None = None) -> None:
        project.validate()
        self._install(deepcopy(project), reset_view=True)
        self._path = path
        if path is not None:
            self.record_last_edited_file(path)
        self._history = [("", self.project.to_dict())]
        self._history_index = self._clean_index = 0
        self.historyChanged.emit()
        self.fileChanged.emit()
        self.projectLoaded.emit()

    def load_imported_project(self, project: Project, format_name: str = "XML") -> None:
        self.load_project(project)
        self._clean_index = -1
        self.historyChanged.emit()
        self.toast.emit(
            format_name + " импортирован. Сохраните новым файлом .gantt.json."
        )

    def preview_xml(self, path: Path) -> bool:
        from .xml_import import read_project_xml

        try:
            report = read_project_xml(path, local_today())
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OverflowError,
            RecursionError,
        ) as error:
            self.toast.emit(f"Не удалось импортировать XML: {error}")
            return False
        self.dialogs.showXmlImport(report, path)
        return True

    @Slot()
    def importXml(self):
        path, _filter = QFileDialog.getOpenFileName(
            None, "Импорт GanttPRO / MS Project XML", "", "MS Project XML (*.xml)"
        )
        if path:
            self.preview_xml(Path(path))

    def preview_xlsx(self, path: Path) -> bool:
        from .ganttpro_xlsx import read_project_xlsx

        try:
            report = read_project_xlsx(path)
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OverflowError,
            RecursionError,
        ) as error:
            self.toast.emit(f"Не удалось импортировать Excel: {error}")
            return False
        self.dialogs.showXlsxImport(report, path)
        return True

    @Slot()
    def importXlsx(self):
        path, _filter = QFileDialog.getOpenFileName(
            None, "Импорт GanttPRO Excel · 23 поля", "", "GanttPRO Excel (*.xlsx)"
        )
        if path:
            self.preview_xlsx(Path(path))

    def preview_csv(self, path: Path) -> bool:
        from .ganttpro_csv import read_project_csv

        try:
            report = read_project_csv(path)
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OverflowError,
            RecursionError,
        ) as error:
            self.toast.emit(f"Не удалось импортировать CSV: {error}")
            return False
        self.dialogs.showCsvImport(report, path)
        return True

    @Slot()
    def importCsv(self):
        path, _filter = QFileDialog.getOpenFileName(
            None, "Импорт GanttPRO CSV · 23 поля", "", "GanttPRO CSV (*.csv)"
        )
        if path:
            self.preview_csv(Path(path))

    def load_path(self, path: Path) -> bool:
        try:
            project = Project.from_dict(json.loads(path.read_text(encoding="utf-8")))
            self.load_project(project, path)
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OverflowError,
            RecursionError,
        ) as error:
            self.toast.emit(f"Не удалось открыть проект: {error}")
            return False
        return True

    @Slot()
    def openProject(self):
        if self.confirm_discard():
            path, _ = QFileDialog.getOpenFileName(
                None, "Открыть проект", "", "Проект Gantt (*.gantt.json *.json)"
            )
            if path:
                self.load_path(Path(path))

    def save_path(self, path: Path) -> bool:
        temporary = None
        try:
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    prefix=".gantt-save-",
                    suffix=".tmp",
                    dir=path.parent,
                    delete=False,
                ) as stream:
                    temporary = Path(stream.name)
                    stream.write(
                        json.dumps(self.project.to_dict(), ensure_ascii=False, indent=2)
                    )
                temporary.replace(path)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        except (OSError, UnicodeError) as error:
            self.toast.emit(f"Не удалось сохранить проект: {error}")
            return False
        self._path = path
        self._clean_index = self._history_index
        self.record_last_edited_file(path)
        self.historyChanged.emit()
        self.fileChanged.emit()
        self.toast.emit("Проект сохранён")
        return True

    @Slot(result=bool)
    def save(self):
        return self.save_path(self._path) if self._path else self.saveAs()

    @Slot(result=bool)
    def saveAs(self):
        path, _ = QFileDialog.getSaveFileName(
            None,
            "Сохранить проект",
            str(self._path or "project.gantt.json"),
            "Проект Gantt (*.gantt.json)",
        )
        return self.save_path(Path(path)) if path else False

    @Slot()
    def exportCsv(self):
        path, _ = QFileDialog.getSaveFileName(
            None, "Экспорт задач", "tasks.csv", "CSV (*.csv)"
        )
        if not path:
            return
        try:
            with Path(path).open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(
                    [
                        "Задача",
                        "Начало",
                        "Завершение",
                        "Длительность (ч)",
                        "Трудозатраты (ч)",
                        "Стоимость",
                        "Прогресс",
                        "Исполнитель",
                        "Статус",
                        "Приоритет",
                        "Крайний срок",
                        "Базовое начало",
                        "Базовое завершение",
                        "Δ начала, кал. ч",
                        "Δ завершения, кал. ч",
                    ]
                    + [f.name for f in self.project.custom_fields.values()]
                )
                index = self._row_index()
                for task in self.project.tasks.values():
                    record = self.record(task.id, index)
                    writer.writerow(
                        [
                            task.name,
                            record["start"],
                            record["end"],
                            record["duration"],
                            record["effortHours"],
                            record["costValue"],
                            record["progress"],
                            task.assignee,
                            record["statusText"],
                            record["priorityText"],
                            record["deadline"],
                            record["baselineStart"],
                            record["baselineEnd"],
                            record["startVarianceHours"],
                            record["endVarianceHours"],
                        ]
                        + [
                            record["customTexts"][key]
                            for key in self.project.custom_fields
                        ]
                    )
        except OSError as error:
            self.toast.emit(str(error))

    @Slot()
    def exportPng(self):
        self.dialogs.showExport({"format": "png"})
