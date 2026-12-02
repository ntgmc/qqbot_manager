"""A compact farming chart, rendered with the bundled Chinese fonts."""

from __future__ import annotations

import asyncio
from datetime import datetime
from io import BytesIO
from zoneinfo import ZoneInfo

from nonebot import logger
from nonebot.adapters.milky import Message, MessageSegment
from PIL import Image, ImageDraw, ImageFont, ImageOps

from plugins.bot_core.markdown import BUNDLED_BOLD_FONT, BUNDLED_FONT

from .icons import load_material_icons
from .service import Drop, FarmingReport


WIDTH = 960
BG = "#F1F4F8"
INK = "#172C45"
MUTED = "#50647B"
BLUE = "#195FAD"
ORANGE = "#A04C0B"
ZONE = ZoneInfo("Asia/Shanghai")


def recommendation(report: FarmingReport) -> str:
    if report.material:
        available = [drop for drop in (*report.activity, *report.permanent) if drop.sanity_per_item is not None]
        if not available:
            return "暂无足够的直接掉落数据，可考虑加工站合成或活动商店兑换。"
        best = min(available, key=lambda drop: drop.sanity_per_item)
        return f"缺{report.material}：优先刷 {best.stage}（{'当前活动' if best.activity else '常驻关卡'}）。"
    if report.activity:
        return "先补库存缺口，再选活动材料；常驻对照见下方。"
    if report.active_events:
        return "活动掉落数据仍在收集中，先查缺少的材料或参考常驻关卡。"
    return "当前未收录开放的材料活动，按库存缺口补常见材料。"


def drop_description(drop: Drop) -> str:
    cost = drop.sanity_per_item
    if cost is None:
        return f"{drop.stage} → {drop.material}｜掉落数据收集中"
    return f"{drop.stage} → {drop.material}｜单件 {cost:.1f} 理智｜每次平均 {drop.yield_per_run:.2f} 件"


def build_farming_text(report: FarmingReport) -> str:
    lines = [f"刷图推荐 · {report.material or '当前活动'}", recommendation(report)]
    for title, drops in (("当前活动", report.activity), ("常驻关卡", report.permanent)):
        lines.append(title)
        lines.extend(drop_description(drop) for drop in drops)
        if not drops:
            lines.append("暂无可推荐关卡。")
    if report.active_events:
        lines.append("开放活动：" + "、".join(report.active_events))
    if report.stale:
        lines.append("数据更新失败，正在使用缓存。")
    lines.append("来源：企鹅物流国服掉落统计；按目标材料单件理智排序，不含合成与商店收益。")
    lines.append("https://penguin-stats.io/ ｜ 参考更多综合收益：https://ark.yituliu.cn/")
    return "\n".join(lines)


def render_farming_png(report: FarmingReport) -> bytes:
    icons = load_material_icons()
    fonts = {
        (size, bold): ImageFont.truetype(str(BUNDLED_BOLD_FONT if bold else BUNDLED_FONT), size)
        for size in (20, 22, 24, 26, 28, 32, 44, 52) for bold in (False, True)
    }

    def wrap(value: str, size: int, width: int, bold: bool = False) -> list[str]:
        lines, line = [], ""
        for char in value:
            if line and (char == "\n" or fonts[size, bold].getlength(line + char) > width):
                lines.append(line)
                line = ""
            if char != "\n":
                line += char
        if line:
            lines.append(line)
        return lines or [""]

    def text(draw, x, y, value, size=24, color=INK, bold=False):
        draw.text((x, y), value, font=fonts[size, bold], fill=color, anchor="lt")

    blocks: list[Image.Image] = []

    def note(value: str, *, accent: bool = False) -> None:
        lines = wrap(value, 24, 816)
        block = Image.new("RGB", (880, 36 + 34 * len(lines)), "#DFEAF7" if accent else BG)
        draw = ImageDraw.Draw(block)
        for index, line in enumerate(lines):
            text(draw, 24, 18 + index * 34, line, color=BLUE if accent else MUTED)
        blocks.append(block)

    note(recommendation(report), accent=True)
    if report.stale:
        note("更新失败，正在使用缓存；关卡开放时间已按当前时间重新核对。")
    if report.active_events:
        note("开放活动：" + "、".join(report.active_events))

    permanent: dict[str, Drop] = {}
    for drop in report.permanent:
        if drop.sanity_per_item is not None and (
            drop.material_id not in permanent
            or drop.sanity_per_item < permanent[drop.material_id].sanity_per_item
        ):
            permanent[drop.material_id] = drop
    for section, (title, drops, accent) in enumerate((
        ("当前活动", report.activity, ORANGE), ("常驻关卡", report.permanent, BLUE),
    ), 1):
        heading = Image.new("RGB", (880, 70), BG)
        draw = ImageDraw.Draw(heading)
        draw.rectangle((0, 20, 5, 54), fill=accent)
        text(draw, 20, 22, f"0{section}  {title}", 28, accent, True)
        text(draw, 600, 29, "单件理智越少越省", 22, MUTED)
        blocks.append(heading)
        if not drops:
            note("暂无可推荐的开放活动关卡，或掉落数据尚未收录。" if section == 1 else "暂无足够的直接掉落数据，可查看加工站合成。")
        for drop in drops:
            zone_lines = wrap(drop.zone, 20, 816)
            comparison = ""
            baseline = permanent.get(drop.material_id)
            cost = drop.sanity_per_item
            if drop.activity and baseline is not None and cost is not None:
                saving = (1 - cost / baseline.sanity_per_item) * 100
                comparison = (
                    f"对照常驻 {baseline.stage}（{baseline.sanity_per_item:.1f} 理智/件）"
                    f" · {'节省' if saving >= 0 else '多耗'} {abs(saving):.1f}%"
                )
            comparison_lines = wrap(comparison, 22, 784) if comparison else []
            name_lines = wrap(drop.material, 28, 420, bold=True)
            content_y = max(130, 82 + len(name_lines) * 34)
            height = content_y + 28 * len(zone_lines) + 58 + 16
            if drop.closes_at is not None:
                height += 32
            if comparison_lines:
                height += 24 + 30 * len(comparison_lines)
            block = Image.new("RGB", (880, height), "white")
            draw = ImageDraw.Draw(block)
            draw.rectangle((0, 0, 6, height), fill=accent)
            icon = icons.get(drop.material_id)
            if icon is not None:
                artwork = ImageOps.contain(icon, (96, 96), Image.Resampling.LANCZOS)
                block.paste(artwork, (24 + (96 - artwork.width) // 2, 20 + (96 - artwork.height) // 2), artwork)
            else:
                text(draw, 28, 50, "图标缺失", 20, MUTED)
            for row, line in enumerate(name_lines):
                text(draw, 140, 23 + row * 34, line, 28, bold=True)
            stage_size = 44 if fonts[44, True].getlength(drop.stage) < 380 else 28
            text(draw, 140, 30 + len(name_lines) * 34, drop.stage, stage_size, accent, True)
            cost_label = f"{cost:.1f}" if cost is not None else "收集中"
            cost_size = 44 if fonts[44, True].getlength(cost_label) <= 170 else 32
            label_width = fonts[cost_size, True].getlength(cost_label)
            text(draw, 836 - label_width, 26, cost_label, cost_size, accent, True)
            if cost is not None:
                text(draw, 732, 83, "理智 / 件", 22, MUTED)
            else:
                text(draw, 644, 83, "暂不参与效率排序", 22, MUTED)
            y = content_y
            for line in zone_lines:
                text(draw, 24, y, line, 20, MUTED)
                y += 28
            draw.line((24, y + 6, 856, y + 6), fill="#E5EDF6")
            text(draw, 24, y + 22, f"单次消耗  {drop.ap_cost:g} 理智", 22, MUTED)
            text(draw, 550, y + 22, f"统计样本  {drop.samples:,} 次", 22, MUTED)
            y += 58
            if drop.closes_at is not None:
                deadline = datetime.fromtimestamp(drop.closes_at, ZONE)
                text(draw, 24, y, f"活动截止  {deadline:%m-%d %H:%M}", 22, ORANGE)
                y += 32
            if comparison_lines:
                draw.rectangle((24, y, 856, y + 16 + 30 * len(comparison_lines)), fill="#FFF1E4")
                for row, line in enumerate(comparison_lines):
                    text(draw, 40, y + 8 + row * 30, line, 22, ORANGE, True)
            blocks.append(block)

    note("想查其他材料：@Bot 去哪刷 固源岩组")
    current = datetime.fromtimestamp(report.fetched_at, ZONE)
    note(f"企鹅物流 · 国服  /  数据获取 {current:%m-%d %H:%M}\n仅比较直接掉落，不含合成与副产物收益。\n更多综合收益参考：ark.yituliu.cn")
    height = 182 + sum(block.height + 12 for block in blocks) + 22
    image = Image.new("RGB", (WIDTH, height), BG)
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, WIDTH, 8), fill=BLUE)
    text(draw, 40, 37, "ARKNIGHTS / FARMING GUIDE", 20, BLUE, True)
    text(draw, 37, 78, "材料去哪刷" if report.material else "这次刷什么", 52, bold=True)
    text(draw, 40, 143, "活动与常驻分区 · 目标材料单件理智对比", 22, MUTED)
    y = 182
    for block in blocks:
        image.paste(block, (40, y))
        y += block.height + 12
    output = BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


async def render_farming_message(report: FarmingReport) -> Message:
    try:
        image = await asyncio.to_thread(render_farming_png, report)
        return Message(MessageSegment.image(raw=image))
    except Exception as error:
        logger.warning("刷图卡片渲染失败，改用文字：error_type={}", type(error).__name__)
        return Message(build_farming_text(report))
