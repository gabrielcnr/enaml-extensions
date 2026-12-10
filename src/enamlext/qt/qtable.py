import contextlib
import csv
import itertools
import logging
import operator
import time
import warnings
import weakref
from abc import ABC, abstractmethod
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass
from enum import Enum, auto
from functools import lru_cache
from io import StringIO
from typing import Any, NamedTuple, cast

import numpy as np
from qtpy.QtCore import (
    QAbstractTableModel,
    QItemSelection,
    QItemSelectionModel,
    QModelIndex,
    QObject,
    QPoint,
    Qt,
    Signal,
)
from qtpy.QtGui import (
    QColor,
    QContextMenuEvent,
    QFont,
    QKeyEvent,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
    QPixmap,
    QWheelEvent,
)
from qtpy.QtWidgets import (
    QAbstractItemView,
    QAction,
    QApplication,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

# Constants
from enamlext.qt.qt_dataframe import DataFrameProxy
from enamlext.qt.table.column import AUTO_ALIGN, Alignment, Column
from enamlext.qt.table.defs import CellStyle
from enamlext.qt.table.filtering import Filter, TableFilters
from enamlext.qt.table.table_context import TableContext

logger = logging.getLogger(__name__)

DEFAULT_ROW_HEIGHT = 23
DEFAULT_FONT_NAME = 'Calibri'
DEFAULT_FONT_SIZE_PX = 13

ZOOM_STEP = 0.1
MIN_ZOOM = 0.5
MAX_ZOOM = 3.0
WHEEL_NOTCH = 120  # angleDelta of one mouse wheel notch
MAX_CACHED_FONTS = 256
MAX_CACHED_PIXMAPS = 128

CHECKBOX_FLAG = (
    Qt.ItemFlag.ItemNeverHasChildren
    | Qt.ItemFlag.ItemIsEditable
    | Qt.ItemFlag.ItemIsUserCheckable
    | Qt.ItemFlag.ItemIsEnabled
)
# What QAbstractTableModel.flags() returns for a cell; precomputed because flags() runs for every cell on every paint.
CELL_FLAGS = Qt.ItemFlag.ItemNeverHasChildren | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled


RED = QColor(Qt.GlobalColor.red)
BORDER_WIDTH = 2  # px, for CellStyle['border']


class SelectionMode(Enum):
    SINGLE_CELL = auto()
    MULTI_CELLS = auto()
    SINGLE_ROW = auto()
    MULTI_ROWS = auto()


QT_SELECTION = {
    SelectionMode.SINGLE_CELL: (
        QAbstractItemView.SelectionMode.SingleSelection,
        QAbstractItemView.SelectionBehavior.SelectItems,
    ),
    SelectionMode.MULTI_CELLS: (
        QAbstractItemView.SelectionMode.ExtendedSelection,
        QAbstractItemView.SelectionBehavior.SelectItems,
    ),
    SelectionMode.SINGLE_ROW: (
        QAbstractItemView.SelectionMode.SingleSelection,
        QAbstractItemView.SelectionBehavior.SelectRows,
    ),
    SelectionMode.MULTI_ROWS: (
        QAbstractItemView.SelectionMode.ExtendedSelection,
        QAbstractItemView.SelectionBehavior.SelectRows,
    ),
}


QT_ALIGNMENT_MAP = {
    Alignment.LEFT: int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
    Alignment.CENTER: int(Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter),
    Alignment.RIGHT: int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
}

QtAlignment = int


def to_qt_alignment(align: Alignment) -> QtAlignment:
    return QT_ALIGNMENT_MAP[align]


@lru_cache(maxsize=MAX_CACHED_PIXMAPS)
def _load_scaled_pixmap(image_path: str, max_size: int = 24, zoom: float = 1.0) -> QPixmap:
    # Cached so DecorationRole doesn't read the file from disk and rescale on
    # every repaint. Must only be called from the GUI thread (QPixmap requires
    # it), which is fine because QAbstractItemModel.data() always runs there.
    img = QPixmap()
    img.load(image_path)
    if img.height() > max_size:
        img = img.scaledToHeight(max_size)
    if img.width() > max_size:
        img = img.scaledToWidth(max_size)
    if zoom != 1.0 and not img.isNull():
        img = img.scaled(
            max(1, round(img.width() * zoom)),
            max(1, round(img.height() * zoom)),
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    return img


@lru_cache(maxsize=256)
def make_custom_font(font_spec: str) -> QFont:
    font = QFont()
    tokens = font_spec.split()

    if 'bold' in tokens:
        font.setBold(True)
        tokens.remove('bold')

    if 'italic' in tokens:
        font.setItalic(True)
        tokens.remove('italic')

    if 'underline' in tokens:
        font.setUnderline(True)
        tokens.remove('underline')

    for token in tokens[:]:
        if token.endswith('px'):
            font.setPixelSize(int(token[:-2]))
            tokens.remove(token)
            break
        if token.endswith('pt'):
            font.setPointSize(int(token[:-2]))
            tokens.remove(token)
            break

    # everything else must be the font family
    if tokens:
        family = ' '.join(tokens)
        font.setFamily(family)

    return font


def clamp_zoom(zoom: float) -> float:
    return round(min(MAX_ZOOM, max(MIN_ZOOM, zoom)), 2)


def _scaled_font(font: QFont, zoom: float) -> QFont:
    scaled = QFont(font)
    if font.pixelSize() > 0:
        scaled.setPixelSize(max(1, round(font.pixelSize() * zoom)))
    else:
        scaled.setPointSizeF(font.pointSizeF() * zoom)
    return scaled


def _font_at_full_size(widget: QWidget) -> QFont:
    # Until a widget is shown its font lacks the application's font for its class (e.g. a header font on macOS).
    return widget.font().resolve(QApplication.font(widget))


@lru_cache(maxsize=MAX_CACHED_FONTS)
def _zoomed_custom_font(font_spec: str, zoom: float) -> QFont:
    font = make_custom_font(font_spec)
    return font if zoom == 1.0 else _scaled_font(font, zoom)


_SLICED_ROWS = (list, tuple, np.ndarray, DataFrameProxy)


class Cell(NamedTuple):
    row: int
    column: int


def default_convert_item(item):
    return item


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    try:
        return bool(value != value)  # NaN and NaT are unequal to themselves
    except TypeError:  # pd.NA has no truth value
        return True


def _no_data(index: QModelIndex, col_index: int, column: Column) -> None:
    return None


def _rows_of(items: Sequence[Any], run: range) -> Sequence[Any]:
    if isinstance(items, _SLICED_ROWS):
        return items[run.start : run.stop]
    return [items[row] for row in run]  # what a slice of any other sequence gives is not known


def _makes_its_rows_when_read(items: Sequence[Any]) -> bool:
    """Whether only its position tells one row from another: reading it gives a new array each time."""
    return isinstance(items, DataFrameProxy) or (isinstance(items, np.ndarray) and items.ndim > 1)


def _have_the_same_rows(items: Sequence[Any], other: Sequence[Any]) -> bool:
    if items is other:
        return True
    if not isinstance(items, DataFrameProxy) or not isinstance(other, DataFrameProxy):
        return False
    # pandas gives a frame another index when rows are added, dropped or reordered in place
    return items.df is other.df and items.df_index is other.df_index


def _same_item(item: Any, other: Any) -> bool:
    if item is other:
        return True
    try:
        return bool(item == other)
    except (TypeError, ValueError):  # e.g. arrays, whose comparison has no single truth value
        return False


def _item_matcher(items: Collection[Any]) -> Callable[[Any], bool]:
    def is_any_of_them(candidate: Any) -> bool:
        return any(_same_item(candidate, item) for item in items)

    try:
        hashable_items = set(items)
    except TypeError:  # e.g. dicts
        return is_any_of_them

    def is_in_the_set(candidate: Any) -> bool:
        try:
            return candidate in hashable_items
        except TypeError:
            return is_any_of_them(candidate)

    return is_in_the_set


def _sort_order(rows: Sequence[Any], get_value, *, descending: bool) -> list[int]:
    """Positions of `rows` in sorted order."""
    values = list(map(get_value, rows))
    # Missing values can't be ordered against real ones, so they sort as a group before them (after them when
    # descending); sorting is stable, so ties and missing values keep their relative order.
    present: list[int] = []
    missing: list[int] = []
    for position, value in enumerate(values):
        (missing if _is_missing(value) else present).append(position)
    present.sort(key=values.__getitem__, reverse=descending)
    return present + missing if descending else missing + present


class QTableModel(QAbstractTableModel):
    #: signal used to notify the view whenever checked_items changes
    on_checked_items: Signal = Signal(object)

    #: emitted when the column the rows were sorted by is gone, so the rows are back in the given order
    sorting_dropped: Signal = Signal()

    def __init__(
        self,
        columns: list[Column],
        items: list[Any] | None = None,
        *,
        checkable: bool = False,
        checked_items: Collection[Any] | None = None,
        parent: QObject | None = None,
        error_handling: str = 'graceful',  # TODO: other modes
        convert_item=default_convert_item,
    ):
        super().__init__(parent)
        # Keyed by the role enum members, which hash like the plain ints every binding passes to data().
        self._role_handlers: dict[int, Callable[[QModelIndex, int, Column], Any]] = {
            Qt.ItemDataRole.DisplayRole: self._display_data,
            Qt.ItemDataRole.TextAlignmentRole: self._alignment_data,
            Qt.ItemDataRole.ToolTipRole: self._tooltip_data,
            Qt.ItemDataRole.CheckStateRole: self._check_state_data,
            Qt.ItemDataRole.FontRole: self._font_data,
            Qt.ItemDataRole.ForegroundRole: self._foreground_data,
            Qt.ItemDataRole.BackgroundRole: self._background_data,
            Qt.ItemDataRole.DecorationRole: self._decoration_data,
        }
        self._reset_depth = 0
        self._last_sorting_column: tuple[Column, int, Qt.SortOrder] | None = None
        self._unsorted_rows: Sequence[Any] = []
        self._row_order: list[int] | None = None  # positions in _unsorted_rows of the rows shown, when sorted
        self._filtered_positions: list[int] | None = None  # positions in the given items of _unsorted_rows
        self._item_count = 0  # how many items were given when they were last filtered
        self.columns = columns
        self._original_items: Sequence[Any] = [] if items is None else items
        self.checkable = checkable
        self.error_handling = error_handling
        if convert_item is None:
            convert_item = default_convert_item
        self.convert_item = convert_item

        # Filtering
        self._filtered_items: list[Any] = []
        self.filters = TableFilters()
        self._apply_filters()

        # Internally we keep track of which items are checked using a set
        self._checked_hashable: set[Any] = set()
        self._checked_unhashable: list[Any] = []  # e.g. dicts, which a set cannot hold
        self._checked_positions: set[int] = set()  # in the given items, when those make their rows when read
        self.checked_items = checked_items
        if checked_items is not None and not isinstance(checked_items, set) and not self._checked_unhashable:
            warnings.warn(
                f'QTableModel checked_items is recommend to be a '
                f'set, but got: {type(checked_items).__name__} instead - coercing to set',
                stacklevel=2,
            )

        self._zoom = 1.0
        # cell_style fonts and column images at this zoom: a dict lookup costs less per cell than an lru_cache
        self._custom_fonts: dict[str, QFont] = {}
        self._pixmaps: dict[str, QPixmap] = {}
        self._font = self._create_font()  # cache the font
        self._font_bold = self._create_font(bold=True)

        self._cell_style_cache: dict | None = None

    def __len__(self):
        return len(self.items)  # O(1)

    # QAbstractTableModel interface -----------------------------------------------------------------------------------

    def rowCount(self, parent: QModelIndex | None = None) -> int:
        return len(self._filtered_items)  # O(1)

    def columnCount(self, parent: QModelIndex | None = None) -> int:
        return len(self.columns) + int(self.checkable)  # O(1)

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        if self.checkable and index.column() == 0:
            return CHECKBOX_FLAG
        return CELL_FLAGS

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        col_index = index.column()
        column = self.get_column_by_index(col_index)
        handler = self._role_handlers.get(role, _no_data)
        if column.collect_stats:
            t0 = time.perf_counter()
            result = handler(index, col_index, column)
            t1 = time.perf_counter()
            column.record_stats(role=role, elapsed=t1 - t0)
            return result
        return handler(index, col_index, column)

    def _data(self, index, role):
        col_index = index.column()
        return self._role_handlers.get(role, _no_data)(index, col_index, self.get_column_by_index(col_index))

    # One handler per role, each given the view column index and its Column (see get_column_by_index).

    def _display_data(self, index: QModelIndex, col_index: int, column: Column) -> Any:
        if col_index or not self.checkable:
            return column.get_displayed_value(self._filtered_items[index.row()])
        return None

    def _alignment_data(self, index: QModelIndex, col_index: int, column: Column) -> Any:
        # Only the first column is checkable (index = 0) - so we need to account for that offset
        if not col_index and self.checkable:
            return None
        # Fast path: fixed-align (or already-resolved AUTO_ALIGN) columns
        # don't need the row item — skip fetching/converting it on every cell.
        if (align := column.get_align_quick()) is not None:
            return QT_ALIGNMENT_MAP[align]
        item = self.convert_item(self._filtered_items[index.row()])  # O(1)
        try:
            return QT_ALIGNMENT_MAP[column.get_align(item)]
        except Exception as exc:
            if self.error_handling != 'graceful':
                raise
            self._log_resolution_error('alignment', index, col_index, column, exc)
        return None

    def _tooltip_data(self, index: QModelIndex, col_index: int, column: Column) -> Any:
        context = TableContext(
            model=self,
            index=index,
            role=Qt.ItemDataRole.ToolTipRole,
            column_index=col_index,
            column=column,
            convert=self.convert_item,
        )  # TODO: should we check if the column has a tooltip callback before creating this?
        return column.get_tooltip(context)

    def _check_state_data(self, index: QModelIndex, col_index: int, column: Column) -> Any:
        # TODO: think about using the check state of the vertical header to control checked items
        #       what if we want to have more than 1 column that is checkable?
        #       should we keep a collection of checked items separately or should we consider wrapping each
        #       item in a wrapper object that holds the checked state? how about a proxy object?
        if self.checkable and col_index == 0:
            if self._is_checked(index.row()):
                return Qt.CheckState.Checked
            return Qt.CheckState.Unchecked
        return None

    def _is_checked(self, row: int) -> bool:
        if _makes_its_rows_when_read(self._original_items):
            return self._position_of(row) in self._checked_positions
        item = self._filtered_items[row]
        try:
            return item in self._checked_hashable
        except TypeError:
            return any(_same_item(item, checked) for checked in self._checked_unhashable)

    def _set_checked(self, row: int, checked: bool) -> None:
        if _makes_its_rows_when_read(self._original_items):
            if checked:
                self._checked_positions.add(self._position_of(row))
            else:
                self._checked_positions.discard(self._position_of(row))
            return
        item = self._filtered_items[row]
        try:
            if checked:
                self._checked_hashable.add(item)
            else:
                self._checked_hashable.discard(item)
        except TypeError:
            self._checked_unhashable = [other for other in self._checked_unhashable if not _same_item(item, other)]
            if checked:
                self._checked_unhashable.append(item)

    @property
    def checked_items(self) -> Collection[Any]:
        """A set, as it always was, unless a checked item cannot be in one: then a list."""
        if _makes_its_rows_when_read(self._original_items):
            return [self._original_items[position] for position in sorted(self._checked_positions)]
        if self._checked_unhashable:
            return [*self._checked_hashable, *self._checked_unhashable]
        return self._checked_hashable

    @checked_items.setter
    def checked_items(self, checked_items: Collection[Any] | None) -> None:
        self._checked_positions = set()
        self._checked_unhashable = []
        if isinstance(checked_items, set):
            self._checked_hashable = checked_items  # not copied: the caller may keep changing it
            return
        self._checked_hashable = set()
        for item in checked_items or ():
            try:
                self._checked_hashable.add(item)
            except TypeError:
                self._checked_unhashable.append(item)

    def _position_of(self, row: int) -> int:
        """Position in the given items of the row shown."""
        if self._row_order is not None:
            row = self._row_order[row]
        if self._filtered_positions is not None:
            row = self._filtered_positions[row]
        return row

    def _font_data(self, index: QModelIndex, col_index: int, column: Column) -> Any:
        if column.cell_style is not None:
            try:
                style = self._get_cell_style(index, Qt.ItemDataRole.FontRole, col_index, column)
                if style is not None and (font_spec := style.get('font')) is not None:
                    if (font := self._custom_fonts.get(font_spec)) is None:
                        font = self._custom_font(font_spec)
                    return font
            except Exception as exc:
                if self.error_handling != 'graceful':
                    raise
                self._log_resolution_error('font', index, col_index, column, exc)
        return self._font

    def _foreground_data(self, index: QModelIndex, col_index: int, column: Column) -> Any:
        if column.cell_style is not None:
            try:
                style = self._get_cell_style(index, Qt.ItemDataRole.ForegroundRole, col_index, column)
                if style is not None:
                    return style.get('color')
            except Exception as exc:
                if self.error_handling != 'graceful':
                    raise
                self._log_resolution_error('foreground colour style', index, col_index, column, exc)
        return None

    def _background_data(self, index: QModelIndex, col_index: int, column: Column) -> Any:
        if column.cell_style is not None:
            try:
                style = self._get_cell_style(index, Qt.ItemDataRole.BackgroundRole, col_index, column)
                if style is not None:
                    return style.get('background')
            except Exception as exc:
                if self.error_handling != 'graceful':
                    raise
                self._log_resolution_error('background colour style', index, col_index, column, exc)
        return None

    def _decoration_data(self, index: QModelIndex, col_index: int, column: Column) -> Any:
        if column.image is not None:
            context = TableContext(
                model=self,
                index=index,
                role=Qt.ItemDataRole.DecorationRole,
                column_index=col_index,
                column=column,
                convert=self.convert_item,
            )
            if image := column.get_image(context):
                if (pixmap := self._pixmaps.get(image)) is None:
                    pixmap = self._pixmap(image)
                return pixmap
        return None

    def _log_resolution_error(
        self, what: str, index: QModelIndex, col_index: int, column: Column, exc: Exception
    ) -> None:
        logger.warning(
            'Error when resolving %s for column: col_index = %r, column.title = %r, index.row() = %r, exc = %r',
            what,
            col_index,
            column.title,
            index.row(),
            exc,
        )

    def _get_cell_style(self, index: QModelIndex, role: int, col_index: int, column: Column) -> CellStyle | None:
        key = (index.row(), col_index)
        cache = self._cell_style_cache
        if cache is not None and key in cache:
            return cache[key]
        context = TableContext(
            model=self,
            index=index,
            role=role,
            column_index=col_index,
            column=column,
            convert=self.convert_item,
        )
        style = column.get_cell_style(context)
        if cache is not None:
            cache[key] = style
        return style

    def painted_cell_styles(self) -> dict[tuple[int, int], CellStyle | None]:
        """Styles resolved so far in the current paint, keyed by the (row, column) of the view."""
        return dict(self._cell_style_cache or {})

    @contextlib.contextmanager
    def caching_cell_styles(self):
        self._cell_style_cache = {}
        try:
            yield
        finally:
            self._cell_style_cache = None

    def sort(self, column: int, order: Qt.SortOrder = Qt.SortOrder.AscendingOrder) -> None:
        # `column` is the view's section, so the checkbox column of a checkable table shifts the model's columns by one
        column_index = column - 1 if self.checkable else column
        if not 0 <= column_index < len(self.columns):
            self.clear_sorting()
            return
        # TODO: instead of relying on column (positional) index we should
        #       be keeping a referencing to the column and improve
        #       Column identity and equality comparison to restore sorting
        self._last_sorting_column = self.columns[column_index], column_index, order
        self.beginResetModel()
        self._show_sorted(self._unsorted_rows)
        self.endResetModel()

    def refresh_rows(self) -> None:
        """Filter and sort the items again (their values may have changed), keeping selections on their rows."""
        if self._row_order is None and not self.filters:
            self.refresh_filtered_items()  # TODO: find a better way without requiring this
            return
        if len(self._original_items) != self._item_count:
            # items were added or removed: only a reset expresses that
            self._apply_filters()
            return
        old_positions = self._shown_positions()
        self.layoutAboutToBeChanged.emit()
        self.refresh_filtered_items()
        new_row_of = {position: row for row, position in enumerate(self._shown_positions())}
        old_indexes = self.persistentIndexList()
        new_indexes = []
        for index in old_indexes:
            new_row = new_row_of.get(old_positions[index.row()])  # None: the filters no longer show the item
            new_indexes.append(QModelIndex() if new_row is None else self.index(new_row, index.column()))
        self.changePersistentIndexList(old_indexes, new_indexes)
        self.layoutChanged.emit()

    def _shown_positions(self) -> Sequence[int]:
        """Position in the given items of each row shown."""
        positions: Sequence[int] | None = self._filtered_positions
        if positions is None:
            positions = range(len(self._unsorted_rows))
        if self._row_order is None:
            return positions
        return [positions[position] for position in self._row_order]

    def clear_sorting(self) -> None:
        """Show the rows in the given order again."""
        if self._last_sorting_column is None:
            return
        self._last_sorting_column = None
        self._apply_filters()

    def _show_sorted(self, rows: Sequence[Any]) -> None:
        self._unsorted_rows = rows
        self._row_order = None
        self._filtered_items = cast('list[Any]', rows)
        if self._last_sorting_column is None:
            return
        previous_column, column_index, order = self._last_sorting_column
        try:
            column = self.columns[column_index]
        except IndexError:
            # TODO: we should still try to find if the column is there in another index
            column = None
        if column is None or column.title != previous_column.title:
            # not very likely to be the same column - avoid sorting incorrectly
            self._last_sorting_column = None
            self.sorting_dropped.emit()
            return
        descending = order == Qt.SortOrder.DescendingOrder  # Qt6 enums are not ints, so never truth-test them
        try:
            row_order = _sort_order(rows, column.get_value, descending=descending)
        except (IndexError, KeyError) as exc:
            logger.warning('It was not possible to re-apply the sorting configuration: %r', exc)
            return
        self._row_order = row_order
        self._filtered_items = [rows[position] for position in row_order]

    def setData(self, index: QModelIndex, value: Any, role: int = Qt.ItemDataRole.EditRole) -> bool:
        if index.column() == 0 and role == Qt.ItemDataRole.CheckStateRole and self.checkable:
            state = Qt.CheckState(value)  # Qt6 views pass a plain int, which never equals a Qt6 enum member
            if state in (Qt.CheckState.Checked, Qt.CheckState.Unchecked):
                self._set_checked(index.row(), state == Qt.CheckState.Checked)
                self.on_checked_items.emit(self.checked_items)
                return True

        return False

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if orientation == Qt.Orientation.Horizontal:
            if self.checkable:
                offset = 1

                # TEMP
                if section == 0:
                    return None
                # END OF TEMP
            else:
                offset = 0

            if role == Qt.ItemDataRole.DisplayRole:
                column = self.columns[section - offset]  # O(1)
                if column.title is not None:
                    return column.title
            elif role == Qt.ItemDataRole.TextAlignmentRole:
                column = self.columns[section - offset]  # O(1)
                if len(self):
                    align = column.get_align(self.items[0])
                elif column.align is AUTO_ALIGN:
                    align = Alignment.LEFT
                else:
                    align = column.align
                return to_qt_alignment(align)
            elif role == Qt.ItemDataRole.ForegroundRole:
                column = self.columns[section - offset]  # O(1)
                if column in self.filters:
                    return RED

            elif role == Qt.ItemDataRole.FontRole:
                column = self.columns[section - offset]  # O(1)
                if column in self.filters:
                    return self._font_bold

            elif role == Qt.ItemDataRole.ToolTipRole:
                return self.columns[section - offset].header_tooltip  # O(1)

        return super().headerData(section, orientation, role)

    # QTableModel interface -------------------------------------------------------------------------------------------
    def get_column_by_index(self, index: int) -> Column:
        if self.checkable:
            index -= 1
        return self.columns[max(0, index)]  # TODO: properly address checkable column here

    def get_item_by_index(self, index: int) -> Any:
        return self.items[index]

    def get_cell_value(self, row_index: int, column_index: int) -> Any:
        if column_index or not self.checkable:
            column = self.columns[column_index]  # O(1)
            item = self.items[row_index]  # O(1)
            return column.get_value(item)

    @property
    def items(self) -> list[Any]:
        """read from the filtered items"""
        return self._filtered_items

    @items.setter
    def items(self, items: Sequence[Any]) -> None:
        """write to the original items (not filtered)"""
        # Positions in the items the table had say nothing about the rows of other items.
        unchecks_rows = bool(self._checked_positions) and not _have_the_same_rows(items, self._original_items)
        if unchecks_rows:
            self._checked_positions = set()
        self._original_items = items
        self._apply_filters()
        if unchecks_rows:
            self.on_checked_items.emit(self.checked_items)

    @property
    def columns(self) -> list[Column]:
        return self._columns

    @columns.setter
    def columns(self, columns: list[Column]) -> None:
        self.beginResetModel()
        self._columns = columns
        self.endResetModel()

    def beginResetModel(self) -> None:
        # updating_internals() wraps setters that reset the model themselves, and Qt only allows one level
        self._reset_depth += 1
        if self._reset_depth == 1:
            super().beginResetModel()

    def endResetModel(self) -> None:
        self._reset_depth -= 1
        if self._reset_depth == 0:
            super().endResetModel()

    def set_filter(self, column: Column, expression: str) -> None:
        self.filters.add_filter(Filter(column, expression))
        self._apply_filters()

    def _apply_filters(self) -> None:
        self.beginResetModel()
        try:
            self.refresh_filtered_items()
        finally:
            self.endResetModel()

    def clear_filters(self):
        self.filters.clear()
        self._apply_filters()

    def refresh_filtered_items(self) -> None:
        """
        the problem here is that when we are applying the filters we are
        creating a new list - can we do that better?
        instead we could keep the items inside a proxy object which
        holds an internal mapping for the indexes
        (index in the original items -> index in the filtered items)
        """
        rows: Sequence[Any]
        self._item_count = len(self._original_items)
        if self.filters:
            is_shown = self.filters.filter
            shown = [(position, item) for position, item in enumerate(self._original_items) if is_shown(item)]
            self._filtered_positions = [position for position, _ in shown]
            rows = [item for _, item in shown]
        else:
            # Keep the caller's sequence (e.g. a DataFrameProxy) rather than copying it.
            self._filtered_positions = None
            rows = self._original_items
        self._show_sorted(rows)

    @property
    def zoom(self) -> float:
        return self._zoom

    @zoom.setter
    def zoom(self, zoom: float) -> None:
        self._zoom = zoom
        self._custom_fonts.clear()
        self._pixmaps.clear()
        self._font = self._create_font()
        self._font_bold = self._create_font(bold=True)
        if self.columnCount():
            self.headerDataChanged.emit(Qt.Orientation.Horizontal, 0, self.columnCount() - 1)

    def _custom_font(self, font_spec: str) -> QFont:
        if len(self._custom_fonts) >= MAX_CACHED_FONTS:
            self._custom_fonts.clear()
        font = self._custom_fonts[font_spec] = _zoomed_custom_font(font_spec, self._zoom)
        return font

    def _pixmap(self, image_path: str) -> QPixmap:
        if len(self._pixmaps) >= MAX_CACHED_PIXMAPS:
            self._pixmaps.clear()
        pixmap = self._pixmaps[image_path] = _load_scaled_pixmap(image_path, 24, self._zoom)
        return pixmap

    def _create_font(self, bold: bool = False) -> QFont:
        font = QFont(DEFAULT_FONT_NAME)
        font.setPixelSize(round(DEFAULT_FONT_SIZE_PX * self._zoom))
        if bold:
            font.setBold(True)
        return font


class DoubleClickContext:
    def __init__(self, index: QModelIndex, table: 'QTable'):
        self.index = index
        self.__table = table

    @property
    def cell(self) -> tuple[int, int]:
        return (self.row_index, self.column_index)

    @property
    def row_index(self) -> int:
        return self.index.row()

    @property
    def column_index(self) -> int:
        return self.index.column()

    @property
    def column(self) -> Column:
        model = self.__table.model()
        return model.get_column_by_index(self.column_index)

    @property
    def item(self) -> Any:
        model = self.__table.model()
        return model.get_item_by_index(self.row_index)

    @property
    def raw_value(self) -> Any:
        return self.column.get_value(self.item)

    @property
    def value(self) -> str:
        """Returns the displayed value."""
        return self.column.get_displayed_value(self.item)  # TODO: should ask the column or should ask the model?


class SelectionContext:
    def __init__(
        self,
        table: 'QTable',
        selected_indexes: list[QModelIndex] | None = None,
        current: QModelIndex | None = None,
        added: list[QModelIndex] | None = None,
        removed: list[QModelIndex] | None = None,
        *,
        selection: QItemSelection | None = None,
        added_selection: QItemSelection | None = None,
        removed_selection: QItemSelection | None = None,
    ):
        # Expanding a selection into one QModelIndex per cell is O(cells) and made select-all on a big table take
        # seconds, so selections are kept as ranges and only expanded when the index lists are read.
        self.__table = weakref.ref(table)
        self._selected_model_indexes = selected_indexes
        self._added_model_indexes = added
        self._removed_model_indexes = removed
        self._selection = selection
        self._added_selection = added_selection
        self._removed_selection = removed_selection
        self.current_model_index = current if current is not None else QModelIndex()

    @property
    def selected_model_indexes(self) -> list[QModelIndex]:
        if self._selected_model_indexes is None:
            self._selected_model_indexes = self._selection.indexes() if self._selection is not None else []
        return self._selected_model_indexes

    @selected_model_indexes.setter
    def selected_model_indexes(self, indexes: list[QModelIndex]) -> None:
        self._selected_model_indexes = indexes

    @property
    def added_model_indexes(self) -> list[QModelIndex] | None:
        if self._added_model_indexes is None and self._added_selection is not None:
            self._added_model_indexes = self._added_selection.indexes()
        return self._added_model_indexes

    @added_model_indexes.setter
    def added_model_indexes(self, indexes: list[QModelIndex] | None) -> None:
        self._added_model_indexes = indexes

    @property
    def removed_model_indexes(self) -> list[QModelIndex] | None:
        if self._removed_model_indexes is None and self._removed_selection is not None:
            self._removed_model_indexes = self._removed_selection.indexes()
        return self._removed_model_indexes

    @removed_model_indexes.setter
    def removed_model_indexes(self, indexes: list[QModelIndex] | None) -> None:
        self._removed_model_indexes = indexes

    def _selected_row_runs(self, model: 'QTableModel') -> list[range]:
        """The selected rows in row order, as runs of consecutive rows."""
        if self._selected_model_indexes is not None or self._selection is None:
            runs = [range(row, row + 1) for row in {i.row() for i in self.selected_model_indexes}]
        else:
            # The checkbox column isn't selectable, so a range covering only that column selects no cells.
            first_selectable_column = 1 if model.checkable else 0
            selection = self._selection
            ranges = [selection[i] for i in range(len(selection))]
            runs = [range(r.top(), r.bottom() + 1) for r in ranges if r.right() >= first_selectable_column]
        merged: list[range] = []
        for run in sorted(runs, key=operator.attrgetter('start')):
            if merged and run.start <= merged[-1].stop:
                merged[-1] = range(merged[-1].start, max(merged[-1].stop, run.stop))
            else:
                merged.append(run)
        return merged

    @property
    def selected_indexes(self) -> list[Cell]:
        return [Cell(i.row(), i.column()) for i in self.selected_model_indexes]

    @property
    def added_indexes(self) -> list[Cell] | None:
        if self.added_model_indexes:
            return [Cell(i.row(), i.column()) for i in self.added_model_indexes]
        return None

    @property
    def removed_indexes(self) -> list[Cell] | None:
        if self.removed_model_indexes:
            return [Cell(i.row(), i.column()) for i in self.removed_model_indexes]
        return None

    @property
    def current_index(self) -> Cell:
        return Cell(self.current_model_index.row(), self.current_model_index.column())

    # TODO: distinguish between when selection is based on single cell, single row,
    #       multiple cells, multiple rows
    @property
    def selected_items(self) -> list[Any] | None:
        if self.__table() is None:
            return None
        return list(self.iter_selected_items())

    def iter_selected_items(self) -> Iterator[Any]:
        """The items selected now, in row order; rows the table gets later don't show up in it."""
        table = self.__table()
        if table is None:
            return iter(())
        model = table.model()
        items = model.items
        # A slice per run: fetching the rows one by one takes most of a second when a big table is fully selected.
        return itertools.chain.from_iterable([_rows_of(items, run) for run in self._selected_row_runs(model)])

    @property
    def selected_values(self) -> Iterator[tuple[Cell, Any]]:
        table = self.__table()
        if table is not None:
            get_cell_value = table.model().get_cell_value
            for row_index, column_index in self.selected_indexes:
                yield Cell(row_index, column_index), get_cell_value(row_index, column_index)


class QTable(QTableView):
    """
    A table has basically columns and a collection of items.
    """

    #: on_double_click signal is emitted when doubleClicked signal is handled
    on_double_click: Signal = Signal(DoubleClickContext)

    #: on_selection signal is emitted whenever the selection on the table changes
    on_selection: Signal = Signal(SelectionContext)

    #: signal to notify whenever the checked items change
    on_checked_items: Signal = Signal(object)

    #: emitted with the new zoom whenever it changes
    zoom_changed: Signal = Signal(float)

    def __init__(
        self,
        columns: list[Column],
        items: list[Any] | None = None,
        *,
        checkable: bool = False,
        context_menu: list['ContextMenuAction'] | None = None,
        alternate_row_colors: bool = True,
        checked_items: Collection[Any] | None = None,
        sortable: bool = True,
        parent: QWidget | None = None,
        convert_item=None,
    ):
        super().__init__(parent=parent)
        self.columns = columns
        if items is None:
            items = []
        self.items = items
        self.context_menu = context_menu or []
        self.setAlternatingRowColors(alternate_row_colors)
        self.doubleClicked.connect(self.on_double_clicked)
        model = QTableModel(
            self.columns, self.items, checkable=checkable, checked_items=checked_items, convert_item=convert_item
        )
        model.on_checked_items.connect(self.on_model_checked_items_changed)
        model.sorting_dropped.connect(self._clear_sort_indicator)
        self.setModel(model)
        self.verticalHeader().setDefaultSectionSize(DEFAULT_ROW_HEIGHT)
        self.__updating = False  # sentinel
        # TODO: improve the way we update the internals - maybe offering a high-level function that gets everything
        #       that is internal and is possible of updating?
        #       Also, need to eliminate the duplication here - we should only work in terms of what's inside the model
        #       this will prevent from view and model getting out of sync

        # Horizontal header with filter capabilities
        h_header = QFilterableHeaderView(Qt.Orientation.Horizontal, parent=self)
        h_header.filterChanged.connect(self.on_filter_changed)
        h_header.setSectionsClickable(True)
        h_header.setSortIndicatorShown(True)
        # Qt's default indicator is (section 0, descending), which would sort the rows as soon as sorting is enabled
        h_header.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        self.setHorizontalHeader(h_header)
        # To draw a section Qt asks whether its neighbours are selected, which visits every row of both columns:
        # seconds per repaint once all rows of a big table are selected. A selection model that stays empty avoids it.
        h_header.setSelectionModel(QItemSelectionModel(model, h_header))
        self.sortable = sortable

        self.__selection_mode = SelectionMode.MULTI_CELLS  # QTableView's own default: extended, per-item
        self.__selection_mode_override: SelectionMode | None = None

        self._zoom = 1.0
        # per section: its width at 100%, and the width it was last given, which Qt may have clamped
        self._column_widths: dict[int, tuple[float, int]] = {}
        self._header_fonts = (_font_at_full_size(self.horizontalHeader()), _font_at_full_size(self.verticalHeader()))
        self._wheel_remainder = 0

    # QTable installs its model, headers and selection model in __init__ and never removes them,
    # so these accessors narrow away the `| None` the Qt stubs declare.
    def model(self) -> QTableModel:
        return cast('QTableModel', super().model())

    def horizontalHeader(self) -> QHeaderView:
        return cast('QHeaderView', super().horizontalHeader())

    def verticalHeader(self) -> QHeaderView:
        return cast('QHeaderView', super().verticalHeader())

    def selectionModel(self) -> QItemSelectionModel:
        return cast('QItemSelectionModel', super().selectionModel())

    def paintEvent(self, event: QPaintEvent | None) -> None:
        # Font, Foreground and Background share one CellStyle per cell; scoping the
        # cache to a single paint means it can never serve a stale style.
        model = self.model()
        with model.caching_cell_styles():
            super().paintEvent(event)
            self._paint_cell_borders(model.painted_cell_styles())

    def _paint_cell_borders(self, styles: dict[tuple[int, int], CellStyle | None]) -> None:
        # Qt's item roles can't express a border, so outline cells after the native paint. Reading
        # the styles this paint already resolved costs nothing for cells without a border, unlike a
        # Python item delegate, which made every cell's paint ~15% slower.
        # The checkbox column (view column 0 of a checkable table) has no cell_style of its own.
        first_styled_column = 1 if self.model().checkable else 0
        bordered = [
            (cell, style['border'])
            for cell, style in styles.items()
            if cell[1] >= first_styled_column and style and style.get('border') is not None
        ]
        if not bordered:
            return
        border_width = max(1, round(BORDER_WIDTH * self._zoom))
        inset = border_width // 2  # keep the whole stroke inside the cell, over its own fill
        painter = QPainter(self.viewport())
        for (row, column), border in bordered:
            rect = self.visualRect(self.model().index(row, column))
            if rect.isEmpty():
                continue
            pen = QPen(QColor(border))
            pen.setWidth(border_width)
            pen.setJoinStyle(Qt.PenJoinStyle.MiterJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(rect.adjusted(inset, inset, -inset - 1, -inset - 1))
        painter.end()

    def keyPressEvent(self, event: QKeyEvent | None) -> None:
        """Supports copying when multiple cells are selected."""
        if event is None:
            return super().keyPressEvent(event)
        if event.matches(QKeySequence.StandardKey.Copy):
            selected_indexes = self.selectedIndexes()
            if selected_indexes:
                data = (
                    (i.row(), i.column(), self.model().data(i, role=Qt.ItemDataRole.DisplayRole))
                    for i in selected_indexes
                )
                rows = (
                    (v for _, _, v in cells) for _, cells in itertools.groupby(sorted(data), key=operator.itemgetter(0))
                )

                sio = StringIO()
                writer = csv.writer(sio, delimiter='\t')
                writer.writerows(rows)

                sio.seek(0)
                if (clipboard := QApplication.clipboard()) is not None:
                    clipboard.setText(sio.read())
        elif (zoom_action := self._zoom_action_for(event)) is not None:
            zoom_action()
        elif (event.modifiers() & Qt.KeyboardModifier.ControlModifier) and (
            event.modifiers() & Qt.KeyboardModifier.AltModifier
        ):
            if self.__selection_mode_override is None:
                self.__selection_mode_override = self.__selection_mode
                self.set_selection_mode(SelectionMode.MULTI_CELLS)
                self.clearSelection()
        else:
            return super().keyPressEvent(event)

    def _zoom_action_for(self, event: QKeyEvent) -> Callable[[], None] | None:
        # Shift and the keypad are left out so Ctrl `+` works with or without Shift and on the keypad.
        modifiers = event.modifiers() & ~(Qt.KeyboardModifier.ShiftModifier | Qt.KeyboardModifier.KeypadModifier)
        if modifiers != Qt.KeyboardModifier.ControlModifier:
            return None
        return {
            Qt.Key.Key_Plus: self.zoom_in,
            Qt.Key.Key_Equal: self.zoom_in,
            Qt.Key.Key_Minus: self.zoom_out,
            Qt.Key.Key_0: self.reset_zoom,
        }.get(Qt.Key(event.key()))

    def wheelEvent(self, event: QWheelEvent | None) -> None:
        if event is None or not event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            return super().wheelEvent(event)
        # Touchpads send fractions of a notch; they add up to a step instead of being lost.
        self._wheel_remainder += event.angleDelta().y()
        steps = int(self._wheel_remainder / WHEEL_NOTCH)
        self._wheel_remainder -= steps * WHEEL_NOTCH
        if steps:
            self.zoom = self._zoom + steps * ZOOM_STEP
        event.accept()

    def keyReleaseEvent(self, event: QKeyEvent | None) -> None:
        if event is None:
            return super().keyReleaseEvent(event)
        ctrl_alt_held = (event.modifiers() & Qt.KeyboardModifier.ControlModifier) and (
            event.modifiers() & Qt.KeyboardModifier.AltModifier
        )
        if not ctrl_alt_held and self.__selection_mode_override is not None:
            self.set_selection_mode(self.__selection_mode_override)
            self.__selection_mode_override = None
        return super().keyReleaseEvent(event)

    @property
    def zoom(self) -> float:
        return self._zoom

    @zoom.setter
    def zoom(self, zoom: float) -> None:
        zoom = clamp_zoom(zoom)
        if zoom == self._zoom:
            return
        self._apply_zoom(zoom)
        self.zoom_changed.emit(zoom)

    def _apply_zoom(self, zoom: float) -> None:
        previous, self._zoom = self._zoom, zoom
        self.model().zoom = zoom
        headers = (self.horizontalHeader(), self.verticalHeader())
        if previous == 1.0:
            self._header_fonts = (_font_at_full_size(headers[0]), _font_at_full_size(headers[1]))
        for header, font in zip(headers, self._header_fonts, strict=True):
            header.setFont(QFont() if zoom == 1.0 else _scaled_font(font, zoom))  # QFont() inherits again
        self.verticalHeader().setDefaultSectionSize(round(DEFAULT_ROW_HEIGHT * zoom))
        self._rescale_column_widths(previous)
        if (viewport := self.viewport()) is not None:
            viewport.update()

    def zoom_in(self) -> None:
        self.zoom = self._zoom + ZOOM_STEP

    def zoom_out(self) -> None:
        self.zoom = self._zoom - ZOOM_STEP

    def reset_zoom(self) -> None:
        self.zoom = 1.0

    def _rescale_column_widths(self, previous_zoom: float) -> None:
        # Widths are kept at 100% so zooming in and back out lands on the same pixels instead of drifting.
        header = self.horizontalHeader()
        for section in range(header.count()):
            if header.isSectionHidden(section):
                continue
            width = header.sectionSize(section)
            full, given = self._column_widths.get(section, (0.0, -1))
            if given != width:  # new, or resized since the last zoom
                full = width / previous_zoom
            header.resizeSection(section, round(full * self._zoom))
            self._column_widths[section] = (full, header.sectionSize(section))

    def on_filter_changed(self, column: Column, expression: str) -> None:
        self.model().set_filter(column, expression)

    def clear_filters(self):
        self.model().clear_filters()

    @property
    def columns(self) -> list[Column]:
        return self._columns

    @columns.setter
    def columns(self, columns: list[Column]):
        self._columns = columns
        # refresh the model
        if self.model() is not None:
            self.model().columns = columns

    @property
    def items(self) -> list:
        return self._items

    @items.setter
    def items(self, items: list[Any]):
        self._items = items
        # refresh the model
        if self.model() is not None:
            self.model().items = items

    @property
    def checkable(self) -> bool:
        return self.model().checkable

    @checkable.setter
    def checkable(self, checkable: bool):
        self.model().checkable = checkable

    @property
    def sortable(self) -> bool:
        return self.isSortingEnabled()

    @sortable.setter
    def sortable(self, sortable: bool) -> None:
        if not sortable:
            self._clear_sort_indicator()
            self.model().clear_sorting()
        self.setSortingEnabled(sortable)

    def sortByColumn(self, column: int, order: Qt.SortOrder) -> None:
        # QTableView sorts through the header's sortIndicatorChanged and then calls model.sort() again itself
        header = self.horizontalHeader()
        indicator_changes = (header.sortIndicatorSection(), header.sortIndicatorOrder()) != (column, order)
        if self.isSortingEnabled() and indicator_changes and column >= -1:
            header.setSortIndicator(column, order)
        else:
            super().sortByColumn(column, order)

    def _clear_sort_indicator(self) -> None:
        self.horizontalHeader().setSortIndicator(-1, self.horizontalHeader().sortIndicatorOrder())

    @contextlib.contextmanager
    def updating_internals(self):
        self.__updating = True

        try:
            self.model().beginResetModel()
            yield
        finally:
            self.__updating = False
            self.model().endResetModel()
            # TODO: it should be a controllable behaviour whether to always resize or
            #       resize only once - the problem is if the columns change
            if not hasattr(self, '_adjusted_columns_size') and self.columns and self.items:
                # print('adjusting column sizes for the first and only time')
                get_size = self.horizontalHeader().sectionSize
                self.adjust_column_sizes()
                self._adjusted_columns_size: bool = True
                self._previous_colsizes = {c.title: get_size(i) / self._zoom for i, c in enumerate(self.columns)}
            elif hasattr(self, '_previous_colsizes'):
                resize = self.horizontalHeader().resizeSection
                for i, c in enumerate(self.columns):
                    resize(i, round(self._previous_colsizes.get(c.title, 100) * self._zoom))

    def refresh(self):
        m = self.model()
        m.refresh_rows()
        if m.rowCount() and m.columnCount():
            m.dataChanged.emit(m.index(0, 0), m.index(m.rowCount() - 1, m.columnCount() - 1))

    def refresh_one_cell(self, row: int, col: int) -> None:
        # how about filtering and sorting here?
        # perhaps we can say that ticking tables cannot be filtered or sorted?
        m = self.model()
        # dataChanged's bottomRight is inclusive — both indices must be the
        # same to invalidate exactly one cell.
        index = m.index(row, col)
        m.dataChanged.emit(index, index)

    def refresh_cells(self, rows, cols) -> None:
        # Group consecutive same-row updates into a single dataChanged emit so
        # we make N→k Python→Qt signal hops where k is the number of unique
        # rows. Range-emit invalidates every column in [min,max] of each row;
        # unchanged columns get re-fetched but paint identically — net win
        # whenever the changed columns of a row are reasonably clustered.
        m = self.model()
        if len(rows) == 0:
            return
        by_row: dict[int, list[int]] = {}
        for r, c in zip(rows, cols, strict=True):
            by_row.setdefault(int(r), []).append(int(c))
        for row, row_cols in by_row.items():
            cmin = min(row_cols)
            cmax = max(row_cols)
            m.dataChanged.emit(m.index(row, cmin), m.index(row, cmax))

    def set_selection_mode(self, selection_mode: SelectionMode) -> None:
        mode, behavior = QT_SELECTION[selection_mode]
        self.setSelectionMode(mode)
        self.setSelectionBehavior(behavior)
        self.__selection_mode = selection_mode

    # Header visibility controls

    def show_vertical_header(self):
        self.verticalHeader().show()

    def hide_vertical_header(self):
        self.verticalHeader().hide()

    def set_vertical_header_visible(self, visible: bool):
        self.verticalHeader().setVisible(visible)

    def show_horizontal_header(self):
        self.horizontalHeader().show()

    def hide_horizontal_header(self):
        self.horizontalHeader().hide()

    def set_horizontal_header_visible(self, visible: bool):
        self.horizontalHeader().setVisible(visible)

    # Context Menu

    def contextMenuEvent(self, event: QContextMenuEvent | None) -> None:
        if event is None:
            return
        default_actions = [ResetFiltersAction(table=self)]
        context_menu = self.context_menu + default_actions

        convert_item = self.model().convert_item
        context = MenuActionContext(pos=event.pos(), table=self, convert_item=convert_item)
        enabled_actions = [a for a in context_menu if a.is_enabled(context)]
        if enabled_actions:
            menu = QMenu(parent=self)
            for context_menu_action in enabled_actions:
                action = QAction(parent=menu)
                action.setText(context_menu_action.get_caption(context))

                def on_action_triggered(checked: bool = False, *, context_menu_action=context_menu_action):
                    return context_menu_action.execute(context)

                action.triggered.connect(on_action_triggered)
                menu.addAction(action)

            pos = self.mapToGlobal(event.pos())
            menu.exec(pos)

    # Double Click

    def on_double_clicked(self, index: QModelIndex):
        """
        Function handler listening whenever Qt fires the doubleClicked event.
        """
        double_click_context = DoubleClickContext(index=index, table=self)
        self.on_double_click.emit(double_click_context)

    # Selection

    def selectionChanged(self, selected: QItemSelection, deselected: QItemSelection):
        super().selectionChanged(selected, deselected)
        selection_context = SelectionContext(
            table=self,
            current=self.currentIndex(),
            selection=self.selectionModel().selection(),
            added_selection=QItemSelection(selected),
            removed_selection=QItemSelection(deselected),
        )
        self.on_selection.emit(selection_context)

    def get_current_selection_context(self) -> SelectionContext:
        return SelectionContext(table=self, current=self.currentIndex(), selection=self.selectionModel().selection())

    def select_items(self, items: Collection[Any]) -> None:
        """Select the rows showing the given items, in place of the current selection."""
        model = self.model()
        rows: list[int] = []
        if items:
            convert_item = model.convert_item
            is_wanted = _item_matcher(items)
            rows = [row for row, shown in enumerate(model.items) if is_wanted(convert_item(shown))]
        first_column, last_column = int(model.checkable), model.columnCount() - 1  # the checkbox is not selectable
        if self.selectionMode() == QAbstractItemView.SelectionMode.SingleSelection:
            rows = rows[:1]
            if self.selectionBehavior() == QAbstractItemView.SelectionBehavior.SelectItems:
                last_column = first_column
        selection = QItemSelection()
        for row in rows:
            selection.select(model.index(row, first_column), model.index(row, last_column))
        self.selectionModel().select(selection, QItemSelectionModel.SelectionFlag.ClearAndSelect)

    # Checked Items

    def on_model_checked_items_changed(self, checked_items: Collection[Any]):
        """Just passes along the notification of the change on the checked items."""
        self.on_checked_items.emit(checked_items)

    @property
    def checked_items(self) -> Collection[Any]:
        if self.checkable:
            return self.model().checked_items
        return set()

    # Column Sizes
    def adjust_column_sizes(self) -> None:
        # Measured at 100% and then scaled: margins and the sort indicator don't scale, so measuring while zoomed
        # gives columns that no longer fit their text once back at 100%.
        zoom = self._zoom
        if zoom == 1.0:
            self._size_columns()
            return
        self._apply_zoom(1.0)
        try:
            self._size_columns()
        finally:
            self._apply_zoom(zoom)

    def _size_columns(self) -> None:
        fm = self.fontMetrics()
        model = self.model()
        items = model.items
        for i, col in enumerate(self.columns):
            if col.size == 'auto':
                # THIS IS SUPER SLOW!
                self.resizeColumnToContents(i)
            elif col.size == 'just':
                # Consider the font metrics of the view
                # Here we are taking into account only the first thousand rows
                # because otherwise this would be very slow for millions of rows
                # It does not take into consideration the text in the header
                get_displayed_value = col.get_displayed_value
                size = 20
                for row_index in range(min(model.rowCount(), 1000)):
                    size = max(size, fm.horizontalAdvance(get_displayed_value(items[row_index])))
                self.horizontalHeader().resizeSection(i, size + 10)
            elif isinstance(col.size, int):
                self.horizontalHeader().resizeSection(i, col.size)
            elif col.size == 'ignore':
                continue
            else:
                raise ValueError(f'Invalid column size: {col.size}')


class MenuActionContext:
    """
    This class represents what gets passed to the context menu actions (ContextMenuAction)
    when the user requests a context menu on the table (for example, by performing a right-click)
    """

    def __init__(
        self,
        pos: QPoint,
        table: QTable,
        convert_item=default_convert_item,
    ):
        self.__table = table
        self.pos = pos
        if convert_item is None:
            convert_item = default_convert_item
        self.convert_item = convert_item

    @property
    def model(self) -> QTableModel:
        return self.__table.model()

    @property
    def index(self) -> QModelIndex:
        return self.__table.indexAt(self.pos)

    @property
    def row_index(self) -> int:
        return self.index.row()

    @property
    def column_index(self) -> int:
        return self.index.column()

    @property
    def item(self) -> Any:
        return self.convert_item(self.raw_item)

    @property
    def raw_item(self) -> Any:
        if (row_index := self.row_index) != -1:
            return self.model.get_item_by_index(row_index)

    @property
    def column(self) -> Column | None:
        if (col_index := self.column_index) != -1:
            return self.model.get_column_by_index(col_index)
        return None

    @property
    def raw_value(self) -> Any:
        if (item := self.item) is not None and (column := self.column) is not None:  # TODO: use a different sentinel?
            return column.get_value(item)
        return None

    @property
    def value(self) -> str | None:
        """Returns the displayed value."""
        if (item := self.item) is not None and (column := self.column) is not None:  # TODO: use a different sentinel?
            return column.get_displayed_value(item)
        return None


class ContextMenuAction(ABC):
    @abstractmethod
    def is_enabled(self, context: MenuActionContext) -> bool:
        pass

    @abstractmethod
    def get_caption(self, context: MenuActionContext) -> str:
        pass

    @abstractmethod
    def execute(self, context: MenuActionContext):
        pass


class ResetFiltersAction(ContextMenuAction):
    def __init__(self, table: QTable):
        self.table = table

    def is_enabled(self, context: MenuActionContext) -> bool:
        return bool(self.table.model().filters)

    def get_caption(self, context: MenuActionContext) -> str:
        return 'Reset Filters'

    def execute(self, context: MenuActionContext) -> None:
        self.table.clear_filters()


class QFilterWidget(QWidget):
    def __init__(self, column, callback, filters, *, parent):
        super().__init__(parent)
        self.column = column
        self.callback = callback
        self.filters = filters
        self._setup_ui()

    def _setup_ui(self):
        caption = f'Filter: {self.column.title}'
        self.setWindowTitle(caption)

        layout = QVBoxLayout()

        label = QLabel(caption)
        label.font().setBold(True)
        layout.addWidget(label)

        self._input_field = input_field = QLineEdit()
        layout.addWidget(input_field)
        input_field.returnPressed.connect(self._notify_callback)

        if (current_filter := self.filters.get(self.column)) is not None:
            input_field.setText(str(current_filter))

        gb = QGroupBox()
        gb.setFlat(True)
        gb.setTitle('')

        gb_layout = QHBoxLayout()
        btn_ok = QPushButton('OK')
        btn_ok.setDefault(True)
        btn_ok.clicked.connect(self._notify_callback)

        btn_cancel = QPushButton('Cancel')
        btn_cancel.setDefault(False)
        btn_cancel.clicked.connect(self.close)

        gb_layout.addStretch()
        gb_layout.addWidget(btn_ok)
        gb_layout.addWidget(btn_cancel)

        gb.setLayout(gb_layout)

        layout.addWidget(gb)

        self.setLayout(layout)

        self.setWindowFlags(Qt.WindowType.Popup)
        self.resize(200, 80)

    def popup(self, global_pos: QPoint) -> None:
        self.move(global_pos)
        self.show()
        self._input_field.setFocus()

    def _notify_callback(self, *args: object) -> None:
        expression = self._input_field.text().strip()
        self.callback(self.column, expression)
        self.close()


class QFilterableHeaderView(QHeaderView):
    filterChanged = Signal(Column, str)

    def mousePressEvent(self, event: QMouseEvent | None) -> None:
        if event is not None and event.button() == Qt.MouseButton.RightButton:
            table = cast('QTable', self.parent())
            model = table.model()
            column_index = self.logicalIndexAt(event.position().toPoint())
            column = model.get_column_by_index(column_index)
            filter_widget = QFilterWidget(column, self.filter_callback, model.filters, parent=table)
            filter_widget.popup(event.globalPosition().toPoint())

        own_selection = cast('QItemSelectionModel', self.selectionModel())
        table_selection = cast('QTable', self.parent()).selectionModel()
        if own_selection is table_selection:
            super().mousePressEvent(event)
            return

        # Ctrl+click unselects a column only when this header's selection model, kept empty, has it selected.
        own_selection.select(table_selection.selection(), QItemSelectionModel.SelectionFlag.ClearAndSelect)
        try:
            super().mousePressEvent(event)
        finally:
            own_selection.clear()

    def filter_callback(self, column: Column, expression: str):
        # TODO: use column index?
        self.filterChanged.emit(column, expression)


def debug_trace():
    """
    Set a tracepoint in the Python debugger that works with Qt
    """
    import pdb
    import sys

    from qtpy import QtCore

    # Only PyQt installs an input hook that fights pdb for stdin; PySide has none to remove.
    if hasattr(QtCore, 'pyqtRemoveInputHook'):
        QtCore.pyqtRemoveInputHook()
    # set up the debugger
    debugger = pdb.Pdb()
    debugger.reset()
    # custom next to get outside of function scope
    debugger.do_next('')  # run the next command
    users_frame = sys._getframe().f_back  # frame where the user invoked `pyqt_set_trace()`
    debugger.interaction(users_frame, None)

    # TODO: should call QtCore.pyqtRestoreInputHook() ?


if __name__ == '__main__':
    # Making Ctrl+C work
    import signal
    import uuid

    signal.signal(signal.SIGINT, signal.SIG_DFL)

    # Fixing PyQt issue on MacOS BigSur
    import os

    os.environ['QT_MAC_WANTS_LAYER'] = '1'

    app = QApplication([])

    def tooltip_callback(table_context: TableContext) -> str:
        item = table_context.item
        return f'{item.name} is {item.age} years old'

    def age_cell_style(table_context: TableContext) -> CellStyle | None:
        if table_context.item.age > 30:
            return CellStyle(color=QColor(200, 20, 100))
        return None

    columns = [
        Column('name', title='Name'),
        Column('age', align=Alignment.RIGHT, tooltip=tooltip_callback, cell_style=age_cell_style),
    ]

    @dataclass(frozen=True)
    class Person:
        id: uuid.UUID
        name: str
        age: int
        sex: str

    people_kwargs: list[dict[str, Any]] = [
        {'name': 'John', 'age': 33, 'sex': 'M'},
        {'name': 'Pam', 'age': 22, 'sex': 'F'},
    ]

    items = [Person(id=uuid.uuid4(), **kw) for kw in itertools.islice(itertools.cycle(people_kwargs), 0, 10)]

    def echo_factory(n: int) -> ContextMenuAction:
        class EchoAction(ContextMenuAction):
            def is_enabled(self, context):
                return True

            def get_caption(self, context):
                return f'Echo {n}'

            def execute(self, context):
                print(
                    f'Echo {n} - Cell: ({context.row_index}, {context.column_index}) has value: {context.raw_value!r}'
                )

        return EchoAction()

    context_menu_actions = [
        *(echo_factory(n) for n in range(1, 11)),
    ]

    table = QTable(columns, items, checkable=True, context_menu=context_menu_actions)
    table.set_selection_mode(SelectionMode.MULTI_CELLS)
    # table.set_selection_mode(SelectionMode.SINGLE_ROW)
    table.set_vertical_header_visible(False)
    table.show_horizontal_header()

    # table.setStyleSheet("background-color: rgb(255, 255, 245); alternate-background-color: rgb(220,200,220);")

    def double_click_callback(context: DoubleClickContext):
        print(
            'Double click happened:',
            f'  cell = {context.cell}',
            f'  column = {context.column}',
            f'  raw_value = {context.raw_value}',
            sep='\n',
        )

    table.on_double_click.connect(double_click_callback)

    def selection_callback(context: SelectionContext):
        print(
            f'Selected indexes: {context.selected_indexes}',
            f'Added: {context.added_indexes}',
            f'Removed: {context.removed_indexes}',
            f'Current: {context.current_index}',
            sep='\n',
        )

    table.on_selection.connect(selection_callback)

    def checked_items_callback(checked_items: set):
        print('Checked items:', checked_items)

    table.on_checked_items.connect(checked_items_callback)

    table.show()

    app.exec()
