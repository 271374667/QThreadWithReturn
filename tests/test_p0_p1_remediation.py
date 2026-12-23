"""Regression tests for the 2026-12-23 P0/P1 audit fixes."""

import threading
import time
import warnings
from unittest.mock import patch

import pytest
from PySide6.QtCore import QThread
from PySide6.QtWidgets import QApplication

from qthreadwithreturn import QThreadPoolExecutor, QThreadWithReturn


class FalseyError(Exception):
    def __bool__(self):
        return False


def test_falsey_exception_propagates_from_result_and_exception():
    def fail():
        raise FalseyError("boom")

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        future = QThreadWithReturn(fail)
        future.start()
        assert future.wait(1000) is True
        assert isinstance(future.exception(), FalseyError)
        with pytest.raises(FalseyError):
            future.result(timeout_ms=0)


def test_falsey_exception_reaches_pool_failure_callbacks():
    failures = []

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)
        pool.add_failure_callback(lambda exc: failures.append(exc))
        future = pool.submit(lambda: (_ for _ in ()).throw(FalseyError("bad")))
        with pytest.raises(FalseyError):
            future.result(timeout_ms=1000)
        pool.shutdown(wait=True)

    assert len(failures) == 1
    assert isinstance(failures[0], FalseyError)


def test_pool_submit_forwards_reserved_constructor_kwargs_to_task():
    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)
        future = pool.submit(
            lambda **kwargs: kwargs,
            thread_name="task-thread",
            initializer="task-initializer",
            initargs=123,
        )
        assert future.result(timeout_ms=1000) == {
            "thread_name": "task-thread",
            "initializer": "task-initializer",
            "initargs": 123,
        }
        pool.shutdown(wait=True)


def test_shutdown_cancel_futures_with_ready_tasks_does_not_hang():
    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        for _ in range(10):
            pool = QThreadPoolExecutor(max_workers=2)
            futures = [pool.submit(time.sleep, 0.02) for _ in range(6)]
            pool.shutdown(wait=True, cancel_futures=True)
            assert all(future.done() for future in futures)
            assert not pool._active_futures
            assert not pool._pending_tasks
            assert not pool._ready_tasks


def test_shutdown_cancel_futures_without_wait_releases_pool_state():
    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=2)
        futures = [pool.submit(time.sleep, 0.1) for _ in range(6)]
        pool.shutdown(wait=False, cancel_futures=True)
        deadline = time.monotonic() + 1.0
        while not all(future.done() for future in futures) and time.monotonic() < deadline:
            time.sleep(0.005)
        assert all(future.done() for future in futures)
        assert not pool._ready_tasks
        assert pool._self_reference is None


def test_pending_pool_future_cancelled_is_stopped():
    started = threading.Event()
    release = threading.Event()

    def blocking():
        started.set()
        release.wait(2)

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)
        first = pool.submit(blocking)
        assert started.wait(1)
        pending = pool.submit(lambda: 1)
        assert pending.cancel() is True
        assert pending.done() is True
        assert pending.is_stopped() is True
        release.set()
        first.result(timeout_ms=1000)
        pool.shutdown(wait=True)


def test_sequential_pool_submissions_reuse_one_worker_and_initializer():
    init_calls = []

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(
            max_workers=8, initializer=lambda: init_calls.append(1)
        )
        for _ in range(8):
            assert pool.submit(lambda: time.sleep(0.001)).result(timeout_ms=1000) is None
        worker_count = len(pool._worker_threads)
        pool.shutdown(wait=True)

    assert worker_count == 1
    assert len(init_calls) == 1


def test_shutdown_from_pool_worker_task_with_wait_raises_instead_of_deadlock():
    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)

        def task():
            try:
                pool.shutdown(wait=True)
                return "no-error"
            except RuntimeError:
                return "runtime-error"

        future = pool.submit(task)
        assert future.result(timeout_ms=1000) == "runtime-error"
        pool.shutdown(wait=True)


def test_default_qt_timeout_is_cooperative_and_does_not_terminate():
    release = threading.Event()
    started = threading.Event()

    def blocking_task():
        started.set()
        release.wait(2)
        return "done"

    future = QThreadWithReturn(blocking_task)
    future.start(50)
    assert started.wait(1)
    app = QApplication.instance()
    deadline = time.monotonic() + 0.15
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)

    assert future.done() is False
    assert future.running() is True
    assert future.is_stopped() is False

    release.set()
    assert future.wait(1000) is True
    with pytest.raises(TimeoutError):
        future.result(timeout_ms=0)


def test_timeout_cooperative_task_publishes_timeout():
    def cooperative_task():
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if QThread.currentThread().isInterruptionRequested():
                return "interrupted"
            time.sleep(0.01)
        return "done"

    future = QThreadWithReturn(cooperative_task)
    future.start(100)
    assert future.wait(1000) is True
    with pytest.raises(TimeoutError):
        future.result(timeout_ms=0)


def test_terminate_on_timeout_requires_bool():
    future = QThreadWithReturn(lambda: 1)
    with pytest.raises(TypeError):
        future.start(100, terminate_on_timeout="yes")


def test_plain_callback_with_self_parameter_receives_result():
    received = []
    done = threading.Event()

    def callback(self):
        received.append(self)
        done.set()

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        future = QThreadWithReturn(lambda: 42)
        future.add_done_callback(callback)
        future.start()
        assert done.wait(1)

    assert received == [42]


def test_failure_callback_extra_required_params_are_padded_not_silently_dropped():
    received = []

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        future = QThreadWithReturn(lambda: 1 / 0)
        future.add_failure_callback(lambda exc, extra: received.append((exc, extra)))
        future.start()
        assert future.wait(1000) is True

    assert len(received) == 1
    assert isinstance(received[0][0], ZeroDivisionError)
    assert received[0][1] is None


def test_done_callback_shutdown_still_allowed_from_worker_callback():
    done = threading.Event()

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)

        def on_done(result):
            pool.shutdown(wait=True)
            done.set()

        future = pool.submit(lambda: 1)
        future.add_done_callback(on_done)
        assert done.wait(2)


def test_cleanup_flags_reset_and_cleanup_is_idempotent():
    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        future = QThreadWithReturn(lambda: 1)
        future.start()
        assert future.result(timeout_ms=1000) == 1
        deadline = time.monotonic() + 1.0
        while not future._cleanup_done and time.monotonic() < deadline:
            time.sleep(0.005)
        assert future._cleanup_done is True
        assert future._cleanup_in_progress is False
        future._cleanup_resources()
        assert future._cleanup_done is True


def test_force_stop_wait_warns_it_is_ignored():
    release = threading.Event()

    def long_task():
        release.wait(5)

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)
        future = pool.submit(long_task)
        time.sleep(0.05)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            pool.shutdown(wait=True, force_stop=True)
        assert len(caught) == 1
        assert "wait is ignored" in str(caught[0].message)
        assert future.done() is True
        release.set()
        future_is_stopped = False
        deadline = time.monotonic() + 1.0
        while not future.is_stopped() and time.monotonic() < deadline:
            time.sleep(0.005)
        future_is_stopped = future.is_stopped()
        assert future_is_stopped is True
