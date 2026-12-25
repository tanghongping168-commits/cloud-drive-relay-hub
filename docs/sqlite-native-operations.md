# SQLite 原生运行库修复与验证

2026-10-23 补充：本地 Linux 发布镜像现已实际编译并加载同一固定官方
3.54.1/source_id，通过 1145 项全量测试及九角色启动/强杀恢复/停止。
正式镜像提取所需运行库，不包含系统旧 SQLite 包；原生/OS/Python 文件
系统扫描 HIGH/CRITICAL/UNKNOWN 为 0，仍保留 26 项中低危记录。详见
`distribution-implementation-progress.md`。下文“无 Linux engine”及较早
测试数量为 10 月 22 日历史状态，目标服务器、真实平台/恢复门槛仍未签收。

2026-10-22。修复目标是 Python **实际加载**的 SQLite，而不是隐藏 WAL-reset
告警、改业务账本、换 APSW/pysqlite、在应用导入时 monkey patch 或自动搬库。
业务 schema 保持 v11，Python/Flask/sqlite3 接口及原计费、权限、三主题不变。
原站、旧解释器和生产 DB 均未操作。完整上线仍须其他验收门槛。

## 固定来源

采用官方 [SQLite 3.54.1](https://www.sqlite.org/releaselog/3_54_1.html)，
2026-10-16 发布，包含此前 WAL-reset 修复。官方
[下载数据](https://www.sqlite.org/download.html)提供 ZIP 大小/SHA3，发布页另给
sqlite3.c 的 SHA3 和完整 SQLITE_SOURCE_ID。全部固定在
`deploy/sqlite-runtime.lock.json`；不运行时查询 latest，不接受任意下载 URL。

| 制品 | 大小 | SHA3-256 |
| --- | --- | --- |
| 官方 Windows x64 DLL ZIP | 1450919 字节 | c2d09c8babb9399277055c057c97a53f1ffd7c5f11d0c1f2118ffdfa39f2daa4 |
| 官方 amalgamation ZIP | 2990966 字节 | 92281c86e2957f9b9305890f9ac04204caa7b677cc868dc326d942689df28e30 |
| 解包后的 sqlite3.c | 独立复核 | e2b869d3003b33c942b7dd7063604fbc53553e1b66609570df39b9b7b558ee81 |

源码标识为 `2026-10-16 14:45:20
555e07ef33f69a0957d24d8e555b702464a131d6f1607f4c3c1e4551e8e6ca76`。
Windows 实际解包 DLL 的 SHA-256 为
`4b59d3cded9dc1608544160f3b4b10ac974c6ac0d6ffc23064e5f4c8dbd05aea`。
SQLite 交付库/源码由上游声明为 [public domain](https://www.sqlite.org/copyright.html)，
保留来源记录，原 Python 和项目/其他第三方许可证不变。

## 显式准备工具

`scripts/prepare_sqlite_runtime.py` 只使用标准库，导入不联网、不建文件、不
读 .env/应用/数据库。必须显式命令并提供绝对新目录，父目录已存在；拒绝
相对路径、覆盖旧目录、Windows 克隆和原运行库路径重叠。失败可能留下新
输出中的诊断/部分准备文件；不递归删除或“回滚”任何已有目录，重新执行
须选择新的输出路径。它不是系统安装器、后台任务或生产自动更新器。

固定 HTTPS、CA 校验、禁止环境代理/跳转、30 秒网络超时、精确大小及 SHA3
验证；只解包预期成员为普通新文件，拒绝多余/重复成员、路径穿越、symlink、
加密/异常 ZIP 和非 x64 PE。Linux 还校验独立 sqlite3.c SHA3。
这些散列来自官方 TLS 页面，不是独立的签名/第三方供应链认证。

### Windows

```text
<原受信Python> scripts/prepare_sqlite_runtime.py windows-python --output <新的绝对目录>
<新目录>/venv/Scripts/python.exe -m pip install --require-hashes --only-binary=:all: -r requirements-build.lock -r requirements-build.txt
<新目录>/venv/Scripts/python.exe -m pip install --require-hashes --only-binary=:all: -r requirements.lock -r requirements.txt
<新目录>/venv/Scripts/python.exe scripts/run_checks.py
```

仅支持 Windows x64。以当前进程的 sys.base_prefix 为受信原解释器来源，
克隆标准运行环境及许可证，排除用户 site-packages、Scripts/Doc 和 pycache，
拒绝复制 linked/reparse 成员。不覆写原安装或正在使用的 venv；仅替换新
克隆中的 sqlite3.dll，再创建新 venv。原 DLL 前后哈希必须一致。
依赖按现有完整锁重新安装，不能用复制旧 site-packages 或浮动 pip install
冒充干净环境。实际新解释器必须用返回的完整路径，不仅在 PATH 前塞 DLL。

### Linux

```text
python scripts/prepare_sqlite_runtime.py linux-library --output <新的绝对目录>
LD_LIBRARY_PATH=<新目录>/lib python -c "from src.utils.sqlite_runtime import require_wal_reset_fix; require_wal_reset_fix()"
```

沿用 [官方 amalgamation 构建方式](https://www.sqlite.org/howtocompile.html)，
不运行上游 configure/make 脚本，不写 /usr/lib。需要已审阅的 cc/gcc 与 libc
开发包，以固定参数编译私有 `libsqlite3.so.0`，使用原 sqlite3 扩展和稳定
SONAME。启用 serialized 线程、列 metadata、FTS5、RTREE、数学/URI 功能，
保留 SQLite 默认兼容行为，未禁用外键；加固 PIC/stack protector/RELRO/NOW。
清除常见 Python/编译/动态库污染变量，仍不是独立于受信 OS/编译器的沙箱。
不同编译器/系统不承诺二进制字节一致，库散列、flags 和编译器记入 receipt。

## 真实探针

准备工具启动新的独立 Python，使用 `-I`、清理过的环境和 `:memory:`，
核对 sqlite3.sqlite_version 与 SQL sqlite_source_id() **精确等于锁**，
并验证外键开关、JSON、线程模式，保存编译选项/路径/库散列。无法加载
指定库时直接失败，不把复制文件成功当成修复证据。不访问客户数据库。

`src/utils/sqlite_runtime.py` 的通用 WAL 修复门槛仍保留：旧 3.50.4 必须拒绝，
不能因为准备了新环境就移除或降低门禁。选定镜像另外核对精确锁和 source_id。
版本门槛不是全部原生库/CVE 扫描，其他 SQLite/OS/SSL/内嵌库问题仍需审阅。

## Docker 与 CI

两个 Docker 入口增加独立 sqlite-native stage，以同一 Python base 编译，
最终镜像只复制私有库和 receipt/lock，不复制编译器、源码构建目录或旧库
替换脚本。私有 LD_LIBRARY_PATH 与 final-stage 独立进程精确探针确保实际
加载。release 仍强制受信 base digest、Python 3.11.15+、非 root/只读镜像；
旧默认 Docker 的 tag 默认值只为兼容开发，不因此成为不可变生产发布。

没有添加运行时在线更新，不在生产请求中编译。镜像构建需要受控 HTTPS
访问官方 SQLite、apt 和现有 Python 包源；国内部署可使用审阅后构建的固定
镜像，不承诺目标服务器可以直接联网构建。Debian 自带旧 libsqlite3 若仍存在，
不等于已从系统移除全部旧包；本模块证明范围是所选 Python 实际加载的新库。

CI Windows 在 RUNNER_TEMP 克隆新 Python/venv，通过 GITHUB_PATH 用新环境；
Linux 通过私有库和 GITHUB_ENV 设置后续步骤。之后按原锁安装、运行整仓和
原生门禁。receipt 保存到 output/checks/native，脚本定义不是 GitHub 已实跑
证据；上传包含下载制品 receipt、实际运行库 receipt、固定锁和准备结果，
不只记录成功字样。Node 构建/依赖未变，两份 Dockerfile 快照因明确原生构建差异重新审核，
不能盲目重算其他边界摘要。

## 本轮证据与边界

已实际准备 Windows Python 3.11.15 和 3.14.3 两个独立新环境，均真实加载
3.54.1/固定 source_id，外键/JSON/线程探针通过，旧 DLL 哈希未变。对应
目录 `%LOCALAPPDATA%/Temp/pan-sqlite354-python311/` 与 `pan-sqlite354-python314/`，
均有 native/runtime receipt；官方源码下载校验在 `pan-sqlite354-source/`。
测试/门禁/HTTP 结果以 implementation-progress 的本轮最终条目为准。

首次整仓失败是旧镜像 COPY 测试不识别 --from，不是忽略失败：改成只接受
已声明 native stage 的两项私有制品，同时保留其他本地源码/许可 glob 断言。
准备工具有 15 项离线专项，不执行真实下载或复制用户解释器；真实准备是
独立显式 CLI 行为，结果记录与测试 mock 分开。

`tests/test_sqlite_upgrade.py` 另以显式 `SQLITE_LEGACY_TEST_PYTHON` 启动
旧 3.50.4 解释器，仅在临时库生成成功领取/冻结积分，用 SQLite backup
产生一致性副本。新 3.54.1 在另一副本检查完整性/外键/账本/领取关系，
重复迁移后业务表逐行不变，可用 8/冻结 1 不变，原备份散列不变。
本地 3.11/3.14 均实际通过；没有该环境变量时只做当前版本冒烟，不能
因此声称 CI 已进行旧到新跨版本实测。

最终两套 Windows 各 1017 项 Python/274 文件解析通过，76 项 JS 和完整
npm 零告警/零豁免通过；5034 新运行库服务实际导出 10036 条合成记录，
同键重放/原同步 35 行/no-store 通过。这些不是目标容量或真实 UI 证明。

本机 docker info 仍报告没有 Linux engine，**没有 build/up 或 Linux 编译运行
证明**。目标镜像、挂载、原生/OS 扫描、生产副本与恢复/压测仍需验收。
本轮未改应用 schema/业务数据、旧解释器或原站，不申请证书、不做真实
网盘/支付，不 commit/push/部署，也没有新增定时任务。仅 Windows 隔离
运行库缺口得到实际修复，不代表全部上线门槛已通过。
