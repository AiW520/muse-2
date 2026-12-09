# 中转站 API Key 接入

在管理台「设置 → API Key → 新建 Key」创建密钥。建议一个中转站一把 Key，便于独立停用、轮换、限额和限制模型。新建和轮换时显示完整密钥一次，普通列表只返回前缀，数据库保存带服务端 secret 的哈希；请保持 SESSION_SECRET 稳定。

## 接入方式

- 渠道选择 OpenAI 兼容。服务地址例如 `https://muse.example.com`；需要 SDK `base_url` 的客户端填写 `https://muse.example.com/v1`。避免重复追加 `/v1`。
- 请求头：`Authorization: Bearer <API Key>`。
- `GET /v1/models` 可验证密钥，返回此 Key 允许的模型。
- 对话：`POST /v1/chat/completions`，模型 `muse-spark`，支持流式。`gpt-4o-mini` 是 Muse 对话的兼容别名，不代表调用 OpenAI 模型。
- 图片：`POST /v1/images/generations`、`POST /v1/images/edits`、`POST /v1/images/tasks`，模型 `muse-image`。
- 视频：`POST /v1/videos` 或 `/v1/videos/generations`，模型 `muse-video`；中转站需要支持这些异步视频接口及任务查询。
- 不传模型时按接口使用上述默认模型，仍检查白名单。传入其他类型的模型返回 400，不能通过伪造 model 绕过授权。

本机 `http://127.0.0.1:8090` 只能供本机客户端调用。外部中转站需使用能访问此服务的域名或服务器地址，部署后设置 Public Base，以便生成正确的媒体地址。创建 Key 不会自动开放公网端口。

```sh
curl 'http://127.0.0.1:8090/v1/models' \
  -H 'Authorization: Bearer <API Key>'

curl 'http://127.0.0.1:8090/v1/chat/completions' \
  -H 'Authorization: Bearer <API Key>' \
  -H 'Content-Type: application/json' \
  -d '{"model":"muse-spark","messages":[{"role":"user","content":"你好"}]}'
```

## 额度口径

这是调用次数限制，不是 token 计费或财务账本。

- 总额度、日限为空表示不限，0 表示不能生成。每日按北京时间重置。
- 在执行前通过 SQLite 写事务原子预扣，防止并发超额。数据库连接不跨上游调用持有事务。
- 成功受理一次生成记一次；模型列表、任务查询和媒体下载不扣次数，额度耗尽后仍能查询已提交任务。
- 4xx（含队满 429）退回预扣；5xx 默认退回，启用现有 `CHARGE_ON_UPSTREAM_ERROR` 设置则保留扣次。
- 流式 HTTP 响应开始、异步任务成功提交后即视为受理，之后发生的生成失败不自动退额。客户端断线或进程被强制终止时，可能保留已预扣次数，无法据此保证上游已完成。
- `/images/tasks` 的 `Idempotency-Key` 按调用 Key 隔离；同一 Key 的相同任务重试返回原任务且不重复扣次，额度耗尽也可重试已有任务。仅在任务记录仍保留时有效。不同请求内容复用同一幂等键返回 409。
- 停用、删除、到期及轮换影响后续请求，不会中止已经受理的上游任务。

多把 Key 共用同一个账号池和生成队列。每个账号最多运行一个生成任务，不会因 Key 数量增加单个账号的并发能力。此版本提供接入授权和用量限制，没有独立租户的账号池、任务/媒体归属隔离或按 Key 的公平队列。

2026-12-09 已用授权账号和数据库 API Key 完成文本、SSE、文生图、图片编辑、文生视频及图生视频少量实测，详见 [验收记录](enterprise/live-acceptance-20261209.md)。修复了订阅历史媒体误返回的问题。图片尺寸、视频时长目前通过提示词传给上游，实测并不总能精确遵循；SSE 格式兼容不代表逐 token 实时交付。不能仅凭模型列表或 HTTP 200 判断生产就绪。

## 兼容性及上线

复用已有 `api_keys` 表中的额度、模型和到期字段，没有新增数据库列，无需字段回填。历史 Key 的 NULL 额度继续表示不限；旧配置负值额度继续按原逻辑不限，新建和修改的额度必须非负。现有环境变量 Key 和管理台临时 token 保持兼容，不计入数据库 Key 额度。历史累计用量未实际扣减，无法反推回填；从本版本开始真实计数。

旧单 Key 创建/轮换接口保留；完整密钥显示缓存已移除，查询接口不再回显历史密钥。列表和普通详情不返回密钥哈希或完整 token。

旧任务记录的幂等键没有调用方身份，新版本不会把它们匹配给某个新调用方；上线前已经创建的任务请继续用原 task ID 查询，避免用旧幂等键重新提交。未新增任务记录必填字段，旧任务仍可查询。

后端新增 `python-multipart` 依赖，安装 `requirements.txt` 后重启。验证见 `tests/test_api_keys_integration.py`；使用真实 SQLite 和 HTTP 路由、离线模拟上游，不消耗 Muse 额度。
