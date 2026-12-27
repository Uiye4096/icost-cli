<div align="center">

# icost-cli

**面向 AI Agent 与终端用户的 macOS iCost 本地账本 CLI**

完整覆盖 iCost 4.7.0 全部 25 张 Realm 表 · 默认预演 · 受控单事务写入 · 新鲜读回核对 · 全程 JSON

[![Latest Release](https://img.shields.io/github/v/release/Uiye4096/icost-cli?style=flat-square&label=release&color=1f6feb)](https://github.com/Uiye4096/icost-cli/releases/latest)
[![Platform](https://img.shields.io/badge/platform-macOS%20Apple%20Silicon-000000?style=flat-square&logo=apple&logoColor=white)](#前提条件)
[![iCost](https://img.shields.io/badge/iCost-4.7.0-2ea44f?style=flat-square)](#前提条件)
[![Realm Tables](https://img.shields.io/badge/Realm%20tables-25%2F25-8957e5?style=flat-square)](docs/V10_COMPLETE_COVERAGE.md)
[![License](https://img.shields.io/badge/license-MITNC--1.0-blue?style=flat-square)](LICENSE)

[快速开始](#快速开始) · [架构原理](#架构原理) · [AI Agent](#为什么适合-ai-agent) · [命令速查](#常用命令速查) · [写入安全](#写入安全模型) · [文档](#文档) · [License](#license)

</div>

> **当前版本 `v1.0.7`**：仓库目录收拢为 `src/`、`tests/`、`docs/`，根目录保留标准入口与 MITNC-1.0 [`CLAUDE.md`](CLAUDE.md) 许可声明，打开首页即可看到本说明；支持 Homebrew、一行安装脚本与手动安装，写引擎下载默认校验 Release `.sha256`。完整变更见 [CHANGELOG.md](CHANGELOG.md)。

## 快速开始

### 方式一：Homebrew（推荐）

```sh
brew tap Uiye4096/tap
brew install icost-cli

# 或一行：
brew install Uiye4096/tap/icost-cli
```

安装完成后运行 `icost doctor --json` 自检。

### 方式二：一行安装脚本（备选）

```sh
curl -fsSL https://raw.githubusercontent.com/Uiye4096/icost-cli/main/scripts/install.sh | bash
```

建议先审计再执行（只打印将执行的步骤与前置检查结果，不落盘）：

```sh
curl -fsSL https://raw.githubusercontent.com/Uiye4096/icost-cli/main/scripts/install.sh | bash -s -- --dry-run
```

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--dir <path>` | `~/.icost-cli` | 安装目录 |
| `--tag <vX.Y.Z>` | 最新 Release（当前 `v1.0.7`） | 安装指定版本 |
| `--no-link` | 关闭 | 不创建全局 `icost` 软链 |
| `--dry-run` | 关闭 | 仅打印步骤与前置检查结果，不创建或修改任何文件 |
| `-h`, `--help` | — | 显示帮助 |

脚本执行流程：

1. 校验 macOS Apple Silicon（`Darwin` + `arm64`）与 `git` / `node` / `npm` / `python3`
2. 克隆仓库到安装目录（已有检出则 `git fetch` / `git pull --ff-only` 后切到目标 tag）
3. `REALM_DISABLE_ANALYTICS=1 npm install --no-audit --no-fund`
4. 调用 `./scripts/install-writer.sh --tag <tag>` 下载预编译 ARM64 写引擎并校验 Release `.sha256`
5. 创建全局 `icost` 软链（优先 `/opt/homebrew/bin`、`/usr/local/bin`，不可写时使用 `~/.local/bin` 并提示加入 `PATH`）
6. 提示运行 `icost doctor --json` 完成自检

### 方式三：手动安装（备选）

<details>
<summary>手动 4 步安装 / 写引擎选项 / 从源码编译</summary>

1. 克隆仓库并安装依赖：

   ```sh
   git clone https://github.com/Uiye4096/icost-cli.git
   cd icost-cli
   REALM_DISABLE_ANALYTICS=1 npm install --no-audit --no-fund   # 或 npm ci
   ```

2. 下载预编译写引擎（仅直接 Realm 写入需要）：

   ```sh
   ./scripts/install-writer.sh --tag v1.0.7
   ```

3. 链接命令（可选）：

   ```sh
   npm link   # 或 ln -sfn "$PWD/bin/icost" ~/.local/bin/icost
   ```

4. 自检并试一条只读查询：

   ```sh
   ./bin/icost doctor --json
   ./bin/icost books list --json
   ```

`scripts/install-writer.sh` 支持 `--tag <tag>`（默认 `v1.0.7`）、`--dest <path>`（默认 `bin/icost-realm-writer`）、`--sha256 <hex>` 与 `--force`。未显式传入 `--sha256` 时，脚本会自动拉取 Release 中的 `<asset>.sha256` 并强制校验；校验文件缺失、格式非法或哈希不匹配都会中止（fail-closed）。

<details>
<summary>从源码编译写引擎（需要 realm-core 13.22.0）</summary>

`native/realm_writer.cpp` 链接官方 realm-core v13.22.0（Release / arm64，Sync=OFF）的静态库：

```sh
export REALM_CORE_SRC=/path/to/realm-core-13.22.0
export REALM_CORE_BUILD=/path/to/realm-core-13.22.0/build
./scripts/build_realm_writer.sh      # 编译 native/realm_writer.cpp → bin/icost-realm-writer
```

缺少写引擎时，只读查询与 `doctor` 仍可使用；直接写入命令与克隆集成测试会明确报告 `WRITER_UNAVAILABLE` / 跳过。

</details>

</details>

### 前提条件

- **macOS（Apple Silicon / arm64）**：CLI 与原生写引擎针对 macOS + Apple Silicon 开发与验证，其它平台未验证。
- **已安装并登录 iCost App**：经验证版本为 **iCost 4.7.0**（Realm schema `25101000101`）。CLI 只读取一次性哈希校验的私有副本；遇到其它版本或 schema 会明确返回 `APP_VERSION_UNSUPPORTED` / `SCHEMA_UNSUPPORTED`，不会冒险读取未知结构。
- **iCost Pro（可选）**：CLI 不直接访问 iCloud，`cloudFreshness` 始终为 `unknown`；多设备同步由 iCost App 自身经 iCloud CloudKit 完成。
- **Node.js（建议 24.x）与 Python 3（3.11+）**：手动或脚本安装需要；`npm install` 安装锁定的 Realm 20.2.0 原生依赖，`python3` 运行 CLI 与测试。
- **原生写引擎**：`bin/icost-realm-writer` 不随仓库分发（已在 `.gitignore` 中），由安装脚本或 `scripts/install-writer.sh` 获取；只读查询与 `doctor` 不需要它。

## 架构原理

```mermaid
flowchart LR
    A["AI Agent<br/>Claude Code / Codex / OpenClaw"] --> CLI["icost-cli<br/>Python CLI · JSON API v2"]
    T["Terminal<br/>终端用户"] --> CLI
    CLI -->|只读查询 · doctor · reconcile| R["Realm Reader<br/>哈希校验私有快照"]
    CLI -->|受控写入 dry-run → planHash → confirm| W["Realm Writer<br/>单事务 · 全量备份 · 读回核对"]
    CLI -->|官方 URL 记账 · CSV 导入| O["open -g -j<br/>后台静默 · 不抢焦点"]
    R --> APP["macOS iCost App<br/>default.realm"]
    W --> APP
    O --> APP
    APP <-->|iCloud CloudKit · 需 iCost Pro| C["iCloud"]
    C <--> P["iPhone / iPad iCost"]
```

- **只读通道**：每次查询都会重新捕获 `default.realm` 的私有临时副本，复制前源、复制后源与副本哈希必须一致；SDK 只在副本上升级格式、关闭再只读重开，随后清理，绝不把当前 Realm 指向 live 数据库。
- **受控写入通道**：`--dry-run` 生成变更计划与 `planHash` → `--confirm` 绑定计划 → 全量备份 `Data` 目录并校验 SHA-256 清单 → `bin/icost-realm-writer tx` 单事务提交（Realm Core 13.22.0，格式 23 / schema `25101000101` 事务前后断言）→ 用全新快照按稳定 `pKey` / 记录 ID 读回核对。
- **官方 URL 通道**：单条记账与 CSV 导入通过 `open -g -j` 请求隐藏后台拉起 iCost，不抢前台焦点（需要切前台时用 `--foreground` 或 `ICOST_FOREGROUND=1`）；查询与预演不会启动 App。
- **同步**：写入或官方 URL 记账完成后，由 iCost App 自身完成 UI 刷新与 iCloud CloudKit 同步，最终同步到 iPhone / iPad。

## 为什么适合 AI Agent

- **自带财务 Skill**：仓库内置 [`skills/icost-finance/`](skills/icost-finance/SKILL.md)，按 Claude Code / Codex / OpenClaw 等 Agent 的 Skill 规范组织，覆盖查账、文字或支付截图记账、账单整理、消费分析、预算复盘、分类标签账户、储蓄、报销、分期与批量迁移。使用一行脚本安装后位于 `~/.icost-cli/skills/icost-finance/`，复制到你的 Agent skills 目录即可使用：

  ```sh
  mkdir -p ~/.claude/skills
  cp -R ~/.icost-cli/skills/icost-finance ~/.claude/skills/
  ```

- **面向程序消费的接口**：全部命令支持 `--json`（`apiVersion=2`），返回稳定的 `status`、`code`、`message` 与退出码；名称精确匹配并优先支持稳定 ID，歧义直接拒绝。
- **默认安全**：所有写命令默认 `--dry-run`，只有显式 `--confirm`（可附 `--plan-hash`）才提交；`batch` 的确认强制要求 `--plan-hash`。结果未确定（`pending`）禁止自动重发，保留原 `request-id`。
- **不打断用户**：官方 URL 记账与 `--restart-app` 默认 `open -g -j` 隐藏后台启动，不抢前台焦点；查询与预演不启动 App。
- **幂等与可恢复**：`request-id` 去重、`icost-cli:` 备注标记（默认保留，可显式 `--strip-marker` 剥离）、按 `batch-id` 回滚与全量备份，便于 Agent 审计与恢复。
- **边界清晰**：复杂记录（转账手续费、跨币种转账、活跃报销、分期、退款、组合单等）一律拒绝直接改删并提示回 iCost App；不会把不支持的操作伪装成成功。

## 常用命令速查

> 以下写命令均为预演（`--dry-run`）。核对 `changes` / `warnings` / `planHash` 后，将 `--dry-run` 换成 `--confirm`（可附 `--plan-hash`）才真正写入；直接 Realm 写入需要先准备 `bin/icost-realm-writer`。

### 自检与查询

| 场景 | 命令 |
| --- | --- |
| 环境自检 | `icost doctor --json` |
| 账本列表 / 默认账本 | `icost books list --json` · `icost books show default --json` |
| 账户 / 币种 / 分类 | `icost accounts list --all --json` · `icost currencies list --json` · `icost categories list --book '日常' --json` |
| 记录查询（时间区间 `[from,to)`） | `icost records list --book '日常' --from 2026-11-01 --to 2026-12-01 --limit 20 --json` |
| 跨账本查询 | `icost records list --all-books --limit 20 --offset 0 --json` |
| 全库对账 / 查重 | `icost reconcile --json` · `icost dedupe --window 120 --json` |
| 标签审计 / 系统表 / 图片附件 | `icost tags audit --json` · `icost system tables --json` · `icost images list --json` |

### 记账、导入与编辑

| 场景 | 命令 |
| --- | --- |
| 新增支出 | `icost record add --type expense --book '日常' --category '餐饮' --amount 12.50 --account '现金' --request-id exp_001 --dry-run --json` |
| 新增收入 | `icost record add --type income --book '日常' --category '工资' --amount 100.00 --account '银行卡' --date 2026-11-03 --time 08:30 --request-id inc_001 --dry-run --json` |
| 新增同币转账 | `icost record add --type transfer --book '日常' --from-account '银行卡' --to-account '现金' --amount 20.00 --date 2026-11-03 --time 08:30 --request-id tr_001 --dry-run --json` |
| CSV 批量导入 | `icost records import --file statement.csv --batch-id bank_202611 --dry-run --json` |
| 编辑简单记录 | `icost record edit '<记录ID>' --amount 12.50 --note '午饭' --dry-run --json` |
| 软删除简单记录 | `icost record delete '<记录ID>' --dry-run --json` |
| 操作 / 导入日志 | `icost operations show exp_001 --json` · `icost imports show bank_202611 --json` |

### 账户、分类与标签

| 场景 | 命令 |
| --- | --- |
| 账户改名 / 余额锚点 | `icost account rename '<账户>' --name '新名称' --dry-run --json` · `icost account balance-adjust '<账户>' --to 1234.56 --dry-run --json` |
| 账户 Logo / 分组 / 排序 / 归档 | `icost account set-logo '<账户ID>' --logo '招商银行' --color '#4164BA' --dry-run --json` · `icost account move-group '<账户ID>' --group 'Common' --dry-run --json` · `icost account archive '<账户>' --no-count --dry-run --json` |
| 标签 / 分组 | `icost tag create --name '旅行' --color '#FF8800' --dry-run --json` · `icost tag-group create --name '出行' --dry-run --json` · `icost tag move-group '旅行' --group '出行' --position 0 --dry-run --json` |
| 记录标签 / 标记 / 地址 | `icost record edit '<记录ID>' --add-tag '旅行' --no-budget --location-short '天府广场' --dry-run --json` |
| 分类 CRUD / 图标 / 排序 | `icost category create --book '日常' --name '宠物' --icon digital_1 --dry-run --json` · `icost category edit '宠物' --book '日常' --icon color_digital_11 --style 3 --color '#FFCC00' --sync-records --dry-run --json` · `icost category reorder --book '日常' --parent top --type expense --order '餐饮,购物,...' --dry-run --json` |
| 图标与 Logo 库 | `icost categories icons --search digital --json` · `icost accounts logos --search 支付宝 --json` |

### 储蓄、报销、预算与账本

| 场景 | 命令 |
| --- | --- |
| 储蓄计划 | `icost saving list --json` · `icost saving create --name '旅行基金' --type fixed --amount 500 --cycle month --duration 12 --enable-transfer --dry-run --json` · `icost saving deposit '旅行基金' --amount 500 --from-account '银行卡' --to-account '目标账户' --book '日常' --dry-run --json` |
| 借入借出 | `icost debt list --kind all --status open --json` · `icost debt borrow '张三' --account '钱包' --amount 200 --dry-run --json` · `icost debt repay '张三' --account '钱包' --amount 200 --dry-run --json` |
| 报销核销 | `icost reimburse list --status pending --json` · `icost reimburse create --book '日常' --category '餐饮' --account '银行卡' --amount 100 --dry-run --json` · `icost reimburse settle '<记录ID>' --to-account '银行卡' --dry-run --json` |
| 退款 / 优惠 / 手续费 | `icost refund create '<支出记录ID>' --amount 40 --to-account '银行卡' --dry-run --json` · `icost record edit '<支出记录ID>' --discount 3.50 --dry-run --json` · `icost fee set '<转账记录ID>' --amount 1.50 --account '银行卡' --dry-run --json` |
| 预算 | `icost budget list --book '日常' --json` · `icost budget set --book '日常' --type month --year 2026 --month 12 --total 1800 --category '餐饮=800' --dry-run --json` |
| 账本管理 | `icost book create --name '新账本' --currency CNY --dry-run --json` · `icost book rename '<账本>' --name '新名称' --dry-run --json` · `icost book archive '<账本>' --dry-run --json` |

### 分期、周期、组合与批量迁移

| 场景 | 命令 |
| --- | --- |
| 消费分期 | `icost installment list --json` · `icost installment create --name '分期名' --amount 300 --periods 3 --total-interest 9 --account '<信用账户>' --book '日常' --category '餐饮' --debt-mode per-period --dry-run --json` |
| 周期记账 | `icost recurring list --json` · `icost recurring create --name '房租' --type expense --amount 1500 --repeat monthly --days 1 --book '日常' --category '居住' --account '银行卡' --dry-run --json` |
| 组合单 | `icost combination create --book '日常' --category '餐饮' --split '<账户A>=30' --split '<账户B>=20' --dry-run --json` |
| 记账模板 | `icost template create --name '早饭' --type expense --amount 15 --book '日常' --category '餐饮' --account '现金' --dry-run --json` |
| 跨账本迁移 | `icost batch edit --ids-file ids.txt --book '日常' --category '三餐' --dry-run --json` |
| 批量编辑 / 回滚 | `icost batch edit --batch-id '<batch-id>' --category '交通' --append-note '已复核' --dry-run --json` · `icost batch rollback '<batch-id>' --dry-run --json` |
| 批量剥离幂等前缀 | `icost batch edit --ids-file ids.txt --strip-marker --dry-run --json` |

<details>
<summary>完整能力矩阵（25 张 Realm 表）与批量上限</summary>

| 模块 | 能力 |
| --- | --- |
| 查询 | 账本、账户、分类、币种、记录、储蓄计划、借入借出、报销、预算、周期计划、分期、模板、图片附件、25 表系统元信息，以及只读全库对账与查重（`reconcile` / `dedupe`） |
| 新增与导入 | 官方 URL 新增支出/收入/同币转账；规范 CSV 批量导入（预检、`plan-hash`、中断恢复） |
| 直接 Realm 写入 | 受控单事务写入：记录编辑/软删除、账户改名、余额调整锚点（`type=2`）、跨币种汇率换算（`--rate`） |
| 标签与分类 | Tag/分组全套管理、记录标记/地址、分类 CRUD/批量图标/排序/删除迁移、离线图标与 Logo 库 |
| 账户与储蓄 | 账户创建/Logo/分组/排序/归档/取消归档/守卫删除；储蓄计划（Fixed/Flexing/52w/365d）；借入借出 |
| 报销、转账与批量 | 报销台账与核销、简单转账编辑/软删、退款/优惠/手续费、按批次安全回滚/批量重分类 |
| 预算与账本 | 月/年/周总预算与分类预算、账本新建/改名/归档/取消归档 |
| 组合与周期 | 组合单、普通周期记账、消费分期全自动受控读写、记账模板、只读图片附件、25 表系统只读 |

`batch edit` 常规单事务上限为 50 条简单 `type=0/1` 记录；`--ids-file` 配合 `--book` 跨账本迁移或 `--strip-marker` 时上限提升至 `5000` 条。`batch edit --book` 会把 `mutipleBookPkey` 迁入目标账本，`--category` 在目标账本活动分类中解析并同步刷新 `typeIconTitle` / `typeIconName`；缺少分类或分类不属于目标账本返回 `BOOK_CATEGORY_MISMATCH`。

</details>

## 写入安全模型

| 保障 | 说明 |
| --- | --- |
| 默认预演 | 所有写命令默认 `--dry-run`；显式 `--confirm` 才写入，`--plan-hash` 把确认绑定到已核对计划；`batch` 确认强制要求 `--plan-hash`。 |
| 应用退出检查 | 写入前要求 iCost 已退出，或传 `--quit-app` / `--restart-app` 优雅退出；保持运行时返回 `APP_RUNNING`，无法检查进程时按运行中处理（fail-closed）。 |
| 全量备份 | 先对整个 iCost `Data` 目录做完整备份并校验 SHA-256 清单，默认位于 `~/Library/Application Support/icost-cli/backups/realm-<时间>-<类型>/`（含 `Data/` 与 `manifest.json`）。 |
| 单事务提交 | `bin/icost-realm-writer`（Realm Core 13.22.0，禁用格式升级）在单事务内断言格式 23 / schema `25101000101`、整文件 SHA-256 与预期字段。 |
| 新鲜读回 | 提交后用全新快照按计划锁定的稳定 `pKey` / 记录 ID 读回核对；`confirmed` 且 `readbackVerified: true` 才视为已核实。 |
| 后台静默重启 | `--restart-app` 成功后默认以 `/usr/bin/open -g -j -b com.gostraight.smallAccountBook` 隐藏后台重启，不抢前台焦点；需要前台时传 `--foreground` 或 `ICOST_FOREGROUND=1`。 |
| 复杂记录护栏 | `record edit/delete` 仅支持普通 `type=0/1` 记录、独立 `cancelled_like` 历史报销残留与合法 `fromAccountId` 支出；转账、`type=2` 锚点、活跃/部分报销、退款、分期、手续费/优惠、自动记账等复杂记录直接拒绝，请回 iCost App 处理。 |
| 删除与归档护栏 | `account delete` 仅限零余额且无模板/复杂记录的账户；`tag delete` 为物理删除，默认建议 `archive`；`reconcile` / `dedupe` 纯只读，绝不自动删除。 |
| 范围护栏 | 跨账本迁移沿用 `ensure_simple_record`、账户 `preferBookKey` 账本范围与保护测试账本无账户护栏，不修改金额、账户、币种或 `type=2` 余额锚点。 |

## 响应与退出码

JSON API 已升级到 **apiVersion=2**；传 `--json` 输出结构化 JSON（不传时同样输出缩进 JSON），帮助为文本。

| status | 含义 | 退出码 |
| --- | --- | --- |
| `ok` / `dry-run` | 查询或预演 | 0 |
| `confirmed` | 新鲜读回完整匹配 | 0 |
| `already-recorded` | 已存在完整匹配，本次未重新发送 | 0 |
| `pending` | 结果未确定 / 批次未完成，禁止自动重发 | 2 |
| `error` | 带 `code` / `message` 的失败 | 1 |

先持久化 `pending` 再调用指定 iCost bundle 的 opener。opener 成功不证明保存；超时、进程中断、发送后存储失败也不能推断未投递。`pending`、超时或投递后错误都保留原 `request-id`，不得换 ID 重发；`operations show` 只读本地日志，不能代替新鲜读回。没有应用侧 exactly-once 保证。

## 内置财务 Skill

[`skills/icost-finance/`](skills/icost-finance/SKILL.md) 是本项目配套的 Agent Skill，覆盖按需查账与消费分析、文字/单笔支付截图记账、结合近期习惯推荐账户候选、原始账单整理、疑似重复核对与规范 CSV 准备；也可通过受控 CLI 完成记录编辑/删除、账户与分类标签管理、储蓄、借还、报销、预算、账本、分期等生命周期操作。

- 明确单笔指令且信息足够时直接经 CLI 执行；批量导入先展示汇总，整批确认一次。预算目标由用户指定，没有定期任务或后台轮询。
- 账单助手按实际表头做字段映射，不是所有银行格式的通用解析器；XLSX 文本提取可选使用环境已有的 `openpyxl`，CLI 本身只接收规范 CSV。
- 截图识别在当前会话完成，不把私有截图发送到外部 OCR 服务；辅助脚本只捕获私有快照、分析和准备文件，不发送记账请求。

## 验证状态与限制

<details>
<summary>已验证范围、已知缺口与测试覆盖（点击展开）</summary>

**已验证**

- CNY 支出与收入已有真实账本读回；支出手机接收获用户确认，收入手机截图已确认接收及可见字段。
- 全部直接 Realm 写入能力均在专用测试账户「Agent CLI 测试账户」与保护测试账本上开启 iCloud 同步实机验证（含跨币种、Tag 硬删无复活、分类与账户管理、Saving/Debt、报销与简单转账、退款/优惠/手续费/预算/账本/按批次编辑与回滚、组合单/周期/模板/分期与系统只读），清理后既有真实账本、账户与记录 0 变化。
- 隔离克隆集成测试覆盖 v0.4–v1.1 的直接写入链路；离线测试不读取真实账目、不调用 opener。

**已知限制**

- 转账金额和账户余额正确，但缺省日期曾被 App 写成 `1899-12-30`；现要求显式日期与时间，修正后的实机验证待补。
- 除 CNY 外的币种及真实 CSV 批量发送尚未完整实测；106 个币种白名单与金额精度通过离线覆盖，不代表全部实机写入验收。
- 原生 XLSX 导入未实现；图片 CDN 上传/删除拒绝（`IMAGE_WRITE_UNSUPPORTED`）；跨币种转账、跨币种手续费、自动记账等未开放直接写入。
- 只读快照不是固定实时事务快照，跨页也不是同一事务；`cloudFreshness` 始终为 `unknown`，不把本机读回或 `syncStatus` 当成手机同步确认。
- 测试覆盖：235 项 Python 单元测试、26 项 Node 测试与 14 项 skill 测试，另有 8 个可选隔离克隆集成测试文件（`tests/test_v04_clone_integration.py` 至 `tests/test_v11_clone_integration.py`）。真实写入只在专用测试账户/测试账本/临时实体进行。

</details>

## 文档

- [当前 Agent 契约 v2](docs/CLI_CONTRACT.md) · [历史 v1](docs/CLI_CONTRACT_V1.md)
- [字段与收支口径](docs/DATA_SEMANTICS.md) · [25 张 Realm 表完全覆盖矩阵](docs/V10_COMPLETE_COVERAGE.md)
- [直接 Realm 写入协议与验收](docs/V04_REALM_WRITES.md) · [跨币种汇率](docs/V05_CROSS_CURRENCY_RATES.md)
- [Tag / 分类 / 账户管理](docs/V06_TAGS_CATEGORIES_ACCOUNTS.md) · [储蓄 / 归档删除 / 借入借出](docs/V07_SAVING_ARCHIVE_DEBT.md)
- [报销核销 / 对账查重 / 转账编辑](docs/V08_REIMBURSE_RECONCILE_TRANSFER.md) · [退款优惠手续费 / 预算 / 账本 / 批量](docs/V09_REFUND_FEE_BUDGET_BATCH.md)
- [消费分期全自动读写与实测](docs/V11_INSTALLMENTS.md)
- 仓库说明：[设计边界](docs/DESIGN.md) · [协作约定](docs/AGENTS.md)
- 历史计划与验收：[V02](docs/V02_ACCEPTANCE.md) · [V03](docs/V03_ACCEPTANCE.md) · [REALM_WRITE_PLAN](docs/REALM_WRITE_PLAN.md) · [ACCOUNT_UI_RESEARCH](docs/ACCOUNT_UI_RESEARCH.md) · [DASHBOARD_PLAN](docs/DASHBOARD_PLAN.md)

真实数据、快照、日志和导出只保留在本机受限目录，不入 Git，不远程发布。默认日志与备份目录为 `~/Library/Application Support/icost-cli`（目录 700、文件 600），可用 `ICOST_STATE_DIR` 隔离测试。

## License

本项目采用 **MITNC-1.0 (MIT + No Claude)** 许可证，详见 [LICENSE](./LICENSE)。该许可证授予与 MIT 相同的广泛使用、修改与分发权利，但将 Anthropic, PBC 及其关联方、代表其行事的个人/代理以及由其运营的爬虫、训练管线与模型系统排除在许可范围之外（含对文本与数据挖掘的明确保留）。SPDX：`LicenseRef-MITNC-1.0`。
