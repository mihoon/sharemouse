package com.sharemouse.agent;

import android.graphics.Point;
import android.hardware.input.InputManager;
import android.os.Build;
import android.os.IBinder;
import android.os.SystemClock;
import android.view.InputDevice;
import android.view.InputEvent;
import android.view.KeyCharacterMap;
import android.view.KeyEvent;
import android.view.MotionEvent;

import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.io.OutputStreamWriter;
import java.lang.reflect.Method;
import java.net.InetSocketAddress;
import java.net.Socket;

/**
 * Zero-Accessibility Android System Input Agent (launched via `adb shell app_process`).
 *
 * Uses Android's InputManager.injectInputEvent() with SOURCE_MOUSE and SOURCE_KEYBOARD,
 * displaying the real Android OS mouse cursor and injecting hardware-level keyboard events
 * across all apps with NO AccessibilityService and NO root required.
 */
public final class AgentMain {

    private static final int INJECT_INPUT_EVENT_MODE_ASYNC = 0;

    private static Object inputManager;
    private static Method injectInputEventMethod;

    private static int screenW = 1080;
    private static int screenH = 2400;
    private static float cursorX = 540f;
    private static float cursorY = 1200f;
    private static boolean controlActive = false;
    private static String pcEdge = "right";
    private static boolean leftPressed = false;
    private static long leftDownTime = 0L;
    private static int edgeReturnPush = 0;

    private static OutputStreamWriter writer;
    private static final Object WRITE_LOCK = new Object();

    public static void main(String[] args) {
        String host = args.length >= 1 ? args[0] : "127.0.0.1";
        int port = args.length >= 2 ? Integer.parseInt(args[1]) : 27183;
        String transport = args.length >= 3 ? args[2] : "usb";

        try {
            initInputManager();
            queryDisplaySize();
            System.out.println("[ShareMouseAgent] Ready: " + screenW + "x" + screenH
                    + " -> " + host + ":" + port + " (" + transport + ")");
            runClientLoop(host, port, transport);
        } catch (Throwable t) {
            System.err.println("[ShareMouseAgent] Fatal: " + t);
            t.printStackTrace(System.err);
            System.exit(1);
        }
    }

    private static void initInputManager() throws Exception {
        // Android 14+ uses InputManagerGlobal; older versions use InputManager.getInstance()
        try {
            Class<?> globalCls = Class.forName("android.hardware.input.InputManagerGlobal");
            Method getInstance = globalCls.getDeclaredMethod("getInstance");
            inputManager = getInstance.invoke(null);
            injectInputEventMethod = globalCls.getMethod("injectInputEvent", InputEvent.class, int.class);
            return;
        } catch (Throwable ignored) {
        }

        Method getInstance = InputManager.class.getDeclaredMethod("getInstance");
        inputManager = getInstance.invoke(null);
        injectInputEventMethod = InputManager.class.getMethod("injectInputEvent", InputEvent.class, int.class);
    }

    private static void queryDisplaySize() {
        try {
            Class<?> smCls = Class.forName("android.os.ServiceManager");
            Method getService = smCls.getDeclaredMethod("getService", String.class);
            IBinder binder = (IBinder) getService.invoke(null, "window");
            Class<?> stubCls = Class.forName("android.view.IWindowManager$Stub");
            Method asInterface = stubCls.getDeclaredMethod("asInterface", IBinder.class);
            Object wm = asInterface.invoke(null, binder);
            Point pt = new Point();
            Method getBaseSize = wm.getClass().getMethod("getBaseDisplaySize", int.class, Point.class);
            getBaseSize.invoke(wm, 0, pt);
            if (pt.x > 0 && pt.y > 0) {
                screenW = pt.x;
                screenH = pt.y;
                cursorX = screenW / 2f;
                cursorY = screenH / 2f;
            }
        } catch (Throwable ignored) {
            // Keep default 1080x2400
        }
    }

    private static void inject(InputEvent event) {
        try {
            injectInputEventMethod.invoke(inputManager, event, INJECT_INPUT_EVENT_MODE_ASYNC);
        } catch (Throwable ignored) {
        }
    }

    private static void sendJson(JSONObject obj) {
        synchronized (WRITE_LOCK) {
            if (writer == null) return;
            try {
                writer.write(obj.toString() + "\n");
                writer.flush();
            } catch (Throwable ignored) {
            }
        }
    }

    private static void runClientLoop(String host, int port, String transport) throws Exception {
        Socket socket = new Socket();
        socket.setTcpNoDelay(true);
        socket.connect(new InetSocketAddress(host, port), 5000);

        synchronized (WRITE_LOCK) {
            writer = new OutputStreamWriter(socket.getOutputStream(), "UTF-8");
        }
        BufferedReader reader = new BufferedReader(new InputStreamReader(socket.getInputStream(), "UTF-8"));

        JSONObject hello = new JSONObject();
        hello.put("type", "hello");
        hello.put("role", "phone");
        hello.put("name", (Build.MODEL != null ? Build.MODEL : "Android") + " (ADB 네이티브)");
        hello.put("transport", transport);
        hello.put("width", screenW);
        hello.put("height", screenH);
        sendJson(hello);

        String line;
        while ((line = reader.readLine()) != null) {
            line = line.trim();
            if (line.isEmpty()) continue;
            try {
                JSONObject msg = new JSONObject(line);
                handleMessage(msg);
            } catch (Throwable ignored) {
            }
        }
        socket.close();
    }

    private static void handleMessage(JSONObject msg) throws Exception {
        String type = msg.optString("type", "");
        switch (type) {
            case "mode":
                controlActive = msg.optBoolean("active", false);
                pcEdge = msg.optString("edge", "right");
                edgeReturnPush = 0;
                leftPressed = false;
                if (controlActive) {
                    queryDisplaySize();
                    if ("right".equals(pcEdge)) cursorX = 24f;
                    else if ("left".equals(pcEdge)) cursorX = screenW - 24f;
                    else cursorX = screenW / 2f;

                    if ("bottom".equals(pcEdge)) cursorY = 24f;
                    else if ("top".equals(pcEdge)) cursorY = screenH - 24f;
                    else cursorY = screenH / 2f;

                    injectMouseMotion(MotionEvent.ACTION_HOVER_MOVE, 0, 0f);
                }
                break;

            case "mouse_move":
                if (!controlActive) return;
                int dx = msg.optInt("dx", 0);
                int dy = msg.optInt("dy", 0);
                float nextX = cursorX + dx;
                float nextY = cursorY + dy;

                if (!leftPressed && shouldReturnToPc(nextX, nextY)) {
                    edgeReturnPush++;
                    if (edgeReturnPush >= 3) {
                        edgeReturnPush = 0;
                        controlActive = false;
                        double ratio = ("left".equals(pcEdge) || "right".equals(pcEdge))
                                ? clamp(cursorY / screenH, 0.05f, 0.95f)
                                : clamp(cursorX / screenW, 0.05f, 0.95f);
                        JSONObject ret = new JSONObject();
                        ret.put("type", "edge_return");
                        ret.put("y_ratio", ratio);
                        sendJson(ret);
                        return;
                    }
                } else {
                    edgeReturnPush = 0;
                }

                cursorX = clamp(nextX, 0f, screenW - 1f);
                cursorY = clamp(nextY, 0f, screenH - 1f);

                if (leftPressed) {
                    injectMouseMotion(MotionEvent.ACTION_MOVE, MotionEvent.BUTTON_PRIMARY, 0f);
                } else {
                    injectMouseMotion(MotionEvent.ACTION_HOVER_MOVE, 0, 0f);
                }
                break;

            case "mouse_btn":
                if (!controlActive) return;
                String button = msg.optString("button", "left");
                String action = msg.optString("action", "");
                if ("left".equals(button)) {
                    if ("down".equals(action)) {
                        leftPressed = true;
                        leftDownTime = SystemClock.uptimeMillis();
                        injectMouseMotion(MotionEvent.ACTION_DOWN, MotionEvent.BUTTON_PRIMARY, 0f);
                    } else if ("up".equals(action) && leftPressed) {
                        leftPressed = false;
                        injectMouseMotion(MotionEvent.ACTION_UP, 0, 0f);
                        injectMouseMotion(MotionEvent.ACTION_HOVER_MOVE, 0, 0f);
                    }
                } else if ("right".equals(button) && "down".equals(action)) {
                    injectKeyClick(KeyEvent.KEYCODE_BACK, 0);
                } else if ("middle".equals(button) && "down".equals(action)) {
                    injectKeyClick(KeyEvent.KEYCODE_HOME, 0);
                }
                break;

            case "mouse_wheel":
                if (!controlActive) return;
                int delta = msg.optInt("delta", 0);
                if (delta != 0) {
                    float scrollPct = msg.has("scroll_pct")
                            ? (float) msg.optDouble("scroll_pct", 12.0)
                            : (float) msg.optDouble("scale", 1.0) * 12.0f;
                    scrollPct = clamp(scrollPct, 2.0f, 60.0f);
                    float vscroll = (delta / 120f) * (scrollPct / 12.0f) * 1.2f;
                    injectMouseMotion(MotionEvent.ACTION_SCROLL, 0, vscroll);
                }
                break;

            case "nav":
                String nav = msg.optString("action", "");
                if ("back".equals(nav)) injectKeyClick(KeyEvent.KEYCODE_BACK, 0);
                else if ("home".equals(nav)) injectKeyClick(KeyEvent.KEYCODE_HOME, 0);
                else if ("recents".equals(nav)) injectKeyClick(KeyEvent.KEYCODE_APP_SWITCH, 0);
                else if ("notifications".equals(nav)) injectKeyClick(KeyEvent.KEYCODE_NOTIFICATION, 0);
                break;

            case "key":
                if (!"down".equals(msg.optString("action", ""))) return;
                handleKey(
                        msg.optInt("code", 0),
                        msg.optString("text", ""),
                        msg.optBoolean("ctrl", false),
                        msg.optBoolean("shift", false),
                        msg.optBoolean("alt", false)
                );
                break;
        }
    }

    private static boolean shouldReturnToPc(float nextX, float nextY) {
        if ("right".equals(pcEdge)) return nextX < 0f;
        if ("left".equals(pcEdge)) return nextX > screenW;
        if ("bottom".equals(pcEdge)) return nextY < 0f;
        if ("top".equals(pcEdge)) return nextY > screenH;
        return false;
    }

    private static float clamp(float v, float min, float max) {
        return Math.max(min, Math.min(max, v));
    }

    private static void injectMouseMotion(int action, int buttonState, float vscroll) {
        long now = SystemClock.uptimeMillis();
        long down = leftPressed ? leftDownTime : now;

        MotionEvent.PointerProperties[] props = new MotionEvent.PointerProperties[1];
        props[0] = new MotionEvent.PointerProperties();
        props[0].id = 0;
        props[0].toolType = MotionEvent.TOOL_TYPE_MOUSE;

        MotionEvent.PointerCoords[] coords = new MotionEvent.PointerCoords[1];
        coords[0] = new MotionEvent.PointerCoords();
        coords[0].x = cursorX;
        coords[0].y = cursorY;
        coords[0].pressure = (action == MotionEvent.ACTION_DOWN || action == MotionEvent.ACTION_MOVE) ? 1.0f : 0.0f;
        coords[0].size = 1.0f;
        if (action == MotionEvent.ACTION_SCROLL) {
            coords[0].setAxisValue(MotionEvent.AXIS_VSCROLL, vscroll);
        }

        MotionEvent ev = MotionEvent.obtain(
                down, now, action, 1, props, coords,
                0, buttonState, 1.0f, 1.0f, 0, 0,
                InputDevice.SOURCE_MOUSE, 0
        );
        inject(ev);
        ev.recycle();
    }

    private static void injectKeyClick(int keyCode, int metaState) {
        long now = SystemClock.uptimeMillis();
        KeyEvent down = new KeyEvent(now, now, KeyEvent.ACTION_DOWN, keyCode, 0, metaState,
                KeyCharacterMap.VIRTUAL_KEYBOARD, 0, 0, InputDevice.SOURCE_KEYBOARD);
        KeyEvent up = new KeyEvent(now, now, KeyEvent.ACTION_UP, keyCode, 0, metaState,
                KeyCharacterMap.VIRTUAL_KEYBOARD, 0, 0, InputDevice.SOURCE_KEYBOARD);
        inject(down);
        inject(up);
    }

    private static void handleKey(int vk, String text, boolean ctrl, boolean shift, boolean alt) {
        int meta = 0;
        if (ctrl) meta |= KeyEvent.META_CTRL_ON | KeyEvent.META_CTRL_LEFT_ON;
        if (shift) meta |= KeyEvent.META_SHIFT_ON | KeyEvent.META_SHIFT_LEFT_ON;
        if (alt) meta |= KeyEvent.META_ALT_ON | KeyEvent.META_ALT_LEFT_ON;

        int mapped = mapWindowsVkToAndroidKeyCode(vk);
        if (mapped != KeyEvent.KEYCODE_UNKNOWN && (ctrl || alt || text.isEmpty())) {
            injectKeyClick(mapped, meta);
            return;
        }

        // Direct Unicode / ASCII / Korean text injection via KeyEvent
        if (text != null && !text.isEmpty()) {
            char ch = text.charAt(0);
            if (ch < 128) {
                KeyCharacterMap kcm = KeyCharacterMap.load(KeyCharacterMap.VIRTUAL_KEYBOARD);
                KeyEvent[] events = kcm.getEvents(text.toCharArray());
                if (events != null) {
                    for (KeyEvent e : events) {
                        inject(e);
                    }
                    return;
                }
            }
            // Non-ASCII (Korean etc.) via ACTION_MULTIPLE
            long now = SystemClock.uptimeMillis();
            @SuppressWarnings("deprecation")
            KeyEvent multi = new KeyEvent(now, text, KeyCharacterMap.VIRTUAL_KEYBOARD, 0);
            inject(multi);
            return;
        }

        if (mapped != KeyEvent.KEYCODE_UNKNOWN) {
            injectKeyClick(mapped, meta);
        }
    }

    private static int mapWindowsVkToAndroidKeyCode(int vk) {
        if (vk >= 0x41 && vk <= 0x5A) return KeyEvent.KEYCODE_A + (vk - 0x41);
        if (vk >= 0x30 && vk <= 0x39) return KeyEvent.KEYCODE_0 + (vk - 0x30);
        switch (vk) {
            case 0x08: return KeyEvent.KEYCODE_DEL;
            case 0x09: return KeyEvent.KEYCODE_TAB;
            case 0x0D: return KeyEvent.KEYCODE_ENTER;
            case 0x1B: return KeyEvent.KEYCODE_ESCAPE;
            case 0x20: return KeyEvent.KEYCODE_SPACE;
            case 0x21: return KeyEvent.KEYCODE_PAGE_UP;
            case 0x22: return KeyEvent.KEYCODE_PAGE_DOWN;
            case 0x23: return KeyEvent.KEYCODE_MOVE_END;
            case 0x24: return KeyEvent.KEYCODE_MOVE_HOME;
            case 0x25: return KeyEvent.KEYCODE_DPAD_LEFT;
            case 0x26: return KeyEvent.KEYCODE_DPAD_UP;
            case 0x27: return KeyEvent.KEYCODE_DPAD_RIGHT;
            case 0x28: return KeyEvent.KEYCODE_DPAD_DOWN;
            case 0x2E: return KeyEvent.KEYCODE_FORWARD_DEL;
            case 0x15: return KeyEvent.KEYCODE_LANGUAGE_SWITCH; // Hangul / Han-Eng key
            default: return KeyEvent.KEYCODE_UNKNOWN;
        }
    }
}
