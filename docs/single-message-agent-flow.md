# 单条用户消息链路设计

本文描述一条普通用户消息从 CLI `nanobot agent --message` 或支持
`BaseChannel._handle_message()` 的聊天通道进入 nanobot，到回复写回终端/原通道的
主链路。CLI 一次性模式和通道模式在 `AgentLoop._process_message()` 之后汇合。
本文不展开交互式 CLI、cron、automation、subagent、system turn、WebSocket 协议
细节或其他后台链路。阅读源码时，建议按本文的节点编号跳转。

## 目标与范围

输入是一条来自标准通道适配入口的用户消息，经过通道适配、消息总线、会话编排、模型
推理和可选工具调用后，输出一条 `OutboundMessage`。平台差异在 `BaseChannel` 的
统一接口之前消化，模型供应商差异在 `LLMProvider` 接口之后消化。

这条链路的核心接口是：

```text
平台事件
  -> InboundMessage
  -> MessageBus.inbound
  -> TurnContext
  -> initial_messages + AgentRunSpec
  -> LLMResponse
  -> ToolResult（可能重复 0..N 次）
  -> OutboundMessage
  -> MessageBus.outbound
  -> 平台回复
```

## 总览

```mermaid
flowchart LR
    A1[CLI --message] --> A2[commands.agent\n配置与 AgentLoop]
    A2 --> A3[AgentLoop.process_direct\n一次性入口]
    A[聊天平台事件] --> B[BaseChannel._handle_message\n授权与归一化]
    A3 --> F[AgentLoop._process_message\nTurnContext 阶段管线]
    B --> C[MessageBus.inbound\n排队]
    C --> D[AgentLoop.run\n消费与分发]
    D --> E[AgentLoop._dispatch\n会话锁与投递路由]
    E --> F[AgentLoop._process_message\nTurnContext 阶段管线]
    F --> G[_build_turn\n历史/记忆/技能/上下文]
    G --> H[_run_agent_loop\nAgentRunSpec]
    H --> I[AgentRunner._run_core\n模型循环]
    I --> J[LLMProvider.chat(_stream)_with_retry]
    J --> K{是否有工具调用?}
    K -- 否 --> L[最终 assistant 文本]
    K -- 是 --> M[ToolRegistry + Tool.execute]
    M --> I
    L --> N[_persist_turn\n保存会话]
    N --> O[_prepare_outbound\n组装 OutboundMessage]
    O --> P[TurnDelivery.complete]
    P --> Q[MessageBus.outbound]
    Q --> R[ChannelManager._dispatch_outbound]
    R --> S[BaseChannel.send/send_delta]
    S --> T[聊天平台回复]
    O --> U[CLI renderer\n终端输出]
```

### CLI-00 至 CLI-08：一次性命令入口

位置：`nanobot/cli/commands.py` 的 `agent()`，仅关注 `--message` 分支。

1. `agent()` 读取命令行参数，加载配置并创建 provider、`MessageBus`、cron 和
   `AgentLoop`。
2. `--message` 命中一次性模式；它不启动 `AgentLoop.run()`，也不消费 inbound
   queue，而是在 `run_once()` 中调用 `agent_loop.process_direct()`。
3. `process_direct()` 创建本条输入并进入与通道 turn 相同的
   `AgentLoop._process_message()` 阶段链路。
4. CLI 用 `StreamRenderer` 接收进度和流式增量；如果没有流式输出，再打印最终
   `OutboundMessage.content`。
5. 一次性 turn 结束后关闭 MCP 连接，`asyncio.run(run_once())` 返回，命令进程结束。

因此，从 CLI 入口继续阅读时，直接从下方的 **05. 创建 TurnContext 与阶段管线**
开始；CLI-00 至 CLI-08 只负责“如何进入核心链路”和“如何展示结果”。

## 节点说明

### 00. 通道统一入口

位置：`nanobot/channels/base.py` 的 `BaseChannel._handle_message()`。

大多数具体通道的 `start()` 或平台回调先解析平台事件，然后调用这个方法。Signal 等
直接构造并发布 `InboundMessage` 的特殊适配器不在本文范围内。这个统一入口完成三件事：

1. 以 sender 或授权主体检查 `allow_from` / pairing 权限。
2. 将通道特有的 sender、chat、media、metadata 和 session override 归一化。
3. 创建 `InboundMessage`，把平台细节留在 `metadata`，不让它进入 agent 核心。

未通过授权的消息在这里结束，不会进入模型链路。

### 01-02. 消息总线

位置：`nanobot/bus/queue.py`，`MessageBus.publish_inbound()` 和
`MessageBus.consume_inbound()`。

`publish_inbound()` 只负责把 `InboundMessage` 放入 FIFO 队列；它不解析 prompt，也
不调用模型。`AgentLoop.run()` 通过 `consume_inbound()` 等待下一条消息。总线的作用是
把“平台接收速度”和“agent 处理速度”解耦。

### 03. AgentLoop 总入口

位置：`nanobot/agent/loop.py` 的 `AgentLoop.run()`。

主循环取出一条消息后计算有效 session key，并先检查运行时控制和优先命令。普通用户
消息进入 `_dispatch()` 任务。这里保持循环本身可响应 `/stop`；单个 turn 的具体工作
不直接堆在消费循环里。

本文的普通用户消息在此继续向下；优先命令、runtime control、automation defer 等
分支不属于本文范围。

### 04. 会话串行与 delivery

位置：`nanobot/agent/loop.py` 的 `AgentLoop._dispatch()`；
`nanobot/agent/turn_delivery.py`，`TurnDeliveryFactory.create()`。

`_dispatch()` 按 session key 获取 `asyncio.Lock`：同一会话一次只运行一个 turn，不同
会话可以并行。随后创建 pending queue，允许本 turn 生命周期内的后续输入被正确处理。

`TurnDelivery` 保存本条消息的回传目标、生命周期策略、流式回调和进度回调。它把执行
输入和“最终应该发到哪里”分开，避免 AgentRunner 依赖 Telegram、Discord 或 WebSocket。

### 05. 创建 TurnContext 与阶段管线

位置：`nanobot/agent/loop.py` 的 `AgentLoop._process_message()`。

这一步将 `InboundMessage` 提升为 `TurnContext`，并依次执行：

```text
restore -> compact -> command -> build -> run -> save -> respond
```

对于本文的普通文本消息，`command` 阶段不提前返回，继续进入 `build`。每个阶段由
`_run_turn_stage()` 包裹，因此可以看到该阶段耗时和失败位置。

### 06. 构建模型输入

位置：`nanobot/agent/loop.py` 的 `AgentLoop._build_turn()`；
`nanobot/agent/context.py`，`ContextBuilder.build_messages()`。

`_build_turn()`：

1. 解析本条消息要使用的 `LLMRuntime`（provider、model、上下文窗口和生成参数）。
2. 读取 session 历史，必要时先做记忆压缩。
3. 解析 runtime context、工作区范围、技能和记忆。
4. 调用 `ContextBuilder` 生成 `initial_messages`。
5. 将用户输入提前写入 session，避免模型调用失败时丢失触发消息。

这里生成的 `initial_messages` 是进入模型循环的第一份消息列表；后续 assistant、tool
和新增输入消息都在 runner 内追加。

### 07-08. 从 AgentLoop 进入 AgentRunner

位置：`nanobot/agent/loop.py` 的 `AgentLoop._run_turn()` 和
`AgentLoop._run_agent_loop()`。

`_run_turn()` 先通过 `TurnDelivery.running()` 发布运行状态，然后把 prompt、runtime、
session、workspace、工具注册表和流式回调传给 `_run_agent_loop()`。

`_run_agent_loop()` 将这些运行时依赖组装成 `AgentRunSpec`，只调用一次
`AgentRunner.run()`。它还负责：

- 将文本增量传给 `TurnDelivery`；
- 保存工具循环 checkpoint；
- 将请求上下文绑定给工具；
- 将最终的 `final_content`、完整消息列表和停止原因写回 `TurnContext`。

### 09. Runner 生命周期与迭代器

位置：`nanobot/agent/runner.py` 的 `AgentRunner.run()` 和
`AgentRunner._run_core()`。

`run()` 负责 hook 的 `before_run`、`after_run`、错误和 finally 生命周期。真正的 agent
循环在 `_run_core()`：每次迭代先用 `ContextGovernor` 为模型准备上下文，再调用
`_request_model()`。

每轮可能出现三种结果：

- 有工具调用：记录 assistant tool call，执行工具，追加 tool 消息，进入下一轮；
- 有最终文本：追加 assistant 消息并结束；
- 错误、空响应或达到最大迭代数：按配置生成错误/兜底回复并结束。

### 09b. 请求 provider

位置：`nanobot/agent/runner.py` 的 `AgentRunner._request_model()`；
`nanobot/providers/base.py` 的 `chat_stream_with_retry()` 和
`chat_with_retry()`。

Runner 将以下内容交给 provider：

- 治理后的 `messages`；
- `ToolRegistry.get_definitions()` 生成的工具 schema；
- `LLMRuntime` 中的模型与生成参数；
- 流式文本、思考内容和 provider-hosted tool event 的回调。

provider 负责把统一请求转换成具体厂商协议，并把结果转换成统一的 `LLMResponse`。
`*_with_retry()` 在瞬时错误时执行重试；业务层不需要知道 HTTP、SDK 或厂商字段。

### 10. 流式文本回传

当 provider 产生文本增量时，`_request_model()` 通过 hook 调用 `TurnDelivery` 的
`on_stream`。`TurnDelivery._publish_stream()` 将增量封装为 `StreamDeltaEvent`，放入
outbound 队列。它不等待最终回答才发送，因此支持流式的通道可以边生成边展示。

非流式 provider 会在请求完成后一次性返回文本，仍然经过同一个 `LLMResponse` 和最终
回复路径。

### 11. 工具调用循环

位置：`nanobot/agent/runner.py` 的 `AgentRunner._execute_tools()` 和
`AgentRunner._run_tool()`。

当 `LLMResponse.should_execute_tools` 为真：

1. Runner 将 assistant 的 tool calls 追加到消息列表。
2. `_execute_tools()` 按依赖关系拆分批次，必要时并发执行。
3. `_run_tool()` 先做重复外部访问和工作区/SSRF 安全判断。
4. `ToolRegistry.prepare_call()` 找到工具、转换参数并校验 schema。
5. `prepare_call()` 返回具体工具后，`_run_tool()` 直接调用 `Tool.execute()`，并将异常转换为可回传的工具结果文本和事件。
6. Runner 将每个结果追加成 `role=tool` 消息，再次请求模型。

工具不是回复链路的终点；工具结果必须回到模型，模型才能决定下一步或生成最终文本。

### 12. 保存 turn 与组装回复

位置：`nanobot/agent/loop.py` 的 `_persist_turn()` 和 `_prepare_outbound()`。

模型循环返回后，`_persist_turn()` 将本轮新增 assistant/tool 消息写回 session，记录
延迟，清理 pending/checkpoint，并安排必要的记忆整合。

`_prepare_outbound()` 再将 `final_content`、目标 channel、chat id、延迟和停止原因组装
成 `OutboundMessage`。此时仍然没有调用具体平台 SDK。

### 13-14. 出站总线

位置：`nanobot/agent/turn_delivery.py` 的 `TurnDelivery.complete()`，以及
`nanobot/bus/queue.py` 的 `publish_outbound()` / `consume_outbound()`。

`complete()` 将最终 `OutboundMessage` 放入 outbound 队列，并发布 turn 完成事件。流式
场景还可能早已发布多个 `StreamDeltaEvent` 和 `StreamEndEvent`；最终消息是否再发送由
`TurnDelivery` 根据 streamed 状态决定。

### 15-16. 出站分发与平台发送

位置：`nanobot/channels/manager.py` 的 `_dispatch_outbound()` 和
`_send_once()`。

`ChannelManager`：

1. 从 outbound 队列取出事件。
2. 合并连续流式增量，过滤不应展示的进度事件。
3. 对普通回复做重复抑制，并通过 `_send_with_retry()` 执行发送重试。
4. 将 `StreamDeltaEvent` 映射到 `send_delta()`，将普通 `OutboundMessage` 映射到 `send()`。

最后一步才进入 Telegram、Discord、Slack、WebSocket 等具体通道的实现，完成平台侧
回复。

## 调试阅读顺序

要跟踪一次真实消息，建议使用同一个 `turn_id` 和 session key，按以下顺序查看：

1. 在通道实现中找到调用 `BaseChannel._handle_message()` 的平台回调。
2. 查看 `InboundMessage` 的 `channel`、`chat_id`、`session_key` 和 `metadata`。
3. 在 `AgentLoop._dispatch()` 确认有效 session key 和锁是否拿到。
4. 在 `_run_turn_stage()` 日志中确认卡在哪个阶段。
5. 在 `_build_turn()` 检查历史、runtime 和 `initial_messages`。
6. 在 `AgentRunner._request_model()` 检查 provider、model、是否流式和工具 schema。
7. 若有工具调用，沿 `_execute_tools()` -> `_run_tool()` ->
   `ToolRegistry.prepare_call()` -> `Tool.execute()` 查看参数和错误。
8. 在 `_persist_turn()` 确认会话是否保存。
9. 在 `_dispatch_outbound()` 确认回复是否被合并、抑制、重试或发送。

## 关键不变量

- `InboundMessage` 只在通道入口构造一次，agent 内部使用统一字段。
- 同一 session key 的 turn 串行，不同 session 可以并发。
- `AgentRunner` 不知道具体聊天平台；平台发送只发生在 `ChannelManager` 之后。
- 工具调用必须以 assistant tool call + tool result 的消息对回到模型上下文。
- session 保存发生在最终回复组装之前，模型失败时仍保留用户输入和可恢复 checkpoint。
- 流式增量是出站事件，不改变最终 `OutboundMessage` 的统一接口。

## 相关源码

- `nanobot/channels/base.py`
- `nanobot/cli/commands.py`
- `nanobot/bus/queue.py`
- `nanobot/agent/loop.py`
- `nanobot/agent/turn_delivery.py`
- `nanobot/agent/runner.py`
- `nanobot/agent/tools/registry.py`
- `nanobot/providers/base.py`
- `nanobot/channels/manager.py`
