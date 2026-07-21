from __future__ import annotations

import re
from dataclasses import dataclass

import numpy as np
from PIL import Image

from config import Vision
from ocr import OcrLine, OcrResult


_TIME_LABELS = re.compile(
    r"^(?:刚刚|昨天|前天|星期[一二三四五六日天]|周[一二三四五六日天]|"
    r"\d+\s*(?:秒|分钟|小时|天)前|\d{1,2}:\d{2}|\d{1,2}[/-]\d{1,2}|"
    r"\d{4}[/-]\d{1,2}[/-]\d{1,2})$"
)
_NON_CONVERSATION_LABELS = {"搜索", "消息", "邮件", "文档", "工作台", "通讯录", "日程", "会议"}
_LOGIN_REQUIRED_MARKERS = (
    "当前设备环境异常",
    "扫码进行安全验证",
    "未完成安全验证",
    "退出登录",
)
_CONVERSATION_LIST_TAG_SUFFIXES = ("全员", "外部群", "内部群")


@dataclass(frozen=True)
class LocalInspection:
    state: str
    conversation: str
    sender: str
    text: str
    confidence: float
    input_x: int | None
    input_y: int | None
    reason: str
    unread_badges: int = 0


@dataclass(frozen=True)
class ConversationListEntry:
    conversation: str
    x: int
    y: int
    confidence: float


@dataclass(frozen=True)
class NavigationEntry:
    label: str
    x: int
    y: int
    confidence: float


def _inside(line: OcrLine, area: tuple[float, float, float, float], width: int, height: int) -> bool:
    left, top, right, bottom = area
    return left * width <= line.center_x <= right * width and top * height <= line.center_y <= bottom * height


def _valid_title_text(text: str) -> bool:
    normalized = text.strip()
    return bool(normalized) and normalized not in _NON_CONVERSATION_LABELS and not _TIME_LABELS.fullmatch(normalized)


def _allowed_conversation_for_list_text(
    text: str, allowed: dict[str, str]
) -> str | None:
    candidate = "".join(text.split()).casefold()
    for normalized, original in allowed.items():
        compact = "".join(normalized.split())
        if candidate == compact or any(
            candidate == compact + suffix.casefold()
            for suffix in _CONVERSATION_LIST_TAG_SUFFIXES
        ):
            return original
    return None


def find_allowed_conversation_entry(
    image: Image.Image,
    ocr: OcrResult,
    settings: Vision,
    expected_conversations: tuple[str, ...],
) -> ConversationListEntry | None:
    """Locate an exact allowlisted conversation in the left conversation list."""
    if not ocr.available or not expected_conversations:
        return None
    width, height = image.size
    allowed = {name.strip().casefold(): name.strip() for name in expected_conversations if name.strip()}
    matches = [
        line
        for line in ocr.lines
        if _inside(line, settings.conversation_list_area, width, height)
        and _allowed_conversation_for_list_text(line.text, allowed) is not None
    ]
    if not matches:
        return None
    line = min(matches, key=lambda item: (item.center_y, -item.confidence))
    normalized = _allowed_conversation_for_list_text(line.text, allowed)
    if normalized is None:
        return None
    return ConversationListEntry(normalized, int(line.center_x), int(line.center_y), line.confidence)


def _unread_badge_boxes(image: Image.Image) -> list[tuple[int, int, int, int]]:
    try:
        import cv2
    except ImportError:
        return []
    rgb = np.asarray(image.convert("RGB"))
    red = (
        (rgb[:, :, 0] > 190)
        & (rgb[:, :, 0] > rgb[:, :, 1] * 1.45)
        & (rgb[:, :, 0] > rgb[:, :, 2] * 1.35)
    )
    count, _, stats, _ = cv2.connectedComponentsWithStats(
        red.astype(np.uint8), connectivity=8
    )
    boxes: list[tuple[int, int, int, int]] = []
    for index in range(1, count):
        x, y, width, height, area = (int(value) for value in stats[index])
        if not (8 <= width <= 58 and 8 <= height <= 58 and 30 <= area <= 2200):
            continue
        aspect = width / max(1, height)
        fill = area / max(1, width * height)
        if 0.55 <= aspect <= 2.2 and fill >= 0.28:
            boxes.append((x, y, width, height))
    return boxes


def find_unread_allowed_conversation_entry(
    image: Image.Image,
    ocr: OcrResult,
    settings: Vision,
    expected_conversations: tuple[str, ...],
    exclude_conversations: tuple[str, ...] = (),
) -> ConversationListEntry | None:
    """Bind a red unread badge to an exact allowlisted conversation row."""
    if not ocr.available or not expected_conversations:
        return None
    width, height = image.size
    allowed = {
        name.strip().casefold(): name.strip()
        for name in expected_conversations
        if name.strip()
    }
    excluded = {name.strip().casefold() for name in exclude_conversations if name.strip()}
    lines = [
        line
        for line in ocr.lines
        if _inside(line, settings.conversation_list_area, width, height)
        and (matched := _allowed_conversation_for_list_text(line.text, allowed)) is not None
        and matched.casefold() not in excluded
    ]
    if not lines:
        return None
    area_left, area_top, area_right, area_bottom = settings.conversation_list_area
    badge_centers = [
        (x + badge_width / 2, y + badge_height / 2)
        for x, y, badge_width, badge_height in _unread_badge_boxes(image)
        if area_left * width <= x + badge_width / 2 <= area_right * width
        and area_top * height <= y + badge_height / 2 <= area_bottom * height
    ]
    matches: list[OcrLine] = []
    row_tolerance = settings.unread_badge_row_tolerance * height
    for line in lines:
        if any(
            badge_x <= line.left
            and abs(badge_y - line.center_y) <= row_tolerance
            for badge_x, badge_y in badge_centers
        ):
            matches.append(line)
    if not matches:
        return None
    line = min(matches, key=lambda item: (item.center_y, -item.confidence))
    normalized = _allowed_conversation_for_list_text(line.text, allowed)
    if normalized is None:
        return None
    return ConversationListEntry(
        normalized, int(line.center_x), int(line.center_y), line.confidence
    )


def find_messages_navigation_entry(
    image: Image.Image,
    ocr: OcrResult,
    settings: Vision,
) -> NavigationEntry | None:
    """Locate the fixed Messages navigation item without using a model."""
    if not ocr.available:
        return None
    width, height = image.size
    matches = [
        line for line in ocr.lines
        if _inside(line, settings.message_nav_area, width, height)
        and line.text.strip() == "消息"
    ]
    if not matches:
        return None
    line = max(matches, key=lambda item: item.confidence)
    return NavigationEntry("消息", int(line.center_x), int(line.center_y), line.confidence)


def count_unread_badges(image: Image.Image) -> int:
    minimum_x = int(image.width * 0.08)
    maximum_x = int(image.width * 0.28)
    return sum(
        minimum_x <= x + width / 2 <= maximum_x
        for x, _, width, _ in _unread_badge_boxes(image)
    )


def _latest_message(lines: list[OcrLine], width: int) -> list[OcrLine]:
    if not lines:
        return []
    ordered = sorted(lines, key=lambda line: (line.top, line.left))
    typical_height = max(12.0, float(np.median([max(1, line.bottom - line.top) for line in ordered])))
    block = [ordered[-1]]
    for line in reversed(ordered[:-1]):
        vertical_gap = block[0].top - line.bottom
        similar_edge = abs(line.left - min(item.left for item in block)) <= 0.12 * width
        # Lines inside one bubble are tightly packed. Sender labels and the
        # previous bubble have a visibly larger gap and must not be merged.
        if vertical_gap <= max(8.0, typical_height * 0.9) and similar_edge:
            block.insert(0, line)
        else:
            break
    return block


def _group_sender(
    lines: list[OcrLine],
    message: list[OcrLine],
    width: int,
    height: int,
) -> OcrLine | None:
    if not message:
        return None
    message_left = min(line.left for line in message)
    message_top = min(line.top for line in message)
    candidates = [
        line for line in lines
        if line.bottom <= message_top
        and 0 <= message_top - line.bottom <= 0.08 * height
        and abs(line.left - message_left) <= 0.08 * width
        and line.center_x <= 0.68 * width
        and _valid_title_text(line.text)
    ]
    return max(candidates, key=lambda line: line.bottom, default=None)


def inspect_local(
    image: Image.Image,
    ocr: OcrResult,
    settings: Vision,
    unread_badges: int | None = None,
    expected_conversations: tuple[str, ...] = (),
    chat_ocr: OcrResult | None = None,
    group_conversations: tuple[str, ...] = (),
) -> LocalInspection:
    width, height = image.size
    badges = count_unread_badges(image) if unread_badges is None else unread_badges
    if not ocr.available or not ocr.lines:
        return LocalInspection("uncertain", "", "", "", 0.0, None, None, "local_ocr_unavailable", badges)

    title_lines = [
        line for line in ocr.lines
        if _inside(line, settings.title_area, width, height) and _valid_title_text(line.text)
    ]
    if expected_conversations:
        allowed = {name.strip().casefold() for name in expected_conversations}
        title_lines = [line for line in title_lines if line.text.strip().casefold() in allowed]
    title = max(title_lines, key=lambda line: (line.confidence, len(line.text)), default=None)
    if title is None and any(marker in ocr.text for marker in _LOGIN_REQUIRED_MARKERS):
        confidence = max((line.confidence for line in ocr.lines), default=1.0)
        return LocalInspection("blocked", "", "", "", confidence, None, None, "wecom_login_required", badges)
    if title is None:
        reason = "allowed_conversation_title_not_found" if expected_conversations else "conversation_title_not_found"
        return LocalInspection("uncertain", "", "", "", 0.0, None, None, reason, badges)

    chat_source = chat_ocr.lines if chat_ocr is not None and chat_ocr.available else ocr.lines
    chat_lines = [line for line in chat_source if _inside(line, settings.chat_area, width, height)]
    latest = _latest_message(chat_lines, width)
    if not latest:
        return LocalInspection("no_new_message", title.text, "", "", title.confidence, int(width * settings.input_point[0]), int(height * settings.input_point[1]), "chat_area_empty", badges)

    message = "\n".join(line.text for line in latest).strip()
    message_confidence = sum(line.confidence for line in latest) / len(latest)
    left_ratio = min(line.left for line in latest) / width
    center_ratio = sum(line.center_x for line in latest) / len(latest) / width
    confidence = min(title.confidence, message_confidence)
    input_x, input_y = int(width * settings.input_point[0]), int(height * settings.input_point[1])

    if center_ratio <= settings.incoming_center_max and left_ratio < 0.55:
        groups = {name.strip().casefold() for name in group_conversations}
        if title.text.strip().casefold() in groups:
            sender = _group_sender(chat_lines, latest, width, height)
            if sender is None and chat_ocr is not None:
                # Small gray sender labels can disappear from the enlarged
                # regional OCR even when full-window OCR detected them.
                full_chat_lines = [
                    line for line in ocr.lines
                    if _inside(line, settings.chat_area, width, height)
                ]
                sender = _group_sender(full_chat_lines, latest, width, height)
            if sender is None:
                return LocalInspection(
                    "uncertain",
                    title.text,
                    "",
                    message,
                    confidence * 0.85,
                    input_x,
                    input_y,
                    "group_sender_requires_multimodal",
                    badges,
                )
            return LocalInspection(
                "new_message",
                title.text,
                sender.text,
                message,
                min(confidence, sender.confidence),
                input_x,
                input_y,
                "group_sender_bound_to_latest_bubble",
                badges,
            )
        return LocalInspection("new_message", title.text, "", message, confidence, input_x, input_y, "latest_bubble_left_aligned", badges)
    if center_ratio >= settings.outgoing_center_min or left_ratio >= 0.55:
        if badges:
            return LocalInspection("uncertain", title.text, "", "", confidence * 0.8, input_x, input_y, "unread_badge_outside_active_chat", badges)
        return LocalInspection("no_new_message", title.text, "", "", confidence, input_x, input_y, "latest_bubble_right_aligned", badges)
    return LocalInspection("uncertain", title.text, "", message, confidence * 0.75, input_x, input_y, "message_alignment_ambiguous", badges)
