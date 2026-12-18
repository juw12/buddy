"""Buddy Desktop Switch. A session-only companion; never replaces the OS shell."""
from __future__ import annotations

import os
import subprocess
import sys
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox

MAC = sys.platform == 'darwin'
PAPER, INK, ORANGE = '#fffaf4', '#1f2130', '#ff8424'
MUTED, LINE = '#595d70', '#eadccb'
FONT = 'Helvetica Neue' if MAC else 'Segoe UI'
MODES = {'Mac': 'Floating dock', 'Windows': 'Start bar', 'Hybrid': 'Dock + Start'}
KEY = 'Option + Shift + Space' if MAC else 'Alt + Shift + Space'


def tile(rect, side):
    left, top, right, bottom = rect
    middle = (left + right) // 2
    if side == 'Left':
        right = middle
    elif side == 'Right':
        left = middle
    elif side != 'Fill':
        raise ValueError(side)
    return left, top, right - left, bottom - top


def matches(rows, query):
    terms = query.casefold().split()
    return [row for row in rows if all(t in (row[0] + ' ' + row[1]).casefold() for t in terms)]


def programs():
    if MAC:
        roots = [Path('/Applications'), Path('/System/Applications'), Path.home() / 'Applications']
        paths = (p for root in roots for pattern in ('*.app', 'Utilities/*.app') for p in root.glob(pattern))
    else:
        roots = [Path(os.environ[k]) / 'Microsoft/Windows/Start Menu/Programs'
                 for k in ('PROGRAMDATA', 'APPDATA') if k in os.environ]
        paths = (p for root in roots for p in root.rglob('*.lnk'))
    return sorted([('App', p.stem, p) for p in paths], key=lambda row: row[1].casefold())


def open_path(path):
    if MAC:
        subprocess.Popen(['/usr/bin/open', str(path)])
    else:
        os.startfile(path)


def work_area(hwnd=None):
    if MAC:
        from AppKit import NSScreen
        screen = NSScreen.screens()[0]
        frame = screen.visibleFrame()
        top = screen.frame().size.height - frame.origin.y - frame.size.height
        return tuple(map(int, (frame.origin.x, top, frame.origin.x + frame.size.width, top + frame.size.height)))
    import win32api
    monitor = win32api.MonitorFromWindow(hwnd or 0, 2)
    return win32api.GetMonitorInfo(monitor)['Work']


def running():
    if MAC:
        from AppKit import NSWorkspace
        return [('Running', str(app.localizedName()), app)
                for app in NSWorkspace.sharedWorkspace().runningApplications()
                if app.activationPolicy() == 0 and app.processIdentifier() != os.getpid()]
    import win32gui as gui
    import win32process
    rows = []

    def visit(hwnd, _):
        if not gui.IsWindowVisible(hwnd) or gui.GetWindowLong(hwnd, -20) & 0x80:
            return
        title = gui.GetWindowText(hwnd)
        pid = win32process.GetWindowThreadProcessId(hwnd)[1]
        if title and pid != os.getpid() and gui.GetClassName(hwnd) not in ('Progman', 'WorkerW'):
            rows.append(('Window', title, (hwnd, pid)))

    gui.EnumWindows(visit, None)
    return rows


def use_window(target, side=None):
    if MAC:
        from AppKit import NSApplicationActivateIgnoringOtherApps
        if target.isTerminated():
            raise RuntimeError('This app has closed. Reopen search to refresh.')
        if not side:
            target.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)
            return
        import ApplicationServices as ax
        import Quartz
        if not ax.AXIsProcessTrusted():
            raise RuntimeError('Snapping needs Accessibility in System Settings → Privacy & Security. '
                               'Search and switching work without it.')
        app = ax.AXUIElementCreateApplication(target.processIdentifier())
        status, window = ax.AXUIElementCopyAttributeValue(app, 'AXFocusedWindow', None)
        if status or not window:
            raise RuntimeError('Open a normal window in this app first.')
        x, y, width, height = tile(work_area(), side)
        pos = ax.AXValueCreate(ax.kAXValueCGPointType, Quartz.CGPointMake(x, y))
        size = ax.AXValueCreate(ax.kAXValueCGSizeType, Quartz.CGSizeMake(width, height))
        if (ax.AXUIElementSetAttributeValue(window, 'AXPosition', pos) or
                ax.AXUIElementSetAttributeValue(window, 'AXSize', size)):
            raise RuntimeError('This window does not support tiling. Leave full screen and try again.')
        target.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)
        return
    import win32gui as gui
    import win32process
    hwnd, pid = target
    if not gui.IsWindow(hwnd) or win32process.GetWindowThreadProcessId(hwnd)[1] != pid:
        raise RuntimeError('This window closed. Reopen search to refresh.')
    if gui.IsIconic(hwnd) or (side and gui.GetWindowPlacement(hwnd)[1] == 3):
        gui.ShowWindow(hwnd, 9)
    if side:
        gui.SetWindowPos(hwnd, 0, *tile(work_area(hwnd), side), 0x0004)
    try:
        gui.SetForegroundWindow(hwnd)
    except gui.error:
        # Windows may deny focus even though SetWindowPos succeeded.
        if not side and gui.GetForegroundWindow() != hwnd:
            gui.FlashWindow(hwnd, True)


class SearchKey:
    """One explicit accelerator, no keyboard hooks. Release on Restore."""
    def __init__(self, root):
        self.root = root
        self.handle = None
        self.timer = None
        self.pending = False

    def signal(self):
        # Never call Tcl from a native event handler while Tk is dispatching messages.
        self.pending = True

    def enable(self, callback):
        if MAC:
            from .hotkey import HotKey, OPTION_KEY, SHIFT_KEY
            key = HotKey(self.signal, lambda: None, modifiers=OPTION_KEY | SHIFT_KEY)
            self.handle = key
            if not key.ok:
                self.close()
                raise RuntimeError('Shortcut unavailable. Use Search on the bar instead.')
        else:
            import win32gui as gui
            import win32api
            import win32con as wc
            cls = gui.WNDCLASS()
            cls.lpszClassName = 'BuddyDesktopSearch'
            cls.hInstance = win32api.GetModuleHandle(None)

            def event(hwnd, msg, wparam, lparam):
                self.signal()
                return 0

            cls.lpfnWndProc = {wc.WM_HOTKEY: event}
            gui.RegisterClass(cls)
            self.handle = gui.CreateWindow(cls.lpszClassName, '', 0, 0, 0, 0, 0, -3, 0, cls.hInstance, None)
            try:
                gui.RegisterHotKey(self.handle, 1, wc.MOD_ALT | wc.MOD_SHIFT | 0x4000, wc.VK_SPACE)
            except gui.error as exc:
                self.close()
                raise RuntimeError('Shortcut unavailable. Use Search on the bar instead.') from exc

        def poll():
            self.timer = self.root.after(60, poll)
            if self.pending:
                self.pending = False
                callback()

        poll()

    def close(self):
        if self.timer:
            self.root.after_cancel(self.timer)
            self.timer = None
        self.pending = False
        if not self.handle:
            return
        if MAC:
            self.handle.close()
        else:
            import win32gui as gui
            import win32api
            try:
                gui.UnregisterHotKey(self.handle, 1)
            except gui.error:
                pass
            gui.DestroyWindow(self.handle)
            gui.UnregisterClass('BuddyDesktopSearch', win32api.GetModuleHandle(None))
        self.handle = None


def button(parent, text, command, bg='white', fg=INK, pad=13):
    # Use the same painted controls on Aqua and Win32.
    widget = tk.Label(parent, text=text, font=(FONT, 10, 'bold'), bg=bg, fg=fg,
                      cursor='hand2', padx=pad, pady=8, takefocus=True,
                      highlightthickness=1, highlightbackground=bg, highlightcolor=ORANGE)
    widget.bind('<Enter>', lambda e: widget.configure(highlightbackground=ORANGE))
    widget.bind('<Leave>', lambda e: widget.configure(highlightbackground=bg))
    for event in ('<ButtonRelease-1>', '<Return>', '<space>'):
        widget.bind(event, lambda e: command())
    return widget


def dock_item(parent, label, action, color):
    icon = tk.Canvas(parent, width=66, height=59, highlightthickness=0,
                     bg=parent['bg'], takefocus=True, cursor='hand2')
    icon.create_line(24, 20, 42, 20, width=19, fill=color, capstyle='round', tags='tile')
    icon.create_rectangle(14, 11, 52, 29, fill=color, width=0, tags='tile')
    for y in (11, 29):
        icon.create_line(24, y, 42, y, width=19, fill=color, capstyle='round', tags='tile')
    stroke = dict(fill='white', width=2, tags='tile')
    if label in ('Search', 'Preview'):
        icon.create_oval(23, 10, 37, 24, outline='white', width=2, tags='tile')
        icon.create_line(36, 23, 43, 30, **stroke)
        if label == 'Preview':
            icon.create_line(26, 17, 34, 17, **stroke)
            icon.create_line(30, 13, 30, 21, **stroke)
    elif label in ('Files', 'Finder'):
        icon.create_polygon(21, 12, 30, 12, 33, 15, 45, 15, 45, 28, 21, 28,
                            fill='white', tags='tile')
        icon.create_line(21, 17, 45, 17, fill=color, tags='tile')
    elif label == 'Windows':
        for x in (22, 34):
            icon.create_rectangle(x, 12, x+10, 28, fill='white', width=0, tags='tile')
    elif label == 'Style':
        for y, x in ((13, 28), (20, 38), (27, 30)):
            icon.create_line(22, y, 44, y, **stroke)
            icon.create_oval(x-3, y-3, x+3, y+3, width=0, fill='white', tags='tile')
    else:
        icon.create_arc(24, 11, 42, 29, start=150, extent=290, style='arc',
                        outline='white', width=2, tags='tile')
        icon.create_polygon(21, 20, 24, 10, 31, 18, fill='white', tags='tile')
    icon.create_text(33, 49, text=label, font=(FONT, 9), fill=INK)
    icon.bind('<Enter>', lambda e: icon.move('tile', 0, -2))
    icon.bind('<Leave>', lambda e: icon.move('tile', 0, 2))
    for event in ('<ButtonRelease-1>', '<Return>', '<space>'):
        icon.bind(event, lambda e: action())
    return icon


class Desktop:
    def __init__(self, root):
        self.root = root
        self.bar = self.palette = None
        self.key = SearchKey(root)
        self.follower = None
        self.follow = tk.BooleanVar(root, False)
        self.mode = None
        self.choice = tk.StringVar(root, 'Windows' if MAC else 'Mac')
        self.shortcut = tk.BooleanVar(root, False)
        self.notice = tk.StringVar(root, 'Native desktop active  ·  No system settings changed')
        root.title('Buddy  ·  Desktop Switch')
        root.resizable(False, False)
        root.configure(bg=PAPER, padx=24, pady=20)
        root.protocol('WM_DELETE_WINDOW', self.dismiss)
        root.bind('<Escape>', lambda e: self.dismiss())
        tk.Label(root, text='B U D D Y     /     D E S K T O P', font=(FONT, 9, 'bold'),
                 fg='#a64200', bg=PAPER).pack(anchor='w')
        tk.Label(root, text='Choose your workspace', font=(FONT, 21, 'bold'),
                 fg=INK, bg=PAPER).pack(anchor='w', pady=(4, 14))
        cards = tk.Frame(root, bg=PAPER)
        cards.pack(fill='x')
        self.cards = {}
        for mode, hint in MODES.items():
            card = button(cards, mode + '\n' + hint, lambda m=mode: self.select(m))
            card.pack(side='left', expand=True, fill='both', padx=3)
            self.cards[mode] = card
        self.select(self.choice.get())
        tk.Checkbutton(root, text='Open search with ' + KEY, variable=self.shortcut,
                       bg=PAPER, fg=INK, activebackground=PAPER, font=(FONT, 10)).pack(anchor='w', pady=(13, 5))
        if not MAC:
            tk.Checkbutton(root, text='Follow Explorer folders in Mac and Hybrid', variable=self.follow,
                           bg=PAPER, fg=INK, activebackground=PAPER, font=(FONT, 10)).pack(anchor='w', pady=(0, 5))
        tk.Label(root, text='Search apps, switch windows, preview files and tile windows.\n'
                 'Restore removes the bar and shortcut. Moved windows stay put.',
                 font=(FONT, 10), justify='left', fg=MUTED, bg=PAPER).pack(anchor='w')
        tk.Frame(root, bg=LINE, height=1).pack(fill='x', pady=15)
        actions = tk.Frame(root, bg=PAPER)
        actions.pack(fill='x')
        button(actions, 'Restore native', self.restore, LINE).pack(side='left')
        button(actions, 'Apply style  →', self.apply, ORANGE).pack(side='right')
        tk.Label(root, textvariable=self.notice, font=(FONT, 9), fg=MUTED, bg=PAPER).pack(pady=(12, 0))
        self.apps = programs()

    def select(self, mode):
        self.choice.set(mode)
        for name, card in self.cards.items():
            color = INK if name == mode else 'white'
            card.configure(bg=color, fg='white' if name == mode else INK, highlightbackground=color)
            card.bind('<Leave>', lambda e, c=color: e.widget.configure(highlightbackground=c))

    def settings(self):
        self.hide_search()
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def dismiss(self):
        if self.bar:
            self.root.withdraw()
        else:
            self.key.close()
            self.root.destroy()

    def restore(self):
        if self.follower:
            self.follower.stop()
            self.follower = None
        self.follow.set(False)
        self.key.close()
        self.hide_search()
        if self.bar:
            self.bar.destroy()
            self.bar = None
        self.mode = None
        self.shortcut.set(False)
        self.notice.set('Native desktop active  ·  No system settings changed')
        self.settings()

    def apply(self):
        shortcut = self.shortcut.get()
        follow = self.follow.get()
        self.restore()
        mode = self.choice.get()
        self.mode = mode
        bar = self.bar = tk.Toplevel(self.root)
        bar.withdraw()
        bar.overrideredirect(True)
        bar.attributes('-topmost', True)
        windows = mode == 'Windows'
        bg = '#162139' if windows else '#f2f3f8'
        bar.configure(bg=bg, padx=7, pady=6)
        if mode != 'Mac':
            button(bar, '⊞  Start', self.search, '#2161c6', 'white').pack(side='left', padx=3)
        if not windows:
            lights = tk.Canvas(bar, width=43, height=20, bg=bg, highlightthickness=0)
            lights.pack(side='left', padx=5)
            for x, color in zip((2, 16, 30), ('#f36763', '#f5b746', '#42bb77')):
                lights.create_oval(x, 5, x+10, 15, fill=color, outline='')
            lights.bind('<Button-1>', lambda e: self.settings())
        entries = [('Search', self.search), ('Files', self.files), ('Preview', self.pick),
                   ('Windows', lambda: self.search(True)), ('Style', self.settings), ('Restore', self.restore)]
        if not windows and not MAC:
            entries[:2] = [('Finder', self.files), ('Search', self.search)]
        colors = ['#3264d9', '#029abf', '#8b59d8', '#167e68', '#49516c', '#d95335']
        for (label, action), color in zip(entries, colors):
            if windows:
                item = button(bar, label, action, '#283857', 'white', 10)
            else:
                item = dock_item(bar, label, action, color)
            item.pack(side='left', padx=2)
        if windows:
            clock = tk.Label(bar, fg='white', bg=bg, font=(FONT, 10))
            clock.pack(side='right', padx=8)

            def tick():
                from time import strftime
                clock.configure(text=strftime('%H:%M   ·   %a %d %b'))
                clock.after(10000, tick)

            tick()
        bar.update_idletasks()
        left, top, right, bottom = work_area()
        width = right - left if windows else bar.winfo_reqwidth()
        height = bar.winfo_reqheight()
        x = left + (right - left - width) // 2
        y = bottom - height - (0 if windows else 10)
        bar.geometry(f'{width}x{height}+{x}+{y}')
        bar.deiconify()
        if not windows and not MAC:
            import ctypes
            import win32gui
            gdi = ctypes.windll.gdi32
            gdi.CreateRoundRectRgn.restype = ctypes.c_void_p
            region = gdi.CreateRoundRectRgn(0, 0, width+1, height+1, 30, 30)
            hwnd = win32gui.GetParent(bar.winfo_id())
            if region and not ctypes.windll.user32.SetWindowRgn(
                    ctypes.c_void_p(hwnd), ctypes.c_void_p(region), True):
                gdi.DeleteObject(ctypes.c_void_p(region))
        self.notice.set(mode + ' active  ·  Restore returns to the native desktop')
        if shortcut:
            try:
                self.key.enable(self.search)
                self.shortcut.set(True)
            except Exception as exc:
                messagebox.showwarning('Buddy shortcut', str(exc), parent=self.root)
        self.root.withdraw()
        if follow and not windows and not MAC:
            if __package__:
                from .finder import ExplorerFollow
            else:
                from finder import ExplorerFollow
            self.follower = ExplorerFollow(self)
            self.follow.set(True)

    def follow_folder(self, path):
        if self.root.winfo_viewable() or self.root.grab_current():
            return
        if self.palette and hasattr(self.palette, 'go'):
            self.palette.go(path)
            self.palette.show()
        else:
            self.search(folder=path)
        # Raise once; unlike the dock, the browser must not stay above other apps.
        self.palette.attributes('-topmost', True)
        self.palette.after_idle(self.lower_browser)

    def lower_browser(self):
        if self.palette and hasattr(self.palette, 'go'):
            self.palette.attributes('-topmost', False)

    def files(self):
        if self.palette and hasattr(self.palette, 'show'):
            self.palette.refresh()
            self.palette.show()
            return
        self.search(folder=Path.home())

    def pick(self):
        path = filedialog.askopenfilename(parent=self.bar, title='Choose a file to preview')
        if path:
            self.preview(Path(path))

    def hide_search(self):
        if self.palette:
            self.palette.destroy()
            self.palette = None

    def search(self, windows=False, folder=None):
        if not self.bar:
            return
        self.hide_search()
        if folder and not MAC and self.mode in ('Mac', 'Hybrid'):
            if __package__:
                from .finder import Finder
            else:
                from finder import Finder
            self.palette = Finder(self, folder, work_area())
            return
        panel = self.palette = tk.Toplevel(self.root)
        panel.title('Buddy  /  ' + (str(folder) if folder else 'Switch & search'))
        panel.configure(bg=PAPER, padx=14, pady=14)
        panel.attributes('-topmost', True)
        panel.protocol('WM_DELETE_WINDOW', self.hide_search)
        panel.bind('<Escape>', lambda e: self.hide_search())
        if folder:
            panel.bind('<Alt-Up>', lambda e: self.search(folder=folder.parent))
            panel.bind('<Control-Up>', lambda e: self.search(folder=folder.parent))
        query = tk.StringVar(panel)
        entry = tk.Entry(panel, textvariable=query, font=(FONT, 15), relief='flat', fg=INK, bg='white')
        entry.pack(fill='x', ipady=6)
        for action, key in [('Copy', 'c'), ('Cut', 'x'), ('Paste', 'v'), ('SelectAll', 'a')]:
            shortcut = 'Control' if MAC else 'Alt'
            def edit(event, name=action):
                event.widget.event_generate('<<' + name + '>>')
                return 'break'
            entry.bind(f'<{shortcut}-{key}>', edit)
        box = tk.Listbox(panel, width=58, height=12, activestyle='none', font=(FONT, 11),
                         selectbackground=INK, selectforeground='white', bg='white', fg=INK,
                         relief='flat', exportselection=False)
        box.pack(fill='both', expand=True, pady=9)
        if folder:
            try:
                rows = [('Folder' if p.is_dir() else 'File', p.name, p) for p in folder.iterdir()
                        if not p.name.startswith('.')]
                rows.sort(key=lambda row: (row[0] != 'Folder', row[1].casefold()))
                rows.insert(0, ('Folder', '..', folder.parent))
            except OSError as exc:
                messagebox.showerror('Files', str(exc), parent=panel)
                self.hide_search()
                return
        else:
            rows = running()
            if not windows:
                rows += [('Folder', 'Home', Path.home())] + self.apps
        shown = []

        def move(delta):
            if shown:
                index = box.curselection()[0] if box.curselection() else 0
                index = max(0, min(len(shown)-1, index+delta))
                box.selection_clear(0, 'end')
                box.selection_set(index)
                box.see(index)
            return 'break'

        def refresh(*_):
            shown[:] = matches(rows, query.get())
            box.delete(0, 'end')
            for kind, name, _ in shown:
                box.insert('end', f'  {kind}   ·   {name}')
            move(0)

        def choose(side=None, preview=False):
            if not box.curselection():
                return
            kind, name, obj = shown[box.curselection()[0]]
            try:
                if side and kind not in ('Running', 'Window'):
                    self.root.bell()
                    return
                if kind in ('Running', 'Window'):
                    use_window(obj, side)
                elif kind == 'Folder':
                    return self.search(folder=obj)
                elif kind == 'File' and preview:
                    return self.preview(obj)
                else:
                    open_path(obj)
                self.hide_search()
            except Exception as exc:
                messagebox.showerror('Buddy', str(exc), parent=panel)

        query_trace = query.trace_add('write', refresh)

        def clear_trace(event):
            if event.widget is panel:
                query.trace_remove('write', query_trace)

        panel.bind('<Destroy>', clear_trace, add='+')
        refresh()
        entry.bind('<Down>', lambda e: move(1))
        entry.bind('<Up>', lambda e: move(-1))
        entry.bind('<Return>', lambda e: choose())
        box.bind('<Return>', lambda e: choose())
        box.bind('<Double-Button-1>', lambda e: choose())
        if folder:
            box.bind('<space>', lambda e: choose(preview=True))
            button(panel, 'Space · Preview', lambda: choose(preview=True)).pack(side='left')
            button(panel, 'Open in Finder' if MAC else 'Open in Explorer', lambda: open_path(folder)).pack(side='left', padx=4)
        else:
            for side in ('Left', 'Right', 'Fill'):
                button(panel, side, lambda s=side: choose(s)).pack(side='left', padx=2)
                entry.bind('<Control-' + {'Left':'Left','Right':'Right','Fill':'Up'}[side] + '>',
                           lambda e, s=side: choose(s))
        button(panel, 'Open  ↵', choose, ORANGE).pack(side='right')
        panel.update_idletasks()
        left, top, right, bottom = work_area()
        panel.geometry(f'+{left + (right-left-panel.winfo_width())//2}+{top+(bottom-top-panel.winfo_height())//3}')
        entry.focus_force()

    def preview(self, path):
        if MAC:
            subprocess.Popen(['/usr/bin/qlmanage', '-p', str(path)])
            return
        from PIL import Image, ImageTk
        viewer = tk.Toplevel(self.root)
        viewer.title('Preview  ·  ' + path.name)
        viewer.attributes('-topmost', True)
        viewer.bind('<Escape>', lambda e: viewer.destroy())
        viewer.bind('<space>', lambda e: viewer.destroy())
        try:
            if path.suffix.lower() in ('.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp'):
                with Image.open(path) as pic:
                    if pic.width * pic.height > 40000000:
                        raise ValueError('Image too large for a quick preview.')
                    pic.thumbnail((780, 520))
                    viewer.photo = ImageTk.PhotoImage(pic, master=viewer)
                tk.Label(viewer, image=viewer.photo).pack()
            else:
                with path.open('rb') as stream:
                    data = stream.read(65536)
                if b'\0' in data:
                    raise ValueError('Preview supports text and common images.')
                text = tk.Text(viewer, width=78, height=24, wrap='word', padx=16, pady=16)
                text.insert('1.0', data.decode('utf-8-sig'))
                text.configure(state='disabled')
                text.pack(expand=True, fill='both')
        except (ValueError, OSError, Image.DecompressionBombError) as exc:
            tk.Label(viewer, text=str(exc), padx=24, pady=24).pack()
        viewer.focus_force()


def main():
    root = tk.Tk()
    app = Desktop(root)
    if not MAC and ('--finder' in sys.argv or Path(sys.executable).stem == 'BuddyFinder'):
        app.select('Mac')
        app.follow.set(True)
        app.apply()
        app.files()
    if MAC and '--parent' in sys.argv:
        parent_pid = int(sys.argv[sys.argv.index('--parent') + 1])

        def check_parent():
            if os.getppid() != parent_pid:
                root.destroy()
            else:
                root.after(1500, check_parent)

        check_parent()
    root.mainloop()


if __name__ == '__main__':
    main()
