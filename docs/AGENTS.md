# icost-cli

这是独立的本机 iCost CLI 项目，不属于 Paseo 仓库。先阅读 [DESIGN.md](DESIGN.md)。下文路径以仓库根目录为基准。

- CLI 官方 URL 投递默认使用 `open -g -j`，请求隐藏启动且不切前台；单条记账和 CSV 导入均不需要额外传 `--background`（该参数保留兼容）。后续 Agent 使用 `bin/icost` 的预演/确认流程，不另写普通 `open` 命令绕过隐藏启动、意图校验和去重。查询/预演不启动 App；不要为隐藏窗口强制退出或丢弃用户表单。App 自身仍可能显示提示，不能把默认隐藏承诺为绝不弹窗。

- CLI v1.2.4 去除 `record add` 默认水印与读回轮询：`record add` 默认把 `remark` 设为 `--note` 原文（未传为空），不再写入 `icost-cli:<request-id>`；请求 ID 幂等、防重与 `requestId -> {recordId, fingerprint, createdAt}` 映射改存本地账本 `~/Library/Application Support/icost-cli/request-ledger.json`（`ICOST_REQUEST_LEDGER_PATH` 可覆盖），同时兼容识别历史带前缀记录；保留默认关闭的 `--embed-request-id`。`record add --confirm` 派发前经只读 `recordBaseline` 抓取目标账本活动记录 ID 基线，派发后在 `ICOST_READBACK_TIMEOUT`（默认 10s）/`ICOST_READBACK_INTERVAL`（默认 0.5s）窗口内轮询新增记录并按完整意图核对，修复 iCost 4.8.0 异步落盘约 2 秒可见导致的 `READBACK_FAILED` 误报；`record edit` 默认不创建/伪造不存在的 marker，`--strip-marker` 仍可用。详见 `docs/CLI_CONTRACT.md`「record add」「本地状态」。
- CLI v1.2.3 修复备份符号链接权限：`backup_realm_data` 在支持 `os.lchmod` 的 macOS 上恢复符号链接自身 `mode`，避免 umask 022 下容器内 `0700` 符号链接复制后变为 `0755`、导致 `backupVsManifest` 不一致而误报 `BACKUP_FAILED`；备份校验逻辑未放宽。详见 `docs/CLI_CONTRACT.md`「确认前检查与备份」。
- CLI v1.2.2 修正 `ICMutipleBookModel`/`ICRecordTypeModelV2` 活跃状态判定：`status` 0 与 1 均为活跃、2 为软删除；`books list/show`、`records`/`categories`/`budget` 的 `--book` 解析以及 `book rename/archive/unarchive` 读回核对均兼容 0/1，修复 App 自建账本（`status=1`）全部漏读。详见 `docs/CLI_CONTRACT.md`「账本管理」与 `docs/DATA_SEMANTICS.md`。
- CLI v1.2.1 新增 24 小时本地更新缓存与轻量提醒：普通命令只读 `~/Library/Application Support/icost-cli/update-check.json`（`ICOST_UPDATE_CACHE_PATH` 可覆盖，绝不放入 `backups/`），有新版时 JSON 返回 `meta.updateHint`、文本模式向 stderr 打印一行，不污染 stdout；缓存过期、缺失或损坏时后台异步短超时刷新，不阻塞、不影响退出码，`ICOST_NO_UPDATE_CHECK=1` 可禁用。详见 `docs/CLI_CONTRACT.md`「更新提醒与本地缓存（v1.2.1）」。
- CLI v1.2.0 新增 `icost backups list`（只读白名单扫描）与 `icost backups prune`（默认 dry-run、`--plan-hash --confirm`、删前只读 `reconcile` 健康门禁、`--force` 仅限显式授权）。每次批量写入并核验 `reconcile` 无差额且 `syncStatus=1` 后，主动提醒用户运行 `icost backups prune`；备份根目录中的私有 git bundle、手动文件、符号链接与无效目录永不列出、永不删除。详见 `docs/CLI_CONTRACT.md`「备份管理（v1.2.0）」。
- 不修改应用包、iCloud/同步设置；真实账目与资产账户只通过已授权的 v0.4 受控写入命令、默认预演且显式确认才可改，并必须先做全量 Data 备份。未经明确授权不得在真实账户上做实验性写入，也不得凭内部方法名虚构 API。
- 2026-11-03 的直接数据库调查（docs/REALM_WRITE_PLAN.md 与早期私有实验记录）已产出 v0.4 直接 Realm 写入协议；实现与验收见 docs/V04_REALM_WRITES.md。不得扩大写入面到未验证记录类型、账户创建/归档/删除或未经评审的新字段；跨币种改记录时必须按协议重写 rates 并处理账户币种约束。
- Realm 只读查询始终走私有临时副本；Realm 写入只允许在 iCost 已退出（或 --quit-app/--restart-app 优雅退出）后，经 bin/icost-realm-writer（Realm Core 13.22.0，disable_format_upgrade=true，格式 23 / schema 25101000101 或 26081900101 断言，整文件 SHA-256 锁）执行，绝不直接让当前 Realm JS 指向原库；格式升级仅允许发生在一次性临时副本。
- 当前实现阶段为 CLI v0.5：v0.3 的官方 URL 多币种新增/同币转账/CSV 导入（仍默认预演）、v0.4 四项受控直接 Realm 写入（record edit/delete、account rename、account balance-adjust），以及 v0.5 跨币种记录编辑与汇率换算（record edit --rate、真实协议 rates、ROUND_HALF_EVEN 余额折算预演；见 docs/V05_CROSS_CURRENCY_RATES.md）；v0.2/v0.3 目标保留在 docs/V02_PLAN.md、docs/V03_PLAN.md。DESIGN.md 的测试账本限定是 v0 历史范围。不能只凭 open 命令成功声称记账成功。
- 生产默认护栏：实验或测试写入只在保护 PoC 账本「Agent CLI 测试」和用户专门授权的测试账户（如「Agent CLI 测试账户」）上验证；真实账户写入需用户明确授权并保持 dry-run→确认→备份→读回流程。
- 2026-11-03 用户追加授权：允许 Codex 原生电脑操作暂时使用前台，研究账户管理界面；仅导航/查看，不保存、创建或修改账户，不调整余额、不隐藏/归档/删除，不新增或改删任何真实或测试账目。不得用 AppleScript/JXA/自制 AX/CGEvent 替代原生 computer-use。遇到不明副作用、含用户输入的未保存表单或系统授权阻断就停止报告；明确空白的默认表单可取消，不得丢弃用户草稿。
- 上述只读 UI 调查已于 2026-11-03 结束，见 docs/ACCOUNT_UI_RESEARCH.md。已批准的唯一 Codex Agent 完成两轮导航并停止，母会话独立核对既有账户投影与保护测试记录均未变；不得凭历史授权自行继续前台操作或写入。
- 该次授权只允许母 Agent 创建一个 Codex Agent，该 Agent 不得继续分派任务。除明确的新授权外，不自行创建下级 Agent。
- 2026-11-03 用户要求财务页面无需手动命令刷新；本机页面使用 `src/finance_server.py` 的 `127.0.0.1:51241` 只读接口，入口为 `~/Applications/iCost 财务.app`（独立冷启动遇到系统数据目录访问拒绝，尚未通过；当前接口从获准环境运行），tmux 会话名 `icost-finance-viewer`。只在首次启动或点击刷新时捕获一次私有副本，不轮询、不提供写入接口。原独立 HTML 保留离线查看，刷新按钮跳转到本机页面。
- 不启动无关服务或后台轮询，不全局安装依赖、不修改 shell 配置、不修改 Paseo。
- 所有数据留在本机；真实数据库/快照/账目输出、操作日志、node_modules 与本机编译的写引擎二进制不入 Git。
- 每次改动运行涉及模块的测试与项目提供的类型/语法检查；不要运行 Paseo 测试或重跑未改动且已有结果的测试。测试不能调用真实 URL opener。
- 修改已有文件用精确 edit；不覆盖其他 Agent 同时编辑的文件。
