"""DLsite 链接与 RJ/BJ/VJ 番号解析器。"""

from __future__ import annotations

import re
from collections.abc import Sequence

from ..base import BaseParser, handle
from ...config import render_preview_enabled
from ...sender import ContentItem
from ...utils.utils import format_size_bytes
from ...utils.models import Platform
from ...render.models import Metric, ImageBlock
from ...utils.exceptions import ParseException
from .client import SITE_LABELS, DlsiteClient
from .models import DlsiteWorkInfo

DLSITE_URL_PATTERN = (
    r"(?:www\.)?dlsite\.com/[a-zA-Z0-9_-]+/(?:work|announce)/=/product_id/(?P<workno>(?:RJ|BJ|VJ)\d{6,8})"
)
DLSITE_SHORT_URL_PATTERN = r"(?:www\.)?dlsite\.jp/[a-zA-Z0-9_-]+/(?P<workno>(?:RJ|BJ|VJ)\d{6,8})"
WORKNO_STANDALONE_PATTERN = r"(?i)(?<![A-Za-z0-9/])(?P<workno>(?:RJ|BJ|VJ)\d{6,8})(?![A-Za-z0-9])"


def _format_count(value: int | None) -> str:
    if value is None:
        return "—"
    if value >= 10000:
        return f"{value / 10000:.1f}万"
    return f"{value:,}"


def _format_cny(value: float | None) -> str:
    if value is None:
        return ""
    if value <= 0:
        return "免费"
    if abs(value - round(value)) < 0.005:
        return f"约 ¥{int(round(value))}"
    return f"约 ¥{value:.1f}".rstrip("0").rstrip(".")


class DlsiteParser(BaseParser):
    """解析 DLsite 全分区作品链接与 RJ/BJ/VJ 番号，仅发精美专属卡片。"""

    platform = Platform(name="dlsite", display_name="DLsite")

    def _r18_image_mode(self) -> str:
        mode = self.get_config_value("r18_image_mode", "show").strip().lower()
        return mode if mode in {"show", "blur", "hide"} else "show"

    def _sample_limit(self) -> int:
        raw = self.config.values.get("sample_limit", 4)
        try:
            return max(0, min(4, int(raw)))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 4

    def _workno_command_enabled(self) -> bool:
        raw = self.config.values.get("enable_workno_command", True)
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() != "false"

    @handle("dlsite.com/", DLSITE_URL_PATTERN)
    @handle("dlsite.jp/", DLSITE_SHORT_URL_PATTERN)
    async def parse_url(self, searched: re.Match[str]) -> Sequence[ContentItem]:
        workno = (searched.group("workno") or "").strip().upper()
        if not workno:
            raise ParseException("无法从 DLsite 链接提取作品番号")
        return await self._resolve_and_emit(workno)

    @handle("RJ", WORKNO_STANDALONE_PATTERN)
    @handle("rj", WORKNO_STANDALONE_PATTERN)
    @handle("Rj", WORKNO_STANDALONE_PATTERN)
    @handle("BJ", WORKNO_STANDALONE_PATTERN)
    @handle("bj", WORKNO_STANDALONE_PATTERN)
    @handle("Bj", WORKNO_STANDALONE_PATTERN)
    @handle("VJ", WORKNO_STANDALONE_PATTERN)
    @handle("vj", WORKNO_STANDALONE_PATTERN)
    @handle("Vj", WORKNO_STANDALONE_PATTERN)
    async def parse_workno(self, searched: re.Match[str]) -> Sequence[ContentItem]:
        if not self._workno_command_enabled():
            return self.result([])
        workno = (searched.group("workno") or "").strip().upper()
        if not workno:
            return self.result([])
        return await self._resolve_and_emit(workno)

    async def _resolve_and_emit(self, workno: str) -> Sequence[ContentItem]:
        http_client = await self.get_client()
        client = DlsiteClient(http_client)
        info = await client.fetch_work(workno, sample_limit=self._sample_limit())
        return await self._emit_work(info)

    async def _emit_work(self, info: DlsiteWorkInfo) -> Sequence[ContentItem]:
        r18_mode = self._r18_image_mode()
        is_r18 = info.age_category >= 3
        blur_cover = is_r18 and r18_mode == "blur"
        hide_images = is_r18 and r18_mode == "hide"
        show_samples = not hide_images and not blur_cover

        if info.price_jpy <= 0:
            price_main = "免费"
            price_origin = ""
            price_cny_text = ""
        else:
            price_main = f"{info.price_jpy:,} JPY"
            price_origin = (
                f"{info.official_price_jpy:,} JPY"
                if info.discount_rate > 0 and info.official_price_jpy > info.price_jpy
                else ""
            )
            price_cny_text = _format_cny(info.price_cny)

        rate_text = f"{info.rate_average:.2f}" if info.rate_average is not None else "—"
        rate_sub = f"{info.rate_count:,} 人评分" if info.rate_count > 0 else "暂无评分"
        if info.review_count > 0:
            rate_sub += f" · {info.review_count:,} 评论"

        stats: list[dict[str, str]] = []
        if info.dl_count is not None:
            stats.append({"label": "总销量", "value": _format_count(info.dl_count)})
        if info.wishlist_count is not None:
            stats.append({"label": "收藏数", "value": _format_count(info.wishlist_count)})
        if info.file_size_bytes > 0:
            stats.append({"label": "作品容量", "value": format_size_bytes(info.file_size_bytes)})
        if info.regist_date and info.regist_date != "未知":
            stats.append({"label": "发售日期", "value": info.regist_date})

        site_label = SITE_LABELS.get(info.site_id, info.site_id.upper())
        sample_list = list(info.sample_urls) if show_samples else []

        custom_data: dict[str, object] = {
            "kind": "dlsite_work",
            "workno": info.workno,
            "site_id": info.site_id,
            "site_label": site_label,
            "title": info.title,
            "maker_name": info.maker_name,
            "maker_id": info.maker_id,
            "work_type": info.work_type,
            "age_label": info.age_label,
            "age_tone": info.age_tone,
            "is_r18": is_r18,
            "blur_cover": blur_cover,
            "hide_images": hide_images,
            "price_main": price_main,
            "price_origin": price_origin,
            "price_cny_text": price_cny_text,
            "discount_rate": info.discount_rate,
            "discount_end_date": info.discount_end_date or "",
            "rate_text": rate_text,
            "rate_has_score": info.rate_average is not None,
            "rate_sub": rate_sub,
            "best_rank_text": info.best_rank_text or "",
            "feature_badges": [{"text": t, "tone": tone} for t, tone in info.feature_badges],
            "cn_edition_hint": info.cn_edition_hint or "",
            "creators": [{"role": r, "names": n} for r, n in info.creators],
            "stats": stats,
            "genres": list(info.genres),
            "intro": info.intro,
            "sample_urls": sample_list,
            "footer_meta": f"{info.workno} · {site_label} · dlsite.com",
        }

        fallback_metrics: list[Metric] = [Metric("价格", price_main)]
        if info.rate_average is not None:
            fallback_metrics.append(Metric("评分", f"{info.rate_average:.2f}"))
        if info.dl_count is not None:
            fallback_metrics.append(Metric("销量", _format_count(info.dl_count)))

        fallback_blocks = tuple(ImageBlock(url=u) for u in sample_list)

        await self.send_info(
            title=info.title,
            card_type="common",
            author=self.create_author(info.maker_name, uid=info.maker_id or None),
            cover_url=None if hide_images else info.cover_url,
            text=info.intro,
            url=info.url,
            metrics=tuple(fallback_metrics),
            blocks=fallback_blocks,
            extra_info=f"DLsite {info.workno} · {info.work_type} · {info.age_label}",
            custom_data=custom_data,
        )

        if render_preview_enabled():
            return self.result([])

        lines = [
            f"DLsite | [{info.workno}] {info.title}",
            f"社团：{info.maker_name} | 类型：{info.work_type} | 分级：{info.age_label}",
            f"价格：{price_main}" + (f" ({price_cny_text})" if price_cny_text else "") + (f" -{info.discount_rate}%" if info.discount_rate else ""),
        ]
        if info.rate_average is not None:
            lines.append(f"评分：{info.rate_average:.2f} / 5 ({info.rate_count:,} 人)")
        if info.cn_edition_hint:
            lines.append(info.cn_edition_hint)
        if info.intro:
            lines.append(info.intro)
        return self.result([self.create_text_content("\n".join(lines))])
