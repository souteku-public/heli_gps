"""SDI入力(UltraStudio / DeckLink)から取り込みながら、確認事項だけを判定する.

収録した映像を再生してSDIで入れ、次の2点をその場で確かめるための簡易アプリ。

  1. 伝送方式(HDLC か調歩同期か、トーン、極性)
  2. 機体GPS高度の基準(標高か、楕円体高か)

**SDI出力は行わない**(REF不要・安全)。映像は音声取り込みのために
受けるだけで、どこにも出さない。本番用の送出アプリとは同時に使えない
(1つの入力を2つのアプリで開けないため)。

    python -m cosmic_decoder.probe_live                    … 画面つき
    python -m cosmic_decoder.probe_live --no-gui           … コンソールのみ
    python -m cosmic_decoder.probe_live --file 収録.wav    … 機材なしでWAVを流す
"""

from __future__ import annotations

import argparse
import datetime
import os
import sys
import threading
import time

import numpy as np

from .probe import Prober, altitude_verdict, framing_verdict, report

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class LiveProbe:
    """取り込んだ多チャンネル音声を受け取り、判定を進める(スレッドセーフ)."""

    MAX_NNN = 20000
    #: 「音声を保存」で書き出せる直近の長さ[秒]
    KEEP_SECONDS = 30.0

    def __init__(self, fs: float = 48000.0, channel: int = 4,
                 nnn_channel: int = 3, dem=None):
        self.fs = float(fs)
        self.dem = dem
        self._lock = threading.Lock()
        self.levels: list[float] = []
        self.blocks = 0
        self.last_audio = 0.0
        self.set_channels(channel, nnn_channel)

    def set_channels(self, channel: int, nnn_channel: int) -> None:
        """チャンネルを変えて、判定を最初からやり直す."""
        with self._lock:
            self.channel = int(channel)
            self.nnn_channel = int(nnn_channel)      # 0 = 使わない
            self._reset_locked()

    def reset(self) -> None:
        with self._lock:
            self._reset_locked()

    def _reset_locked(self) -> None:
        from nnn_decoder.pipeline import DecoderPipeline
        self.prober = Prober(self.fs)
        self._recent: list[np.ndarray] = []      # 直近の音声(マップch)
        self._recent_len = 0
        self._nnn_pipe = DecoderPipeline(self.fs, baud=1200)
        self._nnn_samples = 0
        self.nnn: list = []

    def on_audio(self, inter: np.ndarray, nch: int) -> None:
        """インターリーブ音声(1次元)を受け取る。GStreamerブリッジから呼ばれる."""
        if nch <= 0 or len(inter) < nch:
            return
        m = np.asarray(inter, dtype=np.float64)
        m = m[:(len(m) // nch) * nch].reshape(-1, nch)
        with self._lock:
            self.levels = np.abs(m).max(axis=0).tolist()
            self.blocks += 1
            self.last_audio = time.monotonic()
            if 1 <= self.channel <= nch:
                x = m[:, self.channel - 1]
                self.prober.feed(x)
                self._recent.append(x.copy())
                self._recent_len += len(x)
                keep = int(self.KEEP_SECONDS * self.fs)
                while self._recent and self._recent_len - len(self._recent[0]) >= keep:
                    self._recent_len -= len(self._recent.pop(0))
            if 1 <= self.nnn_channel <= nch and self.nnn_channel != self.channel:
                now = self._nnn_samples / self.fs
                for p in self._nnn_pipe.process(m[:, self.nnn_channel - 1]):
                    self.nnn.append((now, p))
                del self.nnn[:max(0, len(self.nnn) - self.MAX_NNN)]
            self._nnn_samples += len(m)

    def save_audio(self, folder: str = HERE) -> str:
        """直近の音声(マップch・最大30秒)をWAVに保存してパスを返す.

        読めない原因を調べるための材料。モノラル16bitで約3MB。
        """
        import wave
        with self._lock:
            x = (np.concatenate(self._recent) if self._recent
                 else np.zeros(0))
            ch = self.channel
        if len(x) == 0:
            raise OSError("まだ音声が届いていません")
        name = datetime.datetime.now().strftime(
            f"probe_audio_ch{ch}_%Y%m%d_%H%M%S.wav")
        path = os.path.join(folder, name)
        pcm = (np.clip(x, -1.0, 1.0) * 32767.0).astype("<i2")
        with wave.open(path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(int(self.fs))
            w.writeframes(pcm.tobytes())
        return path

    def snapshot(self) -> dict:
        """現時点の判定をまとめて返す."""
        with self._lock:
            trials = self.prober.ranked()
            lines: list[str] = []
            report(self.prober.head_audio(), self.fs, trials, dem=self.dem,
                   nnn=self.nnn or None, out=lines.append,
                   duration=self.prober.duration, peak=self.prober.peak,
                   bits_total=self.prober.bits_total,
                   bits_flips=self.prober.bits_flips)
            best, sure = framing_verdict(trials)
            alt, alt_why = altitude_verdict(best, self.dem, self.nnn)
            return dict(
                text="\n".join(lines), best=best, sure=sure,
                framing=(best.framing if best else None),
                framing_detail=(best.label if best else ""),
                packets=(len(best.packets) if best else 0),
                altitude=alt, altitude_why=alt_why,
                levels=list(self.levels), nnn_packets=len(self.nnn),
                duration=self.prober.duration,
                receiving=(time.monotonic() - self.last_audio) < 2.0
                if self.blocks else False)


def headline(snap: dict) -> tuple[str, str]:
    """画面上部に出す2行(調歩同期 / 高度の基準)."""
    if snap["framing"] is None:
        a = "伝送方式:  判定中…（電文をまだ読めていません）"
    else:
        name = ("HDLC(AX.25)・NRZI" if snap["framing"] == "HDLC"
                else "調歩同期 " + snap["framing"])
        a = (f"伝送方式:  {name}"
             f"  {'【確定】' if snap['sure'] else '（暫定）'}"
             f"   {snap['packets']} 件")
    if snap["altitude"] == "不明":
        b = f"高度の基準:  未判定（{snap['altitude_why']}）"
    else:
        b = f"高度の基準:  {snap['altitude']}  【判定】"
    return a, b


def save_result(snap: dict, settings: str, folder: str = HERE) -> str:
    """結果をテキストに保存してパスを返す(技術担当へ送る用)."""
    name = datetime.datetime.now().strftime("probe_result_%Y%m%d_%H%M%S.txt")
    path = os.path.join(folder, name)
    a, b = headline(snap)
    with open(path, "w", encoding="utf-8") as f:
        f.write("コスミック マップ通信データ 確認結果\n")
        f.write(datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S") + "\n")
        f.write(settings + "\n")
        lv = snap.get("levels") or []
        f.write("音声レベル: " + "  ".join(f"CH{i} {v:.3f}" for i, v in
                                        enumerate(lv, 1)) + "\n")
        f.write(f"NNN(GPS)の復調: {snap.get('nnn_packets', 0)} 件\n")
        f.write("\n" + a + "\n" + b + "\n")
        if snap["altitude"] != "不明":
            f.write("  根拠: " + snap["altitude_why"] + "\n")
        f.write("\n" + snap["text"] + "\n")
    return path


# ---------------------------------------------------------------------------
# 音声の入口: SDI取り込み(gst-launch) / WAVファイル
# ---------------------------------------------------------------------------

def start_capture(probe: LiveProbe, args, log) -> object:
    """SDI入力から音声だけを取り込む(出力なし)。ブリッジを返す."""
    from gst_heli.gst_subprocess import GstSubprocessBridge
    bridge = GstSubprocessBridge(
        lambda: None, probe.on_audio, in_device=args.in_device,
        channels=args.channels, rate=int(probe.fs),
        vconnection=args.vconnection, vmode=args.vmode,
        audio_port=args.audio_port, gst_bin=args.gst_bin,
        audio_only=True, audio_debug=False, on_log=log)
    bridge.start()
    return bridge


def feed_file(probe: LiveProbe, path: str, realtime: bool, stop,
              status: dict | None = None) -> None:
    """WAVファイルを取り込みの代わりに流す(機材なしでの確認用)."""
    from nnn_decoder.cli import _read_wav_raw
    x, nch, fs = _read_wav_raw(path)
    probe.fs = float(fs)
    probe.reset()
    block = int(fs * 0.1) * nch
    for i in range(0, len(x), block):
        if stop():
            return
        probe.on_audio(x[i:i + block], nch)
        if realtime:
            time.sleep(0.1)
    if status is not None:
        status["finished"] = True


# ---------------------------------------------------------------------------
# 画面
# ---------------------------------------------------------------------------

def run_gui(probe: LiveProbe, args, status: dict, on_close) -> None:
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.title("マップ通信データ 確認ツール（SDI出力なし）")
    root.geometry("1180x820")
    big = ("", 20, "bold")
    mono = ("Consolas" if os.name == "nt" else "DejaVu Sans Mono", 12)

    top = ttk.Frame(root, padding=10)
    top.pack(fill="x")
    lbl_a = tk.Label(top, text="", font=big, anchor="w", fg="white", bg="#8e8e93",
                     padx=12, pady=8)
    lbl_a.pack(fill="x", pady=(0, 6))
    lbl_b = tk.Label(top, text="", font=big, anchor="w", fg="white", bg="#8e8e93",
                     padx=12, pady=8)
    lbl_b.pack(fill="x")
    lbl_why = ttk.Label(top, text="", font=("", 12), wraplength=1140, justify="left")
    lbl_why.pack(fill="x", pady=(4, 0))

    ctl = ttk.Frame(root, padding=(10, 0))
    ctl.pack(fill="x")
    ch_var = tk.IntVar(value=probe.channel)
    nn_var = tk.IntVar(value=probe.nnn_channel)

    def apply_channels():
        try:
            probe.set_channels(int(ch_var.get()), int(nn_var.get()))
        except (ValueError, tk.TclError):
            pass

    ttk.Label(ctl, text="マップ通信データの音声ch", font=("", 13)).pack(side="left")
    ttk.Spinbox(ctl, from_=1, to=16, width=4, textvariable=ch_var, font=("", 13),
                command=apply_channels).pack(side="left", padx=(6, 18))
    ttk.Label(ctl, text="NNN(GPS)の音声ch（0=使わない）", font=("", 13)).pack(side="left")
    ttk.Spinbox(ctl, from_=0, to=16, width=4, textvariable=nn_var, font=("", 13),
                command=apply_channels).pack(side="left", padx=(6, 18))
    ttk.Button(ctl, text="最初からやり直す", command=probe.reset).pack(side="left")
    msg = ttk.Label(root, text="", font=("", 11), padding=(10, 2))

    def do_save():
        settings = (f"マップ通信データ ch{probe.channel} / NNN ch{probe.nnn_channel}"
                    f" / 入力 {status.get('source', '')}")
        try:
            path = save_result(probe.snapshot(), settings)
            msg.config(text=f"保存しました: {path}")
        except OSError as e:
            msg.config(text=f"保存できません: {e}")

    def do_save_audio():
        try:
            msg.config(text=f"音声を保存しました: {probe.save_audio()}")
        except OSError as e:
            msg.config(text=f"保存できません: {e}")

    ttk.Button(ctl, text="結果を保存", command=do_save).pack(side="left", padx=8)
    ttk.Button(ctl, text="音声を保存(直近30秒)",
               command=do_save_audio).pack(side="left")
    msg.pack(fill="x")

    lbl_lv = ttk.Label(root, text="", font=mono, padding=(10, 8))
    lbl_lv.pack(fill="x")
    txt = tk.Text(root, font=mono, wrap="none", height=24, padx=10, pady=8)
    txt.pack(fill="both", expand=True, padx=10)
    lbl_st = ttk.Label(root, text="", font=("", 11), padding=(10, 6))
    lbl_st.pack(fill="x")

    GREEN, AMBER, GRAY = "#1a9d47", "#c77700", "#8e8e93"

    def tick():
        snap = probe.snapshot()
        a, b = headline(snap)
        lbl_a.config(text=a, bg=GREEN if snap["sure"] else
                     AMBER if snap["framing"] else GRAY)
        lbl_b.config(text=b, bg=GREEN if snap["altitude"] != "不明" else GRAY)
        lbl_why.config(text=("根拠: " + snap["altitude_why"])
                       if snap["altitude"] != "不明" else "")
        lv = snap["levels"]
        if lv:
            cells = []
            for i, v in enumerate(lv, 1):
                mark = "◀マップ" if i == probe.channel else \
                       "◀NNN" if i == probe.nnn_channel else ""
                cells.append(f"CH{i} {v:.3f}{mark}")
            lbl_lv.config(text="音声レベル:  " + "   ".join(cells))
        else:
            lbl_lv.config(text="音声レベル:  （まだ音声が届いていません）")
        pos = txt.yview()[0]                   # 読んでいる位置を保つ
        txt.delete("1.0", "end")
        txt.insert("1.0", snap["text"])
        txt.yview_moveto(pos)
        if status.get("error"):
            lbl_st.config(text="取り込みエラー: " + status["error"], foreground="#c0392b")
        elif status.get("finished"):
            lbl_st.config(text=f"入力 {status.get('source', '')} ― 読み込み完了 "
                               f"{snap['duration']:.0f} 秒", foreground="")
        elif not snap["receiving"]:
            lbl_st.config(text=f"入力 {status.get('source', '')} ― 音声待ち…"
                               "（SDI入力・映像フォーマット・機材の接続を確認）")
        else:
            lbl_st.config(text=f"入力 {status.get('source', '')} ― 取り込み中 "
                               f"{snap['duration']:.0f} 秒 / NNN {snap['nnn_packets']} 件"
                               "　※SDI出力は行いません")
        root.after(1000, tick)

    def close():
        on_close()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", close)
    tick()
    if args.screenshot:                       # 画面確認用(開発時)
        root.after(int(args.screenshot_after * 1000),
                   lambda: (_grab(root, args.screenshot), close()))
    root.mainloop()


def _grab(root, path: str) -> None:
    try:
        from PIL import ImageGrab
        root.update()
        x, y = root.winfo_rootx(), root.winfo_rooty()
        ImageGrab.grab(bbox=(x, y, x + root.winfo_width(),
                             y + root.winfo_height())).save(path)
    except Exception as e:                    # 画面保存は補助機能
        print(f"画面を保存できません: {e}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="SDI入力からマップ通信データの調歩同期と高度の基準を確認する")
    ap.add_argument("--channel", type=int, default=4, help="マップ通信データの音声ch(1始まり)")
    ap.add_argument("--nnn-channel", type=int, default=3, help="NNNの音声ch(0=使わない)")
    ap.add_argument("--in-device", type=int, default=0)
    ap.add_argument("--channels", type=int, default=8, help="取り込む音声チャンネル数")
    ap.add_argument("--vmode", default="1080i5994", help="入力映像フォーマット")
    ap.add_argument("--vconnection", default="sdi")
    ap.add_argument("--audio-port", type=int, default=5001)
    ap.add_argument("--gst-bin", default=None)
    ap.add_argument("--dem", default=None, help="標高タイルのフォルダ(既定: dem)")
    ap.add_argument("--file", default=None, help="SDIの代わりにWAVファイルを流す")
    ap.add_argument("--realtime", action="store_true", help="--file を実時間で流す")
    ap.add_argument("--no-gui", action="store_true")
    ap.add_argument("--seconds", type=float, default=0,
                    help="--no-gui のとき、この秒数で終了(0=止めるまで)")
    ap.add_argument("--screenshot", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--screenshot-after", type=float, default=3.0,
                    help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    from .dem import ConstantElevation, MeshElevation, default_dem
    dem = MeshElevation(args.dem) if args.dem else default_dem()
    if isinstance(dem, ConstantElevation):
        dem = None
    probe = LiveProbe(48000.0, args.channel, args.nnn_channel, dem)
    status: dict = {"source": "", "error": ""}
    stopping = threading.Event()
    bridge = None

    def log(line: str) -> None:
        low = line.lower()
        if "error" in low or "failed" in low:
            status["error"] = line.replace("[gst] ", "")[:160]
        if args.no_gui:
            print(line, flush=True)

    if args.file:
        status["source"] = f"ファイル {os.path.basename(args.file)}"
        threading.Thread(target=feed_file, daemon=True,
                         args=(probe, args.file, args.realtime, stopping.is_set,
                               status)).start()
    else:
        status["source"] = f"SDI デバイス{args.in_device} / {args.vmode}"
        try:
            bridge = start_capture(probe, args, log)
        except Exception as e:                # ポート確保・起動の失敗
            status["error"] = str(e)
            print(f"取り込みを開始できません: {e}")

        def watch():                          # gst が落ちたら理由を拾う
            if bridge is None:
                return
            bridge.wait()
            if not stopping.is_set():
                d = bridge.diagnose()
                status["error"] = (d.strip().splitlines()[-3] if d else
                                   "gst-launch が終了しました")
                if d:
                    print(d)
        threading.Thread(target=watch, daemon=True).start()

    def shutdown():
        stopping.set()
        if bridge is not None:
            bridge.stop()

    if args.no_gui:
        t0 = time.monotonic()
        try:
            while not args.seconds or time.monotonic() - t0 < args.seconds:
                time.sleep(min(5.0, args.seconds or 5.0))
                snap = probe.snapshot()
                a, b = headline(snap)
                print("\n" + "=" * 70 + f"\n{a}\n{b}\n" + "-" * 70)
                print(snap["text"], flush=True)
        except KeyboardInterrupt:
            pass
        shutdown()
        return 0 if probe.snapshot()["framing"] else 1

    try:
        run_gui(probe, args, status, shutdown)
    except Exception as e:
        shutdown()
        print(f"画面を開けません({e})。--no-gui を付けて実行してください。")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
