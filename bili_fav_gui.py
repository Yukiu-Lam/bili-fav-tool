#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""B 站收藏夹整理工具的图形界面。

用法：
  python bili_fav_gui.py
  或 python bili_fav.py gui

复用 bili_fav.py 中的登录、搜索、移动与日志逻辑，仅依赖 Python 标准库 tkinter。
"""

import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

import bili_fav as core

CHECKED = "☑"
UNCHECKED = "☐"


class Cancelled(Exception):
    """用户在界面上主动取消当前操作。"""


def enable_dpi_awareness():
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass


class App:
    def __init__(self, root):
        self.root = root
        self.client = None
        self.cookie = ""
        self.mid = None
        self.folders = []
        self.folder_by_display = {}
        self.items = {}  # treeview iid -> (media dict, checked)
        self.busy = False
        self.cancel_event = threading.Event()
        self.queue = queue.Queue()
        self.last_move_log = None
        self._drag_anchor = None
        self._drag_anchor_index = None
        self._drag_applied = set()
        self._drag_original = None
        self._drag_value = False
        self._drag_moved = False
        self._drag_column = ""

        self.root.title("B 站收藏夹整理工具")
        self.root.geometry("1080x700")
        self.root.minsize(900, 560)
        self.root.option_add("*Font", "{Microsoft YaHei UI} 9")

        self._build_widgets()
        self._set_busy(True, "正在读取本地凭证…")
        self.root.after(50, self._poll_queue)
        self.root.after(100, self.load_account)

    # ------------------------------------------------------------ 界面搭建

    def _build_widgets(self):
        style = ttk.Style()
        style.configure("Treeview", rowheight=26)

        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill="both", expand=True)

        header = ttk.Frame(outer)
        header.pack(fill="x")
        self.account_var = tk.StringVar(value="未登录")
        ttk.Label(header, text="账号：").pack(side="left")
        ttk.Label(header, textvariable=self.account_var, foreground="#1a5fb4").pack(side="left")
        self.btn_auth = ttk.Button(header, text="登录 / 更新凭证", command=self.open_cookie_dialog)
        self.btn_auth.pack(side="right")
        self.btn_refresh = ttk.Button(header, text="刷新收藏夹", command=self.load_account)
        self.btn_refresh.pack(side="right", padx=(0, 8))
        self.btn_new_folder = ttk.Button(
            header, text="新建收藏夹", command=self.open_new_folder_dialog
        )
        self.btn_new_folder.pack(side="right", padx=(0, 8))
        self.btn_undo = ttk.Button(header, text="撤销上次移动", command=self.do_undo, state="disabled")
        self.btn_undo.pack(side="right", padx=(0, 8))
        self.btn_clear_cache = ttk.Button(header, text="清除缓存", command=self.clear_caches)
        self.btn_clear_cache.pack(side="right", padx=(0, 8))

        config = ttk.LabelFrame(outer, text="整理设置", padding=10)
        config.pack(fill="x", pady=(10, 8))
        config.columnconfigure(1, weight=1)
        config.columnconfigure(3, weight=1)

        ttk.Label(config, text="源收藏夹").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.src_combo = ttk.Combobox(config, state="readonly")
        self.src_combo.grid(row=0, column=1, sticky="ew", padx=(0, 16))
        ttk.Label(config, text="目标收藏夹").grid(row=0, column=2, sticky="w", padx=(0, 6))
        self.tar_combo = ttk.Combobox(config, state="readonly")
        self.tar_combo.grid(row=0, column=3, sticky="ew")

        ttk.Label(config, text="关键字").grid(row=1, column=0, sticky="w", padx=(0, 6), pady=(8, 0))
        self.keyword_var = tk.StringVar()
        self.keyword_entry = ttk.Entry(config, textvariable=self.keyword_var)
        self.keyword_entry.grid(row=1, column=1, sticky="ew", padx=(0, 16), pady=(8, 0))
        self.keyword_entry.bind("<Return>", lambda _event: self.do_search())
        self.tags_var = tk.BooleanVar(value=True)
        self.tag_workers_var = tk.BooleanVar(value=True)
        self.btn_search = ttk.Button(config, text="搜索匹配视频", command=self.do_search)
        self.btn_search.grid(row=1, column=3, sticky="e", pady=(8, 0))

        opts = ttk.Frame(config)
        opts.grid(row=3, column=0, columnspan=4, sticky="w", pady=(8, 0))
        ttk.Checkbutton(
            opts, text="同时匹配标签（较慢）", variable=self.tags_var
        ).pack(side="left")
        ttk.Checkbutton(
            opts, text="并发查询标签（%d 线程，可能触发限流）" % core.TAG_WORKERS,
            variable=self.tag_workers_var,
        ).pack(side="left", padx=(16, 0))
        ttk.Label(opts, text="扫描上限").pack(side="left", padx=(16, 0))
        self.scan_limit_var = tk.StringVar(value="0")
        self.scan_spin = ttk.Spinbox(
            opts, from_=0, to=100000, increment=100, width=8,
            textvariable=self.scan_limit_var,
        )
        self.scan_spin.pack(side="left", padx=(4, 0))
        ttk.Label(
            opts, text="个（0=不限，达到后自动停止，避免触发风控）", foreground="#666"
        ).pack(side="left")

        delay_frame = ttk.Frame(config)
        delay_frame.grid(row=4, column=0, columnspan=4, sticky="w", pady=(8, 0))
        ttk.Label(delay_frame, text="只读间隔").pack(side="left")
        self.read_delay_var = tk.StringVar(value=str(core.READ_DELAY))
        self.read_delay_spin = ttk.Spinbox(
            delay_frame, from_=0.1, to=10, increment=0.1, width=6,
            textvariable=self.read_delay_var,
        )
        self.read_delay_spin.pack(side="left", padx=(4, 0))
        ttk.Label(
            delay_frame,
            text="秒/次（翻页、查标签；0.3 约 3.3 次/秒，0.6 约 1.7 次/秒）",
            foreground="#666",
        ).pack(side="left", padx=(4, 0))
        self.guest_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            delay_frame,
            text="扫描使用游客身份（需公开收藏夹，写操作仍用登录身份）",
            variable=self.guest_var,
        ).pack(side="left", padx=(16, 0))
        self.refresh_scan_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            delay_frame,
            text="重新扫描（忽略本地缓存）",
            variable=self.refresh_scan_var,
        ).pack(side="left", padx=(16, 0))

        ttk.Label(config, text="操作方式").grid(row=2, column=0, sticky="w", padx=(0, 6), pady=(8, 0))
        self.mode_var = tk.StringVar(value="move")
        mode_frame = ttk.Frame(config)
        mode_frame.grid(row=2, column=1, columnspan=3, sticky="w", pady=(8, 0))
        ttk.Radiobutton(
            mode_frame, text="移动到目标收藏夹", variable=self.mode_var,
            value="move", command=self._on_mode_change,
        ).pack(side="left")
        ttk.Radiobutton(
            mode_frame, text="复制到目标收藏夹（源收藏夹保留）", variable=self.mode_var,
            value="copy", command=self._on_mode_change,
        ).pack(side="left", padx=(16, 0))

        list_frame = ttk.LabelFrame(outer, text="匹配结果（默认不勾选，点击第一列切换）", padding=8)
        list_frame.pack(fill="both", expand=True)

        columns = ("check", "title", "upper", "bvid", "type", "id")
        self.tree = ttk.Treeview(list_frame, columns=columns, show="headings", selectmode="browse")
        headings = {
            "check": ("选", 44, "center"),
            "title": ("标题", 500, "w"),
            "upper": ("UP 主", 150, "w"),
            "bvid": ("BV 号", 130, "w"),
            "type": ("类型", 60, "center"),
            "id": ("ID", 100, "center"),
        }
        for col, (text, width, anchor) in headings.items():
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, anchor=anchor, stretch=(col == "title"))
        self.tree.tag_configure("odd", background="#f6f7f9")
        self.tree.bind("<ButtonPress-1>", self._on_tree_press)
        self.tree.bind("<B1-Motion>", self._on_tree_drag)
        self.tree.bind("<ButtonRelease-1>", self._on_tree_release)

        scrollbar = ttk.Scrollbar(list_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        actions = ttk.Frame(outer)
        actions.pack(fill="x", pady=(8, 4))
        self.btn_select_all = ttk.Button(actions, text="全选", command=lambda: self._set_all(True))
        self.btn_select_all.pack(side="left")
        self.btn_select_none = ttk.Button(actions, text="全不选", command=lambda: self._set_all(False))
        self.btn_select_none.pack(side="left", padx=(6, 0))
        self.btn_move = ttk.Button(actions, text="移动选中项", command=self.do_transfer)
        self.btn_move.pack(side="right")
        self.btn_cancel = ttk.Button(
            actions, text="取消当前操作", command=self.cancel_current, state="disabled"
        )
        self.btn_cancel.pack(side="right", padx=(0, 8))
        self.count_var = tk.StringVar(value="尚未搜索")
        ttk.Label(actions, textvariable=self.count_var, foreground="#555").pack(side="left", padx=(16, 0))

        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(outer, textvariable=self.status_var, foreground="#666").pack(fill="x", pady=(4, 0))
        self._update_actions()

    # ------------------------------------------------------------ 通用辅助

    def _post(self, func, *args):
        # 后台线程只往队列放任务，由主线程轮询执行，避免跨线程操作 Tk。
        self.queue.put((func, args))

    def _poll_queue(self):
        while True:
            try:
                func, args = self.queue.get_nowait()
            except queue.Empty:
                break
            try:
                func(*args)
            except Exception as exc:
                try:
                    self._set_status("界面回调异常：%s" % exc)
                except Exception:
                    pass
        try:
            self.root.after(50, self._poll_queue)
        except tk.TclError:
            pass

    def _set_status(self, message):
        self.status_var.set(message)

    def _set_busy(self, busy, message=None, cancellable=False):
        was_busy = self.busy
        self.busy = busy
        if busy and not was_busy:
            self.cancel_event = threading.Event()
        state = "disabled" if busy else "normal"
        for button in (self.btn_auth, self.btn_refresh, self.btn_new_folder, self.btn_search,
                       self.btn_select_all, self.btn_select_none, self.btn_clear_cache):
            button.config(state=state)
        if busy:
            self.btn_move.config(state="disabled")
            self.btn_undo.config(state="disabled")
            self.btn_cancel.config(state="normal" if cancellable else "disabled")
        else:
            self.btn_cancel.config(state="disabled")
        self.keyword_entry.config(state=state)
        self.scan_spin.config(state=state)
        combo_state = "disabled" if busy else "readonly"
        self.src_combo.config(state=combo_state)
        self.tar_combo.config(state=combo_state)
        if message:
            self._set_status(message)
        self._update_actions()

    def cancel_current(self):
        if not self.busy:
            return
        self.cancel_event.set()
        self.btn_cancel.config(state="disabled")
        self._set_status("正在取消，等待当前请求结束…")

    def _on_cancelled(self):
        self._set_busy(False, "已取消当前操作")

    def _update_actions(self):
        count = sum(1 for _item, checked in self.items.values() if checked)
        label = "复制选中项" if self.mode_var.get() == "copy" else "移动选中项"
        if not self.busy:
            self.btn_move.config(
                state="normal" if count else "disabled",
                text="%s（%d）" % (label, count) if count else label,
            )
            self.btn_undo.config(state="normal" if self.last_move_log else "disabled")
        if not self.items:
            self.count_var.set("尚未搜索")
            return
        hint = ""
        if count > core.FOLDER_CAPACITY:
            hint += "；已选超过单夹 %d 上限，将自动分批" % core.FOLDER_CAPACITY
        tar = self._selected_folder(self.tar_combo)
        if count and tar:
            remaining = max(0, core.FOLDER_CAPACITY - int(tar.get("count") or 0))
            if count > remaining:
                hint += "；目标剩余容量 %d，超出部分将自动新建收藏夹" % remaining
        self.count_var.set("匹配 %d 个，已选 %d 个%s" % (len(self.items), count, hint))

    def _on_mode_change(self):
        self._update_actions()

    def run_async(self, work, on_success, silent=False):
        def target():
            try:
                result = work()
            except Cancelled:
                self._post(self._on_cancelled)
            except core.AuthError as exc:
                self._post(self._on_error, str(exc), True, silent)
            except core.BiliError as exc:
                self._post(self._on_error, "操作失败：%s" % exc, False, silent)
            except SystemExit as exc:
                self._post(self._on_error, str(exc), True, silent)
            except Exception as exc:
                self._post(self._on_error, "发生错误：%s" % exc, False, silent)
            else:
                self._post(on_success, result)

        threading.Thread(target=target, daemon=True).start()

    def _on_error(self, message, allow_reauth, silent=False):
        self._set_busy(False)
        self._set_status(message)
        if silent:
            return
        messagebox.showerror("出错了", message, parent=self.root)
        if allow_reauth:
            self.open_cookie_dialog()

    # ------------------------------------------------------------ 登录凭证

    def load_account(self):
        self._set_busy(True, "正在读取本地凭证…")
        try:
            cookie = core.load_cookie()
        except SystemExit as exc:
            self._set_busy(False)
            self._set_status(str(exc))
            self.open_cookie_dialog()
            return
        self._verify_and_load(cookie)

    def _verify_and_load(self, cookie):
        self.cookie = cookie
        self.client = core.BiliClient(cookie)
        client = self.client
        self._set_busy(True, "正在验证登录并获取收藏夹…")

        def work():
            me = client.whoami()
            return me, client.folders(me["mid"])

        def done(result):
            me, folders = result
            self.mid = me.get("mid")
            self.account_var.set("%s（UID %s）" % (me.get("uname", "?"), me.get("mid")))
            self._apply_folders(folders)
            self._set_busy(False, "登录有效，共 %d 个收藏夹" % len(folders))

        self.run_async(work, done)

    def _apply_folders(self, folders, preserve=False):
        old_src = self.folder_by_display.get(self.src_combo.get())
        old_tar = self.folder_by_display.get(self.tar_combo.get())
        self.folders = folders
        self.folder_by_display = {}
        displays = []
        for folder in folders:
            display = "%s（%d 个）  [id=%s]" % (folder["title"], folder["count"], folder["id"])
            displays.append(display)
            self.folder_by_display[display] = folder
        self.src_combo["values"] = displays
        self.tar_combo["values"] = displays

        restored_src = restored_tar = None
        if preserve:
            for display in displays:
                folder = self.folder_by_display[display]
                if old_src and folder["id"] == old_src["id"]:
                    restored_src = display
                if old_tar and folder["id"] == old_tar["id"]:
                    restored_tar = display
        if restored_src:
            self.src_combo.set(restored_src)
        elif displays:
            self.src_combo.current(0)
        if restored_tar:
            self.tar_combo.set(restored_tar)
        elif len(displays) > 1:
            self.tar_combo.current(1)
        elif displays:
            self.tar_combo.current(0)

    def _refresh_folders_silently(self):
        if not self.client or not self.mid:
            return
        client = self.client
        mid = self.mid

        def work():
            return client.folders(mid)

        self.run_async(work, lambda folders: self._apply_folders(folders, preserve=True), silent=True)

    def _refresh_folders_select(self, folder_id):
        """刷新收藏夹列表，并把指定 id 的收藏夹设为目标收藏夹。"""
        if not self.client or not self.mid:
            self._set_busy(False)
            return
        client = self.client
        mid = self.mid

        def work():
            return client.folders(mid)

        def apply(folders):
            self._apply_folders(folders, preserve=True)
            for display, folder in self.folder_by_display.items():
                if str(folder["id"]) == str(folder_id):
                    self.tar_combo.set(display)
                    self._set_busy(False, "已创建收藏夹并设为目标收藏夹")
                    return
            self._set_busy(False, "已创建收藏夹")

        self._set_busy(True, "正在刷新收藏夹列表…")
        self.run_async(work, apply, silent=True)

    def open_new_folder_dialog(self):
        if not self.client or not self.mid:
            messagebox.showinfo("提示", "请先完成登录。", parent=self.root)
            return

        win = tk.Toplevel(self.root)
        win.title("新建收藏夹")
        win.transient(self.root)
        win.grab_set()
        win.resizable(False, False)

        frame = ttk.Frame(win, padding=12)
        frame.pack(fill="both", expand=True)

        ttk.Label(
            frame, text="收藏夹名称（最多 %d 个字符）：" % core.FOLDER_TITLE_LIMIT
        ).pack(anchor="w")
        title_var = tk.StringVar()
        entry = ttk.Entry(frame, textvariable=title_var, width=44)
        entry.pack(fill="x", pady=(4, 10))
        entry.focus_set()

        privacy_var = tk.StringVar(value="0")
        radios = ttk.Frame(frame)
        radios.pack(fill="x")
        ttk.Label(radios, text="可见性：").pack(side="left")
        ttk.Radiobutton(
            radios, text="公开", variable=privacy_var, value="0"
        ).pack(side="left")
        ttk.Radiobutton(
            radios, text="私密（仅自己可见）", variable=privacy_var, value="1"
        ).pack(side="left", padx=(12, 0))

        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=(12, 0))
        status = tk.StringVar(value="")
        ttk.Label(buttons, textvariable=status, foreground="#c01c28").pack(side="left")

        def create():
            try:
                title = core.normalize_folder_title(title_var.get())
            except ValueError as exc:
                status.set(str(exc))
                return
            if any(folder["title"] == title for folder in self.folders):
                status.set("已存在同名收藏夹，请换一个名称")
                return
            privacy = 1 if privacy_var.get() == "1" else 0
            btn_create.config(state="disabled")
            btn_cancel.config(state="disabled")
            win.protocol("WM_DELETE_WINDOW", lambda: None)
            status.set("正在创建…")
            self._set_busy(True, "正在创建收藏夹「%s」…" % title)
            client = self.client

            def work():
                return client.create_folder(title, privacy)

            def done(folder):
                if win.winfo_exists():
                    win.destroy()
                self._set_status("已创建收藏夹「%s」，正在刷新列表…" % folder["title"])
                self._refresh_folders_select(folder["id"])

            def failed(message):
                self._set_busy(False)
                if win.winfo_exists():
                    btn_create.config(state="normal")
                    btn_cancel.config(state="normal")
                    win.protocol("WM_DELETE_WINDOW", win.destroy)
                    status.set(message)
                else:
                    self._set_status(message)

            def target():
                try:
                    result = work()
                except (core.BiliError, ValueError) as exc:
                    self._post(failed, str(exc))
                except Exception as exc:
                    self._post(failed, "创建失败：%s" % exc)
                else:
                    self._post(done, result)

            threading.Thread(target=target, daemon=True).start()

        btn_cancel = ttk.Button(buttons, text="取消", command=win.destroy)
        btn_cancel.pack(side="right")
        btn_create = ttk.Button(buttons, text="创建", command=create)
        btn_create.pack(side="right", padx=(0, 8))

    def clear_caches(self):
        if self.busy:
            return
        if not messagebox.askyesno(
            "清除缓存",
            "将删除本地扫描缓存（.bili_scan_cache.json）与标签缓存（.bili_tag_cache.json）。\n"
            "下次搜索会重新扫描并查询标签。是否继续？",
            parent=self.root,
        ):
            return
        removed = core.clear_cache_files()
        if self.client:
            self.client.reset_tag_cache()
        if removed:
            self._set_status("已清除缓存：%s" % "、".join(removed))
        else:
            self._set_status("没有可清除的缓存文件")

    def open_cookie_dialog(self):
        win = tk.Toplevel(self.root)
        win.title("登录 B 站")
        win.transient(self.root)
        win.grab_set()
        win.resizable(False, False)

        frame = ttk.Frame(win, padding=12)
        frame.pack(fill="both", expand=True)
        ttk.Label(
            frame,
            text="粘贴网页端 Cookie（必须包含 SESSDATA 和 bili_jct）：",
            wraplength=660,
            justify="left",
        ).pack(anchor="w")
        ttk.Label(
            frame,
            text="获取方式：浏览器登录 bilibili.com → F12 → Application（应用）→ Cookies\n"
                 "→ https://www.bilibili.com，复制 SESSDATA 与 bili_jct 的值。",
            foreground="#666",
            justify="left",
        ).pack(anchor="w", pady=(4, 8))
        ttk.Label(
            frame,
            text="注意：Cookie 会以明文保存在本机 .bilibili_cookie（已尽量限制文件权限），请勿分享该文件。",
            foreground="#a15c00",
            wraplength=660,
            justify="left",
        ).pack(anchor="w", pady=(0, 8))
        if self.cookie:
            ttk.Label(frame, text="当前已保存凭证，留空则保持不变。", foreground="#666").pack(anchor="w")

        entry = ttk.Entry(frame, width=80, show="*")
        entry.pack(fill="x")
        entry.focus_set()

        show_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            frame,
            text="显示明文",
            variable=show_var,
            command=lambda: entry.config(show="" if show_var.get() else "*"),
        ).pack(anchor="w", pady=(4, 0))

        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=(10, 0))
        status = tk.StringVar(value="")
        ttk.Label(buttons, textvariable=status, foreground="#c01c28").pack(side="left")

        def save():
            raw = entry.get().strip()
            if not raw:
                if self.cookie:
                    win.destroy()
                else:
                    status.set("请输入 Cookie")
                return
            try:
                cookie = core.normalize_cookie(raw)
            except ValueError as exc:
                status.set(str(exc))
                return
            btn_save.config(state="disabled")
            status.set("正在验证…")
            client = core.BiliClient(cookie)

            def work():
                return client.whoami()

            def done(_me):
                core.save_cookie(cookie)
                win.destroy()
                self._verify_and_load(cookie)

            def failed(message):
                btn_save.config(state="normal")
                status.set(message)

            def target():
                try:
                    result = work()
                except (core.BiliError, SystemExit) as exc:
                    self._post(failed, str(exc))
                except Exception as exc:
                    self._post(failed, "验证失败：%s" % exc)
                else:
                    self._post(done, result)

            threading.Thread(target=target, daemon=True).start()

        ttk.Button(buttons, text="取消", command=win.destroy).pack(side="right")
        btn_save = ttk.Button(buttons, text="保存并验证", command=save)
        btn_save.pack(side="right", padx=(0, 8))

    # ------------------------------------------------------------ 搜索

    def _selected_folder(self, combo):
        display = combo.get()
        return self.folder_by_display.get(display) if display else None

    def do_search(self):
        if self.busy or not self.client:
            messagebox.showinfo("提示", "请先完成登录。", parent=self.root)
            return
        src = self._selected_folder(self.src_combo)
        try:
            keyword = core.require_keyword(self.keyword_var.get())
        except ValueError as exc:
            messagebox.showwarning("提示", str(exc), parent=self.root)
            return
        if not src:
            messagebox.showwarning("提示", "请选择源收藏夹。", parent=self.root)
            return
        try:
            scan_limit = int(self.scan_limit_var.get().strip() or "0")
        except ValueError:
            messagebox.showwarning("提示", "扫描上限必须是整数。", parent=self.root)
            return
        if scan_limit < 0:
            messagebox.showwarning("提示", "扫描上限不能为负数。", parent=self.root)
            return
        try:
            read_delay = float(self.read_delay_var.get().strip() or core.READ_DELAY)
        except ValueError:
            messagebox.showwarning("提示", "只读间隔必须是数字。", parent=self.root)
            return
        if not 0.1 <= read_delay <= 10:
            messagebox.showwarning("提示", "只读间隔需在 0.1~10 秒之间。", parent=self.root)
            return

        self._clear_results()
        self._set_busy(True, "正在扫描“%s”…" % keyword, cancellable=True)
        client = self.client
        client.read_delay = read_delay
        guest_mode = self.guest_var.get()
        scan_client = core.BiliClient("", read_delay=read_delay) if guest_mode else client
        folder_id = src["id"]
        include_tags = self.tags_var.get()
        tag_workers = core.TAG_WORKERS if self.tag_workers_var.get() else 1
        refresh_scan = self.refresh_scan_var.get()
        cancel = self.cancel_event
        scan_state = {}
        tag_state = {}

        def scan_progress(seen, total):
            self._post(self._set_status, "正在扫描 %d/%s…" % (seen, total or "?"))

        def scan():
            return core.scan_folder(
                scan_client, folder_id,
                progress=scan_progress, should_stop=cancel.is_set,
                limit=scan_limit, state=scan_state,
                use_cache=not refresh_scan, expected_count=src.get("count"),
                refresh=refresh_scan,
            )

        def finish(items):
            self._populate(items)
            notes = []
            if scan_state.get("from_cache"):
                cached_at = scan_state.get("cached_at") or time.time()
                notes.append(
                    "使用本地扫描缓存（%s），勾选「重新扫描」可强制刷新"
                    % time.strftime("%Y-%m-%d %H:%M", time.localtime(cached_at))
                )
            if tag_state.get("rate_limited"):
                notes.append("查询标签时触发限流，已立即停止，结果可能不完整")
            if guest_mode and (scan_state.get("scanned") or 0) == 0 and (src.get("count") or 0) > 0:
                notes.append("游客身份没有读到收藏夹内容，收藏夹可能不是公开的；请设为公开或关闭游客模式")
            if scan_state.get("truncated"):
                notes.append(
                    "已达到扫描上限 %d，仅扫描前 %d 个（共约 %s 个），结果可能不完整"
                    % (
                        scan_limit,
                        scan_state.get("scanned") or 0,
                        scan_state.get("total") or "?",
                    )
                )
            note = "".join("；" + text for text in notes)
            if cancel.is_set():
                self._set_busy(False, "已取消，仅显示已完成的 %d 个匹配%s" % (len(items), note))
            else:
                self._set_busy(
                    False, "在“%s”中匹配到 %d 个视频%s" % (src["title"], len(items), note)
                )

        def scanned(items):
            if cancel.is_set():
                finish(items)
                return
            basic = core.basic_matches(items, keyword)
            pending = core.tag_candidates(items, keyword, basic) if include_tags else []
            if pending:
                seconds = int(len(pending) * max(scan_client.read_delay, 0.05) + 1)
                if seconds < 120:
                    duration = "%d 秒" % seconds
                else:
                    duration = "约 %.1f 分钟" % (seconds / 60.0)
                answer = messagebox.askyesno(
                    "标签匹配",
                    "标题/UP 主已匹配 %d 个视频。\n"
                    "还需为 %d 个视频查询标签（已缓存的会跳过），预计 %s。\n\n是否继续匹配标签？"
                    % (len(basic), len(pending), duration),
                    parent=self.root,
                )
                if answer:
                    self._set_busy(True, "正在匹配标签…", cancellable=True)

                    def tag_progress(done, total):
                        self._post(self._set_status, "标签匹配 %d/%d…" % (done, total))

                    def tag_work():
                        return core.tag_matches(
                            scan_client, items, keyword, basic, progress=tag_progress,
                            should_stop=cancel.is_set, workers=tag_workers,
                            state=tag_state,
                        )

                    self.run_async(tag_work, finish)
                    return
            finish(basic)

        self.run_async(scan, scanned)

    def _clear_results(self):
        self.tree.delete(*self.tree.get_children())
        self.items.clear()
        self._update_actions()

    def _populate(self, items):
        for index, item in enumerate(items):
            upper = (item.get("upper") or {}).get("name") or "?"
            iid = self.tree.insert(
                "",
                "end",
                values=(
                    UNCHECKED,
                    core.shorten(item.get("title"), 80),
                    core.shorten(upper, 30),
                    item.get("bvid") or "-",
                    item.get("type"),
                    item.get("id"),
                ),
                tags=("odd",) if index % 2 else (),
            )
            self.items[iid] = (item, False)
        self._update_actions()

    def _on_tree_press(self, event):
        self._drag_anchor = None
        self._drag_anchor_index = None
        self._drag_applied = set()
        self._drag_original = None
        self._drag_moved = False
        if self.busy:
            return
        if self.tree.identify("region", event.x, event.y) != "cell":
            return
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        _item, checked = self.items[iid]
        self._drag_anchor = iid
        self._drag_anchor_index = self.tree.index(iid)
        self._drag_column = self.tree.identify_column(event.x)
        self._drag_value = not checked

    def _on_tree_drag(self, event):
        if self.busy or not self._drag_anchor:
            return
        iid = self.tree.identify_row(event.y)
        if not iid:
            if event.y < 20:
                self.tree.yview_scroll(-1, "units")
            elif event.y > self.tree.winfo_height() - 20:
                self.tree.yview_scroll(1, "units")
            return
        current = self.tree.index(iid)
        if current == self._drag_anchor_index and not self._drag_moved:
            return
        children = self.tree.get_children()
        low, high = sorted((self._drag_anchor_index, current))
        covered = set(children[low: high + 1])
        if self._drag_original is None:
            self._drag_original = {
                row_id: checked for row_id, (_item, checked) in self.items.items()
            }
        changed = False
        for row_id in self._drag_applied - covered:
            changed = self._set_checked(
                row_id, self._drag_original.get(row_id, False)
            ) or changed
        for row_id in covered - self._drag_applied:
            changed = self._set_checked(row_id, self._drag_value) or changed
        self._drag_applied = covered
        self._drag_moved = True
        self.tree.see(iid)
        if changed:
            self._update_actions()

    def _on_tree_release(self, _event):
        anchor = self._drag_anchor
        moved = self._drag_moved
        column = self._drag_column
        self._drag_anchor = None
        self._drag_anchor_index = None
        self._drag_applied = set()
        self._drag_original = None
        self._drag_moved = False
        if self.busy or not anchor or moved:
            return
        if column == "#1":
            self._toggle_item(anchor)

    def _set_checked(self, iid, value):
        item, checked = self.items[iid]
        if checked == value:
            return False
        self.items[iid] = (item, value)
        self.tree.set(iid, "check", CHECKED if value else UNCHECKED)
        return True

    def _toggle_item(self, iid):
        item, checked = self.items[iid]
        checked = not checked
        self.items[iid] = (item, checked)
        self.tree.set(iid, "check", CHECKED if checked else UNCHECKED)
        self._update_actions()

    def _set_all(self, checked):
        if self.busy:
            return
        for iid, (item, _old) in self.items.items():
            self.items[iid] = (item, checked)
            self.tree.set(iid, "check", CHECKED if checked else UNCHECKED)
        self._update_actions()

    # ------------------------------------------------------------ 批量移动 / 复制

    def do_transfer(self):
        if self.busy or not self.client:
            return
        action = self.mode_var.get()
        label = "复制" if action == "copy" else "移动"
        src = self._selected_folder(self.src_combo)
        tar = self._selected_folder(self.tar_combo)
        if not src or not tar:
            messagebox.showwarning("提示", "请选择源收藏夹和目标收藏夹。", parent=self.root)
            return
        if src["id"] == tar["id"]:
            messagebox.showwarning("提示", "源收藏夹和目标收藏夹不能相同。", parent=self.root)
            return
        selected = [item for item, checked in self.items.values() if checked]
        if not selected:
            messagebox.showwarning("提示", "请先勾选要%s的视频。" % label, parent=self.root)
            return
        if self.mid is None:
            messagebox.showwarning("提示", "缺少账号信息，请重新登录。", parent=self.root)
            return

        client = self.client
        mid = self.mid
        self._set_busy(True, "正在检查目标收藏夹容量…")

        def work():
            return client.folders(mid)

        def ready(folders):
            try:
                self._apply_folders(folders, preserve=True)
                src_now = next(
                    (folder for folder in self.folders if str(folder["id"]) == str(src["id"])),
                    src,
                )
                tar_now = next(
                    (folder for folder in self.folders if str(folder["id"]) == str(tar["id"])),
                    tar,
                )
                if str(src_now["id"]) == str(tar_now["id"]):
                    self._set_busy(False)
                    messagebox.showwarning(
                        "提示", "源收藏夹和目标收藏夹不能相同。", parent=self.root
                    )
                    return
                plans = core.plan_split_transfer(selected, tar_now, self.folders)
                question = self._build_transfer_question(
                    action, selected, src_now, tar_now, plans
                )
                if not messagebox.askyesno("确认%s" % label, question, parent=self.root):
                    self._set_busy(False)
                    return
                self._start_transfer(client, selected, src_now, tar_now, action, label)
            except Exception as exc:
                self._set_busy(False)
                self._set_status("检查目标收藏夹容量失败：%s" % exc)

        self.run_async(work, ready)

    def _build_transfer_question(self, action, selected, src, tar, plans):
        if action == "copy":
            lines = [
                "即将把 %d 个视频从「%s」复制到「%s」。"
                % (len(selected), src["title"], tar["title"]),
                "",
                "源收藏夹中的视频会保留，是否继续？",
            ]
        else:
            lines = [
                "即将把 %d 个视频从「%s」移动到「%s」。"
                % (len(selected), src["title"], tar["title"]),
                "",
                "移动会把这些视频从源收藏夹移除，是否继续？",
            ]
        if len(plans) > 1:
            remaining = max(0, core.FOLDER_CAPACITY - int(tar.get("count") or 0))
            lines.extend(
                [
                    "",
                    "注意：目标收藏夹当前 %d 个，剩余容量 %d，已选 %d 个，将分批存放："
                    % (int(tar.get("count") or 0), remaining, len(selected)),
                ]
            )
            for folder, chunk in plans:
                prefix = "新建" if folder.get("new") else "存入"
                privacy = ""
                if folder.get("new"):
                    privacy = "，%s" % ("私密" if folder.get("privacy") == 1 else "公开")
                lines.append(
                    "· %s「%s」%s：%d 个"
                    % (prefix, folder.get("title"), privacy, len(chunk))
                )
        return "\n".join(lines)

    def _start_transfer(self, client, selected, src, tar, action, label):
        self._set_busy(True, "正在%s…" % label)

        def progress(_done, _total, message):
            self._post(self._set_status, message)

        def work():
            return core.run_split_transfer(
                client, selected, src, tar, action=action,
                folders=self.folders, on_progress=progress,
            )

        def done(outcome):
            if outcome.action == "move" and outcome.log_path:
                self.last_move_log = outcome.log_path
            if outcome.action == "move" and outcome.verified:
                moved_keys = {(item.get("id"), item.get("type")) for item in outcome.succeeded}
                for iid, (item, _checked) in list(self.items.items()):
                    if (item.get("id"), item.get("type")) in moved_keys:
                        self.tree.delete(iid)
                        del self.items[iid]
            self._set_busy(False)
            self._update_actions()
            self._refresh_folders_silently()
            self._report_transfer(outcome)
            if isinstance(outcome.aborted, core.AuthError):
                self.open_cookie_dialog()

        self.run_async(work, done)

    def _report_transfer(self, outcome):
        label = "复制" if outcome.action == "copy" else "移动"
        lines = [
            "成功 %d，失败 %d，未确认 %d，未处理 %d"
            % (
                len(outcome.succeeded),
                len(outcome.failed),
                len(outcome.uncertain),
                len(outcome.skipped),
            )
        ]
        if outcome.verified:
            if outcome.action == "copy":
                lines.append("已核对目标收藏夹状态。")
            else:
                lines.append("已核对源收藏夹和目标收藏夹状态。")
        elif outcome.verify_error:
            suffix = "" if outcome.action == "copy" else "（列表中未删除任何行）"
            lines.append(outcome.verify_error + suffix)
        else:
            lines.append("未核对%s结果。" % label)
        if outcome.aborted:
            lines.append("流程中止：%s" % outcome.aborted)
        if outcome.interrupted:
            lines.append("流程被手动中断。")

        created = getattr(outcome, "created_folders", None)
        if created:
            lines.append("")
            lines.append("已新建收藏夹：")
            for folder in created:
                lines.append("- %s（id=%s）" % (folder.get("title"), folder.get("id")))
        plans = getattr(outcome, "plan", None)
        if plans and len(plans) > 1:
            lines.append("分批存放：")
            for folder, chunk in plans:
                lines.append("- %s：%d 个" % (folder.get("title"), len(chunk)))

        problems = outcome.failed + outcome.uncertain
        if problems:
            lines.append("")
            lines.append("问题清单（最多显示 10 条）：")
            for item, reason in problems[:10]:
                lines.append("- %s：%s" % (core.shorten(item.get("title"), 40), reason))
            if len(problems) > 10:
                lines.append("……其余 %d 条见日志文件。" % (len(problems) - 10))

        if outcome.log_path:
            lines.append("")
            lines.append("完整日志：%s" % outcome.log_path)
        if outcome.log_error:
            lines.append("日志写入失败：%s" % outcome.log_error)

        text = "\n".join(lines)
        if outcome.failed or outcome.uncertain or outcome.aborted or outcome.interrupted:
            messagebox.showwarning("%s结果" % label, text, parent=self.root)
        else:
            messagebox.showinfo("%s完成" % label, text, parent=self.root)

    # ------------------------------------------------------------ 撤销

    def do_undo(self):
        if self.busy or not self.client:
            return
        if not self.last_move_log:
            messagebox.showinfo("提示", "本次会话还没有可撤销的移动。", parent=self.root)
            return
        log_path = self.last_move_log
        try:
            entries = core.read_move_log(log_path)
        except Exception as exc:
            messagebox.showerror("无法读取日志", str(exc), parent=self.root)
            return
        successes = [
            entry for entry in entries
            if entry.get("result") == "success" and entry.get("action") == "move"
        ]
        if not successes:
            messagebox.showinfo("提示", "该日志中没有可撤销的成功移动。", parent=self.root)
            return
        if not messagebox.askyesno(
            "确认撤销",
            "将把本次移动的 %d 个视频从目标收藏夹移回源收藏夹。\n\n是否继续？" % len(successes),
            parent=self.root,
        ):
            return

        client = self.client
        self._set_busy(True, "正在撤销…")

        def progress(_done, _total, message):
            self._post(self._set_status, message)

        def work():
            return core.undo_from_log(client, log_path, on_progress=progress)

        def done(outcomes):
            ok = sum(len(outcome.succeeded) for outcome in outcomes)
            failed = sum(len(outcome.failed) + len(outcome.uncertain) for outcome in outcomes)
            aborted = [outcome for outcome in outcomes if outcome.aborted or outcome.interrupted]
            logs = [str(outcome.log_path) for outcome in outcomes if outcome.log_path]
            self._set_busy(False)
            self._refresh_folders_silently()
            self._clear_results()
            text = "撤销成功 %d 个，失败/未确认 %d 个。" % (ok, failed)
            if logs:
                text += "\n\n撤销日志：\n" + "\n".join(logs)
            if failed or aborted:
                messagebox.showwarning("撤销结果", text, parent=self.root)
            else:
                self.last_move_log = None
                self._update_actions()
                messagebox.showinfo("撤销完成", text, parent=self.root)

        self.run_async(work, done)


def main():
    enable_dpi_awareness()
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
