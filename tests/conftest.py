import gc
import os
import time

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QSettings, qInstallMessageHandler
from PySide6.QtQuickControls2 import QQuickStyle
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from gantt_desktop.app import create_window
from gantt_desktop.controller import Controller

# Tests must never create windows on the developer's desktop, including when
# invoked by a background runner without our Xvfb wrapper.
os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["QT_QUICK_BACKEND"] = "software"


@pytest.fixture(scope="session")
def qapp():
    instance = QApplication.instance()
    if instance is None:
        app = QApplication([])
    else:
        assert isinstance(instance, QApplication)
        app = instance
    assert app.platformName() == "offscreen", "GUI tests must use Qt offscreen, never the desktop."
    QQuickStyle.setStyle("Basic")
    yield app
    # QML wrapper cycles must be collected before QApplication is destroyed.
    gc.collect()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
    gc.collect()


def wait_until(condition, timeout=3):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("Qt condition did not become true before timeout")
        QTest.qWait(10)


def settle(window, milliseconds=50):
    """Render a frame so pending QML layouts are polished before geometry is read."""
    window.requestUpdate()
    QTest.qWait(milliseconds)


@pytest.fixture
def gui(qapp, tmp_path):
    messages = []
    previous = qInstallMessageHandler(lambda _kind, _context, message: messages.append(message))
    settings = QSettings(str(tmp_path / "test_gui.ini"), QSettings.Format.IniFormat)
    controller = Controller(settings=settings)
    engine, window = create_window(controller, settings=settings)

    window.resize(1920, 960)
    window.setProperty("allowClose", True)
    assert QTest.qWaitForWindowExposed(window, 3000)
    window.requestActivate()
    qapp.processEvents()
    yield controller, window
    window.close()
    engine.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    qInstallMessageHandler(previous)
    errors = [m for m in messages if any(word in m for word in (
        "TypeError", "ReferenceError", "Binding loop", "Unable to assign", "is not a function", "Cannot anchor"))]
    assert not errors, "\n".join(dict.fromkeys(errors))
