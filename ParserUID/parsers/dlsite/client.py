"""DLsite 官方公开 API 并发抓取与数据清洗客户端。"""

from __future__ import annotations

import re
import html
import asyncio

import httpx
from gsuid_core.logger import logger

from ...utils.exceptions import ParseException
from ..steam.client import convert_to_cny, fetch_cny_exchange_rates
from .models import DlsiteWorkInfo

DLSITE_BASE = "https://www.dlsite.com"
DLSITE_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,ja;q=0.8",
    "Referer": "https://www.dlsite.com/",
}

SITE_LABELS: dict[str, str] = {
    "maniax": "同人 · R18",
    "home": "同人 · 全年龄",
    "girls": "乙女向",
    "bl": "BL 向",
    "books": "电子书 / 漫画",
    "pro": "商业美少女游戏",
    "ai": "AI 专区",
    "soft": "全年龄软件",
    "comic": "全年龄漫画",
}

CREATOR_ROLE_LABELS: tuple[tuple[str, str], ...] = (
    ("voice_by", "声优 CV"),
    ("illust_by", "画师"),
    ("scenario_by", "剧本"),
    ("created_by", "作者"),
    ("music_by", "音乐"),
    ("directed_by", "监督"),
)

RANK_TERM_LABELS: dict[str, str] = {
    "day": "日榜",
    "week": "周榜",
    "month": "月榜",
    "year": "年榜",
    "total": "总榜",
}

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_MULTI_BLANK_RE = re.compile(r"\n{3,}")


def _as_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        cleaned = value.strip().replace(",", "")
        if cleaned and (cleaned.isdigit() or (cleaned.startswith("-") and cleaned[1:].isdigit())):
            return int(cleaned)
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


def _normalize_url(raw: str | None) -> str | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    if text.startswith("//"):
        return f"https:{text}"
    if text.startswith("/"):
        return f"https://img.dlsite.jp{text}"
    return text


def _clean_display(text: str) -> str:
    """将 MiSans 中文字体易缺字的日文中点（・）替换为标准间隔号（·）。"""
    return text.replace("\u30fb", "·").strip()


def _clean_intro(raw: str, *, max_length: int = 240) -> str:
    if not raw:
        return ""
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = _HTML_TAG_RE.sub("", text)
    text = html.unescape(text)
    lines = [_MULTI_SPACE_RE.sub(" ", ln).strip() for ln in text.split("\n")]
    cleaned = _clean_display("\n".join(ln for ln in lines if ln))
    cleaned = _MULTI_BLANK_RE.sub("\n\n", cleaned).strip()
    if max_length > 0 and len(cleaned) > max_length:
        return cleaned[: max_length - 1].rstrip() + "…"
    return cleaned


def _site_for_prefix(workno: str) -> str:
    prefix = workno[:2].upper()
    if prefix == "BJ":
        return "books"
    if prefix == "VJ":
        return "pro"
    return "maniax"


def _extract_file_size(prod: dict[str, object]) -> int:
    direct = _as_int(prod.get("contents_file_size")) or _as_int(prod.get("file_size"))
    if direct >= 4096:
        return direct
    contents = prod.get("contents")
    if isinstance(contents, list):
        total = sum(_as_int(item.get("file_size")) for item in contents if isinstance(item, dict))
        # 过滤仅含在线阅读器占位符（如 303B）的无效体积
        if total >= 4096:
            return total
    return 0


def _extract_creators(raw_creators: object) -> tuple[tuple[str, str], ...]:
    if not isinstance(raw_creators, dict):
        return ()
    result: list[tuple[str, str]] = []
    for key, role_label in CREATOR_ROLE_LABELS:
        entries = raw_creators.get(key)
        if not isinstance(entries, list):
            continue
        names: list[str] = []
        for entry in entries:
            if isinstance(entry, dict):
                name = _clean_display(str(entry.get("name") or ""))
                if name and name not in names:
                    names.append(name)
        if names:
            joined = " / ".join(names[:4])
            if len(names) > 4:
                joined += f" 等{len(names)}人"
            result.append((role_label, joined))
    return tuple(result[:4])


def _extract_best_rank(raw_rank: object) -> str | None:
    if not isinstance(raw_rank, list) or not raw_rank:
        return None
    best: tuple[int, int, str] | None = None
    term_priority = {"day": 0, "week": 1, "month": 2, "year": 3, "total": 4}
    for item in raw_rank:
        if not isinstance(item, dict):
            continue
        rank_num = _as_int(item.get("rank"))
        term = str(item.get("term") or "").lower()
        if rank_num <= 0 or term not in RANK_TERM_LABELS:
            continue
        candidate = (rank_num, term_priority.get(term, 9), f"{RANK_TERM_LABELS[term]} #{rank_num}")
        if best is None or candidate < best:
            best = candidate
    return best[2] if best is not None else None


def _extract_features_and_cn_hint(
    workno: str,
    prod: dict[str, object],
    ajax: dict[str, object],
) -> tuple[tuple[tuple[str, str], ...], str | None]:
    options_str = str(prod.get("options") or "").upper()
    opts = {token.strip() for token in options_str.split("#") if token.strip()}

    badges: list[tuple[str, str]] = []
    cn_hint: str | None = None

    # 解析多语种关联版本
    editions = prod.get("language_editions")
    has_sc_self = "CHI_HANS" in opts
    has_tc_self = "CHI_HANT" in opts
    other_sc_workno: str | None = None
    other_tc_workno: str | None = None

    if isinstance(editions, list):
        for ed in editions:
            if not isinstance(ed, dict):
                continue
            ed_no = str(ed.get("workno") or "").strip().upper()
            ed_lang = str(ed.get("lang") or "").strip().upper()
            if ed_no == workno:
                if ed_lang == "CHI_HANS":
                    has_sc_self = True
                elif ed_lang == "CHI_HANT":
                    has_tc_self = True
            else:
                if ed_lang == "CHI_HANS" and not other_sc_workno:
                    other_sc_workno = ed_no
                elif ed_lang == "CHI_HANT" and not other_tc_workno:
                    other_tc_workno = ed_no

    if has_sc_self:
        badges.append(("支持简体中文", "cn"))
    elif has_tc_self:
        badges.append(("支持繁体中文", "cn"))
    elif "JPN" in opts:
        badges.append(("日语原版", "neutral"))

    if not has_sc_self and other_sc_workno:
        cn_hint = f"存在官方简中版：{other_sc_workno}"
    elif not has_sc_self and not has_tc_self and other_tc_workno:
        cn_hint = f"存在官方繁中版：{other_tc_workno}"

    if "SND" in opts or ajax.get("is_sound_playable"):
        badges.append(("含语音 / 音声", "accent"))
    if "DLP" in opts or ajax.get("dlsiteplay_work"):
        badges.append(("DLsite Play", "accent"))
    if "TRI" in opts:
        badges.append(("有免费试玩/试听", "neutral"))

    return tuple(badges[:5]), cn_hint


class DlsiteClient:
    """并发拉取 DLsite product.json、product/info/ajax 与人民币参考汇率。"""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def _fetch_product_json(self, workno: str, site: str) -> dict[str, object] | None:
        resp = await self._client.get(
            f"{DLSITE_BASE}/{site}/api/=/product.json",
            params={"workno": workno, "locale": "zh_CN"},
            headers=DLSITE_HEADERS,
            timeout=12.0,
        )
        resp.raise_for_status()
        payload = resp.json()
        if isinstance(payload, list) and payload and isinstance(payload[0], dict):
            return payload[0]
        return None

    async def _fetch_ajax_info(self, workno: str, site: str) -> dict[str, object]:
        try:
            resp = await self._client.get(
                f"{DLSITE_BASE}/{site}/product/info/ajax",
                params={"product_id": workno, "cdn_cache_min": "1"},
                headers=DLSITE_HEADERS,
                timeout=10.0,
            )
            resp.raise_for_status()
            payload = resp.json()
            if isinstance(payload, dict):
                inner = payload.get(workno)
                if isinstance(inner, dict):
                    return inner
        except Exception as exc:
            logger.debug(f"[Parser·DLsite] ajax 实时信息获取失败 | workno={workno} | err={type(exc).__name__}")
        return {}

    async def fetch_work(self, workno: str, *, sample_limit: int = 4) -> DlsiteWorkInfo:
        """并发拉取指定番号（RJ/BJ/VJ）的完整作品信息、实时价格与评分。"""
        code = workno.strip().upper()
        site = _site_for_prefix(code)

        prod_res, ajax_res, fx_res = await asyncio.gather(
            self._fetch_product_json(code, site),
            self._fetch_ajax_info(code, site),
            fetch_cny_exchange_rates(self._client),
            return_exceptions=True,
        )

        prod = prod_res if isinstance(prod_res, dict) else None
        ajax = ajax_res if isinstance(ajax_res, dict) else {}
        rates = fx_res if isinstance(fx_res, dict) else {"JPY": 21.2, "CNY": 1.0}

        if prod is None:
            for alt_site in ("maniax", "home", "girls", "bl", "books", "pro"):
                if alt_site == site:
                    continue
                try:
                    prod = await self._fetch_product_json(code, alt_site)
                except Exception:
                    prod = None
                if prod is not None:
                    site = alt_site
                    if not ajax:
                        ajax = await self._fetch_ajax_info(code, alt_site)
                    break

        if prod is None:
            raise ParseException(f"未找到 DLsite 作品（{code}），可能尚未公开、已下架或番号有误")

        real_site = str(prod.get("site_id") or ajax.get("site_id") or site).strip().lower()
        title = _clean_display(str(prod.get("work_name") or code))
        maker_name = _clean_display(str(prod.get("maker_name") or "")) or "未知社团"
        maker_id = str(prod.get("maker_id") or prod.get("circle_id") or ajax.get("maker_id") or "").strip()
        work_type = _clean_display(str(prod.get("work_type_string") or prod.get("work_type") or "作品"))

        age_cat = _as_int(prod.get("age_category") or ajax.get("age_category"), 1)
        if age_cat >= 3:
            age_label, age_tone = "R18", "adult"
        elif age_cat == 2:
            age_label, age_tone = "R15", "r15"
        else:
            age_label, age_tone = "全年龄", "general"

        # 价格与折扣优先取实时 ajax，缺失时回退 product.json
        price_jpy = _as_int(ajax.get("price"), -1)
        if price_jpy < 0:
            price_jpy = _as_int(prod.get("price"), 0)
        official_price_jpy = _as_int(ajax.get("official_price"), -1)
        if official_price_jpy < 0:
            official_price_jpy = _as_int(prod.get("official_price"), price_jpy)

        discount_rate = _as_int(ajax.get("discount_rate"), 0)
        if discount_rate <= 0 and isinstance(prod.get("discount"), dict):
            discount_rate = _as_int(prod["discount"].get("discount_rate"), 0)
        if discount_rate <= 0 and official_price_jpy > price_jpy > 0:
            discount_rate = round((official_price_jpy - price_jpy) * 100 / official_price_jpy)

        discount_end = str(ajax.get("discount_end_date") or "").strip() or None
        price_cny = convert_to_cny(float(price_jpy), "JPY", rates) if price_jpy > 0 else 0.0

        dl_raw = ajax.get("dl_count")
        dl_count = _as_int(dl_raw) if dl_raw is not None else None
        wish_raw = ajax.get("wishlist_count")
        wishlist_count = _as_int(wish_raw) if wish_raw is not None and _as_int(wish_raw) > 0 else None

        rate_avg = _as_float(ajax.get("rate_average_2dp"))
        if rate_avg is not None and rate_avg <= 0:
            rate_avg = None
        rate_count = _as_int(ajax.get("rate_count"))
        review_count = _as_int(ajax.get("review_count"))
        best_rank = _extract_best_rank(ajax.get("rank"))

        raw_date = str(prod.get("regist_date") or "").strip()
        regist_date = raw_date[:10] if len(raw_date) >= 10 else (raw_date or "未知")

        file_size_bytes = _extract_file_size(prod)
        intro = _clean_intro(str(prod.get("intro_s") or ""), max_length=240)

        # 封面与样本预览图
        img_main = prod.get("image_main")
        cover_url = _normalize_url(str(img_main.get("url") or "")) if isinstance(img_main, dict) else None

        sample_urls: list[str] = []
        max_samples = max(0, min(4, int(sample_limit)))
        raw_samples = prod.get("image_samples")
        if isinstance(raw_samples, list) and max_samples > 0:
            for item in raw_samples:
                if not isinstance(item, dict):
                    continue
                u = _normalize_url(str(item.get("url") or ""))
                if u and u not in sample_urls:
                    sample_urls.append(u)
                if len(sample_urls) >= max_samples:
                    break

        genres: list[str] = []
        raw_genres = prod.get("genres")
        if isinstance(raw_genres, list):
            for g in raw_genres:
                if isinstance(g, dict):
                    g_name = _clean_display(str(g.get("name") or g.get("name_base") or ""))
                    if g_name and g_name not in genres:
                        genres.append(g_name)
                if len(genres) >= 10:
                    break

        creators = _extract_creators(prod.get("creaters"))
        feature_badges, cn_edition_hint = _extract_features_and_cn_hint(code, prod, ajax)

        canonical_url = f"{DLSITE_BASE}/{real_site}/work/=/product_id/{code}.html"

        return DlsiteWorkInfo(
            workno=code,
            site_id=real_site,
            url=canonical_url,
            title=title,
            maker_name=maker_name,
            maker_id=maker_id,
            work_type=work_type,
            age_category=age_cat,
            age_label=age_label,
            age_tone=age_tone,
            price_jpy=price_jpy,
            official_price_jpy=official_price_jpy,
            price_cny=price_cny,
            discount_rate=discount_rate,
            discount_end_date=discount_end,
            dl_count=dl_count,
            wishlist_count=wishlist_count,
            rate_average=rate_avg,
            rate_count=rate_count,
            review_count=review_count,
            best_rank_text=best_rank,
            regist_date=regist_date,
            file_size_bytes=file_size_bytes,
            intro=intro,
            cover_url=cover_url,
            sample_urls=tuple(sample_urls),
            genres=tuple(genres),
            creators=creators,
            feature_badges=feature_badges,
            cn_edition_hint=cn_edition_hint,
        )
