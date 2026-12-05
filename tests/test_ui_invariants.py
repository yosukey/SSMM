"""Rules for the step column, checked on every control of the real main window
rather than on the controls a bug happened to involve."""
import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import QAbstractSpinBox, QApplication, QComboBox, QMessageBox, QWidget


# The startup encoder check takes seconds; it runs once and later windows get its result.
_encoder_result = []


def _start_encoder_test_once(real):
    def start(manager, validator):
        from PySide6.QtCore import QTimer
        if _encoder_result:
            QTimer.singleShot(0, lambda: manager.encoder_test_finished.emit(*_encoder_result[0]))
        else:
            manager.encoder_test_finished.connect(
                lambda encoders, logs: _encoder_result or _encoder_result.append((encoders, logs)))
            real(manager, validator)
    return start


# The layout, and with it where each control lands relative to the viewport's edges,
# depends on the system font and the window height: check several of each.
@pytest.fixture(params=[(None, 600), (8, 600), (9, 600), (9, 700), (12, 600)],
                ids=lambda p: f"font{p[0] or 'default'}-h{p[1]}")
def step_column(request, qapp, monkeypatch):
    from PySide6.QtTest import QTest
    from ssmm.main_window import MainWindow
    from ssmm.ui_main import VerticalScrollArea
    point_size, height = request.param
    from ssmm.models import AppState
    from ssmm.worker_manager import WorkerManager
    monkeypatch.setattr(WorkerManager, "start_encoder_test",
                        _start_encoder_test_once(WorkerManager.start_encoder_test))
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.Yes))
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *a, **k: QMessageBox.Ok))
    original_font = qapp.font()
    if point_size is not None:
        font = qapp.font()
        font.setPointSize(point_size)
        qapp.setFont(font)
    window = MainWindow()
    window.resize(1200, height)   # 600 is the minimum size, where the column scrolls most
    window.show()
    window.activateWindow()
    assert QTest.qWaitForWindowActive(window)
    # The startup checks run in the background and then set which controls are
    # enabled; wait for them, so they do not change the column during a test.
    for _ in range(600):
        if window.state_machine.state != AppState.CHECKING_ENCODERS:
            break
        QTest.qWait(100)
    assert window.state_machine.state != AppState.CHECKING_ENCODERS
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
        qapp.setFont(original_font)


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


def test_disabling_or_hiding_the_focused_control_never_scrolls(step_column, qapp):
    # Qt moves the focus on from a control that becomes unusable, e.g. a button that
    # disables itself when clicked; the column must stay where the user left it.
    _window, area, content = step_column
    bar = area.verticalScrollBar()
    for widget in _focusable(content):
        for make_unusable, restore in ((lambda w: w.setEnabled(False), lambda w: w.setEnabled(True)),
                                       (lambda w: w.hide(), lambda w: w.show())):
            for position in (0, bar.maximum() // 2, bar.maximum()):
                bar.setValue(position)
                widget.setFocus(Qt.MouseFocusReason)
                qapp.processEvents()
                assert bar.value() == position, type(widget).__name__
                make_unusable(widget)
                qapp.processEvents()
                moved = bar.value()
                restore(widget)
                qapp.processEvents()
                assert moved == position, type(widget).__name__


def test_clicking_cancel_during_rendering_keeps_the_column(step_column, qapp):
    # Cancel disables itself in its click handler while it has the focus.
    from PySide6.QtTest import QTest
    from ssmm.models import AppState
    window, area, content = step_column
    window.state_machine.transition_to(AppState.PROCESSING)
    qapp.processEvents()
    bar, cancel = area.verticalScrollBar(), window.cancel_button
    # Cancel half hidden below the viewport's bottom edge; the click hits its visible half.
    position = max(0, cancel.mapTo(content, QPoint(0, cancel.height() // 2)).y() - area.viewport().height())
    assert position < bar.maximum()
    bar.setValue(position)
    qapp.processEvents()
    QTest.mouseClick(cancel, Qt.LeftButton, Qt.NoModifier, QPoint(cancel.width() // 2, cancel.height() // 4))
    qapp.processEvents()
    assert not cancel.isEnabled()
    assert bar.value() == position
