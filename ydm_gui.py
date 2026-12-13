"""YDM desktop GUI — IDM-style native window (tkinter, stdlib only).

Runs the download Manager in-process and also starts the local HTTP server
in a background thread so the browser extension keeps working.
"""
from __future__ import annotations

import os
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from clipboard import ClipboardMonitor, SuggestionStore  # noqa: E402
import ydm as core  # noqa: E402

CATEGORIES = ["All Downloads", "Compressed", "Documents", "Music", "Programs",
              "Video", "Unfinished", "Finished"]
CAT_MAP = {"Compressed": "Archives", "Documents": "Documents", "Music": "Music",
           "Programs": "Programs", "Video": "Videos"}


def human(n: float) -> str:
    u = ["B", "KB", "MB", "GB", "TB"]
    i = 0
    n = float(n or 0)
    while n >= 1024 and i < 4:
        n /= 1024
        i += 1
    return f"{n:.1f} {u[i]}" if i else f"{int(n)} B"


def eta(it: dict) -> str:
    if it.get("status") != "downloading" or not it.get("speed_bps") or not it.get("size"):
        return ""
    s = (it["size"] - it["downloaded"]) / it["speed_bps"]
    if s < 60:
        return f"{int(s)} sec"
    if s < 3600:
        return f"{int(s // 60)} min {int(s % 60):02d} sec"
    return f"{s / 3600:.1f} hr"


class ProgressDialog(tk.Toplevel):
    """Per-download progress window, IDM 'Download file info' style."""

    def __init__(self, app: "YDMApp", item_id: str):
        super().__init__(app.root)
        self.app = app
        self.item_id = item_id
        self.title("Download file info")
        self.resizable(False, False)
        self.speed_hist: list[float] = []
        self._build()
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.refresh()

    def _build(self):
        f = ttk.Frame(self, padding=12)
        f.grid(sticky="nsew")
        self.lbl_file = ttk.Label(f, text="")
        self.lbl_file.grid(row=0, column=0, columnspan=2, sticky="w")
        self.lbl_dl = ttk.Label(f, text="")
        self.lbl_dl.grid(row=1, column=0, columnspan=2, sticky="w")
        self.lbl_rate = ttk.Label(f, text="")
        self.lbl_rate.grid(row=2, column=0, columnspan=2, sticky="w")
        self.lbl_left = ttk.Label(f, text="")
        self.lbl_left.grid(row=3, column=0, columnspan=2, sticky="w")
        self.bar = ttk.Progressbar(f, length=440, maximum=100)
        self.bar.grid(row=4, column=0, columnspan=2, pady=(8, 2), sticky="ew")
        self.seg_canvas = tk.Canvas(f, width=440, height=12, highlightthickness=0)
        self.seg_canvas.grid(row=5, column=0, columnspan=2, sticky="ew")
        self.graph = tk.Canvas(f, width=440, height=56, highlightthickness=1,
                               highlightbackground="#999999")
        self.graph.grid(row=6, column=0, columnspan=2, pady=(6, 8), sticky="ew")
        btns = ttk.Frame(f)
        btns.grid(row=7, column=0, columnspan=2, sticky="e")
        self.btn_pause = ttk.Button(btns, text="Pause", command=self._pause)
        self.btn_pause.pack(side="left", padx=3)
        ttk.Button(btns, text="Cancel", command=self._cancel).pack(side="left", padx=3)
        ttk.Button(btns, text="Open folder", command=self._open).pack(side="left", padx=3)
        ttk.Button(btns, text="Close", command=self.destroy).pack(side="left", padx=3)

    def _item(self):
        return self.app.manager.items.get(self.item_id)

    def _pause(self):
        it = self._item()
        if not it:
            return
        if it["status"] == "downloading":
            self.app.manager.pause(self.item_id)
        else:
            self.app.manager.resume(self.item_id)

    def _cancel(self):
        self.app.manager.cancel(self.item_id)

    def _open(self):
        it = self._item()
        if it:
            core.open_folder(it["dest"] if os.path.exists(it["dest"]) else os.path.dirname(it["dest"]))

    def refresh(self):
        if not self.winfo_exists():
            return
        it = self._item()
        if it is None:
            self.destroy()
            return
        pub = self.app.manager._public(it)
        pct = round((pub.get("progress") or 0) * 100)
        self.lbl_file.config(text=f"File: {pub['filename']}")
        self.lbl_dl.config(text=f"Downloaded: {human(pub.get('downloaded'))} of {human(pub.get('size'))} ({pct}%)")
        self.lbl_rate.config(text=f"Transfer rate: {human(pub.get('speed_bps'))}/sec")
        self.lbl_left.config(text=f"Time left: {eta(pub) or '—'}   Status: {pub['status'].capitalize()}")
        self.bar["value"] = pct
        self.btn_pause.config(text="Resume" if pub["status"] in ("paused", "error", "cancelled") else "Pause")
        # segment blocks
        self.seg_canvas.delete("all")
        n = min(pub.get("segments") or 0, 32)
        if n:
            w = 440 / n
            on = round((pub.get("progress") or 0) * n)
            for i in range(n):
                self.seg_canvas.create_rectangle(
                    i * w + 1, 1, (i + 1) * w - 1, 11,
                    fill="#4a9e3a" if i < on else "#ffffff", outline="#999999")
        # speed graph
        self.speed_hist.append(pub.get("speed_bps") or 0)
        self.speed_hist = self.speed_hist[-60:]
        self.graph.delete("all")
        if len(self.speed_hist) > 1:
            mx = max(self.speed_hist + [1024])
            pts = []
            for i, v in enumerate(self.speed_hist):
                pts += [i / 59 * 440, 52 - (v / mx) * 46]
            self.graph.create_line(*pts, fill="#4a9e3a", width=2)
        if pub["status"] == "done" and not getattr(self, "_done_shown", False):
            self._done_shown = True
            self.after(300, lambda: self.app.show_complete(pub))
        self.after(700, self.refresh)


class AddDialog(tk.Toplevel):
    def __init__(self, app: "YDMApp", url: str = ""):
        super().__init__(app.root)
        self.app = app
        self.title("Enter new address to download")
        self.resizable(False, False)
        f = ttk.Frame(self, padding=12)
        f.grid(sticky="nsew")
        ttk.Label(f, text="Address:").grid(row=0, column=0, sticky="w")
        self.url = ttk.Entry(f, width=56)
        self.url.insert(0, url)
        self.url.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(2, 8))
        ttk.Label(f, text="Save as (optional):").grid(row=2, column=0, sticky="w")
        self.name = ttk.Entry(f, width=56)
        self.name.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(2, 8))
        ttk.Label(f, text="Connections:").grid(row=4, column=0, sticky="w")
        self.conns = ttk.Combobox(f, values=[1, 2, 4, 6, 8, 12, 16, 24, 32], width=8, state="readonly")
        self.conns.set(str(app.settings.get("connections", 8)))
        self.conns.grid(row=4, column=1, sticky="w")
        ttk.Label(f, text="Start at (HH:MM, optional):").grid(row=5, column=0, sticky="w")
        self.startat = ttk.Entry(f, width=10)
        self.startat.grid(row=5, column=1, sticky="w", pady=(4, 0))
        btns = ttk.Frame(f)
        btns.grid(row=6, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(btns, text="Start Download", command=lambda: self._go(False)).pack(side="left", padx=3)
        ttk.Button(btns, text="Download Later", command=lambda: self._go(True)).pack(side="left", padx=3)
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="left", padx=3)
        self.url.focus_set()

    def _go(self, later: bool):
        url = self.url.get().strip()
        if not url:
            messagebox.showwarning("YDM", "Please enter an address.", parent=self)
            return
        item = self.app.add_url(url, connections=int(self.conns.get()),
                                filename=self.name.get().strip(),
                                start_at=self.startat.get().strip(), later=later)
        self.destroy()
        if item and not later:
            self.app.open_progress(item["id"])


class OptionsDialog(tk.Toplevel):
    def __init__(self, app: "YDMApp"):
        super().__init__(app.root)
        self.app = app
        self.title("YDM Options")
        self.resizable(False, False)
        f = ttk.Frame(self, padding=12)
        f.grid(sticky="nsew")
        s = app.settings
        ttk.Label(f, text="Max simultaneous downloads:").grid(row=0, column=0, sticky="w")
        self.concurrent = ttk.Combobox(f, values=list(range(1, 9)), width=8, state="readonly")
        self.concurrent.set(str(s.get("concurrent", 2)))
        self.concurrent.grid(row=0, column=1, sticky="w")
        ttk.Label(f, text="Default connections:").grid(row=1, column=0, sticky="w")
        self.conns = ttk.Combobox(f, values=[1, 2, 4, 6, 8, 12, 16, 24, 32], width=8, state="readonly")
        self.conns.set(str(s.get("connections", 8)))
        self.conns.grid(row=1, column=1, sticky="w")
        ttk.Label(f, text="Default speed limit (KB/s, 0 = unlimited):").grid(row=2, column=0, sticky="w")
        self.limit = ttk.Entry(f, width=10)
        self.limit.insert(0, str(int(s.get("limit_kbps", 0))))
        self.limit.grid(row=2, column=1, sticky="w")
        self.clip = tk.BooleanVar(value=bool(app.store and app.store.enabled))
        ttk.Checkbutton(f, text="Watch clipboard for download links", variable=self.clip).grid(row=3, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self.autoprog = tk.BooleanVar(value=app.auto_progress)
        ttk.Checkbutton(f, text="Open progress window when a download starts", variable=self.autoprog).grid(row=4, column=0, columnspan=2, sticky="w")
        ttk.Label(f, text=f"Downloads folder: {app.manager.base_dir}").grid(row=5, column=0, columnspan=2, sticky="w", pady=(8, 0))
        btns = ttk.Frame(f)
        btns.grid(row=6, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(btns, text="OK", command=self._save).pack(side="left", padx=3)
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="left", padx=3)

    def _save(self):
        self.app.settings = self.app.manager.save_settings({
            "concurrent": int(self.concurrent.get()),
            "connections": int(self.conns.get()),
            "limit_kbps": float(self.limit.get() or 0)})
        if self.app.store is not None:
            self.app.store.set_enabled(self.clip.get())
        self.app.auto_progress = self.autoprog.get()
        self.destroy()


class YDMApp:
    def __init__(self, root: tk.Tk, base_dir: str, start_server: bool = True, port: int = 8765):
        self.root = root
        self.root.title("YDM — Download Manager")
        self.root.geometry("1180x640")
        self.manager = core.Manager(base_dir)
        self.settings = self.manager.load_settings()
        self.store = SuggestionStore(base_dir)
        self.monitor = ClipboardMonitor(self.store, self.manager.known_urls)
        self.monitor.start()
        self.auto_progress = True
        self.category = "All Downloads"
        self.dialogs: dict[str, ProgressDialog] = {}
        self._seen_status: dict[str, str] = {}
        self._build_ui()
        if start_server:
            self._start_server_thread(port)
        self.refresh()

    # -- server (for the browser extension) ----------------------------------
    def _start_server_thread(self, port: int):
        handler = core.make_handler(self.manager, self.store, self.monitor)
        from http.server import ThreadingHTTPServer

        def run():
            try:
                ThreadingHTTPServer(("127.0.0.1", port), handler).serve_forever()
            except OSError:
                pass  # another YDM instance already serves the extension

        threading.Thread(target=run, daemon=True).start()

    # -- UI -------------------------------------------------------------------
    def _build_ui(self):
        menubar = tk.Menu(self.root)
        m_tasks = tk.Menu(menubar, tearoff=0)
        m_tasks.add_command(label="Add new download", command=lambda: AddDialog(self))
        m_tasks.add_command(label="Resume all", command=self.manager.resume_all)
        m_tasks.add_command(label="Stop all", command=self.manager.pause_all)
        m_tasks.add_separator()
        m_tasks.add_command(label="Exit", command=self.root.destroy)
        menubar.add_cascade(label="Tasks", menu=m_tasks)
        m_dl = tk.Menu(menubar, tearoff=0)
        m_dl.add_command(label="Pause selected", command=lambda: self._act("pause"))
        m_dl.add_command(label="Resume selected", command=lambda: self._act("resume"))
        m_dl.add_command(label="Delete selected", command=lambda: self._act("remove"))
        m_dl.add_command(label="Clear completed", command=self.manager.clear_done)
        menubar.add_cascade(label="Downloads", menu=m_dl)
        m_view = tk.Menu(menubar, tearoff=0)
        m_view.add_command(label="Extension setup (browser)", command=self._open_setup)
        m_view.add_command(label="Command Center (browser)", command=self._open_web)
        menubar.add_cascade(label="View", menu=m_view)
        m_help = tk.Menu(menubar, tearoff=0)
        m_help.add_command(label="About YDM", command=lambda: messagebox.showinfo(
            "About YDM", f"YDM {core.VERSION} — your own download manager.\nFast segmented downloads with resume."))
        menubar.add_cascade(label="Help", menu=m_help)
        self.root.config(menu=menubar)

        tb = ttk.Frame(self.root, padding=(6, 4))
        tb.pack(fill="x")
        for label, cmd in [("➕ Add URL", lambda: AddDialog(self)),
                           ("▶ Resume", lambda: self._act("resume")),
                           ("⏸ Stop", lambda: self._act("pause")),
                           ("⏹ Stop All", self.manager.pause_all),
                           ("🗑 Delete", lambda: self._act("remove")),
                           ("🕐 Scheduler", self._scheduler),
                           ("⚙ Options", lambda: OptionsDialog(self))]:
            ttk.Button(tb, text=label, command=cmd).pack(side="left", padx=2)

        body = ttk.Frame(self.root)
        body.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(body, show="tree", height=20)
        self.tree.heading("#0", text="Categories")
        self.tree.insert("", "end", iid="All Downloads", text="📥 All Downloads", open=True)
        for c in CATEGORIES[1:]:
            self.tree.insert("All Downloads", "end", iid=c, text=c)
        self.tree.insert("", "end", iid="Queues", text="Queues", open=True)
        self.tree.insert("Queues", "end", iid="MainQ", text="Main download queue")
        self.tree.pack(side="left", fill="y", padx=(4, 0), pady=4)
        self.tree.bind("<<TreeviewSelect>>", self._on_category)

        cols = ("name", "q", "size", "status", "left", "rate", "date")
        self.table = ttk.Treeview(body, columns=cols, show="headings", height=20)
        for col, text, w in [("name", "File Name", 330), ("q", "Q", 50), ("size", "Size", 90),
                             ("status", "Status", 170), ("left", "Time left", 90),
                             ("rate", "Transfer rate", 110), ("date", "Last Try Date", 110)]:
            self.table.heading(col, text=text)
            self.table.column(col, width=w, anchor="w")
        self.table.pack(side="left", fill="both", expand=True, padx=4, pady=4)
        self.table.bind("<Double-1>", lambda e: self._open_selected_progress())
        self.table.bind("<Button-3>", self._context_menu)

        self.status = ttk.Label(self.root, text="", relief="sunken", anchor="w", padding=(8, 3))
        self.status.pack(fill="x", side="bottom")

    def _open_web(self):
        import webbrowser
        webbrowser.open("http://127.0.0.1:8765/")

    def _open_setup(self):
        import webbrowser
        webbrowser.open("http://127.0.0.1:8765/setup")

    def _scheduler(self):
        sel = self._selected_id()
        if not sel:
            messagebox.showinfo("Scheduler", "Select a queued download first, then set its start time.")
            return
        dlg = tk.Toplevel(self.root)
        dlg.title("Scheduler")
        ttk.Label(dlg, text="Start at (HH:MM):").pack(padx=12, pady=(12, 2))
        entry = ttk.Entry(dlg, width=10)
        entry.pack(padx=12)

        def save():
            it = self.manager.items.get(sel)
            if it:
                it["start_at"] = entry.get().strip()
                it["status"] = "queued"
                self.manager._save()
            dlg.destroy()

        ttk.Button(dlg, text="OK", command=save).pack(pady=10)

    def _on_category(self, _event=None):
        sel = self.tree.selection()
        if sel:
            self.category = sel[0]
            self.refresh()

    def _selected_id(self):
        sel = self.table.selection()
        return sel[0] if sel else None

    def _act(self, action: str):
        item_id = self._selected_id()
        if not item_id:
            return
        getattr(self.manager, action)(item_id)
        self.refresh()

    def _context_menu(self, event):
        row = self.table.identify_row(event.y)
        if row:
            self.table.selection_set(row)
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="Open progress window", command=self._open_selected_progress)
        menu.add_command(label="Resume", command=lambda: self._act("resume"))
        menu.add_command(label="Pause", command=lambda: self._act("pause"))
        menu.add_command(label="Cancel", command=lambda: self._act("cancel"))
        menu.add_command(label="Open folder", command=self._open_folder)
        menu.add_separator()
        menu.add_command(label="Delete", command=lambda: self._act("remove"))
        menu.tk_popup(event.x_root, event.y_root)

    def _open_folder(self):
        item_id = self._selected_id()
        it = self.manager.items.get(item_id or "")
        if it:
            core.open_folder(it["dest"] if os.path.exists(it["dest"]) else os.path.dirname(it["dest"]))

    def _open_selected_progress(self):
        item_id = self._selected_id()
        if item_id:
            self.open_progress(item_id)

    def open_progress(self, item_id: str):
        dlg = self.dialogs.get(item_id)
        if dlg is not None and dlg.winfo_exists():
            dlg.lift()
            return
        self.dialogs[item_id] = ProgressDialog(self, item_id)

    def show_complete(self, pub: dict):
        if messagebox.askyesno("Download complete",
                               f"{pub['filename']} finished downloading.\nOpen its folder?"):
            core.open_folder(pub["dest"])

    # -- actions ---------------------------------------------------------------
    def add_url(self, url: str, connections: int = 8, filename: str = "",
                start_at: str = "", later: bool = False):
        item = self.manager.add(url, connections=connections,
                                limit_kbps=self.settings.get("limit_kbps", 0),
                                start_at=start_at, filename=filename)
        if later:
            self.manager.pause(item["id"])
            item["status"] = "paused"
        self.refresh()
        return item

    # -- refresh loop -----------------------------------------------------------
    def _visible(self, pub: dict) -> bool:
        cat = self.category
        if cat in ("All Downloads", "MainQ", "Queues"):
            return True
        if cat == "Unfinished":
            return pub["status"] != "done"
        if cat == "Finished":
            return pub["status"] == "done"
        return pub.get("category") == CAT_MAP.get(cat, cat)

    def refresh(self):
        items = self.manager.list_items()
        stats = self.manager.stats()
        existing = set(self.table.get_children())
        seen = set()
        for pub in items:
            if not self._visible(pub):
                continue
            seen.add(pub["id"])
            pct = round((pub.get("progress") or 0) * 100)
            status = pub["status"].capitalize()
            if pub["status"] == "downloading":
                status = f"{pct}%"
            vals = (pub["filename"], "Main", human(pub.get("size")), status,
                    eta(pub), f"{human(pub.get('speed_bps'))}/sec" if pub.get("speed_bps") else "",
                    time.strftime("%b %d %Y", time.localtime(pub.get("added") or time.time())))
            if pub["id"] in existing:
                self.table.item(pub["id"], values=vals)
            else:
                self.table.insert("", "end", iid=pub["id"], values=vals)
            prev = self._seen_status.get(pub["id"])
            if prev is not None and prev != "downloading" and pub["status"] == "downloading" and self.auto_progress:
                self.open_progress(pub["id"])
            if prev == "downloading" and pub["status"] == "done" and pub["id"] not in self.dialogs:
                self.show_complete(pub)
            self._seen_status[pub["id"]] = pub["status"]
        for iid in existing - seen:
            self.table.delete(iid)
        self.status.config(
            text=f"{stats['active']} file(s) downloading    "
                 f"Total speed: {human(stats['total_speed_bps'])}/sec    "
                 f"Downloaded: {human(stats['total_downloaded'])}    "
                 f"Queue: Main ({self.manager.max_concurrent} simultaneous)    "
                 f"Clipboard: {'on' if self.store.enabled else 'off'}")
        # clipboard suggestions
        for sugg in self.store.list():
            if messagebox.askyesno("Clipboard link detected",
                                   f"Download this link with YDM?\n\n{sugg['url']}"):
                gone = self.store.accept(sugg["id"])
                if gone:
                    item = self.manager.add(gone["url"], connections=self.settings.get("connections", 8),
                                            limit_kbps=self.settings.get("limit_kbps", 0))
                    if self.auto_progress:
                        self.open_progress(item["id"])
            else:
                self.store.dismiss(sugg["id"])
        self.root.after(1000, self.refresh)


def hide_console() -> None:
    if sys.platform.startswith("win"):
        try:
            import ctypes
            hwnd = ctypes.windll.kernel32.GetConsoleWindow()
            if hwnd:
                ctypes.windll.user32.ShowWindow(hwnd, 0)
        except Exception:
            pass


def main(base_dir: str | None = None) -> int:
    hide_console()
    base = base_dir or os.path.join(os.path.expanduser("~"), "Downloads", "YDM")
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista" if sys.platform.startswith("win") else "clam")
    except tk.TclError:
        pass
    YDMApp(root, base)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else None))
