# 代理领取模块运行与恢复

当前适用 schema **v20**。生产按平台开放代理转存，默认返回原链接。转存写入远端回执后，worker 先核实分享可访问性再登记资源、发布链接并结算积分。回执已落库但验证前就超过领取期限时，保留回执供核对并释放冻结。回查的等待窗口和结果处理见 [远端恢复](distribution-remote-recovery-operations.md)。远端回执的账号租约校验见 [复审](transfer-result-lease-review.md)。

## 启动前提

1. 使用 `scripts/migrate_distribution.py --database <已有库> --main-host <主站域名> --backup <新的备份文件>` 显式在线备份并迁移。命令拒绝覆盖备份；导入应用或启动 worker 不负责创建分销表。开发中没有操作生产库。
2. 配置独立的 `DISTRIBUTION_SECRET`、凭证密钥环，以及经过 DNS/TLS 验证的域名。保持 `DISTRIBUTION_COOKIE_SECURE=true`；只有本地隔离演示可设 false。密钥规范见 `distribution-credential-operations.md`。
3. `DISTRIBUTION_ENABLED` 控制系统接入，`DISTRIBUTION_SHOPS_READY` 单独控制店铺领取。`DISTRIBUTION_MANAGED_DOMAINS_READY` 不是 DNS/TLS 自动接入器，不能在未验收时打开来伪装成功。
4. 网页服务与 `venv/Scripts/python.exe run_delivery_worker.py` 使用同一个数据库、密钥和容量参数。worker 独立进程，显式启动，不在 WSGI import 时启动。当前 SQLite 必须位于本机可靠持久磁盘，不支持多主机共享网络文件系统。
5. 关闭店铺入口只阻止新增公开请求，worker 可继续收尾已有任务；紧急暂停外部调用时同时停止 worker。尚无生产一键暂停/发布流程，不能只改入口开关就认为所有外部操作已停止。
6. 当前交付worker在原循环中每隔至少60秒分批回收过期满24小时、无领取引用的票据和访客，每表每批最多检查200行。无新调度器，不删除账本/历史/账号/资源，失败整批回滚；首次启动前显式升级当前v16。详见`distribution-metadata-operations.md`，不要与七天网盘文件及独立导出worker回收混淆。
7. Quark/UC与阿里主任务在原worker中持久保存阶段/原生证据，写入失败停止下一步；其他五平台已有文件及完整返回结果留证，但响应从未收到的未知窗口仍不能自动证明完成。见`distribution-transfer-checkpoint-operations.md`与`distribution-remote-recovery-operations.md`，不凭留证自动授权清理。

## 交付语义

默认关闭的Quark/UC/阿里自动查回与原领取恢复复用本worker，不增加定时任务。
启用条件、原并发额度共享、8 次退避、身份/文件/分享验证及超期不追扣见
`distribution-remote-recovery-operations.md`。其他平台和无 ID/完整孤儿处理仍未完成。

- 访客搜索只得到随机票据和展示字段，不接收来源 URL、owner、账号或价格参数。店铺不访问 MAIN 私有资源库，当前每次搜索最多 50 条结果。
- 每次新的代理链接交付按冻结时价格结算；共享转存任务、缓存命中不免单。同一幂等键的网络恢复只认原领取；结果重放限 5 分钟。
- 同一弹窗复制、打开和二维码共用已付领取，不新增扣费。二维码由本地带 MIT 许可的 qrcode-generator 生成，不把链接发给第三方二维码服务。
- 无余额或无合格代理账号时只选 MAIN。MAIN 也不可用、预算耗尽或队列满时交付尚未明确失效的第三方原链，0 积分，不增加来源标签。已知失效、锁定或空分享拒绝交付。
- 在已审阅适配器明确证明尚无文件写入时可自动回退；请求可能已发出、响应丢失或部分转存时进入核对，不重复创建。远端返回成功、落库、账本、结果响应是不同阶段。
- 完成回调与普通tuple返回在首次入库时均核对同一账号lease及owner/代际；失去操作权不交付扣分，新lease不能被旧上下文释放。有效操作权内已提交的remote_done仍保留原重启结算，不重新调用store。
- 迅雷在该账号租约内正常续签保持身份代际，人工更换凭证仍推进代际；认证/缓存核对物理绑定，旧token CAS与审计原子提交。旧历史代际/回执不改写，非租约MAIN旧DAO仍保留原代际推进。详见[续签复审](transfer-token-rotation-review.md)。
- 任务期限 15 分钟。超期领取释放冻结并终止；即使之后证明云盘成功，也不能给旧领取追加扣费。未知远端任务继续保留，阻止同 owner/来源的盲目重试，等待有证据的运维处理。
- 访客令牌在会话刷新及带合法 CSRF 的领取请求中续期，保持同一身份；已过期令牌不能复活。令牌/幂等恢复仍受店铺和访客双重归属限制。

公开配置与逐批搜索现已接入三套代理主题，原同步 API 保留；搜索仍最多
50 条且不扣积分，领取计费不变。SSE 断流不自动重连或隐式重发，部分结果
可用原领取流程处理。接口/预算/取消和部署缓冲边界见
[店铺搜索运行说明](distribution-search-operations.md)。

## 容量保护

以下参数从 Flask 配置或同名环境读取，所有网页/worker 实例保持一致。必须是 1..100000 的整数，非法配置拒绝执行；0 不是无限。数值只是保护初值，需结合真实网盘限流与服务器压测调整，不代表承诺容量。

MAIN 现在可发布不超过这些部署上限的运行时限制、带原因恢复部署值；仅运行时 MAIN 日预算允许设 0，表示暂停新建 MAIN 转存而非无限。详情见 `distribution-capacity-operations.md`。未配置时保留下表默认行为；既有任务、缓存和账本不因收紧额度被强行取消。

| 参数 | 默认 | 范围 |
| --- | --- | --- |
| `DISTRIBUTION_PENDING_PER_SHOP` | 30 | 同店 pending/reconciliation 领取数；幂等恢复不占新增额度 |
| `DISTRIBUTION_QUEUED_GLOBAL` | 500 | 全局 queued/running/remote_done 任务数；加入既有任务不占新槽位 |
| `DISTRIBUTION_MAIN_JOBS_PER_UTC_DAY` | 1000 | UTC 自然日 MAIN 新建任务数，所有代理共享，失败任务也计入；缓存不占新任务预算 |
| `DISTRIBUTION_RUNNING_GLOBAL` | 4 | 有效执行租约总数 |
| `DISTRIBUTION_RUNNING_PER_CLOUD` | 2 | 同网盘有效执行租约总数 |
| `DISTRIBUTION_RUNNING_PER_OWNER_CLOUD` | 1 | 同 owner/网盘有效执行租约数 |

队列准入、冻结和任务登记在同一写事务；抢任务按持久租约在同一事务检查跨进程上限。HTTP 会话/搜索/领取/轮询仍另有 IP、访客、店铺限流，不信任任意转发 IP 头。公网反代、全站搜索预算、账号注册风控和实际峰值还需在整体上线阶段验收。

## 运维命令

均需显式 `--database`；命令不导入 `app.py`、不迁移、不请求网盘、不输出原链、分享口令或凭证。下面只是操作模板，开发阶段没有对生产库执行。

```text
venv/Scripts/python.exe scripts/distribution_delivery_ops.py --database <库> audit
venv/Scripts/python.exe scripts/distribution_delivery_ops.py --database <库> list --limit 50
venv/Scripts/python.exe scripts/distribution_delivery_ops.py --database <库> recover --apply
venv/Scripts/python.exe scripts/distribution_delivery_ops.py --database <库> resolve --job <ID> --actor <运维身份> --confirmed-failure --apply
venv/Scripts/python.exe scripts/distribution_delivery_ops.py --database <库> resolve --job <ID> --actor <运维身份> --result-file <受控结果JSON> --apply
```

`audit` 只读检查账本零和/余额，以及领取、冻结、扣费和 outbox 对应关系；退出码 0 为一致，2 为发现差异，不自动补账、解锁或修复。`list` 只返回待核对任务的安全标识、阶段和时间。`recover` 回收过期租约并处理到期冻结，可能修改余额，所以强制 `--apply`。

`resolve` 只供有数据库操作权限的受信运维，成功与确定失败二选一。不能把“超时”“未看到结果”当作确定失败。先在对应物理网盘中核对新文件/分享及 owner；成功 JSON 必须精确包含 `file_id`、`name`、`share_link`、`credential_generation`。保管结果文件如同分享口令，不上传日志或工单；CLI 限制 64 KiB。事务再次验证当前账号归属和代际，不允许人工参数伪造受益人或金额。

原 CLI 保留；MAIN 图形化人工转存/清理核对见 `distribution-recovery-operations.md`。两者均不代替云盘副作用自动回查。站内通知消费见 `distribution-notification-operations.md`；已登记系统文件的七天清理见 `distribution-cleanup-operations.md`。未得到可靠远端结果的孤儿转存仍需人工定位，不能用七天清理器猜测文件 ID 后删除。

## 隔离验证

```text
venv/Scripts/python.exe scripts/run_checks.py
venv/Scripts/python.exe scripts/run_shop_demo.py --port 5006
npx --no-install --package @playwright/cli playwright-cli -s=distribution-shop run-code --filename scripts/qa_distribution_delivery.js
```

浏览器 CLI 需先开启对应会话。演示只监听 loopback，使用临时数据库、模拟搜索与模拟云盘出链，退出清理临时库。不加载真实凭证或真实支付。三主题验收地址为 `http://classic.shops.localhost:5006/`、`http://aurora.shops.localhost:5006/`、`http://cinema.shops.localhost:5006/`。

真实验收还需专用网盘账号逐项检查八平台的认证、转存、分享、令牌轮换、容量不足、超时及恢复，并配合各主题回归。当前通过测试不等于绝对无 Bug，也不等于已经可以正式上线。
