"""资源生命周期回归测试：验证 worker、任务引用与大参数在终态后被释放。"""

import contextlib
import gc
import threading
import time
import weakref
from unittest.mock import patch

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QThread
from PySide6.QtWidgets import QApplication

import qthreadwithreturn.qthread_with_return as thread_module
from qthreadwithreturn import QThreadPoolExecutor, QThreadWithReturn


class _Payload:
    """持有较大缓冲区的任务负载，用于弱引用存活检测。"""

    def __init__(self, size: int = 256 * 1024) -> None:
        self.data = bytearray(size)


def _consume_payload(payload: _Payload) -> int:
    """读取负载大小并返回，保持闭包对负载的持有直到任务结束。"""
    return len(payload.data)


def _pump_until(predicate, timeout_ms: float = 3000.0) -> bool:
    """在有限时间内泵 Qt 事件与延迟删除事件，直到条件成立。"""
    app = QApplication.instance()
    deadline = time.monotonic() + timeout_ms / 1000.0
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
            QCoreApplication.sendPostedEvents(
                None, QEvent.Type.DeferredDelete
            )
            app.processEvents()
        gc.collect()
        if predicate():
            return True
        time.sleep(0.005)
    if app is not None:
        app.processEvents()
    gc.collect()
    return bool(predicate())


def test_qt_worker_and_payload_released_after_completion():
    """Qt 模式任务完成后 worker 与负载均被释放，且任务引用被清空。"""
    payload = _Payload()
    payload_ref = weakref.ref(payload)

    future = QThreadWithReturn(_consume_payload, payload)
    del payload
    future.start()
    worker = future._worker
    assert worker is not None
    worker_ref = weakref.ref(worker)

    assert future.result(timeout_ms=2000) == 256 * 1024
    assert _pump_until(lambda: future._cleanup_done)

    # 即使 worker QObject 尚未销毁（或删除被抑制），其任务引用也必须清空。
    assert worker._func is None
    assert worker._args == ()
    assert worker._kwargs == {}
    assert worker._initializer is None
    assert worker._initargs == ()

    del worker
    assert _pump_until(
        lambda: worker_ref() is None and payload_ref() is None
    )
    assert future._worker is None
    assert future._thread is None
    assert future._func is None
    assert future._args == ()
    assert future._kwargs == {}
    assert future._initializer is None
    assert future._initargs == ()
    assert worker_ref() is None
    assert payload_ref() is None


def test_standalone_future_clears_task_references_after_cleanup():
    """标准后端任务结束后清空父对象的函数、参数与初始化器引用。"""
    initializer_calls = []
    future = QThreadWithReturn(
        lambda value, *, scale: value * scale,
        21,
        scale=2,
        initializer=lambda token: initializer_calls.append(token),
        initargs=("init",),
        thread_name="resource-test",
    )
    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        future.start()
        assert future.wait(2000) is True
        assert future.result(timeout_ms=0) == 42
        assert _pump_until(lambda: future._cleanup_done)

    assert initializer_calls == ["init"]
    assert future._func is None
    assert future._args == ()
    assert future._kwargs == {}
    assert future._initializer is None
    assert future._initargs == ()
    assert future._worker is None
    assert future._thread is None


def test_non_qt_worker_and_payload_released():
    """标准后端任务完成后 worker 与负载弱引用都被回收。"""
    payload = _Payload(128 * 1024)
    payload_ref = weakref.ref(payload)
    started = threading.Event()
    release = threading.Event()

    def blocking_task(data: _Payload) -> int:
        started.set()
        assert release.wait(2)
        return len(data.data)

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        future = QThreadWithReturn(blocking_task, payload)
        del payload
        future.start()
        assert started.wait(1)
        worker = future._worker
        assert worker is not None
        worker_ref = weakref.ref(worker)
        del worker
        release.set()

        assert future.result(timeout_ms=2000) == 128 * 1024
        assert _pump_until(
            lambda: future._cleanup_done
            and worker_ref() is None
            and payload_ref() is None
        )

    assert future._worker is None
    assert future._thread is None
    assert future._python_thread is None
    assert future._func is None
    assert future._args == ()
    assert future._kwargs == {}
    assert worker_ref() is None
    assert payload_ref() is None


def test_pool_managed_task_releases_payload_after_cleanup():
    """线程池托管任务在清理后释放负载与任务引用。"""
    payload = _Payload()
    payload_ref = weakref.ref(payload)
    pool = QThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(_consume_payload, payload)
        del payload
        assert future.result(timeout_ms=2000) == 256 * 1024
        assert _pump_until(
            lambda: future._cleanup_done and payload_ref() is None
        )
        assert future._func is None
        assert future._args == ()
        assert future._kwargs == {}
        assert future._worker is None
        assert future._thread is None
    finally:
        pool.shutdown(wait=True)
    assert payload_ref() is None


def test_repeated_qt_tasks_do_not_accumulate_workers_or_payloads():
    """连续 Qt 任务不会累积存活的 worker 与负载对象。"""
    worker_refs = []
    payload_refs = []
    for index in range(20):
        payload = _Payload(64 * 1024)
        payload_refs.append(weakref.ref(payload))
        future = QThreadWithReturn(_consume_payload, payload)
        del payload
        future.start()
        worker = future._worker
        assert worker is not None, f"第 {index} 个任务未创建 worker"
        worker_refs.append(weakref.ref(worker))
        del worker
        assert future.result(timeout_ms=2000) == 64 * 1024
        assert _pump_until(lambda: future._cleanup_done)
        del future

    assert _pump_until(
        lambda: all(ref() is None for ref in worker_refs)
        and all(ref() is None for ref in payload_refs)
    )
    alive_workers = sum(1 for ref in worker_refs if ref() is not None)
    alive_payloads = sum(1 for ref in payload_refs if ref() is not None)
    assert alive_workers == 0, f"仍存活 worker 数量: {alive_workers}"
    assert alive_payloads == 0, f"仍存活负载数量: {alive_payloads}"


def test_cleanup_failure_is_retried(monkeypatch):
    """清理过程抛出异常时会重排重试，并在重试中补齐 worker 断开与删除步骤。"""
    original_worker = QThreadWithReturn._Worker
    workers = []
    worker_refs = []

    def tracking_worker(*args, **kwargs):
        worker = original_worker(*args, **kwargs)
        workers.append(worker)
        worker_refs.append(weakref.ref(worker))
        return worker

    monkeypatch.setattr(
        QThreadWithReturn, "_Worker", staticmethod(tracking_worker)
    )
    future = QThreadWithReturn(lambda: "ok")
    original_timer_cleanup = future._cleanup_timeout_timer
    injected = []

    def flaky_timer_cleanup() -> None:
        # 仅在真正进入 _cleanup_resources 且快照完成后注入一次故障。
        if future._cleanup_in_progress and not injected:
            injected.append(1)
            raise RuntimeError("injected cleanup failure")
        original_timer_cleanup()

    monkeypatch.setattr(future, "_cleanup_timeout_timer", flaky_timer_cleanup)

    future.start()
    thread = future._thread
    worker = workers[0]
    assert thread is not None
    thread_delete_calls = []
    original_thread_delete = thread.deleteLater

    def tracked_thread_delete_later() -> None:
        thread_delete_calls.append(1)
        with contextlib.suppress(RuntimeError):
            original_thread_delete()

    thread.deleteLater = tracked_thread_delete_later
    sentinel_callback = lambda: None
    worker._parent_result_callback = sentinel_callback

    assert future.result(timeout_ms=2000) == "ok"
    assert _pump_until(lambda: future._cleanup_done, timeout_ms=3000)

    assert injected == [1]
    assert future._cleanup_done is True
    assert future._cleanup_in_progress is False
    assert future._cleanup_retry_count >= 1
    assert future._func is None
    assert future._args == ()
    assert future._kwargs == {}
    assert future._worker is None
    assert future._thread is None
    assert future._signals_connected is False
    # 首轮失败发生在父回调清理与延迟删除之前；重试必须补齐这些步骤。
    assert worker._parent_result_callback is None
    assert worker._parent_error_callback is None
    assert worker._func is None
    assert worker._args == ()
    assert worker._kwargs == {}
    assert thread_delete_calls == [1]
    # 释放测试持有的强引用后，worker Python/C++ 包装对象可被回收。
    workers.clear()
    del worker
    assert _pump_until(lambda: worker_refs[0]() is None)


def test_non_qthread_proxy_thread_preserves_delete_later_contract():
    """非 QThread 替身对象的线程保持既有 deleteLater 契约（回归 B1）。"""

    class _FakeQtObject:
        def __init__(self) -> None:
            self.deleted = 0

        def deleteLater(self) -> None:
            self.deleted += 1

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=object()):
        future = QThreadWithReturn(lambda: 1)
        future._use_qt_mode = True
        worker = _FakeQtObject()
        thread = _FakeQtObject()
        future._worker = worker
        future._thread = thread
        future._perform_delayed_cleanup()

    assert worker.deleted == 1
    assert thread.deleted == 1
    assert future._worker is None
    assert future._thread is None


def test_fail_start_releases_worker(monkeypatch):
    """启动失败（线程未启动或 worker 构造失败）时清空引用且不残留 worker。"""
    original_worker = QThreadWithReturn._Worker
    worker_refs = []

    def tracking_worker(*args, **kwargs):
        worker = original_worker(*args, **kwargs)
        worker_refs.append(weakref.ref(worker))
        return worker

    class _FailingThread(QThread):
        def start(self) -> None:
            raise RuntimeError("injected thread start failure")

    monkeypatch.setattr(
        QThreadWithReturn, "_Worker", staticmethod(tracking_worker)
    )
    monkeypatch.setattr(thread_module, "QThread", _FailingThread)

    payload = _Payload(128 * 1024)
    payload_ref = weakref.ref(payload)
    future = QThreadWithReturn(_consume_payload, payload)
    del payload

    with pytest.raises(RuntimeError, match="injected thread start failure"):
        future.start()

    assert len(worker_refs) == 1
    assert _pump_until(
        lambda: future._cleanup_done
        and future._worker is None
        and future._thread is None
        and worker_refs[0]() is None
        and payload_ref() is None
    )
    assert future._cleanup_done is True
    assert future._worker is None
    assert future._thread is None
    assert future._func is None
    assert future._args == ()
    assert future._kwargs == {}
    assert worker_refs[0]() is None
    assert payload_ref() is None

    # 第二种失败路径：worker 构造阶段直接失败，父对象引用仍需清空。
    def failing_worker_factory(*args, **kwargs):
        # 不把注入参数留在异常栈帧里，避免测试本身延长负载存活。
        args = ()
        kwargs = {}
        raise RuntimeError("injected worker construction failure")

    monkeypatch.setattr(
        QThreadWithReturn, "_Worker", staticmethod(failing_worker_factory)
    )
    payload2 = _Payload(64 * 1024)
    payload2_ref = weakref.ref(payload2)
    failed = QThreadWithReturn(_consume_payload, payload2)
    del payload2
    with pytest.raises(RuntimeError, match="injected worker construction failure"):
        failed.start()
    assert _pump_until(lambda: failed._cleanup_done and payload2_ref() is None)
    assert failed._func is None
    assert failed._args == ()
    assert failed._kwargs == {}
    assert failed._worker is None
    assert payload2_ref() is None


def test_cancel_force_stop_with_cooperative_task_releases_worker():
    """强停路径配合协作式任务退出后释放 worker 与负载。"""
    started = threading.Event()
    payload = _Payload(128 * 1024)
    payload_ref = weakref.ref(payload)

    def cooperative_task(data: _Payload) -> int:
        started.set()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if QThread.currentThread().isInterruptionRequested():
                return len(data.data)
            time.sleep(0.001)
        return -1

    future = QThreadWithReturn(cooperative_task, payload)
    del payload
    future.start()
    worker = future._worker
    assert worker is not None
    worker_ref = weakref.ref(worker)
    del worker

    assert started.wait(1)
    assert future.cancel(force_stop=True) is True
    assert future.cancelled() is True
    assert future.wait(2000) is True
    assert _pump_until(
        lambda: future._cleanup_done
        and future._worker is None
        and worker_ref() is None
        and payload_ref() is None
    )
    assert future._thread is None
    assert future._func is None
    assert future._args == ()
    assert future._kwargs == {}
    assert worker_ref() is None
    assert payload_ref() is None


def test_timeout_cleanup_releases_worker():
    """标准后端协作式超时后发布 TimeoutError 并释放 worker 与负载。"""
    started = threading.Event()
    payload = _Payload(128 * 1024)
    payload_ref = weakref.ref(payload)
    failures = []
    holder = {}

    def cooperative_task(data: _Payload) -> int:
        started.set()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            task = holder.get("future")
            if task is not None and task._cancel_requested:
                return len(data.data)
            time.sleep(0.001)
        return -1

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        future = QThreadWithReturn(cooperative_task, payload)
        holder["future"] = future
        del payload
        future.add_failure_callback(lambda exc: failures.append(exc))
        future.start(timeout_ms=30)
        worker = future._worker
        assert worker is not None
        worker_ref = weakref.ref(worker)
        del worker

        assert started.wait(1)
        assert future.wait(2000) is True
        with pytest.raises(TimeoutError):
            future.result(timeout_ms=0)
        assert _pump_until(
            lambda: future._cleanup_done
            and future._worker is None
            and worker_ref() is None
            and payload_ref() is None
        )

    assert len(failures) == 1
    assert isinstance(failures[0], TimeoutError)
    assert future._thread is None
    assert future._python_thread is None
    assert future._func is None
    assert future._args == ()
    assert future._kwargs == {}
    assert worker_ref() is None
    assert payload_ref() is None
