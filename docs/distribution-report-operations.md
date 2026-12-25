# 分销经营记录与安全导出

2026-10-22。原报表查询仍只读，复用原 Flask、SQLite 和唯一账本，不新增报表数据库、不更换技术栈，不调用真实网盘或支付。当前 schema v13，后台导出任务引入于 v11，任务留证为独立 v12 增量；报表数据本身不另复制到业务库，显式备份迁移和导出写入范围见 `distribution-export-operations.md`，留证见 `distribution-transfer-checkpoint-operations.md`。

## 入口与权限

- 代理工作台“完整记录与积分报表”进入 `/agent/reports`，仅当前代理身份的数据；禁止用 query 覆盖 owner，代理没有总站审计入口。
- 总站分销页“经营报表与完整历史”进入 `/admin/distribution/reports`。代理详情也提供已带代理标识的链接，不需要手抄 ID。复用现有 MAIN 管理员认证和精确 Host 约束，代理 Cookie 不能授权。
- 总站可查全部代理或指定代理；总站操作审计为总站全局视图，不按代理字段过滤。原管理页最近 100 条审计和代理最近流水保留，不改变原操作方式。

接口基址为 `/agent-api/v1/reports/`、`/admin/api/distribution/reports/`：

| 路径 | 参数 | 返回 |
| --- | --- | --- |
| `deliveries` | start/end、status、mode、limit、before、snapshot | 安全投影领取记录 |
| `ledger` | start/end、kind、limit、before、snapshot | 一条 journal 一行的可用/冻结变动 |
| `actions`，仅 MAIN | start/end、limit、before、snapshot | 操作者、操作、对象、原因，不返回幂等键/摘要/result |
| `<dataset>/export` | 对应筛选及可选 snapshot，无 limit/before | 完整筛选 CSV，或明确拒绝超限 |
| `summary` | start/end | 期间交付状态、账本实扣/冲正/净消费/充值/调整，以及当前余额/冻结/锁定数 |

MAIN 的领取/流水/汇总接口可额外使用 `tenant_id`；不存在或 MAIN 作为代理标识均拒绝。未知参数、重复参数、Unicode 数字游标、非法状态或数据集组合统一拒绝，不忽略参数后返回更宽范围。

## 日期、分页与口径

日期使用 `YYYY-MM-DD`、UTC 自然日，起止均包含，后端转换为左闭右开时间范围。起止必须同时提供，范围为 1-366 天；不填时历史记录可逐页查全部，期间汇总默认最近 30 个 UTC 日，页面显示实际区间。明细状态/归属/流水类型不改变期间汇总的统计范围。

默认每页 30 条，最多 100，按递增序号倒序游标，不使用不稳定 OFFSET。首次查询返回 snapshot 上界，下一页/上一页复用上界，新记录不会挤入已有翻页；刷新重新取最新。序号和积分以十进制字符串返回，避免 JS 对大整数取近似值。它是**记录位置上界**，不是多次请求之间的全库快照：处理中记录的状态仍可能在之后结算时变化。每次请求内部使用 SQLite 只读快照。

实扣来自 capture 分录，冲正来自 reversal，并按各自 journal 的创建日期统计。reserve/release 的钱包总额变化为零，不算消费。只看领取 `cost_points` 会把 pending 冻结或重复投影算成收入，因此明细只称“订单积分”。跨期冲正可使某段净消费为负，这是保留原账本事实；不能截为零或改写旧期间。当前持有积分与期间发生额分开标注。

充值积分不代表已完成真实支付接入；演示和测试可通过内部受控 credit 写入。人工调整单列。报表不显示推算人民币收入、网盘拉新收入、利润或真实收款额，不把 100 积分/元兑换规则当作收款凭证。

## 导出与容量保护

原同步导出使用相同权限和筛选，包含整个选定范围而非当前页，最多 10000 条；多出任何一条返回 `EXPORT_TOO_LARGE`/413，不下载截断文件。新增可选后台导出入口复用同一查询/投影/CSV 防护，最多 100 万行/256 MiB/120 秒保护预算，明确失败而非截断。创建者独占权限、任务/取消/重试、24 小时文件保留、v11 迁移和新 worker 见 [后台导出运维](distribution-export-operations.md)，默认关闭，真实浏览器与目标容量尚未验收。

CSV 为 UTF-8 BOM、固定 ASCII 列名、标准 CSV 引号；时间列为 Unix UTC 秒。链接、来源、访客令牌、幂等键、凭证明文等不在可导出投影中。用户文本以 `= + - @` 或控制字符开头时进行表格公式中和；受信数字列保留合法负号和精确整数，可由标准 CSV 解析器读取。管理员原因是受权限保护的数据，下载后仍应控制传播和本地文件权限。

导出每身份 5 分钟最多 10 次；失败尝试同样占限额，防止切换数据集绕过。页面只读查询不扣积分；导出限流会写控制计数，不修改资源、领取、钱包或账本。SQL 查询通过 progress handler 设置约 5 秒执行预算，另受现有 SQLite 锁等待限制；中断/数据库故障返回 503，不返回伪造的空成功。前端网络请求设 15 秒超时。参数是保护值，不是生产容量压测证据。

## 审阅与验证

`tests/test_distribution_reports.py` 覆盖：跨租户与 MAIN 排除、认证/Host、查询参数、日期边界、30/5 翻页、插入期间不重复、大整数与超 SQLite SUM 持有量、冻结/冲正口径、CSV 防注入和整段导出、超限/限流/查询预算、源库只读。

`scripts/qa_distribution_reports.js` 验证真实本地 HTTP、代理/MAIN 登录、筛选、前后翻页、CSV 浏览器下载及 35 条未截断、隐藏私密字段、账本/审计切换和桌面/手机。启动隔离预览：

```text
python scripts/run_distribution_demo.py --port 5021 --domain-ui-demo --notifications --history-demo
python scripts/run_distribution_admin_demo.py --port 5022 --reports-demo
```

同一浏览器会话先打开代理 `/agent` 或总站 `/admin/distribution/reports` 地址，再用 Playwright CLI `run-code --filename scripts/qa_distribution_reports.js`。管理员首次未登录 401 是权限保护，脚本会从原登录页认证。

隔离凭证仅用于这些临时预览：代理 `history.review / History-Isolated-Review-2026`；管理员 `admin / Admin-Isolated-Review-2026`。预览中 receipts 是原链回退模拟数据，积分是内部人工调整，不能称为真实网盘收益或支付订单。

报表模块通过不等于生产验收：还需目标服务器数据量压测、真实账号、真实域名/TLS、恢复和聚合支付。独立实现的人工异常核对见 `distribution-recovery-operations.md`；它不提供自动远端回查或孤儿定位。更多策略和静态 CDN 本地化不属于报表模块已经完成的内容。
