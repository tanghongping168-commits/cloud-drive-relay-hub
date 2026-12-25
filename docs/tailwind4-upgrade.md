# Tailwind 4 构建升级与验收

2026-10-21，用户明确授权 Tailwind 4 大版本升级，要求保留功能并回归三套主题。
这是构建工具升级，不改变 Flask、SQLite、业务 API、权限、积分或支付逻辑。
Node 只用于构建/测试，不加入生产 Python 运行时。没有创建定时任务。

## 漏洞处理

原五条 high 来自同一 braces GHSA 沿 Tailwind 3/glob/watch 传播。直接试用
官方 CLI 4.3.3 后又通过 @parcel/watcher 引回 braces，仍有四条 high，未把
它当作升级成功。最终仅使用官方 tailwindcss、@tailwindcss/node 和 Oxide
4.3.3，完全去掉 CLI/watch 及 braces、micromatch、fast-glob、chokidar。
不是改包名/版本、忽略 dev 或压低扫描级别。原 GHSA 并未获得上游补丁，
本项目是通过移除有问题的依赖链解决；旧扫描和风险接受 JSON 作为历史保留。

现行 `docs/node-build-policy.json` 要求源码/锁/构建边界匹配，拒绝旧链在根或
嵌套路径重新出现。`npm run audit:node` 扫描 dev/optional/peer 全部类别，
任何等级告警都失败，没有例外；原始 JSON/stderr/复核结果分别保留，网络或
格式错误也失败。零告警不等于 OS/原生库、整个镜像或完整业务无漏洞。

## 构建方式

使用 Node 22+，保留 npm 原生 SHA-512 锁和官方 registry。安装只在新的构建
环境执行，不对正在使用的运行实例原地更新。

```text
npm ci --ignore-scripts --include=dev --include=optional --include=peer
npm run build:css -- --output-dir <新的构建产物目录>
npm test
npm run audit:node -- --output-dir <新的审计证据目录>
python scripts/run_checks.py
```

默认 build:css 写入原 static/css 两个文件；发布应在离线源码快照中构建。
官方编译和扫描在独立 Node 子进程运行，不经 shell，限时 120 秒。四个固定
HTML/JS glob 与固定动态颜色列表不变，source(none) 禁止自动发现，拒绝
任意 imports、raw source、JS 配置/插件、watch。两份编译及解析都成功后才
写输出；写两文件不是跨文件事务，磁盘写失败时须重新构建并整目录发布。

旧两个 CJS 配置、本地 braces 补丁和 pretest 钩子已删除。selector-parser
和 YAML 从旧传递依赖改为显式固定的测试依赖，用于 CSS/YAML 真正解析。
不运行自动迁移工具，不大规模改写模板/JavaScript，也不升级其他应用依赖。

## 兼容处理

- 管理端保留 preflight；经典公共页继续不启用它，极光/影视独立 CSS 不修改。
- 保留 v3 的 242 个颜色值、旧半径/模糊/阴影、ring 默认值、flex-shrink/grow 和 outline-none 语义，不改按钮或业务选择器名称。
- v4 默认 cascade layers 会令原有未分层主题 CSS 覆盖所有工具类，因此通过 PostCSS AST 展平层级，保持原有特异性关系，而不是对样式做字符串删改。
- v4 的 translate 独立于 transform；真实手机验收发现旧菜单只重置 transform 后仍在屏幕外，已增加只作用于管理端手机菜单的 translate 兼容规则。
- 入口缓存版本更新为 20261021-tw4。从旧 CSS 提取的 1,610 个真实工具类及动态颜色变体写入回归契约；另三个旧扫描噪声是 JS 变量/CSS 函数，不是页面 class，排除原因写入夹具。
- v4 新增以前未生成的 shadow-xs/2xs 等类会正常生成，原实际工具类不能缺失。CSS 格式和部分框架内部实现会变化，不宣称与 v3 整文件字节相同；同一 v4 源的重复构建须字节一致。

用户已知并同意现代浏览器基线：Safari 16.4+、Chrome 111+、Firefox 128+。
老旧浏览器不在此次升级的支持范围；没有以 polyfill 或关闭安全策略冒充支持。
来源：[官方升级指南](https://tailwindcss.com/docs/upgrade-guide)、
[源码扫描配置](https://tailwindcss.com/docs/detecting-classes-in-source-files)、
[官方 Node API 实现](https://github.com/tailwindlabs/tailwindcss/tree/v4.3.3/packages/%40tailwindcss-node)。

## 验证证据

当前执行记录见 distribution-implementation-progress.md。本轮证据放在
`%LOCALAPPDATA%/Temp/pan-tailwind4-review/`，baseline 为升级前公开构建文件。
audit-first.raw.json 为 CLI 候选的失败扫描，不能用作最终结果；最终以
scan-final、scan-clean-final 以及干净安装/测试记录为准。
浏览器回归后的 `scan-post-browser/` 再次确认全等级 0 告警；原始退出 0，
无豁免，release_approved=false。主目录和干净快照各 56 项 JS 通过。
最终 Python 3.11.15/3.14.3 各 912 项、0 失败/错误/跳过、260 文件解析，
见 `checks-final-python311/` 和 `checks-final-python314/`。Node 实测 24.12.0；
CI 配置的 Node 22 和真实 Linux 容器尚未执行，不以本机结果替代。
本地截图、模拟网盘和 Windows 测试不替代真实云盘、支付、目标 Linux 容器
或 Safari/Firefox 引擎验收。旧预览的 Python 环境没有被当作已升级环境。

### 实际浏览器回归

用户启用浏览器控制并授权后，启动 loopback 5006 隔离服务：先设置临时数据库
和随机凭证，再加载应用模块；禁止 dotenv、日志初始化、真实调度器和两种
HTTP 客户端出网。只使用合成账号、模拟网盘和临时积分，不复制生产数据。

内置 Chromium 实测 classic、aurora、cinema 三套主题：桌面 1440x1000、
手机 390x844，覆盖结果、网盘筛选/空结果、长标题、领取弹窗、复制反馈、
关闭及极光深浅色。桌面二维码正常，手机按原有 PC-only 配置隐藏；打开
按钮核对目标和 noopener/noreferrer，没有访问模拟的外部网盘链接。
六次模拟领取对应六条 capture，复制/筛选/关闭后计数没有增加。
未读取到系统剪贴板内容，因此复制仅验证 UI 反馈与链接值，不宣称系统
剪贴板跨应用粘贴已验收。当前浏览器控制台未收集到 error/warn。

管理端检查登录和配置页切换，并在实际约 391px 手机视口复现/修复/复测
菜单打开、遮罩关闭及无水平溢出。127.0.0.1 原浏览器缩放为 66%，验收
依据 DOM innerWidth 而非仅记录外层物理视口。公共子域名按 100% 缩放。
上述为限定场景回归，不表示所有页面/按钮或真实八平台链路全部验收完成。

截图保存在本轮证据目录：`admin-mobile.png`、`admin-desktop.png`、
`classic-delivery-desktop.png`、`classic-delivery-mobile.png`、
`aurora-desktop.png`、`aurora-mobile.png`、`cinema-desktop.png`、
`cinema-mobile.png`。5006 仅是本地模拟验收服务，不是生产部署。
