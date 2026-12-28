# 对账与备份清理（v1.2.0）

本文件说明批量写入后的核验流程、`icost backups list / prune` 的受控清理方式，以及 Agent 必须遵守的备份安全红线。所有命令均可用 `--json` 获取结构化结果；写命令仍遵循默认 `--dry-run`。

> 自 v1.2.3 起，macOS 备份会恢复符号链接自身权限（`os.lchmod`），修复 umask 022 下令 `0700` 符号链接变为 `0755` 而误报 `BACKUP_FAILED` 的问题；若仍遇到该错误，先确认已升级到 v1.2.3+。

## 1. 批量写入后的核验（必做）

每次批量写入（直接 Realm 写入、`batch`、CSV `records import` 等）完成后：

1. 运行只读全库对账，确认没有账户余额差异：

```text
icost reconcile --json
```

关注 `data.summary.accountsMismatched == 0`（以及 `data.balances.mismatchCount == 0`）。若不为 0，停止后续写入，向用户展示差异账户与建议，不要清理备份。

2. 确认写入结果已同步/可读：
   - 直接 Realm 写入返回 `status: "confirmed"` 且 `data.readbackVerified: true`；如使用 `--restart-app`，以实机核验 `syncStatus` 变为 `1`（iCost 重启后同步上行）为准。
   - 官方 URL / CSV 导入返回 `confirmed` 或 `already-recorded`；`pending` 时保留原 `request-id`，不得重发。

3. 核验无误后，**必须主动提醒用户运行 `icost backups prune`** 清理旧的全量 Data 备份快照，避免备份无限增长；若用户已授权清理，按第 3 节执行。

## 2. 查看备份（只读）

```text
icost backups list --json
```

- 备份根目录默认为 `~/Library/Application Support/icost-cli/backups`（可用 `ICOST_BACKUP_DIR` 覆盖）。
- 只列出严格白名单快照：直接子目录、非符号链接、`realpath` 位于备份根目录内、目录名匹配 `realm-YYYYMMDD-HHMMSS-*`、且 `manifest.json` 是合法 JSON 并含 `createdAt` 与 `operation`/`kind`、`sourcePath`/`src`。
- 私有 git bundle（如 `icost-cli-private-history-*.bundle`）、手动文件、符号链接与损坏目录会被**完全忽略**，Agent 不得尝试清理它们。
- 返回 `items`（同 `backups`）按 `createdAt` 倒序，含 `id/name/createdAt/operation/sizeBytes/sizeHuman/path`；汇总 `count`、`totalBytes`、`totalHuman`、`cleanupRecommended`（`count >= 5` 或 `totalBytes >= 300 MB`）、`thresholds`。
- `icost doctor --json` 的 `data.backups` 提供同样的汇总；达到阈值时 `data.backups.hint`、`data.hint`、`data.warnings` 与 `meta.warnings` 会提示运行 `icost backups prune`。
- 所有 `--confirm` 成功写操作返回的 `data.backupSummary` 也给出 `{count,totalBytes,totalHuman,cleanupRecommended}`；仅达到阈值时附带 `data.backupHint`。

## 3. 受控清理（默认 dry-run）

```text
# 默认保留最新 3 份，只预演不删除
icost backups prune --dry-run --json

# 自定义保留份数 / 按天龄 / 全部清理
icost backups prune --keep 5 --dry-run --json
icost backups prune --older-than 30d --dry-run --json
icost backups prune --keep 3 --older-than 30d --dry-run --json   # 取交集：不在最新 3 份内且超过 30 天
icost backups prune --all --dry-run --json                       # 等价 --keep 0，清空全部合法快照

# 核对计划后执行（必须使用 dry-run 返回的 planHash）
icost backups prune --plan-hash <planHash> --confirm --json
```

- 策略互斥：`--all` 不可与 `--keep`/`--older-than` 同时使用；`--keep` 为非负整数；`--older-than` 形如 `30d`。
- dry-run 输出 `toDelete`（名称）/`toDeleteItems`、`toKeep`/`toKeepItems`、`deleteCount`、`keepCount`、`reclaimBytes`、`reclaimHuman`、`healthCheck`、`planHash`。无待删快照时返回 `code: "NO_CHANGE"`、`data.noChange: true`。
- 执行前先向用户展示计划（将删除哪些快照、释放多少空间、健康门禁状态），取得明确授权后再执行 `--confirm`。
- `--confirm` 必须带 `--plan-hash <hash>`；列表在两次调用间发生变化或哈希不符会返回 `PLAN_CHANGED`，此时重新 dry-run 并再次确认，严禁猜测或复用旧哈希。
- **健康门禁**：默认只读调用 `reconcile` 逻辑检查 live `default.realm` 可读且 `accountsMismatched == 0`。失败时返回 `BACKUP_PRUNE_HEALTH_CHECK_FAILED` 并拒绝删除；应提示用户先核查账目，**不要擅自加 `--force`**。仅当用户明确确认风险并授权时才可使用 `--force`。
- 实际删除只针对二次校验通过的白名单快照目录，返回 `deleted`/`deletedItems`/`deletedCount`/`freedBytes`/`freedHuman`/`skipped`/`remainingCount` 等；不会影响私有 git bundle 或任何非白名单内容。

## 4. Agent 流程红线

- 未获用户明确授权，不执行 `icost backups prune --confirm`；`backups list`、`prune --dry-run`、`doctor`、`reconcile` 均为只读。
- 每次批量写入核验通过（`reconcile` 0 mismatch + `syncStatus=1`/读回确认）后，必须主动提醒用户运行 `icost backups prune`，并说明可先 dry-run 预览。
- 不手动删除备份目录中的任何文件；不绕过 CLI 直接 `rm`、移动或修改 `backups/`。
- 备份仍可能包含敏感账目数据，不得上传、提交到 Git 或发送到外部服务。
