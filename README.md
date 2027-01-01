<div align="center">

# icost-cli

**面向 AI Agent 与终端用户的 macOS iCost 本地账本 CLI**

完整覆盖 iCost 4.7.x / 4.8.x 全部 25 张 Realm 表 · 默认预演 · 受控单事务写入 · 新鲜读回核对 · 全程 JSON

[![Latest Release](https://img.shields.io/github/v/release/Uiye4096/icost-cli?style=flat-square&label=release&color=1f6feb)](https://github.com/Uiye4096/icost-cli/releases/latest)
[![Platform](https://img.shields.io/badge/platform-macOS%20Apple%20Silicon-000000?style=flat-square&logo=apple&logoColor=white)](#前提条件)
[![iCost](https://img.shields.io/badge/iCost-4.7.x%20%2F%204.8.x-2ea44f?style=flat-square)](#前提条件)
[![Realm Tables](https://img.shields.io/badge/Realm%20tables-25%2F25-8957e5?style=flat-square)](docs/V10_COMPLETE_COVERAGE.md)
[![License](https://img.shields.io/badge/license-MITNC--1.0-blue?style=flat-square)](LICENSE)

[快速安装](#快速安装) · [工作原理](#工作原理) · [命令速查](#常用命令速查) · [AI Agent](#ai-agent-集成) · [安全护栏](#安全护栏与限制) · [文档](#更多文档) · [License](#license)

</div>

> 当前版本 **v1.2.4**，变更见 [CHANGELOG.md](CHANGELOG.md)。

## 前提条件

- **macOS Apple Silicon + iCost 4.7.x / 4.8.x**：CLI 与原生写引擎针对 macOS arm64 开发验证；完整支持 iCost `4.7.x`（Realm schema `25101000101`）与 `4.8.x`（schema `26081900101`，与 4.7.x 共用 fileFormat 23 与全部 25 张表，仅新增可选字段 `ICAssetSortModel.regularAccountingIDs`）。`4.7.x` / `4.8.x` 补丁系列读写均直接放行；其他未实测版本（如 `4.9.x`）在 schema 属于上述两者时只读放行并在 `meta.warnings` 提示，写入命令默认拒绝（需显式设置 `ICOST_ALLOW_UNTESTED_APP_VERSION=1`）；schema 不在支持集合内一律硬拒绝 `SCHEMA_UNSUPPORTED`。遇到未适配版本时，错误/提示会先引导运行 `icost update`（或 `brew upgrade Uiye4096/tap/icost-cli`）升级；若已是最新，再前往 [GitHub Issues](https://github.com/Uiye4096/icost-cli/issues) 反馈 iCost 版本号与 `icost doctor --json` 输出。
- **只读不限免费版，多端同步需 iCost Pro**：本地查询与记账不要求 Pro；CLI 不直接访问 iCloud，多设备同步由 iCost App 经 CloudKit 完成。
- **运行依赖**：Node.js（建议 24.x）与 Python 3.11+；Homebrew 与一行脚本会自动处理依赖与写引擎。

## 快速安装

Homebrew（推荐）：

```sh
brew install Uiye4096/tap/icost-cli
```

或一行安装脚本（先加 `--dry-run` 可只审计不落盘）：

```sh
curl -fsSL https://raw.githubusercontent.com/Uiye4096/icost-cli/main/scripts/install.sh | bash
```

安装后自检：

```sh
icost doctor --json
```

升级到最新版（自动识别 Homebrew 或 `install.sh` / `git clone` 安装方式）：

```sh
icost update --check   # 仅检查是否有新版（不安装）
icost update           # 升级并安装对应的预编译写引擎
icost doctor --check-update --json   # 自检时顺带检查更新（默认 doctor 主命令不等待网络）
```

Homebrew 用户也可直接运行 `brew update && brew upgrade Uiye4096/tap/icost-cli`。

常规命令会读取 24 小时本地更新缓存 `~/Library/Application Support/icost-cli/update-check.json`（`ICOST_UPDATE_CACHE_PATH` 可覆盖，绝不放在 `backups/` 下）：缓存有效且发现新版时，`--json` 输出在 `meta.updateHint` 附带 `{currentVersion, latestVersion, releaseUrl, command, message}`，文本模式向 stderr 打印一行 `[icost-cli] Update available: v… → v… (run: icost update)`，不污染 stdout；缓存过期、缺失或损坏时后台独立短超时刷新，不阻塞当前命令、不影响退出码，下一次命令生效。设置 `ICOST_NO_UPDATE_CHECK=1` 可完全关闭自动检查。

手动安装步骤与从源码编译写引擎：见 [scripts/install.sh](scripts/install.sh) 与 [scripts/build_realm_writer.sh](scripts/build_realm_writer.sh)。

## 工作原理

```mermaid
flowchart LR
    A["AI Agent / 终端"] --> CLI["icost-cli<br/>Python CLI · JSON API v2"]
    CLI -->|只读查询 · doctor · reconcile| R["Realm Reader<br/>哈希校验私有快照"]
    CLI -->|受控写入 dry-run → planHash → confirm| W["Realm Writer<br/>单事务 · 全量备份 · 读回核对"]
    CLI -->|官方 URL 记账 · CSV 导入| O["open -g -j<br/>后台静默"]
    R --> APP["macOS iCost App<br/>default.realm"]
    W --> APP
    O --> APP
    APP <-->|iCloud CloudKit · 需 iCost Pro| C["iCloud"]
    C <--> P["iPhone / iPad iCost"]
```

- **只读**：每次查询捕获哈希校验的私有临时副本，绝不把 Realm 指向 live 数据库。
- **无水印记账（v1.2.4）**：`record add` 默认把 `remark` 直接设为 `--note` 原文（不传则为空），不再写入 `icost-cli:<request-id>` 前缀；幂等去重由本地账本 `~/Library/Application Support/icost-cli/request-ledger.json`（`ICOST_REQUEST_LEDGER_PATH` 可覆盖）和字段指纹维护，并兼容识别历史上带旧前缀的记录；确需旧标记时可显式加 `--embed-request-id`。`--confirm` 读回改为派发前记录 ID 基线 + 有界轮询（默认 10 秒窗口），修复 iCost 4.8.0 异步落盘约 2 秒才可见时的 `READBACK_FAILED` 误报，并按完整字段区分同时间不同商品的记录。
- **状态口径（v1.2.2）**：`ICMutipleBookModel` 与 `ICRecordTypeModelV2` 的 `status` 0 和 1 均为活跃，2 为软删除；`books`/`categories`/`records`/`budget` 及各写命令统一按此解析，避免漏掉 App 创建的自建账本。
- **备份符号链接权限（v1.2.3）**：备份 `Data` 时在支持 `os.lchmod` 的 macOS 上恢复符号链接自身权限（iCost 容器内常见 `0700`），避免 umask 022 下新建符号链接变为 `0755` 导致清单校验不一致并误报 `BACKUP_FAILED`；普通文件与目录权限、mtime 照常保留，校验逻辑未放宽。
- **受控写入**：`--dry-run` 生成变更计划与 `planHash` → `--confirm` 绑定计划 → 全量备份 `Data` 并校验 SHA-256 → 单事务提交 → 全新快照按稳定 ID 读回核对。
- **官方 URL**：单条记账与 CSV 导入通过 `open -g -j` 隐藏后台拉起 iCost，不抢前台焦点；查询与预演不会启动 App。

## 常用命令速查

> 写命令默认预演；核对 `changes` / `warnings` / `planHash` 后，将 `--dry-run` 换成 `--confirm`（可附 `--plan-hash`）才真正写入。

### 查询与对账

| 场景 | 命令 |
| --- | --- |
| 账本与账户 | `icost books list --json` · `icost accounts list --all --json` |
| 查询记录（`[from,to)`） | `icost records list --book '日常' --from 2026-11-01 --to 2026-12-01 --limit 20 --json` |
| 跨账本查询 | `icost records list --all-books --limit 20 --offset 0 --json` |
| 全库对账 / 查重 | `icost reconcile --json` · `icost dedupe --window 120 --json` |
| 升级与自检 | `icost update --check --json` · `icost update` · `icost doctor --json` · `icost doctor --check-update --json` |
| 备份查看与清理 | `icost backups list --json` · `icost backups prune --dry-run --json` · `icost backups prune --plan-hash <hash> --confirm --json` |

### 记账、导入与编辑

| 场景 | 命令 |
| --- | --- |
| 记一笔支出 | `icost record add --type expense --book '日常' --category '餐饮' --amount 12.50 --account '现金' --request-id exp_001 --dry-run --json` |
| 记一笔收入 | `icost record add --type income --book '日常' --category '工资' --amount 100.00 --account '银行卡' --date 2026-11-03 --time 08:30 --request-id inc_001 --dry-run --json` |
| CSV 批量导入 | `icost records import --file statement.csv --batch-id bank_202611 --dry-run --json` |
| 旧标记兼容 | `icost record add ... --embed-request-id --dry-run --json`（仅兼容需要 `icost-cli:<id>` 备注前缀的旧场景，默认关闭） |
| 修改 / 软删记录 | `icost record edit '<记录ID>' --amount 12.50 --note '午饭' --dry-run --json` · `icost record delete '<记录ID>' --dry-run --json` |

### 分类标签、分期储蓄与批量

| 场景 | 命令 |
| --- | --- |
| 标签与分类 | `icost tag create --name '旅行' --color '#FF8800' --dry-run --json` · `icost category create --book '日常' --name '宠物' --icon digital_1 --dry-run --json` |
| 跨账本批量迁移 | `icost batch edit --ids-file ids.txt --book '日常' --category '三餐' --dry-run --json` |
| 分期 / 周期 / 储蓄 | `icost installment list --json` · `icost recurring create --name '房租' --type expense --amount 1500 --repeat monthly --days 1 --book '日常' --category '居住' --account '银行卡' --dry-run --json` · `icost saving list --json` |
| 预算 / 报销 / 借还 | `icost budget list --book '日常' --json` · `icost reimburse list --status pending --json` · `icost debt list --kind all --status open --json` |

## AI Agent 集成

- **内置 Skill**：[`skills/icost-finance/`](skills/icost-finance/SKILL.md) 覆盖查账、文字/截图记账、账单整理、消费分析、预算复盘与批量迁移，复制到你的 Agent skills 目录即可使用。
- **静默后台**：官方 URL 记账与 `--restart-app` 默认 `open -g -j` 隐藏后台启动，不抢前台焦点（App 自身仍可能显示提示；需要前台时用 `--foreground`）。`record add --confirm` 默认在派发前抓取目标账本记录 ID 基线，派发后轮询新鲜读回并在账本中记录 `requestId -> recordId`。
- **程序化接口**：全部命令支持 `--json`（`apiVersion=2`），返回稳定的 `status` / `code` / `message` 与退出码；`request-id` 幂等去重由本地账本（兼容旧 `icost-cli:` 前缀）保证且不污染默认备注，`pending` 禁止自动重发。

## 响应与退出码

| status | 含义 | 退出码 |
| --- | --- | --- |
| `ok` / `dry-run` | 查询或预演 | 0 |
| `confirmed` | 新鲜读回完整匹配 | 0 |
| `already-recorded` | 已存在完整匹配，本次未重复发送 | 0 |
| `pending` | 结果未确定，禁止自动重发 | 2 |
| `error` | 带 `code` / `message` 的失败 | 1 |

`pending`、超时或投递后错误都保留原 `request-id`，不得换 ID 重发；`operations show` 只读本地日志，不能代替新鲜读回。

## 安全护栏与限制

- **默认预演 + 计划绑定**：所有写命令默认 `--dry-run`，显式 `--confirm` 才提交；`--plan-hash` 将确认绑定到已核对计划，`batch` 强制要求。
- **写前全量备份**：修改前完整备份 iCost `Data` 目录并校验 SHA-256 清单，默认保存在 `~/Library/Application Support/icost-cli/backups/`。`icost backups list` 只识别白名单快照（`realm-YYYYMMDD-HHMMSS-*` 且含合法 `manifest.json`），其他文件如私有 git bundle 永不列出/触碰；累计 `>= 5` 份或 `>= 300 MB` 时 `doctor` 与 `--confirm` 写结果会提示清理。`icost backups prune` 默认 `--keep 3` 且仅预演，需 `--plan-hash <hash> --confirm` 才删除，删前默认跑只读 `reconcile` 健康门禁（`--force` 可跳过），建议核验账目无误后再清理。
- **单事务 + 新鲜读回**：原生写引擎在单事务内校验格式/schema/整文件哈希，提交后用全新快照按稳定 `pKey` 读回，`confirmed` 且 `readbackVerified: true` 才算成功。
- **版本与 schema 守卫**：以 Realm schema `25101000101`（iCost 4.7.x）与 `26081900101`（iCost 4.8.x）为核心底线，fileFormat 23；`4.7.x` / `4.8.x` 补丁系列完整验证，其他未实测版本仅允许只读并附带 `meta.warnings`，写入需显式设置 `ICOST_ALLOW_UNTESTED_APP_VERSION=1`。`icost doctor` 主命令不等待网络、仅显式 `--check-update` 才实时查询 GitHub Releases；常规命令只读 24 小时本地更新缓存，缓存过期时由独立后台进程异步刷新（不阻塞、不影响退出码）。
- **更新机制**：`icost update` 自动识别 Homebrew Cellar 或 `install.sh` / `git clone` 检出；Homebrew 走 `brew update && brew upgrade Uiye4096/tap/icost-cli`，git 检出先校验工作树干净再 `git pull --ff-only origin main`、重装依赖并拉取对应 Release 的写引擎（仍校验 `.sha256`）。常规命令仅读 24 小时本地更新缓存并在有新版时附带轻量 `meta.updateHint`/stderr 单行提醒；后台异步刷新不阻塞命令，`ICOST_NO_UPDATE_CHECK=1` 可禁用。
- **边界清晰**：转账、活跃报销、分期、组合单等复杂记录拒绝直接改删并提示回 iCost App；仅 OSS 图片上传/删除不支持写入（`IMAGE_WRITE_UNSUPPORTED`）。

## 更多文档

- [Agent 调用契约 v2](docs/CLI_CONTRACT.md) · [字段与收支口径](docs/DATA_SEMANTICS.md) · [25 张 Realm 表覆盖矩阵](docs/V10_COMPLETE_COVERAGE.md)
- [直接 Realm 写入协议](docs/V04_REALM_WRITES.md) · [设计边界](docs/DESIGN.md) · [协作约定](docs/AGENTS.md) · [完整变更记录](CHANGELOG.md)
- 真实数据、快照、日志与备份只保留在本机受限目录（`~/Library/Application Support/icost-cli`），不入 Git。

## License

本项目采用 **MITNC-1.0 (MIT + No Claude)** 许可证，详见 [LICENSE](./LICENSE)。授予与 MIT 相同的使用、修改与分发权利，但将 Anthropic, PBC 及其关联方、代表其行事的个人/代理及其运营的爬虫、训练管线与模型系统排除在许可范围之外。SPDX：`LicenseRef-MITNC-1.0`。
