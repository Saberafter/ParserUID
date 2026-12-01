"""为 Steam 专属皮肤模板准备并发图片资源与结构化视图上下文。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from collections.abc import Mapping

import httpx

from ...models import PreviewCard
from ...helpers import (
    circle,
    data_uri,
    fit_cover,
    fit_width,
    read_rgba,
    fit_contain,
    fade_vertical,
    ambient_background,
)
from ....utils.downloader import download_image
from ....utils.exceptions import DownloadException


async def _fetch_image_path(url: str | None, *, proxy: str | None) -> Path | None:
    if not url:
        return None
    try:
        return await download_image(url, proxy=proxy)
    except (httpx.HTTPError, DownloadException, OSError, ValueError):
        return None


def _uri_fit_width(path: Path | None, width: int, *, fade_bottom: float = 0.0) -> str:
    if path is None or not path.is_file():
        return ""
    try:
        img = fit_width(read_rgba(path), width)
        if fade_bottom > 0:
            img = fade_vertical(img, top_ratio=0.0, bottom_ratio=fade_bottom)
        return data_uri(img)
    except Exception:
        return ""


def _uri_workshop_hero(path: Path | None) -> str:
    """对创意工坊预览图做防糊处理：高清大图直接铺宽，小图居中叠加模糊暗底避免马赛克拉伸。"""
    if path is None or not path.is_file():
        return ""
    try:
        src = read_rgba(path)
        if src.width >= 480:
            img = fit_width(src, 1000)
            return data_uri(fade_vertical(img, top_ratio=0.0, bottom_ratio=0.14))
        # 小尺寸预览图：铺一张 1000x460 的高斯虚化暗衬底，再把清晰原图适度放大居中叠放
        canvas_size = (1000, 460)
        bg = ambient_background(src, size=canvas_size, blur=36, wash=(10, 18, 28, 130)).convert("RGBA")
        max_w = min(760, int(src.width * 1.6))
        max_h = min(380, int(src.height * 1.6))
        fg = fit_contain(src, (max(1, max_w), max(1, max_h)))
        x = (canvas_size[0] - fg.width) // 2
        y = (canvas_size[1] - fg.height) // 2
        bg.alpha_composite(fg, (x, y))
        return data_uri(fade_vertical(bg, top_ratio=0.0, bottom_ratio=0.14))
    except Exception:
        return ""


def _uri_cover(path: Path | None, size: tuple[int, int]) -> str:
    if path is None or not path.is_file():
        return ""
    try:
        return data_uri(fit_cover(read_rgba(path), size))
    except Exception:
        return ""


def _uri_circle(path: Path | None, size: int) -> str:
    if path is None or not path.is_file():
        return ""
    try:
        return data_uri(circle(read_rgba(path), size))
    except Exception:
        return ""


def _uri_ambient(path: Path | None) -> str:
    if path is None or not path.is_file():
        return ""
    try:
        bg = ambient_background(
            read_rgba(path),
            size=(620, 1100),
            blur=48,
            wash=(13, 21, 32, 188),
        )
        return data_uri(bg)
    except Exception:
        return ""


def _uri_logo(path: Path | None) -> str:
    if path is None or not path.is_file():
        return ""
    try:
        return data_uri(fit_contain(read_rgba(path), (64, 64)))
    except Exception:
        return ""


async def prepare_steam_context(
    card: PreviewCard,
    *,
    proxy: str | None = None,
) -> dict[str, object]:
    """将 Steam custom_data 中的远程媒体并发转换为模板内联 data URI。"""
    raw: Mapping[str, object] = card.custom_data
    kind = str(raw.get("kind") or "store")
    steam: dict[str, object] = dict(raw)
    steam["logo_uri"] = _uri_logo(card.platform_logo_path)

    # 主封面与氛围背景
    cover_path = card.cover_path
    if cover_path is None and card.cover_url:
        cover_path = await _fetch_image_path(card.cover_url, proxy=proxy)

    if kind == "store":
        steam["hero_uri"] = _uri_fit_width(cover_path, 1000, fade_bottom=0.22)
        steam["ambient_uri"] = _uri_ambient(cover_path)

        raw_shots = raw.get("screenshot_urls")
        shot_urls = [str(u) for u in raw_shots if u] if isinstance(raw_shots, list) else []
        shot_paths = await asyncio.gather(*(_fetch_image_path(u, proxy=proxy) for u in shot_urls[:4]))
        shot_uris = [uri for uri in (_uri_cover(p, (560, 315)) for p in shot_paths) if uri]
        steam["screenshot_uris"] = shot_uris

    elif kind == "workshop":
        steam["hero_uri"] = _uri_workshop_hero(cover_path)
        steam["ambient_uri"] = _uri_ambient(cover_path)
        creator_avatar_url = str(raw.get("creator_avatar_url") or "").strip() or None
        creator_path = await _fetch_image_path(creator_avatar_url, proxy=proxy)
        steam["creator_avatar_uri"] = _uri_circle(creator_path, 96)

    elif kind == "profile":
        avatar_url = str(raw.get("avatar_url") or "").strip() or None
        raw_recent = raw.get("recent_games")
        recent_items = [dict(g) for g in raw_recent if isinstance(g, Mapping)] if isinstance(raw_recent, list) else []

        avatar_task = _fetch_image_path(avatar_url, proxy=proxy)
        recent_tasks = [_fetch_image_path(str(g.get("header_url") or "") or None, proxy=proxy) for g in recent_items]
        fetched = await asyncio.gather(avatar_task, *recent_tasks)

        avatar_path = fetched[0]
        recent_paths = fetched[1:]

        steam["avatar_uri"] = _uri_cover(avatar_path, (184, 184))
        steam["ambient_uri"] = _uri_ambient(cover_path or avatar_path)
        for item, g_path in zip(recent_items, recent_paths):
            item["header_uri"] = _uri_cover(g_path, (368, 172))
        steam["recent_games"] = recent_items

    return steam
