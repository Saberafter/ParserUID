"""DLsite 作品详情结构化数据模型。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class DlsiteWorkInfo:
    """DLsite 作品（RJ/BJ/VJ）完整结构化详情。"""

    workno: str
    site_id: str
    url: str
    title: str
    maker_name: str
    maker_id: str
    work_type: str
    age_category: int
    age_label: str
    age_tone: str
    price_jpy: int
    official_price_jpy: int
    price_cny: float | None
    discount_rate: int
    discount_end_date: str | None
    dl_count: int | None
    wishlist_count: int | None
    rate_average: float | None
    rate_count: int
    review_count: int
    best_rank_text: str | None
    regist_date: str
    file_size_bytes: int
    intro: str
    cover_url: str | None
    sample_urls: tuple[str, ...]
    genres: tuple[str, ...]
    creators: tuple[tuple[str, str], ...]
    feature_badges: tuple[tuple[str, str], ...]
    cn_edition_hint: str | None
