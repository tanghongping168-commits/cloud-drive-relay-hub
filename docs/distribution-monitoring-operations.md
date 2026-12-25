# 分销进程与积压监控

2026-10-23。保留原界面，在 MAIN 分销管理的“运行状态”中增加只读检查。
接口沿用原管理员认证、MAIN Host 与权限边界，不新增公开监控接口。
采样正常不表示正式上线获批；所有结果保留 `release_approved=false`。

## 检查方式

发布 launcher 为七个循环进程启用 `<DB 所在目录>/worker-health`：转存、
账号保活、通知、域名、清理、后台导出和原站调度。独立旧入口默认不创建
记录；确需独立监控时显式注入 `DISTRIBUTION_WORKER_HEALTH_DIR` 绝对路径。
POSIX 目录须为 0700，记录为 0600，并与应用 UID 一致。每个角色使用 OS
独占锁，避免两个进程覆盖同一记录；强杀后锁由系统释放。

循环实际开始和结束时分别记录 busy 与 idle，异常记录 degraded，正常退出
为 stopped。没有独立心跳线程替挂起的业务循环报正常。空闲记录超过
30 秒（保活/清理为 60 秒）视为过期；busy 使用角色保守执行预算，范围
30–900 秒。这些预算仅用于发现异常，不取消请求、不证明远端成功。
记录写入失败会告警；启动时失败拒绝启动，执行中失败不打断远端副作用。

```text
python scripts/check_worker_health.py --role delivery --directory <existing-private-health-directory>
```

单进程探针不导入应用、配置或数据库，不创建目录。输出只含角色、状态、
年龄、最近正常时间和失败次数；不返回 PID、路径或内部实例标识。
退出 0 表示该次记录有效且循环处于 idle/busy，否则退出 1。

```text
python scripts/distribution_monitor.py --database <existing-current-schema-db>
```

综合 CLI 禁止隐式 `.env`，需由受控服务环境显式注入最终运行开关。
`DISTRIBUTION_ENABLED` 缺失、开关值不合法会产生配置告警，不能把未知配置
理解为所有进程都无须启动。原站调度是否必须运行由
`DISTRIBUTION_SCHEDULER_HEALTH_REQUIRED` 控制，示例默认 false；开启其
Compose profile 时应设 true。其他角色按各自既有启用开关判断预期状态。

综合检查只读当前 schema 数据库，在一致事务中观察队列、通知、导出、
过期租约、待核对任务、隔离事件与锁定钱包，另检查原生 SQLite 修复、
DB/WAL 体积及磁盘空间。锁等待 250ms，SQL 总预算约两秒；失败丢弃
部分统计并返回不可用。退出码：0 正常、1 警告、2 严重、3 不可用。

## 默认告警与处理

| 发现 | 默认条件 | 处理 |
| --- | --- | --- |
| 进程异常 | 预期运行但记录缺失、过期、失败或循环异常 | 核对对应服务日志/状态，保留任务与租约，确认后重启 |
| 转存/导出积压 | 最旧 queued 至少 60 秒 | 查执行进程、准入额度和存储；不直接重建远端任务 |
| 通知积压 | 最旧未消费事件至少 300 秒 | 查消费循环和隔离事件，不手动标记已发送 |
| 租约过期、待核对 | 至少一项 | 按领取/清理恢复手册核对，禁止凭超时判断远端未执行 |
| 未核对保存、未知远端操作、孤儿删除待核对 | 至少一项 | 在 MAIN 异常核对查看原账号、逐文件留证与引用；按孤儿操作手册处理，候选记录不能作为删除证明 |
| 钱包锁定 | 至少一项 | 核对账本与领取，禁止为消除告警直接解锁/改余额 |
| 存储不足 | 剩余小于 128 MiB 或总容量的 5% | 停止增加写入负载，按保留策略处理，禁止直接删 DB/WAL |

阈值是初始运维默认值，目标规模确定后须根据真实延迟/吞吐复核。
当前没有自动发送外部通知或自动重启 unhealthy 容器。Docker restart
策略只处理退出，不能代替告警接收、值守、备份年龄和证书到期监控。

Web 使用发布边界的 `/internal/readyz`：仅已解析客户端地址为回环时，
转交配置好的 MAIN Host 与真实 `/readyz` 检查。公网/伪造转发地址不获
此内部路径权限；公开 Host 规则不放宽。TLS permission 用自身 `/healthz`
检查数据库/schema，其余进程逐个检查自己的循环记录。

## 本地验证与边界

`tests/test_worker_health.py`、`test_distribution_monitor.py` 和
`test_distribution_release.py` 覆盖隔离锁、原子文件、异常/过期、只读采样、
坏配置、代理头和内部 ready 权限。`scripts/qa_release_container.py` 对
本地 Linux Docker 上的临时合成库运行九个角色，检查真实进程健康、转存
强杀后记录过期、重启恢复及逐个 SIGTERM；无外网、无宿主公开端口，
只回收本次随机标签匹配的容器和卷。

此脚本只接受本地 npipe/unix Docker context、新输出文件与已存在 Linux
镜像，不接管其他实例。它不验证目标宿主的 host network、防火墙、真实
账号/域名、远端调用中的杀停、业务峰值或正式恢复。详细本地结果见
`distribution-implementation-progress.md`，原矩阵全部门槛仍保留。
