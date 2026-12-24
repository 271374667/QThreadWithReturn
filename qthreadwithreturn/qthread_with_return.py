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
import heapq
import inspect
import math
import sys
import threading
import time
import warnings
import weakref
from concurrent.futures import CancelledError, TimeoutError
from typing import Callable, Any, Optional

from PySide6.QtCore import QThread, QObject, Signal, QTimer, QMutex, Qt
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


def _qthread_is_running(thread: Optional[QThread]) -> bool:
    if thread is None:
        return False
    try:
        return bool(thread.isRunning())
    except (AttributeError, RuntimeError):
        return False


# 回调签名缓存只保存成功校验的结果，并使用弱引用键避免强持有可调用对象。
# 已绑定方法与普通函数（含未绑定方法）的签名语义不同，使用两张独立缓存表。
_CALLBACK_CACHE_LOCK = threading.RLock()
_CALLBACK_UNBOUND_CACHE = weakref.WeakKeyDictionary()
_CALLBACK_BOUND_CACHE = weakref.WeakKeyDictionary()


class _CallbackSignatureValidator:
    """共享回调签名校验器与弱引用安全缓存。"""

    @staticmethod
    def _resolve_cache_key(
            callback: Callable,
    ) -> Optional[tuple[weakref.WeakKeyDictionary, Any]]:
        """解析可缓存回调的缓存表与弱引用键。

        Args:
            callback: 待校验的回调对象。

        Returns:
            ``(缓存表, 键)`` 二元组；不可缓存对象返回 ``None``。
        """
        if inspect.isfunction(callback):
            return _CALLBACK_UNBOUND_CACHE, callback
        if inspect.ismethod(callback):
            # 绑定方法以 __func__ 为键，不持有绑定实例或方法对象。
            return _CALLBACK_BOUND_CACHE, callback.__func__
        return None

    @staticmethod
    def _count_parameters(
            callback: Callable,
            signature: inspect.Signature,
            callback_name: str,
    ) -> int:
        """按既有规则计算回调需要的参数个数。

        Args:
            callback: 待校验的回调对象。
            signature: ``inspect.signature`` 得到的签名。
            callback_name: 回调名称，用于错误消息。

        Returns:
            回调需要的必需参数个数。

        Raises:
            ValueError: 存在必填 keyword-only 参数时。
        """
        params = list(signature.parameters.values())

        # 仅对未绑定方法剥离 self；普通函数即使首参名为 self 也应接收结果。
        # （已绑定方法的 signature 本身已不含 self。）
        if params and params[0].name == "self" and inspect.isfunction(callback):
            qualname = getattr(callback, "__qualname__", "")
            if "." in qualname and "<locals>" not in qualname:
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

        # Note: failure_callback 允许声明多个参数，但执行时只会传入异常对象；
        # 这里只校验签名合法性与计数，不在此限制参数个数。

        return required_param_count

    @staticmethod
    def validate(callback: Callable, callback_name: str) -> int:
        """校验回调签名并返回所需参数个数，成功结果会被缓存。

        Args:
            callback: 待校验的回调对象。
            callback_name: 回调名称，用于错误消息。

        Returns:
            回调需要的必需参数个数。

        Raises:
            TypeError: 回调不可调用时。
            ValueError: 无法检查签名或存在必填 keyword-only 参数时。
        """
        if not callable(callback):
            raise TypeError(f"{callback_name} must be callable")

        cache: Optional[weakref.WeakKeyDictionary] = None
        cache_key: Any = None
        cache_target = _CallbackSignatureValidator._resolve_cache_key(callback)
        if cache_target is not None:
            candidate_cache, candidate_key = cache_target
            try:
                with _CALLBACK_CACHE_LOCK:
                    cached = candidate_cache.get(candidate_key)
            except TypeError:
                cached = None
            else:
                if cached is not None:
                    return cached
                cache = candidate_cache
                cache_key = candidate_key

        try:
            signature = inspect.signature(callback)
        except Exception as exc:
            raise ValueError(
                f"Cannot inspect {callback_name} signature: {exc}"
            ) from exc

        param_count = _CallbackSignatureValidator._count_parameters(
            callback, signature, callback_name
        )

        if cache is not None:
            try:
                with _CALLBACK_CACHE_LOCK:
                    cache[cache_key] = param_count
            except TypeError:
                # 不可哈希或不可弱引用的键跳过缓存，保持原始校验行为。
                pass

        return param_count

    @staticmethod
    def clear_cache() -> None:
        """清空回调签名缓存（供测试与诊断使用）。"""
        with _CALLBACK_CACHE_LOCK:
            _CALLBACK_UNBOUND_CACHE.clear()
            _CALLBACK_BOUND_CACHE.clear()


class _TimeoutHandle:
    """Cancellable registration in the shared Python timeout scheduler."""

    __slots__ = ("_scheduler", "_key", "_cancelled")

    def __init__(self, scheduler: "_PythonTimeoutScheduler", key: int):
        self._scheduler = scheduler
        self._key = key
        self._cancelled = False

    def cancel(self) -> None:
        if self._cancelled:
            return
        self._cancelled = True
        self._scheduler._cancel(self._key)


class _PythonTimeoutScheduler:
    """A single daemon thread multiplexing timeout callbacks for all futures.

    The previous implementation created one ``threading.Timer`` thread per
    timed future, doubling thread count for concurrent timeouts.  This
    scheduler keeps a min-heap of deadlines and exits its thread when idle.
    """

    def __init__(self) -> None:
        self._condition = threading.Condition(threading.Lock())
        self._heap: list = []
        self._active_keys: set = set()
        self._seq = 0
        self._thread: Optional[threading.Thread] = None

    def schedule(
            self, future: "QThreadWithReturn", delay_seconds: float
    ) -> _TimeoutHandle:
        deadline = time.monotonic() + max(0.0, delay_seconds)
        future_ref = weakref.ref(future)
        with self._condition:
            self._seq += 1
            key = self._seq
            handle = _TimeoutHandle(self, key)
            heapq.heappush(self._heap, (deadline, key, future_ref))
            self._active_keys.add(key)
            self._maybe_compact_locked()
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run,
                    name="QThreadWithReturn-TimeoutScheduler",
                    daemon=True,
                )
                self._thread.start()
            self._condition.notify()
        return handle

    def _cancel(self, key: int) -> None:
        with self._condition:
            was_active = key in self._active_keys
            self._active_keys.discard(key)
            if was_active:
                self._maybe_compact_locked()
                self._condition.notify()

    def _maybe_compact_locked(self) -> None:
        if len(self._heap) > 64 + 2 * len(self._active_keys):
            self._heap = [
                entry for entry in self._heap if entry[1] in self._active_keys
            ]
            heapq.heapify(self._heap)

    def _run(self) -> None:
        while True:
            future: Optional["QThreadWithReturn"] = None
            with self._condition:
                while True:
                    while self._heap and self._heap[0][1] not in self._active_keys:
                        heapq.heappop(self._heap)
                    if not self._heap:
                        self._thread = None
                        return
                    deadline, key, future_ref = self._heap[0]
                    now = time.monotonic()
                    if deadline <= now:
                        heapq.heappop(self._heap)
                        self._active_keys.discard(key)
                        future = future_ref()
                        break
                    self._condition.wait(deadline - now)
            if future is not None:
                try:
                    future._on_timeout()
                except BaseException as exc:
                    print(f"Error in timeout callback: {exc}", file=sys.stderr)


_PYTHON_TIMEOUT_SCHEDULER: Optional[_PythonTimeoutScheduler] = None
_PYTHON_TIMEOUT_SCHEDULER_LOCK = threading.Lock()


def _schedule_python_timeout(
        future: "QThreadWithReturn", delay_seconds: float
) -> _TimeoutHandle:
    global _PYTHON_TIMEOUT_SCHEDULER
    scheduler = _PYTHON_TIMEOUT_SCHEDULER
    if scheduler is None:
        with _PYTHON_TIMEOUT_SCHEDULER_LOCK:
            if _PYTHON_TIMEOUT_SCHEDULER is None:
                _PYTHON_TIMEOUT_SCHEDULER = _PythonTimeoutScheduler()
            scheduler = _PYTHON_TIMEOUT_SCHEDULER
    return scheduler.schedule(future, delay_seconds)


class _MainThreadDispatcher(QObject):
    """Queued callback dispatcher owned by the Qt main thread."""

    _dispatch_signal = Signal(object)

    def __init__(self):
        super().__init__()
        self._dispatch_signal.connect(self._run, Qt.ConnectionType.QueuedConnection)

    def _run(self, fn: Callable[[], None]) -> None:
        try:
            fn()
        except BaseException as exc:
            print(f"Error in main-thread dispatched callback: {exc}", file=sys.stderr)

    def dispatch(self, fn: Callable[[], None]) -> None:
        self._dispatch_signal.emit(fn)


_MAIN_DISPATCHER: Optional[_MainThreadDispatcher] = None
_MAIN_DISPATCHER_APP_ID: Optional[int] = None
_MAIN_DISPATCHER_LOCK = threading.Lock()
_APP_QUIT_HOOK_APP_ID: Optional[int] = None

# Batched Qt cleanup queue: one timer drains cleanup requests for many futures.
_QT_CLEANUP_QUEUE: list = []
_QT_CLEANUP_LOCK = threading.Lock()
_QT_CLEANUP_SCHEDULED: bool = False
_QT_CLEANUP_APP_ID: Optional[int] = None
# 清理失败/锁竞争时的最大重试次数，避免异常情况下无限重试形成风暴。
_MAX_CLEANUP_RETRIES: int = 3


def _on_app_about_to_quit() -> None:
    """Release per-application global state before the Qt app is destroyed."""
    global _MAIN_DISPATCHER, _MAIN_DISPATCHER_APP_ID
    global _APP_QUIT_HOOK_APP_ID, _QT_CLEANUP_APP_ID

    _drain_qt_cleanup_queue()
    with _MAIN_DISPATCHER_LOCK:
        dispatcher = _MAIN_DISPATCHER
        _MAIN_DISPATCHER = None
        _MAIN_DISPATCHER_APP_ID = None
        _APP_QUIT_HOOK_APP_ID = None
    with _QT_CLEANUP_LOCK:
        _QT_CLEANUP_APP_ID = None
    if dispatcher is not None:
        with contextlib.suppress(RuntimeError, AttributeError):
            dispatcher.deleteLater()


def _install_app_quit_hook(app: Any) -> None:
    global _APP_QUIT_HOOK_APP_ID
    app_id = id(app)
    if _APP_QUIT_HOOK_APP_ID == app_id:
        return
    try:
        app.aboutToQuit.connect(
            _on_app_about_to_quit, Qt.ConnectionType.DirectConnection
        )
    except Exception:
        return
    _APP_QUIT_HOOK_APP_ID = app_id


def _enqueue_qt_cleanup(target: "QThreadWithReturn") -> None:
    global _QT_CLEANUP_SCHEDULED, _QT_CLEANUP_APP_ID
    app = QApplication.instance()
    if app is None:
        # The application disappeared before the timer could run.  Clean the
        # target synchronously and drain any stale queued cleanup requests.
        try:
            target._perform_delayed_cleanup()
        except BaseException as exc:
            print(f"Error in batched Qt cleanup: {exc}", file=sys.stderr)
        _drain_qt_cleanup_queue()
        return

    app_id = id(app)
    with _QT_CLEANUP_LOCK:
        if _QT_CLEANUP_APP_ID != app_id:
            # A new QApplication started while an old timer was pending.
            _QT_CLEANUP_APP_ID = app_id
            _QT_CLEANUP_SCHEDULED = False
        _QT_CLEANUP_QUEUE.append(target)
        if _QT_CLEANUP_SCHEDULED:
            return
        _QT_CLEANUP_SCHEDULED = True
    try:
        QTimer.singleShot(0, _drain_qt_cleanup_queue)
    except BaseException:
        with _QT_CLEANUP_LOCK:
            _QT_CLEANUP_SCHEDULED = False
        _drain_qt_cleanup_queue()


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
    global _MAIN_DISPATCHER, _MAIN_DISPATCHER_APP_ID
    app = QApplication.instance()
    if app is None:
        return None
    _install_app_quit_hook(app)
    app_id = id(app)
    if (
            _MAIN_DISPATCHER is not None
            and _MAIN_DISPATCHER_APP_ID == app_id
    ):
        return _MAIN_DISPATCHER
    if threading.current_thread() != threading.main_thread():
        return None
    with _MAIN_DISPATCHER_LOCK:
        app = QApplication.instance()
        if app is None:
            return None
        app_id = id(app)
        if _MAIN_DISPATCHER is None or _MAIN_DISPATCHER_APP_ID != app_id:
            _MAIN_DISPATCHER = _MainThreadDispatcher()
            _MAIN_DISPATCHER_APP_ID = app_id
        return _MAIN_DISPATCHER


def _dispatch_to_main_thread(fn: Callable[[], None]) -> bool:
    """Schedule *fn* on the Qt main thread, returning True when accepted."""
    global _MAIN_DISPATCHER, _MAIN_DISPATCHER_APP_ID
    app = QApplication.instance()
    if app is None:
        return False
    if threading.current_thread() == threading.main_thread():
        try:
            QTimer.singleShot(0, fn)
            return True
        except (RuntimeError, AttributeError, TypeError):
            return False
    dispatcher = _MAIN_DISPATCHER
    if dispatcher is None:
        return False
    try:
        dispatcher.dispatch(fn)
        return True
    except (RuntimeError, AttributeError, TypeError):
        # The dispatcher may outlive a destroyed QApplication.
        with _MAIN_DISPATCHER_LOCK:
            if _MAIN_DISPATCHER is dispatcher:
                _MAIN_DISPATCHER = None
                _MAIN_DISPATCHER_APP_ID = None
        return False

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
        self._func: Optional[Callable] = func
        self._args: tuple = args
        self._kwargs: dict = kwargs
        self._initializer: Optional[Callable] = initializer
        self._initargs: tuple = initargs
        self._thread_name: Optional[str] = thread_name

        # 线程相关
        self._thread: Optional[QThread] = None
        self._python_thread: Optional[threading.Thread] = None
        self._worker: Optional[Any] = None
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
        self._pool_callable_started: bool = False
        self._pool_connection: Optional[Callable[[], None]] = None
        self._pool_managed: bool = False
        self._pool_on_callable_returned: Optional[Callable[[], None]] = None

        # 超时管理
        self._timeout_timer: Optional[QTimer] = None
        self._python_timeout_timer: Optional[Any] = None
        self._terminate_on_timeout: bool = False

        # 线程同步
        self._mutex: QMutex = QMutex()

        # 备用同步机制（用于无Qt应用时）- 延迟初始化以避免PySide6导入钩子递归
        self._completion_event: Optional[threading.Event] = None
        self._completion_event_lock: threading.Lock = threading.Lock()
        # 终态派发完成事件：仅非 Qt 同步回调后端使用，在用户回调执行完后置位；
        # Qt 模式保留既有异步递送契约，不额外分配事件对象。
        self._terminal_dispatch_event: Optional[threading.Event] = None
        # 当前正在执行本任务终态回调的线程标识，用于识别回调内部重入 wait()。
        self._terminal_dispatch_thread_id: Optional[int] = None
        # 池任务可调用所在的 worker 线程标识，用于避免 worker 内 wait() 自锁。
        self._pool_worker_thread_id: Optional[int] = None

        # Internal completion observers are used by QThreadPoolExecutor.  They
        # deliberately do not rely on Qt signal delivery, so the standard
        # Python backend also works when no Qt application/event loop exists.
        self._internal_done_callbacks: list[Callable[[], None]] = []
        self._internal_callbacks_lock: threading.Lock = threading.Lock()

        # 信号连接状态跟踪
        self._signals_connected: bool = False
        # 保存本库建立的连接对象，清理时只断开自己建立的连接，
        # 避免无参 disconnect() 误删 thread.finished -> worker.deleteLater。
        self._thread_started_connection: Optional[Any] = None
        self._thread_finished_connection: Optional[Any] = None

        # SECURITY FIX: Cleanup re-entry protection
        self._cleanup_in_progress: bool = False
        self._cleanup_scheduled: bool = False
        self._cleanup_done: bool = False
        self._cleanup_retry_count: int = 0
        self._cleanup_lock: threading.Lock = threading.Lock()
        self._cleanup_state_lock: threading.Lock = threading.Lock()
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

    def _ensure_terminal_dispatch_event(self) -> threading.Event:
        """延迟初始化终态派发完成事件（复用完成事件锁，避免每实例额外锁）。"""
        with self._completion_event_lock:
            if self._terminal_dispatch_event is None:
                self._terminal_dispatch_event = threading.Event()
            return self._terminal_dispatch_event

    def _mark_terminal_dispatch_complete(self) -> None:
        """标记非 Qt 同步终态回调已执行完成。"""
        self._ensure_terminal_dispatch_event().set()

    def _is_terminal_dispatch_complete(self) -> bool:
        """返回终态派发完成事件是否已置位。"""
        with self._completion_event_lock:
            event = self._terminal_dispatch_event
        return event is not None and event.is_set()

    def _result_state_visible_to_current_thread(self) -> bool:
        """判断当前线程是否可在不早于终态派发的前提下读取终态结果。"""
        if not self._is_finished:
            return False
        if self._use_qt_mode:
            # Qt 用户回调按文档化契约异步递到主线程。
            return True
        if self._thread_really_finished or self._is_terminal_dispatch_complete():
            return True
        # 终态回调内部重入 result()/exception() 时不可等待自身派发完成。
        return self._terminal_dispatch_thread_id == threading.get_ident()

    def _wait_for_terminal_dispatch(
            self,
            timeout_ms: float,
            started_at: Optional[float] = None,
    ) -> bool:
        """等待非 Qt 同步终态回调派发完成；Qt 模式直接视为可返回。"""
        if self._use_qt_mode:
            return True
        if self._is_terminal_dispatch_complete():
            return True
        if timeout_ms == 0:
            return False
        dispatch_event = self._ensure_terminal_dispatch_event()
        if timeout_ms < 0:
            return dispatch_event.wait(None)
        if started_at is None:
            started_at = time.monotonic()
        remaining = (
            timeout_ms / 1000.0 - (time.monotonic() - started_at)
        )
        return dispatch_event.wait(max(0.0, remaining))

    def _wait_without_joinable_thread(self, timeout_ms: float) -> bool:
        """在无可用真实 python 线程可 join 时等待任务终态与回调派发完成。

        覆盖 start() 进行中（后端模式尚未发布）与 _fail_start() 中 python
        线程尚未真正启动的竞态：不能对未启动线程调用 join()，否则会抛
        RuntimeError；改为等待完成事件，非 Qt 后端继续等待同步回调派发完成。
        有限超时在派发完成前到期时返回 False，不再把逻辑完成误报为等待完成。
        """
        if timeout_ms == 0:
            return self._is_finished
        wait_timeout = None if timeout_ms < 0 else timeout_ms / 1000.0
        started_at = time.monotonic()
        state_ready = self._ensure_completion_event().wait(wait_timeout)
        if not state_ready:
            return False
        if self._use_qt_mode:
            # Qt 模式用户回调异步递到主线程：逻辑完成即可返回。
            return self._is_finished or self._thread_really_finished
        if not self._wait_for_terminal_dispatch(timeout_ms, started_at):
            return False
        return self._is_finished or self._thread_really_finished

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
        if call_now and call_exception is not None:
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
        # 在同一临界区内完成取消标记置位与“尚未启动”判定，避免 start()
        # 在锁外窗口重置 _cancel_requested 导致取消被静默清除。
        cancel_before_start = False
        with self._cancel_lock:
            if self._is_finished or self._thread_really_finished or self._cancel_requested:
                return False
            self._cancel_requested = True
            if not self._started:
                self._started = True
                cancel_before_start = True

        # Futures are one-shot. Cancelling before start is a terminal state.
        # 锁外发布状态并派发终态，绝不在持锁期间运行用户回调。
        if cancel_before_start:
            self._store_stopped_state()
            self._dispatch_terminal()
            # 终态派发完成后调度清理，释放未启动任务仍持有的闭包与参数。
            self._schedule_cleanup()
            return True

        # Pool-managed futures execute on persistent worker threads. A graceful
        # cancel is published after the callable returns; force_stop publishes
        # the cancellation immediately and lets the worker discard the result
        # (the shared worker thread is never terminated).
        if self._pool_execution:
            if force_stop and not self._is_finished:
                self._store_stopped_state(force_stopped=True)
                self._dispatch_terminal()
                # 可调用尚未开始且可能已被移出就绪队列的任务不会走到
                # _finish_pool_execution()，需在终态派发后主动调度清理；
                # 已开始的调用仍由 worker 返回后的 _finish_pool_execution()
                # 清理，避免运行期间清空其 _func/_args。
                if not self._pool_callable_started:
                    self._schedule_cleanup()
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
                    self._thread_really_finished = True
                    self._store_stopped_state(force_stopped=False)
                    self._dispatch_terminal()
                    self._schedule_cleanup()
                    return self.cancelled()

                with contextlib.suppress(AttributeError, RuntimeError):
                    thread.quit()
                    if self._wait_qt_thread_with_events(thread, 200):
                        self._thread_really_finished = True
                        self._store_stopped_state(force_stopped=False)
                        self._dispatch_terminal()
                        self._schedule_cleanup()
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
                    self._thread_really_finished = True
                    self._store_stopped_state(force_stopped=True)
                    self._dispatch_terminal()
                    self._schedule_cleanup()

        return self.cancelled()

    def _cancel_pool_claimed_before_start(self) -> bool:
        """Cancel a pool-claimed future whose callable has not started yet.

        Used by ``QThreadPoolExecutor.shutdown(cancel_futures=True)`` for tasks
        that were moved to the executor's ready queue but not yet picked up by
        a worker.  The shared worker must never be terminated.
        """
        # 与 _execute_pool_task 共用同一把 _cancel_lock：先判定再置位，
        # 保证“取消已开始还是任务已开始”只能有一个先手。
        with self._cancel_lock:
            if self._is_finished or self._pool_callable_started:
                return False
            self._cancel_requested = True
        self._store_stopped_state(force_stopped=False)
        self._dispatch_terminal()
        # 终态派发完成后调度清理，释放被取消任务仍持有的闭包与参数。
        self._schedule_cleanup()
        return True

    def start(
            self,
            timeout_ms: float = -1,
            *,
            terminate_on_timeout: bool = False,
    ) -> None:
        """启动线程执行任务。

        Args:
            timeout_ms: 超时时间（毫秒）。`<0` 表示无超时，`0` 表示以最小
                定时器延迟（约 1ms）立即触发超时检查。
            terminate_on_timeout: 仅 Qt 后端有效。默认 ``False``：超时只请求
                协作中断并在可调用返回后发布 ``TimeoutError``，绝不调用
                ``QThread.terminate()``。显式设为 ``True`` 时才启用危险的
                ``terminate()`` 最后手段（可能造成 CPython/Qt 状态不一致）。

        Raises:
            RuntimeError: 如果线程已在运行。
            TypeError: 如果 timeout_ms 或 terminate_on_timeout 类型错误。

        Note:
            超时默认是协作式的。非协作的 Python 可调用会继续运行到自然返回，
            在此期间 Future 保持非终态。
        """
        # 验证 timeout_ms 参数类型
        timeout_ms = _validate_timeout_ms(timeout_ms)
        if not isinstance(terminate_on_timeout, bool):
            raise TypeError(
                "terminate_on_timeout must be a bool, got "
                f"{type(terminate_on_timeout).__name__}"
            )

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
            self._terminate_on_timeout = terminate_on_timeout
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
            worker = self._Worker(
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
        self._worker = worker

        # 设置直接回调方法（用于无Qt应用时）
        worker._parent_result_callback = self._on_finished
        worker._parent_error_callback = self._on_error
        worker._parent_stopped_callback = self._on_stopped
        worker._parent_state_result_callback = self._store_result_state
        worker._parent_state_error_callback = self._store_exception_state
        worker._parent_state_stopped_callback = self._store_stopped_state
        with self._cancel_lock:
            if self._cancel_requested:
                worker._should_stop = True

        use_qt_mode = (
            app is not None
            and threading.current_thread() == threading.main_thread()
        )
        self._use_qt_mode = use_qt_mode
        worker._use_qt_signals = use_qt_mode

        try:
            if use_qt_mode:
                _ensure_main_dispatcher()
                thread = QThread()
                self._thread = thread
                if self._thread_name:
                    thread.setObjectName(self._thread_name)
                # 将worker移动到线程中（只在Qt模式下）
                worker.moveToThread(thread)
                # 有Qt应用，使用正常的信号连接

                self._thread_started_connection = thread.started.connect(
                    worker._run, Qt.ConnectionType.QueuedConnection
                )
                worker._finished_signal.connect(
                    self._on_finished, Qt.ConnectionType.QueuedConnection
                )
                worker._error_signal.connect(
                    self._on_error, Qt.ConnectionType.QueuedConnection
                )
                worker._stopped_signal.connect(
                    self._on_stopped, Qt.ConnectionType.QueuedConnection
                )
                self._thread_finished_connection = thread.finished.connect(
                    self._on_thread_finished, Qt.ConnectionType.QueuedConnection
                )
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
                thread.start()
            else:
                # 没有Qt应用，使用标准线程
                def run_worker():
                    try:
                        worker._run()
                    finally:
                        self._thread_really_finished = True
                        # 在标准线程模式下也要调用清理
                        self._on_thread_finished()

                # 使用共享超时调度器，而不是为每个任务创建一个 Timer 线程。
                if timeout_ms >= 0:
                    self._python_timeout_timer = _schedule_python_timeout(
                        self, max(0.001, timeout_ms / 1000.0)
                    )

                # 启动工作线程
                self._python_thread = threading.Thread(
                    target=run_worker,
                    daemon=False,
                    name=self._thread_name,
                )
                self._python_thread.start()
        except BaseException as exc:
            self._fail_start(exc)
            # 失败异常会连同 traceback 被 Future 保存，清空栈帧中的 worker
            # 局部引用，避免 traceback 长期持有 worker 对象与大参数。
            worker = None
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
        self._pool_worker_thread_id = threading.get_ident()
        # 原子地检查终态/取消请求并置位“可调用已开始”，避免取消线程在
        # 检查与置位之间插入后任务仍被执行；状态发布在锁外进行。
        with self._cancel_lock:
            stopped_before_start = self._is_finished or self._cancel_requested
            if not stopped_before_start:
                self._pool_callable_started = True
        if stopped_before_start:
            self._on_stopped()
            return
        result: Any = None
        error: Optional[BaseException] = None
        try:
            result = self._func(*self._args, **self._kwargs)
        except BaseException as exc:
            error = exc
        finally:
            # Let the pool mark the worker available for scheduling the next
            # task as soon as the callable itself returns, before callbacks
            # and terminal notifications are dispatched.
            marker = self._pool_on_callable_returned
            self._pool_on_callable_returned = None
            if marker is not None:
                with contextlib.suppress(BaseException):
                    marker()
        if error is not None:
            if self._is_finished or self._cancel_requested:
                self._on_stopped()
            else:
                self._on_error(error)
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
        self._pool_worker_thread_id = None
        self._thread_really_finished = True
        with contextlib.suppress(BaseException):
            self._perform_delayed_cleanup()

    def _fail_start(self, exception: BaseException) -> None:
        """Publish an infrastructure failure from ``start()`` exactly once."""
        thread = self._thread
        thread_still_running = False
        if thread is not None:
            with contextlib.suppress(Exception):
                if thread.isRunning():
                    thread.requestInterruption()
                    thread.quit()
                    thread_still_running = not thread.wait(1000)

        if not self._is_finished:
            self._on_error_impl(exception)
        # 终态错误回调派发完成后再发布“真实完成”标记，避免其他线程的
        # wait() 在启动失败错误回调执行完之前提前返回。
        self._thread_really_finished = not thread_still_running
        if not thread_still_running:
            self._perform_delayed_cleanup()
        # If the thread is still running, keep references alive: deleting a
        # running QThread is fatal. When signals are connected,
        # _on_thread_finished() will schedule cleanup after it exits.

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
        # Check exception first to allow timeout errors to propagate correctly.
        # 非 Qt 后端必须等终态回调派发完成才可返回，避免 late callback 竞争；
        # timeout_ms==0 保持既有“立即状态检查”兼容语义。
        if (
                self._is_finished
                and (
                    self._result_state_visible_to_current_thread()
                    or timeout_ms == 0
                )
        ):
            app = QApplication.instance()
            if app is not None and threading.current_thread() == threading.main_thread():
                thread = self._thread
                if self._use_qt_mode and thread is not None:
                    with contextlib.suppress(RuntimeError, AttributeError):
                        self._wait_qt_thread_with_events(thread, 100)
                self._cleanup_timeout_timer()
                app.processEvents()
            if self._exception is not None:
                raise self._exception
            if self._is_cancelled or self._is_force_stopped:
                raise CancelledError()
            return self._result

        app = QApplication.instance()
        on_main_thread = threading.current_thread() == threading.main_thread()
        if app is None or not on_main_thread:
            # No Qt event loop needs pumping: wait directly on the completion
            # event instead of polling with sleeps; 非 Qt 后端继续等待终态派发完成。
            wait_timeout = None if timeout_ms < 0 else timeout_ms / 1000.0
            started_at = time.monotonic()
            if not self._is_finished:
                if not self._ensure_completion_event().wait(wait_timeout):
                    raise TimeoutError()
            if not self._wait_for_terminal_dispatch(timeout_ms, started_at):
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
            if (
                    not self._use_qt_mode
                    and self._is_finished
                    and not self._is_terminal_dispatch_complete()
                    and self._terminal_dispatch_thread_id
                    != threading.get_ident()
            ):
                dispatch_event = self._ensure_terminal_dispatch_event()
                while not dispatch_event.is_set():
                    if deadline is None:
                        slice_seconds = 0.005
                    else:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError()
                        slice_seconds = min(0.005, remaining)
                    if dispatch_event.wait(slice_seconds):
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
        if self._exception is not None:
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
        if (
                self._is_finished
                and self._exception is not None
                and (
                    self._result_state_visible_to_current_thread()
                    or timeout_ms == 0
                )
        ):
            return self._exception
        if self._is_cancelled or self._is_force_stopped:
            raise CancelledError()
        if not self._is_finished:
            if not self.wait(timeout_ms):
                raise TimeoutError()
        elif (
                timeout_ms != 0
                and not self._result_state_visible_to_current_thread()
        ):
            if not self._wait_for_terminal_dispatch(timeout_ms):
                raise TimeoutError()
        # After waiting, check exception first
        if self._exception is not None:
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

    def is_stopped(self) -> bool:
        """检查底层执行是否已经真正停止。

        与 ``cancelled()`` 不同，本方法反映已请求/已发布的取消是否已经落到
        真实执行层：

        - 标准 Python 后端仅在后台线程退出后返回 True；
        - Qt 后端仅在 QThread 退出/被强制终止后返回 True；
        - 线程池托管任务仅在 worker 中该可调用返回后返回 True（即使
          ``force_stop`` 已提前把 Future 标记为取消）。

        Returns:
            bool: 任务底层执行已停止（或从未启动即已被取消）返回 True。
        """
        if not self._started:
            return False
        if self._pool_execution:
            if self._thread_really_finished:
                return True
            # A pending/claimed task that was terminalized before its callable
            # ever started is already stopped.
            if self._is_finished and not self._pool_callable_started:
                return True
            return False
        if self._thread_really_finished:
            return True
        if self._use_qt_mode:
            thread = self._thread
            if thread is not None:
                try:
                    return not thread.isRunning()
                except (RuntimeError, AttributeError):
                    pass
        else:
            python_thread = self._python_thread
            if python_thread is not None:
                return not python_thread.is_alive()
        return self._is_finished and not self.running()

    def wait(self, timeout_ms: float = -1, force_stop: bool = False) -> bool:
        """等待任务完成。

        Args:
            timeout_ms: 超时时间（毫秒）。`<0` 表示无限等待，`0` 表示立即检查。
            force_stop: 如果为 True，超时后强制终止线程；否则优雅退出。

        Returns:
            bool: 如果任务在超时前完成返回 True，否则返回 False。
            为保持向后兼容，尚未启动的 Future 会立即返回 True（此时
            ``done()`` 仍为 False）。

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

        # 只有真实线程退出后才可直接返回；标准后端在逻辑完成后仍需等待
        # 终态回调派发结束（由下方 join 保证）。
        if self._thread_really_finished:
            return True

        # Qt 模式下用户回调通过主线程事件循环异步派发，逻辑完成即可返回。
        if self._is_finished and self._use_qt_mode:
            return True

        # 如果线程已被取消或强制停止，返回True
        if self._is_cancelled or self._is_force_stopped:
            return True

        current_thread_id = threading.get_ident()
        # 任务自身终态回调/池 worker 线程内重入 wait() 时不能等待自身完成事件，
        # 直接按当前已发布的完成状态返回，避免自等待死锁。
        if self._terminal_dispatch_thread_id == current_thread_id:
            return self._is_finished or self._thread_really_finished
        if (
                self._pool_execution
                and self._pool_worker_thread_id == current_thread_id
        ):
            return self._is_finished or self._thread_really_finished

        if self._pool_execution:
            if timeout_ms == 0:
                result = self._is_finished
            else:
                app = QApplication.instance()
                on_main = (
                    app is not None
                    and threading.current_thread() == threading.main_thread()
                )
                event = self._ensure_completion_event()
                if not on_main:
                    # 非 Qt 主线程无需泵事件，直接阻塞等待完成事件；
                    # 非 Qt 回调在池 worker 内同步执行，还需等待终态派发完成。
                    wait_timeout = (
                        None if timeout_ms < 0 else timeout_ms / 1000.0
                    )
                    started_at = time.monotonic()
                    state_ready = event.wait(wait_timeout)
                    if (
                            state_ready
                            and not self._use_qt_mode
                            and not self._is_terminal_dispatch_complete()
                    ):
                        dispatch_event = self._ensure_terminal_dispatch_event()
                        if timeout_ms < 0:
                            dispatch_event.wait(None)
                        else:
                            remaining = wait_timeout - (
                                time.monotonic() - started_at
                            )
                            dispatch_event.wait(max(0.0, remaining))
                else:
                    deadline = (
                        None if timeout_ms < 0
                        else time.monotonic() + timeout_ms / 1000.0
                    )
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
                        if app is not None:
                            app.processEvents()
                    if (
                            not self._use_qt_mode
                            and self._is_finished
                            and not self._is_terminal_dispatch_complete()
                    ):
                        dispatch_event = self._ensure_terminal_dispatch_event()
                        while not dispatch_event.is_set():
                            if deadline is None:
                                slice_seconds = 0.005
                            else:
                                remaining = deadline - time.monotonic()
                                if remaining <= 0:
                                    break
                                slice_seconds = min(0.005, remaining)
                            if dispatch_event.wait(slice_seconds):
                                break
                            if app is not None:
                                app.processEvents()
                if self._use_qt_mode:
                    result = self._is_finished or self._thread_really_finished
                else:
                    result = self._is_finished and (
                        self._thread_really_finished
                        or self._is_terminal_dispatch_complete()
                    )
        elif not self._use_qt_mode:
            python_thread = self._python_thread
            if python_thread is None or python_thread.ident is None:
                # 典型场景为 start() 后端模式尚未发布，或 _fail_start() 中
                # threading.Thread.start() 失败留下未启动线程：不可 join。
                return self._wait_without_joinable_thread(timeout_ms)
            if python_thread is threading.current_thread():
                return self._is_finished
            try:
                python_thread.join(
                    None if timeout_ms < 0 else timeout_ms / 1000.0
                )
            except RuntimeError:
                # 线程尚未真正启动时退回事件等待，保持 wait() 不抛 RuntimeError。
                return self._wait_without_joinable_thread(timeout_ms)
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
        """验证回调函数的参数数量，返回需要的参数个数。"""
        return _CallbackSignatureValidator.validate(callback, callback_name)

    def _store_result_state(self, result: Any) -> bool:
        """Atomically store a successful terminal result.

        若超时已被先声明（``_terminal_exception_on_stop`` 非空），必须发布该
        TimeoutError 终态并返回，保证先声明的终态胜出且 Future 不会悬挂。
        """
        # 统一锁序：_cancel_lock -> _mutex；持锁期间不获取回调锁、不派发回调、
        # 不做阻塞等待。
        with self._cancel_lock:
            pending_timeout = self._terminal_exception_on_stop
            self._mutex.lock()
            try:
                if self._is_finished:
                    return False
                if pending_timeout is not None:
                    self._exception = pending_timeout
                else:
                    self._result = result
                    self._exception = None
                self._is_finished = True
            finally:
                self._mutex.unlock()
        self._ensure_completion_event().set()
        return True

    def _store_exception_state(self, exception: BaseException) -> bool:
        """Atomically store a failed terminal result, including BaseException."""
        # 与结果存储保持同一锁序；若超时已先声明，则以超时异常为准。
        with self._cancel_lock:
            pending_timeout = self._terminal_exception_on_stop
            self._mutex.lock()
            try:
                if self._is_finished:
                    return False
                self._exception = (
                    pending_timeout if pending_timeout is not None else exception
                )
                self._is_finished = True
            finally:
                self._mutex.unlock()
        self._ensure_completion_event().set()
        return True

    def _store_stopped_state(self, force_stopped: bool = False) -> bool:
        """Atomically publish cancellation after execution has really stopped."""
        # 在 _cancel_lock 内读取 pending timeout，再按同一锁序进入 _mutex。
        with self._cancel_lock:
            pending_exception = self._terminal_exception_on_stop
            self._mutex.lock()
            try:
                if self._is_finished:
                    return False
                if pending_exception is not None:
                    self._exception = pending_exception
                else:
                    self._is_cancelled = True
                    self._is_force_stopped = force_stopped
                self._is_finished = True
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
                    # 多参数签名缺少的必需位置参数用 None 占位，避免注册
                    # 成功却在运行期必然 TypeError；推荐 failure callback
                    # 仅声明 0 或 1 个参数。
                    padding = (None,) * max(0, param_count - 1)
                    callback(exception, *padding)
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
        # 整个终态派发（内部观察者 + 用户回调）都视为“当前线程内重入”，
        # 使内部回调调用 result()/exception() 时不会等待自身派发完成。
        self._terminal_dispatch_thread_id = threading.get_ident()
        try:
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
                self._terminal_dispatch_thread_id = threading.get_ident()
                try:
                    if outcome == "success":
                        for callback, callback_params in callbacks:
                            self._execute_callback_safely(
                                callback, value, callback_params, "done_callback"
                            )
                    elif outcome == "error" and isinstance(value, BaseException):
                        for callback, callback_params in callbacks:
                            self._execute_failure_callback_safely(
                                callback, value, callback_params
                            )
                finally:
                    self._terminal_dispatch_thread_id = None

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
                self._mark_terminal_dispatch_complete()

            # If the Qt thread already exited before its queued completion signal
            # was delivered, cleanup can now run safely after callbacks are queued.
            if self._thread_really_finished:
                self._schedule_cleanup()
            return True
        finally:
            self._terminal_dispatch_thread_id = None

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
        with self._cleanup_state_lock:
            if self._cleanup_scheduled or self._cleanup_done:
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

    def _schedule_cleanup_retry(self) -> None:
        """在锁竞争或清理异常后安排有限次数的重试。"""
        with self._cleanup_state_lock:
            if self._cleanup_done:
                return
            if self._cleanup_retry_count >= _MAX_CLEANUP_RETRIES:
                print(
                    "Warning: Cleanup retry limit reached; giving up.",
                    file=sys.stderr,
                )
                return
            self._cleanup_retry_count += 1

        def retry() -> None:
            self._schedule_cleanup()

        app = QApplication.instance()
        if app is not None and self._use_qt_mode:
            def schedule_qt_retry() -> None:
                try:
                    QTimer.singleShot(50, retry)
                except (RuntimeError, AttributeError, TypeError):
                    retry()

            if threading.current_thread() == threading.main_thread():
                schedule_qt_retry()
            elif not _dispatch_to_main_thread(schedule_qt_retry):
                retry()
        else:
            timer = threading.Timer(0.05, retry)
            timer.daemon = True
            timer.start()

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
            if pump_events and app is not None:
                app.processEvents()

    def _on_timeout(self) -> None:
        """处理超时 - 触发 TimeoutError 异常。

        默认行为是协作式取消：请求中断并在可调用自然返回后发布
        ``TimeoutError``，不调用 ``QThread.terminate()``。只有显式
        ``start(..., terminate_on_timeout=True)`` 才启用最后的强杀手段。
        """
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
        # 离开 _cancel_lock 后才执行可能阻塞的线程等待与事件泵。
        worker = self._worker
        if worker is not None:
            worker._should_stop = True

        if not self._use_qt_mode:
            # A Python thread cannot be killed safely. Its worker observes
            # _should_stop after the callable returns and publishes TimeoutError
            # then, avoiding a false terminal state while code is still running.
            return

        thread = self._thread
        if self._terminate_on_timeout:
            if _qthread_is_running(thread):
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
            elif not self._is_finished:
                self._on_stopped()
            return

        # Cooperative timeout path (default): request interruption, give a
        # short grace window while pumping Qt events, but never terminate a
        # Python thread. If the callable ignores the request, the worker
        # publishes TimeoutError once it naturally returns.
        if thread is not None:
            with contextlib.suppress(Exception):
                thread.requestInterruption()
        if _qthread_is_running(thread):
            stopped = self._wait_qt_thread_with_events(thread, 100)
            if stopped:
                self._on_stopped()
                self._on_thread_finished()
        elif not self._is_finished:
            # The Qt timer can race with QThread.finished. In that window there
            # is no running thread left to emit the stopped signal, so publish
            # the timeout directly instead of leaving the Future pending.
            if (
                    thread is None
                    or self._thread_really_finished
                    or not _qthread_is_running(thread)
            ):
                self._on_stopped()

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

    def _cleanup_resources(self) -> None:
        """清理资源 - 增强版：支持 force_stop 场景的完善清理"""
        # CRITICAL SECURITY FIX: Prevent concurrent cleanup (deadlock/double-free)
        if not hasattr(self, "_cleanup_lock"):
            return  # Object being destroyed, skip cleanup

        if not self._cleanup_lock.acquire(timeout=1.0):
            print(
                "Warning: Cleanup lock acquisition timed out; cleanup will retry",
                file=sys.stderr,
            )
            with contextlib.suppress(Exception):
                with self._cleanup_state_lock:
                    if not self._cleanup_done:
                        self._cleanup_scheduled = False
                self._schedule_cleanup_retry()
            return

        completed = False
        cleanup_failed = False
        try:
            # Re-entry/completion guard: cleanup is idempotent.
            if self._cleanup_done or self._cleanup_in_progress:
                return
            self._cleanup_in_progress = True
            try:
                # 先快照 worker/thread，但暂不从父对象摘除；若后续步骤抛
                # 异常，重试仍可拿到它们完成剩余的断开与删除步骤。
                worker = getattr(self, "_worker", None)
                thread = getattr(self, "_thread", None)

                # 终态之后尽早释放父对象持有的任务闭包、参数与初始化器引用，
                # 避免大对象一直跟随着 Future 存活。
                self._func = None
                self._args = ()
                self._kwargs = {}
                self._initializer = None
                self._initargs = ()
                if worker is not None:
                    # 即使 worker 的 C++ 对象已销毁或删除被抑制，也要清空其
                    # 任务引用，避免大参数/闭包残留。
                    with contextlib.suppress(BaseException):
                        worker._func = None
                        worker._args = ()
                        worker._kwargs = {}
                        worker._initializer = None
                        worker._initargs = ()

                # 1. 清理超时定时器
                self._cleanup_timeout_timer()

                # 2. 设置完成事件
                with contextlib.suppress(Exception):
                    if (
                            hasattr(self, "_completion_event")
                            and self._completion_event is not None
                    ):
                        self._ensure_completion_event().set()

                # 3. 断开 worker 信号并清理父级回调引用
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

                # 4. 只断开本库自己建立的 started/finished 连接，避免无参
                # disconnect() 误删用户或其他连接。注意：对真实且已结束/运行中
                # 的 QThread，主线程此时调用 QObject.disconnect 会与工作线程正在
                # 发射 finished 的 Qt 锁/GIL 形成间歇死锁；这些连接会随
                # worker/thread 对象销毁由 Qt 自动断开，因此只在从未启动（不可能
                # 并发发射信号）或非 QThread 替身对象上显式断开。
                if thread is not None and self._signals_connected:
                    can_disconnect_safely = True
                    if isinstance(thread, QThread):
                        try:
                            can_disconnect_safely = (
                                    not thread.isRunning()
                                    and not thread.isFinished()
                            )
                        except (RuntimeError, AttributeError):
                            can_disconnect_safely = False
                    if can_disconnect_safely:
                        for connection in (
                                self._thread_started_connection,
                                self._thread_finished_connection,
                        ):
                            if connection is not None:
                                with contextlib.suppress(RuntimeError, TypeError):
                                    QObject.disconnect(connection)
                    self._thread_started_connection = None
                    self._thread_finished_connection = None
                    self._signals_connected = False

                # 5. 延迟清理 Qt 对象（仅 Qt 后端拥有这些对象的生命周期）
                # A QApplication may exist while this Future intentionally uses the
                # standard backend (for example, start() called from a worker thread).
                # Only Qt-owned objects may be deferred with deleteLater().
                has_qt_app = QApplication.instance() is not None and self._use_qt_mode
                if has_qt_app:
                    # 只有非 QThread 替身/不可探测对象沿用旧的 deleteLater 契约；
                    # 真实的 QThread 亲和 worker（已结束、被 terminate 或从未启动）
                    # 不在这里盲目 deleteLater：主线程事后投递的 DeferredDelete
                    # 永远不会被已退出的线程事件循环处理（F1 泄漏）；而在工作线程
                    # 内处理 Python QObject 的延迟销毁又会与主线程抢 GIL，导致
                    # moveToThread()/wait() 间歇死锁。由父对象释放引用让 Python
                    # 包装对象安全析构并释放 C++ 对象即可。
                    skip_worker_delete_later = False
                    if thread is not None and isinstance(thread, QThread):
                        try:
                            thread_running = thread.isRunning()
                            thread_finished = thread.isFinished()
                        except (RuntimeError, AttributeError):
                            thread_running = False
                            thread_finished = False
                        if not thread_running:
                            run_completed = bool(
                                getattr(worker, "_run_completed", False)
                            )
                            # 正常完成（run_completed=True）或从未启动：跳过
                            # deleteLater，由引用释放回收；被 terminate 的线程
                            # 未跑完 _run，保留 deleteLater 将所有权交给 Qt，
                            # 避免解释器退出时跨线程析构已终止线程的 QObject。
                            skip_worker_delete_later = (
                                run_completed or not thread_finished
                            )
                    if worker is not None and not skip_worker_delete_later:
                        with contextlib.suppress(RuntimeError, AttributeError):
                            worker.deleteLater()
                    if thread is not None and not (
                            isinstance(thread, QThread)
                            and _qthread_is_running(thread)
                    ):
                        with contextlib.suppress(RuntimeError, AttributeError):
                            thread.deleteLater()

                # 6. 清除回调引用（只在 force_stop 时）
                if self._is_force_stopped:
                    with self._callbacks_lock:
                        self._done_callbacks.clear()
                        self._failure_callbacks.clear()

                # 所有清理步骤成功后再摘除父对象引用；若中途失败，重试仍能
                # 拿到 worker/thread 完成剩余断开、回调清理与延迟删除步骤。
                self._worker = None
                self._thread = None
                self._python_thread = None
                completed = True
            finally:
                self._cleanup_in_progress = False
                if completed:
                    # 无论清理是由 _schedule_cleanup() 还是直接调用触发，
                    # 完成后都标记为已调度，保持两个标志状态一致。
                    with self._cleanup_state_lock:
                        self._cleanup_done = True
                        self._cleanup_scheduled = True
        except BaseException:
            cleanup_failed = True
            raise
        finally:
            # 先释放清理锁，再安排重试，避免重试回调在持锁时重入清理。
            with contextlib.suppress(Exception):
                self._cleanup_lock.release()
            if cleanup_failed:
                with contextlib.suppress(Exception):
                    with self._cleanup_state_lock:
                        if not self._cleanup_done:
                            self._cleanup_scheduled = False
                self._schedule_cleanup_retry()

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
            self._run_completed: bool = False
            self._thread_name = thread_name
            self._use_qt_signals: bool = False
            self._parent_result_callback: Optional[Callable] = None
            self._parent_error_callback: Optional[Callable] = None
            self._parent_stopped_callback: Optional[Callable] = None
            self._parent_state_result_callback: Optional[Callable] = None
            self._parent_state_error_callback: Optional[Callable] = None
            self._parent_state_stopped_callback: Optional[Callable] = None

        def _emit_stopped(self, use_signals: bool) -> None:
            if use_signals:
                if self._parent_state_stopped_callback is not None:
                    self._parent_state_stopped_callback()
                self._stopped_signal.emit()
            else:
                self._direct_stopped_callback()

        def _run(self) -> None:
            """执行工作函数"""
            use_signals = self._use_qt_signals
            try:

                if self._thread_name:
                    QThread.currentThread().setObjectName(self._thread_name)

                if self._should_stop:
                    self._emit_stopped(use_signals)
                    return

                if self._initializer:
                    self._initializer(*self._initargs)
                result = self._func(*self._args, **self._kwargs)
                if self._should_stop:
                    self._emit_stopped(use_signals)
                elif use_signals:
                    # Store terminal state in the worker thread before the UI
                    # notification is queued. This makes wait()/result()
                    # independent from main-thread event processing.
                    if self._parent_state_result_callback is not None:
                        self._parent_state_result_callback(result)
                    self._finished_signal.emit(result)
                else:
                    self._direct_result_callback(result)
            except BaseException as e:
                if self._should_stop:
                    self._emit_stopped(use_signals)
                elif use_signals:
                    if self._parent_state_error_callback is not None:
                        self._parent_state_error_callback(e)
                    self._error_signal.emit(e)
                else:
                    self._direct_error_callback(e)
            finally:
                try:
                    if use_signals:
                        # Quit from the actual worker thread; do not depend on a
                        # queued main-thread slot to stop the QThread event loop.
                        QThread.currentThread().quit()
                finally:
                    # 结果/错误/停止信号已发出后立即清空任务引用，让闭包与
                    # 大参数尽早释放；即使 worker 因强杀未能销毁也不再持有负载。
                    self._func = None
                    self._args = ()
                    self._kwargs = {}
                    self._initializer = None
                    self._initargs = ()
                    self._run_completed = True

        def _direct_result_callback(self, result):
            """直接结果回调（无Qt应用时使用）"""
            # 这个方法由父类设置
            if self._parent_result_callback is not None:
                self._parent_result_callback(result)

        def _direct_error_callback(self, exception):
            """直接错误回调（无Qt应用时使用）"""
            # 这个方法由父类设置
            if self._parent_error_callback is not None:
                self._parent_error_callback(exception)

        def _direct_stopped_callback(self):
            """Direct cancellation callback used by the standard backend."""
            if self._parent_stopped_callback is not None:
                self._parent_stopped_callback()
