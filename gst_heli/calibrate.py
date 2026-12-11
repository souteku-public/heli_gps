"""バーンインの「時間の余裕」を、このPCで測って決める(calibrate_burnin.bat).

カクつかない範囲でいちばん遅延の少ない設定を探す。余裕は2か所ある:

  合成の待ち時間(compositor latency)
      入力の絵が届くのを合成が待つ時間。足りないと、間に合わなかった入力を
      捨てて前の絵を繰り返す(画が1コマ止まって飛ぶ)。
  出力の処理期限(processing-deadline)
      合成した絵を出力形式に直して DeckLink に渡すまでの持ち時間。
      足りないと DeckLink の予約時刻に遅れる。

やり方:

1. **測る** — 余裕を大きく取って(合成 100ms・出力 100ms)数分間送出し、
   GStreamer に詳しいログをファイルへ書かせる。フレームごとに「入力の絵が
   合成の締め切りの何ms前に届いたか」が分かるので、いちばん際どかった
   フレームから、合成の待ち時間をどこまで削れるかを計算する
   (安全分として 0.5 フレームを残す)。

2. **探す** — 出力の処理期限を小さい方から試し(20→40→60→80→100ms…)、
   乱れたフレームが1つも出なかった最初の値を見つける。
   出力側は途中に待ち行列があるため、ログから余りを正しく読み取れない。
   そのため実際に試して確かめる。

3. **確かめる** — 見つけた値より1段大きい値(安全分)で、もう一度長めに
   送出して、乱れが **1つも無い** ことを確かめる。あれば1段戻して確かめ直す。

4. 結果を burnin_margin.json に保存する。起動バッチの MARGIN=auto(既定)が
   これを読む。

乱れとして数えるもの(どれか1つでもあればカクつきとみなす):
  * 合成が待ちきれずに捨てた入力フレーム
  * 出力の締め切りに遅れて捨てたフレーム / DeckLink が遅れて出した・出せなかったフレーム
  * DeckLink の入力で取りこぼしたフレーム
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field

FRAME_MS = 1001 / 30.0                     # 29.97fps の1フレーム[ms]
MEASURE_MARGIN = (100, 100)                # 測るときの余裕(合成ms, 出力ms)
MEASURE_MARGIN_WIDE = (200, 200)           # それでも乱れたときにもう一度だけ
SAFETY_COMP_MS = FRAME_MS / 2              # 合成側に残す安全分
# 出力の処理期限の候補[ms]。送出側が位相合わせで切り上げるので、実際の値は
# 1フレームずつ違う段になる(表示はフレーム単位なので、それより細かく刻む意味は無い)
DEADLINE_LEVELS = (10, 44, 77, 111, 144, 177, 211, 244)
PHASE_OK = (1.0, 20.0)                     # 出力の位相がこの範囲なら良い[ms]
COMP_MAX_MS = 300
COMP_FALLBACK_MS = 34                      # 合成の余りを測れなかったときの出発点(1フレーム)
WARMUP_S = 5.0                             # 立ち上がりの数秒は数えない
COOLDOWN_S = 2.0                           # 止める直前の数秒も数えない
MAX_RETRIES = 3
MEASURE_S, SEARCH_S, CONFIRM_S = 180, 120, 300

# ---------------- ログの読み取り ----------------

_T = r"(\d+):(\d\d):(\d\d)\.(\d{9})"
# 関数名には C++ の "クラス::関数" もある(DeckLink の完了通知など)
_LINE = re.compile(r"^" + _T + r"\s+\d+\s+\S+\s+([A-Z]+)\s+(\S+)\s+\S+?:\d+:([\w:~]+):<([^>]*)>\s?(.*)$")
# GStreamer 1.26 以降の decklinkvideosink: DeckLink に予約したときの記録
#   Scheduling video frame %p at <予約した区切り> with duration <1フレーム>
#   sync time <目を覚ました予定(表示予定 − 30ms)> clock time <その時の時計>
_DL_SCHED = re.compile(r"Scheduling video frame \S+ at " + _T + r" with duration " + _T
                       + r" sync time " + _T + r" clock time " + _T)
_AGG_WAIT = re.compile(r"possibly waiting for clock to reach " + _T + r" \(base " + _T
                       + r" start " + _T + r" latency " + _T + r" current " + _T + r"\)")
_AGG_RET = re.compile(r"^clock returned (\d+) \(jitter: ([-+])" + _T + r"\)")
_SINK_RET = re.compile(r"^clock returned (-?\d+), jitter ([-+])" + _T)


def _ns(h, m, s, ns) -> int:
    return ((int(h) * 60 + int(m)) * 60 + int(s)) * 1_000_000_000 + int(ns)


@dataclass
class Stats:
    """1回の送出(測定または確認)のログから集めた数字."""
    comp_slack_ms: list = field(default_factory=list)   # 合成側の余り(フレームごと)
    sink_slack_ms: list = field(default_factory=list)   # 出力側の余り(フレームごと)
    input_drops: int = 0        # 合成が待ちきれずに捨てた入力フレーム
    comp_timeouts: int = 0      # 合成が締め切りまで待った回数(参考)
    sink_too_late: int = 0      # 出力の締め切りに遅れて捨てたフレーム
    sink_late: int = 0          # 出力の締め切りを過ぎて届いた(捨てずに遅れて出した)フレーム
    dl_late: int = 0            # DeckLink: 予約時刻に遅れて出た
    dl_dropped: int = 0         # DeckLink: 出せずに捨てた
    src_dropped: int = 0        # DeckLink 入力: 取りこぼし
    reported: int = 0           # 送出アプリ自身が数えた遅れ・破棄(念のための二重化)
    lines: int = 0
    seconds: float = 0.0
    slip_times: list = field(default_factory=list)     # 乱れた時刻[秒](周期の判定用)
    frames: int = 0             # 出力に届いたフレーム数(測定区間)
    phases_ms: list = field(default_factory=list)       # 出力の位相(1.26以降のみ)
    allpads: int = 0            # 合成が待たずに済んだ回数(入力が先に来ていた)
    counts: dict = field(default_factory=dict)          # (分類, 要素) → 行数(診断用)

    def phase(self):
        """出力の位相[ms](表示予定時刻が、予約した区切りの何ms後ろか)。不明なら None."""
        if not self.phases_ms:
            return None
        v = sorted(self.phases_ms)
        return v[len(v) // 2]

    @property
    def comp_coverage(self) -> float:
        """合成側の余りを測れたフレームの割合."""
        return len(self.comp_slack_ms) / self.frames if self.frames else 0.0

    @property
    def slips(self) -> int:
        return (self.input_drops + self.sink_too_late + self.sink_late + self.dl_late
                + self.dl_dropped + self.src_dropped + self.reported)

    def min_comp(self):
        return min(self.comp_slack_ms) if self.comp_slack_ms else None

    def min_sink(self):
        return min(self.sink_slack_ms) if self.sink_slack_ms else None

    def describe_slips(self) -> str:
        parts = []
        for n, label in ((self.input_drops, "合成で捨てた入力"),
                         (self.sink_too_late, "出力の締め切り遅れで破棄"),
                         (self.sink_late, "出力の締め切りを過ぎて到着"),
                         (self.dl_late, "DeckLink 出力の遅れ"),
                         (self.dl_dropped, "DeckLink 出力の欠落"),
                         (self.src_dropped, "DeckLink 入力の取りこぼし"),
                         (self.reported, "送出アプリが検知した乱れ")):
            if n:
                parts.append(f"{label} {n}")
        return " / ".join(parts) or "なし"


def parse_log(path: str, sink: str = "vout", comp: str = "comp",
              warmup_s: float = WARMUP_S, cooldown_s: float = COOLDOWN_S) -> Stats:
    """GStreamer の計測ログ(CALIBRATION_DEBUG)を読んで Stats にする.

    立ち上がり(warmup_s)と止める直前(cooldown_s)は数えない。
    止めるときは入力が途切れて合成が締め切りまで待つので、それを
    「余りが無い」と誤って数えないため。
    """
    events = []                    # (ログ時刻ns, 種類, 値)
    pending = None                 # 合成が待ち始めたとき (締め切り, 時計, ログ時刻)
    t_start = None
    t_last = 0
    lines = 0
    counts: dict = {}
    sink_pad0 = f"{comp}:sink_0"
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            m = _LINE.match(line)
            if not m:
                continue
            lines += 1
            t = _ns(*m.group(1, 2, 3, 4))
            cat, func, obj, msg = m.group(6, 7, 8, 9)
            t_last = max(t_last, t)
            key = (cat, obj)
            counts[key] = counts.get(key, 0) + 1

            if cat == "aggregator" and obj == comp:
                if func == "gst_aggregator_wait_and_check":
                    w = _AGG_WAIT.search(msg)
                    if w:
                        g = w.groups()
                        # base(基準時刻)は 0 のこともある(DeckLink の時計は
                        # 0 から始まりうる)。締め切りと現在時刻は同じ時計なので
                        # そのまま使える。再生開始前の行は立ち上がりで除かれる。
                        target, current = _ns(*g[0:4]), _ns(*g[16:20])
                        if t_start is None:
                            t_start = t
                        pending = (target, current, t)
                        continue
                    if "all pads have data" in msg:
                        events.append((t, "allpads", None))
                        if t_start is None:
                            t_start = t
                        continue
                    r = _AGG_RET.match(msg)
                    if r and pending is not None:
                        target, current, t_wait = pending
                        woke = current + (t - t_wait)
                        events.append((t, "comp", (target, (target - woke) / 1e6,
                                                   r.group(1) == "0")))
                        pending = None
                continue
            if cat == "videoaggregator" and obj == sink_pad0:
                if "replacing old buffer" in msg or "Buffer from the past" in msg:
                    events.append((t, "input_drops", None))
                continue
            if cat == "basesink" and obj == sink:
                r = _SINK_RET.match(msg)
                if r:
                    if t_start is None:
                        t_start = t
                    j = _ns(*r.group(3, 4, 5, 6)) / 1e6
                    events.append((t, "sink", j if r.group(2) == "-" else -j))
                elif "buffer is too late" in msg:
                    events.append((t, "sink_too_late", None))
                continue
            if cat == "decklinkvideosink":
                d = _DL_SCHED.search(msg) if msg.startswith("Scheduling video frame") else None
                if d:
                    g = d.groups()
                    sched, sync, now = _ns(*g[0:4]), _ns(*g[8:12]), _ns(*g[12:16])
                    if t_start is None:
                        t_start = t
                    # 余り = 予約した区切り − 予約した時刻(マイナス = 区切りを過ぎてから予約)
                    # 位相 = 表示予定(sync + 30ms) − 予約した区切り
                    events.append((t, "dl_sched", ((sched - now) / 1e6,
                                                   (sync + 30_000_000 - sched) / 1e6)))
                elif "Late Frame" in msg:
                    events.append((t, "dl_late", None))
                elif "Dropped Frame" in msg:
                    events.append((t, "dl_dropped", None))
                continue
            if cat == "decklinkvideosrc" and re.search(r"[Dd]ropped \d+", msg):
                events.append((t, "src_dropped", None))

    st = Stats(lines=lines, counts=counts)
    if t_start is None:
        return st
    lo = t_start + warmup_s * 1e9
    hi = t_last - cooldown_s * 1e9
    st.seconds = max(0.0, (hi - lo) / 1e9)
    by_deadline: dict[int, float] = {}
    for t, kind, val in events:
        if not (lo <= t <= hi):
            continue
        rel = (t - t_start) / 1e9
        if kind == "comp":
            target, slack, timed_out = val
            by_deadline[target] = slack          # 同じ締め切りなら最後に起きた時
            st.comp_timeouts += timed_out
        elif kind == "sink":
            st.sink_slack_ms.append(val)
            st.frames += 1
            if val < 0:                      # 表示の時刻を過ぎてから出力に届いた
                st.sink_late += 1
                st.slip_times.append(rel)
        elif kind == "dl_sched":
            slack, phase = val
            st.sink_slack_ms.append(slack)
            st.phases_ms.append(phase)
            st.frames += 1
        elif kind == "allpads":
            st.allpads += 1
        else:
            setattr(st, kind, getattr(st, kind) + 1)
            st.slip_times.append(rel)
    st.comp_slack_ms = list(by_deadline.values())
    return st


# ---------------- 余裕の計算 ----------------

def recommend_comp(st: Stats, comp_ms: float) -> int:
    """測った余りから、合成の待ち時間をどこまで削れるか(安全分を残す)."""
    mc = st.min_comp()
    if mc is None:
        raise ValueError("計測ログに合成の記録がありません(GStreamer の版が違う可能性)")
    cut = max(0.0, min(mc - SAFETY_COMP_MS, comp_ms))
    return int(math.ceil(comp_ms - cut))


def phase_ok(st: Stats) -> bool:
    """出力の位相がそろっているか(分からない古い GStreamer では True)."""
    ph = st.phase()
    return ph is None or PHASE_OK[0] <= ph <= PHASE_OK[1]


def next_deadline(ms: int):
    """出力の処理期限の、次に大きい候補(無ければ None)."""
    return next((d for d in DEADLINE_LEVELS if d > ms), None)


def periodic(times: list, tol: float = 0.15):
    """乱れが一定間隔で起きているなら、その間隔[秒]を返す(クロックずれの手がかり)."""
    if len(times) < 3:
        return None
    gaps = [b - a for a, b in zip(times, times[1:]) if b - a > 0.5]
    if len(gaps) < 2:
        return None
    mean = sum(gaps) / len(gaps)
    if all(abs(g - mean) <= tol * mean for g in gaps):
        return mean
    return None


# ---------------- 診断 ----------------

def quick_check(path: str, max_bytes: int = 40_000_000) -> dict:
    """書きかけの計測ログをざっと見て、使える記録があるかを返す(早めの見切り用)."""
    out = {"lines": 0, "parsed": 0, "agg_wait": 0, "sink": 0, "unparsed_sample": []}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            read = 0
            for line in f:
                read += len(line)
                if read > max_bytes:
                    break
                out["lines"] += 1
                m = _LINE.match(line)
                if not m:
                    if len(out["unparsed_sample"]) < 5 and line.strip():
                        out["unparsed_sample"].append(line.rstrip()[:200])
                    continue
                out["parsed"] += 1
                cat, obj, msg = m.group(6), m.group(8), m.group(9)
                if cat == "aggregator" and "possibly waiting" in msg:
                    out["agg_wait"] += 1
                elif cat == "basesink" and obj == "vout" and msg.startswith("clock returned"):
                    out["sink"] += 1
                elif cat == "decklinkvideosink" and msg.startswith("Scheduling video frame"):
                    out["sink"] += 1
    except OSError:
        pass
    return out


def write_report(path: str, log_path: str | None, st: "Stats | None", tail: list,
                 note: str) -> None:
    """うまく測れなかったときに、送ってもらう小さな報告ファイルを書く."""
    lines = [f"calibrate_burnin 報告  {_dt.datetime.now():%Y-%m-%d %H:%M}", note, ""]
    try:
        from .gst_subprocess import find_gst_launch
        v = subprocess.run([find_gst_launch(None), "--version"], capture_output=True,
                           text=True, timeout=10).stdout.strip()
        lines += ["[GStreamer]", v, ""]
    except Exception as e:
        lines += [f"[GStreamer] 版を取得できません: {e}", ""]
    if st is not None:
        lines += ["[集計]", f"行数 {st.lines} / フレーム {st.frames} / 合成の記録 "
                  f"{len(st.comp_slack_ms)} / 合成が待たずに済んだ {st.allpads} / "
                  f"乱れ {st.describe_slips()}", ""]
        lines += ["[分類・要素ごとの行数(上位30)]"]
        for (cat, obj), n in sorted(st.counts.items(), key=lambda kv: -kv[1])[:30]:
            lines.append(f"  {n:8d}  {cat}  <{obj}>")
        lines.append("")
    if log_path and os.path.exists(log_path):
        want = {"aggregator": 25, "videoaggregator": 10, "basesink": 15,
                "decklinkvideosink": 10, "decklinkvideosrc": 10}
        got = {k: [] for k in want}
        other = []
        size = os.path.getsize(log_path)
        with open(log_path, encoding="utf-8", errors="replace") as f:
            # 立ち上がりを過ぎたあたり(ファイルの中ほど)から採る
            f.seek(size // 2)
            f.readline()
            for line in f:
                m = _LINE.match(line)
                if not m:
                    if len(other) < 10 and line.strip():
                        other.append(line.rstrip()[:300])
                    continue
                cat = m.group(6)
                if cat in got and len(got[cat]) < want[cat]:
                    got[cat].append(line.rstrip()[:300])
                if all(len(got[k]) >= want[k] for k in want) and len(other) >= 10:
                    break
        lines += [f"[計測ログ {size / 1e6:.1f}MB の中ほどから抜粋]"]
        for k, v in got.items():
            lines += [f"-- {k} ({len(v)}行)"] + v
        lines += ["-- 読み取れなかった行", *other, ""]
    lines += ["[送出アプリの最後の出力]", *tail[-30:]]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


# ---------------- 実行 ----------------

def _run_once(app: str, passthrough: list, comp_ms: int, deadline_ms: int,
              seconds: float, workdir: str, tag: str, log=print) -> Stats:
    """送出アプリを決めた余裕で seconds 秒だけ動かし、計測ログを読んで返す."""
    import threading
    path = os.path.join(workdir, f"{tag}.log")
    if os.path.exists(path):
        os.remove(path)
    cmd = [sys.executable, "-m", app, "--source", "decklink", "--output", "decklink",
           "--output-mode", "burnin", "--burnin-margin", f"{comp_ms},{deadline_ms}",
           "--run-seconds", str(seconds), "--gst-debug-file", path] + list(passthrough)
    log(f"  余裕 合成 {comp_ms}ms / 出力 {deadline_ms}ms で {seconds:.0f} 秒間送出します…")
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, encoding="utf-8", errors="replace", env=env)
    tail: list[str] = []

    def reader():
        for line in p.stdout:
            line = line.rstrip()
            tail.append(line)
            del tail[:-30]
            if (line.startswith("[late]") or line.startswith("ERROR")
                    or "起動できません" in line):
                log("    " + line)
    th = threading.Thread(target=reader, daemon=True)
    th.start()
    t0 = time.monotonic()
    shown = 0
    checked = False
    while p.poll() is None:
        el = time.monotonic() - t0
        if el > seconds + 90:                 # 止まらないときの保険
            p.kill()
            break
        if not checked and el >= min(30.0, seconds * 0.6):
            # 30秒たったところで、使える記録が出ているかを確かめる。
            # 出ていなければ最後まで待たずに止めて、理由を調べる。
            checked = True
            qc = quick_check(path)
            if qc["sink"] == 0:
                p.kill()
                p.wait()
                th.join(timeout=5)
                _fail_report(path, None, tail, log,
                             "30秒たっても出力の記録がありません",
                             f"ログ {qc['lines']} 行のうち読めた行 {qc['parsed']}、"
                             f"合成の記録 {qc['agg_wait']}、出力の記録 {qc['sink']}",
                             qc["unparsed_sample"])
        if el >= shown + 30 and el < seconds:
            shown = int(el // 30) * 30
            log(f"    … {shown} / {seconds:.0f} 秒")
        time.sleep(0.5)
    th.join(timeout=5)
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        log("  [NG] 計測ログができませんでした。送出が起動していない可能性があります:")
        for t in tail[-12:]:
            log("    " + t)
        raise RuntimeError("計測ログが空です(送出が起動しませんでした)")
    st = parse_log(path)
    # 送出アプリ自身の集計(-m の qos など)も見る。ログの書式が GStreamer の版で
    # 変わって数え漏らしても、こちらで拾えるように。
    summary = next((t for t in reversed(tail) if t.startswith("[drop-summary] ")), None)
    if summary:
        try:
            d = json.loads(summary[len("[drop-summary] "):])
            # 起動直後を除いた件数。ログ側で数えたものと重ならない分だけ足す
            logged = (st.dl_late + st.dl_dropped + st.sink_too_late + st.sink_late
                      + st.src_dropped)
            st.reported = max(0, int(d.get("events", 0)) - logged)
        except (ValueError, TypeError):
            pass
    if st.frames == 0:
        _fail_report(path, st, tail, log, "出力の記録がありません",
                     f"ログ {st.lines} 行を読みましたが、出力に届いたフレームの記録が"
                     "ありませんでした", [])
    st.log_path = path
    ph = st.phase()
    log(f"    入力の余り 最小 {_fmt(st.min_comp())}"
        f"(測れたフレーム {st.comp_coverage * 100:.0f}%)"
        + (f" / 出力の位相 {ph:.1f}ms" if ph is not None else "")
        + f" / 乱れ: {st.describe_slips()}  ({st.seconds:.0f}秒・{st.frames}フレーム)")
    if os.environ.get("HELI_CALIB_KEEP_LOG") != "1":
        try:
            os.remove(path)                   # ログは大きいので消す
        except OSError:
            pass
    return st


def _fail_report(log_path, st, tail, log, title, detail, unparsed) -> None:
    from .gst_subprocess import _app_dir
    report = os.path.join(_app_dir(), "calibrate_report.txt")
    try:
        write_report(report, log_path, st, tail, f"{title}: {detail}")
        where = f"\n    詳しい記録を保存しました → {report}\n    このファイルを送ってください。"
    except OSError as e:
        where = f"(報告ファイルを書けませんでした: {e})"
    log(f"  [NG] {title}。{detail}")
    for u in unparsed[:3]:
        log("    読めなかった行の例: " + u)
    for t in tail[-6:]:
        log("    " + t)
    raise RuntimeError(f"{title}{where}")


def software_delay_frames(comp_ms: float, deadline_ms: float) -> int:
    """入力のフレームが出力に出るまでの、ソフト内の遅れ[フレーム](位相合わせ後).

    遅延 = 入力1フレーム + 合成の待ち時間 + 出力の処理期限(位相合わせ後)。
    出力はフレームの区切りに切り捨てて予約されるので、位相分を引いて数える。
    """
    from .gst_subprocess import OUTPUT_PHASE_MS, aligned_deadline_ns, frame_ns
    fd = frame_ns()
    total = fd + comp_ms * 1e6 + aligned_deadline_ns(comp_ms, deadline_ms)
    return int(round((total - OUTPUT_PHASE_MS * 1e6) / fd))


def _aligned_ms(comp: int, dl: int) -> float:
    from .gst_subprocess import aligned_deadline_ns
    return aligned_deadline_ns(comp, dl) / 1e6


def _fmt(v) -> str:
    return "—" if v is None else f"{v:.1f}ms"


def calibrate(app: str, passthrough: list, measure_s: float = MEASURE_S,
              search_s: float = SEARCH_S, confirm_s: float = CONFIRM_S,
              out_path: str = "burnin_margin.json", log=print,
              runner=_run_once) -> dict | None:
    workdir = tempfile.mkdtemp(prefix="heli_calib_")
    log("=" * 66)
    log("  バーンインの余裕を、このPCで測って決めます")
    log("=" * 66)
    log("  ・SDI入力に、ふだん使う映像(収録素材でよい)を流しておいてください")
    log("  ・SDI出力は実際に出ます。オンエアに使っていない状態で行ってください")
    log("  ・ふだんの運用と同じように、制御UIを開いたまま・他のアプリも同じ状態で")
    est = (measure_s + search_s * 3 + confirm_s) / 60
    log(f"  ・かかる時間: 約 {est:.0f} 分(PC によって前後します)")
    log("")

    def run(c, d, secs, tag):
        return runner(app, passthrough, c, d, secs, workdir, tag, log=log)

    log("[1/4] 余裕を大きく取って、合成の待ち時間がどれだけ要るかを測ります")
    c0, d0 = MEASURE_MARGIN
    st = run(c0, d0, measure_s, "measure")
    if st.slips:
        per = periodic(st.slip_times)
        log("  余裕を大きく取っても乱れました。さらに大きく取って測り直します。")
        if per:
            log(f"  (乱れが約 {per:.0f} 秒ごとに起きています。基準同期(REF)が入っていない"
                "など、入力と出力のクロックのずれの可能性があります)")
        c0, d0 = MEASURE_MARGIN_WIDE
        st = run(c0, d0, measure_s, "measure2")
        if st.slips:
            _report_unfixable(st, log)
            return None
    if st.comp_coverage >= 0.5:
        comp = recommend_comp(st, c0)
        log(f"  → 合成の待ち時間: {comp}ms(入力はいちばん遅いときで締め切りの "
            f"{st.min_comp():.0f}ms 前に届いていました)")
    else:
        # 合成がほとんど待っていない = 入力がいつも先に届いていて、合成は出力側の
        # 都合で動いている。ログから余りを計算できないので、小さい値から試して
        # 「合成で入力を捨てた」が出たら増やす(下の探索で自動的にそうなる)。
        comp = COMP_FALLBACK_MS
        log(f"  合成はほとんど入力を待っていませんでした(測れたフレーム "
            f"{st.comp_coverage * 100:.0f}%)。合成の待ち時間は {comp}ms から試して確かめます")

    log("")
    log("[2/4] 出力の処理期限を、小さい方から試します")
    dl = DEADLINE_LEVELS[0]
    while True:
        vst = run(comp, dl, search_s, f"search_{comp}_{dl}")
        if vst.input_drops:
            comp += int(math.ceil(FRAME_MS))
            log(f"  合成で入力を捨てました。合成の待ち時間を {comp}ms に増やして試し直します")
            if comp > COMP_MAX_MS:
                _report_unfixable(vst, log)
                return None
            continue
        if not vst.slips and not phase_ok(vst):
            # 位相合わせが効いていない(音声側の遅延の方が長いなど)。1段上げる
            log(f"  出力の位相が {vst.phase():.1f}ms でそろっていません。1段上げます")
        elif not vst.slips:
            log(f"  → 出力 {dl}ms で乱れ 0")
            break
        nd = next_deadline(dl)
        if nd is None:
            _report_unfixable(vst, log)
            return None
        log(f"  乱れあり({vst.describe_slips()})→ {nd}ms で試します")
        dl = nd

    # 安全分: 見つけた値より1段大きく
    safe = next_deadline(dl) or dl
    log("")
    log(f"[3/4] 安全分を足した値(合成 {comp}ms / 出力 {safe}ms)で、長めに確かめます")
    dl = safe
    for attempt in range(MAX_RETRIES + 1):
        cst = run(comp, dl, confirm_s, f"confirm{attempt}")
        if not cst.slips and phase_ok(cst):
            break
        if cst.input_drops:
            comp += int(math.ceil(FRAME_MS))
        else:
            dl = next_deadline(dl) or dl + int(math.ceil(FRAME_MS))
        log(f"  乱れがありました({cst.describe_slips()})。1段戻して確かめ直します"
            f" → 合成 {comp}ms / 出力 {dl}ms")
    else:
        log("  何度戻しても乱れが残りました。測定中に条件が変わった可能性があります。")
        log("  もう一度、ふだんと同じ状態で実行してください。")
        return None

    result = {
        "comp_ms": comp, "deadline_ms": dl,
        "measured_at": _dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "measure_seconds": measure_s, "confirm_seconds": confirm_s,
        "min_comp_slack_ms": (round(st.min_comp(), 1)
                              if st.min_comp() is not None else None),
        "comp_measured": st.comp_coverage >= 0.5,
        "output_phase_ms": (round(cst.phase(), 1) if cst.phase() is not None else None),
        "deadline_aligned_ms": round(_aligned_ms(comp, dl), 1),
        "confirm_min_comp_slack_ms": (round(cst.min_comp(), 1)
                                      if cst.min_comp() is not None else None),
        "app": app,
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    from .gst_subprocess import BURNIN_MARGINS, MARGIN_UNCALIBRATED
    hc, hd = BURNIN_MARGINS[MARGIN_UNCALIBRATED]
    log("")
    log("[4/4] 結果")
    log(f"  余裕: 合成 {comp}ms / 出力 {dl}ms  を保存しました → {out_path}")
    mine, high = software_delay_frames(comp, dl), software_delay_frames(hc, hd)
    log(f"  ソフト内の遅れ: {mine} フレーム(未測定のとき {high} フレーム)")
    if mine < high:
        log(f"  未測定のときより {high - mine} フレーム遅延が減ります。")
    elif mine > high:
        log(f"  このPCでは未測定のときより {mine - high} フレーム多く要ります"
            "(未測定のままだとカクつきます)。")
    log("  ※ 実際のSDI入力→出力の遅れは、これに入出力機器の分が加わります。")
    log(f"  確認の {confirm_s:.0f} 秒間、乱れたフレームは 0 でした。")
    log("  起動バッチの MARGIN が auto(既定)なら、次の起動からこの値を使います。")
    log("  ※ PC・入出力機器・映像の形式・常駐ソフトを変えたら、測り直してください。")
    return result


def _report_unfixable(st: Stats, log) -> None:
    log("")
    log("  [NG] 余裕をかなり大きく取っても乱れが残りました:  " + st.describe_slips())
    per = periodic(st.slip_times)
    if per:
        log(f"  乱れが約 {per:.0f} 秒ごとの一定間隔で起きています。")
        log("  → 入力と出力のクロックがずれている可能性が高いです。遅延を増やしても直りません。")
        log("    ・UltraStudio の REF 入力に基準同期信号を入れてください")
        log("    ・Desktop Video Setup の出力の基準(Reference)設定を確認してください")
    elif st.src_dropped:
        log("  → DeckLink の入力で取りこぼしています。接続(ケーブル/Thunderbolt)と")
        log("    入力の映像形式(VMODE)を確認してください。")
    else:
        log("  → PC の処理が追いついていない可能性があります。電源につなぎ、")
        log("    Windows の電源モードを「最適なパフォーマンス」にして、")
        log("    不要なアプリを閉じてからもう一度実行してください。")


def build_parser():
    ap = argparse.ArgumentParser(description="バーンインの余裕を測って決める")
    ap.add_argument("--app", default="gst_heli.app",
                    help="送出アプリ(gst_heli.app / cosmic_heli.app / landmark_heli.app)")
    ap.add_argument("--measure-seconds", type=float, default=MEASURE_S)
    ap.add_argument("--search-seconds", type=float, default=SEARCH_S)
    ap.add_argument("--confirm-seconds", type=float, default=CONFIRM_S)
    ap.add_argument("--out", default=None, help="結果の保存先(既定: アプリのフォルダ)")
    return ap


def main(argv=None):
    args, passthrough = build_parser().parse_known_args(argv)
    from .gst_subprocess import MARGIN_FILE, _app_dir
    out = args.out or os.path.join(_app_dir(), MARGIN_FILE)
    try:
        res = calibrate(args.app, passthrough, args.measure_seconds,
                        args.search_seconds, args.confirm_seconds, out)
    except (RuntimeError, ValueError) as e:
        print(f"  [NG] {e}")
        res = None
    return 0 if res else 1


if __name__ == "__main__":
    raise SystemExit(main())
