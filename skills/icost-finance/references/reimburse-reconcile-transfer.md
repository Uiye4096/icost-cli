# 报销、全库对账查重与转账编辑（v0.8）

v0.8 在既有受控 Realm 写入体系下新增三组命令；**所有写操作同样默认 `--dry-run`，确认时传 `--confirm --plan-hash <哈希> [--restart-app]`，未获明确授权不要对真实账本或真实账户写入。**

## 1. 报销台账与核销（`reimburse`）

```text
# 只读台账与明细（自动覆盖全历史，不漏 367 天前记录）
icost reimburse list --status pending --json
icost reimburse show <claimId或记录ID> --json

# 新建待报销（type=4, cST=0）
icost reimburse create --book '<账本>' --category '<支出分类>' --amount 100 --account '<付款账户>' --date 2026-12-26 --time 12:00 --note '差旅' --dry-run --json

# 核销待报销（支持全额 / 部分自付 / 部分留待报销 --stay-pending / 超额报销）
icost reimburse settle <记录ID或claimId> --to-account '<入账账户>' --dry-run --json
icost reimburse settle <记录ID或claimId> --to-account '<入账账户>' --amount 80 --dry-run --json
icost reimburse settle <记录ID或claimId> --to-account '<入账账户>' --amount 80 --stay-pending --dry-run --json
icost reimburse settle <记录ID或claimId> --to-account '<入账账户>' --amount 120 --dry-run --json

# 整组原子软删（不可单删组内某一条）
icost reimburse delete <claimId或记录ID> --dry-run --json
```

- 识别全部分类：`pending` `(4,0)`、`in_flight` `(4,1)`、`settled_full/batch`、部分 `settled_partial`（生成 `(0,3)` 自付支出）、超额 `settled_excess`（生成 `(4,4)` 超额收入）、取消残留 `cancelled_like` `(0,0)`。
- 核销后原账户不再二次扣款（`cST=0/1` 已扣全额），入账账户按实收金额 `+settle_amount`；`reimburse delete` 会原子软删整组记录并回补/冲回双方余额。

## 2. 只读全库对账与查重（`reconcile` / `dedupe`）

```text
# 全库余额公式复算 + 关联完整性审计（纯只读）
icost reconcile --json
icost reconcile --account '<账户>' --stale-claim-days 30 --include-monthly --json

# 疑似重复扫描（默认 ±120 秒 + 同金额/币种/账户；纯只读，绝不自动删除）
icost dedupe --window 120 --json
icost dedupe --window 120 --same-category --no-transfers --json
```

- `reconcile` 会校验每个账户最新 `type=2` 锚点及后续全类型 delta，同时报告悬空报销/退款/手续费/标签/孤儿分类与组合单 `combinationFlag=1` 防双计提示。
- `dedupe` 仅输出候选清单供用户核对，发现重复后再由用户确认决定是否走 `record delete` / `transfer delete` / `reimburse delete`。

## 3. 简单转账编辑与软删（`transfer edit` / `transfer delete`）

```text
icost transfer edit <转账记录ID> --amount 150 --from-account '<转出>' --to-account '<转入>' --note '备注' --date 2026-12-26 --time 14:30 --dry-run --json
icost transfer delete <转账记录ID> --dry-run --json
```

- 仅允许同币种、无手续费/优惠/退款/报销/分期/组合关联的 `type=3, transferType=0` 普通转账。
- 带手续费（`transferType=1`）、分期（`transferType=4/6`）或跨币种转账会拒绝并返回 `UNSUPPORTED_TRANSFER_TYPE`；关联储蓄计划或借还账户的转账拒绝并返回 `TRANSFER_LINKED_TO_SAVING` / `TRANSFER_LINKED_TO_DEBT`（请改用 `saving` / `debt` 命令）。
