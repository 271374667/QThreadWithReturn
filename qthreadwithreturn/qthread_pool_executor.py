import contextlib
import inspect
import os
import queue
import sys
import threading
import time
import warnings
import weakref
from collections import deque
from concurrent.futures import CancelledError, TimeoutError
from typing import Any, Callable, Optional, Iterable, Iterator, Set, Tuple

from PySide6.QtCore import QThread, QTimer
from PySide6.QtWidgets import QApplication

from qthreadwithreturn.qthread_with_return import (
    QThreadWithReturn,
    _dispatch_to_main_thread,
    _ensure_main_dispatcher,
    _validate_timeout_ms,
)


class _PoolSharedState:
    """线程池 worker 与池对象之间的共享调度状态。

    该对象不持有池的强引用，只保存池的弱引用，因此空闲 worker 不会阻止
    局部线程池被垃圾回收。池对象被回收时，weakref 回调设置停止标志并唤醒
    等待中的 worker，使其尽快退出。
    """

    def __init__(
            self,
            pool: "QThreadPoolExecutor",
            max_workers: int,
            initializer: Optional[Callable],
            initargs: Tuple,
    ) -> None:
        """初始化共享调度状态并注册池回收回调。

        Args:
            pool: 共享状态所属的线程池对象。
            max_workers: 最大工作线程数。
            initializer: 每个 worker 启动时调用的初始化函数。
            initargs: 传递给初始化函数的位置参数元组。
        """
        self.lock: Any = threading.RLock()
        self.condition: threading.Condition = threading.Condition(self.lock)
        self.pending_tasks: deque[QThreadWithReturn] = deque()
        self.ready_tasks: deque[QThreadWithReturn] = deque()
        self.active_futures: Set[QThreadWithReturn] = set()
        self.running_workers: int = 0
        self.busy_workers: int = 0
        self.shutdown: bool = False
        self.stop_scheduling: bool = False
        self.pool_collected: bool = False
        self.max_workers: int = max_workers
        self.initializer: Optional[Callable] = initializer
        self.initargs: Tuple = initargs
        self.worker_threads: list[threading.Thread] = []
        self.worker_local: threading.local = threading.local()
        self.pool_ref: "weakref.ref[QThreadPoolExecutor]" = weakref.ref(
            pool, self._on_pool_collected
        )

    def _on_pool_collected(
            self, _ref: "weakref.ref[QThreadPoolExecutor]"
    ) -> None:
        """池对象被回收时停止空闲 worker 并将其唤醒。

        Args:
            _ref: 指向已被回收池对象的弱引用。
        """
        with self.condition:
            self.pool_collected = True
            self.condition.notify_all()

    def should_worker_exit(self) -> bool:
        """判断 worker 是否应立即退出（调用方需持有共享锁）。

        Returns:
            bool: 池已停止调度或已被回收时返回 ``True``。
        """
        return self.stop_scheduling or self.pool_collected

    @staticmethod
    def worker_entry(shared: "_PoolSharedState", thread_name: str) -> None:
        """持久 worker 线程入口：只持有共享状态与池的弱引用。

        Args:
            shared: 独立于池生命周期的共享调度状态。
            thread_name: 线程名称，用于日志与 Qt 对象名。
        """
        if QApplication.instance() is not None:
            with contextlib.suppress(Exception):
                QThread.currentThread().setObjectName(thread_name)

        initializer_error: Optional[BaseException] = None
        if shared.initializer is not None:
            try:
                shared.initializer(*shared.initargs)
            except BaseException as exc:
                initializer_error = exc

        while True:
            future: Optional[QThreadWithReturn] = None
            with shared.condition:
                while True:
                    if shared.should_worker_exit():
                        return
                    if shared.ready_tasks:
                        future = shared.ready_tasks.popleft()
                        shared.busy_workers += 1
                        break
                    if shared.shutdown and not shared.pending_tasks:
                        return
                    pool = shared.pool_ref()
                    if pool is None:
                        return
                    if (
                            shared.pending_tasks
                            and shared.running_workers < shared.max_workers
                    ):
                        # 仅在调度瞬间短暂持有池的强引用，进入空闲等待前释放，
                        # 避免空闲 worker 阻止局部池被回收。
                        pool._fill_ready_locked()
                        pool._ensure_workers_locked()
                    pool = None
                    # 释放临时强引用后必须重新检查退出与就绪条件：若这次释放
                    # 是最后一个强引用，weakref 回调会在本线程重入设置
                    # pool_collected 并 notify_all，但此时尚无等待者，直接 wait
                    # 会永久丢失唤醒。
                    if shared.should_worker_exit():
                        return
                    if shared.ready_tasks:
                        continue
                    if shared.shutdown and not shared.pending_tasks:
                        return
                    shared.condition.wait()
            if future is None:
                continue
            available = False

            def mark_worker_available() -> None:
                nonlocal available
                if available:
                    return
                available = True
                with shared.condition:
                    shared.busy_workers -= 1
                    shared.condition.notify_all()

            future._pool_on_callable_returned = mark_worker_available
            shared.worker_local.future = future
            try:
                if initializer_error is not None:
                    future._publish_pool_initializer_error(initializer_error)
                else:
                    future._execute_pool_task()
            except BaseException as exc:
                if not future._is_finished:
                    with contextlib.suppress(BaseException):
                        future._on_error(exc)
            finally:
                future._pool_on_callable_returned = None
                mark_worker_available()
                with contextlib.suppress(BaseException):
                    future._finish_pool_execution()
                shared.worker_local.future = None


class QThreadPoolExecutor:
    """PySide6 线程池执行器。

    提供与 concurrent.futures.ThreadPoolExecutor 相近的 Future 风格 API，
    并保留 Qt 回调、失败回调和显式强停等扩展，用于管理多个并发任务。

    主要特性:
        - 自动管理线程池大小
        - 支持任务队列和并发控制
        - 返回的 Future 对象支持灵活的回调机制
        - 支持池级别完成回调和任务级别失败回调
        - 支持线程命名和初始化
        - 可选的排队任务上限，防止无界提交耗尽内存

    使用示例:
        >>> # 基本用法（不使用 with 语句）
        >>> pool = QThreadPoolExecutor(max_workers=4)
        >>> future = pool.submit(lambda x: x ** 2, 5)
        >>> print(future.result())  # 输出: 25
        ...
        >>> # 批量执行
        >>> futures = [pool.submit(str.upper, x) for x in ['a', 'b', 'c']]
        >>> results = [f.result() for f in futures]
        >>> print(results)  # 输出: ['A', 'B', 'C']
        >>> pool.shutdown(wait=True)
        ...
        >>> # 使用池级别回调
        >>> pool = QThreadPoolExecutor(max_workers=2)
        >>> pool.add_done_callback(lambda: print("所有任务完成"))
        >>> pool.add_failure_callback(lambda e: print(f"任务失败: {e}"))
        >>> # 提交任务...
        >>> pool.shutdown(wait=True)

    Attributes:
        无公开属性，所有状态通过方法访问。
    """

    def __init__(
            self,
            max_workers: Optional[int] = None,
            thread_name_prefix: str = "",
            initializer: Optional[Callable] = None,
            initargs: Tuple = (),
            max_pending_tasks: Optional[int] = None,
    ):
        """初始化线程池执行器。

        Args:
            max_workers: 最大工作线程数。如果为 None，默认为 min(CPU 核心数 * 2, 32)。
            thread_name_prefix: 线程名称前缀，用于调试和日志记录。
            initializer: 每个工作线程启动时调用的初始化函数。
            initargs: 传递给 initializer 的参数元组。
            max_pending_tasks: 尚未启动任务的最大排队数。`None` 表示不设上限。
                设为 `0` 时仅允许当前有空闲 worker 的任务立即执行，其余提交会被拒绝。

        Raises:
            ValueError: 当 max_workers <= 0 时。
            TypeError: 当 max_workers 或 max_pending_tasks 不是整数时。

        Example:
            >>> def init_worker(name):
            ...     print(f"Worker {name} initialized")
            >>> pool = QThreadPoolExecutor(
            ...     max_workers=2,
            ...     thread_name_prefix="Worker",
            ...     initializer=init_worker,
            ...     initargs=("Test",)
            ... )
        """
        if max_workers is None:
            self._max_workers = min((os.cpu_count() or 1) * 2, 32)
        else:
            if isinstance(max_workers, bool) or not isinstance(max_workers, int):
                raise TypeError("max_workers must be an integer")
            if max_workers <= 0:
                raise ValueError("max_workers must be greater than 0")
            self._max_workers = max_workers
        if max_pending_tasks is not None:
            if isinstance(max_pending_tasks, bool) or not isinstance(max_pending_tasks, int):
                raise TypeError("max_pending_tasks must be an integer or None")
            if max_pending_tasks < 0:
                raise ValueError("max_pending_tasks must be greater than or equal to 0")
        self._thread_name_prefix = thread_name_prefix
        self._initializer = initializer
        self._initargs = initargs
        self._max_pending_tasks = max_pending_tasks
        # 调度状态集中在独立于池生命周期的共享对象中：worker 只持有该对象与
        # 池的弱引用，避免空闲 worker 阻止局部线程池被回收。池保留旧的属性名
        # （见下方 property 别名），保证既有诊断与测试读取方式不变。
        self._shared = _PoolSharedState(
            self, self._max_workers, initializer, initargs
        )
        self._thread_counter = 0
        self._worker_counter = 0
        self._waiting_for_shutdown = False  # Track if shutdown(wait=True) is in progress

        # Callback management
        self._done_callbacks: list[Callable] = []
        self._failure_callbacks: list[Tuple[Callable, int]] = []  # (callback, param_count)
        self._callbacks_lock = threading.Lock()
        self._done_callbacks_executed = False  # Track if done callbacks already fired

        # GC BUG FIX: Self-reference to prevent garbage collection
        # Keep pool alive while there's pending work or callbacks to execute
        # This prevents premature GC when pool is a local variable (e.g., in GUI event handlers)
        # The reference is released after all work completes and done callbacks execute
        self._self_reference: Optional["QThreadPoolExecutor"] = None

    @property
    def _pool_lock(self) -> Any:
        """兼容别名：指向共享调度状态的可重入锁。"""
        return self._shared.lock

    @property
    def _pool_condition(self) -> threading.Condition:
        """兼容别名：基于共享调度锁的条件变量。"""
        return self._shared.condition

    @property
    def _shutdown_lock(self) -> Any:
        """兼容别名：与 ``_pool_lock`` 相同的调度锁。"""
        return self._shared.lock

    @property
    def _counter_lock(self) -> Any:
        """兼容别名：与 ``_pool_lock`` 相同的调度锁。"""
        return self._shared.lock

    @property
    def _active_futures(self) -> Set[QThreadWithReturn]:
        """兼容别名：当前已认领任务的 Future 集合。"""
        return self._shared.active_futures

    @property
    def _pending_tasks(self) -> deque[QThreadWithReturn]:
        """兼容别名：尚未被认领的待处理任务队列。"""
        return self._shared.pending_tasks

    @property
    def _ready_tasks(self) -> deque[QThreadWithReturn]:
        """兼容别名：已认领并等待 worker 执行的任务队列。"""
        return self._shared.ready_tasks

    @property
    def _running_workers(self) -> int:
        """兼容别名：已认领但尚未完成的任务数。"""
        return self._shared.running_workers

    @_running_workers.setter
    def _running_workers(self, value: int) -> None:
        self._shared.running_workers = value

    @property
    def _busy_workers(self) -> int:
        """兼容别名：正在执行可调用对象的 worker 数。"""
        return self._shared.busy_workers

    @_busy_workers.setter
    def _busy_workers(self, value: int) -> None:
        self._shared.busy_workers = value

    @property
    def _worker_threads(self) -> list[threading.Thread]:
        """兼容别名：已创建的持久 worker 线程列表。"""
        return self._shared.worker_threads

    @property
    def _worker_local(self) -> threading.local:
        """兼容别名：worker 线程本地存储。"""
        return self._shared.worker_local

    @property
    def _shutdown(self) -> bool:
        """兼容别名：池是否已进入关闭状态。"""
        return self._shared.shutdown

    @_shutdown.setter
    def _shutdown(self, value: bool) -> None:
        self._shared.shutdown = value

    @property
    def _stop_scheduling(self) -> bool:
        """兼容别名：是否已停止继续调度任务。"""
        return self._shared.stop_scheduling

    @_stop_scheduling.setter
    def _stop_scheduling(self, value: bool) -> None:
        self._shared.stop_scheduling = value

    def __enter__(self):
        """不建议使用with上下文，会导致阻塞UI界面"""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """退出 with 语句时自动关闭线程池。"""
        try:
            # 如果有异常，强制关闭避免hang
            if exc_type is not None:
                self.shutdown(wait=False, force_stop=True)
            else:
                self.shutdown(wait=True)
        except Exception:
            # 确保即使shutdown失败也不会抛出异常
            with contextlib.suppress(Exception):
                self.shutdown(wait=False, force_stop=True)

    def submit(self, fn: Callable, /, *args, **kwargs) -> "QThreadWithReturn":
        """提交任务到线程池执行。

        Args:
            fn: 要执行的可调用对象。
            *args: 传递给 fn 的位置参数。
            **kwargs: 传递给 fn 的关键字参数。

        Returns:
            QThreadWithReturn: 代表异步执行结果的 Future 对象。

        Raises:
            RuntimeError: 当线程池已关闭时。

        Example:
            >>> pool = QThreadPoolExecutor(max_workers=2)
            >>> future = pool.submit(sum, [1, 2, 3])
            >>> future.add_done_callback(lambda r: print(f"Sum: {r}"))
            >>> print(future.result())  # 输出: 6
        """
        with self._shutdown_lock:
            if self._shutdown:
                raise RuntimeError("cannot schedule new futures after shutdown")
            if (
                    self._max_pending_tasks is not None
                    and len(self._pending_tasks) >= self._max_pending_tasks
            ):
                can_start_immediately = (
                    self._running_workers < self._max_workers
                    and not self._pending_tasks
                )
                if not can_start_immediately:
                    raise RuntimeError(
                        "task queue is full; increase max_pending_tasks or wait "
                        "for queued work to start"
                    )
            self._thread_counter += 1
            use_qt_mode = (
                QApplication.instance() is not None
                and threading.current_thread() == threading.main_thread()
            )
            # Do not pass task kwargs through QThreadWithReturn.__init__: its
            # constructor owns ``initializer``/``initargs``/``thread_name``,
            # which would silently swallow task arguments with those names.
            future = QThreadWithReturn(fn)
            future._args = args
            future._kwargs = kwargs
            future._configure_for_pool_execution(use_qt_mode)
            if use_qt_mode:
                _ensure_main_dispatcher()
            if self._done_callbacks_executed:
                # A new submission starts a new work batch.
                self._done_callbacks_executed = False
            self._pending_tasks.append(future)
            self._try_start_tasks()
            return future

    def _spawn_worker_locked(self) -> None:
        """Create one persistent worker thread until max_workers is reached."""
        if len(self._worker_threads) >= self._max_workers:
            return
        self._worker_counter += 1
        worker_id = self._worker_counter
        if self._thread_name_prefix:
            thread_name = f"{self._thread_name_prefix}-Worker-{worker_id}"
        else:
            thread_name = f"QThreadPoolExecutor-Worker-{worker_id}"
        worker = threading.Thread(
            target=_PoolSharedState.worker_entry,
            args=(self._shared, thread_name),
            name=thread_name,
            daemon=True,
        )
        self._worker_threads.append(worker)
        try:
            worker.start()
        except BaseException:
            with contextlib.suppress(ValueError):
                self._worker_threads.remove(worker)
            raise

    def _ensure_workers_locked(self) -> None:
        """Spawn workers only when ready tasks outnumber available workers.

        A worker is considered available from the moment its callable returns
        (before callback dispatch), so quick sequential submit/result loops
        reuse the existing worker instead of growing the thread list.
        """
        while (
                len(self._worker_threads) < self._max_workers
                and len(self._ready_tasks)
                > len(self._worker_threads) - self._busy_workers
        ):
            self._spawn_worker_locked()

    def _fill_ready_locked(self) -> None:
        """Move claimable pending tasks into the ready queue."""
        while self._pending_tasks and self._running_workers < self._max_workers:
            future = self._pending_tasks.popleft()
            if future.done():
                continue
            if not self._claim_future_locked(future):
                continue

    def _claim_future_locked(self, future: QThreadWithReturn) -> bool:
        """Claim a pending future for scheduling and register accounting."""
        if not future._claim_for_pool_execution():
            return False
        self._running_workers += 1
        self._active_futures.add(future)
        connection = self._make_pool_connection(future)
        future._pool_connection = connection
        future._pool_managed = True
        future._add_internal_done_callback(connection)
        self._ready_tasks.append(future)
        return True

    def _make_pool_connection(self, future: QThreadWithReturn):
        strong_self = self

        def safe_on_finished():
            with strong_self._pool_lock:
                if future not in strong_self._active_futures:
                    return
                strong_self._active_futures.remove(future)
                strong_self._running_workers -= 1
                strong_self._pool_condition.notify_all()

            failure_exception = None
            try:
                failure_exception = future.exception()
            except CancelledError:
                pass
            except BaseException:
                # The future already owns the exception; failure callback
                # dispatch must never break pool accounting.
                pass

            future._remove_internal_done_callback(safe_on_finished)
            future._pool_connection = None
            future._pool_managed = False

            # Release the slot before invoking user failure callbacks.
            strong_self._try_start_tasks()
            if failure_exception is not None:
                strong_self._call_failure_callbacks(failure_exception)
            if strong_self._is_pool_complete():
                strong_self._execute_done_callbacks()

        return safe_on_finished

    def _try_start_tasks(self):
        with self._pool_lock:
            if self._stop_scheduling:
                self._pool_condition.notify_all()
                return
            if not self._self_reference and (
                    self._active_futures or self._pending_tasks or self._ready_tasks
            ):
                self._self_reference = self
            self._fill_ready_locked()
            self._ensure_workers_locked()
            self._pool_condition.notify_all()

    def shutdown(
            self,
            wait: bool = False,
            *,
            cancel_futures: bool = False,
            force_stop: bool = False,
    ) -> None:
        """关闭线程池。

        Args:
            wait: 如果为 True，阻塞直到所有已提交任务完成（正常关闭时）。
            与 ``concurrent.futures.ThreadPoolExecutor.shutdown`` 一致。
            cancel_futures: 如果为 True，取消所有尚未开始执行的任务（包括
                尚未被 worker 取走的已 claim 任务）。
            force_stop: 如果为 True，尝试停止所有已启动任务。此选项是本库扩展，
                不能保证正在运行的 Python 调用立即停止。由于共享 worker
                不会被强杀，``force_stop=True`` 时 ``wait`` 会被忽略并立即返回
                取消终态；如需等待真实执行停止，请轮询 Future.is_stopped()。

        优先级说明:
            1. force_stop=True: 尝试停止活跃任务，并取消待处理任务。
            2. cancel_futures=True: 取消待处理任务，活跃任务继续完成。
            3. wait=True: 阻塞直到所有任务完成（会发出警告）。

        Note:
            - shutdown 后不能再提交新任务
            - force_stop=True 会立即发布取消终态，但底层 Python 调用可能仍在
              运行；wait=True 在 force_stop=True 下不等待真实调用结束
            - 不要在池 worker 任务内部调用 shutdown(wait=True)；若该 worker
              仍有排队/执行中的工作会立即抛出 RuntimeError 避免自锁
            - wait=True 会发出警告，因为可能导致UI无响应
            - 池级别完成回调会在所有任务完成后自动触发

        Example:
            >>> pool = QThreadPoolExecutor(max_workers=2)
            >>> # 提交一些任务...
            >>> pool.shutdown(force_stop=True)  # 尝试停止所有任务
            ...
            >>> # 取消待处理任务，等待活跃任务
            >>> pool.shutdown(cancel_futures=True, wait=True)
            ...
            >>> # UI应用中推荐使用异步关闭
            >>> pool.shutdown()  # 不阻塞主线程
        """

        if wait:
            with self._pool_lock:
                if threading.current_thread() in self._worker_threads:
                    local_future = getattr(self._worker_local, "future", None)
                    if (
                            (local_future is not None
                             and local_future in self._active_futures)
                            or self._pending_tasks
                            or self._ready_tasks
                    ):
                        raise RuntimeError(
                            "cannot call shutdown(wait=True) from a pool worker "
                            "thread while work is queued or executing"
                        )

            if force_stop:
                warnings.warn(
                    "Setting wait=True will block until all tasks complete, "
                    "which may cause UI freezing and application unresponsiveness; "
                    "wait is ignored when force_stop=True because running Python "
                    "callables cannot be safely stopped.",
                    UserWarning,
                    stacklevel=2
                )
            else:
                warnings.warn(
                    "Setting wait=True will block until all tasks complete, "
                    "which may cause UI freezing and application unresponsiveness.",
                    UserWarning,
                    stacklevel=2
                )

        with self._pool_lock:
            self._shutdown = True

            pending_to_cancel = []
            ready_to_cancel = []
            active_to_stop = []
            if force_stop or cancel_futures:
                self._stop_scheduling = True
                pending_to_cancel = list(self._pending_tasks)
                self._pending_tasks.clear()
                ready_to_cancel = list(self._ready_tasks)
                self._ready_tasks.clear()
            if force_stop:
                active_to_stop = list(self._active_futures)
            self._pool_condition.notify_all()

        for future in pending_to_cancel:
            with contextlib.suppress(Exception):
                future.cancel(force_stop=False)

        if force_stop:
            for future in active_to_stop:
                with contextlib.suppress(Exception):
                    future.cancel(force_stop=True, _warn_on_terminate=False)
        else:
            for future in ready_to_cancel:
                with contextlib.suppress(Exception):
                    if not future._cancel_pool_claimed_before_start():
                        if not future.done():
                            future.cancel(force_stop=True, _warn_on_terminate=False)

        # A normal shutdown must continue draining already submitted work.
        if not self._stop_scheduling:
            self._try_start_tasks()

        # force_stop publishes cancellation immediately for pool futures (shared
        # workers are never terminated), so wait=True cannot wait for the real
        # callable; this contract is explicitly documented and warned above.
        if wait and not force_stop:
            self._waiting_for_shutdown = True
            try:
                while True:
                    app = QApplication.instance()
                    on_qt_main = (
                        app is not None
                        and threading.current_thread() == threading.main_thread()
                    )
                    with self._pool_condition:
                        if (
                                not self._active_futures
                                and not self._pending_tasks
                                and not self._ready_tasks
                        ):
                            break
                        self._pool_condition.wait(
                            timeout=0.005 if on_qt_main else 0.5
                        )
                    if on_qt_main and app is not None:
                        app.processEvents()
                current = threading.current_thread()
                for worker in list(self._worker_threads):
                    if worker is current:
                        continue
                    worker.join()
            finally:
                self._waiting_for_shutdown = False

        if self._is_pool_complete():
            self._execute_done_callbacks()

    def add_done_callback(self, callback: Callable) -> None:
        """添加池级别完成回调，当所有任务完成时执行。

        Qt 后端会将回调调度到主线程；标准后端直接在完成线程中执行，在以下情况触发：
        - 所有活跃任务已完成
        - 所有待处理任务已处理

        可以注册多个回调，它们将按注册顺序执行。

        Args:
            callback: 回调函数，签名为 callback()，无参数。

        Note:
            - 回调在主线程执行，可安全更新UI
            - 不需要调用 shutdown() 即可触发回调（所有任务完成时自动触发）
            - 如果添加回调时池已完成，回调会立即执行
            - 多个回调按注册顺序依次执行
            - 池的自引用机制确保即使池是局部变量，也会等待回调执行完毕
            - 回调列表会被保留：新提交的任务开启新批次，本批完成后已注册回调会再次执行

        Example:
            >>> pool = QThreadPoolExecutor(max_workers=2)
            >>> pool.add_done_callback(lambda: print("所有任务完成！"))
            >>> # 提交任务...
            >>> # 任务完成后自动触发回调，无需调用 shutdown()
        """
        if not callable(callback):
            raise TypeError("done_callback must be callable")

        with self._pool_lock:
            call_now = self._done_callbacks_executed
            with self._callbacks_lock:
                self._done_callbacks.append(callback)

        if call_now:
            self._schedule_done_callback(callback)

    def add_batch_done_callback(self, callback: Callable) -> None:
        """添加批次完成回调，每个工作批次全部任务完成时触发一次。

        与兼容保留的 ``add_done_callback()`` 不同，本方法语义更明确：

        - 回调在每次工作批次（一组提交任务）全部完成后执行一次，并按注册顺序
          与其他池级完成回调一起保留，供后续批次继续触发；
        - 如果当前池已经空闲/已完成，添加回调时不会立即执行，而是等待下一个
          新提交形成的批次完成时触发（需要“已完成立即执行”兼容语义请使用
          ``add_done_callback()``）。

        Args:
            callback: 回调函数，签名为 callback()，无参数。

        Raises:
            TypeError: 当 callback 不可调用时。
        """
        if not callable(callback):
            raise TypeError("batch_done_callback must be callable")
        with self._callbacks_lock:
            self._done_callbacks.append(callback)

    def add_failure_callback(self, callback: Callable) -> None:
        """添加任务级别失败回调，当任何任务失败时执行。

        Qt 后端会将回调调度到主线程；标准后端直接在完成线程中执行，对每个失败的任务调用一次。
        可以注册多个回调。

        Args:
            callback: 回调函数，签名为 callback(exception) 或 callback()。

        Note:
            - 回调在主线程执行，可安全更新UI
            - 每个失败任务触发一次所有注册的回调
            - 支持无参数和单参数两种签名

        Example:
            >>> pool = QThreadPoolExecutor(max_workers=2)
            >>> pool.add_failure_callback(lambda e: print(f"任务失败: {e}"))
            >>> pool.add_failure_callback(lambda: print("检测到失败"))
            >>> future = pool.submit(lambda: 1/0)  # 触发两个回调
        """
        # 验证回调签名（0或1个参数）
        param_count = self._validate_callback(callback, "failure_callback")
        if param_count > 1:
            raise ValueError(
                "failure_callback must accept 0 or 1 parameter, "
                f"but {param_count} parameters were detected"
            )
        with self._callbacks_lock:
            self._failure_callbacks.append((callback, param_count))

    add_exception_callback = add_failure_callback  # 别名

    def _is_pool_complete(self) -> bool:
        """检查线程池是否已完成所有工作。

        Returns:
            bool: 如果没有活跃任务且没有待处理任务，返回True。

        Note:
            不再要求池已关闭 (shutdown)，这样即使没有调用 shutdown()，
            当所有任务完成时也会触发 done callbacks。这对于 GUI 中的
            局部变量池特别有用。
        """
        with self._pool_lock:
            return (
                    not self._active_futures
                    and not self._pending_tasks
                    and not self._ready_tasks
            )

    def _schedule_done_callback(self, callback: Callable) -> None:
        """Execute or queue a pool completion callback safely."""
        def safe_callback():
            try:
                callback()
            except BaseException as e:
                print(f"Error in pool done callback: {e}", file=sys.stderr)

        if QApplication.instance() is not None:
            if _dispatch_to_main_thread(safe_callback):
                return
        safe_callback()

    def _execute_done_callbacks(self) -> None:
        """执行所有池级别完成回调。

        Note:
            - 每个批次的全部任务完成时执行一次，通过 _done_callbacks_executed
              标志防止同一批次重复执行；新提交会开启新批次并重置该标志，
              因此已注册回调会在每个新批次完成时再次执行
            - 在主线程（Qt应用存在时）或当前线程执行
        """
        with self._pool_lock:
            if self._done_callbacks_executed:
                return
            self._done_callbacks_executed = True
            with self._callbacks_lock:
                callbacks_copy = list(self._done_callbacks)

        app = QApplication.instance()
        qt_dispatch = app is not None

        for callback in callbacks_copy:
            self._schedule_done_callback(callback)

        # GC BUG FIX: Release self-reference AFTER done callbacks execute
        # Pool no longer needs to keep itself alive once all work is complete and callbacks fired
        # This allows Python GC to collect the pool if there are no external references
        if qt_dispatch:
            def release_later():
                QTimer.singleShot(0, self._release_self_reference)

            if not _dispatch_to_main_thread(release_later):
                self._release_self_reference()
        else:
            # 非 Qt 模式：回调已同步执行，仅在无新批次与残留工作时释放自引用
            self._release_self_reference()

    def _release_self_reference(self) -> None:
        """Release pool self-reference after callbacks have executed."""
        with self._pool_lock:
            if (
                    self._done_callbacks_executed
                    and not self._active_futures
                    and not self._pending_tasks
                    and not self._ready_tasks
            ):
                self._self_reference = None

    def _validate_callback(self, callback: Callable, name: str) -> int:
        """验证回调函数签名并返回参数数量。

        Args:
            callback: 要验证的回调函数。
            name: 回调名称，用于错误消息。

        Returns:
            int: 回调函数需要的必需参数数量。

        Raises:
            TypeError: 如果callback不可调用。
            ValueError: 如果无法检查callback签名。
        """
        if not callable(callback):
            raise TypeError(f"{name} must be callable")

        try:
            sig = inspect.signature(callback)
        except Exception as e:
            raise ValueError(f"Cannot inspect {name} signature: {e}") from e

        params = list(sig.parameters.values())

        # 过滤掉self参数（类方法的第一个参数）
        if params and params[0].name == "self":
            params = params[1:]

        required_keyword_only = [
            p.name
            for p in params
            if p.kind == p.KEYWORD_ONLY and p.default is p.empty
        ]
        if required_keyword_only:
            raise ValueError(
                f"{name} has required keyword-only parameters: "
                + ", ".join(required_keyword_only)
            )

        positional_params = [
            p
            for p in params
            if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
        ]
        required_param_count = len(
            [p for p in positional_params if p.default is p.empty]
        )

        has_var_positional = any(p.kind == p.VAR_POSITIONAL for p in params)
        has_var_keyword = any(p.kind == p.VAR_KEYWORD for p in params)

        if has_var_positional and not positional_params:
            return 1

        if has_var_positional or has_var_keyword:
            return required_param_count

        return required_param_count

    def _call_failure_callbacks(self, exception: BaseException) -> None:
        """执行所有任务失败回调。

        Args:
            exception: 任务抛出的异常对象。
        """

        app = QApplication.instance()

        # 复制回调列表避免迭代时修改
        with self._callbacks_lock:
            callbacks_copy = list(self._failure_callbacks)

        for callback, param_count in callbacks_copy:
            try:
                if app is None:
                    # 非Qt模式：直接执行
                    if param_count == 0:
                        callback()
                    else:
                        callback(exception)
                elif param_count == 0:
                    # CALLBACK EXCEPTION FIX: Wrap callback to catch exceptions
                    def safe_callback(cb=callback):
                        try:
                            cb()
                        except BaseException as e:
                            print(f"Error in pool failure callback: {e}", file=sys.stderr)

                    if not _dispatch_to_main_thread(safe_callback):
                        safe_callback()
                else:
                    # CALLBACK EXCEPTION FIX: Wrap callback to catch exceptions
                    # 使用lambda捕获exception，避免闭包问题
                    def safe_callback_with_exc(e=exception, cb=callback):
                        try:
                            cb(e)
                        except BaseException as err:
                            print(f"Error in pool failure callback: {err}", file=sys.stderr)

                    if not _dispatch_to_main_thread(safe_callback_with_exc):
                        safe_callback_with_exc()
            except BaseException as e:
                print(f"Error in pool failure callback: {e}", file=sys.stderr)

    @staticmethod
    def as_completed(
            fs: Iterable["QThreadWithReturn"], timeout_ms: float = -1
    ) -> Iterator["QThreadWithReturn"]:
        """返回一个迭代器，按完成顺序生成 Future 对象。

        Args:
            fs: QThreadWithReturn 对象的可迭代集合。
            timeout_ms: 等待的最大毫秒数。`<0` 表示无超时，`0` 表示立即检查。

        Yields:
            QThreadWithReturn: 按完成顺序返回的 Future 对象。

        Raises:
            TimeoutError: 如果在超时时间内没有 Future 完成。
            TypeError: 如果 timeout_ms 不是数字类型。
            ValueError: 如果 timeout_ms 不是有限数值。

        Example:
            >>> futures = [pool.submit(task, i) for i in range(5)]
            >>> for future in QThreadPoolExecutor.as_completed(futures):
            ...     result = future.result()
            ...     print(f"Task completed with result: {result}")
        """
        timeout_ms = _validate_timeout_ms(timeout_ms)

        futures = set(fs)
        if not futures:
            return

        completed: queue.Queue[QThreadWithReturn] = queue.Queue()
        observers = {}
        for future in futures:
            observer = lambda fut=future: completed.put(fut)
            observers[future] = observer
            future._add_internal_done_callback(observer)

        pending = set(futures)
        deadline = (
            time.monotonic() + timeout_ms / 1000.0
            if timeout_ms >= 0
            else None
        )
        app = QApplication.instance()
        try:
            while pending:
                if deadline is None:
                    wait_seconds = 0.01 if (
                        app is not None
                        and threading.current_thread() == threading.main_thread()
                    ) else None
                else:
                    wait_seconds = max(0.0, deadline - time.monotonic())
                    if (
                            app is not None
                            and threading.current_thread() == threading.main_thread()
                    ):
                        wait_seconds = min(wait_seconds, 0.01)

                try:
                    future = completed.get(timeout=wait_seconds)
                except queue.Empty:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise TimeoutError()
                    if app is not None and threading.current_thread() == threading.main_thread():
                        app.processEvents()
                    continue

                if future in pending:
                    pending.remove(future)
                    yield future
                if app is not None and threading.current_thread() == threading.main_thread():
                    app.processEvents()
        finally:
            for future, observer in observers.items():
                future._remove_internal_done_callback(observer)
