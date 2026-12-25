# 分销生产编排与启动门禁

2026-10-23 更新。独立增量发布配置，保留原 `Dockerfile`、`docker-compose.yml`
和本地 `serve.py`。本机 Linux Docker 已完成镜像构建、离线全量回归及九角色
合成库启动/强杀/恢复/停止演练，详见实施记录。此结果不代替目标 Linux
服务器验收；目标域名、服务器、DNS 和聚合支付渠道仍待定。没有生产部署、
申请证书、生产迁移或真实云盘操作。

## 文件与适用范围

| 文件 | 作用 |
| --- | --- |
| `deploy/Dockerfile.distribution` | 固定官方 Alpine 3.24 / Python 3.11.17 amd64 digest；提取实际 musl ELF 库闭包到精简运行镜像，非 root 运行 |
| `deploy/python-base.lock.json` / `image-scanner.lock.json` | 已构建官方底座与离线扫描器的固定摘要 |
| `scripts/build_runtime_root.py` | 提取运行文件、原包版本/许可证和库哈希，省去安装工具及未使用的系统工具 |
| `deploy/Dockerfile.verify` | 在正式运行文件上补测试工具，执行全套 Python 回归；不作为正式镜像 |
| `scripts/qa_release_container.py` | 在断网临时卷验证九角色、进程重启、独立调度和带凭证的备份恢复 |
| `deploy/distribution.compose.yaml` | 独立 9 服务拓扑，含可选后台导出，不与默认 Compose 隐式合并 |
| `deploy/release.env.example` | 仅公开镜像摘要、宿主绝对路径和端口，不存密钥 |
| `deploy/runtime.env.example` | 私有运行文件格式，故意保留不可启动的占位符 |
| `run_distribution_release.py` | 显式角色启动、文件配置读取、启动拒绝和预检 |
| `src/services/distribution_release_service.py` | 无应用导入/迁移/联网的启动配置门禁 |
| `scripts/validate_distribution_manifest.py` | 验证 Compose 展开后的 JSON，不部署、不读密钥正文 |

支持**单台 Linux、同一可靠本地磁盘上的 SQLite**，不是多主机共享数据库方案。
Web、TLS permission 使用 host network，但程序只绑定 `127.0.0.1`；入口须在
同一受控主机并通过回环访问。host network 不隔离宿主网络，不能用它容纳不可信
租户进程。其他 worker 使用默认私有容器网络，没有端口映射。
不适用于直接套在 Windows 容器、Docker Desktop 或 Kubernetes 上。

## 角色与开关

所有角色共用同一应用镜像 digest、DB 目录和分销/凭证密钥。进程重启不会
创建分销 schema 或绕过开关，错误设置退出 78。示例默认关闭注册、店铺出链、
各 worker、扫码和清理，必须逐项验收后启用。

| 服务 | Compose profile | 运行角色 | 必需附加开关 |
| --- | --- | --- | --- |
| web | 默认 | web | 分销启用；允许店铺/注册仍关闭的准备状态 |
| delivery | distribution | delivery | 分销启用；既有领取可继续收尾 |
| maintenance | distribution | maintenance | ACCOUNT_MAINTENANCE_ENABLED=true |
| notifications | distribution | notifications | NOTIFICATION_WORKER_ENABLED=true |
| domain-worker | domains | domains | DOMAIN_WORKER_ENABLED=true |
| tls-permission | domains | permission | 同上；回环 5008 |
| scheduler | scheduler | scheduler | 原 MAIN 调度 leader，不能同时运行旧 scheduler |
| cleanup | cleanup | cleanup | CLEANUP_ENABLED=true 且有已验收的稳定 ID 平台名单 |
| report-worker | reports | reports | REPORT_EXPORT_ENABLED=true，私有文件/WAL/原生库门禁 |

表中附加开关均以 `DISTRIBUTION_` 开头。profile 和配置开关是两层独立控制；
只设开关不会自动拉起 worker，只启 profile 不会替你放开开关。不要为了消除
进程退出而提前开清理、店铺或扫码。示例没有支付服务，聚合渠道按用户要求最后接。

`DISTRIBUTION_TRANSFER_APPROVED_CLOUDS` 和 `DISTRIBUTION_RECOVERY_APPROVED_CLOUDS`
是两份逗号分隔的平台名单。生产默认均为空，逐个平台完成对应联调以后再填。
暂停转存后，新领取回退到原链接，已排队且尚未开始网盘写入的任务也遵循该范围。
扫码、平台清理和恢复总开关各自独立。网盘名称和留证范围见
[远端恢复](distribution-remote-recovery-operations.md)。

## 首次准备

1. **先固定版本与目标环境**：基于 Alpine/musl 的官方 Python 3.11 base digest、
   应用源码快照、构建依赖清单、架构、镜像 digest 和入口 Caddy 稳定版本。
   构建文件要求 digest，不接受只写 latest；语法通过并不能证明摘要对应的
   镜像真实存在、受信或已构建。本地已生成待发布复核镜像，尚未推送仓库。
   SQLite WAL-reset 原生库门禁保留，不按 Python 版本推断已经修复。
   镜像现接入固定官方 3.54.1 的独立构建阶段与精确探针，见
   `sqlite-native-operations.md`；Windows 与本地 Linux 镜像均已实测加载固定
   3.54.1/source_id，完成镜像扫描及运行。目标主机验收仍保留，旧解释器
   仍不合格。
2. **先完成管理员初始化和显式迁移**：新库先在隔离准备环境用原站流程创建
   非默认管理员；旧库使用当前备份/迁移手册升级。对最终维护副本做完整性、
   外键、密钥、账本与业务核对，显式迁移至 v20 后再受控切换。生产 Web 和
   scheduler 启动时校验现有表，不自动播种 API 源、写入管理员或重载主题默认配置。
3. **准备三个互不重叠的真实宿主目录**：state（含 pan_relay.db、WAL/SHM、
   operation-locks、待处理补偿和私有 report-exports），logs，uploads。不能把 state/logs 挂进
   `static/uploads`，也不能把 secret 放进这些目录。使用绝对真实路径，先
   由运维核实 symlink、磁盘、权限和备份，Compose 不自动创建缺失目录。
4. **迁移原上传文件**：保留原 `static/uploads` 内容并放入受控 uploads 卷；
   不删除原文件，不让新空挂载遮住正在使用的 Logo。模板、主题、JS、字体和
   第三方许可证在镜像内，只读，不在生产挂载源码覆盖镜像。
5. **私有 runtime 文件放在仓库/构建上下文之外**，例如
   `/srv/pan-relay/private/runtime.env`。使用现有密钥，不因发布重新生成导致
   历史凭证无法解密；保留受控恢复副本。文件内容为 python-dotenv 支持的
   KEY=value 字面量，可单引号包裹 JSON，不做 `${VAR}` 插值。
6. 容器使用 UID/GID **10001:10001**。state/logs/uploads 对它可写；runtime
   仅它或受控组可读，模式 0600/0640 或只读等价，不可组写、其他用户可读或
   可执行。Compose 本地文件 secret 保留宿主文件实际权限，不要以 YAML 的
   uid/gid/mode 能自动修复 bind 文件权限为前提。rootless/userns 下须确认
   实际 UID 映射。此处没有替用户执行 chown/chmod 或复制生产数据。
7. 配置公开主站、托管子域根、真实入口 IP、安全 Cookie、独立随机 SECRET_KEY
   和 DISTRIBUTION_SECRET、版本化加密密钥环。禁止密码重置/debug。runtime
   不能覆盖 image、DB 路径和两个监听端口；它们由 Compose 固定配置注入。

代理密码容量另由 `DISTRIBUTION_PASSWORD_HASH_WORKERS` 控制，默认每进程 2、
合法范围 1-8；预检和启动门禁拒绝坏值。配置前核对实际哈希成本与进程数，
不可将单进程上限当成集群上限或总内存保证。过载和注册恢复规则见
[代理密码服务容量](distribution-password-operations.md)，原 IP/访问预算不变。

店铺同步/SSE 搜索共用 `DISTRIBUTION_SHOP_SEARCH_WORKERS`，默认每进程 2、
范围 1-8，且不能超过 `WEB_THREADS-2`。预检与启动均拒绝坏配置，过载快速
503/SEARCH_BUSY，不排队或消耗日搜索预算；不是独立保留线程或集群总量。
实际 WSGI 线程、进程数与反代需共同验收，详见
[店铺搜索运行说明](distribution-search-operations.md)。

启动时只读校验不等于全量上线预检。它不自动修复锁钱包、核对远端结果、
恢复密钥、校验域名真实 DNS，也不保证给定路径当前有写权限或服务容量足够。
这些仍须完整预检和真实验收。Windows `--check-only` 不检查 POSIX/容器运行条件。

## 构建与静态验证

以下都是**后续目标环境的操作模板**，含占位符不能直接执行；本轮本机已
构建和测试，未执行目标部署或 push。不要把真实密钥传入 build-arg、镜像、命令行或 Compose
interpolation 环境。构建上下文必须先核对没有私有数据，外置 runtime 文件。

```text
docker build -f deploy/Dockerfile.distribution --build-arg PYTHON_BASE_IMAGE=<python-alpine-image@sha256:locked-digest> -t <reviewed-release-tag> .
```

Dockerfile 显式复制运行依赖闭包和许可，不复制数据库、日志、报告、演示预览、
用户上传或私有部署文件。新运行目录空创建，但服务必须挂载已准备的实际数据。
应用 digest 一经部署不变，升级换 digest，不允许带着旧容器原地改源码。

Python 应用、bootstrap 和隔离审计工具现已分别生成完整传递依赖哈希锁；
两个 Docker 入口与 CI 均强制 wheel/hash，并同时校验直接清单不漂移，见
[依赖安全说明](dependency-security-operations.md)。release 构建额外要求已审阅
的 Python 3.11.15+ 的 3.11 系列 base digest，审计/锁生成工具不装入正式环境。
当前固定底座为官方 `3.11.17-alpine3.24`，完整摘要见 `deploy/python-base.lock.json`。正式阶段
仅保留 `/usr/local` 的运行内容、项目、私有 SQLite、实际链接库、CA、时区
和必要 shell；不含 pip/setuptools/ensurepip、编译器、登录/挂载工具。
`/app/runtime-inventory.json` 留存包版本与运行库哈希，APK 记录保留真实原包
版本及许可证，扫描不隐藏剩余文件所属包。运行扩展范围变化须重审闭包，
不能在正式容器中临时安装补丁。
`apk upgrade` 使用构建当时的仓库状态。构建要求 `libssl3` 和 `libcrypto3` 均达到
`3.5.9-r1`，运行验收再核对镜像中实际保留的版本。保留已验镜像摘要用于发布。CI 记录源码提交、
镜像配置摘要与扫描库时间，运行验收及漏洞扫描均核对同一个镜像配置摘要。漏洞扫描
使用当次下载的公开库，并保留全部严重级别的结果。

只做 Compose 解析可以不连接 daemon。显式指定公开 `--env-file`，防止命令
隐式读取工作区 `.env`。验证全角色拓扑时启用全部 profile **只用于 config**：

```text
docker compose --env-file <public-release-env> -f deploy/distribution.compose.yaml --profile distribution --profile domains --profile scheduler --profile cleanup --profile reports config --format json --no-env-resolution | python scripts/validate_distribution_manifest.py
```

shell 必须检查管道两端退出码，不能让 Compose 失败被右端掩盖。输出只含检查
名称/状态，不打印路径、秘钥或整个 manifest。CLI 返回 0 仅 `static_ok=true`，
始终 `release_approved=false`；它验证角色、共享镜像/DB、隔离卷、secret、
加固和非公开端口，不验证宿主实际路径/权限、镜像内容或 DNS。

当前 Compose v5.1.1 离线解析通过，使用了明确的合成 `.invalid` 镜像摘要和
公开示例路径，不是已拉取的正式镜像；CI 增加同样的 config 检查，但本轮
没有提交/触发 CI，不能记为 CI 已通过。目标 Compose 必须支持所用参数。

## 配置门禁、预检和启动

准备环境中先执行只读门禁，不会启动 Web/worker：

```text
python run_distribution_release.py web --runtime-file <private-runtime-file> --check-only
```

此命令还需注入公开固定设置 RELEASE_IMAGE、SQLITE_DB_PATH、
DISTRIBUTION_DB_PATH（同一路径）和可选端口。不要把真实 secret 放命令行。
纯静态拒绝输出通用 RELEASE_START_REFUSED、退出 78，不回显原始异常或密钥。

在真正目标 Linux 容器、已关闭新流量且排空远端任务的维护窗口，由运维显式
执行完整只读预检。此命令会创建一次性检查容器，但不启动业务服务：

```text
docker compose --env-file <public-release-env> -f deploy/distribution.compose.yaml run --rm --no-deps web preflight
```

预检检查准备开放后的最终开关；准备期关闭入口时会 FAIL，这是预期，不能为了
让报告变绿而提前开放真实流量。维护入口、防火墙、进程排空需要运维控制。
任何静态成功仍不是正式批准。迁移、恢复、换钥须按既有手册单独执行。

全部外部验收/批准后，才可选择所需 profiles 启动。不要直接全 profile 上线，
尤其不要未审批就加 cleanup；也不能同时运行旧 Compose、宿主旧服务和新服务
争夺端口/调度锁。每个服务最多一份是当前模板初始值；要增 worker 先压测。

## HTTPS 入口契约

- Caddy 等入口与 Web/permission 在同一受控 Linux 主机。入口只反代到
  `127.0.0.1:<WEB_PORT>`，permission 端点不对公网代理。5004/5008 不开放公网。
- 入口保留**真实原始 Host**，清除客户端伪造转发头，重建 X-Forwarded-For 和
  X-Forwarded-Proto。当前只支持一层可信回环代理，不信任 `*`、任意转发 Host
  或 CDN 直传 IP。再套 CDN/多层代理需要先重新设计并验收可信链。
- Waitress 仅信任回环同层的 for/proto，最后可信客户端 IP 进入 REMOTE_ADDR。
  新发布 WSGI 边界清除遗留 X-Real-IP/CF/True-Client-IP 等原始头，旧日志/限流
  只能读到已解析地址；不在全项目擅自信任 ProxyFix。
- 发布入口设置 ADMIN_COOKIE_SECURE；登录、改密码换发和退出 Cookie 均保持
  Secure/HttpOnly/SameSite=Lax。代理/访客继续沿用原安全 Cookie。只有独立
  发布入口强制 secure，原本地 HTTP 预览不受影响。
- 实际 Caddy 版本、DNS 插件、TLS 首签/续签和证书卷尚未确定；本模板不内置
  假通过的 Caddy 配置。按域名手册完成 TEST CA→真实 CA 验收。

## 停机、健康与监控

Compose 发送 SIGTERM，最长 180 秒后仍未退出会强杀。delivery/maintenance
原有停止事件保留；domains/notifications/cleanup 新增同类事件，收到信号
完成当前调用后不取下一项，等待期间可及时醒来。错误状态/未知副作用仍按
原持久化栅栏处理，**不因停机猜测“没转存/没删除”并自动重试**。

发布 launcher 的 Web/permission SIGTERM 进入 Waitress 自带停止路径。
Waitress 3.0.2 默认 dispatcher 等待约 5 秒，**不是 180 秒请求排空保证**，
也不是整个业务墙钟截止时间。计划维护须先关闭新流量、等待活跃请求/远端
调用结束；强杀、硬断电、慢网、lease 到期及恢复仍须目标演练。单测中的
信号回调不等于真实 Linux container stop 已验证。

Web healthcheck 使用仅回环可达的发布内部 `/internal/readyz`，转交真实
MAIN Host 的 `/readyz` 检查当前 DB/schema 和原生库；permission 检查自己的
HTTP/DB，其余七个角色各检查自己的循环记录，均不借用 Web 的健康状态。
这仍不证明远端、完整账本或全功能健康。MAIN“运行状态”及只读 CLI 现在
观察进程、队列年龄、过期租约、通知隔离、待核对、锁钱包和磁盘；详见
[监控运行说明](distribution-monitoring-operations.md)。仍需外部告警接收、
域名证明与证书/备份年龄检查。restart 不会自动修复应用
unhealthy、权限错误或死循环；未知退出和重复拒绝要告警，不能只看容器在。

定期核验 WAL/磁盘、备份年龄与恢复、日志滚动、证书卷和密钥恢复副本。host
network、本机可信 root/Docker 管理权限和本地其他进程属于信任边界，不给
不可信用户宿主 shell 或 Docker socket。容器没有挂载 Docker socket。

## 验证边界

`tests/test_distribution_release.py` 覆盖启动拒绝、schema/DB 不变、配置文件、
manifest 破坏拒绝、HTTPS Origin 原路由、转发头、三条管理员 Cookie 路径和
worker 停止回调。完整数量与结果见实施记录。新增 Linux 验证已实际构建
并运行九角色、强杀转存、检查 stale 后重启、逐个真实 SIGTERM 正常停止。
所有 DB/账号为临时合成数据，容器断网、无公开端口，不联网出链、不实际
删除真实文件。镜像原始全等级扫描和无豁免门禁同时保留；中低危仍须追踪。

正式验收还缺：目标 Linux 主机的文件 bind 权限与 rootless、远端操作进行中
的杀停和恢复、主机出口/防火墙/HTTPS、各平台、压力与支付。测试通过不是无 Bug
保证；此模板和启动门禁只补齐发布能力，不能自动完成这些人工门槛。

参考：[Waitress 参数](https://docs.pylonsproject.org/projects/waitress/en/stable/arguments.html)，
[Docker Compose 文件 secret](https://docs.docker.com/compose/how-tos/use-secrets/)，
[Docker host network](https://docs.docker.com/engine/network/drivers/host/)。
