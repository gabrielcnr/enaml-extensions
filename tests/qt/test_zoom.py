import pytest
from qtpy.QtCore import QPoint, QPointF, Qt
from qtpy.QtGui import QColor, QFont, QPixmap, QWheelEvent
from qtpy.QtTest import QTest
from qtpy.QtWidgets import QApplication

from enamlext.qt.qtable import QTable, QTableModel, _zoomed_custom_font, make_custom_font
from enamlext.qt.table.column import Column
from enamlext.qt.table.defs import CellStyle


def make_model(**column_kwargs):
    return QTableModel([Column('a', use_getitem=True, **column_kwargs)], [{'a': 1}])


def model_data(model, role):
    return model.data(model.index(0, 0), role)


def test_model_font_is_today_s_font_at_zoom_one(qapp):
    model = make_model()

    assert model.zoom == 1.0
    assert model._font.pixelSize() == 13


def test_model_fonts_scale_with_zoom(qapp):
    model = make_model()

    model.zoom = 2.0

    assert model_data(model, Qt.ItemDataRole.FontRole).pixelSize() == 26
    assert model._font_bold.pixelSize() == 26
    assert model._font_bold.bold()


def test_zoom_tells_the_header_its_fonts_changed(qtbot):
    model = make_model()

    with qtbot.waitSignal(model.headerDataChanged, timeout=100) as blocker:
        model.zoom = 2.0

    assert blocker.args == [Qt.Orientation.Horizontal, 0, 0]


def test_cell_style_font_scales_with_zoom(qapp):
    model = make_model(cell_style=lambda context: CellStyle(font='bold 16px'))

    model.zoom = 2.0

    font = model_data(model, Qt.ItemDataRole.FontRole)
    assert font.pixelSize() == 32
    assert font.bold()


def test_cell_style_font_without_a_size_scales_from_the_default_size(qapp):
    model = make_model(cell_style=lambda context: CellStyle(font='italic'))

    model.zoom = 2.0

    font = model_data(model, Qt.ItemDataRole.FontRole)
    assert font.pointSizeF() == pytest.approx(2 * make_custom_font('italic').pointSizeF())
    assert font.italic()


def test_cell_style_font_at_zoom_one_is_unchanged(qapp):
    assert _zoomed_custom_font('bold 16px', 1.0) is make_custom_font('bold 16px')


@pytest.mark.parametrize(
    ('image_size', 'zoom', 'shown_size'),
    [(16, 1.0, 16), (16, 2.0, 32), (48, 1.0, 24), (48, 2.0, 48), (16, 0.5, 8)],
)
def test_column_image_scales_with_zoom(qapp, tmp_path, image_size, zoom, shown_size):
    path = tmp_path / f'icon_{image_size}.png'
    pixmap = QPixmap(image_size, image_size)
    pixmap.fill(QColor('red'))
    assert pixmap.save(str(path))
    model = make_model(image=str(path))

    model.zoom = zoom

    shown = model_data(model, Qt.ItemDataRole.DecorationRole)
    assert (shown.width(), shown.height()) == (shown_size, shown_size)


def make_table(qtbot, *, items=None, checkable=False, **kwargs):
    columns = [Column('a', use_getitem=True, size=80), Column('b', use_getitem=True, size=123)]
    if items is None:
        items = [{'a': i, 'b': i} for i in range(20)]
    table = QTable(columns, items, checkable=checkable, sortable=False, **kwargs)
    qtbot.addWidget(table)
    table.resize(500, 400)
    if items:
        # Columns are sized when items arrive through updating_internals, as the enaml proxy does.
        with table.updating_internals():
            table.items = items
    return table


def column_widths(table):
    header = table.horizontalHeader()
    return [header.sectionSize(i) for i in range(header.count())]


def test_zoom_is_one_and_rows_are_today_s_height(qtbot):
    table = make_table(qtbot)

    assert table.zoom == 1.0
    # Qt 5 does not make rows shorter than their header's font needs.
    assert table.rowHeight(0) == max(23, table.verticalHeader().minimumSectionSize())
    assert column_widths(table) == [80, 123]


def test_zoom_scales_rows_columns_and_header_font(qtbot):
    table = make_table(qtbot)
    table.show()
    header = table.horizontalHeader()
    header_height = header.sizeHint().height()
    font_size = header.font().pointSizeF()

    table.zoom = 2.0

    assert table.rowHeight(0) == 46
    assert column_widths(table) == [160, 246]
    assert header.font().pointSizeF() == pytest.approx(2 * font_size)
    assert table.verticalHeader().font().pointSizeF() == pytest.approx(2 * font_size)
    assert header.sizeHint().height() > header_height


def test_zoom_back_to_one_restores_the_inherited_header_font(qtbot):
    table = make_table(qtbot)
    row_height = table.rowHeight(0)

    table.zoom = 2.0
    table.zoom = 1.0

    assert table.horizontalHeader().font() == table.font()
    assert table.rowHeight(0) == row_height
    assert column_widths(table) == [80, 123]


@pytest.mark.parametrize(('requested', 'zoom'), [(5.0, 3.0), (0.1, 0.5), (1.234, 1.23)])
def test_zoom_is_clamped_and_rounded(qtbot, requested, zoom):
    table = make_table(qtbot)

    table.zoom = requested

    assert table.zoom == zoom


def test_zoom_in_out_and_reset_step_by_a_tenth(qtbot):
    table = make_table(qtbot)

    table.zoom_in()
    assert table.zoom == 1.1
    table.zoom_out()
    assert table.zoom == 1.0
    table.zoom_out()
    assert table.zoom == 0.9
    table.reset_zoom()
    assert table.zoom == 1.0
    for _ in range(20):
        table.zoom_out()
    assert table.zoom == 0.5
    for _ in range(40):
        table.zoom_in()
    assert table.zoom == 3.0


def test_zoom_changed_fires_once_per_change_and_not_when_unchanged(qtbot):
    table = make_table(qtbot)
    changes = []
    table.zoom_changed.connect(changes.append)

    table.zoom = 1.5
    table.zoom = 1.5
    table.zoom = 7.0
    table.zoom = 9.0

    assert changes == [1.5, 3.0]


def test_zooming_in_and_back_out_restores_column_widths(qtbot):
    table = make_table(qtbot)

    for _ in range(7):
        table.zoom_in()
    for _ in range(7):
        table.zoom_out()

    assert table.zoom == 1.0
    assert column_widths(table) == [80, 123]


def test_a_dragged_column_keeps_its_proportion(qtbot):
    table = make_table(qtbot)
    table.zoom = 2.0

    table.horizontalHeader().resizeSection(0, 300)
    table.zoom = 1.0

    assert column_widths(table) == [150, 123]


def test_checkbox_column_scales(qtbot):
    table = make_table(qtbot, checkable=True)
    width = table.horizontalHeader().sectionSize(0)

    table.zoom = 2.0

    assert table.horizontalHeader().sectionSize(0) == 2 * width


def test_new_items_keep_the_zoom(qtbot):
    table = make_table(qtbot)
    table.zoom = 2.0

    with table.updating_internals():
        table.items = [{'a': i, 'b': i} for i in range(5)]

    assert table.rowHeight(0) == 46
    assert column_widths(table) == [160, 246]


def test_zoom_set_before_items_sizes_columns_zoomed(qtbot):
    table = make_table(qtbot, items=[])
    table.zoom = 2.0

    with table.updating_internals():
        table.items = [{'a': i, 'b': i} for i in range(5)]

    assert table.rowHeight(0) == 46
    assert column_widths(table) == [160, 246]


def border_thickness(table, cell):
    image = table.viewport().grab().toImage()
    rect = table.visualRect(cell)
    y = rect.center().y()
    x = rect.left()
    while image.pixelColor(x, y).name() != '#ff0000':
        x += 1
    start = x
    while image.pixelColor(x, y).name() == '#ff0000':
        x += 1
    return x - start


def test_bordered_cell_outline_scales(qtbot):
    columns = [Column('a', use_getitem=True, size=80, cell_style=lambda context: CellStyle(border=QColor('#ff0000')))]
    table = QTable(columns, [{'a': 1}], sortable=False)
    qtbot.addWidget(table)
    table.resize(300, 200)
    cell = table.model().index(0, 0)
    thickness = border_thickness(table, cell)

    table.zoom = 2.0

    assert border_thickness(table, cell) == 2 * thickness


CTRL = Qt.KeyboardModifier.ControlModifier
SHIFT = Qt.KeyboardModifier.ShiftModifier
KEYPAD = Qt.KeyboardModifier.KeypadModifier


@pytest.mark.parametrize(
    ('key', 'modifiers', 'zoom'),
    [
        (Qt.Key.Key_Plus, CTRL, 1.1),
        (Qt.Key.Key_Plus, CTRL | SHIFT, 1.1),
        (Qt.Key.Key_Equal, CTRL, 1.1),
        (Qt.Key.Key_Plus, CTRL | KEYPAD, 1.1),
        (Qt.Key.Key_Minus, CTRL, 0.9),
        (Qt.Key.Key_Minus, CTRL | KEYPAD, 0.9),
    ],
)
def test_ctrl_plus_and_minus_zoom(qtbot, key, modifiers, zoom):
    table = make_table(qtbot)

    QTest.keyClick(table, key, modifiers)

    assert table.zoom == zoom


def test_ctrl_zero_resets_the_zoom(qtbot):
    table = make_table(qtbot)
    table.zoom = 2.0

    QTest.keyClick(table, Qt.Key.Key_0, CTRL)

    assert table.zoom == 1.0


@pytest.mark.parametrize(
    'modifiers', [Qt.KeyboardModifier.NoModifier, CTRL | Qt.KeyboardModifier.AltModifier], ids=['none', 'ctrl-alt']
)
def test_plus_without_ctrl_alone_does_not_zoom(qtbot, modifiers):
    table = make_table(qtbot)

    QTest.keyClick(table, Qt.Key.Key_Plus, modifiers)

    assert table.zoom == 1.0


def wheel(table, delta_y, modifiers=CTRL):
    position = QPointF(table.viewport().rect().center())
    event = QWheelEvent(
        position,
        QPointF(table.viewport().mapToGlobal(position.toPoint())),
        QPoint(),
        QPoint(0, delta_y),
        Qt.MouseButton.NoButton,
        modifiers,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(table.viewport(), event)


def test_ctrl_wheel_zooms_one_step_per_notch(qtbot):
    table = make_table(qtbot)

    wheel(table, 120)
    assert table.zoom == 1.1

    wheel(table, -240)
    assert table.zoom == 0.9


def test_small_wheel_deltas_add_up_to_one_step(qtbot):
    table = make_table(qtbot)

    wheel(table, 60)
    assert table.zoom == 1.0

    wheel(table, 60)
    assert table.zoom == 1.1


def test_ctrl_wheel_does_not_scroll(qtbot):
    table = make_table(qtbot, items=[{'a': i, 'b': i} for i in range(200)])
    table.show()

    wheel(table, -120)

    assert table.verticalScrollBar().value() == 0


def test_wheel_without_ctrl_still_scrolls(qtbot):
    table = make_table(qtbot, items=[{'a': i, 'b': i} for i in range(200)])
    table.show()

    wheel(table, -120, Qt.KeyboardModifier.NoModifier)

    assert table.verticalScrollBar().value() > 0
    assert table.zoom == 1.0


def make_auto_sized_table(qtbot, zoom):
    columns = [Column('name', use_getitem=True, title='A long title'), Column('age', use_getitem=True)]
    table = QTable(columns, [], sortable=True)
    qtbot.addWidget(table)
    table.zoom = zoom
    with table.updating_internals():
        table.items = [{'name': 'somebody with a long name', 'age': 30}]
    return table


def test_columns_sized_while_zoomed_match_columns_zoomed_after_sizing(qtbot):
    normal = column_widths(make_auto_sized_table(qtbot, 1.0))

    table = make_auto_sized_table(qtbot, 2.0)

    assert column_widths(table) == [2 * width for width in normal]
    table.reset_zoom()
    assert column_widths(table) == normal


def test_a_column_at_its_minimum_width_comes_back_to_it_after_zooming_out(qtbot):
    table = QTable([Column('a', use_getitem=True, size=20)], [], sortable=False)
    qtbot.addWidget(table)
    with table.updating_internals():
        table.items = [{'a': 1}]
    width = column_widths(table)

    table.zoom = 0.5
    table.zoom = 1.0

    assert column_widths(table) == width


@pytest.fixture
def big_header_font(qapp):
    font = QFont(QApplication.font())
    font.setPointSizeF(font.pointSizeF() * 1.5)
    QApplication.setFont(font, 'QHeaderView')
    yield font
    QApplication.setFont(QApplication.font(), 'QHeaderView')


def test_header_font_scales_from_the_header_s_own_font(qtbot, big_header_font):
    table = make_table(qtbot)

    table.zoom = 1.1

    assert table.horizontalHeader().font().pointSizeF() == pytest.approx(1.1 * big_header_font.pointSizeF())
