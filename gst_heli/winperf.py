"""Windows で映像処理が後回しにされないようにする(他の OS では何もしない).

カクつきの原因になりうる Windows の仕組みが2つある:

1. **優先度** — 通常優先度のままだと、ウイルス対策・更新・ブラウザなどと
   同列に CPU を取り合う。gst-launch(映像の合成と出力)を「高」にする。
2. **電源の節約(EcoQoS / Power Throttling)** — Windows 11 は、前面に
   出ていないウィンドウのプロセスを「急がない処理」とみなし、省電力の
   遅いコア(Core Ultra の LP E コア等)に回したり、タイマーの精度を
   落としたりする。送出本体の窓は制御UIの後ろに隠れていることが多いので、
   これに当たりうる。プロセスごとに「節約の対象外」と宣言して避ける。

どちらも失敗しても送出は続ける(ログに一行出すだけ)。
"""

from __future__ import annotations

import os
import subprocess

IS_WINDOWS = os.name == "nt"

HIGH_PRIORITY_CLASS = 0x00000080
ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
_PROCESS_POWER_THROTTLING = 4                      # PROCESS_INFORMATION_CLASS
_THROTTLE_EXECUTION_SPEED = 0x1
_THROTTLE_IGNORE_TIMER_RESOLUTION = 0x4

_self_done = False


def popen_kwargs(on_air: bool) -> dict:
    """subprocess.Popen に渡す追加の引数(送出するときは優先度「高」で起動)."""
    if IS_WINDOWS and on_air:
        return {"creationflags": getattr(subprocess, "HIGH_PRIORITY_CLASS",
                                         HIGH_PRIORITY_CLASS)}
    return {}


def _opt_out_of_throttling(handle) -> bool:
    import ctypes
    from ctypes import wintypes

    class _State(ctypes.Structure):
        _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG),
                    ("StateMask", wintypes.ULONG)]

    st = _State(1, _THROTTLE_EXECUTION_SPEED | _THROTTLE_IGNORE_TIMER_RESOLUTION, 0)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    fn = getattr(k32, "SetProcessInformation", None)
    if fn is None:                                  # Windows 8 より前
        return False
    fn.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    fn.restype = wintypes.BOOL
    return bool(fn(handle, _PROCESS_POWER_THROTTLING, ctypes.byref(st),
                   ctypes.sizeof(st)))


def boost_process(proc, high: bool = True) -> list[str]:
    """起動した gst-launch を省電力の対象外にする。結果の説明を返す."""
    if not IS_WINDOWS:
        return []
    try:
        handle = int(proc._handle)
        ok = _opt_out_of_throttling(handle)
        pr = "高" if high else "通常"
        return [f"映像処理(gst-launch)を優先度「{pr}」・省電力の対象外で動かします"
                + ("" if ok else "(省電力の解除はこの Windows では使えません)")]
    except Exception as e:                          # 送出は止めない
        return [f"映像処理の優先度を変えられませんでした: {e}"]


def boost_self() -> list[str]:
    """送出本体(この Python)を「通常以上」・省電力の対象外にする(1回だけ)."""
    global _self_done
    if not IS_WINDOWS or _self_done:
        return []
    _self_done = True
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        me = k32.GetCurrentProcess()
        k32.SetPriorityClass(me, ABOVE_NORMAL_PRIORITY_CLASS)
        _opt_out_of_throttling(me)
        return ["送出本体を優先度「通常以上」・省電力の対象外で動かします"]
    except Exception as e:
        return [f"送出本体の優先度を変えられませんでした: {e}"]
