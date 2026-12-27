# icost-cli v0.8：报销台账与核销 / 全库余额对账与查重 / 简单转账编辑与软删

适用于 iCost 4.7.0 / Realm 文件格式 23 / schema 25101000101。全部写命令延续 v0.4–v0.7 契约：默认 `--dry-run`，显式 `--confirm`（推荐 `--plan-hash`、`--restart-app`）通过 `bin/icost-realm-writer tx` 单事务提交；写前自动全量备份 `Data` 并校验 SHA-256 清单、禁用格式升级、事务内字段锁与整文件哈希锁、写后全新快照读回验证。

---

## 1. 报销台账与核销（`reimburse`）

### 1.1 协议与二进制验证

结合真实应用数据库中的 `claimId` 组样本与 iCost 4.7.0 二进制反汇编（`ICRecordClaimManager` `hanleSingleRecordClaimToAsset:` / `setNetPrice:` / `ICAssetDataManager` `assetPrice_append*`）核实：

- **6 种组形态（按 `(type, claimStatusType)` 归类）**：
  - `pending`: `[(4, 0)]` — 待报销，账户扣除原支出（`accountID -= price`），不计入支出统计；
  - `in_flight`: `[(4, 1) × N]` — 已发起未回款；
  - `settled_full` / `settled_batch`: `[(4, 1) × N, (4, 2)]` — 全额/批量报销；
  - `settled_partial`: `[(0, 3), (4, 1) × N, (4, 2)]` — 部分报销（自付余额 `(0, 3)` 计入支出统计）；
  - `settled_excess` / `settled_batch_excess`: `[(4, 1) × N, (4, 2), (4, 4)]` — 超额报销（超额收入 `(4, 4)` 计入收入统计）；
  - `cancelled_like`: `[(0, 0)]` — 普通支出但保留 `claimId`（取消报销残留）。
- **核销账户余额联动（iCost 4.7.0 二进制与实机同步双重确认）**：
  - `cST=0` / `cST=1`：`accountID -= orig.price`；
  - `cST=2`（`accountID=null`, `typeIconTitle=typeIconName="报销入账"`, `remark=orig.typePkey`）：`toAccountID += settle_amount`（`fromAccountID` 不再重复扣款）；
  - `cST=3`（`type=0`, `timestamp = orig.timestamp + 1 ms`）：余额不再重复扣除（`cST=1` 已扣全额），但计入月度支出统计；
  - `cST=4`（`accountID=toAccountID`, `typeIconTitle="报销收入"`, `typeIconName="报销"`, `timestamp = receipt_ts + 1 ms`）：余额不再重复加款（`cST=2` 已入账全额 `settle_amount`），但计入月度收入统计；
  - `--stay-pending`（`settle_amount < orig_amount`）：`orig` 改写为 `cST=1, price=settle_amount`（对应 `setNetPrice:`），并生成新的 `(4, 0)` 待报销记录（`price = orig_amount - settle_amount`）。

### 1.2 命令面

- 只读：`reimburse list [--status all|pending|in_flight|settled|cancelled|unknown] [--book B] [--account A] [--from YYYY-MM-DD] [--to YYYY-MM-DD] [--windowed]`、`reimburse show <CLAIM_ID_OR_RECORD_ID> [--windowed]`。
  - 默认走 `fullAudit` 单快照读取全历史（避免 367 天单窗漏历史）；传入 `--windowed` 或仅支持 `finance` 的 reader 时自动按连续 `<=367` 天窗口分窗拉取并按 `pKey` 去重（`finance` 返回完整明细字段，与 `fullAudit` 一致）。
- 写入：
  - `reimburse create --book B --category C --amount X [--account A] [--currency CUR] [--rate R] [--date YYYY-MM-DD] [--time HH:mm] [--note S] [--no-count] [--no-budget] [--tag T] [--tags A,B] [--id UUID] [--claim-id UUID]`
  - `reimburse settle <RECORD_OR_CLAIM_ID> --to-account A [--amount X] [--date YYYY-MM-DD] [--time HH:mm] [--note S] [--stay-pending]`
  - `reimburse delete <RECORD_OR_CLAIM_ID>`（严格校验目标为含 `type=4` 的真实报销组，拒绝普通 `type=0` 支出；原子软删整组活动记录 `status=2, syncStatus=0` 并按各账户最新 `type=2` 锚点逆转锚点后余额）

---

## 2. 只读全库余额对账与查重（`reconcile` / `dedupe`）

### 2.1 `icost reconcile`

- 使用已验证的账户余额公式（`最新 type=2 锚点 + 其后非锚点全类型 delta（含负时间戳 1900-01-01 兜底）+ rates 折算（缺失回退 currencyRates）+ ROUND_HALF_EVEN`）重算全部 `status=1` 账户理论余额并与 `rawPrice` 比对；在真实库的测试副本上**全部活动账户逐分吻合（`mismatchCount == 0`）**。
- 同步扫描并报告 8 类关联完整性问题：
  1. `claims`：缺失 `claimId`、未知形态、等式不闭合、`in_flight` 及超期未回款（`--stale-claim-days`, 默认 30 天）、`cancelled_like`；
  2. `refunds`：悬空 `refundRelatedPkey`、孤儿 `type=5`、`refundPrice` 与退款之和不一致；
  3. `fees`：悬空 `feeRelatedPkey`、孤儿 `transferType=1`、`feePrice` 不一致、`feeInAssetPkey != partner.accountID`；
  4. `tags`：悬空 `tagKeys`（对照 `ICRecordTagModel`）与畸形前缀 `#`；
  5. `categories`：孤儿分类 / 已删分类引用 / 跨账本分类不匹配；
  6. `references`：缺失账本 / 缺失外部账户引用；
  7. `combinations`：识别 `combinationFlag=1` 主单并输出防双计警告及子单闭合校验；
  8. `installments`：对照 `PSRegularAccountingModel` 检查 `installmentPKey` 与 `transferType=4/6`。
- 可选 `--include-monthly` 输出基于 CLI 谓词的月度收支预览（自动跳过 `combinationFlag=1` 主单与 `noCount` 记录，标注非 App 认证）。

### 2.2 `icost dedupe`

- 纯只读扫描疑似重复记录，按 `(type, claimStatusType, normalizedAmount, currency, accountKey[, categoryId])` 分桶并在 `--window`（默认 `120` 秒，范围 `0..86400`）内聚簇；支持 `--book`、`--account`、`--from`/`--to`、`--same-category`、`--no-transfers`。**绝不自动删除**。

---

## 3. 简单转账编辑与软删（`transfer edit` / `transfer delete`）

- 严格限定为活动（`status 0/1`）、同币种、无关联的普通转账（`type=3, transferType=0`）。
- 护栏拒绝：
  - `type != 3` 或 `transferType != 0`（含 `tt=1` 手续费、`tt=4/6` 分期）、跨币种转账、或带手续费/优惠/退款/报销/分期/组合/自动记账指针的转账 → 拒绝并返回 `UNSUPPORTED_TRANSFER_TYPE`（Python 与 C++ writer 均检查 `ICRecordModel` 与两端 `ICAssetModel` 币种/`accountType`）；
  - 关联活跃储蓄计划 `ICSavingRecordModel.relatedJson` → 拒绝 `TRANSFER_LINKED_TO_SAVING`；
  - 关联借入/借出账户（`accountType=2`）→ 拒绝 `TRANSFER_LINKED_TO_DEBT`（Python 与 C++ writer 均拦截）。
- `transfer edit <RECORD_ID>` 支持 `--amount`、`--from-account`、`--to-account`、`--note`（保留 `icost-cli:` 前缀）、`--date`、`--time`、`--book`/`--clear-book`，同事务更新 `ICRecordModel` 并按各账户最新 `type=2` 锚点计算前后余额贡献差来更新 `ICAssetModel.price`（锚点前记录保持 `rawPrice` 不变，跨锚点改期按贡献差调整；等价数值文本如 `100.0` vs `100` 不产生伪变更；读回对 `mutipleBookPkey` 等空串与 `null` 等价归一化）。
- `transfer delete <RECORD_ID>` 同事务置 `status=2, syncStatus=0, modifyTp=now` 并仅逆转位于账户最新 `type=2` 锚点之后的转出/转入 `ICAssetModel.price`。

---

## 4. 隔离克隆与实机 iCloud 同步验证（2026-12-26）

### 4.1 隔离克隆集成（`tests/test_v08_clone_integration.py`）

- 在真实库副本上验证 `reconcile`（全部账户 0 差额）、`dedupe`、`reimburse` 全流程（`create` + `full`/`partial`/`--stay-pending`/`excess` settle + 整组 `delete`，每步后 `reconcile` 含新增测试账户 0 差额）、`transfer edit/delete`（每步后 `reconcile` 0 差额），以及对真实库中手续费/分期/已结清报销的负向拒绝守卫（0 字节变动）。

### 4.2 实机 iCloud 同步验证（iCost 4.7.0，同步开启）

仅在专用测试账本 `Agent CLI 测试` 与专用测试账户 `Agent CLI 测试账户` + 临时辅助账户 `CLI-LIVE-V08-AUX` 上验证；**既有真实账本、真实账户与原有记录零变化**：

- **报销全/部分/超额核销**：`reimburse create`（`syncStatus 0→1`，`-10`）→ `settle full`（原单 `cST=0→1` 与回款 `(4,2)` 均 `syncStatus 0→1`，`CLI-LIVE-V08-AUX +10`，`reconcile` 0 差额）→ `settle partial`（20→12 + 自付 `(0,3)=8`，全部 `syncStatus 1`，`reconcile` 0 差额）→ `settle excess`（15→18.5 + 超额 `(4,4)=3.5`，全部 `syncStatus 1`，`reconcile` 0 差额）→ `reimburse delete` 清理 3 组共 8 条测试记录并被 App 清除，两端余额均回 `0`。
- **转账编辑与软删**：临时创建 `type=3, tt=0` 转账（25）达 `syncStatus=1` → `transfer edit` 换向且改金额为 `40` + 改备注/时间达 `syncStatus=1`（`Agent CLI 测试账户 -40`、`CLI-LIVE-V08-AUX +40`，`reconcile` 0 差额）→ `transfer delete` 被 App 清除、两端回 `0`。
- **清理与二次重启**：`account delete CLI-LIVE-V08-AUX` 清除并经二次重启无复活；最终 26 表全库 diff：`ICAssetModel` 与 `ICRecordModel` 各业务行均与基线逐字节一致，`reconcile` 全部活动账户 0 差额。
