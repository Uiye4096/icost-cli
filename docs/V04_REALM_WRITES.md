# v0.4 直接 Realm 写入：协议、验收与边界

适用于 iCost 4.7.0 / Realm 文件格式 23 / schema 25101000101。实现位于 `src/icost_realm.py`（策略/备份/读回）、`src/icost.py`（CLI）、`native/realm_writer.cpp` → `bin/icost-realm-writer`（Realm Core 13.22.0 Object Store C API）与 `src/realm-reader.cjs`（快照读上下文）。构建：`./scripts/build_realm_writer.sh`（通过 `REALM_CORE_SRC` / `REALM_CORE_BUILD` 指向本机 realm-core 13.22.0 源码与构建目录，见脚本注释与 README；`bin/icost-realm-writer` 不纳入 Git，按需本地编译）。

## 1. 写入流程与不变量

1. CLI 默认 `--dry-run`：只读最新快照（`writeContext` / `recordLookup` / `accountLookup` / `accountAnchors` / `currencyRates`）并输出 `before/after/changes/warnings/planHash`；不创建状态目录、不调用 writer、不打开 URL。
2. `--confirm` 在 `operations.lock`（与官方 URL 提交同一把锁）内执行：
   - 若 iCost 正在运行且未传 `--quit-app` / `--restart-app`，返回 `APP_RUNNING`，不备份也不写入；传入时优雅退出 iCost（`tell application "iCost" to quit`）并等待退出。进程状态检查失败（pgrep 异常/超时）时按“运行中”处理（fail-closed）。
   - 重新捕获快照；`--plan-hash` 格式非法（非 64 位小写 hex）返回 `INVALID_ARGUMENTS`，与当前计划不符返回 `PLAN_CHANGED`；Realm 文件 SHA-256 自捕获后变化返回 `SOURCE_CHANGED`。
   - 对整个 `Data` 目录做完整备份（普通文件、目录、符号链接、FIFO、权限、mtime 均保留）到 `~/Library/Application Support/icost-cli/backups/realm-<YYYYmmdd-HHMMSS>-<kind>/Data`，并写 `manifest.json`（逐项 SHA-256）；校验复制前后源无漂移、备份与清单一致。
   - 调用 `bin/icost-realm-writer`，参数始终包含 `--realm <路径> --allow-live|--allow-copy --expected-sha256 <整文件哈希>` 与计划哈希绑定的字段；writer 再次校验路径（只有精确的 live 容器路径可用 `--allow-live`，其它普通文件需 `--allow-copy`，拒绝符号链接/硬链接/非当前用户/父目录不符）、文件哈希、格式槽 `[23,23]`、`disable_format_upgrade=true`、schema；在写事务内校验预期字段后才写入，提交后断言格式并返回。
   - 用全新快照、按计划中锁定的稳定 pKey/记录 ID 读回核对（账户改名即使按旧名称确认也按 pKey 读回）；目标无法解析或字段不匹配返回 `pending / READBACK_MISMATCH`（退出码 2），保留备份与现场。
3. 成功返回 `confirmed`：`data` 含 `before/after/changes/warnings/planHash/backupPath/backupManifestPath/format/schemaVersion/readbackVerified/readback/writer/appWasRunning/appQuit/appRestarted/directRealmWrite/openedUrl:false`。
4. 所有命令不调用 URL opener；不自动重试、不改请求 ID、不绕过版本/格式校验。

## 2. 能力协议

### 2.1 `icost record edit <recordId>`

- 选项：`--amount --category --note --date --time --book --account --clear-account --currency`，至少一项；`--account` 与 `--clear-account` 互斥。
- 范围：仅普通 `type=0/1` 记录；`status` 必须为 0/1。转账（type=3）、余额锚点（type=2）、from/to 账户关联、claim/refund/fee/discount/installment/combination/auto/extra 等上下文字段或非默认枚举一律拒绝（`EDIT_UNSUPPORTED_RECORD`）。`feePrice`/`discountPrice` 仅在非空且非零时视为关联；`feeInAssetPkey`/`discountInAssetPkey` 单独非空（金额为空/零，真实普通记录可见）不阻止编辑。
- 金额按原币种 ISO 小数位精确校验（不允许舍入/0/科学计数法）；日期 `YYYY-MM-DD`、时间 `HH:mm`，按 Asia/Shanghai 重算毫秒时间戳。
- 备注：保留原 `icost-cli:<request-id>` 标记前缀；传 `--note` 时以标记 + `\n` + 新备注重写。
- 分类：可在同账本或 `--book` 指定账本中按名称/ID 解析；跨账本移动必须显式 `--category` 且类型匹配。
- 账户：目标账户须 status=1、未归档、未隐藏、未标记 noUsedToRecord、币种等于编辑后币种、`preferBookKey` 范围包含目标账本；受保护 PoC 账本保持空账户。
- 币种（v0.5 更新，详见 [V05_CROSS_CURRENCY_RATES](V05_CROSS_CURRENCY_RATES.md)）：`--currency` 可为 106 个支持代码之一；记录可留在不同币种账户上形成跨币种记录，`rates` 按真实账本协议写为 `{"CNY":{<code>:rate}}`（CNY 账户/无账户）或 `{"CNY":{<code>:cnyRate},"<ACCOUNT_CUR>":{<code>:accountRate}}`（非 CNY 账户），CNY→`{"CNY":{"CNY":1}}`；汇率来自显式 `--rate`（1 记录币种 = X 账户币种，无账户时为 CNY）或同一快照最新 CNY `defaultRates`，缺失/不可用返回 `UNSUPPORTED_CURRENCY`，非法/<=0/NaN 返回 `INVALID_RATE`，同币传 `--rate` 返回 `RATE_NOT_APPLICABLE`；`--account` 显式换账户仍要求目标账户币种等于编辑后币种，否则 `ACCOUNT_CURRENCY_MISMATCH`。`--rate` 也可单独用于更新既有跨币种记录的汇率；dry-run 输出 `exchangeRate` 与 `accountImpact`（ROUND_HALF_EVEN 折算与预测余额）。
- 写入字段（`ICRecordModel`）：`price/remark/timestamp/mutipleBookPkey/typePkey/typeIconTitle/typeIconName/accountID/currency/rates` 中实际变化项 + `modifyTp=now` + `syncStatus=0`；`type`、`status` 不变。

### 2.2 `icost record delete <recordId>`

- 范围同上（仅普通 type 0/1 活动记录）。
- 仅写 `status=2`（软删除）、`syncStatus=0`、`modifyTp=now`，并锁定其余业务字段与旧 `modifyTp`。
- 开启 iCloud 同步时，iCost 下次启动会物理清除该行，不会复活。关联账户余额由 iCost 启动时重算。

### 2.3 `icost account rename <account> --name <newName>`

- 解析账户后要求 status=1、未归档；名称 trim 后 1..100 字符、无控制字符、不等于现名、不与任何其它账户同名（含隐藏/归档同名）。
- 写入字段（`ICAssetModel`）：`accountName=newName`、`modifyTp=now`、`syncStatus=0`；预期锁包括原名称、price、currency、status、isArchieve、isHidden、noUsedToRecord、accountType、depositType、preferBookKey、modifyTp、syncStatus。
- 若存在活动关联记录（优先非 type=2），同事务对该记录 `price` 做同值写入（`--touch-pKey <id> --touch-field price`）作为刷新触发；无记录时警告并建议 `--restart-app`。touch 不改变业务字段。
- `--restart-app`：在写入前优雅退出正在运行的 iCost，并在结束时以 `/usr/bin/open -g -b com.gostraight.smallAccountBook` 重新启动它（写入成功，或写入失败但曾退出运行中的 App）；App 本来未运行且写入失败时不会启动。重启用于刷新 UI 并让 App 上行同步。

### 2.4 `icost account balance-adjust <account> --to <target>`

- 仅 CNY / USD / HKD（已观察到的真实锚点备注符号 `¥` / `$` / `HK$`）；账户须 status=1、未归档、未隐藏；目标可为 0 或负数，精度按币种 ISO 小数位；目标等于当前 `rawPrice` 返回 `BALANCE_UNCHANGED`；`rawPrice` 不可解析返回 `ACCOUNT_BALANCE_UNREADABLE`；存在未来日期记录（`FUTURE_RECORDS_UNSUPPORTED`）或未来/不早于当前的最新锚点（`ANCHOR_TIME_CONFLICT`）拒绝。
- 备注：目标 ≥0 → `Adjust the amount to ¥1.25`（负数 → `Adjust the debt to $30.15`），与真实 App 锚点一致；`-0` / `-0.0` / `-0.00` 在 `fixed_amount` 与 `_format_remark` 规范化为正零，写入 `Adjust the amount to ¥0.00`。
- 锚点 pKey 由计划 payload 确定性派生（`uuid5` 大写），同一计划的预演与确认显示同一 ID；写入后账户状态变化会派生新 ID，writer 仍拒绝重复 pKey。
- writer 的 `create-balance-anchor` 在同一事务中创建完整 53 字段 `ICRecordModel` 锚点：`type=2, assetUpdateType=0, status=1, syncStatus=0, price=target, currency, accountID, mutipleBookPkey=null, typePkey=null, typeIconTitle/typeIconName='金额调整', remark, timestamp=modifyTp=now, combinationFlag=0, rates=null` 等；同时更新 `ICAssetModel.price=target`（不改账户 modifyTp/syncStatus，与真实远程拉取行为一致）。校验账户存在、活动、币种一致、`--account-expect-price` 锁匹配、pKey 不重复；提交后读回校验锚点字段与账户 price。

## 3. 隔离克隆验证（2026-12-26）

从 live `Data` 的 SHA-256 校验备份复制隔离克隆（`--allow-copy`），逐次 dump 全库（Realm `to_json`）对比：

- record edit：仅目标 `ICRecordModel` 的 `modifyTp/price/remark/syncStatus` 等变化；标记前缀保留。
- record delete：仅 `modifyTp/status 0→2`（及 `syncStatus=0`）。
- account rename + 同值 price touch：仅 `ICAssetModel` 的 `accountName/modifyTp/syncStatus` 变化；被 touch 记录业务字段不变。
- balance-adjust（示例目标 500.5）：仅新增 1 条 `ICRecordModel`（与真实模板仅 pKey/时间/price/remark/syncStatus 不同）+ `ICAssetModel.price` 更新为 500.5。
- record edit 改账户：仅 `accountID/modifyTp/syncStatus`。
- record edit 改币种并换账户（CNY→USD）：仅 `accountID/currency/modifyTp/rates`；rates 为 `{"CNY":{"USD":...},"USD":{"USD":1}}`。
- record edit 跨币种改币种（v0.5，CNY 账户留原账户改 USD / 改回 CNY / 改汇率）：仅 `currency/rates/modifyTp/syncStatus`；rates 按真实协议写 `{"CNY":{"USD":...}}` 或 `{"CNY":{"CNY":1}}`，账户表 0 变化。
- CLI 端到端（隔离克隆）：四项命令 `--confirm` 均 `confirmed`、`readbackVerified=true`、format 23、备份清单逐项相等；最终克隆 diff 仅测试账户、测试记录与锚点。

`tests/test_v04_clone_integration.py`（opt-in，`ICOST_CLONE_REALM` 指向克隆文件，不得是 live 路径）会自动重复此流程；本次运行通过（1 test, OK）。

## 4. 实机验证（sync ON；仅专用测试账户与保护测试账本）

测试环境：iCost 4.7.0；仅使用保护 PoC 账本「Agent CLI 测试」与**专门授权的测试账户「Agent CLI 测试账户」**（CNY，余额 0，pKey `0E5A0000-0000-4000-8000-000000000101`）。**既有真实账户与原有记录未作任何修改**（最终全库 diff 证实）。iCost 的 AX 窗口列表为空且 `screencapture` 无屏幕录制权限，App UI 无法新建账户，故在克隆预演后由 writer 内部 `create-asset` 操作创建测试账户（复制最近真实账户模板字段、`syncStatus=0`，并在同一事务把新 pKey 追加到各 `modelType=0` 的 `ICAssetModelSortModel` 行的 `accountIDs` 二进制 NSKeyedArchiver plist 与 `bookAccountIDsJson` 默认账本列表）；重启 iCost 后 App 接受该账户并把 `syncStatus` 0→1、规范化 `modifyTp/borrowStartTp`，同步基线成立。CLI 不暴露 `create-asset`；该命令只在 `ICOST_WRITER_ENABLE_CREATE_ASSET=1` 的开发构建中编入，生产 `bin/icost-realm-writer` 不包含它（`create-asset` 返回 `unknown command`）。

| 步骤 | 操作 | 结果 | 证据文件（私有目录） |
| --- | --- | --- | --- |
| 基线 | 创建测试账户并启动 iCost | syncStatus 0→1；名称/CNY/price 0 保持 | `live-create-account.json`, `dump-live-after-create-sync.json` |
| 1 | `account rename` → 「Agent CLI 测试账户-改名」，`--restart-app` | confirmed/readbackVerified/format 23；+12s syncStatus 1；+32s 名称保持；无还原 | `live-10-rename-dry.json`, `live-11-rename-confirm.json`, `live-12/13-rename-poll*.json` |
| 2 | `account balance-adjust --to 1.25`，`--restart-app` | 新建锚点 `0E5A0000-0000-4000-8000-000000000501`（type=2/assetUpdateType=0/status=1/syncStatus=0→1，remark `Adjust the amount to ¥1.25`）；账户 price 1.25 保持；无还原 | `live-20-adjust-dry.json`, `live-21-adjust-confirm.json`, `live-22/24/25/26-*.json` |
| 3 | 官方 URL `record add` 在测试账户下记 0.01 CNY（普通账本） | App 重算余额 `1.25 − 0.01 = 1.24`（逐分吻合） | `live-30-record-add.json`, `live-31-record-added.json` |
| 4 | `record edit <id> --clear-account`，`--restart-app` | accountID→null；syncStatus 0→1 并保持；余额重算回 1.25 | `live-40/41/42/44/45-*.json` |
| 5 | `record edit <id> --account <测试账户>`，`--restart-app` | accountID 设回测试账户；syncStatus 0→1 并保持；余额重算 1.24 | `live-50/51/52/54/55-*.json` |
| 6 | `account rename` 改回「Agent CLI 测试账户」（此时存在活动记录，触发同值 touch），`--restart-app` | confirmed；touchRecord 指向测试记录且业务字段/modifyTp 不变；+12s/+27s 名称保持、syncStatus 1 | `live-60-renameback-dry.json`, `live-62/63/64/65-*.json` |
| 7 | `record delete <id>`（软删除测试记录），`--restart-app` | confirmed；+12s 单条查询已无该行（App 物理清除）；余额回 1.25 | `live-70/71/72/73-*.json` |
| 8 | `account balance-adjust --to 0`，`--restart-app` | 新锚点 `0E5A0000-0000-4000-8000-000000000502`（remark `Adjust the amount to ¥0.00`，syncStatus 0→1）；账户 price 0 保持；+20s 无还原 | `live-80/81/82/83/84/85-*.json` |
| 最终 | 恢复干净基线后全库 diff（vs 创建前备份） | 仅新增测试账户 1 行、新增测试账户的 2 条 type=2 历史锚点、各 `modelType=0` 排序行引用/时间更新；其余真实账户与既有记录 0 变化 | `diff-live-final-restored.txt`, `dump-live-final-restored.json` |

清理后测试账户恢复为名称「Agent CLI 测试账户」、CNY、`rawPrice="0"`、syncStatus 1；仅保留两条锚点历史（1.25 与 0，属于测试账户自身历史，App 不接受直接删除 type=2 行）。保护测试账本记录已清空回原 PoC 状态（`0E5A0000-0000-4000-8000-000000000401`）。

另在保护测试账本记录上先前同开同步实测通过：`record edit` 金额/备注（syncStatus 0→1，~12–24s 保持）、`record edit --currency USD`（rates 重写，syncStatus 1 保持）、`record delete`（App 清除行，原 PoC 记录保留）。

## 5. 已知边界与未实机验证项

- **doctor 与克隆**：`doctor` 始终读取 live Realm 的只读副本，不受 `ICOST_REALM_PATH` 影响；克隆测试请用写入命令的 `--dry-run` 查看状态。
- **UI 刷新**：`--restart-app` 确实重启 iCost；本机 System Events 看不到 iCost 窗口内容、Screen Recording 不可用，无法截图证明界面文字刷新。已验证的是 App 重启后读取并接受新状态、把 syncStatus 推回 1、未还原，且全新 Realm 读回一致。建议 Stage 3 在有人工观看或授予权限的环境补一次界面确认。
- **余额公式**：实机只在 CNY 测试账户验证 `anchor − 后续 0.01 支出 = 1.24`、解除绑定/删除后回 1.25、再锚定到 0；USD/HKD 的备注符号与精度按历史真实锚点构造并离线测试，未做实机写入。
- **币种**：实机已额外验证专用测试账户上 CNY 账户记录 `0.01 CNY -> 0.01 USD @ --rate 7.05`（rates `{"CNY":{"USD":0.14184397163120566}}`，App 重算 rawPrice `-0.01 -> -0.07` 与预测一致、syncStatus 0→1、改回 CNY 回 `-0.01`、软删后基线全表 diff 0 变化）及 ROUND_HALF_EVEN 舍入探针；详见 [V05_CROSS_CURRENCY_RATES](V05_CROSS_CURRENCY_RATES.md)。其它 105 种币种、非 CNY 账户实机写入与跨币种统计/预算换算未实机验证；改币种不自动换汇或转账。
- **账户副作用**：balance-adjust 会按 App 语义把锚点作为当前余额起点，历史记录仍保留但不改变当前余额；账户类型非 0/1 或 noUsedToRecord 时返回警告。
- **账户创建**：`create-asset` 仅作本次测试账户创建工具并已在克隆/实机基线验证，不接入 CLI、不在 `writePolicy` 宣传；生产二进制默认不编入（`ICOST_WRITER_ENABLE_CREATE_ASSET=1` 才编译）；账户归档/删除仍不支持。
- **真实数据**：所有私有快照、备份、实验脚本与证据均保存在本机私有目录（不进 Git）；CLI 默认备份在 `~/Library/Application Support/icost-cli/backups/`。

## 6. 测试与交付

- 离线：`python3 -m unittest tests/test_v04.py`（40 项，其中 1 项按 v0.5 更新为跨币种成功断言；v0.5 新增 `tests/test_v05.py` 13 项 + `tests/test_v05_clone_integration.py` 1 项）覆盖：doctor 策略、预演不改状态/不调用 opener、复杂记录拒绝、金额精度、日期时区、币种 rates 与账户约束、账本保护、确认写读回、按旧名称确认改名（BUG-1 回归）、读回目标缺失 pending、APP_RUNNING/quit/restart 触发条件、plan-hash、readback 不匹配 pending、writer 错误、SOURCE_CHANGED、锁冲突、删除、改名矩阵、余额锚点字段/符号/顺序/边界、`-0`/`-0.00` 备注规范化（BUG-2 回归）、确定性锚点 pKey、app_running fail-closed、备份完整树、live/copy 参数构造、schema 类型 flags。
- Node：`node --test tests/test_realm-reader.cjs`（21 项；新增 recordLookup/accountLookup/accountAnchors/currencyRates/writeContext 等 5 项）。
- 克隆集成：`ICOST_CLONE_REALM=<隔离克隆> python3 -m unittest tests/test_v04_clone_integration.py`（覆盖按旧名称确认改名、按新名称改回、确定性锚点 ID、`--to -0` 备注）。
- 全量（v0.5）：`npm run check && npm test`（Python 169 = 原 156 + v0.5 13；Node 21；skill 13）。
- 分支：公开仓库已重建为单提交历史（见 `CHANGELOG.md`），不再保留早期特性分支。

## 7. Stage 3 交接要点

1. 在 `README/CLI_CONTRACT/DATA_SEMANTICS` 与 `icost-finance` skill 中按 v0.4 能力更新对外说明，并同步 Magpie 管理副本（`~/.config/magpie/library/skills/icost-finance`）后再分发。
2. 可考虑把「专用测试账户/保护测试账本」的写入限制做成配置或默认生产护栏（例如仅允许在用户确认后对指定测试账户/账本执行）；当前 CLI 按普通账户/账本提供能力，防误写依赖 dry-run、确认、备份与用户授权。
3. `create-asset` 已从生产二进制移除（仅开发构建 `ICOST_WRITER_ENABLE_CREATE_ASSET=1`）；若要产品化，需单独评审账户排序行更新与同步冲突策略，不直接暴露。
4. 如需 UI 级验证，在授予辅助功能/屏幕录制权限后重跑 rename/balance-adjust 并截图对比；否则维持“Realm 读回 + App 重启接受 + 同步状态”证据口径。
5. 后续若 iCost 升级（app/schema/format 变化），writer 与 reader 会在版本/格式/schema 断言处拒绝，需要重新验证协议后更新常量与测试夹具。
