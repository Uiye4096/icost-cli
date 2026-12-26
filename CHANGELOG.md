# Changelog

本项目的全部重要变更记录于此文件。

格式遵循 [Keep a Changelog 1.1.0](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [Semantic Versioning 2.0.0](https://semver.org/)。

> 版本号说明：项目早期曾在一夜之间连续使用 `v0.4.0`–`v1.1.0` 等小数式编号，不符合 SemVer。自 2026-12-26 起统一整理为规范 SemVer：首个功能完备、跨模型盲测通过的正式版本为 **1.0.0**；旧的中间过渡标签已移除，历史演进归档如下。

## [1.0.1] - 2026-12-26

### Changed

- **默认隐藏后台启动与同步**：基于 iCost 4.7.0 实机验证（热/冷启动 `open -g -j` URL Scheme 写入、`--quit-app` + `open -g -j` 重启后 ~7.8s 完成 `syncStatus` `0→1` CloudKit 上行同步，全程保持 `visible=false, frontmost=false` 不抢前台焦点），将直接 Realm 写入的 `--restart-app` 默认启动参数由 `open -g` 统一升级为 `open -g -j`，与 `icost://` URL 派发保持一致的静默后台行为。
- **显式前台开关（向后兼容）**：为 `record add`、`records import` 及全部直接 Realm 写入命令（`--restart-app`）新增 `--foreground` 开关，并支持环境变量 `ICOST_FOREGROUND=1`（显式 `--background` 仍可覆盖环境变量，同时传 `--background` 与 `--foreground` 返回 `INVALID_ARGUMENTS`）；保留 `--background` 兼容参数。
- **安装脚本与文档同步**：`scripts/install-writer.sh` 默认 tag 更新为 `v1.0.1`（Release 同步附带经校验的零路径 `icost-realm-writer-macos-arm64` 及 `.sha256`）；同步更新 `README.md`、`docs/CLI_CONTRACT.md` 与 `skills/icost-finance/`。

### Verification

- **实机隐藏后台验证**（仅在保护测试账本 `Agent CLI 测试` + 专用测试账户 `Agent CLI 测试账户` 上执行，随后软删清除、`reconcile` 32/32 账户全平、真实账本/账户 0 变化）：
  - `open -g -j` URL Scheme 支出写入（热态 & 冷启动退出态）：均在后台成功写入 Realm 且立即读回通过，前台应用无切换，`iCost` 进程保持 `visible=false, frontmost=false`。
  - `record edit --quit-app` + `open -g -j` 后台重启：不抢前台焦点，~7.8s 内观测到 `syncStatus` 从 `0 → 1` 完成 CloudKit 同步。
- **离线测试**：227 项 Python 单元测试（含 `open_url` / `launch_app` / `--foreground` / `ICOST_FOREGROUND=1` 覆盖）、25 项 Node 测试、13 项 skill 测试（1 项按环境跳过）及 `npm run check` 全绿。

## [1.0.0] - 2026-12-26

首个功能完备、通过跨模型盲测的正式版本。汇总此前全部已实现能力并规范版本体系。

### Added

- **查询**：账本、账户、分类、币种、记录、储蓄计划、借入借出、报销、预算、周期计划、分期、模板、图片附件、25 表系统元信息，以及只读全库对账 `reconcile` 与查重 `dedupe`。
- **新增与导入**：官方 URL 新增支出 / 收入 / 同币转账；规范 CSV 批量导入（预检、`plan-hash` 绑定、中断恢复与去重边界）。
- **直接 Realm 写入**：受控单事务写入记录编辑 / 软删除、账户改名、余额调整锚点（`type=2`）；跨币种 `record edit --rate`、iCost CNY 汇率表读取与账户余额折算预演（`ROUND_HALF_EVEN`）。
- **标签与分类**：Tag / 分组 CRUD 与排序；记录标签、标记与地址；分类 CRUD、批量图标、排序、归档与 `--migrate-to` 删除迁移；离线图标与 Logo 目录（`assets/icost-catalog.json`，722 plain + 722 color + 1336 emoji 只读 + 27 preset-only；480 银行 + 83 账户 Logo）。
- **账户与储蓄**：账户创建、Logo/颜色、分组、排序、归档/取消归档、零余额守卫删除（含 `--delete-anchors`）；储蓄计划 Fixed / Flexing / 52w / 365d 及其存取、转账联动、归档与删除；借入借出（Borrow / Lend）账户与双向借还流水。
- **报销、转账与退款**：报销台账与全额/部分/超额/挂起核销、整组软删；简单同币转账编辑 / 软删；退款（`type=5`）、记录优惠（`--discount`）、手续费（`fee`）；按批次回滚与批量重分类（`batch rollback/edit`，单事务最多 50 条）。
- **预算与账本**：月 / 年 / 周总预算与分类预算（`ICBudgetModel`）；账本新建（含预设分类）/ 改名 / 归档 / 取消归档（`ICMutipleBookModel`）。
- **组合与周期**：组合单（主单 + 子单原子建删）；普通周期记账全生命周期（`create/edit/pause/resume/archive/unarchive/delete`）；消费分期全自动受控读写（`create/edit/archive/unarchive/delete`，协同 App 定时出账与信用额度重算，支持内置全局 `status=1` 分类）；记账模板；只读图片附件（写操作拒绝 `IMAGE_WRITE_UNSUPPORTED`）；25 张 Realm 表系统只读与完整覆盖矩阵。
- **工程与安全**：`bin/icost-realm-writer`（Realm Core 13.22.0 单事务写入器，由 `native/realm_writer.cpp` 在 macOS ARM64 上按需本地编译，不随仓库分发）；所有写命令默认 `--dry-run`，显式 `--confirm`（可带 `--plan-hash` / `--restart-app`）才写入；写入前完整备份并校验 SHA-256，事务内整文件哈希与字段锁校验，提交后新鲜读回；`reconcile` 覆盖余额公式与分期/报销/退款/手续费/标签/分类/组合完整性检查。

### Changed

- 版本号统一为 SemVer `1.0.0`：更新 `package.json`、`README.md`、新增 `CHANGELOG.md`，并在最终清理提交上创建附注标签 `v1.0.0`；移除本地 `v0.4.0`–`v1.1.0` 过渡标签。
- `README.md` 改为能力总览结构，不再按 `v0.4`/`v0.5`/…/`v1.1` 小数式逐版叙述。
- `icost doctor --json` 的 `directRealmWrites` 能力字段保留历史命名（`v06Capabilities`–`v11Capabilities` 等）以保持向后兼容，继续作为稳定 API 输出。
- 添加 [MITNC-1.0 (MIT + No Claude)](LICENSE) 许可证（Copyright (c) 2026 Uiye4096）；`package.json` 设置 `license` 与 `bin.icost`。
- README 增加面向外部用户的 Requirements / 前提条件、Quick Start 与 License 章节；新增 `scripts/install-writer.sh`，可从 GitHub Release 一键下载预编译 macOS ARM64 写引擎（`bin/icost-realm-writer` 仍不纳入 Git），并保留 `native/realm_writer.cpp` 本地编译说明。
- 公开仓库前完成脱敏与干净历史重建：移出早期个人实库验收/实验日志（`docs/CLI_LIVE_ACCEPTANCE_*`、`docs/REALM_*ROUND*` 等），文档与测试夹具中的真实账户名、余额、记录 ID、全库统计数与个人姓名替换为合成示例或通用描述；`bin/icost-realm-writer` 与 `.DS_Store` 移出版本库并加入 `.gitignore`；本地历史重建为单提交 `v1.0.0`。

### Verification

- 224 项 Python 单元测试、25 项 Node 测试、13 项 skill 测试通过（skill 中 1 项按环境跳过）；`npm run check` 通过。
- 直接 Realm 写入均在专用测试账户「Agent CLI 测试账户」与保护测试账本上开启 iCloud 同步实机验证；清理后既有真实账本、账户与记录 0 变化。
- 8 个可选隔离克隆集成测试文件（`test_v04_clone_integration.py` 至 `test_v11_clone_integration.py`）保留，需显式设置 `ICOST_CLONE_REALM` 才运行。

### Known limitations

- 原生 XLSX 导入未实现；图片附件仅只读；跨币转账/手续费与自动记账等复杂操作仍须回 iCost App。
- 转账缺省日期问题现要求显式日期和时间，修正后实机验证待补。

## [0.3.0] - 2026-11-03

历史基线：官方 URL 新增与只读预演版 CLI。

### Added

- 官方 URL 多币种新增（CNY / HKD / USD / JPY）、同币转账、规范 CSV 导入与预检。
- `currencies list`（106 个 iCost 4.7.0 支持代码及 ISO 4217 小数位）、按原币种筛选账户与记录、`accounts show`。
- 修正账户活动状态语义为 `status=1`（记录仍为 `status=0/1`），修复账户列表为空问题。
- 0/2/3 位精确金额与 106 个代码白名单离线覆盖；真实发送验收记录保存在私有日志中，公开仓库不包含个人实库记录。

## [0.2.0] - 2026-11-03

历史基线：新增 / 导入版 CLI。

### Added

- CNY 支出新增、收入新增与普通同币转账（默认预演、显式确认、读回核对；本机真实账本预演通过，当时未实际发送）。
- 严格 CSV 导入：全批预检、哈希确认、逐行日志、遇未知停止、原批次恢复。
- 账户查询与 `accept_v02_readonly.py` 验收脚本。

## [0.1.0] - 2026-11-03

历史基线：只读账本 CLI 与 Agent 契约。

### Added

- 只读账本读取（Realm 20.2.0 固定版本依赖）、账本/账户/分类/记录查询与 `doctor`。
- `apiVersion=1` Agent 契约、结构化状态与退出码、操作日志与跨进程锁。
- 67 项离线测试（Python 56 项、Node 11 项）与 `accept_readonly.py` 独立只读验收。
