# 依赖安全、哈希锁与受控升级

2026-11-18 复扫发现两项新增高危记录。应用依赖锁更新为 `dnspython==2.9.2`
和 `soupsieve==4.0`，按 PyPI 发布文件更新 SHA-256，未增加扫描豁免。移除了
早期 Python 3.11 补丁版回退到旧 Soup Sieve 的规则，生产解释器仍遵循原有
Python 3.11.15+ 基线。修复范围见维护者公告
[CVE-2026-128089](https://github.com/rthalley/dnspython/security/advisories/GHSA-vvf4-9x63-8xvv)
和 [CVE-2026-126190](https://github.com/facelessuser/soupsieve/security/advisories/GHSA-mmhr-3c5m-f64f)。

2026-11-05 复验新增两项修补。运行依赖 dnspython 固定为2.9.0，安装工具
setuptools 固定为84.1.0，分别修复DNS压缩指针链耗用CPU和Windows旧式
wheel安装路径越界。应用锁及安装工具锁更新对应包的哈希，其他包版本保留。
源码与影响范围见 [dnspython公告](https://github.com/rthalley/dnspython/security/advisories/GHSA-45c3-73f7-pv4m)
和 [setuptools公告](https://github.com/pypa/setuptools/security/advisories/GHSA-xmj3-9gf7-h52w)。

DNS的17级指针链反例在旧版复现，新版拒绝，正常16级仍可解析。setuptools
使用临时目录和合成wheel复现，旧版在指定目录外创建文件，新版抛出
ValueError并阻止创建，旁边的校验文件始终一致。应用及审计工具的两份
完整锁定依赖审计均为零告警。最新候选镜像和全量复验记录归档于
`output/uc-qr-20261104/`，旧失败报告独立保留。

2026-10-26补充：当前镜像审计必须保存原始扫描与同缓存db元数据，强制
24小时/NextUpdate/UTC顺序、覆盖及类型校验，任何等级仍阻断，见
[镜像门禁](image-scan-evidence-policy.md)。当前UI候选已用新库断网扫描通过，
证据见本轮报告；不变更依赖锁，不恢复旧braces豁免，不新增定时任务。

2026-10-23 最新：按用户要求消除正式镜像 26 条中低危记录。分销发布底座
改为固定官方 Alpine 3.24 / Python 3.11.17 amd64，使用 musl 替代 glibc、
BusyBox sh 替代 dash，移除未使用的 bzip2 扩展，zlib 使用 1.3.2-r1。
保留实际 ELF 闭包、原 APK 包记录、版本、来源及许可证。安装工具仍仅
留在构建阶段，正式运行不含 pip/setuptools/ensurepip、挂载/安装工具。
同一更新漏洞库复扫：旧镜像 LOW10/MEDIUM16，新镜像所有等级 0。
扫描门禁现为任何等级有记录即拒绝，零豁免、零忽略。完整证据见
[系统依赖修复记录](system-runtime-vulnerability-remediation-20261023.md)。
这仅是当前镜像/漏洞库的结果，目标平台和业务上线验收仍保留。

当前 Node 构建已按用户明确授权迁移到 Tailwind 4.3.3，braces 及其引入链已
移除，不再应用本地补丁或接受五条告警。现行步骤、兼容规则与零告警门禁见
[Tailwind 4 升级说明](tailwind4-upgrade.md) 和 `node-build-policy.json`。
本文件后面的 Tailwind 3、五条 high、风险接受和本地补丁章节均为历史记录，
不能继续作为当前依赖配置或发布例外。原扫描证据、许可证和决策没有删除。

2026-10-21。本轮只调整已用包的版本和安装/审计链，不更换框架、数据库或网盘
协议，不启用支付、生产开关或真实云盘操作。旧虚拟环境及运行中的预览未更新，
不能把它们视为已加载这些修复；发布须使用全新环境和受控切换。

## 发现与处理

使用独立 `pip-audit==2.10.1` 扫描旧 Python 3.11 已安装的 29 个包，返回 43 条
告警记录，含重复数据；按包/告警 ID 去重为 27 项，涉及 6 个包。这不是 43 个
已经被利用的漏洞，也不是都能通过本项目业务访问。未提交真实凭证或应用数据。

| 包 | 原版本 → 固定版本 | 适用边界 |
| --- | --- | --- |
| Flask | 3.0.3 → 3.1.3 | 修复特定 session 读取方式遗漏 `Vary: Cookie`。用临时 session 复现，但当前业务使用 JWT/独立代理会话，不能宣称已经发生跨用户缓存泄漏。 |
| PyJWT | 2.10.1 → 2.15.1 | 畸形 header 递归异常可越过原管理员异常捕获；修复后真实 `token_required` 返回 401、不执行业务。另测深层 payload、未知 crit 及原 HS256 令牌兼容。不使用 JWK/JWKS/混合非对称算法，不能将所有上游算法告警当成本项目权限绕过。 |
| Requests | 2.32.3 → 2.33.1 | 临时假 netrc 复现错误主机凭据归属，修复后按真实 hostname 匹配。匿名检测已另有 trust_env=false/固定主机限制；无真实 netrc/账号请求。本项目未调用 extract_zipped_paths，但该修复也包含在固定版本中。 |
| python-dotenv | 1.0.1 → 1.2.2 | 修复 set_key/unset_key 的链接/跨设备写入风险；未发现本项目调用这两个 API，仅做预防性更新。不对真实 .env 或链接运行覆盖 PoC。 |
| pip / setuptools | 24.0 / 79.0.1 → 26.2.2 / 83.0.0 | 构建/安装工具单独锁定。应用不接受访客提供的安装包，安装只接受已锁哈希的 wheel；不是远程业务接口修复。 |

原 8 个未受本次修复影响的直接依赖版本不变。传递依赖由锁固定；已验证的
Windows 3.11.15 / 3.14 均安装 27 个应用包和 2 个安装工具。8 项依赖安全专项
与 7 项安装锁专项、整仓结果见实施记录，不能替代真实网盘或 Linux 运行验收。

## 三类清单

- `requirements.txt` / `requirements.lock`：应用直接依赖及完整传递闭包，含环境标记和制品 SHA-256。
- `requirements-build.txt` / `requirements-build.lock`：仅 pip/setuptools 安装工具。
- `requirements-tooling.txt` / `requirements-tooling.lock`：隔离审计/生成工具 pip-audit、uv 及传递依赖，不装入应用环境或发布镜像。

锁由官方 `uv==0.13.4` 生成，不手工抓取版本拼接哈希。通用锁包含例如 Windows
tzdata 和不同 Python 补丁级的 soupsieve 条件；不表示任意平台都有可用 wheel。
生产 release 基础镜像必须为已审查的 Alpine/musl Python **3.11.17 的 3.11 系列**
固定 digest。其他架构/运行时先完整验证，不使用缺 wheel 时的源码编译兜底。

全新应用虚拟环境中执行：

```text
python -m pip install --require-hashes --only-binary=:all: -r requirements-build.lock -r requirements-build.txt
python -m pip install --require-hashes --only-binary=:all: -r requirements.lock -r requirements.txt
python -m pip check
python scripts/run_checks.py
npm test
```

同时传直接清单与锁，pip 会对版本漂移拒绝解析，而不是忽略需求文件。缺少
传递 pin、缺失/不匹配哈希均拒绝；7 项离线测试调用真实 pip、禁止网络，只
下载自建的临时 wheel，不安装包或修改运行环境。已安装包不会重新核验 wheel
哈希，因此正式构建必须全新环境，不能拿旧环境的 already satisfied 当证明。

两个 Docker 入口和 CI 均使用这套安装方式；旧 Docker 默认业务入口保留，
分销发布仍使用 `deploy/Dockerfile.distribution`。CI Actions 已由官方 tag API
解析为固定完整 SHA，保留原 major；checkout 不持久化凭据、工作流权限只读。
YAML 已实际解析；未提交/触发 GitHub CI，也未进行真实 Docker 构建。

## 审计与更新

在另外的全新工具虚拟环境安装 bootstrap 清单，再按哈希安装 tooling 清单。
不要在应用环境安装 auditor，以免工具依赖替换应用版本。

```text
python -m pip install --require-hashes --only-binary=:all: -r requirements-build.lock -r requirements-build.txt
python -m pip install --require-hashes --only-binary=:all: -r requirements-tooling.lock -r requirements-tooling.txt
python -m pip_audit --strict --require-hashes --disable-pip -r requirements.lock -r requirements-build.lock --format json --output <new-report.json>
```

审计工具自身用 `requirements-tooling.lock` 加 build 锁单独审计。不要把工具锁
与应用锁合并：两者有不同 Requests 版本，审计器会正确拒绝相斥清单。不能
为消除错误而强行统一应用和工具环境，或忽略漏洞/跳过失败包。

更新须先读上游变更/许可，修改直接清单，再在工具环境生成对应锁。例如：

```text
uv pip compile requirements.txt --universal --python-version 3.11 --generate-hashes --no-build --no-header --no-annotate --no-config --no-python-downloads --default-index https://pypi.org/simple --output-file requirements.lock
```

build/tooling 两组用相同参数、对应输入输出。已有输出默认保留兼容 pin；需要
升级传递包时显式指定审查过的 upgrade-package，检查锁差异与许可证，不自动
全量取 latest。重新建环境、扫描、回归及目标 Linux 构建；保留旧锁/镜像与
数据恢复方案，不在运行容器内升级。缓存/输出放受控目录，避免挤满数据库盘。

## 验证范围与仍未解决项

- 两个新 Windows 环境已按哈希安装；实际安装环境审计各 29 包、无跳过、无已知漏洞返回，锁文件审计单独完成。此结论只适用于当次漏洞库/包版本。
- CPython 3.11.15 / manylinux amd64 的 27 个 wheel 下载和哈希检查通过。Windows 下 pip 仍按宿主环境评估部分标记，因此额外下载了 Windows tzdata；这不是 Linux 安装、导入或容器启动证明。ARM64 未验收。
- pip-audit 不扫描 Debian 包、Python 内置 OpenSSL、curl_cffi 内嵌 libcurl/BoringSSL、前端资产和完整业务逻辑。此前 Windows 记录为 OpenSSL 3.5.6、SQLite 3.50.4、libcurl 8.21.0-IMPERSONATE；不是漏洞扫描或 Linux 版本证明。后续新环境的 SQLite 实际版本见下项，旧解释器未被覆盖。
- 2026-10-22 已核实旧 SQLite 3.50.4 处于官方 WAL-reset 缺陷影响范围，包审计零告警不能覆盖它。发布/预检/独立导出 worker 及 CI 保留 `src/utils/sqlite_runtime.py` 门禁。两个独立 Windows 新环境已真实加载固定官方 SQLite 3.54.1，探针和业务兼容性通过，来源/摘要/操作边界见 `sqlite-native-operations.md`。Docker/CI 定义已接入固定库，但 Linux 构建、OS/原生库扫描和实际运行仍未验收；不得放宽门禁，或把新 Windows 证据推广到旧/目标环境。
- Debian apt 包快照、真实 base/application digest、Linux 权限/停止/恢复与真实八平台仍未验收，不宣称逐字节可复现或完整可上线。
- npm 初次审计有 7 项 dev 告警；下述增量已修复 selector-parser 链的 2 项 moderate，当前仍有 **5 项 high** 来自同一个 braces 上游告警。本项目后续已加本地深度补丁，但未改上游版本或扫描结果。原始审计仍返回非零，不表示全部依赖扫描通过；用户于 2026-10-21 明确接受当前受控构建条件下的临时风险，范围和复核门禁见下文。

## Node 构建依赖增量审阅

保留 `tailwindcss==3.4.17`、三主题与两份现有 CSS。全局 override 固定官方
`postcss-selector-parser==7.1.6`，同时供 Tailwind 与 postcss-nested 使用；不是
把库伪装成不存在告警的版本，也未执行 audit fix --force。已使用的 PostCSS
8.5.30 显式列为 dev 依赖，版本不变，不在 Python 服务中新增包。

上游 tag 7.1.6 对应 `4eb3468e754f9f94d2092d103767bae98aa41438`，完整 npm
integrity 保留在 package-lock.json。MIT 许可文件更新前后 SHA-256 相同：
`2998094b38f7ace25f141fb36f334d8338f65a1812978d618b1161f4d77ae10e`。
未复制/改写 CSS 或 glob 引擎源码。该 override 跨越了父包声明的 major 范围，
因此复核了迭代插入、class 遍历/clone/转义路径，并对现有选择器做 6,646 次
新旧对照；它不是所有第三方调用方式的兼容保证。后续更新仍需相同审阅。

新增 `scripts/build_css.cjs` 继续调用原 Tailwind CLI，默认 `npm run build:css`
仍生成两份原文件；可用 `npm run build:css -- --output-dir <new-directory>`
进行隔离构建。入口使用 Node parseArgs、已有 PostCSS 与 Tailwind resolveConfig：

- 原始及有效 content 均须为当前四条固定本地 glob；不允许 raw/functions、额外数组属性、旧 purge、外部 presets/plugins 或上传目录进入扫描。
- PostCSS 解析输入源，要求三条 Tailwind 指令，拒绝 @config/@import 覆盖和超过 1 MiB 的源文本；此为解析准入限制，不是整体进程内存上限。
- 两份配置和源文本先检查，随后才创建输出并启动编译；命令不经 shell，子进程有 120 秒限时。CLI 不接 content/config/postcss/watch 或位置参数，只允许输出目录。
- 构建失败不启动后续编译。两份输出不是跨文件原子事务；应在新目录/离线源码快照完成并核验后发布，不对在线服务目录直接构建。

这不是执行不可信 JS 的 sandbox；必须使用稳定、已审阅的源码快照和受控
构建环境，不能在检查和编译之间修改配置/CSS。授权开发者仍可直接调用原
Tailwind CLI，不能把入口约束说成整个依赖包已修复。需要新 glob、CSS import、
插件或 watch 时先扩展审查和测试，不绕过构建入口。

证据与限制：

- 原 selector-parser 对 100,000 个平面 class 的隔离用例超过 5 秒被终止；修复后本机约 180 ms。该单机样本不构成跨平台性能 SLA，子进程仅解析合成文本，不请求外部服务。
- 13 项新增 JS 测试覆盖解析器及构建门禁，原 30 项保留；曾复现 purge 和 @config/import 绕过初版检查，再修复。使用 CSS AST，不把注释或普通字符串误当 @import。
- 在 C 盘全新目录仅复制 113 个构建源文件（不含 .env、数据库、日志、上传），npm ci --ignore-scripts 成功；该全新依赖树的两份编译产物与当前项目逐字节一致。E 盘中文路径下原构建也通过，未重写现有 CSS。
- braces 3.0.3 没有已发布修复，维护者质疑告警适用条件。合成调用结果受 Node/JIT 和具体模式影响：本机 8,001 字符简单模式可接受，含逗号的 8,003 字符深层模式曾抛 RangeError；不能把某次未复现当作全局安全证明。本入口在调用 glob 库前拒绝这些非固定模式。
- 全量 npm 原始报告在 `%LOCALAPPDATA%/Temp/pan-node-build-review/node-audit-full.json`，仍有 5 项 high、0 moderate（同一 braces 告警的依赖链传播），退出 1；`--omit=dev` 的 0 仅说明没有 npm 运行时依赖，不能代替全量结果。没有隐藏告警、伪造版本或自动豁免风险。

## 已确认的临时风险接受与持续复核

2026-10-21，用户明确选择接受受控缓解、保留原始告警并跟进上游修复。
记录为 `BRACES-BUILD-20261021`，机器可读范围见
`docs/dependency-risk-acceptance.json`。这是当前受信任本地源码快照、原
Tailwind 3 和仅构建依赖的条件性接受，不是认定漏洞不存在、已修复或整个
项目可以上线。Python、原生库/OS、真实 Linux、外部业务和最终支付门槛不变。

新增 `npm run audit:node`，CI 在原测试之后必跑，失败不能忽略，原始输出
跟随 always 上传的 `output/checks` 归档。本地可在新的独立目录运行：

```text
npm run audit:node -- --output-dir <new-evidence-directory>
```

目录可先存在，但三份证据文件不能已存在；重复运行请换新目录，不覆盖旧
失败报告。输出 `audit.raw.json`、`audit.stderr.txt` 和 `review.json`。扫描
会把公开依赖版本发送到 npm 官方审计端点；不加载应用 .env 或数据库，不
执行 install/fix，不自动升级。审计器只适用于已审阅的稳定构建环境，不是
对不可信源码的 sandbox，也不证明已安装包全部字节或真实运行镜像内容。

门禁同时核对：

- npm 的真实原始报告、退出码、严重度与计数，格式/网络/超时失败均拒绝；原报告按原字节保存，不把失败当零告警。
- 固定 npm 官方 registry，显式 include dev/optional/peer、info 失败阈值、锁文件读取、原项目 prefix；不受 NODE_ENV=production 或 omit=dev 隐藏开发依赖影响，不经 shell。
- 根清单不能增加 Node 运行时/optional/peer 依赖或 workspace；拒绝优先级高于 package-lock 的 shrinkwrap。保留原 override 与受控构建入口。
- 精确已接受的 GHSA、当前公告细节、五包传播关系、节点和锁定版本；新告警、等级/条件/路径变化不能继承本次决定。npm 建议升级 Tailwind major 不是自动执行许可。
- 根 package.json（包含构建前后脚本）、完整 Node 锁与受控构建脚本、本地深度补丁脚本、两配置、输入 CSS、Dockerfile/排除边界共十份摘要。文本容忍 LF/CRLF，JSON 使用解析后的稳定序列化；任何实质变化都要求重新审阅快照和接受范围。
- 审计只读校验已安装 braces 的本地补丁。npm ci 后若尚未执行构建或 npm test，拒绝本地补丁验证，不因锁仍相同而误报已应用。复核结果另有 local_patch，upstream_fixed 始终为 false；这不是完整 node_modules 供应链扫描。

`review.json` 会同时保留 `gate_passed=true`、`scan_clean=false`、
`audit_exit_code=1`、`accepted_findings=5`、本风险 ID 和
`release_approved=false`。门禁通过只表示本次扫描落在已确认的受控范围，
不是将五条高危清零。以后真正零告警时会单独标记 scan_clean；仍不自动
代表所有业务门槛通过。不得只手改 JSON 来扩展接受范围或删除原始记录。

复审曾实际复现初版脚本继承 omit=dev 后错误得到零告警，随后补齐显式
完整扫描参数；相同 omit=dev、NODE_ENV=production 及 critical 阈值环境
下复验仍完整返回 5 high、原始退出 1。中间错误证据保留在
`%LOCALAPPDATA%/Temp/pan-node-risk-review/scan-omit-before-review/`，不能
将其作为安全证明。最终证据目录和测试结果见实施记录。

曾额外创建每周跟进任务 `braces`，用户没有要求此安排，现已于 2026-10-21
按用户明确要求删除，应用返回 deleteStatus=deleted。没有后台定时跟进。
以后仅在用户要求维护时人工核对官方仓库、官方 npm 元数据和原 GHSA。
出现真正修复版本后，先复核协议/许可与依赖闭包，再受控升级、重跑 CSS/
功能回归及全量扫描，最后人工关闭本风险记录，不自动安装或发布。

接受记录和审阅代码本身也需正常版本审查；本文件不是数字签名或外部审批
系统。绕过 npm/CI 或修改检查代码仍超出这个受控构建假设，不能继承豁免。

## 项目本地深度补丁

`BRACES-DEPTH-20261021` 由 `scripts/braces_patch.cjs` 在显式 CSS 构建和
`npm test` 的 pretest 阶段应用，不是安装钩子、后台任务或生产运行时功能。
继续安装官方 braces 3.0.3，原 package-lock/integrity、版本和 MIT 许可证
不变，不使用伪版本、忽略列表或强制 major 升级。上游当前仍无正式修复。

- 先核对官方 3.0.3 的入口、常量、元数据和许可证摘要，再核对五份目标源码的完整 SHA-256。只接受原版或精确已打补丁版，所有文件验证后才开始写入。
- 给 parse 的括号容器栈、compile/expand/stringify 的递归、展开数组与 flatten 的递归、expand 的 parent 链加不可由 options 放大的上限。最大 AST 递归深度 64，解析器最多 63 个真实嵌套容器，超限抛可识别的 SyntaxError/BRACES_DEPTH_LIMIT，替代失控堆栈耗尽。
- 保留原解析器对转义、引号和方括号字面量的处理，不用简单计算左括号数量的方法误拒绝字面量。普通模式输出保持原实现。
- 检查四个构建消费者解析到同一 braces；隐藏嵌套副本、目录链接或外部重定向拒绝。写入只限 node_modules/braces/lib 的五文件，逐文件原子替换，跨文件不是事务；中断后可识别的混合状态须重新验证补齐，损坏或未知状态须在新构建目录重跑 npm ci，不能强制跳过。
- npm ci 会还原官方源码，因此每次显式构建及 npm test 都重新校验、必要时应用；只读 audit:node 不替用户写依赖。构建和打补丁需在受信任、稳定、可写的隔离构建目录执行，不在生产运行目录执行。直接绕过入口、手改源码或安装新版本不能继承本验证。

此补丁针对已知深层递归路径，不是整个库的通用 DoS 防护、内存限制或不可信
JS sandbox。宽度/笛卡尔积爆炸等仍依赖固定本地 glob 准入和编译超时，未允许
访客提供模式。npm 仍按原官方版本报告五条 high；已保留的风险记录不删除。
可分发补丁上下文的 MIT 许可见 THIRD-PARTY-NOTICES.md，完整来源见复用清单。

来源：[Flask 公告](https://github.com/pallets/flask/security/advisories/GHSA-68rp-wp8r-4726)、
[PyJWT 公告](https://github.com/jpadilla/pyjwt/security/advisories/GHSA-8wjv-2p76-3863)、
[PyJWT 变更](https://pyjwt.readthedocs.io/en/stable/changelog.html)、
[Requests 公告](https://github.com/psf/requests/security/advisories/GHSA-9hjg-9r4m-mvj7)、
[dotenv 公告](https://github.com/theskumar/python-dotenv/security/advisories/GHSA-mf9w-mj56-hr94)、
[pip-audit](https://github.com/pypa/pip-audit)、[uv 锁定文档](https://docs.astral.sh/uv/pip/compile/)、
[braces 公告](https://github.com/advisories/GHSA-vfj7-8cjw-p6xm)、
[npm audit 配置](https://docs.npmjs.com/cli/v11/commands/npm-audit/)、
[selector-parser 公告](https://github.com/advisories/GHSA-rj75-hqrm-r3gf)。
