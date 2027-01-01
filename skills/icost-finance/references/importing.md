# 原始账单、逐行核对与整批确认

## 读取与映射

先识别文件格式、实际表头、导出范围和来源账号。处理用户给的文件，不登录或下载其他账单。保留原始文件；只在本机私有目录生成映射、核对结果和 CSV。

辅助脚本提取原表文本：

```sh
python3 ~/.codex/skills/icost-finance/scripts/finance_helper.py table \
  --file /本机私有目录/bill.csv --encoding utf-8-sig --header-row 1 --limit 40
```

CSV 编码不符时先核实后指定 gb18030 等，不用忽略错误或乱码继续。XLSX 通过当前 Python 环境已有的 openpyxl 只读提取；多 sheet 时先列出名称，再传 `--sheet`。公式被拒绝，Excel 数字单元格单独提示；长交易号若已被 Excel 舍入，不能补猜原始号码。旧 XLS、加密文件、PDF 或图片不是这个表格接口的输入；按可用本地工具提取，无法可靠识别则请用户提供可读版本。截图默认在当前会话识别，不把文件发送到外部 OCR。

`sourceRow` 为 CSV 逻辑行号 / Excel 行号；`truncated=true` 表示只读到部分，继续选取其余范围，不能把预览当作全部账单。先找出真实表头、交易行范围，区分导出说明、汇总和空行；每个真实交易行都必须归入 include/exclude/review。

按实际列映射，不依赖固定列序号：

| 内容 | 常见列名或线索 | 处理 |
| --- | --- | --- |
| 日期时间 | 交易时间、入账时间、交易日期 | 明确哪个是付款时间、时区及分钟；缺失的时间先核对，不默认伪造 00:00 |
| 金额和方向 | 金额、收入/支出、借方/贷方 | 金额保留文本，以来源语义确定方向；负数不能直接取绝对值后猜支出 |
| 来源交易号 | 交易单号、流水号 | 保留前导零，区分来源账号；不是商户订单号就不要混用 |
| 账户 | 支付方式、卡尾号、账户 | 平台不是付款账户；按记账参考的证据顺序解析 |
| 分类与备注 | 交易类型、商品、对方 | 对应现有 iCost 分类；完整备注不得覆盖 CSV 导入标记（`icost-cli:import_<batch-id>_rN`，由 CLI 自动生成，无需写进 `note`） |
| 状态与关联 | 成功、关闭、退款、冲正 | 已关闭/未发生交易可注明原因后 exclude；退款、报销、手续费、分期、信用卡还款等不能简单当普通收支 |

不要重复导入支付平台付款和银行同一笔扣款。只同日同额是疑似，不足以自动删除或跳过。用户确认确为独立交易时记录理由；查重脚本仍保守阻止时，用人工核对后的单独 CSV 走同样预演和整批确认，不改 ID 规避既有尝试状态。

## 规范中间文件

Agent 根据原表和 catalog 建立以下 JSON。`expectedRows` 是全部真实交易行数，必须包含排除和待核对行；不是预览条数。该文件同时保存来源与 request-id 对应，跨次复用。

```json
{
  "source": "wxpersonal",
  "expectedRows": 3,
  "rows": [
    {"sourceRow": 8, "sourceId": "000123456", "disposition": "include",
     "type": "expense", "book": "账本ID", "category": "分类ID", "account": "账户ID",
     "amount": "30.00", "currency": "CNY", "date": "2026-11-01", "time": "12:30", "note": "午饭"},
    {"sourceRow": 9, "disposition": "exclude", "reason": "交易已关闭，未付款"},
    {"sourceRow": 10, "disposition": "review", "reason": "退款关联尚未确认"}
  ]
}
```

`source` 是稳定的“平台+来源账号”命名空间，1–12 位小写字母或数字，不含文件名和导出日期。由 `source` 和 `sourceId` 生成 `fin_<source>_<sourceId>`；同一来源交易始终是同一 request-id，长度必须满足 CLI 64 字符限制，不截断、不自行引入哈希。若交易号没有可用字符、过长或缺失，生成一次 UUID 作为显式 `request_id`，把映射保存在私有材料中并复用；这样的行跨文件仍须查重，UUID 本身不是防重依据。

include 行必须显式填写日期、时间、币种、金额文本和备注。`no_count` / `no_budget` 如有填写须为 JSON 布尔值，不默认排除真实消费。转账用 `from_account` / `to_account`，不能同时填 category/account。

## 核对与生成 CSV

捕获覆盖所有拟导入日期的快照；不在快照范围中的记录一律待核对。跨度超过 367 天时分时段读取，分别核对，不能凭最近 12 个月快照宣称全历史无重复。

```sh
python3 ~/.codex/skills/icost-finance/scripts/finance_helper.py review \
  --snapshot /本机私有目录/snapshot.json --input /本机私有目录/normalized.json \
  --output /本机私有目录/review.json --csv-dir /本机私有目录/csv-new
```

辅助脚本复用 CLI 的 `prepare` / `matching_record`，不打开数据库、不投递 URL：

- `ready`：字段和 catalog 可匹配，覆盖的快照中未发现重复线索。不是保证此前从未记过。
- `duplicate`：相同 request-id 且全部意图字段匹配（本机 `request-ledger.json` 已确认的 `recordId`、CSV 导入标记或历史 `icost-cli:` 标记），或中间文件里来源 ID 和全部意图完全一致；跳过并保留对应关系。
- `review`：同 ID 不同意图、历史同日同币同类型同额、同批次疑似重叠、未覆盖日期或字段缺失；不生成可提交 CSV，先解决。
- `exclude`：保留人工说明的排除原因，不伪装成已导入或重复。

所有计数之和应等于 expectedRows；合计按币种、收支/转账分别列出。没有 review 行时才输出 ready 行，每份最多 50 行、1 MiB；原记录仍保存在中间 JSON。新文件仅创建，不覆盖此前已审核材料。更改字段后创建新核对版本，同时保留已有 request-id、批次和写入状态。

## 一次确认与执行

每份 CSV 先运行：

```text
~/Code/icost-cli/bin/icost records import --file /私有目录/part-001.csv
  --batch-id 本次固定批次ID --dry-run --json
```

汇总所有分片的新增笔数、分币种金额、排除/重复和待核对项，给用户一次整批确认。大批次确认可以覆盖明确列出的多个分片，不逐行或逐片反复问。用户确认的是这份具体计划；文件、映射、金额或目标改变后，需要重新核对受影响的计划。

确认后，以相同文件、batch-id 和预演返回的 `planHash`，增加 `--confirm --plan-hash`。这是现有 CLI 需要的本地校验，不自行增加其它校验机制。预演必须先成功；只传 --confirm 不能省去预演。

任一分片出现 pending/IMPORT_STOPPED、未知投递或读回失败，停止后续分片。此前成功不会自动回滚。保存原 CSV、batch-id、request-id 和计划，报告已核实、已重复、未知、未发送的数量；不改 ID 或文件以规避保护。恢复沿用原批次并按 CLI 契约读回；写入结果不确定时不能通过“再导入一次”核实。
