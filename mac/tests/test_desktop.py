"""Desktop Switch: portable calculations and a real Tk/OS smoke test."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from buddy_mac import desktop as d


@pytest.fixture(scope='module')
def tk_host():
    # Buddy uses one Tcl interpreter, with a separate window for each view.
    host = d.tk.Tk()
    host.withdraw()
    try:
        yield host
    finally:
        host.destroy()


def test_tiling():
    screen = (-1001, 20, 0, 720)
    assert d.tile(screen, 'Left') == (-1001, 20, 500, 700)
    assert d.tile(screen, 'Right') == (-501, 20, 501, 700)
    assert d.tile(screen, 'Fill') == (-1001, 20, 1001, 700)
    with pytest.raises(ValueError):
        d.tile(screen, 'unknown')


def test_matching():
    rows = [('App', 'Text Editor', 1), ('Window', 'Text document', 2)]
    assert d.matches(rows, 'edit TEXT') == rows[:1]
    assert d.matches(rows, 'window') == rows[1:]
    assert d.matches(rows, 'nothing') == []


@pytest.mark.skipif(sys.platform not in ('darwin', 'win32'), reason='requires the desktop')
def test_switch_and_restore(tmp_path, monkeypatch, tk_host):
    root = d.tk.Toplevel(tk_host)
    errors = []
    monkeypatch.setattr(tk_host, "report_callback_exception", lambda kind, error, tb: errors.append(error))
    monkeypatch.setattr(d.messagebox, 'showwarning', lambda *a, **kw: errors.append(a))
    try:
        app = d.Desktop(root)
        for mode in d.MODES:
            app.select(mode)
            app.apply()
            root.update()
            assert app.bar.winfo_viewable()
            assert app.mode == mode
            app.search()
            root.update()
            assert app.palette.winfo_viewable()
            app.search(folder=tmp_path)
            root.update()
            assert app.palette.winfo_viewable()
            app.restore()
            root.update()
            assert app.bar is app.palette is app.key.handle is None
            assert root.winfo_viewable()
        if not d.MAC:
            import win32gui
            import win32con
            app.shortcut.set(True)
            app.apply()
            root.update()
            assert app.key.handle
            win32gui.PostMessage(app.key.handle, win32con.WM_HOTKEY, 1, 0)
            root.update()
            root.after(100, root.quit)
            root.mainloop()
            assert app.palette
            app.restore()
            app.key.enable(app.search)
            app.key.close()
            sample = tmp_path / 'sample.txt'
            sample.write_text('preview me', encoding='utf-8')
            app.preview(sample)
            root.update()
            viewer = root.winfo_children()[-1]
            assert viewer.winfo_children()[0].get('1.0', 'end').strip() == 'preview me'
            viewer.destroy()
            root.update()
            root.resizable(True, True)
            root.update()
            hwnd = win32gui.GetParent(root.winfo_id())
            d.use_window((hwnd, os.getpid()), 'Left')
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            assert (left, top, right-left, bottom-top) == d.tile(d.work_area(hwnd), 'Left')
        assert not errors
    finally:
        root.destroy()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows Finder companion')
def test_finder_browser(tmp_path, monkeypatch, tk_host):
    from buddy_mac import finder

    parent = tmp_path / 'Studio'
    parent.mkdir()
    sub = parent / 'Archive'
    sub.mkdir()
    (parent / 'Notes.txt').write_text('hello')
    monkeypatch.setattr(finder, 'explorer_paths', lambda: [parent])
    root = d.tk.Toplevel(tk_host)
    errors = []
    monkeypatch.setattr(tk_host, "report_callback_exception", lambda kind, error, tb: errors.append(error))
    try:
        app = d.Desktop(root)
        app.apply()
        app.search(folder=parent)
        root.update()
        browser = app.palette
        assert isinstance(browser, finder.Finder)
        assert browser.visible[0][0] == sub
        for _ in range(2):
            browser.canvas.event_generate('<ButtonPress-1>', x=65, y=45)
            browser.canvas.event_generate('<ButtonRelease-1>', x=65, y=45)
        root.update()
        assert browser.folder == sub
        browser.top.event_generate('<Button-1>', x=25, y=28)
        assert browser.folder == parent
        browser.top.event_generate('<Button-1>', x=56, y=28)
        assert browser.folder == sub
        browser.top.event_generate('<Button-1>', x=89, y=28)
        browser.top.event_generate('<Button-1>', x=browser.top.winfo_width()-232, y=30)
        assert not browser.grid_view
        browser.query.set('NOTES')
        assert [item[0].name for item in browser.visible] == ['Notes.txt']
        browser.edit_path(None)
        browser.query.set(str(sub))
        browser.submit(None)
        assert browser.folder == sub
        browser.side.event_generate('<Button-1>', x=45, y=30)
        root.update()
        assert not browser.winfo_viewable()
        app.files()
        root.update()
        assert browser.winfo_viewable()
        browser.side.event_generate('<Button-1>', x=24, y=30)
        assert app.palette is None
        app.restore()
        assert not errors
    finally:
        root.destroy()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows Explorer handoff')
def test_follow_explorer(tmp_path, monkeypatch, tk_host):
    from buddy_mac import finder
    import time

    original = tmp_path / 'original'
    monkeypatch.setattr(finder, 'explorer_locations', lambda frame: {1: [original]})
    root = d.tk.Toplevel(tk_host)
    try:
        app = d.Desktop(root)
        app.follow.set(True)
        app.apply()
        watcher = app.follower
        watcher.seen[1] = [original]
        assert watcher.changed(1, {1: [original]}) is None
        assert watcher.changed(1, {1: [tmp_path, original]}) is None
        assert watcher.changed(1, {1: [tmp_path]}) is None
        assert watcher.changed(1, {1: [tmp_path]}) == tmp_path
        assert watcher.changed(1, {1: [tmp_path]}) is None
        watcher.skip = (original, time.monotonic() + 5)
        assert watcher.changed(2, {2: [original]}) is None
        assert watcher.changed(2, {2: [original]}) is None
        assert watcher.skip is None
        app.restore()
        assert watcher.timer is None
        assert not app.follow.get() and app.follower is None
    finally:
        root.destroy()


@pytest.mark.skipif(sys.platform != 'win32', reason='Explorer tab handles')
def test_active_explorer_tab(monkeypatch):
    import win32gui
    from buddy_mac import finder

    children = {0: 10, 10: 20, 20: 0}
    visible = {20}
    handles = {'first': 10, 'second': 20}
    monkeypatch.setattr(win32gui, 'FindWindowEx', lambda hwnd, prev, cls, name: children[prev])
    monkeypatch.setattr(win32gui, 'IsWindowVisible', visible.__contains__)
    monkeypatch.setattr(win32gui, 'IsChild', lambda parent, child: False)
    monkeypatch.setattr(finder, 'tab_handle', handles.__getitem__)
    entries = ['first', 'second']
    assert finder.active_entries(42, entries) == ['second']
    visible.add(10)
    assert finder.active_entries(42, entries) == []
    visible.remove(20)
    assert finder.active_entries(42, entries[::-1]) == ['first']
    assert finder.active_entries(42, ['second']) == []


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows drive types')
def test_network_locations(monkeypatch):
    from buddy_mac import finder

    monkeypatch.setattr(finder.win32file, 'GetDriveType', lambda root: 4)
    assert finder.network_folder(Path(r'Z:\Archive'))
    assert finder.supported_folder(Path(r'Z:\Archive'))
    assert finder.supported_folder(Path(r'\\server\shared\Archive'))
    assert not finder.supported_folder(Path(r'\\.\device'))
    assert not finder.supported_folder(Path('relative'))


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows network folder UI')
def test_network_navigation(tmp_path, monkeypatch, tk_host):
    import time
    import threading
    from buddy_mac import finder

    root = d.tk.Toplevel(tk_host)
    errors = []
    monkeypatch.setattr(finder.messagebox, 'showerror', lambda *args, **kwargs: errors.append(args))
    monkeypatch.setattr(finder, 'explorer_paths', lambda: [])
    remote = Path(r'\\example.invalid\share\Photos')
    slow = remote / 'Slow'
    failed = remote / 'Offline'
    release = threading.Event()
    original = finder.read_rows

    def read(path):
        if path == remote:
            return [(slow, True, 0)]
        if path == failed:
            raise OSError('Disconnected')
        if path == slow:
            release.wait(2)
            return []
        return original(path)

    def pump():
        deadline = time.monotonic() + 3
        while panel.pending and time.monotonic() < deadline:
            root.update()
            time.sleep(0.01)
        assert panel.pending is None

    monkeypatch.setattr(finder, 'read_rows', read)
    try:
        app = d.Desktop(root)
        app.apply()
        app.search(folder=tmp_path)
        panel = app.palette
        panel.go(remote)
        pump()
        assert panel.folder == remote
        assert panel.visible[0][0] == slow
        panel.go(failed)
        pump()
        assert panel.folder == remote
        assert len(errors) == 1
        panel.go(slow)
        assert panel.pending
        panel.go(tmp_path)
        release.set()
        root.after(180, root.quit)
        root.mainloop()
        assert panel.folder == tmp_path
        assert panel.pending is None
    finally:
        release.set()
        root.destroy()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows network folder UI')
def test_network_read_limit_and_cancel(tmp_path, monkeypatch, tk_host):
    import threading
    import time
    from types import SimpleNamespace
    from buddy_mac import finder

    monkeypatch.setattr(finder, 'places', lambda: [])
    monkeypatch.setattr(finder, 'explorer_paths', lambda: [])
    monkeypatch.setattr(finder.Finder, 'show', lambda self: None)
    owner = SimpleNamespace(root=tk_host, hide_search=lambda: None)
    browser = finder.Finder(owner, tmp_path, (0, 0, 1024, 720))
    remote = Path(r'\\example.invalid\test')
    release = threading.Event()
    started = []
    errors = []

    def stalled(path):
        started.append(path)
        release.wait(5)
        return []

    def pump_until(condition):
        deadline = time.monotonic() + 3
        while not condition() and time.monotonic() < deadline:
            tk_host.update()
            time.sleep(0.01)
        assert condition()

    monkeypatch.setattr(finder, 'read_rows', stalled)
    monkeypatch.setattr(finder.messagebox, 'showerror', lambda *args, **kwargs: errors.append(args))
    try:
        for number in range(2):
            browser.go(remote / str(number))
            pump_until(lambda: len(started) > number)
        browser.go(remote / 'third')
        first_poll = browser.pending
        pump_until(lambda: browser.pending != first_poll)
        assert len(started) == 2
        browser.escape(None)
        assert browser.pending is None
        assert browser.folder == tmp_path
        monkeypatch.setattr(finder, '_NETWORK_TIMEOUT', 0.01)
        browser.go(remote / 'timeout')
        pump_until(lambda: browser.pending is None)
        assert 'timed out' in errors[0][1]
        assert browser.folder == tmp_path
        monkeypatch.setattr(finder, '_NETWORK_TIMEOUT', 20)
        browser.go(remote / 'recovered')
        release.set()
        pump_until(lambda: browser.folder == remote / 'recovered')
        assert len(started) == 3
        browser.go(remote / 'closing')
        pending = browser.pending
    finally:
        release.set()
        browser.destroy()
    assert pending not in tk_host.tk.call('after', 'info')


@pytest.mark.skipif(sys.platform != 'win32', reason='Finder window lifetime')
def test_closed_windows_are_released(tmp_path, tk_host, monkeypatch):
    import gc
    import weakref
    from buddy_mac import finder

    monkeypatch.setattr(finder, 'places', lambda: [])
    monkeypatch.setattr(finder, 'explorer_paths', lambda: [])
    monkeypatch.setattr(finder.Finder, 'show', lambda self: None)
    monkeypatch.setattr(d, 'programs', lambda: [])
    monkeypatch.setattr(d, 'running', lambda: [])
    root = d.tk.Toplevel(tk_host)
    root.withdraw()
    try:
        app = d.Desktop(root)
        app.mode = 'Mac'
        app.bar = d.tk.Toplevel(root)
        app.bar.withdraw()
        refs = []
        for folder in (tmp_path, None, tmp_path):
            app.search(folder=folder)
            refs.append(weakref.ref(app.palette))
            app.hide_search()
        root.update()
        gc.collect()
        assert all(ref() is None for ref in refs)
    finally:
        root.destroy()


@pytest.mark.skipif(sys.platform != 'win32', reason='Explorer polling')
def test_ignore_delayed_shell_replies(tmp_path, monkeypatch):
    import queue
    import win32gui
    from types import SimpleNamespace
    from buddy_mac import finder

    requests = []
    visits = []
    current = [100]
    def request(task, timeout):
        reply = queue.SimpleQueue()
        requests.append(reply)
        return reply

    monkeypatch.setattr(finder, 'shell_request', request)
    monkeypatch.setattr(win32gui, 'GetForegroundWindow', lambda: current[0])
    monkeypatch.setattr(win32gui, 'GetClassName', lambda hwnd: 'CabinetWClass')
    root = SimpleNamespace(after=lambda ms, fn: 'scheduled', after_cancel=lambda job: None)
    owner = SimpleNamespace(root=root, follow_folder=visits.append)
    watcher = owner.follower = finder.ExplorerFollow(owner)
    watcher.tick()
    requests[-1].put({100: [tmp_path / 'old']})
    watcher.started -= 3
    watcher.tick()
    assert watcher.candidate is None
    watcher.tick()
    requests[-1].put({100: [tmp_path / 'old']})
    current[0] = 200
    watcher.tick()
    assert watcher.candidate is None
    requests[-1].put({200: [tmp_path]})
    watcher.tick()
    watcher.tick()
    requests[-1].put({200: [tmp_path]})
    watcher.tick()
    assert visits == [tmp_path]
    watcher.tick()
    watcher.stop()
    requests[-1].put({200: [tmp_path / 'stopped']})
    assert watcher.request is None and watcher.timer is None
    assert visits == [tmp_path]


@pytest.mark.skipif(sys.platform != 'win32', reason='Explorer COM worker')
def test_slow_explorer_is_off_ui_thread():
    import threading
    from buddy_mac import finder

    ready = threading.Event()
    release = threading.Event()
    main_thread = threading.get_ident()

    def stalled_shell():
        ready.set()
        release.wait(4)
        return threading.get_ident()

    try:
        reply = finder.shell_request(stalled_shell, 5)
        assert ready.wait(3)
        assert reply.empty()
        next_reply = finder.shell_request(lambda: 'ready', 5)
        assert next_reply.empty()
    finally:
        release.set()
    assert reply.get(timeout=3) != main_thread
    assert next_reply.get(timeout=3) == 'ready'


@pytest.mark.skipif(sys.platform != 'win32', reason='Buddy Finder tabs')
def test_folder_tabs_and_pins(tmp_path, tk_host, monkeypatch):
    from types import SimpleNamespace
    from buddy_mac import finder

    monkeypatch.setattr(finder, 'places', lambda: [])
    monkeypatch.setattr(finder, 'explorer_paths', lambda: [])
    monkeypatch.setattr(finder.Finder, 'show', lambda self: None)
    original = tmp_path / 'Original'
    child = original / 'Product'
    other = tmp_path / 'Other'
    child.mkdir(parents=True)
    other.mkdir()
    (child / 'focus.txt').write_text('focus')
    owner = SimpleNamespace(root=tk_host, hide_search=lambda: None)
    panel = finder.Finder(owner, original, (0, 0, 1024, 720))
    try:
        panel.go(child)
        panel.view(False)
        panel.query.set('focus')
        panel.selected = 0
        panel.toggle_pin(child)
        panel.new_tab(other)
        panel.view(True)
        assert panel.folder == other and panel.active == 1
        assert panel.query.get() == '' and panel.selected == -1
        panel.switch_tab(0)
        assert panel.visible[panel.selected][0] == child / 'focus.txt'
        assert not panel.grid_view and panel.query.get() == 'focus'
        panel.step(-1)
        assert panel.folder == original
        panel.switch_tab(1)
        assert panel.folder == other and panel.grid_view
        panel.go(Path(r'\\example.invalid\share\test'))
        assert panel.pending
        panel.close_tab()
        assert panel.pending is None and panel.folder == original
        assert panel.active == 0 and len(panel.tabs) == 1
        for _ in range(9):
            panel.new_tab(other)
        panel.close_tab(0)
        assert panel.active == 8 and len(panel.tabs) == 9
        assert panel.pins == [child]
        panel.toggle_pin(child)
        assert not owner.finder_pins
    finally:
        panel.destroy()


@pytest.mark.skipif(sys.platform != 'win32', reason='Buddy Finder preview')
def test_bounded_preview(tmp_path):
    from PIL import Image
    from buddy_mac import finder

    text = tmp_path / 'sample.txt'
    text.write_text('测试 • 試験', encoding='utf-16')
    assert finder.preview_data(text)[1] == '测试 • 試験'
    text.write_text('x' * 65535 + 'Ω', encoding='utf-8')
    assert finder.preview_data(text) == ('text', 'x' * 65535, 'First 64 KB')
    text.write_bytes(b'\0\1\2')
    assert finder.preview_data(text)[0] == 'info'
    photo = tmp_path / 'sample.png'
    Image.new('RGB', (1200, 480), '#a8e8ff').save(photo)
    kind, thumb, label = finder.preview_data(photo)
    assert kind == 'image' and thumb.width == 248
    assert label == '1,200 × 480 px'


@pytest.mark.skipif(sys.platform != 'win32', reason='Buddy Finder preview pane')
def test_preview_tracks_selection(tmp_path, tk_host, monkeypatch):
    import time
    from types import SimpleNamespace
    from buddy_mac import finder

    monkeypatch.setattr(finder, 'places', lambda: [])
    monkeypatch.setattr(finder, 'explorer_paths', lambda: [])
    monkeypatch.setattr(finder.Finder, 'show', lambda self: None)
    for name in ['first', 'second']:
        (tmp_path / (name + '.txt')).write_text(name, encoding='utf-8')
    owner = SimpleNamespace(root=tk_host, hide_search=lambda: None)
    panel = finder.Finder(owner, tmp_path, (0, 0, 1024, 720))
    try:
        panel.preview()
        panel.selected = 1
        panel.draw()
        deadline = time.monotonic() + 4
        while panel.preview_timer and time.monotonic() < deadline:
            tk_host.update()
            time.sleep(0.01)
        texts = [w for w in panel.preview_panel.winfo_children() if isinstance(w, d.tk.Text)]
        assert len(texts) == 1 and texts[0].get('1.0', 'end-1c') == 'second'
        panel.selected = 0
        panel.draw()
        panel.escape(None)
        assert not panel.preview_open and panel.preview_timer is None
    finally:
        panel.destroy()
