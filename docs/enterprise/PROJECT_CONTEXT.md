# Muse 项目深度理解报告

审计对象为 `main` 的 `7719c86b564ec5992259723b0eaf104c3d503c25`，日期为 2026-12-13。本文结合[系统架构](ARCHITECTURE.md)、[代码地图](CODEBASE_MAP.md)、[审计清单](AUDIT_REPORT.md)和[验证报告](VALIDATION_REPORT.md)阅读。

## 定位与现状

Muse Proxy 是围绕上游 Muse 已授权账号构建的生成网关。管理员维护账号、代理、分组、API Key 和媒体存储。中转站或脚本携带 Bearer Key 调用协议兼容接口，无需直接管理上游会话。管理台也可用短期 Key 试调并回看结果。当前应用版本标识为 `0.1.0`，主线已有单实例部署、迁移和健康检查能力，生产调用规模、服务等级与值班要求尚未确认。

| 业务 | 当前实现 | 关键位置 |
| --- | --- | --- |
| 授权导入和验证 | 批量 Cookie/JSON 导入、凭证指纹去重、变更后重新验证、HTTP 与 Noise 探测。普通检测与显式工作区恢复有独立入口。 | `app/routers/accounts.py::import_accounts/check_account/recover_account_workspace`，`app/account_security.py::verify_account` |
| 账号池 | 状态、代理、分组、标签、用量、冷却及账号维护。分组用于管理。 | `app/pool/store.py`，`app/routers/network.py`，`app/account_management.py` |
| 客户端与额度 | 环境 Key、短期 Console Key、数据库用户 Key。后者有名单、有效期、限额、轮换和停用。 | `app/auth_api.py::_accept_bearer/KeyAccountingRoute`，`app/api_keys.py::reserve_call/refund_call` |
| 生成 | 聊天整段和 SSE、同步及异步生图、图生图、视频创建及轮询。单账号独占，实际可并行任务还受可用账号和容量限制。 | `app/routers/v1.py`，`app/muse_engine/service.py`，`app/muse_engine/scheduler.py` |
| 任务 | 持久化任务记录，部分图片入口支持幂等键。启动导入旧任务 JSON，处理中断任务落为失败。 | `app/task_repository.py`，`app/muse_engine/tasks.py` |
| 媒体 | 本地文件交付，按需转存阿里云 OSS 并返回公开地址。已纳管文件设 12 小时保留和清理台账。 | `app/object_storage.py::publish/delivery/cleanup_once`，`app/storage_clients.py` |
| 管理台 | 总览、生成和画廊、对话、记录、号池、代理、分组、设置与各设置子页。 | `static/index.html`，`static/app.js`，`static/network.js`，`static/storage.js` |
| 兼容功能 | CDP 辅助引擎、旧 R2 配置、注册卡池补号模块。旧模块默认关闭，PostgreSQL 运行模式拒绝开启。 | `app/main.py`，`app/security.py`，`app/routers/{r2,cards,refills,subs}.py` |

## 技术选型

| 层 | 现状 | 工程判断 |
| --- | --- | --- |
| HTTP | Python、FastAPI、Pydantic、Uvicorn，管理台同源部署。README 标称 Python 3.10+，镜像用 3.12。 | 路由清晰、发行简单。请求解析、错误映射及事务边界需要收敛，最低 Python 版本待矩阵验证。 |
| 控制台 | 原生 JS、HTML、CSS，hash 路由和模板字符串，三个独立 JS 入口文件。 | 零前端构建依赖。共享的状态、组件生命周期、移动表格和可访问性缺少统一约定。 |
| 引擎 | 默认 Noise XX + Protobuf + WebSocket，账号缓存连接。Chromium/CDP 为兼容路径。 | 协议引擎对上游会话和消息结构敏感。先锁定适配边界和离线协议契约，再做业务拆分。 |
| 持久层 | SQLite WAL 或 PostgreSQL 15，手写参数化 SQL，psycopg 连接池，Alembic 用于 PostgreSQL 迁移。 | 本地轻量部署有价值。两方言、两套迁移和字符时间字段需用双库契约测试约束。 |
| 调度 | Python 内存有界队列和进程内账号独占，Redis 原子槽位租约可选。 | 单实例工程模型合理。进程恢复、任务幂等、权限与所有权仍有明确改进空间。 |
| 存储 | 本地文件和可配置的阿里云 OSS。两张业务表记录存储配置和对象生命周期。 | 对象配置版本保留旧清理目标，适合现有业务。公开链接隐私与物理删除时限需要用户明确取舍。 |

本次运行的版本、构建和测试数字见[验证报告](VALIDATION_REPORT.md)。依赖清单使用范围约束，当前没有锁文件。部署约定见[现有部署手册](deployment.md)和[对象存储手册](object-storage.md)。

## 历史与范围

`7719c86` 是 OSS 升级节点，前序主线包含协议引擎和后续核心网关积累。仓库另有指向不同历史的 `codex/durable-queue-console` 和 `codex/previous-main-20261209`，与当前 `main` 的差异跨 487、472 个路径。前者含另一套根级应用和客户门户。另一个 OSS 检出与当前提交一致，含用户已有的本地审查产物。本次以当前主线交付为范围，旧分支只确认定位和拓扑。历史验收记录作为比对线索，证据口径见[原实施记录](implementation-status.md)。

## 尚待确认

- 新任务已按 Key 隔离，历史任务沿用原规则。后续切换历史读取时点、无法还原归属的数据处置仍需确认。
- 公开直链是否为必须保留的对接契约，以及 12 小时是下载入口失效、云端物理删除，还是两者皆需达到的业务目标。
- 现网版本、数据库规模、任务峰值、上游授权条件及可接受恢复时间。需要从已授权环境获取脱敏数据后确定规模目标。
- 旧注册、支付、邮箱、CDP 和 R2 功能的活跃部署与使用量，决定它们的兼容周期和验收矩阵。
- 全量覆盖进度、未逐行复核项及外部验证边界见[代码地图](CODEBASE_MAP.md)和[验证报告](VALIDATION_REPORT.md)。

## 当前升级分支

业务主线仍以 7719c86 为基线。独立分支已升到 schema 16，新增本地媒体归属和可选成功计次。管理台沿用同源静态前端和原有接口，补充窄屏导航和用量核实。[交付报告](DELIVERY_REPORT.md)区分本地验证与生产验收。
