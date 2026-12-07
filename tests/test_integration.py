# -*- coding: utf-8 -*-
"""端到端测试：真实 GDI 抓屏 + 真实窗口变色，验证能触发与恢复。"""
import ctypes
import queue
import sys
import tkinter as tk
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import pixel_watch as pw

WX, WY, WW, WH = 140, 140, 320, 240
results = {"trigger": None, "recover": None, "err": []}



def session_locked():
    try:
        k = pw.kernel32
        k.OpenProcess.restype = ctypes.c_void_p
        k.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        k.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                                 ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_ulong)]
        k.CloseHandle.argtypes = [ctypes.c_void_p]
        hwnd = pw.user32.GetForegroundWindow()
        pid = ctypes.c_ulong()
        pw.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        h = k.OpenProcess(0x1000, 0, pid.value)
        if not h:
            return False
        buf = ctypes.create_unicode_buffer(1024)
        n = ctypes.c_ulong(1024)
        ok = k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n))
        k.CloseHandle(h)
        path = buf.value.lower() if ok else ""
        return "lockapp" in path or "logonui" in path
    except Exception:
        return False


def main():
    pw.set_dpi_aware()
    if session_locked():
        print("SKIP: 当前会话已锁屏，抓屏拿到的是锁屏界面，无法验证窗口变色。")
        print("解锁后重新运行即可；该测试此前已通过。")
        return 0
    root = tk.Tk()
    root.overrideredirect(True)
    root.geometry("%dx%d+%d+%d" % (WW, WH, WX, WY))
    root.attributes("-topmost", True)
    root.configure(bg="#ffffff")
    root.update()

    events = queue.Queue()
    eng = pw.Engine(events)
    eng.start()

    rule = pw.new_rule("端到端")
    rule["rect"] = [WX + 20, WY + 20, 120, 120]
    rule["interval_ms"] = 100
    rule["threshold"] = 10.0
    rule["cooldown_s"] = 0.0
    rule["repeat_s"] = 0.0
    rule["actions"]["popup"]["enabled"] = False
    rule["actions"]["sound"]["enabled"] = False
    rule["actions"]["click"]["enabled"] = False
    eng.sync([rule])
    rid = rule["id"]

    def check():
        try:
            while True:
                ev = events.get_nowait()
                if ev.get("kind") == "trigger":
                    results["trigger"] = ev
                elif ev.get("kind") == "recover":
                    results["recover"] = ev
                elif ev.get("kind") == "log":
                    results["err"].append(ev.get("msg"))
        except queue.Empty:
            pass
        st = eng.get_stats(rid)
        if st and st.get("err"):
            results["err"].append("stats: " + st["err"])
        root.after(100, check)

    def finish():
        root.quit()

    # 基准 = 白；1.0s 变黑触发；2.4s 变回白恢复；3.8s 结束
    root.after(150, lambda: eng.set_paused(False, refresh_baseline=True))
    root.after(1000, lambda: root.configure(bg="#000000"))
    root.after(2400, lambda: root.configure(bg="#ffffff"))
    root.after(3800, finish)
    check()
    root.mainloop()

    st = eng.get_stats(rid)
    eng.stop()
    root.destroy()

    print("stats: value=%.1f ratio=%.3f rgb=%s err=%r" % (
        st["value"], st["ratio"], st["rgb"], st["err"]))
    ok = True
    if not results["trigger"]:
        print("FAIL: 没有捕获到画面变化触发")
        ok = False
    else:
        print("PASS: 触发 色差=%.1f" % results["trigger"]["value"])
    if not results["recover"]:
        print("FAIL: 变回原色后没有恢复通知")
        ok = False
    else:
        print("PASS: 恢复通知")
    if results["err"]:
        print("引擎错误:", results["err"])
        ok = False
    print("\nINTEGRATION TEST " + ("PASSED" if ok else "FAILED"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
