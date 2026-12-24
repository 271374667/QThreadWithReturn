"""取消前未启动路径清理回归测试：终态派发后释放负载并只完成一次清理。"""

import gc
import threading
import time
import warnings
import weakref
from unittest.mock import patch

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication

from qthreadwithreturn import QThreadPoolExecutor, QThreadWithReturn
from qthreadwithreturn.qthread_with_return import CancelledError


_NO_QT = "PySide6.QtWidgets.QApplication.instance"


class _Payload:
    """携带较大缓冲区的任务负载，用于弱引用存活检测。"""

    def __init__(self, size: int = 256 * 1024) -> None:
        self.data = bytearray(size)


def _consume_payload(payload: _Payload) -> int:
    """读取负载大小，保持对负载的引用直到清理。"""
    return len(payload.data)


def _consume_payload_with_marker(payload: _Payload, *, marker: _Payload) -> int:
    """同时持有位置参数与关键字参数负载，验证两者都会被清理。"""
    return len(payload.data) + len(marker.data)


def _pump_until(predicate, timeout_ms: float = 3000.0) -> bool:
    """在有限时间内泵 Qt 事件与延迟删除事件，直到条件成立。"""
    app = QApplication.instance()
    deadline = time.monotonic() + timeout_ms / 1000.0
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            app.processEvents()
        gc.collect()
        if predicate():
            return True
        time.sleep(0.005)
    if app is not None:
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
    gc.collect()
    return bool(predicate())


def _assert_payload_cleared(future) -> None:
    """断言父对象持有的任务闭包与参数引用全部清空。"""
    assert future._func is None
    assert future._args == ()
    assert future._kwargs == {}
    assert future._initializer is None
    assert future._initargs == ()
    assert future._worker is None
    assert future._thread is None


def test_cancel_before_start_releases_payload_and_runs_cleanup():
    """标准后端的取消前未启动任务在终态后清理并释放负载，语义保持兼容。"""
    payload = _Payload()
    marker = _Payload(4096)
    payload_ref = weakref.ref(payload)
    marker_ref = weakref.ref(marker)
    initializer = lambda token: None
    done_calls = []
    failure_calls = []

    with patch(_NO_QT, return_value=None):
        future = QThreadWithReturn(
            _consume_payload_with_marker,
            payload,
            marker=marker,
            initializer=initializer,
            initargs=("init",),
        )
        future.add_done_callback(lambda *args: done_calls.append(args))
        future.add_failure_callback(lambda *args: failure_calls.append(args))
        del payload, marker

        assert future.cancel() is True
        assert future.done() is True
        assert future.cancelled() is True
        assert future.is_stopped() is True
        assert future.wait(0) is True
        with pytest.raises(CancelledError):
            future.result(0)

        assert done_calls == []
        assert failure_calls == []
        assert future._cleanup_done is True
        assert future._cleanup_in_progress is False
        assert future._cleanup_scheduled is True
        assert future._cleanup_retry_count == 0
        _assert_payload_cleared(future)
        assert future._python_thread is None

    gc.collect()
    assert payload_ref() is None
    assert marker_ref() is None

    # 未启动任务的兼容行为保持不变：wait() 返回 True 而 done() 仍为 False。
    untouched = QThreadWithReturn(lambda: 1)
    assert untouched.wait(0) is True
    assert untouched.done() is False


def test_qt_cancel_before_start_releases_worker_and_payload_after_pump():
    """Qt 后端的取消前未启动任务经事件泵后释放 worker 与负载。"""
    app = QApplication.instance()
    assert app is not None, "需要 QApplication（运行命令需设置 QT_QPA_PLATFORM=offscreen）"

    payload = _Payload()
    payload_ref = weakref.ref(payload)
    future = QThreadWithReturn(_consume_payload, payload)
    del payload

    # 模拟 Qt 后端已创建真实 worker 但线程尚未启动时被取消的状态：
    # 将对象标记为 Qt 后端并挂上 worker，使清理走 Qt 延迟队列分支。
    future._use_qt_mode = True
    worker = QThreadWithReturn._Worker(
        future._func,
        future._args,
        future._kwargs,
        future._initializer,
        future._initargs,
        future._thread_name,
    )
    worker._parent_result_callback = future._on_finished
    worker._parent_error_callback = future._on_error
    worker._parent_stopped_callback = future._on_stopped
    worker._parent_state_result_callback = future._store_result_state
    worker._parent_state_error_callback = future._store_exception_state
    worker._parent_state_stopped_callback = future._store_stopped_state
    future._worker = worker
    worker_ref = weakref.ref(worker)
    del worker

    assert future.cancel() is True
    assert _pump_until(
        lambda: future._cleanup_done
        and future._worker is None
        and worker_ref() is None
        and payload_ref() is None
    )
    assert future.done() is True
    assert future.cancelled() is True
    assert future.is_stopped() is True
    assert future._cleanup_done is True
    assert future._cleanup_in_progress is False
    assert future._cleanup_scheduled is True
    _assert_payload_cleared(future)
    assert worker_ref() is None
    assert payload_ref() is None
    with pytest.raises(CancelledError):
        future.result(0)


def test_cleanup_flags_reset_and_cleanup_is_idempotent():
    """清理完成后标志一致，重复取消/清理/调度均幂等且不抛异常。"""
    payload = _Payload(64 * 1024)
    payload_ref = weakref.ref(payload)

    with patch(_NO_QT, return_value=None):
        future = QThreadWithReturn(_consume_payload, payload)
        del payload
        assert future.cancel() is True
        assert future._cleanup_done is True
        assert future._cleanup_in_progress is False
        assert future._cleanup_scheduled is True
        assert future._cleanup_retry_count == 0

        assert future.cancel() is False
        future._schedule_cleanup()
        future._cleanup_resources()
        future._perform_delayed_cleanup()

        assert future._cleanup_done is True
        assert future._cleanup_in_progress is False
        assert future._cleanup_scheduled is True
        assert future._cleanup_retry_count == 0
        assert future.done() is True
        assert future.cancelled() is True
        _assert_payload_cleared(future)

        # 从未启动、worker/thread 均为空的对象直接清理也必须安全完成。
        bare_payload = _Payload(32 * 1024)
        bare_ref = weakref.ref(bare_payload)
        bare = QThreadWithReturn(_consume_payload, bare_payload)
        del bare_payload
        bare._perform_delayed_cleanup()
        assert bare._cleanup_done is True
        assert bare._cleanup_in_progress is False
        assert bare._cleanup_scheduled is True
        assert bare._worker is None
        assert bare._thread is None
        assert bare._func is None
        assert bare._args == ()
        gc.collect()
        assert bare_ref() is None

    gc.collect()
    assert payload_ref() is None


def test_pool_shutdown_cancel_futures_releases_pending_and_ready_payloads():
    """shutdown(cancel_futures=True) 取消 pending/ready 任务并释放其负载。"""
    blocker_started = threading.Event()
    blocker_release = threading.Event()
    pending_ran = threading.Event()
    ready_ran = threading.Event()
    pending_payload = _Payload()
    pending_ref = weakref.ref(pending_payload)
    ready_payload = _Payload()
    ready_ref = weakref.ref(ready_payload)
    pending_callbacks = []
    ready_callbacks = []

    def blocker():
        blocker_started.set()
        assert blocker_release.wait(5.0)
        return "blocker"

    def pending_task(data):
        pending_ran.set()
        return len(data.data)

    def ready_task(data):
        ready_ran.set()
        return len(data.data)

    with patch(_NO_QT, return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)
        try:
            blocker_future = pool.submit(blocker)
            assert blocker_started.wait(5.0)

            # 构造一个已被池 claim 并进入 ready 队列、尚未被 worker 取走执行的任务。
            ready_future = QThreadWithReturn(ready_task, ready_payload)
            del ready_payload
            ready_future._configure_for_pool_execution(False)
            with pool._pool_lock:
                assert pool._claim_future_locked(ready_future) is True
            ready_future.add_done_callback(
                lambda *args: ready_callbacks.append(args)
            )
            ready_future.add_failure_callback(
                lambda *args: ready_callbacks.append(args)
            )

            # 提交一个仍处于 pending 队列的任务（worker 正在执行 blocker）。
            pending_future = pool.submit(pending_task, pending_payload)
            del pending_payload
            pending_future.add_done_callback(
                lambda *args: pending_callbacks.append(args)
            )
            pending_future.add_failure_callback(
                lambda *args: pending_callbacks.append(args)
            )
            assert pending_future._func is not None
            assert ready_future._func is not None

            pool.shutdown(cancel_futures=True)

            for future in (pending_future, ready_future):
                assert future.done() is True
                assert future.cancelled() is True
                assert future.is_stopped() is True
                assert future._cleanup_done is True
                assert future._cleanup_in_progress is False
                assert future._cleanup_scheduled is True
                _assert_payload_cleared(future)
                with pytest.raises(CancelledError):
                    future.result(0)

            assert pending_ran.is_set() is False
            assert ready_ran.is_set() is False
            assert pending_callbacks == []
            assert ready_callbacks == []
            gc.collect()
            assert pending_ref() is None
            assert ready_ref() is None

            # cancel_futures 不影响正在执行的 blocker。
            assert blocker_future.done() is False
            blocker_release.set()
            assert blocker_future.result(timeout_ms=5000) == "blocker"
        finally:
            blocker_release.set()
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                pool.shutdown(wait=True)


def test_pool_claimed_before_start_cancel_releases_payload_and_cleanup():
    """已被池 claim 但尚未开始的任务取消后清理并释放负载。"""
    payload = _Payload()
    payload_ref = weakref.ref(payload)
    ran = threading.Event()
    done_callbacks = []

    def task(data):
        ran.set()
        return len(data.data)

    with patch(_NO_QT, return_value=None):
        future = QThreadWithReturn(task, payload)
        del payload
        future._configure_for_pool_execution(False)
        assert future._claim_for_pool_execution() is True
        future.add_done_callback(lambda *args: done_callbacks.append(args))

        assert future._cancel_pool_claimed_before_start() is True
        assert future._cancel_pool_claimed_before_start() is False
        assert future.done() is True
        assert future.cancelled() is True
        assert future.is_stopped() is True
        assert future._pool_callable_started is False
        assert future.wait(0) is True
        with pytest.raises(CancelledError):
            future.result(0)

        assert ran.is_set() is False
        assert done_callbacks == []
        assert future._cleanup_done is True
        assert future._cleanup_in_progress is False
        assert future._cleanup_scheduled is True
        _assert_payload_cleared(future)

    gc.collect()
    assert payload_ref() is None


def test_pool_execute_task_stopped_before_start_cleans_once():
    """池 worker 执行前发现已取消时不调用可调用，并由 finish 完成一次清理。"""
    payload = _Payload()
    payload_ref = weakref.ref(payload)
    ran = threading.Event()
    done_callbacks = []

    def task(data):
        ran.set()
        return len(data.data)

    with patch(_NO_QT, return_value=None):
        future = QThreadWithReturn(task, payload)
        del payload
        future._configure_for_pool_execution(False)
        assert future._claim_for_pool_execution() is True
        future.add_done_callback(lambda *args: done_callbacks.append(args))

        # 优雅取消只登记请求，不立即发布终态；由 _execute_pool_task 收口。
        assert future.cancel(force_stop=False) is True
        assert future.done() is False

        future._execute_pool_task()
        assert ran.is_set() is False
        assert future.done() is True
        assert future.cancelled() is True
        assert future.is_stopped() is True
        assert done_callbacks == []
        assert future._func is not None

        future._finish_pool_execution()
        assert future._cleanup_done is True
        assert future._cleanup_in_progress is False
        assert future._cleanup_scheduled is True
        _assert_payload_cleared(future)

        # 重复收尾不得重复释放或抛异常。
        future._finish_pool_execution()
        assert future._cleanup_done is True
        assert future._cleanup_scheduled is True
        with pytest.raises(CancelledError):
            future.result(0)

    gc.collect()
    assert payload_ref() is None


def test_pool_force_stop_claimed_before_start_releases_payload():
    """shutdown(force_stop=True) 对已 claim 未开始任务也调度清理且不执行任务。"""
    payload = _Payload()
    payload_ref = weakref.ref(payload)
    ran = threading.Event()

    def task(data):
        ran.set()
        return len(data.data)

    with patch(_NO_QT, return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)
        try:
            future = QThreadWithReturn(task, payload)
            del payload
            future._configure_for_pool_execution(False)
            with pool._pool_lock:
                assert pool._claim_future_locked(future) is True

            pool.shutdown(wait=False, force_stop=True)

            assert ran.is_set() is False
            assert future.done() is True
            assert future.cancelled() is True
            assert future.is_stopped() is True
            assert future._cleanup_done is True
            assert future._cleanup_in_progress is False
            assert future._cleanup_scheduled is True
            _assert_payload_cleared(future)
            assert future not in pool._active_futures
            assert future not in pool._ready_tasks
            with pytest.raises(CancelledError):
                future.result(0)
        finally:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                pool.shutdown(wait=True)

    gc.collect()
    assert payload_ref() is None


def test_pool_force_stop_active_still_cleans_after_callable_returns():
    """运行中池任务强停后仍等可调用返回再清理，且不提前清空运行参数。"""
    started = threading.Event()
    release = threading.Event()
    payload = _Payload()
    payload_ref = weakref.ref(payload)
    calls = []

    def task(data):
        calls.append(1)
        started.set()
        assert release.wait(5.0)
        return len(data.data)

    with patch(_NO_QT, return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)
        try:
            future = pool.submit(task, payload)
            del payload
            assert started.wait(5.0)

            assert future.cancel(force_stop=True) is True
            assert future.done() is True
            assert future.cancelled() is True
            # 强停立即发布取消终态，但可调用仍在运行：不得提前清理。
            assert future.is_stopped() is False
            assert future._func is not None
            assert future._cleanup_done is False

            release.set()
            assert _pump_until(
                lambda: future._cleanup_done
                and future._thread_really_finished,
                timeout_ms=3000,
            )
            assert future.is_stopped() is True
            assert future._cleanup_in_progress is False
            assert future._cleanup_scheduled is True
            assert calls == [1]
            _assert_payload_cleared(future)
            assert future._python_thread is None
            gc.collect()
            assert payload_ref() is None
            with pytest.raises(CancelledError):
                future.result(0)
        finally:
            release.set()
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                pool.shutdown(wait=True)
