"""Buddy Lite for Mac: a menu-bar app with a buddy next to your mouse.

Hold Control+Option+Space and talk, or tap it to type. Buddy takes one look at the display under your mouse,
asks the brain, then points at what it means and reads the answer aloud.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import objc
from AppKit import (
    NSAlert,
    NSApp,
    NSApplication,
    NSApplicationActivationPolicyAccessory,
    NSBackingStoreBuffered,
    NSBezierPath,
    NSColor,
    NSEvent,
    NSImage,
    NSMenu,
    NSMenuItem,
    NSPanel,
    NSRunningApplication,
    NSScreen,
    NSSecureTextField,
    NSStatusBar,
    NSTextField,
    NSVariableStatusItemLength,
    NSView,
    NSWindowStyleMaskClosable,
    NSWindowStyleMaskTitled,
    NSWindowStyleMaskUtilityWindow,
)
from Foundation import NSMakeRect, NSObject
from PyObjCTools import AppHelper

from . import core, ocr, updater
from .hotkey import HotKey
from .island import Island, IslandMirror
from .overlay import Overlay
from .voice import Listener, Speaker

HOLD_SECONDS = 0.35          # held longer than this = talk, shorter = type
STEP_SECONDS = 2.4           # time on each point of a multi-step tour
ALERT_FIRST_BUTTON = 1000    # NSAlertFirstButtonReturn
UPDATE_FIRST_CHECK_S = 60    # first update check a minute after start, then every 3 hours
UPDATE_EVERY_S = 3 * 3600
UPDATE_IDLE_S = 90           # a ready update installs after 90 s without keyboard/mouse use

PRIVACY_SCREEN = "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"
PRIVACY_ACCESSIBILITY = "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
APPLICATION_SERVICES = "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"

# NSEventMask for left, right and other mouse button presses (NSEventType 1, 3 and 25)
MOUSE_PRESSES = (1 << 1) | (1 << 3) | (1 << 25)
MOUSE_BUTTONS = {1: "left", 3: "right"}
KEY_PRESSES = 1 << 10        # NSEventMask for a key going down (NSEventType 10)
EVENT_SOURCE_PID = 41        # kCGEventSourceUnixProcessID: the process that posted an event, 0 = the device


def _program(pid):
    """(name, bundle id) of a process: an app's own name, or the command's name for a tool without one."""
    running = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    if running is not None:
        return str(running.localizedName() or ""), str(running.bundleIdentifier() or "")
    try:
        import ctypes

        name = ctypes.create_string_buffer(256)
        if ctypes.CDLL("/usr/lib/libproc.dylib").proc_name(int(pid), name, len(name)) > 0:
            return name.value.decode("utf-8", "replace"), ""
    except Exception:                                       # noqa: BLE001
        logging.exception("could not name process %s", pid)
    return "", ""


def _may_hear_keys():
    """Has the user allowed Buddy under Accessibility? Only asked, never requested: macOS shows nothing."""
    try:
        import ctypes

        trusted = ctypes.CDLL(APPLICATION_SERVICES).AXIsProcessTrusted
        trusted.restype = ctypes.c_bool
        return bool(trusted())
    except Exception:                                       # noqa: BLE001
        logging.exception("could not ask macOS about Accessibility")
        return False


def _front_window():
    """(name of the app in front, its front window as (x, y, width, height) from the top-left of the main
    display, or None when it shows none). The list of windows needs no permission; no title is read."""
    import Quartz
    from AppKit import NSWorkspace

    front = NSWorkspace.sharedWorkspace().frontmostApplication()
    if front is None:
        return "", None
    name, pid = str(front.localizedName() or ""), int(front.processIdentifier())
    listed = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements, Quartz.kCGNullWindowID
    )
    for window in listed or ():                             # from the front to the back
        if int(window.get("kCGWindowOwnerPID", -1)) != pid or int(window.get("kCGWindowLayer", 1)) != 0:
            continue
        bounds = window.get("kCGWindowBounds") or {}
        box = tuple(float(bounds.get(key, 0.0)) for key in ("X", "Y", "Width", "Height"))
        if box[2] >= 40 and box[3] >= 40:
            return name, box
    return name, None


def _status_icon():
    """A small template arrow for the menu bar (macOS tints it for light/dark menu bars)."""
    image = NSImage.alloc().initWithSize_((18, 18))
    image.lockFocus()
    path = NSBezierPath.bezierPath()
    points = [(4, 16), (4, 3.5), (7.2, 6.4), (9.6, 1.2), (11.6, 2.2), (9.3, 7.2), (13.6, 7.2)]
    path.moveToPoint_(points[0])
    for point in points[1:]:
        path.lineToPoint_(point)
    path.closePath()
    NSColor.blackColor().setFill()
    path.fill()
    image.unlockFocus()
    image.setTemplate_(True)
    return image


def _screen_under_mouse():
    """(ScreenRect of the display under the mouse, height of the main display) in Cocoa coordinates."""
    mouse_x, mouse_y = NSEvent.mouseLocation()
    screens = NSScreen.screens()
    main_height = screens[0].frame().size.height
    for screen in screens:
        frame = screen.frame()
        rect = core.ScreenRect(frame.origin.x, frame.origin.y, frame.size.width, frame.size.height)
        if rect.contains(mouse_x, mouse_y):
            return rect, main_height
    frame = screens[0].frame()
    return core.ScreenRect(frame.origin.x, frame.origin.y, frame.size.width, frame.size.height), main_height


class _Delegate(NSObject):
    """Receives menu, text-field and app callbacks and hands them to the Python controller."""

    controller = None

    def applicationDidFinishLaunching_(self, notification):
        self.controller.start()

    def askClicked_(self, sender):
        self.controller.open_ask_box()

    def askSubmitted_(self, sender):
        self.controller.ask_box_submitted(sender.stringValue())

    def desktopClicked_(self, sender):
        process = getattr(self.controller, "desktop_process", None)
        if process is not None and process.poll() is None:
            app = NSRunningApplication.runningApplicationWithProcessIdentifier_(process.pid)
            if app:
                app.activateWithOptions_(2)
            return
        args = [sys.executable]
        if not getattr(sys, "frozen", False):
            args.append(str(Path(__file__).resolve().parents[1] / "BuddyMac.py"))
        self.controller.desktop_process = subprocess.Popen(args + ["--desktop", "--parent", str(os.getpid())])

    def brainClicked_(self, sender):
        self.controller.edit_brain()

    def feedbackClicked_(self, sender):
        subprocess.run(["open", core.FEEDBACK_URL], check=False)

    def speakClicked_(self, sender):
        self.controller.toggle("speak", sender)

    def followClicked_(self, sender):
        self.controller.toggle("follow_mouse", sender)

    def islandClicked_(self, sender):
        self.controller.toggle("island", sender)

    def agentPointerClicked_(self, sender):
        self.controller.toggle("agent_pointer", sender)

    def agentTypingClicked_(self, sender):
        self.controller.open_accessibility()

    def colorClicked_(self, sender):
        self.controller.set_color(sender.representedObject())

    def voiceLanguageClicked_(self, sender):
        self.controller.set_voice_language(sender.representedObject())

    def screenAccessClicked_(self, sender):
        self.controller.open_screen_access()

    def logClicked_(self, sender):
        subprocess.run(["open", "-R", str(core.LOG_PATH)], check=False)

    def aboutClicked_(self, sender):
        self.controller.about()

    def updateClicked_(self, sender):
        self.controller.check_for_updates(manual=True)

    def quitClicked_(self, sender):
        NSApp.terminate_(None)


class Controller:
    def __init__(self, settings=None, persist=True):
        self.persist = persist
        self.first_run = not core.SETTINGS_PATH.exists()
        self.settings = settings or core.load_settings()
        self.history = []
        self.ask_token = 0
        self.press_token = 0
        self.pressed = False
        self.listening = False
        self.ask_panel = None
        self.island = None
        self.events = []                    # (what, detail) for the self-test report
        self.on_answered = None             # self-test hook
        self.update_ready = None            # new Buddy.app waiting to be installed
        self.update_busy = False
        self.agent = None                   # the agent pointer, on screen only around a program's click
        self.agent_token = 0
        self.agent_monitor = None
        self.agent_heard = None             # self-test: a list here collects every press the monitor reads
        self.key_monitor = None             # hears that a key went down, only with Accessibility allowed
        self.agent_typed_at = float("-inf")  # when a program's typing was last told
        self.agent_keys_heard = None        # self-test: a list here collects the posting process of every key

    # ------------------------------------------------------------------ startup
    def start(self):
        pointer = Overlay(core.COLORS[self.settings["color"]], self.settings["follow_mouse"])
        # The island in the notch shows the same states as the pointer (listening, thinking, the answer)
        self.overlay = IslandMirror(pointer, lambda: self.island)
        self._set_island(self.settings.get("island", True))
        self.speaker = Speaker()
        self.listener = Listener(self._heard_partial, self._heard, self._voice_error,
                                 language=self.settings.get("voice_language", ""))
        self.hotkey = HotKey(self._key_down, self._key_up)
        self._watch_program_clicks()
        self._watch_program_keys()
        self._build_menu()
        if self.persist:
            self._ask_screen_permission()
            self.listener.request_permission()
        if self.first_run and self.persist:
            core.save_settings(self.settings)
            self.overlay.say("Hi, I'm Buddy! Hold Control+Option+Space and ask me, or tap it to type.")
            AppHelper.callLater(7, self._home_if, self.ask_token)
        logging.info("Buddy Lite %s started (hotkey ok: %s, voice in: %s, voice out: %s)",
                     core.VERSION, self.hotkey.ok, self.listener.ok, self.speaker.ok)
        if self.persist and updater.app_bundle() is not None:
            AppHelper.callLater(UPDATE_FIRST_CHECK_S, self._update_tick)

    # ------------------------------------------------------------------ automatic updates
    def _update_tick(self):
        AppHelper.callLater(UPDATE_EVERY_S, self._update_tick)
        self.check_for_updates(manual=False)

    def check_for_updates(self, manual=False):
        if self.update_ready is not None:
            self._install_update()
            return
        if self.update_busy:
            return
        if updater.app_bundle() is None:
            if manual:
                self._say_briefly("This Buddy runs from source - update it with git pull.")
            return
        self.update_busy = True
        if manual:
            self._say_briefly("Checking for a new Buddy\u2026", 3)

        def work():
            try:
                manifest = updater.check(core.VERSION)
                if manifest is None:
                    AppHelper.callAfter(self._update_done, None, None, manual)
                    return
                AppHelper.callAfter(self._say_briefly, f"Buddy {manifest['version']} is out - getting it ready\u2026")
                AppHelper.callAfter(self._update_done, manifest, updater.prepare(manifest), manual)
            except Exception as error:                  # noqa: BLE001
                logging.warning("Update failed: %s", error)
                AppHelper.callAfter(self._update_done, None, str(error), manual)

        threading.Thread(target=work, daemon=True).start()

    def _update_done(self, manifest, result, manual):
        self.update_busy = False
        if manifest is None:
            if manual:
                self._say_briefly(f"Couldn't update: {result}" if result else
                                  f"You have the newest Buddy ({core.VERSION}).", 6)
            return
        self.update_ready = (manifest["version"], result)
        if manual:
            self._install_update()
        else:
            self._say_briefly(f"Buddy {manifest['version']} is ready - I'll restart into it when you take a break.", 8)
            AppHelper.callLater(15, self._install_when_idle)

    def _install_when_idle(self):
        if self.update_ready is None:
            return
        if updater.idle_seconds() >= UPDATE_IDLE_S and not self.pressed:
            self._install_update()
        else:
            AppHelper.callLater(15, self._install_when_idle)

    def _install_update(self):
        version, new_app = self.update_ready
        current = updater.app_bundle()
        self._say_briefly(f"Updating to Buddy {version} - back in a few seconds!", 4)
        try:
            updater.apply(current, new_app, core.LOG_PATH.with_name("update.log"))
        except Exception:                               # noqa: BLE001
            logging.exception("Could not start the update helper")
            return
        AppHelper.callLater(2.5, NSApp.terminate_, None)

    def _ask_screen_permission(self):
        try:
            import Quartz

            preflight = getattr(Quartz, "CGPreflightScreenCaptureAccess", None)
            request = getattr(Quartz, "CGRequestScreenCaptureAccess", None)
            if preflight and request and not preflight():
                request()
        except Exception:                                   # noqa: BLE001
            logging.exception("screen permission check failed")

    def _build_menu(self):
        delegate = NSApp.delegate()
        self.status_item = NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
        self.status_item.button().setImage_(_status_icon())
        self.status_item.button().setToolTip_("Buddy")
        menu = NSMenu.alloc().init()

        def add(title, action, key=""):
            item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, key)
            item.setTarget_(delegate)
            menu.addItem_(item)
            return item

        add("Ask Buddy…   ⌃⌥Space", "askClicked:")
        if not self.hotkey.ok:
            warning = add(f"Hotkey off: {self.hotkey.error}", None)
            warning.setEnabled_(False)
        menu.addItem_(NSMenuItem.separatorItem())
        add("Desktop Switch…", "desktopClicked:")
        add("Brain…", "brainClicked:")
        add("Send feedback…", "feedbackClicked:")
        speak = add("Read answers aloud", "speakClicked:")
        speak.setState_(1 if self.settings["speak"] else 0)
        follow = add("Keep Buddy next to my mouse", "followClicked:")
        follow.setState_(1 if self.settings["follow_mouse"] else 0)
        island = add("Buddy Island in the notch", "islandClicked:")
        island.setState_(1 if self.settings.get("island", True) else 0)
        agent = add("Show where an agent clicks", "agentPointerClicked:")
        agent.setState_(1 if self.settings.get("agent_pointer", True) else 0)
        if self.key_monitor is None:
            # typing is only heard once you allow Buddy under Accessibility: your choice, Buddy never asks itself
            add("Show an agent's typing too: allow Accessibility…", "agentTypingClicked:")

        colors = NSMenu.alloc().init()
        self.color_items = {}
        for name in core.COLORS:
            item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(name, "colorClicked:", "")
            item.setTarget_(delegate)
            item.setRepresentedObject_(name)
            item.setState_(1 if name == self.settings["color"] else 0)
            colors.addItem_(item)
            self.color_items[name] = item
        color_parent = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("Colour", None, "")
        color_parent.setSubmenu_(colors)
        menu.addItem_(color_parent)

        # Voice language: what hold-to-talk listens for. Only languages this Mac's speech recognition has.
        languages = NSMenu.alloc().init()
        self.voice_language_items = {}
        supported = {code.lower() for code in Listener.supported_languages()}
        current = self.settings.get("voice_language", "")
        for code, name in core.VOICE_LANGUAGES:
            if code and code.lower() not in supported:
                continue
            item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(name, "voiceLanguageClicked:", "")
            item.setTarget_(delegate)
            item.setRepresentedObject_(code)
            item.setState_(1 if code == current else 0)
            languages.addItem_(item)
            self.voice_language_items[code] = item
        language_parent = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("Voice language", None, "")
        language_parent.setSubmenu_(languages)
        menu.addItem_(language_parent)

        menu.addItem_(NSMenuItem.separatorItem())
        add("Allow screen access…", "screenAccessClicked:")
        add("Open log", "logClicked:")
        add(f"Check for updates   ({core.VERSION})", "updateClicked:")
        add("About Buddy Lite", "aboutClicked:")
        add("Quit Buddy", "quitClicked:", "q")
        self.status_item.setMenu_(menu)

    # ------------------------------------------------------------------ settings
    def _save(self):
        if self.persist:
            core.save_settings(self.settings)

    def toggle(self, key, item):
        self.settings[key] = not self.settings[key]
        item.setState_(1 if self.settings[key] else 0)
        if key == "follow_mouse":
            self.overlay.follow_mouse = self.settings[key]
        if key == "island":
            self._set_island(self.settings[key])
        if key == "agent_pointer" and not self.settings[key]:
            self._agent_rest(self.agent_token)
        if key == "speak" and not self.settings[key]:
            self.speaker.stop()
        self._save()

    def set_color(self, name):
        self.settings["color"] = name
        for other, item in self.color_items.items():
            item.setState_(1 if other == name else 0)
        self.overlay.set_color(core.COLORS[name])
        if self.agent is not None:
            self.agent.set_color(core.COLORS[core.agent_color(name)])
        self._save()

    def set_voice_language(self, code):
        code = str(code or "")
        if not self.listener.set_language(code):
            self._say_briefly("This Mac can't listen in that language, so I'll use the Mac's own language.")
            code = ""
        self.settings["voice_language"] = code
        for other, item in self.voice_language_items.items():
            item.setState_(1 if other == code else 0)
        self.events.append(("voice_language", code))
        self._save()

    def _set_island(self, enabled):
        """Buddy Island: click = type, hold = talk (same as the hotkey), click an answer = dismiss."""
        if enabled and self.island is None:
            try:
                self.island = Island(core.COLORS[self.settings["color"]], on_press=self._key_down,
                                     on_release=self._key_up, on_dismiss=self.dismiss)
            except Exception:                                   # noqa: BLE001
                logging.exception("Buddy Island could not start")
                self.island = None
        elif self.island is not None:
            self.island.show(enabled)
        self.events.append(("island", bool(enabled)))

    def dismiss(self):
        """Clicked the answer in the island: stop talking and fold back into the notch."""
        self.ask_token += 1
        self.speaker.stop()
        self.overlay.home()

    def edit_brain(self):
        alert = NSAlert.alloc().init()
        alert.setMessageText_("Buddy's brain")
        alert.setInformativeText_(
            "Out of the box Buddy uses its free cloud brain: no setup, shared daily limit, screenshots are "
            "answered by Cloudflare Workers AI and not stored.\n\n"
            "For unlimited private answers use a local Ollama: endpoint "
            f"{core.LOCAL_BRAIN_URL}, model {core.LOCAL_BRAIN_MODEL} (ollama pull it first). "
            "Any OpenAI-compatible endpoint that reads images works, with an API key if it needs one.\n\n"
            f"Free brain: {core.FREE_BRAIN_URL}, model {core.FREE_BRAIN_MODEL}"
        )
        view = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, 380, 96))
        fields = {}
        rows = [("brain_url", "Endpoint"), ("brain_model", "Model"), ("brain_key", "API key")]
        for index, (key, label) in enumerate(rows):
            y = 66 - index * 32
            caption = NSTextField.labelWithString_(label)
            caption.setFrame_(NSMakeRect(0, y + 3, 70, 20))
            view.addSubview_(caption)
            field_class = NSSecureTextField if key == "brain_key" else NSTextField
            field = field_class.alloc().initWithFrame_(NSMakeRect(74, y, 306, 24))
            field.setStringValue_(self.settings.get(key, ""))
            view.addSubview_(field)
            fields[key] = field
        alert.setAccessoryView_(view)
        alert.addButtonWithTitle_("Save")
        alert.addButtonWithTitle_("Cancel")
        NSApp.activateIgnoringOtherApps_(True)
        if alert.runModal() == ALERT_FIRST_BUTTON:
            for key, field in fields.items():
                self.settings[key] = field.stringValue().strip()
            self.history = []
            self._save()

    def open_accessibility(self):
        """From the menu: open the Accessibility list. Tick Buddy there and start Buddy again."""
        subprocess.run(["open", PRIVACY_ACCESSIBILITY], check=False)

    def open_screen_access(self):
        self._ask_screen_permission()
        subprocess.run(["open", PRIVACY_SCREEN], check=False)

    def about(self):
        alert = NSAlert.alloc().init()
        alert.setMessageText_(f"Buddy Lite for Mac {core.VERSION}")
        alert.setInformativeText_(
            "Hold Control+Option+Space and ask, or tap it to type. Buddy looks at the display under your mouse, "
            "points at what it means and reads the answer aloud.\n\n"
            "When a program clicks with the mouse, a second pointer flies to the click and names the program; "
            "every such click is in the log. Its typing is shown too once you allow Buddy under Accessibility "
            "(the window, never the keys).\n\n"
            "Lite means: pointing and answers only. Clicking and typing for you, the Pips pet and keyboard "
            "sounds are on Windows for now.\n\nhttps://juw12.github.io/buddy/"
        )
        NSApp.activateIgnoringOtherApps_(True)
        alert.runModal()

    # ------------------------------------------------------------------ the agent pointer
    def _watch_program_clicks(self):
        """Hear every mouse press in other apps. Mouse presses need no permission (unlike keys), so macOS
        asks nothing. Only presses a program posted are used; your own never leave _mouse_heard."""
        try:
            self.agent_monitor = NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
                MOUSE_PRESSES, self._mouse_heard
            )
        except Exception:                                   # noqa: BLE001
            logging.exception("could not watch for a program's clicks")
        if self.agent_monitor is None:
            logging.warning("agent pointer off: macOS gave no mouse monitor")

    def _read_press(self, event):
        """(posting pid, x, y, button, clicks) of a mouse press; x, y from the top-left of the main display."""
        import Quartz

        press = event.CGEvent()
        if press is None:
            return None
        pid = int(Quartz.CGEventGetIntegerValueField(press, EVENT_SOURCE_PID))
        where = Quartz.CGEventGetLocation(press)
        button = MOUSE_BUTTONS.get(int(event.type()), "other")
        return pid, float(where.x), float(where.y), button, int(event.clickCount())

    def _mouse_heard(self, event):
        try:
            press = self._read_press(event)
            if press is None:
                return
            if self.agent_heard is not None:
                self.agent_heard.append(press)
            if press[0]:
                self.program_clicked(*press)
        except Exception:                                   # noqa: BLE001
            logging.exception("could not read a mouse press")

    def program_clicked(self, pid, x, y, button="left", clicks=1):
        """A mouse press posted by process `pid` at (x, y) from the top-left of the main display: write it to
        the log and, unless the menu switch is off, fly the agent pointer to it. True = taken as a program's."""
        if not pid or pid == os.getpid():
            return False
        name, bundle = _program(pid)
        if not core.is_program_click(pid, os.getpid(), bundle):
            return False
        shown = bool(self.settings.get("agent_pointer", True))
        logging.info(core.click_log_line(name, pid, button, clicks, x, y, shown))
        self.events.append(("agent_click", core.click_words(name, button, clicks)))
        if shown:
            self._agent_show(x, y, core.click_words(name, button, clicks))
        return True

    def _agent_show(self, x, y, words):
        """Fly the agent pointer to (x, y) from the top-left of the main display and let it say `words`."""
        cocoa_x, cocoa_y = core.quartz_to_cocoa(x, y, NSScreen.screens()[0].frame().size.height)
        if self.agent is None:
            self.agent = Overlay(core.COLORS[core.agent_color(self.settings["color"])], follow_mouse=False)
            self.agent.fly_seconds = core.AGENT_FLY_SECONDS
            self.agent.pos = [cocoa_x + core.AGENT_START_OFFSET[0], cocoa_y + core.AGENT_START_OFFSET[1]]
        self.agent.fly_to(cocoa_x, cocoa_y)
        self.agent.say(words)
        self.agent_token += 1
        AppHelper.callLater(core.AGENT_HOLD_SECONDS, self._agent_rest, self.agent_token)

    # typing: only with Accessibility allowed (macOS lets no app hear keys without it)
    def _watch_program_keys(self):
        """Hear that a key went down in other apps, when you have allowed Buddy under Accessibility. Buddy
        never asks for it by itself (the menu has a line that opens the list). Only the process that posted
        the key is read, never which key; your own keys never leave _key_heard."""
        if not _may_hear_keys():
            logging.info("a program's typing is not shown: Buddy is not allowed under Accessibility")
            return
        try:
            self.key_monitor = NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(KEY_PRESSES, self._key_heard)
        except Exception:                                   # noqa: BLE001
            logging.exception("could not watch for a program's typing")
        if self.key_monitor is None:
            logging.warning("a program's typing is not shown: macOS gave no key monitor")

    def _read_key(self, event):
        """The process that posted a key press (0 = your keyboard). Which key it was is never read."""
        import Quartz

        press = event.CGEvent()
        if press is None:
            return None
        return int(Quartz.CGEventGetIntegerValueField(press, EVENT_SOURCE_PID))

    def _key_heard(self, event):
        try:
            pid = self._read_key(event)
            if pid is None:
                return
            if self.agent_keys_heard is not None:
                self.agent_keys_heard.append(pid)
            if pid:
                self.program_typed(pid)
        except Exception:                                   # noqa: BLE001
            logging.exception("could not read a key press")

    def program_typed(self, pid, now=None):
        """Process `pid` posted a key: write it to the log and, unless the menu switch is off, fly the agent
        pointer to the window in front (that is where keys go). Told every 1.5 s at most. True = taken as a
        program's typing."""
        if not pid or pid == os.getpid():
            return False
        name, bundle = _program(pid)
        if not core.is_program_click(pid, os.getpid(), bundle):
            return False
        now = time.monotonic() if now is None else now
        if now - self.agent_typed_at < core.AGENT_TYPING_EVERY_SECONDS:
            return True
        self.agent_typed_at = now
        into, box = _front_window()
        point = core.typing_point(*box) if box else None
        shown = bool(self.settings.get("agent_pointer", True))
        logging.info(core.typing_log_line(name, pid, into, point, shown))
        self.events.append(("agent_typing", core.typing_words(name)))
        if shown and point:
            self._agent_show(point[0], point[1], core.typing_words(name))
        return True

    def _agent_rest(self, token):
        """No click for a while (or the switch went off): take the agent pointer off the screen."""
        if token == self.agent_token and self.agent is not None:
            self.agent.close()
            self.agent = None

    # ------------------------------------------------------------------ hotkey: hold = talk, tap = type
    def _key_down(self):
        if self.pressed:
            return
        self.pressed = True
        self.press_token += 1
        AppHelper.callLater(HOLD_SECONDS, self._hold_check, self.press_token)

    def _hold_check(self, token):
        if self.pressed and token == self.press_token and not self.listening:
            self.speaker.stop()
            self.ask_token += 1
            if self.listener.start():
                self.listening = True
                self.overlay.set_state("listening", "")

    def _key_up(self):
        self.pressed = False
        if self.listening:
            self.listening = False
            self.listener.stop()
            self.overlay.set_state("thinking", "")
        else:
            self.open_ask_box()

    def _heard_partial(self, text):
        if self.listening and text:
            self.overlay.set_state("listening", f"“{text}”")

    def _heard(self, text):
        if text:
            self.ask(text)
        else:
            self._say_briefly("I didn't catch that. Hold the keys while you talk, or tap them to type.")

    def _voice_error(self, message):
        self.listening = False
        self._say_briefly(message)

    # ------------------------------------------------------------------ ask box
    def open_ask_box(self):
        if self.ask_panel is None:
            style = NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskUtilityWindow
            panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                NSMakeRect(0, 0, 360, 44), style, NSBackingStoreBuffered, False
            )
            panel.setTitle_("Ask Buddy")
            panel.setFloatingPanel_(True)
            panel.setHidesOnDeactivate_(False)
            field = NSTextField.alloc().initWithFrame_(NSMakeRect(10, 10, 340, 24))
            field.setPlaceholderString_("Ask about your screen, then press Return")
            field.setTarget_(NSApp.delegate())
            field.setAction_("askSubmitted:")
            panel.contentView().addSubview_(field)
            self.ask_panel = panel
            self.ask_field = field
        mouse_x, mouse_y = NSEvent.mouseLocation()
        self.ask_panel.setFrameTopLeftPoint_((mouse_x + 24, mouse_y - 24))
        self.ask_field.setStringValue_("")
        NSApp.activateIgnoringOtherApps_(True)
        self.ask_panel.makeKeyAndOrderFront_(None)
        self.ask_panel.makeFirstResponder_(self.ask_field)

    def ask_box_submitted(self, text):
        text = (text or "").strip()
        if self.ask_panel is not None:
            self.ask_panel.orderOut_(None)
        if text:
            # Let the panel disappear before Buddy looks at the screen
            AppHelper.callLater(0.15, self.ask, text)

    # ------------------------------------------------------------------ ask -> look -> answer -> point
    def ask(self, question):
        self.ask_token += 1
        token = self.ask_token
        self.speaker.stop()
        self.overlay.home()
        self.overlay.set_state("thinking", "")
        screen, main_height = _screen_under_mouse()
        settings = dict(self.settings)
        history = list(self.history)
        self.events.append(("ask", question))
        logging.info("ask: %s", question)

        def work():
            jpeg = None
            text_boxes = []
            reader = None
            try:
                jpeg = core.take_screenshot(screen, main_height)
                self.events.append(("screenshot", len(jpeg)))
                # Read the screen's text while the brain thinks, to snap the arrow onto what it names
                reader = threading.Thread(target=lambda: text_boxes.extend(ocr.read_text(jpeg)), daemon=True)
                reader.start()
            except Exception as error:                        # noqa: BLE001
                self.events.append(("screenshot_failed", str(error)))
                logging.warning("screen look failed: %s", error)
            try:
                reply, brain = core.ask_with_fallback(
                    question,
                    jpeg,
                    settings,
                    history,
                    on_text=lambda text: AppHelper.callAfter(self._partial, token, text),
                )
                self.history = brain.history
                self.events.append(("brain", brain.model))
                if reader is not None:
                    reader.join(timeout=2.0)
                AppHelper.callAfter(self._answered, token, reply, screen, list(text_boxes))
            except Exception as error:                        # noqa: BLE001
                logging.warning("brain failed: %s", error)
                AppHelper.callAfter(self._failed, token, error)

        threading.Thread(target=work, daemon=True).start()

    def _partial(self, token, text):
        if token == self.ask_token:
            shown = core.visible_text(text)
            if shown:
                self.overlay.say(shown)

    def _answered(self, token, reply, screen, text_boxes=()):
        if token != self.ask_token:
            return
        spoken, points = core.parse_reply(reply)
        if text_boxes:
            snapped = core.snap_points(points, text_boxes)
            if snapped != points:
                logging.info("snapped %s -> %s using %d text lines", points, snapped, len(text_boxes))
            points = snapped
        self.events.append(("answer", spoken))
        self.events.append(("points", points))
        if self.settings["speak"]:
            self.speaker.speak(spoken, self.settings.get("voice_language", ""))
        targets = [core.point_to_cocoa(point, screen) for point in points]
        if not targets:
            self.overlay.say(spoken or "Hmm, I'm not sure.")
            AppHelper.callLater(max(4.0, len(spoken) * 0.065), self._home_if, token)
        else:
            for index, (x, y, label) in enumerate(targets):
                text = spoken if index == 0 else f"{index + 1}. {label}"
                AppHelper.callLater(index * STEP_SECONDS, self._point_step, token, x, y, text)
            reading = max(len(targets) * STEP_SECONDS, len(spoken) * 0.065) + 2.0
            AppHelper.callLater(reading, self._home_if, token)
        if self.on_answered:
            self.on_answered(spoken, targets)

    def _point_step(self, token, x, y, text):
        if token == self.ask_token:
            self.overlay.fly_to(x, y)
            self.overlay.say(text)

    def _failed(self, token, error):
        if token != self.ask_token:
            return
        self.events.append(("error", str(error)))
        self._say_briefly(core.friendly_error(error), seconds=7)
        if self.on_answered:
            self.on_answered(None, [])

    def _say_briefly(self, text, seconds=4.5):
        self.ask_token += 1
        token = self.ask_token
        self.overlay.say(text)
        AppHelper.callLater(seconds, self._home_if, token)

    def _home_if(self, token):
        if token == self.ask_token:
            self.overlay.home()


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    core.setup_logging()
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    delegate = _Delegate.alloc().init()
    if "--selftest" in argv:
        from . import selftest

        out_dir = Path(argv[argv.index("--selftest") + 1]) if len(argv) > argv.index("--selftest") + 1 else Path("selftest_out")
        controller = selftest.make_controller(out_dir)
    else:
        controller = Controller()
    delegate.controller = controller
    app.setDelegate_(delegate)
    AppHelper.runEventLoop()
