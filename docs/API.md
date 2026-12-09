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

三台联播相关动作：

| 动作 | 说明 | 可重放 |
| --- | --- | --- |
| `plan-simulcast-roster` | 提交三台各 12 件（含语种与可播场次），返回帕累托排班方案 | 是 |
| `read-simulcast-roster` | 按班单标识回读方案、权衡标记和订位状态 | 否 |
| `book-simulcast-resources` | 按方案摘要订同传席位与专场，回执可幂等重放 | 是 |

`plan-simulcast-roster` 在排不全时返回 422 `roster_infeasible` 且不落任何状态。
`book-simulcast-resources` 对同一班单重复提交相同方案返回同一回执并标记 `replayed`，
改订其他方案返回 409 `reservation_conflict`。
