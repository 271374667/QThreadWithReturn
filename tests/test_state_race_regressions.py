"""状态竞争回归测试：取消/启动、池 claim、超时/结果与关闭交错。"""

import inspect
import sys
import threading
import time
from unittest.mock import patch

import pytest
from PySide6.QtCore import Qt

from qthreadwithreturn import QThreadPoolExecutor, QThreadWithReturn
from qthreadwithreturn.qthread_with_return import CancelledError, TimeoutError


class _CancelLockProbe:
    """包装 ``_cancel_lock``，在取消线程首次释放锁后挂起以强制交错。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.cancel_thread: threading.Thread | None = None
        self.cancel_exited = threading.Event()
        self.allow_continue = threading.Event()
        self._fired = False

    def __enter__(self) -> "_CancelLockProbe":
        self._lock.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._lock.release()
        if (
            not self._fired
            and self.cancel_thread is not None
            and threading.current_thread() is self.cancel_thread
        ):
            self._fired = True
            self.cancel_exited.set()
            if not self.allow_continue.wait(5):
                raise AssertionError("等待取消线程继续执行超时")
        return False

    def locked(self) -> bool:
        """返回底层锁是否被持有。"""
        return self._lock.locked()


def _find_method_line(method, stripped_line: str) -> int:
    """在方法源码中定位指定文本所在行号，避免依赖易漂移的硬编码行号。"""
    lines, start = inspect.getsourcelines(method)
    for offset, text in enumerate(lines):
        if text.strip() == stripped_line:
            return start + offset
    raise AssertionError(
        f"未在 {method.__qualname__} 中找到目标行: {stripped_line}"
    )


def _assert_single_terminal(future, notifications: list[int]) -> None:
    """断言 Future 的终态与完成通知只发布一次。"""
    assert future.done() is True
    assert future._terminal_dispatched is True
    assert future._completion_notified is True
    assert notifications == [1]


def test_cancel_before_start_interleaving_is_not_lost():
    """取消先取得锁后，start() 插入锁窗口不得把取消静默清除或让任务运行。"""
    task_ran = threading.Event()
    start_paused = threading.Event()
    allow_start_continue = threading.Event()
    original_worker = QThreadWithReturn._Worker
    probe = _CancelLockProbe()
    cancel_result: dict[str, object] = {}
    start_error: dict[str, BaseException | None] = {"error": None}

    def delayed_worker(*args, **kwargs):
        if threading.current_thread() is start_thread:
            start_paused.set()
            if not allow_start_continue.wait(5):
                raise AssertionError("等待 start 线程继续执行超时")
        return original_worker(*args, **kwargs)

    with (
        patch("PySide6.QtWidgets.QApplication.instance", return_value=None),
        patch.object(QThreadWithReturn, "_Worker", side_effect=delayed_worker),
    ):
        future = QThreadWithReturn(task_ran.set)
        future._cancel_lock = probe  # type: ignore[assignment]

        cancel_thread = threading.Thread(target=lambda: cancel_result.setdefault(
            "value", future.cancel()
        ))
        probe.cancel_thread = cancel_thread

        def run_start() -> None:
            try:
                future.start()
            except RuntimeError as exc:
                start_error["error"] = exc
                start_paused.set()

        start_thread = threading.Thread(target=run_start)

        cancel_thread.start()
        assert probe.cancel_exited.wait(5)

        # 此时未修复实现已释放锁并设置取消标记，但尚未读取 _started；
        # 让 start() 进入并释放其状态重置，再放行取消线程继续。
        start_thread.start()
        assert start_paused.wait(5)
        probe.allow_continue.set()
        cancel_thread.join(5)
        allow_start_continue.set()
        start_thread.join(5)

        assert not cancel_thread.is_alive()
        assert not start_thread.is_alive()

        # 取消必须生效且任务不得执行；修复后 start 会因 one-shot 已取消抛错。
        assert cancel_result.get("value") is True
        assert task_ran.is_set() is False
        assert future.done() is True
        assert future.cancelled() is True
        assert future.wait(0) is True
        with pytest.raises(CancelledError):
            future.result(0)

        # 未修复实现 start 会成功运行任务，这里显式等待线程收尾避免泄漏。
        future.wait(2000)
        assert start_error["error"] is None or isinstance(
            start_error["error"], RuntimeError
        )


def test_pool_cancel_before_callable_start_prevents_task_execution():
    """池任务在检查取消与置位已开始之间被取消时，不得再调用任务函数。"""
    task_ran = threading.Event()
    paused = threading.Event()
    resume = threading.Event()
    lock_state: list[bool] = []

    def task():
        task_ran.set()
        return "ran"

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        future = QThreadWithReturn(task)
        future._configure_for_pool_execution(False)
        assert future._claim_for_pool_execution() is True

        target_line = _find_method_line(
            QThreadWithReturn._execute_pool_task,
            "self._pool_callable_started = True",
        )
        fired = [False]

        def trace_func(frame, event, arg):
            if (
                event == "line"
                and frame.f_code.co_name == "_execute_pool_task"
                and frame.f_lineno == target_line
                and frame.f_locals.get("self") is future
                and not fired[0]
            ):
                fired[0] = True
                # 修复后该赋值位于 _cancel_lock 临界区内，取消线程无法插入。
                lock_state.append(future._cancel_lock.locked())
                paused.set()
                if not resume.wait(5):
                    raise AssertionError("等待 worker 线程继续执行超时")
            return trace_func

        def run_worker() -> None:
            sys.settrace(trace_func)
            try:
                future._execute_pool_task()
            finally:
                sys.settrace(None)

        worker = threading.Thread(target=run_worker, name="pool-claim-worker")
        worker.start()
        assert paused.wait(5)

        if lock_state and lock_state[0]:
            # 原子临界区：worker 已先取得开始权，取消应返回 False 且任务已完成。
            resume.set()
            worker.join(5)
            assert not worker.is_alive()
            assert future._cancel_pool_claimed_before_start() is False
            assert task_ran.is_set() is True
        else:
            # 未加锁实现：取消在检查与置位之间插入；取消成功后任务仍不得执行。
            assert future._cancel_pool_claimed_before_start() is True
            resume.set()
            worker.join(5)
            assert not worker.is_alive()
            assert task_ran.is_set() is False
            assert future.cancelled() is True

        future._finish_pool_execution()
        assert future.done() is True


def test_timeout_declared_before_result_store_wins():
    """已声明超时后存储结果必须发布 TimeoutError，且不触发 done/result 信号。"""
    done = []
    failures = []
    ready = []

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        future = QThreadWithReturn(lambda: "ignored")
        future._started = True
        future.result_ready_signal.connect(
            lambda result: ready.append(result),
            Qt.ConnectionType.DirectConnection,
        )
        future.add_done_callback(lambda result: done.append(result))
        future.add_failure_callback(lambda exc: failures.append(exc))

        future._on_timeout()
        assert future._terminal_exception_on_stop is not None

        # 强制结果在 pending timeout 之后提交。
        stored = future._store_result_state("late")
        assert stored is True
        assert future.done() is True
        assert future.cancelled() is False
        assert isinstance(future.exception(0), TimeoutError)
        with pytest.raises(TimeoutError):
            future.result(0)

        # 随后的终态派发应发布超时异常而不是成功结果。
        future._dispatch_terminal()
        assert done == []
        assert ready == []
        assert len(failures) == 1
        assert isinstance(failures[0], TimeoutError)


def test_completed_result_not_overwritten_by_late_timeout():
    """结果终态先完成时，迟到超时不得留下超时/取消标记或覆盖结果。"""
    done = []
    ready = []
    paused = threading.Event()
    resume = threading.Event()
    lock_state: list[bool] = []
    fired = [False]

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        future = QThreadWithReturn(lambda: "ignored")
        future._started = True
        future.result_ready_signal.connect(
            lambda result: ready.append(result),
            Qt.ConnectionType.DirectConnection,
        )
        future.add_done_callback(lambda result: done.append(result))

        target_line = _find_method_line(
            QThreadWithReturn._store_result_state,
            "self._is_finished = True",
        )

        def trace_func(frame, event, arg):
            if (
                event == "line"
                and frame.f_code.co_name == "_store_result_state"
                and frame.f_lineno == target_line
                and frame.f_locals.get("self") is future
                and not fired[0]
            ):
                fired[0] = True
                lock_state.append(future._cancel_lock.locked())
                paused.set()
                if not resume.wait(5):
                    raise AssertionError("等待结果存储线程继续执行超时")
            return trace_func

        def run_store() -> None:
            sys.settrace(trace_func)
            try:
                future._store_result_state("ok")
            finally:
                sys.settrace(None)

        worker = threading.Thread(target=run_store, name="result-store-worker")
        worker.start()
        assert paused.wait(5)

        if lock_state and lock_state[0]:
            # 修复后结果存储持有 _cancel_lock，超时只能排在结果终态之后。
            resume.set()
            worker.join(5)
            assert not worker.is_alive()
            future._on_timeout()
        else:
            # 未修复实现允许超时在结果写入中途声明并留下陈旧标记。
            future._on_timeout()
            resume.set()
            worker.join(5)
            assert not worker.is_alive()

        future._dispatch_terminal()
        future._on_timeout()

        assert future.done() is True
        assert future.result(0) == "ok"
        assert future.exception() is None
        assert future.cancelled() is False
        assert future._terminal_exception_on_stop is None
        assert future._cancel_requested is False
        assert done == ["ok"]
        assert ready == ["ok"]


def test_shutdown_cancel_futures_concurrent_submit_publishes_single_terminal():
    """shutdown(cancel_futures=True) 与 submit 并发时无挂起、未启动任务不执行。"""
    blocker_started = threading.Event()
    release_blocker = threading.Event()
    barrier = threading.Barrier(2)
    accepted: list[tuple[int, QThreadWithReturn]] = []
    accepted_lock = threading.Lock()
    ran: list[int] = []
    ran_lock = threading.Lock()

    def blocker():
        blocker_started.set()
        assert release_blocker.wait(5)
        return "blocker"

    def make_task(index: int):
        def task():
            with ran_lock:
                ran.append(index)
            return index

        return task

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)
        active = pool.submit(blocker)
        assert blocker_started.wait(5)

        def submitter() -> None:
            barrier.wait(5)
            for index in range(20):
                try:
                    future = pool.submit(make_task(index))
                except RuntimeError:
                    continue
                with accepted_lock:
                    accepted.append((index, future))

        submit_thread = threading.Thread(target=submitter, name="concurrent-submit")
        submit_thread.start()
        barrier.wait(5)
        pool.shutdown(wait=False, cancel_futures=True)
        submit_thread.join(5)
        assert not submit_thread.is_alive()

        release_blocker.set()
        assert active.wait(2000) is True
        assert active.result(0) == "blocker"

        with accepted_lock:
            entries = list(accepted)

        for index, future in entries:
            notifications: list[int] = []
            future._add_internal_done_callback(
                lambda bucket=notifications: bucket.append(1)
            )
            assert future.wait(2000) is True
            _assert_single_terminal(future, notifications)
            if future.cancelled():
                assert index not in ran
                with pytest.raises(CancelledError):
                    future.result(0)
            else:
                assert future.result(0) == index
                assert index in ran

        for worker in list(pool._worker_threads):
            worker.join(2)
            assert not worker.is_alive()


def test_standard_backend_wait_waits_for_terminal_callbacks():
    """标准后端 wait() 必须等到 _dispatch_terminal 的用户回调执行完才返回。"""
    dispatch_entered = threading.Event()
    release_dispatch = threading.Event()
    waiter_started = threading.Event()
    waiter_done = threading.Event()
    received: list[tuple[BaseException, object]] = []
    reentrant: dict[str, object] = {}
    waiter_result: dict[str, object] = {}

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        future = QThreadWithReturn(lambda: 1 / 0)

        def on_failure(exc, extra):
            received.append((exc, extra))

        def on_failure_reentrant(exc):
            # 回调内部自等待不应自 join 或死锁。
            reentrant["wait"] = future.wait(1000)
            try:
                future.result(0)
            except ZeroDivisionError as err:
                reentrant["result_exc"] = err

        future.add_failure_callback(on_failure)
        future.add_failure_callback(on_failure_reentrant)

        original_dispatch = future._dispatch_terminal

        def gated_dispatch():
            dispatch_entered.set()
            if not release_dispatch.wait(5):
                raise AssertionError("等待放行终态派发超时")
            return original_dispatch()

        future._dispatch_terminal = gated_dispatch  # type: ignore[method-assign]
        future.start()

        # 进入终态派发时，逻辑完成标记已置位但回调尚未执行。
        assert dispatch_entered.wait(5)
        assert future._is_finished is True
        assert future._thread_really_finished is False
        assert received == []

        def wait_in_separate_thread() -> None:
            waiter_started.set()
            waiter_result["value"] = future.wait(5000)
            waiter_result["received_at_return"] = list(received)
            waiter_result["thread_really_finished"] = future._thread_really_finished
            waiter_done.set()

        waiter = threading.Thread(target=wait_in_separate_thread)
        waiter.start()
        assert waiter_started.wait(5)
        # 修复前顶部快速路径会让 wait() 在回调前立即返回；修复后必须阻塞等待线程结束。
        assert waiter_done.wait(0.2) is False
        assert received == []

        release_dispatch.set()
        assert waiter_done.wait(5)
        waiter.join(5)
        assert not waiter.is_alive()

        assert waiter_result["value"] is True
        received_at_return = waiter_result["received_at_return"]
        assert len(received_at_return) == 1
        assert isinstance(received_at_return[0][0], ZeroDivisionError)
        assert received_at_return[0][1] is None
        assert waiter_result["thread_really_finished"] is True
        assert reentrant["wait"] is True
        assert isinstance(reentrant["result_exc"], ZeroDivisionError)


def test_wait_unstarted_future_returns_true():
    """未启动的 Future 调用 wait() 保持返回 True 且不改变 done() 的兼容语义。"""
    future = QThreadWithReturn(lambda: 1)
    assert future.wait(0) is True
    assert future.done() is False


def test_shutdown_force_stop_during_start_publishes_single_terminal():
    """force_stop 与池任务启动交错时，终态只发布一次且未启动任务不执行。"""
    blocker_started = threading.Event()
    release_blocker = threading.Event()
    target_paused = threading.Event()
    resume_target = threading.Event()
    target_ran = threading.Event()
    target_done = threading.Event()
    lock_state: list[bool] = []
    fired = [False]

    def blocker():
        blocker_started.set()
        assert release_blocker.wait(5)
        return "blocker"

    def target():
        target_ran.set()
        target_done.set()
        return "target"

    target_line = _find_method_line(
        QThreadWithReturn._execute_pool_task,
        "self._pool_callable_started = True",
    )

    def trace_func(frame, event, arg):
        if (
            event == "line"
            and frame.f_code.co_name == "_execute_pool_task"
            and frame.f_lineno == target_line
            and not fired[0]
        ):
            future = frame.f_locals.get("self")
            if future is not None and future._func is target:
                fired[0] = True
                lock_state.append(future._cancel_lock.locked())
                target_paused.set()
                if not resume_target.wait(5):
                    raise AssertionError("等待目标 worker 继续执行超时")
        return trace_func

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        threading.settrace(trace_func)
        try:
            pool = QThreadPoolExecutor(max_workers=2)
            blocker_future = pool.submit(blocker)
            assert blocker_started.wait(5)
            target_future = pool.submit(target)
            assert target_paused.wait(5)
        finally:
            threading.settrace(None)

        notifications: list[int] = []
        target_future._add_internal_done_callback(
            lambda: notifications.append(1)
        )

        lock_held = bool(lock_state and lock_state[0])
        if lock_held:
            # 修复后 worker 持锁期间 force_stop 无法插入：先让任务启动，
            # 再关闭池并验证终态只发布一次。
            resume_target.set()
            assert target_future.wait(2000) is True
            pool.shutdown(wait=False, force_stop=True)
        else:
            # 未修复实现：force_stop 先发布取消终态，随后 worker 仍会执行任务。
            pool.shutdown(wait=False, force_stop=True)
            assert target_future.cancelled() is True
            resume_target.set()

        assert target_future.wait(2000) is True
        # 目标任务线程恢复后必然走到函数入口；若取消先发布，未修复实现仍会运行任务。
        assert target_done.wait(5) is True
        assert target_ran.is_set() is lock_held
        assert target_future._terminal_dispatched is True
        assert target_future._completion_notified is True
        assert notifications == [1]

        release_blocker.set()
        assert blocker_future.wait(2000) is True
        for worker in list(pool._worker_threads):
            worker.join(2)
            assert not worker.is_alive()
