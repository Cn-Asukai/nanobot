"""Async message queue for decoupled channel-agent communication."""

import asyncio

from nanobot.bus.events import InboundMessage, OutboundMessage


class MessageBus:
    """
    Async message bus that decouples chat channels from the agent core.

    Channels push messages to the inbound queue, and the agent processes
    them and pushes responses to the outbound queue.
    """

    def __init__(self):
        self.inbound: asyncio.Queue[InboundMessage] = asyncio.Queue()
        self.outbound: asyncio.Queue[OutboundMessage] = asyncio.Queue()

    async def publish_inbound(self, msg: InboundMessage) -> None:
        """Publish a message from a channel to the agent."""
        # 单条消息链路 01：通道已经把平台事件统一成 InboundMessage；这里
        # 只负责入队，不解析内容、不调用模型，让通道和 AgentLoop 解耦。
        await self.inbound.put(msg)

    async def consume_inbound(self) -> InboundMessage:
        """Consume the next inbound message (blocks until available)."""
        # 单条消息链路 02：AgentLoop 从这里取出一条待处理消息；Queue 的
        # FIFO 语义只决定等待顺序，真正的会话串行化由 AgentLoop 负责。
        return await self.inbound.get()

    async def publish_outbound(self, msg: OutboundMessage) -> None:
        """Publish a response from the agent to channels."""
        # 单条消息链路 13：AgentLoop/TurnDelivery 将最终回复或流式事件放入
        # 出站队列；这里仍不接触具体平台，发送动作留给 ChannelManager。
        await self.outbound.put(msg)

    async def consume_outbound(self) -> OutboundMessage:
        """Consume the next outbound message (blocks until available)."""
        # 单条消息链路 14：ChannelManager 从这里取出要发给用户的事件。
        return await self.outbound.get()

    @property
    def inbound_size(self) -> int:
        """Number of pending inbound messages."""
        return self.inbound.qsize()

    @property
    def outbound_size(self) -> int:
        """Number of pending outbound messages."""
        return self.outbound.qsize()
