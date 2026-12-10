"""実際の収録音声から、マップ通信データの伝送条件を判別する.

仕様書に書かれていない2点を、実データから突き止めるための道具。

  1. **調歩同期の構成**(データ長・パリティ・極性・トーン周波数)
     考えうる組み合わせを総当たりで復調し、「:MOD 電文として正しく
     読めた件数」で判定する。電文は固定長・終端CRLF・全バイトBCDという
     厳しい条件を満たす必要があるので、誤った構成で偶然読めることは
     まず無い。正しい構成だけが大量に読める。

  2. **機体GPS高度の基準**(標高か、楕円体高か)
     日本付近では楕円体高は標高より 30〜45m 大きい(ジオイド高)。
     そこで高度を「正しい標高が分かっているもの」と突き合わせる:
       a) 地上にいる区間(速度ほぼ0)の高度 と その地点の地面の標高
       b) 同じ収録のNNN(音声3ch)の高度(GPS受信機のNMEA由来＝標高)
     差がほぼ0なら標高、+30〜45mなら楕円体高と判定する。
     どちらの材料も無い収録では判定できない(その旨を表示する)。

使い方:
    python -m cosmic_decoder.probe 収録.wav --channel 4
    python -m cosmic_decoder.probe 収録.mxf --channel 4 --nnn-channel 3
"""

from __future__ import annotations

import argparse
import statistics
import sys
from dataclasses import dataclass, field

import numpy as np

from nnn_decoder.demod import MSKDemodulator
from nnn_decoder.uart import UartDecoder

from .hdlc import HdlcDecoder, parse_ax25
from .packet import BcdError, MapPacket, MapParser, parse_info

#: 試すトーンの組 (名称, マーク周波数, スペース周波数)
TONE_SETS = [
    ("MSK 1200/1800Hz (NNNと同じ)", 1200.0, 1800.0),
    ("V.23 1300/2100Hz", 1300.0, 2100.0),
    ("Bell202 1200/2200Hz", 1200.0, 2200.0),
]
#: 試す調歩同期 (表示名, データ長, パリティ)
FRAMINGS = [
    ("8N1", 8, "none"), ("8E1", 8, "even"), ("8O1", 8, "odd"),
    ("7E1", 7, "even"), ("7O1", 7, "odd"),
]
_REV8 = bytes(int(f"{i:08b}"[::-1], 2) for i in range(256))
TERM_BYTES = b"\x0d\x0a"


@dataclass
class Trial:
    tones: str
    f_mark: float
    f_space: float
    invert: bool
    framing: str
    data_bits: int
    parity: str
    msb_first: bool
    packets: list = field(default_factory=list)    # [(時刻[s], MapPacket)]
    errors: int = 0
    chars: int = 0                                 # UARTとして成立した文字数
    note: str = ""                                 # 補足(AX.25の宛先など)
    raw: bytearray = field(default_factory=bytearray)   # 復号バイト列(先頭ぶん)

    @property
    def label(self) -> str:
        if self.framing == "HDLC":
            return f"HDLC(AX.25)・NRZI  {self.tones}"
        return (f"{self.framing}  {self.tones}"
                f"{'  極性反転' if self.invert else ''}"
                f"{'  MSBファースト' if self.msb_first else ''}")


def dominant_tones(x: np.ndarray, fs: float, n: int = 3) -> list[float]:
    """音声に多く含まれる周波数(トーンの見当をつけるための参考値)."""
    size = 4096
    if len(x) < size:
        return []
    acc = np.zeros(size // 2 + 1)
    win = np.hanning(size)
    step = max(size, (len(x) - size) // 200)
    for i in range(0, len(x) - size, step):
        acc += np.abs(np.fft.rfft(x[i:i + size] * win)) ** 2
    freqs = np.fft.rfftfreq(size, 1.0 / fs)
    band = (freqs > 300) & (freqs < 4000)
    acc = np.where(band, acc, 0.0)
    out = []
    for _ in range(n):
        k = int(np.argmax(acc))
        if acc[k] <= 0:
            break
        out.append(float(freqs[k]))
        lo, hi = max(0, k - 12), min(len(acc), k + 13)   # 近傍(約±140Hz)を除く
        acc[lo:hi] = 0.0
    return out


class Prober:
    """音声を流し込みながら全組み合わせを並行して試す(収録・生取り込み共用).

    ``feed()`` に1チャンネルぶんの音声を順に渡していくと、各構成で
    読めた電文が ``trials`` にたまっていく。
    """

    #: トーンの見当をつけるために先頭から保持する音声の長さ[秒]
    HEAD_SECONDS = 20.0
    #: 構成ごとに保持する電文の上限(長時間まわしてもメモリを食わないように)
    MAX_PACKETS = 20000
    #: 構成ごとに保持する復号バイト列の上限(読めないときの中身の調査用)
    MAX_RAW = 200_000

    def __init__(self, fs: float, baud: int = 1200):
        self.fs = float(fs)
        self.samples = 0
        self.peak = 0.0
        self._head: list[np.ndarray] = []
        self._head_len = 0
        self.trials: list[Trial] = []
        self._chains = []
        # 先頭の復調器(MSK 1200/1800・正極性)のビット列の性質
        self.bits_total = 0
        self.bits_flips = 0          # 隣のビットと値が違った回数
        self.bits_ones = 0
        self._last_bit = None
        for tname, fm, fsp in TONE_SETS:
            for invert in (False, True):
                dem = MSKDemodulator(self.fs, baud=baud, f_mark=fm,
                                     f_space=fsp, invert=invert)
                sets = []
                for fname, nb, par in FRAMINGS:
                    for msb in (False, True):
                        t = Trial(tname, fm, fsp, invert, fname, nb, par, msb)
                        sets.append((t, UartDecoder(nb, par), MapParser()))
                        self.trials.append(t)
                hd = None
                if not invert:               # NRZI は極性に依らないので片方だけ
                    ht = Trial(tname, fm, fsp, False, "HDLC", 8, "none", False)
                    self.trials.append(ht)
                    hd = (ht, HdlcDecoder())
                self._chains.append((dem, sets, hd))

    @property
    def duration(self) -> float:
        return self.samples / self.fs

    def head_audio(self) -> np.ndarray:
        return np.concatenate(self._head) if self._head else np.zeros(0)

    def feed(self, x: np.ndarray) -> None:
        x = np.asarray(x, dtype=np.float64)
        if len(x) == 0:
            return
        now = self.samples / self.fs
        self.samples += len(x)
        self.peak = max(self.peak, float(np.max(np.abs(x))))
        if self._head_len < self.HEAD_SECONDS * self.fs:
            self._head.append(x.copy())
            self._head_len += len(x)
        for ci, (dem, sets, hd) in enumerate(self._chains):
            bits = dem.process(x)
            if not bits:
                continue
            if hd is not None:
                ht, dec = hd
                for frame in dec.process(bits):
                    ax = parse_ax25(frame)
                    try:
                        pkt = parse_info(ax.info if ax is not None else frame)
                    except (ValueError, BcdError):
                        ht.errors += 1
                        continue
                    if ax is not None:
                        ht.note = f"送信元 {ax.source} → 宛先 {ax.dest}"
                    ht.packets.append((now, pkt))
                if len(ht.packets) > self.MAX_PACKETS:
                    del ht.packets[:len(ht.packets) - self.MAX_PACKETS]
                ht.frames_bad = dec.frames_bad
            if ci == 0:
                prev = self._last_bit
                for b in bits:
                    if prev is not None and b != prev:
                        self.bits_flips += 1
                    prev = b
                self._last_bit = prev
                self.bits_total += len(bits)
                self.bits_ones += sum(bits)
            for t, uart, parser in sets:
                data = bytes(c.value for c in uart.process(list(bits)))
                if t.msb_first:
                    data = data.translate(_REV8)
                t.chars += len(data)
                if len(t.raw) < self.MAX_RAW:
                    t.raw += data[:self.MAX_RAW - len(t.raw)]
                for pkt in parser.feed(data):
                    t.packets.append((now, pkt))
                if len(t.packets) > self.MAX_PACKETS:
                    del t.packets[:len(t.packets) - self.MAX_PACKETS]
                t.errors = parser.packets_error

    def ranked(self) -> list[Trial]:
        """読めた件数の多い順."""
        return sorted(self.trials, key=lambda t: len(t.packets), reverse=True)


def run_trials(x: np.ndarray, fs: float, baud: int = 1200,
               block_s: float = 0.1) -> list[Trial]:
    """トーン×極性×調歩同期×ビット順の全組み合わせで復調する(収録用)."""
    pr = Prober(fs, baud)
    block = max(1, int(fs * block_s))
    for i in range(0, len(x), block):
        pr.feed(x[i:i + block])
    ranked = pr.ranked()
    for t in ranked:                         # report() へ渡すための控え
        t.bits_total, t.bits_flips = pr.bits_total, pr.bits_flips
    return ranked


def describe_stream(trials: list[Trial], duration: float, *,
                    bits_total: int = 0, bits_flips: int = 0,
                    out=print) -> None:
    """電文が読めないときに、信号の中身から原因の手掛かりを出す.

    見るのは3点:
      * ビット列がほぼ交互(1010…)か → データの無い空送り(同期パターン)
      * UARTとして成立する文字がどれだけ出ているか、どんな値が多いか
      * ":MOD" / ":ANC" の目印があるか → あるのに読めないなら
        **電文の長さや中身が仕様書と違う**(その場合は実物を16進で表示)
    """
    out("")
    out("■ 信号の中身(読めない原因の手掛かり)")
    if bits_total > 200:
        flip = bits_flips / max(1, bits_total - 1)
        out(f"   ビットの交互率 {flip * 100:.0f}%  (MSK 1200/1800Hz として復調。"
            "乱数的なデータなら50%前後)")
        if flip > 0.9:
            out("   → ほぼ 1010… の繰り返しです。同期用の空送り(プリアンブル/55h)で、")
            out("     **この区間にはデータが載っていない**可能性が高い")
        elif flip < 0.1:
            out("   → ほぼ変化がありません。無変調のトーンか、変調方式が違います")
    cand = [t for t in trials if t.chars > 0]
    if not cand:
        out("   UARTとして成立する文字が1つも出ていません"
            "(変調方式かボーレートが違う可能性)")
        return

    def sig(t: Trial) -> int:
        return t.raw.count(b":MOD") + t.raw.count(b":ANC")

    cand.sort(key=lambda t: (sig(t), t.chars), reverse=True)
    for t in cand[:4]:
        n = len(t.raw)
        top = sorted(((t.raw.count(bytes([v])), v) for v in set(t.raw)),
                     reverse=True)[:3]
        tops = " ".join(f"{v:02X}h={c * 100 // max(1, n)}%" for c, v in top)
        out(f"   {t.label}")
        out(f"      文字 {t.chars} 個 (毎秒 {t.chars / max(duration, 1e-6):.0f})"
            f"  多い値: {tops}")
        out(f"      目印  \":MOD\" {t.raw.count(b':MOD')} 回  \":ANC\" "
            f"{t.raw.count(b':ANC')} 回  CR LF {t.raw.count(TERM_BYTES)} 回")
    best = cand[0]
    if sig(best) == 0:
        out("   → どの構成でも \":MOD\" / \":ANC\" の目印が見つかりません。")
        out("     データが載っていない区間か、変調・符号化が想定と違います。")
        out("     「音声を保存」で録った音声があれば、こちらで詳しく調べられます")
        return
    out(f"   → 目印は見つかっています({best.label})。")
    out("     **電文の長さか中身が仕様書(52/100バイト・BCD)と違う**可能性。実物:")
    raw = bytes(best.raw)
    pos, shown, gaps, lens = 0, 0, [], []
    prev = None
    while True:
        i = min((k for k in (raw.find(b":MOD", pos), raw.find(b":ANC", pos))
                 if k >= 0), default=-1)
        if i < 0:
            break
        if prev is not None:
            gaps.append(i - prev)
        j = raw.find(TERM_BYTES, i)
        if j >= 0:
            lens.append(j + 2 - i)
        if shown < 3:
            chunk = raw[i:i + 64]
            out("       " + " ".join(f"{b:02X}" for b in chunk[:32]))
            out("       " + " ".join(f"{b:02X}" for b in chunk[32:]))
            shown += 1
        prev, pos = i, i + 4
    if lens:
        common = max(set(lens), key=lens.count)
        out(f"     先頭から CR LF までの長さ: 最多 {common} バイト"
            f" (仕様書では MOD=52 / ANC=100)")
    if gaps:
        out(f"     目印どうしの間隔: 最多 {max(set(gaps), key=gaps.count)} バイト")


def judge_altitude(diffs: list[float]) -> tuple[str, str]:
    """(機体GPS高度 − 正しい標高) の列から高度の基準を判定する.

    Returns (判定, 説明)。判定は "標高" / "楕円体高" / "不明"。
    """
    if len(diffs) < 3:
        return "不明", "比較できるデータが足りません"
    med = statistics.median(diffs)
    spread = statistics.pstdev(diffs)
    desc = f"差の中央値 {med:+.1f} m (ばらつき {spread:.1f} m, {len(diffs)}件)"
    if spread > 25:
        return "不明", desc + "。ばらつきが大きく判定できません"
    if -12 <= med <= 12:
        return "標高", desc + "。ほぼ一致 → 標高(平均海面基準)。補正は不要"
    if 22 <= med <= 50:
        return "楕円体高", (desc + "。日本付近のジオイド高(30〜45m)に相当 → "
                            f"楕円体高。geoid_height_m に {med:.0f} 前後を設定")
    return "不明", desc + "。標高とも楕円体高とも言い切れない差です"


def _ground_diffs(pk: list, dem) -> list[float]:
    """地上区間(速度2kt未満)の (機体高度 − 地面の標高)."""
    out = []
    if dem is None:
        return out
    for p in pk:
        if p.speed_kt < 2.0:
            e = dem.elevation(p.lat, p.lon)
            if e is not None:
                out.append(p.alt_m - e)
    return out


def _nnn_diffs(packets: list, nnn: list) -> list[float]:
    """同時刻(±1.5秒)のNNN高度との差."""
    if not nnn:
        return []
    nt = np.array([t for t, _p in nnn])
    out = []
    for t, p in packets:
        k = int(np.argmin(np.abs(nt - t)))
        if abs(nt[k] - t) <= 1.5:
            out.append(p.alt_m - nnn[k][1].alt_m)
    return out


def altitude_verdict(best: "Trial | None", dem=None, nnn=None) -> tuple[str, str]:
    """高度の基準の総合判定 (判定, 根拠)。地上区間での比較を優先する."""
    if best is None or not best.packets:
        return "不明", "電文をまだ読めていません"
    v, d = judge_altitude(_ground_diffs([p for _t, p in best.packets], dem))
    if v != "不明":
        return v, "地上区間と地面の標高: " + d
    v, d = judge_altitude(_nnn_diffs(best.packets, nnn or []))
    if v != "不明":
        return v, "NNNの高度との比較: " + d
    return "不明", "地上区間(標高タイルあり)か、NNN音声が必要です"


def _runner_up(trials: list) -> int:
    """最有力とは**別の方式**で読めた件数の最大.

    同じ方式でトーンの組だけ違うもの(1200/1800 と 1200/2200 など)は、
    周波数が近いので両方で読めることがある。それは方式の取り違えではない
    ので、次点には数えない。
    """
    if not trials:
        return 0
    b = trials[0]
    key = (b.framing, b.invert, b.msb_first)
    return max((len(t.packets) for t in trials[1:]
                if (t.framing, t.invert, t.msb_first) != key), default=0)


def framing_verdict(trials: list) -> tuple["Trial | None", bool]:
    """(最有力の構成, 確定と言えるか)。20件以上読めて次点が1割以下なら確定."""
    if not trials or not trials[0].packets:
        return None, False
    best = trials[0]
    return best, (len(best.packets) >= 20
                  and _runner_up(trials) <= len(best.packets) * 0.1)


def _fmt_range(vals, unit="", nd=0) -> str:
    return f"{min(vals):.{nd}f}〜{max(vals):.{nd}f}{unit}" if vals else "-"


def report(x: np.ndarray, fs: float, trials: list[Trial], *, dem=None,
           nnn: list | None = None, out=print, duration: float | None = None,
           peak: float | None = None, bits_total: int = 0,
           bits_flips: int = 0) -> Trial | None:
    """判定結果を表示する。採用した構成(読めなければ None)を返す.

    x はトーンの見当をつけるための音声(生取り込みでは先頭部分だけ渡し、
    全体の長さとレベルは duration / peak で与える)。
    """
    dur = len(x) / fs if duration is None else duration
    if peak is None:
        peak = float(np.max(np.abs(x))) if len(x) else 0.0
    out(f"音声: {dur:.1f} 秒 / {fs:.0f} Hz / レベル最大 {peak:.3f}")
    tones = dominant_tones(x, fs)
    if tones:
        out("強い周波数成分: " + " / ".join(f"{f:.0f}Hz" for f in tones)
            + "   (トーンの見当)")
    out("")
    out("■ 伝送方式の判定(電文として正しく読めた件数の多い順)")
    for t in trials[:6]:
        out(f"   {len(t.packets):>5} 件  {t.label}")
    best = trials[0] if trials and trials[0].packets else None
    if best is None:
        out("")
        out("→ どの構成でも電文を読めませんでした。考えられる原因:")
        out("   ・チャンネルが違う(--channel を変えて試す)")
        out("   ・変調方式が想定と違う(上の「強い周波数成分」を確認)")
        out("   ・レベルが低すぎる/信号が入っていない")
        out("   ・その区間にデータが載っていない(機体側の装置が送信していない)")
        describe_stream(trials, dur, bits_total=bits_total,
                        bits_flips=bits_flips, out=out)
        return None
    second = _runner_up(trials)
    out("")
    if best.framing == "HDLC":
        out(f"→ 判定: 【HDLC(AX.25)・NRZI】 {best.tones}")
        out("   調歩同期(スタート/ストップビット)ではなく、同期式のHDLCフレームです。")
        out("   フラグ7Eh・ビットスタッフィング・FCS(CRC-16)つき。全件FCS検査済み。")
        out(f"   {best.note}  / FCS不一致で捨てた数 {getattr(best, 'frames_bad', 0)}"
            f"  (次点の構成は {second} 件)")
    else:
        out(f"→ 判定: 【{best.framing}】 {best.tones}"
            f"{' / 極性反転' if best.invert else ''}"
            f"{' / MSBファースト' if best.msb_first else ''}")
        out(f"   (データ長 {best.data_bits}bit, パリティ {best.parity}。"
            f"次点は {second} 件)")
    if second > len(best.packets) * 0.5:
        out("   ※ 次点との差が小さいため、長めの収録で再確認してください")

    pk: list[MapPacket] = [p for _t, p in best.packets]
    ts = [t for t, _p in best.packets]
    out("")
    out("■ 読めた電文の内容")
    kinds = sorted({p.kind for p in pk})
    rate = (len(pk) - 1) / (ts[-1] - ts[0]) if len(pk) > 1 and ts[-1] > ts[0] else 0
    out(f"   種別 {'/'.join(kinds)}  {len(pk)} 件  (毎秒 約{rate:.1f} 件)")
    out(f"   機体 {', '.join(sorted({p.station for p in pk}))}")
    out(f"   緯度 {_fmt_range([p.lat for p in pk], '', 5)}  "
        f"経度 {_fmt_range([p.lon for p in pk], '', 5)}")
    out(f"   高度 {_fmt_range([p.alt_m for p in pk], ' m')}  "
        f"速度 {_fmt_range([p.speed_kt for p in pk], ' kt', 1)}")
    gp = [p.gimbal_pitch for p in pk]
    neg = sum(1 for v in gp if v < 0)
    out(f"   ジンバルPITCH {_fmt_range(gp, '°', 1)}  "
        f"(負 {neg} 件 / 正または0 {len(gp) - neg} 件 → "
        f"{'下向きが負' if neg > len(gp) / 2 else '下向きが正の可能性'})")
    out(f"   HeadFOM {_fmt_range([p.head_fom for p in pk], '', 2)}  "
        f"INSモード {', '.join(sorted({p.ins_mode_name for p in pk}))}")

    out("")
    out("■ 機体GPS高度の基準の判定")
    judged = False
    # a) 地上にいる区間 × 地面の標高
    ground = [p for p in pk if p.speed_kt < 2.0]
    if ground and dem is not None:
        diffs = []
        for p in ground:
            e = dem.elevation(p.lat, p.lon)
            if e is not None:
                diffs.append(p.alt_m - e)
        if diffs:
            verdict, desc = judge_altitude(diffs)
            out(f"   a) 地上区間(速度2kt未満 {len(ground)}件)と地面の標高: 【{verdict}】")
            out(f"      {desc}")
            out("      ※ 250mメッシュの平均標高との比較。屋上ヘリポートなどでは"
                "建物の高さぶん大きく出ます")
            judged = verdict != "不明"
        else:
            out("   a) 地上区間はありますが、その地点の標高タイルがありません"
                "(build_dem で用意すると判定できます)")
    elif ground:
        g = ground[0]
        out(f"   a) 地上区間(速度2kt未満)あり: 高度 {_fmt_range([p.alt_m for p in ground], ' m')}"
            f" @ ({g.lat:.5f}, {g.lon:.5f})")
        out("      標高タイルが無いため自動判定できません。この地点の標高と"
            "見比べてください(差が+30〜45mなら楕円体高)")
    else:
        out("   a) 地上にいる区間(速度2kt未満)が収録に含まれていません")
    # b) NNN(音声3ch)の高度との比較
    if nnn:
        verdict, desc = judge_altitude(_nnn_diffs(best.packets, nnn))
        out(f"   b) NNN(GPS受信機)の高度との比較: 【{verdict}】")
        out(f"      {desc}")
        out("      ※ NNNの高度は10m刻みなので、±5m程度の粗さがあります")
        judged = judged or verdict != "不明"
    else:
        out("   b) NNNの高度との比較は行っていません"
            "(同じ収録に音声3chがあれば --nnn-channel 3 を付ける)")
    if not judged:
        out("   → この収録だけでは判定できません。離陸前(地上)を含む収録か、"
            "NNN音声を含む収録で再度お試しください")
    return best


def main(argv=None) -> int:
    from nnn_decoder.cli import extract_audio_with_ffmpeg, read_wav
    ap = argparse.ArgumentParser(
        description="収録音声からマップ通信データの調歩同期と高度の基準を判別する")
    ap.add_argument("input", help="収録ファイル(WAV。映像ファイルは ffmpeg が必要)")
    ap.add_argument("--channel", default="4",
                    help="マップ通信データの音声チャンネル(1始まり。既定4)")
    ap.add_argument("--nnn-channel", default=None,
                    help="NNN(GPS)の音声チャンネル。指定すると高度を突き合わせる")
    ap.add_argument("--baud", type=int, default=1200)
    ap.add_argument("--dem", default=None, help="標高タイルのフォルダ(既定: dem)")
    ap.add_argument("--audio-stream", type=int, default=0)
    args = ap.parse_args(argv)

    path = args.input
    if not path.lower().endswith(".wav"):
        path = extract_audio_with_ffmpeg(args.input, args.audio_stream)
    try:
        x, fs = read_wav(path, args.channel)
    except (ValueError, OSError) as e:
        print(f"読み込めません: {e}")
        return 1
    x = np.asarray(x, dtype=np.float64)

    from .dem import ConstantElevation, MeshElevation, default_dem
    dem = MeshElevation(args.dem) if args.dem else default_dem()
    if isinstance(dem, ConstantElevation):
        dem = None                                   # タイル無し

    nnn = None
    if args.nnn_channel:
        from nnn_decoder.pipeline import DecoderPipeline
        try:
            y, fs2 = read_wav(path, args.nnn_channel)
            pipe = DecoderPipeline(fs2, baud=1200)
            block = int(fs2 * 0.1)
            nnn = []
            y = np.asarray(y, dtype=np.float64)
            for i in range(0, len(y), block):
                for p in pipe.process(y[i:i + block]):
                    nnn.append((i / fs2, p))
            print(f"NNN(ch{args.nnn_channel}): {len(nnn)} 件を復調")
        except (ValueError, OSError) as e:
            print(f"NNNチャンネルを読めません: {e}")

    print(f"ファイル: {args.input}  チャンネル {args.channel}")
    trials = run_trials(x, fs, baud=args.baud)
    best = report(x, fs, trials, dem=dem, nnn=nnn,
                  bits_total=getattr(trials[0], 'bits_total', 0),
                  bits_flips=getattr(trials[0], 'bits_flips', 0))
    return 0 if best else 1


if __name__ == "__main__":
    sys.exit(main())
