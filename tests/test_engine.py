# -*- coding: utf-8 -*-
"""检测引擎逻辑测试：用假抓屏器精确控制画面变化。"""
import queue
import sys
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

    eng.stop()
    print("\nENGINE TESTS PASSED")


if __name__ == "__main__":
    main()
