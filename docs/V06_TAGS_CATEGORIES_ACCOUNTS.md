# v0.6 Tag / 分类 / 账户管理（协议、安全边界与实机验证）

适用于 iCost 4.7.0、Realm 文件格式 23、schema `25101000101`。实现位于 `src/icost_tags.py`、`src/icost_categories.py`、`src/icost_accounts.py`、`src/icost_catalog.py`、`src/icost_realm.py`、`src/icost_requests.py`、`src/realm-reader.cjs`，写入由 `bin/icost-realm-writer`（Realm Core 13.22.0 Object Store C API）执行。所有写命令默认 `--dry-run`，显式 `--confirm`（可选 `--plan-hash`）才写入；确认前做整目录完整备份 + SHA-256 清单、整文件 SHA-256 与字段级乐观锁、格式 23/schema 断言、单事务提交与全新快照读回核对；iCost 运行中返回 `APP_RUNNING`（可用 `--quit-app` / `--restart-app`）。所有写入都不打开 URL。

## 1. Tag / Tag 分组

### 读取

| 命令 | 说明 |
| --- | --- |
| `tags list [--all] [--group G]` | 活跃标签（默认）或全部；含分组信息、颜色、序号、使用次数 |
| `tags show TAG` | 按精确标题或 ID 查看单个标签及使用记录摘要 |
| `tags groups` / `tag-groups list` | 分组与成员数 |
| `tags audit` | 全库审计：总数/活跃/归档、未分组、带标签记录、多标签记录、`#` 前缀记录、malformed、悬空 pKey 与受影响记录数 |

只读命令走 `src/realm-reader.cjs` 的只读快照，不改动 Realm，不启动 App。

### 写入（单事务 `tx`，`ICRecordTagModel` / `ICRecordTagGroupModel`）

- `tag create --name TITLE [--group G] [--color #RRGGBB|#AARRGGBB] [--id UUID] [--position N|--after TAG|--before TAG]`
- `tag rename TAG --name TITLE`
- `tag set-color TAG --color COLOR | --none`
- `tag archive TAG` / `tag unarchive TAG`
- `tag move-group TAG --group G | --none [--position N|--after TAG|--before TAG]`
- `tag reorder [--group G | --ungrouped] --order TAG1,TAG2,...`（必须为该范围内活跃标签的完整排列）
- `tag-group create --name TITLE [--index N|--after G] [--id UUID]`
- `tag-group rename / archive / unarchive / reorder / delete`
- `tag delete TAG --force (--strip-records | --leave-dangling)`：**物理删除**标签行。`--force` 必填，且 `--strip-records` / `--leave-dangling` 必须二选一；超过 5000 条引用记录返回 `TAG_TOO_MANY_RECORDS`。`--strip-records` 同事务移除引用记录 `tagKeys` 中的该 pKey（清理前导 `#`、更新 `modifyTp/syncStatus`）；`--leave-dangling` 完全不动记录（只删标签行）。归档仍是更安全的默认替代。
- `tag-group delete GROUP --force [--move-tags-to GROUP]`：同事务删除分组并把成员标签移回默认组（`groupId=null`）或指定组。

Tag 默认颜色沿用 App 存储；颜色只接受 `#RRGGBB` / `#AARRGGBB`；pKey 大写 UUID，未传 `--id` 时由名称确定性派生（`uuid5('icost-cli:tag:', ...)`），预演与确认 ID 一致。新标签 `timestamp` 沿用 App 约定（与 `modifyTp` 一致），`status=0`、`syncStatus=0`、`isArchived=false`。

### 记录上的标签 / 标记 / 地址

- `record add ... [--tag NAME_OR_ID ...] [--tags A,B]`：经官方 URL 写入，`tag=Name1#Name2`（`#` 编码为 `%23`）；最多 8 个；按名称或 ID 解析，要求唯一、活动、未归档，拒绝含 `#` 的标题（`INVALID_TAG_SELECTOR`，改用 `record edit --add-tag`）；意图与读回都包含 `tagKeys = pKey1#pKey2`。
- `record edit RECORD_ID --tags A,B`：整体替换（空串清空）；`--add-tag` / `--remove-tag` / `--remove-tag-key`（悬空 pKey）/ `--clear-tags`；互斥规则见 help；最多 8 个；加归档标签拒绝，移除归档标签允许；悬空 token 默认原样保留并在 warnings 提示；已有标签重复添加为 no-op warning；语义未变时不改写 `tagKeys`，空结果保留原 `null` 与 `""` 约定（清空非空值写 `""`）。
- 标记：`--no-count` / `--count` / `--no-budget` / `--budget`（`isNotCountOutcome` / `isNoCountBudget`）。
- 地址：`--location`（完整地名）、`--location-short`、`--lat`（-90..90）与 `--lng`（-180..180，必须成对）→ `locationInfo="lat,lng"`；`--clear-location` 清空三项。

记录编辑仍只允许普通 `type=0/1` 活动记录；非普通记录不可通过 `tx` 改写业务字段。

## 2. 分类全套管理 + 离线图标库

### 离线目录

`categories icons` / `category icons [--style {all,plain,color,emoji,preset}] [--search S] [--group G] [--limit N] [--offset N]` 读取随包 `assets/icost-catalog.json`（由 `scripts/build_catalog.py` 从已安装 `/Applications/iCost.app` 的 plist 与 `Assets.car` 生成），不访问网络、不读 App 数据库：

- 图标唯一名称：plain 722 个、color 722 个、emoji 1336 个（只读）、preset-only 27 个；`plainWritable=749`（722 个唯一 plain + 27 个 preset-only）；目录原始条目为 plain 739／color 739／emoji 1338（含 17 条 plain 别名条目）。`--style` 只是 `categories icons` 的读取筛选（`all/plain/color/emoji/preset`），与写分类时的 `--style 0|3` 不同；
- 银行 logo 480 个、账户 logo 83 个（含支付宝等资产图标）；
- 颜色格式：`#RRGGBB` / `#AARRGGBB`；`iconStyle`：0=plain、3=`color_*` 彩色；
- emoji 写入一律拒绝 `ICON_STYLE_UNVERIFIED`。

### 写入（单事务 `tx`，`ICRecordTypeModelV2`）

- `category create --book BOOK --name NAME --icon ICON [--style 0|3] [--color COLOR] [--type expense|income] [--parent P] [--level 0|1] [--id ID]`
- `category edit CATEGORY [--book B] [--type T] [--level L] [--parent P] [--name N] [--icon ICON] [--style S] [--color C|--clear-color] [--sync-records]`
  - 改图标/颜色校验离线目录；`--sync-records` 同事务把该分类下活跃记录的 `typePkey/typeIconTitle/typeIconName` 一起重标（仅 relabel 字段，含 transfer/anchor/claim 等所有类型）。
- `category batch-icon --plan FILE [--book B] [--only-changed]`：JSON（数组或 `{"items":[...]}`）或 UTF-8 CSV（可带 BOM）；列/键仅允许 `id/title/book/type/parent/icon/style/color`；全部行先校验再写，未知键、重复目标、缺少定位、非法图标或未知列整批拒绝；未变化行跳过并在结果中报告。
- `category reorder --book BOOK [--type T] [--parent P|top] --order NAME1,NAME2,...`：同层级活跃分类的完整排列。
- `category archive CATEGORY [--include-children]` / `unarchive CATEGORY`：写 `isArchived=true/false`；归档默认只改目标，`--include-children` 同事务级联活跃子分类；取消归档只改目标（子分类需单独取消归档）。
- `category delete CATEGORY [--book B] [--type T] [--level L] [--parent P] [--migrate-to TARGET]`
  - **软删除**：只写 `isDeleted=true`（绝不写 `status=2`），`status` 保持 0。
  - 若存在活动引用记录，默认拒绝并返回 `CATEGORY_IN_USE`；必须 `--migrate-to` 指定同账本、同收支类型、活动且未删除的目标分类，同事务把全部引用记录的 `typePkey/typeIconTitle/typeIconName` 改写为目标（relabel-only），并核对每条记录。
  - 存在活动子分类、模板（`ICTempleteModel.typePkey`）、预算引用（`categoryBudgets` / `noCountCategory`）时拒绝删除；全局默认行（`bookId` 为空）受 `CATEGORY_PROTECTED` 保护；删除前需先迁移/删除子分类、清除模板/预算引用。

## 3. 账户拓展

### 读取

- `accounts logos` / `account logos [--search S]`：83 个账户 logo + 480 个银行名（离线目录）。
- `accounts groups`：资产分组（`ICAssetGroupModel`）。

### 写入（单事务 `tx`，`ICAssetModel` + `ICAssetSortModel`）

- `account create --name NAME [--currency CNY|USD|...] [--type cash|debit|credit|loan|investment|...|0..4] [--deposit-type 0|1] [--logo LOGO] [--color C] [--group G|--no-group] [--balance NUM] [--id UUID]`
  - 从内置字段模板克隆一条完整 `ICAssetModel`（`status=1`、`syncStatus=0`、`price/rawPrice` 按 `--balance` 精确校验，可为 0/负），pKey 由字段确定性派生；校验名称非重名、币种合法、账户/存款类型兼容（0→deposit 1，1→deposit 0，2→0/1，3/4→1；借入/借出 logo 仅 `accountType=2` 且分别对应 `depositType=0/1`）、logo 属于离线目录、颜色格式、分组存在。
  - 同事务把新 pKey **追加**到所有 `modelType=0` 的 `ICAssetSortModel` 行的 `accountIDs`（NSKeyedArchiver 二进制 plist，保持原对象表并追加对象）与 `bookAccountIDsJson` 的每个账本列表（含 `default`）。若排序行缺失或解码异常则拒绝（`SORT_ROWS_MISSING` / `SORT_PLIST_INVALID`）。
- `account set-logo ACCOUNT --logo LOGO [--color C|--clear-color]`：写 `classifyName` 与 `iconColorHex`（`--color ''` 原样写空串，`--clear-color` 写 null；两者都需通过离线目录校验）。
- `account move-group ACCOUNT --group G|--none`：写 `groupId`。
- `account reorder --order ID_OR_TITLE,... [--book default|BOOK]`：
  - 不传 `--book`：候选为全库全部账户（含测试/归档），`--order` 必须是完整排列；对每条 `modelType=0` 排序行，按新顺序重排该行 `accountIDs` 与 `bookAccountIDsJson` 的每个账本列表（保持各列表原有成员集合、按给定全局顺序重排）。**注意：基线中不同列表原本的相对顺序可以不同（`accountIDs` 与 `default` 的成员/顺序并不一致），全局重排会用同一顺序覆盖各列表原有相对顺序，因此不可无损逆回；恢复需依赖写前完整备份。** 只想调整某账本请用 `--book`。plist 只调整 `NS.objects` 的 UID 顺序，保留对象表字节。
  - `--book default|BOOK`：候选为该账本列表的并集；只改 `bookAccountIDsJson` 中该键；`accountIDs` 与其它账本不变。
  - 排序行中出现未知账户 pKey 时拒绝 `SORT_LIST_UNKNOWN_ACCOUNT`；账户归档/删除仍未实现（不在 CLI 暴露）。

## 4. 工程师安全守卫

- 所有 v0.6 写入走统一 `tx`：per-class 字段白名单、创建不变量、`expect` 字段锁在 Realm 写事务内校验、整文件 SHA-256 锁定、失败自动 rollback、提交后 readback；`tx delete` 只允许 `ICRecordTagModel` / `ICRecordTagGroupModel`；`ICAssetSortModel` 只允许 `modelType=0`；`ICRecordModel` 仅 type 0/1 可改业务字段，非普通类型只允许 relabel 子集 `{typePkey,typeIconTitle,typeIconName,modifyTp,syncStatus}`。
- 计划哈希稳定性：涉及新行 `modifyTp/timestamp` 的字段不进入 planHash 载荷；`--plan-hash` 漂移返回 `PLAN_CHANGED`，源文件漂移返回 `SOURCE_CHANGED`，字段锁冲突返回 `LOCK_MISMATCH`，失败事务不改变文件。
- 写前完整备份位于 `~/Library/Application Support/icost-cli/backups/realm-<时间>-<kind>/`（Data + manifest.json）；不会在 Realm 同目录留下 `.v23.backup.realm`。
- 格式守卫：header 格式槽位非 `[23,23]` 时 CLI 与 writer 均返回 `FORMAT_UNSUPPORTED`，文件不变；禁用 Realm 自动格式升级。
- 读取器 `writeContext` 一次捕获足以规划与读回：tags/tagGroups/category/categoryRefs/templateRefs/budgetRefs/recordMap/assetGroups/sortRows 等；`recordIds` 上限 5000。

## 5. 测试

- `tests/test_v06.py`：24 项离线单元测试（自包含 fake reader/writer fixture），覆盖目录/读取命令、tag/tag-group 全生命周期、记录标签/标记/地址与 URL 编码、分类创建/编辑/sync-records/batch JSON+CSV/排序/归档/删除守卫与迁移（含 type4 relabel）、账户创建/logo/分组/排序（全局与 book）、format 守卫、APP_RUNNING、planHash、备份、tx 锁冲突传播、doctor 策略。
- `tests/test_v06_clone_integration.py`：4 项可选隔离克隆集成测试（`ICOST_CLONE_REALM=<隔离副本>`）。每个用例复制到临时 Data 布局，使用真实 CLI + `bin/icost-realm-writer tx`，每步用 writer `dump` 全表 diff 精确断言只有预期行变化；覆盖 tag/group/record、category（含真实 writer 下的 sync-records 与 migrate-delete）、account（set-logo/move-group/reorder default+global/create）、负向 writer 守卫（重复 pKey、锁不匹配、非法 tagKeys、非普通记录改业务字段、modelType≠0 排序行、format 24 守卫且文件字节不变）。
- 原有 169 Python + 21 Node + 13 skill 测试保持通过；`npm run check && npm test` 已纳入新模块。

运行克隆集成（绝不传 live 文件）：

```sh
ICOST_CLONE_REALM=/path/to/clone/Data/Library/'Application Support'/default.realm \
  python3 -m unittest -v tests/test_v06_clone_integration.py
```

## 6. 实机 iCloud 同步验证（2026-12-26）

环境：iCost 4.7.0 运行中、iCloud 同步开启；仅使用保护测试账本「Agent CLI 测试」（`0E5A0000-0000-4000-8000-000000000001`）、专用测试账户「Agent CLI 测试账户」（`0E5A0000-0000-4000-8000-000000000101`）与临时测试 tag/分组/分类（均带 `CLI-LIVE-` 前缀）。其余真实账本、账户、标签、分组和分类/记录未做任何修改。

每一步都执行 `--dry-run` → `--plan-hash ... --confirm --restart-app`，写前自动备份，写后立即读回验证，并轮询新快照等待 `syncStatus` 回到 1（通常 3–4 秒，分类 sync-records / migrate 约 10 秒）。

| 能力 | 实机步骤 | 结果 |
| --- | --- | --- |
| Tag 创建/改名/颜色/归档/取消归档 | 创建 `CLI-LIVE-标签1`（#FF8800）→ 改名 `CLI-LIVE-标签1改` → 颜色 #22AA66 → 归档 → 取消归档 | 每步 confirmed/readbackVerified，syncStatus 1，重启后保持 |
| Tag 分组/移动/排序/删除 | 创建 `CLI-LIVE-组A`，创建 `CLI-LIVE-标签2` 入组；标签1 移动入组 position 0；组内重排；删除组；删除标签2 | 全部 confirmed；组删除后标签2 `groupId=null` 且 sync 1；标签2 物理删除后消失 |
| Tag 硬删除（被引用） | 测试记录挂标签1后 `tag delete CLI-LIVE-标签1改 --force --strip-records` | 标签行与记录 `tagKeys` 清理在同一事务提交；sync 后标签不再出现；额外再重启 iCost 一次并等待，未复活 |
| 记录标签/标记/地址 | 测试记录 `record edit --add-tag 标签1改 --add-tag 标签2 --no-count --no-budget --location ... --lat/--lng`，再 `--remove-tag 标签2 --clear-location --count --budget`，最后恢复 `--no-count --no-budget` | 每步 syncStatus 1 并保持；`tagKeys` 由 pKey 以 `#` 连接；`noCount/noBudget`、`locationName/Short/Info` 持久化；最终测试记录恢复无标签/无地址、`noCount=true/noBudget=true` |
| 官方 URL 记账带 tag | 创建 `CLI-LIVE-URL标签`；`record add --book 'Agent CLI 测试' --category 应用软件 --amount 0.01 --no-count --no-budget --tag CLI-LIVE-URL标签 --request-id v06live20261226a --confirm` | App 接收并生成记录，`tagKeys=<tag pKey>`、flags 为 true；`record delete` 后 App 重启物理清除记录；再删除临时标签并重启，均无残留 |
| 分类创建/编辑/批量图标 | 测试账本创建 `CLI-LIVE-分类A`、子类 C/D；A 改名并改彩色图标 `color_digital_11/#FFCC00`；`category batch-icon` 改 C（`food_2/#FFAA00`）与 D（`color_food_11/#112233`） | confirmed/readbackVerified；syncStatus 1；App 接受 plain+颜色组合（`iconStyle=0, iconColorHex=#FFAA00`） |
| 分类排序/归档/取消归档 | 在临时父分类 A 下重排子类 D,C；归档/取消归档 D | 仅临时分类行变化，syncStatus 1 |
| 分类编辑 sync-records | 测试记录改到子类 C；`category edit CLI-LIVE-子类C --name CLI-LIVE-子类C改 --sync-records` | 分类与记录 triple 同事务更新，约 10 秒后双双 syncStatus 1；记录 `categoryIconTitle=CLI-LIVE-子类C改`、`categoryIconName=food_2` |
| 分类删除 + migrate-to | 删除 C 改并 `--migrate-to 应用软件`；删除 D、A | 三条临时分类均为 `isDeleted=true, status=0, syncStatus=1`；测试记录 triple 回到 `应用软件/digital_1`；再次重启后分类仍为已删除，无复活 |
| 账户 set-logo | 测试账户 logo 改为 `招商银行` + `#4164BA`，再恢复 `其他银行` + `""` | syncStatus 1；空字符串颜色原样恢复 |
| 账户 move-group | 测试账户移至 `Other`，再恢复 `Common` | syncStatus 1，分组 ID 精确恢复 |
| 账户 reorder（book=default） | 交换 default 列表前两项（3 条 modelType=0 排序行），再恢复原顺序 | 全部排序行 `bookAccountIDsJson.default` 同步更新并 syncStatus 1；恢复后 `accountIDs` 与 `bookAccountIDsJson` 内容与基线逐字节相同，仅 `modifyTp/timestamp` 前进 |

实机证据文件保存在本机私有目录（`evidence/*-dry.json`、`*-confirm.json`、`snap-*.json`、`baseline-dump.json`、`final2-dump.json`），不进 Git。

### 清理后全库 diff（vs 测试前基线）

| 表 | 清理后变化 |
| --- | --- |
| `ICRecordTagModel` | 0（全部临时标签已物理删除） |
| `ICRecordTagGroupModel` | 0 |
| `ICAssetModel` | 仅测试账户 1 行 `modifyTp` 变化；其余账户内容 0 变化 |
| `ICAssetSortModel` | 各条 `modelType=0` 行仅 `modifyTp/timestamp` 变化，`accountIDs`/`bookAccountIDsJson` 恢复为基线内容一致 |
| `ICRecordModel` | 仅保护测试账本 PoC 记录（`tagKeys` 由 `null` 变为 `""`，均表示无标签、`modifyTp` 前进）；其余记录 0 变化 |
| `ICRecordTypeModelV2` | 新增 3 条临时分类（均已软删除 `isDeleted=true`）；既有分类 0 变化 |
| `ICCurrencyModel` | App 后台刷新了 `defaultRates`（与本次写入无关的汇率表更新） |

`tags audit` 清理后汇总与基线完全一致（totalTags / activeTags / archivedTags / totalGroups / activeGroups / taggedRecords / multiTagRecords / malformedTagKeysRecords / leadingHashRecords / danglingPKeys / danglingRecordCount 均恢复为测试前数值）。

## 7. 已知边界与未实机项

- **账户创建**：`account create` 仅在隔离克隆与单元测试中验证（含真实 C++ writer 与全表 diff）；未在 live 创建新账户（`doctor.writePolicy.unsupported` 明示 `account-create-live-sync`），生产使用前需另行授权实机验证。
- **账户归档/删除**：未实现，仍列为 unsupported。
- **Tag 硬删除**：live 实测两个临时标签经两次重启与同步轮询均未复活；云端传播仍取决于 iCloud 延迟，删除前 CLI 已强制完整备份，默认仍建议用 archive。`--leave-dangling`、tag-group rename/archive/unarchive/reorder 仅在离线单测/克隆覆盖，未单独 live。
- **分类**：`--include-children` 归档级联、与真实兄弟分类一起的大范围 reorder、删除守卫（活动子分类/模板/预算/全局默认行）仅在离线单测覆盖；live 的分类排序仅限临时父分类下的临时子分类。软删除的分类行无法由 CLI 物理删除，会作为 `isDeleted=true` 记录保留（App 语义）。
- **Emoji 图标写入**：拒绝（`ICON_STYLE_UNVERIFIED`）。
- **记录存储细节**：一旦记录被挂过标签再清空，`tagKeys` 写为空字符串而不是 `null`（iCost 两种约定并存）；`record edit` 保留既有空值约定但无法在非空后恢复 `null`。live 官方 URL `record add --tag` 立即读回遇到快照竞争返回 `pending / READBACK_FAILED`，稍后轮询可见完整记录；如再次使用同一 request-id 会匹配到已有记录并返回 `already-recorded`。
- **实机范围**：未做 iCost 界面截图级验证（沿用 v0.4/v0.5 口径：Realm 读回 + App 重启接受 + syncStatus + 多轮重启后无还原）；未验证其它 iCloud 设备；未触碰真实账本与真实账户。
