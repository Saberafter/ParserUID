from __future__ import annotations

import asyncio
from typing import Literal, Protocol, TypeAlias, runtime_checkable
from pathlib import Path
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit
from collections.abc import Iterator, Sequence

from gsuid_core.bot import Bot
from gsuid_core.logger import logger
from gsuid_core.models import Event, Message
from gsuid_core.segment import MessageSegment
from gsuid_core.utils.plugins_config.gs_config import sp_config

from .config import (
    parser_config,
    default_skin_pack,
    max_file_size_bytes,
    qq_music_card_enabled,
    music_as_voice_enabled,
    render_preview_enabled,
    max_audio_duration_seconds,
    max_video_duration_seconds,
    result_text_with_preview_enabled,
    result_image_with_preview_enabled,
)
from .utils.utils import format_size_bytes, format_duration_seconds
from .utils.ffmpeg import probe_duration
from .utils.onebot import send_music_card, onebot_call_api_available
from .render.models import PreviewCard
from .utils.exceptions import DEFAULT_USER_ERROR, ResourceLimitException, sanitize_error_text
from .utils.music_card import MusicCardInfo, sign_music_card

_CURRENT_SEND_PROXY: ContextVar[str | None] = ContextVar("parser_uid_send_proxy", default=None)
_PREVIEW_SENT_STATE: ContextVar[list[bool] | None] = ContextVar("parser_uid_preview_sent", default=None)


def send_proxy_context() -> ContextVar[str | None]:
    """返回当前发送链路的代理上下文，供解析器调度临时设置。"""
    return _CURRENT_SEND_PROXY


@contextmanager
def preview_sent_scope() -> Iterator[list[bool]]:
    """为单次解析任务创建预览卡片发送状态作用域，用于判断是否已发出卡片。"""
    state = [False]
    token = _PREVIEW_SENT_STATE.set(state)
    try:
        yield state
    finally:
        _PREVIEW_SENT_STATE.reset(token)


def _mark_preview_sent() -> None:
    """标记当前解析任务已成功发送预览卡片。"""
    state = _PREVIEW_SENT_STATE.get()
    if state is not None:
        state[0] = True


def _is_preview_sent() -> bool:
    """查询当前任务是否已成功发送预览卡片；无作用域时回退至全局开关。"""
    state = _PREVIEW_SENT_STATE.get()
    if state is not None:
        return state[0]
    return render_preview_enabled()


def filter_preview_redundant_contents(
    contents: Sequence[ContentItem],
    *,
    allow_text: bool,
    allow_image: bool,
) -> list[ContentItem]:
    """在预览卡片已发送时，按配置过滤与卡片重复的文字或图片项，保留视频/音频/文件。"""
    if allow_text and allow_image:
        return list(contents)
    filtered: list[ContentItem] = []
    for item in contents:
        kind = item.kind()
        if kind == "text" and not allow_text:
            continue
        if kind == "image" and not allow_image:
            continue
        filtered.append(item)
    return filtered


MediaKind: TypeAlias = Literal["image", "video", "audio", "file"]
ContentKind: TypeAlias = Literal["text", "image", "video", "audio", "file"]

DEFAULT_FORWARD_THRESHOLD = 3
MEDIA_KINDS: tuple[MediaKind, ...] = ("image", "video", "audio", "file")
CONTENT_KINDS: tuple[ContentKind, ...] = ("text", *MEDIA_KINDS)
MEDIA_LABELS: dict[MediaKind, str] = {
    "image": "图片",
    "video": "视频",
    "audio": "音频",
    "file": "文件",
}


@runtime_checkable
class ContentProtocol(Protocol):
    def kind(self) -> ContentKind: ...


@runtime_checkable
class TextContentProtocol(ContentProtocol, Protocol):
    def kind(self) -> Literal["text"]: ...

    def text(self) -> str: ...


@runtime_checkable
class MediaContentProtocol(ContentProtocol, Protocol):
    def kind(self) -> MediaKind: ...

    async def path(self) -> Path: ...

    @property
    def duration(self) -> float: ...


@runtime_checkable
class NamedMediaProtocol(Protocol):
    name: str | None


@runtime_checkable
class MusicCardContentProtocol(Protocol):
    music_card: MusicCardInfo | None


@runtime_checkable
class LyricContentProtocol(TextContentProtocol, Protocol):
    @property
    def is_lyric(self) -> Literal[True]: ...


ContentItem: TypeAlias = TextContentProtocol | MediaContentProtocol


@dataclass(frozen=True, slots=True)
class ResultSummary:
    """纯文字回退所需的公共描述字段。"""

    title: str = ""
    author: str = ""
    text: str = ""
    source_url: str = ""


async def send_description(
    bot: Bot,
    ev: Event,
    description: PreviewCard,
) -> None:
    """通过插件渲染器生成并发送描述卡片。"""
    from .render.runtime import render_preview

    image_path = await render_preview(
        description,
        skin=default_skin_pack(),
        proxy=_CURRENT_SEND_PROXY.get(),
    )
    if image_path is None:
        logger.warning("[Parser·发送] 描述卡片渲染失败")
        return
    reply_id = str(getattr(ev, "msg_id", "") or "").strip() or None
    sent = await send_preview_card(bot, image_path, reply_id=reply_id)
    if sent:
        _mark_preview_sent()


def build_text_fallback(
    summary: ResultSummary | None,
    content_count: int,
) -> str:
    """构建不含媒体内容的简短文字摘要。"""
    lines: list[str] = []
    if summary is not None:
        title = _single_line(summary.title)
        author = _single_line(summary.author)
        body = summary.text.strip()
        source_url = _safe_source_url(summary.source_url)
        if title:
            lines.append(f"标题：{title}")
        if author:
            lines.append(f"作者：{author}")
        if body:
            lines.append(f"正文：{body}")
        if source_url:
            lines.append(f"来源：{source_url}")
    lines.append(f"内容数量：{content_count}")
    return "\n".join(lines)


async def send_preview_card(bot: Bot, image_path: Path, *, reply_id: str | None = None) -> bool:
    """发送已由渲染层生成的本地预览卡片。"""
    try:
        segment = await asyncio.to_thread(MessageSegment.image, image_path)
    except OSError as exc:
        logger.error(f"[Parser·发送] 预览卡片读取失败 | error_type={type(exc).__name__}")
        return False

    if reply_id:
        return await _send(bot, [Message(type="reply", data=reply_id), segment])
    return await _send(bot, segment)


async def send_parse_result(
    bot: Bot,
    contents: Sequence[ContentItem],
    *,
    summary: ResultSummary | None = None,
    forward_threshold: int = DEFAULT_FORWARD_THRESHOLD,
    supports_node: bool = True,
    reply_id: str | None = None,
) -> bool:
    """按输入顺序发送解析结果；返回是否已交给 Core 发送队列。"""
    _validate_contents(contents)
    if forward_threshold < 0:
        raise ValueError("合并转发阈值不能为负数")
    if not contents:
        logger.info("[Parser·发送] 解析结果为空，不发送")
        return False

    if _has_music_card_candidate(contents):
        return await _send_with_music_cards(
            bot,
            contents,
            summary=summary,
            forward_threshold=forward_threshold,
            supports_node=supports_node,
        )

    should_merge = forward_threshold > 0 and len(contents) >= forward_threshold
    if should_merge and not supports_node:
        logger.warning(f"[Parser·发送] 合并转发不可用，发送文字摘要 | count={len(contents)}")
        fallback = build_text_fallback(summary, len(contents))
        return await _send(bot, MessageSegment.text(fallback))

    segments, failures = await _build_segments(contents)
    if not segments and not failures:
        logger.warning("[Parser·发送] 没有可发送的内容")
        return False

    sent = False
    if should_merge and segments:
        logger.info(f"[Parser·发送] 使用合并转发 | count={len(contents)}")
        sent = await _send(bot, [MessageSegment.node(segments)])
    elif segments:
        outbound = [Message(type="reply", data=reply_id), *segments] if reply_id else segments
        sent = await _send(bot, outbound)

    if failures:
        # 失败提示独立发送，避免被合并转发适配器吞掉或延迟展示。
        failure_sent = await _send(bot, MessageSegment.text("\n".join(failures)))
        sent = failure_sent or sent
    return sent


def _has_music_card_candidate(
    contents: Sequence[ContentItem],
) -> bool:
    if not qq_music_card_enabled() or not onebot_call_api_available():
        return False
    for item in contents:
        if item.kind() == "audio" and isinstance(item, MusicCardContentProtocol):
            if item.music_card is not None:
                return True
    return False


async def _send_with_music_cards(
    bot: Bot,
    contents: Sequence[ContentItem],
    *,
    summary: ResultSummary | None,
    forward_threshold: int,
    supports_node: bool,
) -> bool:
    sent = False
    failures: list[str] = []
    pending: list[Message] = []
    pending_count = 0
    card_sent = False

    async def flush_pending() -> None:
        nonlocal sent, pending_count
        if not pending:
            return
        if forward_threshold > 0 and pending_count >= forward_threshold:
            if supports_node:
                sent = await _send(bot, [MessageSegment.node(pending)]) or sent
            else:
                fallback = build_text_fallback(summary, pending_count)
                sent = await _send(bot, MessageSegment.text(fallback)) or sent
        else:
            sent = await _send(bot, pending) or sent
        pending.clear()
        pending_count = 0

    for item in contents:
        if card_sent and isinstance(item, LyricContentProtocol):
            continue
        if item.kind() == "audio" and isinstance(item, MusicCardContentProtocol):
            info = item.music_card
            if info is not None:
                try:
                    signed_json = await sign_music_card(info)
                except Exception as exc:
                    logger.warning(f"[Parser·音乐卡片] 签名失败，继续发送音频 | error_type={type(exc).__name__}")
                else:
                    await flush_pending()
                    if await send_music_card(bot.ev, signed_json):
                        sent = True
                        card_sent = True

        built = await _build_single_content(item)
        pending.extend(built.segments)
        failures.extend(built.failures)
        pending_count += 1

    await flush_pending()
    if failures:
        failure_sent = await _send(bot, MessageSegment.text("\n".join(failures)))
        sent = failure_sent or sent
    return sent


@dataclass(frozen=True, slots=True)
class _BuiltContent:
    segments: tuple[Message, ...] = ()
    failures: tuple[str, ...] = ()


async def _build_single_content(item: ContentItem) -> _BuiltContent:
    kind = item.kind()
    if kind == "text":
        if not isinstance(item, TextContentProtocol):
            raise TypeError("文本内容必须提供 text()")
        text = item.text()
        return _BuiltContent(segments=(MessageSegment.text(text),) if text else ())
    if not isinstance(item, MediaContentProtocol):
        raise TypeError("媒体内容必须提供 path()")
    built = await _build_media_segment(item, kind)
    return _BuiltContent(
        segments=(built.segment,) if built.segment is not None else (),
        failures=(built.failure,) if built.failure is not None else (),
    )


def _validate_contents(contents: Sequence[ContentItem]) -> None:
    for item in contents:
        kind = item.kind()
        if kind not in CONTENT_KINDS:
            raise TypeError(f"不支持的内容类型：{kind}")
        if kind == "text":
            if not isinstance(item, TextContentProtocol):
                raise TypeError("文本内容必须提供 text()")
            continue
        if not isinstance(item, MediaContentProtocol):
            raise TypeError("媒体内容必须提供 path()")


async def _build_segments(
    contents: Sequence[ContentItem],
) -> tuple[list[Message], list[str]]:
    segments: list[Message] = []
    failures: list[str] = []
    for item in contents:
        kind = item.kind()
        if kind == "text":
            if not isinstance(item, TextContentProtocol):
                raise TypeError("文本内容必须提供 text()")
            text = item.text()
            if text:
                segments.append(MessageSegment.text(text))
            continue

        if not isinstance(item, MediaContentProtocol):
            raise TypeError("媒体内容必须提供 path()")
        built = await _build_media_segment(item, kind)
        if built.segment is not None:
            segments.append(built.segment)
        if built.failure is not None:
            failures.append(built.failure)
    return segments, failures


@dataclass(frozen=True, slots=True)
class _BuiltMediaSegment:
    segment: Message | None = None
    failure: str | None = None


async def _build_media_segment(
    item: MediaContentProtocol,
    kind: MediaKind,
) -> _BuiltMediaSegment:
    # 单项下载失败不能阻断后续内容，边界内只记录异常类型。
    try:
        path = await item.path()
        await _validate_media_limits(path, item.duration, kind)
        if kind == "image":
            return _BuiltMediaSegment(segment=await asyncio.to_thread(MessageSegment.image, path))
        file_name = item.name if isinstance(item, NamedMediaProtocol) and item.name else None
        return _BuiltMediaSegment(segment=await asyncio.to_thread(_media_segment, path, kind, file_name))
    except ResourceLimitException as exc:
        error_text = sanitize_error_text(str(exc), hide_local_paths=True) or DEFAULT_USER_ERROR
        logger.warning(f"[Parser·发送] {MEDIA_LABELS[kind]}超出限制，已跳过 | error_type={type(exc).__name__}")
        return _BuiltMediaSegment(failure=f"跳过解析：{error_text}")
    except Exception as exc:
        error_text = sanitize_error_text(str(exc), hide_local_paths=True)
        if not error_text:
            error_text = "下载超时" if isinstance(exc, TimeoutError) else DEFAULT_USER_ERROR
        logger.warning(f"[Parser·发送] {MEDIA_LABELS[kind]}内容不可用 | error_type={type(exc).__name__}")
        return _BuiltMediaSegment(failure=f"解析失败：{error_text}")


async def _validate_media_limits(path: Path, duration: float, kind: MediaKind) -> None:
    size = path.stat().st_size if path.is_file() else 0
    max_bytes = max_file_size_bytes()
    if size > max_bytes:
        raise ResourceLimitException(f"文件大小超出限制（上限 {format_size_bytes(max_bytes)}）")
    if kind not in {"video", "audio"}:
        return
    limit = max_video_duration_seconds() if kind == "video" else max_audio_duration_seconds()
    actual = duration if duration > 0 else 0.0
    if actual <= 0:
        probed = await probe_duration(path)
        actual = probed if probed is not None and probed > 0 else 0.0
    if actual <= 0:
        return
    if actual > limit:
        raise ResourceLimitException(f"{MEDIA_LABELS[kind]}时长超出限制（上限 {format_duration_seconds(limit)}）")


def _media_segment(path: Path, kind: MediaKind, file_name: str | None = None) -> Message:
    if not path.is_file():
        raise FileNotFoundError("媒体文件不可用")
    file_uri = path.resolve().as_uri()
    match kind:
        case "image":
            raise ValueError("图片消息段不在此函数中构建")
        case "video":
            return Message(type="video", data=file_uri)
        case "audio":
            if music_as_voice_enabled():
                return Message(type="record", data=file_uri)
            name = file_name or path.name
            return Message(type="file", data=f"{name}|{file_uri}")
        case "file":
            name = file_name or path.name
            return Message(type="file", data=f"{name}|{file_uri}")
    raise ValueError("不支持的媒体类型")


async def _send(bot: Bot, payload: Message | list[Message]) -> bool:
    try:
        _ = await bot.send(payload)
    except Exception as exc:
        logger.error(f"[Parser·发送] 消息发送失败 | error_type={type(exc).__name__}")
        return False
    return True


async def send_result_for_event(
    bot: Bot,
    ev: Event,
    contents: Sequence[ContentItem],
    *,
    summary: ResultSummary | None = None,
) -> bool:
    """按单个事件使用 ParserUID 当前生效的配置发送。"""
    preview_sent = _is_preview_sent()
    outbound_contents: Sequence[ContentItem] = contents
    if preview_sent and contents:
        outbound_contents = filter_preview_redundant_contents(
            contents,
            allow_text=result_text_with_preview_enabled(),
            allow_image=result_image_with_preview_enabled(),
        )
        if not outbound_contents:
            logger.info("[Parser·发送] 预览卡片已覆盖当前图文结果，跳过重复发送")
            return False

    # 仅在未发出预览卡片时把引用挂在结果消息上，避免卡片和正文/媒体重复套引用。
    reply_id = None if preview_sent else (str(getattr(ev, "msg_id", "") or "").strip() or None)
    return await send_parse_result(
        bot,
        outbound_contents,
        summary=summary,
        forward_threshold=max(0, int(parser_config.get_config("node_threshold").data)),
        supports_node=str(sp_config.get_config("EnableForwardMessage").data) in {"允许", "合并为一条消息"},
        reply_id=reply_id,
    )


def _single_line(value: str) -> str:
    return " ".join(value.split())


def _safe_source_url(value: str) -> str:
    raw = value.strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError:
        return ""

    host = parsed.hostname
    if parsed.scheme not in ("http", "https") or not host:
        return ""
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
