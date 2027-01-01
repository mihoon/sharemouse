"""Windows Low-Level Mouse & Keyboard Hook for ShareMouse.

Features:
- Detects screen edge crossing (left / right / top / bottom) to seamlessly switch
  PC cursor & keyboard into Smartphone Control Mode.
- Global toggle hotkey: Ctrl + Alt + S (works in both PC and Phone modes).
- Safety escape: pressing Esc twice quickly in Phone mode returns control to PC.
- While in Phone mode: suppresses mouse & keyboard events on Windows, locks the
  PC cursor at a neutral center anchor, computes exact relative (dx, dy) deltas,
  and forwards mouse buttons, wheel, and keyboard events to the smartphone.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import threading
import time
from typing import Callable

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# 64-bit safe Win32 types
LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
ULONG_PTR = ctypes.c_size_t

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14

WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MOUSEWHEEL = 0x020A

WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105

VK_LBUTTON = 0x01
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12  # Alt
VK_CAPITAL = 0x14  # Caps Lock
VK_HANGUL = 0x15  # Hangul / Han-Eng key
VK_ESCAPE = 0x1B
VK_S = 0x53
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_LMENU = 0xA4
VK_RMENU = 0xA5  # Right Alt

SHIFT_VKS = {VK_SHIFT, VK_LSHIFT, VK_RSHIFT}
CTRL_VKS = {VK_CONTROL, VK_LCONTROL, VK_RCONTROL}
# Exclude VK_RMENU (0xA5) from ALT_VKS because Korean 106 keyboards use Right Alt as Han/Eng
# and may not emit a matching key-up, which would leave `alt` stuck True!
ALT_VKS = {VK_MENU, VK_LMENU}
MODIFIER_VKS = SHIFT_VKS | CTRL_VKS | ALT_VKS
LLKHF_ALTDOWN = 0x20

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
SM_CXSCREEN = 0
SM_CYSCREEN = 1

LLMHF_INJECTED = 0x00000001


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", POINT),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)

kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wintypes.DWORD

user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, WPARAM, LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, WPARAM, LPARAM]
user32.PostThreadMessageW.restype = wintypes.BOOL
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.GetKeyState.argtypes = [ctypes.c_int]
user32.GetKeyState.restype = ctypes.c_short
user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user32.SetCursorPos.restype = wintypes.BOOL
user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.GetKeyboardState.argtypes = [ctypes.POINTER(ctypes.c_ubyte)]
user32.GetKeyboardState.restype = wintypes.BOOL
user32.ToUnicode.argtypes = [
    wintypes.UINT,
    wintypes.UINT,
    ctypes.POINTER(ctypes.c_ubyte),
    wintypes.LPWSTR,
    ctypes.c_int,
    wintypes.UINT,
]
user32.ToUnicode.restype = ctypes.c_int

WM_QUIT = 0x0012


class InputHookEngine:
    """Captures PC mouse & keyboard when switched to smartphone mode."""

    def __init__(
        self,
        on_event: Callable[[dict], None],
        on_mode_changed: Callable[[bool], None],
        can_switch_to_phone: Callable[[], bool],
        on_edge_drag: Callable[[], None] | None = None,
    ) -> None:
        self._on_event = on_event
        self._on_mode_changed = on_mode_changed
        self._can_switch = can_switch_to_phone
        self._on_edge_drag = on_edge_drag

        self._phone_mode = False
        self._edge = "right"  # "left" | "right" | "top" | "bottom" | "none"
        self._sensitivity = 1.35
        self._wheel_scroll_pct = 12
        self._edge_switch_enabled = True

        self._thread: threading.Thread | None = None
        self._thread_id: int = 0
        self._mouse_hook = None
        self._kbd_hook = None
        self._mouse_proc = None
        self._kbd_proc = None

        self._anchor_x = 600
        self._anchor_y = 400
        self._rem_dx = 0.0
        self._rem_dy = 0.0
        self._last_esc_time = 0.0
        self._last_switch_time = 0.0
        self._edge_push_count = 0
        self._held_modifiers: set[int] = set()

    @property
    def phone_mode(self) -> bool:
        return self._phone_mode

    def set_edge(self, edge: str) -> None:
        if edge in ("left", "right", "top", "bottom", "none"):
            self._edge = edge
            self._edge_switch_enabled = edge != "none"

    def set_sensitivity(self, value: float) -> None:
        self._sensitivity = max(0.3, min(4.0, float(value)))

    def set_wheel_scroll_pct(self, pct: int) -> None:
        self._wheel_scroll_pct = max(3, min(45, int(pct)))

    def set_phone_mode(self, active: bool, return_y_ratio: float | None = None) -> None:
        if active and not self._can_switch():
            return
        if self._phone_mode == active:
            return

        self._phone_mode = active
        self._last_switch_time = time.monotonic()
        self._edge_push_count = 0
        self._rem_dx = 0.0
        self._rem_dy = 0.0
        self._held_modifiers.clear()

        if active:
            # Lock cursor to center of primary screen and read back exact physical coords
            cx = user32.GetSystemMetrics(SM_CXSCREEN) // 2
            cy = user32.GetSystemMetrics(SM_CYSCREEN) // 2
            user32.SetCursorPos(cx, cy)
            pt = POINT()
            if user32.GetCursorPos(ctypes.byref(pt)):
                self._anchor_x = int(pt.x)
                self._anchor_y = int(pt.y)
            else:
                self._anchor_x = cx
                self._anchor_y = cy
        else:
            # Place cursor slightly inside the entry edge so it doesn't immediately re-trigger
            vx = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
            vy = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
            vw = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
            vh = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
            ratio = 0.5 if return_y_ratio is None else max(0.05, min(0.95, return_y_ratio))

            if self._edge == "right":
                user32.SetCursorPos(vx + vw - 24, int(vy + vh * ratio))
            elif self._edge == "left":
                user32.SetCursorPos(vx + 24, int(vy + vh * ratio))
            elif self._edge == "top":
                user32.SetCursorPos(int(vx + vw * ratio), vy + 24)
            elif self._edge == "bottom":
                user32.SetCursorPos(int(vx + vw * ratio), vy + vh - 24)

        self._on_mode_changed(active)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._hook_loop, daemon=True, name="Win32InputHook")
        self._thread.start()

    def stop(self) -> None:
        self._phone_mode = False
        if self._thread_id:
            user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None
        self._thread_id = 0

    def _is_key_down(self, vk: int) -> bool:
        return bool(user32.GetAsyncKeyState(vk) & 0x8000)

    def _is_caps_lock_on(self) -> bool:
        return bool(user32.GetKeyState(VK_CAPITAL) & 0x0001)

    def _translate_char(self, vk: int, scan: int, shift: bool) -> str:
        # Never translate non-printable control / navigation / function keys
        if vk in (0x08, 0x09, 0x0D, 0x1B, 0x15, 0xA5) or (0x70 <= vk <= 0x87):
            return ""

        # 100% deterministic direct VK -> US-QWERTY mapping (avoids Windows Korean IME /
        # ToUnicode dead-key corruption in background WH_KEYBOARD_LL threads)
        if 0x41 <= vk <= 0x5A:
            upper = shift ^ self._is_caps_lock_on()
            return chr(vk if upper else vk + 32)
        if 0x30 <= vk <= 0x39:
            shifted_digits = ")!@#$%^&*("
            return shifted_digits[vk - 0x30] if shift else chr(vk)
        if 0x60 <= vk <= 0x69:  # Numpad 0-9
            return chr(ord("0") + (vk - 0x60))
        numpad_ops = {
            0x6A: "*",
            0x6B: "+",
            0x6D: "-",
            0x6E: ".",
            0x6F: "/",
        }
        if vk in numpad_ops:
            return numpad_ops[vk]
        if vk == 0x20:
            return " "
        oem_map = {
            0xBA: (";", ":"),
            0xBB: ("=", "+"),
            0xBC: (",", "<"),
            0xBD: ("-", "_"),
            0xBE: (".", ">"),
            0xBF: ("/", "?"),
            0xC0: ("`", "~"),
            0xDB: ("[", "{"),
            0xDC: ("\\", "|"),
            0xDD: ("]", "}"),
            0xDE: ("'", '"'),
        }
        if vk in oem_map:
            return oem_map[vk][1] if shift else oem_map[vk][0]
        return ""

    def _check_edge_crossing(self, x: int, y: int) -> bool:
        if not self._edge_switch_enabled or not self._can_switch():
            return False
        if time.monotonic() - self._last_switch_time < 0.35:
            return False

        vx = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
        vy = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
        vw = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
        vh = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)

        hit = False
        if self._edge == "right" and x >= vx + vw - 2:
            hit = True
        elif self._edge == "left" and x <= vx + 1:
            hit = True
        elif self._edge == "top" and y <= vy + 1:
            hit = True
        elif self._edge == "bottom" and y >= vy + vh - 2:
            hit = True

        if hit:
            self._edge_push_count += 1
            if self._edge_push_count >= 3:
                self._edge_push_count = 0
                return True
        else:
            self._edge_push_count = 0
        return False

    def _hook_loop(self) -> None:
        self._thread_id = kernel32.GetCurrentThreadId()

        def low_level_mouse_proc(n_code: int, w_param: int, l_param: int) -> int:
            if n_code >= 0:
                info = ctypes.cast(l_param, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                if info.flags & LLMHF_INJECTED:
                    return user32.CallNextHookEx(self._mouse_hook, n_code, w_param, l_param)

                if not self._phone_mode:
                    if w_param == WM_MOUSEMOVE and self._check_edge_crossing(info.pt.x, info.pt.y):
                        if self._is_key_down(VK_LBUTTON):
                            # User is dragging with left button held down -> check for Explorer file drag!
                            self._last_switch_time = time.monotonic()
                            if self._on_edge_drag:
                                self._on_edge_drag()
                            return user32.CallNextHookEx(self._mouse_hook, n_code, w_param, l_param)
                        self.set_phone_mode(True)
                        return 1
                    return user32.CallNextHookEx(self._mouse_hook, n_code, w_param, l_param)

                # Phone Control Mode: intercept & suppress Windows mouse events
                if w_param == WM_MOUSEMOVE:
                    dx = info.pt.x - self._anchor_x
                    dy = info.pt.y - self._anchor_y
                    if dx != 0 or dy != 0:
                        fx = dx * self._sensitivity + self._rem_dx
                        fy = dy * self._sensitivity + self._rem_dy
                        scaled_dx = int(fx)
                        scaled_dy = int(fy)
                        self._rem_dx = fx - scaled_dx
                        self._rem_dy = fy - scaled_dy
                        if scaled_dx != 0 or scaled_dy != 0:
                            self._on_event({"type": "mouse_move", "dx": scaled_dx, "dy": scaled_dy})
                    return 1
                elif w_param == WM_LBUTTONDOWN:
                    self._on_event({"type": "mouse_btn", "button": "left", "action": "down"})
                    return 1
                elif w_param == WM_LBUTTONUP:
                    self._on_event({"type": "mouse_btn", "button": "left", "action": "up"})
                    return 1
                elif w_param == WM_RBUTTONDOWN:
                    self._on_event({"type": "mouse_btn", "button": "right", "action": "down"})
                    return 1
                elif w_param == WM_RBUTTONUP:
                    self._on_event({"type": "mouse_btn", "button": "right", "action": "up"})
                    return 1
                elif w_param == WM_MBUTTONDOWN:
                    self._on_event({"type": "mouse_btn", "button": "middle", "action": "down"})
                    return 1
                elif w_param == WM_MBUTTONUP:
                    self._on_event({"type": "mouse_btn", "button": "middle", "action": "up"})
                    return 1
                elif w_param == WM_MOUSEWHEEL:
                    delta = ctypes.c_short(info.mouseData >> 16).value
                    self._on_event(
                        {
                            "type": "mouse_wheel",
                            "delta": int(delta),
                            "scroll_pct": self._wheel_scroll_pct,
                            "scale": round(self._wheel_scroll_pct / 12.0, 2),
                        }
                    )
                    return 1

            return user32.CallNextHookEx(self._mouse_hook, n_code, w_param, l_param)

        def low_level_kbd_proc(n_code: int, w_param: int, l_param: int) -> int:
            if n_code >= 0:
                info = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                vk = int(info.vkCode)
                scan = int(info.scanCode)
                is_down = w_param in (WM_KEYDOWN, WM_SYSKEYDOWN)
                is_up = w_param in (WM_KEYUP, WM_SYSKEYUP)

                # Track modifier keys directly inside the LL hook because suppressing
                # modifier keydown with `return 1` prevents GetAsyncKeyState from updating!
                if vk in MODIFIER_VKS:
                    if is_down:
                        self._held_modifiers.add(vk)
                    elif is_up:
                        self._held_modifiers.discard(vk)

                ctrl = bool(self._held_modifiers & CTRL_VKS) or self._is_key_down(VK_CONTROL)
                alt = (
                    bool(self._held_modifiers & ALT_VKS)
                    or bool(info.flags & LLKHF_ALTDOWN)
                    or self._is_key_down(VK_MENU)
                )
                shift = bool(self._held_modifiers & SHIFT_VKS) or self._is_key_down(VK_SHIFT)

                # Global toggle hotkey: Ctrl + Alt + S
                if is_down and vk == VK_S and ctrl and alt:
                    self.set_phone_mode(not self._phone_mode)
                    return 1

                if not self._phone_mode:
                    return user32.CallNextHookEx(self._kbd_hook, n_code, w_param, l_param)

                # Do not forward bare modifier key events (except Right Alt / Hangul if needed)
                if vk in (VK_SHIFT, VK_LSHIFT, VK_RSHIFT, VK_CONTROL, VK_LCONTROL, VK_RCONTROL, VK_MENU, VK_LMENU):
                    return 1

                # Safety exit: double-tap Esc within 0.45s
                if is_down and vk == VK_ESCAPE:
                    now = time.monotonic()
                    if now - self._last_esc_time < 0.45:
                        self._last_esc_time = 0.0
                        self.set_phone_mode(False)
                        return 1
                    self._last_esc_time = now

                if is_down or is_up:
                    text = ""
                    if is_down and not ctrl and not alt:
                        text = self._translate_char(vk, scan, shift)
                    self._on_event(
                        {
                            "type": "key",
                            "code": vk,
                            "action": "down" if is_down else "up",
                            "text": text,
                            "ctrl": ctrl,
                            "shift": shift,
                            "alt": alt,
                        }
                    )
                    return 1

            return user32.CallNextHookEx(self._kbd_hook, n_code, w_param, l_param)

        self._mouse_proc = HOOKPROC(low_level_mouse_proc)
        self._kbd_proc = HOOKPROC(low_level_kbd_proc)

        # For WH_MOUSE_LL / WH_KEYBOARD_LL, hMod=None (0) is valid and avoids 64-bit handle issues
        self._mouse_hook = user32.SetWindowsHookExW(WH_MOUSE_LL, self._mouse_proc, None, 0)
        self._kbd_hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._kbd_proc, None, 0)

        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        if self._mouse_hook:
            user32.UnhookWindowsHookEx(self._mouse_hook)
            self._mouse_hook = None
        if self._kbd_hook:
            user32.UnhookWindowsHookEx(self._kbd_hook)
            self._kbd_hook = None
