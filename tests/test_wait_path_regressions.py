"""Todo 6 等待路径与派发初始化回归测试。

覆盖：
- 非主线程/无 Qt 的池任务 wait() 直接等待完成事件，传入完整剩余超时；
- Qt 主线程池任务 wait() 仍分片等待并处理事件；
- Qt 模式 submit() 只初始化一次主线程派发器；
- 未启动 Future 的 wait() 保持返回 True 的兼容语义。
"""

import threading
import time
from unittest.mock import patch

import pytest
from PySide6.QtCore import QTimer

from qthreadwithreturn import QThreadPoolExecutor, QThreadWithReturn
import qthreadwithreturn.qthread_pool_executor as pool_module
import qthreadwithreturn.qthread_with_return as thread_module


class _RecordingEvent:
    """记录 wait(timeout) 参数并按传入超时真实等待的假完成事件。"""

    def __init__(self) -> None:
        self.calls: list[float | None] = []

    def wait(self, timeout: float | None = None) -> bool:
        """记录超时参数，按传入值有限等待后返回 False（模拟任务未完成）。"""
        self.calls.append(timeout)
        if timeout is not None and timeout > 0:
            time.sleep(min(timeout, 0.5))
        return False

    def set(self) -> None:
        """占位：测试中任务保持未完成，事件不会被置位。"""


def test_pool_wait_non_main_thread_uses_blocking_event_wait():
    """非主线程 wait() 应一次传入完整超时，而不是 5ms 轮询切片。"""
    gate = threading.Event()
    started = threading.Event()

    def blocked_task():
        started.set()
        gate.wait(5)
        return "done"

    pool = QThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(blocked_task)
        assert started.wait(2)

        fake_event = _RecordingEvent()
        future._ensure_completion_event = lambda: fake_event

        wait_result: list[bool] = []
        waiter = threading.Thread(
            target=lambda: wait_result.append(future.wait(250)),
            name="wait-non-main-thread",
        )
        waiter.start()
        waiter.join(5)

        assert not waiter.is_alive()
        assert wait_result == [False]
        assert len(fake_event.calls) == 1
        assert fake_event.calls[0] is not None
        assert fake_event.calls[0] == pytest.approx(0.25, abs=1e-6)
    finally:
        gate.set()
        pool.shutdown(wait=True)


def test_pool_wait_main_thread_still_processes_events(qapp_session):
    """Qt 主线程 wait() 必须继续分片处理事件，使事件循环回调能推进任务。"""
    release = threading.Event()
    started = threading.Event()

    def blocked_task():
        started.set()
        release.wait(2)
        return "ok"

    pool = QThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(blocked_task)
        assert started.wait(1)

        # 只有主线程在 wait() 期间持续调用 processEvents()，该定时器才会触发。
        QTimer.singleShot(0, release.set)

        assert future.wait(2000) is True
        assert future.result(1000) == "ok"
        assert release.is_set() is True
    finally:
        release.set()
        pool.shutdown(wait=True)


def test_submit_initializes_dispatcher_once(qapp_session):
    """Qt 模式 submit() 两条路径合计只应初始化一次主线程派发器。"""
    calls: list[str] = []
    original_thread_dispatcher = thread_module._ensure_main_dispatcher
    original_pool_dispatcher = getattr(
        pool_module, "_ensure_main_dispatcher", None
    )

    def counting_thread_dispatcher():
        calls.append("thread")
        return original_thread_dispatcher()

    def counting_pool_dispatcher():
        calls.append("pool")
        if original_pool_dispatcher is not None:
            return original_pool_dispatcher()
        return None

    pool = QThreadPoolExecutor(max_workers=1)
    try:
        with (
            patch.object(
                thread_module,
                "_ensure_main_dispatcher",
                side_effect=counting_thread_dispatcher,
            ),
            patch.object(
                pool_module,
                "_ensure_main_dispatcher",
                side_effect=counting_pool_dispatcher,
                create=True,
            ),
        ):
            future = pool.submit(lambda: 1)
            assert len(calls) == 1
            assert future.result(2000) == 1
    finally:
        pool.shutdown(wait=True)


def test_wait_unstarted_future_returns_true_compatibility():
    """未启动 Future 的 wait() 保持立即返回 True 的兼容语义。"""
    future = QThreadWithReturn(lambda: 1)

    assert future.done() is False
    assert future.wait() is True
    assert future.wait(0) is True
    assert future.done() is False
