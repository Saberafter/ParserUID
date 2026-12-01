"""为 DLsite 专属皮肤模板并发预加载封面图、氛围背景与样本预览图。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from collections.abc import Mapping

import httpx
from PIL import ImageFilter

from ...models import PreviewCard
from ...helpers import (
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

_DLSITE_IMG_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.dlsite.com/",
}


async def _fetch_img(url: str | None, *, proxy: str | None) -> Path | None:
    if not url:
        return None
    try:
        return await download_image(url, headers=_DLSITE_IMG_HEADERS, proxy=proxy)
    except (httpx.HTTPError, DownloadException, OSError, ValueError):
        return None


def _uri_hero(path: Path | None, *, blur: bool) -> str:
    if path is None or not path.is_file():
        return ""
    try:
        img = fit_width(read_rgba(path), 1000)
        if blur:
            img = img.filter(ImageFilter.GaussianBlur(radius=22))
        img = fade_vertical(img, top_ratio=0.0, bottom_ratio=0.16)
        return data_uri(img)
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
            wash=(12, 16, 30, 192),
        )
        return data_uri(bg)
    except Exception:
        return ""


def _uri_sample(path: Path | None) -> str:
    if path is None or not path.is_file():
        return ""
    try:
        return data_uri(fit_cover(read_rgba(path), (560, 420)))
    except Exception:
        return ""


def _uri_logo(path: Path | None) -> str:
    if path is None or not path.is_file():
        return ""
    try:
        return data_uri(fit_contain(read_rgba(path), (64, 64)))
    except Exception:
        return ""


async def prepare_dlsite_context(
    card: PreviewCard,
    *,
    proxy: str | None = None,
) -> dict[str, object]:
    """将 DLsite 远程封面与样本图并发下载并转换为内联 data URI。"""
    raw: Mapping[str, object] = card.custom_data
    dl: dict[str, object] = dict(raw)
    dl["logo_uri"] = _uri_logo(card.platform_logo_path)

    hide_images = bool(raw.get("hide_images"))
    blur_cover = bool(raw.get("blur_cover"))

    if hide_images:
        dl["hero_uri"] = ""
        dl["ambient_uri"] = ""
        dl["sample_uris"] = []
        return dl

    raw_samples = raw.get("sample_urls")
    sample_urls = [str(u) for u in raw_samples if u] if isinstance(raw_samples, list) else []

    cover_path = card.cover_path
    cover_task = (
        asyncio.sleep(0, result=cover_path)
        if cover_path is not None
        else _fetch_img(card.cover_url, proxy=proxy)
    )
    sample_tasks = [_fetch_img(u, proxy=proxy) for u in sample_urls[:4]]
    fetched = await asyncio.gather(cover_task, *sample_tasks)

    resolved_cover = fetched[0]
    sample_paths = fetched[1:]

    dl["hero_uri"] = _uri_hero(resolved_cover, blur=blur_cover)
    dl["ambient_uri"] = _uri_ambient(resolved_cover)
    dl["sample_uris"] = [uri for uri in (_uri_sample(p) for p in sample_paths) if uri]
    return dl
