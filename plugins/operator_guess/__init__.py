"""Arknights operator guessing game with seasonal scoring."""

from nonebot.plugin import PluginMetadata


__plugin_meta__ = PluginMetadata(
    name="猜干员",
    description="立绘与技能猜干员，多人竞速并按赛季累计积分",
    usage=(
        "管理及以上权限发送 @Bot 猜干员；也可直接发送 @Bot 猜干员立绘 或 "
        "@Bot 猜干员困难立绘、@Bot 猜干员像素立绘、@Bot 猜干员技能。使用 "
        "@Bot 猜干员别名 查看 <干员名> 查询别名"
    ),
)


from . import commands as commands
from . import runtime as runtime
