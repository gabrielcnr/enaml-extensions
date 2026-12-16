from dataclasses import dataclass

import pandas as pd
from qtpy.QtCore import QPoint, Qt
from qtpy.QtTest import QTest

from enamlext.qt.qt_dataframe import DataFrameProxy
from enamlext.qt.qtable import QTable, _group_toggle_width
from enamlext.qt.table.column import Column, ColumnGroup, generate_columns
from enamlext.widgets import Table

# the lead comes before its members, so opening the group leaves the lead where it was clicked
KEYS = ['name', 'mid', 'bid', 'ask', 'size']
PRICES = ColumnGroup(name='Prices', lead='mid', members=('bid', 'ask'))


@dataclass(frozen=True)  # checkable tables keep checked items in a set
class Quote:
    name: str
    mid: float
    bid: float
    ask: float
    size: int


QUOTES = [Quote('b', 100.0, 99.0, 101.0, 5), Quote('a', 98.5, 98.0, 99.0, 7), Quote('c', 97.5, 97.0, 98.0, 3)]


def make_table(qtbot, items=QUOTES, groups=(PRICES,), **kwargs):
    table = QTable([Column(key) for key in KEYS], [], **kwargs)
    qtbot.addWidget(table)
    table.set_column_groups(groups)
    with table.updating_internals():
        table.items = list(items)
    table.show()
    qtbot.waitExposed(table)
    return table


def shown(table):
    header = table.horizontalHeader()
    return [
        table.model().headerData(s, Qt.Orientation.Horizontal)
        for s in range(header.count())
        if not header.isSectionHidden(s)
    ]


def click_header(table, section, offset):
    header = table.horizontalHeader()
    pos = QPoint(header.sectionViewportPosition(section) + offset, header.height() // 2)
    QTest.mouseClick(header.viewport(), Qt.MouseButton.LeftButton, pos=pos)


def test_a_closed_group_shows_only_its_lead(qtbot):
    table = make_table(qtbot)
    assert shown(table) == ['Name', 'Mid', 'Size']


def test_clicking_the_toggle_opens_and_closes_the_group_without_sorting_or_selecting(qtbot):
    table = make_table(qtbot)
    click_header(table, KEYS.index('mid'), 2)
    assert shown(table) == ['Name', 'Mid', 'Bid', 'Ask', 'Size']
    assert table.horizontalHeader().sortIndicatorSection() == -1
    assert not table.selectionModel().hasSelection()
    click_header(table, KEYS.index('mid'), 2)
    assert shown(table) == ['Name', 'Mid', 'Size']


def test_clicking_the_rest_of_the_lead_header_sorts(qtbot):
    table = make_table(qtbot)
    click_header(table, KEYS.index('mid'), _group_toggle_width(table.horizontalHeader().style()) + 5)
    assert shown(table) == ['Name', 'Mid', 'Size']
    assert table.horizontalHeader().sortIndicatorSection() == KEYS.index('mid')


def test_toggling_a_group_reports_the_open_groups(qtbot):
    table = make_table(qtbot)
    reported = []
    table.on_open_column_groups.connect(reported.append)
    click_header(table, KEYS.index('mid'), 2)
    assert reported == [['Prices']]
    assert table.open_column_groups == ['Prices']


def test_setting_the_open_groups_opens_them(qtbot):
    table = make_table(qtbot)
    table.open_column_groups = ['Prices']
    assert shown(table) == ['Name', 'Mid', 'Bid', 'Ask', 'Size']


def test_a_group_closed_before_the_first_rows_opens_at_its_measured_widths(qtbot):
    table = make_table(qtbot)
    with table.updating_internals():
        table.items = list(reversed(QUOTES))  # every update after the first puts the measured widths back
    table.open_column_groups = ['Prices']
    header = table.horizontalHeader()
    assert header.sectionSize(KEYS.index('bid')) > 0
    assert header.sectionSize(KEYS.index('ask')) > 0


def test_the_lead_header_carries_the_toggle_and_others_do_not(qtbot):
    table = make_table(qtbot)
    model = table.model()
    assert model.headerData(KEYS.index('mid'), Qt.Orientation.Horizontal, Qt.ItemDataRole.DecorationRole) is not None
    assert model.headerData(KEYS.index('size'), Qt.Orientation.Horizontal, Qt.ItemDataRole.DecorationRole) is None


def test_a_group_none_of_whose_columns_is_shown_has_no_toggle(qtbot):
    vols = ColumnGroup(name='Vols', lead='size', members=('vol_1', 'vol_2'))
    table = make_table(qtbot, groups=(PRICES, vols))
    model = table.model()
    assert model.headerData(KEYS.index('size'), Qt.Orientation.Horizontal, Qt.ItemDataRole.DecorationRole) is None


def test_clearing_the_groups_shows_every_column(qtbot):
    table = make_table(qtbot)
    table.set_column_groups([])
    assert shown(table) == ['Name', 'Mid', 'Bid', 'Ask', 'Size']


def test_a_checkable_table_folds_the_right_columns(qtbot):
    table = make_table(qtbot, checkable=True)
    assert shown(table)[1:] == ['Name', 'Mid', 'Size']


def test_a_table_without_groups_leaves_hidden_columns_alone(qtbot):
    table = make_table(qtbot, groups=())
    table.horizontalHeader().hideSection(KEYS.index('size'))
    with table.updating_internals():
        table.items = list(reversed(QUOTES))
    assert shown(table) == ['Name', 'Mid', 'Bid', 'Ask']


def test_generated_dataframe_columns_are_grouped_by_the_frames_column_names(qtbot):
    frame = pd.DataFrame([vars(quote) for quote in QUOTES])
    items = DataFrameProxy(df=frame)
    table = QTable(generate_columns(items), [])
    qtbot.addWidget(table)
    table.set_column_groups([PRICES])
    with table.updating_internals():
        table.items = items
    assert shown(table) == ['Name', 'Mid', 'Size']


def test_the_enaml_table_binds_its_open_groups(qtbot, show_in_window):
    table = show_in_window(
        lambda parent: Table(parent=parent, columns=[Column(key) for key in KEYS], items=QUOTES, column_groups=[PRICES])
    )
    click_header(table.proxy.widget, KEYS.index('mid'), 2)
    assert table.open_column_groups == ['Prices']
    table.open_column_groups = []
    assert shown(table.proxy.widget) == ['Name', 'Mid', 'Size']
