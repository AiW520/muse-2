# 部署、迁移与恢复（2026-12-13）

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

### 同机 MUSE Studio 测试接入

当 Studio 与此网关运行在同一台测试机时，可用 `deploy/docker-compose.studio.yml` 固定已验证的网关镜像，并通过 `deploy/env.studio.example` 将网关限制绑定到回环端口。保留现有 `.env.deployment` 中的数据库和管理员配置，另存一份 `deploy/.env.studio`，不要覆盖现场密钥。

```sh
docker build -t muse-gateway:27c6715 .
docker compose -p muse-enterprise-test -f docker-compose.yml \
  -f deploy/docker-compose.studio.yml --env-file .env.deployment \
  --env-file deploy/.env.studio up -d --no-build --no-deps gateway
```

此模式让 Studio 容器通过宿主机回环地址访问网关，不会对局域网暴露网关管理端口。迁移前备份 PostgreSQL，检查 `/readyz`。即使网关就绪，号池也可能没有可生成的已授权账号。

**验证边界：** 2026-12-09 已在 Debian 测试机完成实际镜像构建、独立 Compose 部署、管理员登录、Key 鉴权/禁用/模型限制、网关容器重建后的 Key 持久化验证。PostgreSQL 和 Redis 使用真实容器。此前本机的镜像仓库超时不再阻塞测试机部署。部署记录及剩余限制见 [测试机验收记录](test-deployment-20261209.md)；未导入真实 Muse 账号，不能据此确认真实上游生成或生产容量。

## SQLite → PostgreSQL

先停止旧实例，备份 SQLite、媒体和原始环境密钥。在副本上完成 SQLite schema 16 升级，确保历史 `engine_tasks.json` 已导入。迁移脚本只读源文件，目标必须没有业务数据，不支持在线双写或合并已有目标。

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

SQLite 备份恢复继续使用 `scripts.backup_local`；恢复旧代码必须恢复与其匹配的整套备份，不能只换二进制或降级 schema。数据库迁移脚本及重复执行已测试；本地隔离恢复已验证，生产规模的恢复时长尚未测量。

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

## Schema 16 和用量开关

1. 先停准入、排空队列和流式请求，停止旧实例，备份数据库、媒体、配置及原加密密钥。SQLite 在副本上启动迁移，PostgreSQL 从 003 经 004 到 005。只读导入接受 SQLite 14、15、16，仍要求空目标。
2. 核对 meta.schema_version 为 16，schema_migrations 含 15 和 16。首次迁移后、产生新流量前核对 usage_baselines 与用户 Key 的累计、日用量和重置日期。旧任务保持 legacy-admin，历史文件不臆造 owner_id。核对历史文件读取、旧客户端轮询和 Key ID 序列。旧程序不能混跑。
3. 默认 SUCCESS_ACCOUNTING_ENABLED=false。已批准实现和双库验证，未授权生产切换。开关由部署环境传入，修改后需要重启。启用前核实上游结果证据的来源，并演练断线、重启和未知预占的人工处置。
4. 回切先停止准入，核查 usage_reservations 中 reserved 和 unknown，排空或依据证据核实。回切到关闭开关的本版仍识别在途预占。若必须降级，先对账并保存新增流水和 OSS 台账，恢复配套快照及旧二进制，避免丢失快照后新写入。

## 发布候选的隔离验收

在本机 Unix Docker 上运行。先创建独立的候选镜像标签，避免覆盖当前运行版本。Docker Hub 可用时直接使用默认的 `python:3.12-slim`、`postgres:15`、`redis:7-alpine`。网络受限时可以使用下面已测的 Docker 官方镜像副本。PostgreSQL 15 在本次测试机已有本地缓存。

```sh
export PYTHON_IMAGE=public.ecr.aws/docker/library/python:3.12-slim
export POSTGRES_IMAGE=postgres:15
export REDIS_IMAGE=public.ecr.aws/docker/library/redis:7-alpine
export GATEWAY_IMAGE="muse-gateway:rc-$(git rev-parse --short HEAD)"
docker pull "$PYTHON_IMAGE"
docker image inspect "$POSTGRES_IMAGE" >/dev/null || docker pull "$POSTGRES_IMAGE"
docker pull "$REDIS_IMAGE"
docker build --build-arg PYTHON_IMAGE="$PYTHON_IMAGE" -t "$GATEWAY_IMAGE" .
.venv/bin/python -m scripts.verify_release --image "$GATEWAY_IMAGE" --postgres "$POSTGRES_IMAGE" --redis "$REDIS_IMAGE"
```

`verify_release` 使用两个随机 Compose 项目、随机本机端口和一次性配置，跳过生产数据和真实账号。先用关闭成功计次的默认策略启动，写入测试任务、PNG、加密配置和一笔未完成的流式预占。停网关后分别用 pg_dump 和 tar 备份数据库和媒体，使用复制的环境配置恢复至空卷和全新 Redis。检查原 Key、任务、媒体字节和加密配置，开启成功计次核实中断用量，关闭开关重建网关后复查。脚本只清理自己创建的临时项目和卷。备份留在内存，只适用于这组小型测试数据。

### 切流前检查

- 使用目标平台和正式配置复测。固定已通过验收的网关镜像摘要，保留上一版镜像和快照。将对应的 `GATEWAY_IMAGE`、`POSTGRES_IMAGE`、`REDIS_IMAGE` 写入部署专用环境，使用 `docker compose --env-file .env.deployment up -d --no-build --pull never` 启动已在本地备妥的镜像，避免验收后重新解析依赖。
- 核对 Schema 16 和期初快照，确认网关单实例、反向代理 HTTPS、SSE 实时输出、数据库及 Redis 就绪。检查实际授权号池，空池也可能通过 `/readyz`。
- 在批准的测试额度内验收真实文本、流式中断、图片与视频，核对交付内容、任务状态、用量和调用日志。若启用 OSS，独立验证上传、公开直链、到期状态和对象清理，见[存储手册](object-storage.md)。
- 初次发布保持成功计次关闭。真实异常分类、对账依据及处理责任人确认后再决定启用。任一必要检查失败均暂停切流，按上文的排空、核账和快照方案回退。

## 全局出口升级与回退

本次沿用 Schema 16。SQLite 和 PostgreSQL 均以 `app_settings.global_egress_proxy_id`（键名 `global_egress_proxy_id`）保存已有代理 ID 的 JSON 字符串，代理凭据仍保存在 `proxies.config_enc`。缺少该键的旧库保持原有直连或独立绑定，无需回填账号列。启用后，历史未绑定账号与新账号使用同一继承规则。备份和跨库迁移时同时保留两表及原加密密钥。

1. 升级依赖到 `websockets>=15,<18`。停止旧实例后启动新版本，刷新管理台。在代理管理中检测拟用出口，核对跟随账号数后保存。此次变更不会自动发送账号检测或生成请求。
2. 在号池确认独立绑定未变，跟随账号为待验证。通过检测的账号才可调度。匿名探测收到拒绝不代表账号授权失效。
3. 回滚前排空任务，停止接收新请求。旧版本忽略全局出口设置，未绑定账号可能直连。如仍需保持同一出口，先将跟随账号显式绑定到原代理或停用，确认后再清除全局设置并降级。恢复旧备份后重新核实出口和授权状态。
