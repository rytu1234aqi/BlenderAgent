# 前端来源与许可证说明

## 上游来源

感谢同队成员 Iroha021 提供 React 三栏布局、Three.js 查看器和 Blender 本机桥接的集成基础。审阅提交为 `a8b78990d661b62f7f5941a6a16528f0e1f63ed1`。[Iroha021/blender-agent-](https://github.com/Iroha021/blender-agent-)

保留或重写的主要部分包括 React 三栏拖拽布局、GLB 加载、OrbitControls、线框、网格统计和单文件 Vite 构建思路。资产取景已改为排除明确命名的展示辅助对象，按真实可编辑资产计算包围盒。

## 未接入的上游能力

本集成未引入上游的自由脚本链路，包括 DeepSeek 自由工具循环、Blender MCP 和 `execute_python`。正式编辑流程通过 BlendGuard 受控 CLI 执行，Bridge 用于导入现场快照和推送已复验工程。

当前新增的 DeepSeek 支持是 BlendGuard 自己实现的官方 API 结构化规划适配器：模型只返回编辑意图，不接收工具，也不能执行 Python。它与上游仓库的自由工具循环无关。

## 项目许可证

同队成员协作集成，赛前统一在仓库根目录补充项目 LICENSE。

## 第三方依赖

React、Three.js、Express、TailwindCSS、Vite、Playwright 及其他直接／传递依赖分别遵循其自身许可证。具体版本见 `package-lock.json`；分发时应同时履行这些依赖的许可证义务。

本文件不包含任何 API 密钥或用户凭据。
