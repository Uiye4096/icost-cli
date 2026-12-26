# 标签、分类与账户管理（v0.6）

准确命令与参数以 `docs/CLI_CONTRACT.md`、`docs/V06_TAGS_CATEGORIES_ACCOUNTS.md` 和 `--help` 为准。所有写命令先 `--dry-run`，核对 `changes/warnings/planHash` 后 `--plan-hash ... --confirm`（必要时 `--restart-app`）；CLI 自动做全量备份、乐观锁与新鲜读回。**对真实账户/账本/记录执行直接写入前必须取得用户明确授权**；标签硬删、分类删除、账户排序等影响范围较大的操作要单独说明后果并确认。

## 标签与分组

- 查询：`tags list [--all] [--group G]`、`tags show TAG`、`tags groups` / `tag-groups list`、`tags audit`（先看总数、悬空引用、重复/前导 `#` 等异常）。
- 常用写入：`tag create --name X [--color '#RRGGBB'] [--group G]`、`tag rename`、`tag set-color`、`tag archive/unarchive`、`tag move-group ... --position N`、`tag reorder --group G --order 'A,B,C'`（必须完整排列）、`tag-group create/rename/archive/reorder`。
- 给记录加/移标签：
  - `record edit <ID> --add-tag 名称 [--add-tag ...]` / `--remove-tag 名称` / `--tags A,B`（整体替换）/ `--clear-tags`；最多 8 个。重复添加是 no-op，悬空 token 默认保留并警告；要清理悬空引用用 `--remove-tag-key <UUID>`。
  - `record add ... --tag 名称` 走官方 URL，标签名含 `#` 会被拒绝，需改用 `record edit --add-tag`。
- `tag delete TAG --force --strip-records|--leave-dangling` 是**物理删除**且不可由 CLI 撤销（有完整备份）。默认建议 `tag archive`；只有用户明确要求删除时才做。`--strip-records` 同事务清理引用记录，`--leave-dangling` 只删标签、记录保留悬空 pKey（`tags audit` 会显示）。
- `tag-group delete GROUP --force [--move-tags-to G]` 会把成员移回默认组或指定组；删除前说明成员去向。

## 记录标记与地址

- `record edit <ID> --no-count/--count`：是否排除出收支统计；`--no-budget/--budget`：是否排除出预算。两对各自互斥。
- `record edit <ID> --location 完整地名 --location-short 短名 --lat 30.6570 --lng 104.0657`（lat/lng 必须成对），`--clear-location` 清空三项。不要编造未给出的坐标；只给地点名时不要自行补经纬度。

## 分类与图标

- 离线图标目录：`categories icons [--style all|plain|color|emoji|preset] [--search 词] [--group 组] [--limit N] [--offset N]`；注意读取筛选参数是 `--style`（不是 `--type`）。写分类时 `iconStyle 0` 用 plain 名（如 `digital_1`），`iconStyle 3` 用 `color_*` 名并配 `--color '#RRGGBB'`；emoji 只读，写入会被拒绝。
- `category create --book B --name N --icon digital_1 [--parent 父分类]`；`category edit C ... [--sync-records]`（改名/图标时若用户同意同步已有记录，加 `--sync-records` 同事务重标记录 triple）。
- `category batch-icon --plan 文件.json|.csv`：先准备文件（键/列 `id/title/book/type/parent/icon/style/color`），预演会报告每行变化与跳过项；整批一次确认。
- `category reorder --book B --parent top|父分类 --type 0|1 --order '完整同级顺序'`：顺序必须覆盖该层级全部活跃分类。
- `category archive C [--include-children]` / `unarchive C`；`category delete C --migrate-to 目标分类`：软删除（`isDeleted=true`，不是 `status=2`）。有活动记录时必须先把记录迁到目标分类（同事务）；有活动子分类、模板、预算引用或全局默认分类时 CLI 拒绝，先解决引用。删除前告诉用户记录会迁到哪个分类。

## 账户

- 离线目录：`accounts logos [--search 词]`（银行名 + 账户 logo）、`accounts groups`。
- `account set-logo <账户> --logo 银行或资产名 --color '#RRGGBB'`（清空颜色用 `--clear-color`；借入/借出仅贷款类账户可用）。
- `account move-group <账户> --group 分组名|--none`。
- `account reorder --book default|账本 --order 'ID1,ID2,...'`（只重排某账本列表）或 `--order '全部账户完整排列'`（全局）；排序前先取当前顺序，确认是完整排列。全局模式会按同一顺序覆盖所有排序行及全部账本列表原有的相对顺序（不同列表原本顺序可能不同），不可无损逆回，恢复只能靠写前备份；通常优先用 `--book` 只调单个账本。
- `account create` 可建账户并在所有排序行追加 pKey；`account archive / unarchive / delete` 已在 v0.7 开放（详见 [储蓄、归档与借还](saving-archive-debt.md)），其中 `account delete` 严格要求零余额且无模板/无复杂记录。
