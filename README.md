# Cloud Drive Relay Hub · 多网盘聚合调度与自动化分发管理系统

![License: All Rights Reserved](https://img.shields.io/badge/License-All%20Rights%20Reserved%20(Non--Open--Source)-d93025.svg) ![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python) ![Flask](https://img.shields.io/badge/Flask-3.1-000000?logo=flask) ![Tailwind](https://img.shields.io/badge/TailwindCSS-4-06B6D4?logo=tailwindcss) ![Docker](https://img.shields.io/badge/Docker-Ready-2496ED?logo=docker)

## 一、项目定位与核心痛点

在多网盘资源聚合与推广分发场景中，人工转存、链接失效巡检、多账号额度调度、代理子站管理以及不同前台视觉风格维护极易演变为高成本重复劳动。

**Cloud Drive Relay Hub** 在基础框架之上进行了深度工程化重构与扩展，构建了一套涵盖「多网盘聚合搜索 → 智能号池与凭证轮换 → 失效检测与自动转存 → 多主题前台 → 代理分发与工单闭环 → REST API」的一体化管理系统。

## 二、核心功能与技术亮点

- **多网盘矩阵与统一客户端抽象**：覆盖主流网盘协议客户端，配备统一的异步转存、失效探测、目录对齐、广告清理与重试恢复服务。
- **多主题前台体系（Classic / Aurora / Cinema）**：内置三套独立前端主题，支持品牌配置、全局公告、热搜动态榜单、友链、求片工单与 Tailwind CSS 4 构建链。
- **安全凭证库与容量保护机制**：实现服务端加密凭证金库、凭证轮换脚本、账号保活调度、按店铺/云盘维度的并发限流以及密码哈希/同步搜索工作池隔离。
- **双栈自动化测试保障**：配套完整的 Python（130+ 测试用例）与 Node.js（QR、选择器解析、CSS 构建、导出报告等）双测试体系，保障核心链路回归稳定。
- **Docker 与脚本化运维**：内置 `Dockerfile`、`docker-compose.yml` 与部署运维文档，支持无头 REST API 集成。

## 三、系统架构与实现思路

```text
Web Frontends (Classic / Aurora / Cinema Themes + Tailwind 4 CSS Build)
        │
        ▼
Flask 3.1 App + REST API v1 + APScheduler
        ├── Services: Multi-cloud transfer, link checker, credential vault & rotation, capacity guard
        ├── Clients: Unified base client + per-cloud protocol adapters
        └── Storage: SQLite WAL (runtime data excluded from repo)
```

## 四、本地运行与环境配置

**环境要求**：Python `3.11+`、Node.js `22+`（用于前端样式构建与 JS 测试）。

```powershell
# 1. 创建环境并安装依赖
python -m venv venv
venv\Scripts\python.exe -m pip install -r requirements.txt
npm ci

# 2. 复制并配置环境变量（请填入独立随机密钥）
Copy-Item .env.example .env

# 3. 构建主题样式并启动服务
npm run build:css
venv\Scripts\python.exe app.py
```

**自动化测试**：`npm test`（前端脚本测试）以及 `pytest`（后端与多账号/安全回归测试）。Docker 部署详见 [`docs/deployment_guide.md`](docs/deployment_guide.md)。

## 五、效果展示

| 聚合搜索主视觉 | Classic 经典主题 | Aurora 极光主题 | Cinema 影院主题 |
| :---: | :---: | :---: | :---: |
| ![搜索主视觉](static/images/hero_search_top.webp) | ![Classic 主题预览](themes/classic/static/preview.webp) | ![Aurora 主题预览](themes/aurora/static/preview.webp) | ![Cinema 主题预览](themes/cinema/static/preview.webp) |

---

## 版权与非开源声明（All Rights Reserved）

**Copyright © 2026 tanghongping168-commits. All Rights Reserved.**

本项目整体源码仅供**公开展示与个人作品集浏览**，**不构成任何形式的开源授权**。

- 未经作者书面授权，严禁任何个人或组织以任何形式对本项目原创代码、扩展模块、架构设计、文档及衍生内容进行复制、修改、商用、集成、外包交付或二次分发。
- 详情请参阅根目录 [`LICENSE`](LICENSE) 文件。
- 项目中涉及的少量第三方基础组件/字体许可归属已于 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) 中单独列明，相关第三方部分保留其原权利声明。
- 如需商业使用、技术交流或定制授权，请通过 GitHub 主页联系作者获取书面许可。
