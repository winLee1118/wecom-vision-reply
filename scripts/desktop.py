from __future__ import annotations

import ctypes
import math
import random
import time
from ctypes import wintypes
from dataclasses import dataclass

import psutil
import pyautogui
import pygetwindow
import pyperclip
from PIL import Image, ImageGrab

from config import Vision, Window


@dataclass(frozen=True)
class TargetWindow:
    handle: int
    left: int
    top: int
    width: int
    height: int
    title: str
    pid: int | None = None


def _user32():
    api = ctypes.windll.user32
    api.GetForegroundWindow.restype = wintypes.HWND
    api.SetForegroundWindow.argtypes = [wintypes.HWND]
    api.SetForegroundWindow.restype = wintypes.BOOL
    api.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
    api.ShowWindowAsync.restype = wintypes.BOOL
    api.IsIconic.argtypes = [wintypes.HWND]
    api.IsIconic.restype = wintypes.BOOL
    api.BringWindowToTop.argtypes = [wintypes.HWND]
    api.BringWindowToTop.restype = wintypes.BOOL
    api.SetFocus.argtypes = [wintypes.HWND]
    api.SetFocus.restype = wintypes.HWND
    api.SetActiveWindow.argtypes = [wintypes.HWND]
    api.SetActiveWindow.restype = wintypes.HWND
    api.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    api.GetWindowThreadProcessId.restype = wintypes.DWORD
    api.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    api.AttachThreadInput.restype = wintypes.BOOL
    api.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    api.SetWindowPos.restype = wintypes.BOOL
    api.WindowFromPoint.argtypes = [wintypes.POINT]
    api.WindowFromPoint.restype = wintypes.HWND
    api.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    api.GetAncestor.restype = wintypes.HWND
    return api


def _process_ids(names: tuple[str, ...]) -> set[int]:
    wanted = {name.casefold().removesuffix(".exe") for name in names}
    found: set[int] = set()
    for process in psutil.process_iter(["name"]):
        name = (process.info["name"] or "").casefold().removesuffix(".exe")
        if name in wanted:
            found.add(process.pid)
    return found


def _windows_for_pids(pids: set[int]) -> list[TargetWindow]:
    if not pids:
        return []
    user32 = _user32()
    results: list[TargetWindow] = []
    callback_type = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def collect(handle: int, _: int) -> bool:
        if not user32.IsWindowVisible(handle):
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(handle, ctypes.byref(pid))
        if pid.value not in pids:
            return True
        rect = wintypes.RECT()
        if not user32.GetWindowRect(handle, ctypes.byref(rect)):
            return True
        width, height = rect.right - rect.left, rect.bottom - rect.top
        if width < 400 or height < 300:
            return True
        length = user32.GetWindowTextLengthW(handle)
        text = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(handle, text, len(text))
        results.append(TargetWindow(int(handle), rect.left, rect.top, width, height, text.value, int(pid.value)))
        return True

    user32.EnumWindows(callback_type(collect), 0)
    return results


def find_window(settings: Window) -> TargetWindow:
    title_matches = [
        w for w in pygetwindow.getAllWindows()
        if settings.title_contains.casefold() in (w.title or "").casefold() and w.width > 400 and w.height > 300
    ]
    if title_matches:
        window = max(title_matches, key=lambda item: item.width * item.height)
        user32 = _user32()
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(wintypes.HWND(int(window._hWnd)), ctypes.byref(pid))
        return TargetWindow(
            int(window._hWnd), window.left, window.top, window.width, window.height,
            window.title, int(pid.value) if pid.value else None,
        )
    process_matches = _windows_for_pids(_process_ids(settings.process_names))
    if process_matches:
        return max(process_matches, key=lambda item: item.width * item.height)
    process_hint = ", ".join(settings.process_names)
    raise RuntimeError(f"No visible target window found by title or processes: {process_hint}")


def activate(target: TargetWindow) -> bool:
    """Best-effort foreground activation that respects Windows foreground-lock behavior."""
    user32 = _user32()
    hwnd = wintypes.HWND(target.handle)
    if not user32.IsWindow(hwnd):
        return False
    user32.ShowWindowAsync(hwnd, 9)  # SW_RESTORE
    current_thread = ctypes.windll.kernel32.GetCurrentThreadId()
    target_thread = user32.GetWindowThreadProcessId(hwnd, None)
    foreground = user32.GetForegroundWindow()
    foreground_thread = user32.GetWindowThreadProcessId(foreground, None) if foreground else 0
    attached_target = bool(target_thread and target_thread != current_thread and user32.AttachThreadInput(current_thread, target_thread, True))
    attached_foreground = bool(foreground_thread and foreground_thread != current_thread and user32.AttachThreadInput(current_thread, foreground_thread, True))
    try:
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        user32.SetActiveWindow(hwnd)
        user32.SetFocus(hwnd)
    finally:
        if attached_foreground:
            user32.AttachThreadInput(current_thread, foreground_thread, False)
        if attached_target:
            user32.AttachThreadInput(current_thread, target_thread, False)
    for _ in range(10):
        if int(user32.GetForegroundWindow() or 0) == target.handle:
            return True
        time.sleep(0.05)
    # Windows can reject SetForegroundWindow when another process owns the
    # foreground lock. A short, balanced Alt-key event grants this process a
    # legitimate foreground transition without typing into the target app.
    vk_menu = 0x12
    keyeventf_keyup = 0x0002
    user32.keybd_event(vk_menu, 0, 0, 0)
    try:
        user32.ShowWindowAsync(hwnd, 9)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        user32.SetActiveWindow(hwnd)
    finally:
        user32.keybd_event(vk_menu, 0, keyeventf_keyup, 0)
    for _ in range(10):
        if int(user32.GetForegroundWindow() or 0) == target.handle:
            return True
        time.sleep(0.05)
    switch = getattr(user32, "SwitchToThisWindow", None)
    if switch is not None:
        switch(hwnd, True)
        for _ in range(10):
            if int(user32.GetForegroundWindow() or 0) == target.handle:
                return True
            time.sleep(0.05)
    return False


def is_window_minimized(target: TargetWindow) -> bool:
    """Return true for a minimized window without trusting its stale geometry."""
    if target.left <= -30000 or target.top <= -30000:
        return True
    user32 = _user32()
    hwnd = wintypes.HWND(target.handle)
    return not bool(user32.IsWindow(hwnd)) or bool(user32.IsIconic(hwnd))


def prepare_window_for_input(target: TargetWindow, settings: Window) -> TargetWindow | None:
    """Restore a minimized target and refresh its coordinates before any input.

    A minimized Windows window commonly reports ``(-32000, -32000)``. Those
    coordinates must never reach PyAutoGUI because keyboard input could then
    affect whichever application is actually in the foreground.
    """
    if not is_window_minimized(target):
        return target
    if not activate(target):
        return None
    time.sleep(0.5)
    try:
        refreshed = find_window(settings)
    except RuntimeError:
        return None
    return None if is_window_minimized(refreshed) else refreshed


def capture(target: TargetWindow, settings: Window) -> Image.Image:
    """Capture the target window directly, including when another window overlaps it."""
    try:
        image = ImageGrab.grab(window=target.handle)
    except Exception:
        image = pyautogui.screenshot(region=(target.left, target.top, target.width, target.height))
    region = settings.watch_region
    if region:
        x, y, width, height = region
        if x < 0 or y < 0 or width <= 0 or height <= 0 or x + width > image.width or y + height > image.height:
            raise ValueError("watch_region must fit inside the captured target window")
        image = image.crop((x, y, x + width, y + height))
    return image


def _default_vision() -> Vision:
    return Vision()


def _jitter_point(x: int, y: int, radius: int) -> tuple[int, int]:
    if radius <= 0:
        return x, y
    angle = random.random() * 2 * math.pi
    distance = random.random() * radius
    return int(x + math.cos(angle) * distance), int(y + math.sin(angle) * distance)


def _humanized_move_to(screen_x: int, screen_y: int, duration: tuple[float, float]) -> None:
    start_x, start_y = pyautogui.position()
    segments = random.randint(2, 4)
    total = random.uniform(duration[0], duration[1])
    control_x = (start_x + screen_x) / 2 + random.randint(-90, 90)
    control_y = (start_y + screen_y) / 2 + random.randint(-90, 90)
    for i in range(1, segments + 1):
        t = i / segments
        x = int(
            (1 - t) ** 2 * start_x
            + 2 * (1 - t) * t * control_x
            + t ** 2 * screen_x
        )
        y = int(
            (1 - t) ** 2 * start_y
            + 2 * (1 - t) * t * control_y
            + t ** 2 * screen_y
        )
        pyautogui.moveTo(x, y, duration=total / segments, tween=pyautogui.easeInOutQuad)


def _humanized_click(screen_x: int, screen_y: int, click_duration: tuple[float, float]) -> bool:
    try:
        pyautogui.mouseDown(screen_x, screen_y)
        time.sleep(random.uniform(click_duration[0], click_duration[1]))
        pyautogui.mouseUp(screen_x, screen_y)
        return True
    except pyautogui.FailSafeException:
        return False


def _humanized_key_press(key: str, press_duration: tuple[float, float]) -> None:
    pyautogui.keyDown(key)
    time.sleep(random.uniform(press_duration[0], press_duration[1]))
    pyautogui.keyUp(key)


def _humanized_chord(modifier: str, key: str, press_duration: tuple[float, float]) -> None:
    pyautogui.keyDown(modifier)
    time.sleep(random.uniform(0.01, press_duration[1] * 0.4))
    pyautogui.keyDown(key)
    time.sleep(random.uniform(press_duration[0], press_duration[1]))
    pyautogui.keyUp(key)
    time.sleep(random.uniform(0.01, press_duration[1] * 0.4))
    pyautogui.keyUp(modifier)


def _is_typeable(text: str) -> bool:
    for character in text:
        if ord(character) >= 128 and character not in "\n\r\t":
            return False
    return True


def _humanized_typewrite(text: str, vision: Vision) -> None:
    for character in text:
        pyautogui.write(character)
        if character in "。，！？、；：.,!?;:\n\r ":
            time.sleep(random.uniform(vision.typing_pause[0], vision.typing_pause[1]))
        else:
            time.sleep(random.uniform(vision.typing_delay[0], vision.typing_delay[1]))


def _use_clipboard_for(text: str, strategy: str) -> bool:
    if strategy == "clipboard":
        return True
    if strategy == "typewrite":
        return False
    return not _is_typeable(text) or len(text) > 120


def click_window_point(target: TargetWindow, x: int, y: int, vision: Vision | None = None) -> bool:
    """Activate the exact target window, then click a window-relative point with human-like movement."""
    if vision is None:
        vision = _default_vision()
    if not (0 <= x < target.width and 0 <= y < target.height):
        raise ValueError("click coordinate outside the target window")
    screen_x, screen_y = _jitter_point(target.left + x, target.top + y, vision.input_jitter_radius)
    move_dur = vision.mouse_move_duration
    click_dur = vision.mouse_click_duration
    if activate(target):
        try:
            _humanized_move_to(screen_x, screen_y, move_dur)
            return _humanized_click(screen_x, screen_y, click_dur)
        except pyautogui.FailSafeException:
            pass

    # Foreground locking is common when launched by an IDE/agent. Temporarily
    # place only the already-validated target handle above other windows, then
    # verify the screen point resolves back to that same top-level window.
    user32 = _user32()
    hwnd = wintypes.HWND(target.handle)
    hwnd_topmost = wintypes.HWND(-1)
    hwnd_notopmost = wintypes.HWND(-2)
    swp_nomove = 0x0002
    swp_nosize = 0x0001
    swp_showwindow = 0x0040
    user32.SetWindowPos(hwnd, hwnd_topmost, 0, 0, 0, 0, swp_nomove | swp_nosize | swp_showwindow)
    try:
        time.sleep(0.15)
        point_window = user32.WindowFromPoint(wintypes.POINT(screen_x, screen_y))
        root_window = user32.GetAncestor(point_window, 2) if point_window else 0  # GA_ROOT
        if int(root_window or 0) != target.handle:
            return False
        try:
            _humanized_move_to(screen_x, screen_y, move_dur)
            return _humanized_click(screen_x, screen_y, click_dur)
        except pyautogui.FailSafeException:
            return False
    finally:
        user32.SetWindowPos(hwnd, hwnd_notopmost, 0, 0, 0, 0, swp_nomove | swp_nosize)


def navigate_window_point(target: TargetWindow, x: int, y: int, vision: Vision | None = None) -> bool:
    """Click for in-app navigation, with exact-HWND message fallback."""
    if click_window_point(target, x, y, vision=vision):
        return True
    return _post_window_click(target, x, y, vision)


def _post_window_click(target: TargetWindow, x: int, y: int, vision: Vision | None = None) -> bool:
    if not (0 <= x < target.width and 0 <= y < target.height):
        return False
    user32 = _user32()
    hwnd = wintypes.HWND(target.handle)
    if not user32.IsWindow(hwnd):
        return False
    lparam = ((y & 0xFFFF) << 16) | (x & 0xFFFF)
    move_dur = vision.mouse_move_duration if vision is not None else (0.12, 0.4)
    click_dur = vision.mouse_click_duration if vision is not None else (0.04, 0.12)
    user32.PostMessageW(hwnd, 0x0200, 0, lparam)  # WM_MOUSEMOVE
    time.sleep(random.uniform(move_dur[0] * 0.3, move_dur[1] * 0.5))
    user32.PostMessageW(hwnd, 0x0201, 0x0001, lparam)  # WM_LBUTTONDOWN
    time.sleep(random.uniform(click_dur[0], click_dur[1]))
    user32.PostMessageW(hwnd, 0x0202, 0, lparam)  # WM_LBUTTONUP
    return True


def _post_key_chord(target: TargetWindow, modifier: int, key: int) -> bool:
    user32 = _user32()
    hwnd = wintypes.HWND(target.handle)
    if not user32.IsWindow(hwnd):
        return False
    user32.PostMessageW(hwnd, 0x0100, modifier, 1)  # WM_KEYDOWN
    user32.PostMessageW(hwnd, 0x0100, key, 1)
    user32.PostMessageW(hwnd, 0x0101, key, 0xC0000001)  # WM_KEYUP
    user32.PostMessageW(hwnd, 0x0101, modifier, 0xC0000001)
    return True


def _post_key(target: TargetWindow, key: int) -> bool:
    user32 = _user32()
    hwnd = wintypes.HWND(target.handle)
    if not user32.IsWindow(hwnd):
        return False
    user32.PostMessageW(hwnd, 0x0100, key, 1)
    user32.PostMessageW(hwnd, 0x0101, key, 0xC0000001)
    return True


def _post_text(target: TargetWindow, text: str) -> bool:
    user32 = _user32()
    hwnd = wintypes.HWND(target.handle)
    if not user32.IsWindow(hwnd):
        return False
    for character in text:
        if character == "\n":
            if not _post_key(target, 0x0D):
                return False
        else:
            user32.PostMessageW(hwnd, 0x0102, ord(character), 1)  # WM_CHAR
    return True


def _clipboard_read() -> str | None:
    for _ in range(12):
        try:
            return pyperclip.paste()
        except pyperclip.PyperclipException:
            time.sleep(0.05)
    return None


def _clipboard_write(text: str) -> bool:
    for _ in range(12):
        try:
            pyperclip.copy(text)
            return True
        except pyperclip.PyperclipException:
            time.sleep(0.05)
    return False


def paste_text(target: TargetWindow, input_x: int, input_y: int, text: str, submit: bool, vision: Vision | None = None) -> bool:
    """Replace the input draft at the verified point with human-like timing; optionally press Enter."""
    if vision is None:
        vision = _default_vision()
    if is_window_minimized(target):
        return False
    previous_clipboard = _clipboard_read()
    clipboard_ready = _clipboard_write(text)
    use_clipboard = _use_clipboard_for(text, vision.typing_strategy)
    try:
        if click_window_point(target, input_x, input_y, vision=vision):
            time.sleep(random.uniform(vision.pre_input_delay[0], vision.pre_input_delay[1]))
            _humanized_chord("ctrl", "a", vision.mouse_click_duration)
            _humanized_key_press("backspace", vision.mouse_click_duration)
            time.sleep(random.uniform(vision.pre_input_delay[0], vision.pre_input_delay[1]))
            if use_clipboard:
                if not clipboard_ready:
                    return False
                _humanized_chord("ctrl", "v", vision.mouse_click_duration)
            else:
                _humanized_typewrite(text, vision)
            if submit:
                time.sleep(random.uniform(vision.submit_delay[0], vision.submit_delay[1]))
                _humanized_key_press("return", vision.mouse_click_duration)
            return True
        if not _post_window_click(target, input_x, input_y, vision):
            return False
        time.sleep(random.uniform(vision.pre_input_delay[0], vision.pre_input_delay[1]))
        if not _post_key_chord(target, 0x11, ord("A")) or not _post_key(target, 0x08):
            return False
        if use_clipboard:
            if not clipboard_ready:
                return False
            if not _post_key_chord(target, 0x11, ord("V")):  # VK_CONTROL + V
                return False
        elif not _post_text(target, text):
            return False
        if submit:
            time.sleep(random.uniform(vision.submit_delay[0], vision.submit_delay[1]))
            return _post_key(target, 0x0D)  # VK_RETURN
        return True
    finally:
        time.sleep(0.15)
        if clipboard_ready and previous_clipboard is not None:
            _clipboard_write(previous_clipboard)


def clear_input(target: TargetWindow, input_x: int, input_y: int, vision: Vision | None = None) -> bool:
    """Clear the current input box without submitting it using human-like timing."""
    if vision is None:
        vision = _default_vision()
    if click_window_point(target, input_x, input_y, vision=vision):
        time.sleep(random.uniform(vision.pre_input_delay[0], vision.pre_input_delay[1]))
        _humanized_chord("ctrl", "a", vision.mouse_click_duration)
        _humanized_key_press("backspace", vision.mouse_click_duration)
        return True
    if not _post_window_click(target, input_x, input_y, vision):
        return False
    time.sleep(random.uniform(vision.pre_input_delay[0], vision.pre_input_delay[1]))
    return _post_key_chord(target, 0x11, ord("A")) and _post_key(target, 0x08)


def send_text(target: TargetWindow, input_x: int, input_y: int, text: str, vision: Vision | None = None) -> None:
    if not (0 <= input_x < target.width and 0 <= input_y < target.height):
        raise ValueError("model supplied an input coordinate outside the target window")
    if not paste_text(target, input_x, input_y, text, submit=True, vision=vision):
        raise RuntimeError("Target window input could not be controlled")
