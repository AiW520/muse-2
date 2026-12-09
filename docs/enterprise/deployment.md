# 部署、迁移与恢复（2026-12-09）

当前支持 SQLite 或 PostgreSQL 核心网关，可选 Redis 容量租约，**只允许一个服务 Worker**。Vue、多租户与可恢复执行队列尚未完成。此文不构成生产容量保证。

## 本地启动

```sh
python3.12 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
cp .env.example .env
# 编辑 .env：填写随机 ADMIN_PASSWORD、SESSION_SECRET、SIGNUP_CREDENTIALS_KEY。
chmod 600 .env
./scripts/run_local.sh
```

后台地址 `http://127.0.0.1:8090/`。在设置页创建独立 API Key，交给中转站使用；完整 Key 只显示一次。中转站 API 文档见 `../api-keys.md`。先导入并检测有权使用的账号，未验证账号不能生成。

PostgreSQL 使用 `DATABASE_URL=postgresql://USER:PASSWORD@HOST:5432/DATABASE`，密码中的特殊字符须 URL 编码。Redis 使用 `REDIS_URL=redis://:PASSWORD@HOST:6379/0`，不同部署设不同 `REDIS_NAMESPACE`。连接地址仅通过环境配置，不在管理接口回显。

`MUSE_DATA_DIR` 可指定本地媒体和历史任务 JSON 目录，默认仓库 `data/`；SQLite 文件路径仍由 DATABASE_URL 决定。已有安装切换目录前先迁移文件。`SHUTDOWN_WAIT_SEC` 默认 30 秒；停止接收、取消排队请求、等待实际执行退出。超时后不会把不确定任务标为成功，下一次启动标记中断，不能自动重试。

## Docker Compose

```sh
python3 -m scripts.init_deployment
# .env.deployment 为 0600，含独立随机密码；重复执行会拒绝覆盖。
# 编辑 PUBLIC_BASE 和 GATEWAY_PORT；管理员密码从该私密文件读取。
docker compose --env-file .env.deployment config --quiet
docker compose --env-file .env.deployment up -d --build
curl -f http://127.0.0.1:8090/readyz
```

- 镜像运行纯协议引擎，不安装 Chromium；禁用旧注册/卡池模块。
- 网关使用非 root 用户、只读根文件系统；媒体、PostgreSQL、Redis 分别使用持久化卷。
- 数据库及 Redis 不对宿主机发布端口；网关默认只绑定 127.0.0.1。
- 不设置任何默认密码，不将 `.env`、本地数据或密钥加入构建上下文。
- 不得 `--scale gateway=2` 或 `--workers 2`。PostgreSQL 实例锁会阻止第二进程。
- PostgreSQL 启动时通过 Alembic 自动升级；必须先备份。Redis 启用 AOF 和 noeviction，仅负责容量租约，不是可恢复的任务队列。
- `/healthz` 检查进程；`/readyz` 检查数据库版本、Redis 可用性和调度是否接受任务，异常返回 503。
- 对外使用 HTTPS 反向代理，样例 `deploy/nginx.conf.example` 关闭 SSE 缓冲；正确设置 PUBLIC_BASE。

**验证边界：** 2026-12-09 已在 Debian 测试机完成实际镜像构建、独立 Compose 部署、管理员登录、Key 鉴权/禁用/模型限制、网关容器重建后的 Key 持久化验证。PostgreSQL 和 Redis 使用真实容器。此前本机的镜像仓库超时不再阻塞测试机部署。部署记录及剩余限制见 [测试机验收记录](test-deployment-20261209.md)；未导入真实 Muse 账号，不能据此确认真实上游生成或生产容量。

## SQLite → PostgreSQL

先停止旧实例，备份 SQLite、媒体和原始环境密钥。在副本上完成 SQLite v14 升级，确保历史 `engine_tasks.json` 已导入。迁移脚本只读源文件，目标必须没有业务数据，不支持在线双写或合并已有目标。

```sh
.venv/bin/python -m scripts.backup_local
# 设置目标 DATABASE_URL，并保留旧 SESSION_SECRET、SIGNUP_CREDENTIALS_KEY。
# 先检查；不传 --apply 不写目标。
.venv/bin/python -m scripts.migrate_postgres /absolute/source.db
.venv/bin/python -m scripts.migrate_postgres /absolute/source.db --apply
./scripts/run_local.sh
```

源数据库应与历史任务文件保持原目录关系；不要只搬走 DB 后漏掉尚未导入的 JSON。脚本拒绝同目录存在未迁入历史任务的源。预检验证 Cookie、密码、代理、R2 凭证能用当前密钥解密；**它无法证明 API Key 哈希的 SESSION_SECRET 相同**，必须保留原值并用已有 Key 验证。

迁入账号、代理、分组、API Key、任务、日志、审计、系统设置、R2、保活数据和必要 meta。整个业务数据导入在事务内，核对行数并推进自增序列。旧注册机、邮箱、支付、卡池业务表不迁移；旧 DB 与备份保留。不搬迁管理员会话（重新登录）、浏览器配置和外部对象存储。

在 Compose 导入时，先只启动 postgres/redis，通过一次性 `docker compose run --rm` 网关容器运行迁移模块，并把源目录以只读卷挂载。须让容器用户有读取备份权限，且注入**旧环境密钥**。未导入前不要启动网关，否则初始设置会使目标非空，脚本会拒绝覆盖。

## PostgreSQL 备份与恢复

备份期间停止网关以同时冻结本地媒体；数据库容器保持运行。示例使用私密备份目录，命令不得在共享日志中输出环境密钥。

```sh
umask 077
mkdir -p private-backup
# 若此目录已有备份，先使用新的目录名，避免覆盖。
docker compose --env-file .env.deployment stop gateway
docker compose --env-file .env.deployment exec -T postgres pg_dump -U muse -d muse -Fc > private-backup/database.dump
cp .env.deployment private-backup/env.deployment
docker compose --env-file .env.deployment cp gateway:/app/data private-backup/media
# 保留当前源码版本/镜像摘要；确认 dump 非空且 pg_restore --list 可读取。
docker compose --env-file .env.deployment start gateway
```

恢复到独立的新部署与空数据库，使用原密钥和匹配的源码版本；保持网关停止，再用 `pg_restore --exit-on-error --single-transaction` 恢复数据，将媒体目录恢复到网关数据卷并校正 UID 10001 权限。确认数据库、Key 鉴权、账号凭证解密、任务/媒体对应关系后再切流。不要向正在服务或已有业务数据的数据库执行覆盖恢复。Redis 租约不应从旧快照恢复到新部署，使用独立空 Redis/命名空间；等待并核实旧实例所有上游执行已经结束。

SQLite 备份恢复继续使用 `scripts.backup_local`；恢复旧代码必须恢复与其匹配的整套备份，不能只换二进制或降级 schema。数据库迁移脚本及重复执行已测试；完整生产灾难恢复演练尚未完成。

## 验证命令

```sh
.venv/bin/python -m pytest -q
# 可选：在私密测试环境设置 TEST_POSTGRES_URL / TEST_REDIS_URL 后再跑。
# PostgreSQL 每项测试建独立 schema；Redis 只清理测试专属命名空间，不 FLUSHDB。
.venv/bin/python -m scripts.benchmark_gateway --output benchmark.json
.venv/bin/python -m compileall -q app scripts migrations
node --check static/app.js
git diff --check
```

压测在临时数据目录运行，使用本地 HTTP 模拟上游，不调用真实 Muse。报告包含 100/500/1000 客户端的吞吐、延迟、排队、错误及资源；ASGI 客户端和模拟上游与网关同进程，不能据此推断生产网络或真实上游并发。

对象存储配置、12 小时清理与升级/回滚限制见 [阿里云 OSS 媒体存储](object-storage.md)。
