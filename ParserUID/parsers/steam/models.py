"""Steam 商店页、创意工坊与个人主页结构化数据模型。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ReviewSummary:
    """Steam 评测摘要（全部或简体中文）。"""

    scope: str
    label: str
    percent: int | None
    total: int
    tone: str


@dataclass(frozen=True, slots=True)
class RegionPrice:
    """单个区域的价格信息与折算人民币结果。"""

    region_code: str
    region_name: str
    currency: str
    initial_amount: float
    final_amount: float
    discount_percent: int
    initial_formatted: str
    final_formatted: str
    cny_final: float | None
    cny_initial: float | None
    diff_cny: float | None = None
    diff_percent: int | None = None
    is_primary: bool = False
    is_lowest: bool = False


@dataclass(frozen=True, slots=True)
class SteamStoreInfo:
    """Steam 商店游戏 / DLC / 工具详情。"""

    appid: str
    url: str
    name: str
    english_name: str | None
    app_type: str
    is_free: bool
    required_age: int
    coming_soon: bool
    release_date: str
    short_description: str
    header_image: str | None
    screenshots: tuple[str, ...]
    developers: tuple[str, ...]
    publishers: tuple[str, ...]
    genres: tuple[str, ...]
    platforms: tuple[str, ...]
    controller_support: str | None
    chinese_support: str
    chinese_tone: str
    dlc_count: int
    metacritic_score: int | None
    online_players: int | None
    primary_region: str
    fallback_notice: str | None
    primary_price: RegionPrice | None
    compare_prices: tuple[RegionPrice, ...]
    all_reviews: ReviewSummary | None
    cn_reviews: ReviewSummary | None


@dataclass(frozen=True, slots=True)
class SteamWorkshopInfo:
    """Steam 创意工坊条目详情。"""

    item_id: str
    url: str
    title: str
    description: str
    preview_url: str | None
    app_id: str
    app_name: str | None
    creator_id: str
    creator_name: str | None
    creator_avatar: str | None
    file_size_bytes: int
    subscriptions: int
    favorited: int
    views: int
    time_created: int | None
    time_updated: int | None
    tags: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SteamRecentGame:
    """个人主页展示的近期游玩或常玩游戏条目。"""

    appid: str
    name: str
    header_url: str | None
    playtime_2weeks_hours: float | None
    playtime_forever_hours: float | None


@dataclass(frozen=True, slots=True)
class SteamProfileInfo:
    """Steam 个人主页综合资料。"""

    steam_id64: str
    url: str
    persona_name: str
    custom_url: str | None
    avatar_url: str | None
    online_state: str
    status_text: str
    status_tone: str
    current_game: str | None
    current_game_id: str | None
    privacy_state: str
    is_public: bool
    steam_level: int | None
    level_tone: str
    member_since: str | None
    location: str | None
    summary: str
    owned_games_count: int | None
    total_playtime_hours: float | None
    hours_2weeks: float | None
    friends_count: int | None
    vac_banned: bool
    vac_ban_count: int
    game_ban_count: int
    community_banned: bool
    trade_ban_state: str
    recent_section_title: str
    recent_games: tuple[SteamRecentGame, ...]
