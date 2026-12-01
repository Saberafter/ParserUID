"""Prepare the default skin's view model for Jinja templates."""

from __future__ import annotations

from collections.abc import Mapping

from ...models import PreviewCard
from .pipeline import prepare_template_card
from .steam_context import prepare_steam_context
from .dlsite_context import prepare_dlsite_context


async def prepare_context(card: PreviewCard, *, proxy: str | None = None) -> Mapping[str, object]:
    """Build template data without producing HTML in Python."""
    if card.platform_name == "steam" and card.custom_data.get("kind"):
        steam = await prepare_steam_context(card, proxy=proxy)
        return {"card": card, "steam": steam}
    if card.platform_name == "dlsite" and card.custom_data.get("kind"):
        dlsite = await prepare_dlsite_context(card, proxy=proxy)
        return {"card": card, "dlsite": dlsite}
    template_card = await prepare_template_card(card, dark=card.is_video, proxy=proxy)
    return {"card": template_card}
