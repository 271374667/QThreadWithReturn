"""Regression tests for stability hardening fixes."""

import threading
import time
from typing import Any, cast
from unittest.mock import patch

import pytest
from PySide6.QtCore import Qt, QThread, QTimer
from PySide6.QtWidgets import QApplication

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


def test_terminal_dispatch_is_idempotent():
    done = []
    failures = []
    completions = []
    ready = []
    done_event = threading.Event()

    def on_done(result):
        done.append(result)
        done_event.set()

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        future = QThreadWithReturn(lambda: 7)
        future.result_ready_signal.connect(
            lambda result: ready.append(result), Qt.ConnectionType.DirectConnection
        )
        future.add_done_callback(on_done)
        future.add_failure_callback(lambda exc: failures.append(exc))
        future._add_internal_done_callback(lambda: completions.append(1))
        future.start()

        assert done_event.wait(1)
        assert future.result(1000) == 7
        assert done == [7]
        assert ready == [7]
        assert completions == [1]

        future._on_error(RuntimeError("late error"))
        future._on_stopped()
        future._on_finished(99)
        time.sleep(0.05)

        assert future.result(0) == 7
        assert done == [7]
        assert failures == []
        assert ready == [7]
        assert completions == [1]


def test_internal_completion_runs_before_user_callbacks():
    order = []
    done_event = threading.Event()

    def on_done(result):
        order.append("done")
        done_event.set()

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        future = QThreadWithReturn(lambda: 5)
        future.result_ready_signal.connect(
            lambda result: order.append("result_ready"), Qt.ConnectionType.DirectConnection
        )
        future.finished_signal.connect(
            lambda: order.append("finished"), Qt.ConnectionType.DirectConnection
        )
        future.add_done_callback(on_done)
        future._add_internal_done_callback(lambda: order.append("internal"))
        future.start()

        assert done_event.wait(1)

    assert order == ["internal", "result_ready", "finished", "done"]


def test_done_callback_can_shutdown_pool_without_deadlock():
    done_event = threading.Event()

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)

        def on_done(result):
            pool.shutdown(wait=True)
            done_event.set()

        future = pool.submit(lambda: 1)
        future.add_done_callback(on_done)

        assert done_event.wait(2)
        assert future.result(0) == 1


def test_qt_thread_wait_with_events_pumps_event_loop(qapp_session):
    release = threading.Event()
    started = threading.Event()

    def task():
        started.set()
        release.wait(2)

    future = QThreadWithReturn(task)
    future.start()
    assert started.wait(1)

    processed = []
    QTimer.singleShot(10, lambda: processed.append(True))
    try:
        stopped = future._wait_qt_thread_with_events(future._thread, 40)
        assert stopped is False
        assert processed
    finally:
        release.set()
        future.wait(1000)


def test_wait_from_main_thread_allows_start_timeout_to_fire(qapp_session):
    def cooperative_task():
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if QThread.currentThread().isInterruptionRequested():
                return "interrupted"
            time.sleep(0.01)
        return "done"

    future = QThreadWithReturn(cooperative_task)
    future.start(100)
    started = time.monotonic()
    assert future.wait() is True
    elapsed = time.monotonic() - started

    assert elapsed < 0.6
    assert future.done() is True
    with pytest.raises(TimeoutError):
        future.result(0)


@pytest.mark.parametrize(
    ("value", "error"),
    [
        (True, TypeError),
        ("100", TypeError),
        (float("nan"), ValueError),
        (float("inf"), ValueError),
        (float("-inf"), ValueError),
    ],
)
def test_as_completed_rejects_invalid_timeout(value, error):
    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        future = QThreadWithReturn(lambda: 1)
        future.start()
        assert future.result(1000) == 1
        with pytest.raises(error):
            list(QThreadPoolExecutor.as_completed([future], timeout_ms=value))


def test_callback_signature_validation_messages_and_varargs():
    future = QThreadWithReturn(lambda: 42)

    def invalid_done(result, *, required):
        return result, required

    with pytest.raises(ValueError) as exc_info:
        future.add_done_callback(invalid_done)
    message = str(exc_info.value)
    assert "keyword-only" in message
    assert "Cannot inspect" not in message

    received = []
    done_event = threading.Event()

    def varargs_callback(*args):
        received.append(args)
        done_event.set()

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        done_future = QThreadWithReturn(lambda: 42)
        done_future.add_done_callback(varargs_callback)
        done_future.start()
        assert done_future.result(1000) == 42
        assert done_event.wait(1)

    assert received == [(42,)]


def test_callback_base_exception_is_isolated(capsys):
    seen = []
    failures = []
    event = threading.Event()

    def bad_done(result):
        raise SystemExit("callback exit")

    def good_done(result):
        seen.append(result)
        event.set()

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        future = QThreadWithReturn(lambda: 5)
        future.add_done_callback(bad_done)
        future.add_done_callback(good_done)
        future.add_failure_callback(lambda exc: failures.append(exc))
        future.start()

        assert event.wait(1)
        assert future.result(0) == 5
        assert seen == [5]
        assert failures == []

    captured = capsys.readouterr()
    assert "Error in done_callback" in captured.err


def test_late_callbacks_are_not_retained():
    done = []
    failures = []

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        success = QThreadWithReturn(lambda: 3)
        success.start()
        assert success.result(1000) == 3
        success.add_done_callback(lambda result: done.append(result))
        assert done == [3]
        assert success._done_callbacks == []

        success.add_failure_callback(lambda exc: failures.append(exc))
        assert success._failure_callbacks == []
        assert failures == []

        failed = QThreadWithReturn(lambda: 1 / 0)
        failed.start()
        with pytest.raises(ZeroDivisionError):
            failed.result(1000)
        failed.add_done_callback(lambda result: done.append(result))
        assert failed._done_callbacks == []
        assert done == [3]

        failed.add_failure_callback(lambda exc: failures.append(exc))
        assert len(failures) == 1
        assert isinstance(failures[0], ZeroDivisionError)
        assert failed._failure_callbacks == []


def test_late_done_callback_from_background_runs_on_main_thread(qapp_session):
    main_ident = threading.get_ident()
    future = QThreadWithReturn(lambda: "ok")
    future.start()
    assert future.result(timeout_ms=1000) == "ok"

    deadline = time.monotonic() + 1.0
    while not future._done_callbacks_dispatched and time.monotonic() < deadline:
        qapp_session.processEvents()
        time.sleep(0.005)
    assert future._done_callbacks_dispatched is True

    called = []
    called_event = threading.Event()

    def late_callback(result):
        called.append((result, threading.get_ident()))
        called_event.set()

    adder = threading.Thread(target=lambda: future.add_done_callback(late_callback))
    adder.start()
    adder.join(1)

    deadline = time.monotonic() + 1.0
    app = QApplication.instance()
    assert app is not None
    while not called_event.is_set() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)

    assert called_event.is_set()
    assert called == [("ok", main_ident)]


def test_pool_reuses_worker_threads():
    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=2)
        futures = [pool.submit(threading.get_ident) for _ in range(12)]
        results = [future.result(2000) for future in futures]
        pool.shutdown(wait=True)

    assert len(results) == 12
    assert 1 <= len(set(results)) <= 2


def test_pool_initializer_runs_once_per_worker():
    calls = []
    lock = threading.Lock()

    def initializer():
        with lock:
            calls.append(threading.get_ident())

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=2, initializer=initializer)
        futures = [pool.submit(lambda: 1) for _ in range(10)]
        assert [future.result(2000) for future in futures] == [1] * 10
        pool.shutdown(wait=True)

    assert len(calls) == 2
    assert len(set(calls)) == 2


def test_pool_zero_pending_limit_allows_immediate_execution():
    release = threading.Event()
    started = threading.Event()

    def blocking_task():
        started.set()
        release.wait(2)
        return "active"

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=1, max_pending_tasks=0)
        first = pool.submit(lambda: "immediate")
        assert first.result(1000) == "immediate"

        deadline = time.monotonic() + 1.0
        while pool._active_futures and time.monotonic() < deadline:
            time.sleep(0.005)
        assert not pool._active_futures

        second = pool.submit(lambda: "second")
        assert second.result(1000) == "second"
        deadline = time.monotonic() + 1.0
        while pool._active_futures and time.monotonic() < deadline:
            time.sleep(0.005)

        active = pool.submit(blocking_task)
        assert started.wait(1)
        with pytest.raises(RuntimeError, match="queue is full"):
            pool.submit(lambda: "rejected")

        release.set()
        assert active.result(1000) == "active"
        pool.shutdown(wait=True)


def test_pool_add_batch_done_callback_waits_for_next_batch():
    calls = []
    legacy_calls = []

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)
        first = pool.submit(lambda: "first")
        assert first.result(1000) == "first"
        deadline = time.monotonic() + 1.0
        while pool._active_futures and time.monotonic() < deadline:
            time.sleep(0.005)

        pool.add_batch_done_callback(lambda: calls.append("batch"))
        pool.add_done_callback(lambda: legacy_calls.append("legacy"))
        time.sleep(0.05)
        assert calls == []
        assert legacy_calls == ["legacy"]

        second = pool.submit(lambda: "second")
        assert second.result(1000) == "second"
        deadline = time.monotonic() + 1.0
        while len(calls) < 1 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert calls == ["batch"]

        third = pool.submit(lambda: "third")
        assert third.result(1000) == "third"
        deadline = time.monotonic() + 1.0
        while len(calls) < 2 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert calls == ["batch", "batch"]
        pool.shutdown()

        with pytest.raises(TypeError):
            pool.add_batch_done_callback(cast(Any, "not callable"))


def test_pool_done_callbacks_fire_once_per_batch():
    calls = []

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)
        pool.add_done_callback(lambda: calls.append(len(calls) + 1))

        first = pool.submit(lambda: 1)
        assert first.result(1000) == 1
        deadline = time.monotonic() + 1.0
        while len(calls) < 1 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert calls == [1]

        second = pool.submit(lambda: 2)
        assert second.result(1000) == 2
        deadline = time.monotonic() + 1.0
        while len(calls) < 2 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert calls == [1, 2]
        pool.shutdown()


def test_pool_failure_callback_does_not_block_next_task():
    gate = threading.Event()
    order = []
    holder = {}

    def failing_task():
        gate.wait(2)
        raise ValueError("boom")

    def pending_task():
        order.append("pending_ran")
        return "ok"

    def failure_callback(exc):
        result = holder["future"].result(timeout_ms=1000)
        order.append(("failure_callback", type(exc).__name__, result))

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=2)
        first = pool.submit(failing_task)
        pool.add_failure_callback(failure_callback)
        holder["future"] = pool.submit(pending_task)
        gate.set()

        assert holder["future"].result(2000) == "ok"
        pool.shutdown(wait=True)

    assert first.cancelled() is False
    assert "pending_ran" in order
    assert ("failure_callback", "ValueError", "ok") in order


def test_pool_releases_self_reference_after_done_callbacks(qapp_session):
    called = []
    pool = QThreadPoolExecutor(max_workers=1)
    pool.add_done_callback(lambda: called.append(True))
    future = pool.submit(lambda: 1)
    assert future.result(timeout_ms=1000) == 1

    deadline = time.monotonic() + 1.0
    while (not called or pool._self_reference is not None) and time.monotonic() < deadline:
        qapp_session.processEvents()
        time.sleep(0.005)

    assert called == [True]
    assert pool._self_reference is None


def test_batched_qt_cleanup_releases_worker_resources(qapp_session):
    import qthreadwithreturn.qthread_with_return as qmod

    original_drain = qmod._drain_qt_cleanup_queue
    drains = []

    def tracked_drain():
        drains.append(1)
        original_drain()

    with patch.object(qmod, "_drain_qt_cleanup_queue", tracked_drain):
        futures = [QThreadWithReturn(lambda value=value: value) for value in range(10)]
        for future in futures:
            future.start()
        for value, future in enumerate(futures):
            assert future.result(timeout_ms=1000) == value

        deadline = time.monotonic() + 1.0
        while any(f._worker is not None for f in futures) and time.monotonic() < deadline:
            qapp_session.processEvents()
            time.sleep(0.005)

        assert all(future._worker is None for future in futures)
        assert all(future._thread is None for future in futures)
        # Multiple futures share the same batched cleanup timer.
        assert 1 <= len(drains) <= 2


def test_qt_done_callbacks_use_single_batched_dispatch(qapp_session):
    import qthreadwithreturn.qthread_with_return as qmod

    original_dispatch = qmod._dispatch_to_main_thread
    dispatches = []
    results = []

    def tracked_dispatch(fn):
        dispatches.append(fn)
        return original_dispatch(fn)

    with patch.object(qmod, "_dispatch_to_main_thread", tracked_dispatch):
        future = QThreadWithReturn(lambda: 7)
        for _ in range(5):
            future.add_done_callback(lambda result: results.append(result))
        future.start()
        assert future.result(timeout_ms=1000) == 7

        deadline = time.monotonic() + 1.0
        while len(results) < 5 and time.monotonic() < deadline:
            qapp_session.processEvents()
            time.sleep(0.005)

    assert results == [7] * 5
    assert len(dispatches) == 1


def test_pool_qt_callbacks_run_on_main_thread_in_order(qapp_session):
    main_ident = threading.get_ident()
    order = []
    events = [threading.Event() for _ in range(3)]

    def make_callback(index):
        def callback(result):
            order.append((index, result, threading.get_ident()))
            events[index].set()
        return callback

    pool = QThreadPoolExecutor(max_workers=2)
    futures = []
    for index in range(3):
        future = pool.submit(lambda value=index: value * 2)
        future.add_done_callback(make_callback(index))
        futures.append(future)
    pool.shutdown(wait=True)

    deadline = time.monotonic() + 1.0
    while not all(event.is_set() for event in events) and time.monotonic() < deadline:
        qapp_session.processEvents()
        time.sleep(0.005)

    assert all(event.is_set() for event in events)
    assert sorted(order) == [
        (0, 0, main_ident),
        (1, 2, main_ident),
        (2, 4, main_ident),
    ]


def test_result_fast_path_uses_bounded_thread_wait(qapp_session):
    class FakeThread:
        pass

    future = QThreadWithReturn(lambda: 1)
    future._started = True
    future._is_finished = True
    future._result = 1
    future._use_qt_mode = True
    fake_thread = FakeThread()
    future._thread = cast(Any, fake_thread)

    waits = []

    def fake_wait(thread, timeout_ms):
        waits.append((thread, timeout_ms))
        return False

    with patch.object(future, "_wait_qt_thread_with_events", side_effect=fake_wait):
        assert future.result(timeout_ms=0) == 1

    assert waits == [(fake_thread, 100)]
    future._thread = None


def test_cleanup_uses_delete_later_only_for_qt_backend():
    class FakeQtObject:
        def __init__(self):
            self.deleted = 0

        def deleteLater(self):
            self.deleted += 1

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=object()):
        standard_future = QThreadWithReturn(lambda: 1)
        standard_future._use_qt_mode = False
        standard_worker = FakeQtObject()
        standard_thread = FakeQtObject()
        standard_future._worker = standard_worker
        standard_future._thread = cast(Any, standard_thread)
        standard_future._perform_delayed_cleanup()

        assert standard_worker.deleted == 0
        assert standard_thread.deleted == 0
        assert standard_future._worker is None
        assert standard_future._thread is None

        qt_future = QThreadWithReturn(lambda: 1)
        qt_future._use_qt_mode = True
        qt_worker = FakeQtObject()
        qt_thread = FakeQtObject()
        qt_future._worker = qt_worker
        qt_future._thread = cast(Any, qt_thread)
        qt_future._perform_delayed_cleanup()

        assert qt_worker.deleted == 1
        assert qt_thread.deleted == 1
        assert qt_future._worker is None
        assert qt_future._thread is None


def test_is_stopped_distinguishes_request_and_real_stop():
    release = threading.Event()
    started = threading.Event()

    def task():
        started.set()
        release.wait(2)
        return "done"

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        fresh = QThreadWithReturn(task)
        assert fresh.is_stopped() is False

        future = QThreadWithReturn(task)
        future.start()
        assert started.wait(1)
        assert future.cancel(force_stop=False) is True
        assert future.cancelled() is True
        assert future.is_stopped() is False

        release.set()
        assert future.wait(1000) is True
        deadline = time.monotonic() + 1.0
        while not future.is_stopped() and time.monotonic() < deadline:
            time.sleep(0.005)
        assert future.is_stopped() is True


def test_pool_is_stopped_waits_for_worker_callable_to_return():
    release = threading.Event()
    started = threading.Event()

    def task():
        started.set()
        release.wait(2)
        return "done"

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)
        future = pool.submit(task)
        assert started.wait(1)
        assert future.cancel(force_stop=True) is True
        assert future.cancelled() is True
        assert future.done() is True
        try:
            assert future.is_stopped() is False
            release.set()
            deadline = time.monotonic() + 1.0
            while not future.is_stopped() and time.monotonic() < deadline:
                time.sleep(0.005)
            assert future.is_stopped() is True
        finally:
            release.set()
            pool.shutdown(wait=True)


def test_cancelled_false_when_cancel_requested_after_success():
    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        future = QThreadWithReturn(lambda: 1)
        future._started = True
        future._is_finished = True
        future._cancel_requested = True
        future._result = 1

        assert future.cancelled() is False


def test_timeout_terminal_not_overwritten_by_late_result():
    done = []
    failures = []
    ready = []
    failed_event = threading.Event()

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        future = QThreadWithReturn(lambda: "ignored")
        future._started = True
        future.result_ready_signal.connect(
            lambda result: ready.append(result), Qt.ConnectionType.DirectConnection
        )
        future.add_done_callback(lambda result: done.append(result))
        future.add_failure_callback(
            lambda exc: (failures.append(exc), failed_event.set())
        )

        future._store_exception_state(TimeoutError("timed out"))
        future._on_stopped()
        assert failed_event.wait(1)
        assert len(failures) == 1
        assert isinstance(failures[0], TimeoutError)

        future._on_finished("late result")
        time.sleep(0.02)

        assert done == []
        assert ready == []
        with pytest.raises(TimeoutError):
            future.result(0)
