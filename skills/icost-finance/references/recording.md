# 记账与账户判断

## 从表达得到可执行意图

区分支出、收入、转账；转账不是支出加收入。提取金额、币种、日期/时间、账本、分类、账户和备注。使用现有账本/分类/账户的稳定 ID；CLI 会再次检查官方 URL 所用名称是否唯一。

“今天午饭 30 元”可根据对话和现有账本规则解析。只有当前语境已确定使用“日常”时才沿用；不把账本空值的历史记录强行并入“日常”。时间使用 Asia/Shanghai；截图交易时间优先于截图拍摄时间。不要凭 `$` 判定 USD，也不要把外币消费金额直接写到 CNY 账户。

使用 CLI 获取所需 catalog/记录，或调用辅助脚本一次捕获相同快照内的目录和记录：

```sh
python3 ~/.codex/skills/icost-finance/scripts/finance_helper.py snapshot \
  --output "$HOME/Library/Application Support/icost-cli/finance-input/snapshot-本次唯一名称.json"
```

缺省范围为最近 12 个日历月。`--from YYYY-MM-DD --to YYYY-MM-DD` 可指定不超过 367 天的半开区间；不要为简单查询读取不相关历史。输出文件必须是新路径，不覆盖以前的核对材料。

## 账户和分类的证据顺序

1. **明确付款证据**：用户指明账户、截图卡尾号、可核对的付款方式；优先于历史频率。平台名称不等于扣款账户，支付宝可从银行卡扣款。
2. **已确认的当前对话规则**：例如“这趟旅行都用某卡”；仅用于适用范围。
3. **相同商户或订阅**的重复交易，其次同类别、同币种、同账本的近 30/90 天记录。小样本、付款方式变化或多个账户接近时，不将最高频直接视为确定事实。

先排除隐藏、归档、不可记账、币种不符、账本范围不符或名称歧义的账户。不能从支出历史推断收入入账账户，也不能从主要付款账户推断转账两端。

```sh
python3 ~/.codex/skills/icost-finance/scripts/finance_helper.py suggest \
  --snapshot /本机私有目录/snapshot.json --book 日常 --currency CNY \
  --type expense --category 分类ID --merchant 商户关键字
```

`--category` 和 `--merchant` 可省略；分类参数必须是 ID。输出至多两个候选、选用的样本组、各组支持笔数及完整分母。少于 3 条的商户/分类样本不会单独决定排序；仍会显示其证据。不可用/空账户记录保留在分母中，不能把“剩下唯一候选”误报成 100% 把握。商户匹配只是备注中明确关键字匹配，不是智能识别整份备注；关键字要由当前交易确定，不使用“支付”等泛词。

助手可在付款证据明确，或近期同一商户模式稳定且无相反证据时自行选定。只有总体频率、单次样本、历史陈旧、近期习惯相反或两个候选接近时，询问：“这笔用 A 还是 B？其他账户也可以。”不要把历史占比包装成模型正确概率。每次用新数据重评，不把某个卡尾号或一次实验记录硬编码到 skill。

分类同样先尊重用户指定，再匹配已有商户/用途；咖啡可归饮品，替朋友垫付不一定是自己的消费。分类存在同名、用途混合或退款报销语义不明时只询问影响记账的部分，不自动新建分类。

## 正式 CLI 调用

使用 `subprocess.run([...], capture_output=True, text=True, timeout=90)`，先解析 stdout JSON，再处理退出码。`apiVersion` 必须是 2；需要其它版本时先核实契约。

```text
~/Code/icost-cli/bin/icost record add --type expense --book <账本ID或default>
  --category 分类ID --account 账户ID --amount 30.00 --currency CNY
  --date YYYY-MM-DD --time HH:mm --note 午饭 --request-id 本次固定ID
  --dry-run --json
```
（内置默认账本 `--book default` / `默认账本` 会按 iCost URL Scheme 协议自动省略 URL `book` 参数，使 App 写入 `mutipleBookPkey=null` 并匹配默认分类。）

预演成功且意图与用户指令一致后，以完全相同字段将 `--dry-run` 换成 `--confirm`。这一步由助手执行，无需让用户复制命令或再次批准同一笔。未指定账户且也无法推断时，询问候选；不能为了快速通过而静默改成无账户。

同一请求 ID 在预演、确认和核对中保持不变。无来源交易号时可生成 UUID 并保存本次意图；不要从当前秒数反复生成新 ID。对同一截图的重发或“刚才那笔”先查看之前结果，不当成新指令再记一遍。来源交易号也不能证明所有字段都匹配。自 v1.2.4 起 `record add` 默认把 `remark` 设为 `--note` 原文（不传为空），不再添加 `icost-cli:<request-id>` 水印；幂等与确认记录映射由本机 `~/Library/Application Support/icost-cli/request-ledger.json`（`ICOST_REQUEST_LEDGER_PATH` 可覆盖）维护并兼容旧前缀记录。仅当旧流程明确依赖备注标记时才加 `--embed-request-id`。

转账必须传 `--from-account`、`--to-account`、显式日期及时间，不传 category/account。本机保存完整匹配后可以报告已记；手机同步只有用户或获准的手机侧证据能确认。遇到 pending 保留请求，明确“结果尚未核实”，不自动重发或重启 App。

## 直接 Realm 写入：改删记录、改名、余额调整（v0.4/v0.5）

只处理用户明确要求的单笔操作；先读 `docs/V04_REALM_WRITES.md` 与 `doctor.writePolicy.directRealmWrites`。官方 URL 仅新增记录和 CSV；以下改删/账户操作走直接 Realm 写入，不打开 URL。

1. `icost record edit <记录ID> [--amount|--category|--note|--strip-marker|--date|--time|--book|--account|--clear-account|--currency|--rate ...] --dry-run --json`
   - 支持普通 type 0/1 记录，以及独立的 `cancelled_like`（`type=0, claimStatusType=0`, 无其他活跃成员）`claimId` 支出与合法 `fromAccountId` 支出（`toAccountId` 为空且 `fromAccountId == accountId` 或 `accountId` 为空；改账户/解绑时同步 `fromAccountID` 并保持 `claimId` 元数据不变）；转账、余额锚点、活跃/部分/已结清报销（`type=4` 或 `claimStatusType != 0`）、退款、分期、手续费/优惠、自动记账等会返回 `*_UNSUPPORTED_RECORD`，说明需在 iCost App 改。
   - 备注默认只保留记录上实际存在的旧 `icost-cli:` 标记（不存在的不会被创建；无标记记录直接写 `--note` 原文或清空），显式 `--strip-marker` 仍可剥离首行旧标记。改币种时 `rates` 重写为 `{"CNY":{<币种>:rate}}`（非 CNY 账户再加 `{账户币种:{<币种>:rate}}`，CNY 为 `{"CNY":{"CNY":1}}`）。记录可留在原账户上改用异币种；`--rate NUM` 表示 1 记录币种 = NUM 账户币种（无账户为 CNY），不传则用 iCost CNY 汇率表（过旧会警告）。单独 `--rate` 可改既有跨币种记录汇率。同币传 `--rate` 报 `RATE_NOT_APPLICABLE`，非法/<=0/NaN 汇率报 `INVALID_RATE`，缺率报 `UNSUPPORTED_CURRENCY`。改账户/账本会影响余额与统计；dry-run 的 `exchangeRate`/`accountImpact` 给出汇率来源与预测余额（ROUND_HALF_EVEN），但写入不改账户，iCost 打开/同步后重算。
   - `--account` 显式换账户仍要求目标账户币种与编辑后币种一致；`--clear-account` 解除绑定。真实记录改汇率前先向用户确认汇率数值与依据（如 `1 USD = 7.05 CNY`），不要自行替用户决定汇率。
2. `icost record delete <记录ID> --dry-run --json`：软删除；开同步时 App 下次启动清除该行。
3. `icost account rename <账户ID或名称> --name <新名> --dry-run --json`：活动未归档账户且新名唯一；有活动关联记录时会做同值刷新；建议 `--restart-app`。
4. `icost account balance-adjust <账户ID或名称> --to <目标> --dry-run --json`：仅 CNY/USD/HKD；生成原生 type=2 锚点并同步账户 price；目标可 0 或负。存在未来日期记录/锚点时拒绝。

核对预演 `changes/warnings/planHash` 后，用相同字段 `--confirm`（可加 `--plan-hash`、`--quit-app` 或 `--restart-app`；`--restart-app` 与官方 URL 派发均默认 `open -g -j` 后台隐藏启动不抢焦点，需要切前台时加 `--foreground` 或设置 `ICOST_FOREGROUND=1`）。iCost 运行中且未传退出选项会返回 `APP_RUNNING`。确认成功要求 `status=confirmed` 且 `readbackVerified=true`；每次确认前 CLI 自动做全量 Data 备份并返回 `backupPath`。`pending / READBACK_MISMATCH` 不重复写，保留备份并告知用户。未经用户明确授权，不对真实账户/真实历史记录执行直接写入。
