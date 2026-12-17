"""PySide6 高级线程工具库 - 带返回值的线程和线程池执行器。

本模块提供了两个核心类，用于简化 PySide6/Qt 应用中的多线程编程：

1. QThreadWithReturn: 带返回值的线程类
   - 支持获取线程执行结果
   - 支持灵活的回调机制（无参数、单参数、多参数）
   - 支持超时控制和取消操作
   - 自动处理 Qt 事件循环
   - 线程安全的资源管理

2. QThreadPoolExecutor: 线程池执行器
   - API 兼容 concurrent.futures.ThreadPoolExecutor
   - 支持 submit、as_completed 等标准接口
   - 自动管理线程生命周期
   - 支持线程初始化器和命名

基本用法示例:
    # 单线程执行
    thread = QThreadWithReturn(lambda x: x * 2, 5)
    # 通常情况下这个 callback 连接到需要更新 UI 的槽函数
    thread.add_done_callback(lambda result: print(f"结果: {result}"))
    thread.start()
    result = thread.result()  # 返回 10

    # 线程池执行
    pool = QThreadPoolExecutor(max_workers=4)
    pool.add_done_callback(lambda: print("所有任务完成"))
    futures = [pool.submit(time.sleep, 1) for _ in range(4)]
    for future in futures:
        future.add_done_callback(lambda: print("任务完成"))
    # 任务完成后自动触发回调，shutdown() 是可选的
"""

import contextlib
import inspect
import math
import sys
import threading
import time
import warnings
from concurrent.futures import CancelledError, TimeoutError
from typing import Callable, Any, Optional

from PySide6.QtCore import QThread, QObject, Signal, QTimer, QMutex, QWaitCondition, Qt
from PySide6.QtWidgets import QApplication


def _validate_timeout_ms(timeout_ms: float, name: str = "timeout_ms") -> float:
    """Validate and normalize the library's millisecond timeout values."""
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, (int, float)):
        raise TypeError(
            f"{name} must be a finite number, got {type(timeout_ms).__name__}"
        )
    normalized = float(timeout_ms)
    if not math.isfinite(normalized):
        raise ValueError(f"{name} must be finite")
    return normalized


class _MainThreadDispatcher(QObject):
    """Queued callback dispatcher owned by the Qt main thread."""

    _dispatch_signal = Signal(object)

    def __init__(self):
        super().__init__()
        self._dispatch_signal.connect(self._run, Qt.QueuedConnection)

    def _run(self, fn: Callable[[], None]) -> None:
        try:
            fn()
        except BaseException as exc:
            print(f"Error in main-thread dispatched callback: {exc}", file=sys.stderr)

    def dispatch(self, fn: Callable[[], None]) -> None:
        self._dispatch_signal.emit(fn)


_MAIN_DISPATCHER: Optional[_MainThreadDispatcher] = None
_MAIN_DISPATCHER_LOCK = threading.Lock()

# Batched Qt cleanup queue: one timer drains cleanup requests for many futures.
_QT_CLEANUP_QUEUE: list = []
_QT_CLEANUP_LOCK = threading.Lock()
_QT_CLEANUP_SCHEDULED: bool = False


def _enqueue_qt_cleanup(target: "QThreadWithReturn") -> None:
    global _QT_CLEANUP_SCHEDULED
    with _QT_CLEANUP_LOCK:
        _QT_CLEANUP_QUEUE.append(target)
        if _QT_CLEANUP_SCHEDULED:
            return
        _QT_CLEANUP_SCHEDULED = True
    QTimer.singleShot(0, _drain_qt_cleanup_queue)


def _drain_qt_cleanup_queue() -> None:
    global _QT_CLEANUP_SCHEDULED
    with _QT_CLEANUP_LOCK:
        targets = list(_QT_CLEANUP_QUEUE)
        _QT_CLEANUP_QUEUE.clear()
        _QT_CLEANUP_SCHEDULED = False
    for target in targets:
        try:
            target._perform_delayed_cleanup()
        except BaseException as exc:
            print(f"Error in batched Qt cleanup: {exc}", file=sys.stderr)


def _ensure_main_dispatcher() -> Optional[_MainThreadDispatcher]:
    """Create the main-thread dispatcher lazily on the main thread."""
    global _MAIN_DISPATCHER
    if _MAIN_DISPATCHER is not None:
        return _MAIN_DISPATCHER
    if threading.current_thread() != threading.main_thread():
        return None
    with _MAIN_DISPATCHER_LOCK:
        if _MAIN_DISPATCHER is None and QApplication.instance() is not None:
            _MAIN_DISPATCHER = _MainThreadDispatcher()
    return _MAIN_DISPATCHER


def _dispatch_to_main_thread(fn: Callable[[], None]) -> bool:
    """Schedule *fn* on the Qt main thread, returning True when accepted."""
    app = QApplication.instance()
    if app is None:
        return False
    if threading.current_thread() == threading.main_thread():
        QTimer.singleShot(0, fn)
        return True
    dispatcher = _MAIN_DISPATCHER
    if dispatcher is None:
        return False
    dispatcher.dispatch(fn)
    return True


class QThreadWithReturn(QObject):
    """带返回值的 Qt 线程类。

    提供类似 concurrent.futures.Future 的 API，支持在 Qt 线程中
    执行函数并获取返回值。

    主要特性:
        - 支持获取线程执行结果
        - 灵活的回调机制（支持无参数、单参数、多参数）
        - 支持超时控制
        - 支持优雅取消和强制终止
        - 自动处理 Qt 事件循环
        - 线程安全的状态管理

    使用示例:
        >>> # 简单使用
        >>> thread = QThreadWithReturn(lambda: "Hello")
        >>> thread.start()
        >>> print(thread.result())  # 输出: Hello
        ...
        >>> # 带参数和回调
        >>> def task(x, y):
        ...     return x + y
        >>> thread = QThreadWithReturn(task, 3, y=4)
        >>> thread.add_done_callback(lambda r: print(f"Result: {r}"))
        >>> thread.start()
        ...
        >>> # 多返回值自动解包
        >>> def multi_return():
        ...     return 1, 2, 3
        >>> thread = QThreadWithReturn(multi_return)
        >>> thread.add_done_callback(lambda a, b, c: print(f"{a}, {b}, {c}"))
        >>> thread.start()

    Signals:
        finished_signal: 任务完成时发射（不论成功或失败）。
        result_ready_signal(object): 任务成功完成时发射，携带结果。
    """

    # 新增信号：任务完成和有结果
    finished_signal = Signal()
    result_ready_signal = Signal(object)

    def __init__(
            self,
            func: Callable,
            *args,
            initializer: Optional[Callable] = None,
            initargs: tuple = (),
            thread_name: Optional[str] = None,
            **kwargs,
    ):
        # A QObject must never continue in a half-initialized state. If Qt
        # initialization fails, propagate the error to the caller immediately.
        super().__init__()
        self._func: Callable = func
        self._args: tuple = args
        self._kwargs: dict = kwargs
        self._initializer: Optional[Callable] = initializer
        self._initargs: tuple = initargs
        self._thread_name: Optional[str] = thread_name

        # 线程相关
        self._thread: Optional[QThread] = None
        self._python_thread: Optional[threading.Thread] = None
        self._worker: Optional["_Worker"] = None
        self._started: bool = False
        self._use_qt_mode: bool = False

        # 回调函数 - 支持多个回调（与标准库行为一致）
        self._done_callbacks: list = []  # [(callback, param_count), ...]
        self._failure_callbacks: list = []  # [(callback, param_count), ...]
        self._done_callbacks_dispatched: bool = False
        self._failure_callbacks_dispatched: bool = False
        self._terminal_dispatched: bool = False

        # 状态管理
        self._result: Any = None
        self._exception: Optional[BaseException] = None
        self._is_cancelled: bool = False
        self._is_finished: bool = False
        self._is_force_stopped: bool = False
        self._thread_really_finished: bool = False  # 真正的线程完成状态
        self._cancel_requested: bool = False
        self._terminal_exception_on_stop: Optional[BaseException] = None
        self._completion_notified: bool = False
        # Pool-managed execution: a persistent pool worker runs the callable
        # instead of this future creating its own QThread/threading.Thread.
        self._pool_execution: bool = False
        self._pool_running: bool = False

        # 超时管理
        self._timeout_timer: Optional[QTimer] = None
        self._python_timeout_timer: Optional[threading.Timer] = None
        self._timeout_ms: int = -1

        # 线程同步
        self._mutex: QMutex = QMutex()
        self._wait_condition: QWaitCondition = QWaitCondition()

        # 备用同步机制（用于无Qt应用时）- 延迟初始化以避免PySide6导入钩子递归
        self._completion_event: Optional[threading.Event] = None
        self._completion_event_lock: threading.Lock = threading.Lock()

        # Internal completion observers are used by QThreadPoolExecutor.  They
        # deliberately do not rely on Qt signal delivery, so the standard
        # Python backend also works when no Qt application/event loop exists.
        self._internal_done_callbacks: list[Callable[[], None]] = []
        self._internal_callbacks_lock: threading.Lock = threading.Lock()

        # 信号连接状态跟踪
        self._signals_connected: bool = False

        # SECURITY FIX: Cleanup re-entry protection
        self._cleanup_in_progress: bool = False
        self._cleanup_scheduled: bool = False
        self._cleanup_lock: threading.Lock = threading.Lock()
        self._cancel_lock: threading.Lock = threading.Lock()

        # THREAD SAFETY FIX: Callback list protection
        self._callbacks_lock: threading.Lock = threading.Lock()

        # STACK OVERFLOW FIX: Prevent recursive _on_finished calls
        self._in_on_finished: bool = False
        self._in_on_error: bool = False

    def _ensure_completion_event(self) -> threading.Event:
        """延迟初始化completion event以避免PySide6导入钩子递归"""
        with self._completion_event_lock:
            if self._completion_event is None:
                self._completion_event = threading.Event()
            return self._completion_event

    def _add_internal_done_callback(self, callback: Callable[[], None]) -> None:
        """Register an executor-owned completion observer."""
        call_now = False
        with self._internal_callbacks_lock:
            if self._completion_notified:
                call_now = True
            else:
                self._internal_done_callbacks.append(callback)
        if call_now:
            callback()

    def _remove_internal_done_callback(self, callback: Callable[[], None]) -> None:
        """Remove an executor-owned completion observer if still registered."""
        with self._internal_callbacks_lock:
            with contextlib.suppress(ValueError):
                self._internal_done_callbacks.remove(callback)

    def add_done_callback(self, callback: Callable) -> None:
        """添加任务成功完成后的回调函数。

        Qt 后端会将回调调度到主线程；标准后端直接在完成线程中执行。支持以下形式：
        - 无参数: callback()
        - 单参数: callback(result)
        - 多参数: callback(a, b, c) - 当返回值是元组时自动解包

        可以多次调用此方法添加多个回调，它们会按添加顺序依次执行。

        Args:
            callback: 回调函数。参数数量会自动检测。

        Note:
            - 类方法的 self 参数会被自动忽略
            - 如果返回值是元组且回调有多个参数，会自动解包
            - 多个回调会按注册顺序依次执行（与标准库行为一致）

        Example:
            >>> thread.add_done_callback(lambda: print("Done!"))  # 无参数
            >>> thread.add_done_callback(lambda x: print(x))      # 单参数
            >>> thread.add_done_callback(lambda a, b: print(a+b)) # 多参数
            >>> # 可以添加多个回调
            >>> thread.add_done_callback(lambda x: print(f"First: {x}"))
            >>> thread.add_done_callback(lambda x: print(f"Second: {x}"))
        """
        param_count = self._validate_callback(callback, "done_callback")
        call_now = False
        call_result = None
        with self._callbacks_lock:
            if not self._done_callbacks_dispatched:
                self._done_callbacks.append((callback, param_count))
            else:
                call_now = (
                    self._is_finished
                    and not self._is_cancelled
                    and not self._is_force_stopped
                    and self._exception is None
                )
                if call_now:
                    call_result = self._result
        if call_now:
            self._schedule_done_callback(callback, call_result, param_count)

    def add_failure_callback(self, callback: Callable) -> None:
        """添加任务失败后的回调函数。

        Qt 后端会将回调调度到主线程；标准后端直接在完成线程中执行。支持：
        - 无参数: callback()
        - 单参数: callback(exception)

        可以多次调用此方法添加多个回调，它们会按添加顺序依次执行。

        Args:
            callback: 回调函数。

        Note:
            - 失败回调只支持 0 或 1 个参数，因为异常对象只有一个
            - 多个回调会按注册顺序依次执行（与标准库行为一致）

        Example:
            >>> thread.add_failure_callback(lambda: print("Failed!"))
            >>> thread.add_failure_callback(lambda e: print(f"Error: {e}"))
            >>> # 可以添加多个回调
            >>> thread.add_failure_callback(lambda: print("Cleanup 1"))
            >>> thread.add_failure_callback(lambda e: print(f"Cleanup 2: {e}"))
        """
        param_count = self._validate_callback(callback, "failure_callback")
        call_now = False
        call_exception = None
        with self._callbacks_lock:
            if not self._failure_callbacks_dispatched:
                self._failure_callbacks.append((callback, param_count))
            else:
                call_now = (
                    self._is_finished
                    and self._exception is not None
                    and not self._is_cancelled
                    and not self._is_force_stopped
                )
                if call_now:
                    call_exception = self._exception
        if call_now:
            self._schedule_failure_callback(callback, call_exception, param_count)

    add_exception_callback = add_failure_callback  # 别名

    def cancel(
            self,
            force_stop: bool = False,
            *,
            _warn_on_terminate: bool = True,
    ) -> bool:
        """取消线程执行。

        Args:
            force_stop: 如果为 True，强制终止线程；否则尝试优雅退出。

        Returns:
            bool: 如果成功取消返回 True，如果线程已完成返回 False。

        Note:
            优雅取消需要线程内部检查 QThread.isInterruptionRequested()。
            强制终止可能导致资源泄漏，请谨慎使用。

        Example:
            >>> thread.cancel()  # 优雅取消
            >>> thread.cancel(force_stop=True)  # 强制终止
        """
        with self._cancel_lock:
            if self._is_finished or self._thread_really_finished or self._cancel_requested:
                return False
            self._cancel_requested = True

        # Futures are one-shot. Cancelling before start is a terminal state.
        if not self._started:
            self._started = True
            self._store_stopped_state()
            self._dispatch_terminal()
            return True

        # Pool-managed futures execute on persistent worker threads. A graceful
        # cancel is published after the callable returns; force_stop publishes
        # the cancellation immediately and lets the worker discard the result
        # (the shared worker thread is never terminated).
        if self._pool_execution:
            if force_stop and not self._is_finished:
                self._store_stopped_state(force_stopped=True)
                self._dispatch_terminal()
            return self.cancelled()

        # A running Python callable cannot be stopped safely. Record a request,
        # keep the task non-terminal, and only publish cancellation after the
        # callable has really returned (or a Qt thread was actually terminated).
        worker = self._worker
        if worker is not None:
            worker._should_stop = True

        thread = self._thread
        if self._use_qt_mode and thread is not None and thread.isRunning():
            thread.requestInterruption()
            if force_stop:
                if self._wait_qt_thread_with_events(thread, 100):
                    self._store_stopped_state(force_stopped=False)
                    self._dispatch_terminal()
                    self._thread_really_finished = True
                    return self.cancelled()

                with contextlib.suppress(AttributeError, RuntimeError):
                    thread.quit()
                    if self._wait_qt_thread_with_events(thread, 200):
                        self._store_stopped_state(force_stopped=False)
                        self._dispatch_terminal()
                        self._thread_really_finished = True
                        return self.cancelled()

                with contextlib.suppress(AttributeError, RuntimeError):
                    if _warn_on_terminate:
                        warnings.warn(
                            "QThread.terminate() is a last-resort operation and may "
                            "leave application resources inconsistent",
                            RuntimeWarning,
                            stacklevel=2,
                        )
                    thread.terminate()
                    terminated = self._wait_qt_thread_with_events(thread, 2000)
                    if not terminated:
                        print(
                            "Warning: Thread did not terminate after 2 seconds; "
                            "the future remains non-terminal",
                            file=sys.stderr
                        )
                        return True
                    self._store_stopped_state(force_stopped=True)
                    self._dispatch_terminal()
                    self._thread_really_finished = True

        return self.cancelled()

    def start(self, timeout_ms: float = -1) -> None:
        """启动线程执行任务。

        Args:
            timeout_ms: 超时时间（毫秒）。`<0` 表示无超时，`0` 表示以最小
                定时器延迟（约 1ms）立即触发超时检查。

        Raises:
            RuntimeError: 如果线程已在运行。
            TypeError: 如果 timeout_ms 不是数字类型。

        Note:
            超时后会自动调用 cancel(force_stop=True)。

        Example:
            >>> thread.start()        # 无超时
            >>> thread.start(5000)    # 5秒超时
        """
        # 验证 timeout_ms 参数类型
        timeout_ms = _validate_timeout_ms(timeout_ms)

        # Reserve this one-shot future atomically with cancel().  Without this
        # lock, an immediate cancel could be overwritten by the state reset
        # below or arrive before the worker object exists.
        with self._cancel_lock:
            if self._started:
                raise RuntimeError(
                    "Thread is already running or this one-shot QThreadWithReturn "
                    "has already been started"
                )

            # 重置状态
            self._is_cancelled = False
            self._is_finished = False
            self._is_force_stopped = False
            self._thread_really_finished = False
            self._cancel_requested = False
            self._terminal_exception_on_stop = None
            self._completion_notified = False
            self._done_callbacks_dispatched = False
            self._failure_callbacks_dispatched = False
            self._result = None
            self._exception = None
            self._started = True

        app = QApplication.instance()
        self._use_qt_mode = app is not None

        # Create the worker first. A QThread is only created for the Qt backend;
        # the standard backend tracks its real threading.Thread separately.
        try:
            self._worker = self._Worker(
                self._func,
                self._args,
                self._kwargs,
                self._initializer,
                self._initargs,
                self._thread_name,
            )
        except BaseException as exc:
            self._fail_start(exc)
            raise

        # 设置直接回调方法（用于无Qt应用时）
        self._worker._parent_result_callback = self._on_finished
        self._worker._parent_error_callback = self._on_error
        self._worker._parent_stopped_callback = self._on_stopped
        self._worker._parent_state_result_callback = self._store_result_state
        self._worker._parent_state_error_callback = self._store_exception_state
        self._worker._parent_state_stopped_callback = self._store_stopped_state
        with self._cancel_lock:
            if self._cancel_requested:
                self._worker._should_stop = True

        use_qt_mode = (
            app is not None
            and threading.current_thread() == threading.main_thread()
        )
        self._use_qt_mode = use_qt_mode
        self._worker._use_qt_signals = use_qt_mode

        try:
            if use_qt_mode:
                _ensure_main_dispatcher()
                self._thread = QThread()
                if self._thread_name:
                    self._thread.setObjectName(self._thread_name)
                # 将worker移动到线程中（只在Qt模式下）
                self._worker.moveToThread(self._thread)
                # 有Qt应用，使用正常的信号连接

                self._thread.started.connect(self._worker._run, Qt.QueuedConnection)
                self._worker._finished_signal.connect(
                    self._on_finished, Qt.QueuedConnection
                )
                self._worker._error_signal.connect(self._on_error, Qt.QueuedConnection)
                self._worker._stopped_signal.connect(self._on_stopped, Qt.QueuedConnection)
                self._thread.finished.connect(self._on_thread_finished, Qt.QueuedConnection)
                self._signals_connected = True  # 标记信号已连接

                # 设置超时定时器
                if timeout_ms >= 0:
                    self._timeout_timer = QTimer()
                    self._timeout_timer.timeout.connect(self._on_timeout)
                    self._timeout_timer.setSingleShot(True)
                    # 对于0超时，使用最小的正整数值（1ms）
                    actual_timeout = max(1, int(math.ceil(timeout_ms)))
                    self._timeout_timer.start(actual_timeout)

                # 启动线程
                self._thread.start()
            else:
                # 没有Qt应用，使用标准线程
                def run_worker():
                    try:
                        self._worker._run()
                    finally:
                        self._thread_really_finished = True
                        # 在标准线程模式下也要调用清理
                        self._on_thread_finished()

                # 使用可取消的 Timer，避免每个任务永久保留一个睡眠线程。
                if timeout_ms >= 0:
                    self._python_timeout_timer = threading.Timer(
                        max(0.001, timeout_ms / 1000.0), self._on_timeout
                    )
                    self._python_timeout_timer.daemon = True
                    self._python_timeout_timer.start()

                # 启动工作线程
                self._python_thread = threading.Thread(
                    target=run_worker,
                    daemon=False,
                    name=self._thread_name,
                )
                self._python_thread.start()
        except BaseException as exc:
            self._fail_start(exc)
            raise

    def _configure_for_pool_execution(self, use_qt_mode: bool) -> None:
        """Configure this future to be executed by a pool worker thread."""
        self._pool_execution = True
        self._use_qt_mode = use_qt_mode
        if use_qt_mode:
            _ensure_main_dispatcher()

    def _claim_for_pool_execution(self) -> bool:
        """Atomically reserve an unstarted pool future for one worker."""
        with self._cancel_lock:
            if self._started or self._is_finished or self._cancel_requested:
                return False
            self._started = True
            self._pool_running = True
            return True

    def _execute_pool_task(self) -> None:
        """Run the callable on the pool worker that claimed this future."""
        if self._is_finished:
            return
        if self._cancel_requested:
            self._on_stopped()
            return
        try:
            result = self._func(*self._args, **self._kwargs)
        except BaseException as exc:
            if self._is_finished or self._cancel_requested:
                self._on_stopped()
            else:
                self._on_error(exc)
        else:
            if self._is_finished or self._cancel_requested:
                self._on_stopped()
            else:
                self._on_finished(result)

    def _publish_pool_initializer_error(self, exception: BaseException) -> None:
        """Publish a worker initializer failure on this future."""
        if self._is_finished:
            return
        self._on_error(exception)

    def _finish_pool_execution(self) -> None:
        """Finalize worker-owned future state after its callable returns."""
        self._pool_running = False
        self._thread_really_finished = True
        with contextlib.suppress(BaseException):
            self._perform_delayed_cleanup()

    def _fail_start(self, exception: BaseException) -> None:
        """Publish an infrastructure failure from ``start()`` exactly once."""
        thread = self._thread
        if thread is not None:
            with contextlib.suppress(Exception):
                if thread.isRunning():
                    thread.requestInterruption()
                    thread.quit()
                    thread.wait(1000)

        self._thread_really_finished = True
        if not self._is_finished:
            self._on_error_impl(exception)
        self._perform_delayed_cleanup()

    def result(self, timeout_ms: float = -1) -> Any:
        """获取任务执行结果。

        阻塞直到任务完成，并返回结果。如果在主线程调用，
        会自动处理 Qt 事件以避免界面冻结。

        Args:
            timeout_ms: 等待超时时间（毫秒）。`<0` 表示无限等待，`0` 表示立即检查。

        Returns:
            Any: 任务的返回值。

        Raises:
            CancelledError: 如果任务被取消。
            TimeoutError: 如果超时。
            Exception: 任务执行时抛出的异常。
            TypeError: 如果 timeout_ms 不是数字类型。

        Example:
            >>> try:
            ...     result = thread.result(timeout_ms=5000)  # 5秒超时
            ...     print(f"Result: {result}")
            ... except TimeoutError:
            ...     print("Task timed out")
            ... except Exception as e:
            ...     print(f"Task failed: {e}")
        """
        timeout_ms = _validate_timeout_ms(timeout_ms)

        # STRESS TEST FIX: Fast path for already-completed futures
        # Improves concurrent result() access by avoiding polling
        # Check exception first to allow timeout errors to propagate correctly
        if self._is_finished:
            app = QApplication.instance()
            if app is not None and threading.current_thread() == threading.main_thread():
                thread = self._thread
                if self._use_qt_mode and thread is not None:
                    with contextlib.suppress(RuntimeError, AttributeError):
                        if thread.isRunning():
                            thread.wait()
                self._cleanup_timeout_timer()
                app.processEvents()
            if self._exception:
                raise self._exception
            if self._is_cancelled or self._is_force_stopped:
                raise CancelledError()
            return self._result

        app = QApplication.instance()
        on_main_thread = threading.current_thread() == threading.main_thread()
        if app is None or not on_main_thread:
            # No Qt event loop needs pumping: wait directly on the completion
            # event instead of polling with sleeps.
            wait_timeout = None if timeout_ms < 0 else timeout_ms / 1000.0
            if not self._ensure_completion_event().wait(wait_timeout):
                raise TimeoutError()
        else:
            if timeout_ms == 0 and not self._is_finished:
                raise TimeoutError()
            start_time = time.monotonic()
            deadline = (
                None if timeout_ms < 0 else start_time + timeout_ms / 1000.0
            )
            while not self._is_finished:
                if self._is_cancelled or self._is_force_stopped:
                    raise CancelledError()

                elapsed_ms = (time.monotonic() - start_time) * 1000.0
                if elapsed_ms < 500:
                    wait_seconds = 0.005
                elif elapsed_ms < 2000:
                    wait_seconds = 0.020
                else:
                    wait_seconds = 0.050
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError()
                    wait_seconds = min(wait_seconds, remaining)

                if self._ensure_completion_event().wait(wait_seconds):
                    break
                app.processEvents()

        if app is not None and on_main_thread:
            self._cleanup_timeout_timer()
            # Deliver any queued completion notification before returning so
            # callbacks are scheduled while a live reference to this future
            # still exists (matches the already-finished fast path above).
            app.processEvents()

        # Final state checks after wait
        # Check exception first to allow timeout errors to propagate correctly
        if self._exception:
            raise self._exception
        if self._is_cancelled or self._is_force_stopped:
            raise CancelledError()

        return self._result

    def exception(self, timeout_ms: float = -1) -> Optional[BaseException]:
        """获取任务执行时抛出的异常。

        Args:
            timeout_ms: 等待超时时间（毫秒）。`<0` 表示无限等待，`0` 表示立即检查。

        Returns:
            Optional[BaseException]: 如果任务失败返回异常对象，成功返回 None。

        Raises:
            CancelledError: 如果任务被取消。
            TimeoutError: 如果超时。
            TypeError: 如果 timeout_ms 不是数字类型。

        Example:
            >>> exc = thread.exception()
            >>> if exc:
            ...     print(f"Task failed with: {exc}")
        """
        # 验证 timeout_ms 参数类型
        timeout_ms = _validate_timeout_ms(timeout_ms)

        # 转换为整数毫秒
        # Check if task has exception first (timeout errors should propagate)
        if self._is_finished and self._exception:
            return self._exception
        if self._is_cancelled or self._is_force_stopped:
            raise CancelledError()
        if not self._is_finished:
            if not self.wait(timeout_ms):
                raise TimeoutError()
        # After waiting, check exception first
        if self._exception:
            return self._exception
        if self._is_cancelled or self._is_force_stopped:
            raise CancelledError()
        return self._exception

    def running(self) -> bool:
        """检查任务是否正在运行。

        Returns:
            bool: 如果任务正在执行返回 True。
        """
        if self._is_finished or self._thread_really_finished or self._is_force_stopped:
            return False
        if self._pool_execution:
            return self._pool_running
        if self._use_qt_mode:
            thread = self._thread
            if thread is None:
                return False
            try:
                return thread.isRunning()
            except (RuntimeError, AttributeError):
                return False
        python_thread = self._python_thread
        return python_thread is not None and python_thread.is_alive()

    def done(self) -> bool:
        """检查任务是否已完成。

        Returns:
            bool: 如果任务已完成（成功、失败或取消）返回 True。
        """
        return self._is_finished

    def cancelled(self) -> bool:
        """检查任务是否被取消。

        Returns:
            bool: 如果任务被取消返回 True。
        """
        return self._is_cancelled or (
            self._cancel_requested
            and not self._is_finished
            and self._terminal_exception_on_stop is None
        )

    def wait(self, timeout_ms: float = -1, force_stop: bool = False) -> bool:
        """等待任务完成。

        Args:
            timeout_ms: 超时时间（毫秒）。`<0` 表示无限等待，`0` 表示立即检查。
            force_stop: 如果为 True，超时后强制终止线程；否则优雅退出。

        Returns:
            bool: 如果任务在超时前完成返回 True，否则返回 False。

        Raises:
            TypeError: 如果 timeout_ms 不是数字类型。

        Example:
            >>> if thread.wait(5000):  # 等待5秒
            ...     print("Task completed")
            ... else:
            ...     print("Task still running")
            ...
            >>> # 强制停止模式
            >>> if thread.wait(5000, force_stop=True):
            ...     print("Task completed")
            ... else:
            ...     print("Task was force stopped")
        """
        # 验证 timeout_ms 参数类型
        timeout_ms = _validate_timeout_ms(timeout_ms)

        if not self._started:
            return True

        # 如果线程已经完成，直接返回True
        if self._is_finished or self._thread_really_finished:
            return True

        # 如果线程已被取消或强制停止，返回True
        if self._is_cancelled or self._is_force_stopped:
            return True

        if self._pool_execution:
            if timeout_ms == 0:
                result = self._is_finished
            else:
                app = QApplication.instance()
                on_main = (
                    app is not None
                    and threading.current_thread() == threading.main_thread()
                )
                deadline = (
                    None if timeout_ms < 0
                    else time.monotonic() + timeout_ms / 1000.0
                )
                event = self._ensure_completion_event()
                while not self._is_finished:
                    if deadline is None:
                        slice_seconds = 0.005
                    else:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        slice_seconds = min(0.005, remaining)
                    if event.wait(slice_seconds):
                        break
                    if on_main:
                        app.processEvents()
                result = self._is_finished or self._thread_really_finished
        elif not self._use_qt_mode:
            python_thread = self._python_thread
            if python_thread is None:
                return self._is_finished
            if python_thread is threading.current_thread():
                return self._is_finished
            python_thread.join(None if timeout_ms < 0 else timeout_ms / 1000.0)
            result = not python_thread.is_alive()
        else:
            thread = self._thread
            try:
                if thread is not None and thread.isRunning():
                    app = QApplication.instance()
                    if (
                            app is not None
                            and threading.current_thread() == threading.main_thread()
                    ):
                        result = self._wait_qt_thread_with_events(
                            thread, timeout_ms
                        )
                    elif timeout_ms < 0:
                        result = thread.wait()
                    else:
                        result = thread.wait(max(0, int(timeout_ms)))
                else:
                    result = self._thread_really_finished or self._is_finished
            except Exception:
                result = self._is_finished or self._thread_really_finished

        # 如果等待超时但需要强制停止
        if not result and force_stop:
            self.cancel(force_stop=True)
            result = self._is_finished and (
                self._thread_really_finished or not self.running()
            )

        if result and self._use_qt_mode:
            thread = self._thread
            if thread is not None:
                with contextlib.suppress(RuntimeError, AttributeError):
                    self._thread_really_finished = not thread.isRunning()

        app = QApplication.instance()
        if result and app is not None and threading.current_thread() == threading.main_thread():
            app.processEvents()

        return result

    def _validate_callback(self, callback: Callable, callback_name: str) -> int:
        """验证回调函数的参数数量，返回需要的参数个数"""
        if not callable(callback):
            raise TypeError(f"{callback_name} must be callable")

        try:
            sig = inspect.signature(callback)
        except Exception as e:
            raise ValueError(
                f"Cannot inspect {callback_name} signature: {e}"
            ) from e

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
                f"{callback_name} has required keyword-only parameters: "
                + ", ".join(required_keyword_only)
            )

        # 计算必需参数的数量（没有默认值的参数）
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

        # 纯 *args 回调按单参数回调处理，使其能接收到结果/异常对象。
        if has_var_positional and not positional_params:
            return 1

        if has_var_positional or has_var_keyword:
            return required_param_count

        # Note: For failure_callback, we allow multiple parameters but will only pass the exception
        # The validation should not restrict the parameter count, only ensure proper handling during execution

        return required_param_count

    def _store_result_state(self, result: Any) -> bool:
        """Atomically store a successful terminal result."""
        self._mutex.lock()
        try:
            if self._is_finished:
                return False
            self._result = result
            self._exception = None
            self._is_finished = True
            self._wait_condition.wakeAll()
        finally:
            self._mutex.unlock()
        self._ensure_completion_event().set()
        return True

    def _store_exception_state(self, exception: BaseException) -> bool:
        """Atomically store a failed terminal result, including BaseException."""
        self._mutex.lock()
        try:
            if self._is_finished:
                return False
            self._exception = exception
            self._is_finished = True
            self._wait_condition.wakeAll()
        finally:
            self._mutex.unlock()
        self._ensure_completion_event().set()
        return True

    def _store_stopped_state(self, force_stopped: bool = False) -> bool:
        """Atomically publish cancellation after execution has really stopped."""
        pending_exception = self._terminal_exception_on_stop
        if pending_exception is not None:
            return self._store_exception_state(pending_exception)

        self._mutex.lock()
        try:
            if self._is_finished:
                return False
            self._is_cancelled = True
            self._is_force_stopped = force_stopped
            self._is_finished = True
            self._wait_condition.wakeAll()
        finally:
            self._mutex.unlock()
        self._ensure_completion_event().set()
        return True

    def _claim_internal_completion_callbacks(self):
        """Atomically claim internal completion observers for one-time dispatch."""
        with self._internal_callbacks_lock:
            if self._completion_notified:
                return None
            self._completion_notified = True
            internal_callbacks = list(self._internal_done_callbacks)
            self._internal_done_callbacks.clear()
        return internal_callbacks

    def _run_internal_completion_callbacks(self, callbacks) -> None:
        """Run internal observers before any user-visible notification."""
        for callback in callbacks:
            try:
                callback()
            except BaseException as e:
                print(f"Error in internal completion callback: {e}", file=sys.stderr)

    def _notify_completion(self) -> None:
        """Publish terminal completion exactly once.

        Internal completion observers (thread-pool accounting and
        ``as_completed`` queues) run before user signals so callbacks/slots that
        wait on the pool cannot deadlock against this future's own completion.
        """
        internal_callbacks = self._claim_internal_completion_callbacks()
        if internal_callbacks is None:
            return
        self._run_internal_completion_callbacks(internal_callbacks)
        with contextlib.suppress(BaseException):
            self.finished_signal.emit()

    def _on_finished(self, result: Any) -> None:
        """处理线程完成信号"""
        # STACK OVERFLOW FIX: Prevent recursive re-entry
        # When processEvents() is called, it may trigger queued _on_finished() calls
        # This creates infinite recursion: _on_finished → processEvents → _on_finished...
        if self._in_on_finished or self._cleanup_in_progress:
            return

        if self._is_cancelled or self._is_force_stopped:
            return

        # Set re-entry guard
        self._in_on_finished = True
        try:
            self._on_finished_impl(result)
        finally:
            self._in_on_finished = False

    def _on_finished_impl(self, result: Any) -> None:
        """Internal implementation of _on_finished"""
        self._store_result_state(result)
        self._cleanup_timeout_timer()
        self._dispatch_terminal()

        # STACK OVERFLOW FIX: REMOVED app.processEvents() call
        # Explicit processEvents() causes cascading recursion across multiple instances:
        # Instance A: processEvents() → triggers Instance B: _on_finished() → processEvents() → ...
        # Qt's event loop will naturally process these callbacks without explicit forcing.

    def _schedule_done_callback(
            self, callback: Callable, result: Any, param_count: int
    ) -> None:
        """Schedule one successful callback in the selected backend."""
        app = QApplication.instance()
        if app is not None and self._use_qt_mode:
            if _dispatch_to_main_thread(
                lambda r=result, cb=callback, cp=param_count:
                self._execute_callback_safely(cb, r, cp, "done_callback")
            ):
                return
        self._execute_callback_safely(
            callback, result, param_count, "done_callback"
        )

    def _execute_callback_safely(
            self, callback: Callable, result: Any, param_count: int, callback_name: str
    ) -> None:
        """安全执行回调函数（避免竞态条件）"""
        try:
            if callback and not self._is_cancelled and not self._is_force_stopped:
                self._call_callback_with_result(
                    callback, result, param_count, callback_name
                )
        except BaseException as e:
            print(f"Error in {callback_name}: {e}", file=sys.stderr)

    def _execute_done_callback(self, result: Any) -> None:
        """在主线程中执行完成回调（兼容性方法）"""
        try:
            if self._done_callbacks and not self._is_cancelled and not self._is_force_stopped:
                # Execute all callbacks in order
                with self._callbacks_lock:
                    callbacks_copy = list(self._done_callbacks)
                for callback, callback_params in callbacks_copy:
                    try:
                        self._call_callback_with_result(
                            callback,
                            result,
                            callback_params,
                            "done_callback",
                        )
                    except BaseException as e:
                        print(f"Error in done callback: {e}", file=sys.stderr)
        except BaseException as e:
            print(f"Error executing done callbacks: {e}", file=sys.stderr)

    def _on_error(self, exception: BaseException) -> None:
        """处理线程错误信号"""
        # STACK OVERFLOW FIX: Prevent recursive re-entry
        # Same as _on_finished() - prevent recursion from processEvents()
        if self._in_on_error or self._cleanup_in_progress:
            return

        if self._is_cancelled or self._is_force_stopped:
            return

        # Set re-entry guard
        self._in_on_error = True
        try:
            self._on_error_impl(exception)
        finally:
            self._in_on_error = False

    def _on_error_impl(self, exception: BaseException) -> None:
        """Internal implementation of _on_error"""
        self._store_exception_state(exception)
        self._cleanup_timeout_timer()
        self._dispatch_terminal()

        # STACK OVERFLOW FIX: REMOVED app.processEvents() call
        # Same reasoning as in _on_finished_impl: explicit processEvents() creates
        # cascading cross-instance recursion under high load (1000+ concurrent tasks).
        # Qt's event loop will naturally process these callbacks.

    def _schedule_failure_callback(
            self, callback: Callable, exception: BaseException, param_count: int
    ) -> None:
        """Schedule one failure callback in the selected backend."""
        app = QApplication.instance()
        if app is not None and self._use_qt_mode:
            if _dispatch_to_main_thread(
                lambda exc=exception, cb=callback, cp=param_count:
                self._execute_failure_callback_safely(cb, exc, cp)
            ):
                return
        self._execute_failure_callback_safely(
            callback, exception, param_count
        )

    def _execute_failure_callback(self, exception: BaseException) -> None:
        """在主线程中执行失败回调"""
        try:
            if self._failure_callbacks and not self._is_cancelled and not self._is_force_stopped:
                # Execute all failure callbacks in order
                with self._callbacks_lock:
                    callbacks_copy = list(self._failure_callbacks)
                for callback, callback_params in callbacks_copy:
                    try:
                        # 对于异常回调，总是传递异常对象（如果callback需要的话）
                        if callback_params == 0:
                            callback()
                        else:
                            callback(exception)
                    except BaseException as e:
                        print(f"Error in failure callback: {e}", file=sys.stderr)
        except BaseException as e:
            print(f"Error executing failure callbacks: {e}", file=sys.stderr)

    def _execute_failure_callback_safely(
            self, callback: Callable, exception: BaseException, param_count: int
    ) -> None:
        """安全执行失败回调函数（避免竞态条件）"""
        try:
            if callback and not self._is_cancelled and not self._is_force_stopped:
                # 对于异常回调，总是传递异常对象（如果callback需要的话）
                if param_count == 0:
                    callback()
                else:
                    # 多参数情况：只传递异常作为第一个参数，其他参数使用默认值
                    callback(exception)
        except BaseException as e:
            print(f"Error in failure callback: {e}", file=sys.stderr)

    def _claim_terminal_dispatch(self):
        """Atomically claim the single terminal callback/signal dispatch."""
        self._mutex.lock()
        try:
            if not self._is_finished:
                return None
            if self._exception is not None:
                outcome = "error"
                value = self._exception
            elif self._is_cancelled or self._is_force_stopped:
                outcome = "cancelled"
                value = None
            else:
                outcome = "success"
                value = self._result
        finally:
            self._mutex.unlock()

        with self._callbacks_lock:
            if self._terminal_dispatched:
                return None
            self._terminal_dispatched = True
            self._done_callbacks_dispatched = True
            self._failure_callbacks_dispatched = True
            if outcome == "success":
                callbacks = list(self._done_callbacks)
                self._done_callbacks.clear()
                self._failure_callbacks.clear()
            elif outcome == "error":
                callbacks = list(self._failure_callbacks)
                self._failure_callbacks.clear()
                self._done_callbacks.clear()
            else:
                callbacks = []
                self._done_callbacks.clear()
                self._failure_callbacks.clear()

        return outcome, value, callbacks

    def _dispatch_terminal(self) -> bool:
        """Publish the actual terminal state exactly once."""
        claimed = self._claim_terminal_dispatch()
        if claimed is None:
            return False

        outcome, value, callbacks = claimed

        # Release internal observers (pool slots / as_completed queues) before
        # emitting signals or running user callbacks. User callbacks are allowed
        # to call shutdown(wait=True) or as_completed() without deadlocking.
        internal_callbacks = self._claim_internal_completion_callbacks()
        if internal_callbacks is not None:
            self._run_internal_completion_callbacks(internal_callbacks)

        emit_finished = internal_callbacks is not None
        app = QApplication.instance()
        qt_mode = app is not None and self._use_qt_mode
        on_main = threading.current_thread() == threading.main_thread()

        def emit_signals():
            if outcome == "success":
                with contextlib.suppress(BaseException):
                    self.result_ready_signal.emit(value)
            if emit_finished:
                with contextlib.suppress(BaseException):
                    self.finished_signal.emit()

        def run_callbacks():
            if outcome == "success":
                for callback, callback_params in callbacks:
                    self._execute_callback_safely(
                        callback, value, callback_params, "done_callback"
                    )
            elif outcome == "error":
                for callback, callback_params in callbacks:
                    self._execute_failure_callback_safely(
                        callback, value, callback_params
                    )

        if qt_mode:
            if not on_main:
                # Pool worker thread: emit signals and callbacks in one main
                # thread dispatch instead of one queued event per callback.
                def notify_on_main():
                    emit_signals()
                    run_callbacks()

                if _dispatch_to_main_thread(notify_on_main):
                    if self._thread_really_finished:
                        self._schedule_cleanup()
                    return True
                emit_signals()
                run_callbacks()
            else:
                emit_signals()
                # Batch all callbacks for this terminal transition into a
                # single main-thread timer event.
                if callbacks:
                    if not _dispatch_to_main_thread(run_callbacks):
                        run_callbacks()
        else:
            emit_signals()
            run_callbacks()

        # If the Qt thread already exited before its queued completion signal
        # was delivered, cleanup can now run safely after callbacks are queued.
        if self._thread_really_finished:
            self._schedule_cleanup()
        return True

    def _on_stopped(self) -> None:
        """Publish a cooperative or forced stop after the callable has exited."""
        self._store_stopped_state(force_stopped=self._is_force_stopped)
        self._cleanup_timeout_timer()
        # A timeout is stored as an exception and dispatched as a failure;
        # an explicit cancellation intentionally invokes no user callbacks.
        self._dispatch_terminal()

    def _on_thread_finished(self) -> None:
        """处理线程真正完成的信号 - SECURITY HARDENED"""
        self._thread_really_finished = True

        # Forced termination may prevent the worker from emitting its stopped
        # signal. Finalize a requested cancellation only after Qt confirms the
        # thread has actually exited.
        if self._cancel_requested and not self._is_finished:
            self._on_stopped()

        # CRITICAL FIX: Defer signal disconnection until the queued completion
        # signal has been dispatched. Otherwise cleanup can disconnect the
        # worker before _on_finished() runs and silently drop done callbacks.
        if self._use_qt_mode and QApplication.instance() is not None:
            if self._terminal_dispatched:
                self._schedule_cleanup()
        else:
            self._schedule_cleanup()

    def _schedule_cleanup(self) -> None:
        """Schedule resource cleanup at most once, batching Qt cleanups."""
        if self._cleanup_scheduled:
            return
        self._cleanup_scheduled = True
        app = QApplication.instance()
        if app is not None and self._use_qt_mode:
            if threading.current_thread() == threading.main_thread():
                _enqueue_qt_cleanup(self)
            elif not _dispatch_to_main_thread(
                lambda target=self: _enqueue_qt_cleanup(target)
            ):
                self._perform_delayed_cleanup()
        else:
            self._perform_delayed_cleanup()

    def _perform_delayed_cleanup(self) -> None:
        """Execute cleanup after ensuring _on_finished() has completed"""
        self._cleanup_resources()

    def _wait_qt_thread_with_events(
            self, thread: Optional[QThread], timeout_ms: float
    ) -> bool:
        """Wait for a QThread in short slices while pumping Qt events.

        This keeps the GUI responsive during timeout/force-stop waits and lets
        queued completion signals run instead of freezing the main thread.
        """
        if thread is None:
            return True
        try:
            if not thread.isRunning():
                return True
        except (AttributeError, RuntimeError):
            return True

        deadline = (
            None if timeout_ms < 0 else time.monotonic() + timeout_ms / 1000.0
        )
        app = QApplication.instance()
        pump_events = (
            app is not None
            and threading.current_thread() == threading.main_thread()
        )
        while True:
            if deadline is None:
                slice_ms = 10
            else:
                remaining_ms = (deadline - time.monotonic()) * 1000.0
                if remaining_ms <= 0:
                    try:
                        return not thread.isRunning()
                    except (AttributeError, RuntimeError):
                        return True
                slice_ms = max(1, min(10, int(math.ceil(remaining_ms))))
            started = time.monotonic()
            try:
                if thread.wait(slice_ms):
                    return True
            except (AttributeError, RuntimeError):
                try:
                    return not thread.isRunning()
                except (AttributeError, RuntimeError):
                    return True
            # wait() may return immediately (for example a mocked wait); avoid
            # busy spinning in that case.
            if time.monotonic() - started < 0.001:
                time.sleep(0.001)
            if pump_events:
                app.processEvents()

    def _on_timeout(self) -> None:
        """处理超时 - 触发 TimeoutError 异常"""
        # Atomically arbitrate timeout and explicit cancellation so one cannot
        # overwrite the other's terminal outcome.
        with self._cancel_lock:
            if (
                    self._is_finished
                    or self._is_cancelled
                    or self._is_force_stopped
                    or self._cancel_requested
            ):
                return
            self._terminal_exception_on_stop = TimeoutError(
                "Thread execution timed out"
            )
            self._cancel_requested = True
        worker = self._worker
        if worker is not None:
            worker._should_stop = True

        thread = self._thread
        if self._use_qt_mode and thread is not None and thread.isRunning():
            with contextlib.suppress(Exception):
                thread.requestInterruption()
                stopped = self._wait_qt_thread_with_events(thread, 100)
                if not stopped:
                    warnings.warn(
                        "QThread.terminate() is a last-resort operation and may "
                        "leave application resources inconsistent",
                        RuntimeWarning,
                        stacklevel=2,
                    )
                    thread.terminate()
                    stopped = self._wait_qt_thread_with_events(thread, 1000)
                    if not stopped:
                        print(
                            "Warning: Thread did not terminate after timeout; "
                            "the future remains non-terminal",
                            file=sys.stderr,
                        )
                if stopped:
                    self._on_stopped()
                    self._on_thread_finished()
        elif self._use_qt_mode and not self._is_finished:
            # The Qt timer can race with QThread.finished.  In that window there
            # is no running thread left to emit the stopped signal, so publish
            # the timeout directly instead of leaving the Future pending.
            if thread is None or self._thread_really_finished or not thread.isRunning():
                self._on_stopped()
        # A Python thread cannot be killed safely. Its worker observes
        # _should_stop after the callable returns and publishes TimeoutError
        # then, avoiding a false terminal state while code is still executing.
        # For the standard backend the timeout request is therefore only
        # recorded here; _on_stopped() runs from the worker's stopped path.

    def _call_callback_with_result(
            self, callback: Callable, result: Any, param_count: int, callback_name: str
    ) -> None:
        """根据回调函数的参数数量调用回调，支持返回值解包"""
        if param_count == 0:
            # 无参数回调，不传递任何参数
            callback()
        elif isinstance(result, tuple):
            # 结果是元组，可以解包
            result_count = len(result)
            if result_count == param_count:
                # 参数数量匹配，解包传递
                callback(*result)
            elif param_count == 1:
                # 回调只需要一个参数，传递整个元组
                callback(result)
            else:
                # 参数数量不匹配
                raise ValueError(
                    f"{callback_name} expects {param_count} arguments, "
                    f"but the function returned {result_count} values: {result}"
                )
        elif param_count == 1:
            # 回调需要一个参数，直接传递
            callback(result)
        else:
            # 回调需要多个参数，但结果不是元组
            raise ValueError(
                f"{callback_name} expects {param_count} arguments, "
                f"but the function returned a single value: {result}"
            )

    def _cleanup_timeout_timer(self) -> None:
        """清理超时定时器"""
        python_timer = self._python_timeout_timer
        self._python_timeout_timer = None
        if python_timer is not None:
            with contextlib.suppress(Exception):
                python_timer.cancel()

        timeout_timer = self._timeout_timer
        self._timeout_timer = None
        if timeout_timer is not None:
            with contextlib.suppress(Exception):
                if timeout_timer.isActive():
                    timeout_timer.stop()
            with contextlib.suppress(RuntimeError, TypeError):
                timeout_timer.timeout.disconnect()
            if QApplication.instance() is not None and self._use_qt_mode:
                with contextlib.suppress(RuntimeError, AttributeError):
                    timeout_timer.deleteLater()

    def _clear_callbacks(self) -> None:
        """Fix #2: Clear callback references to break circular refs"""
        with self._callbacks_lock:
            self._done_callbacks.clear()
            self._failure_callbacks.clear()

    def _cleanup_resources(self) -> None:
        """清理资源 - 增强版：支持 force_stop 场景的完善清理"""
        # CRITICAL SECURITY FIX: Prevent concurrent cleanup (deadlock/double-free)
        if not hasattr(self, "_cleanup_lock"):
            return  # Object being destroyed, skip cleanup

        if not self._cleanup_lock.acquire(timeout=1.0):
            print(
                "Warning: Cleanup lock acquisition timed out; cleanup skipped",
                file=sys.stderr,
            )
            return

        try:
            # Re-entry guard: check if cleanup already completed
            if self._cleanup_in_progress:
                return
            self._cleanup_in_progress = True

            # Snapshot and detach references first so concurrent readers never
            # observe a half-cleared object graph.
            worker = getattr(self, "_worker", None)
            thread = getattr(self, "_thread", None)
            self._worker = None
            self._thread = None
            self._python_thread = None

            # 1. 清理超时定时器
            self._cleanup_timeout_timer()

            # 2. 处理 mutex（带超时保护）
            mutex_locked = False
            try:
                if hasattr(self, "_mutex") and self._mutex is not None:
                    try:
                        # Try to lock with timeout to prevent deadlock
                        mutex_locked = self._mutex.tryLock(100)  # 100ms timeout

                        if mutex_locked:
                            if (
                                    hasattr(self, "_wait_condition")
                                    and self._wait_condition is not None
                            ):
                                self._wait_condition.wakeAll()
                        else:
                            # Failed to acquire mutex - log warning but continue cleanup
                            print(
                                "Warning: Failed to acquire mutex during cleanup (possible deadlock avoided)",
                                file=sys.stderr,
                            )
                    except Exception as e:
                        # Mutex operation failed - log but continue
                        print(
                            f"Warning: Mutex operation failed during cleanup: {e}",
                            file=sys.stderr,
                        )
                    finally:
                        if mutex_locked:
                            try:
                                self._mutex.unlock()
                            except Exception as e:
                                # CRITICAL: Unlock failed - this is serious
                                print(
                                    f"CRITICAL: Mutex unlock failed: {e} - potential deadlock",
                                    file=sys.stderr,
                                )
            except Exception as e:
                print(f"Error in mutex cleanup: {e}", file=sys.stderr)

            # 3. 设置完成事件
            with contextlib.suppress(Exception):
                if (
                        hasattr(self, "_completion_event")
                        and self._completion_event is not None
                ):
                    self._ensure_completion_event().set()

            # 4. 断开 worker 信号并清理父级回调引用
            if worker is not None:
                if self._signals_connected:
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore", RuntimeWarning)
                        for signal_name in (
                                "_finished_signal",
                                "_error_signal",
                                "_stopped_signal",
                        ):
                            signal = getattr(worker, signal_name, None)
                            if signal is not None:
                                with contextlib.suppress(RuntimeError, TypeError):
                                    signal.disconnect()

                for callback_name in (
                        "_parent_result_callback",
                        "_parent_error_callback",
                        "_parent_stopped_callback",
                        "_parent_state_result_callback",
                        "_parent_state_error_callback",
                        "_parent_state_stopped_callback",
                ):
                    if hasattr(worker, callback_name):
                        setattr(worker, callback_name, None)

            # 5. 断开 thread 信号
            if thread is not None and self._signals_connected:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", RuntimeWarning)
                    for signal_name in ("started", "finished"):
                        signal = getattr(thread, signal_name, None)
                        if signal is not None:
                            with contextlib.suppress(RuntimeError, TypeError):
                                signal.disconnect()

            # 6. 延迟清理 Qt 对象（仅 Qt 后端拥有这些对象的生命周期）
            # A QApplication may exist while this Future intentionally uses the
            # standard backend (for example, start() called from a worker thread).
            # Only Qt-owned objects may be deferred with deleteLater().
            has_qt_app = QApplication.instance() is not None and self._use_qt_mode
            if has_qt_app:
                if worker is not None:
                    with contextlib.suppress(RuntimeError, AttributeError):
                        worker.deleteLater()
                if thread is not None:
                    with contextlib.suppress(RuntimeError, AttributeError):
                        thread.deleteLater()

            # 7. 清除回调引用（只在 force_stop 时）
            if self._is_force_stopped:
                with self._callbacks_lock:
                    self._done_callbacks.clear()
                    self._failure_callbacks.clear()

        finally:
            # Always release cleanup lock
            with contextlib.suppress(Exception):
                self._cleanup_lock.release()

    class _Worker(QObject):
        """内部工作类"""

        _finished_signal = Signal(object)
        _error_signal = Signal(object)
        _stopped_signal = Signal()

        def __init__(
                self,
                func: Callable,
                args: tuple,
                kwargs: dict,
                initializer: Optional[Callable] = None,
                initargs: tuple = (),
                thread_name: Optional[str] = None,
        ):
            super().__init__()

            self._func = func
            self._args = args
            self._kwargs = kwargs
            self._initializer = initializer
            self._initargs = initargs
            self._should_stop = False
            self._thread_name = thread_name

        def _run(self) -> None:
            """执行工作函数"""
            use_signals = getattr(self, "_use_qt_signals", False)
            try:

                if self._thread_name:
                    QThread.currentThread().setObjectName(self._thread_name)

                if self._should_stop:
                    if use_signals:
                        self._parent_state_stopped_callback()
                        self._stopped_signal.emit()
                    else:
                        self._direct_stopped_callback()
                    return

                if self._initializer:
                    self._initializer(*self._initargs)
                result = self._func(*self._args, **self._kwargs)
                if self._should_stop:
                    if use_signals:
                        self._parent_state_stopped_callback()
                        self._stopped_signal.emit()
                    else:
                        self._direct_stopped_callback()
                elif use_signals:
                    # Store terminal state in the worker thread before the UI
                    # notification is queued. This makes wait()/result()
                    # independent from main-thread event processing.
                    self._parent_state_result_callback(result)
                    self._finished_signal.emit(result)
                else:
                    self._direct_result_callback(result)
            except BaseException as e:
                if self._should_stop:
                    if use_signals:
                        self._parent_state_stopped_callback()
                        self._stopped_signal.emit()
                    else:
                        self._direct_stopped_callback()
                elif use_signals:
                    self._parent_state_error_callback(e)
                    self._error_signal.emit(e)
                else:
                    self._direct_error_callback(e)
            finally:
                if use_signals:
                    # Quit from the actual worker thread; do not depend on a
                    # queued main-thread slot to stop the QThread event loop.
                    QThread.currentThread().quit()

        def _direct_result_callback(self, result):
            """直接结果回调（无Qt应用时使用）"""
            # 这个方法由父类设置
            if hasattr(self, "_parent_result_callback"):
                self._parent_result_callback(result)

        def _direct_error_callback(self, exception):
            """直接错误回调（无Qt应用时使用）"""
            # 这个方法由父类设置
            if hasattr(self, "_parent_error_callback"):
                self._parent_error_callback(exception)

        def _direct_stopped_callback(self):
            """Direct cancellation callback used by the standard backend."""
            if hasattr(self, "_parent_stopped_callback"):
                self._parent_stopped_callback()

    def _set_running_state(self) -> None:
        """设置为运行状态（用于 QThreadPoolExecutor）"""
        self._mutex.lock()
        try:
            self._is_finished = False
            self._is_cancelled = False
        finally:
            self._mutex.unlock()

    def _set_result(self, result: Any) -> None:
        """直接设置结果（用于 QThreadPoolExecutor）"""
        self._mutex.lock()
        try:
            if not self._is_cancelled:
                self._result = result
                self._is_finished = True
                self._wait_condition.wakeAll()
        finally:
            self._mutex.unlock()

        # 设置完成事件（备用同步机制）
        self._ensure_completion_event().set()

        # 发射完成信号
        self.finished_signal.emit()

        # 调用完成回调 - 执行所有回调
        if self._done_callbacks and not self._is_cancelled:
            with self._callbacks_lock:
                callbacks_to_execute = list(self._done_callbacks)
            for callback, callback_params in callbacks_to_execute:
                try:
                    self._call_callback_with_result(
                        callback,
                        result,
                        callback_params,
                        "done_callback",
                    )
                except Exception as e:
                    print(f"Error in done callback: {e}", file=sys.stderr)

    def _set_exception(self, exception: Exception) -> None:
        """直接设置异常（用于 QThreadPoolExecutor）"""
        self._mutex.lock()
        try:
            if not self._is_cancelled:
                self._exception = exception
                self._is_finished = True
                self._wait_condition.wakeAll()
        finally:
            self._mutex.unlock()

        # 设置完成事件（备用同步机制）
        self._ensure_completion_event().set()

        # 发射完成信号
        self.finished_signal.emit()

        # 调用失败回调 - 执行所有回调
        if self._failure_callbacks and not self._is_cancelled:
            with self._callbacks_lock:
                callbacks_to_execute = list(self._failure_callbacks)
            for callback, callback_params in callbacks_to_execute:
                try:
                    # 对于异常回调，总是传递异常对象（如果callback需要的话）
                    if callback_params == 0:
                        callback()
                    else:
                        callback(exception)
                except Exception as e:
                    print(f"Error in failure callback: {e}", file=sys.stderr)
