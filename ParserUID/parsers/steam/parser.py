"""Steam 商店页、创意工坊与个人主页三合一解析器。"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from collections.abc import Sequence

from ..base import BaseParser, handle
from ...config import render_preview_enabled
from ...sender import ContentItem
from ...utils.utils import format_size_bytes
from ...utils.models import Platform
from ...render.models import Metric, ImageBlock
from ...utils.exceptions import ParseException
from .client import SteamClient, region_display_name
from .models import RegionPrice, SteamStoreInfo, SteamProfileInfo, SteamWorkshopInfo

STORE_APP_PATTERN = r"store\.steampowered\.com/(?:agecheck/)?app/(?P<appid>\d+)"
WORKSHOP_PATTERN = r"steamcommunity\.com/(?:sharedfiles|workshop)/filedetails/?\?[^\s\"'<>]*\bid=(?P<item_id>\d+)"
PROFILE_ID64_PATTERN = r"steamcommunity\.com/profiles/(?P<steam_id64>\d{16,20})"
PROFILE_VANITY_PATTERN = r"steamcommunity\.com/id/(?P<vanity>[A-Za-z0-9_\-.]+)"
SHORT_URL_PATTERN = r"https?://s\.team/[A-Za-z0-9._/?%&+=\-#]+"

# steam <游戏名> 极速搜游戏口令正则（内建三重防误触护栏）：
# 1. 严格位于整条消息最开头，不能带 / 或前缀，长度 1~36 且不含问句/长句标点与链接特征；
# 2. 完整排除 steam_status_monitor_V3 全部子命令；
# 3. 排除高频日常吐槽、疑问词、平台与硬件词开头。
_MONITOR_SUBCOMMANDS = (
    r"(?:on|off|addid|delid|bl|game|price|px|list|alllist|config|set|rs|rank|allrank|"
    r"rank_on|help|openbox|fonts|mygames|syncgames|push_group|delpush_group|"
    r"clear_allids|clear_groupids|achievement_on|achievement_off|"
    r"test_[a-z0-9_]+|qq菜单\S*|清除缓存)(?:\s|$)"
)
_CHAT_NOISE_PREFIXES = (
    r"(?:又|炸|崩|挂|卡|慢|登不上|上不去|打不开|连不上|离线|断网|维护|更新|下载|报错|错误|"
    r"怎么|咋|为啥|为什么|是不是|有没有|能不能|可以|帮我|求|有啥|什么|推荐|打折|特卖|"
    r"夏促|冬促|秋促|春促|史低|好友|账号|密码|令牌|社区|商店|客户端|服务器|云存档|库存|"
    r"余额|充值|礼品卡|礼物|家庭|退款|客服|官网|deck\b|os\b|vr\b|link\b|guard\b|api\b|id\b)"
)
STORE_SEARCH_PATTERN = (
    r"(?is)^\s*steam\s+"
    rf"(?!{_MONITOR_SUBCOMMANDS})"
    rf"(?!{_CHAT_NOISE_PREFIXES})"
    r"(?!https?://)"
    r"(?P<query>[^/?？!！。，,；;\r\n]{1,36})\s*$"
)


def _format_count(value: int | None) -> str:
    if value is None:
        return "—"
    if value >= 10000:
        return f"{value / 10000:.1f}万"
    return f"{value:,}"


def _format_cny(value: float | None) -> str:
    if value is None:
        return "—"
    if abs(value - round(value)) < 0.005:
        return f"¥{int(round(value))}"
    return f"¥{value:.2f}".rstrip("0").rstrip(".")


def _format_timestamp(ts: int | None) -> str:
    if ts is None or ts <= 0:
        return "—"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def _format_hours(hours: float | None) -> str:
    if hours is None:
        return "—"
    if hours >= 100:
        return f"{hours:.0f}h"
    if abs(hours - round(hours)) < 0.05:
        return f"{int(round(hours))}h"
    return f"{hours:.1f}h"


def _serialize_region_price(price: RegionPrice) -> dict[str, object]:
    diff_text = ""
    diff_tone = "neutral"
    if price.is_primary:
        diff_text = "主区"
        diff_tone = "primary"
    elif price.diff_cny is not None:
        if price.diff_cny <= -0.5:
            diff_text = f"省 {_format_cny(abs(price.diff_cny))}"
            if price.diff_percent is not None:
                diff_text += f" ({price.diff_percent}%)"
            diff_tone = "cheaper"
        elif price.diff_cny >= 0.5:
            diff_text = f"贵 {_format_cny(price.diff_cny)}"
            if price.diff_percent is not None:
                diff_text += f" (+{price.diff_percent}%)"
            diff_tone = "pricier"
        else:
            diff_text = "基本持平"
            diff_tone = "neutral"
    return {
        "region_code": price.region_code,
        "region_name": price.region_name,
        "currency": price.currency,
        "final_formatted": price.final_formatted,
        "initial_formatted": price.initial_formatted,
        "discount_percent": price.discount_percent,
        "cny_text": _format_cny(price.cny_final),
        "diff_text": diff_text,
        "diff_tone": diff_tone,
        "is_primary": price.is_primary,
        "is_lowest": price.is_lowest,
    }


def _parse_compare_regions(raw: str) -> tuple[str, ...]:
    codes: list[str] = []
    for token in re.split(r"[,，\s;/]+", raw or ""):
        cc = token.strip().upper()
        if len(cc) == 2 and cc.isalpha() and cc not in codes:
            codes.append(cc)
    return tuple(codes[:4])


class SteamParser(BaseParser):
    """解析 Steam 商店页、创意工坊与个人主页链接，仅发送专属高质感卡片。"""

    platform = Platform(name="steam", display_name="Steam")

    def _primary_region(self) -> str:
        raw = self.get_config_value("primary_region", "CN").strip().upper()
        return raw if len(raw) == 2 and raw.isalpha() else "CN"

    def _compare_regions(self) -> tuple[str, ...]:
        raw = self.get_config_value("compare_regions", "UA,JP")
        return _parse_compare_regions(raw)

    def _screenshot_limit(self) -> int:
        raw = self.config.values.get("screenshot_limit", 4)
        try:
            return max(0, min(4, int(raw)))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 4

    def _search_command_enabled(self) -> bool:
        raw = self.config.values.get("enable_search_command", True)
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() != "false"

    async def _build_steam_client(self) -> SteamClient:
        http_client = await self.get_client()
        api_key = self.get_config_value("steam_api_key", "").strip()
        return SteamClient(http_client, api_key=api_key)

    @handle("s.team/", SHORT_URL_PATTERN)
    async def parse_short_url(self, searched: re.Match[str]) -> Sequence[ContentItem]:
        return await self.parse_with_redirect(searched.group(0))

    @handle("store.steampowered.com/agecheck/app/", STORE_APP_PATTERN)
    @handle("store.steampowered.com/app/", STORE_APP_PATTERN)
    async def parse_store_app(self, searched: re.Match[str]) -> Sequence[ContentItem]:
        appid = (searched.group("appid") or "").strip()
        if not appid.isdigit():
            raise ParseException("无效的 Steam 商店 AppID")
        client = await self._build_steam_client()
        info = await client.fetch_store_app(
            appid,
            primary_region=self._primary_region(),
            compare_regions=self._compare_regions(),
            screenshot_limit=self._screenshot_limit(),
        )
        return await self._emit_store(info)

    @handle("steamcommunity.com/sharedfiles/filedetails", WORKSHOP_PATTERN)
    @handle("steamcommunity.com/workshop/filedetails", WORKSHOP_PATTERN)
    async def parse_workshop(self, searched: re.Match[str]) -> Sequence[ContentItem]:
        item_id = (searched.group("item_id") or "").strip()
        if not item_id.isdigit():
            raise ParseException("无效的 Steam 创意工坊条目 ID")
        client = await self._build_steam_client()
        info = await client.fetch_workshop_item(item_id)
        return await self._emit_workshop(info)

    @handle("steamcommunity.com/profiles/", PROFILE_ID64_PATTERN)
    async def parse_profile_id64(self, searched: re.Match[str]) -> Sequence[ContentItem]:
        steam_id64 = (searched.group("steam_id64") or "").strip()
        client = await self._build_steam_client()
        info = await client.fetch_profile(steam_id64, is_vanity=False)
        return await self._emit_profile(info)

    @handle("steamcommunity.com/id/", PROFILE_VANITY_PATTERN)
    async def parse_profile_vanity(self, searched: re.Match[str]) -> Sequence[ContentItem]:
        vanity = (searched.group("vanity") or "").strip()
        if not vanity:
            raise ParseException("无效的 Steam 个人主页 ID")
        client = await self._build_steam_client()
        info = await client.fetch_profile(vanity, is_vanity=True)
        return await self._emit_profile(info)

    @handle("steam ", STORE_SEARCH_PATTERN)
    @handle("Steam ", STORE_SEARCH_PATTERN)
    @handle("STEAM ", STORE_SEARCH_PATTERN)
    async def parse_store_search(self, searched: re.Match[str]) -> Sequence[ContentItem]:
        if not self._search_command_enabled():
            return self.result([])
        query = (searched.group("query") or "").strip()
        if not query or ".com" in query.lower() or "s.team" in query.lower():
            return self.result([])
        client = await self._build_steam_client()
        appid = await client.search_store_appid(query, primary_region=self._primary_region())
        if not appid:
            raise ParseException(f"未在 Steam 商店找到「{query}」相关游戏")
        info = await client.fetch_store_app(
            appid,
            primary_region=self._primary_region(),
            compare_regions=self._compare_regions(),
            screenshot_limit=self._screenshot_limit(),
        )
        return await self._emit_store(info)

    async def _emit_store(self, info: SteamStoreInfo) -> Sequence[ContentItem]:
        # 组装价格展示主文案
        if info.is_free:
            price_main = "免费开玩"
            price_initial = ""
            discount_percent = 0
            price_sub = region_display_name(info.primary_region)
        elif info.primary_price is not None:
            p = info.primary_price
            price_main = p.final_formatted
            price_initial = p.initial_formatted if p.discount_percent > 0 else ""
            discount_percent = p.discount_percent
            price_sub = p.region_name
            if p.currency != "CNY" and p.cny_final is not None:
                price_sub = f"{p.region_name} · 约 {_format_cny(p.cny_final)}"
        elif info.coming_soon:
            price_main = "即将推出"
            price_initial = ""
            discount_percent = 0
            price_sub = info.release_date
        else:
            price_main = "暂未定价"
            price_initial = ""
            discount_percent = 0
            price_sub = region_display_name(info.primary_region)

        # 右上角醒目标签
        corner_badges: list[dict[str, str]] = []
        if info.app_type and info.app_type != "游戏":
            corner_badges.append({"text": info.app_type, "tone": "accent"})
        if info.required_age >= 18:
            corner_badges.append({"text": "18+", "tone": "danger"})
        if info.coming_soon:
            corner_badges.append({"text": "即将推出", "tone": "warn"})
        elif info.is_free:
            corner_badges.append({"text": "FREE", "tone": "free"})

        reviews_payload: list[dict[str, object]] = []
        for rev in (info.all_reviews, info.cn_reviews):
            if rev is None:
                continue
            reviews_payload.append(
                {
                    "scope": rev.scope,
                    "label": rev.label,
                    "percent": rev.percent,
                    "percent_text": f"{rev.percent}%" if rev.percent is not None else "—",
                    "total_text": f"{rev.total:,} 篇" if rev.total > 0 else "暂无",
                    "tone": rev.tone,
                }
            )

        compare_payload = [_serialize_region_price(p) for p in info.compare_prices] if len(info.compare_prices) >= 2 else []

        meta_items: list[dict[str, str]] = []
        if info.release_date:
            meta_items.append({"label": "发行日期", "value": info.release_date})
        if info.developers:
            meta_items.append({"label": "开发商", "value": " / ".join(info.developers)})
        if info.publishers and info.publishers != info.developers:
            meta_items.append({"label": "发行商", "value": " / ".join(info.publishers)})
        platform_parts = list(info.platforms)
        if info.controller_support:
            platform_parts.append(info.controller_support)
        if platform_parts:
            meta_items.append({"label": "支持平台", "value": " · ".join(platform_parts)})
        if info.dlc_count > 0:
            meta_items.append({"label": "扩展内容", "value": f"{info.dlc_count} 个 DLC"})

        custom_data: dict[str, object] = {
            "kind": "store",
            "appid": info.appid,
            "name": info.name,
            "english_name": info.english_name or "",
            "corner_badges": corner_badges,
            "metacritic_score": info.metacritic_score,
            "price_main": price_main,
            "price_initial": price_initial,
            "discount_percent": discount_percent,
            "price_sub": price_sub,
            "is_free": info.is_free,
            "fallback_notice": info.fallback_notice or "",
            "chinese_support": info.chinese_support,
            "chinese_tone": info.chinese_tone,
            "online_players_text": _format_count(info.online_players) if info.online_players is not None else "",
            "dlc_count": info.dlc_count,
            "compare_prices": compare_payload,
            "reviews": reviews_payload,
            "genres": list(info.genres),
            "description": info.short_description,
            "screenshot_urls": list(info.screenshots),
            "meta_items": meta_items,
            "footer_meta": f"AppID {info.appid} · store.steampowered.com",
        }

        # 同步填充标准 PreviewCard 字段，保证非默认皮肤也能优雅降级
        fallback_metrics: list[Metric] = [Metric("价格", price_main)]
        if info.all_reviews and info.all_reviews.percent is not None:
            fallback_metrics.append(Metric("好评率", f"{info.all_reviews.percent}%"))
        if info.online_players is not None:
            fallback_metrics.append(Metric("当前在线", _format_count(info.online_players)))
        fallback_blocks = tuple(ImageBlock(url=u) for u in info.screenshots)

        await self.send_info(
            title=info.name,
            card_type="common",
            cover_url=info.header_image,
            text=info.short_description,
            url=info.url,
            metrics=tuple(fallback_metrics),
            blocks=fallback_blocks,
            extra_info=f"Steam AppID: {info.appid}",
            custom_data=custom_data,
        )

        if render_preview_enabled():
            return self.result([])

        # 若全局关闭了预览卡片，降级发送简洁文字摘要
        lines = [f"Steam 商店 | {info.name}"]
        if info.english_name:
            lines[0] += f" ({info.english_name})"
        lines.append(f"价格：{price_main}" + (f" (-{discount_percent}% 原价 {price_initial})" if discount_percent else ""))
        if info.all_reviews and info.all_reviews.percent is not None:
            lines.append(f"评测：{info.all_reviews.label} ({info.all_reviews.percent}% / {info.all_reviews.total:,} 篇)")
        lines.append(f"语言：{info.chinese_support}")
        if info.short_description:
            lines.append(info.short_description)
        return self.result([self.create_text_content("\n".join(lines))])

    async def _emit_workshop(self, info: SteamWorkshopInfo) -> Sequence[ContentItem]:
        size_text = format_size_bytes(info.file_size_bytes) if info.file_size_bytes > 0 else "—"
        created_text = _format_timestamp(info.time_created)
        updated_text = _format_timestamp(info.time_updated)

        stats = [
            {"label": "订阅数", "value": _format_count(info.subscriptions)},
            {"label": "收藏数", "value": _format_count(info.favorited)},
            {"label": "浏览量", "value": _format_count(info.views)},
            {"label": "文件大小", "value": size_text},
        ]

        meta_items: list[dict[str, str]] = []
        if info.app_name:
            meta_items.append({"label": "所属游戏", "value": info.app_name})
        elif info.app_id:
            meta_items.append({"label": "所属 AppID", "value": info.app_id})
        if created_text != "—":
            meta_items.append({"label": "发布日期", "value": created_text})
        if updated_text != "—":
            meta_items.append({"label": "最近更新", "value": updated_text})

        custom_data: dict[str, object] = {
            "kind": "workshop",
            "item_id": info.item_id,
            "title": info.title,
            "app_id": info.app_id,
            "app_name": info.app_name or (f"App {info.app_id}" if info.app_id else "Steam 创意工坊"),
            "creator_name": info.creator_name or f"Steam 用户 {info.creator_id[-6:]}" if info.creator_id else "未知作者",
            "creator_id": info.creator_id,
            "creator_avatar_url": info.creator_avatar or "",
            "stats": stats,
            "tags": list(info.tags),
            "description": info.description,
            "meta_items": meta_items,
            "footer_meta": f"Workshop #{info.item_id} · steamcommunity.com",
        }

        author = (
            self.create_author(
                info.creator_name or info.creator_id,
                avatar_url=info.creator_avatar,
                uid=info.creator_id or None,
            )
            if (info.creator_name or info.creator_id)
            else None
        )

        await self.send_info(
            title=info.title,
            card_type="common",
            author=author,
            cover_url=info.preview_url,
            text=info.description,
            url=info.url,
            metrics=(
                Metric("订阅", _format_count(info.subscriptions)),
                Metric("收藏", _format_count(info.favorited)),
                Metric("大小", size_text),
            ),
            extra_info=f"{info.app_name or 'Steam 创意工坊'} · #{info.item_id}",
            custom_data=custom_data,
        )

        if render_preview_enabled():
            return self.result([])

        lines = [
            f"Steam 创意工坊 | {info.title}",
            f"所属游戏：{info.app_name or info.app_id} | 大小：{size_text}",
            f"订阅：{_format_count(info.subscriptions)} | 收藏：{_format_count(info.favorited)} | 更新：{updated_text}",
        ]
        if info.description:
            lines.append(info.description)
        return self.result([self.create_text_content("\n".join(lines))])

    async def _emit_profile(self, info: SteamProfileInfo) -> Sequence[ContentItem]:
        # 信用与封禁标签
        ban_parts: list[str] = []
        if info.vac_banned or info.vac_ban_count > 0:
            ban_parts.append(f"VAC 封禁×{max(1, info.vac_ban_count)}")
        if info.game_ban_count > 0:
            ban_parts.append(f"游戏封禁×{info.game_ban_count}")
        if info.community_banned:
            ban_parts.append("社区封禁")
        if info.trade_ban_state.lower() not in {"none", ""}:
            ban_parts.append(f"交易受限({info.trade_ban_state})")

        if ban_parts:
            trust_text = " · ".join(ban_parts)
            trust_tone = "danger"
        else:
            trust_text = "信用良好 · 无封禁记录"
            trust_tone = "good"

        # 统计网格（仅展示拿到的有效字段）
        stats: list[dict[str, str]] = []
        if info.owned_games_count is not None:
            stats.append({"label": "游戏库存", "value": f"{info.owned_games_count:,}"})
        if info.hours_2weeks is not None:
            stats.append({"label": "近两周时长", "value": _format_hours(info.hours_2weeks)})
        if info.total_playtime_hours is not None:
            stats.append({"label": "累计游戏时长", "value": _format_hours(info.total_playtime_hours)})
        if info.friends_count is not None:
            stats.append({"label": "好友数量", "value": f"{info.friends_count:,}"})

        recent_payload: list[dict[str, object]] = []
        for g in info.recent_games[:3]:
            time_parts: list[str] = []
            if g.playtime_2weeks_hours is not None and g.playtime_2weeks_hours > 0:
                time_parts.append(f"近两周 {_format_hours(g.playtime_2weeks_hours)}")
            if g.playtime_forever_hours is not None and g.playtime_forever_hours > 0:
                time_parts.append(f"总计 {_format_hours(g.playtime_forever_hours)}")
            recent_payload.append(
                {
                    "appid": g.appid,
                    "name": g.name,
                    "header_url": g.header_url or "",
                    "playtime_text": " · ".join(time_parts) if time_parts else "近期游玩",
                }
            )

        # 个人主页氛围背景图：优先取当前在玩游戏或首款常玩游戏头图，否则用头像
        backdrop_url = (
            f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{info.current_game_id}/header.jpg"
            if info.current_game_id
            else (info.recent_games[0].header_url if info.recent_games and info.recent_games[0].header_url else info.avatar_url)
        )

        custom_data: dict[str, object] = {
            "kind": "profile",
            "steam_id64": info.steam_id64,
            "persona_name": info.persona_name,
            "custom_url": info.custom_url or "",
            "avatar_url": info.avatar_url or "",
            "status_text": info.status_text,
            "status_tone": info.status_tone,
            "current_game": info.current_game or "",
            "privacy_state": info.privacy_state,
            "is_public": info.is_public,
            "steam_level": info.steam_level,
            "level_tone": info.level_tone,
            "trust_text": trust_text,
            "trust_tone": trust_tone,
            "member_since": info.member_since or "",
            "location": info.location or "",
            "summary": info.summary,
            "stats": stats,
            "recent_section_title": info.recent_section_title,
            "recent_games": recent_payload,
            "footer_meta": f"SteamID64 {info.steam_id64} · steamcommunity.com",
        }

        author = self.create_author(
            info.persona_name,
            avatar_url=info.avatar_url,
            description=info.status_text,
            uid=info.steam_id64,
        )

        fallback_metrics: list[Metric] = []
        if info.steam_level is not None:
            fallback_metrics.append(Metric("等级", f"Lv.{info.steam_level}"))
        if info.owned_games_count is not None:
            fallback_metrics.append(Metric("游戏", str(info.owned_games_count)))
        if info.friends_count is not None:
            fallback_metrics.append(Metric("好友", str(info.friends_count)))

        await self.send_info(
            title=info.persona_name,
            card_type="common",
            author=author,
            cover_url=backdrop_url,
            text=info.summary or info.status_text,
            url=info.url,
            metrics=tuple(fallback_metrics),
            extra_info=f"{info.privacy_state} · {trust_text}",
            custom_data=custom_data,
        )

        if render_preview_enabled():
            return self.result([])

        lines = [
            f"Steam 个人主页 | {info.persona_name} ({info.status_text})",
            f"SteamID64：{info.steam_id64} | {info.privacy_state} | {trust_text}",
        ]
        if info.summary:
            lines.append(info.summary)
        return self.result([self.create_text_content("\n".join(lines))])
