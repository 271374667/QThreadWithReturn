---
title: QThreadWithReturn
description: 带返回值的 Qt 线程类，提供类似 concurrent.futures.Future 的 API
---

# QThreadWithReturn

`QThreadWithReturn` 是一个带返回值的 Qt 线程类，提供类似 `concurrent.futures.Future` 的 API，支持在 Qt 线程中执行函数并获取返回值。

## 类概述

```python
class QThreadWithReturn(QObject):
    """带返回值的 Qt 线程类"""
```

### 主要特性

- **返回值支持**：可以获取线程执行函数的返回值
- **灵活回调机制**：支持无参数、单参数、多参数的回调函数
- **超时控制**：支持设置任务执行超时时间
- **优雅取消**：支持优雅取消和强制终止
- **双模式运行**：自动检测 Qt 应用环境，支持 Qt 和标准线程模式
- **Qt 集成**：Qt 模式下自动处理事件循环，支持信号槽机制
- **标准模式**：无 Qt 应用时使用标准 Python 线程机制
- **线程安全**：提供线程安全的状态管理
- **内存安全**：自动管理线程生命周期，防止内存泄漏

### 信号

| 信号                  | 参数     | 描述                             |
| --------------------- | -------- | -------------------------------- |
| `finished_signal`     | 无       | 任务完成时发射（不论成功或失败） |
| `result_ready_signal` | `object` | 任务成功完成时发射，携带结果     |

## 构造函数

```python
def __init__(
    self,
    func: Callable,
    *args,
    initializer: Optional[Callable] = None,
    initargs: tuple = (),
    thread_name: Optional[str] = None,
    **kwargs,
)
```

创建一个新的 QThreadWithReturn 实例。

### 参数

| 参数          | 类型                 | 默认值 | 描述                               |
| ------------- | -------------------- | ------ | ---------------------------------- |
| `func`        | `Callable`           | 必需   | 要在线程中执行的可调用对象         |
| `*args`       | `tuple`              | -      | 传递给 `func` 的位置参数           |
| `initializer` | `Optional[Callable]` | `None` | 每个工作线程启动时调用的初始化函数 |
| `initargs`    | `tuple`              | `()`   | 传递给 `initializer` 的参数元组    |
| `thread_name` | `Optional[str]`      | `None` | 线程名称，用于调试和日志记录       |
| `**kwargs`    | `dict`               | -      | 传递给 `func` 的关键字参数         |

### 示例

```python
# 基本用法
def compute_square(x):
    return x * x

thread = QThreadWithReturn(compute_square, 5)

# 带关键字参数
def greet(name, message="Hello"):
    return f"{message}, {name}!"

thread = QThreadWithReturn(greet, "Alice", message="Hi")

# 带初始化器
def init_worker():
    print("Worker thread initialized")

thread = QThreadWithReturn(
    compute_square, 10,
    initializer=init_worker,
    thread_name="SquareCalculator"
)
```

## 运行模式

`QThreadWithReturn` 支持两种运行模式，会自动检测当前环境：

### Qt 模式
当存在 Qt 应用程序时（`QApplication.instance()` 不为 `None`）：
- 使用 Qt 的 `QThread` 和信号槽机制
- Qt 后端回调通过 `QTimer.singleShot(0, ...)` 在主线程中执行；标准后端回调在完成线程中执行
- 支持 Qt 事件循环集成，不会阻塞 UI
- 线程终止时自动调用 `deleteLater()`

### 标准模式
当不存在 Qt 应用程序时：
- 使用标准 Python `threading.Thread`
- 回调函数直接在当前线程中执行
- 使用 `threading.Event()` 进行同步
- 线程正常结束，无需特殊清理

## 主要方法

### start()

```python
def start(self, timeout_ms: float = -1, *, terminate_on_timeout: bool = False) -> None
```

启动线程执行任务。

#### 参数

| 参数                   | 类型    | 默认值  | 描述                                                                 |
| ---------------------- | ------- | ------- | -------------------------------------------------------------------- |
| `timeout_ms`           | `float` | `-1`    | 超时时间（毫秒）。`<0` 表示无超时，`0` 表示以约 1ms 最小延迟立即触发 |
| `terminate_on_timeout` | `bool`  | `False` | 仅 Qt 后端有效。默认 `False` 为协作式超时（不调用 `QThread.terminate()`）；显式设为 `True` 才启用危险的 `terminate()` 最后手段 |

#### 异常

- `RuntimeError`：如果线程已在运行
- `TypeError`：如果 `timeout_ms` 不是数字类型，或 `terminate_on_timeout` 不是 `bool`
- `ValueError`：如果 `timeout_ms` 不是有限数值

#### 说明

**默认（`terminate_on_timeout=False`）是协作式超时**：Qt 后端只调用 `requestInterruption()` 请求中断并短暂等待（等待期间保持事件循环响应），不会调用 `QThread.terminate()`；若可调用未在宽限期内返回，Future 保持非终态，待可调用自然返回后由 worker 发布 `TimeoutError`。标准 Python 后端无法安全终止线程：超时请求会先被记录，待可调用返回后由 worker 发布 `TimeoutError`，期间 Future 不会被提前标记完成。

**只有显式 `terminate_on_timeout=True`** 时，Qt 后端才会在请求中断并等待后，以 `QThread.terminate()` 作为最后手段强制结束线程（强杀前发出 `RuntimeWarning`；若强杀后线程仍未退出，Future 保持非终态）。`QThread.terminate()` 是危险操作，可能导致资源泄漏、锁未释放或 CPython/Qt 状态不一致，请仅在确需强制终止且可接受这些风险时使用。

#### 示例

```python
thread = QThreadWithReturn(long_running_task)

# 无超时启动
thread.start()

# 5秒超时启动
thread.start(timeout_ms=5000)

# 立即超时（1毫秒）
thread.start(timeout_ms=1)
```

### result()

```python
def result(self, timeout_ms: float = -1) -> Any
```

获取任务执行结果。阻塞直到任务完成；在 Qt 主线程调用时会分片等待并持续处理事件循环，避免界面冻结。

#### 参数

| 参数         | 类型  | 默认值 | 描述                                     |
| ------------ | ----- | ------ | ---------------------------------------- |
| `timeout_ms` | `float` | `-1`   | 等待超时时间（毫秒）。`<0` 表示无限等待，`0` 表示立即检查 |

#### 返回值

- `Any`：任务的返回值

#### 异常

- `CancelledError`：如果任务被取消
- `TimeoutError`：如果超时
- `Exception`：任务执行时抛出的异常
- `TypeError`：如果 `timeout_ms` 不是数字类型
- `ValueError`：如果 `timeout_ms` 不是有限数值

#### 示例

```python
thread = QThreadWithReturn(lambda: "Hello World")
thread.start()

try:
    # 无限等待结果
    result = thread.result()
    print(result)  # 输出: Hello World
    
    # 5秒超时等待
    result = thread.result(timeout_ms=5000)
    
except TimeoutError:
    print("任务超时")
except Exception as e:
    print(f"任务失败: {e}")
```

### exception()

```python
def exception(self, timeout_ms: float = -1) -> Optional[BaseException]
```

获取任务执行时抛出的异常。

#### 参数

| 参数         | 类型  | 默认值 | 描述                                     |
| ------------ | ----- | ------ | ---------------------------------------- |
| `timeout_ms` | `float` | `-1`   | 等待超时时间（毫秒）。`<0` 表示无限等待，`0` 表示立即检查 |

#### 返回值

- `Optional[BaseException]`：如果任务失败返回异常对象，成功返回 `None`

#### 异常

- `CancelledError`：如果任务被取消
- `TimeoutError`：如果超时
- `TypeError`：如果 `timeout_ms` 不是数字类型
- `ValueError`：如果 `timeout_ms` 不是有限数值

#### 示例

```python
def failing_task():
    raise ValueError("Something went wrong")

thread = QThreadWithReturn(failing_task)
thread.start()

try:
    exc = thread.exception()
    if exc:
        print(f"任务失败: {type(exc).__name__}: {exc}")
    else:
        print("任务成功完成")
except TimeoutError:
    print("等待超时")
```

### cancel()

```python
def cancel(self, force_stop: bool = False) -> bool
```

取消线程执行。

#### 参数

| 参数         | 类型   | 默认值  | 描述                                          |
| ------------ | ------ | ------- | --------------------------------------------- |
| `force_stop` | `bool` | `False` | 如果为 `True`，强制终止线程；否则尝试优雅退出 |

#### 返回值

- `bool`：如果成功取消返回 `True`，如果线程已完成返回 `False`

#### 说明

- **优雅取消（`force_stop=False`）**：标记停止请求并设置 worker 停止标志；Qt 模式还会调用 `QThread.requestInterruption()`。长时间运行的可调用可通过 `QThread.currentThread().isInterruptionRequested()` 检查中断请求以尽早退出；可调用返回后发布取消终态。
- **强制终止（`force_stop=True`）**：Qt 模式下先请求中断并短暂等待（等待期间继续处理事件循环），仍未停止时调用 `thread.quit()` 等待，仍无法停止时调用 `QThread.terminate()` **强制结束线程**并发出 `RuntimeWarning`。`terminate()` 是危险的强杀操作，可能导致资源泄漏、锁未释放或进程状态不一致，仅在紧急情况下使用；若强杀后线程仍未退出，Future 保持非终态。
- 标准 Python 模式无法强杀线程，取消会在可调用返回后发布；线程池托管任务共享 worker 不会被强杀，`force_stop=True` 会立即发布取消终态，底层可调用可能仍在运行。
- 如果任务在线程退出前已经正常完成，`cancel(force_stop=True)` 返回 `False` 并保留成功结果，不会将成功任务标记为已取消

#### 示例

```python
thread = QThreadWithReturn(long_running_task)
thread.start()

# 优雅取消
success = thread.cancel()
if success:
    print("任务已优雅取消")

# 强制终止
success = thread.cancel(force_stop=True)
if success:
    print("任务已强制终止")
```

### is_stopped()

```python
def is_stopped(self) -> bool
```

检查底层执行是否已经真正停止。

与 `cancelled()` 的区别：`cancelled()` 可能在停止请求被接受或 `force_stop`
提前发布取消终态时为 `True`，而 `is_stopped()` 仅在真实执行已退出后返回
`True`：

- 标准 Python 后端：后台线程退出后返回 `True`；
- Qt 后端：QThread 退出或被强制终止后返回 `True`；
- 线程池托管任务：worker 中的可调用返回后返回 `True`。

未启动且未取消的 Future 返回 `False`；启动前直接被取消的 Future 视为已停止。

### wait()

```python
def wait(self, timeout_ms: float = -1, force_stop: bool = False) -> bool
```

等待任务完成。

#### 参数

| 参数         | 类型   | 默认值  | 描述                                            |
| ------------ | ------ | ------- | ----------------------------------------------- |
| `timeout_ms` | `float` | `-1`    | 超时时间（毫秒）。`<0` 表示无限等待，`0` 表示立即检查 |
| `force_stop` | `bool` | `False` | 如果为 `True`，超时后强制终止线程；否则优雅退出 |

#### 返回值

- `bool`：如果任务在超时前完成返回 `True`，否则返回 `False`
- 为保持向后兼容，尚未启动的 Future 会立即返回 `True`（此时 `done()` 仍为 `False`）

#### 异常

- `TypeError`：如果 `timeout_ms` 不是数字类型
- `ValueError`：如果 `timeout_ms` 不是有限数值

#### 说明

- `timeout_ms` 单位为毫秒：`<0` 无限等待，`0` 立即检查。
- 标准后端与线程池非 Qt 后端在返回前会等待终态回调派发完成；Qt 后端的用户回调经主线程事件循环异步派发，`wait()` 在逻辑完成时即可返回，不保证回调已经执行（Qt 主线程等待期间会持续处理事件）。
- 在任务自身终态回调或池 worker 内重入 `wait()` 时不会自锁，按当前已发布的完成状态返回。
- `force_stop=True` 时若等待超时，会调用 `cancel(force_stop=True)` 尝试强制终止线程（危险操作，详见 `cancel()` 说明）。

#### 示例

```python
thread = QThreadWithReturn(long_running_task)
thread.start()

# 等待5秒
if thread.wait(5000):
    print("任务完成")
else:
    print("任务仍在运行")

# 超时后强制停止模式（危险：Qt 模式可能触发 QThread.terminate()）
if thread.wait(5000, force_stop=True):
    print("任务已完成或已强制停止")
else:
    print("任务仍在运行")
```

### running()

```python
def running(self) -> bool
```

检查任务是否正在运行。

#### 返回值

- `bool`：如果任务正在执行返回 `True`

#### 示例

```python
thread = QThreadWithReturn(long_running_task)
print(thread.running())  # False

thread.start()
print(thread.running())  # True

thread.wait()
print(thread.running())  # False
```

### done()

```python
def done(self) -> bool
```

检查任务是否已完成。

#### 返回值

- `bool`：如果任务已完成（成功、失败或取消）返回 `True`

#### 示例

```python
thread = QThreadWithReturn(long_running_task)
print(thread.done())  # False

thread.start()
thread.wait()
print(thread.done())  # True
```

### cancelled()

```python
def cancelled(self) -> bool
```

检查任务是否被取消。

#### 返回值

- `bool`：如果任务被取消返回 `True`

#### 示例

```python
thread = QThreadWithReturn(long_running_task)
thread.start()

thread.cancel()
print(thread.cancelled())  # True
```

## 回调方法

### add_done_callback()

```python
def add_done_callback(self, callback: Callable) -> None
```

添加任务成功完成后的回调函数。

#### 参数

| 参数       | 类型       | 描述                         |
| ---------- | ---------- | ---------------------------- |
| `callback` | `Callable` | 回调函数，参数数量会自动检测 |

#### 说明

在 Qt 后端中回调函数会调度到主线程；标准 Python 后端直接在完成线程中执行。支持以下几种形式：
- 无参数：`callback()`
- 单参数：`callback(result)`
- 多参数：`callback(a, b, c)` - 当返回值是元组时自动解包
- 纯 `*args` 回调等价于单参数回调，会接收到结果对象

可以多次调用此方法添加多个回调，它们会按添加顺序依次执行。任务完成后再添加的回调会立即调度执行；失败或取消的任务上添加的 done 回调不会执行，也不会长期驻留。回调抛出的异常（包括 `SystemExit` 等 `BaseException`）会被隔离，不会中断其他回调或污染 Future 状态。

#### 示例

```python
def on_success():
    print("任务完成！")

def on_result(result):
    print(f"结果: {result}")

def on_multi_result(a, b, c):
    print(f"多个结果: {a}, {b}, {c}")

thread = QThreadWithReturn(lambda: "Hello")
thread.add_done_callback(on_success)  # 无参数
thread.add_done_callback(on_result)    # 单参数

# 多参数示例
thread = QThreadWithReturn(lambda: (1, 2, 3))
thread.add_done_callback(on_multi_result)  # 多参数，自动解包

# 可以添加多个回调
thread.add_done_callback(lambda x: print(f"第一个回调: {x}"))
thread.add_done_callback(lambda x: print(f"第二个回调: {x}"))
```

### add_failure_callback()

```python
def add_failure_callback(self, callback: Callable) -> None
```

添加任务失败后的回调函数。

#### 参数

| 参数       | 类型       | 描述     |
| ---------- | ---------- | -------- |
| `callback` | `Callable` | 回调函数 |

#### 说明

在 Qt 后端中回调函数会调度到主线程；标准 Python 后端直接在完成线程中执行。支持：
- 无参数：`callback()`
- 单参数：`callback(exception)`

失败回调通常支持 0 或 1 个参数。任务失败后再添加的失败回调会立即调度执行；回调异常会被隔离记录。

#### 示例

```python
def on_failure():
    print("任务失败！")

def on_error(error):
    print(f"错误: {error}")

thread = QThreadWithReturn(lambda: 1/0)  # 会抛出异常
thread.add_failure_callback(on_failure)  # 无参数
thread.add_failure_callback(on_error)    # 单参数

# 可以添加多个失败回调
thread.add_failure_callback(lambda: print("清理资源1"))
thread.add_failure_callback(lambda e: print(f"记录错误: {e}"))
```

## 完整使用示例

### 基础示例

```python
import time
from PySide6.QtWidgets import QApplication, QWidget, QPushButton, QLabel
from qthreadwithreturn import QThreadWithReturn


class MainWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("QThreadWithReturn 示例")
        self.setGeometry(100, 100, 400, 200)

        self.button = QPushButton("开始计算", self)
        self.button.setGeometry(50, 50, 300, 40)
        self.button.clicked.connect(self.start_calculation)

        self.label = QLabel("等待计算...", self)
        self.label.setGeometry(50, 100, 300, 40)

    def start_calculation(self):
        """启动计算任务"""
        self.button.setEnabled(False)
        self.label.setText("计算中...")

        # 定义计算任务
        def fibonacci(n):
            if n <= 1:
                return n
            a, b = 0, 1
            for _ in range(2, n + 1):
                a, b = b, a + b
                time.sleep(0.1)  # 模拟计算时间
            return b

        # 创建线程
        thread = QThreadWithReturn(fibonacci, 20)

        # 添加回调
        thread.add_done_callback(self.on_success)
        thread.add_failure_callback(self.on_failure)

        # 启动线程
        thread.start()

    def on_success(self, result):
        """计算成功回调"""
        self.label.setText(f"斐波那契数列第20项: {result}")
        self.button.setEnabled(True)

    def on_failure(self, error):
        """计算失败回调"""
        self.label.setText(f"计算失败: {error}")
        self.button.setEnabled(True)


if __name__ == "__main__":
    app = QApplication([])
    window = MainWindow()
    window.show()
    app.exec()
```

### 高级示例：带超时和取消

```python
import time
from PySide6.QtWidgets import QApplication, QWidget, QPushButton, QLabel, QVBoxLayout
from qthreadwithreturn import QThreadWithReturn


class AdvancedExample(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("高级示例")
        self.setGeometry(100, 100, 400, 300)

        layout = QVBoxLayout()

        self.start_btn = QPushButton("开始任务")
        self.start_btn.clicked.connect(self.start_task)
        layout.addWidget(self.start_btn)

        self.cancel_btn = QPushButton("取消任务")
        self.cancel_btn.clicked.connect(self.cancel_task)
        self.cancel_btn.setEnabled(False)
        layout.addWidget(self.cancel_btn)

        self.status_label = QLabel("就绪")
        layout.addWidget(self.status_label)

        self.result_label = QLabel("")
        layout.addWidget(self.result_label)

        self.setLayout(layout)
        self._thread = None

    def start_task(self):
        """启动带超时的任务"""

        def long_task():
            for i in range(5):
                print(i)
                time.sleep(1)
            return "任务完成"

        self._thread = QThreadWithReturn(long_task)

        # 添加回调
        self._thread.add_done_callback(self.on_success)
        self._thread.add_failure_callback(self.on_failure)

        self.start_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.status_label.setText("任务执行中...")
        self.result_label.setText("")

        self._thread.start()

    def cancel_task(self):
        """取消任务"""
        if self._thread:
            success = self._thread.cancel(force_stop=True)
            if success:
                self.status_label.setText("任务已取消")
            else:
                self.status_label.setText("无法取消任务")

    def on_success(self, result):
        """任务成功"""
        self.status_label.setText("任务完成")
        self.result_label.setText(f"结果: {result}")
        self.start_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)

    def on_failure(self, error):
        """任务失败"""
        self.status_label.setText("任务失败")
        self.result_label.setText(f"错误: {error}")
        self.start_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)


if __name__ == "__main__":
    app = QApplication([])
    window = AdvancedExample()
    window.show()
    app.exec()

```

## 注意事项

1. **线程安全**：只有 Qt 后端回调会在主线程执行；标准 Python 后端回调不能直接更新 UI
2. **内存管理**：库会自动管理线程生命周期，无需手动清理
3. **异常处理**：建议总是添加失败回调来处理可能的异常
4. **超时设置**：合理的超时设置可以防止程序无响应
5. **强制终止**：`force_stop=True` 可能导致资源泄漏，仅在紧急情况下使用
