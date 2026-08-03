from __future__ import annotations

import argparse
import atexit
import json
import random
import sys
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image

from config import AppConfig, load_config
from desktop import (
    activate,
    capture,
    find_window,
    navigate_window_point,
    prepare_window_for_input,
    send_text,
)
from local_vision import (
    count_unread_badges,
    find_allowed_conversation_entry,
    find_messages_navigation_entry,
    find_unread_allowed_conversation_entry,
    inspect_local,
)
from mimo_client import MiMoClient
from ocr import OcrEngine
from policy import decide
from state import (
    AuditStore,
    ConversationContext,
    WatcherLock,
    normalize_visual_verification_text,
)


UTC = timezone.utc


@dataclass(frozen=True)
class ChangeDecision:
    changed: bool
    reason: str
    mean_delta: float = 0.0
    pixel_ratio: float = 0.0
    unread_badges: int = 0
    pending_frames: int = 0


class ChangeGate:
    def __init__(self, settings) -> None:
        self.settings = settings
        self.last: tuple[bytes, ...] | None = None
        self.last_badges: int | None = None
        self.pending_frames = 0
        self.last_scan_at = time.monotonic()
        self.last_heartbeat_at = time.monotonic()

    def _signature(self, image: Image.Image) -> tuple[bytes, ...]:
        width, height = image.size
        regions: list[bytes] = []
        for left, top, right, bottom in self.settings.change_regions:
            crop = image.crop((int(left * width), int(top * height), int(right * width), int(bottom * height)))
            regions.append(crop.convert("L").resize((96, 64)).tobytes())
        return tuple(regions)

    @staticmethod
    def _difference(current: tuple[bytes, ...], previous: tuple[bytes, ...], pixel_delta: int) -> tuple[float, float]:
        mean_values: list[float] = []
        ratio_values: list[float] = []
        for current_region, previous_region in zip(current, previous):
            deltas = [abs(a - b) for a, b in zip(current_region, previous_region)]
            mean_values.append(sum(deltas) / max(1, len(deltas)))
            ratio_values.append(sum(delta >= pixel_delta for delta in deltas) / max(1, len(deltas)))
        return max(mean_values, default=0.0), max(ratio_values, default=0.0)

    def check(self, image: Image.Image, unread_badges: int, force: bool = False) -> ChangeDecision:
        now = time.monotonic()
        current = self._signature(image)
        if self.last is None:
            self.last = current
            self.last_badges = unread_badges
            if force:
                self.last_scan_at = now
                return ChangeDecision(True, "forced_initial_scan", unread_badges=unread_badges)
            return ChangeDecision(False, "baseline", unread_badges=unread_badges)

        mean_delta, pixel_ratio = self._difference(current, self.last, self.settings.change_pixel_delta)
        badge_changed = self.last_badges is not None and unread_badges != self.last_badges
        interval_forced = now - self.last_scan_at >= self.settings.force_scan_interval_seconds
        if force or interval_forced:
            self.last = current
            self.last_badges = unread_badges
            self.pending_frames = 0
            self.last_scan_at = now
            return ChangeDecision(True, "forced_scan" if force else "periodic_scan", mean_delta, pixel_ratio, unread_badges)

        significant = badge_changed or mean_delta >= self.settings.change_mean_threshold or pixel_ratio >= self.settings.change_pixel_ratio
        if significant:
            self.pending_frames += 1
            if self.pending_frames >= self.settings.change_confirm_frames:
                reason = "unread_badge_changed" if badge_changed else "region_changed"
                self.last = current
                self.last_badges = unread_badges
                self.pending_frames = 0
                self.last_scan_at = now
                return ChangeDecision(True, reason, mean_delta, pixel_ratio, unread_badges)
        else:
            self.pending_frames = 0
        return ChangeDecision(False, "pending" if significant else "stable", mean_delta, pixel_ratio, unread_badges, self.pending_frames)

    def heartbeat_due(self) -> bool:
        now = time.monotonic()
        if now - self.last_heartbeat_at < self.settings.heartbeat_interval_seconds:
            return False
        self.last_heartbeat_at = now
        return True


def is_visually_verified(expected_reply: str, visible_text: str, prefix_length: int = 20) -> bool:
    """Accept a stable leading reply fragment when OCR misses later bubble text."""
    normalized_reply = normalize_visual_verification_text(expected_reply)
    normalized_visible = normalize_visual_verification_text(visible_text)
    if not normalized_reply or not normalized_visible:
        return False
    return normalized_reply[:max(1, prefix_length)] in normalized_visible


def log_event(config: AppConfig, **event: object) -> None:
    config.storage.event_log.parent.mkdir(parents=True, exist_ok=True)
    event["timestamp"] = datetime.now(UTC).isoformat()
    with config.storage.event_log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False) + "\n")


def prepare_reply_context(
    config: AppConfig,
    store: AuditStore,
    client: MiMoClient | None,
    conversation: str,
    current_event_key: str,
) -> ConversationContext:
    if not config.context.enabled:
        return ConversationContext()
    compaction = store.compaction_candidate(
        conversation,
        config.context.compact_after_messages,
        config.context.keep_recent_messages,
    )
    if compaction is not None and client is not None:
        try:
            summary = client.compact_context(
                conversation,
                compaction,
                config.context.summary_max_chars,
            )
            store.save_context_summary(
                conversation,
                summary,
                compaction.events[-1].id,
            )
            log_event(
                config,
                event="context_compacted",
                conversation=conversation,
                compacted_messages=len(compaction.events),
                summary_characters=len(summary),
            )
        except Exception as error:
            log_event(
                config,
                event="context_compaction_failed",
                conversation=conversation,
                error=type(error).__name__,
                detail=str(error),
            )
    return store.context_for(
        conversation,
        config.context.max_prompt_chars,
        exclude_event_key=current_event_key,
    )


def process_once(
    config: AppConfig,
    gate: ChangeGate,
    store: AuditStore,
    client: MiMoClient | None,
    ocr: OcrEngine,
    activate_first: bool = False,
    force_scan: bool = False,
    local_only: bool = False,
    local_template_reply: bool = False,
) -> str:
    target = find_window(config.window)
    if activate_first and not activate(target):
        log_event(config, event="activation_warning", window=target.title, pid=target.pid)
        print("Warning: target window was found but Windows refused foreground activation; continuing with direct window capture.", file=sys.stderr)
    image = capture(target, config.window)
    unread_badges = count_unread_badges(image)
    change = gate.check(image, unread_badges, force_scan)
    if not change.changed:
        if gate.heartbeat_due():
            log_event(config, event="heartbeat", change_reason=change.reason, mean_delta=round(change.mean_delta, 3), pixel_ratio=round(change.pixel_ratio, 5), unread_badges=unread_badges)
        return "no_visual_change"
    log_event(config, event="visual_change", reason=change.reason, mean_delta=round(change.mean_delta, 3), pixel_ratio=round(change.pixel_ratio, 5), unread_badges=unread_badges)
    ocr_result = ocr.extract(image)
    chat_ocr = ocr.extract_region(image, config.vision.chat_area, config.vision.chat_ocr_scale)
    log_event(config, event="ocr", backend=ocr_result.backend, available=ocr_result.available, characters=len(ocr_result.text), confidence=round(ocr_result.confidence, 3))
    group_conversations = tuple(rule.conversation for rule in config.scope.group_rules)
    local = inspect_local(
        image,
        ocr_result,
        config.vision,
        unread_badges,
        config.scope.allowed_conversations,
        chat_ocr,
        group_conversations,
    )
    may_switch_conversation = (
        local.state == "no_new_message"
        or local.reason in {
            "allowed_conversation_title_not_found",
            "unread_badge_outside_active_chat",
        }
    )
    if (
        config.vision.auto_open_unread_conversation
        and config.scope.allowed_conversations
        and may_switch_conversation
    ):
        excluded = (local.conversation,) if local.conversation else ()
        unread_entry = find_unread_allowed_conversation_entry(
            image,
            ocr_result,
            config.vision,
            config.scope.allowed_conversations,
            excluded,
        )
        if unread_entry is not None:
            log_event(
                config,
                event="unread_conversation_navigation",
                conversation=unread_entry.conversation,
                confidence=round(unread_entry.confidence, 3),
                action="click_unread_allowed_list_entry",
            )
            if not navigate_window_point(target, unread_entry.x, unread_entry.y, config.vision):
                log_event(
                    config,
                    event="no_action",
                    reason="unread_navigation_activation_failed",
                    conversation=unread_entry.conversation,
                )
                return "no_action:unread_navigation_activation_failed"
            time.sleep(config.vision.navigation_wait_seconds)
            image = capture(target, config.window)
            unread_badges = count_unread_badges(image)
            ocr_result = ocr.extract(image)
            chat_ocr = ocr.extract_region(
                image, config.vision.chat_area, config.vision.chat_ocr_scale
            )
            local = inspect_local(
                image,
                ocr_result,
                config.vision,
                unread_badges,
                config.scope.allowed_conversations,
                chat_ocr,
                group_conversations,
            )
            navigation_confirmed = (
                local.conversation.strip().casefold()
                == unread_entry.conversation.strip().casefold()
            )
            log_event(
                config,
                event="unread_conversation_navigation_result",
                conversation=local.conversation,
                expected_conversation=unread_entry.conversation,
                state=local.state,
                reason=local.reason,
                confidence=round(local.confidence, 3),
                confirmed=navigation_confirmed,
            )
            if not navigation_confirmed:
                return "no_action:unread_navigation_not_confirmed"
    if (
        local.reason == "allowed_conversation_title_not_found"
        and config.vision.auto_open_allowed_conversation
        and config.scope.allowed_conversations
    ):
        conversation_opened = False
        for _ in range(2):
            entry = find_allowed_conversation_entry(
                image, ocr_result, config.vision, config.scope.allowed_conversations
            )
            if entry is not None:
                log_event(
                    config,
                    event="conversation_navigation",
                    conversation=entry.conversation,
                    confidence=round(entry.confidence, 3),
                    action="click_allowed_list_entry",
                )
                if not navigate_window_point(target, entry.x, entry.y, config.vision):
                    log_event(config, event="no_action", reason="navigation_activation_failed", conversation=entry.conversation)
                    return "no_action:navigation_activation_failed"
                conversation_opened = True
            else:
                messages_entry = find_messages_navigation_entry(image, ocr_result, config.vision)
                if messages_entry is None:
                    break
                log_event(
                    config,
                    event="page_navigation",
                    destination=messages_entry.label,
                    confidence=round(messages_entry.confidence, 3),
                    action="click_messages_navigation",
                )
                if not navigate_window_point(target, messages_entry.x, messages_entry.y, config.vision):
                    log_event(config, event="no_action", reason="messages_navigation_failed")
                    return "no_action:messages_navigation_failed"
            time.sleep(config.vision.navigation_wait_seconds)
            image = capture(target, config.window)
            unread_badges = count_unread_badges(image)
            ocr_result = ocr.extract(image)
            chat_ocr = ocr.extract_region(image, config.vision.chat_area, config.vision.chat_ocr_scale)
            local = inspect_local(
                image,
                ocr_result,
                config.vision,
                unread_badges,
                config.scope.allowed_conversations,
                chat_ocr,
                group_conversations,
            )
            log_event(
                config,
                event="conversation_navigation_result",
                conversation=local.conversation,
                state=local.state,
                reason=local.reason,
                confidence=round(local.confidence, 3),
            )
            if conversation_opened or local.reason != "allowed_conversation_title_not_found":
                break
        if local.reason == "allowed_conversation_title_not_found":
            log_event(config, event="no_action", reason="allowed_conversation_not_visible")
            return "no_action:allowed_conversation_not_visible"
    locally_reliable = local.state != "uncertain" and local.confidence >= config.vision.local_confidence_threshold
    log_event(config, event="local_vision", state=local.state, reason=local.reason, confidence=round(local.confidence, 3), unread_badges=local.unread_badges, reliable=locally_reliable, message_characters=len(local.text))
    if local.state == "blocked":
        log_event(
            config,
            event="security_verification_blocked",
            reason=local.reason,
            unread_badges=local.unread_badges,
        )
        log_event(config, event="handoff", reason=local.reason)
        return f"handoff:{local.reason}"
    if local_only:
        if (
            config.context.enabled
            and local.state == "new_message"
            and local.conversation
            and local.text
        ):
            store.remember_recognition(
                local.conversation,
                local.sender,
                local.text,
                "local",
                local.confidence,
            )
        log_event(
            config,
            event="local_only_observation",
            state=local.state,
            reason=local.reason,
            conversation=local.conversation,
            confidence=round(local.confidence, 3),
            message_characters=len(local.text),
        )
        return f"local_only:{local.state}:{local.reason}"
    if locally_reliable:
        from mimo_client import IncomingMessage

        inspected = IncomingMessage(local.state, local.conversation, local.sender, local.text, local.confidence, local.input_x, local.input_y, "local")
    elif config.vision.multimodal_fallback and config.models.use_project_model:
        if client is None:
            log_event(config, event="no_action", reason="multimodal_client_disabled")
            return "no_action:multimodal_client_disabled"
        log_event(config, event="multimodal_fallback", reason=local.reason, local_confidence=round(local.confidence, 3))
        inspected = client.inspect_screen(image, ocr_result.text)
    elif not config.models.use_project_model:
        log_event(
            config,
            event="host_model_handoff",
            stage="screen_analysis",
            reason=local.reason,
            local_confidence=round(local.confidence, 3),
        )
        return "handoff:host_screen_analysis_required"
    else:
        log_event(config, event="no_action", reason="local_vision_uncertain_fallback_disabled", confidence=local.confidence)
        return "no_action:local_vision_uncertain"
    if inspected.state == "blocked":
        reason = inspected.validation_error or "wecom_login_required"
        log_event(config, event="handoff", reason=reason, model_state=inspected.state)
        return f"handoff:{reason}"
    if inspected.state != "new_message" or not inspected.conversation or not inspected.text:
        reason = inspected.validation_error or (
            "missing_conversation_and_text" if not inspected.conversation and not inspected.text
            else "missing_conversation" if not inspected.conversation
            else "missing_message_text" if not inspected.text
            else inspected.state
        )
        log_event(config, event="no_action", reason=reason, model_state=inspected.state, confidence=inspected.confidence, source=inspected.source)
        return f"no_action:{reason}"
    context_event_key = ""
    if config.context.enabled:
        context_event_key = store.remember_recognition(
            inspected.conversation,
            inspected.sender,
            inspected.text,
            inspected.source,
            inspected.confidence,
        )
    if store.seen(inspected.conversation, inspected.text):
        log_event(config, event="no_action", reason="duplicate", conversation=inspected.conversation)
        return "no_action:duplicate"
    retry_attempts = store.retry_attempts(inspected.conversation, inspected.text)
    if retry_attempts >= config.policy.max_retry_attempts:
        store.record(inspected.conversation, inspected.text, "retry_limit_reached", False)
        log_event(
            config,
            event="handoff",
            reason="retry_limit_reached",
            conversation=inspected.conversation,
            retry_attempts=retry_attempts,
        )
        return "handoff:retry_limit_reached"
    decision = decide(config, inspected.conversation, inspected.sender, inspected.text, inspected.confidence, store.sent_today())
    if not decision.allowed:
        store.record(inspected.conversation, inspected.text, decision.reason, False)
        log_event(config, event="handoff", reason=decision.reason, conversation=inspected.conversation)
        return f"handoff:{decision.reason}"
    reply_context = prepare_reply_context(
        config,
        store,
        client,
        inspected.conversation,
        context_event_key,
    )
    if local_template_reply:
        reply, reply_confidence = config.policy.handoff_message.strip(), 1.0
        if not reply:
            log_event(config, event="handoff", reason="local_template_empty", conversation=inspected.conversation)
            return "handoff:local_template_empty"
    else:
        if client is None:
            reason = "host_reply_required" if not config.models.use_project_model else "reply_client_disabled"
            log_event(config, event="host_model_handoff" if not config.models.use_project_model else "handoff", reason=reason, conversation=inspected.conversation)
            return f"handoff:{reason}"
        reply, reply_confidence = client.draft_reply(
            inspected.conversation,
            inspected.sender,
            inspected.text,
            reply_context,
        )
    if reply_confidence < config.policy.minimum_reply_confidence:
        store.record(inspected.conversation, inspected.text, "reply_confidence_too_low", False)
        log_event(config, event="handoff", reason="reply_confidence_too_low", conversation=inspected.conversation)
        return "handoff:reply_confidence_too_low"
    if config.policy.dry_run:
        store.record(inspected.conversation, inspected.text, "dry_run_draft", False)
        log_event(config, event="dry_run_draft", conversation=inspected.conversation, reply_characters=len(reply))
        return "dry_run_draft"
    if inspected.input_x is None or inspected.input_y is None:
        store.record(inspected.conversation, inspected.text, "input_box_not_found", False)
        log_event(config, event="handoff", reason="input_box_not_found", conversation=inspected.conversation)
        return "handoff:input_box_not_found"
    send_target = prepare_window_for_input(target, config.window)
    if send_target is None:
        store.record(inspected.conversation, inspected.text, "window_not_ready", False)
        log_event(
            config,
            event="handoff",
            reason="window_not_ready_for_input",
            conversation=inspected.conversation,
        )
        return "handoff:window_not_ready_for_input"
    send_input_x = int(inspected.input_x * send_target.width / max(1, target.width))
    send_input_y = int(inspected.input_y * send_target.height / max(1, target.height))
    if send_target != target:
        log_event(
            config,
            event="window_recovered_before_input",
            previous_left=target.left,
            previous_top=target.top,
            left=send_target.left,
            top=send_target.top,
        )
    log_event(
        config,
        event="pre_send",
        conversation=inspected.conversation,
        reply_text=reply,
        reply_characters=len(reply),
    )
    send_text(send_target, send_input_x, send_input_y, reply, config.vision)
    time.sleep(config.vision.send_verification_wait_seconds)
    post_send_image = capture(send_target, config.window)
    verification = ocr.extract_region(
        post_send_image,
        config.vision.chat_area,
        config.vision.chat_ocr_scale,
    )
    verified = is_visually_verified(reply, verification.text)
    verification_source = "local_ocr" if verified else "none"
    if not verified and not local_template_reply:
        if client is None:
            raise RuntimeError("reply verification client is disabled")
        verified = client.verify_outgoing(post_send_image, reply)
        verification_source = "multimodal" if verified else "unverified"
    log_event(
        config,
        event="send_verification",
        conversation=inspected.conversation,
        verified=verified,
        source=verification_source,
        retry_attempt=retry_attempts + 1,
    )
    decision_name = "sent_verified" if verified else "sent_unverified"
    store.record(inspected.conversation, inspected.text, decision_name, verified)
    if config.context.enabled:
        store.remember_reply(
            inspected.conversation,
            reply,
            context_event_key,
            (
                "local_template"
                if local_template_reply and verified
                else "mimo"
                if verified
                else "unverified"
            ),
        )
    log_event(config, event=decision_name, conversation=inspected.conversation)
    if not verified:
        log_event(
            config,
            event="handoff",
            reason="sent_unverified_requires_human",
            conversation=inspected.conversation,
        )
        return "handoff:sent_unverified_requires_human"
    return decision_name


def main() -> int:
    parser = argparse.ArgumentParser(description="Policy-controlled Enterprise WeChat visual reply watcher")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--once", action="store_true", help="Capture and analyze the current Enterprise WeChat window once")
    parser.add_argument("--activate", action="store_true", help="Restore and foreground the discovered Enterprise WeChat window before capture")
    parser.add_argument("--local-only", action="store_true", help="Never call MiMo or send; continuously test local capture/OCR/navigation")
    parser.add_argument("--local-template-reply", action="store_true", help="Never call MiMo; send the configured local handoff_message when local policy allows")
    parser.add_argument("--verbose", action="store_true", help="Print each watcher result to the terminal")
    args = parser.parse_args()
    if args.local_only and args.local_template_reply:
        raise ValueError("--local-only and --local-template-reply cannot be combined")
    config = load_config(args.config)
    if args.once and not config.policy.dry_run:
        config = replace(config, policy=replace(config.policy, dry_run=True))
        log_event(config, event="once_dry_run_override", reason="--once never sends messages")
    if args.local_only:
        config = replace(
            config,
            vision=replace(config.vision, multimodal_fallback=False),
            policy=replace(config.policy, dry_run=True),
        )
    if args.local_template_reply:
        config = replace(config, vision=replace(config.vision, multimodal_fallback=False))
    try:
        watcher_lock = WatcherLock(config.storage.audit_db)
    except RuntimeError as error:
        print(f"Watcher error: {error}", file=sys.stderr)
        return 2
    atexit.register(watcher_lock.close)
    store = AuditStore(config.storage.audit_db)
    atexit.register(store.close)
    client = (
        None
        if args.local_only or args.local_template_reply or not config.models.use_project_model
        else MiMoClient(config)
    )
    ocr = OcrEngine(config.ocr)
    gate = ChangeGate(config.window)
    activate_next = args.activate
    force_scan_next = True
    blocked_scans = 0
    while True:
        sleep_seconds: float | None = None
        try:
            result = process_once(
                config,
                gate,
                store,
                client,
                ocr,
                activate_next,
                args.once or force_scan_next,
                args.local_only,
                args.local_template_reply,
            )
            activate_next = False
            force_scan_next = False
            if result == "handoff:wecom_login_required":
                blocked_scans += 1
                log_event(
                    config,
                    event="security_verification_waiting",
                    consecutive_scans=blocked_scans,
                    max_consecutive_scans=config.window.max_consecutive_blocked_scans,
                )
                if blocked_scans >= config.window.max_consecutive_blocked_scans:
                    log_event(
                        config,
                        event="security_verification_stop",
                        reason="max_consecutive_blocked_scans_reached",
                        consecutive_scans=blocked_scans,
                    )
                    print(
                        "Watcher stopped: complete Enterprise WeChat security verification, then restart the watcher.",
                        file=sys.stderr,
                    )
                    return 3
                force_scan_next = True
                sleep_seconds = config.window.blocked_scan_interval_seconds
            elif blocked_scans:
                log_event(
                    config,
                    event="security_verification_resolved",
                    blocked_scans=blocked_scans,
                )
                blocked_scans = 0
            if args.once or args.verbose:
                print(f"watcher_result={result}", flush=True)
        except Exception as error:
            activate_next = False
            force_scan_next = False
            log_event(config, event="error", error=type(error).__name__, detail=str(error))
            print(f"Watcher error: {error}", file=sys.stderr)
            if args.once:
                return 1
        if args.once:
            return 0
        if sleep_seconds is None:
            jitter = random.uniform(-config.window.monitor_interval_jitter, config.window.monitor_interval_jitter)
            sleep_seconds = max(0.0, config.window.monitor_interval_seconds + jitter)
        time.sleep(sleep_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
