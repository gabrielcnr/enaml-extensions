from typing import TYPE_CHECKING, Any

from atom.api import Int, Typed, Value
from enaml.qt.qt_control import QtControl
from enaml.qt.QtCore import QTimer

from enamlext.qt.qtable import DoubleClickContext, QTable, SelectionContext, SelectionMode
from enamlext.qt.table.column import Column, ColumnGroup
from enamlext.qt.table.summary import TableSelectionSummary
from enamlext.widgets.table import ProxyTable, Table

# cyclic notification guard flags
INDEX_GUARD = 0x1


SELECTION_MODES_MAP = {
    'cell': SelectionMode.SINGLE_CELL,
    'cells': SelectionMode.MULTI_CELLS,
    'row': SelectionMode.SINGLE_ROW,
    'rows': SelectionMode.MULTI_ROWS,
}


def _defined_by_the_most_derived_class(table: Table, *names: str) -> str | None:
    """Which of `names` the most derived class of `table` that defines any defines; the first one if several."""
    for cls in type(table).__mro__:
        for name in names:
            if name in vars(cls):
                return name
    return None


class QtTable(QtControl, ProxyTable):
    """A Qt implementation of an Enaml Table."""

    #: A reference to the widget created by the proxy.
    if TYPE_CHECKING:
        # Narrowed for type checkers only; at runtime both stay optional because enaml
        # reads them while destroying proxies that were never activated.
        widget: QTable
        declaration: Table
    else:
        widget = Typed(QTable)

    #: Cyclic notification guard. This a bitfield of multiple guards.
    _guard = Int(0)

    _temp_selection_context = Value()
    _selection_timer = Value()

    # Initialization API
    def create_widget(self):
        """Create the QTable widget."""
        convert_item = self.declaration.convert_item if hasattr(self.declaration, 'convert_item') else None

        self.widget = QTable([], parent=self.parent_widget(), convert_item=convert_item)

    def init_widget(self):
        """Create and initialize the underlying widget."""
        timer = QTimer()
        timer.setSingleShot(True)
        timer.setInterval(300)  # TODO: should we make this configurable?
        timer.timeout.connect(self._do_refresh_selection)
        self._selection_timer = timer

        super().init_widget()
        d = self.declaration
        with self.widget.updating_internals():
            self.set_columns(d.columns)
            self.set_items(d.items)
            self.set_context_menu(d.context_menu)
            self.set_checkable(d.checkable)
            self.set_sortable(d.sortable)
            self.set_selection_mode(d.selection_mode)
            self.set_column_groups(d.column_groups)
            self.set_open_column_groups(d.open_column_groups)

        # double click action
        self.widget.on_double_click.connect(self._on_double_clicked)

        # single click selection
        self.widget.on_selection.connect(self._on_selection_changed)

        self.widget.on_open_column_groups.connect(self._on_open_column_groups_changed)
        # self.widget.currentIndexChanged.connect(self.on_index_changed)

        # Not in the block above: the model reset that ends it clears the selection.
        self.set_selected_items(d.selected_items)

    # Signal Handlers
    def _on_double_clicked(self, context: DoubleClickContext):
        # TODO: DoubleClickContext has a lot of knowledge of Qt details - we don't want this to leak!
        self.declaration.double_clicked(context)

    def _on_open_column_groups_changed(self, names: list[str]) -> None:
        self.declaration.open_column_groups = names

    def _on_selection_changed(self, context: SelectionContext) -> None:
        # TODO: think better if this conversion for selected_items should be implemented
        #       inside the QTable (qtable.py)
        self._temp_selection_context = context
        self._selection_timer.start()

    def _do_refresh_selection(self) -> None:
        context = self._temp_selection_context
        selected_items = context.iter_selected_items()
        # A convert_item overridden below the convert_items of a base class is the one that says what an item is.
        converter = _defined_by_the_most_derived_class(self.declaration, 'convert_items', 'convert_item')
        if converter == 'convert_items':
            # one call for all rows: a call per row takes seconds when a big table is fully selected
            selected_items = self.declaration.convert_items(selected_items)
        elif converter == 'convert_item':
            # Not left for when they are read: items holding convert_item until then are a cycle enaml < 0.20 can hide
            # from the garbage collector.
            selected_items = [self.declaration.convert_item(item) for item in selected_items]
        # The view already shows this selection; selecting it again would turn selected cells into whole rows.
        self._guard |= INDEX_GUARD
        try:
            self.declaration._set_selected_items_from_view(selected_items)
        finally:
            self._guard &= ~INDEX_GUARD
        self.declaration.selection_changed(context)

        if self.declaration.show_summary:
            self.refresh_summary(context)

    # ProxyTable API
    def set_items(self, items: list[Any]):
        """Set the items (rows) of the QTable."""
        with self.widget.updating_internals():
            self.widget.items = items

    def set_columns(self, columns: list[Column]):
        """Set the columns of the QTable."""
        with self.widget.updating_internals():
            self.widget.columns = columns

    def set_selected_items(self, selected_items: list[Any]):
        if not self._guard & INDEX_GUARD:
            self.widget.select_items(selected_items)

    def set_context_menu(self, context_menu: list):
        self.widget.context_menu = context_menu  # TODO: make this a property of the QTable

    def set_checkable(self, checkable: bool) -> None:
        self.widget.checkable = checkable

    def set_sortable(self, sortable: bool) -> None:
        self.widget.sortable = sortable

    def set_selection_mode(self, selection_mode: str) -> None:
        self.widget.set_selection_mode(SELECTION_MODES_MAP[selection_mode])

    def set_column_groups(self, column_groups: list[ColumnGroup]) -> None:
        self.widget.set_column_groups(column_groups)

    def set_open_column_groups(self, open_column_groups: list[str]) -> None:
        self.widget.open_column_groups = open_column_groups

    def set_hints(self, hints: dict) -> None: ...  # do nothing because underlying widget does not know about hints

    def refresh_summary(self, context: SelectionContext | None = None) -> None:
        if context is None:
            context = self.widget.get_current_selection_context()
        self.declaration.summary = TableSelectionSummary.from_selection_context(context)
