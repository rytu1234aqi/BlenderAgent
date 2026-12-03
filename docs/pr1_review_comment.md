# PR #1 审阅意见

感谢把 Blender 实时会话、网页视口和快照审计串成了可讨论的原型。`blender_bridge/__init__.py:68–75、161–193` 用本机 HTTP 暴露少量操作，并通过主线程队列调用 `bpy`，为 Workbench 接入正在运行的 Blender 提供了直接的接口。`web/src/viewer/SceneViewer.ts:47–76、230–249` 用射线拾取和选中框把点击落到具体网格上，还用指针位移阈值区分点击和拖动。`web/server/chat/tx.ts:77–124、166–176` 在编辑前快照当前场景、创建工作副本，并计划在推回结果前另存现场。这三个方向值得保留。

**审阅结论：Request Changes / 暂不直接合入 `main`。** 建议先保住可信编辑的默认入口和独立复验门禁，再分别评审桥接、视口点选和可选的 Studio 实验。

以下行号对应 PR 改动后的文件，注明 `main` 的位置对应基线 `01d6a41`。审阅基于所附 diff 和 `main` 的静态对照，未运行 Blender 或 Playwright。两个 ZIP 在 diff 中只有二进制变更标记，包内文件无法从该 diff 核验。

## P0 · 架构与核心约束

- **Studio 的执行和采纳缺少契约与独立复验门禁。** `web/server/chat/agent.ts:13、125–150` 每回合最多进行 24 轮模型调用，每轮可以执行多个工具调用。模型通过 `run_blender_script` 提供完整 Python，交给 `web/server/chat/runner.ts:55–62` 执行、保存并导出 GLB。一旦步骤返回 `ok`，`agent.ts:270–277` 的 `if (/自检/.test(summary))` 就可将内部 `verified` 置为 `true`。该标志只参与决定是否追加自检提示。`web/server/chat/router.ts:203–212` 和 `web/server/chat/tx.ts:144–176` 的采纳路径没有检查写集、编辑契约、非目标局部性或独立复验报告，即可复制工作副本并调用 Bridge 推回 Blender。`main` 的 `README.md:45–49、63–66` 与 `web/README.md:62–70` 要求宿主编译受限计划、人工审阅并单独执行，Runner 达到 `COMMITTED` 后还须经独立 `VERIFIED` 才发布交付。请保留这条链路，把 Studio 的模型自检留在实验语义中。
- **默认首页改变，现有 3 个 Playwright 用例的共同前置条件失效。** `web/src/App.tsx:5–8` 将初始状态设为 `studio`，需要手动切换才能进入 Workbench。`main` 的 `web/tests/workbench.spec.ts:12–18、42、85` 中，3 个用例都调用 `openWorkbench()`，直接访问 `/` 并等待 `teaching_rack.blend` 资产按钮，随后才测试计划审阅、歧义确认或复验交付。按当前渲染分支，三个用例都会卡在共同的首页断言。请恢复 `/` 的 Workbench 默认入口并保留这 3 个回归用例。

## P0 · 安全边界

- **无头 Runner 直接执行任意 Python，进程与文件权限缺少隔离。** `web/server/chat/runner.ts:47–62` 的 `exec(compile(source, CODE, "exec"), ns)` 使用普通 Python 执行环境。`runner.ts:99–106` 启动子进程时沿用服务端环境和当前用户权限，加载 `working.blend` 的参数也缺少 `--disable-autoexec`。`web/server/chat/prompt.ts:8–12` 对文件、网络和线程的约束只写在提示词里，工作副本只限定了初始打开的工程。请从默认工作流移除这条执行路径。若保留独立实验，需限制进程权限、文件访问和可见环境变量，并在载入工程前设置 `--disable-autoexec`。
- **Bridge 的令牌校验之后仍需文件路径授权。** `blender_bridge/__init__.py:174–193` 校验 `X-Bridge-Token` 后，只检查 `path` 是否有值就把数据交给主线程。`blender_bridge/__init__.py:92–120` 将 `/snapshot`、`/load`、`/export` 的 `path` 和 `/load` 的 `backup` 直接交给创建目录、保存、打开或导出操作。持有令牌的调用方因此可以在 Blender 用户权限范围内指定工作目录之外的位置。`main` 的 `web/server/security.ts:14–43` 保护的是 Express 请求，Bridge 在 `blender_bridge/__init__.py:201–214` 单独监听。请在插件端按操作限制允许目录与扩展名，校验规范化路径和真实父目录，并覆盖链接、目录越界及覆盖冲突的拒绝用例。
- **上游错误正文进入浏览器事件流。** `web/server/chat/deepseek.ts:81–84` 将失败响应正文的前 500 个字符拼入异常。`web/server/chat/agent.ts:152–157` 将异常消息加入聊天记录，`web/server/chat/hub.ts:45–74、91–109` 通过 SSE 发送记录。若上游正文包含请求细节或敏感内容，截断后的正文仍可能进入浏览器。请对 UI 返回稳定错误码、状态与摘要，只在服务端保存经脱敏的诊断信息。
- **默认读取仓库外的 `.env`，并导入任意环境变量名。** `web/server/chat/env.ts:5、15–35` 以 `web` 为 `WEB_ROOT`，先加载仓库根 `.env`，再用 `path.resolve(WEB_ROOT, "../..", ".env")` 读取仓库父目录的 `.env`。文件里符合变量名规则的未设置项都会写入服务进程环境。请将默认搜索范围限定在仓库内，并只读取明确支持的配置键。外部配置由启动者显式指定。

## P1 · 后端与前端功能问题

- **环境文件加载晚于主配置求值。** `web/server/index.ts:6、126–130` 静态导入 `defaultConfig`，进入启动分支才执行 `loadChatEnvFiles()`。`main` 的 `web/server/config.ts:49–66` 在模块顶层读取 `process.env`，因此仅写在 `.env` 中的 `PORT` 不会影响监听端口。Studio 在应用创建时调用 `resolveChatConfig()` 重新读环境，可能与 Workbench 使用不同的 Blender 路径、模型或运行目录。请先加载环境，再解析并注入配置。
- **Studio 忽略 `createApplication()` 注入的 `runsDir`。** `web/server/index.ts:94–95` 使用无参 `resolveChatConfig()` 创建 Studio，`web/server/chat/env.ts:55–69` 从进程环境或默认目录重新取值，`web/server/chat/router.ts:33–36` 再用该值创建事务和镜像对象。显式传入的 `AppConfig.runsDir` 因此只约束 Workbench。请让两者使用同一个应用级运行根目录，并在测试中注入临时目录验证。
- **`commit()` 在推回失败后仍持久化成功标记。** `web/server/chat/tx.ts:152–201` 先生成 `output.blend`。`bridge.load()` 失败时捕获错误并在 `audit.json` 中记录 `pushedToBlender: false`，随后仍将内存、`manifest.json` 和 Hub 的 `committed` 设为 `true`，最后抛错。`web/server/chat/router.ts:203–213` 会返回 HTTP 500，此时磁盘和界面已收到已采纳状态。请区分「已生成副本」和「已推回 Blender」，只有推回成功后才发布已采纳状态，并验证失败后的重试。
- **`revert()` 只恢复 Blender 活会话，回合副本和持久状态仍停在回退前。** `web/server/chat/tx.ts:206–232` 加载基线后只调整 Hub 的回合状态，未更新 `TurnRecord`、`manifest.json` 或 `working.blend`。`web/server/chat/router.ts:216–224` 再次更新的是 Hub。历史列表仍按清单读取 `committed`（`tx.ts:251–271`），后续采纳又会读取旧 `working.blend`（`tx.ts:149–153`）。请让回退后内存、清单与可采纳副本保持一致，或将旧回合标为已回退并禁止再次采纳。
- **取消请求没有传给运行中的 Blender。** `web/server/chat/agent.ts:109–112、126–145、255–256` 取消模型请求和待答问题，但调用 `runStep()` 时未传入 `AbortSignal`，且同一轮的工具调用之间没有统一取消检查。`web/server/chat/router.ts:50–63、185–188` 仍会立即确认取消，`web/server/chat/runner.ts:141–149` 的进程终止只由超时触发。请把同一取消信号贯穿工具调度和 Runner，等待进程退出后再结束回合，并阻止已取消步骤发布镜像或进入采纳。
- **并发消息可以在占用 Agent 之前创建多个回合。** `web/server/chat/router.ts:148–173` 先检查 `agent.busy`，再等待 `tx.beginTurn()` 完成快照，随后才写共享的 `activeTurnId` 和 `stepCounter` 并调用 `void agent.run(text)`。`web/server/chat/agent.ts:101–117` 到 `run()` 才设置忙状态。两个请求可以同时通过检查，后完成的请求可改写当前回合，即使 `run()` 随后拒绝，且该 Promise 没有接入路由的错误处理。`router.ts:50–56、76–82` 还用共享回合 ID 寻找副本和写日志。请在第一个异步操作之前预留执行权，让脚本与日志持有各自的回合上下文，并由并发测试确认第二条消息被拒绝。
- **非 Windows 平台上令牌默认路径不一致。** `web/server/chat/env.ts:55–61` 在缺少 `APPDATA` 时优先从 `process.execPath` 推导目录。`blender_bridge/__init__.py:39–45` 则回退到 `os.path.expanduser("~")`。Node 安装目录和用户主目录不同时，两端默认读写不同文件。请统一约定为 `APPDATA` 或用户主目录，并保留显式 token 文件覆盖项。
- **Blender 版本与模型默认值需要有明确依据。** `web/server/chat/prompt.ts:36` 写死 Blender 5.3 的提示，而 `main` 的 `README.md` 环境节以 4.4.3 为当前验证版本。插件的 `/health` 已返回 `bpy.app.version_string`（`blender_bridge/__init__.py:83–90`），可用它约束版本提示。`web/server/chat/env.ts:65` 默认 `deepseek-chat`，`main` 的 `web/server/config.ts:31–40` 默认 `deepseek-flash`。请统一共享配置，若实验有意采用不同模型，请在入口明确展示实际模型并记录选用原因。
- **Runner 的输出缓冲无上限，超时清理依赖 Windows 命令。** `web/server/chat/runner.ts:92–95、132–134、141–166` 将 stdout 和 stderr 持续追加到数组，等进程结束才 `join` 和截断。`killTree()` 固定调用 `taskkill`，且 `try/catch` 无法处理终止命令的异步 `error` 事件。请在读取时限制日志大小，按平台清理进程树，并覆盖超时、终止失败和大输出场景。`main` 的 `web/server/config.ts:62–65` 已为可信链路定义进程超时与输出上限，可沿用这类约束。
- **`ask_user` 等待时无法从文本框提交答案。** `web/server/chat/agent.ts:114–122、226–231` 在 `busy: true` 时等待答复。`web/src/components/studio/ChatPanel.tsx:172–176、232–266` 虽提示「直接回答上面的问题」，但 Enter 调用的 `submit()` 遇到 `status.busy` 就返回，发送按钮也被取消按钮替换。带选项时可以点选项，无选项时用户只能取消。请在有 `pendingQuestion` 时允许文字提交，并保留对新建模消息的忙态限制。
- **应用参考调整后，紧接着记入建议会丢失调整量。** `web/src/components/studio/ReferenceViewport.tsx:66–96、180–191` 在「应用（仅参考）」更新对象后执行 `setDelta(ZERO)`，而「记入建议」再从 `delta` 生成文字。用户看到了非零调整，收到的建议却是「请保持现状」。请保存已应用的变换供建议使用，并覆盖先应用再记录的操作顺序。
- **拾取名称可能被顶层节点名覆盖。** `web/src/viewer/SceneViewer.ts:69–76、264–271` 从命中网格向上遍历，每遇到一个有名节点就覆盖 `fallback`，最终返回最高的有名祖先。多个可点选部件因此可能显示同一个根节点名。请优先取命中部件或最近的可编辑命名祖先，进入 Workbench 时再绑定稳定对象 ID。

## P2 · 仓库规范与分发

- **新增执行链路缺少自动化覆盖。** diff 新增 `web/server/chat/` 和 `web/src/components/studio/` 的整套接口与交互，未新增或更新测试文件。请为实际保留的部分补充路径限制、失败状态、回退、并发、取消和文本答复的回归用例，入口验收继续覆盖 `web/tests/workbench.spec.ts`。
- **插件维护了两份完全相同的实现和两份二进制包。** `blender_bridge/__init__.py:1–289` 与 `blender_bridge_ext/__init__.py:1–289` 逐字相同。diff 还加入了 `blender_bridge.zip` 与 `blender_bridge_legacy.zip`。请保留一份插件源码，安装包由同一源码按需生成。
- **避免将构建产物 `web/dist/index.html` 提交进仓库。** `.gitignore:36–38` 和 `web/.gitignore:2–4` 放行 `web/dist/index.html`，导致 PR 纳入 4,138 行的单文件构建产物，后续合并与代码评审极易冲突。建议移除提交中的 `web/dist/index.html`，继续保持本地 `npm run build` 生成；另外赛前打包时我们可以顺手把项目 `LICENSE` 和 `web/NOTICE.md` 里的团队归属说明统一补齐。
- **依赖清单和锁文件不同步。** `web/package-lock.json:8–15、756–840` 在根包依赖中加入 `@modelcontextprotocol/sdk` 并引入相应依赖树。锁文件合计增加 709 行、删除 10 行，`web/package.json` 没有改动。请移除与本次实现无关的锁文件变动。确有依赖需求时，在单独变更中同步清单和锁文件，说明调用点并用 `npm ci` 验证。

## 建议拆成三个 PR

1. **PR A · Workbench 接入加固后的 `blender_bridge`。** 提交一份插件源码，加入按操作限制的路径白名单，ZIP 从源码按需生成。将 Blender 当前会话快照接入 Workbench，沿用可信规划、契约审阅、隔离执行与独立 `VERIFIED`。仅允许已复验的产物一键推回 Blender GUI，推回前备份现场，对推送失败保留可重试状态。验收走通「打开 Blender 会话 → Workbench 规划、执行并复验 → 推回 Blender」以及推回失败分支。
2. **PR B · Workbench 视口部件点选。** 修复 `displayName()`，把 Three.js 拾取和高亮接入 Workbench。用稳定对象 ID 将点中的 3D 部件对应到 `TARGET_AMBIGUOUS` 的候选项。选中后重新生成同一意图的完整契约，继续要求审阅和单独执行。用有同名部件的场景验证目标确认。
3. **PR C（可选）· Studio 自由脚本实验。** 如需保留，放在显式进入的独立实验路由或 B1 对照基线模式，首页继续打开 Workbench。为实验单独落实进程隔离、状态与失败处理，以及自动化测试。
