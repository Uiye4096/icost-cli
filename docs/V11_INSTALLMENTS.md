# icost-cli v1.1：消费分期全自动读写与 App 协同协议

适用于 **iCost 4.7.0**（Realm 文件格式 `23` / schema `25101000101`）。v1.1 在 v1.0 全部 25 张 Realm 表覆盖基础上，移除只读占位错误 `INSTALLMENT_WRITE_UNSUPPORTED`，依据 `/Applications/iCost.app/Contents/MacOS/iCost` ARM64 反汇编还原的完整分期与信用额度引擎协议，实现安全、全自动、与 iCost App / CloudKit 协同的消费分期全生命周期管理：

- `installment list / show`
- `installment create`
- `installment edit`
- `installment archive / unarchive`
- `installment delete --delete-records | --keep-records`
- `account delete --delete-anchors`（零余额账户含纯 `type=2` 余额锚点时的守卫清理）
- `reconcile` 同步升级（纳入 `type=3, transferType=5/6` 创建流水、`isOriginInstallment` + `extraPrice`、分期金额数组完整性与信用账户 `installmentPrice` 核算）

---

## 一、ARM64 二进制协议还原（iCost 4.7.0）

| 类 / 方法 | 地址 | 还原协议要点 |
|---|---|---|
| `ICInstallmentEditViewController saveInstallmentAction` | `0x1003ace2c` | 复制/新建 `PSRegularAccountingModel`（`isInstallment=true, type=0, installmentType=0, repeatType=2, interval=0`）；编辑时重置 `pKey` 并保留 `originalInstallmentPkey`，调用 `deleteInstallmentRelatedRecords:` 清理旧流水，设置 `repeatDays`（`NSKeyedArchiver` 0-based `day-1`）、`startTimestamp = dateByAddingMonths(installmentStartTp, ungeneratedCount)`、`handledCount = ungeneratedCount`、`interestFractionDigits`（仅 `installmentFractionDigits==0 && !keepInteger` 时为 `2`，否则 `0`）、执行 `saveInstallmentPrices` 与 `saveWorkingTp`，最后触发 `handleRegularAction`。 |
| `ICInstallmentEditViewController generateInstallmentCreationRecord:` | `0x1003ad4fc` | 创建 `ICRecordModel` 创建流水：支出分期 `type=3, transferType=6, status=1, fromAccountID=installmentAccountId, accountID=nil, toAccountID=nil`；`timestamp = plan.startTimestamp`、`modifyTp = plan.timestamp`、`remark = plan.name`、`typeIconName/Title = "分期创建"`、`totalInstallmentCount = maxCount`、`currentInstallmentIndex = 0`、`isNotCountAsset = (incluedInDebtType == 0)`、`price = (interestIncluedInDebtType == 1 ? ic_installmentRemainingPrice : ic_installmentRemainingPrinciple)`、`rates = nil`。 |
| `PSRegularAccountingModel saveInstallmentPrices` & `interceptionDecimal:maximumFractionDigits:` | `0x100334288` / `0x1003348b8` | 关键枚举验证：`roundType == 0` 对应 `NSNumberFormatterRoundHalfUp`（`6`，四舍五入），`roundType == 1` 对应 `NSNumberFormatterRoundDown`（`2`，向下舍去），`roundType == 2` 对应 `NSNumberFormatterRoundUp`（`3`，向上进位）。`remainderType == 0` 余数补到首期，`1` 补到末期；`deductType == 0` 均分、`1` 利息全归首期、`2` 利息全归末期；`;` 拼接写入 `installmentPrices` / `interestPrices`。 |
| `PSRegularAccountingModel saveWorkingTp` | `0x100333d9c` | 当 `isInstallment == true` 时，`workingTp` 直接设为 `startTimestamp`。 |
| `PSRegularAccountingHelper handleRegularAction` & `handleInstallment:advancedCount:generatedAdvancedRecord:completion:` | `0x1000a9788` / `0x1000adae0` | iCost 启动或进入前台时扫描 `workingTp <= now && handledCount < maxCount && workingTp <= endTimestamp`，按 `installmentStartTp` 逐月推进，逐期生成 `<planId>_principal_N`（`type=0`，若 `isClaim=true` 则 `type=4` 且带 `claimId`、`fromAccountID=installmentAccountId`，`isNotCountAsset = (incluedInDebtType == 1)`）与 `<planId>_interest_N`（`type=3, transferType=4, typeIconName/Title="分期利息"`，`isNotCountAsset = (interestIncluedInDebtType == 1)`），更新 `handledCount += advancedCount` 与 `workingTp = dateByAddingMonths(installmentStartTp, handledCount)`。 |
| `PSRegularAccountingHelper deleteInstallmentPlan:deleteRecords:` | `0x1000af27c` | 查询 `installmentPKey=%@ AND isOriginInstallment == false AND status!=2`，若 `deleteRecords=true` 则软删除 `type == 5` 退款外的所有关联流水并重置 `originRecordId`；随后软删 `PSRegularAccountingModel`（`status=2`）。 |
| `PSRegularAccountingHelper getInstallmentRemainPriceWithAssetId:` & `calculateAvailableCreditWithAssetId:` | `0x1000a8c18` / `0x1000a8ed4` / `0x1000a91dc` | 可用额度 = `debtLimit + price - sum(remainingPrice or remainingInterest)`（按 `incluedInDebtType`、`interestIncluedInDebtType`、`isInterestNotOccupy` 与 `quotaRecoveredAmount` 实时计算）；`ICAssetModel.installmentPrice` 在 Realm 中是缓存展示字段（`ICAssetDetailHeaderView` 打开详情页时按 `getInstallmentRemainPriceWithAssetId:` 在 UI 层比对刷新，App `handleInstallment:` 不自动回写该列，故历史已完结账户可能保留旧缓存值；CLI 写操作主动维护 `ICAssetModel.installmentPrice` 使其与未出账剩余总额一致）。 |

---

## 二、CLI 命令参考

### 1. 创建分期（`installment create`）

```sh
./bin/icost installment create \
  --name '笔记本分期' --amount 3000 --periods 3 --total-interest 90 \
  --account '信用账户' --book '日常' --category '数码' \
  --start-date 2026-12-26 --debt-mode per-period --dry-run --json
```

关键参数与护栏：
- `--account` 必须是活跃信用账户（`accountType=1`），非信用账户拒绝 `ACCOUNT_NOT_CREDIT`；
- `--periods` 限制 `1..480`，`--paid-periods` 限制 `0..periods-1`；
- `--total-interest` 与 `--per-interest` 互斥；
- `--round`：`half-up`（默认，四舍五入 `roundType=0`）、`down`（`roundType=1`）、`up`（`roundType=2`）；
- `--remainder`：`first`（默认，`0`）/ `last`（`1`）；
- `--deduct`：`equal`（默认，`0`）/ `first`（`1`）/ `last`（`2`）；
- `--debt-mode`：`per-period`（每期出账扣余额，`incluedInDebtType=0`，创建流水 `isNotCountAsset=true`）或 `at-creation`（创建时一次性计入欠款，`incluedInDebtType=1`，创建流水 `isNotCountAsset=false`，各期本金 `isNotCountAsset=true`）；
- `--interest-debt-mode`：`per-period`（默认，`0`）或 `at-creation`（`1`，要求 `--debt-mode at-creation`）；
- `--interest-occupies-limit`：置 `isInterestNotOccupy=false`；
- `--claim` / `--no-count` / `--no-budget` / `--tag` / `--tags` / `--note` / `--fraction-digits` / `--keep-integer-interest` / `--quota-recovered`；
- **锚点感知与 `planHash` 稳定**：省略 `--start-date` 时默认取本地当天此刻（确保 `workingTp <= now` 且在同日已有 `type=2` 锚点之后），同时 `planHash` 与确定性 `pKey` 绑定规范日期键与余额变化，避免 `--dry-run` 到 `--confirm` 因毫秒推进触发 `PLAN_CHANGED`。

### 2. 编辑 / 归档 / 删除分期

```sh
# 编辑分期（对齐 ICInstallmentEditViewController.saveInstallmentAction）
./bin/icost installment edit '<计划名或ID>' --amount 60 --per-interest 0.5 --debt-mode at-creation --interest-debt-mode at-creation --dry-run --json

# 归档 / 取消归档
./bin/icost installment archive '<计划名或ID>' --dry-run --json
./bin/icost installment unarchive '<计划名或ID>' --dry-run --json

# 删除分期（必须显式指定 --delete-records 或 --keep-records）
./bin/icost installment delete '<计划名或ID>' --delete-records --dry-run --json
./bin/icost installment delete '<计划名或ID>' --keep-records --dry-run --json
```

硬性护栏：
- `originRecordId` 非空（由既有消费转分期产生）或 `installmentType != 0` 拒绝离线 edit / `--delete-records`；
- 若关联期数含已结算报销（`type=4, claimStatusType != 0`）或退款/手续费/优惠/组合单关联，拒绝 `INSTALLMENT_LINKED_SETTLEMENT`；
- C++ `bin/icost-realm-writer` 在 `tx` 内校验 `PSRegularAccountingModel`（`isInstallment=true`）全字段不变量、`ICRecordModel`（`type=3, transferType=6`）创建流水不变量、`ICAssetModel.installmentPrice` 非负十进制约束，并限制对既有关联记录的修改范围（仅允许软删未结算 `type=0/4` 或 `type=3, tt=4/5/6` 关联行，禁止原地篡改分期计划除 `status=2`/`isArchived` 外的字段）。

---

## 三、隔离克隆与实机开同步验证记录

1. **隔离克隆集成测试**（`tests/test_v11_clone_integration.py`，基于真实 `default.realm` 副本，全程 `reconcile` 0 差额）：
   - `per-period` 创建 → 全表 diff 仅 `PSRegularAccountingModel`、`ICRecordModel`、`ICAssetModel` 3 行变化；
   - `edit` 切换 `at-creation` + `interest-debt-mode at-creation`，校验 `originalInstallmentPKey` 继承、`rawPrice=-61.5`、`installmentPrice=61.5`；
   - `archive` / `unarchive`；
   - 锚前 `at-creation` 创建与 `--keep-records` 删除（不改锚后 `rawPrice`）；
   - `--delete-records` 删除后 `rawPrice` 与 `installmentPrice` 精准归 `0`；
   - 同参数重建防 `DUPLICATE_PKEY` 与 `account delete --delete-anchors` 清理。
2. **专用测试信用账户开 iCloud 同步实机实测**（账户「Agent CLI 测试信用账户」+ 账本「Agent CLI 测试」，不触碰其他既有真实账户与账本）：
   - **per-period 创建（3 期 ¥30.00 + 利息 ¥0.90）+ `--restart-app`**：iCost 启动后 `PSRegularAccountingHelper.handleRegularAction` 自动接手生成第 1 期 `_principal_1`（`type=0, amount=10, isNotCountAsset=false`）与 `_interest_1`（`type=3, tt=4, amount=0.3, isNotCountAsset=false`），`handledCount 0→1`，`rawPrice 0→-10.3`，全部记录 `syncStatus 0→1` 同步上云，`reconcile` 含临时账户 0 差额。
   - **edit 改期为 ¥60.00 + 每期利息 ¥0.50（`at-creation` + 利息 `at-creation`）+ `--restart-app`**：CLI 原子软删旧计划与旧第 1 期流水，新建继承 `originalInstallmentPkey` 的计划及 `61.5` 创建流水；iCost 重启后自动按新计划生成 `isNotCountAsset=true` 的第 1 期流水，无重复扣款，`rawPrice=-61.5`、`syncStatus 0→1`、`reconcile` 0 差额。
   - **delete `--delete-records` + CloudKit 时序观察**：CLI 将计划及关联流水全部软删（`status=2, syncStatus=0`），iCost 重启后将 4 条删除同步至 CloudKit 并物理清理本地行（无复活）；实测中若在 `create` 后 17s 内紧接离线 `delete` 且本地尚未拉回上一轮 CloudKit `fetchChanges` token，iCost 日志显示 `ICRealmDataManager+Cloud.swift addCKRecordWithName` 在删除完成前收到刚上传的旧 `CKRecord` 触发 `beforeAddRemoteModel:` 回放资产余额，因此后续实机验证了 `account balance-adjust --to 0` 归零并通过 `account delete --delete-anchors` 清理临时测试信用账户与两条 `type=2` 锚点，最终全库恢复干净基线（既有账户与历史分期计划、全部真实记录 0 变化，`reconcile` 全部活动账户 0 差额）。
