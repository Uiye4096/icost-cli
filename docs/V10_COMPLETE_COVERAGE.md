# icost-cli v1.0：iCost 4.7.0 全部 25 张 Realm 表完全覆盖总览

适用于 **iCost 4.7.0**（Realm 文件格式 `23` / schema `25101000101`）。v1.0 在 v0.1–v0.9 基础上完成对 iCost 全部 25 张 Realm 业务表的盘点与收官，新增：
1. **组合单（`combination list / show / create / delete`）**
2. **普通周期记账（`recurring list / show / create / edit / pause / resume / archive / unarchive / delete`）**
3. **消费分期（v1.0 仅 `installment list / show` 只读；v1.1 已升级为全自动受控读写，见 [V11_INSTALLMENTS](V11_INSTALLMENTS.md)）**
4. **记账模板（`template list / show / create / edit / delete`）**
5. **只读图片附件与云端凭证护栏（`images list / show`；写操作拒绝 `IMAGE_WRITE_UNSUPPORTED`）**
6. **只读系统与同步元数据视图（`system tables / settings / profile`）**

所有新增写命令均延续 v0.4–v0.9 安全契约：默认 `--dry-run`，显式 `--confirm`（推荐 `--plan-hash` 与 `--restart-app`）经 `bin/icost-realm-writer tx` 单事务提交；写前全量备份 `Data` 并校验 SHA-256 清单、禁用格式升级、事务内字段锁与整文件哈希锁、写后全新快照读回验证，且 100% 遵守**锚点感知余额更新**与**含 `status=2` 软删行在内的确定性 `pKey` 碰撞避让**。

---

## 一、iCost 4.7.0 全部 25 张 Realm 表逐表覆盖矩阵

> 实测快照基线：`default.realm` 共 `26` 张表（`metadata` 内部元表 + `25` 张 `class_*` 业务/系统表）。

| # | Realm 表名 | 数据规模 | 归属阶段 | 能力分类 | CLI 命令与覆盖状态 | 验证等级 |
|---:|---|---|---|---|---|---|
| 1 | `ICRecordModel` | 业务数据 | v0.1–v1.0 | **可安全全自动读写** | 支出/收入/普通转账/批量导入(`record add`, `records import`)、普通编辑/软删/跨币种/优惠/标签/标记/地址(`record edit/delete`)、报销(`reimburse`)、简单转账(`transfer`)、退款(`refund`)、手续费(`fee`)、批量回滚/编辑(`batch`)、余额锚点(`account balance-adjust`)、**v1.0 组合单(`combination list/show/create/delete`)** | live-verified (v0.1–v0.9) + clone-verified (v1.0 combination) |
| 2 | `ICAssetModel` | 业务数据 | v0.1–v1.0 | **可安全全自动读写** | `accounts list/show`、`account create/rename/balance-adjust/set-logo/move-group/reorder/archive/unarchive/delete`、`debt` 借还账户、以及跨表原子锚点感知 `price` 联动（含 v1.0 `combination create/delete`） | live-verified (v0.4–v0.9) + clone-verified (`account create`, v1.0) |
| 3 | `ICAssetSortModel` | 少量配置行 | v0.6–v0.7 | **可安全全自动读写** | `account create/reorder/delete` 同步维护 `modelType=0` `accountIDs` NSKeyedArchiver plist 与 `bookAccountIDsJson` | live-verified |
| 4 | `ICAssetGroupModel` | 少量配置行 | v0.6 | **可安全只读 + 引用** | `accounts groups` 只读列表；`account move-group` 绑定分组 | live-verified |
| 5 | `ICMutipleBookModel` | 少量业务行 | v0.1, v0.9 | **可安全全自动读写** | `books list [--all]` / `books show` / `book create`（含 60 预置分类播种）/ `rename` / `archive` / `unarchive` | live-verified |
| 6 | `ICRecordTypeModelV2` | 业务数据 | v0.1, v0.6, v0.9 | **可安全全自动读写** | `categories list/icons`、`category create/edit/batch-icon/reorder/archive/unarchive`、`category delete --migrate-to` | live-verified |
| 7 | `ICRecordTagModel` | 业务数据 | v0.6 | **可安全全自动读写** | `tags list/show/audit`、`tag create/rename/set-color/archive/unarchive/move-group/reorder/delete` | live-verified |
| 8 | `ICRecordTagGroupModel` | 少量业务行 | v0.6 | **可安全全自动读写** | `tags groups` / `tag-groups list`、`tag-group create/rename/archive/unarchive/reorder/delete` | live-verified |
| 9 | `ICBudgetModel` | 业务数据 | v0.9 | **可安全全自动读写** | `budget list/show/set/delete`（月/年/周总预算、分类预算、`noCountCategory`、`isDefault`） | live-verified |
| 10 | `ICSavingRecordModel` | 空表（按需创建） | v0.7 | **可安全全自动读写** | `saving list/show/create/deposit/withdraw/archive/unarchive/delete`（Fixed/Flex/52w/365d） | live-verified |
| 11 | `PSRegularAccountingModel` | 业务数据 | v0.8, v1.0, **v1.1** | **普通周期与消费分期均可安全全自动读写** | **v1.0 普通周期 (`isInstallment=false`)**：`recurring list/show/create/edit/pause/resume/archive/unarchive/delete`；**v1.1 消费分期 (`isInstallment=true`)**：`installment list/show/create/edit/archive/unarchive/delete`（详见 [V11_INSTALLMENTS](V11_INSTALLMENTS.md)） | clone-verified (`recurring` & `installment`) + live-verified (`installment`) |
| 12 | `ICTempleteModel` | 空表（按需创建） | **v1.0** | **可安全全自动读写** | `template list/show/create/edit/delete`（标准记账模板，`sourceType=0`） | clone-verified |
| 13 | `ICCurrencyModel` | 少量配置行 | v0.5 | **仅适合只读（自动读取最新汇率表）** | `currencies list`；`record edit` 自动读取最新 CNY `defaultRates`（远端汇率由 `https://service1.icostapp.com/rate/convert_rate` 与 `serverless.icostapp.com/api/convert/sync` 拉取） | live-verified (read) |
| 14 | `ICImageRecordModel` | 空表（按需） | **v1.0** | **仅适合只读（依赖云端私有签名不可离线写）** | `images list/show`（同时扫描 `ICImageRecordModel` 与 `ICRecordModel.imageKeys`）；写操作拒绝 `IMAGE_WRITE_UNSUPPORTED`（见下节 ARM64 二进制铁证） | unit + clone-read |
| 15 | `ICUserModel` | 账户信息行 | **v1.0** | **仅适合只读（账号与远端头像上传绑定）** | `system profile` 只读暴露；头像上传依赖 `ICImageOSSUploader` 与 `service1.icostapp.com/dicebear` | clone-read |
| 16 | `ICVipMembershipModel` | 空表（按需） | **v1.0** | **仅适合只读（依赖服务端 RSA 验签不可离线写）** | `system profile` 只读暴露；StoreKit + `verifyQualifyRSASignature(_:signature:)` + `serverlessglobal.icostapp.com/api/device_tracker/check` | clone-read |
| 17 | `ICUserDefaultSyncModel` | 同步偏好键值 | **v1.0** | **仅适合只读** | `system settings` 只读列出跨设备同步偏好键值（如 `ICUserDefaultSyncModel_saveWeekBeginDay:`、`ICUserDefaultSyncModel_saveMultiBookStatus:`、`ICUserDefaultSyncModel_saveRecordLocationInfoWithStatus:`） | clone-read |
| 18 | `ICMutipleBookDefaultStyleModel` | 少量配置行 | **v1.0** | **仅适合只读** | `system settings` 只读暴露默认账本自定义样式覆盖 | clone-read |
| 19 | `ICICloudDataModel` | 备份记录 | **v1.0** | **仅适合只读（依赖服务端 STS 与 CKAsset 不可离线写）** | `system profile` 只读暴露；远端备份由 `ICICloudManager` + `ICRemoteFileOSSUploader` 经 `serverless.icostapp.com/api/backupfile/token` 上传 | clone-read |
| 20 | `ICImportHistoryModel` | 空表（按需） | **v1.0** | **仅适合只读** | `system profile` 只读暴露；CLI 自身使用 `operations.sqlite3` `imports` 表管理导入清单 | clone-read |
| 21 | `ICRecordBudgeModel` | 历史遗留空表 | **v1.0** | **历史遗留空表（仅只读）** | `system tables` 统计行数；已被 `ICBudgetModel` 取代 | clone-read |
| 22 | `ICRecordDefaultBudgeModel` | 历史遗留空表 | **v1.0** | **历史遗留空表（仅只读）** | `system tables` 统计行数；已被 `ICBudgetModel.isDefault` 取代 | clone-read |
| 23 | `PSNewRecordTypeSnapshot` | 内部同步表 | **v1.0** | **内部同步机制表（仅只读）** | `system tables` 统计；`PSSyncEngine registedModuleNames` (`0x10000b650`) 明确过滤掉该表 | clone-read |
| 24 | `ICBaseSyncModel` | 基类空表 | **v1.0** | **基类模型表（只读/无业务行）** | `system tables` 统计；同步对象基类（恒为 0 行） | clone-read |
| 25 | `PSSyncRecord` | 同步内部表 | **v1.0** | **同步引擎内部表（不可离线写）** | `system tables` 统计；`PSSyncEngine` / `PSPrivateDatabaseManager` 本地 CloudKit 追踪状态 | clone-read |

---

## 二、ARM64 二进制逆向铁证（不可离线写模块与核心协议）

以下证据全部直接取自 `/Applications/iCost.app/Contents/MacOS/iCost`（arm64 Mach-O 切片）：

### 1. 图片附件（`ICImageRecordModel` / `ICRecordModel.imageKeys` → `IMAGE_WRITE_UNSUPPORTED`）
- `ICRecordDataManager fetchImageModelsWithRecord:` (`0x1002861dc`)：解析逗号分隔 `ICRecordModel.imageKeys`；非 `http` 键从 `ICImageRecordModel` 读取 `imageData`，含 `"http"` 的键走远程图片下载。
- `_TtC5iCost18ICImageOSSUploader` (`iCost/ICImageOSSUploader.swift`，`0x1006ab348` / `0x1006adbe4` / `0x1006aed88`)：使用七牛 SDK（`QNHosts` / `QNUploadRequestState`）上传至 `http://imgcdn.icostapp.com`，二进制字符串明确显示依赖远端下发凭证与签名：`reassignmentKValueIfNeed()`、`no remote qnk fetched`、`fetched qnk is not complete`、`makeUploadToken(forKey:)`、`markDecodeToken(_:expireDay:middleExtent:)`。
- `_TtC5iCost23ICRemoteFileOSSUploader` & `_TtC5iCost28ICRemoteFileOSSUploaderToken` (`iCost/ICRemoteFileOSSUploader+Token.swift`，`0x10087b040`)：使用腾讯云 COS SDK（`Pods/QCloudCOSXML`、`QCloudAuthentationV5Creator`、`hmac id="%@", algorithm="hmac-sha1"`、`x-cos-security-token`），向 `https://serverless.icostapp.com/api/backupfile/token` 请求临时 STS Token。
- **结论**：离线无法获取七牛 `qnk` 签名或腾讯云 COS STS 临时凭证，且 `ICImageCompresser` 与 CDN URL 写入必须由 App 完成；故仅暴露只读 `images list/show`，拒绝离线写入。

### 2. 消费分期（`PSRegularAccountingModel.isInstallment == true` → v1.1 已升级为受控全自动读写）
- `ICInstallmentEditViewController saveInstallmentAction` (`0x1003ace2c`)、`generateInstallmentCreationRecord:` (`0x1003ad4fc`) 与 `updateRelatedAssetsInstallmentPrices:` (`0x1003ad7ec`)：创建/修改分期计划时按 `roundType`（`0=HalfUp 四舍五入`、`1=Down`、`2=Up`）、`remainderType`、`deductType` 预计算 `installmentPrices`/`interestPrices`，生成 `type=3, transferType=6` 创建流水并按 `incluedInDebtType` / `interestIncluedInDebtType` 与锚点更新 `ICAssetModel.price` 与 `installmentPrice`。
- `PSRegularAccountingHelper handleInstallment:advancedCount:generatedAdvancedRecord:completion:` (`0x1000adae0`) 与 `deleteInstallmentPlan:deleteRecords:` (`0x1000af27c`)：App 启动后自动接手到期期数生成与额度计算。
- **结论（v1.1 更新）**：v1.0 曾因上述状态耦合保留只读；**v1.1 已完成协议还原并在 `native/realm_writer.cpp` 与 `src/icost_installment.py` 实现全自动守卫读写与实时协同验证**，详见 [V11_INSTALLMENTS](V11_INSTALLMENTS.md)。

### 3. VIP / 云备份 / 同步内部表
- `ICVipMembershipModel`：依赖 StoreKit + `verifyQualifyRSASignature(_:signature:)` + `https://serverlessglobal.icostapp.com/api/device_tracker/check` 服务端 RSA 验签。
- `ICICloudDataModel`：由 `ICICloudManager` + `ICRemoteFileOSSUploader` 经 `https://serverless.icostapp.com/api/backupfile/token` & `/save_data` + `CKAsset` 维护。
- `PSSyncEngine registedModuleNames` (`0x10000b650`) 与 `registedModuleNamesWithoutFilter` (`0x10000b780`)：枚举 23 张同步表并过滤 `ICImportHistoryModel` 与 `PSNewRecordTypeSnapshot`。

### 4. 组合单与普通周期记账协议（已实现安全全自动读写）
- **组合单**：`ICRecordDataManager setupCombinationIfNeedWithRecordModel:combineAccounts:` (`0x100219b94`) 与 `removeRecord:` (`0x1002822fc`)：
  - 主单 `combinationFlag=1, status=1, accountID=null, fromAccountID=null, combinationRelatedPkey="子1,子2,..."`；
  - 子单 `combinationFlag=0, status=0, combinationRelatedPkey=主单pKey`，各自绑定不同 `accountID`；
  - 写入与删除均在单个 `tx` 事务内原子完成，且严格按各子单账户最新 `type=2` 锚点决定是否更新 `ICAssetModel.price`；`reconcile` 全库活动账户（含新增测试账户）0 差额吻合。
- **普通周期记账**：`ICRegularAccountingEditViewController createRegularAction` (`0x100093348`)、`PSRegularAccountingHelper handleRegularAction` (`0x1000a9788`) 与 `PSRegularAccountingModel saveWorkingTp` (`0x100333d9c`)：
  - `handleRegularAction` 仅执行 `repeatType=0`（按天）、`1`（按周，`NSKeyedArchiver` 0..6 = Sun..Sat）与 `2`（按月，`NSKeyedArchiver` 0..30 = 1..31 日），CLI 拒绝不执行的 `yearly`（`UNSUPPORTED_REPEAT_TYPE`）；
  - 支持 `recurring list/show/create/edit/pause/resume/archive/unarchive/delete`。

---

## 三、v1.0 命令速查

```sh
# 组合单
./bin/icost combination list [--book B] [--account A] [--status all|matched|mismatch|orphan] --json
./bin/icost combination show '<主单或子单ID>' --json
./bin/icost combination create --book '<账本>' --category '<分类>' --split '<账户A>=30' --split '<账户B>=20' --dry-run --json
./bin/icost combination delete '<主单或子单ID>' --dry-run --json

# 普通周期记账（isInstallment=false）
./bin/icost recurring list [--book B] [--type all|expense|income|transfer] [--status all|active|paused|archived|completed|deleted] --json
./bin/icost recurring show '<名称或ID>' --json
./bin/icost recurring create --name '房租' --type expense --amount 1500 --repeat monthly --days 1,15 --book '<账本>' --category '居住' --account '<账户>' --dry-run --json
./bin/icost recurring edit '<名称或ID>' --amount 1600 --days 5,20 --dry-run --json
./bin/icost recurring pause '<名称或ID>' --dry-run --json
./bin/icost recurring resume '<名称或ID>' --dry-run --json
./bin/icost recurring archive '<名称或ID>' --dry-run --json
./bin/icost recurring unarchive '<名称或ID>' --dry-run --json
./bin/icost recurring delete '<名称或ID>' --dry-run --json

# 消费分期（v1.1 已升级为全自动受控读写；详见 docs/V11_INSTALLMENTS.md）
./bin/icost installment list --json
./bin/icost installment show '<名称或ID>' --json
./bin/icost installment create --name '分期名' --amount 300 --periods 3 --account '<信用账户>' --book '<账本>' --category '餐饮' --dry-run --json
./bin/icost installment edit '<名称或ID>' --amount 600 --dry-run --json
./bin/icost installment delete '<名称或ID>' --delete-records --dry-run --json

# 记账模板（ICTempleteModel）
./bin/icost template list [--book B] [--type all|expense|income|transfer] [--all] --json
./bin/icost template show '<名称或ID>' --json
./bin/icost template create --name '早饭' --type expense --amount 15 --book '<账本>' --category '餐饮' --account '<账户>' --dry-run --json
./bin/icost template edit '<名称或ID>' --amount 18 --hidden --dry-run --json
./bin/icost template delete '<名称或ID>' --dry-run --json

# 图片附件（只读；写操作拒绝 IMAGE_WRITE_UNSUPPORTED） & 系统 25 表元信息（只读）
./bin/icost images list --json
./bin/icost images show '<记录ID或图片键>' --json
./bin/icost system tables --json
./bin/icost system settings --json
./bin/icost system profile --json
```
