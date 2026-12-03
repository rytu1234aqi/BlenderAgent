# BlendGuard 接入华为云 AgentArts

BlendGuard 可以通过华为云 AgentArts 或 ModelArts MaaS 的 OpenAI 兼容入口生成一条结构化编辑意图，并为本地执行归档调用链和离线评估记录。CLI 默认规划器仍为 `deepseek`。指定 `--planner agentarts` 后，缺少配置或模型请求失败会返回 `PLANNING_FAILED`。

## 控制面与执行面

```text
  +------------------------------------------------------------+
  | Cloud control plane                                        |
  | AgentArts gateway / ModelArts MaaS: OpenAI-compatible API  |
  | AgentArts Observability / Offline Evaluation               |
  +------------------------------------------------------------+
      ^  |                         ^                  ^
      |  | one JSON proposal        | collector bridge | dataset import
      |  v                         |                  |
  +------------------------------------------------------------+
  | BlendGuard host                                            |
  | Read-only scene summary -> AgentArtsPlanner                |
  | Proposal.from_dict -> compile_request -> typed contract   |
  | Reviewed-plan gateway | Trace archive | Eval JSONL         |
  +------------------------------------------------------------+
                    | typed operations       ^
                    v                        | evidence
  +------------------------------------------------------------+
  | Local execution plane                                      |
  | Isolated Blender Runner: source copy -> commit / rollback  |
  | Independent Blender verifier: hashes / targets / locality  |
  |                               / GLB reimport               |
  +------------------------------------------------------------+
```

云端规划器只接收只读场景摘要与编辑指令，返回 `PROPOSAL_SCHEMA` 定义的单个 JSON 意图。宿主通过 `Proposal.from_dict()` 和 `compile_request()` 校验结构、解析目标、确认权限并生成执行契约。Runner 仅在运行工作区编辑源文件副本。交付端以独立复验的 `VERIFIED` 为发布条件，Trace 上报结果与评估指标均为观测记录。

## 环境变量

通过进程环境或部署平台的密钥注入配置凭据。仅云端规划需要可选依赖，可在仓库根目录运行 `python -m pip install -e ".[agent]"`。工具清单、Trace 和评估导出使用 Python 标准库。

| 环境变量 | 要求 | 用途 |
| --- | --- | --- |
| `AGENTARTS_API_KEY` | 云端规划必填 | 模型服务 API Key。Trace 上报时若设置，会作为接收端的 Bearer 凭据。仅对受信任的接收端启用上报。 |
| `AGENTARTS_BASE_URL` | 云端规划必填 | 账号开通地域提供的 OpenAI 兼容基础地址，省略末尾的 `/chat/completions`。使用 HTTPS，或在本地模拟时使用环回 HTTP。 |
| `AGENTARTS_MODEL` | 云端规划必填，可用 `--model` 覆盖 | 已开通且支持 JSON 对象输出的模型 ID。 |
| `AGENTARTS_APP_ID` | 可选 | 非空时发送 `X-AgentArts-App-Id`，并记入 Trace 元数据。 |
| `AGENTARTS_PROJECT_ID` | 可选 | 非空时发送 `X-Project-Id`。 |
| `AGENTARTS_TRACE_ENDPOINT` | 可选 | 接收 BlendGuard JSON POST 的地址。接受 HTTPS 以及 `http://127.0.0.1`、`http://localhost`。留空时使用 `local_archive`。 |
| `AGENTARTS_TIMEOUT_SECONDS` | 可选，默认 `120` | 模型请求超时，单位为秒。Trace HTTP 请求使用独立的 15 秒超时。 |

基础地址和模型 ID 以赛题账号开通的服务为准。MaaS 控制台可查看模型调用地址、请求参数与鉴权方式。[华为云 MaaS OpenAI 兼容接口](https://support.huaweicloud.com/model-call-maas/model-call-021.html)

## CLI 操作

以下 PowerShell 命令在仓库根目录运行。示例的运行目录需为新目录。

```powershell
$env:PYTHONPATH = "src"
$env:BLENDER_EXECUTABLE = "E:\Blender\blender.exe"
$python = "C:\Users\RytuKim\AppData\Local\Python\pythoncore-3.14-64\python.exe"
```

配置 MaaS 凭据后，生成供审阅的计划和 Trace。离线验证同一流程时，将 `--planner agentarts` 改为 `--planner deterministic`。

```powershell
& $python -m blendguard agent --planner agentarts --agentarts-trace `
  --source assets/teaching_rack.blend --instruction "move server_03 down 1U" `
  --run-dir runs/agentarts-demo --plan-output runs/agentarts-reviewed.json
```

检查 `runs/agentarts-reviewed.json` 后，将计划传回宿主执行。仅规划的 Trace 路径为 `runs/agentarts-reviewed.json.trace.json`。执行后的 Trace 路径为 `runs/agentarts-demo/reports/agentarts_trace.json`。下列 `verify` 命令会追加 `independent_verify` Span。

```powershell
& $python -m blendguard agent --planner agentarts --agentarts-trace `
  --source assets/teaching_rack.blend --instruction "move server_03 down 1U" `
  --run-dir runs/agentarts-demo --plan-input runs/agentarts-reviewed.json `
  --plan-output runs/agentarts-executed.json --execute
& $python -m blendguard verify --run-dir runs/agentarts-demo
```

导出清单和评估数据，并预览脱敏后的上报载荷。

```powershell
& $python -m blendguard agentarts manifest --output runs/agentarts-manifest.json
& $python -m blendguard agentarts export-eval --runs-dir runs/agentarts-demo `
  --output runs/agentarts-eval.jsonl --summary runs/agentarts-eval-summary.json
& $python -m blendguard agentarts upload-trace `
  --trace runs/agentarts-demo/reports/agentarts_trace.json --dry-run
```

`--dry-run` 输出脱敏载荷，保留原归档。配置接收端后，移除 `--dry-run` 即可显式上报，或在执行时使用 `--agentarts-upload-trace`。后者会自动开启归档。归档的 `upload.upload_status` 分为 `local_archive`、`uploaded` 和 `failed`。`uploaded` 表示接收端返回 HTTP 2xx。`upload.span_count` 记录上次上报包含的 Span 数量。需要将后续独立复验一并送到接收端时，在 `verify` 后再次显式上报。上报失败会保存脱敏的错误码和可用的 HTTP 状态码，事务状态仍以本地 Runner 和独立复验报告为准。

## AgentArts 控制台接入

### 工具网关

1. 将导出的 Manifest 用于 MCP 服务的 `tools/list` 响应。将 `tools/call` 分发到 `AgentArtsToolGateway.invoke()`。本项目提供 Manifest 和进程内分发接口。部署时由接入端提供带认证的 MCP 服务，并将回调绑定到宿主的只读检查、规划、执行、复验和评估函数。
2. 在接入端将资产与运行引用限定到服务授权的工作区。执行工具使用人工审阅结果提供的 `expected_plan_sha256`。Gateway 从磁盘读取一次计划并校验哈希，执行回调消费校验过的 `reviewed_plan_bytes`，再经过宿主的计划、源文件与场景摘要绑定检查和契约编译。
3. 在 AgentArts 的网关中创建 MCP 类型的 Target，填写已部署的 MCP 服务地址和鉴权信息。调测时确认 `tools/list` 只返回清单中的五个工具，篡改计划后执行请求会被拒绝。交付仍由独立复验门禁控制。[华为云 MCP Target](https://support.huaweicloud.com/highcode-agentarts/agentarts_10_063.html)

### 调用链

1. 在「观测与优化 > 观测」的智能体列表创建第三方智能体，获取智能体 ID、Trace 接入地址和独立观测凭据。[华为云第三方智能体 Trace 接入](https://support.huaweicloud.com/ops-agentarts/agentarts_14_0125.html)
2. 将 `AGENTARTS_TRACE_ENDPOINT` 指向受信任的接收端。BlendGuard 发送 Bearer JSON，使用 `resourceSpans` 和 `scopeSpans` 封装本地归档字段。华为云文档所示的原生 Trace 入口使用 OTLP gRPC 和 `Authentication` 凭据。部署接收端时，按官方字段规范转换 Span、时间戳和属性，保留 Trace ID 与父子关系，使用账号的观测凭据向华为云转发。官方 `service.name` 格式为 `AgentArts.<智能体ID>.<版本号>`。
3. 先用 `--dry-run` 核对载荷，再向接收端上报。进入「调用链分析」，确认目标智能体收到 Trace，并检查 `independent_verify` Span。[华为云调用链查看指南](https://support.huaweicloud.com/ops-agentarts/agentarts_14_0132.html)

### 离线评估

1. 从 AgentArts 的「观测与优化 > 评估 > 评测集」创建单轮评测集，下载 JSONL 模板。按评估器的字段要求映射输入和实际结果，例如使用审阅过的测试用例作为 `input`，以 BlendGuard 的 `committed`、`verified` 和局部性结果作为实际结果。若评估器要求 `reference_output`，使用测试用例的预期结果。保留 `run_id` 或 `trace_id` 作为关联字段。[华为云单轮评测集导入](https://support.huaweicloud.com/ops-agentarts/agentarts_14_0027.html)
2. 导入映射后的 JSONL，发布评测集，在「评估任务」创建离线评估任务。核对评估器字段映射后运行任务。[华为云离线评估示例](https://support.huaweicloud.com/ops-agentarts/agentarts_14_0114.html)
3. 使用本地汇总 JSON 核对评测样本。提交率、复验率、目标通过率和局部性通过率以逻辑运行数为分母，重试目录不单独计数。导出通过率以启用导出或有导出证据的运行数为分母。平均耗时仅统计有运行耗时的记录，独立复验耗时单独记在 Trace 中。

## 联调状态

本地已验证模拟 OpenAI 客户端和本机环回 HTTP 接收端，覆盖结构化输出、错误脱敏、202 接收、500 失败降级和重定向拒绝。尚未在真实华为云账号发起公网联调。赛题账号的模型地址、模型 ID 和 API Key 到位后，可通过环境变量和 `--planner agentarts` 切换模型服务。云端工具和观测联调还需要部署 MCP 服务与 Trace 接收端。
