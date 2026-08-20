from __future__ import annotations

import asyncio
import hashlib
import io
import random
import shutil
from pathlib import Path
from typing import Literal

import httpx
from PIL import Image, ImageChops, ImageFilter, ImageOps, UnidentifiedImageError

from .config import Config


class MediaError(RuntimeError):
    pass


class PermanentMediaError(MediaError):
    pass


class MediaNotFoundError(PermanentMediaError):
    pass


class MediaStorageError(MediaError):
    pass


def _load_portrait_image(content: bytes) -> Image.Image:
    try:
        with Image.open(io.BytesIO(content)) as source:
            source.load()
            image = source.convert("RGBA")
    except (OSError, UnidentifiedImageError) as error:
        raise MediaError("立绘图片无法解析") from error
    if image.width < 10 or image.height < 10:
        raise MediaError("立绘图片尺寸过小")
    if image.getchannel("A").getbbox() is None:
        raise MediaError("立绘没有可见内容")
    return image


class ImageCropper:
    """Crop a useful opaque region without recursive random retries."""

    HARD_SIZE_RATIOS = (
        (0.10, 0.18),
        (0.14, 0.14),
        (0.18, 0.10),
    )
    NIGHTMARE_SIZE_RATIOS = (
        (0.13, 0.21),
        (0.17, 0.17),
        (0.21, 0.13),
    )
    HARD_ANCHORS = (
        (0.08, 0.18),
        (0.08, 0.50),
        (0.08, 0.82),
        (0.50, 0.88),
        (0.92, 0.82),
        (0.92, 0.50),
        (0.92, 0.18),
    )

    def __init__(
        self,
        content: bytes,
        *,
        rng: random.Random | None = None,
        difficulty: Literal["normal", "hard", "nightmare"] = "normal",
        max_transparent_ratio: float | None = None,
    ) -> None:
        self.image = _load_portrait_image(content)
        self.rng = rng or random.Random()
        if difficulty not in {"normal", "hard", "nightmare"}:
            raise ValueError(f"未知立绘裁剪难度：{difficulty}")
        self.difficulty = difficulty
        self.max_transparent_ratio = (
            max_transparent_ratio
            if max_transparent_ratio is not None
            else (45.0 if difficulty in {"hard", "nightmare"} else 30.0)
        )
        if difficulty == "hard":
            width_ratio, height_ratio = self.rng.choice(self.HARD_SIZE_RATIOS)
            self.expand_ratio = 0.12
        elif difficulty == "nightmare":
            width_ratio, height_ratio = self.rng.choice(
                self.NIGHTMARE_SIZE_RATIOS
            )
            self.expand_ratio = 0.14
        else:
            width_ratio = height_ratio = 0.20
            self.expand_ratio = 0.20
        self.size = [
            max(1, int(self.image.width * width_ratio)),
            max(1, int(self.image.height * height_ratio)),
        ]
        self.position = self._choose_position()

    @staticmethod
    def transparent_ratio(image: Image.Image) -> float:
        alpha = image.getchannel("A")
        histogram = alpha.histogram()
        transparent = sum(histogram[:16])
        return transparent / max(1, image.width * image.height) * 100

    def _box(self, position: tuple[int, int] | None = None) -> tuple[int, int, int, int]:
        x, y = self.position if position is None else position
        return x, y, x + self.size[0], y + self.size[1]

    @staticmethod
    def _intersection_ratio(
        first: tuple[int, int, int, int],
        second: tuple[int, int, int, int],
    ) -> float:
        left = max(first[0], second[0])
        top = max(first[1], second[1])
        right = min(first[2], second[2])
        bottom = min(first[3], second[3])
        if right <= left or bottom <= top:
            return 0.0
        intersection = (right - left) * (bottom - top)
        area = max(1, (first[2] - first[0]) * (first[3] - first[1]))
        return intersection / area

    @staticmethod
    def _clamp(value: int, minimum: int, maximum: int) -> int:
        return min(maximum, max(minimum, value))

    def _hard_score(
        self,
        position: tuple[int, int],
        alpha_box: tuple[int, int, int, int],
    ) -> float:
        crop_box = self._box(position)
        transparent = self.transparent_ratio(self.image.crop(crop_box))
        opaque_left, opaque_top, opaque_right, opaque_bottom = alpha_box
        opaque_width = max(1, opaque_right - opaque_left)
        opaque_height = max(1, opaque_bottom - opaque_top)
        core_box = (
            round(opaque_left + opaque_width * 0.20),
            round(opaque_top + opaque_height * 0.08),
            round(opaque_left + opaque_width * 0.80),
            round(opaque_top + opaque_height * 0.62),
        )
        core_overlap = self._intersection_ratio(crop_box, core_box)
        center_x = position[0] + self.size[0] / 2
        center_y = position[1] + self.size[1] / 2
        normalized_x = (center_x - opaque_left) / opaque_width
        normalized_y = (center_y - opaque_top) / opaque_height
        distance_from_core = (
            (normalized_x - 0.5) ** 2 + (normalized_y - 0.35) ** 2
        ) ** 0.5
        invalid_penalty = max(0.0, transparent - self.max_transparent_ratio) * 12
        return (
            invalid_penalty
            + transparent * 0.35
            + core_overlap * 140
            - distance_from_core * 24
        )

    def _hard_positions(
        self,
        *,
        min_x: int,
        min_y: int,
        max_x: int,
        max_y: int,
        alpha_box: tuple[int, int, int, int],
    ) -> list[tuple[int, int]]:
        opaque_left, opaque_top, opaque_right, opaque_bottom = alpha_box
        opaque_width = max(1, opaque_right - opaque_left)
        opaque_height = max(1, opaque_bottom - opaque_top)
        positions: list[tuple[int, int]] = []
        for anchor_x, anchor_y in self.HARD_ANCHORS:
            positions.append(
                (
                    self._clamp(
                        round(
                            opaque_left
                            + opaque_width * anchor_x
                            - self.size[0] / 2
                        ),
                        min_x,
                        max_x,
                    ),
                    self._clamp(
                        round(
                            opaque_top
                            + opaque_height * anchor_y
                            - self.size[1] / 2
                        ),
                        min_y,
                        max_y,
                    ),
                )
            )
        for _ in range(64):
            positions.append(
                (
                    self.rng.randint(min_x, max_x) if max_x > min_x else min_x,
                    self.rng.randint(min_y, max_y) if max_y > min_y else min_y,
                )
            )
        return positions

    def _choose_position(self) -> list[int]:
        max_x = max(0, self.image.width - self.size[0])
        max_y = max(0, self.image.height - self.size[1])
        alpha_box = self.image.getchannel("A").getbbox()
        if alpha_box is None:
            raise MediaError("立绘没有可见内容")
        opaque_left, opaque_top, opaque_right, opaque_bottom = alpha_box
        min_x = max(0, opaque_left - self.size[0] + 1)
        min_y = max(0, opaque_top - self.size[1] + 1)
        candidate_max_x = min(max_x, max(min_x, opaque_right - 1))
        candidate_max_y = min(max_y, max(min_y, opaque_bottom - 1))
        if self.difficulty in {"hard", "nightmare"}:
            positions = self._hard_positions(
                min_x=min_x,
                min_y=min_y,
                max_x=candidate_max_x,
                max_y=candidate_max_y,
                alpha_box=alpha_box,
            )
            best_position = min(
                positions,
                key=lambda position: self._hard_score(position, alpha_box),
            )
            return [best_position[0], best_position[1]]
        best_position = (0, 0)
        best_ratio = 101.0
        for _ in range(32):
            position = (
                self.rng.randint(min_x, candidate_max_x)
                if candidate_max_x > min_x
                else min_x,
                self.rng.randint(min_y, candidate_max_y)
                if candidate_max_y > min_y
                else min_y,
            )
            ratio = self.transparent_ratio(self.image.crop(self._box(position)))
            if ratio < best_ratio:
                best_position = position
                best_ratio = ratio
            if ratio < self.max_transparent_ratio:
                break
        return [best_position[0], best_position[1]]

    def expand(self, pixels: int | None = None) -> bool:
        if self.size[0] >= self.image.width and self.size[1] >= self.image.height:
            return False
        amount = (
            pixels
            if pixels is not None
            else max(1, int(self.image.width * self.expand_ratio))
        )
        grow_x = min(amount, self.image.width - self.size[0])
        grow_y = min(amount, self.image.height - self.size[1])
        new_width = self.size[0] + grow_x
        new_height = self.size[1] + grow_y
        center_x = self.position[0] + self.size[0] / 2
        center_y = self.position[1] + self.size[1] / 2
        self.position[0] = min(
            max(0, round(center_x - new_width / 2)),
            self.image.width - new_width,
        )
        self.position[1] = min(
            max(0, round(center_y - new_height / 2)),
            self.image.height - new_height,
        )
        self.size = [new_width, new_height]
        return True

    def crop(self) -> bytes:
        output = io.BytesIO()
        self.cropped_image().save(output, format="PNG", optimize=True)
        return output.getvalue()

    def cropped_image(self) -> Image.Image:
        return self.image.crop(self._box())


class NightmarePortrait:
    """Apply a stable false-color, duotone, or line-art effect."""

    EFFECTS = ("false_color", "duotone", "outline")
    FALSE_COLOR_HUE_SHIFTS = (48, 80, 112, 144, 176, 208)
    DUOTONE_PALETTES = (
        ((20, 24, 38), (235, 73, 96)),
        ((15, 33, 42), (62, 214, 190)),
        ((34, 27, 20), (241, 188, 74)),
        ((28, 24, 42), (167, 139, 250)),
    )

    def __init__(
        self,
        content: bytes,
        *,
        rng: random.Random | None = None,
        effect: Literal["false_color", "duotone", "outline"] | None = None,
    ) -> None:
        self.rng = rng or random.Random()
        self.cropper = ImageCropper(
            content,
            rng=self.rng,
            difficulty="nightmare",
        )
        selected_effect = effect or self.rng.choice(self.EFFECTS)
        if selected_effect not in self.EFFECTS:
            raise ValueError(f"未知噩梦立绘效果：{selected_effect}")
        self.effect = selected_effect
        self.hue_shift = self.rng.choice(self.FALSE_COLOR_HUE_SHIFTS)
        self.palette = self.rng.choice(self.DUOTONE_PALETTES)

    def expand(self) -> bool:
        return self.cropper.expand()

    @staticmethod
    def _outline(image: Image.Image) -> Image.Image:
        alpha = image.getchannel("A")
        white_background = Image.new("RGBA", image.size, (255, 255, 255, 255))
        composite = Image.alpha_composite(white_background, image)
        luminance = ImageOps.grayscale(composite.convert("RGB")).filter(
            ImageFilter.GaussianBlur(0.45)
        )
        detail_edges = luminance.filter(ImageFilter.FIND_EDGES)
        alpha_edges = alpha.filter(ImageFilter.FIND_EDGES)
        edges = ImageChops.lighter(detail_edges, alpha_edges)
        edges = ImageOps.autocontrast(edges).filter(ImageFilter.MaxFilter(3))
        line_art = edges.point(lambda value: 0 if value >= 40 else 255)
        return Image.merge(
            "RGBA",
            (
                line_art,
                line_art,
                line_art,
                Image.new("L", image.size, 255),
            ),
        )

    def _false_color(self, image: Image.Image) -> Image.Image:
        alpha = image.getchannel("A")
        hue, saturation, value = image.convert("RGB").convert("HSV").split()
        shifted_hue = hue.point(
            lambda channel: (channel + self.hue_shift) % 256
        )
        boosted_saturation = saturation.point(
            lambda channel: min(255, max(64, round(channel * 1.15)))
        )
        transformed = Image.merge(
            "HSV",
            (shifted_hue, boosted_saturation, value),
        ).convert("RGBA")
        transformed.putalpha(alpha)
        return transformed

    def _transform(self, image: Image.Image) -> Image.Image:
        alpha = image.getchannel("A")
        if self.effect == "false_color":
            return self._false_color(image)
        if self.effect == "outline":
            return self._outline(image)
        grayscale = ImageOps.grayscale(image.convert("RGB"))
        transformed = ImageOps.colorize(
            grayscale,
            black=self.palette[0],
            white=self.palette[1],
        )
        transformed.putalpha(alpha)
        return transformed

    def render(self) -> bytes:
        output = io.BytesIO()
        self._transform(self.cropper.cropped_image()).save(
            output,
            format="PNG",
            optimize=True,
        )
        return output.getvalue()


class PixelatedPortrait:
    """Render a full portrait at progressively finer pixel resolutions."""

    LEVEL_DIVISORS = (256, 128, 64, 32, 16, 8, 4, 2, 1)
    MIN_SHORT_EDGE = 2
    MAX_OUTPUT_EDGE = 1024

    def __init__(self, content: bytes) -> None:
        self.image = _load_portrait_image(content)
        if max(self.image.size) > self.MAX_OUTPUT_EDGE:
            self.image.thumbnail(
                (self.MAX_OUTPUT_EDGE, self.MAX_OUTPUT_EDGE),
                Image.Resampling.LANCZOS,
            )
        short_edge = min(self.image.size)
        self.levels = tuple(
            dict.fromkeys(
                min(
                    short_edge,
                    max(self.MIN_SHORT_EDGE, short_edge // divisor),
                )
                for divisor in self.LEVEL_DIVISORS
            )
        )
        self.level_index = 0

    @property
    def pixel_size(self) -> int:
        return self.levels[self.level_index]

    def _render(self) -> bytes:
        scale = self.pixel_size / min(self.image.size)
        reduced_size = (
            max(1, round(self.image.width * scale)),
            max(1, round(self.image.height * scale)),
        )
        reduced = self.image.resize(reduced_size, Image.Resampling.BOX)
        pixelated = reduced.resize(self.image.size, Image.Resampling.NEAREST)
        output = io.BytesIO()
        pixelated.save(output, format="PNG", optimize=True)
        return output.getvalue()

    def render(self) -> bytes:
        return self._render()

    def refine(self) -> bytes | None:
        if self.level_index + 1 >= len(self.levels):
            return None
        self.level_index += 1
        return self._render()


class AssetStore:
    def __init__(self, config: Config, client: httpx.AsyncClient) -> None:
        self.config = config
        self.client = client
        self.directory = config.operator_guess_cache_directory / "images"
        self._locks: dict[str, asyncio.Lock] = {}

    def _path_for(self, url: str) -> Path:
        return self.directory / f"{hashlib.sha256(url.encode('utf-8')).hexdigest()}.bin"

    def is_cached(self, url: str) -> bool:
        path = self._path_for(url)
        try:
            return path.is_file() and path.stat().st_size > 0
        except OSError:
            return False

    @staticmethod
    def _validate_image(content: bytes) -> None:
        try:
            with Image.open(io.BytesIO(content)) as image:
                image.verify()
                width, height = image.size
        except (OSError, UnidentifiedImageError) as error:
            raise PermanentMediaError("下载内容不是有效图片") from error
        if width < 10 or height < 10 or width * height > 40_000_000:
            raise PermanentMediaError("图片尺寸不在允许范围内")

    async def _download(self, url: str) -> bytes:
        last_error: Exception | None = None
        for attempt in range(self.config.operator_guess_request_retries + 1):
            try:
                async with self.client.stream("GET", url) as response:
                    if response.status_code == 404:
                        raise MediaNotFoundError("图片资源不存在")
                    response.raise_for_status()
                    content_type = response.headers.get("content-type", "")
                    if content_type and not content_type.lower().startswith("image/"):
                        raise PermanentMediaError("资源服务器返回了非图片内容")
                    chunks: list[bytes] = []
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > self.config.operator_guess_max_image_bytes:
                            raise PermanentMediaError("图片超过大小限制")
                        chunks.append(chunk)
                content = b"".join(chunks)
                await asyncio.to_thread(self._validate_image, content)
                return content
            except MediaNotFoundError:
                raise
            except PermanentMediaError:
                raise
            except (httpx.HTTPError, MediaError) as error:
                last_error = error
                if attempt < self.config.operator_guess_request_retries:
                    await asyncio.sleep(2**attempt)
        raise MediaError(f"图片获取失败：{type(last_error).__name__}") from last_error

    async def get_cached(self, url: str) -> bytes:
        path = self._path_for(url)
        lock = self._locks.setdefault(url, asyncio.Lock())
        async with lock:
            try:
                content = await asyncio.to_thread(path.read_bytes)
                await asyncio.to_thread(self._validate_image, content)
                return content
            except (OSError, MediaError) as error:
                path.unlink(missing_ok=True)
                raise MediaError("本地图片缓存不可用") from error

    async def get(self, url: str) -> bytes:
        path = self._path_for(url)
        lock = self._locks.setdefault(url, asyncio.Lock())
        async with lock:
            if path.exists():
                try:
                    content = await asyncio.to_thread(path.read_bytes)
                    await asyncio.to_thread(self._validate_image, content)
                    return content
                except (OSError, MediaError):
                    path.unlink(missing_ok=True)
            content = await self._download(url)
            self.directory.mkdir(parents=True, exist_ok=True)
            free_bytes = shutil.disk_usage(self.directory).free
            if (
                free_bytes - len(content)
                < self.config.operator_guess_cache_min_free_bytes
            ):
                raise MediaStorageError("磁盘剩余空间不足，停止缓存图片")
            temporary = path.with_suffix(".tmp")
            await asyncio.to_thread(temporary.write_bytes, content)
            temporary.replace(path)
            return content

    async def prune(self, keep_urls: set[str]) -> int:
        if not self.directory.exists():
            return 0
        keep_names = {self._path_for(url).name for url in keep_urls}

        def remove_unused() -> int:
            removed = 0
            for path in self.directory.iterdir():
                if not path.is_file() or path.name in keep_names:
                    continue
                path.unlink(missing_ok=True)
                removed += 1
            return removed

        return await asyncio.to_thread(remove_unused)
