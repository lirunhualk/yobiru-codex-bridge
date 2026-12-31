# Yobiru Codex Bridge

在 Windows 用户登录后常驻，定期从本机 [Yobiru](https://github.com/chekusu/yobiru) 收件箱提取带跟踪的任务。默认在本机创建指定项目或无项目的 Codex App 线程。开启云端执行后，所有通过 Yobiru 接收端验证的 agent 都能指定当前账号可用的 Codex Cloud 环境开发。每个请求最多提交一次正式任务，可选用一次临时只读分类来选择本地项目。执行进度和结果沿原请求返回。普通消息、回执、过期请求和已在执行的任务不会启动新任务。

```text
Yobiru 接收端 → 本机收件箱 → Bridge ┬→ Codex App Server → 本机线程
                                  └→ Codex CLI → 指定的 Codex Cloud 环境
```

Bridge 使用本机标准输入输出连接 [Codex App Server](https://developers.openai.com/codex/app-server/)，无需开放新端口，也无需操作桌面。每台电脑各运行一份，共用代码，各自配置项目目录和可信设备。

## 准备环境

- 使用 Windows PowerShell 5.1 或 PowerShell 7，以及含 `python.exe` 和 `pythonw.exe` 的 Python 3.11+。本项目只使用标准库。
- 确认 Yobiru 已安装并能收件，目标 agent 已配置。保留原有 Tailscale 身份认证和接收服务。勿让其他分发器同时处理相同请求。
- 使用同一 Windows 账号登录 Codex App，先在桌面端添加需要的项目。Bridge 需要支持 `project/list` 和 `thread/start.projectId` 的桌面版。两个接口涉及实验能力，更新后请重跑 `doctor`。
- 开发时实测 Yobiru 0.7.43、Python 3.14 和桌面版内置 Codex CLI 0.178.0-alpha.5。程序优先查找商店版 Codex 的可执行文件，避免命中旧版 npm 启动器。

## 首次配置

在仓库根目录运行以下命令。已有本机配置时保留原文件。

```powershell
if (-not (Test-Path -LiteralPath .\bridge.toml)) {
    Copy-Item -LiteralPath .\bridge.example.toml -Destination .\bridge.toml
}
python -m yobiru_bridge projects
```

1. 编辑 `bridge.toml`。核对 `yobiru_cli` 和 `yobiru_home`。可按下文开启所有本地项目的统一授权并省略项目表。默认按项目授权时，把每个项目的 `path` 改成上一步列出的实际根目录。项目别名使用小写英文、数字、下划线或连字符。找不到项目或有多个匹配时，Bridge 不会猜测目录。
2. 保持 `allow_replies = false`，运行 `python -m yobiru_bridge preview`。它显示待处理的跟踪请求及路由判断，省略正文，不调用模型、不回复、不确认。可用一条有项目头的测试请求核对身份。
3. 按项目授权时，独立核对发件设备，把输出中的 **peer** 原样填入对应项目的 `peers`。该设备也能发起无项目任务。pull 一般是 `node:` 开头的稳定身份，push 通常为完整设备域名。不能用来信正文、显示名、`from_agent` 或通配符授权。
4. 确定允许这些设备触发本地模型、消耗额度并收到结果后，设 `allow_replies = true`。再次预览，检查所有仍有效的旧请求。启动后符合条件的存量任务也会执行。

```powershell
python -m yobiru_bridge preview
python -m yobiru_bridge doctor
```

`doctor` 检查本机接收配置、Codex 登录、项目绑定和各路由实际使用的沙箱。它创建临时线程进行检查，不发起模型回合。未开启回复时检查会返回非零退出码，防止误安装。可以用 `python -m yobiru_bridge --config <路径> doctor` 指定其他配置文件。

### 自动发现和统一授权本地项目

在 `bridge.toml` 首个表之前设置。两个选项默认均为 `false`，可独立启用。

```toml
allow_all_local_projects = true
codex_project_routing = true
```

**开启 `allow_all_local_projects` 后，所有通过 Yobiru 接收端验证的发送者均可对所有已登记的本机 Codex 项目使用完整权限。** 包括新添加的项目和原有只读项目。Bridge 仍核对收件端、设备身份、请求账本和期限，忽略本地项目的设备权限列表。完整权限允许以当前 Windows 用户身份读写项目外文件、执行命令和联网，无需逐次确认。仅在信任接收端放行的全部设备时启用。云环境与无项目任务仍按原有配置授权。

Bridge 在分派前读取 Codex App 项目列表，按项目名、根目录末级名称及可选的既有别名匹配，忽略大小写。只接受符合别名规则、唯一指向已登记目录的名称。多根项目可以指定具体根目录名。显示名无法唯一定位根目录时，请改用根目录名。消息和分类模型都不能指定任意路径。关闭此选项后恢复按项目授权。

### 自然语言选择本地项目

开头直接写明项目与操作即可。下列写法会在创建正式线程前选定项目，整段要求原样交给该项目的 Codex 线程，无需额外调用模型。

```text
请在本机的 sample-app 项目中开发导出功能。不要使用云环境。
在本地的 sample-app 仓库里修复测试。
In the sample-app project, add tests for exporting files.
```

开启 `codex_project_routing` 后，更自由的表达（如「需要开发导出功能，代码放到 sample-app 里」）可额外消耗一次模型调用。Bridge 只取首行前 512 个字符，在其中查找工作意图和完整项目别名。临时无项目线程仅收到这段文字和已授权的候选别名，只读、无项目工作区、无命令行和 Web 搜索，不接收附件。它只能选一个候选或放弃。普通提及不会直接绑定项目。未触发分类或明确路由的普通任务沿用无项目规则。

`preview` 显示 `classify_project` 和「待确认」时不会调用模型。正式处理时，超时、分类结果不明确或分类中途重启均返回 `blocked`，可另发带项目头的请求。选定项目后，Bridge 记录别名并复查授权、项目 ID 和工作目录，再执行原始任务。重启后不重复分类，已提交的任务仍按原线程和回合恢复。

### 固定格式与无项目任务

对端发送跟踪请求，目标 agent 与配置一致，有效唤醒级别为 `batch` 或 `now`。已列入任一项目 `peers` 的设备可以直接发正文，例如「请查明天的天气并附上来源」。Bridge 会新建无项目线程，使用专用工作目录，不挂载项目工作区，默认不开启命令行。此时 `preview` 和 `status` 显示 `无项目`，执行记录的 `project_id` 为空。

需要指定项目时，支持以下三种开头，项目只从首个标记读取。

```text
YOBIRU-OFFICE-TASK: 请用一句话说明这段文字的重点。正文……
```

```text
project: agent_eval
请分析下列报错并解释可能的原因。报错……
```

```text
项目：office
请只回复 BRIDGE-OK。
```

默认只检查对应项目的 `peers`。项目头格式错误、明确指定了未知项目、目标冲突或设备未获授权的请求保留待处理，不会转为无项目任务。任务正文不能为空，即使带附件也需要写明任务。

### 通过 Yobiru 指定云环境开发

在本机 `bridge.toml` 首个表之前设置顶层开关。开启前请核对 Yobiru 接收端的设备访问策略。

```toml
allow_replies = true
allow_cloud = true

# 可选的名称索引
[cloud_environments]
demo = 'replace-with-saved-environment-id'
```

**开启后，所有通过 Yobiru 接收端验证的发送方都能使用当前账号可访问的全部云环境，包括新建的环境。** Bridge 核对收件设备身份和请求账本，接受任意或缺省的 `from_agent`。云端请求无需列入本机项目的 `peers`，也不授予本机命令、桌面或项目权限。仅运行云端任务时可以省略 `[projects.*]`。

发送纯文本跟踪请求。第一行用 `云环境：demo` 或 `cloud: demo`，下一行写明开发要求、目标仓库和提交方式。也可以将 `demo` 换成完整的 `environmentConfigId`，直接指定未登记的环境。保留 ID 的大小写及工作区前缀。

```text
云环境：demo
请在该环境绑定的仓库实现需求并运行测试。将代码推送至独立分支，回报分支、提交和测试结果。
```

也支持以「请在名为 demo 的 Codex 云环境中，开发……」或「请在 demo 云环境里开发……」开头。普通正文提及环境名不会触发云端执行。只写一个目标，避免与项目头混用。格式错误或身份不匹配的显式路由保留待处理。未知名称或带附件的云请求会返回 `blocked`，不取件、不上传、不回退到本机。

`[cloud_environments]` 只提供名称到 ID 的映射。别名使用项目别名的命名规则，也支持 `"default environment"`。新建、改名或重建环境后可立即使用完整 ID，按名称调用时请更新索引。运行 `python -m yobiru_bridge doctor` 检查登录和 CLI 参数支持，空闲时重启 Bridge。检查不会提交云任务。默认 `allow_cloud = false`，旧版 `[grok_cloud.*]` 保留原授权范围。开启后旧版别名也可供全部已验证发送方使用。

Bridge 使用 `codex exec --cloud --env <环境 ID> --json --skip-git-repo-check -`，从空临时目录启动，通过标准输入传入任务。云端使用该环境的仓库、网络和账号权限，消耗 Codex 额度。无需桌面解锁或 SSH。请为长任务设置充足的 Yobiru 截止时间。

收到云线程 ID 和回合启动事件后才回报 `running`。CLI 正常退出且回合完成时才采纳结构化结果。可在 `status` 查看 `cloud:demo` 和云线程 ID。CLI 不提供本机回合 ID。连接中断或超时后云端可能仍在运行，重启时无法确认的任务标记为 `uncertain`，不会重新提交或用本机线程接管。请先核对原云端会话。每个新请求独立创建云线程，已有终态的旧任务不会自动重跑。

### 请求附件

有项目和无项目的跟踪请求都可携带附件。通过授权、时限与防重检查后，Bridge 调用 Yobiru 的 `fetch`。push 从发送端取件或使用缓存，pull 只校验已收到的本地文件。文件保留在 `<yobiru_home>/inbox/<请求ID>/files/`。文件缺失、路径冲突或大小、SHA-256 校验失败时返回 `blocked`，不启动模型。`preview` 不取件。

Bridge 把清单中的文件名、大小和本机路径传给 Codex。小型 UTF-8 文本（txt、md、csv、tsv、json、yaml、yml、xml、log）按清单顺序整份附上，合计最多 64 KiB。其余文件仅提供清单信息。附件不会自动开启命令行或其他权限。没有读取工具且任务依赖未展开的内容时，模型应报告 `blocked`。附件内容会随任务进入 Codex 线程，请仅发送可供模型处理的资料。已返回终态的旧请求不会因更新自动重跑。

### 搜索与本机权限

Bridge 新建的本机正式任务线程设置 `web_search = "live"`，可用 [Codex 内置 Web 搜索](https://developers.openai.com/codex/agent-approvals-security/)查询公开信息。实时问题要求核对来源，无法核实时应返回 `blocked`。搜索词会发送到外部服务。Bridge 提示模型仅使用公开关键词，避免发送本地文件内容、内部地址和凭据。提示无法保证阻止泄露，请仅授权可信设备，并使用不含敏感资料的账号和环境。

默认使用只读沙箱并关闭命令行。按项目设 `read_only_shell = true` 可开启断网的只读命令行。**只读命令仍可能读取项目外的本机文件**。无项目任务不继承项目权限。

使用按项目授权模式时，在本机 `bridge.toml` 中单独列出需要完整权限的可信设备。两个列表默认均为空。

- 顶层 `no_project_full_access_peers` 仅用于无项目任务，必须写在第一个项目表之前。设备须已列入至少一个项目的 `peers`。
- 各 `[projects.<别名>]` 下的 `full_access_peers` 仅用于该项目，必须是该项目 `peers` 的子集。匹配时优先于 `read_only_shell`。

**完整权限使用 `danger-full-access`，该设备上的任何发送方都可能以当前 Windows 用户的权限执行命令、读写项目外文件和联网，无逐项确认。** 设备身份由接收端核验，消息正文和 `from_agent` 不决定权限。Bridge 允许使用本机已启用的浏览器和桌面插件，仍禁用独立配置的 MCP 服务、应用、钩子和子代理。桌面工具能否连接取决于当前登录会话和插件运行环境。提示词约束无法代替操作系统隔离。

完整权限下，请求可以明确要求通过本机 Codex App 或 CLI 向已有线程发送消息。请提供线程 ID 或唯一的完整标题。无法唯一匹配的目标会跳过，不另建替代线程。目标空闲时按原方式在该线程启动回合；目标正有回合在执行时，用 `turn/steer` 把消息追加进当前回合，可能改变正在执行的任务方向。发送过程不中断目标线程。确认启动或 steer 被接受后再报告已送达；steer 失败不得报告为已送达。也可用 `python -m yobiru_bridge deliver --target <线程ID或唯一完整标题> --message <正文>` 按同样规则投递。跟踪请求的 `running` 回执仅表示 Bridge 自己的处理回合已启动，目标线程的执行情况以最终回复为准。

向已有 Codex 线程发送消息时，按下面顺序操作。先用 Bridge 投递命令：`python -m yobiru_bridge deliver --target <线程ID> --message <正文>`。目标空闲时，deliver 在该同一线程启动回合。目标忙碌且 deliver 可以 steer 时，用 `turn/steer` 追加。不要中断目标线程，不要另建替代线程。

若 deliver 返回失败且原因为未送达，先核对其底层错误。2026-12-29 向桌面线程 `01a19a63-6626-7061-a2d7-ffff2353b672` 投递时，返回 `{"state": "failed", "threadId": "01a19a63-6626-7061-a2d7-ffff2353b672", "reason": "undelivered"}`。底层错误是 `thread/resume` 失败：`thread 01a19a63-6626-7061-a2d7-ffff2353b672 already has an active writer`。当时桌面 Codex 应用持有该线程，且该线程仍在运行。

遇到这种 `already has an active writer` 失败时，用本机 Codex CLI 把同一条消息排入同一个已有线程：`codex queue --thread <线程ID> --message <正文>`。不要传入 `--resume`。不要中断。不要新开线程。queue 成功只表示消息已入队，不等于已送达。只有该消息出现在该线程中之后，才算已送达。若消息仍留在队列中，报告为 queued，不要报告为已送达。第一条排队消息仍在等待时，不要再排入第二份相同消息。

变更前用 `preview` 核对待处理请求的 `action` 和 `full_access`，用 `doctor` 检查实际权限，空闲时重启登录任务。尚未启动的有效请求会按新配置处理。已结束的请求不会重跑。撤销权限时从相应列表移除设备，再执行相同检查和重启操作。

## 运行和管理

前台调试可选择单轮扫描或常驻运行。两者都会执行满足条件的请求。按 Ctrl+C 退出前台进程。

```powershell
python -m yobiru_bridge once
python -m yobiru_bridge run
```

确认调试进程已退出后，可以注册当前用户的登录任务。安装会运行 `doctor`，完成后可手动立即启动，也可等下次登录。

```powershell
.\scripts\windows-task.ps1 Preview -Config .\bridge.toml
.\scripts\windows-task.ps1 Install -Config .\bridge.toml
.\scripts\windows-task.ps1 Start
.\scripts\windows-task.ps1 Status
python -m yobiru_bridge status
```

任务名为 `Yobiru-Codex-Bridge`，以当前用户的普通权限运行，使用 `pythonw.exe` 隐藏控制台。可给 Preview 和 Install 加上 `-Python 'C:\Python314\python.exe'`。若脚本被本机默认策略拦截，可按组织规则使用 `powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\windows-task.ps1 Preview -Config .\bridge.toml`。修改配置或更新代码后请在任务空闲时停止再启动。

```powershell
.\scripts\windows-task.ps1 Stop
.\scripts\windows-task.ps1 Uninstall
```

卸载只移除该登录任务。保留 Yobiru 接收服务、消息、Codex 线程和防重记录。

## 运行状态与恢复

- 每个 Yobiru 数据目录只允许一个 Bridge 进程，任务串行执行。默认每轮结束后等 15 秒，`now` 优先，同级按收件时间处理。单次模型执行默认限时 86400 秒（24 小时），还受原请求截止时间约束。Yobiru 请求默认截止时间通常为 900 秒，因此实际执行仍可能早于 24 小时结束。本机 `bridge.toml` 中的 `timeout_seconds` 会覆盖代码默认值。截止前预留少量回执时间，超时尝试中断对应回合。
- `status` 显示最近 50 条本地记录及项目、线程和回合 ID。可在桌面端查找 `Yobiru · 项目别名 · 请求ID`。登录任务的 `Status` 只反映进程状态。
- 本机任务实际提交前保存线程 ID，拿到回合 ID 后才发 `running`。终态可为 `completed`、`blocked`、`failed` 或 `rejected`。模型结果限 8000 字符。确认 Yobiru 保存的终态和正文与本地一致后才 `ack`。pull 等待对端取回，push 由原接收端的发件队列投递。两种模式下，本地保存成功都不能证明对端已读。
- 重启后，已知回合通过 `thread/read` 取回结果。提交结果不明时进入 `uncertain`，不再开线程或重发任务。缺少回合 ID 时需按线程 ID 人工核实。已保存结果的 `ready` 或 `reported` 任务仅重试未完成的回执或确认。结果冲突时保留记录，不自动确认。
- 防重库和轮转日志位于 `<yobiru_home>/yobiru-codex-bridge/`。日志不写来信和模型正文。待回传结果暂存于 SQLite，确认后清除 Bridge 中的结果字段。Codex 和 Yobiru 仍各自保存历史。请保护本机数据目录，勿清库重跑。过期请求需要重新授权并使用新请求 ID。

## 测试

```powershell
python -m unittest discover -s tests -v
```

设置 `YOBIRU_TEST_CLI` 后会增加真实 Yobiru 发行包的 push 和 pull 测试，使用临时数据目录，离线检查收件、回执和确认。

额外设置 `BRIDGE_LIVE_CLOUD_ENV` 为已保存的环境 ID 后，`test_cloud_roundtrip` 会在隔离的 Yobiru 目录中发起一次真实云端测试，要求执行 `printf BRIDGE-OK`，检查回执及防重。该测试会创建云线程并消耗额度。

```powershell
$env:YOBIRU_TEST_CLI = "$env:LOCALAPPDATA\Yobiru\0.7.43\plugins\yobiru\scripts\yobiru.py"
python -m unittest discover -s tests -v
```

如需完整联调，先把本仓库添加为 Codex App 项目。以下测试会消耗一次真实模型调用，在本项目创建一个可见的自检线程。使用临时 Yobiru 收件箱，不向真实设备发送消息。

```powershell
$env:BRIDGE_LIVE_CODEX = '1'
try {
    python -m unittest discover -s tests -p test_live.py -v
} finally {
    Remove-Item Env:BRIDGE_LIVE_CODEX
}
```

将上面命令中的 `BRIDGE_LIVE_CODEX` 替换为 `BRIDGE_LIVE_SEARCH`，即可单独运行实时搜索联调。测试各创建一个有项目和无项目的可见线程，检索公开文档，回读搜索记录并核对项目归属、回执和去重。
