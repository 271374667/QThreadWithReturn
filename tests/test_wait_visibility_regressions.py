"""Todo 2 wait 可见性回归测试。

覆盖：
- 池托管非 Qt 任务的 wait() 必须等待终态回调执行完成；
- 池任务回调与 worker 线程内部重入 wait()/result() 不自锁；
- 启动失败（_fail_start）的 wait() 必须等待错误回调完成；
- 池任务 wait() 的超时与 force_stop 语义保持兼容；
- Qt 主线程池 wait() 继续泵事件且回调恰好执行一次；
- wait(0) 立即状态检查与未启动 Future 返回 True 的兼容语义。
"""

import threading
import time
from unittest.mock import patch

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from qthreadwithreturn import QThreadPoolExecutor, QThreadWithReturn
from qthreadwithreturn.qthread_with_return import CancelledError


_NO_QT = "PySide6.QtWidgets.QApplication.instance"


def _pump_until(predicate, timeout_s: float = 3.0) -> bool:
    """在有限时间内泵 Qt 事件直到条件成立。"""
    app = QApplication.instance()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        if app is not None:
            app.processEvents()
    if app is not None:
        app.processEvents()
    return bool(predicate())


def test_pool_non_qt_wait_waits_for_terminal_callbacks():
    """池托管非 Qt 任务的 wait() 不得早于 done/failure 终态回调返回。"""
    for outcome in ("success", "failure"):
        dispatch_entered = threading.Event()
        release_dispatch = threading.Event()
        waiter_started = threading.Event()
        waiter_done = threading.Event()
        received: list[object] = []
        waiter_result: dict[str, object] = {}
        gate = threading.Event()

        def task():
            gate.wait(2)
            if outcome == "failure":
                raise ValueError("pool task failure")
            return 42

        with patch(_NO_QT, return_value=None):
            pool = QThreadPoolExecutor(max_workers=1)
            try:
                future = pool.submit(task)
                if outcome == "success":
                    def callback(value, *, _gate=dispatch_entered, _release=release_dispatch, _received=received):
                        _gate.set()
                        assert _release.wait(5)
                        _received.append(value)
                else:
                    def callback(exc, *, _gate=dispatch_entered, _release=release_dispatch, _received=received):
                        _gate.set()
                        assert _release.wait(5)
                        _received.append(exc)

                if outcome == "success":
                    future.add_done_callback(callback)
                else:
                    future.add_failure_callback(callback)

                gate.set()
                assert dispatch_entered.wait(5)
                assert future._is_finished is True
                assert future._thread_really_finished is False
                assert received == []

                def wait_in_other_thread() -> None:
                    waiter_started.set()
                    waiter_result["value"] = future.wait(5000)
                    waiter_result["received_at_return"] = list(received)
                    waiter_result["dispatch_complete"] = (
                        future._is_terminal_dispatch_complete()
                    )
                    waiter_done.set()

                waiter = threading.Thread(target=wait_in_other_thread)
                waiter.start()
                assert waiter_started.wait(5)
                try:
                    assert waiter_done.wait(0.2) is False
                    assert received == []
                finally:
                    release_dispatch.set()

                assert waiter_done.wait(5)
                waiter.join(5)
                assert not waiter.is_alive()
                assert waiter_result["value"] is True
                received_at_return = waiter_result["received_at_return"]
                assert len(received_at_return) == 1
                assert waiter_result["dispatch_complete"] is True
                if outcome == "success":
                    assert received_at_return == [42]
                    assert future.result(1000) == 42
                else:
                    assert isinstance(received_at_return[0], ValueError)
                    assert str(received_at_return[0]) == "pool task failure"
                    with pytest.raises(ValueError, match="pool task failure"):
                        future.result(1000)
            finally:
                gate.set()
                release_dispatch.set()
                pool.shutdown(wait=True)


def test_pool_wait_inside_callback_does_not_deadlock():
    """池任务回调/worker 内部调用 wait()/result() 必须立即返回且不自锁。"""
    ready = threading.Event()
    task_started = threading.Event()
    holder: dict[str, QThreadWithReturn] = {}
    callback_state: dict[str, object] = {}

    def task():
        task_started.set()
        assert ready.wait(5)
        started = time.monotonic()
        holder["future"].wait(2000)
        worker_elapsed = time.monotonic() - started
        return ("worker_wait_elapsed", worker_elapsed)

    with patch(_NO_QT, return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)
        try:
            future = pool.submit(task)
            holder["future"] = future

            def on_done(result):
                callback_state["wait_1000"] = future.wait(1000)
                callback_state["wait_0"] = future.wait(0)
                callback_state["result_1000"] = future.result(1000)
                callback_state["result_0"] = future.result(0)
                callback_state["done"] = future.done()

            future.add_done_callback(on_done)
            assert task_started.wait(5)
            ready.set()
            assert future.wait(5000) is True
        finally:
            ready.set()
            pool.shutdown(wait=True)

    assert callback_state["wait_1000"] is True
    assert callback_state["wait_0"] is True
    assert callback_state["done"] is True
    assert callback_state["result_1000"][0] == "worker_wait_elapsed"
    assert callback_state["result_0"][0] == "worker_wait_elapsed"
    # worker 线程内部的 wait(2000) 不应真的等待完整超时。
    assert callback_state["result_0"][1] < 0.5


def test_fail_start_wait_waits_for_error_callbacks():
    """启动失败时其他线程的 wait() 不得早于错误回调完成返回。"""
    dispatch_entered = threading.Event()
    release_dispatch = threading.Event()
    waiter_started = threading.Event()
    waiter_done = threading.Event()
    received: list[BaseException] = []
    start_errors: list[BaseException] = []
    waiter_result: dict[str, object] = {}

    def failing_worker(*args, **kwargs):
        raise RuntimeError("injected start failure")

    with patch(_NO_QT, return_value=None):
        future = QThreadWithReturn(lambda: 1)

        def on_failure(exc):
            dispatch_entered.set()
            assert release_dispatch.wait(5)
            received.append(exc)

        future.add_failure_callback(on_failure)

        def run_start() -> None:
            try:
                future.start()
            except BaseException as exc:
                start_errors.append(exc)

        with patch.object(
            QThreadWithReturn, "_Worker", staticmethod(failing_worker)
        ):
            starter = threading.Thread(target=run_start)
            starter.start()
            assert dispatch_entered.wait(5)
            assert future._is_finished is True
            assert future._thread_really_finished is False
            assert received == []

            def wait_in_other_thread() -> None:
                waiter_started.set()
                waiter_result["value"] = future.wait(5000)
                waiter_result["received_at_return"] = list(received)
                waiter_done.set()

            waiter = threading.Thread(target=wait_in_other_thread)
            waiter.start()
            assert waiter_started.wait(5)
            try:
                assert waiter_done.wait(0.2) is False
                assert received == []
            finally:
                release_dispatch.set()

            assert waiter_done.wait(5)
            waiter.join(5)
            starter.join(5)
            assert not waiter.is_alive()
            assert not starter.is_alive()

    assert waiter_result["value"] is True
    assert len(waiter_result["received_at_return"]) == 1
    assert isinstance(waiter_result["received_at_return"][0], RuntimeError)
    assert len(start_errors) == 1
    assert isinstance(start_errors[0], RuntimeError)
    assert str(start_errors[0]) == "injected start failure"
    assert future.done() is True
    assert len(received) == 1
    assert isinstance(received[0], RuntimeError)
    with pytest.raises(RuntimeError, match="injected start failure"):
        future.result(0)


def test_pool_wait_timeout_and_force_stop_semantics_preserved():
    """池任务 wait() 的超时返回、force_stop 取消与结果语义保持不变。"""
    gate = threading.Event()
    started = threading.Event()

    def blocked_task():
        started.set()
        gate.wait(5)
        return "late"

    with patch(_NO_QT, return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)
        try:
            future = pool.submit(blocked_task)
            assert started.wait(5)

            assert future.wait(0) is False

            timeout_started = time.monotonic()
            assert future.wait(80) is False
            timeout_elapsed = time.monotonic() - timeout_started
            assert timeout_elapsed < 1.0
            assert future.done() is False

            assert future.wait(80, force_stop=True) is True
            assert future.done() is True
            assert future.cancelled() is True
            with pytest.raises(CancelledError):
                future.result(0)

            gate.set()
            assert future.wait(-5) is True
        finally:
            gate.set()
            pool.shutdown(wait=True)


def test_qt_pool_wait_main_thread_pumps_events_without_callback_loss():
    """Qt 主线程池 wait() 继续泵事件，且异步回调最终恰好执行一次。"""
    app = QApplication.instance()
    assert app is not None, "需要 QApplication（运行命令需设置 QT_QPA_PLATFORM=offscreen）"

    # 场景一：wait() 期间通过 processEvents() 推进定时器释放任务。
    release = threading.Event()
    started = threading.Event()
    first_calls: list[object] = []

    def blocked_task():
        started.set()
        release.wait(5)
        return "ok"

    pool = QThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(blocked_task)
        future.add_done_callback(lambda value: first_calls.append(value))
        assert started.wait(5)
        QTimer.singleShot(0, release.set)

        assert future.wait(2000) is True
        assert future.result(1000) == "ok"
        assert release.is_set() is True
        assert _pump_until(lambda: len(first_calls) >= 1)
        assert first_calls == ["ok"]

        # 额外泵事件确认回调不会重复执行（有限的防重复观察窗口）。
        end = time.monotonic() + 0.05
        while time.monotonic() < end:
            app.processEvents()
        assert first_calls == ["ok"]
    finally:
        release.set()
        pool.shutdown(wait=True)

    # 场景二：顶部 _is_finished 快速路径命中后，已排队回调仍只执行一次。
    task_started = threading.Event()
    task_release = threading.Event()
    dispatch_entered = threading.Event()
    dispatch_release = threading.Event()
    second_calls: list[object] = []

    def fast_task():
        task_started.set()
        task_release.wait(5)
        return "fast"

    pool2 = QThreadPoolExecutor(max_workers=1)
    try:
        future2 = pool2.submit(fast_task)
        assert task_started.wait(5)
        future2.add_done_callback(lambda value: second_calls.append(value))
        original_dispatch = future2._dispatch_terminal

        def gated_dispatch():
            dispatch_entered.set()
            assert dispatch_release.wait(5)
            return original_dispatch()

        future2._dispatch_terminal = gated_dispatch  # type: ignore[method-assign]
        task_release.set()
        assert dispatch_entered.wait(5)
        assert future2._is_finished is True
        assert future2._use_qt_mode is True
        assert second_calls == []

        wait_started = time.monotonic()
        try:
            assert future2.wait(2000) is True
            # Qt 异步递送契约：快速路径立即返回，不在此强制同步执行用户回调。
            assert time.monotonic() - wait_started < 0.5
            assert second_calls == []
        finally:
            dispatch_release.set()

        assert _pump_until(lambda: len(second_calls) >= 1)
        assert second_calls == ["fast"]
        end = time.monotonic() + 0.05
        while time.monotonic() < end:
            app.processEvents()
        assert second_calls == ["fast"]
    finally:
        task_release.set()
        dispatch_release.set()
        pool2.shutdown(wait=True)


def test_wait_zero_and_unstarted_compatibility_preserved():
    """未启动 wait() 返回 True 与 wait(0) 立即状态检查的兼容语义保持不变。"""
    untouched = QThreadWithReturn(lambda: 1)
    assert untouched.done() is False
    assert untouched.wait() is True
    assert untouched.wait(0) is True
    assert untouched.done() is False

    # 标准后端 wait(0) 保持立即检查。
    std_gate = threading.Event()
    std_started = threading.Event()

    def std_task():
        std_started.set()
        std_gate.wait(5)
        return "std"

    with patch(_NO_QT, return_value=None):
        std_future = QThreadWithReturn(std_task)
        std_future.start()
        try:
            assert std_started.wait(5)
            assert std_future.wait(0) is False
        finally:
            std_gate.set()
        assert std_future.wait(2000) is True
        assert std_future.wait(0) is True

    # 池任务 wait(0) 保持立即状态检查；阻塞 wait() 才覆盖终态回调。
    pool_gate = threading.Event()
    task_started = threading.Event()
    dispatch_entered = threading.Event()
    dispatch_release = threading.Event()
    waiter_done = threading.Event()
    waiter_result: dict[str, object] = {}

    def pool_task():
        task_started.set()
        pool_gate.wait(5)
        return "pool"

    with patch(_NO_QT, return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)
        try:
            future = pool.submit(pool_task)
            assert task_started.wait(5)
            assert future.wait(0) is False

            def gated_callback(value):
                dispatch_entered.set()
                assert dispatch_release.wait(5)

            future.add_done_callback(gated_callback)
            pool_gate.set()
            assert dispatch_entered.wait(5)
            assert future._is_finished is True
            # wait(0) 兼容行为：立即读取 _is_finished，不等待回调。
            assert future.wait(0) is True

            waiter = threading.Thread(
                target=lambda: (
                    waiter_result.update(value=future.wait(5000)),
                    waiter_done.set(),
                )
            )
            waiter.start()
            try:
                assert waiter_done.wait(0.2) is False
            finally:
                dispatch_release.set()
            assert waiter_done.wait(5)
            waiter.join(5)
            assert not waiter.is_alive()
            assert waiter_result["value"] is True
            assert future.wait(0) is True
        finally:
            pool_gate.set()
            dispatch_release.set()
            pool.shutdown(wait=True)


def test_wait_concurrent_with_start_before_qt_mode_publication():
    """start() 尚未发布 Qt 模式时并发 wait(-1) 不得永久挂起。"""
    app = QApplication.instance()
    assert app is not None, "需要 QApplication（运行命令需设置 QT_QPA_PLATFORM=offscreen）"

    real_instance = QApplication.instance
    start_entered = threading.Event()
    waiter_called = threading.Event()
    waiter_entered = threading.Event()
    waiter_done = threading.Event()
    waiter_result: dict[str, object] = {}
    waiter_thread_box: dict[str, threading.Thread] = {}

    def waiter_target() -> None:
        waiter_thread_box["thread"] = threading.current_thread()
        waiter_called.set()
        waiter_result["value"] = future.wait(-1)
        waiter_done.set()

    waiter = threading.Thread(target=waiter_target, daemon=True)

    def gated_instance():
        if waiter_thread_box.get("thread") is None and not start_entered.is_set():
            assert future._started is True
            assert future._use_qt_mode is False
            assert future._python_thread is None
            start_entered.set()
            # 等并发 wait(-1) 真正进入等待路径后再发布 Qt 后端模式。
            assert waiter_called.wait(5)
            waiter_entered.wait(2.0)
            assert future._use_qt_mode is False
            assert future._python_thread is None
        return real_instance()

    def launch_waiter() -> None:
        assert start_entered.wait(5)
        waiter.start()

    with patch(
        "PySide6.QtWidgets.QApplication.instance",
        side_effect=gated_instance,
    ):
        future = QThreadWithReturn(lambda: 42)
        original_ensure_completion = future._ensure_completion_event
        original_ensure_dispatch = getattr(
            future, "_ensure_terminal_dispatch_event", None
        )

        def tracking_completion():
            if (
                waiter_thread_box.get("thread")
                is threading.current_thread()
            ):
                waiter_entered.set()
            return original_ensure_completion()

        def tracking_dispatch():
            if (
                waiter_thread_box.get("thread")
                is threading.current_thread()
            ):
                waiter_entered.set()
            return original_ensure_dispatch()

        future._ensure_completion_event = tracking_completion  # type: ignore[method-assign]
        if original_ensure_dispatch is not None:
            future._ensure_terminal_dispatch_event = tracking_dispatch  # type: ignore[method-assign]

        launcher = threading.Thread(target=launch_waiter)
        try:
            launcher.start()
            future.start()
            launcher.join(5)
            assert _pump_until(lambda: waiter_done.is_set(), 3.0)
        finally:
            dispatch_factory = getattr(
                future, "_ensure_terminal_dispatch_event", None
            )
            if dispatch_factory is not None:
                dispatch_factory().set()
            waiter.join(5)
            launcher.join(5)

    assert not waiter.is_alive()
    assert not launcher.is_alive()
    assert waiter_result["value"] is True
    assert future.done() is True
    assert future._use_qt_mode is True
    assert _pump_until(lambda: future._thread_really_finished, 3.0)
    assert future.result(1000) == 42


def test_fail_start_thread_start_failure_wait_does_not_join_unstarted():
    """threading.Thread.start() 失败时并发 wait() 不得抛 join RuntimeError。"""
    dispatch_entered = threading.Event()
    release_dispatch = threading.Event()
    waiter_done = threading.Event()
    received: list[BaseException] = []
    start_errors: list[BaseException] = []
    waiter_result: dict[str, object] = {}
    original_thread_start = threading.Thread.start

    def failing_thread_start(thread: threading.Thread) -> None:
        if thread.name == "TARGET_START_FAIL":
            raise RuntimeError("injected thread start failure")
        original_thread_start(thread)

    with patch(_NO_QT, return_value=None):
        future = QThreadWithReturn(lambda: 1, thread_name="TARGET_START_FAIL")

        def on_failure(exc):
            dispatch_entered.set()
            assert release_dispatch.wait(5)
            received.append(exc)

        future.add_failure_callback(on_failure)

        def run_start() -> None:
            try:
                future.start()
            except BaseException as exc:
                start_errors.append(exc)

        def run_wait() -> None:
            try:
                waiter_result["value"] = future.wait(2000)
                waiter_result["error"] = None
            except BaseException as exc:
                waiter_result["error"] = exc
            waiter_done.set()

        with patch.object(threading.Thread, "start", failing_thread_start):
            starter = threading.Thread(target=run_start)
            waiter = threading.Thread(target=run_wait)
            starter.start()
            assert dispatch_entered.wait(5)
            assert future._is_finished is True
            assert future._python_thread is not None
            assert future._python_thread.ident is None

            waiter.start()
            try:
                assert waiter_done.wait(0.2) is False
            finally:
                release_dispatch.set()

            assert waiter_done.wait(5)
            waiter.join(5)
            starter.join(5)

    assert not waiter.is_alive()
    assert not starter.is_alive()
    assert waiter_result["error"] is None
    assert waiter_result["value"] is True
    assert len(start_errors) == 1
    assert isinstance(start_errors[0], RuntimeError)
    assert str(start_errors[0]) == "injected thread start failure"
    assert len(received) == 1
    assert isinstance(received[0], RuntimeError)
    with pytest.raises(RuntimeError, match="injected thread start failure"):
        future.result(0)


def test_wait_without_joinable_thread_finite_timeout_waits_for_dispatch():
    """无可 join 线程时有限 wait 超时不得在终态回调完成前返回 True。"""
    dispatch_entered = threading.Event()
    release_dispatch = threading.Event()
    received: list[BaseException] = []
    start_errors: list[BaseException] = []
    original_thread_start = threading.Thread.start

    def failing_thread_start(thread: threading.Thread) -> None:
        if thread.name == "WAIT_TIMEOUT_START_FAIL":
            raise RuntimeError("injected thread start failure")
        original_thread_start(thread)

    def run_start() -> None:
        try:
            future.start()
        except BaseException as exc:
            start_errors.append(exc)

    with patch(_NO_QT, return_value=None):
        future = QThreadWithReturn(lambda: 1, thread_name="WAIT_TIMEOUT_START_FAIL")

        def on_failure(exc):
            dispatch_entered.set()
            assert release_dispatch.wait(5)
            received.append(exc)

        future.add_failure_callback(on_failure)

        with patch.object(threading.Thread, "start", failing_thread_start):
            starter = threading.Thread(target=run_start)
            try:
                starter.start()
                assert dispatch_entered.wait(5)
                assert future._is_finished is True
                assert future._is_terminal_dispatch_complete() is False

                timeout_started = time.monotonic()
                assert future.wait(80) is False
                assert time.monotonic() - timeout_started < 1.0
                assert future._is_terminal_dispatch_complete() is False
                assert received == []
                release_dispatch.set()
                assert future.wait(3000) is True
                assert future._is_terminal_dispatch_complete() is True
                starter.join(5)
            finally:
                release_dispatch.set()
                starter.join(5)

    assert start_errors
    assert isinstance(start_errors[0], RuntimeError)
    assert len(received) == 1
    assert future.wait(-1) is True
    with pytest.raises(RuntimeError, match="injected thread start failure"):
        future.result(0)


def test_result_waits_for_terminal_dispatch_and_late_callback_runs_once():
    """非 Qt/non-main result() 必须等终态派发后返回，late callback 恰好执行一次。"""
    dispatch_entered = threading.Event()
    release_dispatch = threading.Event()
    result_done = threading.Event()
    received: list[BaseException] = []
    result_state: dict[str, object] = {}

    with patch(_NO_QT, return_value=None):
        future = QThreadWithReturn(lambda: 1 / 0)

        def blocking_failure(exc):
            dispatch_entered.set()
            assert release_dispatch.wait(5)
            received.append(exc)

        future.add_failure_callback(blocking_failure)
        future.start()
        assert dispatch_entered.wait(5)
        assert future._is_finished is True
        dispatch_done = getattr(
            future, "_is_terminal_dispatch_complete", lambda: False
        )
        assert dispatch_done() is False

        def run_result() -> None:
            try:
                future.result(5000)
                result_state["error"] = None
            except BaseException as exc:
                result_state["error"] = exc
            result_done.set()

        waiter = threading.Thread(target=run_result)
        waiter.start()
        try:
            assert result_done.wait(0.2) is False
        finally:
            release_dispatch.set()

        assert result_done.wait(5)
        waiter.join(5)
        assert not waiter.is_alive()
        assert isinstance(result_state["error"], ZeroDivisionError)
        assert len(received) == 1

        late_failures: list[BaseException] = []
        future.add_failure_callback(lambda exc: late_failures.append(exc))
        # 派发已完成，late callback 立即执行且只执行一次。
        assert len(late_failures) == 1
        assert isinstance(late_failures[0], ZeroDivisionError)
        assert isinstance(future.exception(0), ZeroDivisionError)
        assert future.wait(0) is True
