# 分销上线预检与恢复验收

当前发布迁移版本为 **v20**。先在副本验证 SQLite 3.54.1、MAIN 基础表、账本及凭证，
再显式迁移和启动。候选验收记录应同时包含源码标识、镜像配置摘要、完整回归、九角色
演练、离线恢复、浏览器结果和最新全级别漏洞扫描。旧候选的测试与漏洞库时间只说明当时
状态。当前候选完成代码验收后，目标服务器恢复、域名和容量、各平台真机收件及聚合支付
仍需对应环境签收。具体部署步骤见 [生产编排](distribution-production-orchestration.md)。

2026-11-04 文件联调：用户本人再次扫码并确认绑定后，当前夸克适配器、
账号租约及凭证库已实际完成新建专用目录、转存选定公开文本和生成
一天测试分享；匿名会话及真实浏览器均核对仅一个 version-info.txt
（1232字节），分享页面显示“1天后过期”。两次独立授权的账号身份一致。
最新源码三环境各1424项、JS104项全部通过，0失败/错误/跳过；325个
源码文件与实际验证镜像一致且测试后未变。SQLite均为原生3.54.1。
原始记录、截图、当前回归状态及限制见
[文件联调报告](../output/quark-live-transfer-20261104/README.md)。
这不是业务worker/计费闭环、全平台恢复或正式上线签收；5059扫码专用
服务未放宽网络限制，生产数据未改。以下1415项为本轮文件适配前的历史结果。

2026-11-04：夸克扫码身份兼容修补已完成三环境各1415项全仓复验及
JS104项，323个源文件摘要一致，schema仍v16。修复版官方票据/身份及
容量核实/本人最终绑定/刷新保留一个有效账号均已真机通过，临时密文
已清除、无积分流水；跨授权 UID 稳定性和真实文件联调仍待验收。
Linux首轮缺 pip 的5项失败保留，补只读测试工具后整套通过；这是当前
源码验证环境，不是新生产候选或有效漏洞扫描。证据与剩余完整发布
门槛见[扫码续修报告](../output/quark-resume-20261104/README.md)，整体
仍未批准上线。以下记录为各自历史检查点。

最新修补迅雷源目录分页遗漏、400项结果超过旧长度限制卡住交付及HTTP/
验证码请求边界。新增29项；最终两Windows各1411项、Linux关联187项通过，
0失败/错误/跳过，8文件摘要一致。完整分组、缓存逐次扣费、换号、事务
回滚和真实强杀恢复见[完整性复审](xunlei-source-and-result-review.md)与
[本轮报告](../output/xunlei-native-20261028/README.md)。schema仍v16，未增加
角色/依赖/计划任务或扩大删除权限；五平台未知响应自动回查仍未完成。
新生产镜像/完整Linux/九角色/有效库、真实平台/完整页面/目标部署及最后
聚合支付仍未通过，整体未批准上线。以下为历史检查点，不能移用为当前验收。

2026-10-28续签检查点：修补迅雷正常自动续签后任务代际不匹配、误回退原链的问题。
租约内保持身份代际，人工换号仍阻断；身份/缓存/CAS/租约/异常与两个
真实强杀窗口已验。两Windows各1382项、Linux相关166项专项通过，见
[续签复审](transfer-token-rotation-review.md)与
[本轮报告](../output/token-rotation-20261028/README.md)。schema仍v16，
新生产镜像/完整Linux/九角色/有效库扫描与真实平台/目标部署仍未通过，
整体未批准上线。下列为历史检查点，原失败与发布限制保留。

2026-10-28后续：普通转存返回增加与完成回调相同的账号lease入库校验，
三项失效反例与真实跨进程接管已验证；最新两Windows各1367项、Linux转存
相关专项82项通过，见[租约复审](transfer-result-lease-review.md)与
[最新报告](../output/worker-result-fencing-20261028/README.md)。schema仍v16，
新生产镜像/完整Linux/九角色/有效库扫描未通过，整体未批准上线。

2026-10-28：当前schema **v16**，到期导出回收义务索引/claim与显式迁移
见 [回收复审](export-reclamation-review.md)。原角色与D14不变，生产未迁移；
最新源码的Windows两环境各1364项、JS104项、npm零告警、Linux导出相关
专项83项及两系统百万条容量证据见
[本轮报告](../output/export-reclamation-20261028/README.md)。新生产镜像下载
未完成、扫描器GHCR TLS失败，新候选全量Linux/九角色/有效库扫描尚未
通过；不能用下列v15候选或已过期的旧库结果批准上线。

2026-10-27：当前代码schema **v15**，阿里原生留证/只读恢复与旧账本结算
增量见 [最新复审](aliyun-durable-recovery-review.md)。开关默认关闭，生产
未迁移；最终本地三环境各1331项、JS104项、R2候选/九角色及有效官方库
扫描见 [当前报告](../output/aliyun-durable-20261027/README.md)。旧v14候选
镜像/扫描不证明当前源码已验收，整体仍未批准上线。

2026-10-26后续：阿里正常复制完成判定前置修补已完成R3三环境各1267项、
JS102项及新候选712文件匹配/九角色/有效库断网扫描。见
[阿里复审](aliyun-copy-completion-review.md)和
[当前候选报告](../output/aliyun-recovery-20261026/README.md)。该补丁未实现阿里
崩溃后自动恢复，不改变原六平台/真实账号/目标部署/剩余UI/支付验收范围。

2026-10-26补充：镜像门禁新增必需的 `--database-metadata`，过NextUpdate、
发布满24小时、未来/乱序及畸形报告均拒绝，CI同步保存同缓存元数据。
见 [证据策略](image-scan-evidence-policy.md)。最终两套新Windows环境及Linux
各1241项通过；这仍不是当前镜像CVE清零或全产品签收，须另读扫描原始结果。

2026-10-24 后续：选择框键盘禁用项/Esc/Tab 与搜索启动竞争已局部修补，三主题
实际1440x1000/390x844补验搜索、503刷新恢复、缓存新领/复制和积分闭环。
当前补丁三环境各1226项、JS102项通过，独立候选镜像及扫描以
[本轮报告](../output/ui-completion-20261024-r1/README.md)为准，不能沿用下列R3镜像
替代当前源码。本轮不是全部设备/配置、真实平台、目标部署或支付签收。

2026-10-24：本轮R3修补移动/迅雷完成判定、HTTP2xx与密码冷导入，三环境
各1220项通过、当前镜像711文件匹配、今天漏洞库全等级0，九角色演练通过。
孤儿保留/缺标识入口已补验实际桌面/手机。最新证据为
[增量验收报告](../output/cloud-completion-20261024/README.md)。这不替代其他
六平台自动回查、完整UI、真实账号/目标部署或支付门槛，release_approved=false。

2026-10-23 补充：当前 **schema v14**，须显式备份迁移并统一所有进程。
保存留证/未知操作/孤儿核对和受控清理见 `distribution-orphan-operations.md`。
新增预检拒绝未核对保存、未知操作及孤儿删除待核对，不改历史计费。
下面的 v13 记录为前一版功能背景，当前执行以 v14 和最新实施记录为准。
上一版本地验收：[R3 报告](../output/release-orphan-review-20261023/r3/README.md)，
三个环境各 1181 项通过；真实平台/目标部署/浏览器剩余项未据此批准。

2026-10-22。当前 schema v13（v9 扫码，v10 临时票据游标，v11 后台导出，v12 远端留证，v13 有界查询/恢复）。本文是操作手册和验收门槛，**不是已通过正式上线验收的证明**。主域、DNS、服务器仍待定，真实网盘及支付渠道尚未联调；支付按用户要求最后处理。本轮没有迁移生产库、启用生产 worker、申请真实证书或删除真实文件。

完整逐项状态见 [验收矩阵](distribution-acceptance-matrix.md)；D13 过期满
24 小时无引用票据/访客回收见 [元数据运维](distribution-metadata-operations.md)。
启动当前 Web/worker 前须在维护窗口显式备份迁移至 v14，不允许新旧版本混跑。
后台导出和 D14 24 小时文件规则见 `distribution-export-operations.md`。
任务留证及其不能自动证明归属/成功的边界见 `distribution-transfer-checkpoint-operations.md`。
v13 默认关闭的两平台自动查回/恢复、原并发共享与剩余范围见
`distribution-remote-recovery-operations.md`；真实平台/目标环境未签收前保持关闭。
原生 SQLite WAL-reset 门禁继续拒绝旧 3.50.4；两个独立 Windows 新环境
已真实加载固定官方 3.54.1，准备及兼容性证据见 `sqlite-native-operations.md`。
本地 Linux 发布镜像也已完成实际加载库、完整回归、九角色运行和全镜像
扫描，见实施记录。目标服务器仍须复验，不能以本机结果代替正式签收。

## 一、发布前准备

1. 固定应用版本、Python 和依赖、Caddy 版本/构建摘要；在与目标服务器一致的干净环境构建。当前 Windows 独立环境和本地 Linux Docker Python 3.11 均已通过整仓回归，目标环境尚待复验，详见实施记录。
2. 确认 MAIN 公网域、托管子域根域、入口 IP、DNS 服务商、系统和容量。按 `distribution-domain-operations.md` 完成隔离域名与测试 CA 演练，不直接套用演示 IP。
   入口须为普通公网单播，不能用组播、IPv6 zone、mapped/过渡或废弃中继地址；配置、只读预检和实际探测共用限制。发布前演练多入口检查期间解绑/重置/暂停，核对后续探测停止且日志为过期结果，不恢复旧授权。
3. 独立随机 JWT/分销密钥、凭证密钥环通过受控环境注入。关闭 debug、密码重置；更换默认管理员密码；启用安全 Cookie。不要将密钥放入命令行参数、日志、仓库或截图。
4. 对数据库和备份目录实施最小文件权限、磁盘空间监控、异机加密备份。凭证密钥环和应用密钥须有独立受控恢复副本，不能只有数据库备份。
5. 先完成下文所有外部验收，再开放收费业务。临时库、模拟适配器和人工积分调整均不是自动支付或真实分销上线的证据。

分销完整发布编排使用独立的 [生产编排手册](distribution-production-orchestration.md)
和 `deploy/distribution.compose.yaml`，保留原默认 Compose 不变。包含 9 个角色、
非 root/只读镜像、文件 secret、回环反代、显式开关和启动门禁；不要与默认
Compose 混跑，也不要以 config 验证或启动检查通过替代目标 Linux 运行验收。

以下命令的尖括号均为说明性占位符，不能原样执行。除测试/预检之外，涉及迁移、恢复、换钥、清理和 worker 的命令具有明确副作用，必须在对应环境和维护窗口由运维执行。

## 二、代码与页面回归

```text
python -m pip install --require-hashes --only-binary=:all: -r requirements-build.lock -r requirements-build.txt
python -m pip install --require-hashes --only-binary=:all: -r requirements.lock -r requirements.txt
python scripts/run_checks.py
npm test
npm run build:css
python -m pip check
node --test tests/custom-select.test.cjs tests/recovery-checkpoints.test.cjs
git diff --check
```

`run_checks.py` 使用临时 SQLite，屏蔽 requests/curl_cffi 的外部业务请求和原调度器；不会检查真实账号。现明确先设置 `PYTHON_DOTENV_DISABLED=1`，再于配置模块加载前屏蔽 load_dotenv，前者也覆盖继承环境的子进程；`test_check_runner_isolation.py` 用独立解释器验证这一顺序。此前未有该防护的历史报告不能用于证明没有隐式发现/读取 .env，见实施记录勘误。报告在 `output/checks/summary.json` 和 `tests.txt`，可用 CHECK_OUTPUT_DIR 放在 C 盘临时证据目录。测试证据与最新数量见 `distribution-implementation-progress.md`。

先在全新虚拟环境执行安装，不对正在使用的生产环境原地升级。Python 安全补丁、
哈希锁/隔离审计见 `dependency-security-operations.md`。Node 已按用户确认迁移到
Tailwind 4.3.3 官方编译 API/扫描器，旧 braces/glob/watch 链已移除，历史接受
记录不再提供豁免。发布须全量执行 `npm run audit:node` 并保留三份证据，任何
告警或构建边界变化均阻断；旧本地补丁与 pretest 钩子已退役。兼容规则、最低
浏览器基线和验证范围见 `tailwind4-upgrade.md`。没有定时安排，不替代下文真实上线门槛。
包审计通过不等于 OS/原生库扫描、Linux 实测或真实外部业务通过。

原健康检测接口的 SSRF/参数/缓存补强见 `link-checker-security-review.md`。
发布前应使用目标依赖和受控账号复核官方 HTTPS、DNS、合法跳转、响应限制与
错误状态；不要用私网目标在生产探测，也不要把无法确认当成坏链后开启自动删除。
本模块不再使用环境代理/netrc；依赖该路径的部署需先设计并验收受控出口。

CSS 构建会更新两份生成文件，应核对其与独立构建一致、保留现有源样式及未提交改动。Browserslist 数据过期提示不能当作构建失败，也不应未经审核自动更新依赖。原字体/CSS 已沿用原版本保留许可本地化，MAIN 三主题也移除在线二维码与旧 QR CDN，见 `local-static-assets-operations.md`。目标发布必须完整包含字体、许可证和 QR 脚本，验证静态路径、缓存/MIME、国内访问及失败降级；本地化不代表搜索/云盘离线可用，可选外链和 GitHub 计数仍存在。

浏览器脚本在 `scripts/qa_distribution_*.js`，通过 Playwright CLI `run-code --filename` 执行。

原主题离线资产专项为 `scripts/qa_local_static_assets.js`，只接受已经确认的
5032 临时实例；它会临时切换主题并在 finally 恢复。不能为了运行脚本把
生产服务改用 5032，更不能拿模拟出链当真实账号验收。

临时预览不得与原站共用数据库：

```text
venv/Scripts/python.exe scripts/run_distribution_demo.py --port 5007 --domain-ui-demo --notifications --history-demo
venv/Scripts/python.exe scripts/run_distribution_admin_demo.py --port 5009
venv/Scripts/python.exe scripts/run_shop_demo.py --port 5006
```

前两者分别用于代理工作台和原管理员登录下的分销管理，第三个用于三主题领取；均是隔离预览，不发真实款、不转存真实文件。若端口已用须换端口并同步验收脚本，不能终止不明来源服务来抢端口。

三主题脚本支持从当前已打开的本地预览地址读取端口：例如新建 `--port 5010` 后，先用同一浏览器会话打开 `http://127.0.0.1:5010/` 再执行 `qa_distribution_delivery.js`；空白页默认仍为 5006。

## 三、备份与显式迁移

先关闭注册/新领取，入口维护，停止业务写入和所有转存、保活、域名、通知、清理进程，等待已发出的远端操作完成或记录待核对。保留原程序、配置和全部旧密钥。迁移工具不负责替你排空远端操作。

```text
python scripts/migrate_distribution.py --database <existing-db> --main-host <main-host> --backup <new-backup-file>
```

必须指向已确认的现有库和全新备份路径；工具强制 SQLite 在线备份，拒绝覆盖既有备份。先对生产副本演练迁移、检查原数据与自定义索引/触发器，不可直接拿生产首试。应用导入不自动迁移分销表。本轮未执行生产迁移。

## 四、只读预检

```text
python scripts/distribution_preflight.py --database <existing-db> --main-host <main-host>
```

该命令不导入应用、不加载 `.env`、不联网、不建库或迁移，仅读取显式数据库及**当前进程已注入**的环境。用于检查准备开放的最终配置；默认关闭的开关应如实报 FAIL，不能为消除告警而在生产提前开放流量。

检查内容包括当前 schema、SQLite/FK、MAIN 绑定、公网入口配置、密钥分离、安全 Cookie、debug/重置开关、非默认管理员、密钥环解密认证、部署容量/公开访问预算、运行时容量/运营/访问策略格式、有效域名证明、钱包锁定、待核对转存/清理、通知隔离和账本/领取一致性。还要求分销、店铺、域名/通知/保活开关显式启用；开启清理则必须有合法且非空的平台审批名单，关闭时名单保持空。

另检查代理密码工作和店铺搜索准入配置；搜索并发默认每进程 2、范围 1-8，
不得超过 WEB_THREADS-2。不能把配置有名额当作实际保留了独立 Web 线程，
目标并发/停止/异常恢复仍须实测，见 `distribution-search-operations.md`。

清理名单只检查配置格式和受支持平台范围，不能自动证明某个平台已验收。未审批的真实删除继续关闭，相关人工门槛仍是 UNVERIFIED。

退出码：`0` 仅静态通过，`2` 检查未通过，`1` 检查不可执行。输出始终 `release_approved=false`，外部人工门槛不因静态通过改变。不会打印输入密钥、分享链接或凭证，但报告和备份仍应限制访问。

预检有独立读取快照，不是在线流量下的原子发布锁。应在维护/排空窗口运行；开关为 true 也不代表对应进程活着，必须核验进程、队列进度和告警。

## 五、离线恢复演练

```text
python scripts/distribution_restore_rehearsal.py --backup <current-schema-backup> --destination <new-offline-db-file>
```

仅接受当前 schema 快照，恢复到不存在的新文件，拒绝原路径或覆盖。检查 SQLite 完整性、外键、账本与领取关系，并记录本次演练耗时。演练用注入到当前进程的密钥环验证网盘账号，以及未过期、需要保留加密状态的扫码记录；这类记录缺少密文也会失败。命令不读取 `.env`，也不启动应用、worker 或云盘请求。旧 schema 备份须先在另外的新副本完成升级。

报告中的 `credential_status` 为 `verified` 时，备份中的凭证通过认证。无相关记录时为 `empty`。若显示 `keys_unavailable` 或 `authentication_failed`，核对备份所需的当前及历史密钥，或检查密文损坏。若显示 `main_migration_required`，在副本执行 [总站凭证迁移](distribution-credential-operations.md#显式分页换钥) 后复验。命令保留恢复副本便于查验，校验失败退出码为 2。目标环境切换仍须完成下述核对。

恢复实操必须额外验证受控旧密钥能解密、账号归属/代际、价格、冻结和任务状态。只恢复库不会倒退真实网盘或支付平台的副作用：备份时间之后已完成的转存、删除、扣分、人工调整及将来支付入账可能不在快照中。**禁止把旧库挂回生产后直接启动 worker 重放。**先隔离网络、核对审计及远端状态、补齐恢复点之后的业务差异，由运维确认后再切换。

## 六、进程和监控

| 进程 | 启用要求 | 必查内容 |
| --- | --- | --- |
| Web `run_distribution_release.py web` | 分销显式启用，显式迁移完成 | HTTPS/精确 Host、认证/CSRF、健康检查、内部端口不暴露 |
| `run_delivery_worker.py` | 分销启用，共用 DB 与密钥 | 队列年龄、吞吐、超时、待核对、冻结/结算差异 |
| `run_agent_maintenance.py` | 保活开关 | 最近成功巡检、认证失效、退避及账号租约 |
| `run_domain_worker.py` | 域名开关和入口白名单 | DNS/TLS 状态、证明及证书过期、检查积压 |
| 域名 permission 服务 | 单独进程、仅回环 | 未授权拒签、服务不可用时拒绝、不可公网访问 |
| `run_notification_worker.py` | 通知开关 | 最旧未消费事件、隔离计数、失败告警/重启 |
| `run_agent_cleanup_worker.py` | 清理开关和真实验收平台名单 | 七天规则、清理待核对、禁止重复删除 |
| `run_report_export_worker.py` | 后台导出开关、WAL、原生库修复和私有存储 | 排队/租约、失败、文件大小/空间、到期物理回收延迟 |
| 原 `run_scheduler.py` | 原站调度配置 | 保留原 MAIN 能力，不与 Web 重复启动调度器 |

新发布 launcher 复用这些入口；domains/notifications/cleanup 增加停止事件，
信号后不取下一项；Web/permission 经 Waitress 停止路径。Compose 180 秒
宽限不是业务排空保证，Web 默认只短暂等待线程。worker 没有拿别的 Web
healthcheck 冒充自己健康，现有独立循环记录、只读积压 CLI 和 MAIN 状态面板，
见 [监控运行说明](distribution-monitoring-operations.md)。本地 Linux 九角色
启动/转存强杀检测/重启/全部正常停止已通过；上表真实副作用和目标环境
演练仍须另验。

由目标系统服务管理器守护；当前未安装生产服务。配置/DB 暂不可用可能使域名或通知进程退出，必须记录退出、告警并受控重启，不能只看 Web 还可访问。监控还包括磁盘/WAL、备份年龄、证书持久卷、内存/连接数、搜索延迟、反向代理限流和代理注册滥用。不要在日志中采集网盘 Cookie、原链或支付密钥。

## 七、必须完成的真实验收

| 门槛 | 所需证据 | 当前状态 |
| --- | --- | --- |
| DNS/TLS | 自动子域、自有域 TXT、拒签/首次签发/续期/解绑、IPv4/IPv6、证书卷恢复 | 未验收，基础条件待定 |
| 八平台出链 | 专用账号转存、生成/复用代理链接、MAIN/原链回退、失效/换令牌/超时、不重扣 | 未验收，不用模拟结果替代 |
| 夸克扫码，可选开关 | 手机官方授权、最终验证 Cookie 刷新、明确确认、跨会话拒绝、重复绑定、存储禁用及丢轮询取消 | 代码/模拟及匿名二维码通过；真实账号待用户确认，默认关闭，其他平台未接扫码；隔离预览禁止独立检测且不改健康状态 |
| 七天清理 | 各平台稳定 ID/物理身份、原文件和私人层级保护、活跃引用、异步/部分删除及超时核对 | 代码隔离测试通过；真实删除未审批，百度路径型不支持自动回收 |
| 资金与跨租户 | 并发领取、丢响应、幂等、冻结回滚、旧价格、暂停/恢复、越权与新旧接口隔离 | 已有隔离证据，待目标环境复验 |
| 故障与恢复 | 杀 worker、网络故障、DB 锁/磁盘满、离线恢复+旧钥、远端副作用差异核对 | 本地 Linux 九角色/强杀过期/重启/停止及隔离崩溃测试通过；真实副作用与目标恢复未完成 |
| 容量与防刷 | 已确认代理/日量、CPU/内存/磁盘、P95/错误率、SQLite 竞争、MAIN 预算、限流；代理三类密码操作共享容量与过载恢复 | 密码准入有隔离并发/HTTP 证据；目标环境仍未压测，单进程保护不是完整防刷 |
| 产品剩余项 | 基础历史/同步及后台 CSV、积分报表/提示时长、容量/MAIN/公开预算、人工异常核对、安全流式搜索及进程/积压监控已有实现；仍需完整远端回查/孤儿定位、目标导出/搜索容量及浏览器补验 | 未全部验收；后台导出默认关闭，发布镜像与两个独立 Windows 环境原生库已合格，原旧解释器仍不合格；人工工作台不自动证明物理账号结果，见实施记录 |
| 聚合支付，最后 | 渠道文档、验签、金额/商户/订单一致性、查单、幂等入账、对账与异常流程 | 渠道名称待提供，未接真实收款 |

每项记录测试环境、版本、时间、操作者、用例、结果和脱敏证据。存在 P0/P1、未核对的资金/删除状态、缺失必要外部条件时，不签正式上线验收；仅允许明确标识的隔离或受控内部试用。

## 八、异常处置和回退

先停止受影响的新领取/注册或清理，保留冻结、任务、outbox 和审计，禁止直接改余额、删任务或循环重试远端副作用。转存、凭证和清理恢复分别按 `distribution-delivery-operations.md`、`distribution-credential-operations.md`、`distribution-cleanup-operations.md`。

代码回退和数据库恢复是不同操作。不要让旧代码随意打开新 schema，或用旧快照覆盖线上库来掩盖资金差异。正式回退脚本和服务管理配置须在基础设施确定后演练，本轮没有发布、部署或生产回退。
