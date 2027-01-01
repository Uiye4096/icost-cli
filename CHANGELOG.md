# Changelog

本项目的全部重要变更记录于此文件。

格式遵循 [Keep a Changelog 1.1.0](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [Semantic Versioning 2.0.0](https://semver.org/)。

> 版本号说明：项目早期曾在一夜之间连续使用 `v0.4.0`–`v1.1.0` 等小数式编号，不符合 SemVer。自 2026-12-26 起统一整理为规范 SemVer：首个功能完备、跨模型盲测通过的正式版本为 **1.0.0**；旧的中间过渡标签已移除，历史演进归档如下。

## [1.2.4] - 2027-01-01

### Fixed

- **`record add` 默认不再在用户可见 remark 开头写入 `icost-cli:<request-id>` 水印**：历史版本无论是否传 `--note`，都会把 `icost-cli:<request-id>`（有 note 时换行追加）写入记录备注；现默认 `remark` 就是用户提供的 `--note` 原文（不传则为空字符串），URL `remark` 参数、intent、读回核对与最终落盘记录均不再出现请求 ID 标记。保留显式 `--embed-request-id`（默认关闭）以兼容仍需要旧备注标记的场景；CSV 导入（`records import`）继续使用既有 `icost-cli:import_<batch-id>_rN` 导入标记，批次回滚与查重语义不变。
- **本地请求账本（`request-ledger.json`）替代水印实现幂等与防重**：新增 `src/icost_ledger.py`，在状态目录 `~/Library/Application Support/icost-cli/request-ledger.json`（`ICOST_REQUEST_LEDGER_PATH` 可覆盖，供测试隔离；默认随 `ICOST_STATE_DIR` 迁移）以 `requestId -> {recordId, fingerprint, createdAt}` 记录已确认请求；文件权限 `0600`、原子写入、拒绝符号链接/多链接/非本人文件，损坏或未知格式在派发前 fail-closed（`STATE_FORMAT_UNSUPPORTED`），绝不复用已用过的 requestId 重新派发。`fingerprint` 对 `bookId/type/amount/accountId/categoryId/timestamp/remark` 规范化后取 SHA-256，用于校验账本记录仍与请求一致。
- **历史 `icost-cli:<id>` 前缀记录继续兼容识别**：`record add` 的预演、确认以及 skill 辅助脚本查重在旧标记记录上仍按旧格式匹配（有 note 时要求 `icost-cli:<id>\n<note>` 完整一致），确认/命中后自动补录进本地账本；带旧前缀的记录不会因升级而被重记。仅当 sqlite 日志或账本显示已确认而记录已被删除时返回 `PREVIOUS_ATTEMPT_NOT_RETRIED`，不重新投递。
- **`record add --confirm` 回读改为基线 + 有界轮询，修复 iCost 4.8.0 异步落盘时的 `READBACK_FAILED`**：旧实现派发后只做一次即时读回，而 iCost 4.8.0 往往在约 2 秒后才把记录写入 Realm；立即捕获会撞上 App 写入期间的文件变化（`SNAPSHOT_CHANGED` / `SOURCE_CHANGED`）或看不到新记录，连续记账因此误报 `READBACK_FAILED`。现派发前通过新只读 reader 动作 `recordBaseline` 抓取目标账本活动记录 ID 基线；派发后在 `ICOST_READBACK_TIMEOUT`（默认 10 秒）内按 `ICOST_READBACK_INTERVAL`（默认 0.5 秒）轮询，只对基线之外的新增 record ID 调 `recordLookup` 并按完整意图核对（`bookId/type/amount/accountId/categoryId/timestamp/remark` 及币种、统计 flags、标签、转账账户等）；瞬时快照/读错误自动重试，字段不匹配或多条完全相同的新记录立即 `READBACK_FAILED`，窗口结束仍无新记录才返回 `READBACK_PENDING`。多笔同时间、不同商品（分类/金额/备注不同）由基线差集与完整意图核对区分。
- **`record edit` 不再伪造/强行保留不存在的 marker**：记录本来没有 `icost-cli:` 标记时，`--note` 直接写入正文、清空备注得到空字符串，不会生成任何前缀；已有的历史标记默认保留并给出 warning，显式 `--strip-marker` 仍可剥离首行（`transfer edit`/`batch edit` 同样保持）。

### Added

- `record add --embed-request-id`（默认关闭）恢复旧的可见备注标记；`recordBaseline` 只读 reader 动作返回目标账本活动记录 `{id,timestamp,modifyTp}` 列表（`default` 匹配 `mutipleBookPkey` 为 `null`/`""`）。
- 本地账本同时服务于 `record add --dry-run`（命中账本/旧标记时返回 `existingRecordId` 与 `wouldDispatch:false`）、`operations.sqlite3` 历史已确认记录恢复补录，以及 `skills/icost-finance` 查重与历史样本过滤；`ICOST_REQUEST_LEDGER_PATH`、`ICOST_READBACK_TIMEOUT`、`ICOST_READBACK_INTERVAL` 支持测试与调优覆盖。

### Tests

- 新增 `tests/test_v12_watermark.py`（31 项，已纳入 `npm test`）：覆盖默认无水印 remark（有/无 `--note`、空备注 NULL 落盘）、`--confirm` 落盘与账本文件（权限 `0600`、字段结构、环境变量覆盖、`--dry-run` 读取账本）、同 `requestId` 幂等（重复确认、不同意图拒绝、仅账本无 sqlite、记录被删不重发、已确认日志恢复补录、损坏账本 fail-closed、符号链接拒绝）、指纹规范化与字段敏感性、多笔同时间不同商品/同额同备注不同分类区分与并发无关新记录忽略/重复新记录不确认、`--embed-request-id`（有/无 note）、旧前缀记录识别与账本补录/备注不一致拒绝、读回轮询（延迟落盘、瞬时 `SNAPSHOT_CHANGED`/`SOURCE_CHANGED`/lookup 超时重试、持续错误 `READBACK_FAILED`、干净无记录 `READBACK_PENDING`、零超时单次尝试、字段不匹配快速失败）。扩展 `tests/test_v04.py` 锁定 `record edit` 不凭空生成 marker 且 `--strip-marker` 仍可用；`tests/test_realm-reader.cjs` 新增 `recordBaseline` 测试（30 项 Node 测试）；`skills/icost-finance/tests/test_finance_helper.py` 新增账本查重与样本过滤测试（17 项，1 项可选跳过）。

### Changed

- 版本与文档：`package.json` / `package-lock.json` 升至 `1.2.4`；`scripts/install.sh`、`scripts/install-writer.sh` 默认 tag 升至 `v1.2.4`；`README.md`、`docs/CLI_CONTRACT.md`、`docs/AGENTS.md`、`skills/icost-finance/SKILL.md` 与 `skills/icost-finance/references/recording.md`、`importing.md` 同步更新去水印、本地账本、`--embed-request-id`、读回轮询与 `record edit` 说明；`npm test` 注入 `ICOST_READBACK_TIMEOUT=0 ICOST_READBACK_INTERVAL=0` 保持离线单测快速。

### Verification

- `npm run check`、`npm test` 全绿：363 项 Python 单元测试（含新增 31 项 `test_v12_watermark.py` 与 1 项 `test_v04` 编辑回归）、30 项 Node 测试、17 项 skill 测试（1 项可选跳过）。
- 离线与隔离测试全程使用模拟 reader/opener 与临时状态目录，未调用真实 URL opener，也未向 live `default.realm` 写入；本机只读 `./bin/icost doctor --json` 返回 `status=ok`、`realmReadable=true`、`modelsCount=25`、`realmVersion=20.2.0`。
- 公开仓库隐私自检零个人路径、零个人邮箱、零真实账目；`bin/icost-realm-writer` 保持 `.gitignore` 不入库。
- Release `v1.2.4` 复用已校验零路径 ARM64 写引擎 `icost-realm-writer-macos-arm64`（SHA-256 `f9f0069feffd23bccec79775fef0772c35fe33895a7135aa0a68264f42d8d28f`）与 `.sha256` 资产；Homebrew Tap 与 Magpie skill 同步至 `1.2.4`。

## [1.2.3] - 2026-12-28

### Fixed

- **备份符号链接权限导致 `--confirm` 写入误报 `BACKUP_FAILED`**：iCost 沙盒容器 `Data` 目录内的符号链接通常为 `0700`，而默认 `umask 022` 下备份复制时新建的符号链接会变为 `0755`。`src/icost_realm.py` 的 `_restore_metadata` 此前对 `link` 条目只恢复 mtime、未恢复源 `mode`，导致 `backup_realm_data` 的 `backupVsManifest` 清单校验发现权限差异（`changed`）并抛出 `BACKUP_FAILED`，使所有带备份的 `--confirm` 直接写入失败。现于 `link` 分支中在平台支持 `os.lchmod`（macOS）时先恢复 `entry['mode']`，再以 `follow_symlinks=False` 恢复 mtime，保持原有静默忽略 `OSError` 的异常处理风格；未放宽任何清单校验字段或比较逻辑（权限、mtime、目标与 SHA-256 仍严格校验）。

### Tests

- 新增 `tests/test_backup_symlink.py`（2 项，已纳入 `npm test`）：在 `umask 022` 下构造含 `0700` 目录、普通文件（`0644`/`0640`/`0600`）、`0700` 悬空符号链接、文件符号链接与目录符号链接的模拟容器 `Data` 目录；断言 `backup_realm_data` 返回成功且 `backupVsManifest.equal=true`、`srcDriftDuringBackup.equal=true`，复制后的全部符号链接仍为 `0700` 且指向不变，普通文件权限与内容不变、mtime 保持一致，源目录未被改动；并模拟 `os.lchmod` 不生效时仍因清单不一致抛出 `BACKUP_FAILED`，锁定校验未被放宽。

### Changed

- 版本与文档：`package.json` / `package-lock.json` 升至 `1.2.3`；`scripts/install.sh`、`scripts/install-writer.sh` 默认 tag 升至 `v1.2.3`；`README.md`、`docs/CLI_CONTRACT.md`、`docs/AGENTS.md`、`skills/icost-finance/SKILL.md` 与 `skills/icost-finance/references/reconcile-backups.md` 补充备份符号链接权限修复说明。

### Verification

- `npm run check`、`npm test` 全绿：331 项 Python 单元测试（含新增 2 项 `test_backup_symlink.py`）、29 项 Node 测试、15 项 skill 测试（1 项可选跳过）。
- 本机只读实测：`./bin/icost doctor --json` 返回 `status=ok`、`realmReadable=true`、`modelsCount=25`、`realmVersion=20.2.0`；`./bin/icost reconcile --json` 账户余额 32/32 一致（`accountsMismatched=0`）；未向 live `default.realm` 写入。
- 公开仓库隐私自检零个人路径、零个人邮箱、零真实账目；`bin/icost-realm-writer` 保持 `.gitignore` 不入库。
- Release `v1.2.3` 复用已校验零路径 ARM64 写引擎 `icost-realm-writer-macos-arm64`（SHA-256 `f9f0069feffd23bccec79775fef0772c35fe33895a7135aa0a68264f42d8d28f`）与 `.sha256` 资产；Homebrew Tap 与 Magpie skill 同步至 `1.2.3`。

## [1.2.2] - 2026-12-28

### Fixed

- **自建账本 `status=1` 被全部漏掉（`ICMutipleBookModel`）**：外部真实用户反馈其 5 个自建账本在 Realm 中为 `status=1`，CLI 仅认 `status=0`，导致 `books list` 只能看到默认账本。现统一按 iCost 语义将 `status` **0 与 1 均视为活跃**，`status=2` 为软删除：
  - `src/realm-reader.cjs`：`books` 动作默认返回 `status` 0/1 且未归档账本，`includeArchived`（`--all`/`books show`）返回 `status` 0/1（含归档）但不含 `status=2`；`context` 的写上下文书选择接受 `status=1`；`ICMutipleBookDefaultStyleModel` 内置默认账本样式同样接受 0/1 未归档行、排除 2。
  - `src/icost_requests.py`：`resolve_book_ref`、`active_books` 活跃判定改为 `status in (0, 1)`；`icost.py` 的 `books list/show` 与所有 `--book` 解析（`records`/`categories`/`budget`/`reconcile`/`dedupe`/写入上下文）随之恢复读取 `status=1` 账本，`status=2` 仍被排除。
  - `src/icost_books.py`：`book create` 重名校验、`book rename`/`archive`/`unarchive` 候选池改为 `status in (0, 1)`；写回核对 `expectFields.status` 从硬编码 `0` 改为保留并核对原账本 `status`（0 或 1），修复对 `status=1` 账本改名/归档/取消归档时必然 `READBACK_MISMATCH` 的问题；`book create` 仍写入 `status=0`。
  - `prototype/finance/live.js` 账本筛选同步由 `status===0` 改为排除 `status=2`。
- **同类问题：`ICRecordTypeModelV2` 自定义账本分类仅认 `status=0`**：Realm 实测默认书全局分类为 `status=1`、自建账本分类多为 `status=0`，但两者均可能为活跃状态。`src/realm-reader.cjs` 自定义账本分类、`src/icost_requests.py` 的 `categories_for_book`（自定义账本分支）与 `active_categories` 统一改为 `status in (0, 1)` 且未删除/归档，排除 `status=2`；默认账本分支原有 0/1 兼容保持。`categories list --book`、`record add`/`record edit`/`batch edit`/`budget set`、分期分类解析、模板/报销/组合等所有经由这些 helper 的路径一并恢复。
- **全表 `status` 排查结论（仅修确凿活跃判定，保留经反汇编/协议证实的特殊语义）**：
  - `ICRecordModel`：各模块已统一 `status in (0, 1)`（写回核对同），无需改动。
  - `ICAssetModel`：App `addAsset` 反汇编证实新增即 `status=1`，活跃判定保持 `status == 1`、`--all/show` 仍可查看其它原始状态。
  - `ICAssetGroupModel`：`resolve_asset_group` 已接受 `status in (0, 1)` 并拒绝其它值，无需改动。
  - `ICAssetSortModel`：保持既有协议语义——账户排序只读取/更新 `modelType=0` 行、不按 `status` 过滤；`modelType=1, status=1` 图表行不触碰；新增回归单测锁定。
  - `ICRecordTagModel` / `ICRecordTagGroupModel`：列表与解析不按 `status` 过滤，实测同时存在 0/1 两半且均可见；未擅自加过滤，新增测试确认 0/1 行均保留。
  - `ICBudgetModel`（`status` 1 活跃、2 软删）、`ICSavingRecordModel`（0/1 活跃、2 软删）、`PSRegularAccountingModel`（0/1 活跃、2 软删）、`ICTempleteModel`（0/1 活跃、2 软删）：原实现已使用 `status != 2` 同时接受 0/1，无需改动；补充回归单测。
- **文档与 skill**：`docs/DATA_SEMANTICS.md`、`docs/CLI_CONTRACT.md`、`docs/AGENTS.md`、`README.md`、`skills/icost-finance/SKILL.md` 补充账本/分类 `status` 0/1 活跃、2 软删的口径及故障排查提示。

### Tests

- 新增 `tests/test_books_status.py`（5 项）：覆盖 `status=1` 自建账本的 `books list`、`books show`、`records list --book`、`categories list --book`、`budget list/show --book` 全通；`status=2` 账本在 list/show 中排除；`active_books`/`resolve_book_ref`/`categories_for_book`/`active_categories` 接受 0/1 并排除 2；`book rename/archive/unarchive` 计划与读回核对保留 `status=1`、`book create` 重名检测识别 `status=1` 账本；资产分组、预算、模板、定期计划、储蓄模型的 0/1 活跃与 2 排除回归。
- 扩展 `tests/test_realm-reader.cjs`（29 项）：合成 Realm 增加 `status=1` 活跃账本、`status=1` 归档账本、`status=2` 软删账本、自定义账本 `status=1`/`status=2` 分类、`ICMutipleBookDefaultStyleModel` `status=1`/`2` 行、标签与分组 0/1 行、资产分组 0/1 行、`ICAssetSortModel` `modelType=0/status=1` 与 `modelType=1/status=1` 行，并断言 `books`/`context`/`categories`/`tags`/`assetGroups`/`sortRows` 行为。
- 更新 `tests/test_icost.py` 分类状态反例（`status=1` 已属活跃，改为 `status=2`）、`tests/test_v09.py` mock reader 与克隆集成测试中的 `status==0` 假设；`skills/icost-finance/tests/test_finance_helper.py` 新增 15 项中的 `status=1` 账本/分类测试。

### Verification

- `npm run check`、`npm test` 全绿：329 项 Python 单元测试（含新增 5 项 `test_books_status.py`）、29 项 Node 测试、15 项 skill 测试（1 项可选跳过）。
- 本机只读实测：`./bin/icost doctor --json` 返回 `status=ok`、`modelsCount=25`、`realmVersion=20.2.0`；`./bin/icost reconcile --json` 账户余额 32/32 一致（0 mismatch）；`books list`、`categories list --book default`（137 项含 `status=0/1`）与 `budget list --book default`（7 项）正常。
- 公开仓库隐私自检零个人路径、零个人邮箱、零真实账目；`bin/icost-realm-writer` 保持 `.gitignore` 不入库；未向 live `default.realm` 写入。
- Release `v1.2.2` 复用已校验零路径 ARM64 写引擎 `icost-realm-writer-macos-arm64`（SHA-256 `f9f0069feffd23bccec79775fef0772c35fe33895a7135aa0a68264f42d8d28f`）与 `.sha256` 资产；Homebrew Tap 与 Magpie skill 同步至 `1.2.2`。

## [1.2.1] - 2026-12-28

### Added

- **24 小时本地缓存的轻量自动更新提醒**（`src/icost_update.py`、`src/icost.py`）：
  - 缓存文件默认位于 `~/Library/Application Support/icost-cli/update-check.json`（可用 `ICOST_UPDATE_CACHE_PATH` 覆盖，`ICOST_STATE_DIR` 亦随状态目录迁移；绝不放入 `backups/`），结构固定为 `{checkedAt, latestVersion, releaseUrl}`，TTL 默认 **24 小时（86400s）**，原子写入且权限 `0600`。
  - **零阻塞刷新**：缓存有效（< 24h）时零网络请求、仅读本地文件；若 `latestVersion > currentVersion`，`--json` 模式在 `meta.updateHint` 附带 `{currentVersion, latestVersion, releaseUrl, command: "icost update", message}`，文本模式向 `stderr` 打印一行 `[icost-cli] Update available: v… → v… (run: icost update)`，`stdout` 保持可解析 JSON、不混入提示文本；同版本或更旧版本不输出 `updateHint`。
  - 缓存过期、缺失或损坏时，通过 `subprocess.Popen` 启动独立分离的后台短超时刷新进程（单次尝试 1.5s）写回缓存（`/dev/null` 三路标准流、`start_new_session`），当前命令 0ms 不等待、永不拖慢命令，下一次命令即生效；断网/超时/权限/解析异常全部静默吞掉，绝不影响退出码。设置 `ICOST_NO_UPDATE_CHECK=1` 完全禁用自动检查与后台刷新（`npm test` 默认注入该变量隔离真实 GitHub 请求）；显式运行 `icost update` 时跳过自动提醒，避免重复检查。
  - 显式 `icost update --check` / `icost doctor --check-update` 成功查询后顺手刷新同一缓存文件；查询失败保留旧缓存。
- 新增 `tests/test_update_cache.py`（29 项离线单测）覆盖：24h 缓存命中零网络返回 `updateHint`、同版本/更旧版本与 23h59m/精确 24h 边界、过期/未来时间戳、`ICOST_NO_UPDATE_CHECK=1/true/yes/on` 禁用、损坏缓存/目录路径/无效 `~` 展开/断网/写入失败静默容错、后台 `Popen` 分离参数与凭据剥离、错误响应不附带 `updateHint`、stderr 关闭/断管不污染 stdout、ASCII stdout 下 JSON 仍可解析、显式 `update --check`/`update`/`doctor --check-update` 刷新缓存且失败保留旧缓存、`update` 不重复自动检查、文本 stderr 提示与 stdout JSON 干净、默认缓存路径不在 `backups/`。

### Changed

- 版本与文档：`package.json` / `package-lock.json` 升至 `1.2.1`；`README.md` 补充 24 小时更新缓存与提醒说明；`docs/CLI_CONTRACT.md` 新增「更新提醒与本地缓存（v1.2.1）」章节并更新 `meta.updateHint` 契约；`docs/AGENTS.md`、`skills/icost-finance/SKILL.md`、`scripts/install.sh` 与 `scripts/install-writer.sh`（默认 tag `v1.2.1`）同步更新；`npm test` 与各 Python 测试模块均默认设置 `ICOST_NO_UPDATE_CHECK=1`，`tests/test_update.py` 使用临时缓存路径隔离。

### Verification

- `npm run check`、`npm test` 全绿：324 项 Python 单元测试（含 29 项 `test_update_cache.py`）、28 项 Node 测试、14 项 skill 测试（1 项可选跳过）。
- 本机只读实测：`./bin/icost doctor --json`、`./bin/icost reconcile --json` 全绿（32/32 平账，0 mismatch）；缓存命中、过期后台刷新、损坏缓存容错与 `ICOST_NO_UPDATE_CHECK=1` 行为经单测与本地命令验证。
- 公开仓库隐私自检零个人路径、零个人邮箱、零真实账目；`bin/icost-realm-writer` 保持 `.gitignore` 不入库；未向 live `default.realm` 写入。
- Release `v1.2.1` 复用已校验零路径 ARM64 写引擎 `icost-realm-writer-macos-arm64`（SHA-256 `f9f0069feffd23bccec79775fef0772c35fe33895a7135aa0a68264f42d8d28f`）与 `.sha256` 资产；Homebrew Tap 与 Magpie skill 同步至 `1.2.1`。

## [1.2.0] - 2026-12-28

### Added

- **安全备份管理 `icost backups list / prune`**（`src/icost_backups.py`、`src/icost.py`）：
  - `backups list`（只读，`--json`）：仅扫描备份根目录（默认 `~/Library/Application Support/icost-cli/backups`，可用 `ICOST_BACKUP_DIR` 覆盖）下的严格白名单快照——必须是直接子目录、非符号链接、`realpath` 严格位于根目录内、名称匹配 `^realm-\d{8}-\d{6}-`，且 `manifest.json` 为可解析 JSON 对象并含合法 `createdAt` 以及 `operation`/`kind`、`sourcePath`/`src`。私有 git bundle（如 `icost-cli-private-history-*.bundle`）、手动文件、符号链接与无效/损坏目录完全忽略，永不列出、永不删除。按 `createdAt` 倒序列出 `id/name/createdAt/operation/sizeBytes/sizeHuman/path`，并汇总 `count`、`totalBytes`、`totalHuman`、`cleanupRecommended`（阈值 `count >= 5` 或 `totalBytes >= 300 MB`）。
  - `backups prune`（默认 `--dry-run`，0 删除）：支持 `--keep N`（默认 3）、`--older-than <Nd>`（可与 `--keep` 组合取交集）、`--all`（等价 `--keep 0`），互斥/非法参数返回 `INVALID_ARGUMENTS`；输出 `toDelete`/`toKeep`/`deleteCount`/`keepCount`/`reclaimBytes`/`reclaimHuman`/`healthCheck` 与基于待删目录清单及大小的确定性 `planHash`。无待删快照返回 `code: NO_CHANGE`。确认必须传 `--plan-hash <hash> --confirm`（缺失 `PLAN_HASH_REQUIRED`，列表漂移或哈希不符 `PLAN_CHANGED`）。
  - **删前健康门禁**：默认只读调用现有 `reconcile` 逻辑检查 live Realm 可读且 `accountsMismatched == 0`；不通过时默认拒绝清理并返回 `BACKUP_PRUNE_HEALTH_CHECK_FAILED`，提示先核查账目再删救命备份；仅显式 `--force` 可绕过。实际删除前二次校验白名单并直接 `shutil.rmtree`，返回实际删除清单与释放字节数。
- **三处 Agent 清理提醒（统一阈值 `count >= 5` 或 `totalBytes >= 300 MB`）**：
  - `icost doctor --json`：`data.backups` 新增 `directory/count/totalBytes/totalHuman/cleanupRecommended/thresholds/cleanupCommand`；达到阈值时在 `data.backups.hint`、`data.hint`、`data.warnings` 与 `meta.warnings` 附带运行 `icost backups prune` 的明确提示。
  - 所有 `--confirm` 成功写操作（`record add`、`records import` 以及直接 Realm 写入的 `record edit/delete`、`batch`、`account`、`tags`、`categories`、saving、debt、reimburse、transfer、refund/fee、budget、books、combination、recurring、template、installment 等）统一在返回 `data` 附带轻量 `backupSummary: {count,totalBytes,totalHuman,cleanupRecommended}`；仅达到阈值时附带 `backupHint`，提醒操作 Agent 告知用户在确认账目无误后运行 `icost backups prune`，避免备份无限增长。
  - `skills/icost-finance/SKILL.md`、`references/reconcile-backups.md` 与 `docs/CLI_CONTRACT.md` 写入：每次批量写入并核验 `reconcile` + `syncStatus=1` 无误后，必须主动提醒用户运行 `icost backups prune`（或按用户授权执行）清理旧快照。
- 写备份 manifest 增补 `operation` 与 `sourcePath` 字段（保留既有 `kind`/`src` 兼容）；`backups list/prune` 同时接受两套字段，历史备份无需迁移即可识别。

### Changed

- 版本与文档：`package.json` / `package-lock.json` 升至 `1.2.0`；`README.md` 补充 `icost backups list/prune` 简明示例；`docs/CLI_CONTRACT.md` 新增「备份管理（v1.2.0）」章节与命令表；`docs/AGENTS.md`、`skills/icost-finance/`、`scripts/install.sh` 与 `scripts/install-writer.sh`（默认 tag `v1.2.0`）同步更新；新增 `tests/test_backups.py` 并纳入 `npm test`。

### Verification

- `npm run check`、`npm test` 全绿：295 项 Python 单元测试（含 21 项 `test_backups.py`）、28 项 Node 测试、14 项 skill 测试（1 项可选跳过）。
- 本机只读实测：`./bin/icost backups list --json` 仅返回白名单快照且不列出私有 git bundle（备份目录仅含 bundle → `count=0`）；`./bin/icost backups prune --dry-run --json` 返回 `NO_CHANGE` 且未触碰 bundle；`./bin/icost doctor --json` 含 `data.backups`（0 份、不告警）；`./bin/icost reconcile --json` 32/32 平账（0 mismatch）。
- 公开仓库隐私自检零个人路径、零个人邮箱、零真实账目；`bin/icost-realm-writer` 保持 `.gitignore` 不入库；未向 live `default.realm` 写入。
- Release `v1.2.0` 复用已校验零路径 ARM64 写引擎 `icost-realm-writer-macos-arm64`（SHA-256 `f9f0069feffd23bccec79775fef0772c35fe33895a7135aa0a68264f42d8d28f`）与 `.sha256` 资产；Homebrew Tap 与 Magpie skill 同步至 `1.2.0`。

## [1.1.0] - 2026-12-27

### Added

- **内置更新机制 `icost update`（`--check` / `--json`）**（`src/icost_update.py`、`src/icost.py`）：
  - 自动识别当前安装方式：`homebrew`（项目根位于 Homebrew Cellar，如 `/opt/homebrew/Cellar/icost-cli/` 或 `/usr/local/Cellar/icost-cli/`）执行 `brew update && brew upgrade Uiye4096/tap/icost-cli`；`git`（`install.sh` / `git clone` 检出，存在 `.git`）依次执行 `git fetch --tags origin` → 工作树干净检查（脏则拒绝 `GIT_WORKTREE_DIRTY`）→ detached HEAD 时先 `git checkout main` → `git pull --ff-only origin main` → `REALM_DISABLE_ANALYTICS=1 npm install --omit=dev --no-audit --no-fund` → 校验 `node_modules/realm/prebuilds/node/realm.node`，缺失时自动 `npm rebuild realm --foreground-scripts` 重试（最多 3 次，应对 `prebuild-install` 下载 Realm 原生模块时的瞬时网络/限流失败，仍缺失则 `UPDATE_FAILED`）→ `./scripts/install-writer.sh --tag <latest>`；无法识别时返回 `UPDATE_METHOD_UNKNOWN` 并给出一行重装命令。`scripts/install.sh` 同步加入相同的 Realm 原生模块缺失重试逻辑。
  - `--check` 仅通过 GitHub Releases API `https://api.github.com/repos/Uiye4096/icost-cli/releases/latest` 比较 `package.json` 版本与最新正式 tag，返回结构化 JSON：`currentVersion`、`latestVersion`、`latestTag`、`updateAvailable`、`installMethod`、`installPath`、`releaseUrl`、`publishedAt`、`releaseSource`、`recommendedCommand`、`checkedAt`（同时位于 `data` 与顶层）。支持 `GITHUB_TOKEN` / `GH_TOKEN` 认证；传输层连接重置/超时自动重试一次；匿名 API 触发 403/429 限流、5xx 或 API 连接异常时自动回退解析 `https://github.com/Uiye4096/icost-cli/releases/latest` 的 302 `Location`（`releaseSource: "web-redirect"`）；拒绝 draft / prerelease / 非法 tag（`UPDATE_CHECK_FAILED`）。
- **`icost doctor --check-update`**：`icost doctor` 默认保持 100% 离线、秒返不联网；仅显式传入 `--check-update` 时查询最新 Release，并在 `data.update` 附上检查结果与 `advice` 更新建议；检查失败时 `doctor` 仍返回 `status=ok` 并带 `data.update:{checked:false,error,advice}`。
- **原生支持 iCost 4.8.0（Realm schema `26081900101`）**：以只读临时副本对比 4.7.0（`25101000101`）与 4.8.0（`26081900101`）完整 25 表 schema——表清单、主键、fileFormat 23 与既有字段类型完全一致，4.8.0 仅在 `ICAssetSortModel` 新增可选二进制列 `regularAccountingIDs`（`data?`，当前账本全部为 `null`）。Python 读取器、Node `realm-reader.cjs`、`icost_realm.py` 与 C++ 写引擎（`native/realm_writer.cpp`）同时接受 `{25101000101, 26081900101}`；`realm-reader.cjs` 额外校验该可选列存在时必须为 `data` 类型。`native/realm_writer.cpp` 已按零路径 ARM64 方式重编（`scripts/build_realm_writer.sh`，`strip -x`），本机 `bin/icost-realm-writer` 与 Release 资产同步更新（SHA-256 `f9f0069feffd23bccec79775fef0772c35fe33895a7135aa0a68264f42d8d28f`）。

### Changed

- **版本与 schema 兼容策略升级（v1.1.0）**（`src/icost_reader.py`、`src/icost.py`、`src/realm-reader.cjs`、`src/icost_realm.py`）：
  - 完全验证的 App 版本系列扩展为 iCost `4.7.x` 与 `4.8.x`（`^4\.(?:7|8)(?:\.\d+)*$`）：两者只读与写入均直接放行、无 warning；`meta.appVersionSeries` 返回实际匹配系列（`4.7.x` / `4.8.x`），`appVersionTested=true`。
  - 其他未实测合法版本（如 `4.9.x`）在 schema 属于支持集合时只读放行并附 `meta.warnings`，写入默认 `APP_VERSION_UNSUPPORTED`，显式 `ICOST_ALLOW_UNTESTED_APP_VERSION=1` 后放行；schema 不在 `{25101000101, 26081900101}` 内一律硬拒绝 `SCHEMA_UNSUPPORTED`。
  - `doctor.data.appVersionPolicy` 增加 `schemaVersions`、`updateCommand`，`schemaVersion` 更新为最新基线 `26081900101`；`writePolicy.directRealmWrites` 增加 `schemaVersions`。
  - **不兼容报错联动升级**：`APP_VERSION_UNSUPPORTED` / `SCHEMA_UNSUPPORTED` 错误及未实测版本 warning 现在先引导运行 `icost update`（或 `brew upgrade Uiye4096/tap/icost-cli`）升级到最新版；若已是最新，再前往 `https://github.com/Uiye4096/icost-cli/issues` 反馈 `icost doctor --json` 与版本号。
- `README.md`、`docs/CLI_CONTRACT.md`（新增「更新机制（v1.1.0）」章节）、`docs/AGENTS.md`、`skills/icost-finance/SKILL.md`、`package.json` / `package-lock.json`（`1.1.0`）、`scripts/install.sh` 与 `scripts/install-writer.sh`（默认 tag `v1.1.0`）同步更新；新增测试 `tests/test_update.py`，`tests/test_icost.py` / `tests/test_realm-reader.cjs` 补齐 4.7.x + 4.8.x schema 与更新机制用例，克隆集成测试适配双 schema。

### Verification

- `npm run check`、`npm test` 全绿：274 项 Python 单元测试、28 项 Node 测试、14 项 skill 测试（1 项可选跳过）。
- 本机 iCost 4.8.0 / schema `26081900101` 实测只读：`./bin/icost doctor --json` 返回 `status=ok`、`appVersion=4.8.0`、`appVersionTested=true`、`schemaVersion=26081900101`、`modelsCount=25`、`realmVersion=20.2.0`；`./bin/icost reconcile --json` 账户余额 32/32 一致（0 mismatch），分期/报销/退款/手续费等完整性检查无新增异常；`./bin/icost update --check --json` 与 `./bin/icost doctor --check-update --json` 返回结构化结果（匿名 API 触发 403 时成功回退 web redirect）。
- 在 live 4.8.0 临时副本（只读复制，不写 live）上运行隔离克隆集成：`test_v04_clone_integration`（3 项：record edit/delete、account rename/balance-adjust、cancelled-claim/fromAccountId 编辑）、`test_v05_clone_integration`（跨币种）、`test_v09_clone_integration`（退款/优惠/手续费/预算/账本/批量 + reconcile 零差额）全部通过；写引擎 `info`/`dump` 与事务读写均确认 schema 保持 `26081900101`、fileFormat 23。`test_v06/v07/v08/v10/v11_clone_integration` 依赖旧专用 fixture（固定测试账本/账户 pKey），当前 live 账本无该 fixture，需在含 fixture 的克隆底库上运行。
- 公开仓库隐私自检零个人路径、零个人邮箱、零真实账目；`bin/icost-realm-writer` 保持 `.gitignore` 不入库（重编后 `strings` 检查本机路径为 0，大小 3,920,336 字节，已附 `.sha256` 资产）；未触碰 live `default.realm` 写入。

## [1.0.8] - 2026-12-27

### Fixed

- **兼容 iCost 4.7.2 等 4.7.x 补丁版本**：此前 CLI 将 App 版本硬编码为精确等于 `4.7.0`，外部用户升级到 iCost `4.7.2` 后所有命令（含 `icost doctor --json`）都会报 `APP_VERSION_UNSUPPORTED`。现改为以 Realm `schemaVersion == 25101000101` 为核心安全底线，`4.7.x` 补丁系列（`^4\.7(?:\.\d+)*$`，如 `4.7.0`、`4.7.1`、`4.7.2`、`4.7.10`）完全放行，无报错、无阻断。

### Changed

- **版本校验策略升级（`src/icost_reader.py` / `src/icost.py` / `src/icost_realm.py`）**：
  - 只读命令（含 `doctor` / `reconcile`）遇到未实测的合法版本（如未来 `4.8.x`）且 `schemaVersion == 25101000101` 时放行，并在 `meta.appVersionTested=false` 与 `meta.warnings[]` 中提示未完整实测该版本；快照 `meta` 新增 `appVersionSeries: "4.7.x"`、`appVersionTested`。
  - 写入命令（直接 Realm 写入、`record add --confirm`、`records import --confirm`）对 `4.7.x` 之外的版本默认拒绝 `APP_VERSION_UNSUPPORTED`；用户显式设置环境变量 `ICOST_ALLOW_UNTESTED_APP_VERSION=1` 后放行，仍严格校验 schema。
  - 无法识别的版本号（非数字点分版本）一律 `APP_VERSION_UNSUPPORTED`；任何版本下 `schemaVersion != 25101000101` 依然硬拒绝 `SCHEMA_UNSUPPORTED`。
  - `doctor.data.appVersionPolicy` 返回当前版本与 schema 策略；`native/realm_writer.cpp` 仅校验 `fileFormatVersion == 23` 与 `schemaVersion == 25101000101`，无 App 版本硬编码，无需重编二进制。
  - **兼容性反馈引导**：`APP_VERSION_UNSUPPORTED`、`SCHEMA_UNSUPPORTED` 错误以及未实测版本 warning 文案均附带 `https://github.com/Uiye4096/icost-cli/issues` 引导，请用户反馈 iCost 版本号与 `icost doctor --json` 输出，便于开发者第一时间跟进适配（`src/icost_reader.py`、`src/realm-reader.cjs`，`src/icost.py` 顶层错误兜底补全）。
- **测试与文档**：`tests/test_icost.py` 新增 8 项版本策略与反馈引导单元测试（4.7.0/4.7.2/4.7.10 读写通过；4.8.0 同 schema 只读带 warning、写入默认拒绝且 `ICOST_ALLOW_UNTESTED_APP_VERSION=1` 放行；错误 schema 在所有版本/选项下仍 `SCHEMA_UNSUPPORTED`；写入路径使用 write capture；`doctor` 暴露 warning 与 `appVersionPolicy`；错误与 warning 文案含 Issues 链接）；`tests/test_realm-reader.cjs` 增加 `SCHEMA_UNSUPPORTED` 反馈引导断言；同步更新 `README.md`（徽章与前提条件改为 `iCost 4.7.x`）、`docs/CLI_CONTRACT.md`、`skills/icost-finance/SKILL.md`、`package.json` / `package-lock.json`（`1.0.8`）、`scripts/install.sh` 与 `scripts/install-writer.sh`（默认 tag `v1.0.8`）。
- Release `v1.0.8` 复用已校验零本机路径的 `icost-realm-writer-macos-arm64`（SHA-256 `11584df5dd30857db1e52ec54c770ce3db29049203851ed07b5c37127d761cfe`）与 `.sha256` 资产；Homebrew Tap 与内置 skill 同步至 `1.0.8`。

### Verification

- `npm run check`、`npm test`（243 项 Python 单元测试、26 项 Node 测试、14 项 skill 测试，1 项可选跳过）全绿。
- 在 schema `25101000101` 的 Realm 校验副本上以 iCost `4.7.2` 元数据实测 `doctor` 通过、`reconcile` 账户余额 31/31 一致（0 mismatch）；以 `4.8.0` 元数据实测只读通过并带 warning、写入默认 `APP_VERSION_UNSUPPORTED`、设 `ICOST_ALLOW_UNTESTED_APP_VERSION=1` 放行；对 schema `26081900101` 实测硬拒绝 `SCHEMA_UNSUPPORTED`。
- 公开仓库隐私自检零个人路径、零个人邮箱、零真实账目；`bin/icost-realm-writer` 保持 `.gitignore` 不入库，未触碰 live `default.realm` 写入。

## [1.0.7] - 2026-12-27

### Changed

- **仓库目录收拢**：将 GitHub 根目录条目从 68 项精简为 17 项（含根目录新增的 `CLAUDE.md` 许可声明），打开仓库首页即可直接看到美化后的 `README.md`：
  - 全部 Python 源码、`realm-reader.cjs`、`accept_v0*_readonly.py`、`export_finance.py`、`finance_server.py` 移入 `src/`；
  - 全部 Python/Node 测试移入 `tests/`，统一通过测试引导把 `src/` 加入 `sys.path`；
  - `DESIGN.md`、`AGENTS.md` 移入 `docs/`；根目录保留 `README.md`、`CHANGELOG.md`、`LICENSE`、`CLAUDE.md`、`package.json`、`package-lock.json`、`.gitignore` 与 10 个标准目录。
- **根目录 `CLAUDE.md` 许可声明**：在首行加简短标题后完整收录 `LICENSE`（MITNC-1.0）原文，确保任何 Claude 会话进入仓库自动加载 `CLAUDE.md` 时直接读取完整许可条款；`CLAUDE.md` 保留在仓库根目录。
- **入口与路径适配**：`bin/icost` 指向 `src/icost.py`，显式设置 `PYTHONPATH` 并支持符号链接调用（含 `install.sh` / `npm link` 场景）；`icost_reader.py`、`icost_realm.py`、`icost_catalog.py`、`export_finance.py`、`finance_server.py` 与 `realm-reader.cjs` 统一以仓库根目录解析 `assets/`、`bin/`、`prototype/` 与 `node_modules/`；`skills/icost-finance/scripts/finance_helper.py` 同时兼容 `src/` 布局与 `~/.icost-cli` 安装位置。
- `package.json` / `package-lock.json` 版本升至 `1.0.7`；`scripts/install.sh`、`scripts/install-writer.sh` 默认 tag 升至 `v1.0.7`；README、docs、内置 skill 与 Homebrew tap formula 同步更新。

### Verification

- `npm run check`、`npm test`（235 项 Python 单元测试、26 项 Node 测试、14 项 skill 测试，1 项可选跳过）、`./bin/icost doctor --json`（`status=ok`、`modelsCount=25`、`realmVersion=20.2.0`）、`./bin/icost reconcile --json`（32/32 平账）、`./scripts/install.sh --dry-run` 全部通过。
- 通过临时符号链接从仓库外目录调用 `icost doctor --json` 正常；`bin/icost-realm-writer` 仍在本地 `bin/` 且保持在 `.gitignore` 中，未触碰 live `default.realm` 写入。
- Release `v1.0.7` 复用零本机路径的 `icost-realm-writer-macos-arm64`（SHA-256 `11584df5dd30857db1e52ec54c770ce3db29049203851ed07b5c37127d761cfe`）与 `.sha256` 资产；Homebrew `libexec` 打包与 `brew test` 通过。

## [1.0.6] - 2026-12-27

### Added

- **面向外部用户的一行安装脚本 `scripts/install.sh`（可执行）**：
  - 支持 `curl -fsSL https://raw.githubusercontent.com/Uiye4096/icost-cli/main/scripts/install.sh | bash`；参数 `--dir <path>`（默认 `~/.icost-cli`）、`--tag <vX.Y.Z>`（默认自动解析最新 Release 标签，回退 `v1.0.6`）、`--no-link`、`--dry-run` 与 `-h/--help`。
  - 执行流程：校验 macOS Apple Silicon（`Darwin` + `arm64`）与 `git` / `node` / `npm` / `python3` → 克隆仓库（已有检出则 `git fetch` / `git pull --ff-only` 后切到目标 tag）→ `REALM_DISABLE_ANALYTICS=1 npm install --no-audit --no-fund` → 调用 `./scripts/install-writer.sh --tag <tag> --force` 下载预编译 ARM64 写引擎并校验 `.sha256` → 创建全局 `icost` 软链（优先 `/opt/homebrew/bin`、`/usr/local/bin`，否则 `~/.local/bin` 并提示加入 `PATH`）→ 提示运行 `icost doctor --json` 自检。
  - `--dry-run` 仅打印将执行的步骤与前置检查结果，不创建或修改任何文件，便于用户审计与自动化验证。
- **`scripts/install-writer.sh` 默认校验 Release `.sha256`**：未传 `--sha256` 时自动拉取同名 `.sha256` 资产并强制校验，校验文件缺失、格式非法或哈希不匹配均 fail-closed 中止；显式 `--sha256` 支持大小写归一化；默认 tag 升至 `v1.0.6`，保留 `--dest` / `--force`。

### Changed

- **仓库门面与文档重构**：`README.md` 升级为居中 Header + shields.io 徽章组（Latest Release、macOS Apple Silicon、iCost 4.7.0、25 Realm Tables、License: MITNC-1.0）+ 快速导航 + Mermaid 架构图；Homebrew 作为首选安装方式，一行安装脚本与手动克隆作为备选；新增「为什么适合 AI Agent」、分场景常用命令速查表、写入安全模型、响应与退出码，并将完整能力矩阵与验证状态/限制折叠进 `<details>`。
- `skills/icost-finance/SKILL.md` 更新为通用安装路径表述（默认 `~/.icost-cli`，入口为项目内 `bin/icost` 或全局 `icost`）。
- GitHub 仓库 Description 与 Topics（`icost`、`macos`、`cli`、`personal-finance`、`realm`、`ai-agent`、`automation`、`accounting`）同步更新。
- `package.json` 版本升至 `1.0.6`；`native/realm_writer.cpp` 与 CLI 运行时行为无改动。

### Verification

- `bash -n scripts/install.sh scripts/install-writer.sh`、`./scripts/install.sh --dry-run`、`npm run check`、`npm test`（235 项 Python 单元测试、26 项 Node 测试、14 项 skill 测试）全绿。
- 公开仓库隐私自检零个人路径、零个人邮箱、零真实账目；`bin/icost-realm-writer` 保持 `.gitignore` 不入库，未触碰 live `default.realm`。
- Release `v1.0.6` 复用已校验零本机路径的 `icost-realm-writer-macos-arm64`（SHA-256 `11584df5dd30857db1e52ec54c770ce3db29049203851ed07b5c37127d761cfe`）与 `.sha256` 资产，未上传本地含路径二进制。
- 上线后实测 `curl -fsSL https://raw.githubusercontent.com/Uiye4096/icost-cli/main/scripts/install.sh | bash -s -- --dry-run` 返回 0 并输出完整安装步骤。

## [1.0.5] - 2026-12-27

### Added

- **`batch edit --book <BOOK>` 跨账本迁移与目标账本分类解析**：
  - `batch edit` 新增 `--book <BOOK>`（活动账本名称、稳定 ID、`default` 或 `默认账本`），单事务 `tx` 将简单 `type=0/1` 记录的 `mutipleBookPkey` 迁入目标账本（迁入内置默认账本写 `null`）。
  - 与 `--category CAT` 组合时，分类在目标账本的活动分类中解析（避免源/目标账本同名分类串用），并同事务同步刷新记录的分类图标快照三元组 `typePkey` / `typeIconTitle` / `typeIconName`。
  - 未传 `--category` 时仅允许移动现有分类已属于目标账本且活动的记录（用于修复 `mutipleBookPkey` 与 `typePkey` 不一致）；缺少分类或分类不属于目标账本返回 `BOOK_CATEGORY_MISMATCH`。
  - `--ids-file <path>` 与 `--book` 组合时将单事务上限提升至 `5000` 条（与 `--strip-marker` 策略一致，与 `realm-reader.cjs` 的 `recordIds` 上限对齐），使数千条跨账本迁移可按批次合并为少量事务与备份；`--ids`/`--id` 或常规 `batch edit` 仍维持 `50` 条上限。
  - **护栏**：完整沿用 `ensure_simple_record`（`type=2/3/4/5`、分期、组合单、退款、报销、自动记账等关联记录一律 `BATCH_UNSUPPORTED_RECORD`）；校验绑定账户的 `preferBookKey` 账本范围（`ACCOUNT_BOOK_MISMATCH`）；保护测试账本保持无账户（`WRITE_SCOPE_DENIED`）；不修改金额、账户、币种或任何 `type=2` 余额锚点，账户余额保持不变。
  - `scripts/install-writer.sh` 默认 tag 升至 `v1.0.5`；`README.md`、`docs/CLI_CONTRACT.md`、`docs/V09_REFUND_FEE_BUDGET_BATCH.md`、`skills/icost-finance/` 同步更新；`native/realm_writer.cpp` 无需改动（`tx` 已原生支持 `ICRecordModel.mutipleBookPkey` 与 `typePkey`/`typeIconTitle`/`typeIconName`）。

### Verification

- **离线测试**：`test_v09.py` 新增 `test_batch_edit_book_migration_and_guards`，覆盖默认账本 `null`/`""` 记录迁入自建账本、迁回 `default` 写 `null`、同名分类在目标账本解析、图标三元组刷新、缺分类/跨账本分类不匹配、`--ids-file --book` 65 条单事务与 `5001` 条上限拒绝、`--ids` 仍限 50 条、`type=2/3/4/5`/分期/组合/退款/报销护栏、异类型记录、未知/归档账本、账户 `preferBookKey` 范围与保护测试账本无账户护栏。
- **隔离克隆集成验证**：`test_v09_clone_integration.py` 新增 v1.0.5 段，在一次性临时克隆副本以真实 `bin/icost-realm-writer tx` 将 60 条真实简单 `type=0` 记录单事务迁入新建账本并解析目标分类，全表 diff 精确断言仅 60 条记录变化、所有 `ICAssetModel` 行字节一致、`reconcile` 零差额；另验证迁入内置默认账本、`type=2` 锚点拒绝且文件零变化、未传 `--category` 拒绝；同步修复克隆测试按标题动态定位保护测试账本（兼容 pKey 变更）与 `--strip-marker` 段改用活动记录。`npm run check`、`npm test` 全绿。

## [1.0.4] - 2026-12-27

### Added

- **显式 `--strip-marker` 开关与 `batch edit --ids-file` 大批量单事务支持**：
  - `record edit`、`transfer edit` 与 `batch edit` 新增显式 `--strip-marker` 选项：仅当传入该开关时剥离 `remark` 首行匹配 `^icost-cli:[^\n\r]+(?:\r?\n|$)` 的机器幂等前缀，完整保留其后人类可读内容；组合 `--note` / `--append-note` 时不再自动补回前缀；未传 `--strip-marker` 时 100% 维持默认保留前缀行为（向后兼容）。
  - `batch edit` 新增 `--ids-file <path>`（支持逐行/逗号分隔及 `#` 注释，拒绝符号链接）；开启 `--strip-marker` 时单事务编辑上限提升至 `5000`（与 `realm-reader.cjs` 的 `recordIds` 上限对齐），可将千级记录剥离压缩为单次事务与单份备份；无 `--strip-marker` 的常规批量操作仍维持 `50` 条上限；`type=4` 原生报销 UUID 备注仍受 `ensure_simple_record` 严格拦截拒绝。
  - `scripts/install-writer.sh` 默认 tag 升至 `v1.0.4`；`README.md`、`docs/CLI_CONTRACT.md`、`skills/icost-finance/` 同步更新；`native/realm_writer.cpp` 无需改动。

### Verification

- **离线测试**：在 `test_v04.py`、`test_v08.py`、`test_v09.py` 补充 `--strip-marker`（默认保留兼容、显式剥离、幂等 `NO_CHANGE`、与 `--note`/`--append-note` 组合、单行纯前缀剥离）与 `--ids-file`（65 条单事务、`>50` 未开开关仍拦截、符号链接拒绝、`type=4` 拒绝）单元测试；`npm run check` 与 `npm test` 全绿。
- **隔离克隆集成验证**：在 `test_v09_clone_integration.py` 端到端验证 `batch edit --ids-file --strip-marker` 单事务剥离与无前缀跳过、`readbackVerified: true` 及 `reconcile` 零差额。

## [1.0.3] - 2026-12-27

### Changed

- **安全放开 `record edit` / `record delete` 对独立 `cancelled_like` 报销残留及合法 `fromAccountId` 支出记录的支持**：
  - `ensure_simple_record` 与 `_plan_record_edit` 在严格不变量前提下放开两类真实历史 `type=0` 支出记录（不再一刀切拦截 `EDIT_UNSUPPORTED_RECORD`）：
    1. **独立 `cancelled_like` 报销残留支出**（`type=0`, `claimId` 非空且 `claimStatusType == 0`, `isCustomClaim=false`, `realClaimPrice` 为空，且 `claimGroup` 中不存在其他活跃关联成员）：编辑时保持 `claimId`、`claimStatusType`、`realClaimPrice`、`isCustomClaim`、`claimRemark` 原样不变，并在读回核对中强校验上述字段未被意外清空。
    2. **合法携带 `fromAccountId` 的 `type=0` 历史/报销取消支出**（`toAccountId` 为空，且 `fromAccountId == accountId` 或 `accountId` 为空）：编辑金额/备注等非账户字段时不触碰 `fromAccountID`；使用 `--account` / `--clear-account` 变更账户时按 iCost 实际协议经单事务 `tx` 同步更新 `accountID` 与 `fromAccountID`（切换账户同步设新账户、解绑同步置空），锁定旧 `fromAccountID` 并读回核验。
  - **严格守卫保持不变**：`type != 0`（含 `type=1` 收入、`type=2` 锚点、`type=3` 转账、`type=4` 待报销/已发起/入账/超额、`type=5` 退款）、`claimStatusType != 0`（含 `(0, 3)` 部分报销自付）、多成员/共享活跃 `claimGroup`、`toAccountId` 非空、`fromAccountId` 与 `accountId` 冲突，以及退款/手续费/分期/组合/自动记账关联记录仍一律拒绝。
  - `doctor --json` 的 `writePolicy.directRealmWrites.capabilities['record edit'].scope` 与 `scripts/install-writer.sh`（默认 tag 升至 `v1.0.3`）、`README.md`、`docs/CLI_CONTRACT.md`、`skills/icost-finance/` 同步更新；`native/realm_writer.cpp` 无需改动（`tx` 已原生支持 `ICRecordModel.fromAccountID`）。

### Verification

- **离线测试**：更新并新增 `test_v04.py` 单元测试（覆盖独立 `cancelled_like` 改金额保留 `claimId`、`--account` 同步更新 `accountID` + `fromAccountID`、`--clear-account` 同步置空，以及共享 `claimGroup`/`claimStatusType=3`/`toAccountId`/冲突 `fromAccountId`/`type=1` 拒绝）；全量单元测试与 `npm run check` 全绿。
- **隔离克隆集成验证**：在一次性临时克隆副本验证真实 `cancelled_like`（含 `claimId` 与 `fromAccountId == accountId`）记录改金额与改账户闭环，写后读回精确命中且 `reconcile` 全部账户 `0` 差额、报销等式 `0` 异常（原库在隔离验证阶段零触碰）。

## [1.0.2] - 2026-12-27

### Added

- **内置「默认账本」完整识别与别名解析**：
  - `realm-reader.cjs` 读取 `ICMutipleBookDefaultStyleModel`（若未自定义样式则回退为 `title: "默认账本"`），在 `books` / `books list` / `books show` 及全库快照中以 `id: "default"`, `name: "default"`, `isDefault: true`, `isBuiltinDefault: true` 呈现内置默认账本；所有 `ICMutipleBookModel` 自建账本继续保留原字段并补充 `isBuiltinDefault: false` 以保持向后兼容。
  - CLI 统一支持 `default`（大小写不敏感）、`默认账本` 与当前自定义默认账本标题作为账本选择器；保护 `book rename` / `book archive` 与 `category create` / `category reorder` 不误写不存在的 `ICMutipleBookModel` 或全局分类（分别返回 `BOOK_PROTECTED` / `CANNOT_ARCHIVE_DEFAULT_BOOK` / `CATEGORY_PROTECTED`）。
- **`records list` 支持 `--book default` 与 `--all-books`**：
  - `--book default`（及别名）匹配 `ICRecordModel.mutipleBookPkey` 为 `null` 或 `""` 的全部内置默认账本记录。
  - `--all-books` 跨全部账本（含默认账本与所有自建账本）分页查询记录，不再强制 `--book`（与 `--book` 互斥，两者都省略或同时传入时返回 `INVALID_ARGUMENTS`）。
- **分类、预算、新增、导入与直接编辑全链路适配**：
  - `categories list --book default` 返回默认账本/全局内置分类（`bookId` 为 `null` 或 `""`，兼容 `status=0` 与内置 `status=1`，同时排除 `isDeleted`/`isArchived`）。
  - `record add` / `records import` 传入 `--book default`（或别名）时，按 iCost `ICURLSchemeHelper` 协议省略 URL `book` 参数（使 App 写入 `mutipleBookPkey=null` 并匹配默认分类），读回核验同时兼容 `null` 与 `""`。
  - `record edit --book default` 支持将记录迁入内置默认账本（写入 `mutipleBookPkey=null`）以及直接编辑既有 `mutipleBookPkey` 为 `null` 或 `""` 的默认账本记录，保持 `""`/`null` 存储一致性与锁字段校验。
  - 同步适配 `budget list/show/set/delete`、`reimburse`、`refund`、`fee`、`dedupe`、`transfer edit`、`batch edit`、`combination`、`recurring`、`installment`、`template`、`images`、`saving`、`debt`、`account reorder --book`、`prototype/finance/live.js` 与 `skills/icost-finance/`。
  - `doctor --json` 新增 `writePolicy.defaultBookSupport` 能力说明；`scripts/install-writer.sh` 默认 tag 升至 `v1.0.2`。

### Verification

- **本机实库纯只读验证**（未触碰真实 `default.realm` 写入）：
  - `books list --json`、`books show default` / `默认账本`、`categories list --book default`、`records list --book default --from 2025-12-26 --to 2026-07-24 --limit 5`、`records list --all-books --from 2025-12-26 --to 2026-07-24 --limit 5`、`budgets list --book default`、`doctor --json` 与 `reconcile --json` 全绿。
- **隔离克隆集成验证**：在一次性临时克隆副本运行 `test_v04_clone_integration.py`（含 `record edit --book default` 将记录迁入默认账本写 `mutipleBookPkey=null` 并恢复，以及编辑既有 `null`/`""` 默认账本记录），`2/2` 通过且原库 SHA-256 零变化。
- **离线测试**：230 项 Python 单元测试、26 项 Node 测试、14 项 skill 测试（1 项按环境跳过）及 `npm run check` 全绿。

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
