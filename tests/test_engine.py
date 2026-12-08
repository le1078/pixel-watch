# -*- coding: utf-8 -*-
"""检测引擎逻辑测试：用假抓屏器精确控制画面变化。"""
import ctypes
import json
import queue
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import pixel_watch as pw


class FakeGrabber:
    def __init__(self, w=10, h=10):
        self.w, self.h = w, h
        self.color = (10, 20, 30)
        self.frames = 0

    def grab(self, x, y, w, h):
        self.frames += 1
        r, g, b = self.color
        return bytes([b, g, r, 255]) * (w * h)

    def close(self):
        pass


def drain(q):
    out = []
    while True:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            return out


def main():
    events = queue.Queue()
    eng = pw.Engine(events)
    eng._grabber = FakeGrabber()

    rule = pw.new_rule("测试")
    rule["rect"] = [0, 0, 10, 10]
    rule["interval_ms"] = 100
    rule["threshold"] = 8.0
    rule["metric"] = "mean"
    rule["compare"] = "baseline"
    rule["cooldown_s"] = 5.0
    rule["repeat_s"] = 0.0

    eng.sync([rule])
    rid = rule["id"]
    st = eng._states[rid]
    eng._paused = False

    # 1. 第一帧建立基准，不应触发
    eng._sample(rid, eng._rules[rid], st, 100.0)
    ev = drain(events)
    assert not ev, ev
    assert st["baseline"] is not None
    print("1. baseline captured, no trigger              OK")

    # 2. 画面整体变色 -> 触发一次
    eng._grabber.color = (200, 20, 30)
    eng._sample(rid, eng._rules[rid], st, 101.0)
    ev = drain(events)
    assert len(ev) == 1 and ev[0]["kind"] == "trigger", ev
    print("2. color change -> trigger (mean=%.1f)       OK" % ev[0]["value"])

    # 3. 状态持续但 armed=False，repeat=0 -> 不再触发
    eng._sample(rid, eng._rules[rid], st, 102.0)
    assert not drain(events)
    print("3. persistent alert not re-fired             OK")

    # 4. 恢复原色 -> recover 事件 + 重新武装
    eng._grabber.color = (10, 20, 30)
    eng._sample(rid, eng._rules[rid], st, 103.0)
    ev = drain(events)
    assert len(ev) == 1 and ev[0]["kind"] == "recover", ev
    assert st["armed"] is True
    print("4. back to baseline -> recover, re-armed     OK")

    # 5. 冷却期内再次变化 -> 不触发；冷却结束后 -> 触发
    eng._grabber.color = (200, 20, 30)
    eng._sample(rid, eng._rules[rid], st, 104.0)
    assert not drain(events), "冷却期内不应触发"
    eng._sample(rid, eng._rules[rid], st, 107.0)
    ev = drain(events)
    assert len(ev) == 1 and ev[0]["kind"] == "trigger", ev
    print("5. cooldown suppresses then fires            OK")

    # 6. 比例指标：100 像素只变 1 个 -> 1% < 50% 阈值，不触发
    rule2 = pw.new_rule("比例")
    rule2["rect"] = [0, 0, 10, 10]
    rule2["metric"] = "ratio"
    rule2["threshold"] = 50.0
    rule2["pixel_tol"] = 10
    rule2["cooldown_s"] = 0
    eng.sync([rule2])
    rid2 = rule2["id"]
    st2 = eng._states[rid2]
    eng._grabber.color = (10, 20, 30)
    eng._sample(rid2, eng._rules[rid2], st2, 200.0)  # 基准
    drain(events)
    # 构造 1 个像素变化
    frame = bytearray(eng._grabber.grab(0, 0, 10, 10))
    frame[0:4] = bytes([30, 30, 30, 255])
    eng._grabber.grab = lambda x, y, w, h: bytes(frame)
    eng._sample(rid2, eng._rules[rid2], st2, 201.0)
    assert not drain(events), "1%% 变化不应触发 50%% 阈值"
    assert abs(st2["ratio"] - 0.01) < 1e-9, st2["ratio"]
    print("6. ratio metric: 1%% < 50%% no trigger        OK")

    # 7. 相邻帧模式：只对帧间变化敏感
    rule3 = pw.new_rule("帧间")
    rule3["rect"] = [0, 0, 10, 10]
    rule3["compare"] = "frame"
    rule3["threshold"] = 8.0
    rule3["cooldown_s"] = 0
    eng.sync([rule3])
    rid3 = rule3["id"]
    st3 = eng._states[rid3]
    eng._grabber.grab = lambda x, y, w, h: bytes([30, 30, 30, 255]) * 100
    eng._sample(rid3, eng._rules[rid3], st3, 300.0)
    assert not drain(events)
    eng._grabber.grab = lambda x, y, w, h: bytes([90, 90, 90, 255]) * 100
    eng._sample(rid3, eng._rules[rid3], st3, 301.0)
    ev = drain(events)
    assert len(ev) == 1 and ev[0]["kind"] == "trigger", ev
    eng._sample(rid3, eng._rules[rid3], st3, 302.0)
    ev = drain(events)
    assert [e["kind"] for e in ev] == ["recover"], ev  # 只发恢复通知，不再触发
    print("7. frame mode fires once, then recovers      OK")

    # 8. 配置补齐旧结构
    partial = {"id": "x1", "name": "旧规则", "rect": [1, 2, 3, 4],
               "actions": {"popup": {"enabled": False}}}
    merged = pw._merge_rule(partial)
    assert merged["actions"]["sound"]["kind"] == "alarm"
    assert merged["actions"]["click"]["enabled"] is False
    assert merged["actions"]["popup"]["enabled"] is False
    assert merged["rect"] == [1, 2, 3, 4]
    print("8. legacy config migration                   OK")

    # 9. 旧版单点点击配置 -> 多步骤序列
    legacy = {"id": "x2", "name": "旧点击", "rect": [0, 0, 10, 10],
              "actions": {"click": {"enabled": True, "x": 11, "y": 22,
                                    "button": "right", "double": True,
                                    "times": 3, "delay_ms": 400, "silent": False}}}
    m = pw._merge_rule(legacy)
    ck = m["actions"]["click"]
    st = ck["steps"][0]
    assert ck["enabled"] is True and ck["delay_ms"] == 400 and ck["silent"] is False
    assert len(ck["steps"]) == 1
    assert (st["x"], st["y"], st["button"], st["double"], st["times"]) == \
        (11, 22, "right", True, 3), st
    print("9. legacy click -> step sequence             OK")

    # 10. 多步骤结构保持 & 循环/次数统计
    rule_seq = pw.new_rule("序列")
    rule_seq["actions"]["click"]["steps"] = [
        {"x": 1, "y": 2, "times": 2, "wait_ms": 50},
        {"x": 3, "y": 4, "times": 3, "wait_ms": 80},
    ]
    rule_seq["actions"]["click"]["loop"] = 3
    norm = pw.normalize_click(pw._merge_rule(rule_seq)["actions"]["click"])
    assert len(norm["steps"]) == 2 and norm["loop"] == 3
    assert pw.click_summary(norm) == "点击2步×3轮"
    print("10. multi-step normalize & summary          OK")

    # 11. 确认等待：变化持续 3 秒仍未恢复才触发
    rule_c = pw.new_rule("确认")
    rule_c["rect"] = [0, 0, 10, 10]
    rule_c["threshold"] = 8.0
    rule_c["compare"] = "baseline"
    rule_c["cooldown_s"] = 0.0
    rule_c["confirm_s"] = 3
    eng.sync([rule_c])
    rid = rule_c["id"]
    st = eng._states[rid]
    frame = {"c": bytes([30, 30, 30, 255]) * 100}
    eng._grabber.grab = lambda x, y, w, h: frame["c"]
    eng._sample(rid, eng._rules[rid], st, 400.0)   # 建立基准
    drain(events)
    frame["c"] = bytes([150, 30, 30, 255]) * 100
    eng._sample(rid, eng._rules[rid], st, 401.0)
    ev = drain(events)
    assert [e["kind"] for e in ev] == ["pending"], ev
    eng._sample(rid, eng._rules[rid], st, 403.5)
    assert not [e for e in drain(events) if e["kind"] == "trigger"]
    eng._sample(rid, eng._rules[rid], st, 404.1)   # 已过 3 秒
    ev = drain(events)
    assert any(e["kind"] == "trigger" for e in ev), ev
    print("11. confirm delay fires only after N seconds   OK")

    # 12. 确认期间恢复 -> 取消本次告警
    frame["c"] = bytes([30, 30, 30, 255]) * 100
    eng._sample(rid, eng._rules[rid], st, 405.0)
    drain(events)
    frame["c"] = bytes([150, 30, 30, 255]) * 100
    eng._sample(rid, eng._rules[rid], st, 406.0)
    ev = drain(events)
    assert [e["kind"] for e in ev] == ["pending"], ev
    frame["c"] = bytes([30, 30, 30, 255]) * 100
    eng._sample(rid, eng._rules[rid], st, 407.0)
    ev = drain(events)
    assert [e["kind"] for e in ev] == ["pending_cancel"], ev
    print("12. restore during confirm cancels             OK")

    # 13. 相邻帧模式：与“变化前那一帧”比较
    rule_f = pw.new_rule("帧确认")
    rule_f["rect"] = [0, 0, 10, 10]
    rule_f["compare"] = "frame"
    rule_f["threshold"] = 8.0
    rule_f["cooldown_s"] = 0.0
    rule_f["confirm_s"] = 2
    eng.sync([rule_f])
    rid = rule_f["id"]
    st = eng._states[rid]
    A = bytes([30, 30, 30, 255]) * 100
    B = bytes([90, 90, 90, 255]) * 100
    frames = {"c": A}
    eng._grabber.grab = lambda x, y, w, h: frames["c"]
    eng._sample(rid, eng._rules[rid], st, 500.0)
    drain(events)
    frames["c"] = B
    eng._sample(rid, eng._rules[rid], st, 501.0)
    ev = drain(events)
    assert [e["kind"] for e in ev] == ["pending"], ev
    eng._sample(rid, eng._rules[rid], st, 502.0)
    assert not [e for e in drain(events) if e["kind"] == "trigger"]
    eng._sample(rid, eng._rules[rid], st, 503.1)
    ev = drain(events)
    assert any(e["kind"] == "trigger" for e in ev), ev
    print("13. frame-mode confirm compares pre-change     OK")

    # 14. 配置备份与损坏恢复
    import tempfile as _tf
    d = pw.Path(_tf.mkdtemp())
    cp = d / "config.json"
    c1 = pw.default_config()
    c1["rules"][0]["name"] = "第一版"
    pw.save_config(cp, c1)
    c1["rules"][0]["name"] = "第二版"
    pw.save_config(cp, c1)
    assert (d / "config.json.bak").exists(), "没有生成 .bak 备份"
    cp.write_text("这不是json", encoding="utf-8")
    warns = []
    back = pw.load_config(cp, warns.append)
    assert back["rules"][0]["name"] == "第一版", back["rules"][0]["name"]
    assert warns, "损坏时应有警告"
    assert any(x.name.startswith("config.json.corrupt-") for x in d.iterdir()), "没有保留损坏副本"
    print("14. config backup & corrupt recovery          OK")

    # 15. 暂停时完全不采样；按需单次采样
    eng2 = pw.Engine(events)
    calls = []
    eng2._sample = lambda rid, rule, st, now: calls.append(rid)
    rp = pw.new_rule("暂停")
    rp["interval_ms"] = 100
    eng2.sync([rp])
    eng2.set_paused(True)
    eng2.start()
    time.sleep(0.6)
    assert calls == [], calls
    eng2.request_sample(rp["id"])
    time.sleep(0.6)
    assert len(calls) == 1, calls
    eng2.set_paused(False)
    time.sleep(0.6)
    assert len(calls) > 1, calls
    eng2.stop()
    print("15. paused = no capture; one-shot works      OK")

    # 16. 静态帧快速跳过 compute_diff
    eng3 = pw.Engine(events)
    eng3._grabber = FakeGrabber()
    r3 = pw.new_rule("静态")
    r3["rect"] = [0, 0, 10, 10]
    r3["compare"] = "baseline"
    r3["interval_ms"] = 100
    eng3.sync([r3])
    st3 = eng3._states[r3["id"]]
    eng3._paused = False
    diff_calls = []
    orig_diff = pw.compute_diff
    pw.compute_diff = lambda *a, **k: diff_calls.append(1) or (0.0, 0.0, (0, 0, 0))
    try:
        eng3._sample(r3["id"], eng3._rules[r3["id"]], st3, 100.0)
        eng3._sample(r3["id"], eng3._rules[r3["id"]], st3, 101.0)
        assert not diff_calls, "相同画面不应调用 compute_diff"
        eng3._grabber.color = (200, 20, 30)
        eng3._sample(r3["id"], eng3._rules[r3["id"]], st3, 102.0)
        assert len(diff_calls) == 1
    finally:
        pw.compute_diff = orig_diff
    print("16. identical frame skips compute_diff       OK")

    # 17. 窗口相对点击：步骤坐标 + 客户区原点
    class StubApp:
        def __init__(self):
            self.logs, self.events2 = [], []

        def post_log(self, msg, kind="info"):
            self.logs.append((kind, msg))

        def click_panic(self):
            return False

        def take_click_token(self, count=1):
            return True

        def post_event(self, ev):
            self.events2.append(ev)

    stub = StubApp()
    cfg = {"enabled": True, "silent": False, "relative": True, "loop": 1,
           "steps": [{"x": 10, "y": 20, "button": "left", "double": False,
                      "times": 1, "wait_ms": 0}]}
    orig_origin, orig_send = pw.client_origin, pw.send_click
    orig_csize = pw.client_size
    sent = []

    def fake_origin(hwnd):
        return (1000, 500) if int(hwnd or 0) == 777 else None

    def fake_csize(hwnd):
        return (800, 600) if int(hwnd or 0) == 777 else (0, 0)

    def fake_send(x, y, button, double, times, stop):
        sent.append((x, y, button, bool(double), int(times)))

    pw.client_origin, pw.send_click, pw.client_size = fake_origin, fake_send, fake_csize
    try:
        pw.ClickSequence(stub, "r1", cfg, relative=True, hwnd=777).run()
        assert sent == [(1010, 520, "left", False, 1)], sent
        pw.ClickSequence(stub, "r1", cfg, relative=True, hwnd=888).run()
        assert sent == [(1010, 520, "left", False, 1)], sent
        assert any(ev.get("reason") == "目标窗口不存在" for ev in stub.events2), stub.events2
        cfg_out = json.loads(json.dumps(cfg))
        cfg_out["steps"][0]["x"], cfg_out["steps"][0]["y"] = 900, 700
        pw.ClickSequence(stub, "r1", cfg_out, relative=True, hwnd=777).run()
        assert sent == [(1010, 520, "left", False, 1)], sent
        assert any(ev.get("reason") == "相对坐标超出窗口" for ev in stub.events2), stub.events2
        sent.clear()
        cfg_abs = json.loads(json.dumps(cfg))
        cfg_abs["relative"] = False
        pw.ClickSequence(StubApp(), "r2", cfg_abs, relative=False, hwnd=777).run()
        assert sent == [(10, 20, "left", False, 1)], sent
    finally:
        pw.client_origin, pw.send_click = orig_origin, orig_send
        pw.client_size = orig_csize
    print("17. window-relative clicks resolve origin    OK")

    # 18. 组合键解析
    assert pw.parse_key_combo("ctrl+shift+s") == [0x11, 0x10, ord("S")]
    assert pw.parse_key_combo("Enter") == [0x0D]
    assert pw.parse_key_combo("alt+f4") == [0x12, 0x73]
    assert pw.parse_key_combo("  ") == []
    try:
        pw.parse_key_combo("ctrl+不存在的键")
        raise AssertionError("无效按键应抛异常")
    except ValueError:
        pass
    try:
        pw.parse_key_combo("ctrl++s")
        raise AssertionError("空按键应抛异常")
    except ValueError:
        pass
    for bad in ("f9", "F12", "ctrl+alt+f9", "ctrl+alt+f12"):
        try:
            pw.validate_key_combo(bad)
            raise AssertionError("本程序热键不应允许发送: %s" % bad)
        except ValueError:
            pass
    try:
        pw.parse_key_combo("中")
        raise AssertionError("非 ASCII 单键应拒绝")
    except ValueError:
        pass
    print("18. key combo parsing                        OK")

    # 19. 日期例外 + 每规则独立计划
    lt = time.localtime()
    today = "%04d-%02d-%02d" % (lt.tm_year, lt.tm_mon, lt.tm_mday)
    wd = lt.tm_wday
    days = [{"on": i == wd, "ranges": [["00:00:00", "00:00:00"]]} for i in range(7)]
    g = pw.normalize_schedule({"enabled": True, "days": days})
    assert pw.schedule_allows(g, lt) is True
    g_off = pw.normalize_schedule({"enabled": True, "days": days,
                                   "exceptions": [{"date": today, "mode": "off"}]})
    assert pw.schedule_allows(g_off, lt) is False
    g_on = pw.normalize_schedule({"enabled": False, "days": days,
                                  "exceptions": [{"date": today, "mode": "on"}]})
    assert pw.schedule_allows(g_on, lt) is True

    own_off = pw.normalize_schedule({"enabled": True, "days": days,
                                     "exceptions": [{"date": today, "mode": "off"}]})
    r_own = {"schedule": own_off}
    assert pw.rule_schedule_allows(r_own, g, lt) is False
    assert pw.rule_schedule_allows({"schedule": None}, g, lt) is True

    eng4 = pw.Engine(events)
    eng4._grabber = FakeGrabber()
    sampled = []
    eng4._sample = lambda rid, rule, st, now: sampled.append(rid)
    ra = pw.new_rule("跟随全局")
    ra["schedule"] = None
    rb = pw.new_rule("独立计划")
    rb["schedule"] = own_off
    eng4.set_schedule(g)
    eng4.sync([ra, rb])
    eng4._paused = False
    eng4.start()
    time.sleep(0.8)
    assert ra["id"] in sampled, sampled
    assert rb["id"] not in sampled, "独立计划外的规则不应采样"
    # 把例外改成“当天强制监控” -> 该规则恢复采样
    rb["schedule"]["exceptions"][0]["mode"] = "on"
    eng4.sync([ra, rb])
    sampled.clear()
    time.sleep(0.8)
    assert rb["id"] in sampled, sampled
    eng4.stop()
    print("19. per-rule schedule + date exceptions      OK")

    # 20. SendInput 结构体确实带上了鼠标/键盘字段（防 union 赋值回退）
    orig_si = pw.user32.SendInput
    seen = []

    def fake_si(n, ptr, size):
        raw = ctypes.string_at(ptr, size)
        inp = pw.INPUT.from_buffer_copy(raw)
        if inp.type == 0:
            seen.append(("m", inp.u.mi.dx, inp.u.mi.dy, inp.u.mi.dwFlags))
        else:
            seen.append(("k", inp.u.ki.wVk, inp.u.ki.dwFlags))
        return n

    pw.user32.SendInput = fake_si
    try:
        pw.send_click(300, 200, "left", False, 1)
        assert seen, "没有发送鼠标事件"
        assert all(s[0] == "m" for s in seen), seen
        _, _, _, fl = seen[1] if len(seen) > 1 else seen[0]
        assert fl & pw.MOUSEEVENTF_ABSOLUTE, "缺少 ABSOLUTE 标志: %r" % (seen,)
        assert fl & pw.MOUSEEVENTF_MOVE, "缺少 MOVE 标志: %r" % (seen,)
        vx, vy, vw, vh = pw.virtual_rect()
        ex = int(round((300 - vx) * 65535.0 / (vw - 1)))
        assert seen[0][1] == ex, (seen[0], ex)
        seen.clear()
        pw.send_keys("ctrl+s")
        assert len(seen) == 4, seen
        assert all(s[0] == "k" for s in seen), seen
        assert [s[1] for s in seen] == [0x11, ord("S"), ord("S"), 0x11], seen
        assert seen[0][2] & pw.KEYEVENTF_KEYUP == 0
        assert seen[3][2] & pw.KEYEVENTF_KEYUP, seen
    finally:
        pw.user32.SendInput = orig_si
    print("20. SendInput structs carry real fields      OK")

    # 21. 多个点击方案：只执行启用的，按列表顺序
    stub3 = StubApp()
    sent2 = []
    pw.client_origin, pw.send_click = orig_origin, (
        lambda x, y, b, d, t, s: sent2.append((x, y)))
    plans = [
        {"name": "A", "enabled": True, "loop": 1, "delay_ms": 0, "silent": False,
         "steps": [{"x": 1, "y": 2, "wait_ms": 0}, {"x": 3, "y": 4, "wait_ms": 0}]},
        {"name": "B", "enabled": False, "loop": 1, "delay_ms": 0, "silent": False,
         "steps": [{"x": 9, "y": 9, "wait_ms": 0}]},
        {"name": "C", "enabled": True, "loop": 1, "delay_ms": 0, "silent": False,
         "steps": [{"x": 5, "y": 6, "wait_ms": 0}]},
    ]
    try:
        ck = pw.normalize_click({"plans": plans})
        assert len(pw.enabled_click_plans(ck)) == 2
        assert pw.click_summary(ck) == "点击2方案/3步"
        pw.ClickSequence(stub3, "r3", pw.enabled_click_plans(ck)).run()
        assert sent2 == [(1, 2), (3, 4), (5, 6)], sent2
    finally:
        pw.client_origin, pw.send_click = orig_origin, orig_send
    print("21. multiple click plans run in order        OK")

    # 22. 键盘多步骤序列（含单键 F）
    sent_keys = []
    orig_keys = pw.send_keys
    pw.send_keys = lambda combo, stop_event=None: sent_keys.append(combo) or True
    try:
        kcfg = {"enabled": True, "delay_ms": 0,
                "steps": [{"combo": "f", "wait_ms": 0},
                          {"combo": "ctrl+s", "wait_ms": 0}]}
        nk = pw.normalize_keys(json.loads(json.dumps(kcfg)))
        assert [s["combo"] for s in nk["steps"]] == ["f", "ctrl+s"]
        pw.KeySequence(StubApp(), "rk", kcfg).run()
        assert sent_keys == ["f", "ctrl+s"], sent_keys
    finally:
        pw.send_keys = orig_keys
    print("22. multi-step keyboard sequence             OK")

    # 23. PNG 截图编码 + 保存路径/文件名
    import struct
    import tempfile
    import zlib
    td = Path(tempfile.mkdtemp())
    png = td / "t.png"
    px = bytes([0, 0, 255, 255,   0, 255, 0, 255,
                255, 0, 0, 255,   255, 255, 255, 255])  # 红 绿 / 蓝 白（BGRA）
    pw.write_png_bgra(png, 2, 2, px)
    raw = png.read_bytes()
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    pos, idat = 8, b""
    while pos < len(raw):
        ln = struct.unpack(">I", raw[pos:pos + 4])[0]
        tag = raw[pos + 4:pos + 8]
        payload = raw[pos + 8:pos + 8 + ln]
        if tag == b"IDAT":
            idat += payload
        pos += 12 + ln
    expect = (b"\x00" + bytes([255, 0, 0, 0, 255, 0]) +
              b"\x00" + bytes([0, 0, 255, 255, 255, 255]))
    assert zlib.decompress(idat) == expect, zlib.decompress(idat)

    orig_grab = pw.grab_rule_frame
    pw.grab_rule_frame = lambda rule: (px, 2, 2)
    try:
        cfg = {"enabled": True, "dir": str(td)}
        p1 = pw.save_rule_screenshot({"name": 'a/b:c*?规则'}, cfg,
                                     ts=1700000000.0)
        p2 = pw.save_rule_screenshot({"name": 'a/b:c*?规则'}, cfg,
                                     ts=1700000000.0)
        assert p1.exists() and p2.exists() and p1 != p2, (p1, p2)
        assert p1.parent == td
        assert ":" not in p1.name and "/" not in p1.name, p1.name
        assert p1.suffix == ".png"
    finally:
        pw.grab_rule_frame = orig_grab
    print("23. PNG screenshot encode & save             OK")

    # 24. 暂停时手动“刷新预览一次”应绕过独立计划门控
    eng5 = pw.Engine(events)
    once_calls = []
    eng5._sample = lambda rid, rule, st, now: once_calls.append(rid)
    r5 = pw.new_rule("单次采样")
    r5["schedule"] = pw.normalize_schedule({
        "enabled": True, "days": days,
        "exceptions": [{"date": today, "mode": "off"}]})
    eng5.sync([r5])
    eng5._paused = True
    eng5.start()
    time.sleep(0.5)
    assert not once_calls, "计划外/暂停时不应自动采样"
    eng5.request_sample(r5["id"])
    time.sleep(0.6)
    assert len(once_calls) == 1, once_calls
    eng5.stop()
    print("24. manual one-shot bypasses schedule gate   OK")

    # 25. 停用后重新启用：以重新启用时的画面为新基准，不拿旧基准误报
    eng6 = pw.Engine(events)
    g6 = FakeGrabber()
    eng6._grabber = g6
    r6 = pw.new_rule("重新启用")
    r6["rect"] = [0, 0, 10, 10]
    r6["interval_ms"] = 100
    r6["threshold"] = 8.0
    r6["cooldown_s"] = 0.0
    r6["repeat_s"] = 0.0
    r6["actions"]["popup"]["enabled"] = False
    r6["actions"]["sound"]["enabled"] = False
    eng6.sync([r6])
    eng6._paused = False
    eng6.start()
    time.sleep(0.45)
    r6["enabled"] = False
    eng6.sync([r6])
    time.sleep(0.35)
    g6.color = (0, 0, 0)
    r6["enabled"] = True
    eng6.sync([r6])
    time.sleep(0.8)
    trig = [e for e in drain(events) if e.get("kind") == "trigger"]
    assert not trig, "重新启用后不应拿旧基准触发: %r" % trig
    eng6.stop()
    print("25. re-enable refreshes baseline            OK")

    # 26. 告警后自动以“动作/弹窗结束后”的画面为新基准
    eng7 = pw.Engine(events)
    g7 = FakeGrabber()
    eng7._grabber = g7
    r7 = pw.new_rule("自动重设基准")
    r7["rect"] = [0, 0, 10, 10]
    r7["interval_ms"] = 80
    r7["threshold"] = 8.0
    r7["cooldown_s"] = 0.0
    r7["repeat_s"] = 0.0
    r7["rebase_after_alert"] = True
    r7["actions"]["popup"]["enabled"] = False
    r7["actions"]["sound"]["enabled"] = False
    eng7.sync([r7])
    rid7 = r7["id"]
    eng7._paused = False
    eng7.start()
    time.sleep(0.35)          # 建立白色基准
    drain(events)

    def wait_kind(kind, timeout=3.0):
        end = time.time() + timeout
        got = []
        while time.time() < end:
            try:
                ev = events.get_nowait()
            except queue.Empty:
                time.sleep(0.03)
                continue
            got.append(ev.get("kind"))
            if ev.get("kind") == kind:
                return got
        return got

    try:
        g7.color = (0, 0, 0)
        assert "trigger" in wait_kind("trigger", 2.0), "第一次变化没有触发"
        # 保持同一画面：动作宽限期后取新基准，不应再触发
        time.sleep(1.2)
        ev2 = [e.get("kind") for e in drain(events)]
        assert "trigger" not in ev2, ev2
        # 再变成另一幅画面：再次触发
        g7.color = (90, 10, 10)
        assert "trigger" in wait_kind("trigger", 2.5), "新变化没有再次触发"
    finally:
        eng7.stop()
    assert pw.action_grace_seconds(r7) >= 0.8
    print("26. auto rebase after alert                 OK")

    # 27. 宽限期内不采样，避免把自己的弹窗/动作当成新变化
    eng8 = pw.Engine(events)
    g8 = FakeGrabber()
    eng8._grabber = g8
    r8 = pw.new_rule("宽限期")
    r8["rect"] = [0, 0, 10, 10]
    r8["interval_ms"] = 80
    r8["threshold"] = 8.0
    r8["cooldown_s"] = 0.0
    r8["repeat_s"] = 0.0
    r8["rebase_after_alert"] = True
    r8["actions"]["popup"].update(enabled=True, duration_ms=1000, blink=0, area="screen")
    r8["actions"]["sound"]["enabled"] = False
    eng8.sync([r8])
    eng8._paused = False
    eng8.start()
    try:
        time.sleep(0.35)
        drain(events)
        g8.color = (0, 0, 0)
        assert "trigger" in wait_kind("trigger", 2.0)
        grace = pw.action_grace_seconds(r8)
        assert grace >= 1.5, grace
        # 宽限期内换成“弹窗色”：不采样、不触发
        g8.color = (255, 0, 0)
        time.sleep(min(0.8, grace - 0.4))
        assert "trigger" not in [e.get("kind") for e in drain(events)]
        # 宽限结束取红色为新基准；此时再变蓝才触发
        time.sleep(grace)
        assert "trigger" not in [e.get("kind") for e in drain(events)]
        g8.color = (0, 0, 255)
        assert "trigger" in wait_kind("trigger", 2.0)
    finally:
        eng8.stop()
    print("27. action grace suppresses own overlay     OK")

    eng.stop()
    print("\nENGINE TESTS PASSED")


if __name__ == "__main__":
    main()
