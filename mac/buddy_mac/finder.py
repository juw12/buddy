"""Mac-style browser for real local folders on Windows. No file associations changed."""
import os
import queue
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import font, messagebox

import win32api
import win32file
from PIL import Image, ImageDraw, ImageTk

SIDEBAR = '#edf0f5'
INK = '#282c35'
BLUE = '#087af5'
GRAY = '#717783'
FONT = 'Segoe UI'
# Windows can keep a share read blocked after we stop waiting for it. Bound the
# number of reads across repeated Finder opens, without holding a Tk reference.
_NETWORK_SLOTS = threading.BoundedSemaphore(2)
_NETWORK_TIMEOUT = 20


def scan_share(path, result):
    try:
        result.put(read_rows(path))
    except (OSError, ValueError) as exc:
        result.put(exc)
    finally:
        _NETWORK_SLOTS.release()



def places():
    from win32com.shell import shell, shellcon
    home = Path.home()
    result = [('Home', home)]
    for name, key in [('Desktop', 'DESKTOPDIRECTORY'), ('Documents', 'PERSONAL'),
                      ('Downloads', None), ('Pictures', 'MYPICTURES'),
                      ('Music', 'MYMUSIC'), ('Videos', 'MYVIDEO')]:
        path = home / name
        try:
            if key:
                path = Path(shell.SHGetFolderPath(0, getattr(shellcon, 'CSIDL_' + key), 0, 0))
            else:
                import winreg
                location = r'Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders'
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, location) as registry:
                    value = winreg.QueryValueEx(registry, '{374DE290-123F-4565-9164-39C4925E467B}')[0]
                    path = Path(os.path.expandvars(value))
        except (OSError, AttributeError):
            pass
        if network_folder(path) or path.is_dir():
            result.append((name, path))
    return result


def tab_handle(window):
    """IShellBrowser identifies a tab even when IWebBrowser2.HWND is shared."""
    import pythoncom
    from win32com.shell import shell
    provider = window._oleobj_.QueryInterface(pythoncom.IID_IServiceProvider)
    browser = provider.QueryService(shell.SID_STopLevelBrowser, shell.IID_IShellBrowser)
    return browser.GetWindow()


def active_entries(hwnd, entries):
    import win32gui as gui
    # On Windows 11 several browser objects can have the same frame handle.
    tab = gui.FindWindowEx(hwnd, 0, 'ShellTabWindowClass', None)
    if not tab:
        return entries if len(entries) == 1 else []
    visible = []
    while tab:
        if gui.IsWindowVisible(tab):
            visible.append(tab)
        tab = gui.FindWindowEx(hwnd, tab, 'ShellTabWindowClass', None)
    if len(visible) != 1:
        return []
    matches = []
    for entry in entries:
        try:
            handle = tab_handle(entry)
            if handle == visible[0] or gui.IsChild(visible[0], handle):
                matches.append(entry)
        except Exception:
            continue
    return matches if len(matches) == 1 else []


def explorer_locations(active_only=True, frame=None):
    """Resolve visible tabs before reading paths, including when a virtual tab is selected."""
    import win32com.client
    frames = {}
    try:
        for window in win32com.client.Dispatch('Shell.Application').Windows():
            try:
                hwnd = int(window.HWND)
                if frame is None or hwnd == frame:
                    frames.setdefault(hwnd, []).append(window)
            except Exception:
                continue
    except Exception:
        return None
    locations = {}
    for hwnd, entries in frames.items():
        try:
            selected = active_entries(hwnd, entries) if active_only else entries
            for entry in selected:
                path = Path(entry.Document.Folder.Self.Path)
                if path.is_absolute():
                    locations.setdefault(hwnd, []).append(path)
        except Exception:
            continue  # Window closed during enumeration or a virtual location.
    return locations


def network_folder(path):
    if path.drive.startswith('\\\\'):
        return not path.drive.startswith(('\\\\?\\', '\\\\.\\'))
    return len(path.drive) == 2 and win32file.GetDriveType(path.anchor) == 4


def supported_folder(path):
    return network_folder(path) or (
        len(path.drive) == 2 and win32file.GetDriveType(path.anchor) == 3
    )


def explorer_paths():
    locations = explorer_locations(active_only=False) or {}
    return list(dict.fromkeys(path for paths in locations.values() for path in paths))


# Explorer can stop answering COM while a tab reconnects to a drive. A single
# worker bounds the number of calls; it never touches Tcl or retains a widget.
_shell_jobs = queue.Queue(maxsize=2)
_shell_thread = None


def _shell_worker():
    import pythoncom
    pythoncom.CoInitialize()
    try:
        while True:
            task, reply, deadline = _shell_jobs.get()
            try:
                if time.monotonic() >= deadline:
                    reply.put(None)
                else:
                    reply.put(task())
            except Exception:
                reply.put(None)
            finally:
                _shell_jobs.task_done()
                del task, reply
    finally:
        pythoncom.CoUninitialize()


def shell_request(task, timeout):
    # Called on the UI thread. Don't add work to an already saturated queue.
    global _shell_thread
    if _shell_thread is None or not _shell_thread.is_alive():
        _shell_thread = threading.Thread(target=_shell_worker, name='Buddy Explorer', daemon=True)
        _shell_thread.start()
    reply = queue.SimpleQueue()
    try:
        _shell_jobs.put_nowait((task, reply, time.monotonic() + timeout))
    except queue.Full:
        reply.put(None)
    return reply


class ExplorerFollow:
    """Mirror new, stable, foreground folder visits once per Explorer window."""
    def __init__(self, owner):
        self.owner = owner
        self.seen = {}
        self.request = None
        self.started = 0.0
        self.frame = None
        self.candidate = None
        self.skip = None
        self.timer = owner.root.after(250, self.tick)

    def stop(self):
        if self.timer is not None:
            self.owner.root.after_cancel(self.timer)
            self.timer = None
        self.seen.clear()
        self.request = None
        self.candidate = None

    def changed(self, hwnd, locations):
        # An ambiguous tab selection must not send an unrelated directory to Finder.
        if len(self.seen) > 64:
            import win32gui
            self.seen = {key: paths for key, paths in self.seen.items() if win32gui.IsWindow(key)}
        paths = locations.get(hwnd, [])
        if len(paths) != 1 or self.seen.get(hwnd) == paths:
            self.candidate = None
            return None
        path = paths[0]
        if self.candidate != (hwnd, path):
            self.candidate = (hwnd, path)
            return None
        self.candidate = None
        self.seen[hwnd] = paths
        if self.skip:
            skipped, until = self.skip
            self.skip = None
            if skipped == path and time.monotonic() <= until:
                return None
        return path

    def tick(self):
        import win32gui as gui
        self.timer = None
        delay = 200
        try:
            hwnd = gui.GetForegroundWindow()
            if not hwnd or gui.GetClassName(hwnd) not in ('CabinetWClass', 'ExploreWClass'):
                self.candidate = self.request = self.frame = None
                return
            if self.frame != hwnd:
                self.candidate = self.request = None
                self.frame = hwnd
            if self.request is None:
                self.started = time.monotonic()
                self.request = shell_request(lambda: explorer_locations(frame=hwnd), 2)
                delay = 45
                return
            # Discard responses held across a slow shell call or a suspended UI.
            if time.monotonic() - self.started > 2:
                self.candidate = self.request = None
                return
            try:
                locations = self.request.get_nowait()
            except queue.Empty:
                delay = 45
                return
            self.request = None
            if locations is None or gui.GetForegroundWindow() != hwnd:
                self.candidate = None
                return
            path = self.changed(hwnd, locations)
            if path and supported_folder(path) and gui.GetForegroundWindow() == hwnd:
                self.owner.follow_folder(path)
        except (gui.error, OSError):
            self.candidate = self.request = None
        finally:
            if self.owner.follower is self:
                self.timer = self.owner.root.after(delay, self.tick)


def read_rows(path):
    with os.scandir(path) as items:
        rows = []
        for item in items:
            if item.name.startswith('.'):
                continue
            try:
                info = item.stat(follow_symlinks=False)
                if info.st_file_attributes & 6:
                    continue
                rows.append((Path(item.path), item.is_dir(), info.st_size))
            except OSError:
                continue
    return rows


def folder_art():
    """Draw the tab, paper edge and shaded blue cover at double resolution."""
    image = Image.new('RGBA', (160, 134))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((5, 21, 155, 130), 12, fill='#c7deed')
    draw.rounded_rectangle((5, 5, 65, 51), 11, fill='#3999de')
    draw.polygon([(52, 5), (62, 6), (80, 20), (48, 22)], fill='#3999de')
    draw.rounded_rectangle((5, 17, 155, 118), 12, fill='#3999de')
    draw.rounded_rectangle((9, 24, 151, 100), 8, fill='#e6faff')
    mask = Image.new('L', image.size)
    ImageDraw.Draw(mask).rounded_rectangle((4, 29, 156, 126), 11, fill=255)
    cover = Image.new('RGBA', image.size)
    brush = ImageDraw.Draw(cover)
    for y in range(29, 127):
        t = (y - 29) / 97
        brush.line((0, y, 160, y), fill=(int(143-71*t), int(224-44*t), 253))
    image.paste(cover, mask=mask)
    return image


def short(text, limit):
    if len(text) <= limit:
        return text
    return text[:limit-7] + '…' + text[-6:]


_PREVIEW_READS = threading.BoundedSemaphore(2)
_TEXT_BYTES = 65536


def preview_data(path):
    """Read a bounded preview without invoking the default application."""
    from PIL import ImageOps
    if path.suffix.lower() in ('.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp', '.tif', '.tiff'):
        with Image.open(path) as picture:
            width, height = picture.size
            if width * height > 40000000:
                raise ValueError('Image too large for a quick preview.')
            picture.thumbnail((248, 296))
            thumb = ImageOps.exif_transpose(picture).convert('RGBA')
        return 'image', thumb, f'{width:,} × {height:,} px'
    import codecs
    with path.open('rb') as stream:
        data = stream.read(_TEXT_BYTES + 1)
    truncated = len(data) > _TEXT_BYTES
    data = data[:_TEXT_BYTES]
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encoding = 'utf-16'
    elif b'\0' in data:
        return 'info', 'No quick preview for this file type.', ''
    else:
        encoding = 'utf-8-sig'
    try:
        text = codecs.getincrementaldecoder(encoding)().decode(data, final=not truncated)
    except UnicodeDecodeError:
        return 'info', 'No quick preview for this encoding.', ''
    detail = 'First 64 KB' if truncated else f'{len(text.splitlines()):,} lines'
    return 'text', text, detail


def load_preview(path, result):
    try:
        result.put(preview_data(path))
    except Exception as exc:
        result.put(('info', f'Preview unavailable: {exc}', ''))
    finally:
        _PREVIEW_READS.release()


class FolderTab:
    """A snapshot of one tab, held in memory only. No extra folder reads on switch."""
    def __init__(self, browser):
        self.folder = browser.folder
        self.history = browser.history.copy()
        self.index = browser.index
        self.rows = browser.rows
        self.query = '' if browser.editing else browser.query.get()
        self.grid = browser.grid_view
        self.offset = browser.offset
        self.selected = browser.selected

    def restore(self, browser):
        browser.folder = self.folder
        browser.history = self.history.copy()
        browser.index = self.index
        browser.rows = self.rows
        browser.editing = False
        browser.grid_view = self.grid
        browser.query.set(self.query)
        browser.selected = self.selected if self.selected < len(browser.visible) else -1
        browser.offset = self.offset
        browser.title('Buddy Finder · ' + (self.folder.name or str(self.folder)))
        browser.layout()
        browser.canvas.focus_set()


class Finder(tk.Toplevel):
    def __init__(self, owner, folder, area):
        super().__init__(owner.root)
        self.withdraw()
        self.owner = owner
        self.area = area
        self.overrideredirect(True)
        self.configure(bg='#aab1bc', padx=1, pady=1)
        left, top, right, bottom = area
        width = min(984, right-left-36)
        height = min(594, bottom-top-110)
        self.geometry(f'{width}x{height}+{(left+right-width)//2}+{top+(bottom-top-height-74)//2}')
        self.full = False
        self.pending = None
        self.folder = None
        self.history = []
        self.index = -1
        self.grid_view = True
        self.selected = -1
        self.rows = []
        self.visible = []
        self.tabs = [None]
        self.active = 0
        if not hasattr(owner, 'finder_pins'):
            owner.finder_pins = []
        self.pins = owner.finder_pins
        self.side_offset = self.side_max = 0
        self.favorites = places()
        self.explorer = []
        self.sidebar_timer = None
        self.drives = [Path(s) for s in win32api.GetLogicalDriveStrings().split(chr(0)) if s]
        art = folder_art()
        self.icons = [ImageTk.PhotoImage(art.resize(size, Image.Resampling.LANCZOS), master=self)
                      for size in ((72, 60), (23, 19))]
        self.body_font = font.Font(self, family=FONT, size=-13)
        self.side = tk.Canvas(self, bg=SIDEBAR, width=194, highlightthickness=0)
        self.side.pack(side='left', fill='y')
        tk.Frame(self, bg='#d9dfe6', width=1).pack(side='left', fill='y')
        self.top = tk.Canvas(self, bg='#fafbfc', height=60, highlightthickness=0)
        self.top.pack(fill='x')
        self.tab_bar = tk.Canvas(self, bg='#e9edf3', height=33, highlightthickness=0)
        self.tab_bar.pack(fill='x')
        self.side.bind('<MouseWheel>', self.scroll_side)
        self.query = tk.StringVar(self)
        self.entry = tk.Entry(self.top, bg='#e9ecf1', fg=INK, relief='flat',
                              font=(FONT, -14), textvariable=self.query)
        self.query_trace = self.query.trace_add('write', self.filter)
        self.foot = tk.Canvas(self, bg='#f8f9fb', height=36, highlightthickness=0)
        self.foot.pack(side='bottom', fill='x')
        self.preview_open = False
        self.preview_target = self.preview_timer = self.thumbnail = None
        self.preview_panel = tk.Frame(self, width=270, bg='#f7f8fb')
        self.preview_panel.pack_propagate(False)
        self.canvas = tk.Canvas(self, bg='white', highlightthickness=0, takefocus=True)
        self.canvas.pack(fill='both', expand=True)
        self.canvas.bind('<Configure>', self.layout)
        self.bind('<MouseWheel>', self.scroll)
        self.canvas.bind('<Home>', lambda e: self.scroll_to(0))
        self.canvas.bind('<End>', lambda e: self.scroll_to(self.maximum))
        self.canvas.bind('<Button-1>', self.click)
        self.canvas.bind('<Double-Button-1>', self.activate)
        self.canvas.bind('<Button-3>', self.menu)
        self.canvas.bind('<Return>', self.open_selected)
        self.canvas.bind('<space>', self.preview)
        self.canvas.bind('<BackSpace>', lambda e: self.step(-1))
        for key in ('Left', 'Right', 'Up', 'Down'):
            self.canvas.bind('<' + key + '>', self.arrow)
        for widget in (self.top, self.side):
            widget.bind('<Button-1>', self.start_drag)
            widget.bind('<B1-Motion>', self.drag)
        self.bind('<Control-t>', lambda e: self.new_tab())
        self.bind('<Control-w>', lambda e: self.close_tab())
        self.bind('<Control-Tab>', lambda e: self.switch_tab(self.active+1))
        self.bind('<Control-Shift-Tab>', lambda e: self.switch_tab(self.active-1))
        self.bind('<Control-d>', lambda e: self.toggle_pin(self.folder))
        self.bind('<Control-f>', lambda e: self.entry.focus_set())
        self.bind('<Control-l>', self.edit_path)
        self.entry.bind('<Return>', self.submit)
        self.bind('<Alt-Left>', lambda e: self.step(-1))
        self.bind('<Alt-Right>', lambda e: self.step(1))
        self.bind('<Alt-Up>', lambda e: self.go(self.folder.parent))
        self.bind('<F5>', self.refresh)
        self.bind('<Escape>', self.escape)
        self.editing = False
        self.origin = None
        self.go(folder)
        if self.folder is None:
            self.go(Path.home())
        self.load_sidebar()
        self.show()

    def new_tab(self, folder=None):
        self.cancel_load()
        self.tabs[self.active] = FolderTab(self)
        self.tabs.insert(self.active + 1, None)
        self.active += 1
        self.history = [self.folder]
        self.index = 0
        self.editing = False
        self.query.set('')
        self.draw_tabs()
        if folder is not None:
            self.go(folder)
        self.canvas.focus_set()
        return 'break'

    def switch_tab(self, index):
        index %= len(self.tabs)
        if index != self.active:
            self.cancel_load()
            self.tabs[self.active] = FolderTab(self)
            self.active = index
            target = self.tabs[index]
            self.tabs[index] = None
            target.restore(self)
        return 'break'

    def close_tab(self, index=None):
        if len(self.tabs) == 1:
            self.owner.hide_search()
            return 'break'
        if index is None:
            index = self.active
        if self.active == index:
            self.switch_tab(index-1 if index else 1)
        self.tabs.pop(index)
        if index < self.active:
            self.active -= 1
        self.draw_tabs()
        return 'break'

    def toggle_pin(self, path):
        if path in self.pins:
            self.pins.remove(path)
        else:
            self.pins.insert(0, path)
        self.side_offset = 0
        self.draw_side()
        self.draw_tabs()
        return 'break'

    def draw_tabs(self):
        bar = self.tab_bar
        if hasattr(bar, 'targets'):
            bar.targets.clear()
        bar.delete('all')
        width = bar.winfo_width()
        if width < 100:
            return
        count = len(self.tabs)
        capacity = max(1, (width-102)//126)
        start = max(0, min(self.active - capacity + 1, count-capacity))
        span = (width-102) // min(count, capacity)
        for i in range(start, min(count, start+capacity)):
            x = (i-start)*span
            current = i == self.active
            path = self.folder if current else self.tabs[i].folder
            title = path.name or str(path)
            color = 'white' if current else '#e9edf3'
            bar.create_rectangle(x, 0, x+span, 33, fill=color, width=0)
            bar.create_line(x+span-1, 6, x+span-1, 27, fill='#d5dbe4')
            bar.create_image(x+17, 16, image=self.icons[1])
            bar.create_text(x+34, 16, text=short(title, max(8, (span-66)//8)),
                            font=(FONT, -13), fill=INK if current else GRAY, anchor='w')
            self.action(bar, x, 0, span-28, 33, lambda n=i: self.switch_tab(n))
            if count > 1:
                bar.create_text(x+span-15, 16, text='×', fill=GRAY, font=(FONT, -16))
                self.action(bar, x+span-28, 0, 28, 33, lambda n=i: self.close_tab(n))
        star = '★' if self.folder in self.pins else '☆'
        for i, (label, action) in enumerate([(star, lambda: self.toggle_pin(self.folder)),
                                               ('+', self.new_tab), ('⋯', self.tab_menu)]):
            x = width-85 + 34*i
            bar.create_text(x, 15, text=label, font=('Segoe UI Symbol', -20), fill=BLUE if i == 0 else INK)
            self.action(bar, x-16, 0, 33, 33, action)

    def tab_menu(self):
        menu = tk.Menu(self, tearoff=False)
        for i, tab in enumerate(self.tabs):
            path = self.folder if i == self.active else tab.folder
            menu.add_command(label=('✓  ' if i == self.active else '    ') + str(path),
                             command=lambda n=i: self.switch_tab(n))
        menu.add_separator()
        menu.add_command(label='New tab    Ctrl+T', command=self.new_tab)
        menu.add_command(label='Close tab    Ctrl+W', command=self.close_tab)
        menu.add_command(label='Pin / Unpin    Ctrl+D', command=lambda: self.toggle_pin(self.folder))
        try:
            menu.tk_popup(self.tab_bar.winfo_rootx()+self.tab_bar.winfo_width()-90,
                          self.tab_bar.winfo_rooty()+32)
        finally:
            menu.destroy()

    def scroll_side(self, event):
        self.side_offset = min(self.side_max, max(0, self.side_offset-int(event.delta*0.6)))
        self.draw_side()
        return 'break'

    def show(self):
        self.deiconify()
        self.lift()
        self.canvas.focus_force()

    def start_drag(self, event):
        self.origin = None
        if 'action' not in event.widget.gettags('current'):
            self.origin = event.x_root-self.winfo_x(), event.y_root-self.winfo_y()

    def drag(self, event):
        if self.origin and not self.full:
            x = max(0, event.x_root-self.origin[0])
            y = max(0, min(self.area[3]-100, event.y_root-self.origin[1]))
            self.geometry(f'+{x}+{y}')

    def toggle_size(self):
        if self.full:
            self.geometry(self.previous)
        else:
            self.previous = self.geometry()
            x, y, right, bottom = self.area
            self.geometry(f'{right-x}x{bottom-y-82}+{x}+{y}')
        self.full = not self.full

    def escape(self, event):
        if self.pending is not None:
            self.cancel_load()
            self.draw()
        elif self.preview_open:
            self.hide_preview()
        elif self.editing or self.query.get():
            self.editing = False
            self.query.set('')
            self.canvas.focus_set()
        else:
            self.owner.hide_search()

    def edit_path(self, event):
        self.editing = True
        self.query.set(str(self.folder))
        self.entry.focus_set()
        self.entry.select_range(0, 'end')

    def submit(self, event):
        if self.editing:
            target = Path(self.query.get()).expanduser()
            self.go((self.folder / target).absolute())
        elif self.visible:
            self.selected = 0
            self.canvas.focus_set()
            self.draw()

    def load_sidebar(self):
        if self.sidebar_timer is not None:
            self.after_cancel(self.sidebar_timer)
        reply = shell_request(explorer_paths, 4)
        deadline = time.monotonic() + 4

        def update_sidebar():
            self.sidebar_timer = None
            if time.monotonic() > deadline:
                return
            try:
                paths = reply.get_nowait()
            except queue.Empty:
                self.sidebar_timer = self.after(100, update_sidebar)
                return
            if paths is not None:
                self.explorer = paths
                self.draw_side()

        self.sidebar_timer = self.after(100, update_sidebar)

    def refresh(self, event=None):
        self.load_sidebar()
        self.go(self.folder)

    def cancel_load(self):
        if self.pending is not None:
            self.after_cancel(self.pending)
            self.pending = None

    def destroy(self):
        self.reset_preview()
        if self.sidebar_timer is not None:
            self.after_cancel(self.sidebar_timer)
            self.sidebar_timer = None
        self.cancel_load()
        self.query.trace_remove('write', self.query_trace)
        super().destroy()

    def load_share(self, path, position):
        result = queue.SimpleQueue()
        deadline = time.monotonic() + _NETWORK_TIMEOUT
        started = False

        def poll():
            nonlocal started
            self.pending = None
            if not started and time.monotonic() < deadline and _NETWORK_SLOTS.acquire(False):
                worker = threading.Thread(target=scan_share, args=(path, result), daemon=True)
                try:
                    worker.start()
                except RuntimeError as exc:
                    _NETWORK_SLOTS.release()
                    result.put(exc)
                started = True
            try:
                rows = result.get_nowait()
            except queue.Empty:
                if time.monotonic() < deadline:
                    self.pending = self.after(80, poll)
                    return
                rows = TimeoutError('Network folder timed out. Check your connection and retry.')
            if isinstance(rows, Exception):
                self.draw()
                messagebox.showerror('Cannot open network folder', str(rows), parent=self)
            else:
                self.display_folder(path, position, rows)

        self.pending = self.after(80, poll)
        self.draw()

    def go(self, path, position=None):
        path = Path(path)
        self.cancel_load()
        if network_folder(path):
            if self.folder is None:
                home = Path.home()
                if network_folder(home):
                    self.display_folder(home, None, [])
                else:
                    self.go(home)
            self.load_share(path, position)
            return
        try:
            rows = read_rows(path)
        except OSError as exc:
            messagebox.showerror('Could not open folder', str(exc), parent=self)
            return
        self.display_folder(path, position, rows)

    def display_folder(self, path, position, rows):
        if position is not None:
            self.index = position
        elif path != self.folder:
            self.history[self.index+1:] = [path]
            self.index += 1
        self.folder = path
        self.title('Buddy Finder · ' + (path.name or str(path)))
        self.rows = sorted(rows, key=lambda row: (not row[1], row[0].name.casefold()))
        self.editing = False
        self.query.set('')
        self.canvas.focus_set()
        self.layout()

    def step(self, delta):
        position = self.index + delta
        if 0 <= position < len(self.history):
            self.go(self.history[position], position)

    def filter(self, *_):
        if self.editing:
            return
        term = self.query.get().casefold()
        self.visible = [row for row in self.rows if term in row[0].name.casefold()]
        self.selected = -1
        self.offset = 0
        self.draw()

    def action(self, canvas, x, y, w, h, command):
        def hit(event):
            for left, top, right, bottom, callback in canvas.targets:
                if left <= event.x < right and top <= event.y < bottom:
                    return callback
            return None

        def click(event):
            self.origin = None
            command = hit(event)
            if command:
                command()
            else:
                self.start_drag(event)

        if not hasattr(canvas, 'targets'):
            canvas.targets = []
            canvas.bind('<Button-1>', click)
            canvas.bind('<Motion>', lambda e: canvas.configure(cursor='hand2' if hit(e) else ''))
        canvas.targets.append((x, y, x+w, y+h, command))

    def layout(self, event=None):
        if self.folder is None:
            return
        self.draw_side()
        self.draw_tabs()
        self.draw_top()
        self.draw()

    def draw_side(self):
        c = self.side
        if hasattr(c, 'targets'):
            c.targets.clear()
        c.delete('all')
        for x, color, action in [(24, '#ff6058', self.owner.hide_search),
                                 (45, '#ffbd44', self.withdraw), (66, '#27c840', self.toggle_size)]:
            c.create_oval(x-7, 23, x+7, 37, fill=color, width=0)
            self.action(c, x-9, 21, 18, 18, action)
        y = 74
        drives = [('Network ' + p.drive if network_folder(p) else 'Local disk (' + p.drive + ')', p)
                  for p in self.drives]
        groups = [('Pinned', [(p.name or str(p), p) for p in self.pins]),
                  ('Favorites', self.favorites),
                  ('Open in Explorer', [(p.name or str(p), p) for p in self.explorer[:3]]),
                  ('Locations', drives)]
        symbols = {'Home': '⌂', 'Desktop': '▣', 'Documents': '▤', 'Downloads': '↓',
                   'Pictures': '▧', 'Music': '♫', 'Videos': '▷'}
        extent = sum(39 + len(entries)*32 for _, entries in groups if entries)
        self.side_max = max(0, y+extent-c.winfo_height())
        self.side_offset = min(self.side_max, self.side_offset)
        y -= self.side_offset
        for title, entries in groups:
            if not entries:
                continue
            if 62 <= y <= c.winfo_height():
                c.create_text(18, y, text=title, anchor='w', font=(FONT, -12, 'bold'), fill=GRAY)
            y += 27
            for name, path in entries:
                if y < 68 or y+15 > c.winfo_height():
                    y += 32
                    continue
                if self.folder == path:
                    c.create_line(23, y, 171, y, width=29, capstyle='round', fill='#d9e1ec')
                c.create_text(29, y, text=symbols.get(name, '▱'), font=('Segoe UI Symbol', -19), fill=BLUE)
                c.create_text(47, y, text=short(name, 19), anchor='w', font=(FONT, -14), fill=INK)
                self.action(c, 10, y-14, 173, 29, lambda p=path: self.go(p))
                y += 32
            y += 12

    def view(self, grid):
        self.grid_view = grid
        self.offset = 0
        self.draw_top()
        self.draw()

    def draw_top(self):
        c = self.top
        if hasattr(c, 'targets'):
            c.targets.clear()
        c.delete('all')
        width = c.winfo_width()
        c.create_line(0, 59, width, 59, fill='#dfe2e7')
        for x, label, action, enabled in [
                (25, '‹', lambda: self.step(-1), self.index > 0),
                (56, '›', lambda: self.step(1), self.index+1 < len(self.history)),
                (89, '↑', lambda: self.go(self.folder.parent), True)]:
            c.create_text(x, 28, text=label, font=(FONT, -25), fill=INK if enabled else '#bec3cc')
            self.action(c, x-14, 9, 29, 40, action)
        name = 'Home' if self.folder == Path.home() else self.folder.name or str(self.folder)
        c.create_text(117, 29, text=short(name, max(10, (width-425)//9)),
                      anchor='w', font=(FONT, -17, 'bold'), fill=INK)
        for x, grid in [(width-270, True), (width-232, False)]:
            if self.grid_view == grid:
                c.create_line(x-5, 30, x+5, 30, width=30, capstyle='round', fill='#e1e6ed')
            if grid:
                for dx in (-8, 2):
                    for dy in (22, 32):
                        c.create_rectangle(x+dx, dy, x+dx+6, dy+6, outline=INK)
            else:
                for dy in (24, 30, 36):
                    c.create_line(x-8, dy, x+8, dy, fill=INK, width=2)
            self.action(c, x-17, 13, 34, 34, lambda value=grid: self.view(value))
        c.create_line(width-184, 30, width-31, 30, fill='#e9ecf1', width=30, capstyle='round')
        c.create_oval(width-189, 23, width-179, 33, outline=GRAY, width=2)
        c.create_line(width-180, 32, width-175, 37, fill=GRAY, width=2)
        c.create_window(width-166, 30, width=135, anchor='w', window=self.entry)

    def draw(self):
        c = self.canvas
        c.delete('all')
        width, height = c.winfo_width(), c.winfo_height()
        self.cols = max(1, (width-16)//122) if self.grid_view else 1
        self.spacing = max(1, (width-16)//self.cols)
        self.pitch = 113 if self.grid_view else 34
        total = (len(self.visible)+self.cols-1)//self.cols
        self.maximum = max(0, total*self.pitch+18-height)
        self.offset = min(self.maximum, max(0, self.offset))
        first = (self.offset//self.pitch)*self.cols
        last = first + (height//self.pitch + 3)*self.cols
        for i in range(first, min(last, len(self.visible))):
            path, folder, size = self.visible[i]
            x = 8 + (i % self.cols)*self.spacing
            y = 9 + (i//self.cols)*self.pitch-self.offset
            selected = self.selected == i
            if self.grid_view:
                cx = x + self.spacing//2
                if selected:
                    c.create_rectangle(cx-43, y+2, cx+43, y+73, fill='#e8edf5', width=0)
                if folder:
                    c.create_image(cx, y+38, image=self.icons[0])
                else:
                    c.create_polygon(cx-22, y+9, cx+10, y+9, cx+22, y+21, cx+22, y+67,
                                     cx-22, y+67, fill='#f6f9fc', outline='#bbc7d5')
                    c.create_polygon(cx+10, y+9, cx+22, y+21, cx+10, y+21, fill='#cbd6e3')
                    c.create_text(cx, y+46, text=path.suffix[1:6].upper() or 'FILE',
                                  fill='#527ca7', font=(FONT, -11, 'bold'))
                label = path.name
                limit = len(label)
                while self.body_font.measure(label) > self.spacing-15 and limit > 8:
                    limit = min(30, limit-1)
                    label = short(path.name, limit)
                if selected:
                    half = self.body_font.measure(label)//2+4
                    c.create_rectangle(cx-half, y+76, cx+half, y+97, fill=BLUE, width=0)
                c.create_text(cx, y+86, text=label, font=self.body_font, fill='white' if selected else INK)
            else:
                color = 'white' if selected else INK
                fill = BLUE if selected else ('#f5f7fa' if i % 2 else 'white')
                c.create_rectangle(x, y, width-9, y+33, fill=fill, width=0)
                if folder:
                    c.create_image(x+20, y+16, image=self.icons[1])
                else:
                    c.create_text(x+20, y+16, text='▤', fill=color, font=(FONT, -19))
                c.create_text(x+42, y+16, text=short(path.name, max(14, (width-210)//9)),
                              font=self.body_font, anchor='w', fill=color)
                info = 'Folder' if folder else f'{size:,} bytes'
                c.create_text(width-25, y+16, text=info, anchor='e', fill='white' if selected else GRAY)
        if self.maximum:
            h = max(20, height*height//(height+self.maximum))
            y = self.offset*(height-h)//self.maximum
            c.create_line(width-5, y+3, width-5, y+h-3, fill='#c6cbd3', width=5, capstyle='round')
        if not self.visible:
            label = 'No matches' if self.query.get() else 'This folder is empty'
            c.create_text(width//2, height//2, text=label, font=(FONT, -16), fill=GRAY)
        if hasattr(self.foot, 'targets'):
            self.foot.targets.clear()
        self.foot.delete('all')
        trail = '   ›   '.join(self.folder.parts[-4:])
        if self.selected >= 0:
            trail = self.visible[self.selected][0].name
        if self.pending is not None:
            trail = 'Loading network folder…    Esc to cancel'
        self.foot.create_text(18, 18, text=short(trail, max(12, (width-155)//9)),
                              font=(FONT, -12), fill=GRAY, anchor='w')
        self.foot.create_text(width-18, 18, text=f'{len(self.visible):,} items',
                              font=(FONT, -12), fill=GRAY, anchor='e')
        self.action(self.foot, 0, 0, width-120, 35, lambda: self.edit_path(None))
        self.update_preview()

    def scroll_to(self, value):
        self.offset = value
        self.draw()

    def scroll(self, event):
        self.offset -= int(event.delta*0.7)
        self.draw()

    def click(self, event):
        self.canvas.focus_set()
        col = (event.x-8)//self.spacing
        index = (event.y+self.offset-9)//self.pitch*self.cols + col
        self.selected = index if 0 <= index < len(self.visible) and 0 <= col < self.cols else -1
        self.draw()

    def arrow(self, event):
        if not self.visible:
            return
        delta = {'Left': -1, 'Right': 1, 'Up': -self.cols, 'Down': self.cols}[event.keysym]
        self.selected = max(0, min(self.selected+delta, len(self.visible)-1))
        y = self.selected//self.cols*self.pitch
        self.offset = min(y, max(self.offset, y+self.pitch+12-self.canvas.winfo_height()))
        self.draw()

    def activate(self, event):
        self.click(event)
        self.open_selected()

    def open_selected(self, event=None):
        if self.selected < 0:
            return
        path, folder, _ = self.visible[self.selected]
        if folder:
            self.go(path)
        else:
            try:
                os.startfile(path)
            except OSError as exc:
                messagebox.showerror('Cannot open', str(exc), parent=self)

    def preview(self, event=None):
        if self.preview_open:
            self.hide_preview()
        elif self.visible:
            if self.selected < 0:
                self.selected = 0
            self.preview_open = True
            self.preview_panel.pack(side='right', fill='y', before=self.canvas)
            self.draw()
        return 'break'

    def hide_preview(self):
        self.preview_open = False
        self.preview_panel.pack_forget()
        self.reset_preview()
        self.canvas.focus_set()

    def reset_preview(self):
        if self.preview_timer is not None:
            self.after_cancel(self.preview_timer)
            self.preview_timer = None
        self.preview_target = None
        self.thumbnail = None
        for widget in self.preview_panel.winfo_children():
            widget.destroy()

    def update_preview(self):
        if not self.preview_open:
            return
        target = self.visible[self.selected] if self.selected >= 0 else None
        if target == self.preview_target and self.preview_panel.winfo_children():
            return
        self.reset_preview()
        self.preview_target = target
        bg = '#f7f8fb'
        header = tk.Frame(self.preview_panel, bg=bg)
        header.pack(fill='x', padx=13, pady=9)
        tk.Label(header, text='Preview', font=(FONT, -14, 'bold'), bg=bg, fg=INK).pack(side='left')
        close = tk.Label(header, text='×', font=(FONT, -21), bg=bg, fg=GRAY, cursor='hand2')
        close.pack(side='right')
        close.bind('<Button-1>', lambda event: self.hide_preview())
        if target:
            path, folder, size = target
            tk.Label(self.preview_panel, text=path.name, bg=bg, fg=INK, wraplength=236,
                     font=(FONT, -13, 'bold')).pack(padx=10, pady=6)
            detail = 'Folder' if folder else f'{size:,} bytes'
            tk.Label(self.preview_panel, text=detail, bg=bg, fg=GRAY, font=(FONT, -12)).pack(pady=(0, 8))
        note = tk.Label(self.preview_panel, bg=bg, fg=GRAY, font=(FONT, -12), wraplength=240)
        note.pack(side='bottom', pady=9)
        if not target:
            note.configure(text='Select a file to preview it here.')
            return
        if folder:
            tk.Label(self.preview_panel, image=self.icons[0], bg=bg).pack(pady=25)
            note.configure(text='Double-click to open this folder.')
            return
        note.configure(text='Loading…')
        result = queue.SimpleQueue()
        deadline = time.monotonic() + 10
        started = False

        def poll():
            nonlocal started
            self.preview_timer = None
            if time.monotonic() >= deadline:
                note.configure(text='Preview timed out. Select the file again to retry.')
                return
            if not started and _PREVIEW_READS.acquire(False):
                worker = threading.Thread(target=load_preview, args=(path, result), daemon=True)
                try:
                    worker.start()
                except RuntimeError:
                    _PREVIEW_READS.release()
                    note.configure(text='Preview unavailable.')
                    return
                started = True
            try:
                kind, data, caption = result.get_nowait()
            except queue.Empty:
                self.preview_timer = self.after(60, poll)
                return
            note.configure(text=caption if kind != 'info' else data)
            if kind == 'image':
                self.thumbnail = ImageTk.PhotoImage(data, master=self)
                tk.Label(self.preview_panel, image=self.thumbnail, bg=bg).pack(pady=8)
            elif kind == 'text':
                text = tk.Text(self.preview_panel, wrap='word', relief='flat', bg='white', fg=INK,
                               padx=9, pady=9, font=('Consolas', -12), takefocus=False)
                text.insert('1.0', data)
                text.configure(state='disabled')
                text.pack(fill='both', expand=True, padx=12)
                text.bind('<space>', self.preview)
                text.bind('<MouseWheel>', lambda e: text.yview_scroll(-int(e.delta/40), 'units') or 'break')

        self.preview_timer = self.after(140, poll)

    def menu(self, event):
        self.click(event)
        menu = tk.Menu(self, tearoff=False)
        if self.selected >= 0:
            path, folder, _ = self.visible[self.selected]
            menu.add_command(label='Open', command=self.open_selected)
            if folder:
                menu.add_command(label='Open in new tab', command=lambda: self.new_tab(path))
                menu.add_command(label='Unpin' if path in self.pins else 'Pin to sidebar',
                                 command=lambda: self.toggle_pin(path))
            else:
                menu.add_command(label='Hide preview' if self.preview_open else 'Preview    Space', command=self.preview)
            menu.add_command(label='Copy path', command=lambda: self.copy_path(path))
            menu.add_separator()
        menu.add_command(label='Go to Folder…    Ctrl+L', command=lambda: self.edit_path(None))
        menu.add_command(label='Refresh    F5', command=self.refresh)
        menu.add_command(label='Open in Explorer', command=self.open_native)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.destroy()

    def open_native(self):
        if self.owner.follower:
            self.owner.follower.skip = (self.folder, time.monotonic() + 5)
        os.startfile(self.folder)

    def copy_path(self, path):
        self.clipboard_clear()
        self.clipboard_append(str(path))
