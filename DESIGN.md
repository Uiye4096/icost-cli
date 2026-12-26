# iCost CLI v0 设计边界

> 本文保留首版设计。用户随后授权扩大 CLI 功能，当前已实现功能范围见 [V03_PLAN](docs/V03_PLAN.md)，账户直接数据库路线的后续调查见 [REALM_WRITE_PLAN](docs/REALM_WRITE_PLAN.md)，v0.2 目标与范围保留在 [V02_PLAN](docs/V02_PLAN.md)。原始库保护、未知结果不重发等安全要求继续有效；只允许测试账本的实现限制由新阶段授权替代。

## 目标

把已验证的固定 PoC 整理成可安装、面向 Agent 的独立命令工具。v0 先提供有明确语义的只读查询、写入预演，以及只对测试账本开放的支出新增；不是完整记账后台。收入、转账、历史改删、财务总额/退款报销分期折算、UI 和 MCP 留到后续。

## 已验证事实与证据

- 本机 iCost 4.7.0、Realm schemaVersion 25101000101。
- 测试账本名称 `Agent CLI 测试`，ID `0E5A0000-0000-4000-8000-000000000001`。
- 已存在唯一一笔测试记录 `0E5A0000-0000-4000-8000-000000000401`，0.01 CNY，分类应用软件，accountId null，noCount/noBudget true。此次开发只读取它，不另记账。
- 官方 `icost://expense?...` 成功路径可直接保存，同时可能另外打开空白记账弹层。不能按 UI 是否退出判断成功，也不能重复点击保存。
- URL 参数必须采用百分号编码（空格 `%20`，字面加号 `%2B`），不能用 form-style `+`。
- 验证原始证据在 `/tmp/icost-cli-research/rfc3986-poc-final.md`、`url-encoding-followup.md`。PoC 源码可参考该目录的 probe.py、probe-books.cjs、prepare-request.py、poc-submit.py。它们是研究资料，不应成为成品运行时依赖。

## 技术选择

- Python 标准库实现 CLI、Decimal 校验、临时快照和持久化操作状态；Node helper 使用项目本地锁定的 Realm 20.2.0 读取临时副本。
- 不启动 MCP/HTTP/守护进程，不依赖 Codex 或 Pi 才能运行。
- Node 依赖通过该项目 package.json/package-lock.json 管理；可以局部 npm install，不全局安装，不依赖六月的历史测试目录或 `/tmp` 脚本。
- 使用少量清楚分工的模块；不引入框架、过多适配器或不需要的抽象。

## 命令约定

建议入口 `./bin/icost`；本轮不改 shell 配置或创建全局安装。

```text
icost doctor --json
icost books list --json
icost categories list --book <name-or-id> --json
icost records list --book <name-or-id> --limit 20 --json
icost records list --book <name-or-id> --from YYYY-MM-DD --to YYYY-MM-DD --json
icost record add --book <name-or-id> --category <name-or-id> --amount <decimal> --currency CNY --request-id <id> [--note <text>] --dry-run --json
icost record add <same arguments> --confirm --json
icost operations show <request-id> --json
```

- 不传 --confirm 默认预演；不能同时 --dry-run 和 --confirm。
- `--json` 供 Agent 调用，输出稳定结构（成功/错误均有 status/code 等），不夹杂日志；失败有非零退出码。默认人类可读输出。README 记录 flags 的准确位置。
- 查询必须有分页/limit 上限，默认不输出全部账目；日期为本地日期半开区间 [from,to)，默认时区 Asia/Shanghai，输出说明时区；拒绝颠倒或无效日期。
- books 默认有效未归档，categories 排除已删除/归档，records 默认 status=0。保留原始类型/金额/币种/账户/标记等字段，不臆算净支出，不合并货币。
- 账本或分类同名歧义必须拒绝；支持稳定 ID。CLI 自己的数据缓存不能作为已保存/新鲜的证据。

## 快照读取

1. 正式源路径默认为 `~/Library/Containers/com.gostraight.smallAccountBook/Data/Library/Application Support/default.realm`。
2. 使用每次新建、权限700的一次性临时目录。捕获前源 SHA256、复制后源 SHA256、复制后副本 SHA256 必须一致，否则停止，不自动反复重试。
3. Node helper 严格限制输入到该次临时副本路径（拒绝 live 路径/符号链接）；允许升级副本，关闭后 readOnly 重开，提取当前命令需要的范围，再关闭并清理副本。
4. 这只是经过哈希校验的副本读取，不是 Realm SDK pinned live transaction snapshot；输出 capturedAt/sourceChangedAfterCapture/cloudFreshness=unknown，不假装已与手机/iCloud对齐。
5. 支持的 app/schema 版本不匹配时查询/写入清楚拒绝；doctor 尽量报告具体缺失项。只读命令不得创建应用账目、打开应用或修改用户应用设置。

## 写入的安全边界

- 只支持 expense + CNY；只允许测试账本的上述名称和稳定 ID 同时匹配，其他账本即使 --confirm 也拒绝。账户必须为空；强制 noCount/noBudget=true。v0 暂不提供打开真实账本写入的后门参数。
- Decimal 校验金额为正、有限、最多两位小数，输出规范十进制文本；不要用浮点累计或精度截断。
- request-id 限ASCII字母数字/横线/下划线、长度1..64。备注包含明确机器标记 `icost-cli:<request-id>`，用户 note 若允许须独立保留，并纳入规范意图比较，不能让内容覆盖机器标记。
- 发送前从新副本查询：核验唯一有效账本、分类和完整意图。使用 fcntl 全局操作锁 + sqlite3 或等价原子持久化日志，保存规范意图、状态、时间与返回的pKey。操作状态保存在用户本地应用支持目录，权限受限，路径允许独立测试环境配置；不放项目根目录。
- 同 request-id 不同意图必须拒绝。相同已保存记录只有在读回金额、币种、账本、分类、备注、空账户和flags全部一致时才返回 already-recorded，不能仅凭本地日志假定已保存。
- 在 URL opener 前原子持久化 pending/attempted。崩溃、超时、open失败或未读回时保留未知状态，禁止同请求自动重发。提供 operations show 查状态，不自动恢复、删除日志或换ID掩盖失败。
- 官方 URL 用 `%20` 等正确编码；opener 成功后只表示已投递。再次获取新副本，完整匹配且恰好一条才返回 confirmed + recordId；否则 pending/unknown，不能宣称成功。重复请求走读回而非再次打开URL。
- 无 UI 自动点击、无直接写 Realm、无未经确认的写入、无自动后台重试。

## 本轮验收

- 单元测试使用离线夹具和注入 opener，严禁真实 open、真实 Realm 写入或 GUI 测试。
- 覆盖编码/保留字符、Decimal、重复/歧义、版本与路径拒绝、日期边界、limit、默认dry-run、其他账本写入拒绝、已保存去重、不同意图拒绝、pending不重发、发送前日志、并行锁、错误JSON。
- 依赖安装与 Python/Node 语法或类型检查、聚焦测试通过。
- 真实只读验收：doctor、books、categories、records 读出上述已知测试记录，record add dry-run 返回正确编码且不打开URL。只读验收前后测试账本仍恰好1条，pKey不变。
- 不重复 PoC 资金写入。需要额外真实测试时先报告范围，由上级/用户决定。
- README 给出安装、命令、安全限制和当前验证范围；不声称生产可用、全功能支持或严格exactly-once。所有运行时路径必须独立于 /tmp 研究目录。
