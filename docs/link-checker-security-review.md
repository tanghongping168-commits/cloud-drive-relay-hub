# 链接健康检测安全审阅与运行约束

2026-10-20。范围为原有链接健康检测模块及其公开接口，不是整站安全认证或正式
上线批准。按已确认的逐模块开发授权实施，没有迁移生产库、调用真实账号、
删除文件、修改依赖清单或部署。支付仍最后处理。

## 结论

修复了可被匿名请求触发的内网 HTTP 探测路径，并补齐参数、会话、缓存及并发
边界。原 12 类免登录检测、前端测活、MAIN 巡检和分销预检继续使用同一引擎。
安全拒绝、DNS 异常、上游限流/故障等不能作为资源已失效的证据。
反向代理/WAF 是否已拦截这些路径在本次代码证据中不可见，仍需运行环境确认；
不以未见外部拦截为前提夸大已部署环境的实际利用范围。

## 发现与处置

### LC-01 / P0 / High：目标地址可被平台提示或 URL 子串绕过

- 规则：`FLASK-SSRF-001`。
- 位置：`src/services/link_checker/base.py:43`，原 `can_handle`；
  `detectors/{cmcc,unicom,uc}.py` 中直接 `sess.get(url, ...)` 的调用。
- 修复前证据：先按 `disk_type` 返回 true，再用域名字符串是否出现在整个 URL
  判断平台；不是检查 URL 的真实 hostname。新测试在修复前实际捕获了对合成
  loopback/metadata URL 的请求意图，传输已 Mock，没有真的请求这些地址。
- 影响：匿名调用者可借服务器访问内网 HTTP，泄露可达性或造成探测副作用。
- 修复：严格解析 scheme、默认端口、hostname、用户信息、控制字符；平台提示
  不再授权网络地址，只匹配官方域名及其真实子域边界。IPv4/IPv6 字面值、
  路径/查询中的假域名、后缀伪装和凭据型 URL 均不能选择探测器。
- 状态：修复并有 API/引擎/平台回归。这里只证明当前内建探测器，其他出网模块
  仍须分别审阅，不能据此声称全站没有 SSRF。

### LC-02 / P0 / High：默认重定向和二次 DNS 解析可越过初始校验

- 规则：`FLASK-SSRF-001`。
- 位置：`src/services/link_checker/transport.py:50`、`:76`、`:119`。
- 修复前证据：原探测器使用普通 Session 和自动重定向，没有逐跳目的地检查。
- 影响：即使初始地址合法，重定向或 DNS 结果变化仍可能触达私网。
- 修复：复用 Requests adapter/redirect 和 urllib3 连接池；每跳必须为当前平台
  域内 HTTPS。A/AAAA 各有 2 秒查询期限，拒绝混合私网/特殊地址、组播、保留、
  未指定地址、空结果和
  超过 16 个地址；最多尝试前 4 个已验证数值地址，单连接阶段 8 秒预算。
  建连参数使用已验证 IP，不把域名再次交给 HTTP 层解析；TLS/SNI 和证书
  校验仍使用原主机名。合法相对/同平台 HTTPS 跳转保留，最多 3 跳；拒绝
  跨平台、用户信息、私网及 HTTPS 降级。
- 状态：模拟 DNS、socket、Requests 重定向与 TLS 参数测试通过；不是目标
  网络实际 TLS 握手证明。DNS/出口防火墙和真实平台跳转仍需部署验收。

### LC-03 / P1 / Medium：公共批量输入缺少类型和数量上限

- 规则：`FLASK-SSRF-001` 的非可信输入边界及资源保护。
- 位置：`src/routes/search_routes.py:127`、`:151`；
  `src/services/link_checker/validation.py`。
- 修复前证据：顶层直接 `data.get('items')`，没有逐条类型与大小校验；数组、
  字符串、空条目和错误字段类型可触发异常或进入批量调度。
- 修复：POST 最多 512 KiB，1-100 条；URL 最多 4096 字符、密码 256、平台
  64，拒绝无效 Unicode、重复 GET 参数和不合法 refresh。畸形参数 400，
  超大请求 413，不开始探测。保留原 URL/密码/平台字段别名、结果顺序和
  success/results/data 响应结构；内部巡检不因公共单批上限被裁剪。
- 状态：边界、别名、100/101、JSON 和不启动调度的回归通过。

### LC-04 / P1 / Medium：共享 Session Cookie 和凭据环境

- 规则：`FLASK-SSRF-001`，会话隔离。
- 位置：`src/services/link_checker/engine.py:149`；`transport.py:143`。
- 修复前证据：单例引擎持有同一个 requests.Session，所有访客/线程复用。
- 影响：分享验证 Cookie 可能影响其他链接/访客的检测结果；环境 netrc 或代理
  也不应被匿名目标请求意外使用。
- 修复：每个实际探测独立 Session、结束关闭；允许同次协议调用内部复用，不
  在访客间共享 Cookie。`trust_env=false`，不读 netrc/环境代理；拒绝显式
  HTTP 代理和关闭 TLS 验证。没有修改转存客户端、搜索代理或扫码专用会话。
- 状态：隔离/关闭及代理/TLS 拒绝测试通过。原来依赖环境代理才能测活的部署
  需要单独设计受控出口，不能通过取消校验来恢复。

### LC-05 / P1 / Medium：缓存无界、等待者可读旧结果、并发缺少总上限

- 规则：资源保护与共享结果完整性。
- 位置：`src/services/link_checker/engine.py:32`、`:109`、`:135`、`:182`。
- 修复前证据：缓存不主动清理，单飞失败后等待者仍读取缓存项且不检查有效期。
- 修复：每进程 2048 项 LRU/过期淘汰；缓存和返回值分离，调用方不能污染缓存。
  复用标准库 Future 向等待者发布这次结果，不把历史过期的 ok 当新结果。
  每进程最多 12 个实际探测，批量工作线程不超过该值；忙碌时返回 uncertain，
  不无限排队，不把拥塞写成 bad。密码摘要、平台及规范资源键隔离仍保留。
- 状态：淘汰、污染、单飞失败、多线程占位/拒绝和原密码隔离回归通过。
  这是进程保护，不是跨主机配额或完整 DDoS 防护。

### LC-06 / P1 / Medium：无上限响应及上游故障误判

- 规则：资源保护、失效判定完整性。
- 位置：`src/services/link_checker/transport.py:119`。
- 修复：响应按流读取，解压后最多 512 KiB；超限/异常关闭 response。上游
  401/403/408/425/429/5xx 不交给页面关键字逻辑判为 bad。网络读取仍有原
  timeout，不把它宣传为严格的整个业务墙钟截止时间；慢速网络和总耗时仍需
  在真实容量与故障演练中验证。
- 状态：普通 JSON、超限正文、gzip、响应关闭和上游错误测试通过。协议自身
  的真实错误码/404 语义仍需平台验收，不能仅靠合成报文批准自动删除。

### LC-07 / P1 / Medium：查询中嵌入其他分享 URL 可串用健康结果

- 规则：共享检测状态的完整性。
- 位置：`src/services/link_checker/engine.py:86`。
- 修复前证据：规范键的通用正则会搜索整条 URL；一个合法平台 URL 的查询
  中嵌入另一个平台 URL，再提供相同平台提示，可得到同一 cache/flight key。
  新测试实际复现 UC 的 bad 被原样返回给独立夸克资源，而夸克探测器没有执行。
- 影响：匿名检测可以污染其他资源的健康提示，或合并不应合并的检测请求。
- 修复：缓存与单飞键同时包含真实 hostname、path、fragment、规范键、平台
  和密码摘要。普通同一路径的密码/追踪参数复用保留；不冒险跨主机/路径复用。
  没有改全局历史规范键、数据库索引或资源 ID，避免越过本模块重建历史数据。
- 状态：先复现失败后修复，回归通过；其他模块使用该通用规范键的方式仍需
  各自审阅，不能把本处的隔离声明扩展到整个仓库。

## 兼容性与上线操作

1. 初始旧 HTTP 分享由专用 Session 升级到 HTTPS，原 UI 返回 URL 不改写。
   本模块不再允许明文 HTTP 出网或 HTTPS 降级。真实平台如果只有 HTTP，先
   返回无法确认，不扩大网络权限。
2. 平台 API 新增域名/跳转应先核对官方来源、协议、证书与真实行为，再精准
   更新该探测器的域范围并添加测试；不能填 `*` 或信任客户端 disk_type。
3. DNS 必须能返回可信公网 A/AAAA。出站策略需允许受控 DNS 和官方 HTTPS，
   同时在网络层拒绝内网/链路本地 HTTP；不把应用检查当唯一网络边界。
   2026-10-21 与域名模块共用本地 `public_unicast_address`，额外覆盖旧
   site-local、IPv6 zone、映射/过渡与 `192.88.99.0/24` 废弃中继；正常
   IPv4/IPv6 保留。无新依赖；增量及在途请求限制见 `distribution-domain-operations.md`。
4. 保留原 `ok/bad/locked/uncertain/unsupported` 状态口径。安全拒绝和异常不
   证明文件已删除；不要把它们加入自动删除条件。
5. 专用 Sessions/连接池只用于健康检测，不全局 monkeypatch Requests、DNS
   或 socket。复用既有 requests/urllib3/dnspython，未复制第三方 HTTP 引擎
   源码、增加依赖、修改数据库或计费/任务归属。
6. 对未重启的旧预览/旧 worker，不声称其 Python 内存已经加载新代码。本轮
   没有绕过此前的预览启动策略限制；以隔离测试进程加载新实现验证。

## 验证与证据边界

`tests/test_link_checker_security.py` 为 32 项专项，所有其中的 DNS、socket、
TLS 和 HTTP 场景为明确合成；Flask test client 通过真实路由和引擎验证输入
到检测边界，不请求私网、云盘账号、转存或删除。原 12 类协议的 19 项测试
以及整仓结果见 `distribution-implementation-progress.md`。不要把 transport
Mock、API 200 或 TLS 参数测试当成真实网盘/目标服务器验收。

测试环境当前安装版本：Requests 2.32.3，dnspython 2.8.0；Windows Python
3.11 环境 urllib3 2.8.0，原 Python 3.14 环境 urllib3 2.7.0。没有升级原环境；
上述版本记录不是依赖漏洞审计结论。Linux/目标依赖锁定和真实网络仍是门槛。

复跑中 3.14 的 TLS 测试桩曾只返回普通 tuple，而该环境 urllib3 期望命名字段；
已用标准库 namedtuple 同时满足两版形态，保留 SNI/验证断言并在两环境重跑。
这是测试桩修复，不修改 urllib3 的实际 TLS 逻辑，也没有降低证书验证要求。

参考：[Requests 会话与 adapter API](https://requests.readthedocs.io/en/latest/api/)，
[OWASP SSRF 防护](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html)。
