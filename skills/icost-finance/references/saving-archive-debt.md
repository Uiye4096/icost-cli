# 储蓄计划、账户归档/删除与借入借出（v0.7）

准确命令与参数以 `docs/CLI_CONTRACT.md`、`docs/V07_SAVING_ARCHIVE_DEBT.md` 和 `--help` 为准。所有写命令默认 `--dry-run`，确认时加 `--plan-hash ... --confirm`（建议加 `--restart-app`）。**未获用户明确授权前，绝不改动真实账户、借还人或创建/删除真实储蓄计划**。

## 储蓄计划（Saving）

- 查询：`saving list [--type fixed|flex|52w|365d] [--archived] [--all]`、`saving show <PLAN>`。
- 创建：`saving create --name N --type fixed|flex|52w|365d ...`：
  - `fixed`：必填 `--amount`、`--cycle day|week|month|year`、`--duration N`；
  - `flex`：必填 `--target`、`--end-date YYYY-MM-DD`；
  - `52w` / `365d`：必填首笔 `--amount`、可选 `--delta`；
  - 可选 `--start-amount`、`--start-date`、`--icon`/`--style`/`--color`（走离线图标库，拒绝 emoji）、`--enable-transfer`。
- 存入 / 提取：`saving deposit|withdraw <PLAN> [--amount X] [--date YYYY-MM-DD] [--time HH:mm] [--note S]`。
  - 若计划开启 `enableTransfer=true`，必须同时传 `--from-account A --to-account B`（同币）或显式 `--no-transfer`。
  - `52w` / `365d` 存入可省略 `--amount`，按 `first + delta * count` 自动计算下一期金额。
  - 同计划两次操作间隔须 >= 1 分钟；提取金额不得超过当前 `savedPrice`。
- 归档 / 删除：`saving archive|unarchive <PLAN>`；`saving delete <PLAN> [--keep-records | --delete-records]`（有关联 `type=3` 转账时必须明确二选一）。

## 账户归档与删除

- `account archive <ACCOUNT> [--no-count | --count]`、`account unarchive <ACCOUNT> [--count]`：软状态切换（`isArchieve` 与 `isNoCount`/`isHiddenCount`），保留历史与账户本身，推荐优先于删除。
- `account delete <ACCOUNT> [--keep-records]`：
  - 强护栏：仅允许 `status=1` 且**余额必须为 `0`**、无定期/分期模板引用的账户；
  - 存在活动记录时默认拒绝，仅普通 `type=0/1` 记录可显式传 `--keep-records` 拆解（`accountID=null`）；借入/借出及含转账/锚点/报销/手续费/优惠的账户禁止 `--keep-records`；
  - 软删设置 `status=2` 并在同事务清理所有 `modelType=0` 排序行，不可通过 CLI 撤销，执行前须向用户确认。

## 借入与借出（Debt）

- 查询：`debt list [--kind all|borrow|lend] [--status all|open|settled] [--all]`、`debt show <DEBT> [--kind borrow|lend]`（同名借入与借出用 `--kind` 区分）。
- 创建：`debt create --name 对方名称 --kind borrow|lend [--currency CNY] [--remark S]`。
- 借还记账：`debt borrow|repay|lend|collect <DEBT> --account <资金账户> --amount X [--date YYYY-MM-DD] [--time HH:mm] [--note S]`。
  - `borrow`/`repay` 仅限 `kind=borrow` 账户；`lend`/`collect` 仅限 `kind=lend` 账户；
  - 每次操作在单事务生成 `type=3, transferType=0` 转账并更新两端 `rawPrice`（还清/收回归零时自动写入 `borrowEndTp`）。
