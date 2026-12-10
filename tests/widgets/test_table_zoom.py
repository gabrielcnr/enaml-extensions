import enaml
import pandas as pd
import pytest
from enaml.core.enaml_compiler import EnamlCompiler
from enaml.core.parser import parse
from qtpy.QtCore import Qt
from qtpy.QtTest import QTest

from enamlext.qt.table.column import Column
from enamlext.widgets import Table

with enaml.imports():
    from enamlext.widgets.dataframe import DataFrame

PEOPLE = [{'name': f'p{i}', 'age': i} for i in range(5)]


def make_table(parent, **kwargs):
    columns = [Column('name', use_getitem=True), Column('age', use_getitem=True)]
    return Table(parent=parent, columns=columns, items=PEOPLE, **kwargs)


def test_zoom_given_up_front_is_applied(show_in_window):
    table = show_in_window(lambda parent: make_table(parent, zoom=2.0))

    assert table.proxy.widget.zoom == 2.0
    assert table.proxy.widget.rowHeight(0) == 46


def test_setting_zoom_zooms_the_table(show_in_window):
    table = show_in_window(make_table)

    table.zoom = 1.5

    assert table.proxy.widget.zoom == 1.5


def test_zooming_from_the_keyboard_updates_zoom(show_in_window):
    table = show_in_window(make_table)

    QTest.keyClick(table.proxy.widget, Qt.Key.Key_Plus, Qt.KeyboardModifier.ControlModifier)

    assert table.zoom == 1.1


def test_out_of_range_zoom_is_clamped_on_the_declaration(show_in_window):
    table = show_in_window(make_table)
    table.zoom = 3.0

    table.zoom = 5

    assert table.zoom == 3.0
    assert table.proxy.widget.zoom == 3.0


VIEW = """
from enamlext.widgets import Table
from enaml.widgets.api import Container

enamldef View(Container):
    attr level = 1.0
    Table: first:
        items = [{'a': 1}]
        zoom := level
    Table: second:
        items = [{'a': 1}]
        zoom := level
"""


def test_two_tables_bound_to_one_setting_zoom_together(show_in_window):
    namespace = {}
    exec(EnamlCompiler.compile(parse(VIEW), '<view>'), namespace)
    view = show_in_window(lambda parent: namespace['View'](parent=parent))
    first, second = (child for child in view.traverse() if isinstance(child, Table))

    QTest.keyClick(first.proxy.widget, Qt.Key.Key_Plus, Qt.KeyboardModifier.ControlModifier)

    assert view.level == 1.1
    assert second.proxy.widget.zoom == 1.1


def column_widths(table):
    header = table.proxy.widget.horizontalHeader()
    return [header.sectionSize(i) for i in range(header.count())]


@pytest.mark.parametrize('checkable', [False, True])
def test_zoom_given_up_front_scales_the_normal_column_widths(show_in_window, checkable):
    normal = column_widths(show_in_window(lambda parent: make_table(parent, checkable=checkable)))

    zoomed = column_widths(show_in_window(lambda parent: make_table(parent, checkable=checkable, zoom=2.0)))

    assert zoomed == [2 * width for width in normal]


def test_dataframe_zoomed_up_front_keeps_its_columns_when_the_frame_changes(show_in_window, drain):
    frame = pd.DataFrame({'name': ['a', 'b'], 'age': [1, 2]})
    normal = show_in_window(lambda parent: DataFrame(parent=parent, df=frame))
    zoomed = show_in_window(lambda parent: DataFrame(parent=parent, df=frame, zoom=2.0))

    normal.df = zoomed.df = frame.assign(age=[3, 4])
    drain()

    assert column_widths(zoomed) == [2 * width for width in column_widths(normal)]
