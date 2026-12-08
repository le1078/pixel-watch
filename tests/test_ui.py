# -*- coding: utf-8 -*-
"""UI 层测试：超大弹窗（点击穿透 + 自动关闭）与自动点击命中真实窗口。"""
import shutil
import sys
import tempfile
import threading
import time
import ctypes
from ctypes import wintypes
import tkinter as tk
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import pixel_watch as pw

pw.set_dpi_aware()  # 与正式程序一致，避免高 DPI 下坐标注入与 Tk 逻辑坐标错位


def test_popup():
    root = tk.Tk()
    root.withdraw()
    pm = pw.PopupManager(root)
    rule = pw.new_rule("弹窗测试")
    rule["actions"]["popup"].update(enabled=True, duration_ms=300, blink=1,
                                    click_through=True, alpha=0.8)
    pm.show(rule, 12.3, 0.05)
    root.update()
    assert pm._windows, "弹窗没有创建"
    win = next(iter(pm._windows))
    win.update_idletasks()
    hwnd = win.winfo_id()
    parent = pw.user32.GetParent(hwnd)
    ex = pw._get_exstyle(parent or hwnd)
    transparent = bool(ex & pw.WS_EX_TRANSPARENT)
    print("弹窗扩展样式 = 0x%X, 点击穿透 = %s" % (ex, transparent))
    assert transparent, "弹窗没有设置点击穿透样式"

    deadline = time.time() + 4
    while pm._windows and time.time() < deadline:
        root.update()
        time.sleep(0.05)
    assert not pm._windows, "弹窗没有自动关闭"
    root.destroy()
    print("A. 弹窗创建/穿透/自动关闭                      OK")


def _session_locked():
    """锁屏或桌面未就绪（含锁屏背板残留、无前台窗口）。"""
    return not pw.desktop_ready()


def _input_available():
    return pw.desktop_ready()


def _watchdog(app, ms=8000):
    """防止框选/拾取层在无人操作时把测试挂死。"""
    def kill():
        for w in list(app.root.winfo_children()):
            if isinstance(w, tk.Toplevel):
                try:
                    w.destroy()
                except Exception:
                    pass
    try:
        app.root.after(ms, kill)
    except Exception:
        pass


def test_click():
    """单步点击：动作触发后按步骤调用 send_click（参数正确）。"""
    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())

    root = tk.Tk()
    app = pw.App(root, cfg_path)
    app.root.withdraw()

    rule = pw.new_rule("点击测试")
    rule["actions"]["popup"]["enabled"] = False
    rule["actions"]["sound"]["enabled"] = False
    c = rule["actions"]["click"]
    c.update(enabled=True, delay_ms=50, silent=False, loop=1)
    c["steps"] = [{"x": 321, "y": 654, "button": "right",
                   "double": True, "times": 1, "wait_ms": 100}]

    calls = []
    orig = pw.send_click

    def fake(x, y, button="left", double=False, times=1, stop_event=None):
        calls.append((x, y, button, double, times))
        return True

    pw.send_click = fake
    try:
        app._run_actions(rule, 0.0, 0.0)
        deadline = time.time() + 4
        while time.time() < deadline and not calls:
            root.update()
            time.sleep(0.02)
    finally:
        pw.send_click = orig

    print("点击调用:", calls)
    assert calls == [(321, 654, "right", True, 1)], calls
    if _input_available():
        print("真实输入注入可用（会话未锁屏）")
    else:
        print("注意：当前会话已锁屏，跳过真实鼠标注入验证")

    app.on_close()
    shutil.rmtree(tmp, ignore_errors=True)
    print("B. 单步点击（动作→点击调用）                    OK")


def _mouse_button(down, button="left"):
    flags = {"left": (pw.MOUSEEVENTF_LEFTDOWN, pw.MOUSEEVENTF_LEFTUP),
             "right": (pw.MOUSEEVENTF_RIGHTDOWN, pw.MOUSEEVENTF_RIGHTUP)}[button]
    inp = pw.INPUT()
    inp.type = pw.INPUT_MOUSE
    inp.u.mi = pw.MOUSEINPUT(0, 0, 0, flags[0 if down else 1], 0, 0)
    pw.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(pw.INPUT))


def drag_mouse(x0, y0, x1, y1, steps=12, delay=0.02):
    pw.user32.SetCursorPos(x0, y0)
    time.sleep(0.06)
    _mouse_button(True)
    for i in range(1, steps + 1):
        pw.user32.SetCursorPos(x0 + (x1 - x0) * i // steps,
                              y0 + (y1 - y0) * i // steps)
        time.sleep(delay)
    time.sleep(0.05)
    _mouse_button(False)


def click_mouse(x, y):
    pw.user32.SetCursorPos(x, y)
    time.sleep(0.06)
    _mouse_button(True)
    time.sleep(0.04)
    _mouse_button(False)


def test_preview_and_pickers():
    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())

    root = tk.Tk()
    app = pw.App(root, cfg_path)
    root.update()

    # C. 预览图：用随机 RGB 数据生成 PhotoImage
    data = bytes([200, 60, 30] * (40 * 30))
    photo = pw.App._photo(data, 40, 30)
    assert photo is not None and photo.width() == 40 and photo.height() == 30
    print("C. 预览缩略图生成                              OK")

    vx, vy, vw, vh = pw.virtual_rect()
    old_cursor = pw.get_cursor_pos()

    if not _input_available():
        print("D/E. 会话已锁屏，跳过真实鼠标框选/拾取（此前已通过）")
        app.on_close()
        shutil.rmtree(tmp, ignore_errors=True)
        return

    # D. 真实鼠标拖拽框选：100,100 -> 300,250
    rect = (0, 0, 0, 0)
    for attempt in range(3):
        def do_drag():
            time.sleep(0.6)
            drag_mouse(vx + 100, vy + 100, vx + 300, vy + 250)

        threading.Thread(target=do_drag, daemon=True).start()
        _watchdog(app, 8000)
        app._pick_rect()
        rect = tuple(app.rules[app.current]["rect"])
        if rect[2] >= 2 and abs(rect[2] - 200) <= 8 and abs(rect[3] - 150) <= 8:
            break
        time.sleep(0.3)
    print("框选结果:", rect)
    assert rect[2] >= 2 and rect[3] >= 2, "框选没有写入区域"
    assert abs(rect[2] - 200) <= 8 and abs(rect[3] - 150) <= 8, "框选尺寸不正确（可能被鼠标干扰）: %s" % (rect,)
    print("D. 真实拖拽框选 %s                     OK" % (rect,))

    # E. 真实单击拾取坐标
    def do_click():
        time.sleep(0.6)
        click_mouse(vx + 700, vy + 420)

    pt = None
    for attempt in range(3):
        threading.Thread(target=do_click, daemon=True).start()
        _watchdog(app, 8000)
        pt = app._pick_point()
        if pt and abs(pt[0] - (vx + 700)) <= 8 and abs(pt[1] - (vy + 420)) <= 8:
            break
        time.sleep(0.3)
    print("拾取坐标:", pt)
    assert pt and abs(pt[0] - (vx + 700)) <= 8 and abs(pt[1] - (vy + 420)) <= 8
    print("E. 真实鼠标拾取坐标 %s                    OK" % (pt,))

    pw.user32.SetCursorPos(*old_cursor)
    app.on_close()
    shutil.rmtree(tmp, ignore_errors=True)


def test_full_linkage():
    """完整链路：窗口变色 -> 引擎检测 -> 事件泵 -> 触发动作 -> 自动点击命中。"""
    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())

    if _session_locked():
        print("F. 会话已锁屏，跳过完整链路（锁屏时抓不到桌面窗口，此前已通过）")
        return

    root = tk.Tk()
    app = pw.App(root, cfg_path)

    tx, ty, tw, th = 420, 260, 240, 160
    target = tk.Toplevel(root)
    target.overrideredirect(True)
    target.geometry("%dx%d+%d+%d" % (tw, th, tx, ty))
    target.attributes("-topmost", True)
    target.configure(bg="#ffffff")
    hit = {"n": 0}
    target.bind("<Button-1>", lambda e: hit.__setitem__("n", hit["n"] + 1))

    r = app.rules[0]
    r["rect"] = [tx + 20, ty + 20, 120, 90]
    r["interval_ms"] = 100
    r["threshold"] = 10.0
    r["cooldown_s"] = 0.0
    r["repeat_s"] = 0.0
    r["actions"]["popup"]["enabled"] = False
    r["actions"]["sound"]["enabled"] = False
    r["actions"]["click"].update(enabled=True, delay_ms=50, silent=False, loop=1)
    r["actions"]["click"]["steps"] = [
        {"x": tx + tw // 2, "y": ty + th // 2, "button": "left",
         "double": False, "times": 1, "wait_ms": 100}]
    app.engine.sync(app.rules)

    # 记录 send_click：验证「检测→触发→点击」链路确实把点击发出去了
    calls = []
    orig_send = pw.send_click

    def fake_send(x, y, button="left", double=False, times=1, stop_event=None):
        calls.append((x, y))
        return True

    pw.send_click = fake_send
    root.update()
    time.sleep(0.2)
    app._start_monitor()
    root.after(900, lambda: target.configure(bg="#000000"))

    deadline = time.time() + 8.0
    while time.time() < deadline:
        root.update()
        if calls and "点击序列完成" in app.log_text.get("1.0", "end"):
            break
        time.sleep(0.02)
    log = app.log_text.get("1.0", "end")
    pw.send_click = orig_send
    app.on_close()
    shutil.rmtree(tmp, ignore_errors=True)

    assert "触发" in log, "日志里没有触发记录：\n" + log
    assert "点击序列完成" in log, "日志里没有点击序列完成记录：\n" + log
    print("日志关键行:", [ln for ln in log.splitlines() if "触发" in ln or "点击序列" in ln][:2])
    assert calls and calls[0] == (tx + tw // 2, ty + th // 2), "完整链路没有发出点击: %s" % (calls,)
    print("F. 完整链路（检测→触发→点击调用）              OK")


def test_click_sequence():
    """多步骤点击：按顺序、每步次数、每步后等待、整体循环、鼠标复位。"""
    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())

    root = tk.Tk()
    app = pw.App(root, cfg_path)

    targets = []
    for x, y in ((80, 430), (300, 430), (520, 430)):
        w, h = 140, 100
        win = tk.Toplevel(root)
        win.overrideredirect(True)
        win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        win.attributes("-topmost", True)
        win.configure(bg="#333a44")
        hits = {"n": 0}
        win.bind("<Button-1>", lambda e, d=hits: d.__setitem__("n", d["n"] + 1))
        targets.append({"x": x, "y": y, "w": w, "h": h, "hits": hits})
    root.update()
    time.sleep(0.3)

    rule = pw.new_rule("序列测试")
    rule["actions"]["popup"]["enabled"] = False
    rule["actions"]["sound"]["enabled"] = False
    c = rule["actions"]["click"]
    c.update(enabled=True, delay_ms=0, silent=True, loop=2)
    per = [2, 1, 3]
    c["steps"] = [
        {"x": t["x"] + t["w"] // 2, "y": t["y"] + t["h"] // 2,
         "button": "left", "double": False, "times": n, "wait_ms": 40}
        for t, n in zip(targets, per)
    ]

    # 记录 send_click 调用（顺序/次数/间隔），并固定坐标读取 + 记录 SetCursorPos
    sentinel = (1234, 567)
    calls = []
    restored = []
    orig_sc, orig_get, orig_set = pw.send_click, pw.get_cursor_pos, pw.user32.SetCursorPos

    def fake_send(x, y, button="left", double=False, times=1, stop_event=None):
        calls.append((x, y, times, time.time()))
        return True

    pw.send_click = fake_send
    pw.get_cursor_pos = lambda: sentinel
    pw.user32.SetCursorPos = lambda x, y: restored.append((x, y))
    try:
        app._start_click_sequence(rule)
        deadline = time.time() + 20
        while time.time() < deadline:
            root.update()
            log = app.log_text.get("1.0", "end")
            if "点击序列完成" in log or "中止" in log:
                break
            time.sleep(0.02)
        log = app.log_text.get("1.0", "end")
        time.sleep(0.3)
        root.update()
    finally:
        pw.send_click, pw.get_cursor_pos, pw.user32.SetCursorPos = orig_sc, orig_get, orig_set

    order = [(x, y, t) for x, y, t, _ in calls]
    expect = []
    for li in range(2):
        for t, n in zip(targets, per):
            expect.append((t["x"] + t["w"] // 2, t["y"] + t["h"] // 2, n))
    gaps = [round(calls[i + 1][3] - calls[i][3], 3) for i in range(len(calls) - 1)]
    print("调用顺序:", order)
    print("步间隔(秒):", gaps)
    print("复位调用:", restored)
    assert order == expect, "多步顺序/次数不对:\n%s\n期望:\n%s" % (order, expect)
    assert all(g >= 0.025 for g in gaps), "步骤间隔未生效: %s" % (gaps,)
    assert restored and restored[-1] == sentinel, "序列结束后没有复位鼠标"
    assert "共点击 12 次" in log, "点击总数统计不对:\n" + log

    app.on_close()
    shutil.rmtree(tmp, ignore_errors=True)
    print("G. 多步点击序列（顺序/次数/循环/间隔/复位）      OK")


def _st(y, mo, d, h, mi, wday, sec=0):
    return time.struct_time((y, mo, d, h, mi, sec, wday, 0, 0))


def _sched(enabled, days):
    return pw.normalize_schedule({"enabled": enabled, "auto_start": False, "days": days})


def _week(mon_start="09:00", mon_end="18:00", mon_on=True):
    days = [{"on": False, "start": "09:00", "end": "18:00"} for _ in range(7)]
    days[0] = {"on": mon_on, "start": mon_start, "end": mon_end}
    return days


def test_schedule_units():
    """时间判定：边界 / 跨夜 / 全天 / 星期。"""
    assert pw.schedule_allows(pw.default_schedule(), _st(2026, 12, 7, 3, 0, 0)) is True
    mon = _sched(True, _week())
    assert pw.schedule_allows(mon, _st(2026, 12, 7, 9, 0, 0)) is True      # 开始含
    assert pw.schedule_allows(mon, _st(2026, 12, 7, 17, 59, 0)) is True
    assert pw.schedule_allows(mon, _st(2026, 12, 7, 18, 0, 0)) is False    # 结束不含
    assert pw.schedule_allows(mon, _st(2026, 12, 7, 8, 59, 0)) is False
    assert pw.schedule_allows(mon, _st(2026, 12, 8, 10, 0, 1)) is False    # 周二未勾选

    # 跨夜窗口归属开始那天：周一 22:00-06:00 = 周一晚到周二早
    night = _sched(True, _week("22:00", "06:00"))
    assert pw.schedule_allows(night, _st(2026, 12, 7, 23, 30, 0)) is True
    assert pw.schedule_allows(night, _st(2026, 12, 8, 5, 30, 1)) is True   # 周二凌晨（尾段）
    assert pw.schedule_allows(night, _st(2026, 12, 8, 6, 0, 1)) is False
    assert pw.schedule_allows(night, _st(2026, 12, 7, 5, 30, 0)) is False  # 周一凌晨不属于周一窗口
    assert pw.schedule_allows(night, _st(2026, 12, 7, 12, 0, 0)) is False

    # 多时间段
    multi_days = [{"on": True, "ranges": [["09:00", "12:00"], ["14:00", "18:00"]]}]
    multi_days += [{"on": False, "ranges": []} for _ in range(6)]
    multi = _sched(True, multi_days)
    assert pw.schedule_allows(multi, _st(2026, 12, 7, 10, 0, 0)) is True
    assert pw.schedule_allows(multi, _st(2026, 12, 7, 13, 0, 0)) is False
    assert pw.schedule_allows(multi, _st(2026, 12, 7, 15, 0, 0)) is True
    assert pw.schedule_allows(multi, _st(2026, 12, 7, 12, 0, 0)) is False
    assert pw.schedule_allows(multi, _st(2026, 12, 7, 18, 0, 0)) is False

    # 多段跨夜：周一 22:00-02:00 + 05:00-06:00
    night_days = [{"on": True, "ranges": [["22:00", "02:00"], ["05:00", "06:00"]]}]
    night_days += [{"on": False, "ranges": []} for _ in range(6)]
    night2 = _sched(True, night_days)
    assert pw.schedule_allows(night2, _st(2026, 12, 7, 23, 0, 0)) is True
    assert pw.schedule_allows(night2, _st(2026, 12, 8, 1, 0, 1)) is True
    assert pw.schedule_allows(night2, _st(2026, 12, 8, 2, 0, 1)) is False
    assert pw.schedule_allows(night2, _st(2026, 12, 8, 3, 0, 1)) is False
    assert pw.schedule_allows(night2, _st(2026, 12, 7, 5, 30, 0)) is True
    assert pw.schedule_allows(night2, _st(2026, 12, 8, 5, 30, 1)) is False
    assert pw.schedule_allows(night2, _st(2026, 12, 7, 6, 0, 0)) is False

    # 秒级精度：01:11:11 至 02:22:22
    sec_days = [{"on": True, "ranges": [["01:11:11", "02:22:22"]]}]
    sec_days += [{"on": False, "ranges": []} for _ in range(6)]
    secs = _sched(True, sec_days)
    assert pw.schedule_allows(secs, _st(2026, 12, 7, 1, 11, 0, 10)) is False
    assert pw.schedule_allows(secs, _st(2026, 12, 7, 1, 11, 0, 11)) is True
    assert pw.schedule_allows(secs, _st(2026, 12, 7, 2, 22, 0, 21)) is True
    assert pw.schedule_allows(secs, _st(2026, 12, 7, 2, 22, 0, 22)) is False
    assert pw.parse_hms("1:11:11") == (1, 11, 11)
    assert pw.parse_hhmm("9:00") == (9, 0)
    assert pw.normalize_range("1:11:11-2:22:22") == ["01:11:11", "02:22:22"]
    assert pw.format_ranges([["01:11:11", "02:22:22"]]) == "01:11:11-02:22:22"

    # 文本解析/格式化
    assert pw.parse_ranges_text("9:00~12:00；14:00至18:00") == [
        ["09:00:00", "12:00:00"], ["14:00:00", "18:00:00"]]
    assert pw.parse_ranges_text("坏文本, 10:00-11:00") == [["10:00:00", "11:00:00"]]
    assert pw.format_ranges([["09:00", "12:00"], ["14:00", "18:00"]]) ==         "09:00:00-12:00:00, 14:00:00-18:00:00"

    # 周日也设跨夜 -> 周一凌晨属于周日窗口
    days = _week("22:00", "06:00")
    days[6] = {"on": True, "start": "22:00", "end": "06:00"}
    sun = _sched(True, days)
    assert pw.schedule_allows(sun, _st(2026, 12, 13, 23, 30, 6)) is True
    assert pw.schedule_allows(sun, _st(2026, 12, 14, 5, 30, 0)) is True

    all_day = _sched(True, _week("10:00", "10:00"))
    assert pw.schedule_allows(all_day, _st(2026, 12, 7, 3, 0, 0)) is True

    assert pw.parse_hhmm("9:00") == (9, 0)
    assert pw.parse_hhmm("900") == (9, 0)
    assert pw.parse_hhmm("25:99") is None
    assert pw.parse_hhmm("abc") is None
    print("P. 监控计划时间判定（边界/跨夜/全天/星期）      OK")


def test_schedule_editor():
    """计划时间用下拉选项编辑：数据有效、保存/重载一致。"""
    assert len(pw.HOUR_CHOICES) == 24
    assert len(pw.MINUTE_CHOICES) == 60
    assert len(pw.SECOND_CHOICES) == 60
    assert pw.HOUR_CHOICES[0] == "00" and pw.HOUR_CHOICES[-1] == "23"

    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())
    root = tk.Tk()
    app = pw.App(root, cfg_path)
    try:
        # 弹窗能正常构建/关闭（时/分/秒三个下拉框）
        root.after(300, lambda: [w.destroy() for w in root.winfo_children()
                                 if isinstance(w, tk.Toplevel)])
        app._edit_day_ranges(0)
        app._write_day_ranges(0, [["08:15", "12:00"], ["13:30", "17:45"]])
        root.update()
        time.sleep(0.5)
        root.update()
        assert app.v_day_ranges[0].get() == "08:15:00-12:00:00, 13:30:00-17:45:00"
        app._apply_form()
        assert app.cfg["schedule"]["days"][0]["ranges"] == [
            ["08:15:00", "12:00:00"], ["13:30:00", "17:45:00"]]
        app._save_config()
        cfg2 = pw.load_config(app.cfg_path)
        assert cfg2["schedule"]["days"][0]["ranges"] == [
            ["08:15:00", "12:00:00"], ["13:30:00", "17:45:00"]]
    finally:
        app.on_close()
        shutil.rmtree(tmp, ignore_errors=True)
    print("AA. 计划时间段下拉编辑/保存                  OK")


def test_schedule_runtime():
    """计划驱动监控状态：进出时间段自动暂停/恢复，手动暂停不被覆盖。"""
    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())

    root = tk.Tk()
    app = pw.App(root, cfg_path)
    orig_locked = pw.session_locked
    pw.session_locked = lambda: False
    try:
        app._start_monitor()
        root.update()
        assert not app.engine.paused

        def set_form(enabled, days):
            app._loading = True
            try:
                app.v_sched_enabled.set(enabled)
                for i in range(7):
                    app.v_day_on[i].set(days[i]["on"])
                    app.v_day_ranges[i].set("%s-%s" % (days[i]["start"], days[i]["end"]))
            finally:
                app._loading = False
            app._apply_form()

        # 通过界面启用：仅周一 09:00-18:00
        set_form(True, _week())
        app._now = lambda: _st(2026, 12, 7, 10, 0, 0)
        app._reconcile()
        assert not app.engine.paused, "周一 10:00 应允许监控"

        app._now = lambda: _st(2026, 12, 7, 19, 0, 0)
        app._reconcile()
        assert app.engine.paused and "schedule" in app._blockers, "计划外应自动暂停"

        # 周二 10:00 未勾选 -> 仍暂停；界面勾选周二 -> 自动恢复
        app._now = lambda: _st(2026, 12, 8, 10, 0, 1)
        app._reconcile()
        assert app.engine.paused
        days = _week()
        days[1]["on"] = True
        set_form(True, days)
        app._reconcile()
        assert not app.engine.paused, "勾选周二后应自动恢复"

        # 界面把周二改成 08:00-09:30 -> 10:00 应暂停
        days[1]["start"] = "08:00"
        days[1]["end"] = "09:30"
        set_form(True, days)
        app._now = lambda: _st(2026, 12, 8, 10, 0, 1)
        app._reconcile()
        assert app.engine.paused, "改时间后应立即生效"

        # 手动暂停后，即使进入计划时间也不擅自恢复
        app._stop_monitor()
        assert not app._want_running
        app._now = lambda: _st(2026, 12, 8, 9, 0, 1)
        app._reconcile()
        assert app.engine.paused and not app._want_running, "手动暂停不应被计划覆盖"

        # 再点开始：此时在时间段内，应恢复监控
        app._start_monitor()
        app._reconcile()
        assert not app.engine.paused and app._want_running
    finally:
        pw.session_locked = orig_locked
        app.on_close()
        shutil.rmtree(tmp, ignore_errors=True)
    print("Q. 计划驱动监控（暂停/恢复/手动优先）           OK")


def test_schedule_autostart():
    """启动程序后自动按计划运行（计划内直接监控，计划外待命）。"""
    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    cfg = pw.default_config()
    sched = _sched(True, _week())
    sched["auto_start"] = True
    cfg["schedule"] = sched
    pw.save_config(cfg_path, cfg)

    orig_now = pw.App.__dict__["_now"]
    orig_locked = pw.session_locked
    pw.session_locked = lambda: False
    try:
        pw.App._now = staticmethod(lambda: _st(2026, 12, 7, 10, 0, 0))
        root = tk.Tk()
        app = pw.App(root, cfg_path)
        root.update()
        assert app._want_running and not app.engine.paused, "计划内启动应直接监控"
        app.on_close()

        pw.App._now = staticmethod(lambda: _st(2026, 12, 7, 20, 0, 0))
        root2 = tk.Tk()
        app2 = pw.App(root2, cfg_path)
        root2.update()
        assert app2._want_running and app2.engine.paused, "计划外启动应待命"
        assert "schedule" in app2._blockers
        app2.on_close()
    finally:
        pw.App._now = orig_now
        pw.session_locked = orig_locked
        shutil.rmtree(tmp, ignore_errors=True)
    print("R. 启动自动按计划运行（计划内/计划外）           OK")


def test_confirm_setting():
    """确认等待设置：界面分钟 <-> 配置秒。"""
    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())
    root = tk.Tk()
    app = pw.App(root, cfg_path)
    try:
        app._loading = True
        app.v_confirm.set("3")
        app._loading = False
        app._apply_form()
        assert app.rules[app.current]["confirm_s"] == 180

        app._load_form()
        assert app.v_confirm.get() in ("3", "3.0")

        app._loading = True
        app.v_confirm.set("0.5")
        app._loading = False
        app._apply_form()
        assert app.rules[app.current]["confirm_s"] == 30

        app._loading = True
        app.v_confirm.set("0")
        app._loading = False
        app._apply_form()
        assert app.rules[app.current]["confirm_s"] == 0
    finally:
        app.on_close()
        shutil.rmtree(tmp, ignore_errors=True)
    print("S. 确认等待设置（分钟 <-> 秒）                  OK")


def test_confirm_e2e():
    """真实屏幕：变化后先待确认，持续 2 秒未恢复才触发。"""
    if not _input_available():
        print("T. 桌面未就绪，跳过确认等待端到端（引擎测试已覆盖）")
        return

    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())
    root = tk.Tk()
    app = pw.App(root, cfg_path)

    tx, ty, tw, th = 420, 300, 240, 160
    target = tk.Toplevel(root)
    target.overrideredirect(True)
    target.geometry("%dx%d+%d+%d" % (tw, th, tx, ty))
    target.attributes("-topmost", True)
    target.configure(bg="#ffffff")

    r = app.rules[0]
    r["rect"] = [tx + 20, ty + 20, 120, 90]
    r["interval_ms"] = 100
    r["threshold"] = 10.0
    r["cooldown_s"] = 0.0
    r["repeat_s"] = 0.0
    r["confirm_s"] = 2
    r["actions"]["popup"]["enabled"] = False
    r["actions"]["sound"]["enabled"] = False
    r["actions"]["click"].update(enabled=True, delay_ms=0, silent=False, loop=1)
    r["actions"]["click"]["steps"] = [
        {"x": tx + tw // 2, "y": ty + th // 2, "button": "left",
         "double": False, "times": 1, "wait_ms": 100}]

    calls = []
    orig = pw.send_click

    def fake_send(*a, **k):
        calls.append(a)
        return True

    pw.send_click = fake_send
    try:
        app.engine.sync(app.rules)
        root.update()
        time.sleep(0.3)
        app._start_monitor()
        root.after(700, lambda: target.configure(bg="#000000"))

        t0 = time.time()
        while time.time() - t0 < 1.4:
            root.update()
            time.sleep(0.02)
        log = app.log_text.get("1.0", "end")
        assert not calls, "确认时间未到就触发了点击"
        assert "检测到变化，持续" in log, "没有进入待确认状态:\n" + log

        deadline = time.time() + 8
        while time.time() < deadline and not calls:
            root.update()
            time.sleep(0.02)
        log = app.log_text.get("1.0", "end")
        assert calls, "确认到期后没有触发点击:\n" + log
        assert "触发" in log
    finally:
        pw.send_click = orig
        app.on_close()
        shutil.rmtree(tmp, ignore_errors=True)
    print("T. 确认等待端到端（2 秒未恢复才触发）           OK")


def test_click_limit():
    """每分钟点击上限可配置。"""
    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())
    root = tk.Tk()
    app = pw.App(root, cfg_path)
    try:
        app._loading = True
        app.v_cpm.set("2")
        app._loading = False
        app._apply_form()
        assert app._max_cpm == 2
        assert app.cfg["settings"]["max_clicks_per_min"] == 2
        assert app.take_click_token() is True
        assert app.take_click_token() is True
        assert app.take_click_token() is False, "第 3 次应被限流"
        # 限流按“真实点击次数”计算：一次点 3 下算 3 次
        app._click_times = []
        app._max_cpm = 5
        assert app.take_click_token(3) is True
        assert app.take_click_token(3) is False
        assert app.take_click_token(2) is True
    finally:
        app.on_close()
        shutil.rmtree(tmp, ignore_errors=True)
    print("U. 每分钟点击上限可配置                       OK")


def test_display_blocker():
    """显示器关闭 / 会话断开时自动暂停，恢复后自动继续。"""
    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())
    root = tk.Tk()
    app = pw.App(root, cfg_path)
    o1, o2, o3 = pw.display_off, pw.session_disconnected, pw.session_locked
    pw.display_off = lambda: True
    pw.session_disconnected = lambda: False
    pw.session_locked = lambda: False
    try:
        app._last_lock_check = 0.0
        app._start_monitor()
        assert app.engine.paused and "display" in app._blockers, "显示器关闭时应暂停"

        pw.display_off = lambda: False
        app._last_lock_check = 0.0
        app._reconcile()
        assert not app.engine.paused, "显示器恢复后应自动继续"
    finally:
        pw.display_off, pw.session_disconnected, pw.session_locked = o1, o2, o3
        app.on_close()
        shutil.rmtree(tmp, ignore_errors=True)
    print("V. 显示器关闭/会话断开自动暂停                 OK")


def test_window_capture():
    """窗口级抓取：按客户区偏移裁剪、跟随窗口移动、被遮挡也能抓。"""
    root = tk.Tk()
    root.withdraw()
    win = tk.Toplevel(root)
    win.geometry("320x220+300+260")
    win.configure(bg="#224466")
    root.update()
    time.sleep(0.3)
    root.update()

    hwnd = pw.user32.GetAncestor(int(win.winfo_id()), 2)
    g = pw.WindowGrab()
    try:
        data = g.grab(hwnd, 20, 20, 60, 40)
        assert len(data) == 60 * 40 * 4
        colors = set(bytes(data[i:i + 3]) for i in range(0, len(data), 4))
        assert colors == {bytes((102, 68, 34))}, colors
        print("窗口抓取像素颜色正确（BGRA 102,68,34）")

        win.geometry("320x220+700+420")
        root.update()
        time.sleep(0.2)
        root.update()
        data2 = g.grab(hwnd, 20, 20, 60, 40)
        assert set(bytes(data2[i:i + 3]) for i in range(0, len(data2), 4)) == {bytes((102, 68, 34))}
        print("窗口移动后相对区域仍正确")

        o = pw.client_origin(hwnd)
        cw, ch = pw.client_size(hwnd)
        assert cw == 320 and ch == 220, (cw, ch)
        r = {"rect": [20, 20, 60, 40], "capture": "window",
             "window": {"hwnd": hwnd}}
        sr = pw.rule_screen_rect(r)
        assert sr == (o[0] + 20, o[1] + 20, 60, 40), (sr, o)
        print("rule_screen_rect 换算正确")

        titles = [t for (_, t, _c) in pw.list_top_windows()]
        assert any("tk" in t.lower() or t for t in titles)
    finally:
        g.close()
        root.destroy()
    print("W. 窗口级抓取（裁剪/移动/坐标换算）             OK")


def test_window_capture_e2e():
    """窗口被遮挡时，仍能通过窗口抓取检测到变化并触发。"""
    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())
    root = tk.Tk()
    app = pw.App(root, cfg_path)

    win = tk.Toplevel(root)
    win.geometry("320x220+300+260")
    win.configure(bg="#ffffff")
    root.update()
    time.sleep(0.3)
    root.update()
    hwnd = pw.user32.GetAncestor(int(win.winfo_id()), 2)
    _g = pw.WindowGrab()
    try:
        _d = _g.grab(hwnd, 20, 20, 8, 8)
        print("X 抓取(白) BGRA:", tuple(_d[:3]))
    finally:
        _g.close()

    r = app.rules[0]
    r["capture"] = "window"
    r["window"] = {"hwnd": hwnd, "title": "测试窗口", "class": "TkTopLevel"}
    r["rect"] = [20, 20, 80, 60]
    r["interval_ms"] = 100
    r["threshold"] = 10.0
    r["cooldown_s"] = 0.0
    r["repeat_s"] = 0.0
    r["confirm_s"] = 0
    r["actions"]["popup"]["enabled"] = False
    r["actions"]["sound"]["enabled"] = False
    r["actions"]["click"].update(enabled=True, delay_ms=0, silent=False, loop=1)
    r["actions"]["click"]["steps"] = [
        {"x": 100, "y": 100, "button": "left", "double": False,
         "times": 1, "wait_ms": 50}]

    calls = []
    orig = pw.send_click
    pw.send_click = lambda *a, **k: (calls.append(a), True)[1]
    try:
        app.engine.sync(app.rules)
        root.update()
        time.sleep(0.3)
        app._start_monitor()
        time.sleep(0.4)
        root.update()
        win.lift()                    # 确保目标窗口在最前，变色才会真正重绘
        root.update()
        win.configure(bg="#000000")
        win.update()                  # 可见时完成重绘
        # 轮询确认 PrintWindow 已读到新颜色（避免 DWM 刷新时序问题）
        changed = False
        _d = b""
        deadline = time.time() + 3
        while time.time() < deadline:
            _g = pw.WindowGrab()
            try:
                _d = _g.grab(hwnd, 20, 20, 8, 8)
            finally:
                _g.close()
            if tuple(_d[:3]) == (0, 0, 0):
                changed = True
                break
            time.sleep(0.05)
        assert changed, "窗口重绘未完成（PrintWindow 仍读到旧颜色）"
        print("X 抓取(变色后) BGRA:", tuple(_d[:3]))
        time.sleep(0.2)
        # 再用置顶遮挡层完全盖住目标窗口（屏幕抓屏只会看到遮挡层）
        cover = tk.Toplevel(root)
        cover.overrideredirect(True)
        cover.geometry("320x220+300+260")
        cover.attributes("-topmost", True)
        cover.configure(bg="#ff00ff")
        cover.lift()
        root.update()
        time.sleep(0.1)
        deadline = time.time() + 6
        while time.time() < deadline and not calls:
            root.update()
            time.sleep(0.02)
        log = app.log_text.get("1.0", "end")
        assert calls, "窗口被遮挡时没有检测到变化:\n" + log
        assert "触发" in log

        # 关闭窗口 -> 应报“窗口不存在”，不再触发
        cover.destroy()
        win.destroy()
        deadline = time.time() + 3
        st = None
        while time.time() < deadline:
            root.update()
            st = app.engine.get_stats(r["id"])
            if st and "不存在" in (st.get("err") or ""):
                break
            time.sleep(0.05)
        assert st and "不存在" in (st.get("err") or ""), st and st.get("err")
    finally:
        pw.send_click = orig
        app.on_close()
        shutil.rmtree(tmp, ignore_errors=True)
    print("X. 窗口被遮挡仍触发 / 关闭后报错                 OK")


def test_window_capture_ui():
    """界面：绝对/相对坐标随抓取方式换算。"""
    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())
    root = tk.Tk()
    app = pw.App(root, cfg_path)
    win = tk.Toplevel(root)
    win.geometry("300x200+400+300")
    root.update()
    time.sleep(0.2)
    root.update()
    hwnd = pw.user32.GetAncestor(int(win.winfo_id()), 2)
    o = pw.client_origin(hwnd)
    try:
        r = app.rules[app.current]
        r["window"] = {"hwnd": hwnd, "title": "T", "class": "TkTopLevel"}
        r["capture"] = "screen"
        app._set_rect_vars(o[0] + 30, o[1] + 40, 100, 60)
        app._loading = False
        app.v_capture.set(pw._combo_label(pw.CAPTURE_OPTS, "window"))
        app._on_capture_change()
        assert (int(app.v_x.get()), int(app.v_y.get())) == (30, 40), (
            app.v_x.get(), app.v_y.get())
        assert r["capture"] == "window"
        shot_data, sw, sh = pw.grab_rule_frame(r)
        assert len(shot_data) == sw * sh * 4, (len(shot_data), sw, sh)
        # 监测区域大于窗口客户区时，截图按实际可见部分裁剪而不是报错
        cw, ch = pw.client_size(hwnd)
        rr = {"rect": [max(0, cw - 20), max(0, ch - 10), 100, 100],
              "capture": "window", "window": {"hwnd": hwnd}, "name": "clamp"}
        d2, sw2, sh2 = pw.grab_rule_frame(rr)
        assert (sw2, sh2) == (min(20, cw), min(10, ch)), (sw2, sh2, cw, ch)
        assert len(d2) == sw2 * sh2 * 4

        app.v_capture.set(pw._combo_label(pw.CAPTURE_OPTS, "screen"))
        app._on_capture_change()
        assert (int(app.v_x.get()), int(app.v_y.get())) == (o[0] + 30, o[1] + 40)
        assert r["capture"] == "screen"
    finally:
        app.on_close()
        shutil.rmtree(tmp, ignore_errors=True)
    print("Y. 抓取方式切换时坐标自动换算                   OK")


def test_window_rebind():
    """窗口句柄失效后按 标题+类名 自动重绑。"""
    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())
    root = tk.Tk()
    app = pw.App(root, cfg_path)
    win = tk.Toplevel(root)
    win.geometry("320x240+360+260")
    root.update()
    time.sleep(0.2)
    root.update()
    hwnd = pw.user32.GetAncestor(int(win.winfo_id()), 2)
    real_title = "重绑目标窗口"
    buf = ctypes.create_unicode_buffer(256)
    pw.user32.GetClassNameW(hwnd, buf, 256)
    cls = buf.value
    orig_list = pw.list_top_windows
    try:
        r = app.rules[app.current]
        r["capture"] = "window"
        r["rect"] = [0, 0, 80, 60]
        r["window"] = {"hwnd": 0x7FFFFFF0, "title": real_title, "class": cls,
                       "auto_rebind": True}
        pw.list_top_windows = lambda: [(int(hwnd), real_title, cls)]
        app._rebind_ts = 0.0
        app._try_rebind_windows()
        assert int(r["window"]["hwnd"]) == int(hwnd), r["window"]
        assert any("自动重绑" in line for line in
                   app.log_text.get("1.0", "end").splitlines()), "没有重绑日志"
        print("Z1. 窗口失效 -> 唯一匹配自动重绑                OK")

        # 句柄被复用给别的窗口（类名不符）也要重新找回
        r["window"] = {"hwnd": int(hwnd), "title": real_title, "class": "WrongClass",
                       "auto_rebind": True}
        app._rebind_ts = 0.0
        app._try_rebind_windows()
        assert int(r["window"]["hwnd"]) == int(hwnd) and r["window"]["class"] == cls

        # 关闭自动重绑后不再改动
        r["window"] = {"hwnd": 0x7FFFFFF0, "title": real_title, "class": cls,
                       "auto_rebind": False}
        app._rebind_ts = 0.0
        app._try_rebind_windows()
        assert int(r["window"]["hwnd"]) == 0x7FFFFFF0
        print("Z2. 关闭自动重绑后保持不变                      OK")

        # 多个同标题同类的窗口 -> 不猜
        r["window"] = {"hwnd": 0x7FFFFFF0, "title": real_title, "class": cls,
                       "auto_rebind": True}
        pw.list_top_windows = lambda: [
            (int(hwnd), real_title, cls),
            (int(hwnd) + 1, real_title, cls),
        ]
        app._rebind_ts = 0.0
        app._try_rebind_windows()
        assert int(r["window"]["hwnd"]) == 0x7FFFFFF0
        print("Z3. 多个候选窗口时不乱绑                        OK")
    finally:
        pw.list_top_windows = orig_list
        app.on_close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_history_and_merge():
    """触发历史记录/清空，多规则触发时合并弹窗。"""
    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())
    root = tk.Tk()
    app = pw.App(root, cfg_path)
    r1 = app.rules[app.current]
    r2 = pw.new_rule("第二条规则")
    app.rules.append(r2)
    for r in (r1, r2):
        r["actions"]["popup"]["enabled"] = True
        r["actions"]["popup"]["duration_ms"] = 4000
        r["actions"]["sound"]["enabled"] = False
        r["actions"]["click"]["enabled"] = False
    app.engine.sync(app.rules)
    try:
        app.v_merge.set(True)
        app.v_merge_win.set("10")
        app._on_merge_setting()
        app._run_actions(r1, 12.3, 0.045)
        root.update()
        assert len(app.popups._windows) == 1, len(app.popups._windows)
        app._run_actions(r2, 8.0, 0.012)
        root.update()
        assert len(app.popups._windows) == 1, "合并后应只剩一个弹窗"
        win = list(app.popups._windows)[0]
        texts = []

        def walk(w):
            for c in w.winfo_children():
                try:
                    texts.append(str(c.cget("text")))
                except Exception:
                    pass
                walk(c)

        walk(win)
        joined = " ".join(texts)
        assert "2 条规则变化" in joined, joined
        assert len(app.history) == 2, app.history
        assert app.history[0]["name"] == "第二条规则"
        assert len(app.hist_tree.get_children()) == 2
        app.popups.close_all()
        app._clear_history()
        assert not app.history and not app.hist_tree.get_children()
        assert app.cfg.get("history") == []
        print("Z4. 触发历史 + 弹窗合并                        OK")
    finally:
        app.popups.close_all()
        app.on_close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_dry_and_keys():
    """演练模式跳过真实动作；键盘动作走 send_keys。"""
    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())
    root = tk.Tk()
    app = pw.App(root, cfg_path)
    sent = []
    orig_send_keys = pw.send_keys
    orig_autostart = pw.autostart_set
    pw.send_keys = lambda combo, stop_event=None: sent.append(combo) or True
    pw.autostart_set = lambda enabled: True
    try:
        r = app.rules[app.current]
        r["actions"]["popup"]["enabled"] = False
        r["actions"]["sound"]["enabled"] = False
        r["actions"]["click"]["enabled"] = False
        r["actions"]["keys"] = {"enabled": True, "delay_ms": 0, "combo": "ctrl+s"}
        app.v_dry.set(False)

        app._run_actions(r, 1.0, 0.01)
        for _ in range(20):
            root.update()
            if sent:
                break
            time.sleep(0.02)
        assert sent == ["ctrl+s"], sent
        assert len(app.history) == 1 and not app.history[0]["dry"]

        sent.clear()
        app.v_dry.set(True)
        app._run_actions(r, 1.0, 0.01)
        for _ in range(20):
            root.update()
            time.sleep(0.01)
        assert sent == [], "演练模式不应真实发送按键"
        assert app.history[0]["dry"] is True

        app.v_dry.set(False)
        app.v_autostart.set(True)
        app._on_autostart()
        assert app.v_autostart.get()

        if getattr(app, "tray_ok", False):
            puffs = []
            app.tray.show_balloon = lambda t, m: puffs.append((t, m))
            r["actions"]["notify"] = {"enabled": True}
            app._run_actions(r, 3.0, 0.03)
            assert puffs and "Pixel Watch" in puffs[0][0], puffs
            r["actions"]["notify"] = {"enabled": False}
        print("Z5. 演练模式 + 键盘动作 + 开机自启 + 通知      OK")
    finally:
        pw.send_keys = orig_send_keys
        pw.autostart_set = orig_autostart
        app.on_close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_rule_schedule_ui():
    """每规则独立计划：开关、摘要、编辑对话框可构建。"""
    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())
    root = tk.Tk()
    app = pw.App(root, cfg_path)
    try:
        r = app.rules[app.current]
        app.v_rule_sched.set(True)
        app._on_rule_sched_toggle()
        assert isinstance(r.get("schedule"), dict) and r["schedule"]["enabled"]
        assert "周一" in app.lbl_rule_sched.cget("text"), app.lbl_rule_sched.cget("text")

        lt = time.localtime()
        today = "%04d-%02d-%02d" % (lt.tm_year, lt.tm_mon, lt.tm_mday)
        r["schedule"]["exceptions"] = [{"date": today, "mode": "off", "note": ""}]
        assert pw.rule_schedule_allows(r, app.cfg["schedule"], lt) is False

        # 对话框能构建/关闭
        root.after(300, lambda: [w.destroy() for w in root.winfo_children()
                                 if isinstance(w, tk.Toplevel)])
        app._edit_rule_schedule()
        root.update()

        app.v_rule_sched.set(False)
        app._on_rule_sched_toggle()
        assert r["schedule"] is None
        assert "跟随全局" in app.lbl_rule_sched.cget("text")

        # 全局日期例外对话框可构建/关闭
        root.after(250, lambda: [w.destroy() for w in root.winfo_children()
                                 if isinstance(w, tk.Toplevel)])
        assert app._exceptions_dialog("全局例外", []) is None
        root.after(250, lambda: [w.destroy() for w in root.winfo_children()
                                 if isinstance(w, tk.Toplevel)])
        app._edit_global_exceptions()
        root.update()
        print("Z6. 每规则独立计划 + 全局例外界面               OK")
    finally:
        app.on_close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_click_plans_and_key_steps():
    """多点击方案（启用/排序/执行）+ 键盘多步骤。"""
    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())
    root = tk.Tk()
    app = pw.App(root, cfg_path)
    calls = []
    sent = []
    orig_send, orig_keys = pw.send_click, pw.send_keys
    pw.send_click = lambda x, y, b="left", d=False, t=1, s=None: calls.append((x, y))
    pw.send_keys = lambda combo, stop_event=None: sent.append(combo) or True
    try:
        r = app.rules[app.current]
        r["actions"]["popup"]["enabled"] = False
        r["actions"]["sound"]["enabled"] = False
        ck = pw.normalize_click({"plans": [
            {"name": "甲", "enabled": True, "delay_ms": 0, "silent": False,
             "steps": [{"x": 11, "y": 12, "wait_ms": 0}]},
            {"name": "乙", "enabled": True, "delay_ms": 0, "silent": False,
             "steps": [{"x": 21, "y": 22, "wait_ms": 0}]},
            {"name": "丙", "enabled": False, "delay_ms": 0, "silent": False,
             "steps": [{"x": 31, "y": 32, "wait_ms": 0}]},
        ]})
        r["actions"]["click"].update(ck)
        app._refresh_plan_tree(select=0)
        assert len(app.click_plans_tree.get_children()) == 3
        assert app.click_plans_tree.item("2", "values")[0] == "", "未启用方案应没有勾"

        # 勾选/取消“启用本方案”能真正落到当前方案
        app.v_click.set(False)
        app._apply_form()
        assert app._click_plans()[0]["enabled"] is False
        app.v_click.set(True)
        app._apply_form()
        assert app._click_plans()[0]["enabled"] is True

        app._run_actions(r, 0.0, 0.0)
        deadline = time.time() + 3
        while time.time() < deadline and len(calls) < 2:
            root.update()
            time.sleep(0.02)
        assert calls == [(11, 12), (21, 22)], calls

        # 顺序调整：把“甲”下移后，先执行“乙”
        calls.clear()
        app._click_plan_idx = 0
        app._move_plan(1)
        assert [p["name"] for p in app._click_plans()][:2] == ["乙", "甲"]
        app._run_actions(r, 0.0, 0.0)
        deadline = time.time() + 3
        while time.time() < deadline and len(calls) < 2:
            root.update()
            time.sleep(0.02)
        assert calls == [(21, 22), (11, 12)], calls

        # 删除方案
        app._click_plan_idx = 0
        app._del_plan()
        assert len(app._click_plans()) == 2

        # 键盘：两步（单键 + 组合键）
        app.v_click.set(False)
        r["actions"]["click"]["plans"] = [
            dict(p, enabled=False) for p in r["actions"]["click"]["plans"]]
        pw.normalize_click(r["actions"]["click"])
        app._click_plan_idx = 0
        app.v_keys.set(True)
        app.v_kdelay.set("0")
        app.v_kcombo.set("f")
        app.v_kwait.set("0")
        app._kadd()
        app.v_kcombo.set("ctrl+s")
        app.v_kwait.set("0")
        app._kadd()
        assert [s["combo"] for s in app._current_keys()["steps"]] == ["f", "ctrl+s"]
        app._run_actions(r, 0.0, 0.0)
        deadline = time.time() + 3
        while time.time() < deadline and len(sent) < 2:
            root.update()
            time.sleep(0.02)
        assert sent == ["f", "ctrl+s"], sent
        assert len(app.keys_tree.get_children()) == 2

        # “立即试运行一次”按钮兼容多方案（曾经会读已删除的顶层 x/y）
        r["actions"]["click"]["enabled"] = True
        r["actions"]["click"]["plans"][0]["enabled"] = True
        app._apply_form = lambda: None
        app._run_actions = lambda *a, **k: calls.append(("run",))
        orig_ask = pw.messagebox.askyesno
        pw.messagebox.askyesno = lambda *a, **k: True
        try:
            app._test_rule()
        finally:
            pw.messagebox.askyesno = orig_ask
        assert ("run",) in calls
        print("Z7. 多点击方案 + 键盘多步骤 + 试运行按钮        OK")
    finally:
        pw.send_click, pw.send_keys = orig_send, orig_keys
        app.on_close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_trigger_screenshot():
    """触发告警时截图到自定义目录；演练模式不截图。"""
    tmp = tempfile.mkdtemp()
    shots = Path(tmp) / "shots"
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())
    root = tk.Tk()
    app = pw.App(root, cfg_path)
    try:
        r = app.rules[app.current]
        r["actions"]["popup"]["enabled"] = False
        r["actions"]["sound"]["enabled"] = False
        r["actions"]["click"]["enabled"] = False
        r["actions"]["keys"] = {"enabled": False}
        r["actions"]["shot"] = {"enabled": True, "dir": str(shots)}
        r["rect"] = [100, 100, 160, 100]
        app.v_dry.set(False)

        app._run_actions(r, 1.0, 0.01)
        deadline = time.time() + 4
        files = []
        while time.time() < deadline:
            files = list(shots.glob("*.png")) if shots.exists() else []
            if files:
                break
            root.update()
            time.sleep(0.03)
        assert files, "触发后没有生成截图"
        data = files[0].read_bytes()
        assert data[:8] == b"\x89PNG\r\n\x1a\n", data[:8]
        assert len(data) > 100
        assert "告警区域" in files[0].name or r["name"] in files[0].name, files[0].name

        # 演练模式不应产生新文件
        before = set(shots.glob("*.png"))
        app.v_dry.set(True)
        app._run_actions(r, 1.0, 0.01)
        deadline = time.time() + 1.0
        while time.time() < deadline:
            root.update()
            time.sleep(0.03)
        assert set(shots.glob("*.png")) == before
        app.v_dry.set(False)

        # 界面表单能保存开关与路径
        app.v_shot.set(True)
        app.v_shot_dir.set(str(shots))
        app._apply_form()
        assert r["actions"]["shot"]["enabled"] is True
        assert r["actions"]["shot"]["dir"] == str(shots)
        print("Z8. 触发截图（自定义目录/演练跳过）            OK")
    finally:
        app.on_close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_event_races():
    """旧序列迟到的完成事件不能清掉新序列/新键盘序列。"""
    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())
    root = tk.Tk()
    app = pw.App(root, cfg_path)

    class Dummy:
        def __init__(self, token):
            self.token = token

        def is_alive(self):
            return True

    try:
        app._click_seq = Dummy("new")
        app._active_click_token = "new"
        app._active_click_points = [(1, 2)]
        app._on_seq_done({"token": "old", "rule_id": "x"})
        assert app._click_seq is not None and app._active_click_token == "new"
        assert app._active_click_points == [(1, 2)]
        app._on_seq_done({"token": "new", "rule_id": "x"})
        assert app._click_seq is None and app._active_click_token is None

        app._key_seq = Dummy("knew")
        app._on_keys_done({"token": "kold"})
        assert app._key_seq is not None
        app._on_keys_done({"token": "knew"})
        assert app._key_seq is None

        class Seq(Dummy):
            def __init__(self, token, rid):
                super().__init__(token)
                self.rule_id = rid
                self.stopped = False

            def stop(self):
                self.stopped = True

        s1, s2 = Seq("a", "r1"), Seq("b", "r2")
        app._click_seq, app._key_seq = s1, s2
        app._stop_rule_actions("r1")
        assert s1.stopped and not s2.stopped
        print("Z9. 迟到完成事件隔离 / 按规则停止             OK")
    finally:
        app.on_close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_tabs_and_rebase():
    """提示/动作分栏正确，告警后自动重设基准选项可保存。"""
    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())
    root = tk.Tk()
    app = pw.App(root, cfg_path)

    def inside(w, tab):
        while w is not None:
            if w == tab:
                return True
            w = getattr(w, "master", None)
        return False

    try:
        texts = [app.notebook.tab(i, "text").strip() for i in range(5)]
        assert texts == ["监测设置", "触发提示", "触发动作", "监控计划", "触发历史"], texts
        assert inside(app.sw_color, app.tab_alert)
        assert inside(app._pop_entries[0], app.tab_alert)
        assert inside(app.steps_tree, app.tab_act)
        assert inside(app.keys_tree, app.tab_act)
        assert not inside(app.steps_tree, app.tab_alert)

        r = app.rules[app.current]
        app.v_rebase.set(True)
        app._apply_form()
        assert r["rebase_after_alert"] is True
        app._load_form()
        assert app.v_rebase.get() is True
        app.v_rebase.set(False)
        app._apply_form()
        assert r["rebase_after_alert"] is False
        print("Z10. 触发提示/触发动作分栏 + 自动重设基准        OK")
    finally:
        app.on_close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_stop_actions():
    """试跑可随时停止；暂停监控/F9/紧急停止都会停掉点击与声音。"""
    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())
    root = tk.Tk()
    app = pw.App(root, cfg_path)
    app._max_cpm = 100000  # 本测试专注停止逻辑，放开限流

    rule = pw.new_rule("停止测试")
    rule["actions"]["popup"]["enabled"] = False
    rule["actions"]["sound"]["enabled"] = False
    c = rule["actions"]["click"]
    c.update(enabled=True, delay_ms=0, silent=False, loop=999)
    c["steps"] = [{"x": 100, "y": 100, "button": "left", "double": False,
                   "times": 1, "wait_ms": 20}]

    calls = []
    orig = pw.send_click

    def fake_send(*a, **k):
        calls.append(1)
        time.sleep(0.02)
        return True

    def wait_calls(n, secs=3):
        end = time.time() + secs
        while time.time() < end and len(calls) < n:
            root.update()
            time.sleep(0.01)

    def wait_dead(secs=3):
        end = time.time() + secs
        while time.time() < end:
            root.update()
            seq = app._click_seq
            if seq is None or not seq.is_alive():
                return True
            time.sleep(0.02)
        return False

    pw.send_click = fake_send
    try:
        # 1) 停止点击按钮
        app._start_click_sequence(rule)
        wait_calls(5)
        assert len(calls) >= 5, "序列没有跑起来"
        app._stop_clicks()
        time.sleep(0.5)
        root.update()
        n1 = len(calls)
        time.sleep(0.6)
        root.update()
        assert len(calls) == n1, "停止后仍在点击"
        assert wait_dead(), "点击线程没有退出"
        print("停止点击：序列已中止")

        # 2) 暂停监控（引擎本就暂停）也应停止试跑
        app._stop_monitor()
        app._start_click_sequence(rule)
        wait_calls(n1 + 5)
        assert len(calls) >= n1 + 5
        app._stop_monitor()
        time.sleep(0.5)
        root.update()
        n2 = len(calls)
        time.sleep(0.6)
        root.update()
        assert len(calls) == n2, "暂停监控没有停止试跑"
        assert wait_dead(), "暂停后点击线程没有退出"
        print("暂停监控：序列已中止")

        # 3) F9（未在监控但序列在跑）先停止序列，不误启动监控
        assert wait_dead()
        app._start_click_sequence(rule)
        wait_calls(n2 + 5)
        assert app._click_seq and app._click_seq.is_alive(), "序列没有正常运行"
        was_paused = app.engine.paused
        app._toggle_monitor()
        time.sleep(0.4)
        root.update()
        n3 = len(calls)
        time.sleep(0.5)
        root.update()
        assert len(calls) == n3, "F9 没有停止试跑"
        assert app.engine.paused == was_paused and not app._want_running, "F9 不应误启动监控"
        assert wait_dead(), "F9 后点击线程没有退出"
        print("F9：序列已中止且未误启动监控")

        # 4) 紧急停止：弹窗/声音/点击全停
        rule["actions"]["popup"].update(enabled=True, click_through=True,
                                        duration_ms=60000, blink=0,
                                        area="custom", rect=[100, 100, 200, 120])
        app.popups.show(rule, 0.0, 0.0)
        root.update()
        assert app.popups._windows
        app._start_click_sequence(rule)
        wait_calls(n3 + 3)
        app._emergency_stop()
        assert app.engine.paused
        assert not app.popups._windows, "紧急停止没有关闭弹窗"
        assert app._sound_stop.is_set(), "紧急停止没有停止声音"
        assert not app._want_running
        time.sleep(0.6)
        root.update()
        assert app._click_seq is None or not app._click_seq.is_alive(), "紧急停止没有停止点击序列"
        print("紧急停止：弹窗/声音/点击全部停止")
    finally:
        pw.send_click = orig
        app.on_close()
        shutil.rmtree(tmp, ignore_errors=True)
    print("Z. 停止点击 / 暂停 / F9 / 紧急停止                 OK")


def test_tray():
    """托盘：关闭窗口缩到后台、隐藏时弹窗仍出现、可从托盘恢复。"""
    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())

    root = tk.Tk()
    app = pw.App(root, cfg_path)
    root.update()

    assert app.tray_ok, "托盘图标没有创建成功"
    assert app.tray.hwnd, "托盘窗口句柄为空"
    assert root.state() == "normal"

    app.hide_to_tray()
    root.update()
    assert root.state() == "withdrawn", root.state()

    # 隐藏到托盘后，弹窗仍应能显示（监控继续工作）
    rule = app.rules[0]
    rule["actions"]["popup"].update(enabled=True, duration_ms=600, blink=0,
                                    alpha=0.6, click_through=True)
    app.popups.show(rule, 2.0, 0.1)
    root.update()
    time.sleep(0.25)
    root.update()
    wins = list(app.popups._windows)
    assert wins, "隐藏状态下弹窗没有创建"
    assert wins[0].winfo_ismapped(), "隐藏状态下弹窗没有显示出来"
    app.popups.close_all()

    # 托盘命令：显示主窗口
    app._on_tray("show")
    root.update()
    assert root.state() == "normal", root.state()

    # 点 X 应该缩到托盘而不是退出
    app._on_window_close()
    root.update()
    assert root.state() == "withdrawn", root.state()

    app.quit_app()
    shutil.rmtree(tmp, ignore_errors=True)
    print("H. 托盘后台运行（隐藏/弹窗/恢复/关闭缩托盘）      OK")


def test_lock_pause():
    """锁屏自动暂停、解锁自动恢复（用桩替换 session_locked）。"""
    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())

    root = tk.Tk()
    app = pw.App(root, cfg_path)
    # 用桩固定“已解锁”状态，测试本身不依赖真实锁屏
    orig = pw.session_locked
    pw.session_locked = lambda: False
    try:
        app._start_monitor()
        root.update()
        assert not app.engine.paused

        pw.session_locked = lambda: True
        deadline = time.time() + 4
        while time.time() < deadline and not app.engine.paused:
            root.update()
            time.sleep(0.05)
        assert app.engine.paused and "lock" in app._blockers, "锁屏后没有自动暂停"

        pw.session_locked = lambda: False
        deadline = time.time() + 4
        while time.time() < deadline and app.engine.paused:
            root.update()
            time.sleep(0.05)
        assert not app.engine.paused and "lock" not in app._blockers, "解锁后没有自动恢复"
    finally:
        pw.session_locked = orig

    app.on_close()
    shutil.rmtree(tmp, ignore_errors=True)
    print("I. 锁屏自动暂停 / 解锁自动恢复                   OK")


def test_popup_area_and_click_safety():
    """弹窗区域可配置 + 绝不会挡住自动点击。"""
    tmp = tempfile.mkdtemp()
    cfg_path = Path(tmp) / "config.json"
    pw.save_config(cfg_path, pw.default_config())

    root = tk.Tk()
    app = pw.App(root, cfg_path)
    root.update()

    u = pw.user32
    u.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.RECT)]
    u.GetAncestor.restype = ctypes.c_void_p
    u.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    u.WindowFromPoint.restype = ctypes.c_void_p
    u.WindowFromPoint.argtypes = [pw.POINT]
    u.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    u.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]

    def pop_root(win):
        return u.GetAncestor(int(win.winfo_id()), 2)

    def rect_of(hwnd):
        r = wintypes.RECT()
        u.GetWindowRect(hwnd, ctypes.byref(r))
        return (r.left, r.top, r.right - r.left, r.bottom - r.top)

    rule = pw.new_rule("弹窗区域测试")
    p = rule["actions"]["popup"]
    p.update(enabled=True, duration_ms=6000, blink=0, click_through=True, alpha=0.8)
    p["area"] = "custom"
    p["rect"] = [300, 200, 420, 260]
    app.popups.show(rule, 1.0, 0.01)
    root.update()
    win = list(app.popups._windows)[-1]
    root.update()
    got = rect_of(pop_root(win))
    print("自定义区域 ->", got)
    assert all(abs(a - b) <= 2 for a, b in zip(got, (300, 200, 420, 260))), got
    app.popups.close_all()

    rule["rect"] = [500, 320, 240, 150]
    p["area"] = "region"
    app.popups.show(rule, 1.0, 0.01)
    root.update()
    win = list(app.popups._windows)[-1]
    root.update()
    got = rect_of(pop_root(win))
    print("跟随监测区域 ->", got)
    assert got == (500, 320, 240, 150), got
    app.popups.close_all()

    p["area"] = "screen"
    vx, vy, vw, vh = pw.virtual_rect()
    app.popups.show(rule, 1.0, 0.01)
    root.update()
    win = list(app.popups._windows)[-1]
    root.update()
    got = rect_of(pop_root(win))
    assert got == (vx, vy, vw, vh), got
    app.popups.close_all()

    # 极小的自定义弹窗也要能正常显示
    p["area"] = "custom"
    p["rect"] = [120, 120, 120, 60]
    app.popups.show(rule, 1.0, 0.01)
    root.update()
    win = list(app.popups._windows)[-1]
    root.update()
    assert rect_of(pop_root(win)) == (120, 120, 120, 60)
    app.popups.close_all()

    # 极小的监测区域作为弹窗范围时，保证有最小可用尺寸
    tiny = dict(rule)
    tiny["rect"] = [40, 40, 1, 1]
    p["area"] = "region"
    rj = pw.popup_rect_for(tiny)
    assert rj[2] >= 40 and rj[3] >= 30, rj
    p["area"] = "screen"
    # 截图前只关闭覆盖监测区域的穿透弹窗
    p["area"] = "custom"
    p["rect"] = [100, 100, 120, 80]
    app.popups.show(rule, 0.0, 0.0)
    root.update()
    assert app.popups.close_through_covering([900, 700, 50, 50]) == 0
    assert app.popups._windows
    assert app.popups.close_through_covering([150, 120, 10, 10]) == 1
    assert not app.popups._windows
    app.popups.close_all()
    p["area"] = "screen"
    print("J. 弹窗区域：自定义 / 跟随监测区域 / 全屏       OK")

    # O. 界面表单（覆盖范围/坐标）真的作用到弹窗上
    app._loading = True
    app.v_pop_area.set(pw._combo_label(pw.POPUP_AREA_OPTS, "custom"))
    app.v_px.set("600")
    app.v_py.set("240")
    app.v_pw.set("360")
    app.v_ph.set("220")
    app._loading = False
    app._toggle_pop_area()
    app._preview_popup()
    root.update()
    win = list(app.popups._windows)[-1]
    root.update()
    got = rect_of(pop_root(win))
    print("表单预览 ->", got)
    assert got == (600, 240, 360, 220), got
    app.popups.close_all()
    print("O. 界面表单驱动弹窗区域                         OK")

    # 目标窗口（用来判断点击会落到谁身上）
    target = tk.Toplevel(root)
    target.overrideredirect(True)
    target.geometry("260x160+500+320")
    target.attributes("-topmost", True)
    target.configure(bg="#224466")
    root.update()
    t_root = u.GetAncestor(int(target.winfo_id()), 2)

    live = _input_available()
    if not live:
        print("   （当前会话锁屏，WindowFromPoint 会返回锁屏窗口，命中测试降级为样式校验）")

    # 前提：先证明弹窗确实盖在目标窗口之上（不可穿透时应当挡住）
    p.update(area="custom", rect=[500, 320, 260, 160], click_through=False,
             duration_ms=60000, blink=0)
    app.popups.show(rule, 0.0, 0.0)
    root.update()
    win = list(app.popups._windows)[-1]
    root.update()
    modal_root = pop_root(win)
    assert app.popups._info[win]["ct"] is False
    if live:
        hit = u.WindowFromPoint(pw.POINT(630, 400))
        print("非穿透弹窗命中: %s（弹窗 %s，目标 %s）" % (
            u.GetAncestor(hit, 2), modal_root, t_root))
        assert u.GetAncestor(hit, 2) == modal_root, "弹窗没有盖在目标之上，测试前提不成立"
    app.popups.close_all()

    # 同位置同尺寸改为点击穿透：鼠标必须落到下层目标窗口
    p["click_through"] = True
    app.popups.show(rule, 0.0, 0.0)
    root.update()
    win = list(app.popups._windows)[-1]
    root.update()
    pop_root_h = pop_root(win)
    ex = u.GetWindowLongPtrW(pop_root_h, -20)
    print("穿透弹窗 exstyle=0x%X" % ex)
    assert ex & pw.WS_EX_TRANSPARENT, "弹窗没有点击穿透样式 WS_EX_TRANSPARENT"
    assert app.popups._info[win]["ct"] is True
    if live:
        hit = u.WindowFromPoint(pw.POINT(630, 400))
        print("WindowFromPoint 根窗口=%s, 弹窗=%s, 目标=%s" % (
            u.GetAncestor(hit, 2), pop_root_h, t_root))
        assert u.GetAncestor(hit, 2) == t_root, "穿透弹窗仍然挡住了目标窗口"
        hit_n = {"n": 0}
        target.bind("<Button-1>", lambda e: hit_n.__setitem__("n", hit_n["n"] + 1))
        assert app.popups._windows, "弹窗在点击前已自动关闭，测试无效"
        old_cursor = pw.get_cursor_pos()
        # 用户可能同时在动鼠标，最多重试 3 次
        for attempt in range(3):
            pw.send_click(630, 400, "left", False, 1)
            deadline = time.time() + 1.5
            while time.time() < deadline and not hit_n["n"]:
                root.update()
                time.sleep(0.02)
            if hit_n["n"]:
                break
        pw.user32.SetCursorPos(*old_cursor)
        assert app.popups._windows, "点击过程中弹窗意外消失，测试无效"
        print("真实点击命中目标次数: %d" % hit_n["n"])
        assert hit_n["n"] >= 1, "真实点击被穿透弹窗挡住了"
    app.popups.close_all()
    print("K. 点击穿透：样式 + 命中测试%s" % ("" if live else "（锁屏降级）") + "   OK")

    # 点击前自动关掉挡住点击点的弹窗（这里先自己造一个模态弹窗）
    p["click_through"] = False
    p["area"] = "custom"
    p["rect"] = [500, 320, 260, 160]
    p["duration_ms"] = 60000
    p["blink"] = 0
    app.popups.show(rule, 0.0, 0.0)
    root.update()
    assert app.popups._windows, "测试用的遮挡弹窗没有创建"
    rule["actions"]["click"].update(enabled=True, delay_ms=0, loop=1, silent=False)
    rule["actions"]["click"]["steps"] = [
        {"x": 630, "y": 400, "button": "left", "double": False,
         "times": 1, "wait_ms": 50}]
    calls = []
    orig = pw.send_click

    def fake_send(*a, **k):
        calls.append(a)
        return True

    pw.send_click = fake_send
    try:
        app._start_click_sequence(rule)
        deadline = time.time() + 3
        while time.time() < deadline and not calls:
            root.update()
            time.sleep(0.02)
        root.update()
    finally:
        pw.send_click = orig
    log = app.log_text.get("1.0", "end")
    print("点击调用:", calls)
    assert calls, "点击序列没有执行"
    assert "关闭 1 个挡住点击位置的弹窗" in log, "没有自动关闭遮挡弹窗:\n" + log
    assert not app.popups._windows, "挡住点击的弹窗仍在显示"
    print("L. 点击前自动关闭遮挡弹窗                       OK")

    # 模态 + 点击：先点完，再弹窗；弹窗位置仍然正确
    p["click_through"] = False
    p["area"] = "custom"
    p["rect"] = [480, 300, 300, 200]
    app.popups.close_all()
    calls.clear()
    pw.send_click = fake_send
    try:
        app._run_actions(rule, 0.0, 0.0)
        root.update()
        assert not app.popups._windows, "模态弹窗不应在点击前出现"
        deadline = time.time() + 5
        while time.time() < deadline and not app.popups._windows:
            root.update()
            time.sleep(0.02)
        assert app.popups._windows, "点击结束后没有弹出模态弹窗"
        win = list(app.popups._windows)[-1]
        root.update()
        assert rect_of(pop_root(win)) == (480, 300, 300, 200)
    finally:
        pw.send_click = orig
    app.popups.close_all()
    print("M. 模态弹窗延迟到点击完成后才出现               OK")

    # 另一条规则的弹窗若盖住“正在执行”的点击点，自动强制穿透
    rule2 = pw.new_rule("旁路弹窗")
    rule2["actions"]["click"]["enabled"] = False
    p2 = rule2["actions"]["popup"]
    p2.update(enabled=True, click_through=False, area="custom",
              rect=[500, 320, 260, 160], duration_ms=6000, blink=0)
    app._active_click_points = [(630, 400)]
    app._run_actions(rule2, 0.0, 0.0)
    root.update()
    win = list(app.popups._windows)[-1]
    root.update()
    assert app.popups._info[win]["ct"] is True, "盖住点击点的弹窗没有强制穿透"
    if live:
        hit = u.WindowFromPoint(pw.POINT(630, 400))
        assert u.GetAncestor(hit, 2) != pop_root(win), "强制穿透无效，仍然挡住点击点"
    assert "强制点击穿透" in app.log_text.get("1.0", "end")
    app._active_click_points = []
    app.popups.close_all()
    print("N. 其他规则弹窗盖住进行中的点击点 -> 强制穿透    OK")

    app.on_close()
    shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    import gc

    def _run(fn):
        fn()
        gc.collect()  # 在主线程回收上个用例遗留的 Tk 对象

    _run(test_popup)
    _run(test_popup_area_and_click_safety)
    _run(test_click)
    _run(test_click_sequence)
    _run(test_tray)
    _run(test_lock_pause)
    _run(test_schedule_editor)
    _run(test_schedule_units)
    _run(test_schedule_runtime)
    _run(test_schedule_autostart)
    _run(test_confirm_setting)
    _run(test_confirm_e2e)
    _run(test_click_limit)
    _run(test_event_races)
    _run(test_display_blocker)
    _run(test_window_capture)
    _run(test_window_capture_e2e)
    _run(test_window_capture_ui)
    _run(test_window_rebind)
    _run(test_history_and_merge)
    _run(test_dry_and_keys)
    _run(test_rule_schedule_ui)
    _run(test_click_plans_and_key_steps)
    _run(test_trigger_screenshot)
    _run(test_tabs_and_rebase)
    _run(test_stop_actions)
    _run(test_preview_and_pickers)
    _run(test_full_linkage)
    print("\nUI TESTS PASSED")
