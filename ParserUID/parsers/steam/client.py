"""Steam 官方公开 API、多区比价汇率与个人主页数据抓取客户端。"""

from __future__ import annotations

import re
import html
import json
import time
import asyncio
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from collections.abc import Sequence

import httpx
from gsuid_core.logger import logger

from ...utils.exceptions import ParseException
from .models import (
    RegionPrice,
    ReviewSummary,
    SteamStoreInfo,
    SteamRecentGame,
    SteamProfileInfo,
    SteamWorkshopInfo,
)

STEAM_STORE_BASE = "https://store.steampowered.com"
STEAM_API_BASE = "https://api.steampowered.com"
STEAM_COMMUNITY_BASE = "https://steamcommunity.com"

STEAM_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

# 常用 Steam 商店区中文简称映射
REGION_NAMES: dict[str, str] = {
    "CN": "国区",
    "UA": "乌区",
    "JP": "日区",
    "US": "美区",
    "HK": "港区",
    "TW": "台区",
    "RU": "俄区",
    "KZ": "哈区",
    "TR": "土区",
    "AR": "阿区",
    "IN": "印区",
    "KR": "韩区",
    "GB": "英区",
    "DE": "德区",
    "FR": "法区",
    "EU": "欧区",
    "AU": "澳区",
    "CA": "加区",
    "SG": "新坡",
    "MY": "马区",
    "TH": "泰区",
    "VN": "越区",
    "ID": "印尼",
    "PH": "菲区",
    "BR": "巴区",
    "PL": "波区",
}

# 汇率接口异常时的兜底静态汇率（1 CNY 可兑换的外币数）
FALLBACK_RATES_FROM_CNY: dict[str, float] = {
    "CNY": 1.0,
    "USD": 0.138,
    "UAH": 5.75,
    "JPY": 21.2,
    "HKD": 1.07,
    "TWD": 4.48,
    "EUR": 0.131,
    "GBP": 0.109,
    "KRW": 193.0,
    "RUB": 13.5,
    "KZT": 71.0,
    "INR": 11.7,
    "CAD": 0.193,
    "AUD": 0.214,
    "SGD": 0.186,
    "MYR": 0.615,
    "THB": 4.75,
    "VND": 3500.0,
    "IDR": 2200.0,
    "PHP": 8.05,
    "BRL": 0.80,
    "PLN": 0.56,
    "TRY": 4.85,
    "ARS": 140.0,
}

# Steam 评价等级英文描述 -> (中文文案, 配色语义)
REVIEW_DESC_MAP: dict[str, tuple[str, str]] = {
    "Overwhelmingly Positive": ("好评如潮", "overwhelming"),
    "Very Positive": ("特别好评", "positive"),
    "Positive": ("好评", "positive"),
    "Mostly Positive": ("多半好评", "mostly_positive"),
    "Mixed": ("褒贬不一", "mixed"),
    "Mostly Negative": ("多半差评", "negative"),
    "Negative": ("差评", "negative"),
    "Very Negative": ("特别差评", "negative"),
    "Overwhelmingly Negative": ("差评如潮", "negative"),
    "No user reviews": ("暂无评测", "neutral"),
}

APP_TYPE_LABELS: dict[str, str] = {
    "game": "游戏",
    "dlc": "DLC",
    "demo": "试玩版",
    "mod": "模组",
    "music": "原声带",
    "video": "视频",
    "series": "剧集",
    "software": "软件",
    "hardware": "硬件",
    "advertising": "宣传",
}

PERSONA_STATE_MAP: dict[int, tuple[str, str, str]] = {
    0: ("offline", "离线", "offline"),
    1: ("online", "在线", "online"),
    2: ("busy", "忙碌", "busy"),
    3: ("away", "离开", "away"),
    4: ("snooze", "打盹", "away"),
    5: ("online", "想交易", "online"),
    6: ("online", "想玩游戏", "online"),
}

_FX_CACHE_TTL_SECONDS = 12 * 60 * 60
_FX_RATES_CACHE: tuple[float, dict[str, float]] | None = None
_FX_LOCK = asyncio.Lock()

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_BBCODE_RE = re.compile(r"\[/?(?:b|i|u|s|h1|h2|h3|quote|code|list|\*|table|tr|th|td|spoiler|noparse|strike)(?:=[^\]]*)?\]", re.I)
_BBCODE_URL_RE = re.compile(r"\[url(?:=[^\]]*)?\](.*?)\[/url\]", re.I | re.S)
_BBCODE_IMG_RE = re.compile(r"\[img\].*?\[/img\]", re.I | re.S)
_MULTI_BLANK_RE = re.compile(r"\n{3,}")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_HAN_RE = re.compile(r"[\u4e00-\u9fff]")
_SAFE_CURRENCY_CHARS = frozenset("¥￥$€£0123456789., -+ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz")
_CATEGORY_NOISE_KEYWORDS: tuple[str, ...] = (
    "无障碍",
    "色盲",
    "可选颜色",
    "可调整",
    "自定义音量",
    "立体声",
    "环绕声",
    "视角舒适",
    "无需应对快速反应",
    "无需定时",
    "无需按住",
    "无需同时",
    "随时保存",
    "游戏内旁白",
    "聊天语音",
    "聊天文本",
    "仅限鼠标",
    "仅限键盘",
    "仅限触控",
    "字幕选项",
    "Steam 成就",
    "Steam 云",
    "Steam 集换式卡牌",
    "Steam 时间轴",
    "家庭共享",
    "统计数据",
    "远程同乐",
    "在手机上远程畅玩",
    "在平板电脑上远程畅玩",
    "在电视上远程畅玩",
)


def _format_safe_native_price(formatted: str, amount: float, currency: str) -> str:
    """将 MiSans 等中文字体可能缺字的生僻货币符号统一替换为标准货币代码，避免方块缺字。"""
    text = formatted.strip()
    if text and all(ch in _SAFE_CURRENCY_CHARS for ch in text):
        return text
    if abs(amount - round(amount)) < 0.005:
        return f"{int(round(amount)):,} {currency}"
    return f"{amount:,.2f} {currency}"


def _format_member_since(raw: str | None) -> str | None:
    """将 Steam XML 英文注册日期（如 July 22, 2021）统一格式化为 YYYY-MM-DD。"""
    if not raw:
        return None
    text = raw.strip()
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return text


def region_display_name(code: str) -> str:
    """将两位区域代码转为简短中文区名。"""
    normalized = code.strip().upper()
    return REGION_NAMES.get(normalized, normalized)


def clean_steam_text(raw: str, *, max_length: int = 240) -> str:
    """清理 Steam 简介中的 HTML 标签与 BBCode，保留可读段落。"""
    if not raw:
        return ""
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</p\s*>", "\n", text, flags=re.I)
    text = _BBCODE_IMG_RE.sub("", text)
    text = _BBCODE_URL_RE.sub(r"\1", text)
    text = _BBCODE_RE.sub("", text)
    text = _HTML_TAG_RE.sub("", text)
    text = html.unescape(text)
    lines = [_MULTI_SPACE_RE.sub(" ", line).strip() for line in text.split("\n")]
    cleaned = "\n".join(line for line in lines if line)
    cleaned = _MULTI_BLANK_RE.sub("\n\n", cleaned).strip()
    if max_length > 0 and len(cleaned) > max_length:
        return cleaned[: max_length - 1].rstrip() + "…"
    return cleaned


def parse_chinese_support(supported_languages: str) -> tuple[str, str]:
    """解析 Steam supported_languages HTML，识别简/繁中与音频支持级别。"""
    if not supported_languages:
        return "未知语言", "neutral"
    raw = supported_languages.replace("\u3000", " ")
    has_sc = "简体中文" in raw or "Simplified Chinese" in raw
    has_tc = "繁体中文" in raw or "Traditional Chinese" in raw
    has_sc_audio = bool(
        re.search(r"(?:简体中文|Simplified Chinese)\s*<strong>\s*\*\s*</strong>", raw, re.I)
    )
    has_tc_audio = bool(
        re.search(r"(?:繁体中文|Traditional Chinese)\s*<strong>\s*\*\s*</strong>", raw, re.I)
    )
    if has_sc and has_sc_audio:
        return "简中配音/字幕", "full"
    if has_sc:
        return "支持简体中文", "supported"
    if has_tc and has_tc_audio:
        return "繁中配音/字幕", "supported"
    if has_tc:
        return "仅支持繁中", "partial"
    return "暂不支持中文", "none"


def steam_level_tone(level: int | None) -> str:
    """按 Steam 官方等级分段返回配色档位。"""
    if level is None or level < 10:
        return "lv-gray"
    if level < 20:
        return "lv-red"
    if level < 30:
        return "lv-orange"
    if level < 40:
        return "lv-yellow"
    if level < 50:
        return "lv-green"
    if level < 60:
        return "lv-blue"
    if level < 70:
        return "lv-purple"
    return "lv-pink"


def _as_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        stripped = value.strip()
        if stripped and (stripped.isdigit() or (stripped.startswith("-") and stripped[1:].isdigit())):
            return int(stripped)
    return default


def _as_float(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip().replace(",", ""))
        except ValueError:
            return None
    return None


def _review_label_and_tone(summary: dict[str, object], percent: int | None) -> tuple[str, str]:
    desc = str(summary.get("review_score_desc") or "").strip()
    if desc in REVIEW_DESC_MAP:
        return REVIEW_DESC_MAP[desc]
    if desc and _HAN_RE.search(desc):
        tone = "positive" if (percent or 0) >= 70 else ("mixed" if (percent or 0) >= 40 else "negative")
        return desc, tone
    if percent is None:
        return "暂无评测", "neutral"
    if percent >= 95:
        return "好评如潮", "overwhelming"
    if percent >= 80:
        return "特别好评", "positive"
    if percent >= 70:
        return "多半好评", "mostly_positive"
    if percent >= 40:
        return "褒贬不一", "mixed"
    return "多半差评", "negative"


async def fetch_cny_exchange_rates(client: httpx.AsyncClient) -> dict[str, float]:
    """拉取以 CNY 为基准的公开实时汇率并缓存 12 小时，异常时降级至静态汇率。"""
    global _FX_RATES_CACHE
    now = time.monotonic()
    cached = _FX_RATES_CACHE
    if cached is not None and now - cached[0] < _FX_CACHE_TTL_SECONDS:
        return cached[1]

    async with _FX_LOCK:
        cached = _FX_RATES_CACHE
        if cached is not None and time.monotonic() - cached[0] < _FX_CACHE_TTL_SECONDS:
            return cached[1]

        rates: dict[str, float] = dict(FALLBACK_RATES_FROM_CNY)
        updated = False
        try:
            resp = await client.get("https://open.er-api.com/v6/latest/CNY", timeout=8.0)
            if resp.status_code == 200:
                payload = resp.json()
                raw_rates = payload.get("rates") if isinstance(payload, dict) else None
                if isinstance(raw_rates, dict) and raw_rates:
                    for currency, rate in raw_rates.items():
                        val = _as_float(rate)
                        if val is not None and val > 0:
                            rates[str(currency).upper()] = val
                    updated = True
        except Exception as exc:
            logger.debug(f"[Parser·Steam] open.er-api 汇率获取失败，尝试备用源 | error={type(exc).__name__}")

        if not updated:
            try:
                resp = await client.get(
                    "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1/currencies/cny.json",
                    timeout=8.0,
                )
                if resp.status_code == 200:
                    payload = resp.json()
                    raw_rates = payload.get("cny") if isinstance(payload, dict) else None
                    if isinstance(raw_rates, dict) and raw_rates:
                        for currency, rate in raw_rates.items():
                            val = _as_float(rate)
                            if val is not None and val > 0:
                                rates[str(currency).upper()] = val
                        updated = True
            except Exception as exc:
                logger.debug(f"[Parser·Steam] 备用汇率源获取失败，使用兜底汇率 | error={type(exc).__name__}")

        # 若在线拉取全部失败，缩短重试缓存时间（15 分钟）
        cache_ts = time.monotonic() if updated else (time.monotonic() - _FX_CACHE_TTL_SECONDS + 900)
        _FX_RATES_CACHE = (cache_ts, rates)
        return rates


def convert_to_cny(amount: float, currency: str, rates_from_cny: dict[str, float]) -> float | None:
    """将外币金额换算为人民币，保留两位小数。"""
    cur = currency.strip().upper()
    if cur == "CNY":
        return round(amount, 2)
    rate = rates_from_cny.get(cur)
    if rate is None or rate <= 0:
        return None
    return round(amount / rate, 2)


def _build_region_price(
    region_code: str,
    overview: dict[str, object],
    rates: dict[str, float],
    *,
    is_primary: bool = False,
) -> RegionPrice | None:
    currency = str(overview.get("currency") or "").strip().upper()
    if not currency:
        return None
    initial_minor = _as_int(overview.get("initial"))
    final_minor = _as_int(overview.get("final"))
    discount = _as_int(overview.get("discount_percent"))
    initial_amount = initial_minor / 100.0
    final_amount = final_minor / 100.0
    initial_fmt = str(overview.get("initial_formatted") or "").strip()
    final_fmt = str(overview.get("final_formatted") or "").strip()
    final_fmt = _format_safe_native_price(final_fmt, final_amount, currency)
    if discount > 0 and initial_amount > 0:
        initial_fmt = _format_safe_native_price(initial_fmt, initial_amount, currency)
    else:
        initial_fmt = ""
    return RegionPrice(
        region_code=region_code.upper(),
        region_name=region_display_name(region_code),
        currency=currency,
        initial_amount=initial_amount,
        final_amount=final_amount,
        discount_percent=discount,
        initial_formatted=initial_fmt,
        final_formatted=final_fmt,
        cny_final=convert_to_cny(final_amount, currency, rates),
        cny_initial=convert_to_cny(initial_amount, currency, rates) if initial_amount > 0 else None,
        is_primary=is_primary,
    )


class SteamClient:
    """封装 Steam 商店、评测、在线人数、创意工坊与个人主页的并发抓取逻辑。"""

    def __init__(self, client: httpx.AsyncClient, *, api_key: str = "") -> None:
        self._client = client
        self._api_key = api_key.strip()

    async def search_store_appid(self, query: str, *, primary_region: str = "CN") -> str | None:
        """按游戏名称搜索 Steam 商店并返回最匹配条目的 AppID；纯数字直接作为 AppID 返回。"""
        term = query.strip()
        if not term:
            return None
        if term.isascii() and term.isdigit():
            return term

        primary_cc = (primary_region or "CN").strip().lower()
        search_attempts = [(primary_cc, "schinese")]
        if primary_cc != "us":
            search_attempts.append(("us", "english"))

        def _norm(s: str) -> str:
            return re.sub(r"[\s:：·\-—_'\"™®©()（）\[\]【】!！?？.,，。]+", "", s).lower()

        norm_term = _norm(term)
        skip_suffixes = ("soundtrack", "original soundtrack", "ost", "artbook", "原声带", "原声集", "demo")

        for cc, lang in search_attempts:
            try:
                resp = await self._client.get(
                    f"{STEAM_STORE_BASE}/api/storesearch/",
                    params={"term": term, "l": lang, "cc": cc},
                    headers=STEAM_HEADERS,
                    timeout=10.0,
                )
                resp.raise_for_status()
                payload = resp.json()
                items = payload.get("items") if isinstance(payload, dict) else None
                if not isinstance(items, list) or not items:
                    continue
                valid_items = [
                    it for it in items if isinstance(it, dict) and str(it.get("id") or "").isdigit()
                ]
                if not valid_items:
                    continue
                # 1. 优先精确规范化标题命中
                for it in valid_items:
                    if _norm(str(it.get("name") or "")) == norm_term:
                        return str(it["id"])
                # 2. 跳过明显原声带/试玩版（除非用户明确搜 soundtrack/ost/demo）
                user_wants_extra = any(k in term.lower() for k in ("ost", "soundtrack", "原声", "demo", "试玩"))
                if not user_wants_extra:
                    for it in valid_items:
                        low_name = str(it.get("name") or "").lower()
                        if not any(s in low_name for s in skip_suffixes):
                            return str(it["id"])
                # 3. 兜底取官方相关性首条
                return str(valid_items[0]["id"])
            except Exception as exc:
                logger.debug(f"[Parser·Steam] 商店搜索失败 | term={term} | cc={cc} | err={type(exc).__name__}")
                continue
        return None

    async def _fetch_appdetails_raw(
        self,
        appid: str,
        *,
        cc: str = "cn",
        lang: str = "schinese",
        filters: str | None = None,
    ) -> dict[str, object] | None:
        params: dict[str, str] = {"appids": appid, "cc": cc.lower()}
        if lang:
            params["l"] = lang
        if filters:
            params["filters"] = filters
        resp = await self._client.get(
            f"{STEAM_STORE_BASE}/api/appdetails",
            params=params,
            headers=STEAM_HEADERS,
            timeout=12.0,
        )
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, dict):
            return None
        entry = payload.get(str(appid))
        if not isinstance(entry, dict) or not entry.get("success"):
            return None
        data = entry.get("data")
        return data if isinstance(data, dict) else None

    async def _fetch_review_summary(self, appid: str, *, scope: str, language: str) -> ReviewSummary | None:
        """通过 Steam 新版免 Key 接口 IUserReviewsService/GetAppReviews 获取评价摘要。"""
        if not appid.isdigit():
            return None
        languages = [] if language == "all" else [language]
        params = {
            "input_json": json.dumps(
                {
                    "appid": int(appid),
                    "languages": languages,
                    "review_type": 0,
                    "num_per_page": 1,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
        }
        try:
            resp = await self._client.get(
                f"{STEAM_API_BASE}/IUserReviewsService/GetAppReviews/v1/",
                params=params,
                headers=STEAM_HEADERS,
                timeout=10.0,
            )
            resp.raise_for_status()
            body = resp.json()
            root = body.get("response") if isinstance(body, dict) else None
            summary = root.get("query_summary") if isinstance(root, dict) else None
            if not isinstance(summary, dict):
                return None
            total = _as_int(summary.get("total_reviews"))
            positive = _as_int(summary.get("total_positive"))
            if total <= 0:
                return ReviewSummary(scope=scope, label="暂无评测", percent=None, total=0, tone="neutral")
            percent = round(positive * 100 / total)
            label, tone = _review_label_and_tone(summary, percent)
            return ReviewSummary(scope=scope, label=label, percent=percent, total=total, tone=tone)
        except Exception as exc:
            logger.debug(f"[Parser·Steam] 评测摘要获取失败 | appid={appid} | lang={language} | err={type(exc).__name__}")
            return None

    async def _fetch_online_players(self, appid: str) -> int | None:
        try:
            resp = await self._client.get(
                f"{STEAM_API_BASE}/ISteamUserStats/GetNumberOfCurrentPlayers/v1/",
                params={"appid": appid},
                headers=STEAM_HEADERS,
                timeout=8.0,
            )
            resp.raise_for_status()
            body = resp.json()
            inner = body.get("response") if isinstance(body, dict) else None
            if isinstance(inner, dict) and inner.get("result") == 1:
                return _as_int(inner.get("player_count"))
        except Exception as exc:
            logger.debug(f"[Parser·Steam] 在线人数获取失败 | appid={appid} | err={type(exc).__name__}")
        return None

    async def _fetch_region_price_overview(self, appid: str, cc: str) -> dict[str, object] | None:
        try:
            data = await self._fetch_appdetails_raw(appid, cc=cc, lang="", filters="price_overview")
            if isinstance(data, dict):
                overview = data.get("price_overview")
                if isinstance(overview, dict):
                    return overview
        except Exception as exc:
            logger.debug(f"[Parser·Steam] 对比区价格获取失败 | appid={appid} | cc={cc} | err={type(exc).__name__}")
        return None

    async def _fetch_english_name(self, appid: str, cc: str) -> str | None:
        try:
            data = await self._fetch_appdetails_raw(appid, cc=cc, lang="english", filters="basic")
            if isinstance(data, dict):
                name = str(data.get("name") or "").strip()
                return name or None
        except Exception:
            return None
        return None

    async def fetch_store_app(
        self,
        appid: str,
        *,
        primary_region: str = "CN",
        compare_regions: Sequence[str] = ("UA", "JP"),
        screenshot_limit: int = 4,
    ) -> SteamStoreInfo:
        """并发拉取 Steam 商店页完整信息、多区实时比价、好评率与在线人数。"""
        primary_cc = (primary_region or "CN").strip().upper()
        fallback_notice: str | None = None

        # 并发先拉主区详情、全部评测、简体中文评测、当前在线人数与汇率
        primary_task = self._fetch_appdetails_raw(appid, cc=primary_cc, lang="schinese")
        all_rev_task = self._fetch_review_summary(appid, scope="全部评测", language="all")
        cn_rev_task = self._fetch_review_summary(appid, scope="简体中文", language="schinese")
        online_task = self._fetch_online_players(appid)
        fx_task = fetch_cny_exchange_rates(self._client)

        compare_codes: list[str] = []
        for raw_cc in compare_regions:
            cc = raw_cc.strip().upper()
            if len(cc) == 2 and cc.isalpha() and cc != primary_cc and cc not in compare_codes:
                compare_codes.append(cc)
        compare_tasks = [self._fetch_region_price_overview(appid, cc) for cc in compare_codes]

        results = await asyncio.gather(
            primary_task,
            all_rev_task,
            cn_rev_task,
            online_task,
            fx_task,
            *compare_tasks,
            return_exceptions=True,
        )

        detail = results[0] if isinstance(results[0], dict) else None
        all_reviews = results[1] if isinstance(results[1], ReviewSummary) else None
        cn_reviews = results[2] if isinstance(results[2], ReviewSummary) else None
        online_players = results[3] if isinstance(results[3], int) else None
        rates = results[4] if isinstance(results[4], dict) else dict(FALLBACK_RATES_FROM_CNY)
        compare_overviews = results[5:]

        # 锁区兜底：若国区/主区不可用，自动尝试美区或港区获取完整数据
        effective_cc = primary_cc
        if detail is None:
            for fallback_cc in ("US", "HK", "JP"):
                if fallback_cc == primary_cc:
                    continue
                try:
                    detail = await self._fetch_appdetails_raw(appid, cc=fallback_cc, lang="schinese")
                except Exception:
                    detail = None
                if detail is not None:
                    effective_cc = fallback_cc
                    fallback_notice = f"{region_display_name(primary_cc)}不可用，已切换{region_display_name(fallback_cc)}展示"
                    break

        if detail is None:
            raise ParseException(f"未找到 Steam 商店应用（AppID: {appid}），可能已下架或暂不可访问")

        name = str(detail.get("name") or f"App {appid}").strip()
        english_name: str | None = None
        if _HAN_RE.search(name):
            en_candidate = await self._fetch_english_name(appid, effective_cc)
            if en_candidate and en_candidate.lower() != name.lower():
                english_name = en_candidate

        raw_type = str(detail.get("type") or "game").strip().lower()
        app_type = APP_TYPE_LABELS.get(raw_type, raw_type.upper())
        is_free = bool(detail.get("is_free"))
        required_age = _as_int(detail.get("required_age"))

        release_obj = detail.get("release_date") if isinstance(detail.get("release_date"), dict) else {}
        coming_soon = bool(release_obj.get("coming_soon"))
        release_date = str(release_obj.get("date") or ("即将推出" if coming_soon else "未知")).strip()

        short_desc = clean_steam_text(str(detail.get("short_description") or ""), max_length=220)
        header_image = str(detail.get("header_image") or detail.get("capsule_image") or "").strip() or None

        # 提取精选实机截图（使用 600x338 缩略图，渲染清晰且下载极快）
        screenshots: list[str] = []
        max_shots = max(0, min(4, int(screenshot_limit)))
        raw_shots = detail.get("screenshots")
        if isinstance(raw_shots, list) and max_shots > 0:
            for item in raw_shots:
                if not isinstance(item, dict):
                    continue
                shot_url = str(item.get("path_thumbnail") or item.get("path_full") or "").strip()
                if shot_url and shot_url not in screenshots:
                    screenshots.append(shot_url)
                if len(screenshots) >= max_shots:
                    break

        developers = tuple(
            str(item).strip()
            for item in (detail.get("developers") if isinstance(detail.get("developers"), list) else [])
            if str(item).strip()
        )[:3]
        publishers = tuple(
            str(item).strip()
            for item in (detail.get("publishers") if isinstance(detail.get("publishers"), list) else [])
            if str(item).strip()
        )[:3]

        genres: list[str] = []
        for source_key in ("genres", "categories"):
            items = detail.get(source_key)
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                desc = str(item.get("description") or "").strip()
                if not desc or desc in genres:
                    continue
                if source_key == "categories" and any(noise in desc for noise in _CATEGORY_NOISE_KEYWORDS):
                    continue
                genres.append(desc)
                if len(genres) >= 6:
                    break
            if len(genres) >= 6:
                break

        platforms_obj = detail.get("platforms") if isinstance(detail.get("platforms"), dict) else {}
        platforms: list[str] = []
        if platforms_obj.get("windows"):
            platforms.append("Win")
        if platforms_obj.get("mac"):
            platforms.append("Mac")
        if platforms_obj.get("linux"):
            platforms.append("Linux")

        raw_ctrl = str(detail.get("controller_support") or "").strip().lower()
        controller_support = "完全手柄" if raw_ctrl == "full" else ("部分手柄" if raw_ctrl == "partial" else None)

        chinese_support, chinese_tone = parse_chinese_support(str(detail.get("supported_languages") or ""))
        dlc_list = detail.get("dlc")
        dlc_count = len(dlc_list) if isinstance(dlc_list, list) else 0

        mc_obj = detail.get("metacritic") if isinstance(detail.get("metacritic"), dict) else {}
        mc_score = _as_int(mc_obj.get("score"))
        metacritic_score = mc_score if mc_score > 0 else None

        # 组装主区价格与多区实时比价
        primary_overview = detail.get("price_overview") if isinstance(detail.get("price_overview"), dict) else None
        primary_price = (
            _build_region_price(effective_cc, primary_overview, rates, is_primary=True)
            if primary_overview and not is_free
            else None
        )

        all_region_prices: list[RegionPrice] = []
        if primary_price is not None:
            all_region_prices.append(primary_price)
        if not is_free:
            for cc, overview in zip(compare_codes, compare_overviews):
                if cc == effective_cc or not isinstance(overview, dict):
                    continue
                rp = _build_region_price(cc, overview, rates, is_primary=False)
                if rp is not None:
                    all_region_prices.append(rp)

        # 计算各对比区相对主区的人民币差价与最低区标记
        finalized_prices: list[RegionPrice] = []
        cny_values = [p.cny_final for p in all_region_prices if p.cny_final is not None and p.cny_final > 0]
        min_cny = min(cny_values) if len(cny_values) >= 2 else None
        base_cny = primary_price.cny_final if primary_price is not None else None

        for p in all_region_prices:
            diff_cny: float | None = None
            diff_pct: int | None = None
            if not p.is_primary and base_cny is not None and base_cny > 0 and p.cny_final is not None:
                diff_cny = round(p.cny_final - base_cny, 2)
                diff_pct = round((p.cny_final - base_cny) * 100 / base_cny)
            is_lowest = bool(min_cny is not None and p.cny_final is not None and abs(p.cny_final - min_cny) < 0.01)
            finalized_prices.append(
                RegionPrice(
                    region_code=p.region_code,
                    region_name=p.region_name,
                    currency=p.currency,
                    initial_amount=p.initial_amount,
                    final_amount=p.final_amount,
                    discount_percent=p.discount_percent,
                    initial_formatted=p.initial_formatted,
                    final_formatted=p.final_formatted,
                    cny_final=p.cny_final,
                    cny_initial=p.cny_initial,
                    diff_cny=diff_cny,
                    diff_percent=diff_pct,
                    is_primary=p.is_primary,
                    is_lowest=is_lowest,
                )
            )

        return SteamStoreInfo(
            appid=appid,
            url=f"{STEAM_STORE_BASE}/app/{appid}/",
            name=name,
            english_name=english_name,
            app_type=app_type,
            is_free=is_free,
            required_age=required_age,
            coming_soon=coming_soon,
            release_date=release_date,
            short_description=short_desc,
            header_image=header_image,
            screenshots=tuple(screenshots),
            developers=developers,
            publishers=publishers,
            genres=tuple(genres),
            platforms=tuple(platforms),
            controller_support=controller_support,
            chinese_support=chinese_support,
            chinese_tone=chinese_tone,
            dlc_count=dlc_count,
            metacritic_score=metacritic_score,
            online_players=online_players,
            primary_region=effective_cc,
            fallback_notice=fallback_notice,
            primary_price=primary_price,
            compare_prices=tuple(finalized_prices),
            all_reviews=all_reviews,
            cn_reviews=cn_reviews,
        )

    async def fetch_workshop_item(self, item_id: str) -> SteamWorkshopInfo:
        """抓取 Steam 创意工坊条目，并并发补全所属游戏与作者信息。"""
        resp = await self._client.post(
            f"{STEAM_API_BASE}/ISteamRemoteStorage/GetPublishedFileDetails/v1/",
            data={"itemcount": "1", "publishedfileids[0]": item_id},
            headers=STEAM_HEADERS,
            timeout=12.0,
        )
        resp.raise_for_status()
        payload = resp.json()
        details_list = (
            payload.get("response", {}).get("publishedfiledetails")
            if isinstance(payload, dict) and isinstance(payload.get("response"), dict)
            else None
        )
        if not isinstance(details_list, list) or not details_list or not isinstance(details_list[0], dict):
            raise ParseException(f"未找到创意工坊条目（ID: {item_id}）")

        item = details_list[0]
        if _as_int(item.get("result")) != 1:
            raise ParseException(f"该创意工坊条目不存在或已被设为私密（ID: {item_id}）")

        app_id = str(item.get("consumer_app_id") or item.get("creator_app_id") or "").strip()
        creator_id = str(item.get("creator") or "").strip()

        async def _load_app_name() -> str | None:
            if not app_id or not app_id.isdigit():
                return None
            try:
                data = await self._fetch_appdetails_raw(app_id, cc="cn", lang="schinese", filters="basic")
                if isinstance(data, dict):
                    return str(data.get("name") or "").strip() or None
            except Exception:
                return None
            return None

        async def _load_creator() -> tuple[str | None, str | None]:
            if not creator_id or not creator_id.isdigit():
                return None, None
            if self._api_key:
                try:
                    summary = await self._fetch_player_summary_api(creator_id)
                    if summary is not None:
                        return (
                            str(summary.get("personaname") or "").strip() or None,
                            str(summary.get("avatarfull") or summary.get("avatarmedium") or "").strip() or None,
                        )
                except Exception:
                    pass
            try:
                xml_data = await self._fetch_profile_xml(creator_id, is_vanity=False)
                if xml_data is not None:
                    return xml_data.get("persona_name"), xml_data.get("avatar_url")
            except Exception:
                pass
            return None, None

        app_name, creator_pair = await asyncio.gather(_load_app_name(), _load_creator())
        creator_name, creator_avatar = creator_pair

        raw_tags = item.get("tags")
        tags: list[str] = []
        if isinstance(raw_tags, list):
            for tag_obj in raw_tags:
                if isinstance(tag_obj, dict):
                    tag_text = str(tag_obj.get("tag") or "").strip()
                    if tag_text and tag_text not in tags:
                        tags.append(tag_text)
                if len(tags) >= 8:
                    break

        return SteamWorkshopInfo(
            item_id=item_id,
            url=f"{STEAM_COMMUNITY_BASE}/sharedfiles/filedetails/?id={item_id}",
            title=str(item.get("title") or f"创意工坊作品 #{item_id}").strip(),
            description=clean_steam_text(str(item.get("description") or ""), max_length=280),
            preview_url=str(item.get("preview_url") or "").strip() or None,
            app_id=app_id,
            app_name=app_name,
            creator_id=creator_id,
            creator_name=creator_name,
            creator_avatar=creator_avatar,
            file_size_bytes=_as_int(item.get("file_size")),
            subscriptions=_as_int(item.get("subscriptions") or item.get("lifetime_subscriptions")),
            favorited=_as_int(item.get("favorited") or item.get("lifetime_favorited")),
            views=_as_int(item.get("views")),
            time_created=_as_int(item.get("time_created")) or None,
            time_updated=_as_int(item.get("time_updated")) or None,
            tags=tuple(tags),
        )

    async def _fetch_profile_xml(self, target: str, *, is_vanity: bool) -> dict[str, object] | None:
        path = f"/id/{target}/" if is_vanity else f"/profiles/{target}/"
        resp = await self._client.get(
            f"{STEAM_COMMUNITY_BASE}{path}",
            params={"xml": "1"},
            headers=STEAM_HEADERS,
            timeout=12.0,
        )
        resp.raise_for_status()
        text = resp.text.strip()
        if not text.startswith("<?xml") and "<profile>" not in text:
            return None
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            return None
        if root.find("error") is not None:
            return None

        def _text(tag: str) -> str:
            node = root.find(tag)
            return (node.text or "").strip() if node is not None and node.text else ""

        steam_id64 = _text("steamID64")
        if not steam_id64:
            return None

        most_played: list[SteamRecentGame] = []
        mp_node = root.find("mostPlayedGames")
        if mp_node is not None:
            for g in mp_node.findall("mostPlayedGame")[:5]:
                g_name = (g.findtext("gameName") or "").strip()
                g_link = (g.findtext("gameLink") or "").strip()
                m = re.search(r"/app/(\d+)", g_link)
                g_appid = m.group(1) if m else ""
                g_logo = (g.findtext("gameLogo") or "").strip() or None
                if not g_logo and g_appid:
                    g_logo = f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{g_appid}/header.jpg"
                if g_name:
                    most_played.append(
                        SteamRecentGame(
                            appid=g_appid,
                            name=g_name,
                            header_url=g_logo,
                            playtime_2weeks_hours=_as_float(g.findtext("hoursPlayed")),
                            playtime_forever_hours=_as_float(g.findtext("hoursOnRecord")),
                        )
                    )

        return {
            "steam_id64": steam_id64,
            "persona_name": _text("steamID") or steam_id64,
            "custom_url": _text("customURL") or (target if is_vanity else None),
            "online_state": _text("onlineState").lower() or "offline",
            "state_message": clean_steam_text(_text("stateMessage"), max_length=60),
            "privacy_state": _text("privacyState").lower() or "private",
            "avatar_url": _text("avatarFull") or _text("avatarMedium") or None,
            "vac_banned": _text("vacBanned") == "1",
            "trade_ban_state": _text("tradeBanState") or "None",
            "member_since": _text("memberSince") or None,
            "hours_2weeks": _as_float(_text("hoursPlayed2Wk")),
            "location": _text("location") or None,
            "summary": clean_steam_text(_text("summary"), max_length=180),
            "most_played": tuple(most_played),
        }

    async def _resolve_vanity_api(self, vanity: str) -> str | None:
        if not self._api_key:
            return None
        resp = await self._client.get(
            f"{STEAM_API_BASE}/ISteamUser/ResolveVanityURL/v1/",
            params={"key": self._api_key, "vanityurl": vanity},
            timeout=10.0,
        )
        resp.raise_for_status()
        inner = resp.json().get("response", {})
        if isinstance(inner, dict) and inner.get("success") == 1:
            return str(inner.get("steamid") or "").strip() or None
        return None

    async def _fetch_player_summary_api(self, steam_id64: str) -> dict[str, object] | None:
        if not self._api_key:
            return None
        resp = await self._client.get(
            f"{STEAM_API_BASE}/ISteamUser/GetPlayerSummaries/v2/",
            params={"key": self._api_key, "steamids": steam_id64},
            timeout=10.0,
        )
        resp.raise_for_status()
        players = resp.json().get("response", {}).get("players", [])
        if isinstance(players, list) and players and isinstance(players[0], dict):
            return players[0]
        return None

    async def _fetch_steam_level_api(self, steam_id64: str) -> int | None:
        if not self._api_key:
            return None
        resp = await self._client.get(
            f"{STEAM_API_BASE}/IPlayerService/GetSteamLevel/v1/",
            params={"key": self._api_key, "steamid": steam_id64},
            timeout=10.0,
        )
        resp.raise_for_status()
        inner = resp.json().get("response", {})
        if isinstance(inner, dict) and "player_level" in inner:
            return _as_int(inner.get("player_level"))
        return None

    async def _fetch_player_bans_api(self, steam_id64: str) -> dict[str, object] | None:
        if not self._api_key:
            return None
        resp = await self._client.get(
            f"{STEAM_API_BASE}/ISteamUser/GetPlayerBans/v1/",
            params={"key": self._api_key, "steamids": steam_id64},
            timeout=10.0,
        )
        resp.raise_for_status()
        players = resp.json().get("players", [])
        if isinstance(players, list) and players and isinstance(players[0], dict):
            return players[0]
        return None

    async def _fetch_owned_games_api(self, steam_id64: str) -> tuple[int, float, tuple[SteamRecentGame, ...]] | None:
        if not self._api_key:
            return None
        resp = await self._client.get(
            f"{STEAM_API_BASE}/IPlayerService/GetOwnedGames/v1/",
            params={
                "key": self._api_key,
                "steamid": steam_id64,
                "include_appinfo": "1",
                "include_played_free_games": "1",
            },
            timeout=12.0,
        )
        resp.raise_for_status()
        inner = resp.json().get("response", {})
        if not isinstance(inner, dict) or "game_count" not in inner:
            return None
        count = _as_int(inner.get("game_count"))
        raw_games = inner.get("games")
        if not isinstance(raw_games, list):
            return count, 0.0, ()
        total_minutes = sum(_as_int(g.get("playtime_forever")) for g in raw_games if isinstance(g, dict))
        sorted_games = sorted(
            (g for g in raw_games if isinstance(g, dict) and _as_int(g.get("playtime_forever")) > 0),
            key=lambda g: _as_int(g.get("playtime_forever")),
            reverse=True,
        )[:3]
        top_games: list[SteamRecentGame] = []
        for g in sorted_games:
            aid = str(g.get("appid") or "").strip()
            g_name = str(g.get("name") or f"App {aid}").strip()
            mins_2w = _as_int(g.get("playtime_2weeks"))
            mins_all = _as_int(g.get("playtime_forever"))
            top_games.append(
                SteamRecentGame(
                    appid=aid,
                    name=g_name,
                    header_url=f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{aid}/header.jpg"
                    if aid
                    else None,
                    playtime_2weeks_hours=round(mins_2w / 60.0, 1) if mins_2w > 0 else None,
                    playtime_forever_hours=round(mins_all / 60.0, 1),
                )
            )
        return count, round(total_minutes / 60.0, 1), tuple(top_games)

    async def _fetch_recent_games_api(self, steam_id64: str) -> tuple[SteamRecentGame, ...] | None:
        if not self._api_key:
            return None
        resp = await self._client.get(
            f"{STEAM_API_BASE}/IPlayerService/GetRecentlyPlayedGames/v1/",
            params={"key": self._api_key, "steamid": steam_id64, "count": "3"},
            timeout=10.0,
        )
        resp.raise_for_status()
        inner = resp.json().get("response", {})
        raw_games = inner.get("games") if isinstance(inner, dict) else None
        if not isinstance(raw_games, list):
            return ()
        games: list[SteamRecentGame] = []
        for g in raw_games[:3]:
            if not isinstance(g, dict):
                continue
            aid = str(g.get("appid") or "").strip()
            g_name = str(g.get("name") or f"App {aid}").strip()
            mins_2w = _as_int(g.get("playtime_2weeks"))
            mins_all = _as_int(g.get("playtime_forever"))
            games.append(
                SteamRecentGame(
                    appid=aid,
                    name=g_name,
                    header_url=f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{aid}/header.jpg"
                    if aid
                    else None,
                    playtime_2weeks_hours=round(mins_2w / 60.0, 1) if mins_2w > 0 else None,
                    playtime_forever_hours=round(mins_all / 60.0, 1) if mins_all > 0 else None,
                )
            )
        return tuple(games)

    async def _fetch_friends_count_api(self, steam_id64: str) -> int | None:
        if not self._api_key:
            return None
        resp = await self._client.get(
            f"{STEAM_API_BASE}/ISteamUser/GetFriendList/v1/",
            params={"key": self._api_key, "steamid": steam_id64, "relationship": "friend"},
            timeout=10.0,
        )
        if resp.status_code != 200:
            return None
        friends = resp.json().get("friendslist", {}).get("friends")
        return len(friends) if isinstance(friends, list) else None

    async def fetch_profile(self, target: str, *, is_vanity: bool) -> SteamProfileInfo:
        """抓取 Steam 个人主页资料（公开 XML 零配置可用，配置 API Key 自动并发增强）。"""
        xml_info = await self._fetch_profile_xml(target, is_vanity=is_vanity)
        steam_id64 = str(xml_info["steam_id64"]) if xml_info is not None else ""

        if not steam_id64:
            if is_vanity and self._api_key:
                resolved = await self._resolve_vanity_api(target)
                if resolved:
                    steam_id64 = resolved
            elif not is_vanity and target.isdigit() and len(target) >= 16:
                steam_id64 = target

        if not steam_id64:
            raise ParseException(f"未找到该 Steam 用户主页（{target}）")

        summary_api: dict[str, object] | None = None
        steam_level: int | None = None
        bans_api: dict[str, object] | None = None
        owned_info: tuple[int, float, tuple[SteamRecentGame, ...]] | None = None
        recent_api: tuple[SteamRecentGame, ...] | None = None
        friends_count: int | None = None

        if self._api_key:
            api_results = await asyncio.gather(
                self._fetch_player_summary_api(steam_id64),
                self._fetch_steam_level_api(steam_id64),
                self._fetch_player_bans_api(steam_id64),
                self._fetch_owned_games_api(steam_id64),
                self._fetch_recent_games_api(steam_id64),
                self._fetch_friends_count_api(steam_id64),
                return_exceptions=True,
            )
            summary_api = api_results[0] if isinstance(api_results[0], dict) else None
            steam_level = api_results[1] if isinstance(api_results[1], int) else None
            bans_api = api_results[2] if isinstance(api_results[2], dict) else None
            owned_info = api_results[3] if isinstance(api_results[3], tuple) else None
            recent_api = api_results[4] if isinstance(api_results[4], tuple) else None
            friends_count = api_results[5] if isinstance(api_results[5], int) else None

        if xml_info is None and summary_api is None:
            raise ParseException(f"无法获取该 Steam 用户的公开信息（{target}）")

        persona_name = (
            str(summary_api.get("personaname") or "").strip()
            if summary_api
            else ""
        ) or (str(xml_info["persona_name"]) if xml_info else steam_id64)

        avatar_url = (
            str(summary_api.get("avatarfull") or "").strip() if summary_api else ""
        ) or (str(xml_info["avatar_url"]) if xml_info and xml_info.get("avatar_url") else None)

        custom_url = (
            str(xml_info["custom_url"]) if xml_info and xml_info.get("custom_url") else (target if is_vanity else None)
        )

        # 在线状态与当前游戏
        current_game = str(summary_api.get("gameextrainfo") or "").strip() or None if summary_api else None
        current_game_id = str(summary_api.get("gameid") or "").strip() or None if summary_api else None

        if current_game:
            online_state, status_text, status_tone = "in-game", f"正在玩 {current_game}", "playing"
        elif summary_api is not None:
            pstate = _as_int(summary_api.get("personastate"))
            online_state, status_text, status_tone = PERSONA_STATE_MAP.get(pstate, ("offline", "离线", "offline"))
        elif xml_info is not None:
            raw_state = str(xml_info.get("online_state") or "offline").lower()
            raw_msg = str(xml_info.get("state_message") or "")
            if raw_state == "in-game":
                online_state, status_text, status_tone = "in-game", raw_msg or "正在游戏中", "playing"
            elif raw_state == "online":
                online_state, status_text, status_tone = "online", "在线", "online"
            else:
                online_state, status_text, status_tone = "offline", "离线", "offline"
        else:
            online_state, status_text, status_tone = "offline", "离线", "offline"

        # 隐私可见性
        if summary_api is not None:
            vis = _as_int(summary_api.get("communityvisibilitystate"), 1)
            is_public = vis == 3
            privacy_state = "公开资料" if is_public else "私密 / 仅好友可见"
        elif xml_info is not None:
            raw_priv = str(xml_info.get("privacy_state") or "private").lower()
            is_public = raw_priv == "public"
            privacy_state = "公开资料" if is_public else ("仅好友可见" if raw_priv == "friendsonly" else "私密资料")
        else:
            is_public = False
            privacy_state = "私密资料"

        # 注册时间（统一格式化为 YYYY-MM-DD）
        member_since = _format_member_since(
            str(xml_info["member_since"]) if xml_info and xml_info.get("member_since") else None
        )
        if not member_since and summary_api and summary_api.get("timecreated"):
            ts = _as_int(summary_api.get("timecreated"))
            if ts > 0:
                member_since = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")

        # 地区
        location = str(xml_info["location"]) if xml_info and xml_info.get("location") else None
        if not location and summary_api and summary_api.get("loccountrycode"):
            cc = str(summary_api.get("loccountrycode")).upper()
            location = REGION_NAMES.get(cc, cc)

        # 封禁信息
        vac_banned = bool(xml_info.get("vac_banned")) if xml_info else False
        vac_ban_count = 1 if vac_banned else 0
        game_ban_count = 0
        community_banned = False
        trade_ban_state = str(xml_info.get("trade_ban_state") or "None") if xml_info else "None"
        if bans_api is not None:
            vac_banned = bool(bans_api.get("VACBanned"))
            vac_ban_count = _as_int(bans_api.get("NumberOfVACBans"))
            game_ban_count = _as_int(bans_api.get("NumberOfGameBans"))
            community_banned = bool(bans_api.get("CommunityBanned"))
            trade_ban_state = str(bans_api.get("EconomyBan") or "none")

        # 游戏库与近期游玩
        owned_games_count = owned_info[0] if owned_info else None
        total_playtime_hours = owned_info[1] if owned_info else None
        top_owned_games = owned_info[2] if owned_info else ()
        hours_2weeks = xml_info.get("hours_2weeks") if xml_info else None
        if not isinstance(hours_2weeks, float):
            hours_2weeks = None

        recent_section_title = "近两周游玩"
        recent_games: tuple[SteamRecentGame, ...] = ()
        xml_most_played = (
            xml_info.get("most_played")
            if xml_info and isinstance(xml_info.get("most_played"), tuple)
            else ()
        )
        xml_logo_by_appid = {
            g.appid: g.header_url for g in xml_most_played if g.appid and g.header_url
        }

        if recent_api:
            recent_games = recent_api
            calc_2w = round(sum(g.playtime_2weeks_hours or 0.0 for g in recent_api), 1)
            if calc_2w > 0 and (hours_2weeks is None or calc_2w > hours_2weeks):
                hours_2weeks = calc_2w
        elif xml_most_played:
            recent_games = xml_most_played[:3]
            calc_2w = round(sum(g.playtime_2weeks_hours or 0.0 for g in recent_games), 1)
            if calc_2w > 0 and (hours_2weeks is None or calc_2w > hours_2weeks):
                hours_2weeks = calc_2w
        elif top_owned_games:
            recent_section_title = "最常游玩 Top 3"
            recent_games = top_owned_games

        # 并发补全近期游戏的真实高清 header_image（规避 Steam 2024+ 新游固定 header.jpg 404 问题）
        if recent_games:
            async def _resolve_game_header(g: SteamRecentGame) -> SteamRecentGame:
                if g.appid and g.appid.isdigit():
                    try:
                        basic = await self._fetch_appdetails_raw(g.appid, cc="us", lang="english", filters="basic")
                        if isinstance(basic, dict):
                            real_header = str(basic.get("header_image") or basic.get("capsule_image") or "").strip()
                            if real_header:
                                return SteamRecentGame(
                                    appid=g.appid,
                                    name=g.name,
                                    header_url=real_header,
                                    playtime_2weeks_hours=g.playtime_2weeks_hours,
                                    playtime_forever_hours=g.playtime_forever_hours,
                                )
                    except Exception:
                        pass
                fallback_logo = xml_logo_by_appid.get(g.appid) or g.header_url
                return SteamRecentGame(
                    appid=g.appid,
                    name=g.name,
                    header_url=fallback_logo,
                    playtime_2weeks_hours=g.playtime_2weeks_hours,
                    playtime_forever_hours=g.playtime_forever_hours,
                )

            resolved_recent = await asyncio.gather(*(_resolve_game_header(g) for g in recent_games[:3]))
            recent_games = tuple(resolved_recent)

        canonical_url = (
            f"{STEAM_COMMUNITY_BASE}/id/{custom_url}/"
            if custom_url
            else f"{STEAM_COMMUNITY_BASE}/profiles/{steam_id64}/"
        )

        return SteamProfileInfo(
            steam_id64=steam_id64,
            url=canonical_url,
            persona_name=persona_name,
            custom_url=custom_url,
            avatar_url=avatar_url,
            online_state=online_state,
            status_text=status_text,
            status_tone=status_tone,
            current_game=current_game,
            current_game_id=current_game_id,
            privacy_state=privacy_state,
            is_public=is_public,
            steam_level=steam_level,
            level_tone=steam_level_tone(steam_level),
            member_since=member_since,
            location=location,
            summary=str(xml_info["summary"]) if xml_info and xml_info.get("summary") else "",
            owned_games_count=owned_games_count,
            total_playtime_hours=total_playtime_hours,
            hours_2weeks=hours_2weeks,
            friends_count=friends_count,
            vac_banned=vac_banned,
            vac_ban_count=vac_ban_count,
            game_ban_count=game_ban_count,
            community_banned=community_banned,
            trade_ban_state=trade_ban_state,
            recent_section_title=recent_section_title,
            recent_games=recent_games,
        )
