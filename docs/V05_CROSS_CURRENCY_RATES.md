# v0.5 跨币种记录编辑与汇率换算（rates 协议还原、实测与边界）

适用于 iCost 4.7.0 / Realm 文件格式 23 / schema 25101000101。实现位于 `src/icost_realm.py`、`src/icost.py`（`record edit --rate` 与 `doctor` 策略），新增测试 `tests/test_v05.py`（13 项）与 `tests/test_v05_clone_integration.py`（1 项，opt-in）。本分支只做隔离克隆与专用测试账户实测，**未修改既有真实账户或真实历史记录**；示例记录保持原样，待验收合并后另行执行。

> 本文所有账户名、余额、汇率、交易金额与 ID 均为合成示例，仅用于说明协议形状与计算公式。

## 1. 账本 `rates` 协议还原

只读检查了真实账本中不同币种组合的 `rates` 字符串与账户余额，结论如下。

### 1.1 `rates` 字符串结构

`rates` 是两层 JSON：**外层键为「基准币种」，内层为 `{记录币种: 汇率}`，含义是 `1 基准币种 = 汇率 记录币种`**。真实样本（示例数值）：

| 账户币种 | 记录币种 | `rates` 样本（合成示例） | 说明 |
| --- | --- | --- | --- |
| CNY | CNY | `{"CNY":{"CNY":1}}` | 同币 |
| CNY | USD | `{"CNY":{"USD":"0.145000000000000"}}`（旧记录样本） | 只有 CNY 基准项；旧样本值为字符串 |
| CNY | USD | `{"CNY":{"USD":0.14501234567890123}}`（新记录样本） | 新样本值为 JSON 数字 |
| CNY | EUR | `{"CNY":{"EUR":"0.1250000000000000"}}` | 只有 CNY 基准项 |
| HKD | CNY | `{"CNY":{"CNY":1},"HKD":{"CNY":"0.9200000000000000"}}` | 同时含 CNY 项与账户币种 HKD 项 |
| HKD | USD | `{"CNY":{"USD":"0.1450000000000000"},"HKD":{"USD":"0.1250000000000000"}}` | CNY 项 + 账户币种 HKD 项；无 USD 自项 |
| USD | USD | `{"CNY":{"USD":0.14501234567890123},"USD":{"USD":1}}` | 账户币种自项为 1 |
| CNY | HKD | `{"CNY":{"HKD":1.0800000000000000},"HKD":{"HKD":1}}`（孤立新样本） | 旧样本只有 CNY 项 |

由此得到 **现代 iCost 的规范键集合 = `{CNY, 账户币种}`**（账户币种为 CNY 时去重）：

- `rates["CNY"][R]` = 1 CNY 可兑多少 R，取自最新 `ICCurrencyModel(identifier="CNY").defaultRates[R.lower()]`；CNY 自身恒为 `1`。
- 若账户币种 `A != CNY`，`rates[A][R]` = 1 A 可兑多少 R = `rates["CNY"][R] / rates["CNY"][A]`；`A == R` 时为 `1`。
- 例：`HKD -> USD` 的 `0.1250000000000000 = 0.1450000000000000 / 1.160000...`，即 `CNY->USD` 除以 `CNY->HKD`。

真实数据中还存在历史/异常形态，只作兼容读取，不再写出：

- 缺账户币种项：某 USD 账户上的 CNY 记录只有 `{"CNY":{"CNY":1}}`；某 HKD 账户上多条旧 CNY 记录也只有 `{"CNY":{"CNY":1}}`；
- 旧值使用字符串（如 `"0.9200..."`）或非法内容（`{"CNY":{"CNY":"1"},"<账户UUID>":{"CNY":"inf"}}`、`{"CNY":{"":"1"}}`、`rates=null`）；
- `{"CNY":{"CNY":1},"HKD":{"CNY":0.8}}` 曾是跨币转账实验样本，验证了换算方向为 `0.08 CNY / 0.8 = 0.10 HKD`。

v0.5 写入统一采用规范形态：**数值型紧凑 JSON 数字（17 位有效数字、可经 IEEE-754 double 往返）、`CNY` 键在前、账户币种键其次**，例如：

```json
{"CNY":{"USD":0.14184397163120566}}
{"CNY":{"USD":0.1381074168797954},"HKD":{"USD":0.1278772378516624}}
{"CNY":{"CNY":1},"HKD":{"CNY":0.9259259259259259}}
{"CNY":{"CNY":1}}
```

### 1.2 账户余额折算公式与舍入

真实账户余额 `ICAssetModel.price`（`rawPrice`）按以下方式与记录吻合（逐分核对）：

- **公式**：`账户折算金额 = 记录金额 / rates[账户币种][记录币种]`，即用「1 账户币种 = x 记录币种」的汇率反除。
- 示例核对 1（合成）：`SampleCard`（CNY，rawPrice `353.52`）= 锚点 50 + 转入 50 + 200 + 100 − 12 CNY − `5 USD / 0.145000000000000 (= 34.48)` = `353.52`。
- 示例核对 2（合成）：`SampleHKD`（HKD，rawPrice `185.60`）= 最新锚点 208.00 − `2.8 USD / 0.1250000000000000 (= 22.40)` + 三笔同币内转净 0 = `185.60`。
- 汇率方向：`rates[基准][记录]` 为「1 基准 = 多少记录」，账户折算用除法；CNY 基准项 `0.1450` 表示 1 CNY = 0.1450 USD，所以 12 USD = `12 / 0.1450 = 82.76 CNY`。
- **舍入**：直接写入只改记录，`rawPrice` 由 iCost 打开/同步时重算。本次实机探针确认 iCost 对折算结果按**十进制银行家舍入（ROUND_HALF_EVEN）**取账户币种 ISO 小数位，而非四舍五入：
  - 测试账户 CNY，记录 `0.01 USD`、`rates={"CNY":{"USD":2}}`（0.005 CNY）→ 实机 `rawPrice = 0`（若 half-up 会是 `-0.01`）；
  - `0.03 USD`（0.015 CNY）→ 实机 `rawPrice = -0.02`（排除了截断 `-0.01` 与 half-up 以外的其它可能）；
  - `0.05 USD`（0.025 CNY）→ 实机 `rawPrice = -0.02`（若按 double 误差或 half-up 会是 `-0.03`）。
  - 非平局样本 `0.01 USD @ 1 USD = 7.05 CNY`（0.0705 CNY）→ 实机 `-0.07`，与 dry-run 预测完全一致。
- 因此 dry-run/confirm 的 `accountImpact` 预测采用 `ROUND_HALF_EVEN`；`projectedRawPrice = 当前 rawPrice + (新贡献 − 旧贡献)`，明确标注 `projected: true` 及 `basis`，不是对 `ICAssetModel.price` 的写入。

### 1.3 iCost 汇率表

- 示例快照：`ICCurrencyModel` 共 2 行，`identifier="CNY"`：
  - `pKey=0E5A0000-0000-4000-8000-000000000601`, `timestamp=0`（占位旧表，键数多于新版，示例 usd `0.155349`）；
  - `pKey=0E5A0000-0000-4000-8000-000000000602`, `timestamp=<毫秒时间戳>`（当前表，示例 usd `0.14501234567890123`、hkd `1.0800000000000000`、eur `0.1250000000000000`、jpy `24.000000000000000`）。
- 读取器 `writeContext.currencyRates` 取 `timestamp` 最大的一行，并校验 `base=CNY`。166 键覆盖 CLI 支持的全部 106 个代码，值均为正的有限 JSON 数字。
- 示例快照中的汇率表时间戳可能较旧（超过 30 天时 `stale=true`）；dry-run 会返回 `currencyTable`（`sourceModelId/sourceTimestamp/sourceTimestampIso/ageDays/stale`），并在 `warnings` 明确提示核对或改用 `--rate`。

## 2. v0.5 行为与语义

### 2.1 `record edit <recordId> --rate <NUM>`（新增选项）

- **`--rate` 语义**：`1 单位记录币种 = NUM 单位账户币种`；无账户（`--clear-account` 或记录原本无账户）时为 `1 单位记录币种 = NUM 单位 CNY`。例：`--currency USD --rate 7.05` 在 CNY 账户下表示 `1 USD = 7.05 CNY`，12 USD → `12 × 7.05 = 84.60 CNY`。
- 仅当记录币种与账户币种（或未绑定时的 CNY）不同时可用；同币时返回 `RATE_NOT_APPLICABLE`，绝不写无意义的汇率。
- 值必须为纯十进制正数（不接受负号、`+`、科学计数法、`NaN`/`Infinity`、千位分隔符），范围 `1e-9..1e9`；越界/非法返回 `INVALID_RATE`。
- 与 `--currency` 一起用时：先按新记录币种构造 rates，再计算折算。仅传 `--rate`（不改币种）时：更新既有跨币种记录的 `rates` 快照（支持「改汇率」）。
- `--account` 规则保持不变：显式换账户仍要求目标账户币种等于编辑后币种，否则 `ACCOUNT_CURRENCY_MISMATCH`（防止误绑到无关币种账户）。跨币种编辑指**记录留在原账户上、币种与账户不同**；`--clear-account` 可解除绑定。

### 2.2 自动汇率（未传 `--rate`）

需要重写 `rates`（改币种、或跨币种关系变化）且未传 `--rate` 时，读取同一新鲜快照的 `currencyRates`：

- `recordCurrency=CNY` 且账户为 CNY/无账户：`{"CNY":{"CNY":1}}`（不需要汇率表）；
- 其余：`rates["CNY"][R] = defaultRates[R.lower()]`；若账户币种 `A != CNY` 且 `A != R`，再写 `rates[A][R] = rate_CNY_R / rate_CNY_A`；`A == R != CNY` 时写 `rates[A][R] = 1` 及 `CNY` 项；
- 显式 `--rate` 且账户币种 `A != CNY`、记录币种 `R != CNY`：`rates[A][R] = 1/X`，`rates["CNY"][R] = rate_CNY_A / X`（需表中的 `CNY->A` 来构造统计用 CNY 项；表缺失时返回 `UNSUPPORTED_CURRENCY`）。`R == CNY` 时 `CNY` 项恒为 1。
- 表缺失/缺键 → `UNSUPPORTED_CURRENCY`；**绝不静默写 1:1**。CNY 账户或无账户使用显式 `--rate` 时不需要表也能工作。

### 2.3 何时保留原 `rates`

- 只改金额/备注/分类/日期/时间/账本，且币种与跨币种关系不变：保留原 `rates` 快照（不偷偷换汇率）；若原快照缺少账户币种项，`exchangeRate.source` 标为 `currency-table-fallback` 并在 warnings 提示用 `--rate` 刷新。
- 改币种、传 `--rate`、或账户变化导致跨币种关系变化：按 2.1/2.2 重写规范 `rates`。

### 2.4 预演与确认输出

`record edit` 的 `data` 新增：

- `exchangeRate`：
  - `required`（是否需要折算）、`recordCurrency`、`accountCurrency`、`referenceCurrency`；
  - `source`：`explicit` / `icost-currency-table` / `existing-rates` / `currency-table-fallback` / `same-currency` / `unavailable`；
  - `display`（如 `1 USD = 7.05 CNY`）、`rate`（1 记录币种 = 多少 reference）、`ratesPath`（如 `CNY.USD`）、`ratesValue`（写入值）、`ratesJson`；
  - `currencyTable`（真实表来源/时间/年龄/是否过期）或 `null`；
  - `conversion`：`accountCurrency/recordAmount/accountAmount/minorUnits/rounding/rateUsed/rateSource/formula`。
- `accountImpact[]`：按变更涉及的账户（`same` / `old` / `new`）列出 `rawPriceBefore`、`recordContributionBefore/After`、`delta`、`projectedRawPrice`、`projected`、`conversionBefore/After`、`basis`。`--clear-account`/换账户时旧账户与新账户分别列出。原始 `rawPrice` 不可读或汇率不可得时 `projectedRawPrice: null`，warnings 明确说明。

### 2.5 误差与边界

- 错误码：`INVALID_RATE`、`RATE_NOT_APPLICABLE`、`UNSUPPORTED_CURRENCY`、`INVALID_AMOUNT`（改币种后原金额不符合新币种精度，如 `12.5 CNY -> JPY`，须同时给 `--amount`）、`ACCOUNT_CURRENCY_MISMATCH`（显式 `--account` 币种不符）、`NO_CHANGE`。
- 受保护 PoC 账本「Agent CLI 测试」仍保持空账户；`record edit --account` 在其上仍 `WRITE_SCOPE_DENIED`。
- 仍只支持普通 `type=0/1` 记录；转账/锚点/退款/报销/分期/手续费/优惠/自动记账/关联上下文仍拒绝。
- 不自动换汇、不创建跨币转账、不修改账户币种/余额；`rawPrice` 由 iCost 打开/同步后重算。
- 计划哈希仍为 `{kind,targetId,before,after}` 的规范哈希（`after` 含 `currency` 与 `rates`），因此会绑定所选汇率；`--rate` 或 `--currency` 变化即计划变化。确认前仍要求备份、整文件 SHA-256 乐观锁、format 23/schema 断言、读回 `readbackVerified`。

## 3. 隔离克隆预演（合成示例）

克隆：从 live `Data` 复制完整目录（realm SHA-256 与 live 一致），以 `ICOST_REALM_PATH` 指向克隆，全程 `--allow-copy`。

对示例跨币种记录（记录 ID `0E5A0000-0000-4000-8000-000000000402`，CNY 12，账户 `SampleCard`（`0E5A0000-0000-4000-8000-000000000205`），rawPrice 100）执行：

| 步骤 | 命令 | 结果 |
| --- | --- | --- |
| 1 | `--currency USD --rate 7.05` 预演 + 确认 | confirmed / readbackVerified / format 23；`rates={"CNY":{"USD":0.14184397163120566}}`；`accountImpact`：`-12 → -84.6`，delta `-72.6`，预测 `27.4`；全库 diff 仅目标记录 `currency/rates/modifyTp/syncStatus` 4 字段变化，账户/其它记录 0 变化 |
| 2 | `--currency CNY` 确认 | rates 回到 `{"CNY":{"CNY":1}}`；预测 `-84.6 → -12`，delta `+72.6`，预测 `172.6`；readbackVerified |
| 3 | `--currency USD`（无 `--rate`，来自 CNY 汇率表）确认 | `rates={"CNY":{"USD":0.145}}`；`source=icost-currency-table`，`sourceModelId=0E5A0000-...-602`，`stale=true` 警告；预测 `-70.76`，`29.24` |
| 4 | `--rate 7.2`（不改币种）确认 | `rates={"CNY":{"USD":0.1388888888888889}}`，仅 rates 变化；预测 `-3.64`，`96.36` |
| 5 | `--currency CNY` 确认 | 回到 `{"CNY":{"CNY":1}}`；最终全库 diff 仅目标记录 `modifyTp/syncStatus` 变化（业务字段与基线一致），账户表 0 变化 |

证据文件保存在本机私有目录（不进 Git）。

`ICOST_CLONE_REALM=<克隆> python3 -m unittest tests/test_v05_clone_integration.py` 自动重复上述序列（含表汇率/显式汇率/改汇率/恢复/既有跨币种只读预演）；`tests/test_v04_clone_integration.py` 可一并回归。

## 4. 实机同步实测（sync ON；仅专用测试账户）

环境：iCost 4.7.0，sync ON；仅使用**专用测试账户「Agent CLI 测试账户」**（CNY，基线 rawPrice `0`，pKey `0E5A0000-0000-4000-8000-000000000101`，两条历史锚点 1.25/0）。保护测试账本「Agent CLI 测试」保持原 PoC 记录未动；**其余真实账户与既有记录未作任何修改**（最终全表 diff 证实）。因为受保护 PoC 账本必须空账户，测试记录通过官方 URL 建在普通账本的测试账户上（与 v0.4 步骤 3 一致）。

| 步骤 | 操作 | 结果 | 证据文件（`live/`） |
| --- | --- | --- | --- |
| 0 | 基线 | 测试账户 rawPrice 0；全表基线 dump | `live/dump-live-baseline.json` |
| 1 | 官方 URL `record add` 普通账本/测试账户 0.01 CNY（request-id `v05-cross-currency-20261226-01`） | 记录 `0E5A0000-0000-4000-8000-000000000403` 出现（官方 immediate readback 为 `READBACK_PENDING`，未重发；数秒后新鲜读取确认）；App 重算 rawPrice `-0.01`、syncStatus 1 | `live-00-add-confirm.json` |
| 2 | `record edit <id> --currency USD --rate 7.05 --restart-app --confirm` | confirmed / readbackVerified / format 23；rates `{"CNY":{"USD":0.14184397163120566}}`；dry-run 预测 rawPrice `-0.07`（0.01 USD×7.05=0.0705→0.07）；+~8s 记录 syncStatus `0→1` 且字段保持；App 重算账户 rawPrice **`-0.07`**，与预测逐分一致 | `live-10-cross-usd-dry.json`, `live-11-cross-usd-confirm.json`, `live-12-cross-usd-poll.json` |
| 3 | 舍入探针 `--rate 0.5`（0.01 USD→0.005 CNY） | confirmed；App rawPrice `0`（half-even 0.00；排除 half-up） | `live-20-rate05-dry.json`, `live-21-rate05-confirm.json`, `live-22-rate05-poll.json` |
| 4 | 舍入探针 `--amount 0.03`（0.015 CNY） | 首次 confirm 遇 `SOURCE_CHANGED`（App 退出/同步导致文件变化，写入前中止）；新鲜重试 confirmed；App rawPrice `-0.02`（排除截断 `-0.01`） | `live-30-amount003-dry*.json`, `live-31-amount003-confirm-a1/a2.json`, `live-32-amount003-poll.json` |
| 5 | 舍入探针 `--amount 0.05`（0.025 CNY） | confirmed；App rawPrice `-0.02`（十进制 half-even；排除 double/half-up 的 `-0.03`） | `live-40-amount005-dry-a1.json`, `live-41-amount005-confirm-a1.json`, `live-42-amount005-poll.json` |
| 6 | `record edit --currency CNY --amount 0.01 --restart-app` | confirmed；rates `{"CNY":{"CNY":1}}`；App rawPrice 回 `-0.01`，syncStatus 1 | `live-50-*.json`, `live-51-*.json`, `live-52-back-cny-poll.json` |
| 7 | `record delete <id> --restart-app` | confirmed；App 物理清除记录（recordLookup=null）；rawPrice 回 `0`，syncStatus 1 | `live-60-delete-dry-a1.json`, `live-61-delete-confirm-a1.json`, `live-62-delete-poll.json` |
| 最终 | 全表逻辑 diff（vs 步骤 0） | `ICRecordModel`、`ICAssetModel`、`ICCurrencyModel`、`ICMutipleBookModel`、`ICRecordTypeModelV2` 的业务行均 0 变化 | `live/dump-live-final.json` |

说明：步骤 4 首次 `SOURCE_CHANGED` 证明整文件乐观锁生效（写入前中止、无数据变化，`--restart-app` 已恢复 App）；重试使用全新捕获与计划哈希。所有 `--restart-app` 确认均显示 `appWasRunning/appQuit/appRestarted = true`，`openedUrl=false`。

## 5. 已知边界与未验证项

- **示例记录未修改**：克隆预演按 `--rate 7.05` 得到 12 USD = 84.60 CNY；真实记录与真实账户保持原样，待用户确认汇率后再对真实记录执行 `--confirm --restart-app`。
- **汇率来源**：iCost 内置 CNY 表可能长期未更新（超过 30 天），CLI 会警告；金融判断建议 `--rate` 显式给出并记录依据。表自动更新后无需改代码，`currencyRates` 会读取最新行。
- **舍入**：已验证 CNY 账户下 USD 折算的 half-even 与 0.0705 样本；其它账户币种（JPY 0 位、KWD 3 位）仅离线单元测试，未实机探针。
- **非 CNY 账户显式汇率**：`--rate` 在 HKD 等账户上需表中存在 `CNY->账户币种` 以构造 CNY 报价项，否则 `UNSUPPORTED_CURRENCY`；该路径仅在克隆/离线验证，未在真实 HKD 账户写入。
- **界面**：与 v0.4 相同，本机无法截图证明 UI 文本；验证口径为 App 重启后读取接受（syncStatus 0→1、字段保持、账户 rawPrice 逐分吻合）与全表 diff。
- **历史异常形态**：缺账户币种项/字符串值/inf/账户 UUID 键的旧记录可读取与编辑；未自动修复其旧 rates，除非用户改币种或传 `--rate`。

## 6. 测试命令

```sh
npm run check
npm test
ICOST_CLONE_REALM=<克隆> python3 -m unittest tests/test_v05_clone_integration.py
ICOST_CLONE_REALM=<克隆> python3 -m unittest tests/test_v04_clone_integration.py
```

- `tests/test_v05.py`（13 项）：真实账本 rates 形态矩阵、显式汇率/表汇率/回退、账户影响（同账户/旧新账户）、改汇率与改回 CNY、half-even 折算、非法/不适用汇率拒绝、非 CNY 账户双报价、旧 rates 缺项回退与不可用、JPY 精度、plan-hash 绑定汇率、doctor 策略。
- 完整测试实数见 README 与最终运行输出。
