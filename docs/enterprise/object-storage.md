# 阿里云 OSS 媒体存储（12 小时）

启用后，新生成的图片、视频在上游生成成功后上传 OSS。图片的 `data[].url`、已完成视频任务的 `url` / `video.url` / `result.url` 返回公开直链，附带 UNIX 秒格式的 `expires_at` 和 `storage: "aliyun_oss"`。图片 `b64_json` 兼容保留。文本调用不受影响。

## 配置与启用

1. 准备独立的阿里云 OSS Bucket，设为**公共读**，禁止公共读写。不要开启版本控制、合规保留策略。已经开启后暂停版本控制的 Bucket 也不可用，防止历史版本残留。
2. 使用 RAM 用户 AccessKey，限定为该 Bucket 和配置前缀。需要读取 Bucket 版本控制、ACL、合规保留状态，以及对象上传、读取/HEAD、删除权限。不要使用阿里云主账号密钥；本程序不修改 Bucket 策略。
3. 后台 → 设置 → 对象存储。填写区域 Endpoint、Bucket、对象前缀和 AccessKey ID/Secret。
4. 自定义公开域名选填，只能是 HTTPS 根域名，必须绑定到当前 Bucket。留空时自动使用 OSS 外网域名；使用内网 Endpoint 上传时，结果仍为外网域名。
5. 点击「保存新配置」后点击对应版本的「检测并启用」。程序真实执行 Bucket 策略检查、上传随机测试文件、检查大小、匿名 GET 内容核对、删除并确认不可读取。任一步失败均不启用。失败的测试文件也有清理记录。

不配置时默认关闭，沿用本地存储。密钥通过后台提交，加密持久化，不回显；编辑留空沿用所选源版本的密钥。旧 R2 配置保留但不自动转换或启用，旧的模拟用量刷新已取消。

## 12 小时的精确定义

- 从生成完成、开始转存时记录到期时间，固定为 43,200 秒，查询不会延长。
- `/v1/media/{name}` 和媒体任务 API 到期返回 HTTP 410，不会回退读取本地副本。
- **公开 OSS 直链没有签名到期机制**。其失效依赖实际对象删除，通常在到期后的下一轮扫描完成。正常扫描间隔 60 秒；删除失败按 60 秒至 1 小时退避重试，停机期间无法执行云端删除，重启自动补清理。不能承诺精确到秒删除。
- 自定义域名/CDN 必须关闭缓存，上传带 `Cache-Control: no-store`；第三方缓存或用户已下载的副本不在本系统控制范围。
- 本地临时副本也保留到 12 小时，以兼容 `b64_json`，云端删除成功后同时清理。需要为这个时间窗口预留磁盘。历史未受管的本地文件不自动删除。
- 只删除数据库记录的对象，不扫描或删除 Bucket 其他对象。随机对象目录避免与其他应用重名。
- 停用仅停止后续新上传，已入账对象的清理继续执行。配置新版本不改变旧对象的 Bucket/密钥。旧密钥需保留权限直到该版本对象清理完成，禁止提前撤销；不支持在原版本原地替换密钥。
- 若管理员后来更改 Bucket 版本控制或合规策略，清理会报错并重试，不会伪报删除成功。请恢复兼容策略或由 Bucket 管理员处理。

## 运行与容量

最多同时 4 路文件上传，文件流式读取，单文件上限 512 MiB；使用单次 PUT，避免中断分片上传遗留。存储连接不继承 Muse 账号代理或系统代理环境变量。SDK 调用在线程中执行，网络连接有超时。

上传失败返回明确存储错误、保留错误记录，不自动重试模型生成，不改变账号授权状态。不会返回伪成功直链。此版本没有手动重新上传失败媒体的功能；本地文件与潜在已上传对象仍按原到期时间清理。

对象统计来自本网关台账，不是整个 Bucket 的账单统计。控制台展示上传失败、待清理数量、重试次数和脱敏错误。成功删除后保留元数据作为历史记录，不保存文件内容。

继续使用现有单 Worker 运行限制，新增清理线程不代表已支持分布式任务执行。正常关机停止清理线程；未完成操作留待重启恢复。

## 数据库与升级

Schema 14 新增两张表：

| 表 | 字段与用途 |
| --- | --- |
| `object_storage_configs` | `id`、完整配置密文 `config_enc`、`active`、`checked_at`、`created_at`。部分唯一索引保证最多一个启用版本。 |
| `media_objects` | `filename` 主键、`config_id` 外键、唯一 `object_key`、状态、创建/到期时间、下次清理时间、清理次数、字节数、MIME、测试标记、脱敏错误、删除时间。 |

SQLite 自动执行增量迁移至 schema 16；PostgreSQL 执行 Alembic `004_media_owners` 和 `005_success_accounting`。历史表和记录保留，历史文件不强填归属。用量期初表从已有数据库 Key 复制，存储默认关闭。旧配置不会被误当成已经检测成功。SQLite → PostgreSQL 脚本兼容 v14、v15、v16，建议先把 SQLite 副本升级至 schema 16，再整体迁移，包含加密存储配置、媒体归属、用量期初快照及待清理台账。

升级前停止服务，执行：

```sh
.venv/bin/python -m scripts.backup_local
.venv/bin/pip install -r requirements.txt
./scripts/run_local.sh
```

Docker 使用现有持久卷及配置：

```sh
docker compose --env-file .env.production config --quiet
docker compose --env-file .env.production build gateway
docker compose --env-file .env.production up -d
```

不要同时启动新旧程序。旧版本会拒绝更高的 SQLite schema，PostgreSQL 旧 Alembic 也不识别新 revision；需要回滚时停止服务并恢复匹配版本的整个数据库、媒体目录和原始加密密钥。**本地备份不包含云端对象，恢复旧快照可能丢失快照之后的清理记录。** 已启用 OSS 后不要直接回滚至不具备清理功能的版本；先停用新上传、完成受管对象清理并核对 Bucket，并单独备份最新台账用于核对。

## 管理 API

均要求管理员会话，API Key 无配置权限：

| 方法与路径 | 作用 |
| --- | --- |
| `GET /api/storage` | 脱敏配置、受管文件统计、待清理错误、清理线程状态 |
| `POST /api/storage/configs` | 新建不可变配置版本；`source_id` 可沿用已有密钥 |
| `POST /api/storage/configs/{id}/check` | 真实连通性、上传、匿名读取、删除检测 |
| `POST /api/storage/configs/{id}/activate` | 再检测成功后切换启用配置 |
| `POST /api/storage/disable` | 停止新上传，保留过期清理 |
| `POST /api/storage/cleanup` | 执行一批到期文件清理，最多 100 个 |

配置字段：`endpoint`、`bucket`、`prefix`、`public_base`、`access_key`、`secret_key`、可选 `source_id`。接口从不返回完整密钥。创建配置、启用、停用、手动清理记录管理员审计事件。

本地媒体开启 MEDIA_AUTH_REQUIRED 时，新文件只有所属调用方及管理员可访问。关闭时沿用公开链接规则。受管文件在归属登记完成前不可下载。OSS 对象的公开 URL 不经过网关逐次校验，转发后仍可能被其他人打开。
