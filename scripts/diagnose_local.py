from __future__ import annotations

import argparse
import time
from pathlib import Path

from config import load_config
from desktop import activate, capture, find_window, navigate_window_point
from local_vision import find_allowed_conversation_entry, find_messages_navigation_entry, inspect_local
from ocr import OcrEngine


def main() -> int:
    parser = argparse.ArgumentParser(description="Local-only Enterprise WeChat window and OCR diagnostic")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--activate", action="store_true")
    parser.add_argument("--navigate", action="store_true", help="Locally click an exact allowlisted conversation and recapture; never calls an API")
    parser.add_argument("--save-screenshot", type=Path, help="Save the local window capture for visual calibration")
    parser.add_argument("--show-ocr-lines", action="store_true", help="Print OCR text, centers, and confidence")
    args = parser.parse_args()

    config = load_config(args.config)
    target = find_window(config.window)
    activated = activate(target) if args.activate else None
    image = capture(target, config.window)
    if args.save_screenshot:
        args.save_screenshot.parent.mkdir(parents=True, exist_ok=True)
        image.save(args.save_screenshot)
    engine = OcrEngine(config.ocr)
    ocr = engine.extract(image)
    chat_ocr = engine.extract_region(image, config.vision.chat_area, config.vision.chat_ocr_scale)
    group_conversations = tuple(rule.conversation for rule in config.scope.group_rules)
    local = inspect_local(
        image,
        ocr,
        config.vision,
        expected_conversations=config.scope.allowed_conversations,
        chat_ocr=chat_ocr,
        group_conversations=group_conversations,
    )
    entry = find_allowed_conversation_entry(image, ocr, config.vision, config.scope.allowed_conversations)
    messages_entry = find_messages_navigation_entry(image, ocr, config.vision)

    navigation_result = None
    if args.navigate and local.reason == "allowed_conversation_title_not_found":
        actions: list[str] = []
        if entry is None and messages_entry is not None:
            if navigate_window_point(target, messages_entry.x, messages_entry.y, config.vision):
                actions.append("opened_messages")
                time.sleep(config.vision.navigation_wait_seconds)
                image = capture(target, config.window)
                ocr = engine.extract(image)
                chat_ocr = engine.extract_region(image, config.vision.chat_area, config.vision.chat_ocr_scale)
                local = inspect_local(image, ocr, config.vision, expected_conversations=config.scope.allowed_conversations, chat_ocr=chat_ocr, group_conversations=group_conversations)
                entry = find_allowed_conversation_entry(image, ocr, config.vision, config.scope.allowed_conversations)
            else:
                navigation_result = "messages_navigation_failed"
        if entry is not None and navigation_result is None:
            if navigate_window_point(target, entry.x, entry.y, config.vision):
                actions.append("opened_allowed_conversation")
                time.sleep(config.vision.navigation_wait_seconds)
                image = capture(target, config.window)
                ocr = engine.extract(image)
                chat_ocr = engine.extract_region(image, config.vision.chat_area, config.vision.chat_ocr_scale)
                local = inspect_local(image, ocr, config.vision, expected_conversations=config.scope.allowed_conversations, chat_ocr=chat_ocr, group_conversations=group_conversations)
            else:
                navigation_result = "conversation_navigation_failed"
        if navigation_result is None:
            navigation_result = "+".join(actions) if actions else "candidate_not_found"
    elif args.navigate:
        navigation_result = "not_needed" if local.conversation else "candidate_not_found"

    print("window_found=True")
    print(f"window_pid={target.pid}")
    print(f"window_size={image.width}x{image.height}")
    print(f"activation_requested={args.activate}")
    print(f"window_activated={activated}")
    print(f"local_ocr_backend={ocr.backend}")
    print(f"local_ocr_available={ocr.available}")
    print(f"local_ocr_characters={len(ocr.text)}")
    print(f"local_chat_ocr_characters={len(chat_ocr.text)}")
    print(f"local_vision_state={local.state}")
    print(f"local_vision_confidence={local.confidence:.3f}")
    print(f"local_vision_reason={local.reason}")
    print(f"local_vision_unread_badges={local.unread_badges}")
    print(f"local_vision_message_characters={len(local.text)}")
    print(f"navigation_candidate={entry.conversation if entry else None}")
    print(f"navigation_point=({entry.x},{entry.y})" if entry else "navigation_point=None")
    print(f"messages_navigation_candidate={messages_entry.label if messages_entry else None}")
    print(f"navigation_result={navigation_result}")
    if args.save_screenshot:
        print(f"screenshot_saved={args.save_screenshot.resolve()}")
    if args.show_ocr_lines:
        for index, line in enumerate(ocr.lines, start=1):
            print(
                f"ocr_line[{index}] center=({line.center_x:.1f},{line.center_y:.1f}) "
                f"confidence={line.confidence:.3f} text={line.text!r}"
            )
        for index, line in enumerate(chat_ocr.lines, start=1):
            print(
                f"chat_ocr_line[{index}] center=({line.center_x:.1f},{line.center_y:.1f}) "
                f"confidence={line.confidence:.3f} text={line.text!r}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
