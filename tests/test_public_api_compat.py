"""公开 API 与常用兼容语义的回归测试。

冻结 ``QThreadWithReturn`` 与 ``QThreadPoolExecutor`` 的公开导出、公开方法签名
（以 ``.omo/evidence/audit-leaks-behavior-perf/api-baseline.txt`` 为准）以及
常用既有用法契约，防止未来破坏性接口改动导致老项目升级需要改代码。
"""

import ast
import inspect
import re
import threading
import time
from concurrent.futures import CancelledError
from pathlib import Path
from typing import Any, Callable

import pytest
from PySide6.QtWidgets import QApplication

import qthreadwithreturn
from qthreadwithreturn import QThreadPoolExecutor, QThreadWithReturn

_BASELINE_PATH = (
    Path(__file__).resolve().parents[1]
    / ".omo"
    / "evidence"
    / "audit-leaks-behavior-perf"
    / "api-baseline.txt"
)

# 从 api-baseline.txt 复制的公开签名快照：即使证据文件缺失，测试仍持续守护公开契约。
_EXPECTED_SIGNATURES: dict[str, str] = {
    "QThreadWithReturn.__init__": (
        "(self, func: Callable, *args, initializer: Optional[Callable] = None, "
        "initargs: tuple = (), thread_name: Optional[str] = None, **kwargs)"
    ),
    "QThreadWithReturn.add_done_callback": "(self, callback: Callable) -> None",
    "QThreadWithReturn.add_exception_callback": "(self, callback: Callable) -> None",
    "QThreadWithReturn.add_failure_callback": "(self, callback: Callable) -> None",
    "QThreadWithReturn.cancel": (
        "(self, force_stop: bool = False, *, _warn_on_terminate: bool = True) -> bool"
    ),
    "QThreadWithReturn.cancelled": "(self) -> bool",
    "QThreadWithReturn.done": "(self) -> bool",
    "QThreadWithReturn.exception": (
        "(self, timeout_ms: float = -1) -> Optional[BaseException]"
    ),
    "QThreadWithReturn.is_stopped": "(self) -> bool",
    "QThreadWithReturn.result": "(self, timeout_ms: float = -1) -> Any",
    "QThreadWithReturn.running": "(self) -> bool",
    "QThreadWithReturn.start": (
        "(self, timeout_ms: float = -1, *, terminate_on_timeout: bool = False) -> None"
    ),
    "QThreadWithReturn.wait": (
        "(self, timeout_ms: float = -1, force_stop: bool = False) -> bool"
    ),
    "QThreadPoolExecutor.__init__": (
        "(self, max_workers: Optional[int] = None, thread_name_prefix: str = '', "
        "initializer: Optional[Callable] = None, initargs: Tuple = (), "
        "max_pending_tasks: Optional[int] = None)"
    ),
    "QThreadPoolExecutor.add_batch_done_callback": "(self, callback: Callable) -> None",
    "QThreadPoolExecutor.add_done_callback": "(self, callback: Callable) -> None",
    "QThreadPoolExecutor.add_exception_callback": "(self, callback: Callable) -> None",
    "QThreadPoolExecutor.add_failure_callback": "(self, callback: Callable) -> None",
    "QThreadPoolExecutor.as_completed": (
        "(fs: Iterable[ForwardRef('QThreadWithReturn')], timeout_ms: float = -1) -> "
        "Iterator[ForwardRef('QThreadWithReturn')]"
    ),
    "QThreadPoolExecutor.shutdown": (
        "(self, wait: bool = False, *, cancel_futures: bool = False, "
        "force_stop: bool = False) -> None"
    ),
    "QThreadPoolExecutor.submit": (
        "(self, fn: Callable, /, *args, **kwargs) -> 'QThreadWithReturn'"
    ),
}

_SIGNAL_NAMES = ("result_ready_signal", "finished_signal")


def _normalize_annotation(text: str) -> str:
    """规范化注解文本，消除 Python 版本间的表示差异。"""
    text = text.strip()
    if text in ("", "<class 'inspect._empty'>"):
        return ""
    class_match = re.fullmatch(r"<class '([^']+)'>", text)
    if class_match:
        text = class_match.group(1)
    text = re.sub(r"\btyping\.", "", text)
    text = re.sub(r"\bcollections\.abc\.", "", text)
    text = re.sub(r"ForwardRef\((['\"])(.*?)\1\)", r"\2", text)
    if (
        len(text) >= 2
        and text[0] == text[-1]
        and text[0] in ("'", '"')
    ):
        text = text[1:-1]
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\s*,\s*", ", ", text)
    text = text.replace("[ ", "[").replace(" ]", "]")
    text = text.replace("( ", "(").replace(" )", ")")
    return text.strip()


def _normalize_default(text: str) -> str:
    """规范化默认值文本，仅压缩空白。"""
    return re.sub(r"\s+", " ", text.strip())


def _annotation_text(annotation: Any) -> str:
    """把 inspect 注解对象转换成可比较的规范文本。"""
    if annotation is inspect.Signature.empty:
        return ""
    if isinstance(annotation, str):
        return _normalize_annotation(annotation)
    return _normalize_annotation(repr(annotation))


def _canonical_signature(signature: inspect.Signature) -> tuple[tuple[Any, ...], str]:
    """把运行期 Signature 转成稳定的可比结构。"""
    params: list[tuple[str, str, str, str]] = []
    for param in signature.parameters.values():
        default = ""
        if param.default is not inspect.Signature.empty:
            default = _normalize_default(repr(param.default))
        params.append(
            (
                param.name,
                param.kind.name,
                _annotation_text(param.annotation),
                default,
            )
        )
    return tuple(params), _annotation_text(signature.return_annotation)


def _canonical_signature_text(signature_text: str) -> tuple[tuple[Any, ...], str]:
    """用 AST 解析基线签名文本，得到与运行期一致的稳定结构。"""
    module = ast.parse("def _probe" + signature_text + ":\n    pass\n")
    func = module.body[0]
    assert isinstance(func, ast.FunctionDef)
    args = func.args
    positional = list(args.posonlyargs) + list(args.args)
    defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
    posonly_count = len(args.posonlyargs)
    params: list[tuple[str, str, str, str]] = []

    def _arg_parts(arg: ast.arg, default: ast.expr | None) -> tuple[str, str, str, str]:
        annotation = (
            _normalize_annotation(ast.unparse(arg.annotation))
            if arg.annotation is not None
            else ""
        )
        default_text = (
            _normalize_default(ast.unparse(default)) if default is not None else ""
        )
        return arg.arg, annotation, default_text

    for index, (arg, default) in enumerate(zip(positional, defaults)):
        name, annotation, default_text = _arg_parts(arg, default)
        kind = "POSITIONAL_ONLY" if index < posonly_count else "POSITIONAL_OR_KEYWORD"
        params.append((name, kind, annotation, default_text))
    if args.vararg is not None:
        name, annotation, default_text = _arg_parts(args.vararg, None)
        params.append((name, "VAR_POSITIONAL", annotation, default_text))
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        name, annotation, default_text = _arg_parts(arg, default)
        params.append((name, "KEYWORD_ONLY", annotation, default_text))
    if args.kwarg is not None:
        name, annotation, default_text = _arg_parts(args.kwarg, None)
        params.append((name, "VAR_KEYWORD", annotation, default_text))
    return_annotation = (
        _normalize_annotation(ast.unparse(func.returns))
        if func.returns is not None
        else ""
    )
    return tuple(params), return_annotation


def _resolve_member(key: str) -> tuple[type[Any], Any]:
    """按 ``类名.成员名`` 解析公开成员。"""
    class_name, member_name = key.split(".", 1)
    classes: dict[str, type[Any]] = {
        "QThreadWithReturn": QThreadWithReturn,
        "QThreadPoolExecutor": QThreadPoolExecutor,
    }
    cls = classes[class_name]
    return cls, getattr(cls, member_name)


def _parse_api_baseline(path: Path) -> dict[str, str]:
    """解析基线证据文件中的公开方法签名条目。"""
    entries: dict[str, str] = {}
    current_class = ""
    section_pattern = re.compile(r"^=== [\w.]+\.(\w+) ===$")
    member_pattern = re.compile(r"^  (\w+)(?: \[(\w+)\])?(?:: )?(.*)$")
    for line in path.read_text(encoding="utf-8").splitlines():
        section = section_pattern.match(line)
        if section:
            current_class = section.group(1)
            continue
        if not current_class:
            continue
        member = member_pattern.match(line)
        if not member:
            continue
        name, kind, signature_text = member.groups()
        if kind not in (None, "method", "staticmethod"):
            continue
        entries[f"{current_class}.{name}"] = signature_text.strip()
    return entries


def _assert_signature_matches(key: str, expected_text: str) -> None:
    """断言目标公开成员的实际签名与给定基线文本一致。"""
    _, member = _resolve_member(key)
    actual = _canonical_signature(inspect.signature(member))
    expected = _canonical_signature_text(expected_text)
    assert actual == expected, (
        f"{key} 公开签名与基线不一致：\n实际: {actual}\n基线: {expected}"
    )


def _wait_for(predicate: Callable[[], bool], timeout_s: float = 5.0) -> bool:
    """在有限时间内泵 Qt 事件直到条件成立。"""
    app = QApplication.instance()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        if app is not None:
            app.processEvents()
        time.sleep(0.005)
    if app is not None:
        app.processEvents()
    return bool(predicate())


def _run_in_standard_backend(action: Callable[[], Any]) -> Any:
    """在非主线程中执行动作，使 QThreadWithReturn 走标准后端。"""

    def runner() -> None:
        try:
            outcome["value"] = action()
        except BaseException as exc:  # 保留断言/异常，交给主线程重新抛出
            outcome["error"] = exc
        finally:
            finished.set()

    outcome: dict[str, Any] = {}
    finished = threading.Event()
    worker = threading.Thread(target=runner, daemon=True)
    worker.start()
    if not finished.wait(5.0):
        raise AssertionError("标准后端测试线程未在 5 秒内完成")
    worker.join(1.0)
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


class TestPublicExportsAndVersion:
    """公开导出与版本号一致性测试。"""

    def test_public_exports_available(self) -> None:
        """包顶层必须导出两个公开类，且 ``__all__`` 与实际导出一致。"""
        assert qthreadwithreturn.QThreadWithReturn is QThreadWithReturn
        assert qthreadwithreturn.QThreadPoolExecutor is QThreadPoolExecutor
        assert hasattr(qthreadwithreturn, "qthread_with_return")
        assert hasattr(qthreadwithreturn, "__version__")

        exported = qthreadwithreturn.__all__
        assert len(exported) == len(set(exported)), "__all__ 不应包含重复项"
        for name in (
            "QThreadWithReturn",
            "QThreadPoolExecutor",
            "qthread_with_return",
            "__version__",
        ):
            assert name in exported, f"__all__ 缺少公开导出 {name}"
            assert hasattr(qthreadwithreturn, name), f"包顶层缺少公开导出 {name}"

    def test_version_matches_pyproject(self) -> None:
        """``__version__`` 必须与 pyproject.toml 中的 project.version 一致。"""
        pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
        content = pyproject.read_text(encoding="utf-8")
        match = re.search(r'^version\s*=\s*"([^"]+)"', content, re.MULTILINE)
        assert match is not None, "pyproject.toml 缺少 project.version"
        assert qthreadwithreturn.__version__ == match.group(1)


class TestPublicSignatures:
    """公开方法签名冻结测试。"""

    @pytest.mark.parametrize("key", sorted(_EXPECTED_SIGNATURES))
    def test_public_signature_matches_frozen_expectation(self, key: str) -> None:
        """实际公开签名必须与冻结的基线快照一致。"""
        _assert_signature_matches(key, _EXPECTED_SIGNATURES[key])

    def test_public_signatures_match_evidence_baseline(self) -> None:
        """当前公开签名必须与证据文件 api-baseline.txt 完全一致。"""
        if not _BASELINE_PATH.exists():
            pytest.skip(f"基线证据文件不存在：{_BASELINE_PATH}")
        parsed = _parse_api_baseline(_BASELINE_PATH)
        for key, expected_text in _EXPECTED_SIGNATURES.items():
            assert key in parsed, f"基线证据文件缺少 {key}"
            _assert_signature_matches(key, parsed[key])

    def test_embedded_baseline_matches_evidence_file(self) -> None:
        """测试内嵌基线必须与证据文件内容保持同步。"""
        if not _BASELINE_PATH.exists():
            pytest.skip(f"基线证据文件不存在：{_BASELINE_PATH}")
        parsed = _parse_api_baseline(_BASELINE_PATH)
        for key, expected_text in _EXPECTED_SIGNATURES.items():
            assert key in parsed, f"基线证据文件缺少 {key}"
            assert _canonical_signature_text(expected_text) == _canonical_signature_text(
                parsed[key]
            ), f"{key} 内嵌基线与证据文件不一致"

    @pytest.mark.parametrize("signal_name", _SIGNAL_NAMES)
    def test_public_signals_exist(self, signal_name: str) -> None:
        """基线列出的公开信号必须存在且可连接、可发射。"""
        assert signal_name in vars(QThreadWithReturn)
        instance = QThreadWithReturn(lambda: None)
        signal_obj = getattr(instance, signal_name)
        assert callable(signal_obj.connect)
        assert callable(signal_obj.emit)


class TestQThreadWithReturnCompatibility:
    """QThreadWithReturn 常用兼容语义测试。"""

    def test_unstarted_wait_and_cancel_compatibility(self) -> None:
        """未启动 ``wait()`` 返回 True 且 ``done()`` 为 False；启动前取消语义不变。"""
        unstarted = QThreadWithReturn(lambda: 1)
        assert unstarted.done() is False
        assert unstarted.wait() is True
        assert unstarted.wait(0) is True
        assert unstarted.done() is False
        assert unstarted.cancelled() is False

        cancelled = QThreadWithReturn(lambda: 1)
        assert cancelled.cancel() is True
        assert cancelled.cancelled() is True
        assert cancelled.done() is True
        assert cancelled.wait(0) is True
        with pytest.raises(CancelledError):
            cancelled.result(0)

    def test_standard_backend_result_and_exception(self) -> None:
        """标准后端任务正常返回结果，异常任务通过 result/exception 暴露。"""

        def scenario() -> None:
            task = QThreadWithReturn(lambda a, b=0: a + b, 2, b=3)
            task.start()
            assert task.result(5000) == 5
            assert task.exception(5000) is None

            def failing() -> None:
                raise ValueError("标准后端异常")

            failed = QThreadWithReturn(failing)
            failed.start()
            with pytest.raises(ValueError, match="标准后端异常"):
                failed.result(5000)
            assert isinstance(failed.exception(5000), ValueError)

        _run_in_standard_backend(scenario)

    def test_standard_backend_callbacks_adapt_arguments_and_failure(self) -> None:
        """标准后端完成/失败回调支持 0/1/多参数自适应并保持注册顺序。"""

        def scenario() -> None:
            done_log: list[Any] = []
            done_finished = threading.Event()
            success = QThreadWithReturn(lambda: (1, 2, 3))

            def no_arg() -> None:
                done_log.append("no_arg")

            def one_arg(value: Any) -> None:
                done_log.append(("one", value))

            def multi_arg(a: int, b: int, c: int) -> None:
                done_log.append(("multi", a, b, c))
                done_finished.set()

            success.add_done_callback(no_arg)
            success.add_done_callback(one_arg)
            success.add_done_callback(multi_arg)
            success.start()
            assert success.result(5000) == (1, 2, 3)
            assert done_finished.wait(5.0), "完成回调未在限定时间内执行"
            assert done_log == ["no_arg", ("one", (1, 2, 3)), ("multi", 1, 2, 3)]

            failure_log: list[Any] = []
            failure_finished = threading.Event()

            def failing() -> None:
                raise RuntimeError("标准后端失败回调")

            failed = QThreadWithReturn(failing)

            def failure_no_arg() -> None:
                failure_log.append("no_arg")

            def failure_one_arg(exc: BaseException) -> None:
                failure_log.append(("exc", type(exc), str(exc)))
                failure_finished.set()

            failed.add_failure_callback(failure_no_arg)
            failed.add_exception_callback(failure_one_arg)
            failed.start()
            with pytest.raises(RuntimeError, match="标准后端失败回调"):
                failed.result(5000)
            assert failure_finished.wait(5.0), "失败回调未在限定时间内执行"
            assert failure_log == [
                "no_arg",
                ("exc", RuntimeError, "标准后端失败回调"),
            ]

        _run_in_standard_backend(scenario)


class TestQThreadPoolExecutorCompatibility:
    """QThreadPoolExecutor 常用兼容语义测试。"""

    def test_submit_result_and_pool_done_callback(self) -> None:
        """池任务 submit/result 可用，池级完成回调触发且无失败回调。"""
        done_events: list[str] = []
        failure_events: list[Any] = []
        pool = QThreadPoolExecutor(max_workers=2)
        try:
            pool.add_done_callback(lambda: done_events.append("done"))
            pool.add_failure_callback(lambda exc: failure_events.append(exc))
            pool.add_failure_callback(lambda: failure_events.append("no_arg"))
            first = pool.submit(lambda value: value * 2, 21)
            second = pool.submit(lambda: "ok")
            assert first.result(5000) == 42
            assert second.result(5000) == "ok"
            assert first.done() is True
            assert second.done() is True
            pool.shutdown(wait=True)
        finally:
            pool.shutdown(wait=False, force_stop=True)
        assert _wait_for(lambda: "done" in done_events), "池级完成回调未触发"
        assert failure_events == []

    def test_pool_failure_callback_reports_exception(self) -> None:
        """池级失败回调支持 0/1 参数并在任务失败时收到异常对象。"""
        received: list[Any] = []
        pool = QThreadPoolExecutor(max_workers=1)
        try:
            pool.add_failure_callback(lambda exc: received.append(exc))
            pool.add_failure_callback(lambda: received.append("no_arg"))

            def failing() -> None:
                raise ValueError("池任务失败")

            future = pool.submit(failing)
            with pytest.raises(ValueError, match="池任务失败"):
                future.result(5000)
            pool.shutdown(wait=True)
        finally:
            pool.shutdown(wait=False, force_stop=True)
        assert _wait_for(lambda: "no_arg" in received), "池级失败回调未触发"
        assert any(
            isinstance(item, ValueError) and str(item) == "池任务失败"
            for item in received
        )

    def test_as_completed_basic_usage(self) -> None:
        """``as_completed`` 按完成顺序产出 Future，支持 timeout_ms 参数。"""
        pool = QThreadPoolExecutor(max_workers=2)
        try:
            futures = [pool.submit(lambda value=index: value) for index in range(3)]
            results = [
                future.result(5000)
                for future in QThreadPoolExecutor.as_completed(
                    futures, timeout_ms=5000
                )
            ]
            assert sorted(results) == [0, 1, 2]
            pool.shutdown(wait=True)
        finally:
            pool.shutdown(wait=False, force_stop=True)
