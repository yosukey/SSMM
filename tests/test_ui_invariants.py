"""Rules for the step column, checked on every control of the real main window
rather than on the controls a bug happened to involve."""
import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import QAbstractSpinBox, QApplication, QComboBox, QMessageBox, QWidget


@pytest.fixture
def step_column(qapp, monkeypatch):
    from PySide6.QtTest import QTest
    from ssmm.main_window import MainWindow
    from ssmm.ui_main import VerticalScrollArea
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.Yes))
    window = MainWindow()
    window.resize(1200, 600)   # the minimum size, where the column scrolls most
    window.show()
    window.activateWindow()
    assert QTest.qWaitForWindowActive(window)
    area = next(a for a in window.findChildren(VerticalScrollArea))
    content = area.widget()
    # Enable everything, so every control takes part in the Tab order.
    for widget in content.findChildren(QWidget):
        widget.setEnabled(True)
    qapp.processEvents()
    assert area.verticalScrollBar().maximum() > 0
    try:
        yield window, area, content
    finally:
        window._dirty = False
        window.close()


def _visible_in(area, widget):
    top = widget.mapTo(area.viewport(), QPoint(0, 0)).y()
    return 0 <= top and top + widget.height() <= area.viewport().height()


def _focusable(content):
    return [w for w in content.findChildren(QWidget)
            if w.focusPolicy() != Qt.NoFocus and w.isVisibleTo(content) and w.focusProxy() is None
            and not isinstance(w.parent(), (QComboBox, QAbstractSpinBox))]


def test_every_control_reached_by_tab_is_visible(step_column):
    from PySide6.QtTest import QTest
    window, area, content = step_column
    reached = set()
    for key in (Qt.Key_Tab, Qt.Key_Backtab):
        area.verticalScrollBar().setValue(0)
        _focusable(content)[0].setFocus(Qt.TabFocusReason)
        for _ in range(200):
            QTest.keyClick(QApplication.focusWidget(), key)
            focused = QApplication.focusWidget()
            if focused is not None and content.isAncestorOf(focused):
                reached.add(focused)
                assert _visible_in(area, focused), focused.objectName() or type(focused).__name__
    assert len(reached) >= len(_focusable(content)) // 2


def test_clicking_a_control_never_scrolls(step_column, qapp):
    _window, area, content = step_column
    bar = area.verticalScrollBar()
    for widget in _focusable(content):
        for position in (0, bar.maximum() // 2, bar.maximum()):
            bar.setValue(position)
            QApplication.focusWidget() and QApplication.focusWidget().clearFocus()
            widget.setFocus(Qt.MouseFocusReason)
            qapp.processEvents()
            assert bar.value() == position, type(widget).__name__


def test_wheel_never_changes_an_unfocused_value(step_column, qapp):
    _window, _area, content = step_column
    for widget in content.findChildren(QWidget):
        if not isinstance(widget, (QComboBox, QAbstractSpinBox)):
            continue
        if isinstance(widget, QComboBox) and widget.count() < 2:
            continue
        widget.clearFocus()
        before = widget.currentIndex() if isinstance(widget, QComboBox) else widget.value()
        for delta in (120, -120):
            event = QWheelEvent(QPointF(5, 5), QPointF(widget.mapToGlobal(QPoint(5, 5))), QPoint(),
                                QPoint(0, delta), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
            QApplication.sendEvent(widget, event)
        after = widget.currentIndex() if isinstance(widget, QComboBox) else widget.value()
        assert after == before, type(widget).__name__
