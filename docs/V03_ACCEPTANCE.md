# v0.3 多币种与账户验证

> 本文保留 09:10 的代码/只读预演验收。用户随后批准了有限的 Codex 原生账户界面调查，实际所见及独立数据核对见 [账户 UI 调查](ACCOUNT_UI_RESEARCH.md)。这不改变账户写命令尚未实现、未获实际账户写入授权的结论。

2026-11-03。真实只读验收于北京时间 09:10 完成。本轮实现多币种交易与账户查询改进；**账户增改删尚未完成，不能称为完整账户管理**。

## 已实现

- currencies list：106 个 iCost 4.7.0 支持代码及 ISO 4217 小数位，运行时无联网、无汇率计算。
- 原币支出/收入、同币转账、混合币种 CSV。原有单条/批次日志、计划哈希、完整读回、未知不重发继续生效。
- 0/2/3 位精确金额，允许多余零但不允许舍入。JPY 100.00→100，KWD 1.234 保留三位，IQD 也为三位；历史查询字符串不重写。
- accounts list --currency/--all、accounts show NAME_OR_ID。返回原始币种、状态、rawPrice 和 preferBookKey，不修改/恢复账户，不输出猜测的总资产。
- records list --currency：按原始币种过滤再分页/计数，不折算。
- doctor 明示全部支持代码、同币账户限制和 accountManagement.write=false。

## 修复了 v0.2 的真实语义缺陷

此前把账户与交易/账本统一按 status=0 筛选，造成账户列表为空，并错误报告“没有可用账户”。旧离线夹具也使用 status=0，因此测试通过没有发现这个错误。

实际只读元数据发现资产均为 status=1。进一步静态核验当前二进制的 addAsset:assetUpdateRecord:assetSceneType:updateRecordTime:generateBalanceRecord:，其新增路径明确 mov w2,#1 后调用 setStatus:（地址 0x10023ecb8/0x10023ecbc）。现已分离资产与记录的活动状态：账户为 1，交易/账本仍按原核验使用 0；其它资产状态不擅自解释为删除。

同时核验 fetchAssetByTitle:bookId:，应用会使用 isPreferBookKeyEmpty/containsBookKey。preferBookKeys 的非空字段按逗号拆分，不能忽略目标账本限制。CLI 捕获原字段并保守校验；不凭未知全局开关跳过范围限制。

修复后本机读出多个活动可见账户，币种为 CNY/HKD/USD/JPY，当前 preferBookKey 均不限定账本。没有为通过验收创建账户。旧报告保留并加纠正说明，不把旧空结果当成仍有效的事实。

## 离线验证

针对相关改动分批执行，**115 项通过：Python 101 + Node 14**。

- 原 Python 82 项回归通过。
- 新增 v0.3 共 19 项：106 代码白名单/精度循环、ISO 与 CLDR 差异、原币收支/同币转账、账户状态与范围、原始余额文本、查询筛选、跨币拒绝、错误币种读回、未知不重发、混合 CSV、末行无效整批停止、没有假账户写接口，以及全程离线运行的真实验收驱动。
- 合成 Realm 共 14 项：账户 status=1/--all/币种/作用域投影、记录币种过滤先于分页，以及原有路径/版本/类型/大输出/标记/金融上下文检查。
- npm run check 和 bin/icost shell 语法检查通过。未新增全局依赖；Node/Realm 版本未更换。

实际运行命令包括：

```sh
python3 -W error::ResourceWarning -m unittest -f tests/test_icost.py tests/test_v02.py
python3 -W error::ResourceWarning -m unittest -f tests/test_v03.py
python3 -W error::ResourceWarning -m unittest tests/test_accept_readonly.py
PYTHONPATH=src:tests python3 -W error::ResourceWarning -m unittest -f test_v03.V03Tests.test_v03_live_acceptance_driver_is_exercisable_entirely_offline
node --test tests/test_realm-reader.cjs
npm run check
python3 src/accept_v03_readonly.py --json
sh -n bin/icost
```

新增最后一项驱动测试单独执行；未通过反复运行不变的 Node 模块凑次数。默认 npm test 只运行离线数据，不读取真实原库。

## 真实只读结果

验收脚本阻断 opener，拒绝 --confirm，隔离临时日志目录，捕获命令输出只检查结构而不保存真实账户或账目输出。

| 能力 | 结果 |
| --- | --- |
| 账户默认列表/--all/按币种筛选/详情 | 通过，读出多个活动可见账户 |
| 支出/收入绑定现有 CNY/HKD/USD/JPY 账户 | 四种币种全部预演通过 |
| CNY/HKD 两端同币转账 | 预演通过 |
| USD/JPY 转账 | 没有满足条件的不同双账户组合，未执行实机预演，不创建测试账户补齐 |
| 原币记录筛选 | 通过 |
| 混合币种 CSV | 10 行预演通过 |
| 原有 8 项基线检查及 CNY 三类新增预演 | 通过 |
| 测试账本内容 | 前后不变 |
| 实际记账/账户修改请求 | **0** |
| UI 操作 | **0** |

这不是确认发送的真实验收；doctor.writeVerification 仍为 offline-only。106 代码范围与金额规则由静态目录和离线测试覆盖，不等于每种币种已在应用内保存或对账。

## 支持表的依据

- 已安装 iCost 4.7.0 supportCurrencyList（地址 0x1002c2cf0）直接构建 106 个代码的数组，已只读提取全部代码。
- 未使用 rate.json 的汇率值或全部键来推断支持范围，其中含虚拟币及不在本列表的代码。
- 小数位来自 SIX 官方 ISO 4217 list-one.xml，发布日期 2026-09-17。BGN 已从当前表移入历史表，但应用仍保留，按其原两位单位处理。静态表随项目保存，不在运行时下载金融数据。
- Intl/CLDR 的显示位数与 ISO 不同（例如 IQD），没有用默认显示格式来截断交易金额。

## 尚未接通的账户写入

调查了官方 URL 文档、主应用 54 项 App Intent、意图扩展 12 项、组件扩展 7 项及三份各含 29 项的传统意图定义。账户相关项为查找/组件配置和 V6 截图账单账户参数模块，尚未找到可靠的独立账户创建、属性修改、隐藏/归档、余额调整或删除外部入口。

URL 的资产动作打开资产首页。内部确有 addAsset/updateAssetMoney/removeAsset:deleteRecords:，但它们不是外部 API；尤其删除参数还涉及关联历史，不能用直接写 Realm 或进程注入绕过。

因此没有添加假账户 CRUD 命令，没有创建影子账户库或通过伪造交易凑余额。下一步需要另获前台操作授权，使用用户指定的 Codex 原生电脑操作研究账户界面，先只查看而不保存/删除，再确定独立 CLI 是否有可维护、可验证的执行途径。这是尚待调查的通道，不是断言 iCost 永远无法管理账户。

所有查询仍只是本机经过哈希核验的私有副本，cloudFreshness=unknown；无跨币换汇、余额对账、历史编辑删除、原生 XLSX 导入或财务汇总承诺。
