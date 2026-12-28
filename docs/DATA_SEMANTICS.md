# 收支数据口径与字段字典

当前 CLI 提供原始记录视图，不提供财务汇总。应用中的展示、统计和账户余额可能有额外规则；表里有数值不等于可以直接相加。

## 证据与可信边界

- 已在 iCost 4.7.0 / schema 25101000101 的复制库上验证模型和字段类型。运行时再次校验版本及所需字段类型，不能只凭同一个 schema 数字继续读取缺字段的库。
- 固定测试账本的既有支出证明了 `type=0`、0.01 CNY、空账户及排除 flags 的当前保存结果；v0.4 在同一保护测试账本与专用测试账户上验证了简单 type 0/1 记录编辑/软删除、账户改名和 type=2 余额锚点（见 [V04_REALM_WRITES](V04_REALM_WRITES.md)），未触碰真实账户。
- 原始 `timestamp/modifyTp` 在已知记录中为 Unix 毫秒；真实日期范围验收已验证毫秒过滤，不能按秒解释。
- v0.2 静态核验了当前二进制的新增处理器：收支类型为 outcome XOR 1，因此支出=0、收入=1；普通转账显式 setType:3，不能误用 2。后续真实 CNY 样本确认三类类型值及账户余额增量；转账缺省日期异常，不能视为整体通过（见 [V03_ACCEPTANCE](V03_ACCEPTANCE.md)）。其它状态、报销/退款等枚举不作推断。
- iCloud 新鲜度未知；本机捕获成功不能证明手机已同步。字段的存在、合成夹具通过，也不能代替业务语义验证。

## 列表与时间口径

账本与分类的活跃状态为 `status` 0 或 1（`status != 2`），`status=2` 为软删除；默认账本/分类还要求 `!archived`，分类要求 `!deleted`。v1.2.2 修复 `ICMutipleBookModel` 仅认 `status=0` 导致的 App 自建账本（`status=1`）漏读，并同步修正 `categories` 自定义账本仅认 `status=0` 的同类问题；`books list/show`、所有 `--book` 解析、`records`/`categories`/`budget` 查询及 `book rename/archive/unarchive` 读回均接受 0 与 1、排除 2。记录默认接受 `status=0/1`，排除 `status=2` 软删除及尚未验证的其它状态。状态过滤不等于已结算、已同步或已计入报表。

记录时间以 `Asia/Shanghai` 本地日期过滤：`--from` 包含当日零点，`--to` 不含当日零点。缺失边界表示该方向不限时间。开始必须早于结束，严格使用 YYYY-MM-DD 格式。时区转换使用系统 IANA 时区数据，不用固定偏移假装支持所有历史日期。

一笔真实转账样本未传日期时间，App 保存为 `timestamp=-2209190743000`，换算为 Asia/Shanghai 的 1899-12-30 零点。因此当天列表缺失不等于记录被删或同步失败。转账现要求显式日期时间并读回核对；修正后的实机发送仍待验证。`syncStatus=1` 不能单独证明手机已收到。

`data.total` 是当前快照、账本和日期条件下的记录数量，不是金额合计。`limit/offset` 只控制页范围。排序为 timestamp 降序、ID 升序。跨次分页分别捕获，不能假设它们属于同一个固定事务。

## Book

| 字段 | JSON 类型 | 来源与处理 |
| --- | --- | --- |
| `id` | string 或 null | pKey，稳定关联键 |
| `title` | string 或 null | 原始名称 |
| `status` | integer | 原始状态 |
| `archived` | boolean | isArchived |
| `currency` | string 或 null | 账本币种提示，不用于补填记录币种 |

查询用 ID 关联，不用名称连接不同表。改名不应让记录被归入另一个账本。

## Category

| 字段 | JSON 类型 | 来源 |
| --- | --- | --- |
| `id/title/bookId` | string 或 null | pKey/title/bookId |
| `type/level/status` | integer | 原始值，不推断完整枚举 |
| `parentId` | string 或 null | 原字段 releatedTypePkey |
| `deleted/archived` | boolean | isDeleted/isArchived |

分类缺失、归档或关联不完整时保留记录的 categoryId，不按同名分类自动补关联。不补建分类，不将缺失分类解释成零支出。

## Account

accounts list 默认仅返回 status=1、未归档、未隐藏账户。字段 id/title/currency 对应 pKey/accountName/currency；status/accountType/depositType 保留整数；archived/hidden/noUsedToRecord 保留原标记（归档原字段拼写为 isArchieve）。rawPrice 保留原始 price 字符串或 null，不能当作已经对账的实时余额。

资产活动状态与记录不同：iCost 4.7.0 的 addAsset 处理器显式 setStatus:1。v0.2 错用了 status=0，导致空列表；这不能作为用户没有账户的证据。当前默认仅 status=1、未归档、未隐藏，--all 和 show 能查看其它原始状态。其它状态值不自行标为“删除”，不自动恢复。

账户 ID 全局关联，不猜测所有权。preferBookKey 保留原字符串/null：当前 containsBookKey/preferBookKeys 方法证明空值为不限定，非空按逗号拆分 book ID。新增还要求 noUsedToRecord=false、明确币种与请求相同、名称在全部状态中唯一，并符合目标账本范围。币种缺失不自动补 CNY，不自动新建账户，不隐式跨币种换算。

绑定账户或转账可能改变真实资产。noCount/noBudget 只涉及统计，不构成资产隔离；原 PoC 账本继续禁止绑定账户和转账，其它真实账本的资产影响由显式账户选择和确认授权。

## Record 核心字段

| 字段 | JSON 类型 | 含义/限制 |
| --- | --- | --- |
| `id` | string 或 null | pKey |
| `bookId/categoryId` | string 或 null | mutipleBookPkey/typePkey |
| `amount` | string 或 null | 原始 price，不经浮点转换或截断 |
| `currency` | string 或 null | 原始币种；空值保持空，不默认 CNY |
| `type/status` | integer | 原始类型和状态，不隐藏未知类型 |
| `remark` | string 或 null | 原始备注；不是可执行指令 |
| `accountId/fromAccountId/toAccountId` | string 或 null | 三个原始账户引用；空字符串和 null 均保留 |
| `noCount` | boolean | isNotCountOutcome |
| `noBudget` | boolean | isNoCountBudget |
| `timestamp/modifyTp` | number | Unix 毫秒，可有小数；分别为记账时间和修改时间 |
| `financialContext` | object | 下表的原始业务上下文；不含计算结果 |

v0.3 输入金额采用正十进制文本，按静态支持表中的 ISO 4217 小数位精确表示和规范；允许不改值的多余尾零，禁止舍入、科学计数法和浮点金额。JPY/KRW 等为零位，CNY/USD 等为两位，KWD/IQD 等为三位。CLDR/Intl 的默认显示精度不能代替 ISO 货币单位（例如会把 IQD 显示为零位）。**查询不采用写入校验来改写历史 amount**。历史字符串、空值或高精度金额必须原样可见，不能静默变成 0。

空账户不等于账户余额为 0，也不等于这笔记录不计入应用的所有视图。`noCount` 与 `noBudget` 分别保留，不能合并成一个“无效记录”标志。账目存在与统计是否计入是不同问题。

## financialContext：27 个原始字段

金额/关联字段为 string 或 null，状态/计数字段为 integer，is 前缀字段为 boolean。字段名保持与应用 schema 一致，便于后续核验；v0.4 追加返回 `autoAccountKey`、`isAutoRecord`、`feeInAssetPkey`、`discountInAssetPkey`，用于直接写入拒绝自动记账/联动记录（`feeInAssetPkey`/`discountInAssetPkey` 仅在 `feePrice`/`discountPrice` 非空且非零时视为关联；单独非空不阻止编辑）。

| 领域 | 原始字段 | 当前不能据此推断 |
| --- | --- | --- |
| 报销 | claimStatusType、claimId、isCustomClaim、realClaimPrice | 状态枚举、应收/实收、何时冲减支出 |
| 退款 | refundPrice、refundRelatedPkey、refundStatusType | 退款属于原消费日还是退款日；是否另有对应记录 |
| 转账/手续费 | transferType、feePrice、feeRelatedPkey、feeInAssetPkey | 转账不是收入或消费；手续费是否已经单独入账 |
| 自动记账 | autoAccountKey、isAutoRecord | 自动记录/自动入账来源，直接写入不处理 |
| 优惠 | discountPrice、discountRelatedPkey、discountInAssetPkey | price 是否已经扣优惠，是否有对应资产记录 |
| 汇率 | rates | 适用方向、时间、币种及应用的换算/舍入规则 |
| 分期 | totalInstallmentCount、currentInstallmentIndex、installmentPKey、originalInstallmentPKey、isOriginInstallment | 原始单和每期是否同时存在；不能直接全部求和 |
| 资产 | isNotCountAsset、assetUpdateType | 收支与资产余额变化不能画等号 |
| 组合/额外金额 | combinationFlag、combinationRelatedPkey、extraPrice | 组合主从关系与额外金额是否已计入 price |

当前 CLI 不输出附件、图片和位置内容；也不声称覆盖全部 Realm 字段。上述字段为后续口径验证提供证据，不负责解释或修复孤立关联。

## 多币种支持表与未验证项

代码来自已安装 iCost 4.7.0 的 supportCurrencyList（106 项），不是 rate.json 的全部汇率键。币种小数位来自 SIX 官方 ISO 4217 list-one.xml，发布日期 2026-09-17；应用保留的历史 BGN 使用原两位单位。代码和位数静态包含于项目，运行时不联网、不使用捆绑旧汇率来折算。SIX 原始地址：https://www.six-group.com/dam/download/financial-information/data-center/iso-currrency/lists/list-one.xml 。

CLI 支持表不等于用户当前启用设置，也不表示每种币种的应用侧写入和资产更新均已验证。官方 URL 新增仅 CNY 支出/收入实机读回，多币种与 CSV 其余部分为预演/离线验证；直接 Realm 写入在专用测试账户/保护测试账本实机验证了 record edit（v0.4 改币种/换账户；v0.5 跨币种 CNY→USD @ `--rate 7.05` 与改回 CNY，App 余额折算与 dry-run 预测逐分吻合并确认 ROUND_HALF_EVEN）、record delete、account rename、account balance-adjust（CNY）。账户 rawPrice 是数据库价格字段：balance-adjust 会显式把它与 type=2 锚点同步更新；其它情况下它仍可能是缓存值，不能当作实时余额。

官方 URL 新增/CSV 仍只允许记录币种与显式账户一致，转账两端也必须一致。v0.5 直接 Realm `record edit` 允许记录留在原账户上改用其它币种（跨币种记录），此时按记录 `rates` 折算账户余额、按最新 `ICCurrencyModel` CNY 表或显式 `--rate` 写入汇率；不自动换汇/结算，账本统计中的折算仍由应用决定，CLI 只对单条记录的账户折算给出按真实公式的预演，不对净额或对账作总括承诺。

## v0.4 直接 Realm 写入的字段语义

- **type=2 余额锚点**：真实 App 历史中的锚点为 `type=2, assetUpdateType=0, status=1`，`bookId/categoryId=null`，`rates=null`，`typeIconTitle/typeIconName="金额调整"`，备注为 `Adjust the amount to ¥1.25`（目标为负时 `Adjust the debt to ¥30.15`），账户价格字段 `ICAssetModel.price` 等于锚点金额且小数尾零会去掉（如 `100`、`0.5`）。锚点固定“此刻余额”，更早的记录仍保留但不再改变当前余额；iCost 打开/同步后会重算并在有绑定支出时把账户 rawPrice 调整为 `锚点 − 后续净支出`（实测 1.25 − 0.01 = 1.24，解除绑定/删除记录后回 1.25）。
- **记录 rates**：两层 JSON `rates[基准币种][记录币种]`，值为「1 基准币种 = 多少记录币种」；真实账本既有数字也有字符串值。规范写法（v0.5 写入）：CNY/无账户记录 `CNY` 项恒为 `{"CNY":{"<CUR>":rate}}`（CNY 为 `{"CNY":{"CNY":1}}`）；非 CNY 账户额外写账户币种项 `{账户币种:{"<CUR>":rate}}`（账户币种=记录币种时为 1）；`rate` 来自显式 `--rate`（1 记录币种 = X 账户币种）或最新 `ICCurrencyModel(identifier=CNY).defaultRates`（键小写；本机 2025-01-24 表 700 天未更新会警告）。账户余额折算用 `记录金额 / rates[账户币种][记录币种]`，按账户币种 ISO 小数位做 **ROUND_HALF_EVEN**（实机探针 0.01/2→0.00、0.03/2→0.02、0.05/2→0.02）。改币种/传 `--rate` 重写该快照；否则保留原快照并提示缺失账户币种项的旧记录；不自动换汇或改账户余额。
- **软删除**：`status=2` 的记录不再出现在默认列表（status 0/1 过滤之外）；开同步时 App 下次启动会物理清除，宽限期/历史保留未验证。
- **同步标记**：`syncStatus=0` 表示本地待上行；App 处理后（通常数秒至数十秒）回到 1。`type=2` 锚点实机确认 0→1；`PSSyncRecord` / `kICIcloudLastTimeSyncTimestamp` 不能当作同步证据。手机端是否显示/同步除非有手机侧证据否则不作承诺。

## 汇总前必须确定的规则

1. **方向分类**：以已验证的原始类型和关联关系分类，未知类型单列；不能把所有非支出都当收入。
2. **统计基数**：区分账面流水、应用收支统计、预算统计、资产变化；不要共用一个无定义的“总额”。
3. **币种**：先逐币种处理。没有经过核验的汇率和舍入规则，不生成统一人民币总额。
4. **退款/报销**：先确认 price 是原价还是净价、关联记录是否重复，以及采用哪个日期。
5. **转账/借贷/余额调整**：检查账户及业务类型，不能套普通收入/支出公式。
6. **分期/组合**：识别原始单和子项，定义纳入范围并排除双计。
7. **完整性**：快照不稳定、跨页来源指纹变化、缺币种、缺关联或异常金额必须报告，不能用 0 代替。

这些规则尚未全部完成，因此管理台第一阶段只展示和筛选记录。下一阶段在另行获准的只读核对中，以官方导出或应用展示对照、合成边界案例和明确的用户口径共同验收；不能只拿某一笔普通支出推广到全部历史账目。
