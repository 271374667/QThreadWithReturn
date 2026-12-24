"""线程池生命周期回归测试（局部池回收、自引用与 shutdown 语义）。

覆盖审计发现 F2：
- 未显式 shutdown 且无外部引用的局部线程池必须在工作完成后回收 worker 线程并允许池对象被 GC；
- 仍有活跃任务时池不得被提前回收；
- 非 Qt 模式下 done 回调中提交新任务必须保留自引用保护；
- 被外部引用的池保持持久 worker 复用；
- 反复创建/丢弃局部池不累积线程；
- shutdown(wait=True) 仍会等待工作排空并 join worker。
"""

import gc
import threading
import time
import warnings
import weakref
from contextlib import nullcontext
from unittest.mock import patch

import pytest
from PySide6.QtWidgets import QApplication

from qthreadwithreturn import QThreadPoolExecutor

_NO_QT = "PySide6.QtWidgets.QApplication.instance"


def _alive_workers(prefix):
    """统计名称以指定前缀开头的存活 worker 线程数。"""
    return sum(
        1
        for thread in threading.enumerate()
        if thread.is_alive() and thread.name.startswith(prefix)
    )


def _wait_until(predicate, timeout=5.0):
    """有界轮询等待条件成立，并在 Qt 应用存在时泵事件。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        app = QApplication.instance()
        if app is not None:
            app.processEvents()
        gc.collect()
        time.sleep(0.01)
    return predicate()


def _create_use_and_drop_pool(prefix):
    """在局部作用域内创建池、执行一次任务后丢弃池引用，返回弱引用与观测值。"""
    pool = QThreadPoolExecutor(max_workers=2, thread_name_prefix=prefix)
    pool_ref = weakref.ref(pool)
    future = pool.submit(lambda: 42)
    assert future.result(timeout_ms=5000) == 42
    assert _wait_until(
        lambda: pool._self_reference is None
        and not pool._active_futures
        and not pool._pending_tasks
        and not pool._ready_tasks
    ), "任务完成后池应释放自引用并排空队列"
    workers_while_referenced = _alive_workers(prefix)
    del future
    return pool_ref, workers_while_referenced


@pytest.mark.parametrize("qt_mode", [True, False], ids=["qt", "non-qt"])
def test_unreferenced_local_pool_releases_workers_and_is_collected(qt_mode):
    """未 shutdown 且无引用的局部池应回收 worker 并允许池对象被 GC。"""
    prefix = f"Task2Local{'Qt' if qt_mode else 'NoQt'}"
    context = nullcontext() if qt_mode else patch(_NO_QT, return_value=None)

    with context:
        pool_ref, workers_while_referenced = _create_use_and_drop_pool(prefix)
        assert workers_while_referenced >= 1, "被引用期间应存在持久 worker"

        released = _wait_until(
            lambda: pool_ref() is None and _alive_workers(prefix) == 0
        )
        assert pool_ref() is None, "局部池对象应被垃圾回收"
        assert _alive_workers(prefix) == 0, "池回收后 worker 线程应全部退出"
        assert released is True


def test_pool_gc_during_idle_wait_does_not_lose_wakeup():
    """worker 释放临时池强引用触发回收时，唤醒不得丢失。"""
    prefix = "Task2LostWakeup"
    with patch(_NO_QT, return_value=None):
        pool = QThreadPoolExecutor(max_workers=1, thread_name_prefix=prefix)
        shared = pool._shared
        real_pool_ref = shared.pool_ref
        worker_resolved = threading.Event()
        allow_resume = threading.Event()

        class _PoolRefProxy:
            """在 worker 解析 pool_ref() 后暂停，制造回收与等待的竞争窗口。"""

            def __call__(self):
                resolved = real_pool_ref()
                if resolved is not None:
                    worker_resolved.set()
                    allow_resume.wait(5.0)
                return resolved

        shared.pool_ref = _PoolRefProxy()
        pool_ref = weakref.ref(pool)
        assert pool.submit(lambda: 1).result(timeout_ms=5000) == 1
        assert _wait_until(lambda: pool._self_reference is None), (
            "任务完成后池应先释放自引用"
        )
        assert worker_resolved.wait(5.0), (
            "worker 应进入空闲等待并解析 pool_ref"
        )

        pool = None
        gc.collect()
        assert pool_ref() is not None, "worker 仍持有临时强引用时池不应被回收"

        try:
            allow_resume.set()
            exited = _wait_until(
                lambda: pool_ref() is None and _alive_workers(prefix) == 0,
                timeout=5.0,
            )
            assert exited, (
                "池在 worker 释放临时引用时被回收后，worker 必须立即退出，"
                "不得因丢失唤醒永久阻塞"
            )
        finally:
            allow_resume.set()
            if _alive_workers(prefix) > 0:
                # 仅失败路径用于解除卡住的 worker，避免跨用例残留
                with shared.condition:
                    shared.condition.notify_all()


def test_unreferenced_pool_with_active_task_stays_alive():
    """有活跃任务时，即使外部丢弃池引用，池也不得被提前回收。"""
    prefix = "Task2Active"
    started = threading.Event()
    release = threading.Event()

    def blocking_task():
        started.set()
        release.wait(5.0)
        return "done"

    pool_refs = []
    future_refs = []
    with patch(_NO_QT, return_value=None):
        try:
            def submit_and_drop():
                pool = QThreadPoolExecutor(max_workers=1, thread_name_prefix=prefix)
                pool_refs.append(weakref.ref(pool))
                future_refs.append(pool.submit(blocking_task))

            submit_and_drop()
            pool_ref = pool_refs[0]
            future = future_refs[0]

            assert started.wait(5.0), "任务应在有界时间内开始执行"
            gc.collect()
            assert pool_ref() is not None, "活跃任务期间池不得被 GC"
            assert _alive_workers(prefix) >= 1, "活跃任务期间 worker 线程应存活"

            release.set()
            assert future.result(timeout_ms=5000) == "done"
            future_refs.clear()
            gc.collect()

            assert _wait_until(
                lambda: pool_ref() is None and _alive_workers(prefix) == 0
            ), "任务完成后未再被引用的池与 worker 应及时回收"
        finally:
            release.set()


def test_done_callback_submitting_new_task_keeps_pool_alive_non_qt():
    """非 Qt 模式下 done 回调提交的新批次必须保留池自引用。"""
    prefix = "Task2DoneCb"
    second_started = threading.Event()
    release_second = threading.Event()
    submitted_once = threading.Event()
    observed_after_submit = []

    with patch(_NO_QT, return_value=None):
        pool = QThreadPoolExecutor(max_workers=1, thread_name_prefix=prefix)

        def second_task():
            second_started.set()
            release_second.wait(5.0)
            return "second"

        def on_done():
            if submitted_once.is_set():
                return
            submitted_once.set()
            pool.submit(second_task)
            observed_after_submit.append(pool._self_reference is pool)

        pool.add_done_callback(on_done)
        try:
            first = pool.submit(lambda: "first")
            assert first.result(timeout_ms=5000) == "first"
            assert second_started.wait(5.0), "done 回调提交的新任务应被执行"

            assert observed_after_submit == [True]
            assert pool._self_reference is pool, (
                "done 回调提交新批次后，池自引用不得被无条件清除"
            )

            release_second.set()
            assert _wait_until(
                lambda: pool._self_reference is None
                and not pool._active_futures
                and not pool._ready_tasks
                and not pool._pending_tasks
            ), "新批次完成后池应释放自引用"
            pool.shutdown(wait=True)
        finally:
            release_second.set()
            if not pool._shutdown:
                pool.shutdown(wait=False, force_stop=True)


def test_referenced_idle_pool_reuses_worker():
    """被外部引用的池在空闲后仍复用同一个持久 worker。"""
    prefix = "Task2Reuse"
    with patch(_NO_QT, return_value=None):
        pool = QThreadPoolExecutor(max_workers=2, thread_name_prefix=prefix)
        try:
            first = pool.submit(threading.get_ident)
            first_ident = first.result(timeout_ms=5000)
            assert _wait_until(
                lambda: pool._self_reference is None and not pool._active_futures
            )
            assert _alive_workers(prefix) == 1

            second_ident = pool.submit(threading.get_ident).result(timeout_ms=5000)
            third_ident = pool.submit(threading.get_ident).result(timeout_ms=5000)
            assert first_ident == second_ident == third_ident
            assert len(pool._worker_threads) == 1
            assert _alive_workers(prefix) == 1
            pool.shutdown(wait=True)
            assert _alive_workers(prefix) == 0
        finally:
            if not pool._shutdown:
                pool.shutdown(wait=True)


def test_repeated_local_pool_cycles_release_threads_and_pools():
    """20 轮局部池创建/使用/丢弃后，池对象与 worker 线程不得累积。"""
    prefix = "Task2Cycles"
    baseline_workers = _alive_workers(prefix)
    pool_refs = []

    with patch(_NO_QT, return_value=None):
        for _ in range(20):
            pool_ref, workers_while_referenced = _create_use_and_drop_pool(prefix)
            assert workers_while_referenced >= 1
            pool_refs.append(pool_ref)

        assert _wait_until(
            lambda: all(ref() is None for ref in pool_refs)
            and _alive_workers(prefix) == 0
        ), "20 轮局部池丢弃后不应残留池对象或 worker 线程"

    assert all(ref() is None for ref in pool_refs)
    assert _alive_workers(prefix) == 0
    assert _alive_workers(prefix) <= baseline_workers


def test_shutdown_wait_still_joins_workers():
    """shutdown(wait=True) 必须等待任务排空并 join 所有 worker 线程。"""
    prefix = "Task2Join"
    started = threading.Event()
    release = threading.Event()

    def blocking_task():
        started.set()
        release.wait(5.0)
        return "done"

    with patch(_NO_QT, return_value=None):
        pool = QThreadPoolExecutor(max_workers=2, thread_name_prefix=prefix)
        futures = [pool.submit(blocking_task) for _ in range(3)]
        assert started.wait(5.0), "至少一个任务应开始执行"

        def run_shutdown():
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                pool.shutdown(wait=True)

        shutdown_thread = threading.Thread(target=run_shutdown, name="Task2ShutdownCaller")
        shutdown_thread.start()
        try:
            assert _wait_until(lambda: pool._waiting_for_shutdown, timeout=5.0), (
                "shutdown(wait=True) 应进入等待排空状态"
            )
            assert any(worker.is_alive() for worker in pool._worker_threads)
            assert shutdown_thread.is_alive(), "任务未完成前 shutdown(wait=True) 不得返回"

            release.set()
            shutdown_thread.join(5.0)
            assert not shutdown_thread.is_alive(), "shutdown(wait=True) 应等待所有任务完成"
            assert all(not worker.is_alive() for worker in pool._worker_threads), (
                "shutdown(wait=True) 返回前应 join 所有 worker"
            )
            assert [future.result(timeout_ms=0) for future in futures] == ["done"] * 3
            assert _alive_workers(prefix) == 0
        finally:
            release.set()
            shutdown_thread.join(5.0)
