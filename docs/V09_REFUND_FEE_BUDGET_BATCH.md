# icost-cli v0.9：退款/优惠/手续费管理 / 预算管理 / 账本管理 / 按批次安全回滚与批量重分类

适用于 iCost 4.7.0 / Realm 文件格式 23 / schema 25101000101。全部写命令延续 v0.4–v0.8 契约：默认 `--dry-run`，显式 `--confirm`（`batch rollback` / `batch edit` 强制要求 `--plan-hash`，其它命令推荐 `--plan-hash` 与 `--restart-app`）通过 `bin/icost-realm-writer` 单事务提交；写前自动全量备份 `Data` 并校验 SHA-256 清单、禁用格式升级、事务内字段锁与整文件哈希锁、写后全新快照读回验证。

---

## 1. 退款 / 优惠 / 手续费管理

### 1.1 退款（`refund list / show / create / delete`）

结合真实应用数据库中的 `type=5` 退款样本与 iCost 4.7.0 二进制反汇编（`ICRecordRefundManager` `refundRecordToAsset:completion:` / `cancelRefundWithRecord:completion:`）核实：

- **协议细节**：
  - 原支出单（`type=0`）：`refundPrice` 保存累计退款金额十进制文本；`refundRelatedPkey` 为共享 UUID（同一原单多次退款时以逗号拼接 `UUID1,UUID2`）；`refundStatusType=0`；原单自身 `price` 不变，原支付账户余额不因退款而扣回。
  - 退款记录（`type=5`, `refundStatusType=0`）：`price` = 本次退款金额、`accountID` = 退款入账账户、`typePkey` = 原单分类、`typeIconTitle="退款入账"`、`typeIconName="退款"`、`mutipleBookPkey` = 原单账本、`refundRelatedPkey` = 本次新建 UUID、`refundRemark` = 退款备注、`rates="{}"`。
  - **锚点感知账户余额联动**：仅当退款时间戳位于入账账户最新 `type=2` 锚点之后（`is_after_anchor`），才在同事务更新入账账户 `ICAssetModel.price`（`create` `+amount`、`delete` `-amount`）；锚点之前保持 `rawPrice` 不变，确保 `reconcile` 全部活动账户 0 差额。
- **命令**：
  - `refund list [--status all|matched|orphan|mismatch] [--book B] [--account A] [--from/--to] [--windowed]`
  - `refund show <RECORD_OR_GROUP_KEY> [--windowed]`
  - `refund create <EXPENSE_ID> [--amount X] [--to-account A] [--date YYYY-MM-DD] [--time HH:mm] [--note S]`
  - `refund delete <REFUND_ID_OR_KEY>`（严格校验目标为 `type=5` 退款记录，拒绝直接传入 `type=0` 原单）

### 1.2 优惠（`record edit --discount / --clear-discount`）

- 已由全库账户余额回归与二进制字符串（`允许记录支出的优惠信息` / `优惠不能超过账单金额`）验证：`discountPrice` 为 `type=0` 支出记录内元数据字段，**不额外参与账户余额计算**。
- `record edit` 新增 `--discount <AMOUNT>`（校验 `>= 0` 且 `<=` 编辑后金额，`0` 等价清空为 `null`）与 `--clear-discount`（两者互斥；仅限 `type=0` 支出记录）；`ensure_simple_record` 允许对无 `discountRelatedPkey` 的 `type=0` 带优惠记录做普通编辑/软删，同时阻止将 `--amount` 改小至低于既有 `discountPrice`。

### 1.3 手续费（`fee list / show / set / delete`）

- 真实应用数据库中的手续费样本与二进制 `addRecord_addNewRecord:` 核实：iCost 手续费伴生记录仅作为 `type=3, transferType=1` 存在，宿主为普通同币 `type=3, transferType=0` 转账：
  - 主转账写 `feePrice`、`feeRelatedPkey`（指向伴生记录 `pKey`）、`feeInAssetPkey`（扣费账户）；
  - 伴生手续费行（`type=3, transferType=1`）写 `price`、`accountID`、`fromAccountID=null`、`toAccountID=null`、`typePkey=null`、`typeIconTitle="转账手续费"`、`typeIconName="转账"`、`timestamp = main.timestamp + 1 ms`。
  - **锚点感知**：仅当手续费记录位于扣费账户最新 `type=2` 锚点之后，才更新 `ICAssetModel.price`。
- **诚实护栏**：普通 `type=0/1` 记录、分期/跨币种/借还/储蓄关联转账均拒绝 `FEE_UNSUPPORTED_RECORD` / `TRANSFER_LINKED_TO_*`。
- **命令**：
  - `fee list [--book B] [--account A] [--from/--to] [--windowed]`、`fee show <TRANSFER_OR_FEE_ID>`
  - `fee set <TRANSFER_ID> --amount X [--account A]`（无手续费时新建并关联；已有手续费时原子改金额/扣费账户）
  - `fee delete <TRANSFER_OR_FEE_ID>`（原子软删 `tt=1` 伴生行、清空主转账指针并逆转锚点后余额）

---

## 2. 预算管理（`budget list / show / set / delete`）

- 基于 `ICBudgetModel`（`status=1` 活动、`status=2` 软删、`budgetType` `0=month / 1=year / 2=week`、`mutipleBookPkey`、`budget`、`categoryBudgets` JSON、`noCountCategory` JSON、`isDefault`）：
  - `budget list [--book B] [--type all|month|year|week] [--year Y] [--month M] [--all]`
  - `budget show [BUDGET_ID] [--book B --type month|year|week --year Y --month M --week W]`
  - `budget set --book B [--type month|year|week] [--year Y] [--month M] [--week W] [--total X] [--category CAT=X ...] [--remove-category CAT ...] [--exclude-category CAT ...] [--include-category CAT ...] [--default | --no-default]`
    - 校验 `总预算 >= 一级未排除分类预算之和` 与 `一级分类预算 >= 其下二级子分类预算之和`（`BUDGET_AMOUNT_CONFLICT`）；传 `--default` 时同事务取消同账本同周期类型下原默认预算的 `isDefault`。
  - `budget delete [BUDGET_ID] [--book B --type ...]`（写 `status=2, syncStatus=0, modifyTp=now`）。

---

## 3. 账本管理（`books list [--all] / books show / book create / rename / archive / unarchive`）

- 基于 `ICMutipleBookModel`（`status=0` 活动、`type=0` 标准账本 / `type=8` 投资账本、`isArchived`、`isDefault`、`iconName="icon_58"`、`iconColorHex="#FAC74E"`）：
  - `books list [--all]`、`books show <BOOK>`：支持查看含归档账本及完整元数据。
  - `book create --name N [--currency CUR] [--icon ICON] [--color HEX] [--style 0|3] [--no-seed-categories] [--id UUID]`：新建账本并默认在同事务从 `presetCategory.plist` 播种 60 个标准收支分类（`ICRecordTypeModelV2`）。
  - `book rename <BOOK> --name NEW_NAME`：校验 1..100 字符、无控制字符、不与现有账本重名。
  - `book archive <BOOK>` / `book unarchive <BOOK>`：归档时阻止归档默认账本（`CANNOT_ARCHIVE_DEFAULT_BOOK`）或最后一个未归档活动账本（`CANNOT_ARCHIVE_LAST_BOOK`）；允许归档含历史记录的非默认账本，原有记录完整保留并可通过 `book unarchive` 恢复。
  - **软删碰撞避让（确定性盐递增）**：`refund create`、`fee set`、`budget set` 与 `book create` 在生成确定性 `pKey`（及 `refundRelatedPkey`）时检查现有记录集合（含 `status=2` 软删行）；若命中已存在行则确定性递增 `attempt` 序号派生新键，确保同一次 `dry-run` → `confirm` 仍绑定同一 `pKey` 且在未 purge 前重设/重建不再报 `DUPLICATE_PKEY`。

---

## 4. 按批次安全回滚与批量重分类（`batch rollback` / `batch edit`）

- **强制确认护栏**：`batch rollback` 与 `batch edit` 传入 `--confirm` 时**必须同时提供 `--plan-hash`**（否则拒绝 `PLAN_HASH_REQUIRED`），常规批大小上限 `50` 条（`--ids-file` 配合 `--book` 或 `--strip-marker` 时提升至 `5000` 条）；每条目标记录必须通过 `ensure_simple_record` 校验为简单 `type=0/1` 活动记录。
- **`batch rollback <BATCH_ID>`**：
  - 按 `icost-cli:import_<batch-id>_rN`、`icost-cli:<batch-id>` 以及本地 `operations.sqlite3` `imports` 清单记录的自定义 `requestId` 检索全部活动记录；
  - 单事务 `tx` 批量软删（`status=2, syncStatus=0, modifyTp=now`）并严格按各账户 `latestAnchorsByAccount` 锚点感知回退锚点后记录的 `ICAssetModel.price`（锚点前记录跳过余额回退）。
- **`batch edit`**：
  - 支持 `--batch-id <ID>` 或 `--ids <ID1,ID2,...>` / `--ids-file <path>` / `--id <ID>`（互斥）；
  - 支持 `--book BOOK`（v1.0.5）：将记录的 `mutipleBookPkey` 迁入目标活动账本（名称/稳定 ID/`default`/`默认账本`，内置默认账本写 `null`）；`--category` 在目标账本解析并同事务更新 `typePkey`/`typeIconTitle`/`typeIconName`；未传 `--category` 时仅当现有分类属于目标账本且活动才可迁移，否则 `BOOK_CATEGORY_MISMATCH`；不改金额/账户/币种/锚点，账户余额不变；受 `ensure_simple_record`、账户 `preferBookKey` 账本范围与保护测试账本无账户护栏约束；
  - 支持 `--category CAT`（要求目标记录同账本且同收支类型；指定 `--book` 时在目标账本解析）、`--append-note TEXT`（保留开头的 `icost-cli:` 请求前缀）、`--strip-marker`、`--add-tag/--remove-tag/--tags/--clear-tags`、`--no-count/--count`、`--no-budget/--budget`；单事务提交并逐行读回校验。

---

## 5. 隔离克隆与实机 iCloud 同步验证（2026-12-26）

- **隔离克隆集成（`tests/test_v09_clone_integration.py`）**：在真实库副本上验证 `budget set/list/delete`、`book create(含 60 预置分类)/rename/archive/unarchive`、锚点前后 `fee set/edit/delete`、锚点前后 `refund create/delete`、`record edit --discount/--clear-discount`、`batch edit --ids/--batch-id` 与锚点感知 `batch rollback`（每步均校验 `reconcile` 0 差额与全表 diff）。
- **实机 iCloud 同步验证（iCost 4.7.0，同步开启）**：仅限专用测试账本 `Agent CLI 测试`、专用测试账户 `Agent CLI 测试账户` 与临时实体，测后全部清理：
  - `budget set`（`500 -> 650`，`syncStatus 0→1`）→ `budget delete`（应用清除，0 残留）；
  - `book create/rename/archive/unarchive`（临时账本 `CLI-LIVE-V09-BOOK` → `CLI-LIVE-V09-BOOK-R`，每步 `syncStatus 0→1`）→ 清理归零；
  - `record edit --discount 3.5`（`syncStatus 0→1`）→ `--clear-discount`；
  - `refund create`（12 元进 `Agent CLI 测试账户`，`rawPrice 0→12`，`syncStatus 0→1`，`reconcile` 0 差额）→ `refund delete`（`rawPrice 12→0`）；
  - `fee set`（1.5 元扣 `Agent CLI 测试账户`，`8.5`，`syncStatus 0→1`，`reconcile` 含临时账户 0 差额）→ `fee delete` → 清理转账与临时账户；
  - `batch edit --batch-id v09live`（`syncStatus 0→1`）→ `batch rollback v09live`（2 条记录全部清除）。
  - 最终全库 26 表 diff：`ICAssetModel`、`ICRecordModel`、`ICMutipleBookModel`、`ICBudgetModel` 各业务行均与基线逐字节一致，`reconcile` 全部活动账户 0 差额。
