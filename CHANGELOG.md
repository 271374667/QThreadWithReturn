## v1.9.39 (2026-12-23)

### 新功能

- **worker-pool**: 线程池由每任务创建线程改为按需创建并复用最多 `max_workers` 个持久 Python worker 线程；`QThreadWithReturn` 支持池托管执行模式，`force_stop` 仅发布取消而不终止共享 worker (4a4bcb1, ef8eca8)
- **callbacks**: 新增 `QThreadPoolExecutor.add_batch_done_callback()`，每轮任务批次全部完成后触发一次且回调保留至后续批次；池空闲时注册等待下一批次，`add_done_callback()` 保留既有兼容行为 (3a30c6f, 5f8c30c)
- **status**: 新增 `QThreadWithReturn.is_stopped()`，区分取消请求/取消终态与底层执行真正停止；启动前取消的 Future 视为已停止，并修复池托管任务与清理路径的停止状态判定 (d1c87f0, ef8eca8)

### Bug 修复

- **timeout**: `start()` 超时默认从直接强停改为协作中断，新增 `terminate_on_timeout=False` 显式开关（仅 Qt 后端，开启后才允许 `QThread.terminate()` 作为最后手段）；标准后端超时不再提前发布终态，等待可调用返回后发布 `TimeoutError`；超时调度由每任务 Timer 线程改为共享调度线程 (3ad991f, ef8eca8)
- **terminal-state**: 统一终态仲裁，超时/取消/正常完成竞争时只发布一个终态并保证回调只触发一次；`cancelled()` 与成功结果保持一致，修复假值异常对象未正确传播；内部完成观察者先于用户信号/回调执行，避免回调内 `shutdown(wait=True)` 死锁 (6a04869, 650b909, 0fefb43, ef8eca8)
- **cleanup**: 加固资源清理流程：先快照并摘除 worker/thread 引用，仅在终态派发完成后调度清理，仅 Qt 后端调用 `deleteLater()`；修复快速任务完成通知丢失与清理重试 (5dc06db, ef8eca8)
- **dispatch**: 统一 Qt 主线程派发：终态信号与全部回调合并为一次主线程派发；任务完成后再注册的迟到回调立即调度且不残留，跨线程迟到回调统一回到主线程执行 (8aaf80a, e1a2d88, ef8eca8)
- **callbacks**: 用户回调与内部完成观察者边界统一隔离 `BaseException`，防止 `SystemExit`/`KeyboardInterrupt` 穿透或中断其余回调 (7136e90)
- **callbacks**: 完善回调签名校验与纯 `*args` 回调：精确报告 keyword-only 参数错误，纯 `*args` 按单参数接收结果或异常，并同步线程池校验逻辑 (25f664f, ef8eca8)
- **qt-wait**: Qt 主线程等待期间保持事件循环响应：超时/强停等待拆分为短切片并处理事件，主线程 `wait()` 期间处理事件使启动超时定时器可触发，已完成 Future 的 `result()` 快速路径改为有界等待 (fd86b2c, f0e8289, 6f7e062)
- **shutdown**: 修复线程池关闭与调度竞态：修复 `shutdown(cancel_futures=True)` 与 ready 队列挂起/泄漏、失败回调前未释放槽位导致后续任务不启动、worker 内 `shutdown(wait=True)` 自锁（改为抛 `RuntimeError`）；`shutdown` 改为 `shutdown(wait=False, *, cancel_futures=False, force_stop=False)`，等待真正排空活跃/待处理/ready 任务 (8f6a275, ef8eca8)
- **as_completed**: `as_completed()` 复用统一超时校验，拒绝 `bool`、`NaN` 与无穷大等非法 `timeout_ms` (c0fbad9)
- **pool-submit**: 修复 `QThreadPoolExecutor.submit()` 任务关键字参数与构造参数同名（`initializer`/`initargs`/`thread_name`）时被吞掉的问题 (ef8eca8)

### 性能优化

- **wait-path**: 优化等待路径并规范 Qt 定时器毫秒参数：非 Qt/非主线程直接等待完成事件，主线程按截止时间分片处理事件；QTimer 启动值显式向上取整，`timeout_ms` 类型统一为 `float` (343551a)
- **pool-wait**: 线程池等待改用条件变量通知替代固定轮询；池级完成回调调度后以 0ms 定时器释放自引用，Qt 主线程仍周期处理事件 (1b2488d)
- **qt-cleanup**: 合并 Qt 主线程任务清理定时器：批处理清理队列由单个 0ms 定时器统一消费，池托管任务在 worker 线程完成轻量清理 (b46a278)

### 重构

- **thread-backend**: 重构线程后端与并发控制：新增无 Qt 环境的标准 Python 线程后端，调度状态统一由单一可重入锁保护，新增 `py.typed`；`as_completed()` 改用内部完成通知；修复取消/启动竞态，支持 `BaseException` 传递并拒绝必选关键字参数回调 (a2dbfeb)
- **cleanup**: 删除遗留未使用的同步与状态方法（`_wait_condition`/`_timeout_ms`、`_clear_callbacks`、`_execute_done_callback` 等） (0f7710c)
- **typing**: 完善对象初始化与静态类型标注：显式初始化 `_Worker` 回调字段与池托管状态，收窄局部引用类型并统一使用 `Qt.ConnectionType` 枚举 (f45cf6d)

### 文档

- **readme**: 精简 README 本地 API 参考表格并指向官方文档站点；补充与 `concurrent.futures` 的差异说明 (fe66f39)
- **docs**: 更新稳定性行为与超时语义说明，同步超时类型、标准后端超时发布时机、取消一致性、等待事件循环响应、回调隔离与 `as_completed` 校验等 API 文档 (223c7e0)

### 构建与依赖

- **deps**: 补充 `pytest-xdist`、`pytest-timeout`、`mkdocs-material` 开发依赖并更新锁文件，同时修复 pytest-xdist 并行测试环境中的 PySide6 导入钩子递归问题 (9675049)

### 其他

- **pool**: 新增可选 `max_pending_tasks` 排队上限（`None` 不限，`0` 仅允许有空闲 worker 时立即执行，超限抛 `RuntimeError`）并补充参数类型校验与批次回调文档 (5c3174f, 5f8c30c)
