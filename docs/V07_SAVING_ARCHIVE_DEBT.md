# icost-cli v0.7：储蓄计划 / 账户归档删除 / 借入借出

适用于 iCost 4.7.0 / Realm 文件格式 23 / schema 25101000101。全部写命令延续 v0.4–v0.6 契约：默认 `--dry-run`，显式 `--confirm`（推荐加 `--plan-hash`、`--restart-app`）通过 `bin/icost-realm-writer tx` 单事务提交；写前自动全量备份 `Data` 并校验 SHA-256 清单、禁用格式升级、事务内字段锁与整文件哈希锁、写后全新快照读回验证。

---

## 1. 储蓄计划（`saving` / `savings`）

### 1.1 协议与静态/实机确认

表：`ICSavingRecordModel`（24 字段）。由 iCost 4.7.0 arm64 二进制反汇编与实机验证共同确认：

| 字段 | 协议值 |
|---|---|
| `pKey` | 大写 UUID（默认确定性 `uuid5` 派生，可用 `--id` 指定） |
| `planType` | `0`=fixed（定额），`1`=flex（灵活），`2`=52w（52周），`3`=365d（365天） |
| `cycleType` | `0`=day，`1`=week，`2`=month，`3`=year；52w 固定 `1`，365d 固定 `0`，flex 写 `0` |
| `continuousTime` | fixed 为期数整数字符串（`1..3650`）；52w 为 `"52"`；365d 为 `"365"`；flex 为 `""` |
| `startTp` / `endTp` | Unix 毫秒（Asia/Shanghai）。52w 由 `0x100762db8` 确认为 `start + 364 天`；365d 由 `0x10076316c` 确认为 `start + 1 年`；fixed 为 `start + duration * cycle`；flex 为用户指定 `--end-date` |
| `depositPrice` / `deltaPrice` / `targetPrice` / `startPrice` | 金额均为按币种 ISO 精度的十进制字符串；52w/365d 第 `i` 期（从 0 起）= `depositPrice + deltaPrice * i` |
| `clickjs` | JSON 对象，以时间戳字符串（如 `"1798246800000.0"`）为键：`{"price":"10","currency":"CNY","remark":"..."}`；提取时 `price` 带负号 `"-3"`（二进制 `0x100950400` 确认）；最小打卡间隔 60,000 ms（`minDepositInterval`） |
| `savedPrice` | `clickjs` 所有条目 `price` 的代数和（二进制 `0x100950644..0x100950878` 确认；不含 `startPrice`） |
| `relatedJson` | JSON 对象 `{"<tsKey>": "<ICRecordModel.pKey>"}`，将存入/提取关联到 `type=3` 转账记录 |
| `enableTransfer` | bool；若为 `true`，`deposit`/`withdraw` 要求 `--from-account` 与 `--to-account` 或显式 `--no-transfer` |
| `status` / `isArchived` | `0`=活动，`2`=软删除（开同步时 iCost 下次启动物理清除）；归档写 `isArchived=true` |

当 `deposit`/`withdraw` 联动创建转账记录时（`ICRecordModel`）：
- 二进制 `0x100950c2c` 确认写入 `ICRecordModel.price` 前会剥离 `"-"`，因此 `ICRecordModel.price` 始终为**正数**；
- 写入 `type=3, transferType=0, status=1, syncStatus=0, typeIconName="转账", typeIconTitle="转账", rates={"<CUR>":{"<CUR>":1}}, mutipleBookPkey=<bookId>, fromAccountID=<from>, toAccountID=<to>`；
- `ICAssetModel.price` 不由直写手动修改，iCost 启动后通过记录监听自动重算两端账户余额（实机已确认）。

### 1.2 命令面

- 只读：`saving list [--type fixed|flex|52w|365d] [--archived] [--all]`、`saving show <NAME_OR_ID>`（展示计划进度、明细条目、`relatedJson` 转账信息及 52w/365d 下一期建议金额）。
- 创建：`saving create --name N --type fixed|flex|52w|365d [--currency CNY] [--amount X] [--target T] [--delta D] [--start-amount S] [--cycle day|week|month|year] [--duration N] [--start-date YYYY-MM-DD] [--end-date YYYY-MM-DD] [--icon finance_1] [--style 0|3] [--color #RRGGBB] [--enable-transfer] [--id UUID]`。
- 存入/提取：`saving deposit|withdraw <PLAN> [--amount X] [--date YYYY-MM-DD] [--time HH:mm] [--note S] [--from-account A --to-account B --book BOOK | --no-transfer]`（52w/365d 存入可省略 `--amount` 自动取下一期金额；提取禁止超额 `savedPrice`）。
- 归档/删除：`saving archive|unarchive <PLAN>`、`saving delete <PLAN> [--keep-records | --delete-records]`（若有关联活动 `type=3` 记录，必须二选一；`--delete-records` 同事务将关联转账软删 `status=2`）。

---

## 2. 账户归档 / 取消归档 / 删除（`account archive|unarchive|delete`）

### 2.1 协议与二进制依据

- 归档（`0x1004214f0..0x100421520` `archieveAsset:notCount:`）：
  - 写 `isArchieve = true`、`modifyTp = now`、`syncStatus = 0`；
  - 当 `isHidden == false`（常规账户）：`--no-count` 写 `isNoCount = true`，`--count` 写 `isNoCount = false`；
  - 当 `isHidden == true`（隐藏账户）：iCost 对隐藏账户使用反向极性 `isHiddenCount = !notCount`（`--no-count` 写 `isHiddenCount = false`，`--count` 写 `isHiddenCount = true`），不改 `isNoCount`。
- 取消归档（`0x100421688` `unArchieveAsset:`）：写 `isArchieve = false`；可选 `--count` 清除不计入标记。
- 删除（`0x100240b78..0x100240f58` `removeAsset:deleteRecords:`）：
  - iCost 底层对 `ICAssetModel` 使用 `removeRecord:` 软删除（`status=2, syncStatus=0, modifyTp=now`），并在开同步时于下次启动物理清除；
  - CLI 强护栏：
    1. 仅允许 `status == 1` 且 `rawPrice == 0` 的零余额账户（非零余额拒绝 `ACCOUNT_NONZERO_BALANCE`）；
    2. 若被 `PSRegularAccountingModel` 定期/分期模板引用，拒绝 `ACCOUNT_IN_USE_TEMPLATE`；
    3. 若仍有活动关联记录且未传 `--keep-records`，拒绝 `ACCOUNT_IN_USE`；
    4. 借入/借出账户（`accountType=2`）或任何含转账/锚点/报销/手续费/优惠记录拒绝 `--keep-records`（`ACCOUNT_IN_USE_COMPLEX`）；仅允许拆解普通 `type=0/1` 记录（同事务置 `accountID=null, modifyTp=now, syncStatus=0`）；
    5. 同事务从全部 `modelType=0` `ICAssetSortModel` 行的 `accountIDs`（并紧凑重建 NSKeyedArchiver `$objects`，不留孤儿字符串）与 `bookAccountIDsJson` 中移除该账户 `pKey`。

---

## 3. 借入与借出（`debt` / `debts`）

### 3.1 协议

由真实应用数据库中的借还账户样本、关联记录及 `ICAppendBorrowController` 静态核实：
- `ICAssetModel`：`accountType = 2`，`depositType = 0`（借入，Borrow，余额 `<= 0`，负值表示尚欠）或 `1`（借出，Lend，余额 `>= 0`，正值表示应收），`classifyName` 为 `"借入"` / `"借出"`，`borrowStartTp`（首笔借入/借出时间），`borrowEndTp`（结清时间，未结清为 `0`）。
- 借还流水：标准 `ICRecordModel(type=3, transferType=0, status=1, syncStatus=0, mutipleBookPkey=null, typePkey=null, typeIconName="转账", typeIconTitle="转账")`，`price` 始终为正数：
  - `borrow`（借入）：`from=借入账户, to=收款账户`，借入余额 `-amt`、收款账户 `+amt`；
  - `repay`（还款）：`from=付款账户, to=借入账户`，借入余额 `+amt`、付款账户 `-amt`，结清到 `0` 时置 `borrowEndTp`；
  - `lend`（借出）：`from=付款账户, to=借出账户`，借出余额 `+amt`、付款账户 `-amt`；
  - `collect`（收回）：`from=借出账户, to=收款账户`，借出余额 `-amt`、收款账户 `+amt`，结清到 `0` 时置 `borrowEndTp`；
  - 若已结清账户再次借入/借出，重置 `borrowEndTp = 0.0`。
- 同事务更新两端 `ICAssetModel.price` 与 `ICRecordModel`，防止读回/离线阶段余额视图不一致。

### 3.2 命令面

- 只读：`debt list [--kind all|borrow|lend] [--status all|open|settled] [--all]`、`debt show <NAME_OR_ID> [--kind borrow|lend]`（支持用 `--kind` 区分同名的借入/借出账户）。
- 写入：`debt create --name N --kind borrow|lend [--currency CNY] [--remark S] [--color C] [--group G|--no-group] [--id UUID]`、`debt borrow|repay|lend|collect <DEBT> --account <COUNTERPARTY> --amount X [--date YYYY-MM-DD] [--time HH:mm] [--note S] [--book BOOK]`。

---

## 4. 隔离克隆与实机 iCloud 同步验证

### 4.1 隔离克隆集成（`tests/test_v07_clone_integration.py`）

在 live 副本上验证 4 个端到端场景（Saving 全 4 种模式创建/存取/转账/归档/删除 `--delete-records`；账户归档/取消归档/零余额删除与排序 plist 紧凑清理/非零余额拦截；借入借出创建与双向借还；writer 负向守卫 `status=0` 拦截与非转账 `ICRecordModel` 创建拦截），全表 diff 仅预期行变化。

### 4.2 实机同步验证（2026-12-26，iCost 4.7.0，iCloud 同步开启）

仅使用专用测试账户「Agent CLI 测试账户」及临时 `CLI-LIVE-*` 实体；**既有真实账本、真实账户与原有记录零修改**（全库 diff 证实）。

- **账户归档/删除**：`Agent CLI 测试账户` `archive --no-count` → `syncStatus=1` → `unarchive --count` → `syncStatus=1`；临时零余额账户 `CLI-LIVE-DEL-TEST` / `CLI-LIVE-SAV-AUX` / `CLI-LIVE-COMPACT-TEST` 创建 → `syncStatus=1` → `account delete` 后 App 清除行、3 条 `modelType=0` 排序行 `$objects` 与 `bookAccountIDsJson` 恢复基线、`syncStatus=1`，二次显式重启无复活。
- **Saving**：4 种模式 `CLI-LIVE-SAV-FIXED/FLEX/52W/365D` 均达 `syncStatus=1`；Fixed 联动转账存入 10（`CLI-LIVE-SAV-AUX` `-10`、`Agent CLI 测试账户` `+10`，`syncStatus=1`）→ 提取 3（`--no-transfer`，`savedPrice="7"`）；52w 自动周期存入 5；Flex 归档/取消归档；全部删除（Fixed 带 `--delete-records`）后两端账户余额重算回 `"0"`，Saving 归零，重启无复活。
- **Debt**：临时 `CLI-LIVE-借入` / `CLI-LIVE-借出` 创建 → `borrow 20`（`-20` / `+20`）→ `repay 20`（`0` / `0`，`borrowEndTp>0`）→ `lend 15`（`+15` / `-15`）→ `collect 15`（`0` / `0`，`borrowEndTp>0`），全部 `syncStatus=1`；清理后无残留、无复活。
- 最终 26 表全库 diff（`baseline-dump.json` vs `final2-dump.json`）：仅 `Agent CLI 测试账户` `modifyTp`、3 条排序行时间戳/`$objects` 紧凑化（列表值与 `bookAccountIDsJson` 与基线逐项一致）及 `ICCurrencyModel` 后台汇率刷新；其余全库 0 差异。

---

## 5. 已知限制（诚实边界）

- `saving withdraw` 仅离线/克隆与 `--no-transfer` 实机验证，带联动转账的提取与 `saving delete --keep-records` 仅克隆/单元测试覆盖；无 UI 截图权限（通过 Realm 新鲜读回与重启后 `syncStatus=1` 验收）。
- `account delete --keep-records` 仅克隆/单元测试覆盖，未在 live 拆解真实记录；禁止对借入/借出及含复杂记录的账户使用 `--keep-records`。
- 隐藏账户归档的 `isHiddenCount` 极性经二进制反汇编与单元测试确认，未在 live 创建隐藏账户实测。
- `saving` 与 `debt` 同币转账要求两端币种一致，不提供跨币种自动换汇。
