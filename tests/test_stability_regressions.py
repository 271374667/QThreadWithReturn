"""Regression tests for stability hardening fixes."""

import threading
import time
from unittest.mock import patch

import pytest

from qthreadwithreturn import QThreadPoolExecutor, QThreadWithReturn


def test_standard_timeout_waits_for_callable_before_terminal():
    release = threading.Event()
    started = threading.Event()
    finished = threading.Event()

    def task():
        started.set()
        release.wait(2)
        finished.set()
        return "done"

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        future = QThreadWithReturn(task)
        future.start(50)
        assert started.wait(1)

        time.sleep(0.15)
        assert finished.is_set() is False
        assert future.done() is False
        assert future.running() is True

        with pytest.raises(TimeoutError):
            future.result(timeout_ms=0)

        release.set()
        with pytest.raises(TimeoutError):
            future.result(timeout_ms=1000)

        assert future.done() is True
        assert future.running() is False
        assert future.wait(1000) is True
