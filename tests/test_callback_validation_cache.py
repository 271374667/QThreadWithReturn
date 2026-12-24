"""回调签名校验缓存与池/独立校验一致性回归测试。"""

import functools
import gc
import inspect
import weakref
from unittest.mock import patch

import pytest

from qthreadwithreturn import QThreadPoolExecutor, QThreadWithReturn
from qthreadwithreturn import qthread_with_return


def _reset_callback_cache() -> None:
    """清空回调签名缓存，避免用例之间相互污染。"""
    validator = getattr(qthread_with_return, "_CallbackSignatureValidator", None)
    if validator is not None:
        validator.clear_cache()
    else:
        for attr in ("_CALLBACK_UNBOUND_CACHE", "_CALLBACK_BOUND_CACHE"):
            cache = getattr(qthread_with_return, attr, None)
            if cache is not None:
                cache.clear()


@pytest.fixture(autouse=True)
def _isolated_callback_cache():
    """每个用例前后都清空共享缓存。"""
    _reset_callback_cache()
    yield
    _reset_callback_cache()


def _dual_scope_callback(self):
    """模块级普通函数，同时被挂到类属性以复用为绑定方法。"""
    return self


class _DualScopeOwner:
    """用同一函数对象同时提供未绑定与已绑定两种校验形态。"""

    callback = _dual_scope_callback


def _counting_signature(monkeypatch):
    """包装 inspect.signature 并返回调用记录列表。"""
    calls = []
    original = inspect.signature

    def counting_signature(obj, *args, **kwargs):
        # 只记录次数，避免测试自身通过列表强引用被校验对象。
        calls.append(1)
        return original(obj, *args, **kwargs)

    monkeypatch.setattr(
        qthread_with_return.inspect, "signature", counting_signature
    )
    return calls


def test_signature_validation_result_is_cached_for_repeated_function(monkeypatch):
    calls = _counting_signature(monkeypatch)
    future = QThreadWithReturn(lambda: 1)

    def callback(result):
        return result

    assert future._validate_callback(callback, "done_callback") == 1
    assert future._validate_callback(callback, "done_callback") == 1
    assert len(calls) == 1

    class Worker:
        def method(self, result):
            return result

    worker = Worker()
    assert future._validate_callback(worker.method, "done_callback") == 1
    assert future._validate_callback(worker.method, "done_callback") == 1
    assert len(calls) == 2

    pool = QThreadPoolExecutor(max_workers=1)
    try:
        assert pool._validate_callback(callback, "failure_callback") == 1
        assert pool._validate_callback(worker.method, "failure_callback") == 1
    finally:
        pool.shutdown(wait=True)
    assert len(calls) == 2


def test_bound_method_signature_cache_does_not_retain_instance(monkeypatch):
    calls = _counting_signature(monkeypatch)

    class Listener:
        def on_done(self, result):
            return result

    listener = Listener()
    listener_ref = weakref.ref(listener)
    future = QThreadWithReturn(lambda: 1)

    assert future._validate_callback(listener.on_done, "done_callback") == 1
    assert len(calls) == 1
    del listener
    gc.collect()

    assert listener_ref() is None

    other = Listener()
    assert future._validate_callback(other.on_done, "done_callback") == 1
    assert len(calls) == 1


def test_pool_failure_callback_with_self_parameter_receives_exception():
    failures = []

    def callback(self):
        failures.append(self)

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)
        try:
            pool.add_failure_callback(callback)
            future = pool.submit(lambda: 1 / 0)
            with pytest.raises(ZeroDivisionError):
                future.result(timeout_ms=2000)
        finally:
            pool.shutdown(wait=True)

    assert len(failures) == 1
    assert isinstance(failures[0], ZeroDivisionError)


def test_invalid_callbacks_still_raise_expected_errors(monkeypatch):
    future = QThreadWithReturn(lambda: 1)

    with pytest.raises(TypeError) as type_error:
        future.add_done_callback("not-callable")
    assert str(type_error.value) == "done_callback must be callable"

    class ProblematicCallable:
        def __call__(self):
            pass

        @property
        def __signature__(self):
            raise ValueError("Signature error")

    with pytest.raises(ValueError) as inspect_error:
        future.add_done_callback(ProblematicCallable())
    assert str(inspect_error.value) == (
        "Cannot inspect done_callback signature: Signature error"
    )

    calls = _counting_signature(monkeypatch)

    def invalid_keyword_only(result, *, required):
        return result, required

    for _ in range(2):
        with pytest.raises(ValueError) as keyword_error:
            future.add_done_callback(invalid_keyword_only)
        assert str(keyword_error.value) == (
            "done_callback has required keyword-only parameters: required"
        )
    # 校验失败不得进入缓存：两次都重新反射签名。
    assert len(calls) == 2

    with patch("PySide6.QtWidgets.QApplication.instance", return_value=None):
        pool = QThreadPoolExecutor(max_workers=1)
        try:
            with pytest.raises(TypeError) as pool_type_error:
                pool.add_failure_callback("not-callable")
            assert str(pool_type_error.value) == (
                "failure_callback must be callable"
            )

            with pytest.raises(ValueError) as pool_error:
                pool.add_failure_callback(lambda first, second: None)
            assert str(pool_error.value) == (
                "failure_callback must accept 0 or 1 parameter, "
                "but 2 parameters were detected"
            )
        finally:
            pool.shutdown(wait=True)


def test_pure_varargs_and_multiple_parameter_rules_preserved():
    future = QThreadWithReturn(lambda: 1)

    def pure_varargs(*args):
        return args

    def pure_varargs_with_optional_kwonly(*args, flag=False):
        return args, flag

    def pure_varkw(**kwargs):
        return kwargs

    def varargs_with_required(first, *args):
        return first, args

    def varargs_with_default(first=0, *args):
        return first, args

    def mixed_defaults(first, second=2, third=3):
        return first, second, third

    def two_required(first, second):
        return first, second

    def varkw_with_required(first, **kwargs):
        return first, kwargs

    assert future._validate_callback(pure_varargs, "done_callback") == 1
    assert (
        future._validate_callback(
            pure_varargs_with_optional_kwonly, "done_callback"
        )
        == 1
    )
    assert future._validate_callback(pure_varkw, "done_callback") == 0
    assert future._validate_callback(
        varargs_with_required, "done_callback"
    ) == 1
    assert future._validate_callback(
        varargs_with_default, "done_callback"
    ) == 0
    assert future._validate_callback(mixed_defaults, "done_callback") == 1
    assert future._validate_callback(two_required, "done_callback") == 2
    assert future._validate_callback(
        varkw_with_required, "done_callback"
    ) == 1

    pool = QThreadPoolExecutor(max_workers=1)
    try:
        assert pool._validate_callback(pure_varargs, "failure_callback") == 1
    finally:
        pool.shutdown(wait=True)


def test_shared_function_bound_and_unbound_cache_slots_are_separate():
    future = QThreadWithReturn(lambda: 1)
    owner = _DualScopeOwner()

    # 模块级普通函数未被剥离 self，必需参数为 1。
    assert future._validate_callback(
        _DualScopeOwner.callback, "done_callback"
    ) == 1
    # 绑定方法由 inspect.signature 去掉 self，必需参数为 0。
    assert future._validate_callback(owner.callback, "done_callback") == 0

    _reset_callback_cache()

    assert future._validate_callback(owner.callback, "done_callback") == 0
    assert future._validate_callback(
        _DualScopeOwner.callback, "done_callback"
    ) == 1


def test_callable_instance_and_partial_skip_cache(monkeypatch):
    calls = _counting_signature(monkeypatch)
    future = QThreadWithReturn(lambda: 1)

    class CallableInstance:
        def __call__(self, result):
            return result

    instance = CallableInstance()
    assert future._validate_callback(instance, "done_callback") == 1
    assert future._validate_callback(instance, "done_callback") == 1
    assert len(calls) == 2

    partial = functools.partial(lambda first, second: first + second, 1)
    assert future._validate_callback(partial, "done_callback") == 1
    assert future._validate_callback(partial, "done_callback") == 1
    assert len(calls) == 4


def test_dead_function_entries_are_dropped_from_weak_cache():
    future = QThreadWithReturn(lambda: 1)
    refs = []

    for index in range(5):
        def callback(result=index):
            return result

        assert future._validate_callback(callback, "done_callback") == 0
        refs.append(weakref.ref(callback))
        del callback

    gc.collect()

    assert all(ref() is None for ref in refs)
    cache = getattr(qthread_with_return, "_CALLBACK_UNBOUND_CACHE", {})
    assert len(cache) == 0
