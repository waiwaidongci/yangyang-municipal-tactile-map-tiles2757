# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 盲评排场

| 动作 | 输入要点 | 响应 |
| --- | --- | --- |
| `open-blind-review` | `sheet_id`、`tiles`、`appearances`、`layouts`、`parties` | 冻结的 `sessions`、`promised`、`bounds` |
| `read-blind-review` | `sheet_id` | `sessions`、`promised`、`bounds`，不写审计 |
| `checkout-blind-review` | `sheet_id`、`receipt`、`session`、可选 `reader`/`at` | 领用回执，`order` 为先摸后摸 |
| `score-blind-review` | `receipt`、`score`、可选 `at` | 入册读数，重试同分不重复计分 |
| `seal-blind-review-tile` | `sheet_id`、`tile`、可选 `at` | 换片后的 `sessions` 或 `paused` |
| `report-blind-review` | `sheet_id` | 两家分差、缺测、`min_mse` 与实到场次 |

`tiles` 可给完整对象，也可给片号并从已发布目录取形状；`appearances` 为片号到上桌次数的映射。`parties` 每项含 `name`、`pair`（或 `first`/`second`）与 `cap`（平方分上限，可为整数或 `{"num","den"}`）。`read-blind-review` 属只读动作，不接受 Idempotency-Key，也不写审计。
