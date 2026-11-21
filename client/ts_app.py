#!/usr/bin/env python3
"""
Truth Social Scheduler - local desktop app.

Schedule your OWN Truth Social posts and retruths, then let the app publish
them automatically while it's open. Unofficial: uses your own account's
access token against Truth Social's Mastodon-compatible API.

Run:  python ts_app.py   (or double-click run_app.pyw)
"""

import csv
import json
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import requests
from PIL import Image, ImageTk

import ts_core
import license_client
import coordinator_client
import ai_priority
import ai_daily_posts
import engagement
import engager_followup
from instance_lock import InstanceLock
from ts_core import (load_config, save_config, load_queue, save_queue, log,
                     verify_token, process_due, has_any_account, TIME_FMT)

CHECK_EVERY_SECONDS = 15
THUMB_SIZE = (72, 72)


# --------------------------------------------------------------------------- #
# import a list of messages from a file
# --------------------------------------------------------------------------- #
def parse_message_file(path: str) -> list:
    """Read posts from a .txt, .csv, or .json file into a list of messages.

    .json : a JSON array of strings, e.g. ["post one", "post two"]
    .csv  : first column of each row is one message (a header row like
            'text'/'post'/'message' is skipped automatically)
    .txt  : blocks separated by a line containing only '---'; if there are no
            '---' separators, each non-empty line is treated as one message.
    """
    p = Path(path)
    suffix = p.suffix.lower()
    raw = p.read_text(encoding="utf-8-sig")

    if suffix == ".json":
        data = json.loads(raw)
        if not isinstance(data, list):
            raise ValueError("JSON file must contain a list of strings.")
        return [str(x).strip() for x in data if str(x).strip()]

    if suffix == ".csv":
        messages = []
        reader = csv.reader(raw.splitlines())
        for i, row in enumerate(reader):
            if not row:
                continue
            cell = row[0].strip()
            if not cell:
                continue
            if i == 0 and cell.lower() in ("text", "post", "posts", "message", "messages"):
                continue  # skip a header row
            messages.append(cell)
        return messages

    # .txt (or anything else): use --- separators, else one message per line
    if "---" in raw:
        parts = raw.split("\n---\n")
        if len(parts) == 1:
            parts = raw.split("---")
        return [m.strip() for m in parts if m.strip()]
    return [line.strip() for line in raw.splitlines() if line.strip()]


# --------------------------------------------------------------------------- #
# The app
# --------------------------------------------------------------------------- #
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.withdraw()
        self.license_status = license_client.ensure_license_gui(self)
        if not self.license_status or not self.license_status.valid:
            self.destroy()
            raise SystemExit(1)

        self._instance_lock = InstanceLock(ts_core.BASE_DIR)
        if not self._instance_lock.acquire():
            messagebox.showerror(
                "Scheduler already running",
                "Another scheduler/runner is already using this folder. Close the other copy first. "
                "v4.8 blocks parallel instances to prevent duplicate retruths and queue corruption.",
            )
            self.destroy()
            raise SystemExit(0)
        self.deiconify()
        self.title("Social Scheduler v6.2 - Central Control + AI Daily Posts")
        self.geometry("1180x760")
        self.minsize(1050, 680)

        self.cfg = load_config()
        self.queue = load_queue()
        self._stop = threading.Event()
        self.editing_id = None  # id of normal schedule item being edited
        self.ai_editing_id = None  # id of AI auto-comment task being edited
        self._sort_col = None  # active table sort column (None = by time)
        self._sort_reverse = False
        self._eng_rows = []  # last aggregated engagement rows (for re-sorting)
        self._eng_sort_col = "total"
        self._eng_sort_reverse = True
        self._eng_lock = threading.Lock()  # one engagement scan at a time
        self._followup_lock = threading.Lock()  # one follow/message cycle at a time
        self._auto_retruth_lock = threading.Lock()  # one source scan at a time
        self._ai_daily_lock = threading.Lock()  # one scheduled AI-news generation at a time
        self._follower_lock = threading.Lock()  # one follower comparison/cleanup at a time
        self._fm_rows = []
        self._fm_row_by_id = {}

        self._build_ui()
        self._refresh_account_choices()
        self.refresh_table()
        self._update_status_line()
        self._eng_load_initial()
        self._fm_load_initial()

        # background publisher
        self.worker = threading.Thread(target=self._worker_loop, daemon=True)
        self.worker.start()

        self.protocol("WM_DELETE_WINDOW", self.on_close)

    # ---------------- UI ---------------- #
    def _build_ui(self):
        self._build_menu()

        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=8, pady=8)

        self.tab_schedule = ttk.Frame(self.nb)
        self.tab_settings = ttk.Frame(self.nb)
        self.tab_ai = ttk.Frame(self.nb)
        self.tab_ai_daily = ttk.Frame(self.nb)
        self.tab_engagement = ttk.Frame(self.nb)
        self.tab_auto_retruth = ttk.Frame(self.nb)
        self.tab_network = ttk.Frame(self.nb)
        self.tab_followers = ttk.Frame(self.nb)
        self.nb.add(self.tab_schedule, text="Schedule")
        self.nb.add(self.tab_settings, text="Platform Accounts")
        self.nb.add(self.tab_ai, text="AI Auto Comment")
        self.nb.add(self.tab_ai_daily, text="AI Daily Posts")
        self.nb.add(self.tab_engagement, text="Engagement")
        self.nb.add(self.tab_auto_retruth, text="Auto Retruth")
        self.nb.add(self.tab_network, text="Network")
        self.nb.add(self.tab_followers, text="Followers")

        self._build_schedule_tab()
        self._build_settings_tab()
        self._build_ai_tab()
        self._build_ai_daily_posts_tab()
        self._build_engagement_tab()
        self._build_auto_retruth_tab()
        self._build_network_tab()
        self._build_follower_manager_tab()

        # bottom status bar
        self.status_var = tk.StringVar(value="")
        bar = ttk.Frame(self)
        bar.pack(fill="x", side="bottom")
        ttk.Label(bar, textvariable=self.status_var, anchor="w",
                  relief="sunken").pack(fill="x")

    def _build_menu(self):
        menubar = tk.Menu(self)

        backup_menu = tk.Menu(menubar, tearoff=0)
        backup_menu.add_command(
            label="Export settings && tasks...", command=self.on_export_backup)
        backup_menu.add_command(
            label="Import settings && tasks...", command=self.on_import_backup)
        menubar.add_cascade(label="Backup", menu=backup_menu)

        license_menu = tk.Menu(menubar, tearoff=0)
        license_menu.add_command(label="License information", command=self.on_license_info)
        license_menu.add_command(label="Replace / activate license", command=self.on_replace_license)
        menubar.add_cascade(label="License", menu=license_menu)

        maint_menu = tk.Menu(menubar, tearoff=0)
        maint_menu.add_command(
            label="Clear completed (done) tasks", command=self.on_clear_done)
        maint_menu.add_command(
            label="Clear history && logs", command=self.on_clear_history_logs)
        menubar.add_cascade(label="Maintenance", menu=maint_menu)

        self.config(menu=menubar)

    # ---------------- maintenance ---------------- #
    def on_clear_done(self):
        done = sum(1 for i in self.queue if i.get("status") == "done")
        if not done:
            messagebox.showinfo("Nothing to clear", "There are no completed tasks to remove.")
            return
        if not messagebox.askyesno(
                "Clear completed tasks",
                f"Remove {done} completed (done) task(s) from the schedule?\n\n"
                "Pending and repeating tasks are kept. This cannot be undone."):
            return
        # If the item being edited is about to disappear, cancel the edit first.
        done_ids = {i["id"] for i in self.queue if i.get("status") == "done"}
        if self.editing_id in done_ids:
            self.cancel_edit()
        if self.ai_editing_id in done_ids:
            self.cancel_ai_edit()
        removed = ts_core.clear_done_items(self.queue)
        save_queue(self.queue)
        self.refresh_table()
        self._update_status_line()
        log(f"Cleared {removed} completed task(s) from the schedule.")
        messagebox.showinfo("Done", f"Removed {removed} completed task(s).")

    def on_clear_history_logs(self):
        if not messagebox.askyesno(
                "Clear history & logs",
                "This empties:\n"
                "  - scheduler.log (activity log)\n"
                "  - ai_comment_history.json (record of posts already commented on)\n"
                "  - ai_daily_posts_history.json (AI Daily story/text history)\n\n"
                "Clearing AI histories means previously-used posts/stories can be picked again. "
                "This cannot be undone. Continue?"):
            return
        report = ts_core.clear_history_and_logs()
        errors = {k: v for k, v in report.items() if k.endswith("_error")}
        if errors:
            messagebox.showerror(
                "Partly cleared",
                "Some files could not be cleared:\n"
                + "\n".join(f"  - {k[:-6]}: {v}" for k, v in errors.items()))
        else:
            messagebox.showinfo("Cleared", "History and logs were emptied.")

    # ---------------- backup: export / import ---------------- #
    def on_export_backup(self):
        opts = self._backup_export_dialog()
        if opts is None:
            return
        default_name = "ts_scheduler_backup_" + datetime.now().strftime("%Y%m%d_%H%M") + ".json"
        path = filedialog.asksaveasfilename(
            title="Export settings & tasks",
            defaultextension=".json",
            initialfile=default_name,
            filetypes=[("Backup file", "*.json"), ("All files", "*.*")])
        if not path:
            return
        try:
            summary = ts_core.export_backup(
                path,
                include_tasks=opts["include_tasks"],
                include_secrets=opts["include_secrets"])
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("Export failed", str(e))
            return
        secret_note = ("Tokens/API key ARE included - keep this file private."
                       if summary["secrets"]
                       else "Tokens/API key were NOT included.")
        messagebox.showinfo(
            "Exported",
            f"Saved {summary['accounts']} account(s) and {summary['tasks']} task(s) to:\n"
            f"{Path(path).name}\n\n{secret_note}")

    def _backup_export_dialog(self):
        """Small modal dialog for export options. Returns dict or None if cancelled."""
        win = tk.Toplevel(self)
        win.title("Export options")
        win.transient(self)
        win.resizable(False, False)
        win.grab_set()

        include_tasks = tk.BooleanVar(value=True)
        include_secrets = tk.BooleanVar(value=True)
        result = {}

        frm = ttk.Frame(win)
        frm.pack(fill="both", expand=True, padx=14, pady=12)
        ttk.Label(frm, text="Choose what to put in the backup file:").pack(anchor="w")
        ttk.Checkbutton(frm, text="Scheduled tasks (the schedule)",
                        variable=include_tasks).pack(anchor="w", pady=(8, 0))
        ttk.Checkbutton(
            frm,
            text="Account tokens && OpenAI API key",
            variable=include_secrets).pack(anchor="w", pady=(4, 0))
        ttk.Label(
            frm,
            text=("Account names, base URLs and AI settings are always included.\n"
                  "Uncheck the secrets box if you plan to share this file with someone else."),
            foreground="#555", justify="left").pack(anchor="w", pady=(6, 0))

        btns = ttk.Frame(frm)
        btns.pack(anchor="e", pady=(14, 0))

        def do_export():
            result["include_tasks"] = bool(include_tasks.get())
            result["include_secrets"] = bool(include_secrets.get())
            win.destroy()

        ttk.Button(btns, text="Export", command=do_export).pack(side="left")
        ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="left", padx=6)

        win.wait_window()
        return result or None

    def on_import_backup(self):
        path = filedialog.askopenfilename(
            title="Import settings & tasks",
            filetypes=[("Backup / config / schedule", "*.json"), ("All files", "*.*")])
        if not path:
            return
        try:
            cfg_in, sched_in = ts_core.read_backup(path)
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("Import failed", str(e))
            return
        if cfg_in is None and sched_in is None:
            messagebox.showwarning("Nothing to import", "That file has no settings or tasks.")
            return

        opts = self._backup_import_dialog(cfg_in is not None, sched_in is not None,
                                          len(sched_in) if sched_in else 0)
        if opts is None:
            return

        applied = []
        if opts["settings"] and cfg_in is not None:
            self.cfg = ts_core._normalize_config(cfg_in)
            save_config(self.cfg)
            self._refresh_account_listbox()
            self._refresh_account_choices()
            self.on_new_account()
            self._reload_ai_fields_from_cfg()
            self._reload_auto_retruth_fields_from_cfg()
            self._reload_follower_manager_fields_from_cfg()
            applied.append(f"{len(self.cfg.get('accounts', []))} account(s) + AI settings")

        if opts["tasks"] and sched_in is not None:
            imported = [dict(t) for t in sched_in if isinstance(t, dict)]
            if opts["task_mode"] == "replace":
                # Cancel edits that point at tasks that are about to vanish.
                self.cancel_edit()
                self.cancel_ai_edit()
                self.queue = imported
            else:  # merge: give imported tasks fresh ids to avoid collisions
                for t in imported:
                    t["id"] = uuid.uuid4().hex[:8]
                self.queue.extend(imported)
            save_queue(self.queue)
            self.refresh_table()
            applied.append(f"{len(imported)} task(s) ({opts['task_mode']})")

        self._update_status_line()
        if applied:
            log("Imported backup: " + "; ".join(applied))
            messagebox.showinfo("Imported", "Imported:\n  - " + "\n  - ".join(applied))
        else:
            messagebox.showinfo("Nothing imported", "No options were selected.")

    def _backup_import_dialog(self, has_cfg, has_sched, n_tasks):
        """Modal dialog for import options. Returns dict or None if cancelled."""
        win = tk.Toplevel(self)
        win.title("Import options")
        win.transient(self)
        win.resizable(False, False)
        win.grab_set()

        want_settings = tk.BooleanVar(value=has_cfg)
        want_tasks = tk.BooleanVar(value=has_sched)
        task_mode = tk.StringVar(value="replace")
        result = {}

        frm = ttk.Frame(win)
        frm.pack(fill="both", expand=True, padx=14, pady=12)
        ttk.Label(frm, text="Choose what to import from this file:").pack(anchor="w")

        chk_settings = ttk.Checkbutton(
            frm, text="Account & AI settings (replaces current settings)",
            variable=want_settings)
        chk_settings.pack(anchor="w", pady=(8, 0))
        if not has_cfg:
            want_settings.set(False)
            chk_settings.configure(state="disabled")

        chk_tasks = ttk.Checkbutton(
            frm, text=f"Scheduled tasks ({n_tasks} in file)", variable=want_tasks)
        chk_tasks.pack(anchor="w", pady=(6, 0))

        mode_frame = ttk.Frame(frm)
        mode_frame.pack(anchor="w", padx=(22, 0), pady=(2, 0))
        rb_replace = ttk.Radiobutton(mode_frame, text="Replace all current tasks",
                                     variable=task_mode, value="replace")
        rb_merge = ttk.Radiobutton(mode_frame, text="Add to current tasks (merge)",
                                   variable=task_mode, value="merge")
        rb_replace.pack(anchor="w")
        rb_merge.pack(anchor="w")
        if not has_sched:
            want_tasks.set(False)
            chk_tasks.configure(state="disabled")
            rb_replace.configure(state="disabled")
            rb_merge.configure(state="disabled")

        btns = ttk.Frame(frm)
        btns.pack(anchor="e", pady=(14, 0))

        def do_import():
            result["settings"] = bool(want_settings.get())
            result["tasks"] = bool(want_tasks.get())
            result["task_mode"] = task_mode.get()
            win.destroy()

        ttk.Button(btns, text="Import", command=do_import).pack(side="left")
        ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="left", padx=6)

        win.wait_window()
        return result or None

    def _reload_ai_fields_from_cfg(self):
        """Push the current self.cfg AI settings back into the AI-tab widgets."""
        ai = self.cfg.get("ai") or {}
        self.ai_provider_var.set(ai.get("provider", "ollama"))
        self.ai_gateway_url_var.set(ai.get("gateway_url", "http://127.0.0.1:8091"))
        self.ai_gateway_token_var.set(ai.get("gateway_token", ""))
        self.ai_local_model_var.set(ai.get("local_model", "qwen3.5:9b"))
        self.ai_key_var.set(ai.get("api_key", ""))
        self.ai_model_var.set(ai.get("model", "gpt-5.6-luna"))
        self.ai_feed_path_var.set(ai.get("feed_path", "/api/v1/timelines/home"))
        self.ai_api_url_var.set(ai.get("api_url", "https://api.openai.com/v1/responses"))
        blocked = ai.get("blocked_keywords") or []
        self.ai_blocked_var.set(", ".join(str(x) for x in blocked))
        self.ai_instructions_txt.delete("1.0", "end")
        self.ai_instructions_txt.insert(
            "1.0", ai.get("instructions") or ts_core.ai_commenter.DEFAULT_AI_INSTRUCTIONS)

    def _build_schedule_tab(self):
        f = self.tab_schedule

        # --- new item form ---
        form = ttk.LabelFrame(f, text="Schedule something new")
        form.pack(fill="x", padx=6, pady=6)

        # type selector (in its own frame so all options fit on one row)
        type_frame = ttk.Frame(form)
        type_frame.grid(row=0, column=0, columnspan=4, sticky="w", padx=6, pady=4)
        ttk.Label(type_frame, text="Type:").pack(side="left")
        self.type_var = tk.StringVar(value="post")
        for label, val in (("Post", "post"), ("Retruth", "retruth"),
                           ("Un-retruth", "unretruth"), ("Recurring post", "recurring")):
            ttk.Radiobutton(type_frame, text=label, variable=self.type_var, value=val,
                            command=self._on_type_change).pack(side="left", padx=(8, 0))

        # which account publishes this item
        acct_bar = ttk.Frame(form)
        ttk.Label(acct_bar, text="Post as:").pack(side="left")
        self.acct_var = tk.StringVar()
        self.cbo_account = ttk.Combobox(acct_bar, textvariable=self.acct_var, width=16, state="readonly")
        self.cbo_account.pack(side="left", padx=4)
        acct_bar.grid(row=0, column=4, sticky="e", padx=6)

        # campaign name (recurring only)
        self.lbl_name = ttk.Label(form, text="Campaign name:")
        self.name_var = tk.StringVar()
        self.ent_name = ttk.Entry(form, textvariable=self.name_var, width=30)

        # post text / recurring messages
        self.lbl_text = ttk.Label(form, text="Post text:")
        self.txt = tk.Text(form, height=6, width=70, wrap="word")

        # import messages from a file (recurring only)
        self.import_row = ttk.Frame(form)
        ttk.Button(self.import_row, text="Import from file (.txt / .csv)...",
                   command=self.on_import_messages).pack(side="left")
        self.import_var = tk.StringVar(value="")
        ttk.Label(self.import_row, textvariable=self.import_var, foreground="#555").pack(side="left", padx=6)

        # image attachments (posts only)
        self.selected_images = []
        self.lbl_img_head = ttk.Label(form, text="Images:")
        self.img_row = ttk.Frame(form)
        self.btn_add_img = ttk.Button(self.img_row, text="Attach images...",
                                      command=self.on_pick_images)
        self.btn_add_img.pack(side="left")
        self.btn_clear_img = ttk.Button(self.img_row, text="Clear",
                                        command=self.on_clear_images)
        self.btn_clear_img.pack(side="left", padx=6)
        self.img_var = tk.StringVar(value="none")
        ttk.Label(self.img_row, textvariable=self.img_var, foreground="#555").pack(side="left", padx=6)

        # thumbnail preview strip (posts only)
        self.thumb_frame = ttk.Frame(form)
        self._thumb_imgs = []  # keep PhotoImage refs alive

        # retruth / un-retruth id
        self.lbl_id = ttk.Label(form, text="Post ID to retruth:")
        self.id_var = tk.StringVar()
        self.ent_id = ttk.Entry(form, textvariable=self.id_var, width=40)

        # retruth-only: repeat the boost and/or remove it later
        self.retruth_opts = ttk.Frame(form)
        self.repeat_retruth_var = tk.BooleanVar(value=False)
        self.chk_repeat_retruth = ttk.Checkbutton(
            self.retruth_opts,
            text="Repeat this retruth until the end time below",
            variable=self.repeat_retruth_var,
            command=self._on_retruth_repeat_change,
        )
        self.chk_repeat_retruth.grid(row=0, column=0, columnspan=5, sticky="w")

        self.auto_unretruth_var = tk.BooleanVar(value=False)
        self.chk_auto_unretruth = ttk.Checkbutton(
            self.retruth_opts,
            text="Remove each retruth after",
            variable=self.auto_unretruth_var,
        )
        self.chk_auto_unretruth.grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.unretruth_minutes_var = tk.StringVar(value="10")
        self.cbo_unretruth_minutes = ttk.Combobox(
            self.retruth_opts,
            textvariable=self.unretruth_minutes_var,
            width=6,
            values=("5", "10", "15", "30", "45", "60", "120"),
        )
        self.cbo_unretruth_minutes.grid(row=1, column=1, sticky="w", padx=4, pady=(4, 0))
        ttk.Label(self.retruth_opts, text="minutes").grid(
            row=1, column=2, sticky="w", pady=(4, 0)
        )
        self.lbl_unretruth_help = ttk.Label(
            self.retruth_opts,
            text="(required so the same post can be retruthed again)",
            foreground="#555",
        )
        self.lbl_unretruth_help.grid(row=1, column=3, sticky="w", padx=(8, 0), pady=(4, 0))

        # un-retruth-only: optionally repeat the removal request until an end time
        self.unretruth_opts = ttk.Frame(form)
        self.repeat_unretruth_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            self.unretruth_opts,
            text="Repeat un-retruth until end time",
            variable=self.repeat_unretruth_var,
            command=self._on_unretruth_repeat_change,
        ).pack(side="left")
        ttk.Label(
            self.unretruth_opts,
            text="(uses the interval and end time below)",
            foreground="#555",
        ).pack(side="left", padx=6)

        # recurring actions: interval + end time
        self.lbl_interval = ttk.Label(form, text="Repeat every:")
        self.interval_var = tk.StringVar(value="15")
        self.interval_row = ttk.Frame(form)
        self.cbo_interval = ttk.Combobox(self.interval_row, textvariable=self.interval_var,
                                         width=8, values=("5", "10", "15", "30", "60", "120", "1440"))
        self.cbo_interval.pack(side="left")
        ttk.Label(self.interval_row, text="minutes  |  add random delay up to").pack(side="left", padx=6)
        self.jitter_var = tk.StringVar(value="30")
        self.ent_jitter = ttk.Entry(self.interval_row, textvariable=self.jitter_var, width=5)
        self.ent_jitter.pack(side="left")
        ttk.Label(self.interval_row, text="sec (anti-bot; 0 = off)").pack(side="left", padx=(4, 0))

        self.lbl_end = ttk.Label(form, text="Stop after (end):")
        default_end = (datetime.now() + timedelta(days=1)).strftime(TIME_FMT)
        self.end_var = tk.StringVar(value=default_end)
        self.end_row = ttk.Frame(form)
        self.ent_end = ttk.Entry(self.end_row, textvariable=self.end_var, width=22)
        self.ent_end.pack(side="left")
        ttk.Label(self.end_row, text="YYYY-MM-DD HH:MM").pack(side="left", padx=6)
        self.loop_var = tk.BooleanVar(value=True)
        self.chk_loop = ttk.Checkbutton(
            self.end_row,
            text="Repeat list when finished (uncheck = post each once, then stop)",
            variable=self.loop_var,
        )
        self.chk_loop.pack(side="left", padx=(12, 0))

        # when / start
        self.lbl_when = ttk.Label(form, text="When (local time):")
        self.lbl_when.grid(row=8, column=0, sticky="w", padx=6, pady=4)
        default_when = (datetime.now() + timedelta(minutes=10)).strftime(TIME_FMT)
        self.when_var = tk.StringVar(value=default_when)
        ttk.Entry(form, textvariable=self.when_var, width=22).grid(row=8, column=1, sticky="w", padx=6)
        ttk.Label(form, text='format: YYYY-MM-DD HH:MM').grid(row=8, column=2, columnspan=3, sticky="w")

        self.btn_add = ttk.Button(form, text="Add to schedule", command=self.on_add)
        self.btn_add.grid(row=9, column=0, columnspan=2, sticky="w", padx=6, pady=8)
        self.btn_cancel_edit = ttk.Button(form, text="Cancel edit", command=self.cancel_edit)

        form.columnconfigure(1, weight=1)
        self._on_type_change()

        # --- queue table ---
        tblframe = ttk.LabelFrame(f, text="Scheduled items")
        tblframe.pack(fill="both", expand=True, padx=6, pady=6)

        # filter / search bar
        filt = ttk.Frame(tblframe)
        filt.pack(fill="x", padx=4, pady=(4, 2))
        ttk.Label(filt, text="Search:").pack(side="left")
        self.filter_text_var = tk.StringVar()
        ent_search = ttk.Entry(filt, textvariable=self.filter_text_var, width=26)
        ent_search.pack(side="left", padx=(3, 12))
        ttk.Label(filt, text="Status:").pack(side="left")
        self.filter_status_var = tk.StringVar(value="All")
        ttk.Combobox(filt, textvariable=self.filter_status_var, width=9, state="readonly",
                     values=("All", "pending", "done", "ranked_out", "expired", "error")).pack(side="left", padx=(3, 12))
        ttk.Label(filt, text="Type:").pack(side="left")
        self.filter_type_var = tk.StringVar(value="All")
        ttk.Combobox(
            filt, textvariable=self.filter_type_var, width=13, state="readonly",
            values=("All", "post", "recurring", "AI comment", "retruth",
                    "repeat RT", "un-retruth", "repeat un-RT"),
        ).pack(side="left", padx=(3, 12))
        ttk.Button(filt, text="Clear filters", command=self._clear_filters).pack(side="left")
        self._table_count_var = tk.StringVar(value="")
        ttk.Label(filt, textvariable=self._table_count_var, foreground="#555").pack(side="right")

        # re-filter live as any control changes
        for var in (self.filter_text_var, self.filter_status_var, self.filter_type_var):
            var.trace_add("write", lambda *_: self.refresh_table())

        # table + scrollbar in their own wrapper so the filter bar sits above them
        treewrap = ttk.Frame(tblframe)
        treewrap.pack(fill="both", expand=True)

        cols = ("when", "type", "account", "status", "detail")
        self.tree = ttk.Treeview(treewrap, columns=cols, show="headings", selectmode="extended")
        for c, w in (("when", 130), ("type", 95), ("account", 90), ("status", 70), ("detail", 375)):
            self.tree.heading(c, text=c.capitalize(),
                              command=lambda col=c: self._sort_by(col))
            self.tree.column(c, width=w, anchor="w")
        self.tree.pack(fill="both", expand=True, side="left")
        sb = ttk.Scrollbar(treewrap, orient="vertical", command=self.tree.yview)
        sb.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=sb.set)

        # colour rows by status for quick scanning
        self.tree.tag_configure("done", foreground="#8a8a8a")
        self.tree.tag_configure("error", foreground="#c0392b")
        self.tree.tag_configure("ranked_out", foreground="#8a8a8a")
        self.tree.tag_configure("expired", foreground="#8a8a8a")
        self.tree.tag_configure("pending", foreground="#1a1a1a")

        # convenience: double-click a row edits, Delete removes, F5 refreshes
        self.tree.bind("<Double-1>", self._on_tree_double_click)
        self.tree.bind("<Delete>", lambda _e: self.on_remove())
        self.tree.bind("<F5>", lambda _e: self.refresh_table())

        btns = ttk.Frame(f)
        btns.pack(fill="x", padx=6, pady=(0, 6))
        ttk.Button(btns, text="Edit selected", command=self.on_edit_selected).pack(side="left")
        ttk.Button(btns, text="Preview selected", command=self.on_preview_selected).pack(side="left", padx=6)
        ttk.Button(btns, text="Duplicate selected", command=self.on_duplicate_selected).pack(side="left")
        ttk.Button(btns, text="Remove selected", command=self.on_remove).pack(side="left", padx=6)
        ttk.Button(btns, text="Select all", command=lambda: self.tree.selection_set(self.tree.get_children())).pack(side="left")
        ttk.Button(btns, text="Publish due now", command=self.on_run_now).pack(side="left", padx=6)
        ttk.Button(btns, text="Refresh", command=self.refresh_table).pack(side="left")

    # ---------------- engagement stats tab ---------------- #
    def _build_engagement_tab(self):
        f = self.tab_engagement

        ctrl = ttk.LabelFrame(f, text="Who engages with me (likes, retruths, comments)")
        ctrl.pack(fill="x", padx=8, pady=(8, 4))

        # row 0: account + date range
        ttk.Label(ctrl, text="Account:").grid(row=0, column=0, sticky="w", padx=6, pady=4)
        self.eng_acct_var = tk.StringVar()
        self.eng_cbo_account = ttk.Combobox(
            ctrl, textvariable=self.eng_acct_var, width=18, state="readonly")
        self.eng_cbo_account.grid(row=0, column=1, sticky="w", padx=6, pady=4)

        ttk.Label(ctrl, text="Range:").grid(row=0, column=2, sticky="e", padx=6, pady=4)
        self.eng_range_var = tk.StringVar(value="Last 7 days")
        cbo_range = ttk.Combobox(
            ctrl, textvariable=self.eng_range_var, width=16, state="readonly",
            values=("Today", "Last 7 days", "Last 30 days", "Last 3 months",
                    "All time", "Custom"))
        cbo_range.grid(row=0, column=3, sticky="w", padx=6, pady=4)
        cbo_range.bind("<<ComboboxSelected>>", lambda _e: self._on_eng_range_change())

        # custom date fields (shown only for Custom)
        self.eng_custom_row = ttk.Frame(ctrl)
        ttk.Label(self.eng_custom_row, text="From:").pack(side="left")
        self.eng_from_var = tk.StringVar(
            value=(datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d"))
        ttk.Entry(self.eng_custom_row, textvariable=self.eng_from_var, width=12).pack(side="left", padx=(2, 8))
        ttk.Label(self.eng_custom_row, text="To:").pack(side="left")
        self.eng_to_var = tk.StringVar(value=datetime.now().strftime("%Y-%m-%d"))
        ttk.Entry(self.eng_custom_row, textvariable=self.eng_to_var, width=12).pack(side="left", padx=(2, 0))
        ttk.Label(self.eng_custom_row, text="(YYYY-MM-DD)", foreground="#555").pack(side="left", padx=6)
        self.eng_custom_row.grid(row=0, column=4, sticky="w", padx=6, pady=4)
        self.eng_custom_row.grid_remove()

        # row 1: scan controls + buttons (packed sub-frame so it all fits)
        row1 = ttk.Frame(ctrl)
        row1.grid(row=1, column=0, columnspan=5, sticky="w", padx=6, pady=4)
        ttk.Label(row1, text="Scan newest:").pack(side="left")
        self.eng_scan_var = tk.StringVar(
            value=str((self.cfg.get("engagement") or {}).get("max_posts", 200) or 200))
        cbo_scan = ttk.Combobox(row1, textvariable=self.eng_scan_var, width=7,
                                values=("50", "100", "200", "400", "800"))
        cbo_scan.pack(side="left", padx=(3, 2))
        cbo_scan.bind("<<ComboboxSelected>>", lambda _e: self.on_eng_scan_change())
        cbo_scan.bind("<FocusOut>", lambda _e: self.on_eng_scan_change())
        ttk.Label(row1, text="posts (type any number)").pack(side="left", padx=(0, 14))

        self.btn_eng_refresh = ttk.Button(
            row1, text="Refresh from platform", command=self.on_eng_refresh)
        self.btn_eng_refresh.pack(side="left")
        ttk.Button(row1, text="Apply range", command=self._eng_apply).pack(side="left", padx=6)

        ttk.Label(row1, text="  View:").pack(side="left")
        saved_view = str((self.cfg.get("engagement") or {}).get("view_mode", "recent"))
        self.eng_view_var = tk.StringVar(
            value="Current totals (legacy)" if saved_view == "legacy" else "Recent detected activity")
        cbo_view = ttk.Combobox(
            row1, textvariable=self.eng_view_var, width=24, state="readonly",
            values=("Recent detected activity", "Current totals (legacy)"))
        cbo_view.pack(side="left", padx=(3, 8))
        cbo_view.bind("<<ComboboxSelected>>", lambda _e: self._on_eng_view_change())
        if saved_view != "legacy":
            self._eng_sort_col = "last"
            self._eng_sort_reverse = True

        ttk.Label(row1, text="Min reactions:").pack(side="left")
        self.eng_min_var = tk.StringVar(value="1")
        cbo_min = ttk.Combobox(row1, textvariable=self.eng_min_var, width=5,
                               values=("1", "2", "3", "5", "10", "20"))
        cbo_min.pack(side="left", padx=(3, 0))
        self.eng_min_var.trace_add(
            "write", lambda *_: self._eng_render_rows() if hasattr(self, "eng_tree") else None)

        self.eng_status_var = tk.StringVar(value="No data yet - click 'Refresh from platform'.")
        ttk.Label(ctrl, textvariable=self.eng_status_var, foreground="#555").grid(
            row=2, column=0, columnspan=5, sticky="w", padx=6, pady=(2, 4))

        # automatic refresh toggle + interval. Frequent scans make the recent-activity
        # tracker more useful; the old config key is retained for compatibility.
        eng_cfg = self.cfg.get("engagement") or {}
        self.eng_auto_var = tk.BooleanVar(value=bool(eng_cfg.get("auto_daily", True)))
        auto_row = ttk.Frame(ctrl)
        auto_row.grid(row=3, column=0, columnspan=5, sticky="w", padx=6, pady=(0, 2))
        ttk.Checkbutton(
            auto_row, text="Automatically refresh engagement",
            variable=self.eng_auto_var, command=self.on_eng_auto_toggle,
        ).pack(side="left")
        ttk.Label(auto_row, text=" every ").pack(side="left")
        self.eng_interval_var = tk.StringVar(value=str(eng_cfg.get("interval_hours", 6) or 6))
        cbo_interval = ttk.Combobox(
            auto_row, textvariable=self.eng_interval_var, width=5,
            values=("1", "2", "3", "6", "12", "24"))
        cbo_interval.pack(side="left")
        cbo_interval.bind("<<ComboboxSelected>>", lambda _e: self.on_eng_auto_toggle())
        cbo_interval.bind("<FocusOut>", lambda _e: self.on_eng_auto_toggle())
        ttk.Label(auto_row, text=" hours (app or scheduled runner)").pack(side="left")

        self.eng_auto_info_var = tk.StringVar(value="")
        ttk.Label(ctrl, textvariable=self.eng_auto_info_var, foreground="#555").grid(
            row=4, column=0, columnspan=5, sticky="w", padx=6, pady=(0, 4))

        ctrl.columnconfigure(4, weight=1)

        # automatic follow of people who engage with this account
        follow_cfg = ((self.cfg.get("engagement") or {}).get("followup") or {})
        follow_box = ttk.LabelFrame(
            f, text="Automatically follow people who engage with me")
        follow_box.pack(fill="x", padx=8, pady=(2, 4))

        self.follow_enabled_var = tk.BooleanVar(value=bool(follow_cfg.get("enabled", False)))
        self.follow_dry_var = tk.BooleanVar(value=bool(follow_cfg.get("dry_run", True)))
        ttk.Checkbutton(
            follow_box, text="Enable automatic engager following",
            variable=self.follow_enabled_var,
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=6, pady=4)
        ttk.Checkbutton(
            follow_box, text="Dry run (preview only)",
            variable=self.follow_dry_var,
        ).grid(row=0, column=2, sticky="w", padx=6, pady=4)

        ttk.Label(follow_box, text="Minimum reactions before follow:").grid(
            row=0, column=3, sticky="e", padx=(12, 3), pady=4)
        self.follow_min_var = tk.StringVar(value=str(follow_cfg.get("min_engagement", 1)))
        ttk.Entry(follow_box, textvariable=self.follow_min_var, width=6).grid(
            row=0, column=4, sticky="w", pady=4)

        ttk.Label(follow_box, text="Lookback days:").grid(
            row=0, column=5, sticky="e", padx=(12, 3), pady=4)
        self.follow_days_var = tk.StringVar(value=str(follow_cfg.get("lookback_days", 30)))
        ttk.Entry(follow_box, textvariable=self.follow_days_var, width=6).grid(
            row=0, column=6, sticky="w", pady=4)

        ttk.Label(follow_box, text="Check every hours:").grid(
            row=0, column=7, sticky="e", padx=(12, 3), pady=4)
        self.follow_interval_var = tk.StringVar(value=str(follow_cfg.get("check_interval_hours", 6)))
        ttk.Entry(follow_box, textvariable=self.follow_interval_var, width=6).grid(
            row=0, column=8, sticky="w", pady=4)

        ttk.Label(follow_box, text="Follows/run:").grid(
            row=1, column=0, sticky="e", padx=6, pady=4)
        self.follow_run_var = tk.StringVar(value=str(follow_cfg.get("max_follows_per_run", 3)))
        ttk.Entry(follow_box, textvariable=self.follow_run_var, width=6).grid(
            row=1, column=1, sticky="w", pady=4)

        ttk.Label(follow_box, text="Follows/day:").grid(
            row=1, column=2, sticky="e", padx=(12, 3), pady=4)
        self.follow_day_var = tk.StringVar(value=str(follow_cfg.get("max_follows_per_day", 8)))
        ttk.Entry(follow_box, textvariable=self.follow_day_var, width=6).grid(
            row=1, column=3, sticky="w", pady=4)

        ttk.Label(follow_box, text="Random delay between follows:").grid(
            row=1, column=4, sticky="e", padx=(12, 3), pady=4)
        self.follow_delay_min_var = tk.StringVar(
            value=str(follow_cfg.get("follow_delay_min_seconds", 30)))
        ttk.Entry(follow_box, textvariable=self.follow_delay_min_var, width=6).grid(
            row=1, column=5, sticky="w", pady=4)
        ttk.Label(follow_box, text="to").grid(row=1, column=6, sticky="e", padx=3, pady=4)
        self.follow_delay_max_var = tk.StringVar(
            value=str(follow_cfg.get("follow_delay_max_seconds", 90)))
        ttk.Entry(follow_box, textvariable=self.follow_delay_max_var, width=6).grid(
            row=1, column=7, sticky="w", pady=4)
        ttk.Label(follow_box, text="sec").grid(row=1, column=8, sticky="w", padx=3, pady=4)

        # Optional follow-back message settings are kept, but following works without them.
        self.follow_send_messages_var = tk.BooleanVar(
            value=bool(follow_cfg.get("send_followback_messages", False)))
        ttk.Checkbutton(
            follow_box,
            text="Optional: send one AI message if an engager later follows me back",
            variable=self.follow_send_messages_var,
        ).grid(row=2, column=0, columnspan=5, sticky="w", padx=6, pady=4)

        ttk.Label(follow_box, text="Follow-back wait hours:").grid(
            row=2, column=5, sticky="e", padx=(12, 3), pady=4)
        self.follow_wait_var = tk.StringVar(value=str(follow_cfg.get("follow_back_wait_hours", 1)))
        ttk.Entry(follow_box, textvariable=self.follow_wait_var, width=6).grid(
            row=2, column=6, sticky="w", pady=4)

        ttk.Label(follow_box, text="Messages/run:").grid(
            row=2, column=7, sticky="e", padx=(12, 3), pady=4)
        self.message_run_var = tk.StringVar(value=str(follow_cfg.get("max_messages_per_run", 2)))
        ttk.Entry(follow_box, textvariable=self.message_run_var, width=6).grid(
            row=2, column=8, sticky="w", pady=4)

        ttk.Label(follow_box, text="Messages/day:").grid(
            row=2, column=9, sticky="e", padx=(12, 3), pady=4)
        self.message_day_var = tk.StringVar(value=str(follow_cfg.get("max_messages_per_day", 5)))
        ttk.Entry(follow_box, textvariable=self.message_day_var, width=6).grid(
            row=2, column=10, sticky="w", pady=4)

        self.follow_exclude_configured_var = tk.BooleanVar(
            value=bool(follow_cfg.get("exclude_configured_accounts", True)))
        ttk.Checkbutton(
            follow_box,
            text="Exclude every account configured in this scheduler",
            variable=self.follow_exclude_configured_var,
        ).grid(row=3, column=0, columnspan=5, sticky="w", padx=6, pady=4)

        ttk.Label(follow_box, text="Other excluded users / IDs:").grid(
            row=4, column=0, sticky="nw", padx=6, pady=4)
        self.follow_excluded_txt = tk.Text(follow_box, height=2, width=70, wrap="word")
        self.follow_excluded_txt.grid(row=4, column=1, columnspan=7, sticky="we", padx=4, pady=4)
        excluded_values = follow_cfg.get("excluded_accounts", [])
        if isinstance(excluded_values, str):
            excluded_text = excluded_values
        else:
            excluded_text = "\n".join(str(x) for x in (excluded_values or []))
        self.follow_excluded_txt.insert("1.0", excluded_text)

        ttk.Label(follow_box, text="AI message instructions:").grid(
            row=5, column=0, sticky="nw", padx=6, pady=4)
        self.follow_instructions_txt = tk.Text(follow_box, height=2, width=70, wrap="word")
        self.follow_instructions_txt.grid(row=5, column=1, columnspan=7, sticky="we", padx=4, pady=4)
        self.follow_instructions_txt.insert(
            "1.0", str(follow_cfg.get("user_message_instructions") or
                       "Thank them naturally for following back. Keep it short and not promotional."))

        follow_buttons = ttk.Frame(follow_box)
        follow_buttons.grid(row=4, column=8, columnspan=3, rowspan=2, sticky="nw", padx=6, pady=4)
        ttk.Button(follow_buttons, text="Save follow settings", command=self.on_followup_save).pack(fill="x")
        self.btn_followup_run = ttk.Button(
            follow_buttons, text="Follow eligible engagers now", command=self.on_followup_run_now)
        self.btn_followup_run.pack(fill="x", pady=(5, 0))

        self.follow_status_var = tk.StringVar(
            value=f"Last automatic follow check: {follow_cfg.get('last_run') or 'not yet'}")
        ttk.Label(follow_box, textvariable=self.follow_status_var, foreground="#555").grid(
            row=6, column=0, columnspan=11, sticky="w", padx=6, pady=(0, 3))
        ttk.Label(
            follow_box,
            text=("This section ONLY follows eligible engagers. It never unfollows anyone. "
                  "To remove non-followers, use the separate Followers tab: scan the account, review "
                  "who does not follow back, then run a manual delayed unfollow."),
            foreground="#555", wraplength=1050, justify="left").grid(
            row=7, column=0, columnspan=11, sticky="w", padx=6, pady=(0, 6))
        follow_box.columnconfigure(7, weight=1)

        # --- Auto-post new website articles to Truth Social (RSS) ---
        rss_cfg = self.cfg.get("rss_autopost") or {}
        rss_box = ttk.LabelFrame(f, text="Auto-post website articles to Truth Social (RSS)")
        rss_box.pack(fill="x", padx=8, pady=(2, 4))

        self.rss_enabled_var = tk.BooleanVar(value=bool(rss_cfg.get("enabled", False)))
        self.rss_dry_var = tk.BooleanVar(value=bool(rss_cfg.get("dry_run", False)))
        ttk.Checkbutton(rss_box, text="Enable auto-posting", variable=self.rss_enabled_var).grid(
            row=0, column=0, sticky="w", padx=6, pady=4)
        ttk.Checkbutton(rss_box, text="Dry run (preview only)", variable=self.rss_dry_var).grid(
            row=0, column=1, sticky="w", padx=6, pady=4)

        ttk.Label(rss_box, text="Check every (min):").grid(row=0, column=2, sticky="e", padx=(12, 3), pady=4)
        self.rss_interval_var = tk.StringVar(value=str(rss_cfg.get("check_interval_minutes", 5)))
        ttk.Entry(rss_box, textvariable=self.rss_interval_var, width=6).grid(row=0, column=3, sticky="w", pady=4)

        ttk.Label(rss_box, text="Max posts/run:").grid(row=0, column=4, sticky="e", padx=(12, 3), pady=4)
        self.rss_run_var = tk.StringVar(value=str(rss_cfg.get("max_posts_per_run", 3)))
        ttk.Entry(rss_box, textvariable=self.rss_run_var, width=6).grid(row=0, column=5, sticky="w", pady=4)

        ttk.Label(rss_box, text="Feed URL:").grid(row=1, column=0, sticky="e", padx=6, pady=4)
        self.rss_feed_var = tk.StringVar(value=str(rss_cfg.get("feed_url", "https://thetruedefender.news/rss")))
        ttk.Entry(rss_box, textvariable=self.rss_feed_var, width=54).grid(
            row=1, column=1, columnspan=4, sticky="we", padx=4, pady=4)

        rss_buttons = ttk.Frame(rss_box)
        rss_buttons.grid(row=0, column=6, rowspan=2, sticky="nw", padx=6, pady=4)
        ttk.Button(rss_buttons, text="Save settings", command=self.on_rss_save).pack(fill="x")
        ttk.Button(rss_buttons, text="Post new now", command=self.on_rss_run_now).pack(fill="x", pady=(5, 0))
        ttk.Button(rss_buttons, text="View posted log", command=self.on_rss_view_log).pack(fill="x", pady=(5, 0))

        self.rss_status_var = tk.StringVar(value=f"Last check: {rss_cfg.get('last_run') or 'not yet'}")
        ttk.Label(rss_box, textvariable=self.rss_status_var, foreground="#555").grid(
            row=2, column=0, columnspan=7, sticky="w", padx=6, pady=(0, 5))
        ttk.Label(
            rss_box,
            text=("New website articles post to the selected account automatically. The first run after "
                  "enabling only marks current articles as seen (posts nothing); only new articles post "
                  "after that. Works from this PC (Truth blocks cloud servers)."),
            foreground="#555", wraplength=1050, justify="left").grid(
            row=3, column=0, columnspan=7, sticky="w", padx=6, pady=(0, 6))
        rss_box.columnconfigure(1, weight=1)

        # summary line for the current range
        self.eng_summary_var = tk.StringVar(value="")
        ttk.Label(f, textvariable=self.eng_summary_var, font=("", 10, "bold")).pack(
            anchor="w", padx=12, pady=(2, 0))
        # repeat-engager breakdown
        self.eng_breakdown_var = tk.StringVar(value="")
        ttk.Label(f, textvariable=self.eng_breakdown_var, foreground="#333").pack(
            anchor="w", padx=12, pady=(0, 2))

        # results table
        tblframe = ttk.LabelFrame(f, text="Engagers (most active first)")
        tblframe.pack(fill="both", expand=True, padx=8, pady=6)

        cols = ("user", "name", "likes", "comments", "retruths", "total", "verified", "last")
        widths = {"user": 150, "name": 170, "likes": 60, "comments": 75,
                  "retruths": 70, "total": 60, "verified": 70, "last": 130}
        self.eng_tree = ttk.Treeview(tblframe, columns=cols, show="headings", selectmode="browse")
        for c in cols:
            self.eng_tree.heading(c, text=c.capitalize(),
                                  command=lambda col=c: self._eng_sort_by(col))
            anchor = "e" if c in ("likes", "comments", "retruths", "total") else "w"
            self.eng_tree.column(c, width=widths[c], anchor=anchor)
        self.eng_tree.pack(fill="both", expand=True, side="left")
        sb = ttk.Scrollbar(tblframe, orient="vertical", command=self.eng_tree.yview)
        sb.pack(side="right", fill="y")
        self.eng_tree.configure(yscrollcommand=sb.set)
        self.eng_tree.tag_configure("verified", foreground="#1565c0")

        ttk.Label(
            f,
            text=("Recent detected activity is the recommended view: after one baseline scan, a like or "
                  "retruth appears only when it is newly detected on a later scan, so old top engagers do "
                  "not look new forever. Comments use their real platform time. Current totals (legacy) "
                  "keeps the old snapshot view for historical scoring. The statistics scan itself remains read-only."),
            foreground="#555", wraplength=1050, justify="left").pack(
            anchor="w", padx=12, pady=(0, 8))

    def _eng_load_initial(self):
        """If a local cache already exists for the selected account, show it."""
        self._update_engagement_auto_info()
        name = self.eng_acct_var.get().strip()
        if not name:
            return
        cache = engagement.load_cache()
        if name in cache:
            summary = engagement.cache_summary(cache, name)
            baseline = ""
            if not summary.get("activity_tracking_initialized"):
                baseline = " | Recent tracker needs one Refresh to create its baseline"
            self.eng_status_var.set(
                f"Cached {summary.get('posts', 0)} posts | "
                f"{summary.get('unique_likers', 0)} unique likers, "
                f"{summary.get('unique_boosters', 0)} retruthers, "
                f"{summary.get('unique_commenters', 0)} commenters | "
                f"last scan {summary.get('last_scan', '?')}{baseline}")
            self._eng_apply()

    def on_eng_auto_toggle(self):
        eng = self.cfg.setdefault("engagement", {})
        eng["auto_daily"] = bool(self.eng_auto_var.get())
        try:
            interval = max(1, min(168, int(str(self.eng_interval_var.get()).strip())))
        except (ValueError, TypeError, AttributeError):
            interval = int(eng.get("interval_hours", 6) or 6)
        eng["interval_hours"] = interval
        self.eng_interval_var.set(str(interval))
        try:
            eng["max_posts"] = int(self.eng_scan_var.get())
        except (ValueError, AttributeError):
            eng.setdefault("max_posts", 50)
        save_config(self.cfg)
        self._update_engagement_auto_info()

    def _update_engagement_auto_info(self):
        if not hasattr(self, "eng_auto_info_var"):
            return
        eng = self.cfg.get("engagement") or {}
        if eng.get("auto_daily", True):
            last = eng.get("last_auto_refresh") or "not yet"
            interval = max(1, int(eng.get("interval_hours", 6) or 6))
            self.eng_auto_info_var.set(
                f"Automatic refresh: ON every {interval} hour(s)  |  last automatic run: {last}")
        else:
            self.eng_auto_info_var.set("Automatic refresh: OFF")

    def _eng_view_mode(self) -> str:
        return "legacy" if self.eng_view_var.get().startswith("Current totals") else "recent"

    def _on_eng_view_change(self):
        mode = self._eng_view_mode()
        eng = self.cfg.setdefault("engagement", {})
        eng["view_mode"] = mode
        save_config(self.cfg)
        self._eng_sort_col = "total" if mode == "legacy" else "last"
        self._eng_sort_reverse = True
        self._eng_apply()

    def _on_eng_range_change(self):
        if self.eng_range_var.get() == "Custom":
            self.eng_custom_row.grid()
        else:
            self.eng_custom_row.grid_remove()
        # re-aggregate immediately for the preset ranges
        if self.eng_range_var.get() != "Custom":
            self._eng_apply()

    def _eng_window(self):
        """Return (start, end) naive-local datetimes for the chosen range, or (None, None)."""
        choice = self.eng_range_var.get()
        now = datetime.now()
        if choice == "All time":
            return None, None
        if choice == "Today":
            return now.replace(hour=0, minute=0, second=0, microsecond=0), now
        if choice == "Last 7 days":
            return now - timedelta(days=7), now
        if choice == "Last 30 days":
            return now - timedelta(days=30), now
        if choice == "Last 3 months":
            return now - timedelta(days=90), now
        # custom
        try:
            start = datetime.strptime(self.eng_from_var.get().strip(), "%Y-%m-%d")
        except ValueError:
            start = None
        try:
            end = datetime.strptime(self.eng_to_var.get().strip(), "%Y-%m-%d")
            end = end.replace(hour=23, minute=59, second=59)
        except ValueError:
            end = now
        return start, end

    def on_eng_refresh(self):
        name = self.eng_acct_var.get().strip()
        acct = ts_core.get_account(self.cfg, name)
        if not acct or not acct.get("access_token"):
            messagebox.showerror("No account", "Select a platform account with a saved token first.")
            return
        max_posts = self._eng_scan_value()

        if not self._eng_lock.acquire(blocking=False):
            messagebox.showinfo("Please wait", "An engagement scan is already running.")
            return

        # remember the chosen depth so automatic refresh uses the same
        eng = self.cfg.setdefault("engagement", {})
        eng["max_posts"] = max_posts

        self.btn_eng_refresh.configure(state="disabled")
        self.eng_status_var.set("Scanning your posts on the platform...")

        def worker():
            try:
                summary = engagement.update_engagement(
                    acct, max_posts=max_posts,
                    progress=lambda m: self.after(0, lambda: self.eng_status_var.set(m)))
                self.after(0, lambda: self._eng_after_refresh(summary))
            except requests.HTTPError as e:
                code = e.response.status_code if e.response is not None else "?"
                body = e.response.text[:200] if e.response is not None else str(e)
                self.after(0, lambda: self._eng_refresh_failed(f"{code}: {body}"))
            except Exception as e:  # noqa: BLE001
                self.after(0, lambda: self._eng_refresh_failed(str(e)))
            finally:
                self._eng_lock.release()

        threading.Thread(target=worker, daemon=True).start()

    def _eng_refresh_failed(self, msg):
        self.btn_eng_refresh.configure(state="normal")
        self.eng_status_var.set("Refresh failed.")
        messagebox.showerror("Engagement refresh failed", msg)

    def _eng_after_refresh(self, summary):
        self.btn_eng_refresh.configure(state="normal")
        notes = []
        if summary.get("comments_blocked"):
            notes.append("comments endpoint blocked for this token")
        if summary.get("baseline_created"):
            notes.append("recent-activity baseline created; future new likes/retruths will be tracked")
        else:
            notes.append(
                f"new this scan: {summary.get('new_likes', 0)} like(s), "
                f"{summary.get('new_retruths', 0)} retruth(s), "
                f"{summary.get('new_comments', 0)} comment(s)")
        if summary.get("errors"):
            notes.append(f"{summary.get('errors')} per-post fetch error(s); old snapshots were preserved")
        suffix = " | " + " | ".join(notes) if notes else ""
        self.eng_status_var.set(
            f"Cached {summary.get('posts', 0)} posts | "
            f"{summary.get('unique_likers', 0)} unique likers, "
            f"{summary.get('unique_boosters', 0)} retruthers, "
            f"{summary.get('unique_commenters', 0)} commenters | "
            f"last scan {summary.get('last_scan', '?')}{suffix}")
        self._eng_apply()

    def _eng_scan_value(self) -> int:
        try:
            return max(5, min(2000, int(str(self.eng_scan_var.get()).strip())))
        except (ValueError, TypeError, AttributeError):
            return 200

    def _eng_min_value(self) -> int:
        try:
            return max(1, int(str(self.eng_min_var.get()).strip()))
        except (ValueError, TypeError, AttributeError):
            return 1

    def on_eng_scan_change(self):
        """Persist the chosen scan depth so automatic refresh reuses it."""
        n = self._eng_scan_value()
        if str(self.eng_scan_var.get()).strip() != str(n):
            self.eng_scan_var.set(str(n))
        eng = self.cfg.setdefault("engagement", {})
        if eng.get("max_posts") != n:
            eng["max_posts"] = n
            save_config(self.cfg)

    def _eng_apply(self):
        name = self.eng_acct_var.get().strip()
        if not name:
            return
        cache = engagement.load_cache()
        start, end = self._eng_window()
        mode = self._eng_view_mode()
        if mode == "legacy":
            rows, totals = engagement.aggregate(cache, name, start=start, end=end)
            mode_label = "Current totals"
        else:
            rows, totals = engagement.aggregate_recent_activity(cache, name, start=start, end=end)
            mode_label = "Recent detected"
        self._eng_rows = rows
        label = self.eng_range_var.get()
        total_reactions = totals["likes"] + totals["comments"] + totals["retruths"]
        self.eng_summary_var.set(
            f"{mode_label} / {label}:  {totals['people']} people  |  "
            f"{totals['likes']} likes, {totals['comments']} comments, {totals['retruths']} retruths  |  "
            f"{total_reactions} total reactions")
        self._update_eng_breakdown()
        self._eng_render_rows()

    def _update_eng_breakdown(self):
        rows = self._eng_rows
        once = sum(1 for r in rows if r["total"] == 1)
        few = sum(1 for r in rows if 2 <= r["total"] <= 3)
        many = sum(1 for r in rows if r["total"] >= 4)
        self.eng_breakdown_var.set(
            f"Repeat engagers:  {many} did 4+ reactions,   {few} did 2-3,   {once} reacted once")

    def _eng_render_rows(self):
        col = self._eng_sort_col
        rev = self._eng_sort_reverse
        min_r = self._eng_min_value()

        def key(r):
            v = r.get(col)
            if col == "user":
                return (r.get("acct") or "").lower()
            if col == "name":
                return (r.get("display_name") or "").lower()
            if col == "verified":
                return 1 if r.get("verified") else 0
            if col == "last":
                return r.get("last") or datetime.min
            return v if isinstance(v, (int, float)) else 0

        rows = [r for r in self._eng_rows if r["total"] >= min_r]
        rows.sort(key=key, reverse=rev)

        for iid in self.eng_tree.get_children():
            self.eng_tree.delete(iid)
        for i, r in enumerate(rows):
            last = r["last"].strftime("%Y-%m-%d %H:%M") if r.get("last") else "-"
            self.eng_tree.insert(
                "", "end", iid=str(i),
                tags=("verified",) if r.get("verified") else (),
                values=(f"@{r['acct']}", r.get("display_name", ""), r["likes"],
                        r["comments"], r["retruths"], r["total"],
                        "yes" if r.get("verified") else "", last))
        # reflect the min-reactions filter in the breakdown line
        base = self.eng_breakdown_var.get().split("   (showing")[0]
        if min_r > 1:
            self.eng_breakdown_var.set(base + f"   (showing {len(rows)} with {min_r}+ reactions)")
        else:
            self.eng_breakdown_var.set(base)

    def _eng_sort_by(self, col):
        if self._eng_sort_col == col:
            self._eng_sort_reverse = not self._eng_sort_reverse
        else:
            self._eng_sort_col = col
            # numeric-ish columns default to descending, text to ascending
            self._eng_sort_reverse = col in ("likes", "comments", "retruths", "total", "verified", "last")
        cols = ("user", "name", "likes", "comments", "retruths", "total", "verified", "last")
        for c in cols:
            arrow = ("  v" if self._eng_sort_reverse else "  ^") if c == col else ""
            self.eng_tree.heading(c, text=c.capitalize() + arrow)
        self._eng_render_rows()

    def _followup_int(self, var, default, minimum=0, maximum=10000):
        try:
            return max(minimum, min(maximum, int(str(var.get()).strip())))
        except (ValueError, TypeError, AttributeError):
            return default

    def _followup_settings_from_ui(self) -> dict:
        existing = ts_core.engagement_followup_settings(self.cfg)
        follow_run = self._followup_int(self.follow_run_var, 3, 0, 100)
        follow_day = self._followup_int(self.follow_day_var, 8, 0, 1000)
        # A lower daily cap silently caused runs such as 50/run + 8/day to stop
        # early. Keep the daily cap at least as high as the per-run request.
        if follow_day < follow_run:
            follow_day = follow_run
            self.follow_day_var.set(str(follow_day))

        delay_min = self._followup_int(self.follow_delay_min_var, 30, 0, 3600)
        delay_max = self._followup_int(self.follow_delay_max_var, 90, 0, 3600)
        if delay_max < delay_min:
            delay_min, delay_max = delay_max, delay_min
            self.follow_delay_min_var.set(str(delay_min))
            self.follow_delay_max_var.set(str(delay_max))

        return {
            **existing,
            "enabled": bool(self.follow_enabled_var.get()),
            "dry_run": bool(self.follow_dry_var.get()),
            "min_engagement": self._followup_int(self.follow_min_var, 1, 1, 100000),
            "lookback_days": self._followup_int(self.follow_days_var, 30, 1, 3650),
            "check_interval_hours": self._followup_int(self.follow_interval_var, 6, 1, 720),
            "follow_back_wait_hours": self._followup_int(self.follow_wait_var, 1, 0, 720),
            "max_follows_per_run": follow_run,
            "max_follows_per_day": follow_day,
            "follow_delay_min_seconds": delay_min,
            "follow_delay_max_seconds": delay_max,
            "send_followback_messages": bool(self.follow_send_messages_var.get()),
            # v4.2 separation: this workflow follows engagers only.
            "auto_unfollow_nonfollowers": False,
            "max_messages_per_run": self._followup_int(self.message_run_var, 2, 0, 100),
            "max_messages_per_day": self._followup_int(self.message_day_var, 5, 0, 1000),
            "message_max_chars": int(existing.get("message_max_chars", 280) or 280),
            "message_instructions": existing.get("message_instructions") or engager_followup.DEFAULT_MESSAGE_INSTRUCTIONS,
            "user_message_instructions": self.follow_instructions_txt.get("1.0", "end").strip(),
            "exclude_configured_accounts": bool(self.follow_exclude_configured_var.get()),
            "excluded_accounts": engager_followup.parse_exclusion_entries(
                self.follow_excluded_txt.get("1.0", "end")
            ),
        }

    def on_rss_save(self, show_message=True):
        rss = self.cfg.setdefault("rss_autopost", {})
        rss["enabled"] = bool(self.rss_enabled_var.get())
        rss["dry_run"] = bool(self.rss_dry_var.get())
        rss["feed_url"] = self.rss_feed_var.get().strip() or "https://thetruedefender.news/rss"
        try:
            rss["check_interval_minutes"] = max(1, int(self.rss_interval_var.get()))
        except (ValueError, TypeError):
            rss["check_interval_minutes"] = 5
        try:
            rss["max_posts_per_run"] = max(1, int(self.rss_run_var.get()))
        except (ValueError, TypeError):
            rss["max_posts_per_run"] = 3
        save_config(self.cfg)
        state = "ENABLED" if rss["enabled"] else "DISABLED"
        mode = "DRY RUN" if rss["dry_run"] else "LIVE"
        self.rss_status_var.set(
            f"Saved: {state}, {mode}, every {rss['check_interval_minutes']} min, "
            f"up to {rss['max_posts_per_run']}/run. Last check: {rss.get('last_run') or 'not yet'}"
        )
        if show_message:
            messagebox.showinfo(
                "RSS auto-post saved",
                "Saved. The first run after enabling only marks current articles as seen "
                "(posts nothing); new articles post after that.",
            )

    def on_rss_run_now(self):
        def worker():
            try:
                self.after(0, lambda: self.rss_status_var.set("Checking the feed now..."))
                res = ts_core.run_rss_autopost_if_due(self.cfg, force=True)
                action = res.get("action")
                if action == "seeded":
                    msg = f"Seeded {res.get('seeded', 0)} existing article(s); posted nothing (first run)."
                elif action == "disabled":
                    msg = "Auto-poster is disabled — enable it and save first."
                elif action == "error":
                    msg = f"Error: {res.get('error')}"
                else:
                    posted = res.get("posted", [])
                    last_id = posted[-1].get("status_id") if posted else None
                    msg = f"Posted {len(posted)} new article(s)."
                    if last_id:
                        msg += f" Last Truth ID: {last_id}"
                self.after(0, lambda m=msg: self.rss_status_var.set(m))
            except Exception as e:  # noqa: BLE001
                self.after(0, lambda: self.rss_status_var.set(f"Failed: {e}"))
        threading.Thread(target=worker, daemon=True).start()

    def on_rss_view_log(self):
        """Show the small database of posts published to Truth (id + date + title)."""
        try:
            records = ts_core.rss_posts_db()
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("Posted log", f"Could not read the log: {e}")
            return
        if not records:
            messagebox.showinfo("Posted log", "No articles have been posted to Truth yet.")
            return

        win = tk.Toplevel(self)
        win.title(f"Posted to Truth Social — {len(records)} record(s)")
        win.geometry("820x440")
        txt = tk.Text(win, wrap="none", font=("Consolas", 9))
        scroll = ttk.Scrollbar(win, orient="vertical", command=txt.yview)
        txt.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        txt.pack(side="left", fill="both", expand=True)

        txt.insert("end", f"{'PUBLISHED':<20}  {'TRUTH POST ID':<20}  TITLE\n")
        txt.insert("end", "-" * 110 + "\n")
        for rec in reversed(records[-500:]):  # newest first
            txt.insert(
                "end",
                f"{str(rec.get('posted_at', '')):<20}  "
                f"{str(rec.get('truth_status_id', '')):<20}  "
                f"{rec.get('title', '')}\n",
            )
            if rec.get("truth_url"):
                txt.insert("end", f"{'':<20}  {rec['truth_url']}\n")
        txt.configure(state="disabled")

    def on_followup_save(self, show_message=True):
        settings = self._followup_settings_from_ui()
        self.cfg.setdefault("engagement", {})["followup"] = settings
        save_config(self.cfg)
        mode = "DRY RUN" if settings.get("dry_run") else "LIVE"
        workflow = "follow + optional follow-back messages" if settings.get("send_followback_messages") else "FOLLOW ENGAGERS ONLY"
        self.follow_status_var.set(
            f"Saved: {mode}, {workflow}, threshold {settings['min_engagement']}+, "
            f"follow delay {settings['follow_delay_min_seconds']}-{settings['follow_delay_max_seconds']} sec, "
            f"limits {settings['max_follows_per_run']}/run and {settings['max_follows_per_day']}/day, "
            f"{len(settings.get('excluded_accounts') or [])} exclusion(s). "
            f"Last run: {settings.get('last_run') or 'not yet'}"
        )
        if show_message:
            messagebox.showinfo(
                "Follow-up settings saved",
                "Settings saved. Keep Dry run enabled until the previews and limits look correct."
            )
        return settings

    def on_followup_run_now(self):
        name = self.eng_acct_var.get().strip()
        acct = ts_core.get_account(self.cfg, name)
        if not acct or not acct.get("access_token"):
            messagebox.showerror("No account", "Select a platform account with a saved token first.")
            return
        if not self._followup_lock.acquire(blocking=False):
            messagebox.showinfo("Please wait", "A follow-up cycle is already running.")
            return

        settings = self.on_followup_save(show_message=False)
        self.btn_followup_run.configure(state="disabled")
        self.follow_status_var.set(f"Running follow-up check for {name}...")

        def worker():
            try:
                result = engager_followup.run_once(
                    self.cfg, acct, settings, force=True,
                    progress=lambda m: self.after(0, lambda text=m: self.follow_status_var.set(text)),
                )
                settings["last_run"] = datetime.now().strftime(ts_core.TIME_FMT_SEC)
                self.cfg.setdefault("engagement", {})["followup"] = settings
                save_config(self.cfg)
                self.after(0, lambda r=result: self._followup_after_run(name, r))
            except requests.HTTPError as e:
                code = e.response.status_code if e.response is not None else "?"
                body = e.response.text[:300] if e.response is not None else str(e)
                self.after(0, lambda: self._followup_failed(f"{code}: {body}"))
            except Exception as e:  # noqa: BLE001
                self.after(0, lambda: self._followup_failed(str(e)))
            finally:
                self._followup_lock.release()

        threading.Thread(target=worker, daemon=True).start()

    def _followup_after_run(self, name, result):
        self.btn_followup_run.configure(state="normal")
        action = result.get("action")
        if action == "dry_run":
            mode = "previewed"
        elif action == "busy":
            mode = "not started - another batch is already running"
        else:
            mode = "completed"
        follows = result.get("follows") or []
        messages = result.get("messages") or []
        skips = result.get("skips") or []
        workflow = "follow + messages" if result.get("message_enabled", True) else "FOLLOW ONLY"
        self.follow_status_var.set(
            f"{name}: {mode}; {workflow}; {len(follows)} follow(s), "
            f"{len(messages)} message(s), "
            f"{len(skips)} skip(s), {result.get('eligible', 0)} eligible engager(s), "
            f"{result.get('excluded_count', 0)} excluded."
        )
        if action == "busy":
            reason = (skips[0].get("reason") if skips else "another batch is already running")
            messagebox.showinfo("Engager follow-up result", f"No new batch started: {reason}.")
            return

        details = [
            f"Mode: {workflow}",
            (f"Follow budget this run: {result.get('follow_budget', 0)}. "
             f"Already followed today: {result.get('follows_today_before', 0)}. "
             f"Daily limit: {result.get('max_follows_per_day', 0)}. "
             f"Remaining after this run: {result.get('follow_daily_remaining_after', 0)}."),
            (f"Random follow delay: {result.get('follow_delay_min_seconds', 0)}-"
             f"{result.get('follow_delay_max_seconds', 0)} seconds."),
            "Unfollowing is disabled in the engager workflow. Use the Followers tab for a separate manual scan and delayed unfollow.",
        ]
        disabled_existing = int(result.get("disabled_existing_messages", 0) or 0)
        if disabled_existing:
            details.append(
                f"FOLLOW ONLY disabled {disabled_existing} pending message path(s) from earlier versions."
            )
        if follows:
            details.append("Follows:\n" + "\n".join(
                f"  @{x.get('acct')} ({x.get('engagement_total', '?')} reactions; "
                f"delay {x.get('delay_before_seconds', 0)} sec)"
                for x in follows[:10]
            ))
        if messages:
            details.append("Messages:\n" + "\n".join(
                f"  @{x.get('acct')}: {x.get('message')}" for x in messages[:10]
            ))
        excluded_rows = result.get("excluded") or []
        if excluded_rows:
            details.append("Excluded from this cycle:\n" + "\n".join(
                f"  @{x.get('acct') or x.get('account_id')}" for x in excluded_rows[:10]
            ))
        if not follows and not messages and not excluded_rows:
            details.append("No new eligible engagers matched the current rules and limits.")
        messagebox.showinfo("Engager follow-up result", "\n\n".join(details))

    def _followup_failed(self, msg):
        self.btn_followup_run.configure(state="normal")
        self.follow_status_var.set("Follow-up cycle failed.")
        messagebox.showerror("Engager follow-up failed", msg)

    def _build_settings_tab(self):
        f = self.tab_settings
        wrap = ttk.Frame(f)
        wrap.pack(fill="both", expand=True, padx=12, pady=12)

        # left: list of accounts
        left = ttk.LabelFrame(wrap, text="Accounts")
        left.pack(side="left", fill="y", padx=(0, 10))
        self.acct_listbox = tk.Listbox(left, width=22, height=10, exportselection=False)
        self.acct_listbox.pack(fill="y", expand=True, padx=6, pady=6)
        self.acct_listbox.bind("<<ListboxSelect>>", self.on_acct_select)
        ttk.Button(left, text="New account", command=self.on_new_account).pack(fill="x", padx=6, pady=(0, 6))

        # right: edit fields for the selected/new account
        right = ttk.Frame(wrap)
        right.pack(side="left", fill="both", expand=True)

        ttk.Label(right, text="Account name:").grid(row=0, column=0, sticky="w", pady=4)
        self.set_name_var = tk.StringVar()
        ttk.Entry(right, textvariable=self.set_name_var, width=40).grid(row=0, column=1, sticky="w", pady=4)

        ttk.Label(right, text="Base URL:").grid(row=1, column=0, sticky="w", pady=4)
        self.base_var = tk.StringVar(value="https://truthsocial.com")
        ttk.Entry(right, textvariable=self.base_var, width=40).grid(row=1, column=1, sticky="w", pady=4)

        ttk.Label(right, text="Access token:").grid(row=2, column=0, sticky="nw", pady=4)
        self.token_txt = tk.Text(right, height=5, width=54, wrap="char")
        self.token_txt.grid(row=2, column=1, sticky="we", pady=4)

        btnrow = ttk.Frame(right)
        btnrow.grid(row=3, column=1, sticky="w", pady=6)
        ttk.Button(btnrow, text="Save account", command=self.on_save_account).pack(side="left")
        ttk.Button(btnrow, text="Test token", command=self.on_test_token).pack(side="left", padx=6)
        ttk.Button(btnrow, text="Delete account", command=self.on_delete_account).pack(side="left")

        help_txt = (
            "Add one account per Truth Social profile (e.g. 'Business', 'Personal').\n"
            "Each item on the Schedule tab has a 'Post as' picker to choose which one.\n\n"
            "How to get a token:\n"
            "1. Log in to that account at truthsocial.com in your browser.\n"
            "2. Press F12 -> Network tab.\n"
            "3. Refresh the feed, click any request to  api/... \n"
            "4. In Headers, copy the value after  'authorization: Bearer '  and paste it here.\n\n"
            "Keep tokens private - each is full access to that account.\n"
            "Cross-share your OWN content only; don't set an account up to auto-boost\n"
            "everything another posts (that reads as sockpuppet behaviour)."
        )
        ttk.Label(right, text=help_txt, justify="left", foreground="#555").grid(
            row=4, column=0, columnspan=2, sticky="w", pady=(12, 0))

        self._refresh_account_listbox()

    def _build_ai_tab(self):
        f = self.tab_ai
        ai = self.cfg.get("ai") or {}

        settings = ttk.LabelFrame(f, text="AI and feed settings")
        settings.pack(fill="x", padx=8, pady=(8, 4))

        ttk.Label(settings, text="OpenAI API key:").grid(row=0, column=0, sticky="w", padx=6, pady=4)
        self.ai_key_var = tk.StringVar(value=ai.get("api_key", ""))
        ttk.Entry(settings, textvariable=self.ai_key_var, width=68, show="*").grid(
            row=0, column=1, columnspan=3, sticky="we", padx=6, pady=4
        )

        ttk.Label(settings, text="Model:").grid(row=1, column=0, sticky="w", padx=6, pady=4)
        self.ai_model_var = tk.StringVar(value=ai.get("model", "gpt-5.6-luna"))
        ttk.Entry(settings, textvariable=self.ai_model_var, width=26).grid(
            row=1, column=1, sticky="w", padx=6, pady=4
        )

        ttk.Label(settings, text="Feed API path:").grid(row=1, column=2, sticky="e", padx=6, pady=4)
        self.ai_feed_path_var = tk.StringVar(
            value=ai.get("feed_path", "/api/v1/timelines/home")
        )
        ttk.Entry(settings, textvariable=self.ai_feed_path_var, width=42).grid(
            row=1, column=3, sticky="we", padx=6, pady=4
        )

        ttk.Label(settings, text="Responses API URL:").grid(row=2, column=0, sticky="w", padx=6, pady=4)
        self.ai_api_url_var = tk.StringVar(
            value=ai.get("api_url", "https://api.openai.com/v1/responses")
        )
        ttk.Entry(settings, textvariable=self.ai_api_url_var, width=68).grid(
            row=2, column=1, columnspan=3, sticky="we", padx=6, pady=4
        )

        ttk.Label(settings, text="Blocked keywords:").grid(row=3, column=0, sticky="w", padx=6, pady=4)
        blocked = ai.get("blocked_keywords") or []
        self.ai_blocked_var = tk.StringVar(value=", ".join(str(x) for x in blocked))
        ttk.Entry(settings, textvariable=self.ai_blocked_var, width=68).grid(
            row=3, column=1, columnspan=3, sticky="we", padx=6, pady=4
        )

        ttk.Label(settings, text="AI instructions:").grid(row=4, column=0, sticky="nw", padx=6, pady=4)
        self.ai_instructions_txt = tk.Text(settings, height=7, width=82, wrap="word")
        self.ai_instructions_txt.grid(row=4, column=1, columnspan=3, sticky="we", padx=6, pady=4)
        self.ai_instructions_txt.insert(
            "1.0",
            ai.get("instructions") or ts_core.ai_commenter.DEFAULT_AI_INSTRUCTIONS,
        )

        ai_buttons = ttk.Frame(settings)
        ai_buttons.grid(row=5, column=1, columnspan=3, sticky="w", padx=6, pady=6)
        ttk.Button(ai_buttons, text="Save AI settings", command=self.on_save_ai).pack(side="left")
        ttk.Button(ai_buttons, text="Test selected AI provider", command=self.on_test_ai).pack(
            side="left", padx=8
        )
        ttk.Button(
            ai_buttons,
            text="Use natural-comment instructions",
            command=self.on_use_natural_ai_instructions,
        ).pack(side="left")
        ttk.Label(
            settings,
            text="The API key is saved locally in config.json. Start with Dry run enabled.",
            foreground="#555",
        ).grid(row=6, column=0, columnspan=4, sticky="w", padx=6, pady=(0, 6))
        provider_frame = ttk.LabelFrame(f, text="Local AI provider")
        provider_frame.pack(fill="x", padx=8, pady=4)
        self.ai_provider_var = tk.StringVar(value=ai.get("provider", "ollama"))
        self.ai_gateway_url_var = tk.StringVar(value=ai.get("gateway_url", "http://127.0.0.1:8091"))
        self.ai_gateway_token_var = tk.StringVar(value=ai.get("gateway_token", ""))
        self.ai_local_model_var = tk.StringVar(value=ai.get("local_model", "qwen3.5:9b"))
        ttk.Label(provider_frame, text="Provider").grid(row=0,column=0)
        ttk.Combobox(provider_frame, textvariable=self.ai_provider_var, values=("ollama","openai"), state="readonly").grid(row=0,column=1)
        for row, label, variable in [(1,"Gateway URL",self.ai_gateway_url_var),(2,"Gateway token",self.ai_gateway_token_var),(3,"Local model",self.ai_local_model_var)]:
            ttk.Label(provider_frame,text=label).grid(row=row,column=0,padx=6,pady=4)
            ttk.Entry(provider_frame,textvariable=variable,width=65,show="*" if row==2 else "").grid(row=row,column=1,padx=6,pady=4)
        import review_queue
        ttk.Button(provider_frame,text="Review local social drafts",command=lambda: review_queue.show_window(f)).grid(row=4,column=0,pady=8)
        ttk.Button(provider_frame,text="Draft reply from pasted content",command=lambda: review_queue.manual_comment_window(f,self.cfg)).grid(row=4,column=1,pady=8)
        settings.columnconfigure(3, weight=1)

        task = ttk.LabelFrame(f, text="Schedule AI comments on verified-account posts only")
        task.pack(fill="x", padx=8, pady=4)

        ttk.Label(task, text="Comment as:").grid(row=0, column=0, sticky="w", padx=6, pady=4)
        self.ai_acct_var = tk.StringVar()
        self.ai_cbo_account = ttk.Combobox(
            task, textvariable=self.ai_acct_var, width=18, state="readonly"
        )
        self.ai_cbo_account.grid(row=0, column=1, sticky="w", padx=6, pady=4)

        ttk.Label(task, text="Start:").grid(row=0, column=2, sticky="e", padx=6, pady=4)
        self.ai_start_var = tk.StringVar(
            value=(datetime.now() + timedelta(minutes=10)).strftime(TIME_FMT)
        )
        ttk.Entry(task, textvariable=self.ai_start_var, width=20).grid(
            row=0, column=3, sticky="w", padx=6, pady=4
        )

        ttk.Label(task, text="End:").grid(row=0, column=4, sticky="e", padx=6, pady=4)
        self.ai_end_var = tk.StringVar(
            value=(datetime.now() + timedelta(hours=6)).strftime(TIME_FMT)
        )
        ttk.Entry(task, textvariable=self.ai_end_var, width=20).grid(
            row=0, column=5, sticky="w", padx=6, pady=4
        )

        ttk.Label(task, text="Break between batches:").grid(row=1, column=0, sticky="w", padx=6, pady=4)
        self.ai_interval_var = tk.StringVar(value="30")
        ttk.Combobox(task, textvariable=self.ai_interval_var, width=7,
                     values=("10", "15", "20", "30", "45", "60", "120")).grid(
            row=1, column=1, sticky="w", padx=6, pady=4
        )
        ttk.Label(task, text="minutes").grid(row=1, column=1, sticky="e", padx=(0, 2), pady=4)

        ttk.Label(task, text="Random delay:").grid(row=1, column=2, sticky="e", padx=6, pady=4)
        self.ai_jitter_var = tk.StringVar(value="60")
        ttk.Entry(task, textvariable=self.ai_jitter_var, width=7).grid(
            row=1, column=3, sticky="w", padx=6, pady=4
        )
        ttk.Label(task, text="seconds").grid(row=1, column=3, sticky="e", padx=(0, 30), pady=4)

        ttk.Label(task, text="Comments per batch:").grid(row=1, column=4, sticky="e", padx=6, pady=4)
        self.ai_comments_per_batch_var = tk.StringVar(value="5")
        ttk.Combobox(task, textvariable=self.ai_comments_per_batch_var, width=7,
                     values=("1", "3", "5", "10", "20")).grid(
            row=1, column=5, sticky="w", padx=6, pady=4
        )

        ttk.Label(task, text="Posts newer than:").grid(row=2, column=0, sticky="w", padx=6, pady=4)
        self.ai_post_age_var = tk.StringVar(value="24")
        ttk.Combobox(task, textvariable=self.ai_post_age_var, width=7,
                     values=("1", "3", "6", "12", "24", "48", "72")).grid(
            row=2, column=1, sticky="w", padx=6, pady=4
        )
        ttk.Label(task, text="hours").grid(row=2, column=1, sticky="e", padx=(0, 12), pady=4)

        ttk.Label(task, text="Reply max length:").grid(row=2, column=2, sticky="e", padx=6, pady=4)
        self.ai_max_length_var = tk.StringVar(value="220")
        ttk.Combobox(task, textvariable=self.ai_max_length_var, width=7,
                     values=("120", "180", "220", "280", "400")).grid(
            row=2, column=3, sticky="w", padx=6, pady=4
        )

        ttk.Label(task, text="Random scan posts:").grid(row=2, column=4, sticky="e", padx=6, pady=4)
        scan_row = ttk.Frame(task)
        scan_row.grid(row=2, column=5, sticky="w", padx=6, pady=4)
        self.ai_scan_min_var = tk.StringVar(value="40")
        self.ai_scan_max_var = tk.StringVar(value="120")
        ttk.Combobox(
            scan_row, textvariable=self.ai_scan_min_var, width=6,
            values=("5", "10", "20", "40", "60", "80", "120"),
        ).pack(side="left")
        ttk.Label(scan_row, text="to").pack(side="left", padx=4)
        ttk.Combobox(
            scan_row, textvariable=self.ai_scan_max_var, width=6,
            values=("20", "40", "80", "120", "160", "200", "300"),
        ).pack(side="left")

        ttk.Label(task, text="Tone:").grid(row=3, column=0, sticky="w", padx=6, pady=4)
        self.ai_tone_var = tk.StringVar(value="plainspoken 50-year-old America First conservative; supportive of Trump; direct, natural, and not insulting")
        ttk.Entry(task, textvariable=self.ai_tone_var, width=55).grid(
            row=3, column=1, columnspan=3, sticky="we", padx=6, pady=4
        )

        self.ai_dry_run_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            task,
            text="Dry run: generate and record comments, but do not publish them",
            variable=self.ai_dry_run_var,
        ).grid(row=3, column=4, columnspan=2, sticky="w", padx=6, pady=4)

        task_buttons = ttk.Frame(task)
        task_buttons.grid(row=4, column=0, columnspan=6, sticky="w", padx=6, pady=8)
        self.btn_add_ai = ttk.Button(
            task_buttons, text="Add AI task", command=self.on_add_ai_task
        )
        self.btn_add_ai.pack(side="left")
        self.btn_cancel_ai = ttk.Button(
            task_buttons, text="Cancel AI edit", command=self.cancel_ai_edit
        )
        self.btn_cancel_ai.pack(side="left", padx=8)
        self.btn_cancel_ai.pack_forget()

        ttk.Label(
            task,
            text=(
                "Every attempt chooses a random scan size between the minimum and maximum above, then keeps "
                "only posts whose author account has verified=true. Each batch tries to publish the number of "
                "comments you select. History is stored in ai_comment_history.json."
            ),
            foreground="#555",
            wraplength=900,
            justify="left",
        ).grid(row=5, column=0, columnspan=6, sticky="w", padx=6, pady=(0, 6))
        task.columnconfigure(3, weight=1)

    # ---------------- v6.1 AI Daily Posts ---------------- #
    def _build_ai_daily_posts_tab(self):
        f = self.tab_ai_daily
        settings = ts_core.ai_daily_posts_settings(self.cfg)

        ttk.Label(
            f,
            text="AI Daily Posts — automatically write fresh posts from today's TheTrueDefender.news stories",
            font=("", 12, "bold"),
        ).pack(anchor="w", padx=14, pady=(14, 4))
        ttk.Label(
            f,
            text=("This is different from RSS AutoPost. At each scheduled slot the scheduler reads today's RSS stories, "
                  "chooses an eligible article, asks OpenAI for a new post, and publishes one post. It remembers stories "
                  "and wording so the same material is not accidentally repeated."),
            wraplength=1040, justify="left",
        ).pack(anchor="w", padx=14, pady=(0, 8))

        box = ttk.LabelFrame(f, text="Daily schedule")
        box.pack(fill="x", padx=14, pady=6)

        self.ai_daily_enabled_var = tk.BooleanVar(value=bool(settings.get("enabled", False)))
        self.ai_daily_dry_var = tk.BooleanVar(value=bool(settings.get("dry_run", True)))
        ttk.Checkbutton(box, text="Enable AI Daily Posts", variable=self.ai_daily_enabled_var).grid(
            row=0, column=0, columnspan=2, sticky="w", padx=8, pady=6)
        ttk.Checkbutton(box, text="Dry run (generate preview, do not publish)", variable=self.ai_daily_dry_var).grid(
            row=0, column=2, columnspan=3, sticky="w", padx=8, pady=6)

        ttk.Label(box, text="Post as:").grid(row=1, column=0, sticky="e", padx=6, pady=5)
        self.ai_daily_acct_var = tk.StringVar(value=str(settings.get("account") or ""))
        self.ai_daily_cbo_account = ttk.Combobox(
            box, textvariable=self.ai_daily_acct_var, width=20, state="readonly"
        )
        self.ai_daily_cbo_account.grid(row=1, column=1, sticky="w", padx=6, pady=5)

        ttk.Label(box, text="Every (minutes):").grid(row=1, column=2, sticky="e", padx=6, pady=5)
        self.ai_daily_interval_var = tk.StringVar(value=str(settings.get("interval_minutes", 60)))
        ttk.Combobox(
            box, textvariable=self.ai_daily_interval_var, width=8,
            values=("15", "20", "30", "45", "60", "90", "120", "180"),
        ).grid(row=1, column=3, sticky="w", padx=6, pady=5)

        ttk.Label(box, text="Daily start:").grid(row=2, column=0, sticky="e", padx=6, pady=5)
        self.ai_daily_start_var = tk.StringVar(value=str(settings.get("daily_start") or "08:00"))
        ttk.Entry(box, textvariable=self.ai_daily_start_var, width=10).grid(row=2, column=1, sticky="w", padx=6, pady=5)

        ttk.Label(box, text="Daily finish:").grid(row=2, column=2, sticky="e", padx=6, pady=5)
        self.ai_daily_end_var = tk.StringVar(value=str(settings.get("daily_end") or "22:00"))
        ttk.Entry(box, textvariable=self.ai_daily_end_var, width=10).grid(row=2, column=3, sticky="w", padx=6, pady=5)
        ttk.Label(box, text="HH:MM, local PC time", foreground="#555").grid(
            row=2, column=4, sticky="w", padx=6, pady=5)

        ttk.Label(box, text="Active from:").grid(row=3, column=0, sticky="e", padx=6, pady=5)
        self.ai_daily_from_var = tk.StringVar(value=str(settings.get("active_from") or ""))
        ttk.Entry(box, textvariable=self.ai_daily_from_var, width=12).grid(row=3, column=1, sticky="w", padx=6, pady=5)

        ttk.Label(box, text="Active until:").grid(row=3, column=2, sticky="e", padx=6, pady=5)
        self.ai_daily_until_var = tk.StringVar(value=str(settings.get("active_until") or ""))
        ttk.Entry(box, textvariable=self.ai_daily_until_var, width=12).grid(row=3, column=3, sticky="w", padx=6, pady=5)
        ttk.Label(box, text="YYYY-MM-DD or blank = every day", foreground="#555").grid(
            row=3, column=4, sticky="w", padx=6, pady=5)

        ttk.Label(box, text="RSS feed:").grid(row=4, column=0, sticky="e", padx=6, pady=5)
        self.ai_daily_feed_var = tk.StringVar(value=str(settings.get("feed_url") or "https://thetruedefender.news/rss"))
        ttk.Entry(box, textvariable=self.ai_daily_feed_var, width=62).grid(
            row=4, column=1, columnspan=4, sticky="we", padx=6, pady=5)

        ttk.Label(box, text="Post body max chars:").grid(row=5, column=0, sticky="e", padx=6, pady=5)
        self.ai_daily_max_chars_var = tk.StringVar(value=str(settings.get("max_chars", 420)))
        ttk.Combobox(
            box, textvariable=self.ai_daily_max_chars_var, width=8,
            values=("180", "220", "280", "350", "420", "500"),
        ).grid(row=5, column=1, sticky="w", padx=6, pady=5)

        self.ai_daily_link_var = tk.BooleanVar(value=bool(settings.get("include_link", True)))
        ttk.Checkbutton(box, text="Append exact article link", variable=self.ai_daily_link_var).grid(
            row=5, column=2, columnspan=2, sticky="w", padx=6, pady=5)

        reuse_row = ttk.Frame(box)
        reuse_row.grid(row=6, column=0, columnspan=5, sticky="w", padx=6, pady=5)
        self.ai_daily_reuse_var = tk.BooleanVar(value=bool(settings.get("reuse_articles_if_needed", False)))
        ttk.Checkbutton(
            reuse_row,
            text="If all today's stories were already used, allow another fresh AI angle on a story",
            variable=self.ai_daily_reuse_var,
        ).pack(side="left")
        ttk.Label(reuse_row, text="Max uses/story/day:").pack(side="left", padx=(12, 4))
        self.ai_daily_max_uses_var = tk.StringVar(value=str(settings.get("max_uses_per_article_per_day", 2)))
        ttk.Combobox(reuse_row, textvariable=self.ai_daily_max_uses_var, width=5, values=("1", "2", "3")).pack(side="left")

        box.columnconfigure(4, weight=1)

        prompt_box = ttk.LabelFrame(f, text="AI writing rules")
        prompt_box.pack(fill="both", expand=True, padx=14, pady=6)
        ttk.Label(prompt_box, text="Additional style instructions (optional):").pack(anchor="w", padx=8, pady=(7, 2))
        self.ai_daily_style_txt = tk.Text(prompt_box, height=3, wrap="word")
        self.ai_daily_style_txt.pack(fill="x", padx=8, pady=(0, 6))
        self.ai_daily_style_txt.insert("1.0", str(settings.get("style_instructions") or ""))

        ttk.Label(prompt_box, text="Base generation instructions:").pack(anchor="w", padx=8, pady=(4, 2))
        self.ai_daily_instructions_txt = tk.Text(prompt_box, height=9, wrap="word")
        self.ai_daily_instructions_txt.pack(fill="both", expand=True, padx=8, pady=(0, 6))
        self.ai_daily_instructions_txt.insert(
            "1.0", str(settings.get("instructions") or ai_daily_posts.DEFAULT_INSTRUCTIONS)
        )

        buttons = ttk.Frame(f)
        buttons.pack(fill="x", padx=14, pady=(2, 4))
        ttk.Button(buttons, text="Save AI Daily settings", command=self.on_ai_daily_save).pack(side="left")
        ttk.Button(buttons, text="Generate / post one now", command=self.on_ai_daily_run_now).pack(side="left", padx=7)
        ttk.Button(buttons, text="View AI Daily history", command=self.on_ai_daily_view_history).pack(side="left")
        ttk.Button(
            buttons, text="Restore safe base instructions", command=self.on_ai_daily_restore_instructions
        ).pack(side="left", padx=7)

        self.ai_daily_status_var = tk.StringVar(
            value=(f"Last run: {settings.get('last_run') or 'not yet'} | "
                   f"Last slot: {settings.get('last_slot_key') or 'none'} | "
                   f"Result: {settings.get('last_result') or 'none'}")
        )
        ttk.Label(f, textvariable=self.ai_daily_status_var, foreground="#555", wraplength=1040).pack(
            anchor="w", padx=16, pady=(2, 8))
        ttk.Label(
            f,
            text=("Example: start 08:00, finish 22:00, every 60 minutes. If the PC is offline for several slots, "
                  "the scheduler never backfills them in a burst; it can run only the latest due slot. "
                  "Only RSS articles published today in the PC's local timezone are eligible."),
            foreground="#555", wraplength=1040, justify="left",
        ).pack(anchor="w", padx=16, pady=(0, 10))

    def _ai_daily_settings_from_ui(self):
        existing = ts_core.ai_daily_posts_settings(self.cfg)
        try:
            interval = max(5, int(str(self.ai_daily_interval_var.get()).strip()))
        except (TypeError, ValueError):
            interval = 60
        try:
            max_chars = max(100, min(1000, int(str(self.ai_daily_max_chars_var.get()).strip())))
        except (TypeError, ValueError):
            max_chars = 420
        try:
            max_uses = max(1, min(10, int(str(self.ai_daily_max_uses_var.get()).strip())))
        except (TypeError, ValueError):
            max_uses = 2
        existing.update({
            "enabled": bool(self.ai_daily_enabled_var.get()),
            "dry_run": bool(self.ai_daily_dry_var.get()),
            "account": self.ai_daily_acct_var.get().strip(),
            "feed_url": self.ai_daily_feed_var.get().strip() or "https://thetruedefender.news/rss",
            "daily_start": self.ai_daily_start_var.get().strip() or "08:00",
            "daily_end": self.ai_daily_end_var.get().strip() or "22:00",
            "interval_minutes": interval,
            "active_from": self.ai_daily_from_var.get().strip(),
            "active_until": self.ai_daily_until_var.get().strip(),
            "max_chars": max_chars,
            "include_link": bool(self.ai_daily_link_var.get()),
            "reuse_articles_if_needed": bool(self.ai_daily_reuse_var.get()),
            "max_uses_per_article_per_day": max_uses,
            "instructions": self.ai_daily_instructions_txt.get("1.0", "end").strip() or ai_daily_posts.DEFAULT_INSTRUCTIONS,
            "style_instructions": self.ai_daily_style_txt.get("1.0", "end").strip(),
        })
        return existing

    def on_ai_daily_save(self, show_message=True):
        settings = self._ai_daily_settings_from_ui()
        ok, error = ai_daily_posts.validate_schedule(settings)
        if not ok:
            if show_message:
                messagebox.showerror("AI Daily Posts", error)
            return False
        if settings.get("enabled") and not settings.get("account"):
            if show_message:
                messagebox.showerror("AI Daily Posts", "Choose which configured Truth account should publish the AI posts.")
            return False
        save_config(self.cfg)
        mode = "DRY RUN" if settings.get("dry_run") else "LIVE"
        state = "ENABLED" if settings.get("enabled") else "DISABLED"
        self.ai_daily_status_var.set(
            f"Saved: {state}, {mode}, {settings.get('daily_start')}-{settings.get('daily_end')} every "
            f"{settings.get('interval_minutes')} min | Last slot: {settings.get('last_slot_key') or 'none'}"
        )
        if show_message:
            messagebox.showinfo(
                "AI Daily Posts saved",
                "Saved. The scheduler will create at most one AI news post per due slot. Start with Dry run enabled and use 'Generate / post one now' to preview it."
            )
        return True

    def on_ai_daily_restore_instructions(self):
        self.ai_daily_instructions_txt.delete("1.0", "end")
        self.ai_daily_instructions_txt.insert("1.0", ai_daily_posts.DEFAULT_INSTRUCTIONS)

    def _ai_daily_show_result(self, result, automatic=False):
        action = str((result or {}).get("action") or "")
        if not result:
            return
        if action == "posted":
            msg = f"POSTED | {result.get('article')} | Truth ID {result.get('status_id') or '-'}"
        elif action == "dry_run":
            msg = f"DRY RUN | {result.get('article')} | {result.get('text') or ''}"
        elif action == "skipped":
            msg = f"SKIPPED | {result.get('reason') or 'No eligible story'}"
        elif action == "error":
            msg = f"ERROR | {result.get('error') or 'Unknown error'}"
        else:
            msg = action or "No action"
        self.ai_daily_status_var.set(msg)
        if not automatic:
            if action == "dry_run":
                messagebox.showinfo("AI Daily preview", str(result.get("text") or msg))
            elif action == "posted":
                messagebox.showinfo("AI Daily Posts", msg)
            elif action in {"error", "skipped"}:
                messagebox.showwarning("AI Daily Posts", msg)

    def on_ai_daily_run_now(self):
        if not self.on_ai_daily_save(show_message=False):
            return
        if not self._ai_daily_lock.acquire(blocking=False):
            messagebox.showinfo("AI Daily Posts", "An AI Daily Posts run is already in progress.")
            return
        self.ai_daily_status_var.set("Reading today's RSS news and generating one post...")

        def worker():
            try:
                result = ts_core.run_ai_daily_posts_if_due(self.cfg, force=True)
                self.after(0, lambda r=result: self._ai_daily_show_result(r, automatic=False))
            except Exception as e:  # noqa: BLE001
                self.after(0, lambda: messagebox.showerror("AI Daily Posts", str(e)))
            finally:
                self._ai_daily_lock.release()

        threading.Thread(target=worker, daemon=True).start()

    def on_ai_daily_view_history(self):
        account = self.ai_daily_acct_var.get().strip() or None
        try:
            records = ts_core.ai_daily_posts_history(account)
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("AI Daily history", str(e))
            return
        if not records:
            messagebox.showinfo("AI Daily history", "No AI Daily Posts history yet for this account.")
            return

        win = tk.Toplevel(self)
        win.title(f"AI Daily Posts history — {account or 'all accounts'}")
        win.geometry("1000x520")
        txt = tk.Text(win, wrap="word", font=("Consolas", 9))
        scroll = ttk.Scrollbar(win, orient="vertical", command=txt.yview)
        txt.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        txt.pack(side="left", fill="both", expand=True)
        for rec in reversed(records[-500:]):
            txt.insert("end", f"{rec.get('created_at', '')} | {str(rec.get('action') or '').upper()} | slot={rec.get('slot', '')}\n")
            if rec.get("title"):
                txt.insert("end", f"ARTICLE: {rec.get('title')}\n")
            if rec.get("article_url"):
                txt.insert("end", f"URL: {rec.get('article_url')}\n")
            if rec.get("text"):
                txt.insert("end", f"POST: {rec.get('text')}\n")
            if rec.get("truth_status_id"):
                txt.insert("end", f"TRUTH ID: {rec.get('truth_status_id')}\n")
            if rec.get("error"):
                txt.insert("end", f"NOTE: {rec.get('error')}\n")
            txt.insert("end", "-" * 100 + "\n")
        txt.configure(state="disabled")

    # ---------------- v6.0 network coordinator ---------------- #
    def _build_network_tab(self):
        f = self.tab_network
        net = coordinator_client.settings_with_defaults(self.cfg)

        ttk.Label(
            f,
            text="Network Coordinator — shared memory and central control for all scheduler PCs",
            font=("", 12, "bold"),
        ).pack(anchor="w", padx=14, pady=(14, 4))
        ttk.Label(
            f,
            text=("When enabled, this PC reports its settings and activity to your private coordinator server. "
                  "The server remembers what every account already posted, reserves stories so accounts do not "
                  "repeat each other, and can remotely disable or tune each account."),
            wraplength=1040, justify="left",
        ).pack(anchor="w", padx=14, pady=(0, 10))

        box = ttk.LabelFrame(f, text="This PC")
        box.pack(fill="x", padx=14, pady=6)
        self.net_enabled_var = tk.BooleanVar(value=bool(net.get("enabled", False)))
        ttk.Checkbutton(box, text="Enable Network Coordinator", variable=self.net_enabled_var).grid(
            row=0, column=0, columnspan=2, sticky="w", padx=8, pady=7)

        ttk.Label(box, text="Server URL:").grid(row=1, column=0, sticky="e", padx=6, pady=5)
        self.net_url_var = tk.StringVar(value=str(net.get("server_url") or "http://127.0.0.1:8787"))
        ttk.Entry(box, textvariable=self.net_url_var, width=55).grid(row=1, column=1, sticky="we", padx=6, pady=5)

        ttk.Label(box, text="Client API key:").grid(row=2, column=0, sticky="e", padx=6, pady=5)
        self.net_key_var = tk.StringVar(value=str(net.get("api_key") or ""))
        ttk.Entry(box, textvariable=self.net_key_var, width=55, show="•").grid(row=2, column=1, sticky="we", padx=6, pady=5)

        ttk.Label(box, text="Account role:").grid(row=3, column=0, sticky="e", padx=6, pady=5)
        self.net_role_var = tk.StringVar(value=str(net.get("role") or "traffic"))
        ttk.Combobox(box, textvariable=self.net_role_var, state="readonly", values=["traffic", "publisher"], width=16).grid(
            row=3, column=1, sticky="w", padx=6, pady=5)

        ttk.Label(box, text="Coordinator account:").grid(row=4, column=0, sticky="e", padx=6, pady=5)
        default_identity = str(net.get("account_name") or coordinator_client.resolve_account_name(self.cfg) or "")
        self.net_account_var = tk.StringVar(value=default_identity)
        account_names = [str(a.get("name")) for a in (self.cfg.get("accounts") or []) if isinstance(a, dict) and a.get("name")]
        ttk.Combobox(box, textvariable=self.net_account_var, values=account_names, width=28).grid(
            row=4, column=1, sticky="w", padx=6, pady=5)

        self.net_pull_var = tk.BooleanVar(value=bool(net.get("pull_server_overrides", True)))
        self.net_fail_closed_var = tk.BooleanVar(value=bool(net.get("fail_closed", True)))
        ttk.Checkbutton(box, text="Apply administrator overrides from server", variable=self.net_pull_var).grid(
            row=6, column=0, columnspan=2, sticky="w", padx=8, pady=4)
        ttk.Checkbutton(box, text="Fail closed: do not fire network Auto Retruths if server cannot authorize", variable=self.net_fail_closed_var).grid(
            row=5, column=0, columnspan=2, sticky="w", padx=8, pady=4)

        btn = ttk.Frame(box)
        btn.grid(row=7, column=0, columnspan=2, sticky="w", padx=8, pady=8)
        ttk.Button(btn, text="Save network settings", command=self.on_network_save).pack(side="left")
        ttk.Button(btn, text="Test / register this PC", command=self.on_network_test).pack(side="left", padx=7)
        ttk.Button(btn, text="Open server dashboard", command=self.on_network_open_dashboard).pack(side="left")

        self.net_status_var = tk.StringVar(
            value=(f"Last server contact: {net.get('last_server_seen') or 'never'}"
                   + (f" | Error: {net.get('last_server_error')}" if net.get('last_server_error') else ""))
        )
        ttk.Label(box, textvariable=self.net_status_var, foreground="#555", wraplength=1000).grid(
            row=8, column=0, columnspan=2, sticky="w", padx=8, pady=(2, 8))
        box.columnconfigure(1, weight=1)

        explain = ttk.LabelFrame(f, text="Central server remembers")
        explain.pack(fill="both", expand=True, padx=14, pady=8)
        ttk.Label(
            explain,
            text=("• Every account/device and its current Auto Retruth settings\n"
                  "• Every discovered story, score, category and source URL\n"
                  "• Which account has been assigned each story and when it should post\n"
                  "• Every successful post, retruth, un-retruth and AI comment made by the scheduler\n"
                  "• Cross-account story limits, account cooldowns, network spacing and topic-diversity history\n"
                  "• Administrator overrides and account enable/disable state\n\n"
                  "Use the server dashboard to control all five PCs from one place. The private signing key for "
                  "licenses stays in your separate Admin License Issuer and is never copied to clients or the coordinator."),
            justify="left", wraplength=1040,
        ).pack(anchor="nw", padx=10, pady=10)

    def on_network_save(self, show_message=True):
        net = coordinator_client.settings_with_defaults(self.cfg)
        net.update({
            "enabled": bool(self.net_enabled_var.get()),
            "server_url": self.net_url_var.get().strip().rstrip("/"),
            "api_key": self.net_key_var.get().strip(),
            "role": self.net_role_var.get().strip() or "traffic",
            "account_name": self.net_account_var.get().strip(),
            "pull_server_overrides": bool(self.net_pull_var.get()),
            "fail_closed": bool(self.net_fail_closed_var.get()),
        })
        if net["enabled"] and (not net["server_url"] or not net["api_key"]):
            if show_message:
                messagebox.showerror("Network settings", "Server URL and Client API key are required when Network Coordinator is enabled.")
            return False
        if net["enabled"] and not net.get("account_name"):
            if show_message:
                messagebox.showerror("Network settings", "Choose the Coordinator account for this PC.")
            return False
        save_config(self.cfg)
        self.net_status_var.set(f"Saved. Last server contact: {net.get('last_server_seen') or 'never'}")
        if show_message:
            messagebox.showinfo("Network settings", "Network Coordinator settings saved.")
        return True

    def on_network_test(self):
        if not self.on_network_save(show_message=False):
            return
        account = coordinator_client.resolve_account_name(self.cfg)
        if not account:
            messagebox.showerror("Network test", "Choose the Coordinator account for this PC.")
            return
        result = ts_core.network_heartbeat(self.cfg, self.queue, force=True)
        if result.get("ok"):
            self._reload_auto_retruth_fields_from_cfg()
        save_config(self.cfg)
        net = coordinator_client.settings_with_defaults(self.cfg)
        if result.get("ok"):
            overrides = result.get("overrides") or {}
            self.net_status_var.set(
                f"CONNECTED | Account {account} | Server enabled={result.get('account_enabled', True)} | Overrides: {len(overrides)} | {net.get('last_server_seen')}"
            )
            messagebox.showinfo("Network test", "Connected successfully. This PC/account is now registered in the central dashboard.")
        else:
            self.net_status_var.set(f"FAILED: {result.get('error') or 'Unknown coordinator error'}")
            messagebox.showerror("Network test", str(result.get("error") or "Coordinator connection failed."))

    def on_network_open_dashboard(self):
        import webbrowser
        url = self.net_url_var.get().strip().rstrip("/") or "http://127.0.0.1:8787"
        webbrowser.open(url + "/")

    # ---------------- automatic source retruth ---------------- #
    def _build_auto_retruth_tab(self):
        f = self.tab_auto_retruth
        cfg = ts_core.auto_retruth_settings(self.cfg)

        ttk.Label(
            f,
            text="Automatically watch your official Truth account and create the same repeating Retruth + Un-retruth schedule you currently add by hand.",
            font=("", 11, "bold"),
            wraplength=1050,
            justify="left",
        ).pack(anchor="w", padx=12, pady=(12, 4))
        ttk.Label(
            f,
            text=("Use this tab on each secondary computer/account. It reads new public posts from the source account, "
                  "takes the Truth post ID, and adds a recurring retruth task to the normal Schedule queue."),
            foreground="#555", wraplength=1050, justify="left",
        ).pack(anchor="w", padx=12, pady=(0, 10))

        box = ttk.LabelFrame(f, text="Automatic source-post retruth settings")
        box.pack(fill="x", padx=10, pady=6)

        self.auto_rt_enabled_var = tk.BooleanVar(value=bool(cfg.get("enabled", False)))
        self.auto_rt_dry_var = tk.BooleanVar(value=bool(cfg.get("dry_run", True)))
        ttk.Checkbutton(box, text="Enable automatic retruth", variable=self.auto_rt_enabled_var).grid(
            row=0, column=0, sticky="w", padx=6, pady=5)
        ttk.Checkbutton(box, text="Dry run (discover only; do not create tasks)", variable=self.auto_rt_dry_var).grid(
            row=0, column=1, columnspan=3, sticky="w", padx=6, pady=5)

        ttk.Label(box, text="Source official account:").grid(row=1, column=0, sticky="e", padx=6, pady=5)
        self.auto_rt_source_var = tk.StringVar(value=str(cfg.get("source_account") or ""))
        ttk.Entry(box, textvariable=self.auto_rt_source_var, width=28).grid(
            row=1, column=1, sticky="w", padx=4, pady=5)
        ttk.Label(box, text="@username or numeric account ID", foreground="#555").grid(
            row=1, column=2, columnspan=2, sticky="w", padx=4, pady=5)

        ttk.Label(box, text="Retruth as local account:").grid(row=2, column=0, sticky="e", padx=6, pady=5)
        self.auto_rt_target_var = tk.StringVar(value=str(cfg.get("target_account") or ""))
        self.auto_rt_cbo_target = ttk.Combobox(
            box, textvariable=self.auto_rt_target_var, width=24, state="readonly")
        self.auto_rt_cbo_target.grid(row=2, column=1, sticky="w", padx=4, pady=5)

        ttk.Label(box, text="Only source posts containing:").grid(row=3, column=0, sticky="e", padx=6, pady=5)
        self.auto_rt_filter_var = tk.StringVar(value=str(cfg.get("website_filter") or "thetruedefender.news"))
        ttk.Entry(box, textvariable=self.auto_rt_filter_var, width=28).grid(
            row=3, column=1, sticky="w", padx=4, pady=5)
        ttk.Label(box, text="leave blank to use every original source post", foreground="#555").grid(
            row=3, column=2, columnspan=2, sticky="w", padx=4, pady=5)

        ttk.Label(box, text="Website categories to retruth:").grid(row=4, column=0, sticky="e", padx=6, pady=5)
        self.auto_rt_categories_var = tk.StringVar(value=str(cfg.get("category_filter") or ""))
        self.auto_rt_categories_cbo = ttk.Combobox(
            box, textvariable=self.auto_rt_categories_var, width=26,
            values=("", "Politics", "US News", "World", "Politics, US News", "Politics, US News, World"),
        )
        self.auto_rt_categories_cbo.grid(row=4, column=1, sticky="w", padx=4, pady=5)
        ttk.Label(
            box,
            text="blank = all; type one or several separated by commas",
            foreground="#555",
        ).grid(row=4, column=2, columnspan=2, sticky="w", padx=4, pady=5)

        ttk.Label(box, text="Start scheduling from:").grid(row=5, column=0, sticky="e", padx=6, pady=5)
        order_value = "Oldest source post first" if str(cfg.get("source_order") or "newest").lower() == "oldest" else "Newest source post first"
        self.auto_rt_order_var = tk.StringVar(value=order_value)
        self.auto_rt_order_cbo = ttk.Combobox(
            box, textvariable=self.auto_rt_order_var, width=26, state="readonly",
            values=("Newest source post first", "Oldest source post first"),
        )
        self.auto_rt_order_cbo.grid(row=5, column=1, sticky="w", padx=4, pady=5)
        ttk.Label(
            box,
            text="Newest first makes the latest website/Truth post receive the first bulk slot.",
            foreground="#555",
        ).grid(row=5, column=2, columnspan=2, sticky="w", padx=4, pady=5)

        timing = ttk.LabelFrame(box, text="Timing for every newly detected source post")
        timing.grid(row=6, column=0, columnspan=4, sticky="we", padx=6, pady=8)

        ttk.Label(timing, text="Check source every:").grid(row=0, column=0, sticky="e", padx=5, pady=5)
        self.auto_rt_check_var = tk.StringVar(value=str(cfg.get("check_interval_minutes", 5)))
        ttk.Entry(timing, textvariable=self.auto_rt_check_var, width=6).grid(row=0, column=1, sticky="w")
        ttk.Label(timing, text="minutes").grid(row=0, column=2, sticky="w", padx=(3, 14))

        ttk.Label(timing, text="First retruth after:").grid(row=0, column=3, sticky="e", padx=5, pady=5)
        self.auto_rt_first_delay_var = tk.StringVar(value=str(cfg.get("first_retruth_delay_minutes", 10)))
        ttk.Entry(timing, textvariable=self.auto_rt_first_delay_var, width=6).grid(row=0, column=4, sticky="w")
        ttk.Label(timing, text="minutes from source post").grid(row=0, column=5, sticky="w", padx=(3, 14))

        ttk.Label(timing, text="Repeat every:").grid(row=1, column=0, sticky="e", padx=5, pady=5)
        self.auto_rt_repeat_var = tk.StringVar(value=str(cfg.get("repeat_every_minutes", 15)))
        ttk.Entry(timing, textvariable=self.auto_rt_repeat_var, width=6).grid(row=1, column=1, sticky="w")
        ttk.Label(timing, text="minutes").grid(row=1, column=2, sticky="w", padx=(3, 14))

        ttk.Label(timing, text="Remove/un-retruth after:").grid(row=1, column=3, sticky="e", padx=5, pady=5)
        self.auto_rt_remove_var = tk.StringVar(value=str(cfg.get("remove_after_minutes", 10)))
        ttk.Entry(timing, textvariable=self.auto_rt_remove_var, width=6).grid(row=1, column=4, sticky="w")
        ttk.Label(timing, text="minutes").grid(row=1, column=5, sticky="w", padx=(3, 14))

        ttk.Label(timing, text="Random delay up to:").grid(row=2, column=0, sticky="e", padx=5, pady=5)
        self.auto_rt_jitter_var = tk.StringVar(value=str(cfg.get("jitter_seconds", 30)))
        ttk.Entry(timing, textvariable=self.auto_rt_jitter_var, width=6).grid(row=2, column=1, sticky="w")
        ttk.Label(timing, text="seconds").grid(row=2, column=2, sticky="w", padx=(3, 14))

        ttk.Label(timing, text="Fresh source-post window:").grid(row=2, column=3, sticky="e", padx=5, pady=5)
        self.auto_rt_cycle_var = tk.StringVar(value=str(cfg.get("cycle_hours", 10)))
        ttk.Entry(timing, textvariable=self.auto_rt_cycle_var, width=6).grid(row=2, column=4, sticky="w")
        ttk.Label(timing, text="hours (new posts older than this are not admitted)").grid(row=2, column=5, sticky="w", padx=(3, 14))

        ttk.Label(timing, text="GLOBAL minimum between Auto Retruths:").grid(row=3, column=0, sticky="e", padx=5, pady=5)
        self.auto_rt_bulk_spacing_var = tk.StringVar(value=str(cfg.get("bulk_start_spacing_minutes", 20)))
        ttk.Entry(timing, textvariable=self.auto_rt_bulk_spacing_var, width=6).grid(row=3, column=1, sticky="w")
        ttk.Label(timing, text="minutes (applies to first runs AND all repeats)").grid(
            row=3, column=2, columnspan=4, sticky="w", padx=(3, 14))

        ttk.Label(timing, text="Maximum active ranked stories:").grid(row=4, column=0, sticky="e", padx=5, pady=5)
        self.auto_rt_max_ranked_var = tk.StringVar(value=str(cfg.get("max_ranked_queue_posts", 10)))
        ttk.Entry(timing, textvariable=self.auto_rt_max_ranked_var, width=6).grid(row=4, column=1, sticky="w")
        ttk.Label(timing, text="when full, a better new story replaces the lowest-ranked one").grid(
            row=4, column=2, columnspan=4, sticky="w", padx=(3, 14))

        ttk.Label(timing, text="Absolute ranked-story age:").grid(row=5, column=0, sticky="e", padx=5, pady=5)
        self.auto_rt_ranked_age_var = tk.StringVar(value=str(cfg.get("ranked_story_max_age_hours", 24)))
        ttk.Entry(timing, textvariable=self.auto_rt_ranked_age_var, width=6).grid(row=5, column=1, sticky="w")
        ttk.Label(timing, text="hours; ranking wins until this age, so P82 is not dropped just because P42 is newer").grid(
            row=5, column=2, columnspan=4, sticky="w", padx=(3, 14))

        self.auto_rt_rotation_var = tk.BooleanVar(value=bool(cfg.get("traffic_rotation_enabled", False)))
        ttk.Checkbutton(
            timing, text="Traffic Rotation (favor more unique stories, less repetition)",
            variable=self.auto_rt_rotation_var,
        ).grid(row=6, column=0, columnspan=3, sticky="w", padx=5, pady=5)
        ttk.Label(timing, text="Same-story cooldown:").grid(row=6, column=3, sticky="e", padx=5, pady=5)
        self.auto_rt_rotation_cooldown_var = tk.StringVar(value=str(cfg.get("rotation_story_cooldown_minutes", 60)))
        ttk.Entry(timing, textvariable=self.auto_rt_rotation_cooldown_var, width=6).grid(row=6, column=4, sticky="w")
        ttk.Label(timing, text="minutes").grid(row=6, column=5, sticky="w", padx=(3, 14))

        ttk.Label(timing, text="First-show bonus:").grid(row=7, column=0, sticky="e", padx=5, pady=5)
        self.auto_rt_rotation_first_bonus_var = tk.StringVar(value=str(cfg.get("rotation_first_show_bonus", 16)))
        ttk.Entry(timing, textvariable=self.auto_rt_rotation_first_bonus_var, width=6).grid(row=7, column=1, sticky="w")
        ttk.Label(timing, text="points").grid(row=7, column=2, sticky="w", padx=(3, 14))
        ttk.Label(timing, text="Repeat penalty:").grid(row=7, column=3, sticky="e", padx=5, pady=5)
        self.auto_rt_rotation_repeat_penalty_var = tk.StringVar(value=str(cfg.get("rotation_repeat_penalty", 4)))
        ttk.Entry(timing, textvariable=self.auto_rt_rotation_repeat_penalty_var, width=6).grid(row=7, column=4, sticky="w")
        ttk.Label(timing, text="points per boost").grid(row=7, column=5, sticky="w", padx=(3, 14))

        ttk.Label(timing, text="Max boosts/story:").grid(row=8, column=0, sticky="e", padx=5, pady=5)
        self.auto_rt_rotation_max_boosts_var = tk.StringVar(value=str(cfg.get("rotation_max_boosts_per_story", 5)))
        ttk.Entry(timing, textvariable=self.auto_rt_rotation_max_boosts_var, width=6).grid(row=8, column=1, sticky="w")
        ttk.Label(
            timing,
            text="Traffic mode recommendation: global gap 10 min, remove after 8 min, story cooldown 60 min.",
            foreground="#555",
        ).grid(row=8, column=2, columnspan=4, sticky="w", padx=(3, 14))

        ai_box = ttk.LabelFrame(box, text="AI ranked queue + Critical Breaking rules (v6.0)")
        ai_box.grid(row=7, column=0, columnspan=4, sticky="we", padx=6, pady=6)

        self.auto_rt_ai_enabled_var = tk.BooleanVar(value=bool(cfg.get("ai_priority_enabled", False)))
        ttk.Checkbutton(ai_box, text="AI ranking", variable=self.auto_rt_ai_enabled_var).grid(
            row=0, column=0, columnspan=2, sticky="w", padx=6, pady=3)
        self.auto_rt_ai_reshuffle_var = tk.BooleanVar(value=bool(cfg.get("ai_auto_reshuffle", True)))
        ttk.Checkbutton(ai_box, text="Reshuffle pending queue", variable=self.auto_rt_ai_reshuffle_var).grid(
            row=0, column=2, columnspan=2, sticky="w", padx=6, pady=3)
        self.auto_rt_ai_asap_var = tk.BooleanVar(value=bool(cfg.get("ai_breaking_asap", True)))
        ttk.Checkbutton(ai_box, text="Breaking takes next legal slot (never breaks global gap)", variable=self.auto_rt_ai_asap_var).grid(
            row=0, column=4, columnspan=2, sticky="w", padx=6, pady=3)

        self.auto_rt_priority_critical_var = tk.BooleanVar(value=bool(cfg.get("priority_critical_events", True)))
        ttk.Checkbutton(
            ai_box,
            text="Critical terror / disaster hard rules",
            variable=self.auto_rt_priority_critical_var,
        ).grid(row=1, column=0, columnspan=2, sticky="w", padx=6, pady=3)
        ttk.Label(ai_box, text="US min").grid(row=1, column=2, sticky="e")
        self.auto_rt_us_critical_min_var = tk.StringVar(value=str(cfg.get("us_critical_min_score", 98)))
        ttk.Entry(ai_box, textvariable=self.auto_rt_us_critical_min_var, width=5).grid(row=1, column=3, sticky="w", padx=(3, 10))
        ttk.Label(ai_box, text="Global min").grid(row=1, column=4, sticky="e")
        self.auto_rt_global_critical_min_var = tk.StringVar(value=str(cfg.get("global_critical_min_score", 94)))
        ttk.Entry(ai_box, textvariable=self.auto_rt_global_critical_min_var, width=5).grid(row=1, column=5, sticky="w", padx=(3, 10))

        self.auto_rt_priority_trump_var = tk.BooleanVar(value=bool(cfg.get("priority_trump", True)))
        ttk.Checkbutton(ai_box, text="Trump priority floor", variable=self.auto_rt_priority_trump_var).grid(
            row=2, column=0, sticky="w", padx=6, pady=3)
        ttk.Label(ai_box, text="min").grid(row=2, column=1, sticky="e")
        self.auto_rt_trump_min_var = tk.StringVar(value=str(cfg.get("trump_min_score", 82)))
        ttk.Entry(ai_box, textvariable=self.auto_rt_trump_min_var, width=5).grid(row=2, column=2, sticky="w", padx=(3, 10))

        self.auto_rt_priority_politics_var = tk.BooleanVar(value=bool(cfg.get("priority_breaking_politics", True)))
        ttk.Checkbutton(ai_box, text="Breaking politics floor", variable=self.auto_rt_priority_politics_var).grid(
            row=2, column=3, sticky="w", padx=6, pady=3)
        ttk.Label(ai_box, text="min").grid(row=2, column=4, sticky="e")
        self.auto_rt_politics_min_var = tk.StringVar(value=str(cfg.get("politics_breaking_min_score", 92)))
        ttk.Entry(ai_box, textvariable=self.auto_rt_politics_min_var, width=5).grid(row=2, column=5, sticky="w", padx=(3, 10))

        ttk.Label(ai_box, text="Model:").grid(row=3, column=0, sticky="e", padx=4, pady=3)
        self.auto_rt_ai_model_var = tk.StringVar(value=str(cfg.get("ai_priority_model") or "gpt-5-nano"))
        ttk.Entry(ai_box, textvariable=self.auto_rt_ai_model_var, width=15).grid(row=3, column=1, sticky="w", padx=3)
        ttk.Label(ai_box, text="Breaking ≥").grid(row=3, column=2, sticky="e", padx=4)
        self.auto_rt_ai_threshold_var = tk.StringVar(value=str(cfg.get("ai_breaking_threshold", 90)))
        ttk.Entry(ai_box, textvariable=self.auto_rt_ai_threshold_var, width=5).grid(row=3, column=3, sticky="w", padx=3)
        ttk.Label(ai_box, text="Max AI/scan:").grid(row=3, column=4, sticky="e", padx=4)
        self.auto_rt_ai_max_calls_var = tk.StringVar(value=str(cfg.get("ai_max_calls_per_scan", 20)))
        ttk.Entry(ai_box, textvariable=self.auto_rt_ai_max_calls_var, width=5).grid(row=3, column=5, sticky="w", padx=3)

        ttk.Label(ai_box, text="ASAP delay:").grid(row=4, column=0, sticky="e", padx=4, pady=3)
        self.auto_rt_ai_asap_delay_var = tk.StringVar(value=str(cfg.get("ai_asap_delay_minutes", 1)))
        ttk.Entry(ai_box, textvariable=self.auto_rt_ai_asap_delay_var, width=5).grid(row=4, column=1, sticky="w", padx=3)
        ttk.Label(ai_box, text="min (0 = next pass)").grid(row=4, column=2, sticky="w")
        ttk.Label(ai_box, text="Queue window:").grid(row=4, column=3, sticky="e", padx=4)
        self.auto_rt_ai_window_var = tk.StringVar(value=str(cfg.get("ai_queue_window_hours", 12)))
        ttk.Entry(ai_box, textvariable=self.auto_rt_ai_window_var, width=5).grid(row=4, column=4, sticky="w", padx=3)
        ttk.Label(ai_box, text="hours").grid(row=4, column=5, sticky="w")

        usage = ai_priority.usage_summary()
        self.auto_rt_ai_usage_var = tk.StringVar(
            value=(f"AI priority usage: {usage.get('total_calls', 0)} calls, "
                   f"{usage.get('total_tokens', 0)} total tokens")
        )
        ttk.Label(ai_box, textvariable=self.auto_rt_ai_usage_var, foreground="#555").grid(
            row=5, column=0, columnspan=6, sticky="w", padx=6, pady=(3, 1))
        ttk.Label(
            ai_box,
            text=("Critical rules work even if OpenAI is unavailable. Confirmed major US terror/mass-casualty events and "
                  "globally significant terror/disaster events can jump ASAP; suspected/unverified terror reports are "
                  "kept high but are blocked from automatic emergency-ASAP treatment."),
            foreground="#555", wraplength=980, justify="left",
        ).grid(row=6, column=0, columnspan=6, sticky="w", padx=6, pady=(1, 4))
        ai_box.columnconfigure(5, weight=1)

        self.auto_rt_existing_var = tk.BooleanVar(
            value=bool(cfg.get("schedule_existing_on_first_scan", False)))
        ttk.Checkbutton(
            box,
            text="On the first live scan, also schedule matching posts that already exist and are still inside the cycle window",
            variable=self.auto_rt_existing_var,
        ).grid(row=8, column=0, columnspan=4, sticky="w", padx=6, pady=(4, 7))

        btns = ttk.Frame(box)
        btns.grid(row=9, column=0, columnspan=4, sticky="w", padx=6, pady=(2, 7))
        ttk.Button(btns, text="Save settings", command=self.on_auto_retruth_save).pack(side="left")
        ttk.Button(btns, text="Scan source now", command=self.on_auto_retruth_run_now).pack(side="left", padx=6)
        ttk.Button(btns, text="Reset source history", command=self.on_auto_retruth_reset_history).pack(side="left")

        # Keep the timestamp on its own line so result/status messages never hide
        # when the source account was last scanned. ``last_run`` is persisted in
        # config.json by ts_core after every completed Auto Retruth scan attempt.
        self.auto_rt_last_scan_var = tk.StringVar(
            value=f"Last Auto Retruth scan: {cfg.get('last_run') or 'not yet'}"
        )
        ttk.Label(
            box, textvariable=self.auto_rt_last_scan_var, foreground="#333",
            font=("", 9, "bold"),
        ).grid(row=10, column=0, columnspan=4, sticky="w", padx=6, pady=(0, 2))

        self.auto_rt_status_var = tk.StringVar(value="Ready.")
        ttk.Label(box, textvariable=self.auto_rt_status_var, foreground="#555").grid(
            row=11, column=0, columnspan=4, sticky="w", padx=6, pady=(0, 5))
        ttk.Label(
            box,
            text=("v6.0 Traffic Rotation: the GLOBAL gap still caps total Auto Retruth activity. Rotation adds a per-story "
                  "cooldown, first-show bonus, repeat penalty and exposure cap so the same two high-score stories cannot "
                  "monopolize the feed. Keep Remove/un-retruth below the global gap to avoid visible overlap."),
            foreground="#555", wraplength=1040, justify="left",
        ).grid(row=12, column=0, columnspan=4, sticky="w", padx=6, pady=(0, 8))
        box.columnconfigure(3, weight=1)

    @staticmethod
    def _auto_rt_int(var, default: int, minimum: int, maximum: int) -> int:
        try:
            value = int(str(var.get()).strip())
        except (ValueError, TypeError, AttributeError):
            value = default
        return max(minimum, min(maximum, value))

    def _reload_auto_retruth_fields_from_cfg(self):
        if not hasattr(self, "auto_rt_enabled_var"):
            return
        cfg = ts_core.auto_retruth_settings(self.cfg)
        self.auto_rt_enabled_var.set(bool(cfg.get("enabled", False)))
        self.auto_rt_dry_var.set(bool(cfg.get("dry_run", True)))
        self.auto_rt_source_var.set(str(cfg.get("source_account") or ""))
        self.auto_rt_target_var.set(str(cfg.get("target_account") or ""))
        self.auto_rt_filter_var.set(str(cfg.get("website_filter") or "thetruedefender.news"))
        self.auto_rt_categories_var.set(str(cfg.get("category_filter") or ""))
        self.auto_rt_order_var.set(
            "Oldest source post first"
            if str(cfg.get("source_order") or "newest").lower() == "oldest"
            else "Newest source post first"
        )
        self.auto_rt_check_var.set(str(cfg.get("check_interval_minutes", 5)))
        self.auto_rt_first_delay_var.set(str(cfg.get("first_retruth_delay_minutes", 10)))
        self.auto_rt_bulk_spacing_var.set(str(cfg.get("bulk_start_spacing_minutes", 20)))
        self.auto_rt_max_ranked_var.set(str(cfg.get("max_ranked_queue_posts", 10)))
        if hasattr(self, "auto_rt_ranked_age_var"):
            self.auto_rt_ranked_age_var.set(str(cfg.get("ranked_story_max_age_hours", 24)))
        if hasattr(self, "auto_rt_rotation_var"):
            self.auto_rt_rotation_var.set(bool(cfg.get("traffic_rotation_enabled", False)))
            self.auto_rt_rotation_cooldown_var.set(str(cfg.get("rotation_story_cooldown_minutes", 60)))
            self.auto_rt_rotation_first_bonus_var.set(str(cfg.get("rotation_first_show_bonus", 16)))
            self.auto_rt_rotation_repeat_penalty_var.set(str(cfg.get("rotation_repeat_penalty", 4)))
            self.auto_rt_rotation_max_boosts_var.set(str(cfg.get("rotation_max_boosts_per_story", 5)))
        self.auto_rt_repeat_var.set(str(cfg.get("repeat_every_minutes", 15)))
        self.auto_rt_remove_var.set(str(cfg.get("remove_after_minutes", 10)))
        self.auto_rt_jitter_var.set(str(cfg.get("jitter_seconds", 30)))
        self.auto_rt_cycle_var.set(str(cfg.get("cycle_hours", 10)))
        self.auto_rt_ai_enabled_var.set(bool(cfg.get("ai_priority_enabled", False)))
        self.auto_rt_ai_model_var.set(str(cfg.get("ai_priority_model") or "gpt-5-nano"))
        self.auto_rt_ai_reshuffle_var.set(bool(cfg.get("ai_auto_reshuffle", True)))
        self.auto_rt_ai_asap_var.set(bool(cfg.get("ai_breaking_asap", True)))
        self.auto_rt_ai_asap_delay_var.set(str(cfg.get("ai_asap_delay_minutes", 1)))
        self.auto_rt_ai_threshold_var.set(str(cfg.get("ai_breaking_threshold", 90)))
        self.auto_rt_ai_window_var.set(str(cfg.get("ai_queue_window_hours", 12)))
        self.auto_rt_ai_max_calls_var.set(str(cfg.get("ai_max_calls_per_scan", 20)))
        self.auto_rt_priority_critical_var.set(bool(cfg.get("priority_critical_events", True)))
        self.auto_rt_us_critical_min_var.set(str(cfg.get("us_critical_min_score", 98)))
        self.auto_rt_global_critical_min_var.set(str(cfg.get("global_critical_min_score", 94)))
        self.auto_rt_priority_trump_var.set(bool(cfg.get("priority_trump", True)))
        self.auto_rt_trump_min_var.set(str(cfg.get("trump_min_score", 82)))
        self.auto_rt_priority_politics_var.set(bool(cfg.get("priority_breaking_politics", True)))
        self.auto_rt_politics_min_var.set(str(cfg.get("politics_breaking_min_score", 92)))
        usage = ai_priority.usage_summary()
        self.auto_rt_ai_usage_var.set(
            f"AI priority usage: {usage.get('total_calls', 0)} calls, {usage.get('total_tokens', 0)} total tokens"
        )
        self.auto_rt_existing_var.set(bool(cfg.get("schedule_existing_on_first_scan", False)))
        if hasattr(self, "auto_rt_last_scan_var"):
            self.auto_rt_last_scan_var.set(
                f"Last Auto Retruth scan: {cfg.get('last_run') or 'not yet'}"
            )
        self.auto_rt_status_var.set("Ready.")
        self._refresh_account_choices()

    def on_auto_retruth_save(self, show_message=True):
        source = self.auto_rt_source_var.get().strip()
        target = self.auto_rt_target_var.get().strip()
        enabled = bool(self.auto_rt_enabled_var.get())
        if enabled and not source:
            if show_message:
                messagebox.showerror("Source account required", "Enter the official/source Truth account username or account ID.")
            return False
        if enabled and not target:
            if show_message:
                messagebox.showerror("Target account required", "Choose the local account that should retruth the source posts.")
            return False

        check_min = self._auto_rt_int(self.auto_rt_check_var, 5, 1, 1440)
        first_delay = self._auto_rt_int(self.auto_rt_first_delay_var, 10, 0, 10080)
        bulk_spacing = self._auto_rt_int(self.auto_rt_bulk_spacing_var, 20, 1, 10080)
        max_ranked = self._auto_rt_int(self.auto_rt_max_ranked_var, 10, 1, 200)
        ranked_age_hours = self._auto_rt_int(self.auto_rt_ranked_age_var, 24, 1, 720)
        repeat_min = self._auto_rt_int(self.auto_rt_repeat_var, 15, 1, 10080)
        remove_min = self._auto_rt_int(self.auto_rt_remove_var, 10, 0, 10080)
        jitter = self._auto_rt_int(self.auto_rt_jitter_var, 30, 0, 3600)
        cycle_hours = self._auto_rt_int(self.auto_rt_cycle_var, 10, 1, 720)
        ai_asap_delay = self._auto_rt_int(self.auto_rt_ai_asap_delay_var, 1, 0, 1440)
        ai_threshold = self._auto_rt_int(self.auto_rt_ai_threshold_var, 90, 1, 100)
        ai_window = self._auto_rt_int(self.auto_rt_ai_window_var, 12, 1, 168)
        ai_max_calls = self._auto_rt_int(self.auto_rt_ai_max_calls_var, 20, 0, 100)
        us_critical_min = self._auto_rt_int(self.auto_rt_us_critical_min_var, 98, 1, 100)
        global_critical_min = self._auto_rt_int(self.auto_rt_global_critical_min_var, 94, 1, 100)
        trump_min = self._auto_rt_int(self.auto_rt_trump_min_var, 82, 1, 100)
        politics_min = self._auto_rt_int(self.auto_rt_politics_min_var, 92, 1, 100)
        rotation_enabled = bool(self.auto_rt_rotation_var.get())
        rotation_cooldown = self._auto_rt_int(self.auto_rt_rotation_cooldown_var, 60, 1, 1440)
        rotation_first_bonus = self._auto_rt_int(self.auto_rt_rotation_first_bonus_var, 16, 0, 100)
        rotation_repeat_penalty = self._auto_rt_int(self.auto_rt_rotation_repeat_penalty_var, 4, 0, 100)
        rotation_max_boosts = self._auto_rt_int(self.auto_rt_rotation_max_boosts_var, 5, 1, 100)
        if remove_min and remove_min >= repeat_min:
            if show_message:
                messagebox.showerror(
                    "Remove time is too late",
                    "Remove/un-retruth must happen before the next repeating retruth. Use fewer remove-after minutes than the repeat interval.",
                )
            return False
        if rotation_enabled and remove_min and remove_min >= bulk_spacing:
            if show_message:
                messagebox.showerror(
                    "Visible retruth overlap",
                    "Traffic Rotation keeps profile clutter low by removing a retruth before the next global slot. Use fewer remove-after minutes than the GLOBAL retruth gap (for example: global 10, remove 8).",
                )
            return False

        cfg = ts_core.auto_retruth_settings(self.cfg)
        cfg.update({
            "enabled": enabled,
            "dry_run": bool(self.auto_rt_dry_var.get()),
            "source_account": source,
            "target_account": target,
            "website_filter": self.auto_rt_filter_var.get().strip(),
            "category_filter": self.auto_rt_categories_var.get().strip(),
            "source_order": (
                "oldest" if self.auto_rt_order_var.get().startswith("Oldest") else "newest"
            ),
            "check_interval_minutes": check_min,
            "first_retruth_delay_minutes": first_delay,
            "bulk_start_spacing_minutes": bulk_spacing,
            "max_ranked_queue_posts": max_ranked,
            "replace_lowest_when_full": True,
            "ranked_story_max_age_hours": ranked_age_hours,
            "traffic_rotation_enabled": rotation_enabled,
            "rotation_story_cooldown_minutes": rotation_cooldown,
            "rotation_breaking_cooldown_minutes": min(rotation_cooldown, 30),
            "rotation_first_show_bonus": rotation_first_bonus,
            "rotation_repeat_penalty": rotation_repeat_penalty,
            "rotation_max_boosts_per_story": rotation_max_boosts,
            "rotation_max_breaking_boosts": max(rotation_max_boosts, 8),
            "repeat_every_minutes": repeat_min,
            "remove_after_minutes": remove_min,
            "jitter_seconds": jitter,
            "cycle_hours": cycle_hours,
            "ai_priority_enabled": bool(self.auto_rt_ai_enabled_var.get()),
            "ai_priority_model": self.auto_rt_ai_model_var.get().strip() or "gpt-5-nano",
            "ai_auto_reshuffle": bool(self.auto_rt_ai_reshuffle_var.get()),
            "ai_breaking_asap": bool(self.auto_rt_ai_asap_var.get()),
            "ai_asap_delay_minutes": ai_asap_delay,
            "ai_breaking_threshold": ai_threshold,
            "ai_queue_window_hours": ai_window,
            "ai_max_calls_per_scan": ai_max_calls,
            "priority_critical_events": bool(self.auto_rt_priority_critical_var.get()),
            "us_critical_min_score": us_critical_min,
            "global_critical_min_score": global_critical_min,
            "suspected_terror_min_score": 90,
            "priority_trump": bool(self.auto_rt_priority_trump_var.get()),
            "trump_min_score": trump_min,
            "priority_breaking_politics": bool(self.auto_rt_priority_politics_var.get()),
            "politics_breaking_min_score": politics_min,
            "schedule_existing_on_first_scan": bool(self.auto_rt_existing_var.get()),
        })
        save_config(self.cfg)
        state = "ENABLED" if enabled else "DISABLED"
        mode = "DRY RUN" if cfg["dry_run"] else "LIVE"
        order_label = "newest first" if cfg.get("source_order") == "newest" else "oldest first"
        categories_label = cfg.get("category_filter") or "all categories"
        ai_label = "AI priority ON" if cfg.get("ai_priority_enabled") else "AI priority off"
        rotation_label = (f"Traffic Rotation ON ({rotation_cooldown}m cooldown, max {rotation_max_boosts}/story)"
                          if rotation_enabled else "Traffic Rotation off")
        self.auto_rt_status_var.set(
            f"Saved: {state}, {mode}; source {source or '-'} -> {target or '-'}; {order_label}; "
            f"categories: {categories_label}; {ai_label}; {rotation_label}; check every {check_min} min; "
            f"GLOBAL retruth gap {bulk_spacing} min; ranked pool {max_ranked}; fresh-window {cycle_hours} h; absolute ranked age {ranked_age_hours} h."
        )
        if show_message:
            messagebox.showinfo(
                "Auto Retruth saved",
                "Saved. Keep the desktop app open, or run ts_runner.pyw from Windows Task Scheduler, and new source posts will be discovered automatically.",
            )
        return True

    def _auto_retruth_result_text(self, result: dict) -> str:
        action = result.get("action")
        if action == "error":
            return f"Error: {result.get('error')}"
        if action in ("seeded", "dry_run_seed_preview"):
            mode = "Would seed" if action.startswith("dry_run") else "Seeded"
            return f"{mode} {result.get('seeded', 0)} existing source post(s); waiting for new posts."
        scheduled = result.get("scheduled") or []
        prefix = "Dry run: would create" if action == "dry_run" else "Created"
        order_label = "newest first" if result.get("source_order") == "newest" else "oldest first"
        categories = result.get("selected_categories") or []
        cat_label = ", ".join(categories) if categories else "all categories"
        extra = ""
        if categories:
            extra = (
                f" Category filter: {cat_label}; "
                f"{result.get('category_filtered_out', 0)} excluded, "
                f"{result.get('category_unknown', 0)} category unknown."
            )
        ai_extra = ""
        if result.get("ai_priority_enabled"):
            tokens = result.get("ai_tokens") or {}
            reshuffle = result.get("ai_reshuffle") or {}
            dropped = result.get("ranked_dropped") or []
            rejected = result.get("ranked_rejected") or []
            ai_extra = (
                f" AI scored {result.get('ai_priority_scored', 0)} new candidate(s); "
                f"moved {reshuffle.get('moved', 0)} queued item(s); "
                f"replaced {len(dropped)} lower-ranked story/stories; rejected {len(rejected)} weaker story/stories; "
                f"global gap {reshuffle.get('global_gap_minutes', result.get('bulk_start_spacing_minutes', 20))} min"
                + ("; BREAKING took the next legal slot" if reshuffle.get("asap") else "")
                + f"; API tokens this scan {tokens.get('total', 0)}."
            )
        return (
            f"{prefix} {len(scheduled)} retruth cycle(s), {order_label}. "
            f"Scanned {result.get('scanned', 0)} source posts; "
            f"{result.get('matching', 0)} matched the active filters.{extra}{ai_extra}"
        )

    def on_auto_retruth_run_now(self):
        if not self.on_auto_retruth_save(show_message=False):
            return
        if not self._auto_retruth_lock.acquire(blocking=False):
            messagebox.showinfo("Already running", "A source scan is already running.")
            return

        self.auto_rt_status_var.set("Scanning the official/source account now...")

        def worker():
            try:
                result = ts_core.run_auto_retruth_if_due(self.cfg, self.queue, force=True)
                text = self._auto_retruth_result_text(result)
                last_scan = ts_core.auto_retruth_settings(self.cfg).get("last_run") or "not yet"
                self.after(0, lambda t=text: self.auto_rt_status_var.set(t))
                self.after(0, lambda v=last_scan: self.auto_rt_last_scan_var.set(
                    f"Last Auto Retruth scan: {v}"
                ))
                usage = ai_priority.usage_summary()
                usage_text = (
                    f"AI priority usage: {usage.get('total_calls', 0)} calls, "
                    f"{usage.get('total_tokens', 0)} total tokens"
                )
                self.after(0, lambda t=usage_text: self.auto_rt_ai_usage_var.set(t))
                self.after(0, self.refresh_table)
                self.after(0, self._update_status_line)
            except Exception as e:  # noqa: BLE001
                self.after(0, lambda: self.auto_rt_status_var.set(f"Failed: {e}"))
            finally:
                self._auto_retruth_lock.release()

        threading.Thread(target=worker, daemon=True).start()

    def on_auto_retruth_reset_history(self):
        if not messagebox.askyesno(
            "Reset source history",
            "Forget which source posts this computer has already seen/scheduled?\n\n"
            "Existing Schedule tasks are NOT removed. The next scan can see old source posts again.",
        ):
            return
        try:
            import auto_retruth
            if auto_retruth.HISTORY_FILE.exists():
                auto_retruth.HISTORY_FILE.unlink()
            self.auto_rt_status_var.set("Source history reset. The next scan starts fresh.")
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("Reset failed", str(e))

    # ---------------- followers / following manager ---------------- #
    def _build_follower_manager_tab(self):
        f = self.tab_followers
        cfg = ts_core.follower_manager_settings(self.cfg)
        self._fm_scanned_this_session = False

        compare = ttk.LabelFrame(f, text="Followers / Following comparison")
        compare.pack(fill="x", padx=8, pady=(8, 4))

        ttk.Label(compare, text="Account:").grid(row=0, column=0, sticky="w", padx=6, pady=5)
        self.fm_acct_var = tk.StringVar(value=str(cfg.get("account") or ""))
        self.fm_cbo_account = ttk.Combobox(
            compare, textvariable=self.fm_acct_var, width=20, state="readonly")
        self.fm_cbo_account.grid(row=0, column=1, sticky="w", padx=6, pady=5)
        self.fm_cbo_account.bind("<<ComboboxSelected>>", lambda _e: self._fm_load_initial())

        ttk.Label(compare, text="Show:").grid(row=0, column=2, sticky="e", padx=6, pady=5)
        self.fm_filter_var = tk.StringVar(value="Not following me back")
        fm_filter = ttk.Combobox(
            compare, textvariable=self.fm_filter_var, width=22, state="readonly",
            values=("Not following me back", "Mutual", "Unknown", "All"))
        fm_filter.grid(row=0, column=3, sticky="w", padx=6, pady=5)
        fm_filter.bind("<<ComboboxSelected>>", lambda _e: self._fm_render_rows())

        ttk.Label(compare, text="Max following to scan:").grid(
            row=0, column=4, sticky="e", padx=(12, 3), pady=5)
        self.fm_max_scan_var = tk.StringVar(value=str(cfg.get("max_following_scan", 50000)))
        ttk.Entry(compare, textvariable=self.fm_max_scan_var, width=9).grid(
            row=0, column=5, sticky="w", pady=5)

        ttk.Button(compare, text="Scan account now", command=self.on_fm_scan_now).grid(
            row=0, column=6, sticky="w", padx=8, pady=5)

        self.fm_summary_var = tk.StringVar(value="No scan yet.")
        ttk.Label(compare, textvariable=self.fm_summary_var, font=("TkDefaultFont", 9, "bold")).grid(
            row=1, column=0, columnspan=7, sticky="w", padx=6, pady=(2, 2))
        self.fm_status_var = tk.StringVar(
            value="Scan first. Nothing is unfollowed automatically.")
        ttk.Label(compare, textvariable=self.fm_status_var, foreground="#555").grid(
            row=2, column=0, columnspan=7, sticky="w", padx=6, pady=(0, 6))
        compare.columnconfigure(6, weight=1)

        table_box = ttk.LabelFrame(f, text="Accounts you follow")
        table_box.pack(fill="both", expand=True, padx=8, pady=4)
        cols = ("acct", "display", "follows_you", "verified", "since")
        self.fm_tree = ttk.Treeview(table_box, columns=cols, show="headings", selectmode="extended")
        self.fm_tree.heading("acct", text="Account")
        self.fm_tree.heading("display", text="Display name")
        self.fm_tree.heading("follows_you", text="Follows you")
        self.fm_tree.heading("verified", text="Verified")
        self.fm_tree.heading("since", text="First detected not following")
        self.fm_tree.column("acct", width=210, anchor="w")
        self.fm_tree.column("display", width=280, anchor="w")
        self.fm_tree.column("follows_you", width=100, anchor="center")
        self.fm_tree.column("verified", width=80, anchor="center")
        self.fm_tree.column("since", width=180, anchor="center")
        yscroll = ttk.Scrollbar(table_box, orient="vertical", command=self.fm_tree.yview)
        self.fm_tree.configure(yscrollcommand=yscroll.set)
        self.fm_tree.pack(side="left", fill="both", expand=True, padx=(5, 0), pady=5)
        yscroll.pack(side="left", fill="y", padx=(0, 5), pady=5)

        manual = ttk.LabelFrame(f, text="Manual delayed unfollow")
        manual.pack(fill="x", padx=8, pady=(4, 8))

        self.fm_protect_verified_var = tk.BooleanVar(value=bool(cfg.get("protect_verified", True)))
        self.fm_delay_min_var = tk.StringVar(value=str(cfg.get("unfollow_delay_min_seconds", 15)))
        self.fm_delay_max_var = tk.StringVar(value=str(cfg.get("unfollow_delay_max_seconds", 45)))
        self.fm_excluded_var = tk.StringVar(value=", ".join(cfg.get("excluded_accounts") or []))

        ttk.Label(manual, text="Random delay between unfollows:").grid(
            row=0, column=0, sticky="e", padx=6, pady=5)
        ttk.Entry(manual, textvariable=self.fm_delay_min_var, width=7).grid(
            row=0, column=1, sticky="w", pady=5)
        ttk.Label(manual, text="to").grid(row=0, column=2, sticky="e", padx=4, pady=5)
        ttk.Entry(manual, textvariable=self.fm_delay_max_var, width=7).grid(
            row=0, column=3, sticky="w", pady=5)
        ttk.Label(manual, text="seconds").grid(row=0, column=4, sticky="w", padx=(4, 12), pady=5)

        ttk.Checkbutton(
            manual, text="Protect verified accounts when using 'Unfollow ALL non-followers'",
            variable=self.fm_protect_verified_var,
        ).grid(row=0, column=5, columnspan=2, sticky="w", padx=6, pady=5)

        ttk.Label(manual, text="Never remove with ALL button:").grid(
            row=1, column=0, sticky="e", padx=6, pady=5)
        ttk.Entry(manual, textvariable=self.fm_excluded_var, width=70).grid(
            row=1, column=1, columnspan=5, sticky="ew", padx=(0, 6), pady=5)
        ttk.Label(manual, text="comma-separated @handles").grid(
            row=1, column=6, sticky="w", padx=4, pady=5)

        buttons = ttk.Frame(manual)
        buttons.grid(row=2, column=0, columnspan=7, sticky="w", padx=6, pady=(4, 6))
        ttk.Button(buttons, text="Save manual settings", command=self.on_fm_save).pack(side="left")
        ttk.Button(
            buttons, text="Select visible",
            command=lambda: self.fm_tree.selection_set(self.fm_tree.get_children())
        ).pack(side="left", padx=6)
        ttk.Button(
            buttons, text="Unfollow selected", command=self.on_fm_unfollow_selected
        ).pack(side="left", padx=6)
        ttk.Button(
            buttons, text="Unfollow ALL non-followers", command=self.on_fm_unfollow_nonfollowers
        ).pack(side="left", padx=6)

        ttk.Label(
            manual,
            text=("Manual-only in v4.2: the scheduler never unfollows in the background. "
                  "Click Scan account now, review Mutual / Not following me back / Unknown, then explicitly "
                  "run an unfollow action. Unknown rows are never included by the ALL button. "
                  "The configured random delay is applied between each unfollow."),
            foreground="#555", wraplength=1040, justify="left",
        ).grid(row=3, column=0, columnspan=7, sticky="w", padx=6, pady=(0, 7))
        manual.columnconfigure(5, weight=1)

    @staticmethod
    def _fm_int(var, default: int, minimum: int, maximum: int) -> int:
        try:
            value = int(str(var.get()).strip())
        except (ValueError, TypeError, AttributeError):
            value = default
        return max(minimum, min(maximum, value))

    def _reload_follower_manager_fields_from_cfg(self):
        if not hasattr(self, "fm_acct_var"):
            return
        cfg = ts_core.follower_manager_settings(self.cfg)
        self.fm_protect_verified_var.set(bool(cfg.get("protect_verified", True)))
        self.fm_acct_var.set(str(cfg.get("account") or ""))
        self.fm_delay_min_var.set(str(cfg.get("unfollow_delay_min_seconds", 15)))
        self.fm_delay_max_var.set(str(cfg.get("unfollow_delay_max_seconds", 45)))
        self.fm_max_scan_var.set(str(cfg.get("max_following_scan", 50000)))
        self.fm_excluded_var.set(", ".join(cfg.get("excluded_accounts") or []))
        self._refresh_account_choices()
        self._fm_load_initial()

    def _fm_local_time(self, value):
        if not value:
            return ""
        try:
            v = str(value).strip()
            if v.endswith("Z"):
                v = v[:-1] + "+00:00"
            dt = datetime.fromisoformat(v)
            if dt.tzinfo is None:
                return dt.strftime("%Y-%m-%d %H:%M")
            return dt.astimezone().strftime("%Y-%m-%d %H:%M")
        except Exception:
            return str(value)[:16]

    def _fm_load_initial(self):
        if not hasattr(self, "fm_acct_var"):
            return
        self._fm_scanned_this_session = False
        names = [a.get("name", "?") for a in self.cfg.get("accounts", [])]
        account_name = self.fm_acct_var.get().strip()
        if names and account_name not in names:
            configured = str(ts_core.follower_manager_settings(self.cfg).get("account") or "")
            account_name = configured if configured in names else names[0]
            self.fm_acct_var.set(account_name)
        if not account_name:
            self._fm_rows = []
            self._fm_row_by_id = {}
            self._fm_render_rows()
            self.fm_summary_var.set("No configured account.")
            return
        try:
            import follower_manager
            snap = follower_manager.load_snapshot(account_name)
            self._fm_rows = list(snap.get("rows") or [])
            self._fm_row_by_id = {str(r.get("id")): r for r in self._fm_rows if r.get("id") is not None}
            self._fm_render_rows()
            stats = snap.get("stats") or {}
            if self._fm_rows or snap.get("last_scan"):
                self._fm_set_summary(stats, snap.get("last_scan"))
                self.fm_status_var.set("Loaded the last saved comparison. Click Scan now for current data.")
            else:
                self.fm_summary_var.set("No scan yet.")
                self.fm_status_var.set("Click Scan now to compare who follows you back.")
        except Exception as e:  # noqa: BLE001
            self.fm_status_var.set(f"Could not load saved follower snapshot: {e}")

    def _fm_set_summary(self, stats, last_scan=None):
        stats = stats or {}
        text = (
            f"Following: {stats.get('following', 0)}    "
            f"Mutual: {stats.get('mutual', 0)}    "
            f"Not following back: {stats.get('not_following_back', 0)}    "
            f"Unknown: {stats.get('unknown', 0)}"
        )
        if last_scan:
            text += f"    Last scan: {self._fm_local_time(last_scan)}"
        self.fm_summary_var.set(text)

    def _fm_render_rows(self):
        if not hasattr(self, "fm_tree"):
            return
        self.fm_tree.delete(*self.fm_tree.get_children())
        filt = self.fm_filter_var.get()
        rows = list(self._fm_rows or [])
        if filt == "Not following me back":
            rows = [r for r in rows if r.get("follows_you") is False]
        elif filt == "Mutual":
            rows = [r for r in rows if r.get("follows_you") is True]
        elif filt == "Unknown":
            rows = [r for r in rows if r.get("follows_you") is None]
        rows.sort(key=lambda r: str(r.get("acct") or r.get("username") or "").lower())
        for row in rows:
            account_id = str(row.get("id") or "")
            if not account_id:
                continue
            follows = "Yes" if row.get("follows_you") is True else "No" if row.get("follows_you") is False else "Unknown"
            verified = "Yes" if row.get("verified") else "No"
            since = self._fm_local_time(row.get("first_not_following_back_at")) if row.get("follows_you") is False else ""
            self.fm_tree.insert(
                "", "end", iid=account_id,
                values=(row.get("acct") or row.get("username") or account_id,
                        row.get("display_name") or "", follows, verified, since))

    def _fm_progress(self, text):
        self.after(0, lambda t=text: self.fm_status_var.set(t))

    def _fm_apply_result(self, result):
        if result.get("action") == "error":
            self.fm_status_var.set(f"Error: {result.get('error')}")
            return
        if result.get("action") == "busy":
            self.fm_status_var.set("Follower manager is already running.")
            return
        self._fm_rows = list(result.get("rows") or [])
        self._fm_row_by_id = {str(r.get("id")): r for r in self._fm_rows if r.get("id") is not None}
        self._fm_scanned_this_session = True
        self._fm_render_rows()
        self._fm_set_summary(result.get("stats") or {}, result.get("last_scan"))
        self.fm_status_var.set(
            "Comparison scan complete. Review the rows, then explicitly choose an unfollow action."
        )

    def on_fm_scan_now(self):
        if not self.on_fm_save(show_message=False):
            return
        account_name = self.fm_acct_var.get().strip()
        if not account_name:
            messagebox.showerror("Choose account", "Choose which configured account to scan.")
            return
        if not self._follower_lock.acquire(blocking=False):
            messagebox.showinfo("Already running", "A follower scan or cleanup is already running.")
            return
        self.fm_status_var.set("Scanning accounts you follow...")

        def worker():
            try:
                result = ts_core.run_follower_manager_scan(
                    self.cfg, account_name, auto_cleanup=False, progress=self._fm_progress)
                self.after(0, lambda r=result: self._fm_apply_result(r))
            finally:
                self._follower_lock.release()

        threading.Thread(target=worker, daemon=True).start()

    def on_fm_unfollow_selected(self):
        if not self.on_fm_save(show_message=False):
            return
        if not self._fm_scanned_this_session:
            messagebox.showinfo("Scan first", "Run 'Scan account now' before unfollowing so the relationship data is current.")
            return
        selected = list(self.fm_tree.selection())
        rows = [self._fm_row_by_id.get(str(i)) for i in selected]
        rows = [r for r in rows if isinstance(r, dict)]
        if not rows:
            messagebox.showinfo("Nothing selected", "Select one or more accounts to unfollow.")
            return

        delay_min = self._fm_int(self.fm_delay_min_var, 15, 0, 3600)
        delay_max = self._fm_int(self.fm_delay_max_var, 45, 0, 3600)
        mutual_n = sum(1 for r in rows if r.get("follows_you") is True)
        unknown_n = sum(1 for r in rows if r.get("follows_you") is None)
        warning = ""
        if mutual_n or unknown_n:
            warning = (
                f"\n\nWARNING: selection includes {mutual_n} mutual and {unknown_n} unknown "
                "relationship row(s). Selected mode will still unfollow them."
            )
        if not messagebox.askyesno(
            "Confirm selected unfollow",
            f"Unfollow {len(rows)} selected account(s)?\n\n"
            f"Random delay: {delay_min}-{delay_max} seconds between actions."
            f"{warning}",
        ):
            return
        self._fm_start_manual_unfollow(rows, "selected")

    def _fm_start_manual_unfollow(self, rows, label="accounts"):
        if not rows:
            messagebox.showinfo("Nothing to unfollow", "No matching accounts were found.")
            return
        if not self._follower_lock.acquire(blocking=False):
            messagebox.showinfo("Already running", "A follower scan or unfollow batch is already running.")
            return
        account = ts_core.get_account(self.cfg, self.fm_acct_var.get().strip())
        if not account:
            self._follower_lock.release()
            messagebox.showerror("Account not found", "The configured account could not be found.")
            return

        delay_min = self._fm_int(self.fm_delay_min_var, 15, 0, 3600)
        delay_max = self._fm_int(self.fm_delay_max_var, 45, 0, 3600)
        self.fm_status_var.set(
            f"Unfollowing {len(rows)} {label} with {delay_min}-{delay_max}s random delay..."
        )

        def worker():
            try:
                import follower_manager
                result = follower_manager.unfollow_selected(
                    account,
                    rows,
                    delay_min_seconds=delay_min,
                    delay_max_seconds=delay_max,
                    progress=self._fm_progress,
                )
                snap = follower_manager.load_snapshot(account.get("name") or "default")
                payload = {
                    "action": "scanned",
                    "rows": snap.get("rows") or [],
                    "stats": snap.get("stats") or {},
                    "last_scan": snap.get("last_scan"),
                }
                self.after(0, lambda r=payload: self._fm_apply_result(r))
                msg = f"Manual unfollow complete: {len(result.get('unfollowed') or [])} removed."
                if result.get("errors"):
                    msg += f" {len(result['errors'])} error(s)."
                self.after(0, lambda t=msg: self.fm_status_var.set(t))
            finally:
                self._follower_lock.release()

        threading.Thread(target=worker, daemon=True).start()

    def on_fm_unfollow_nonfollowers(self):
        """Explicitly unfollow every currently scanned account confirmed not to follow back."""
        if not self.on_fm_save(show_message=False):
            return
        if not self._fm_scanned_this_session:
            messagebox.showinfo("Scan first", "Run 'Scan account now' before using ALL non-followers.")
            return
        rows = [r for r in (self._fm_rows or []) if r.get("follows_you") is False]

        excluded_raw = [x.strip().lstrip("@").lower() for x in self.fm_excluded_var.get().split(",") if x.strip()]
        protect_verified = bool(self.fm_protect_verified_var.get())

        def excluded(row):
            acct = str(row.get("acct") or row.get("username") or "").strip().lstrip("@").lower()
            username = str(row.get("username") or acct.split("@", 1)[0]).strip().lstrip("@").lower()
            return any(x == acct or x == username for x in excluded_raw)

        candidates = []
        skipped_verified = 0
        skipped_excluded = 0
        for row in rows:
            if protect_verified and row.get("verified"):
                skipped_verified += 1
                continue
            if excluded(row):
                skipped_excluded += 1
                continue
            candidates.append(row)

        if not candidates:
            messagebox.showinfo(
                "No non-followers to remove",
                "The current scan has no confirmed non-followers eligible for the ALL action."
            )
            return

        delay_min = self._fm_int(self.fm_delay_min_var, 15, 0, 3600)
        delay_max = self._fm_int(self.fm_delay_max_var, 45, 0, 3600)
        if not messagebox.askyesno(
            "Confirm ALL non-followers",
            f"Unfollow {len(candidates)} account(s) confirmed NOT following you back?\n\n"
            f"Random delay: {delay_min}-{delay_max} seconds between unfollows.\n"
            f"Protected verified: {skipped_verified}\n"
            f"Excluded handles: {skipped_excluded}\n"
            "Mutual and Unknown rows will NOT be touched.",
        ):
            return
        self._fm_start_manual_unfollow(candidates, "confirmed non-followers")

    def on_fm_save(self, show_message=True):
        account_name = self.fm_acct_var.get().strip()
        if not account_name:
            if show_message:
                messagebox.showerror("Account required", "Choose the account to scan/manage.")
            return False

        delay_min = self._fm_int(self.fm_delay_min_var, 15, 0, 3600)
        delay_max = self._fm_int(self.fm_delay_max_var, 45, 0, 3600)
        max_scan = self._fm_int(self.fm_max_scan_var, 50000, 1, 50000)
        if delay_max < delay_min:
            if show_message:
                messagebox.showerror(
                    "Invalid delay",
                    "Maximum unfollow delay must be greater than or equal to the minimum delay."
                )
            return False

        excluded = [x.strip() for x in self.fm_excluded_var.get().split(",") if x.strip()]
        cfg = ts_core.follower_manager_settings(self.cfg)
        cfg.update({
            # Manual-only in v4.2. These values are intentionally forced off.
            "enabled": False,
            "dry_run": False,
            "account": account_name,
            "unfollow_delay_min_seconds": delay_min,
            "unfollow_delay_max_seconds": delay_max,
            "protect_verified": bool(self.fm_protect_verified_var.get()),
            "excluded_accounts": excluded,
            "max_following_scan": max_scan,
        })
        save_config(self.cfg)
        if show_message:
            messagebox.showinfo(
                "Manual follower settings saved",
                f"Saved for {account_name}. No automatic unfollow is enabled.\n\n"
                f"Delay: {delay_min}-{delay_max} seconds between manual unfollows."
            )
        return True

    # ---------------- account management ---------------- #
    def _refresh_account_listbox(self):
        self.acct_listbox.delete(0, "end")
        for a in self.cfg.get("accounts", []):
            self.acct_listbox.insert("end", a.get("name", "?"))

    def _refresh_account_choices(self):
        names = [a.get("name", "?") for a in self.cfg.get("accounts", [])]
        self.cbo_account.configure(values=names)
        if hasattr(self, "ai_cbo_account"):
            self.ai_cbo_account.configure(values=names)
        if names and self.acct_var.get() not in names:
            self.acct_var.set(names[0])
        elif not names:
            self.acct_var.set("")
        if hasattr(self, "ai_acct_var"):
            if names and self.ai_acct_var.get() not in names:
                self.ai_acct_var.set(names[0])
            elif not names:
                self.ai_acct_var.set("")
        if hasattr(self, "ai_daily_cbo_account"):
            self.ai_daily_cbo_account.configure(values=names)
            configured = str(ts_core.ai_daily_posts_settings(self.cfg).get("account") or "")
            if names and self.ai_daily_acct_var.get() not in names:
                self.ai_daily_acct_var.set(configured if configured in names else names[0])
            elif not names:
                self.ai_daily_acct_var.set("")
        if hasattr(self, "eng_cbo_account"):
            self.eng_cbo_account.configure(values=names)
            if names and self.eng_acct_var.get() not in names:
                self.eng_acct_var.set(names[0])
            elif not names:
                self.eng_acct_var.set("")
        if hasattr(self, "auto_rt_cbo_target"):
            self.auto_rt_cbo_target.configure(values=names)
            if names and self.auto_rt_target_var.get() not in names:
                self.auto_rt_target_var.set(names[0])
            elif not names:
                self.auto_rt_target_var.set("")
        if hasattr(self, "fm_cbo_account"):
            self.fm_cbo_account.configure(values=names)
            configured = str(ts_core.follower_manager_settings(self.cfg).get("account") or "")
            if names and self.fm_acct_var.get() not in names:
                self.fm_acct_var.set(configured if configured in names else names[0])
            elif not names:
                self.fm_acct_var.set("")

    def on_acct_select(self, _event=None):
        sel = self.acct_listbox.curselection()
        if not sel:
            return
        acct = self.cfg["accounts"][sel[0]]
        self.set_name_var.set(acct.get("name", ""))
        self.base_var.set(acct.get("base_url", "https://truthsocial.com"))
        self.token_txt.delete("1.0", "end")
        self.token_txt.insert("1.0", acct.get("access_token", ""))

    def on_new_account(self):
        self.acct_listbox.selection_clear(0, "end")
        self.set_name_var.set("")
        self.base_var.set("https://truthsocial.com")
        self.token_txt.delete("1.0", "end")

    def _fields_to_account(self) -> dict:
        return {
            "name": self.set_name_var.get().strip(),
            "base_url": self.base_var.get().strip() or "https://truthsocial.com",
            "access_token": self.token_txt.get("1.0", "end").strip(),
        }

    def on_save_account(self):
        acct = self._fields_to_account()
        if not acct["name"]:
            messagebox.showerror("Missing name", "Give the account a name (e.g. Business).")
            return
        if not acct["access_token"]:
            messagebox.showerror("Missing token", "Paste the access token for this account.")
            return
        existing = next((a for a in self.cfg["accounts"] if a.get("name") == acct["name"]), None)
        if existing:
            existing.update(acct)
        else:
            self.cfg["accounts"].append(acct)
        save_config(self.cfg)
        self._refresh_account_listbox()
        self._refresh_account_choices()
        self._update_status_line()
        messagebox.showinfo("Saved", f"Account '{acct['name']}' saved.")

    def on_delete_account(self):
        name = self.set_name_var.get().strip()
        if not name:
            return
        self.cfg["accounts"] = [a for a in self.cfg["accounts"] if a.get("name") != name]
        save_config(self.cfg)
        self._refresh_account_listbox()
        self._refresh_account_choices()
        self._update_status_line()
        self.on_new_account()

    def _fields_to_ai(self) -> dict:
        blocked = [x.strip() for x in self.ai_blocked_var.get().split(",") if x.strip()]
        return {
            **(self.cfg.get("ai") or {}),
            "provider": self.ai_provider_var.get(),
            "gateway_url": self.ai_gateway_url_var.get().strip(),
            "gateway_token": self.ai_gateway_token_var.get().strip(),
            "local_model": self.ai_local_model_var.get().strip(),
            "api_key": self.ai_key_var.get().strip(),
            "api_url": self.ai_api_url_var.get().strip() or "https://api.openai.com/v1/responses",
            "model": self.ai_model_var.get().strip() or "gpt-5.6-luna",
            "feed_path": self.ai_feed_path_var.get().strip() or "/api/v1/timelines/home",
            "instructions": self.ai_instructions_txt.get("1.0", "end").strip(),
            "blocked_keywords": blocked,
        }

    def on_save_ai(self, show_message=True):
        ai = self._fields_to_ai()
        if ai.get("provider") == "openai" and not ai["api_key"]:
            messagebox.showerror("Missing API key", "Enter your OpenAI API key.")
            return False
        if not ai["instructions"]:
            messagebox.showerror("Missing instructions", "Enter AI comment instructions.")
            return False
        self.cfg["ai"] = ai
        save_config(self.cfg)
        self._update_status_line()
        if show_message:
            messagebox.showinfo("Saved", "AI settings were saved locally.")
        return True

    def on_use_natural_ai_instructions(self):
        """Replace the instruction box with the improved conversational prompt."""
        self.ai_instructions_txt.delete("1.0", "end")
        self.ai_instructions_txt.insert(
            "1.0",
            ts_core.ai_commenter.DEFAULT_AI_INSTRUCTIONS,
        )
        messagebox.showinfo(
            "Instructions loaded",
            "Natural, plainspoken comment instructions were loaded. Click Save AI settings.",
        )

    def on_test_ai(self):
        ai = self._fields_to_ai()
        if ai.get("provider") == "openai" and not ai["api_key"]:
            messagebox.showerror("Missing API key", "Enter your OpenAI API key first.")
            return

        def worker():
            try:
                result = ts_core.ai_commenter.test_openai(ai)
                self.after(0, lambda: messagebox.showinfo("OpenAI connection", result))
            except requests.HTTPError as e:
                text = e.response.text[:400] if e.response is not None else str(e)
                self.after(0, lambda: messagebox.showerror("OpenAI test failed", text))
            except Exception as e:  # noqa: BLE001
                self.after(0, lambda: messagebox.showerror("OpenAI test failed", str(e)))

        threading.Thread(target=worker, daemon=True).start()

    def on_add_ai_task(self):
        if not self.on_save_ai(show_message=False):
            return

        account = self.ai_acct_var.get().strip()
        if not account:
            messagebox.showerror("No account", "Add and select a platform account first.")
            return

        start = self.ai_start_var.get().strip()
        end = self.ai_end_var.get().strip()
        try:
            start_dt = datetime.strptime(start, TIME_FMT)
            end_dt = datetime.strptime(end, TIME_FMT)
        except ValueError:
            messagebox.showerror("Bad time", 'Use format "YYYY-MM-DD HH:MM" for start and end.')
            return
        if end_dt <= start_dt:
            messagebox.showerror("Bad end time", "End time must be after the start time.")
            return

        try:
            interval = int(self.ai_interval_var.get().strip())
            jitter = int(self.ai_jitter_var.get().strip() or "0")
            comments_per_batch = int(self.ai_comments_per_batch_var.get().strip())
            post_age = int(self.ai_post_age_var.get().strip())
            max_length = int(self.ai_max_length_var.get().strip())
            scan_min = int(self.ai_scan_min_var.get().strip())
            scan_max = int(self.ai_scan_max_var.get().strip())
            if interval < 5 or jitter < 0 or not 1 <= comments_per_batch <= 20 or post_age < 1:
                raise ValueError
            if not 30 <= max_length <= 500 or not 5 <= scan_min <= scan_max <= 300:
                raise ValueError
        except ValueError:
            messagebox.showerror(
                "Bad AI task options",
                "Use positive whole numbers. The break must be at least 5 minutes, "
                "comments per batch 1-20, reply length 30-500, and random scan range 5-300.",
            )
            return

        item = {
            "id": uuid.uuid4().hex[:8],
            "type": "ai_auto_comment",
            "account": account,
            "at": start,
            "end": end,
            "interval_min": interval,
            "jitter_sec": jitter,
            "comments_per_batch": comments_per_batch,
            "post_age_hours": post_age,
            "max_length": max_length,
            "scan_min": scan_min,
            "scan_max": scan_max,
            "feed_limit": scan_max,  # backward compatibility with older commenter versions
            "verified_only": True,
            "tone": self.ai_tone_var.get().strip() or "plainspoken 50-year-old America First conservative; supportive of Trump; direct, natural, and not insulting",
            "dry_run": bool(self.ai_dry_run_var.get()),
            "count_done": 0,
            "batch_count": 0,
            "skip_count": 0,
            "status": "pending",
        }

        if self.ai_editing_id:
            old = next((x for x in self.queue if x.get("id") == self.ai_editing_id), None)
            if old is not None:
                item["id"] = old["id"]
                item["count_done"] = old.get("count_done", 0)
                item["skip_count"] = old.get("skip_count", 0)
                item["batch_count"] = old.get("batch_count", 0)
                for key in (
                    "last_checked_at", "last_action", "last_target_id", "last_reply_id",
                    "last_post_author", "last_post_text", "last_comment", "last_skip_reason",
                    "last_batch_at", "last_batch_comments", "last_batch_attempts", "last_batch_skips",
                    "last_batch_stop_reason", "last_scan_count", "last_scan_limit",
                    "last_verified_posts_seen", "last_eligible_verified_posts",
                ):
                    if key in old:
                        item[key] = old[key]
                self.queue[self.queue.index(old)] = item
            else:
                self.queue.append(item)
            log(f"Updated AI auto-comment task {item['id']}")
            self.cancel_ai_edit()
        else:
            self.queue.append(item)
            log(f"Scheduled AI auto-comment task {item['id']} for {start}")

        save_queue(self.queue)
        self.refresh_table()
        self._update_status_line()
        messagebox.showinfo(
            "AI task saved",
            "The AI task was added in DRY RUN mode." if item["dry_run"]
            else "The AI task was added in LIVE mode and can publish replies automatically.",
        )

    def cancel_ai_edit(self):
        self.ai_editing_id = None
        self.btn_add_ai.configure(text="Add AI task")
        if self.btn_cancel_ai.winfo_manager():
            self.btn_cancel_ai.pack_forget()

    def _load_ai_task_for_edit(self, item: dict):
        self.ai_editing_id = item["id"]
        self.ai_acct_var.set(item.get("account", ""))
        try:
            self.ai_start_var.set(ts_core.parse_dt(item.get("at", "")).strftime(TIME_FMT))
        except Exception:
            self.ai_start_var.set(item.get("at", ""))
        self.ai_end_var.set(item.get("end", ""))
        self.ai_interval_var.set(str(item.get("interval_min", 30)))
        self.ai_jitter_var.set(str(item.get("jitter_sec", 0)))
        self.ai_comments_per_batch_var.set(str(item.get("comments_per_batch", item.get("max_comments", 5))))
        self.ai_post_age_var.set(str(item.get("post_age_hours", 24)))
        self.ai_max_length_var.set(str(item.get("max_length", 220)))
        saved_scan_max = int(item.get("scan_max", item.get("feed_limit", 120)) or 120)
        saved_scan_min = int(item.get("scan_min", min(40, saved_scan_max)) or min(40, saved_scan_max))
        self.ai_scan_min_var.set(str(max(5, min(saved_scan_min, saved_scan_max))))
        self.ai_scan_max_var.set(str(max(5, min(300, saved_scan_max))))
        self.ai_tone_var.set(item.get("tone", "plainspoken 50-year-old America First conservative; supportive of Trump; direct, natural, and not insulting"))
        self.ai_dry_run_var.set(bool(item.get("dry_run", True)))
        self.btn_add_ai.configure(text="Save AI task changes")
        if not self.btn_cancel_ai.winfo_manager():
            self.btn_cancel_ai.pack(side="left", padx=8)
        self.nb.select(self.tab_ai)

    # ---------------- events ---------------- #
    def _hide_all_type_widgets(self):
        for w in (self.lbl_name, self.ent_name, self.lbl_text, self.txt,
                  self.import_row, self.lbl_img_head, self.img_row, self.thumb_frame,
                  self.lbl_id, self.ent_id, self.retruth_opts, self.unretruth_opts,
                  self.lbl_interval, self.interval_row, self.lbl_end, self.end_row):
            w.grid_forget()

    def _set_loop_option_visible(self, visible: bool):
        """The list-loop option applies only to recurring text posts."""
        if visible:
            if not self.chk_loop.winfo_manager():
                self.chk_loop.pack(side="left", padx=(12, 0))
        else:
            self.chk_loop.pack_forget()

    def _set_repeat_time_fields_enabled(self, enabled: bool):
        """Enable or disable the interval, random-delay and end-time inputs."""
        state = "normal" if enabled else "disabled"
        self.cbo_interval.configure(state=state)
        self.ent_jitter.configure(state=state)
        self.ent_end.configure(state=state)

    def _on_retruth_repeat_change(self):
        """Keep retruth repeat controls visible and enable them when selected."""
        if self.type_var.get() != "retruth":
            return

        self._set_loop_option_visible(False)
        self.lbl_interval.grid(row=4, column=0, sticky="w", padx=6, pady=4)
        self.interval_row.grid(row=4, column=1, columnspan=4, sticky="w", padx=6, pady=4)
        self.lbl_end.grid(row=5, column=0, sticky="w", padx=6, pady=4)
        self.end_row.grid(row=5, column=1, columnspan=4, sticky="w", padx=6, pady=4)

        repeating = bool(self.repeat_retruth_var.get())
        self._set_repeat_time_fields_enabled(repeating)

        if repeating:
            # The boost must be removed between runs before the same post can be
            # retruthed again. Keep this enabled automatically for repeat mode.
            self.auto_unretruth_var.set(True)
            self.chk_auto_unretruth.configure(state="disabled")
            self.cbo_unretruth_minutes.configure(state="normal")
            try:
                interval = int(self.interval_var.get().strip())
                remove_after = int(self.unretruth_minutes_var.get().strip())
                if remove_after >= interval:
                    self.unretruth_minutes_var.set(str(max(1, interval // 2)))
            except ValueError:
                self.unretruth_minutes_var.set("10")
            self.lbl_when.configure(text="Start time (local):")
        else:
            self.chk_auto_unretruth.configure(state="normal")
            self.cbo_unretruth_minutes.configure(state="normal")
            self.lbl_when.configure(text="When (local time):")

    def _on_unretruth_repeat_change(self):
        """Show or hide recurring controls for the Un-retruth task type."""
        if self.type_var.get() != "unretruth":
            return

        if self.repeat_unretruth_var.get():
            self._set_loop_option_visible(False)
            self._set_repeat_time_fields_enabled(True)
            self.lbl_interval.grid(row=4, column=0, sticky="w", padx=6, pady=4)
            self.interval_row.grid(row=4, column=1, columnspan=4, sticky="w", padx=6, pady=4)
            self.lbl_end.grid(row=5, column=0, sticky="w", padx=6, pady=4)
            self.end_row.grid(row=5, column=1, columnspan=4, sticky="w", padx=6, pady=4)
            self.lbl_when.configure(text="Start time (local):")
        else:
            self.lbl_interval.grid_forget()
            self.interval_row.grid_forget()
            self.lbl_end.grid_forget()
            self.end_row.grid_forget()
            self.lbl_when.configure(text="When (local time):")

    def _on_type_change(self):
        t = self.type_var.get()
        self._hide_all_type_widgets()

        if t in ("retruth", "unretruth"):
            self.lbl_id.configure(
                text="Post ID to retruth:" if t == "retruth" else "Post ID to un-retruth:")
            self.lbl_id.grid(row=2, column=0, sticky="w", padx=6, pady=4)
            self.ent_id.grid(row=2, column=1, sticky="w", padx=6, pady=4)
            if t == "retruth":
                self.retruth_opts.grid(row=3, column=1, columnspan=4, sticky="w", padx=6, pady=4)
                self._on_retruth_repeat_change()
            else:
                self.unretruth_opts.grid(row=3, column=1, columnspan=4, sticky="w", padx=6, pady=4)
                self._on_unretruth_repeat_change()
            return

        # post + recurring share text + images
        if t == "recurring":
            self.lbl_name.grid(row=1, column=0, sticky="w", padx=6, pady=4)
            self.ent_name.grid(row=1, column=1, sticky="w", padx=6, pady=4)
            self.lbl_text.configure(text="Messages (separate each\nwith a line: ---):")
            self.lbl_when.configure(text="Start time (local):")
        else:
            self.lbl_text.configure(text="Post text:")
            self.lbl_when.configure(text="When (local time):")

        self.lbl_text.grid(row=2, column=0, sticky="nw", padx=6, pady=4)
        self.txt.grid(row=2, column=1, columnspan=4, sticky="we", padx=6, pady=4)
        if t == "recurring":
            self.import_row.grid(row=3, column=1, columnspan=4, sticky="w", padx=6, pady=(0, 4))
        self.lbl_img_head.grid(row=4, column=0, sticky="w", padx=6, pady=4)
        self.img_row.grid(row=4, column=1, columnspan=4, sticky="w", padx=6, pady=4)
        self.thumb_frame.grid(row=5, column=1, columnspan=4, sticky="w", padx=6)

        if t == "recurring":
            self._set_loop_option_visible(True)
            self._set_repeat_time_fields_enabled(True)
            self.lbl_interval.grid(row=6, column=0, sticky="w", padx=6, pady=4)
            self.interval_row.grid(row=6, column=1, columnspan=4, sticky="w", padx=6, pady=4)
            self.lbl_end.grid(row=7, column=0, sticky="w", padx=6, pady=4)
            self.end_row.grid(row=7, column=1, columnspan=4, sticky="w", padx=6, pady=4)
        else:
            self._set_loop_option_visible(False)

    def on_pick_images(self):
        paths = filedialog.askopenfilenames(
            title="Choose images",
            filetypes=[("Images", "*.png *.jpg *.jpeg *.gif *.webp"), ("All files", "*.*")])
        if paths:
            self.selected_images = list(paths)
            self._update_img_label()
            self._render_thumbs()

    def on_clear_images(self):
        self.selected_images = []
        self._update_img_label()
        self._render_thumbs()

    def on_import_messages(self):
        path = filedialog.askopenfilename(
            title="Import messages",
            filetypes=[("Text/CSV/JSON", "*.txt *.csv *.json"), ("All files", "*.*")])
        if not path:
            return
        try:
            messages = parse_message_file(path)
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("Import failed", str(e))
            return
        if not messages:
            messagebox.showwarning("Nothing imported", "No messages found in that file.")
            return
        self.txt.delete("1.0", "end")
        self.txt.insert("1.0", "\n---\n".join(messages))
        self.import_var.set(f"Imported {len(messages)} messages from {Path(path).name}")

    def _update_img_label(self):
        n = len(self.selected_images)
        if n == 0:
            self.img_var.set("none")
        elif n == 1:
            self.img_var.set(Path(self.selected_images[0]).name)
        else:
            self.img_var.set(f"{n} images selected")

    def _render_thumbs(self):
        for w in self.thumb_frame.winfo_children():
            w.destroy()
        self._thumb_imgs = []
        for path in self.selected_images:
            try:
                im = Image.open(path)
                im.thumbnail(THUMB_SIZE)
                photo = ImageTk.PhotoImage(im)
            except Exception:
                continue
            self._thumb_imgs.append(photo)  # keep a reference or it vanishes
            ttk.Label(self.thumb_frame, image=photo, relief="solid",
                      borderwidth=1).pack(side="left", padx=3, pady=3)

    def on_add(self):
        when = self.when_var.get().strip()
        try:
            datetime.strptime(when, TIME_FMT)
        except ValueError:
            messagebox.showerror("Bad time", 'Use format "YYYY-MM-DD HH:MM", e.g. 2026-07-06 09:00')
            return

        t = self.type_var.get()
        extra_item = None  # optional paired item (e.g. auto un-retruth)

        if t == "post":
            text = self.txt.get("1.0", "end").strip()
            if not text:
                messagebox.showerror("Empty", "Post text is empty.")
                return
            item = {"id": uuid.uuid4().hex[:8], "type": "post", "text": text,
                    "images": list(self.selected_images), "at": when, "status": "pending"}
            self.txt.delete("1.0", "end")
            self.on_clear_images()

        elif t == "recurring":
            raw = self.txt.get("1.0", "end").strip()
            messages = [m.strip() for m in raw.split("\n---\n")]
            messages = [m for m in messages if m]
            # tolerate a "---" line with surrounding spaces too
            if len(messages) <= 1 and "---" in raw:
                messages = [m.strip() for m in raw.split("---") if m.strip()]
            if not messages:
                messagebox.showerror("Empty", "Enter at least one message.")
                return
            try:
                interval = int(self.interval_var.get().strip())
                if interval < 1:
                    raise ValueError
            except ValueError:
                messagebox.showerror("Bad interval", "Repeat interval must be a whole number of minutes.")
                return
            end = self.end_var.get().strip()
            try:
                end_dt = datetime.strptime(end, TIME_FMT)
            except ValueError:
                messagebox.showerror("Bad end time", 'Use "YYYY-MM-DD HH:MM" for the end time.')
                return
            if end_dt <= datetime.strptime(when, TIME_FMT):
                messagebox.showerror("Bad end time", "End time must be after the start time.")
                return
            if len(messages) == 1 and interval < 30:
                if not messagebox.askyesno(
                        "Duplicate content warning",
                        "You have only ONE message repeating every "
                        f"{interval} minutes. Posting identical content this often "
                        "looks like spam and can get your account flagged or banned.\n\n"
                        "Recommended: add several different messages (separated by a line "
                        "with ---) so each post is unique.\n\nSchedule it anyway?"):
                    return
            try:
                jitter = int(self.jitter_var.get().strip() or "0")
                if jitter < 0:
                    raise ValueError
            except ValueError:
                messagebox.showerror("Bad delay", "Random delay must be a whole number of seconds (0 = off).")
                return
            item = {"id": uuid.uuid4().hex[:8], "type": "recurring_post",
                    "name": self.name_var.get().strip() or "campaign",
                    "messages": messages, "images": list(self.selected_images),
                    "interval_min": interval, "jitter_sec": jitter,
                    "loop": bool(self.loop_var.get()),
                    "at": when, "end": end,
                    "next_index": 0, "count_done": 0, "status": "pending"}
            self.txt.delete("1.0", "end")
            self.on_clear_images()

        elif t == "unretruth":
            sid = self.id_var.get().strip()
            if not sid:
                messagebox.showerror("Empty", "Enter the post ID to un-retruth.")
                return

            if self.repeat_unretruth_var.get():
                try:
                    interval = int(self.interval_var.get().strip())
                    if interval < 1:
                        raise ValueError
                except ValueError:
                    messagebox.showerror(
                        "Bad interval",
                        "Repeat interval must be a positive whole number of minutes.",
                    )
                    return

                end = self.end_var.get().strip()
                try:
                    end_dt = datetime.strptime(end, TIME_FMT)
                except ValueError:
                    messagebox.showerror(
                        "Bad end time",
                        'Use "YYYY-MM-DD HH:MM" for the end time.',
                    )
                    return
                if end_dt <= datetime.strptime(when, TIME_FMT):
                    messagebox.showerror(
                        "Bad end time",
                        "End time must be after the start time.",
                    )
                    return

                try:
                    jitter = int(self.jitter_var.get().strip() or "0")
                    if jitter < 0:
                        raise ValueError
                except ValueError:
                    messagebox.showerror(
                        "Bad delay",
                        "Random delay must be a whole number of seconds (0 = off).",
                    )
                    return

                item = {
                    "id": uuid.uuid4().hex[:8],
                    "type": "recurring_unretruth",
                    "status_id": sid,
                    "interval_min": interval,
                    "jitter_sec": jitter,
                    "at": when,
                    "end": end,
                    "count_done": 0,
                    "status": "pending",
                }
            else:
                item = {
                    "id": uuid.uuid4().hex[:8],
                    "type": "unretruth",
                    "status_id": sid,
                    "at": when,
                    "status": "pending",
                }
            self.id_var.set("")

        else:  # retruth
            sid = self.id_var.get().strip()
            if not sid:
                messagebox.showerror("Empty", "Enter the post ID to retruth.")
                return

            auto_minutes = 0
            if self.auto_unretruth_var.get():
                try:
                    auto_minutes = int(self.unretruth_minutes_var.get().strip())
                    if auto_minutes <= 0:
                        raise ValueError
                except ValueError:
                    messagebox.showerror(
                        "Bad minutes",
                        "Remove-after minutes must be a positive whole number.",
                    )
                    return

            if self.repeat_retruth_var.get():
                try:
                    interval = int(self.interval_var.get().strip())
                    if interval < 1:
                        raise ValueError
                except ValueError:
                    messagebox.showerror(
                        "Bad interval",
                        "Repeat interval must be a positive whole number of minutes.",
                    )
                    return

                end = self.end_var.get().strip()
                try:
                    end_dt = datetime.strptime(end, TIME_FMT)
                except ValueError:
                    messagebox.showerror(
                        "Bad end time",
                        'Use "YYYY-MM-DD HH:MM" for the end time.',
                    )
                    return
                if end_dt <= datetime.strptime(when, TIME_FMT):
                    messagebox.showerror(
                        "Bad end time",
                        "End time must be after the start time.",
                    )
                    return

                try:
                    jitter = int(self.jitter_var.get().strip() or "0")
                    if jitter < 0:
                        raise ValueError
                except ValueError:
                    messagebox.showerror(
                        "Bad delay",
                        "Random delay must be a whole number of seconds (0 = off).",
                    )
                    return

                if auto_minutes and auto_minutes >= interval:
                    messagebox.showerror(
                        "Remove time is too late",
                        "For a repeating retruth, it must be removed before the next "
                        "retruth. Choose fewer remove-after minutes than the repeat "
                        "interval.",
                    )
                    return

                item = {
                    "id": uuid.uuid4().hex[:8],
                    "type": "recurring_retruth",
                    "status_id": sid,
                    "interval_min": interval,
                    "jitter_sec": jitter,
                    "auto_unretruth_after_min": auto_minutes,
                    "at": when,
                    "end": end,
                    "count_done": 0,
                    "status": "pending",
                }
            else:
                item = {
                    "id": uuid.uuid4().hex[:8],
                    "type": "retruth",
                    "status_id": sid,
                    "at": when,
                    "status": "pending",
                }
                if auto_minutes:
                    un_when = (datetime.strptime(when, TIME_FMT)
                               + timedelta(minutes=auto_minutes)).strftime(TIME_FMT)
                    extra_item = {
                        "id": uuid.uuid4().hex[:8],
                        "type": "unretruth",
                        "status_id": sid,
                        "at": un_when,
                        "status": "pending",
                    }
            self.id_var.set("")

        acct_name = self.acct_var.get().strip()
        if not acct_name:
            messagebox.showerror("No account", "Add an account in the Settings tab, then pick it in 'Post as'.")
            return
        item["account"] = acct_name
        if extra_item is not None:
            extra_item["account"] = acct_name

        if self.editing_id:
            # replace the item being edited, keeping its id and progress counters
            old = next((i for i in self.queue if i["id"] == self.editing_id), None)
            if old is not None:
                item["id"] = old["id"]
                if item["type"] == "recurring_post" and old.get("type") == "recurring_post":
                    item["next_index"] = old.get("next_index", 0)
                    item["count_done"] = old.get("count_done", 0)
                if (item["type"] == "recurring_retruth"
                        and old.get("type") == "recurring_retruth"):
                    item["count_done"] = old.get("count_done", 0)
                    for key in ("last_retruthed_at", "last_remote_id"):
                        if key in old:
                            item[key] = old[key]
                if (item["type"] == "recurring_unretruth"
                        and old.get("type") == "recurring_unretruth"):
                    item["count_done"] = old.get("count_done", 0)
                    for key in ("last_unretruthed_at", "last_remote_id"):
                        if key in old:
                            item[key] = old[key]
                idx = self.queue.index(old)
                self.queue[idx] = item
            else:
                self.queue.append(item)
            log(f"Updated {item['type']} {item['id']}")
            self.cancel_edit()
        else:
            self.queue.append(item)
            log(f"Scheduled {item['type']} for {when}")
            if extra_item is not None:
                self.queue.append(extra_item)
                log(f"Scheduled paired {extra_item['type']} for {extra_item['at']}")

        save_queue(self.queue)
        self.refresh_table()

    def on_remove(self):
        sel = self.tree.selection()
        if not sel:
            return
        if len(sel) > 1 and not messagebox.askyesno(
                "Remove", f"Remove {len(sel)} selected item(s)? This cannot be undone."):
            return
        sel_set = set(sel)
        if self.editing_id in sel_set:
            self.cancel_edit()
        if self.ai_editing_id in sel_set:
            self.cancel_ai_edit()
        self.queue = [i for i in self.queue if i["id"] not in sel_set]
        save_queue(self.queue)
        self.refresh_table()
        self._update_status_line()

    def _selected_item(self):
        """Return the single selected item, or None (used by edit/preview)."""
        sel = self.tree.selection()
        if len(sel) != 1:
            return None
        return next((i for i in self.queue if i["id"] == sel[0]), None)

    def on_edit_selected(self):
        item = self._selected_item()
        if not item:
            messagebox.showinfo("Edit", "Select exactly one item in the list to edit.")
            return

        if item.get("type") == "ai_auto_comment":
            self._load_ai_task_for_edit(item)
            return

        # load its "when" as minute-precision text
        try:
            when_txt = ts_core.parse_dt(item["at"]).strftime(TIME_FMT)
        except Exception:
            when_txt = item.get("at", "")
        self.when_var.set(when_txt)

        # restore the account it posts as (if that account still exists)
        acct_name = item.get("account", "")
        names = [a.get("name") for a in self.cfg.get("accounts", [])]
        if acct_name in names:
            self.acct_var.set(acct_name)

        # images (shared by post + recurring)
        self.selected_images = list(item.get("images", []))
        self._update_img_label()
        self._render_thumbs()

        typ = item["type"]
        if typ in ("retruth", "recurring_retruth"):
            self.repeat_unretruth_var.set(False)
            self.type_var.set("retruth")
            self.repeat_retruth_var.set(typ == "recurring_retruth")
            self.auto_unretruth_var.set(
                bool(item.get("auto_unretruth_after_min", 0))
            )
            if item.get("auto_unretruth_after_min", 0):
                self.unretruth_minutes_var.set(
                    str(item.get("auto_unretruth_after_min"))
                )
            self._on_type_change()
            self.id_var.set(item.get("status_id", ""))
            if typ == "recurring_retruth":
                self.interval_var.set(str(item.get("interval_min", 15)))
                self.jitter_var.set(str(item.get("jitter_sec", 0)))
                self.end_var.set(item.get("end", ""))
        elif typ in ("unretruth", "recurring_unretruth"):
            self.repeat_retruth_var.set(False)
            self.auto_unretruth_var.set(False)
            self.type_var.set("unretruth")
            self.repeat_unretruth_var.set(typ == "recurring_unretruth")
            self._on_type_change()
            self.id_var.set(item.get("status_id", ""))
            if typ == "recurring_unretruth":
                self.interval_var.set(str(item.get("interval_min", 15)))
                self.jitter_var.set(str(item.get("jitter_sec", 0)))
                self.end_var.set(item.get("end", ""))
        elif typ == "recurring_post":
            self.repeat_retruth_var.set(False)
            self.auto_unretruth_var.set(False)
            self.repeat_unretruth_var.set(False)
            self.type_var.set("recurring")
            self._on_type_change()
            self.name_var.set(item.get("name", ""))
            self.txt.delete("1.0", "end")
            self.txt.insert("1.0", "\n---\n".join(item.get("messages", [])))
            self.interval_var.set(str(item.get("interval_min", 15)))
            self.jitter_var.set(str(item.get("jitter_sec", 0)))
            self.loop_var.set(bool(item.get("loop", True)))
            self.end_var.set(item.get("end", ""))
            self.import_var.set(f"{len(item.get('messages', []))} messages loaded for editing")
        else:  # post
            self.repeat_retruth_var.set(False)
            self.auto_unretruth_var.set(False)
            self.repeat_unretruth_var.set(False)
            self.type_var.set("post")
            self._on_type_change()
            self.txt.delete("1.0", "end")
            self.txt.insert("1.0", item.get("text", ""))

        self.editing_id = item["id"]
        self.btn_add.configure(text="Save changes")
        self.btn_cancel_edit.grid(row=9, column=2, sticky="w", padx=6, pady=8)

    def cancel_edit(self):
        self.editing_id = None
        self.btn_add.configure(text="Add to schedule")
        self.btn_cancel_edit.grid_forget()
        self.txt.delete("1.0", "end")
        self.name_var.set("")
        self.id_var.set("")
        self.import_var.set("")
        self.repeat_retruth_var.set(False)
        self.auto_unretruth_var.set(False)
        self.repeat_unretruth_var.set(False)
        self.on_clear_images()
        self._on_type_change()

    def on_preview_selected(self):
        item = self._selected_item()
        if not item:
            messagebox.showinfo("Preview", "Select exactly one item in the list to preview.")
            return

        win = tk.Toplevel(self)
        win.title("Preview")
        win.geometry("560x460")
        header = self._preview_header(item)
        ttk.Label(win, text=header, justify="left").pack(anchor="w", padx=10, pady=(10, 4))

        body = tk.Text(win, wrap="word")
        body.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        if item["type"] == "ai_auto_comment":
            body.insert(
                "end",
                f"Last selected post: {item.get('last_target_id', '(none yet)')}\n"
                f"Author: verified @{item.get('last_post_author', '?')}\n"
                f"Last scan: {item.get('last_scan_count', 0)} posts; "
                f"verified seen: {item.get('last_verified_posts_seen', 0)}; "
                f"eligible verified: {item.get('last_eligible_verified_posts', 0)}\n\n"
                f"Post text:\n{item.get('last_post_text', '')}\n\n"
                f"Generated reply:\n{item.get('last_comment', '')}\n\n"
                f"Last skip reason: {item.get('last_skip_reason', '')}",
            )
        elif item["type"] == "recurring_post":
            msgs = item.get("messages", [])
            for i, m in enumerate(msgs, 1):
                marker = "  <-- next" if (i - 1) == item.get("next_index", 0) % max(len(msgs), 1) else ""
                body.insert("end", f"[{i}/{len(msgs)}]{marker}\n{m}\n\n")
        elif item["type"] == "recurring_retruth":
            body.insert(
                "end",
                "Repeated retruth request for post id: "
                f"{item.get('status_id','')}\n\n"
                f"Runs completed: {item.get('count_done', 0)}\n"
                f"Remove each retruth after: "
                f"{item.get('auto_unretruth_after_min', 0) or 'off'}",
            )
        elif item["type"] == "retruth":
            body.insert("end", f"Retruth of post id: {item.get('status_id','')}")
        elif item["type"] == "recurring_unretruth":
            body.insert(
                "end",
                "Repeated un-retruth (remove boost) request for post id: "
                f"{item.get('status_id','')}\n\n"
                f"Runs completed: {item.get('count_done', 0)}",
            )
        elif item["type"] == "unretruth":
            body.insert("end", f"Un-retruth (remove boost) of post id: {item.get('status_id','')}")
        else:
            body.insert("end", item.get("text", ""))
        body.configure(state="disabled")
        ttk.Button(win, text="Close", command=win.destroy).pack(pady=(0, 10))

    def _preview_header(self, item):
        typ = item["type"]
        if typ == "ai_auto_comment":
            mode = "DRY RUN - no replies published" if item.get("dry_run", True) else "LIVE publishing"
            return (
                f"AI Auto Comment ({mode})\n"
                f"Targets: verified accounts only\n"
                f"Random scan: {item.get('scan_min', min(40, item.get('feed_limit', 120)))}-"
                f"{item.get('scan_max', item.get('feed_limit', 120))} posts per attempt\n"
                f"Comments per batch: {item.get('comments_per_batch', item.get('max_comments', '?'))}\n"
                f"Break after each batch: {item.get('interval_min','?')} min "
                f"(+ up to {item.get('jitter_sec',0)}s random)\n"
                f"Next batch: {item.get('at','?')}   Ends: {item.get('end','?')}\n"
                f"Batches run: {item.get('batch_count',0)}   Total comments: {item.get('count_done',0)}   "
                f"Skipped attempts: {item.get('skip_count',0)}\n"
                f"Last batch: {item.get('last_batch_comments',0)} comments in "
                f"{item.get('last_batch_attempts',0)} attempts   Status: {item.get('status','')}"
                + (
                    f"\nLast batch note: {item.get('last_batch_stop_reason')}"
                    if item.get("last_batch_stop_reason") else ""
                )
            )
        if typ == "recurring_post":
            return (f"Campaign: {item.get('name','(unnamed)')}\n"
                    f"Repeat: every {item.get('interval_min','?')} min"
                    f" (+ up to {item.get('jitter_sec',0)}s random)\n"
                    f"Loop when finished: {'yes' if item.get('loop', True) else 'no'}\n"
                    f"Next post: {item.get('at','?')}   Ends: {item.get('end','?')}\n"
                    f"Posted so far: {item.get('count_done',0)}   "
                    f"Images: {len(item.get('images', []))}")
        if typ == "recurring_retruth":
            auto_min = item.get("auto_unretruth_after_min", 0) or 0
            auto_txt = f"{auto_min} min" if auto_min else "off"
            return (
                f"Recurring retruth\n"
                f"Repeat: every {item.get('interval_min','?')} min"
                f" (+ up to {item.get('jitter_sec',0)}s random)\n"
                f"Remove each retruth after: {auto_txt}\n"
                f"Next run: {item.get('at','?')}   Ends: {item.get('end','?')}\n"
                f"Runs completed: {item.get('count_done',0)}   "
                f"Status: {item.get('status','')}"
            )
        if typ == "recurring_unretruth":
            return (
                f"Recurring un-retruth\n"
                f"Repeat: every {item.get('interval_min','?')} min"
                f" (+ up to {item.get('jitter_sec',0)}s random)\n"
                f"Next run: {item.get('at','?')}   Ends: {item.get('end','?')}\n"
                f"Runs completed: {item.get('count_done',0)}   "
                f"Status: {item.get('status','')}"
            )
        if typ == "retruth":
            return f"Retruth   When: {item.get('at','?')}   Status: {item.get('status','')}"
        if typ == "unretruth":
            return f"Un-retruth   When: {item.get('at','?')}   Status: {item.get('status','')}"
        return (f"Single post   When: {item.get('at','?')}   "
                f"Images: {len(item.get('images', []))}   Status: {item.get('status','')}")

    def on_test_token(self):
        acct = self._fields_to_account()
        if not acct["access_token"]:
            messagebox.showerror("No token", "Paste the access token first.")
            return
        try:
            who = verify_token(acct)
            messagebox.showinfo("Token OK", f"Logged in as @{who.get('username','?')}")
        except requests.HTTPError as e:
            messagebox.showerror("Token failed", f"{e.response.status_code}: {e.response.text[:200]}")
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("Token failed", str(e))

    def on_run_now(self):
        threading.Thread(target=self._process_due, args=(True,), daemon=True).start()

    # ---------------- table ---------------- #
    def _display_row(self, item: dict) -> dict:
        """Build the five column values shown for one queue item."""
        typ = item["type"]
        if typ == "post":
            detail = item.get("text", "")[:80]
            nimg = len(item.get("images", []))
            if nimg:
                detail = f"[{nimg} img] " + detail
            typ_label = "post"
        elif typ == "ai_auto_comment":
            mode = "dry" if item.get("dry_run", True) else "live"
            detail = (
                f"{mode}, verified only, scan "
                f"{item.get('scan_min', min(40, item.get('feed_limit', 120)))}-"
                f"{item.get('scan_max', item.get('feed_limit', 120))}, "
                f"{item.get('comments_per_batch', item.get('max_comments', '?'))}/batch, "
                f"break {item.get('interval_min','?')}m (+{item.get('jitter_sec',0)}s), "
                f"batches {item.get('batch_count',0)}, total comments {item.get('count_done',0)}, "
                f"skips {item.get('skip_count',0)}, ends {item.get('end','?')}"
            )
            typ_label = "AI comment"
        elif typ == "recurring_post":
            n = len(item.get("messages", []))
            loopflag = "loop" if item.get("loop", True) else "once"
            detail = (f'"{item.get("name","campaign")}" - every {item.get("interval_min","?")}m'
                      f'(+{item.get("jitter_sec",0)}s), {n} msg(s) [{loopflag}], '
                      f'posted {item.get("count_done",0)}, ends {item.get("end","?")}')
            typ_label = "recurring"
        elif typ == "recurring_retruth":
            auto_min = item.get("auto_unretruth_after_min", 0) or 0
            auto_txt = f", remove after {auto_min}m" if auto_min else ""
            source_prefix = ""
            if item.get("auto_retruth"):
                category = str(item.get("auto_source_category") or "").strip()
                preview = str(item.get("auto_source_preview") or "").strip()
                score = item.get("ai_priority_score")
                if score is not None:
                    flags = []
                    if item.get("ai_priority_critical"):
                        critical_type = str(item.get("ai_priority_critical_type") or "").upper()
                        flags.append("CRITICAL" + (":" + critical_type if critical_type else ""))
                    if item.get("ai_priority_breaking"):
                        flags.append("BREAKING")
                    if item.get("ai_priority_trump"):
                        flags.append("TRUMP")
                    flag_txt = " " + "/".join(flags) if flags else ""
                    source_prefix += f"[P{score}{flag_txt}] "
                if category:
                    source_prefix += f"[{category}] "
                if preview:
                    source_prefix += preview[:70] + " | "
            detail = (
                f"{source_prefix}id {item.get('status_id','')} - every "
                f"{item.get('interval_min','?')}m (+{item.get('jitter_sec',0)}s)"
                f"{auto_txt}, ran {item.get('count_done',0)}, "
                f"ends {item.get('end','?')}"
            )
            typ_label = "repeat RT"
        elif typ == "recurring_unretruth":
            detail = (
                f"id {item.get('status_id','')} - every "
                f"{item.get('interval_min','?')}m (+{item.get('jitter_sec',0)}s), "
                f"ran {item.get('count_done',0)}, ends {item.get('end','?')}"
            )
            typ_label = "repeat un-RT"
        elif typ == "unretruth":
            detail = f"un-retruth id {item.get('status_id','')}"
            typ_label = "un-retruth"
        else:
            detail = f"id {item.get('status_id','')}"
            typ_label = "retruth"
        if item.get("status") == "ranked_out":
            detail = f"RANKED OUT: {item.get('ai_ranked_out_reason','lower score than retained stories')[:140]}"
        elif item.get("status") == "expired":
            detail = f"EXPIRED: {item.get('ai_ranked_out_reason','absolute ranked-story age reached')[:140]}"
        elif item.get("status") == "error":
            detail = f"ERROR: {item.get('error','')[:70]}"
        return {
            "when": item.get("at", ""),
            "type": typ_label,
            "account": item.get("account", ""),
            "status": item.get("status", ""),
            "detail": detail,
        }

    def _row_passes_filter(self, row: dict) -> bool:
        status_f = self.filter_status_var.get()
        if status_f != "All" and row["status"] != status_f:
            return False
        type_f = self.filter_type_var.get()
        if type_f != "All" and row["type"] != type_f:
            return False
        needle = self.filter_text_var.get().strip().lower()
        if needle:
            hay = " ".join(str(row[k]) for k in ("when", "type", "account", "status", "detail")).lower()
            if needle not in hay:
                return False
        return True

    def refresh_table(self):
        for row in self.tree.get_children():
            self.tree.delete(row)

        rows = [(item, self._display_row(item)) for item in self.queue]
        rows = [(item, r) for item, r in rows if self._row_passes_filter(r)]

        sort_key = self._sort_col or "when"
        rows.sort(key=lambda pair: str(pair[1].get(sort_key, "")).lower(),
                  reverse=self._sort_reverse)

        for item, r in rows:
            status = r["status"]
            tag = status if status in ("done", "ranked_out", "expired", "error", "pending") else ""
            self.tree.insert("", "end", iid=item["id"], tags=(tag,),
                             values=(r["when"], r["type"], r["account"], status, r["detail"]))

        total = len(self.queue)
        shown = len(rows)
        self._table_count_var.set(
            f"Showing {shown} of {total}" if shown != total else f"{total} item(s)")

    def _sort_by(self, col: str):
        if self._sort_col == col:
            self._sort_reverse = not self._sort_reverse
        else:
            self._sort_col = col
            self._sort_reverse = False
        # show a small arrow on the active column
        for c in ("when", "type", "account", "status", "detail"):
            arrow = ""
            if c == self._sort_col:
                arrow = "  v" if self._sort_reverse else "  ^"
            self.tree.heading(c, text=c.capitalize() + arrow)
        self.refresh_table()

    def _clear_filters(self):
        self.filter_text_var.set("")
        self.filter_status_var.set("All")
        self.filter_type_var.set("All")

    def _on_tree_double_click(self, event):
        # Only treat double-clicks on data rows as "edit"; ignore headers/separators.
        if self.tree.identify_region(event.x, event.y) != "cell":
            return
        self.on_edit_selected()

    def on_duplicate_selected(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("Duplicate", "Select one or more items in the list first.")
            return
        sel_set = set(sel)
        copies = []
        for item in self.queue:
            if item["id"] not in sel_set:
                continue
            clone = json.loads(json.dumps(item))  # deep copy
            clone["id"] = uuid.uuid4().hex[:8]
            clone["status"] = "pending"
            # reset per-run progress so the copy starts fresh
            for k in ("count_done", "batch_count", "skip_count", "next_index",
                      "posted_at", "remote_id", "last_posted_at", "last_remote_id"):
                clone.pop(k, None)
            copies.append(clone)
        if not copies:
            return
        self.queue.extend(copies)
        save_queue(self.queue)
        self.refresh_table()
        self._update_status_line()
        messagebox.showinfo("Duplicated", f"Created {len(copies)} copy/copies (status: pending).")

    def _update_status_line(self):
        n_acct = len([a for a in self.cfg.get("accounts", []) if a.get("access_token")])
        pending = sum(1 for i in self.queue if i.get("status") == "pending")
        ai_cfg = self.cfg.get("ai") or {}
        ai_ready = "configured" if ai_cfg.get("gateway_token" if ai_cfg.get("provider", "ollama") == "ollama" else "api_key") else "not configured"
        license_text = license_client.license_summary(getattr(self, "license_status", None))
        net = coordinator_client.settings_with_defaults(self.cfg)
        if net.get("enabled"):
            network_text = "connected" if net.get("last_server_seen") and not net.get("last_server_error") else "enabled"
            if not net.get("server_account_enabled", True):
                network_text = "ADMIN DISABLED"
        else:
            network_text = "off"
        self.status_var.set(f"  License: {license_text}   |   Network: {network_text}   |   Accounts: {n_acct}   |   AI: {ai_ready}   |   "
                            f"Pending items: {pending}   |   Checks every {CHECK_EVERY_SECONDS}s while open.")

    # ---------------- license ---------------- #
    def on_license_info(self):
        status = license_client.validate_installed_license()
        claims = status.claims or {}
        if not status.valid:
            messagebox.showerror("License", status.reason, parent=self)
            return
        expiry = claims.get("expires_at") or "Perpetual"
        text = (
            f"Status: Valid\n"
            f"Customer: {claims.get('customer') or '-'}\n"
            f"Device ID: {license_client.machine_id()}\n"
            f"License ID: {claims.get('license_id') or '-'}\n"
            f"Expires: {expiry}"
        )
        messagebox.showinfo("License information", text, parent=self)

    def on_replace_license(self):
        try:
            if license_client.LICENSE_PATH.exists():
                license_client.LICENSE_PATH.unlink()
        except Exception as exc:
            messagebox.showerror("License", f"Could not remove the current license: {exc}", parent=self)
            return
        status = license_client.ensure_license_gui(self)
        if not status or not status.valid:
            messagebox.showerror("License required", "No valid license is installed. The scheduler will close.", parent=self)
            self.on_close()
            return
        self.license_status = status
        self._update_status_line()

    def _license_runtime_valid(self):
        status = license_client.validate_installed_license()
        if status.valid:
            self.license_status = status
            return True
        log(f"license invalid during runtime: {status.reason}")
        self.after(0, lambda: self._license_runtime_failed(status.reason))
        return False

    def _license_runtime_failed(self, reason):
        if self._stop.is_set():
            return
        self._stop.set()
        messagebox.showerror(
            "License required",
            f"The scheduler has stopped because the license is not valid.\n\n{reason}",
            parent=self,
        )
        self.on_close()

    # ---------------- publishing ---------------- #
    def _process_due(self, manual=False):
        if not self._license_runtime_valid():
            return
        if not has_any_account(self.cfg):
            if manual:
                self.after(0, lambda: messagebox.showerror(
                    "No account", "Add at least one account in the Settings tab first."))
            return

        changed = process_due(self.cfg, self.queue)
        if changed:
            save_queue(self.queue)
            self.after(0, self.refresh_table)
        self.after(0, self._update_status_line)
        if manual:
            self.after(0, lambda: messagebox.showinfo("Done", "Checked and published anything due."))

    def _worker_loop(self):
        while not self._stop.is_set():
            if not self._license_runtime_valid():
                break
            try:
                self._maybe_network_heartbeat()
            except Exception as e:  # noqa: BLE001
                log(f"network heartbeat error: {e}")
            try:
                self._process_due(manual=False)
            except Exception as e:  # noqa: BLE001
                log(f"worker error: {e}")
            try:
                self._maybe_auto_engagement()
            except Exception as e:  # noqa: BLE001
                log(f"engagement auto-refresh error: {e}")
            try:
                self._maybe_engager_followup()
            except Exception as e:  # noqa: BLE001
                log(f"engager follow-up auto error: {e}")
            try:
                self._maybe_rss_autopost()
            except Exception as e:  # noqa: BLE001
                log(f"rss auto-post auto error: {e}")
            try:
                self._maybe_ai_daily_posts()
            except Exception as e:  # noqa: BLE001
                log(f"AI Daily Posts auto error: {e}")
            try:
                self._maybe_auto_retruth()
            except Exception as e:  # noqa: BLE001
                log(f"auto-retruth source error: {e}")
            self._stop.wait(CHECK_EVERY_SECONDS)

    def _maybe_network_heartbeat(self):
        """Keep this worker centrally manageable even when Auto Retruth is off."""
        if not coordinator_client.is_enabled(self.cfg):
            return
        if not coordinator_client.heartbeat_due(self.cfg):
            return
        result = ts_core.network_heartbeat(self.cfg, self.queue, force=False)
        self.after(0, self._update_status_line)
        if result.get("ok"):
            net = coordinator_client.settings_with_defaults(self.cfg)
            if hasattr(self, "net_status_var"):
                self.after(0, lambda: self.net_status_var.set(
                    f"CONNECTED | Account {coordinator_client.resolve_account_name(self.cfg)} | "
                    f"Server enabled={result.get('account_enabled', True)} | {net.get('last_server_seen')}"
                ))
        elif hasattr(self, "net_status_var"):
            self.after(0, lambda: self.net_status_var.set(
                f"FAILED: {result.get('error') or 'Unknown coordinator error'}"
            ))

    def _maybe_auto_engagement(self):
        """Once a day, refresh engagement in the background (read-only)."""
        if not ts_core.engagement_auto_due(self.cfg):
            return
        if not self._eng_lock.acquire(blocking=False):
            return  # a manual or previous auto scan is still running

        def worker():
            try:
                self.after(0, lambda: self.eng_status_var.set("Daily auto-refresh running..."))
                results = ts_core.run_engagement_auto_if_due(self.cfg, force=True)
                if results:
                    self.after(0, self._eng_after_auto)
            except Exception as e:  # noqa: BLE001
                log(f"engagement auto-refresh error: {e}")
            finally:
                self._eng_lock.release()

        threading.Thread(target=worker, daemon=True).start()

    def _maybe_engager_followup(self):
        """Run the opt-in follow/follow-back workflow at its configured interval."""
        if not coordinator_client.worker_allowed(self.cfg):
            return
        if not ts_core.engagement_followup_due(self.cfg):
            return
        if not self._followup_lock.acquire(blocking=False):
            return

        def worker():
            try:
                self.after(0, lambda: self.follow_status_var.set(
                    "Automatic engager follow-up running..."))
                results = ts_core.run_engagement_followup_if_due(self.cfg, force=True)
                self.after(0, lambda r=results: self._followup_after_auto(r))
            except Exception as e:  # noqa: BLE001
                log(f"engager follow-up auto error: {e}")
                self.after(0, lambda: self.follow_status_var.set(
                    f"Automatic follow-up failed: {e}"))
            finally:
                self._followup_lock.release()

        threading.Thread(target=worker, daemon=True).start()

    def _maybe_rss_autopost(self):
        """Post new website RSS articles to Truth Social at the configured interval.

        Runs in the background like the other workflows. Disabled + dry-run by
        default; the first enabled run only seeds (posts nothing). Enable it in
        config.json under "rss_autopost".
        """
        if not coordinator_client.worker_allowed(self.cfg):
            return
        if not ts_core.rss_autopost_due(self.cfg):
            return
        lock = getattr(self, "_rss_lock", None)
        if lock is None:
            lock = self._rss_lock = threading.Lock()
        if not lock.acquire(blocking=False):
            return  # a previous auto run is still going

        def worker():
            try:
                ts_core.run_rss_autopost_if_due(self.cfg, force=True)
            except Exception as e:  # noqa: BLE001
                log(f"rss auto-post error: {e}")
            finally:
                lock.release()

        threading.Thread(target=worker, daemon=True).start()

    def _maybe_ai_daily_posts(self):
        """Generate/publish one website-news AI post when the daily clock is due."""
        if not coordinator_client.worker_allowed(self.cfg):
            return
        if not ts_core.ai_daily_posts_due(self.cfg):
            return
        if not self._ai_daily_lock.acquire(blocking=False):
            return

        def worker():
            try:
                result = ts_core.run_ai_daily_posts_if_due(self.cfg, force=False)
                if result:
                    self.after(0, lambda r=result: self._ai_daily_show_result(r, automatic=True))
            except Exception as e:  # noqa: BLE001
                log(f"AI Daily Posts auto error: {e}")
                if hasattr(self, "ai_daily_status_var"):
                    self.after(0, lambda: self.ai_daily_status_var.set(f"Automatic AI Daily Post failed: {e}"))
            finally:
                self._ai_daily_lock.release()

        threading.Thread(target=worker, daemon=True).start()

    def _maybe_auto_retruth(self):
        """Discover new source-account posts and safely rebuild the ranked queue."""
        if not coordinator_client.worker_allowed(self.cfg):
            return
        if not ts_core.auto_retruth_due(self.cfg):
            return
        if not self._auto_retruth_lock.acquire(blocking=False):
            return
        try:
            result = ts_core.run_auto_retruth_if_due(self.cfg, self.queue, force=True)
            if result:
                text = self._auto_retruth_result_text(result)
                last_scan = ts_core.auto_retruth_settings(self.cfg).get("last_run") or "not yet"
                self.after(0, lambda t=text: self.auto_rt_status_var.set(t))
                self.after(0, lambda v=last_scan: self.auto_rt_last_scan_var.set(
                    f"Last Auto Retruth scan: {v}"
                ))
                if result.get("scheduled") or result.get("ranked_dropped") or (result.get("ai_reshuffle") or {}).get("moved"):
                    self.after(0, self.refresh_table)
                    self.after(0, self._update_status_line)
        finally:
            self._auto_retruth_lock.release()

    def _followup_after_auto(self, results):
        follow_n = sum(len((r or {}).get("follows") or []) for r in results.values())
        msg_n = sum(len((r or {}).get("messages") or []) for r in results.values())
        errors = [name for name, r in results.items() if (r or {}).get("action") == "error"]
        mode = "dry-run preview" if ts_core.engagement_followup_settings(self.cfg).get("dry_run", True) else "live"
        text = f"Automatic follow-up {mode}: {follow_n} follow(s), {msg_n} message(s)."
        if errors:
            text += " Errors: " + ", ".join(errors)
        self.follow_status_var.set(text)

    def _eng_after_auto(self):
        self._eng_load_initial()
        self._update_engagement_auto_info()

    def on_close(self):
        self._stop.set()
        try:
            self._instance_lock.release()
        finally:
            self.destroy()


if __name__ == "__main__":
    App().mainloop()
