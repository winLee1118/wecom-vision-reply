from __future__ import annotations

import argparse
import time
from pathlib import Path

from config import load_config
from desktop import capture, clear_input, find_window, paste_text
from ocr import OcrEngine


def main() -> int:
    parser = argparse.ArgumentParser(description="Write, verify, and clear Enterprise WeChat input without sending")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--text", default="本地输入验证")
    parser.add_argument("--save-screenshot", type=Path)
    args = parser.parse_args()

    config = load_config(args.config)
    target = find_window(config.window)
    input_x = int(target.width * config.vision.input_point[0])
    input_y = int(target.height * config.vision.input_point[1])
    written = False
    verified = False
    cleared = False
    try:
        written = paste_text(target, input_x, input_y, args.text, submit=False, vision=config.vision)
        time.sleep(0.8)
        image = capture(target, config.window)
        if args.save_screenshot:
            args.save_screenshot.parent.mkdir(parents=True, exist_ok=True)
            image.save(args.save_screenshot)
        input_area = (0.32, 0.64, 0.98, 0.96)
        result = OcrEngine(config.ocr).extract_region(image, input_area, 2.0)
        verified = args.text in result.text
    finally:
        cleared = clear_input(target, input_x, input_y, vision=config.vision)
    print(f"input_written={written}")
    print(f"input_verified={verified}")
    print(f"input_cleared={cleared}")
    return 0 if written and verified and cleared else 1


if __name__ == "__main__":
    raise SystemExit(main())
