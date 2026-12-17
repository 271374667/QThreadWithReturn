"""Regression coverage for the P0 lifecycle and backend fixes."""

import threading
import time
from unittest.mock import patch

import pytest

from qthreadwithreturn import QThreadPoolExecutor, QThreadWithReturn


def test_no_qt_backend_tracks_real_python_thread():
    release = threading.Event()
    started = threading.Event()

    def task():
        started.set()
        release.wait(2)
        return 42

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        future = QThreadWithReturn(task)
        future.start()
        assert started.wait(1)
        assert future.running()
        assert future.wait(10) is False
        release.set()
        assert future.wait(1000) is True
        assert future.result(1000) == 42
        assert future.running() is False


def test_no_qt_pool_starts_every_queued_task():
    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)
        futures = [pool.submit(lambda value=value: value) for value in range(5)]
        assert [future.result(2000) for future in futures] == list(range(5))
        pool.shutdown(wait=True)
        assert pool._running_workers == 0
        assert not pool._active_futures
        assert not pool._pending_tasks


def test_qt_wait_does_not_depend_on_queued_result_slot(qapp_session):
    future = QThreadWithReturn(lambda: "ready")
    future.start()

    assert future.wait(1000) is True
    assert future.done() is True
    assert future.result(1000) == "ready"


def test_graceful_cancel_does_not_publish_false_completion(qapp_session):
    release = threading.Event()
    started = threading.Event()

    def task():
        started.set()
        release.wait(2)
        return "ignored"

    future = QThreadWithReturn(task)
    future.start()
    assert started.wait(1)

    assert future.cancel(force_stop=False) is True
    assert future.cancelled() is True
    assert future.done() is False

    release.set()
    assert future.wait(1000) is True
    assert future.done() is True
    assert future.cancelled() is True


def test_cancel_during_startup_is_not_lost():
    constructor_entered = threading.Event()
    release_constructor = threading.Event()
    task_ran = threading.Event()
    original_worker = QThreadWithReturn._Worker

    def delayed_worker(*args, **kwargs):
        constructor_entered.set()
        assert release_constructor.wait(2)
        return original_worker(*args, **kwargs)

    with (
        patch("PySide6.QtWidgets.QApplication.instance", return_value=None),
        patch.object(QThreadWithReturn, "_Worker", side_effect=delayed_worker),
    ):
        future = QThreadWithReturn(task_ran.set)
        starter = threading.Thread(target=future.start)
        starter.start()
        assert constructor_entered.wait(1)

        assert future.cancel() is True
        release_constructor.set()
        starter.join(2)

        assert future.wait(1000) is True
        assert future.cancelled() is True
        assert task_ran.is_set() is False


def test_background_standard_backend_callback_does_not_need_qt_event_loop(qapp_session):
    callback_called = threading.Event()
    callback_threads = []

    future = QThreadWithReturn(lambda: 11)
    future.add_done_callback(
        lambda result: (
            callback_threads.append(threading.get_ident()),
            callback_called.set(),
        )
    )
    starter = threading.Thread(target=future.start)
    starter.start()
    starter.join(2)

    assert future.result(1000) == 11
    assert callback_called.wait(1)
    assert callback_threads


def test_future_is_one_shot_after_completion():
    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        future = QThreadWithReturn(lambda: 7)
        future.start()
        assert future.result(1000) == 7

        with pytest.raises(RuntimeError, match="one-shot|already running"):
            future.start()


def test_late_callbacks_run_once_after_completion():
    done = []
    failures = []

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        success = QThreadWithReturn(lambda: 7)
        success.start()
        assert success.result(1000) == 7
        success.add_done_callback(lambda result: done.append(result))

        failed = QThreadWithReturn(lambda: 1 / 0)
        failed.start()
        with pytest.raises(ZeroDivisionError):
            failed.result(1000)
        failed.add_failure_callback(lambda error: failures.append(error))

    assert done == [7]
    assert len(failures) == 1
    assert isinstance(failures[0], ZeroDivisionError)


def test_pool_shutdown_positional_argument_is_wait():
    finished = threading.Event()

    def task():
        time.sleep(0.03)
        finished.set()

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)
        pool.submit(task)
        pool.shutdown(True)

    assert finished.is_set()


def test_as_completed_uses_completion_notifications_without_qt_polling():
    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        futures = [QThreadWithReturn(lambda value=value: value) for value in range(4)]
        for future in futures:
            future.start()

        completed = list(QThreadPoolExecutor.as_completed(futures, timeout_ms=1000))

    assert set(completed) == set(futures)


def test_as_completed_zero_timeout_yields_already_done_future():
    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        future = QThreadWithReturn(lambda: 1)
        future.start()
        assert future.result(1000) == 1
        assert list(QThreadPoolExecutor.as_completed([future], timeout_ms=0)) == [future]


def test_callback_with_required_keyword_only_parameter_is_rejected():
    future = QThreadWithReturn(lambda: 1)

    def invalid_done(result, *, required):
        return result, required

    with pytest.raises(ValueError, match="keyword-only"):
        future.add_done_callback(invalid_done)


def test_base_exception_is_preserved():
    def stop_task():
        raise SystemExit("worker exit")

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        future = QThreadWithReturn(stop_task)
        future.start()
        assert future.wait(1000) is True
        assert isinstance(future.exception(), SystemExit)
        with pytest.raises(SystemExit, match="worker exit"):
            future.result()


@pytest.mark.parametrize(
    ("value", "error"),
    [(0, ValueError), (-1, ValueError), (2.5, TypeError), (True, TypeError)],
)
def test_pool_rejects_invalid_max_workers(value, error):
    with pytest.raises(error):
        QThreadPoolExecutor(max_workers=value)


@pytest.mark.parametrize(
    ("value", "error"),
    [(-1, ValueError), (2.5, TypeError), (True, TypeError)],
)
def test_pool_rejects_invalid_max_pending_tasks(value, error):
    with pytest.raises(error):
        QThreadPoolExecutor(max_workers=1, max_pending_tasks=value)


def test_pool_enforces_max_pending_tasks_without_dropping_work():
    release = threading.Event()

    def blocked_task():
        release.wait(2)
        return "active"

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=1, max_pending_tasks=1)
        active = pool.submit(blocked_task)
        pending = pool.submit(lambda: "pending")
        with pytest.raises(RuntimeError, match="queue is full"):
            pool.submit(lambda: "rejected")

        release.set()
        assert active.result(1000) == "active"
        assert pending.result(1000) == "pending"
        pool.shutdown(wait=True)


def test_pool_exception_callback_alias_targets_failures():
    failures = []

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)
        pool.add_exception_callback(lambda error: failures.append(error))
        future = pool.submit(lambda: 1 / 0)
        assert isinstance(future.exception(1000), ZeroDivisionError)
        pool.shutdown(wait=True)

    assert len(failures) == 1
    assert isinstance(failures[0], ZeroDivisionError)


def test_shutdown_wait_does_not_abandon_active_task():
    finished = threading.Event()

    def task():
        time.sleep(0.05)
        finished.set()

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)
        pool.submit(task)
        pool.shutdown(wait=True)

    assert finished.is_set()
    assert not pool._active_futures
    assert not pool._pending_tasks
