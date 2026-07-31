from nonebot import on_fullmatch


ping = on_fullmatch(
    "/ping",
    priority=10,
    block=True,
)


@ping.handle()
async def handle_ping() -> None:
    await ping.finish("pong")
