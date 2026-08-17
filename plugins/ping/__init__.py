from nonebot import on_fullmatch
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import MessageEvent

from plugins.manager_suite.response_blocks import response_blocks


ping = on_fullmatch(
    "/ping",
    priority=10,
    block=True,
)


@ping.handle()
async def handle_ping(bot: Bot, event: MessageEvent) -> None:
    if not await response_blocks.allows_response(bot, event):
        return
    await ping.finish("pong")
