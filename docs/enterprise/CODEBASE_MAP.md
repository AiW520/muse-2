# 代码地图与阅读覆盖

基线 `main@7719c86`。Git 清单共 170 个跟踪文件。下表覆盖全部目录，并以[逐文件清单](codebase-inventory.tsv)记录每个跟踪路径的审阅层级。核心链路涵盖管理和生成入口至数据库、账号引擎、媒体交付。清单由基线文件树及源码结构生成，符号列只列部分入口，分类表示核查范围，不代表每行均已人工精读。兼容路径及历史资料同时记录剩余边界。

| 路径 | 文件数 | 职责、重点位置和覆盖层级 |
| --- | ---: | --- |
| `app/` 顶层 | 34 | 启动与生命周期 `main.py`。会话、鉴权和扣量 `auth_admin.py`、`auth_api.py`、`api_keys.py`。运行配置 `config.py`、`runtime_settings.py`。账号权限与代理 `account_security.py`、`account_management.py`、`proxies.py`。数据库、队列和媒体 `db.py`、`postgres.py`、`task_repository.py`、`object_storage.py`、`redis_limits.py`。兼容存储和废弃代理入口已核对引用边界。 |
| `app/routers/` | 15 | `v1.py`、`generate.py`、`records.py` 追踪调用和状态。Key、账号、代理、总览、健康、存储均对照鉴权入口。默认关闭的注册相关路由审阅装载条件、职责与持久化边界。 |
| `app/muse_engine/` | 16 | `service.py` 编排三类生成与账户生命周期。`scheduler.py` 跟踪容量、取消、Redis、账号互斥。`protocol_client.py`/`protocol_pool.py`/`protocol_engine.py` 对照连接建立、复用及结果分派。`engine.py` 大文件覆盖共享素材/下载、CDP 入口，浏览器内部兼容分支未做完整验证。生成的 `hatch_pb2.py` 以 `hatch.proto` 为准。 |
| `app/pool/` | 2 | `store.py::pick_account/has_waitable_accounts`，从可用、冷却、额度、代理判断追到占用及使用记账。 |
| `app/signup/`、`app/cards/`、`app/mail/` | 22 | 默认关闭模块的状态机、存储、邮箱运输和启用限制已做边界检查。加密、代理、输入隔离、账号复用等被核心引用的位置按调用链审阅。旧注册支付细分状态、邮件提供方和卡数据全生命周期仍需专项验证。 |
| `static/` | 6 | `index.html` 的八个默认主页面，`login.html`，`app.css` 响应式布局。`app.js` 日志、SSE、生成轮询、Key 和全局路由。`network.js`、`storage.js` 管理表单。桌面和窄屏用真实浏览器验证。旧 UI 仅核对入口及默认隐藏规则。 |
| `migrations/` | 5 | PostgreSQL baseline、Alembic 环境、001–003，核对现有 v14、兼容边界和任务、OSS 表结构。SQLite 迁移在应用代码。 |
| `scripts/` | 16 | 检查启动、备份、迁移、压测、运行计划和离线替身。真实上游、卡池和旧本机 smoke 脚本仅识别适用与副作用。 |
| `tests/` | 20 | 从 fixture 到 SQLite、PostgreSQL、Redis、网关重启、并发、OSS SDK 和协议隔离，全部纳入原有测试基线。详见验证报告。 |
| `docs/` | 23 | 设计及历史证据。优先对照部署、API Key、并发、OSS 及当前验收。原始长期规划、历史压测明细、协议参考作为上下文。封面图片仅识别。 |
| 根目录声明、构建及 `deploy/` | 11 | README、Compose、Dockerfile、Alembic 配置、环境模板、依赖、Nginx 和历史规划的分布见逐文件清单。 |

覆盖计数为调用链核查 66、边界与共享路径 40、测试基线 20、结构核查 19、资料索引 23，以及排除的生成文件与说明图片各 1。顶层有 10 个跟踪文件，`deploy/` 下有 1 个跟踪文件。依赖目录、`.git`、用户 `.env`、运行库、媒体目录和缓存不在阅读范围。工作区可访问，未读文件见逐文件清单中的生成文件与二进制分类。旧分支只做结构和演进识别，现存重复 Git 检出不重复计数。此清单记录的是阅读和定位层级，未逐分支验证的区域保留后续项。

## 关键依赖和职责

| 调用方 | 主要依赖 | 核心变化点 |
| --- | --- | --- |
| `main.py` | `config`、`security`、`db.init_db`、各路由 | 配置装载、实例锁、迁移与生命周期 |
| `routers/v1.py` | `auth_api`、`service`、`call_log` | 对外 API 契约、鉴权、扣额及日志 |
| `service.py` | `scheduler`、`pool.store`、`protocol_engine`、`engine`、`object_storage` | 任务响应、账号选择、上游执行和交付 |
| `account_security.py` | `credentials`、`proxies`、`session_http`、`protocol_client` | 明确探测和维护的授权边界 |
| `task_repository.py`、`object_storage.py` | `db`、`storage_clients` | 状态写入、同源资源身份、重启与到期 |
| `static/app.js` | `network.js`、`storage.js`、同源 API | 共享请求、页面状态和任务轮询 |

模块间主要耦合包括 `object_storage` 经运行时导入向 `service.media_path` 取文件，而 `service` 同时消耗 `object_storage`。管理多个页面共享 `app.js` 的全局函数、状态和请求封装。配置覆盖读取访问数据库，热点循环及事务内调用应显式检查连接使用。

## 基线后的新文件

- app/media_access.py 维护新文件归属。app/schema_version.py 定义当前版本和增量 SQL。
- app/usage.py 负责预占、终态、重启中断、人工核实及管理员操作约束。
- migrations/versions/004_media_owners.py 和 005_success_accounting.py 分别扩展 PostgreSQL 版本 15、16。
- 双库新增用例位于 tests/test_api_keys_integration.py 和 tests/test_durable_storage.py。基线清单继续对应原始提交。
