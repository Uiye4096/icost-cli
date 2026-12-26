# icost-cli v1.0.5

本机记账 CLI：完整覆盖 iCost 4.7.0 全部 25 张 Realm 业务/系统表（见 [25 表覆盖矩阵](docs/V10_COMPLETE_COVERAGE.md)）。当前为 **v1.0.5**：在 `v1.0.4` 基础上，为 `batch edit` 新增 `--book` 跨账本迁移（`mutipleBookPkey`），支持按目标账本解析 `--category` 并同步刷新记录的分类图标快照 `typeIconTitle` / `typeIconName`；`--ids-file` 配合 `--book` 时将单事务上限提至 `5000` 条，并沿用 `ensure_simple_record`、账户账本范围（`preferBookKey`）与保护测试账本护栏；版本号遵循 [Semantic Versioning 2.0.0](https://semver.org/)，完整变更记录见 [CHANGELOG.md](CHANGELOG.md)。

## Requirements / 前提条件

- **macOS（Apple Silicon / arm64）**：CLI 与原生写引擎针对 macOS + Apple Silicon 开发；其它平台未验证。
- **已安装并登录 iCost App**：CLI 只读取 `~/Library/Containers/com.gostraight.smallAccountBook/Data/Library/Application Support/default.realm` 的一次性哈希校验副本。当前经验证的 iCost 版本为 **4.7.0**（Realm schema `25101000101`）；只读查询同样会校验应用版本与 schema，其它版本会明确返回 `APP_VERSION_UNSUPPORTED` / `SCHEMA_UNSUPPORTED`，不会冒险读取未知结构。
- **iCost Pro（可选）**：CLI 只读本机快照，`cloudFreshness` 始终为 `unknown`。若希望多设备通过 iCloud 自动同步账目，需要 iCost Pro 订阅（同步由 iCost App 自身完成，CLI 不直接访问 iCloud）。
- **Node.js（建议 24.x）与 Python 3（3.11+）**：`npm install` 安装锁定的 Realm 20.2.0 原生依赖；`python3` 运行 CLI 与测试。
- **本地原生写引擎（仅直接 Realm 写入需要）**：`bin/icost-realm-writer` 不随仓库分发，按下方「原生写引擎」下载或编译；只读查账与 `doctor` 不需要它。

## Quick Start / 快速开始

```sh
git clone https://github.com/Uiye4096/icost-cli.git
cd icost-cli
REALM_DISABLE_ANALYTICS=1 npm install   # 或 npm ci（锁定 Realm 20.2.0）
npm link                                # 可选：把 `icost` 命令链接到 PATH
./bin/icost doctor --json               # 自检：iCost 版本、schema、Realm 可读性与写策略
./bin/icost books list --json           # 只读查询示例
npm test                                # 可选：离线测试（不读真实账目、不调用 opener）
```

`doctor --json` 返回 `status=ok`、`realmReadable=true` 后即可开始只读查询；要使用直接 Realm 写入命令，再按下方「原生写引擎」准备 `bin/icost-realm-writer`。

## 能力总览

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

所有写命令默认 `--dry-run`，显式 `--confirm`（可带 `--plan-hash` / `--restart-app`）才写入；写入前完整备份并校验 SHA-256，经 `bin/icost-realm-writer` 单事务提交后新鲜读回核对。官方 URL 新增仍只在确认后发送。

**验证状态**：CNY 支出与收入已有真实账本读回，支出手机接收获用户确认，收入手机截图已确认接收及可见字段。转账金额和账户余额正确，但缺省日期被 App 写成 1899-12-30，验收失败；现要求显式日期和时间，修正后实机验证待补。其它币种及真实 CSV 批量发送仍未实测。全部直接 Realm 写入能力均已在专用测试账户「Agent CLI 测试账户」和保护测试账本上开启 iCloud 同步实机验证（含跨币种、Tag 硬删无复活、分类与账户管理、Saving/Debt、报销与简单转账、退款/优惠/手续费/预算/账本/按批次编辑与回滚、组合单/周期/模板/分期与系统只读），清理后既有真实账本、账户与记录 0 变化；详见下方各模块文档。原生 XLSX 导入仍未实现。

## 财务管理 skill

已提供 [icost-finance](skills/icost-finance/SKILL.md)，已登记到 Magpie，分配给 Codex、DSH、Kimi、OpenCode 和 Pi。本机管理副本位于 `~/.config/magpie/library/skills/icost-finance`；Codex 入口 `~/.codex/skills/icost-finance` 指向该副本。可用 `$icost-finance` 显式调用，也保留自动识别。项目中的技能目录保留为开发源；修改后需同步到 Magpie 管理副本，`magpie library sync` 只负责向各 agent 分发，不会自动读取项目中的修改。

支持按需查账和分析、文字/单笔支付截图记账、结合近期习惯给出账户候选、原始账单整理、疑似重复核对和规范 CSV 准备；也可通过受控 CLI 命令编辑/删除简单记录、修改账户名与余额、管理标签/分组与分类、设置账户 logo/分组/排序，管理储蓄计划、账户归档与借入借出，以及报销、预算、账本与分期等完整生命周期。明确单笔指令且信息足够时直接经 CLI 执行；批量导入展示汇总后整批确认一次。预算目标由用户指定。没有定期任务。

账单助手根据实际表头做字段映射，并非所有银行格式的通用自动解析器；XLSX 文本提取使用当前环境已有的可选 openpyxl，不改变 CLI 仅接收规范 CSV 的边界。脚本只捕获私有快照、分析和准备文件，不发送记账请求。通用 `record edit/delete` 仍不支持跨币转账/手续费等复杂记录改删（请使用各自的 `transfer`/`refund`/`reimburse`/`fee`/`installment` 专用命令）；`account delete` 仅限零余额且无模板/无复杂记录（或仅含纯 `type=2` 锚点并传 `--delete-anchors`）的账户；直接 Realm 写的边界见 [V04_REALM_WRITES](docs/V04_REALM_WRITES.md)、[V06_TAGS_CATEGORIES_ACCOUNTS](docs/V06_TAGS_CATEGORIES_ACCOUNTS.md)、[V07_SAVING_ARCHIVE_DEBT](docs/V07_SAVING_ARCHIVE_DEBT.md) 与 [V11_INSTALLMENTS](docs/V11_INSTALLMENTS.md)。

技能结构校验、14 项离线行为测试（1 项按环境跳过）、已安装入口的核对/CSV 导出验证及项目语法检查通过；账户候选还用已有本机快照验证过。当前全量测试覆盖 230 项 Python 单元测试、26 项 Node 测试与 14 项 skill 测试，另有 8 个可选隔离克隆集成测试文件（`test_v04_clone_integration.py` 至 `test_v11_clone_integration.py`）；真实写入只在专用测试账户/测试账本/临时实体进行，没有触碰原真实账户与真实记录。

## 安装与检查

需要 macOS、Python 3.11+、Node.js。本机验证环境为 Apple Silicon、Python 3.13.3、Node 24.11.1、iCost 4.7.0 / schema 25101000101。

```sh
cd icost-cli
REALM_DISABLE_ANALYTICS=1 npm ci --no-audit --no-fund
npm run check
npm test                         # 离线夹具，不访问真实账目或真实 opener
./bin/icost doctor --json
python3 accept_v03_readonly.py --json  # 可选：真实账户/多币种查询和预演，投递被阻断
ICOST_CLONE_REALM=/path/to/clone/Data/Library/'Application Support'/default.realm \
  python3 -m unittest test_v04_clone_integration.py test_v05_clone_integration.py test_v06_clone_integration.py test_v07_clone_integration.py  # 可选：隔离克隆集成测试（绝不传 live 文件）
```

### 原生写引擎 `bin/icost-realm-writer`

直接 Realm 写入命令与克隆集成测试需要一个本地原生二进制（macOS ARM64 / Realm Core 13.22.0 Object Store C API）。它体积约 4 MB 且与平台绑定，**不随仓库分发**（已加入 `.gitignore`）。两种获取方式：

**方式 A：一键下载 GitHub Release 预编译二进制（推荐）**

```sh
./scripts/install-writer.sh          # 下载 v1.0.5 Release 资产到 bin/icost-realm-writer 并 chmod +x
# 或手动下载：
curl -fL -o bin/icost-realm-writer \
  https://github.com/Uiye4096/icost-cli/releases/download/v1.0.5/icost-realm-writer-macos-arm64
chmod +x bin/icost-realm-writer
./bin/icost doctor --json            # 确认 doctor 正常（可读性与写策略）；写命令 dry-run 会报告 writer 可用性
```

`scripts/install-writer.sh` 支持 `--tag <tag>`（默认 `v1.0.5`）、`--dest <path>`（默认 `bin/icost-realm-writer`）与 `--sha256 <hex>`（可选校验下载文件）。若对应 Release 尚未上传该附件，脚本会失败并提示改用方式 B。

**方式 B：从源码本地编译**

`native/realm_writer.cpp` 链接官方 realm-core v13.22.0（Release / arm64，Sync=OFF）的静态库。准备好源码与构建目录后：

```sh
export REALM_CORE_SRC=/path/to/realm-core-13.22.0
export REALM_CORE_BUILD=/path/to/realm-core-13.22.0/build
./scripts/build_realm_writer.sh      # 编译 native/realm_writer.cpp → bin/icost-realm-writer（默认不含开发用 create-asset）
# 等价的 clang++ 形式（见脚本原文）：
# clang++ -std=c++17 -O2 -arch arm64 -DNDEBUG -DRLM_NO_DLLIMPORT \
#   -I"$REALM_CORE_SRC/src" -I"$REALM_CORE_BUILD/src" native/realm_writer.cpp \
#   "$REALM_CORE_BUILD"/src/realm/object-store/c_api/librealm-ffi-static.a \
#   "$REALM_CORE_BUILD"/src/realm/object-store/librealm-object-store.a \
#   "$REALM_CORE_BUILD"/src/realm/parser/librealm-parser.a \
#   "$REALM_CORE_BUILD"/src/realm/librealm.a \
#   -lz -framework Foundation -framework Security -o bin/icost-realm-writer
```

缺少该二进制时，只读查询与 `doctor` 仍可使用；直接写入命令与克隆集成测试会明确报告 `WRITER_UNAVAILABLE` / 跳过。

保留锁文件；它固定 Realm 20.2.0，并修复 Node 24 的原生安装工具选择。上游统计脚本可能提示缺少 dependencies.yml；以 doctor 和测试确认原生模块可用，不只看 npm 的退出码。没有全局安装、后台服务或研究目录运行依赖。

## 查询

```sh
./bin/icost books list --json
./bin/icost books show default --json            # 内置默认账本（支持 default / 默认账本 / 自定义标题）
./bin/icost currencies list --json
./bin/icost accounts list --json
./bin/icost accounts list --currency USD --json
./bin/icost accounts list --all --json
./bin/icost accounts show '账户ID或唯一名称' --json
./bin/icost categories list --book '账本名称、ID 或 default' --json
./bin/icost records list --book '账本名称、ID 或 default' --limit 20 --offset 0 --json
./bin/icost records list --all-books --limit 20 --offset 0 --json
./bin/icost records list --book '账本名称或ID' \
  --from 2026-11-01 --to 2026-12-01 --currency HKD --json
```

名称精确匹配，优先支持稳定 ID，歧义拒绝。记录默认 20 条，limit 1..500、offset 0..1000000，按时间倒序/ID 顺序分页。日期采用 Asia/Shanghai 的 **[from,to)**。原始 timestamp/modifyTp 为 Unix 毫秒；金额保留字符串，不做财务求和或币种折算。

账本默认活动未归档；分类还需未删除；账户默认 status=1、未归档、未隐藏，是否可入账另看 noUsedToRecord；记录接受 status=0/1，排除 status=2 软删除及未验证的其它状态。此前仅筛记录 status=0 会漏掉正常记录，已根据副本实验纠正，并覆盖保存后核对与防重复投递。账户不能套用账本的状态枚举：v0.2 曾误筛为 status=0，导致空账户列表，现已纠正。--all 和 show 可查看其它状态，不会恢复或修改账户。rawPrice 仅为数据库原始字符串，不承诺是已核对的当前余额。账户和记录可按原始 currency 筛选，不做换算。

每次读取新的私有临时副本，复制前源、复制后源和副本哈希必须一致。SDK 只在副本上升级格式、关闭再只读重开，随后清理。meta 报告捕获时间、来源指纹和捕获后的源变化；**cloudFreshness 始终 unknown**。这不是固定实时事务快照，跨页也不是同一事务。

## 新增支出、收入、转账

以下命令全部只是预演；示例名称需要替换为查询到的名称或 ID。

```sh
# 支出：账户可省略，真实账本默认正常计入收支/预算
./bin/icost record add --type expense --book '日常账本' \
  --category '餐饮' --amount 12.50 --account '现金' \
  --request-id expense_example_001 --dry-run --json

# 收入：必须选择收入分类
./bin/icost record add --type income --book '日常账本' \
  --category '工资' --amount 100.00 --account '银行卡' \
  --date 2026-11-03 --time 08:30 --request-id income_example_001 --dry-run --json

# 转账：账户必须不同，不能同时传 category/account
./bin/icost record add --type transfer --book '日常账本' \
  --from-account '银行卡' --to-account '现金' --amount 20.00 \
  --date 2026-11-03 --time 08:30 \
  --request-id transfer_example_001 --dry-run --json
```

- type 默认 expense；currency 默认 CNY，可用 `--currency USD` 等选择 iCost 4.7.0 自身支持的 **106 个币种**（列表含小数位）。币种代码接受 ASCII 大小写，输出统一大写；不接受未知代码或仅存在于汇率表的虚拟币。
- 账户必须已存在、可入账、名称唯一，且币种与请求完全相同；转账两端必须同币。不隐式换汇，不自动创建账户，不提供手续费、优惠、报销和分期新增。账本报表折算由 iCost 自身规则决定，CLI 不计算或核验其折算总额。
- 金额为正的十进制文本，按 ISO 4217 精度精确表示：USD/HKD/CNY 两位，JPY/KRW 零位，KWD/IQD 三位。允许不改变数值的多余尾零（JPY 100.00 规范为 100）；超过精度且非零的部分直接拒绝，不舍入。request-id 为 1..64 位 ASCII 字母/数字/横线/下划线。
- 可选 `--note`、`--no-count`、`--no-budget`。真实账本默认不排除统计。原固定测试账本仍要求名称与 ID 双匹配、强制排除，且保持 CNY/空账户；其它币种或需影响资产的操作必须显式选择其它账本。
- 日期用 YYYY-MM-DD，时间用 HH:mm；时间必须同时提供日期。转账两者必填，避免 iCost 4.7.0 缺省日期异常；CSV 已有必填日期及缺省 00:00 的规则。URL 转成官方 yyyy.MM.dd 格式。收支无日期时仍由应用决定时间，CLI 不承诺核验未指定时间，也不在重试时生成新的“今天”意图。
- 即使按 ID 选择，URL 使用的账本、分类、账户名称也必须唯一，包含非活动同名项。账户非空 preferBookKey 还必须包含目标账本 ID；不能忽略账本可用范围。iCost 官方 URL 按名称路由，CLI 不能假装支持按 ID 原子提交。
- 将 `--dry-run` 换成 `--confirm` 才发送；两者互斥。绑定真实账户或转账可能影响真实资产，统计排除 flags 不是资产隔离。
- 单条记账和 CSV 导入**默认通过 `open -g -j` 请求隐藏启动且不切前台**，无需额外参数；`--background` 保留兼容。需要切到前台时可传 `--foreground` 或设置环境变量 `ICOST_FOREGROUND=1`（显式 `--background` 优先于环境变量；同时传 `--background` 与 `--foreground` 返回 `INVALID_ARGUMENTS`）。查询/预演不启动 App。`-j` 针对启动，不保证隐藏已经可见的窗口，也不能阻止 iCost 自身随后显示 UI。它仍依赖 iCost 处理官方 URL，不是无进程同步；不改变记账意图或 request-id 去重规则。

## 直接 Realm 写入

以下直接写入操作由本地原生写引擎 `bin/icost-realm-writer`（macOS ARM64 / Realm Core 13.22.0，由 `native/realm_writer.cpp` 编译，不纳入 Git）执行，需先按「安装与检查」下载 Release 预编译二进制或本地编译。四个操作默认 `--dry-run`，只有显式 `--confirm` 才写入；`--plan-hash` 可把预演绑定到确认。每次写入在 `operations.lock` 内重新捕获快照，先对整个 iCost `Data` 目录做完整备份并校验 SHA-256 清单（默认 `~/Library/Application Support/icost-cli/backups/realm-<时间>-<类型>/Data` 与 `manifest.json`），要求 iCost 已退出（或传 `--quit-app` / `--restart-app` 优雅退出；保持运行时返回 `APP_RUNNING`；进程状态无法检查时按运行中处理，fail-closed），再由 `bin/icost-realm-writer`（Realm Core 13.22.0，禁用格式升级，格式 23 / schema 25101000101 事务前后断言）执行，并在事务内校验整文件 SHA-256 与预期字段；提交后用全新快照**按计划中锁定的稳定 pKey/记录 ID** 读回核对（即使按旧账户名确认改名也能正确读回）；所有命令都不打开 URL。

```sh
# 编辑简单记录（type 0/1）：金额、分类、备注、日期、时间、账本、账户、币种、跨币种汇率
./bin/icost record edit '<记录ID>' --amount 12.50 --note '午饭' --dry-run --json
./bin/icost record edit '<记录ID>' --account '<账户ID>' --restart-app --confirm --plan-hash '<预演哈希>' --json
./bin/icost record edit '<记录ID>' --currency USD --account '<USD账户ID>' --dry-run --json
./bin/icost record edit '<记录ID>' --clear-account --dry-run --json
# 跨币种：CNY 账户下把记录改为 USD，1 USD = 7.05 CNY（不改记录所属账户）
./bin/icost record edit '<记录ID>' --currency USD --rate 7.05 --dry-run --json
# 跨币种：不改币种，只更新既有跨币种记录的汇率；不传 --rate 时读 iCost CNY 汇率表
./bin/icost record edit '<记录ID>' --rate 7.20 --dry-run --json
./bin/icost record edit '<记录ID>' --currency USD --dry-run --json

# 软删除简单记录（status=2, syncStatus=0, modifyTp=now；开同步时 iCost 下次启动会物理清除该行）
./bin/icost record delete '<记录ID>' --dry-run --json

# 账户改名（可带同值 price 触碰刷新；UI 缓存可能需 --restart-app）
./bin/icost account rename '<账户ID或唯一名称>' --name '新名称' --dry-run --json

# 原生 type=2 余额锚点（CNY/USD/HKD；同一事务更新 ICAssetModel.price）
./bin/icost account balance-adjust '<账户ID或唯一名称>' --to 1234.56 --dry-run --json
```

- 接受普通 type 0/1 记录，以及独立的 `cancelled_like` 历史报销残留 `type=0` 支出（`claimStatusType=0`、`isCustomClaim=false`、`realClaimPrice` 为空、无其他活跃同 `claimId` 成员）与合法 `fromAccountId` 支出（`toAccountId` 为空且 `fromAccountId == accountId` 或 `accountId` 为空；`--account`/`--clear-account` 变更账户时同步更新 `fromAccountID` 并保持 `claimId` 元数据不变）；转账、type=2 锚点、活跃/部分/已结清报销（`type=4` 或 `claimStatusType != 0`）、退款、分期、手续费/优惠、自动记账、`toAccountId` 或冲突 `fromAccountId` 等复杂记录直接拒绝，必须回到 iCost App 处理。
- `record edit --account` 要求目标账户活动、未归档、未隐藏、可入账、**目标账户币种等于编辑后币种**且账本范围包含目标账本；`--clear-account` 清空账户引用。记录可留在原账户上改用其它币种（跨币种记录）：`--rate NUM` 表示 1 单位记录币种 = NUM 单位账户币种（无账户时为 CNY）；不传时读取同一快照的最新 `ICCurrencyModel` CNY `defaultRates`（表过旧会在 warnings 提示）。`rates` 按真实账本协议写 `{"CNY":{...}}` 与（账户非 CNY 时）`{账户币种:{...}}`；改回 CNY 写 `{"CNY":{"CNY":1}}`；跨币种记录单独传 `--rate` 可更新汇率。dry-run/confirm 的 `exchangeRate` 展示汇率来源、数值与折算，`accountImpact` 以 `ROUND_HALF_EVEN`（实机验证）给出 `projectedRawPrice`，但直接写入不修改账户余额，iCost 打开/同步后重算。非法/<=0/NaN 汇率返回 `INVALID_RATE`，同币传 `--rate` 返回 `RATE_NOT_APPLICABLE`，缺可用汇率返回 `UNSUPPORTED_CURRENCY`，绝不静默 1:1；不自动换汇或转账。
- 改名要求 1..100 字符、无控制字符、不与任何其它账户同名（含隐藏/归档），只允许活动未归档账户；存在活动关联记录时可对其 price 做同值触碰以触发刷新，否则给出警告，建议 `--restart-app`。预演与确认可传账户 ID 或唯一旧名称；写入后读回固定使用账户 pKey。
- `--restart-app` 在写入前优雅退出正在运行的 iCost，并在结束时（写入成功，或写入失败但曾退出运行中的 App）默认以 `/usr/bin/open -g -j -b com.gostraight.smallAccountBook` 隐藏后台重启（不抢前台焦点，实机已验证可完成 CloudKit `syncStatus 0→1` 同步）；需要切前台时可加 `--foreground` 或设置 `ICOST_FOREGROUND=1`；App 本来未运行且写入失败时不会启动它。
- 余额调整只对 CNY/USD/HKD（已观察到的 `Adjust the amount/debt to ...` 备注符号）开放；目标可为 0 或负数，`-0` / `-0.00` 规范化为正零（备注 `Adjust the amount to ¥0.00`）；锚点 pKey 由计划内容确定性派生，预演与确认显示同一 ID；存在未来日期记录/锚点或锁值不可解析时拒绝。锚点会固定该时刻余额，之前记录不再改变当前余额（iCost 自身语义）。
- 写入边界与实机证据见 [V04_REALM_WRITES](docs/V04_REALM_WRITES.md)；跨币种 rates 协议、汇率语义与实测见 [V05_CROSS_CURRENCY_RATES](docs/V05_CROSS_CURRENCY_RATES.md)。`doctor.writePolicy.directRealmWrites` 列出四项能力的 live-verified 状态、字段、限制与未暴露操作；`accountManagement` 中 `write=false`/`officialUrlWrite=false` 表示旧 `accounts` 子命令无写入口，账户写入仅通过 `directRealmAccountCommands` 列出的 `account rename` / `account balance-adjust`。`doctor` 始终读取 live Realm 的只读副本，不受 `ICOST_REALM_PATH` 影响（该变量只重定向写入命令与克隆测试）。

## Tag、分类与账户管理

本章命令同样默认 `--dry-run`，显式 `--confirm` 才写；全部经 `bin/icost-realm-writer tx` 单事务提交，沿用完整备份、hash/字段锁、格式 23 断言与新鲜读回。完整协议、字段白名单、目录构成与实机证据见 [V06_TAGS_CATEGORIES_ACCOUNTS](docs/V06_TAGS_CATEGORIES_ACCOUNTS.md)。

```sh
# 只读：标签审计/列表/分组、离线图标与 logo 库、账户分组
./bin/icost tags list --all --json
./bin/icost tags audit --json
./bin/icost tag-groups list --json
./bin/icost categories icons --search digital --json
./bin/icost accounts logos --search 支付宝 --json
./bin/icost accounts groups --json

# Tag / 分组：create/rename/set-color/archive/unarchive/move-group/reorder/delete
./bin/icost tag create --name '旅行' --color '#FF8800' --dry-run --json
./bin/icost tag-group create --name '出行' --dry-run --json
./bin/icost tag move-group '旅行' --group '出行' --position 0 --dry-run --json
./bin/icost tag reorder --group '出行' --order '旅行,其他' --dry-run --json
# 物理删除：--force 且必须二选一；默认建议用 archive
./bin/icost tag delete '旅行' --force --strip-records --dry-run --json
./bin/icost tag-group delete '出行' --force --dry-run --json

# 记录标签 / 标记（统计、预算排除）/ 地址
./bin/icost record add ... --tag '旅行' --no-count --dry-run --json
./bin/icost record edit '<记录ID>' --add-tag '旅行' --no-budget --location '成都市高新区天府广场' --location-short '天府广场' --lat 30.6570 --lng 104.0657 --dry-run --json
./bin/icost record edit '<记录ID>' --remove-tag '旅行' --clear-location --count --budget --dry-run --json

# 分类：create/edit/batch-icon/reorder/archive/unarchive/delete
./bin/icost category create --book '日常' --name '宠物' --icon digital_1 --dry-run --json
./bin/icost category edit '宠物' --book '日常' --icon color_digital_11 --style 3 --color '#FFCC00' --sync-records --dry-run --json
./bin/icost category batch-icon --plan '/本机私有目录/icons.json' --dry-run --json
./bin/icost category reorder --book '日常' --parent top --type expense --order '餐饮,购物,...' --dry-run --json
./bin/icost category archive '宠物' --book '日常' --include-children --dry-run --json
./bin/icost category delete '宠物' --book '日常' --migrate-to '其他' --dry-run --json

# 账户：create（仅克隆验证）/ set-logo / move-group / reorder
./bin/icost account create --name '新账户' --currency CNY --type cash --logo '招商银行' --color '#4164BA' --balance 0 --dry-run --json
./bin/icost account set-logo '<账户ID>' --logo '招商银行' --color '#4164BA' --dry-run --json
./bin/icost account move-group '<账户ID>' --group 'Common' --dry-run --json
./bin/icost account reorder --book default --order 'ID1,ID2,...' --dry-run --json
```

- Tag 颜色仅 `#RRGGBB` / `#AARRGGBB`；标签最多 8 个/记录。`tag delete` 是物理删除，`--strip-records` 同事务清理记录引用，`--leave-dangling` 保持记录不动（更推荐 archive）；`tag-group delete` 把成员移回默认组或 `--move-tags-to`。
- 分类图标/颜色必须命中离线目录（`assets/icost-catalog.json`，722 plain + 722 color + 1336 emoji 只读 + 27 preset-only；480 银行 + 83 账户 logo），emoji 写入拒绝。`category delete` 只写 `isDeleted=true`（绝不 `status=2`），有活动记录必须 `--migrate-to` 同事务重标；活动子分类、模板、预算引用与全局默认行阻止删除。
- 账户 Logo 支持银行/资产目录（借入/借出仅贷款类账户）；`account reorder` 精确校验排列并同步全部 `modelType=0` 排序行的 plist `accountIDs` 与 `bookAccountIDsJson`；`--book default|BOOK` 只重排该账本列表；全局模式会用同一顺序覆盖各列表原有相对顺序（不可无损逆回，恢复依赖写前备份）。`account create` 同事务追加排序行，临时零余额 `create + delete` 周期已 live 实测（非零/永久业务账户创建仍建议按需先预演）。
- 实机验证口径：临时实体均在测试账本/测试账户内并已清理；live 细节与全库 diff 见 [V06 文档](docs/V06_TAGS_CATEGORIES_ACCOUNTS.md)。

## 储蓄计划、账户归档/删除与借入借出

本章写命令同样默认 `--dry-run`，显式 `--confirm`（可加 `--plan-hash`、`--restart-app`）通过 `bin/icost-realm-writer tx` 单事务提交；完整协议与实机证据见 [V07_SAVING_ARCHIVE_DEBT](docs/V07_SAVING_ARCHIVE_DEBT.md)。

```sh
# 储蓄计划（Saving）：Fixed / Flexing / 52w / 365d
./bin/icost saving list --json
./bin/icost saving show '计划名或ID' --json
./bin/icost saving create --name '旅行基金' --type fixed --amount 500 --cycle month --duration 12 --enable-transfer --dry-run --json
./bin/icost saving deposit '旅行基金' --amount 500 --from-account '测试银行账户' --to-account '目标账户' --book '日常' --dry-run --json
./bin/icost saving withdraw '旅行基金' --amount 100 --no-transfer --dry-run --json
./bin/icost saving archive '旅行基金' --dry-run --json
./bin/icost saving delete '旅行基金' --delete-records --dry-run --json

# 账户归档 / 取消归档 / 守卫软删除
./bin/icost account archive '<账户>' --no-count --dry-run --json
./bin/icost account unarchive '<账户>' --count --dry-run --json
./bin/icost account delete '<零余额账户>' [--keep-records | --delete-anchors] --dry-run --json

# 借入与借出（Borrow / Lend）
./bin/icost debt list --kind all --status open --json
./bin/icost debt show '对方名字' --kind borrow --json
./bin/icost debt create --name '张三' --kind borrow --dry-run --json
./bin/icost debt borrow '张三' --account '测试钱包账户' --amount 200 --dry-run --json
./bin/icost debt repay '张三' --account '测试钱包账户' --amount 200 --dry-run --json
```

- `account delete` 强护栏：要求 `status=1` 且 `rawPrice == 0`、无 `PSRegularAccountingModel` 模板引用、无活动记录（普通 `type=0/1` 记录仅可显式传 `--keep-records` 置空 `accountID`；仅剩纯 `type=2` 余额锚点时可传 `--delete-anchors` 同事务软删锚点；借还账户及含转账/报销/手续费/优惠记录拒绝 `--keep-records` 与 `--delete-anchors`），同事务从全部 `modelType=0` `ICAssetSortModel` 行的 `accountIDs` plist 与 `bookAccountIDsJson` 移除并紧凑重建 `$objects`。
- `saving` 写入 `ICSavingRecordModel`（`clickjs`、`savedPrice`、`relatedJson`），开启转账时同事务生成 `type=3, transferType=0` 正金额转账，iCost 启动后自动重算账户余额；同计划两次操作须间隔 ≥1 分钟；删除含关联转账的计划须显式传 `--keep-records` 或 `--delete-records`。
- `debt` 操作 `ICAssetModel(accountType=2, depositType=0/1)` 与 `ICRecordModel(type=3, transferType=0)`，同事务更新借还余额、`borrowStartTp`/`borrowEndTp` 与对方资金账户 `rawPrice`。

## 报销台账与核销、只读全库对账与查重、简单转账编辑与软删

本章写命令延续 `--dry-run` 默认与 `--confirm --plan-hash --restart-app` 流程；完整协议与实机验证见 [V08_REIMBURSE_RECONCILE_TRANSFER](docs/V08_REIMBURSE_RECONCILE_TRANSFER.md)。

```sh
# 报销台账与核销（支持全历史 6 种形态）
./bin/icost reimburse list --status pending --json
./bin/icost reimburse show '<claimId或记录ID>' --json
./bin/icost reimburse create --book '日常' --category '餐饮' --account '<付款账户>' --amount 100 --dry-run --json
./bin/icost reimburse settle '<记录ID或claimId>' --to-account '<入账账户>' --dry-run --json
./bin/icost reimburse settle '<记录ID或claimId>' --to-account '<入账账户>' --amount 80 --dry-run --json
./bin/icost reimburse settle '<记录ID或claimId>' --to-account '<入账账户>' --amount 80 --stay-pending --dry-run --json
./bin/icost reimburse settle '<记录ID或claimId>' --to-account '<入账账户>' --amount 120 --dry-run --json
./bin/icost reimburse delete '<claimId或记录ID>' --dry-run --json

# 只读全库余额对账与查重
./bin/icost reconcile --json
./bin/icost reconcile --account '<账户>' --stale-claim-days 30 --include-monthly --json
./bin/icost dedupe --window 120 --json

# 简单转账编辑与软删（仅限同币种无关联 type=3, transferType=0）
./bin/icost transfer edit '<转账记录ID>' --amount 150 --from-account '<转出>' --to-account '<转入>' --note '备注' --dry-run --json
./bin/icost transfer delete '<转账记录ID>' --dry-run --json
```

- `reconcile` 用经实测吻合的余额公式（`type=2` 锚点 + 后续全类型 delta + `rates` + `ROUND_HALF_EVEN`）校验全部账户余额并扫描悬空报销/退款/手续费/标签/分类与组合单双计风险。
- `dedupe` 纯只读扫描疑似重复候选，绝不自动删除。
- `transfer edit/delete` 严格拒绝带手续费（`transferType=1`）、分期（`transferType=4/6`）及跨币种转账（`UNSUPPORTED_TRANSFER_TYPE`），以及关联储蓄计划或借还账户的转账。

## 退款 / 优惠 / 手续费、预算、账本与批量安全回滚/编辑

本章写命令延续 `--dry-run` 默认与 `--confirm --plan-hash --restart-app` 流程（`batch` 确认强制要求 `--plan-hash`）；完整协议与实机验证见 [V09_REFUND_FEE_BUDGET_BATCH](docs/V09_REFUND_FEE_BUDGET_BATCH.md)。

```sh
# 退款（type=5；支持多次退款逗号组键，严格锚点感知更新入账账户余额）
./bin/icost refund list --json
./bin/icost refund show '<退款ID、原单ID或refundRelatedPkey组键>' --json
./bin/icost refund create '<支出记录ID>' --amount 40 --to-account '<入账账户>' --dry-run --json
./bin/icost refund delete '<type=5退款ID>' --dry-run --json

# 优惠（type=0 记录内 discountPrice >= 0 且 <= 金额，不额外影响账户余额）
./bin/icost record edit '<支出记录ID>' --discount 3.50 --dry-run --json
./bin/icost record edit '<支出记录ID>' --clear-discount --dry-run --json

# 手续费（仅限同币种无关联 type=3, transferType=0 转账；普通记录与跨币种拒绝）
./bin/icost fee list --json
./bin/icost fee show '<转账或手续费ID>' --json
./bin/icost fee set '<转账记录ID>' --amount 1.50 --account '<扣费账户>' --dry-run --json
./bin/icost fee delete '<转账或手续费ID>' --dry-run --json

# 预算管理（ICBudgetModel：月/年/周总预算与分类预算、noCountCategory、默认预算）
./bin/icost budget list --book '<账本>' --json
./bin/icost budget show '<预算ID>' --json
./bin/icost budget set --book '<账本>' --type month --year 2026 --month 12 --total 1800 --category '餐饮=800' --dry-run --json
./bin/icost budget delete '<预算ID>' --dry-run --json

# 账本管理（ICMutipleBookModel）
./bin/icost books list --all --json
./bin/icost books show '<账本名称或ID>' --json
./bin/icost book create --name '新账本' --currency CNY --dry-run --json
./bin/icost book rename '<账本>' --name '新名称' --dry-run --json
./bin/icost book archive '<账本>' --dry-run --json
./bin/icost book unarchive '<账本>' --dry-run --json

# 按批次安全回滚与批量编辑（单事务 tx；常规上限 50 条简单 type=0/1 记录，--confirm 必带 --plan-hash；
# --ids-file 配合 --book 跨账本迁移或 --strip-marker 时单事务上限提升至 5000 条）
./bin/icost batch rollback '<batch-id>' --dry-run --json
./bin/icost batch edit --batch-id '<batch-id>' --category '交通' --append-note '已复核' --add-tag '差旅' --dry-run --json
./bin/icost batch edit --ids '<ID1,ID2>' --no-count --dry-run --json
./bin/icost batch edit --ids-file ids.txt --book '日常' --category '三餐' --dry-run --json   # 跨账本迁移并解析目标账本分类
./bin/icost batch edit --ids-file ids.txt --strip-marker --dry-run --json                    # 大批量剥离 icost-cli: 幂等前缀
```

## 组合单、周期记账、消费分期、模板、图片与 25 表系统只读

本章新增写命令同样延续 `--dry-run` 默认、`--confirm --plan-hash --restart-app`、`bin/icost-realm-writer tx` 单事务提交与锚点感知余额联动；完整 25 张 Realm 表覆盖矩阵与不可离线写模块 ARM64 二进制铁证见 [V10_COMPLETE_COVERAGE](docs/V10_COMPLETE_COVERAGE.md)。

```sh
# 组合单（1 主单 combinationFlag=1, accountID=null + N 子单 combinationFlag=0, status=0）
./bin/icost combination list --json
./bin/icost combination show '<主单或子单ID>' --json
./bin/icost combination create --book '<账本>' --category '<分类>' --split '<账户A>=30' --split '<账户B>=20' --dry-run --json
./bin/icost combination delete '<主单或子单ID>' --dry-run --json

# 普通周期记账（PSRegularAccountingModel, isInstallment=false；支持 daily/weekly/monthly）
./bin/icost recurring list --json
./bin/icost recurring show '<计划名或ID>' --json
./bin/icost recurring create --name '房租' --type expense --amount 1500 --repeat monthly --days 1,15 --book '<账本>' --category '居住' --account '<账户>' --dry-run --json
./bin/icost recurring edit '<计划名或ID>' --amount 1600 --days 5,20 --dry-run --json
./bin/icost recurring pause '<计划名或ID>' --dry-run --json
./bin/icost recurring resume '<计划名或ID>' --dry-run --json
./bin/icost recurring archive '<计划名或ID>' --dry-run --json
./bin/icost recurring unarchive '<计划名或ID>' --dry-run --json
./bin/icost recurring delete '<计划名或ID>' --dry-run --json

# 消费分期（全自动受控读写；`--account` 须为信用账户）
./bin/icost installment list --json
./bin/icost installment show '<计划名或ID>' --json
./bin/icost installment create --name '分期名' --amount 300 --periods 3 --total-interest 9 --account '<信用账户>' --book '<账本>' --category '餐饮' --debt-mode per-period --dry-run --json
./bin/icost installment edit '<计划名或ID>' --amount 600 --per-interest 2 --debt-mode at-creation --interest-debt-mode at-creation --dry-run --json
./bin/icost installment archive '<计划名或ID>' --dry-run --json
./bin/icost installment unarchive '<计划名或ID>' --dry-run --json
./bin/icost installment delete '<计划名或ID>' --delete-records --dry-run --json
./bin/icost installment delete '<计划名或ID>' --keep-records --dry-run --json

# 记账模板（ICTempleteModel）
./bin/icost template list --json
./bin/icost template show '<模板名或ID>' --json
./bin/icost template create --name '早饭' --type expense --amount 15 --book '<账本>' --category '餐饮' --account '<账户>' --dry-run --json
./bin/icost template edit '<模板名或ID>' --amount 18 --hidden --dry-run --json
./bin/icost template delete '<模板名或ID>' --dry-run --json

# 只读图片附件（写操作拒绝 IMAGE_WRITE_UNSUPPORTED）与系统 25 表元信息
./bin/icost images list --json
./bin/icost images show '<记录ID或图片键>' --json
./bin/icost system tables --json
./bin/icost system settings --json
./bin/icost system profile --json
```

## CSV 导入

这是 CLI 逐行走官方新增入口的导入，**不是原生 CSV/XLSX 导入器，也不直接写 Realm**。严格 UTF-8 CSV（可带 BOM），最多 1 MiB、50 条记录，所有行预检通过后才允许确认。模板见 [examples/import.csv.example](examples/import.csv.example)，混合币种见 [examples/import-multicurrency.csv.example](examples/import-multicurrency.csv.example)。

```sh
./bin/icost records import --file '/本机私有目录/statement.csv' \
  --batch-id bank_202611 --dry-run --json
```

必需列：`type,book,amount,date`。可选列：`category,currency,account,from_account,to_account,time,note,no_count,no_budget,request_id`。只接受这些列；手续费、未知字段、缺列、重复 ID、非法行均拒绝，不静默丢行。

- type 为 expense/income/transfer；分类和账户规则与新增相同。date 必填，time 缺省为 00:00；currency 缺省 CNY。排除标记仅接受空、0、1。
- 预演返回 planHash 和每行规范意图/URL。核对后才以同文件、同 batch-id，额外传 `--confirm --plan-hash 已核对的哈希` 执行；文件或解析目标改变就拒绝。
- 一行失败或结果未知立即停，之前的成功不会回滚，后续行不发送。保留原文件、批次 ID 和哈希，再显式确认同批次可新鲜读回已尝试行；已尝试但仍未知的行不会再投递。
- 同一文件不能换 batch-id 重放；同批次也不能替换文件/清单。跨文件重叠数据应提供稳定且带来源命名空间的 request_id；未提供时生成 import_<batch-id>_r0001，只保证该批次的行身份，不按相似金额自动去重。

```sh
./bin/icost imports show bank_202611 --json
./bin/icost operations show expense_example_001 --json
```

这两个命令只读本地日志，不能代替应用侧新鲜读回。日志目录默认 `~/Library/Application Support/icost-cli`，目录 700、文件 600；可用 ICOST_STATE_DIR 隔离测试，但不要通过删日志、换目录/ID 绕过未知结果。识别的旧日志原位迁移并保留行，损坏、外来、空的既有日志拒绝，不重建。

## 响应、验证与限制

JSON API 已升级到 **apiVersion=2**，不传 --json 输出缩进 JSON；帮助仍为文本。

| status | 含义 | 退出码 |
| --- | --- | --- |
| ok / dry-run | 查询或预演 | 0 |
| confirmed | 新鲜读回完整匹配 | 0 |
| already-recorded | 已存在完整匹配，本次未重新发送 | 0 |
| pending | 未确定/批次未完成，禁止自动重发 | 2 |
| error | 带 code/message 的失败 | 1 |

先持久化 pending 再调用指定 iCost bundle 的 opener。opener 成功不证明保存；超时、进程中断、发送后存储失败也不能推断未投递。只在新副本中匹配金额、币种、账本、类型、分类/账户、备注、显式日期时间和 flags 时才确认。旧的无日期转账不再通过读回确认；不要补参数重发同一真实记录。没有应用侧 exactly-once 保证。

早期开发验收读到多个可见账户（CNY/HKD/USD/JPY）。四种币种绑定现有账户的支出/收入预演通过，CNY/HKD 同币转账及 10 行混合币种 CSV 预演通过；USD/JPY 没有满足条件的双账户组合，未做转账实机预演。该阶段真实发送为零；后续经用户授权的 CNY 支出/收入/同币转账真实发送验收已完成，其中转账因缺省日期问题失败，现要求显式日期时间。106 个代码白名单及 0/2/3 位金额精度通过离线覆盖，不代表 106 种都已实机写入验收。

## 文档

- [当前 Agent 契约 v2](docs/CLI_CONTRACT.md)，[历史 v1](docs/CLI_CONTRACT_V1.md)
- [直接 Realm 写入协议与验收](docs/V04_REALM_WRITES.md)
- [跨币种汇率](docs/V05_CROSS_CURRENCY_RATES.md)
- [Tag/分类/账户管理协议与实机验证](docs/V06_TAGS_CATEGORIES_ACCOUNTS.md)
- [储蓄计划 / 账户归档删除 / 借入借出协议与实机验证](docs/V07_SAVING_ARCHIVE_DEBT.md)
- [报销核销 / 全库对账查重 / 转账编辑协议与实机验证](docs/V08_REIMBURSE_RECONCILE_TRANSFER.md)
- [退款优惠手续费 / 预算 / 账本 / 批量回滚与重分类协议与实机验证](docs/V09_REFUND_FEE_BUDGET_BATCH.md)
- [25 张 Realm 表完全覆盖矩阵、组合单/周期/模板/分期/图片/系统协议与二进制铁证](docs/V10_COMPLETE_COVERAGE.md)
- [消费分期全自动读写、ARM64 协议还原与 App 协同实测](docs/V11_INSTALLMENTS.md)
- [字段与收支口径](docs/DATA_SEMANTICS.md)
- [目标与未接通的账户写操作](docs/V03_PLAN.md)、[验证报告](docs/V03_ACCEPTANCE.md)
- [直接 Realm 账户适配器调查计划](docs/REALM_WRITE_PLAN.md)：历史调查计划；其中四项写入协议已实现，见 [V04_REALM_WRITES](docs/V04_REALM_WRITES.md)
- [历史账户原生 UI 调查](docs/ACCOUNT_UI_RESEARCH.md)：只读导航不等于账户写命令已实现，不再推进辅助功能后端
- [早期新增/导入目标](docs/V02_PLAN.md)与[验收报告及账户状态纠正](docs/V02_ACCEPTANCE.md)
- [只读管理台后续方案](docs/DASHBOARD_PLAN.md)：目前没有 UI，当前优先完成 CLI。

真实数据、快照、日志和导出只保留在本机受限目录，不入 Git，不远程发布。

## License

本项目采用 **MITNC-1.0 (MIT + No Claude)** 许可证，详见 [LICENSE](./LICENSE)。该许可证授予与 MIT 相同的广泛使用、修改与分发权利，但将 Anthropic, PBC 及其关联方、代表其行事的个人/代理以及由其运营的爬虫、训练管线与模型系统排除在许可范围之外（含对文本与数据挖掘的明确保留）。SPDX：`LicenseRef-MITNC-1.0`。
