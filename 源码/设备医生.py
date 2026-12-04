#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OrbbecCap 设备医生 - 图形界面。"""
import argparse
import json
import os
import re
import subprocess
import sys
import threading
import traceback
from datetime import datetime

import tkinter as tk
from tkinter import messagebox, ttk

import doctor_core as core

APP = "OrbbecCap 设备医生"
VERSION = "1.0"
HERE = os.path.dirname(os.path.abspath(sys.argv[0])) if getattr(sys, "frozen", False) \
    else os.path.dirname(os.path.abspath(__file__))

BG = "#0b1020"
CARD = "#141c2e"
CARD2 = "#101828"
LINE = "#243049"
TXT = "#e6edf7"
DIM = "#93a4bf"
ACCENT = "#22d3ee"
GREEN = "#22c55e"
AMBER = "#f59e0b"
RED = "#ef4444"
PURPLE = "#a78bfa"
FONT = "Microsoft YaHei UI"

SEV_BG = {core.SEV_BLOCKER: RED, core.SEV_WARN: AMBER, core.SEV_INFO: "#38bdf8"}


def score_color(s):
    if s >= 90:
        return GREEN
    if s >= 70:
        return AMBER
    return RED


class ScrollFrame(tk.Frame):
    def __init__(self, master, bg=CARD2, **kw):
        super().__init__(master, bg=bg, **kw)
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0)
        self.vsb = tk.Scrollbar(self, orient="vertical", command=self.canvas.yview,
                                bg=bg, troughcolor=bg, activebackground=LINE,
                                highlightthickness=0, bd=0, width=10)
        self.inner = tk.Frame(self.canvas, bg=bg)
        self.win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.configure(yscrollcommand=self.vsb.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.vsb.pack(side="right", fill="y")
        self.inner.bind("<Configure>", self._on_inner)
        self.canvas.bind("<Configure>", self._on_canvas)
        self.canvas.bind("<Enter>", lambda e: self._bind_wheel(True))
        self.canvas.bind("<Leave>", lambda e: self._bind_wheel(False))

    def _on_inner(self, _=None):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas(self, event):
        self.canvas.itemconfigure(self.win, width=event.width)

    def _bind_wheel(self, on):
        if on:
            self.canvas.bind_all("<MouseWheel>", self._wheel)
        else:
            self.canvas.unbind_all("<MouseWheel>")

    def _wheel(self, event):
        self.canvas.yview_scroll(int(-event.delta / 120), "units")

    def clear(self):
        for w in self.inner.winfo_children():
            w.destroy()


def btn(master, text, cmd, kind="primary", width=None, small=False):
    colors = {
        "primary": (ACCENT, "#06202a", ACCENT),
        "ghost": (CARD, TXT, LINE),
        "danger": ("#3a1420", "#ffb4bd", "#7f1d2d"),
        "success": ("#0f2d1e", "#86efac", "#1f6f45"),
    }
    bg, fg, br = colors.get(kind, colors["ghost"])
    b = tk.Label(master, text=text, bg=bg, fg=fg, cursor="hand2",
                 font=(FONT, 9 if small else 10, "bold" if kind == "primary" else "normal"),
                 padx=10 if small else 16, pady=4 if small else 8,
                 highlightbackground=br, highlightthickness=1)
    if width:
        b.configure(width=width)
    b.bind("<Button-1>", lambda e: cmd())
    b.bind("<Enter>", lambda e: b.configure(bg=_lighten(bg)))
    b.bind("<Leave>", lambda e: b.configure(bg=bg))
    return b


def _lighten(hexcolor):
    try:
        r = int(hexcolor[1:3], 16)
        g = int(hexcolor[3:5], 16)
        b = int(hexcolor[5:7], 16)
        return "#%02x%02x%02x" % (min(255, r + 14), min(255, g + 14), min(255, b + 14))
    except Exception:
        return hexcolor


class App:
    def __init__(self, root, initial=""):
        self.root = root
        self.client = None
        self.diag = None
        self.selected = None
        self.busy = False
        self.repair_log = []
        self.findings_widgets = {}

        root.title("%s v%s" % (APP, VERSION))
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        root.geometry("%dx%d+%d+%d" % (min(1500, sw - 40), min(920, sh - 60),
                                       max(10, (sw - min(1500, sw - 40)) // 2),
                                       max(10, (sh - min(920, sh - 60)) // 2)))
        root.minsize(1100, 700)
        root.configure(bg=BG)
        self._init_style()
        self._build()
        self._set_status("就绪：输入设备 IP，或直接点“自动发现”", DIM)
        if initial:
            self.ip_var.set(initial)
            self.root.after(400, self.connect)

    # ------------------------------------------------------------------ UI
    def _init_style(self):
        st = ttk.Style()
        try:
            st.theme_use("clam")
        except Exception:
            pass
        st.configure("p.Horizontal.TProgressbar", troughcolor=CARD, background=ACCENT,
                     bordercolor=CARD, lightcolor=ACCENT, darkcolor=ACCENT, thickness=4)
        self.root.option_add("*Font", (FONT, 10))

    def _build(self):
        # header
        head = tk.Frame(self.root, bg=BG)
        head.pack(fill="x", padx=22, pady=(16, 10))
        brand = tk.Frame(head, bg=BG)
        brand.pack(side="left")
        tk.Label(brand, text="ORBBECCAP", bg=BG, fg=ACCENT,
                 font=("Consolas", 10, "bold")).pack(anchor="w")
        tk.Label(brand, text="设备医生", bg=BG, fg=TXT,
                 font=(FONT, 22, "bold")).pack(anchor="w")
        tk.Label(brand, text="只读体检 · 问题定位 · 一键修复", bg=BG, fg=DIM,
                 font=(FONT, 9)).pack(anchor="w")

        conn = tk.Frame(head, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        conn.pack(side="right", pady=6)
        tk.Label(conn, text="设备 IP", bg=CARD, fg=DIM, font=(FONT, 9)).grid(
            row=0, column=0, padx=(14, 6), pady=10)
        self.ip_var = tk.StringVar()
        e = tk.Entry(conn, textvariable=self.ip_var, width=17, bg="#0c1526", fg=TXT,
                     insertbackground=ACCENT, relief="flat", font=("Consolas", 11))
        e.grid(row=0, column=1, padx=(0, 8), pady=10, ipady=5)
        e.bind("<Return>", lambda ev: self.connect())
        tk.Label(conn, text="密码", bg=CARD, fg=DIM, font=(FONT, 9)).grid(
            row=0, column=2, padx=(4, 6))
        self.pw_var = tk.StringVar(value=os.environ.get("ORBBECCAP_DEVICE_PASSWORD", "cyber2077"))
        self.pw_entry = tk.Entry(conn, textvariable=self.pw_var, width=11, show="●", bg="#0c1526",
                                 fg=TXT, insertbackground=ACCENT, relief="flat",
                                 font=("Consolas", 11))
        self.pw_entry.grid(row=0, column=3, padx=(0, 10), pady=10, ipady=5)
        self.connect_btn = btn(conn, "连接并体检", self.connect, "primary")
        self.connect_btn.grid(row=0, column=4, padx=(0, 6), pady=8)
        auto = btn(conn, "自动发现", self.auto_discover, "ghost")
        auto.grid(row=0, column=5, padx=(0, 12), pady=8)
        self.led = tk.Canvas(conn, width=12, height=12, bg=CARD, highlightthickness=0)
        self.led.grid(row=0, column=6, padx=(0, 14))
        self.led_id = self.led.create_oval(2, 2, 10, 10, fill="#475569", outline="")

        body = tk.Frame(self.root, bg=BG)

        # left sidebar
        left = tk.Frame(body, bg=BG, width=300)
        left.pack(side="left", fill="y", padx=(0, 14))
        left.pack_propagate(False)

        dev = tk.Frame(left, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        dev.pack(fill="x", pady=(0, 12))
        tk.Label(dev, text="设备信息", bg=CARD, fg=DIM, font=(FONT, 9)).pack(
            anchor="w", padx=14, pady=(12, 4))
        self.dev_labels = {}
        for key, label in (("serial", "序列号"), ("label", "编号"), ("role", "角色"),
                           ("version", "版本"), ("identity", "身份校验")):
            row = tk.Frame(dev, bg=CARD)
            row.pack(fill="x", padx=14, pady=2)
            tk.Label(row, text=label, bg=CARD, fg=DIM, font=(FONT, 9), width=7,
                     anchor="w").pack(side="left")
            v = tk.Label(row, text="—", bg=CARD, fg=TXT, font=("Consolas", 9), anchor="w")
            v.pack(side="left", fill="x", expand=True)
            self.dev_labels[key] = v

        scorecard = tk.Frame(left, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        scorecard.pack(fill="x", pady=(0, 12))
        tk.Label(scorecard, text="健康分", bg=CARD, fg=DIM, font=(FONT, 9)).pack(
            anchor="w", padx=14, pady=(12, 0))
        self.ring = tk.Canvas(scorecard, width=132, height=132, bg=CARD, highlightthickness=0)
        self.ring.pack(pady=6)
        self.ring_text = self.ring.create_text(66, 66, text="—", fill=DIM,
                                               font=("Segoe UI", 30, "bold"))
        self.ring_sub = self.ring.create_text(66, 92, text="等待体检", fill=DIM,
                                              font=(FONT, 8))
        self.cat_rows = {}
        for cat in core.CATS:
            row = tk.Frame(scorecard, bg=CARD)
            row.pack(fill="x", padx=14, pady=4)
            tk.Label(row, text=core.CAT_ICON[cat], bg=CARD, fg=ACCENT,
                     font=(FONT, 10), width=2).pack(side="left")
            tk.Label(row, text=cat, bg=CARD, fg=TXT, font=(FONT, 9), width=4,
                     anchor="w").pack(side="left")
            bar = tk.Canvas(row, width=120, height=6, bg=CARD, highlightthickness=0)
            bar.pack(side="left", padx=6)
            bar.create_rectangle(0, 0, 120, 6, fill="#1f2a40", outline="")
            fill = bar.create_rectangle(0, 0, 0, 6, fill=DIM, outline="")
            val = tk.Label(row, text="—", bg=CARD, fg=DIM, font=("Consolas", 9), width=3)
            val.pack(side="left")
            self.cat_rows[cat] = (bar, fill, val)
        tk.Frame(scorecard, bg=CARD, height=8).pack()

        # right
        right = tk.Frame(body, bg=BG)
        right.pack(side="left", fill="both", expand=True)

        self.verdict_box = tk.Frame(right, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        self.verdict_box.pack(fill="x", pady=(0, 10))
        self.v_sound = tk.Label(self.verdict_box, text="放音结论：—", bg=CARD, fg=TXT,
                                font=(FONT, 10), anchor="w", justify="left", wraplength=900)
        self.v_sound.pack(fill="x", padx=16, pady=(12, 2))
        self.v_record = tk.Label(self.verdict_box, text="录制结论：—", bg=CARD, fg=TXT,
                                 font=(FONT, 10), anchor="w", justify="left", wraplength=900)
        self.v_record.pack(fill="x", padx=16, pady=(2, 12))

        split = tk.Frame(right, bg=BG)
        split.pack(fill="both", expand=True)
        split.columnconfigure(0, weight=3, uniform="x")
        split.columnconfigure(1, weight=2, uniform="x")
        split.rowconfigure(0, weight=1)

        # findings list
        fl = tk.Frame(split, bg=CARD2, highlightbackground=LINE, highlightthickness=1)
        fl.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        tk.Label(fl, text="问题清单", bg=CARD2, fg=DIM, font=(FONT, 9)).pack(
            anchor="w", padx=14, pady=(12, 2))
        self.fcount = tk.Label(fl, text="尚未体检", bg=CARD2, fg=TXT, font=(FONT, 12, "bold"))
        self.fcount.pack(anchor="w", padx=14, pady=(0, 8))
        self.fscroll = ScrollFrame(fl, bg=CARD2)
        self.fscroll.pack(fill="both", expand=True, padx=2, pady=(0, 4))

        # detail
        dp = tk.Frame(split, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        dp.grid(row=0, column=1, sticky="nsew")
        self.d_head = tk.Label(dp, text="选择左侧问题查看详情", bg=CARD, fg=TXT,
                               font=(FONT, 13, "bold"), anchor="w", justify="left",
                               wraplength=420)
        self.d_head.pack(fill="x", padx=14, pady=(12, 2))
        self.d_sev = tk.Label(dp, text="", bg=CARD, fg=DIM, font=(FONT, 9), anchor="w")
        self.d_sev.pack(fill="x", padx=14)
        self.detail = tk.Text(dp, bg=CARD, fg="#cfd9ea", relief="flat", wrap="word",
                              font=(FONT, 9), padx=14, pady=8, insertwidth=0,
                              selectbackground="#1e3a5f", highlightthickness=0)
        dsb = tk.Scrollbar(dp, orient="vertical", command=self.detail.yview,
                           bg=CARD, troughcolor=CARD, width=8)
        self.detail.configure(yscrollcommand=dsb.set)
        self.detail.pack(side="left", fill="both", expand=True)
        dsb.pack(side="right", fill="y")

        # bottom status (packed before body so it is never clipped)
        foot = tk.Frame(self.root, bg=BG)
        foot.pack(side="bottom", fill="x", padx=22, pady=(6, 10))
        self.prog = ttk.Progressbar(foot, style="p.Horizontal.TProgressbar", mode="determinate")
        self.prog.pack(fill="x", pady=(0, 4))
        self.status = tk.Label(foot, text="", bg=BG, fg=DIM, font=(FONT, 9), anchor="w")
        self.status.pack(fill="x")

        # bottom action bar
        actions = tk.Frame(self.root, bg=BG)
        actions.pack(side="bottom", fill="x", padx=22, pady=(8, 0))
        self.repair_btn = btn(actions, "一键修复", self.open_repair, "primary")
        self.repair_btn.pack(side="left", padx=(0, 8))
        self.recheck_btn = btn(actions, "重新体检", self.recheck, "ghost")
        self.recheck_btn.pack(side="left", padx=(0, 8))
        self.export_btn = btn(actions, "导出可视化报告", self.export_report, "ghost")
        self.export_btn.pack(side="left", padx=(0, 8))
        self.reboot_btn = btn(actions, "重启设备", self.reboot_device, "danger")
        self.reboot_btn.pack(side="left", padx=(0, 8))
        tk.Label(actions, text="默认只读；修复需在弹窗中确认，所有动作写入本地审计日志",
                 bg=BG, fg=DIM, font=(FONT, 8)).pack(side="right")

        body.pack(side="top", fill="both", expand=True, padx=22, pady=(4, 0))

        self.detail.configure(state="disabled")

    # ------------------------------------------------------------------ helpers
    def _set_status(self, text, color=DIM):
        self.status.configure(text=text, fg=color)

    def _led(self, color):
        self.led.itemconfigure(self.led_id, fill=color)

    def _busy(self, on, text=""):
        self.busy = on
        state = "disabled" if on else "normal"
        for b in (self.connect_btn, self.repair_btn, self.recheck_btn,
                  self.export_btn, self.reboot_btn):
            try:
                b.configure(cursor="watch" if on else "hand2")
            except Exception:
                pass
        if on:
            self.prog.configure(mode="indeterminate")
            self.prog.start(12)
            if text:
                self._set_status(text, ACCENT)
        else:
            self.prog.stop()
            self.prog.configure(mode="determinate", value=0)

    def _thread(self, fn, done=None):
        def run():
            try:
                result = fn()
                if done:
                    self.root.after(0, lambda: done(result))
            except Exception as exc:
                msg = "%s: %s" % (type(exc).__name__, exc)
                tb = traceback.format_exc(limit=4)
                self.root.after(0, lambda: self._on_error(msg, tb))
        threading.Thread(target=run, daemon=True).start()

    def _on_error(self, msg, tb=""):
        self._busy(False)
        self._set_status("失败：" + msg, RED)
        self._led(RED)
        messagebox.showerror(APP, msg + ("\n\n" + tb if tb else ""))

    # ------------------------------------------------------------------ connect
    def auto_discover(self):
        if self.busy:
            return
        self._busy(True, "正在发现设备（热点网关 + 本网段扫描）...")
        user = "root"
        pw = self.pw_var.get()
        logs = []

        def work():
            host = core.discover(user, pw, on_log=lambda m: logs.append(m))
            return host

        def done(host):
            self._busy(False)
            if not host:
                self._set_status("未发现设备：请连设备热点，或手填 IP", AMBER)
                messagebox.showwarning(
                    APP,
                    "未发现设备。\n\n"
                    "· 连设备热点：SSID 为 OC…/OWL…/OWR…，密码 cyber6688\n"
                    "· 头戴网关 192.168.50.1，腕部 192.168.60.1\n"
                    "· 也可以直接输入设备 IP 后点“连接并体检”")
                return
            self.ip_var.set(host)
            self.connect()

        self._thread(work, done)

    def connect(self):
        if self.busy:
            return
        ip = self.ip_var.get().strip()
        if not ip:
            self.auto_discover()
            return
        pw = self.pw_var.get()
        self._busy(True, "正在连接 %s ..." % ip)
        self._led(AMBER)

        def work():
            c = core.connect(ip, "root", pw, tries=3)
            try:
                D, sec = core.collect(c)
            except Exception:
                c.close()
                raise
            diag = core.diagnose(ip, D, sec)
            return c, diag

        def done(res):
            c, diag = res
            if self.client:
                try:
                    self.client.close()
                except Exception:
                    pass
            self.client = c
            self.diag = diag
            self._busy(False)
            self._led(GREEN)
            self._set_status("体检完成：%s · 健康分 %d" % (ip, diag.overall),
                             score_color(diag.overall))
            self.render_diag()

        self._thread(work, done)

    def recheck(self):
        if self.busy:
            return
        if not self.diag:
            self.connect()
            return
        ip = self.diag.host
        pw = self.pw_var.get()
        self._busy(True, "重新体检中 ...")

        def work():
            c = core.connect(ip, "root", pw, tries=2)
            try:
                D, sec = core.collect(c)
            except Exception:
                c.close()
                raise
            diag = core.diagnose(ip, D, sec)
            return c, diag

        def done(res):
            c, diag = res
            if self.client:
                try:
                    self.client.close()
                except Exception:
                    pass
            self.client = c
            self.diag = diag
            self._busy(False)
            self._led(GREEN)
            self._set_status("重新体检完成 · 健康分 %d" % diag.overall,
                             score_color(diag.overall))
            self.render_diag()
            self.open_export_quiet()

        self._thread(work, done)

    # ------------------------------------------------------------------ render
    def render_diag(self):
        d = self.diag
        de = d.device
        self.dev_labels["serial"].configure(text=de["serial"])
        self.dev_labels["label"].configure(text=de["label"])
        self.dev_labels["role"].configure(text="%s（type %s）" % (de["role_name"], de["role"]))
        self.dev_labels["version"].configure(text=de["version"])
        self.dev_labels["identity"].configure(
            text=de["identity"], fg=GREEN if de["identity"] == "通过" else AMBER)

        # ring
        self.ring.delete("all")
        col = score_color(d.overall)
        self.ring.create_oval(10, 10, 122, 122, outline="#1f2a40", width=10)
        self.ring.create_arc(10, 10, 122, 122, start=90, extent=-360 * d.overall / 100.0,
                             style="arc", outline=col, width=10)
        self.ring.create_text(66, 62, text=str(d.overall), fill=col,
                              font=("Segoe UI", 30, "bold"))
        self.ring.create_text(66, 90, text="/ 100", fill=DIM, font=(FONT, 8))

        for cat in core.CATS:
            bar, fill, val = self.cat_rows[cat]
            sc = d.scores[cat]
            self.ring  # noop
            bar.coords(fill, 0, 0, 1.2 * sc, 6)
            bar.itemconfigure(fill, fill=score_color(sc))
            val.configure(text=str(sc), fg=score_color(sc))

        self.v_sound.configure(text="放音结论： " + d.verdict.get("sound", ""))
        self.v_record.configure(text="录制结论： " + d.verdict.get("record", ""))

        order = {core.SEV_BLOCKER: 0, core.SEV_WARN: 1, core.SEV_INFO: 2}
        findings = sorted(d.findings, key=lambda f: (order.get(f.sev, 3), core.CATS.index(f.cat)
                                                     if f.cat in core.CATS else 9))
        nb = sum(1 for f in findings if f.sev == core.SEV_BLOCKER)
        nw = sum(1 for f in findings if f.sev == core.SEV_WARN)
        self.fcount.configure(text="%d 项问题 · 阻断 %d · 警告 %d" % (len(findings), nb, nw),
                              fg=RED if nb else (AMBER if nw else GREEN))

        self.fscroll.clear()
        self.findings_widgets = {}
        for f in findings:
            self._finding_card(self.fscroll.inner, f)
        self.selected = findings[0] if findings else None
        if self.selected:
            self.show_detail(self.selected)
        self._set_status(
            "只读体检完成。需要修复时点“一键修复”；报告可导出为 HTML。", DIM)

    def _finding_card(self, parent, f):
        card = tk.Frame(parent, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        card.pack(fill="x", padx=8, pady=5)
        bar = tk.Frame(card, bg=SEV_BG.get(f.sev, DIM), width=4)
        bar.pack(side="left", fill="y")
        inner = tk.Frame(card, bg=CARD)
        inner.pack(side="left", fill="both", expand=True, padx=12, pady=9)
        top = tk.Frame(inner, bg=CARD)
        top.pack(fill="x")
        chip = tk.Label(top, text=core.SEV_LABEL[f.sev], bg=SEV_BG.get(f.sev, DIM),
                        fg="#0b1020", font=(FONT, 8, "bold"), padx=7, pady=1)
        chip.pack(side="left")
        tk.Label(top, text=f.cat, bg=CARD, fg=DIM, font=(FONT, 8)).pack(side="right")
        tk.Label(inner, text=f.title, bg=CARD, fg=TXT, font=(FONT, 10, "bold"),
                 anchor="w", justify="left", wraplength=560).pack(fill="x", pady=(5, 2))
        tk.Label(inner, text=f.detail, bg=CARD, fg="#a9b8cf", font=(FONT, 8),
                 anchor="w", justify="left", wraplength=560).pack(fill="x")
        if f.fixes:
            tag = " · ".join("可修复" if x.level in ("safe", "confirm") else "需人工"
                             for x in f.fixes[:1])
            tk.Label(inner, text=tag, bg=CARD, fg=ACCENT, font=(FONT, 8)).pack(
                anchor="w", pady=(4, 0))
        self.findings_widgets[f.id] = card
        for w in (card, bar, inner, top) + tuple(inner.winfo_children()):
            w.bind("<Button-1>", lambda e, ff=f: self.select(ff))
        self._style_card(card, f, f is self.selected)

    def _style_card(self, card, f, active):
        card.configure(highlightbackground=ACCENT if active else LINE,
                       highlightthickness=1 if active else 1)
        card.configure(bg="#17233a" if active else CARD)
        for w in card.winfo_children():
            self._recolor(w, "#17233a" if active else CARD, f)

    def _recolor(self, w, bg, f):
        try:
            if isinstance(w, (tk.Frame, tk.Label)) and str(w.cget("bg")) in (CARD, "#17233a"):
                w.configure(bg=bg)
        except Exception:
            pass
        for c in w.winfo_children():
            self._recolor(c, bg, f)

    def select(self, f):
        self.selected = f
        for fid, card in self.findings_widgets.items():
            ff = next((x for x in self.diag.findings if x.id == fid), None)
            if ff:
                self._style_card(card, ff, fid == f.id)
        self.show_detail(f)

    def show_detail(self, f):
        self.d_head.configure(text=f.title)
        impact = re.sub(r"^(阻断|警告|提示)[：:]\s*", "", f.impact or "")
        self.d_sev.configure(text="%s · %s · %s" % (core.SEV_LABEL[f.sev], f.cat, impact),
                             fg=SEV_BG.get(f.sev, DIM))
        t = self.detail
        t.configure(state="normal")
        t.delete("1.0", "end")
        t.tag_configure("h", foreground=ACCENT, font=(FONT, 9, "bold"))
        t.tag_configure("sev_blocker", foreground="#ff8a95")
        t.tag_configure("sev_warn", foreground="#fcd34d")
        t.tag_configure("sev_info", foreground="#7dd3fc")
        t.tag_configure("mono", font=("Consolas", 8), foreground="#9fb3d1")
        t.tag_configure("dim", foreground=DIM, font=(FONT, 8))
        t.insert("end", "问题说明\n", "h")
        t.insert("end", f.detail + "\n\n")
        if f.evidence:
            t.insert("end", "证据\n", "h")
            for e in f.evidence:
                t.insert("end", e.strip() + "\n", "mono")
            t.insert("end", "\n")
        if f.causes:
            t.insert("end", "可能原因\n", "h")
            for c in f.causes:
                t.insert("end", "· " + c + "\n")
            t.insert("end", "\n")
        if f.steps:
            t.insert("end", "处理步骤\n", "h")
            for i, s in enumerate(f.steps, 1):
                t.insert("end", "%d. %s\n" % (i, s))
            t.insert("end", "\n")
        if f.fixes:
            t.insert("end", "可执行修复\n", "h")
            for fx in f.fixes:
                t.insert("end", "· %s（%s）\n" % (fx.title, core.REPAIR_LEVEL_LABEL[fx.level]))
                t.insert("end", "  " + fx.desc + "\n", "dim")
        t.configure(state="disabled")

        # fix buttons overlay bottom of detail
        for w in getattr(self, "_fixbar", []) or []:
            try:
                w.destroy()
            except Exception:
                pass
        self._fixbar = []
        if f.fixes:
            bar = tk.Frame(self.detail.master, bg=CARD)
            bar.pack(side="bottom", fill="x", padx=10, pady=(4, 10))
            self._fixbar.append(bar)
            for fx in f.fixes:
                if fx.level == "manual":
                    continue
                b = btn(bar, "立即" + fx.title, lambda k=fx.key: self.run_single(k), "success", small=True)
                b.pack(side="left", padx=(0, 6))
        if f.id == "all_ok":
            self._set_status("设备状态正常。", GREEN)

    # ------------------------------------------------------------------ repair
    def _all_fixes(self):
        items = []
        seen = set()
        for f in self.diag.findings:
            for fx in f.fixes:
                if fx.level == "manual" or fx.key in seen:
                    continue
                seen.add(fx.key)
                items.append((f, fx))
        return items

    def open_repair(self):
        if self.busy or not self.diag:
            messagebox.showinfo(APP, "请先连接设备并完成体检。")
            return
        items = self._all_fixes()
        if not items:
            messagebox.showinfo(APP, "本次没有可自动执行的安全修复项。\n\n"
                                     "请按右侧“处理步骤”人工处理，或导出报告发回分析。")
            return

        win = tk.Toplevel(self.root)
        win.title("一键修复 · 确认")
        win.configure(bg=BG)
        win.geometry("800x620")
        win.transient(self.root)
        win.grab_set()
        tk.Label(win, text="选择要执行的修复", bg=BG, fg=TXT,
                 font=(FONT, 16, "bold")).pack(anchor="w", padx=22, pady=(18, 2))
        tk.Label(win, text="修复会写入对方设备。每项修复都会先备份（如配置文件），"
                          "并在本地保存审计日志。",
                 bg=BG, fg=DIM, font=(FONT, 9)).pack(anchor="w", padx=22)

        bar = tk.Frame(win, bg=BG)
        bar.pack(side="bottom", fill="x", padx=22, pady=12)
        btn(bar, "执行选中修复", lambda: start(), "primary").pack(side="right")
        btn(bar, "取消", win.destroy, "ghost").pack(side="right", padx=8)
        tk.Label(win, text="默认不勾选重启、停服务、清日志等有副作用的动作。",
                 bg=BG, fg=DIM, font=(FONT, 8)).pack(side="bottom", anchor="w", padx=22)

        box = ScrollFrame(win, bg=CARD2)
        box.pack(fill="both", expand=True, padx=22, pady=12)
        vars_ = {}
        defaults = {
            "mute_off": True, "play_cmd_reset": True, "sd_mount": True,
            "clean_logs": False, "reboot": False, "restart_capd": False,
            "stop_observiced": False, "time_sync": False,
        }
        for f, fx in items:
            row = tk.Frame(box.inner, bg=CARD, highlightbackground=LINE, highlightthickness=1)
            row.pack(fill="x", padx=6, pady=5)
            v = tk.BooleanVar(value=defaults.get(fx.key, False))
            vars_[fx.key] = v
            cb = tk.Checkbutton(row, variable=v, bg=CARD, activebackground=CARD,
                                selectcolor="#0c1526", highlightthickness=0, bd=0,
                                fg=TXT)
            cb.pack(side="left", padx=(10, 4), pady=8)
            txt = tk.Frame(row, bg=CARD)
            txt.pack(side="left", fill="x", expand=True)
            lvl_color = {"safe": GREEN, "confirm": AMBER}.get(fx.level, DIM)
            head = tk.Frame(txt, bg=CARD)
            head.pack(fill="x", pady=(6, 0))
            tk.Label(head, text="%s · %s" % (core.REPAIR_LEVEL_LABEL[fx.level], fx.title),
                     bg=CARD, fg=lvl_color, font=(FONT, 10, "bold")).pack(side="left")
            tk.Label(head, text=f.cat, bg=CARD, fg=DIM, font=(FONT, 8)).pack(side="right", padx=8)
            tk.Label(txt, text=fx.desc, bg=CARD, fg=DIM, font=(FONT, 8), anchor="w",
                     justify="left", wraplength=600).pack(fill="x", pady=(2, 6))
            for w in (row, txt, head) + tuple(txt.winfo_children()):
                w.bind("<Button-1>", lambda e, vv=v: vv.set(not vv.get()))

        def start():
            selected = [(f, fx) for f, fx in items if vars_[fx.key].get()]
            if not selected:
                messagebox.showinfo(APP, "没有勾选任何修复项。", parent=win)
                return
            names = "\n".join("· " + fx.title for _, fx in selected)
            if not messagebox.askyesno(
                    APP, "即将在设备 %s 上执行：\n\n%s\n\n修复过程请保持设备通电，确定继续？"
                    % (self.diag.host, names), parent=win):
                return
            win.destroy()
            self._execute(selected)

    def run_single(self, key):
        if self.busy or not self.diag:
            return
        fx = None
        f = None
        for ff in self.diag.findings:
            for x in ff.fixes:
                if x.key == key:
                    fx, f = x, ff
        if not fx:
            return
        if not messagebox.askyesno(
                APP, "对 %s 执行“%s”？\n\n%s\n\n修复会写入设备，确定继续？"
                % (self.diag.host, fx.title, fx.desc)):
            return
        self._execute([(f, fx)])

    def _execute(self, selected):
        self._busy(True, "正在修复 ...")
        results = []

        def work():
            engine = core.RepairEngine(self.client, self.diag)
            for i, (f, fx) in enumerate(selected, 1):
                self.root.after(0, lambda i=i, fx=fx: self._set_status(
                    "修复 %d/%d：%s ..." % (i, len(selected), fx.title), ACCENT))
                ok, msg = engine.run(fx.key)
                results.append({"key": fx.key, "title": fx.title, "ok": ok,
                                "msg": msg, "time": datetime.now().strftime("%H:%M:%S")})
            return results

        def done(results):
            self._busy(False)
            self.last_results = results
            self._audit(results)
            okn = sum(1 for r in results if r["ok"])
            self._set_status("修复完成：成功 %d / %d。正在重新体检 ..." % (okn, len(results)),
                             GREEN if okn == len(results) else AMBER)
            self._show_results(results)
            self.root.after(600, self._repair_recheck)

        self._thread(work, done)

    def _show_results(self, results):
        win = tk.Toplevel(self.root)
        win.title("修复结果")
        win.configure(bg=BG)
        win.geometry("760x460")
        win.transient(self.root)
        tk.Label(win, text="修复执行结果", bg=BG, fg=TXT,
                 font=(FONT, 16, "bold")).pack(anchor="w", padx=22, pady=(18, 2))
        bar = tk.Frame(win, bg=BG)
        bar.pack(side="bottom", fill="x", padx=22, pady=10)
        btn(bar, "关闭", win.destroy, "ghost").pack(side="right")
        box = ScrollFrame(win, bg=CARD2)
        box.pack(fill="both", expand=True, padx=22, pady=12)
        for r in results:
            row = tk.Frame(box.inner, bg=CARD, highlightbackground=LINE, highlightthickness=1)
            row.pack(fill="x", padx=6, pady=5)
            tk.Label(row, text="成功" if r["ok"] else "失败",
                     bg="#0f2d1e" if r["ok"] else "#3a1420",
                     fg="#86efac" if r["ok"] else "#ffb4bd",
                     font=(FONT, 9, "bold"), padx=8, pady=2).pack(side="left", padx=10, pady=10)
            col = tk.Frame(row, bg=CARD)
            col.pack(side="left", fill="x", expand=True)
            tk.Label(col, text=r["title"], bg=CARD, fg=TXT, font=(FONT, 10, "bold"),
                     anchor="w").pack(fill="x", pady=(8, 0))
            tk.Label(col, text=r["msg"], bg=CARD, fg=DIM, font=(FONT, 8), anchor="w",
                     justify="left", wraplength=540).pack(fill="x", pady=(2, 8))

    def _audit(self, results):
        try:
            d = os.path.join(HERE, "修复记录")
            os.makedirs(d, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            path = os.path.join(d, "%s_%s.log" % (self.diag.host.replace(":", "-"), stamp))
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("OrbbecCap 设备医生 修复审计\n")
                fh.write("设备: %s  时间: %s\n" % (self.diag.host, datetime.now()))
                for r in results:
                    fh.write("[%s] %s -> %s : %s\n" % (
                        "OK" if r["ok"] else "FAIL", r["title"],
                        "成功" if r["ok"] else "失败", r["msg"]))
            self.repair_log.append(path)
        except Exception:
            pass

    def _repair_recheck(self):
        if self.busy:
            return
        self.recheck()

    def reboot_device(self):
        if not self.diag or self.busy:
            return
        if not messagebox.askyesno(
                APP, "重启 %s？\n\n设备会断开约 30 秒，正在进行的录制会中断。"
                % self.diag.host):
            return
        self._busy(True, "正在重启设备 ...")

        def work():
            engine = core.RepairEngine(self.client, self.diag)
            return engine.run("reboot")

        def done(r):
            self._busy(False)
            ok, msg = r
            self._audit([{"key": "reboot", "title": "重启设备", "ok": ok, "msg": msg}])
            self._set_status(msg, GREEN if ok else AMBER)
            messagebox.showinfo(APP, msg)

        self._thread(work, done)

    def export_report(self):
        if not self.diag:
            messagebox.showinfo(APP, "请先连接设备并完成体检。")
            return
        out = core.write_bundle(self.diag, HERE,
                                repair_results=getattr(self, "last_results", None))
        self._set_status("报告已导出：" + out, GREEN)
        try:
            os.startfile(out)
        except Exception:
            pass
        messagebox.showinfo(APP, "已导出：\n%s\n\n可直接把整个文件夹或 HTML 发回分析。" % out)

    def open_export_quiet(self):
        try:
            out = core.write_bundle(self.diag, HERE,
                                    repair_results=getattr(self, "last_results", None))
            self._set_status("报告已更新：" + out, GREEN)
        except Exception:
            pass


def enable_dpi():
    try:
        import ctypes
        # Per-monitor V2 (Win10 1703+), then fall back for older systems.
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(-4):
            return
    except Exception:
        pass
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            import ctypes
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", metavar="IP", default="")
    ap.add_argument("--connect", metavar="IP", default="")
    ap.add_argument("--html", default="")
    ap.add_argument("--json", default="")
    ap.add_argument("--password", default=os.environ.get("ORBBECCAP_DEVICE_PASSWORD", "cyber2077"))
    args = ap.parse_args()

    if args.selftest:
        host = args.selftest
        c = core.connect(host, "root", args.password, tries=2)
        D, sec = core.collect(c, on_log=lambda m: print(m, flush=True))
        diag = core.diagnose(host, D, sec)
        c.close()
        print("=" * 64)
        print("设备 %s 健康分 %d" % (host, diag.overall))
        print("放音:", diag.verdict["sound"])
        print("录制:", diag.verdict["record"])
        for f in diag.findings:
            print("[%s] %s/%s :: %s" % (core.SEV_LABEL[f.sev], f.cat, f.id, f.title))
            for fx in f.fixes:
                print("    fix(%s): %s" % (fx.level, fx.title))
        if args.html:
            core.render_html(diag, html_path=args.html)
            print("HTML:", args.html)
        if args.json:
            with open(args.json, "w", encoding="utf-8") as fh:
                json.dump(diag.as_dict(), fh, ensure_ascii=False, indent=2)
            print("JSON:", args.json)
        return 0

    enable_dpi()
    root = tk.Tk()
    App(root, initial=args.connect)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
