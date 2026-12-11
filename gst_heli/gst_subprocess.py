"""PyGObject不要のGStreamerブリッジ(gst-launchサブプロセス + TCP).

Windowsで import gi(PyGObject) を使わずに済むよう、実績のある gst-launch-1.0 を
サブプロセスとして起動し、音声/映像を localhost TCP で Python とやり取りする。

  gst-launch(1プロセス):
    decklinkvideosrc → fakesink            (音声取得に必須の映像入力)
    decklinkaudiosrc → audioconvert → tcpclientsink(→ Pythonの音声サーバ)
    tcpclientsrc(← Pythonの映像サーバ) → rawvideoparse → decklinkvideosink(Fill&Key)

  Python:
    音声サーバ: PCM(S16LE, Nch)を受信し on_audio() へ
    映像サーバ: フレーム(BGRA)を frame_provider() から取り、送出(TCPの背圧で自然にペース調整)

pipeline文字列は実機検証済みの値(mode=1080i5994, framerate=30000/1001,
interlace-mode=interleaved, video-format=8bit-bgra, keyer-mode=external)。
"""

from __future__ import annotations

import os
import shutil
import socket
import re
import subprocess
import threading
import time

import numpy as np

from . import winperf


def find_gst_launch(explicit: str | None = None) -> str:
    """gst-launch-1.0 の実行パスを探す."""
    if explicit:
        return explicit
    exe = shutil.which("gst-launch-1.0")
    if exe:
        return exe
    # 既定インストール先の候補
    for p in (r"C:\Program Files\gstreamer\1.0\msvc_x86_64\bin\gst-launch-1.0.exe",
              r"C:\gstreamer\1.0\msvc_x86_64\bin\gst-launch-1.0.exe"):
        import os
        if os.path.exists(p):
            return p
    return "gst-launch-1.0"


class PortError(RuntimeError):
    """localhost のポートが使えない(他のプロセスが使用中 等)."""


class _TcpServer:
    """1接続だけ受ける小さなTCPサーバ(localhost).

    ポートの扱いに Windows 固有の注意がある:

      SO_REUSEADDR は Unix と Windows で**意味が違う**。Windows では
      「他のプロセスが現に待ち受けているポートにも重ねて bind できる」
      という挙動になり、bind は成功するのに接続はそちらに届かない
      (gst 側は『接続が拒否されました』になる) という分かりにくい
      故障を起こす。そのため Windows では SO_EXCLUSIVEADDRUSE を使い、
      ぶつかったら**はっきり失敗させて**別のポートに移る。
    """

    def __init__(self, port: int, handler, label: str = ""):
        self._handler = handler
        self.label = label
        self._srv = None
        self.port = self._bind(port)
        self._selftest()                 # 本当に接続できるか確かめてから使う
        self._srv.settimeout(0.5)
        self._stop = False
        self._th = threading.Thread(target=self._run, daemon=True)
        self._th.start()

    # ---- bind: 希望ポート → だめなら空きポート ----
    def _bind(self, want: int) -> int:
        errs = []
        for p in (want, 0):              # 0 = OSに空きを選ばせる
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if os.name == "nt":
                # Windows: 重ね bind を禁止し、競合をここで検出する
                try:
                    srv.setsockopt(socket.SOL_SOCKET,
                                   getattr(socket, "SO_EXCLUSIVEADDRUSE", -5), 1)
                except OSError:
                    pass
            else:
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                srv.bind(("127.0.0.1", p))
                srv.listen(4)
            except OSError as e:
                errs.append(f"port {p or 'auto'}: {e}")
                srv.close()
                continue
            self._srv = srv
            return srv.getsockname()[1]
        raise PortError(f"{self.label}: localhost のポートを確保できません "
                        + " / ".join(errs))

    def _selftest(self) -> None:
        """自分で自分に繋いでみて、loopback が本当に通るか確かめる.

        ファイアウォール/セキュリティ製品が loopback を遮っている場合も
        ここで分かる(gst を起動してから謎のエラーになるのを防ぐ)。
        """
        self._srv.settimeout(3.0)
        try:
            probe = socket.create_connection(("127.0.0.1", self.port), timeout=3.0)
        except OSError as e:
            self._srv.close()
            raise PortError(
                f"{self.label}: 127.0.0.1:{self.port} に接続できません ({e})。"
                "ファイアウォール/セキュリティ製品が localhost の通信を"
                "遮っていないか確認してください") from e
        try:
            conn, _ = self._srv.accept()
            conn.close()
        except OSError as e:
            self._srv.close()
            raise PortError(f"{self.label}: loopback の自己接続に失敗 ({e})") from e
        finally:
            probe.close()

    def _run(self):
        while not self._stop:
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            try:
                self._handler(conn, lambda: self._stop)
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def close(self):
        self._stop = True
        try:
            self._srv.close()
        except OSError:
            pass


# バーンイン時の「時間の余裕」: (合成の待ち時間[ms], 出力の処理期限[ms])
#
#   auto   既定。calibrate_burnin.bat で **このPCで測って決めた値**
#          (burnin_margin.json)を使う。まだ測っていなければ high。
#   low    従来どおり(GStreamer の既定)。遅延は最小だが、PC が少しでも
#          忙しいと間に合わないフレームが出てカクつく。
#   normal low より約 53ms 多く待つ。
#   high   low より約 107ms 多く待つ。測っていないときの既定。
#   "合成,出力"  ミリ秒で直接指定(例 "40,30")。calibrate の結果と同じ形。
#
# 遅延は映像と音声に同じだけ掛かるので、リップシンクは変わらない。
BURNIN_MARGINS = {
    "low": (0, 20),
    "normal": (33, 40),
    "high": (67, 60),
}
MARGIN_FILE = "burnin_margin.json"
# 計測(calibrate)のときだけ有効にする GStreamer のログ。
#   aggregator:5       合成が入力を待った時間(フレームごと)
#   videoaggregator:5  間に合わなかった入力フレームを捨てた記録
#   basesink:5         出力に届いたときの余裕(フレームごと)
#   decklinkvideosink:5 / decklinkvideosrc:4  DeckLink の遅れ・取りこぼし
CALIBRATION_DEBUG = ("aggregator:5,videoaggregator:5,basesink:5,"
                     "decklinkvideosink:5,decklinkvideosrc:4")
MARGIN_UNCALIBRATED = "high"


# 出力の「位相」[ms]: 各フレームの表示予定時刻が、DeckLink の出力フレームの
# 区切りから何ms後ろに来るか。GStreamer 1.26 以降の decklinkvideosink は
#   (1) 表示予定時刻の 30ms 前に目を覚まし
#   (2) 表示予定時刻をフレームの区切りに **切り捨てて** DeckLink に予約する。
# 位相が 30ms 近く(29.97fps の1フレームは 33.4ms)あると、切り捨てた先の区切りが
# 目を覚ました時点ですでに過ぎていて、**全フレームが「遅れ」になる**
# (実機のログで確認: 位相 33.2ms で毎フレーム Late Frame)。
# 位相が 26ms 前後だと、目覚めの揺らぎで遅れたり間に合ったりしてカクつく。
# 位相は「パイプライン全体の遅延 mod 1フレーム」だけで決まるので、遅延の値を
# 選んで位相を小さく(4ms)そろえる。表示はフレーム単位なので、これで遅延が
# 増えることはない(切り捨てで同じ区切りに出る)。1.24 以前は切り捨てないので無害。
OUTPUT_PHASE_MS = 4.0


def frame_ns(framerate: str = "30000/1001") -> int:
    """DeckLink が使う1フレームの長さ[ns](decklinkvideosink と同じ切り捨て計算)."""
    num, den = (int(x) for x in str(framerate).split("/"))
    return 1_000_000_000 * den // num


def aligned_deadline_ns(comp_ms: float, deadline_ms: float,
                        framerate: str = "30000/1001",
                        phase_ms: float = OUTPUT_PHASE_MS) -> int:
    """出力の処理期限を、位相が phase_ms になる最小の値(≧指定値)に切り上げる[ns].

    パイプラインの遅延 = 入力1フレーム + 合成の待ち時間 + 出力の処理期限
    (入力の分はちょうど1フレームなので位相に影響しない)。
    """
    fd = frame_ns(framerate)
    c = int(round(comp_ms * 1e6))
    d = int(round(deadline_ms * 1e6))
    add = (int(round(phase_ms * 1e6)) - (c + d)) % fd
    return d + add


def _app_dir() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_calibrated_margin(path: str | None = None):
    """calibrate_burnin で保存した値 (合成ms, 出力ms, 内容) を返す。無ければ None."""
    import json
    path = path or os.path.join(_app_dir(), MARGIN_FILE)
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        comp, dl = int(d["comp_ms"]), int(d["deadline_ms"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not (0 <= comp <= 1000 and 0 <= dl <= 1000):
        return None
    return comp, dl, d


def resolve_margin(spec: str, path: str | None = None) -> tuple[int, int, str]:
    """余裕の指定 → (合成の待ち時間ms, 出力の処理期限ms, 説明)。だめなら ValueError."""
    spec = str(spec).strip().lower()
    if spec in BURNIN_MARGINS:
        c, d = BURNIN_MARGINS[spec]
        return c, d, spec
    if spec == "auto":
        got = load_calibrated_margin(path)
        if got is not None:
            c, d, info = got
            when = info.get("measured_at", "")
            return c, d, f"auto(このPCの実測値 {when})".replace(" )", ")")
        c, d = BURNIN_MARGINS[MARGIN_UNCALIBRATED]
        return c, d, (f"auto(未測定のため {MARGIN_UNCALIBRATED}。"
                      "calibrate_burnin.bat で測ると遅延を詰められます)")
    m = re.fullmatch(r"(\d{1,4})\s*[,/]\s*(\d{1,4})", spec)
    if m:
        c, d = int(m.group(1)), int(m.group(2))
        if c <= 1000 and d <= 1000:
            return c, d, f"{c},{d}"
    raise ValueError("余裕(margin)は auto / low / normal / high / \"合成ms,出力ms\" "
                     f"のいずれかで指定してください: {spec!r}")


def _round_up_4(n: int) -> int:
    return (n + 3) & ~3


def a422_frame_size(width: int, height: int) -> int:
    """GStreamer の A422(Y,U,V,A の4プレーン)1フレームのバイト数."""
    ys = _round_up_4(width)
    cs = _round_up_4((width + 1) // 2)
    return (ys * 2 + cs * 2) * height


def rgba_to_a422(rgba, out: "np.ndarray | None" = None) -> bytes:
    """RGBA(H,W,4) のテロップを A422(BT.709・限定レンジ・アルファ付き)にする.

    --comp-format A422 を指定したとき用(既定の合成形式は AYUV)。

    テロップを BGRA のまま送ると、gst 側で **毎フレーム** 1920x1080 の
    RGB→YUV 変換が走る(中身は1秒に1回しか変わらないのに毎秒30回)。
    そこで Python 側で **絵が変わったときだけ** 合成用の形式に変換して送る。
    さらに、テロップは画面のごく一部にしか絵が無いので、アルファが 0 で
    ない範囲だけを計算する(全面透明なら計算ゼロ)。

    並びは GStreamer の GST_VIDEO_FORMAT_A422 と同じ:
        Y(W×H) → U(W/2×H) → V(W/2×H) → A(W×H)   ※各行は4バイト境界
    色差は水平方向に「偶数画素の位置」で間引く(chroma-site=mpeg2 と同じ
    位置。videoconvert の既定と同じ [1,2,1]/4 のフィルタ)。
    アルファはストレート(乗算済みでない)のまま。compositor の前提と同じ。
    """
    h, w = rgba.shape[:2]
    ys = _round_up_4(w)
    cw = (w + 1) // 2
    cs = _round_up_4(cw)
    size = (ys * 2 + cs * 2) * h
    if out is None or out.size != size:
        out = np.empty(size, dtype=np.uint8)
    y_pl = out[0:ys * h].reshape(h, ys)
    u_pl = out[ys * h:ys * h + cs * h].reshape(h, cs)
    v_pl = out[ys * h + cs * h:ys * h + 2 * cs * h].reshape(h, cs)
    a_pl = out[ys * h + 2 * cs * h:].reshape(h, ys)
    # 透明な黒で初期化(Y=16, U=V=128, A=0)
    y_pl[:] = 16
    u_pl[:] = 128
    v_pl[:] = 128
    a_pl[:] = 0

    for r0, r1, c0, c1 in _alpha_boxes(rgba[:, :, 3], pad=2):
        _a422_box(rgba, r0, r1, c0, c1, y_pl, u_pl, v_pl, a_pl)
    return out.tobytes()


def _alpha_boxes(alpha, pad: int = 0):
    """アルファが 0 でない範囲を、行のかたまりごとの矩形 (r0, r1, c0, c1) で返す.

    テロップは画面のごく一部にしか絵が無い(例: 右上の小さな表示と下の
    住所帯)。かたまりごとに必要な列だけ計算すれば、間の何も無い行を
    飛ばせる。pad は左右に広げる画素数(色差フィルタ用)、c0 は偶数に揃える。
    """
    h, w = alpha.shape
    rows = np.flatnonzero(alpha.any(axis=1))
    if rows.size == 0:
        return []
    breaks = np.flatnonzero(np.diff(rows) > 8)
    starts = np.concatenate([rows[:1], rows[breaks + 1]])
    ends = np.concatenate([rows[breaks], rows[-1:]]) + 1
    boxes = []
    for r0, r1 in zip(starts.tolist(), ends.tolist()):
        cols = np.flatnonzero(alpha[r0:r1].any(axis=0))
        if cols.size:
            c0 = max(0, (int(cols[0]) - pad) & ~1)
            c1 = min(w, (int(cols[-1]) + 2 + pad) & ~1)
            boxes.append((r0, r1, c0, max(c1, c0 + 1)))
    return boxes


def _yuv709(box):
    """RGBA(int32) → BT.709 限定レンジの Y, Cb, Cr(Cb/Cr は 2^8 倍・128 を足す前)."""
    r, g, b = box[:, :, 0], box[:, :, 1], box[:, :, 2]
    # 係数は 2^16 倍の固定小数点。
    yy = (16 * 65536 + 32768 + 11966 * r + 40254 * g + 4064 * b) >> 16
    cb = (-6596 * r - 22189 * g + 28784 * b) >> 8
    cr = (28784 * r - 26145 * g - 2639 * b) >> 8
    return yy, cb, cr


def rgba_to_ayuv(rgba, out: "np.ndarray | None" = None) -> bytes:
    """RGBA(H,W,4) のテロップを AYUV(1画素 = A,Y,U,V の4バイト)にする.

    BT.709・限定レンジ・ストレートアルファ。色差は間引かない(4:4:4)。
    rgba_to_a422 と同じく、絵のある範囲だけを計算する。
    """
    h, w = rgba.shape[:2]
    if out is None or out.shape != (h, w, 4):
        out = np.empty((h, w, 4), dtype=np.uint8)
    out[:, :, 0] = 0                               # 透明な黒で初期化
    out[:, :, 1] = 16
    out[:, :, 2:] = 128
    for r0, r1, c0, c1 in _alpha_boxes(rgba[:, :, 3]):
        box = rgba[r0:r1, c0:c1].astype(np.int32)
        yy, cb, cr = _yuv709(box)
        dst = out[r0:r1, c0:c1]
        dst[:, :, 0] = box[:, :, 3]
        dst[:, :, 1] = yy
        dst[:, :, 2] = np.clip(((cb + 128) >> 8) + 128, 16, 240)
        dst[:, :, 3] = np.clip(((cr + 128) >> 8) + 128, 16, 240)
    return out.tobytes()


def _a422_box(rgba, r0, r1, c0, c1, y_pl, u_pl, v_pl, a_pl):
    """rgba[r0:r1, c0:c1] を A422 の各プレーンへ書き込む(c0 は偶数)."""
    box = rgba[r0:r1, c0:c1].astype(np.int32)
    yy, cb, cr = _yuv709(box)
    y_pl[r0:r1, c0:c1] = yy
    a_pl[r0:r1, c0:c1] = box[:, :, 3]

    def subsample(c):
        # 偶数画素位置で [1,2,1]/4。端は自分自身を繰り返す。
        if c.shape[1] & 1:                           # 幅が奇数(右端)なら1列足す
            c = np.concatenate([c, c[:, -1:]], axis=1)
        mid = c[:, 0::2]
        right = c[:, 1::2]
        left = np.concatenate([mid[:, :1], right[:, :-1]], axis=1)
        return ((left + 2 * mid + right + 512) >> 10) + 128

    n = (c1 - c0 + 1) // 2
    u_pl[r0:r1, c0 // 2:c0 // 2 + n] = np.clip(subsample(cb), 16, 240)
    v_pl[r0:r1, c0 // 2:c0 // 2 + n] = np.clip(subsample(cr), 16, 240)


class GstSubprocessBridge:
    def __init__(self, frame_provider, on_audio, *,
                 in_device=0, out_device=0, channels=8, rate=48000,
                 width=1920, height=1080, mode="1080i5994",
                 framerate="30000/1001", keyer="external",
                 vconnection="sdi", vmode="auto",
                 audio_port=5001, video_port=5002, gst_bin=None,
                 interlace=True, on_log=None,
                 preview=False, preview_width=960, preview_height=540,
                 # 既定は「画に手を加えない」。デインターレースしたい呼び出し側
                 # (プレビュー)が明示的に True を渡すこと。既定に頼って両者が
                 # 食い違うと compositor の交渉が失敗する(not-negotiated)。
                 deinterlace=False, audio_debug=True, audio_timestamp=True,
                 out_mode="fillkey", av_offset_ms=0, audio_only=False,
                 comp_format="auto", margin="auto", drop_monitor=True,
                 telop_fps=10, debug_file=None, margin_file=None, align_phase=True):
        # バーンイン合成時の中間フォーマット(色の通り道)。詳細は
        # _build_cmd_burnin / _resolve_comp_format を参照。
        #   "auto" = AYUV(入力の色を完全に保ち、かつ最も軽い)
        self.comp_format = comp_format
        # バーンイン時の「時間の余裕」。詳細は BURNIN_MARGINS を参照。
        self.margin = margin
        self.comp_lat_ms, self.deadline_ms, self.margin_label = resolve_margin(
            margin, margin_file)
        # 出力の位相をそろえた処理期限[ns](上の OUTPUT_PHASE_MS を参照)
        self.align_phase = align_phase
        self.deadline_ns = (aligned_deadline_ns(self.comp_lat_ms, self.deadline_ms, framerate)
                            if align_phase else int(self.deadline_ms * 1_000_000))
        # バーンインでテロップを送る頻度[枚/秒]。下記 _build_cmd_burnin 参照。
        self.telop_fps = max(1, min(30, int(telop_fps)))
        # 計測用(calibrate): GStreamer の詳しいログをこのファイルに書かせる
        self.debug_file = debug_file
        self._qos: dict[str, int] = {}
        self._qos_total: dict[str, int] = {}
        self._t_start = time.monotonic()
        self._event_times: list[float] = []   # 乱れを検知した時刻(calibrate 用)
        # 出力が期限に間に合わなかったフレームを数えてログに出す(下記 _log_loop)
        self.drop_monitor = drop_monitor
        self._late = self._dropped = 0
        self._late_total = self._dropped_total = 0
        self._drop_report_at = 0.0
        # Python→gst に送るテロップの画素形式。start() で決める。
        self._wire = "bgra"
        self._yuv_buf = None
        self._last_yuv_src = None
        self._last_yuv = None
        # 切り分け用: 映像出力を一切つながず、GPS音声の取り込みだけを行う。
        # これで「入力が悪いのか、出力が悪いのか」をはっきりさせられる。
        self.audio_only = audio_only
        self.out_mode = out_mode          # "fillkey"=Fill&Key / "burnin"=焼き込み
        self.av_offset_ms = av_offset_ms  # バーンイン時の音声A/V補正(+で音声を遅らせる)
        self.preview = preview
        self.preview_width, self.preview_height = preview_width, preview_height
        self.deinterlace = deinterlace
        self.audio_debug = audio_debug
        self.audio_timestamp = audio_timestamp
        self.frame_provider = frame_provider
        self.on_audio = on_audio
        self.channels = channels
        self.rate = rate
        self.width, self.height = width, height
        self.mode = mode
        self.framerate = framerate
        self.keyer = keyer
        self.in_device, self.out_device = in_device, out_device
        self.vconnection, self.vmode = vconnection, vmode
        self.audio_port, self.video_port = audio_port, video_port
        self.gst = find_gst_launch(gst_bin)
        self.interlace = interlace
        self.on_log = on_log or (lambda s: print(s, flush=True))
        self._proc = None
        self._errors: list[str] = []
        self._audio_srv = None
        self._video_srv = None
        self._frame_bytes = width * height * 4
        # BGRA変換の作業用。毎フレームの確保と再変換を避けるため(下記 _to_bgra)
        self._bgra_buf = None
        self._last_src = None
        self._last_bgra = None

    # ---- 音声受信: S16LE Nch を numpy で on_audio へ ----
    def _audio_handler(self, conn, stopped):
        bytes_per_set = self.channels * 2          # 1サンプル×全ch
        chunk_sets = self.rate // 10               # 100ms
        want = bytes_per_set * chunk_sets
        buf = b""
        blk = 0
        self.on_log(f"[audio] TCP接続(port {self.audio_port})。音声受信を開始")
        while not stopped():
            try:
                data = conn.recv(65536)
            except OSError:
                break
            if not data:
                break
            buf += data
            while len(buf) >= want:
                block, buf = buf[:want], buf[want:]
                arr = np.frombuffer(block, dtype="<i2").astype(np.float64) / 32768.0
                self.on_audio(arr, self.channels)
                # 診断: 2秒ごとに各chの最大レベルを表示(どのchにGPSがあるか/届いているか)
                blk += 1
                if self.audio_debug and blk % 10 == 0:   # 約1秒ごと
                    m = arr.reshape(-1, self.channels)
                    lv = np.abs(m).max(axis=0)
                    self.on_log("[audio] ch levels(CH1..): "
                                + " ".join(f"{x:.3f}" for x in lv))

    # ---- 映像送信: frame_provider()のBGRAを送り続ける(TCP背圧でペース調整) ----
    def _to_bgra(self, rgba) -> bytes:
        """RGBA(H,W,4) → BGRA の bytes。**同じフレームなら前回の結果を使い回す**.

        ここは1秒に約30回まわる。素直に書くと

            np.ascontiguousarray(rgba[:, :, [2, 1, 0, 3]]).tobytes()

        となるが、1920x1080 でこれが **約17ms**。29.97fps の猶予 33.4ms の
        半分を1フレームの色順入れ替えだけで使ってしまい、しかも毎秒 500MB 近い
        確保を繰り返す。制御UIなど他のプロセスがCPUを使うと送出が間に合わず、
        映像がカクつく原因になっていた。

        対策は2つ:

        1. **再変換しない** — current_frame() は中身が変わらない限り同じ
           ndarray を返す(renderer.render_layers は描き直したときだけ
           新しい配列を作る)ので、オブジェクトが同一かどうかだけ見れば
           再変換の要否が分かる。元フレームの参照を持ち続けるので、
           解放済みオブジェクトに id が再利用される心配もない。
           実際に文字が変わるのは時刻の更新などで毎秒1回程度。

        2. **確保し直さない** — 変換が要るときもチャンネルごとの代入で
           事前確保したバッファに書く(fancy index より約4倍速い)。
        """
        if rgba is self._last_src and self._last_bgra is not None:
            return self._last_bgra
        buf = self._bgra_buf
        if buf is None or buf.shape != rgba.shape:
            buf = self._bgra_buf = np.empty(rgba.shape, dtype=np.uint8)
        buf[:, :, 0] = rgba[:, :, 2]
        buf[:, :, 1] = rgba[:, :, 1]
        buf[:, :, 2] = rgba[:, :, 0]
        buf[:, :, 3] = rgba[:, :, 3]
        out = buf.tobytes()
        self._last_src, self._last_bgra = rgba, out
        return out

    def _video_handler(self, conn, stopped):
        while not stopped():
            rgba = self.frame_provider()
            if rgba is None:
                time.sleep(0.01)
                continue
            data = self._to_bgra(rgba) if self._wire == "bgra" else self._to_yuv(rgba)
            if len(data) != self._frame_bytes:
                continue
            try:
                conn.sendall(data)
            except OSError:
                break

    def _to_yuv(self, rgba) -> bytes:
        """RGBA → 合成用の形式(AYUV / A422)の bytes。同じフレームなら使い回す.

        考え方は _to_bgra と同じ(絵が変わったときだけ変換する)。
        変換そのものは rgba_to_ayuv / rgba_to_a422 を参照。
        """
        if rgba is self._last_yuv_src and self._last_yuv is not None:
            return self._last_yuv
        if self._wire == "a422":
            size = a422_frame_size(rgba.shape[1], rgba.shape[0])
            if self._yuv_buf is None or self._yuv_buf.size != size:
                self._yuv_buf = np.empty(size, dtype=np.uint8)
            out = rgba_to_a422(rgba, self._yuv_buf)
        else:
            if self._yuv_buf is None or self._yuv_buf.shape != rgba.shape:
                self._yuv_buf = np.empty(rgba.shape, dtype=np.uint8)
            out = rgba_to_ayuv(rgba, self._yuv_buf)
        self._last_yuv_src, self._last_yuv = rgba, out
        return out

    def _telop_wire_format(self) -> str:
        """Python から gst へ送るテロップの画素形式を決める.

        バーンインでは、合成に使う形式(AYUV / A422)に Python 側で変換して送る
        (gst 側の毎フレームの色変換が不要になる)。それ以外は従来どおり BGRA。
        Fill&Key は DeckLink が BGRA(アルファ=Key)を要求するので必ず BGRA。
        """
        if self.audio_only or self.preview or self.out_mode != "burnin":
            return "bgra"
        return {"AYUV": "ayuv", "A422": "a422"}.get(self._resolve_comp_format(), "bgra")

    def _build_cmd(self):
        if self.audio_only:
            return self._build_cmd_audio_only()
        if self.preview:
            return self._build_cmd_preview()
        if self.out_mode == "burnin":
            return self._build_cmd_burnin()
        return self._build_cmd_output()

    def _build_cmd_audio_only(self):
        """切り分け用: 映像入力(音声取得に必須)＋GPS音声だけ。SDI出力なし.

        本番と同じ device-number / connection / mode / channels を使うので、
        これで GPS が受かれば**入力側は正常**＝原因は出力側にある、と分かる。
        """
        vin = self._video_in(["fakesink", "sync=false"])
        return [self.gst, "-e"] + vin + self._audio_sink_branch()

    # 音声取得のブランチ(音声には映像入力が必須なので decklinkvideosrc も動かす)
    def _audio_sink_branch(self):
        dts = "true" if self.audio_timestamp else "false"
        # 復調にはサンプルの連続性が命(欠けると MSK が壊れる)。
        #  - queue はサイズ無制限(実質ドロップ無し)で瞬間的な詰まりを吸収。
        #  - tcpclientsink sync=false: パイプラインのクロックに同期させず、
        #    届いた音声をそのまま即転送する。ペースは TCP の背圧で Python 側が
        #    決める。sync=true(既定)だとクロック競合時に音声が間引かれ、
        #    復調が断続的になる原因になる。
        return ["decklinkaudiosrc", f"device-number={self.in_device}",
                "connection=embedded", f"channels={self.channels}", f"do-timestamp={dts}", "!",
                "audioconvert", "!",
                f"audio/x-raw,format=S16LE,channels={self.channels},rate={self.rate}", "!",
                "queue", "leaky=no", "max-size-buffers=0", "max-size-bytes=0",
                "max-size-time=0", "!",
                "tcpclientsink", "host=127.0.0.1", f"port={self.audio_port}",
                "sync=false"]

    def _video_in(self, sink):
        # 映像入力。sink に接続文字列(fakesink 等 / comp.sink_0)を渡す
        return ["decklinkvideosrc", f"device-number={self.in_device}",
                f"connection={self.vconnection}", f"mode={self.vmode}", "!"] + sink

    def _telop_src(self, interlaced: bool = False, fmt: str = "bgra",
                   framerate: str | None = None):
        """Pythonから来る BGRA テロップ(TCP) をフレームに切り出す.

        interlaced=True のとき interleaved と名乗らせる。compositor は
        2入力のインターレース指定が揃っていないと交渉に失敗するため、
        1080i をそのまま合成する場合はこちらを使う。
        """
        return ["tcpclientsrc", "host=127.0.0.1", f"port={self.video_port}", "!",
                "rawvideoparse", "use-sink-caps=false", f"format={fmt}",
                f"width={self.width}", f"height={self.height}",
                f"framerate={framerate or self.framerate}"]  \
            + (["interlaced=true"] if interlaced else []) + ["!"]

    def _build_cmd_preview(self):
        pw, ph = self.preview_width, self.preview_height
        scale_caps = f"video/x-raw,format=BGRA,width={pw},height={ph}"
        # 入力映像: deinterlace → 窓サイズにスケール → compositor sink_0
        vin = self._video_in(self._compositor_in()
                             + ["videoscale", "!", scale_caps, "!", "comp.sink_0"])
        # テロップ: 窓サイズにスケール → compositor sink_1(アルファ合成で上に乗る)
        telop = (self._telop_src()
                 + ["videoscale", "!", "videoconvert", "!", scale_caps, "!", "comp.sink_1"])
        # compositor の出力サイズを明示(pw×ph)。これで sink のウィンドウが
        # 最初のフレームから所望サイズで作られる(小窓化・タイトルバーのみ回避)。
        out_caps = f"video/x-raw,width={pw},height={ph}"
        comp = ["compositor", "name=comp", "background=black", "!",
                out_caps, "!", "videoconvert", "!", "autovideosink", "sync=false"]
        return [self.gst, "-e"] + vin + telop + comp + self._audio_sink_branch()

    def _build_cmd_output(self):
        # 映像(Pythonから) → Fill&Key出力 のブランチ
        video_out = list(self._telop_src())
        if self.interlace:
            # rawvideoparse はプログレッシブしか出さないため、1080i の sink 向けに
            # capssetter(join=false=完全置換)で interlace-mode を interleaved に
            # ラベル差し替え。BGRA(アルファ=Key)を保持したまま1080i化できる。
            full = (f"video/x-raw,format=BGRA,width={self.width},height={self.height},"
                    f"framerate={self.framerate},interlace-mode=interleaved")
            video_out += ["capssetter", "join=false", f"caps={full}", "!"]
        # sync=false を付けると decklink 出力スケジューラが破綻して
        # "Failed to schedule frame" になる。既定(sync=true)で出力クロックに乗せる。
        # フレーム供給は sink のクロックが TCP 背圧経由で Python をペーシングする。
        video_out += ["videoconvert", "!",
                      "decklinkvideosink", f"device-number={self.out_device}",
                      f"mode={self.mode}", "video-format=8bit-bgra",
                      f"keyer-mode={self.keyer}"]
        vin = self._video_in(["fakesink", "sync=false"])
        return [self.gst, "-e", "-m"] + vin + self._audio_sink_branch() + video_out

    # ---- バーンイン: 入力映像+音声にテロップを焼き込んで1本で出力 ----
    def _audio_branch_burnin(self):
        """入力音声を tee で分岐: (1)Pythonへ復調用 (2)出力へパススルー."""
        dts = "true" if self.audio_timestamp else "false"
        off_ns = int(self.av_offset_ms) * 1_000_000   # +で音声を遅らせA/V合わせ
        return ["decklinkaudiosrc", f"device-number={self.in_device}",
                "connection=embedded", f"channels={self.channels}",
                f"do-timestamp={dts}", "!",
                "audioconvert", "!",
                f"audio/x-raw,format=S16LE,channels={self.channels},rate={self.rate}", "!",
                "tee", "name=at",
                # (1) 復調用(Python)。連続性優先で sync=false・非リーク無制限キュー
                "at.", "!", "queue", "leaky=no", "max-size-buffers=0",
                "max-size-bytes=0", "max-size-time=0", "!",
                "tcpclientsink", "host=127.0.0.1", f"port={self.audio_port}", "sync=false",
                # (2) 出力パススルー(埋め込み音声として送出)
                "at.", "!", "queue", "!", "audioconvert", "!",
                "decklinkaudiosink", f"device-number={self.out_device}",
                f"ts-offset={off_ns}"]

    def _compositor_in(self):
        """入力映像を compositor に入れる要素列.

        compositor 自体はインターレース映像を扱える。ただし
        **2つの入力でインターレースの有無が食い違うと交渉に失敗する**
        (`not-negotiated` でソースが止まる)。入力が 1080i、テロップが
        progressive のままだとこれに当たる。そこで

          deinterlace=False (既定)
              入力は 1080i のまま。テロップ側を interleaved と名乗らせて
              揃える(_telop_src(interlaced=True))。**画に一切手を加えない**。
              テロップは静止しているので両フィールドに同じ文字が乗り、
              結果は正しい。

          deinterlace=True (--deinterlace)
              入力をプログレッシブに変換して合成する。テロップ側も
              progressive のままなので揃う。1080i の解像感は落ちるため、
              既定では使わない(プレビュー表示など用)。
        """
        if self.deinterlace:
            return ["deinterlace", "!", "videoconvert", "!"]
        return ["videoconvert", "!"]

    # 要素の間に挟む待ち行列。挟んだ前後は **別スレッド** で動く。
    # 3フレームぶんだけ持つ(溜め込んで遅延を増やさない)。捨てない(leaky=no)。
    _VQ = ["queue", "max-size-buffers=3", "max-size-bytes=0", "max-size-time=0", "!"]

    def _telop_interlaced(self) -> bool:
        """テロップを interleaved と名乗らせるか(入力と揃えるため)."""
        return bool(self.interlace and not self.deinterlace)

    def _resolve_comp_format(self) -> str:
        """合成に使う中間フォーマットを決める(auto = AYUV).

        AYUV(4:4:4+α) を既定にしている理由(いずれも実測):

        * **色が完全に保たれる** — 入出力の変換を chroma-mode=none
          (並べ替えのみ)にすると、テロップの無い部分は入力と 100% 一致する。
          1画素単位の色ノイズのような意地悪な絵でも一致する。
        * **軽い** — compositor が昔から直接合成できる形式で、変換が入らない。
          A422 だと compositor 内部で色差の作り直しが入り、CPU 時間が約4割多く、
          細かい色差模様もなまる(滑らかな絵は一致するが、色ノイズは一致しない)。
        * 古い GStreamer でも使える(起動時の判定が不要)。

        A422 は --comp-format A422 と明示すれば使える(比較・切り分け用)。
        """
        if self.comp_format != "auto":
            return self.comp_format
        return "AYUV"

    def _build_cmd_burnin(self):
        """バーンイン(入力映像にテロップを焼き込んで出す)のパイプライン.

        カクつき対策として次の3つを入れている(いずれも実測に基づく):

        1. **スレッドを分ける(queue)**
           queue が無いと「入力の色変換」が取り込みスレッドで、
           「合成＋出力の色変換」が1本のスレッドで直列に動く。
           1フレームの持ち時間 33ms のうち、後者だけで 20ms 以上を使い、
           PC が少し忙しいだけで間に合わなくなる。

        2. **時間の余裕を持たせる(compositor latency / processing-deadline)**
           GStreamer の既定は「処理は 20ms で終わるはず」という前提。
           DeckLink の出力は「このフレームはこの時刻に出す」と予約する方式で、
           予約時刻を過ぎて届いたフレームは捨てられ、直前の絵が繰り返される
           (=カクつき)。余裕を足すと、そのぶん出力が遅れる代わりに
           間に合わないフレームが無くなる。音声も同じだけ遅れるので
           リップシンクはずれない。

        3. **テロップを合成用の形式(AYUV)で受け取る**
           BGRA で受けると毎フレーム 1920x1080 の RGB→YUV 変換が走る。
           Python 側で「絵が変わったときだけ」変換して送る。
        """
        Q = self._VQ
        comp_lat_ms, deadline_ms = self.comp_lat_ms, self.deadline_ms
        cf = self._resolve_comp_format()
        cf_caps = [f"video/x-raw,format={cf}", "!"] if cf else []
        # 入出力の色変換(UYVY⇔合成用の形式)は「並べ替えるだけ」にする。
        # 既定の videoconvert は一度 4:4:4 に引き伸ばしてから 4:2:2 に
        # 戻すため、色差の細かい模様(1画素単位のノイズ等)がなまる。
        # chroma-mode=none ならその往復をしないので、どんな絵でも
        # 入力と完全に一致する(実測 100%)。処理も軽い。
        conv = ["videoconvert"] + (["chroma-mode=none"] if cf in ("AYUV", "A422") else []) + ["!"]
        # 入力映像 → (そのまま1080i / 任意でdeinterlace) → 合成用の形式 → compositor.sink_0
        #
        # 合成用の形式(cf)を **ここで** 指定するのが要点。指定しないと
        # videoconvert は何もせず素通しし、変換は compositor の内部
        # (=合成と同じスレッド)で行われてしまう。
        vin_conv = (["deinterlace", "!"] if self.deinterlace else []) + conv + cf_caps
        vin = self._video_in(Q + vin_conv + Q + ["comp.sink_0"])
        # テロップ(α付き) → compositor.sink_1(アルファ合成で上に乗る)
        # 入力映像とインターレース指定を揃える(揃っていないと not-negotiated)
        #
        # テロップは **毎秒 telop_fps 枚(既定10)** だけ送る。中身が変わるのは
        # 1秒に1回程度なのに 29.97 枚送ると、1920x1080 で毎秒 250MB を
        # Python→gst に流すことになり、CPU とメモリ帯域を食う(実測で gst の
        # スレッドの中で最も重かった)。compositor は次の1枚が来るまで直前の
        # テロップを使い続けるので、見た目は変わらない。文字が変わってから
        # 画に出るまでの遅れは最大でおよそ 0.4 秒。
        #
        # 先読みの queue(4枚=0.4秒ぶん)は、Python 側が一瞬止まっても
        # (画面描画・GC 等)テロップが途切れず、compositor が待たされない
        # ようにするため。
        wire = self._telop_wire_format()
        telop = self._telop_src(self._telop_interlaced(), wire,
                                framerate=f"{self.telop_fps}/1")
        if wire == "bgra":
            telop += ["videoconvert", "!"] + cf_caps
        telop += ["queue", "max-size-buffers=4", "max-size-bytes=0",
                  "max-size-time=0", "!", "comp.sink_1"]
        # 合成 → 番組映像として焼き込み出力(keyer=off)
        #
        # ここで **compositor の出力フォーマットを明示する** のが重要。
        # 指定しないと compositor は BGRA / colorimetry=0:1:0:0(不明)で
        # 交渉してしまう。すると
        #
        #     入力 UYVY/bt709(限定レンジ 16-235)
        #       → フルレンジRGBへ展開 → 推測した行列・レンジで YUV へ戻す
        #
        # という往復が入り、テロップの無い素通し部分まで色が変わる。
        # 実測(入力=カラーバー等、テロップ完全透過で素通し)では
        #
        #     一致画素 6〜25%   白(輝度)が 253→235, 173→170 に切り詰め
        #
        # つまり「白のレベルを100%で切っている」という症状そのもの。
        #
        # 合成フォーマットを YUV+アルファに固定すると入力の色空間から
        # 出ないので、素通し部分は入力と一致する(スーパーホワイトも保持):
        #
        #     AYUV(4:4:4+α) 一致 100%(色ノイズを含むどんな絵でも) ← 既定(auto)
        #     A422(4:2:2+α) 輝度は一致。色差は滑らかな絵なら一致するが、
        #                   1画素単位の細かい模様はなまる
        #
        # アルファ合成が要るので UYVY や Y42B(アルファ無し)は使えない
        # (実測では真っ黒になる)。
        comp = ["compositor", "name=comp", "background=black"]
        if comp_lat_ms:
            comp += [f"latency={comp_lat_ms * 1_000_000}"]
        comp += ["!"]
        comp += cf_caps + Q + conv
        if self.interlace:
            full = (f"video/x-raw,width={self.width},height={self.height},"
                    f"framerate={self.framerate},interlace-mode=interleaved")
            comp += ["capssetter", "join=false", f"caps={full}", "!"] + conv
        comp += Q + ["decklinkvideosink", "name=vout", f"device-number={self.out_device}",
                     f"mode={self.mode}", "video-format=8bit-yuv", "keyer-mode=off",
                     f"processing-deadline={self.deadline_ns}"]
        return [self.gst, "-e", "-m"] + vin + telop + comp + self._audio_branch_burnin()

    def start(self):
        # サーバを先に立ててから gst を起動(接続先が居る状態にする)。
        # 希望ポートが他のプロセスに使われていたら空きポートへ自動で移る。
        # gst へは「実際に確保できたポート」を渡すので番号は何でもよい。
        self._audio_srv = _TcpServer(self.audio_port, self._audio_handler,
                                     label="音声(GPS)")
        if self._audio_srv.port != self.audio_port:
            self.on_log(f"[port] 音声ポート {self.audio_port} は使用中のため "
                        f"{self._audio_srv.port} を使います")
            self.audio_port = self._audio_srv.port
        if self.audio_only:
            self._video_srv = None       # 映像は出さないのでサーバ不要
        else:
            self._video_srv = _TcpServer(self.video_port, self._video_handler,
                                         label="映像(テロップ)")
            if self._video_srv.port != self.video_port:
                self.on_log(f"[port] 映像ポート {self.video_port} は使用中のため "
                            f"{self._video_srv.port} を使います")
                self.video_port = self._video_srv.port
        # テロップをどの画素形式で送るかを先に決める(パイプラインと揃える)
        self._wire = self._telop_wire_format()
        self._frame_bytes = (a422_frame_size(self.width, self.height)
                             if self._wire == "a422" else self.width * self.height * 4)
        cmd = self._build_cmd()
        self._t_start = time.monotonic()
        self.on_log("gst-launch 起動:\n  " + " ".join(cmd))
        if self.out_mode == "burnin" and not (self.preview or self.audio_only):
            eff = self.deadline_ns / 1e6
            adj = f"→位相合わせで {eff:.1f}ms" if abs(eff - self.deadline_ms) > 0.05 else ""
            self.on_log(f"[burnin] 余裕={self.margin_label}"
                        f"(合成 +{self.comp_lat_ms}ms / 出力 {self.deadline_ms}ms{adj})  "
                        f"テロップ={self._wire.upper()} {self.telop_fps}枚/秒")
        on_air = not (self.preview or self.audio_only)
        self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, bufsize=1,
                                      universal_newlines=True, env=self._gst_env(),
                                      **winperf.popen_kwargs(on_air))
        if on_air:
            for msg in winperf.boost_process(self._proc, high=True):
                self.on_log("[perf] " + msg)
            for msg in winperf.boost_self():
                self.on_log("[perf] " + msg)
        self._log_thread = threading.Thread(target=self._log_loop, daemon=True)
        self._log_thread.start()

    def _gst_env(self):
        """gst-launch に渡す環境変数.

        DeckLink の出力要素は「予約した時刻に出せなかったフレーム」を
        デバッグログにしか出さない("Late Frame" / "Dropped Frame")。
        これが見えないと、カクつきが **出力の時間切れ** なのか別の原因なのか
        判断できない。そこでこの要素のログだけを有効にして、_log_loop で
        件数を数える(1行ずつ画面には出さない)。
        利用者が自分で GST_DEBUG を設定している場合はそれを尊重する。
        """
        env = dict(os.environ)
        if self.debug_file:
            # 計測用(calibrate)。合成と出力の待ち時間を1フレームずつ記録する。
            # 量が多い(毎秒数百行)ので画面には出さず、ファイルに書かせる。
            env["GST_DEBUG"] = CALIBRATION_DEBUG
            env["GST_DEBUG_FILE"] = str(self.debug_file)
            env["GST_DEBUG_NO_COLOR"] = "1"
            return env
        watching = (self.drop_monitor and not self.audio_only and not self.preview)
        if watching and not env.get("GST_DEBUG"):
            # Late Frame / Dropped Frame はどの版でも INFO。DEBUG にすると毎フレーム
            # 3行ずつ出て無駄なので INFO(4)まで。
            env["GST_DEBUG"] = "decklinkvideosink:4"
            env["GST_DEBUG_NO_COLOR"] = "1"
        return env

    # GStreamer のデバッグログ行: "0:00:01.234567890  1234 0x... INFO  分類 ファイル:行:関数:<要素> 本文"
    _DEBUG_LINE = re.compile(r"^\d+:\d\d:\d\d\.\d{9}\s+\d+\s+\S+\s+[A-Z]+\s+(\S+)\s")

    def _count_debug_line(self, line: str) -> bool:
        """デバッグログ行なら件数だけ数えて True(=画面には出さない)."""
        m = self._DEBUG_LINE.match(line)
        if not m:
            return False
        if "Late Frame" in line:
            self._late += 1
            self._mark_event()
        elif "Dropped Frame" in line or "too late" in line:
            self._dropped += 1
            self._mark_event()
        elif " ERROR " in line or " WARN " in line:
            return False                      # 警告・エラーは従来どおり見せる
        return True

    # gst-launch -m が出すバスメッセージ: Got message #12 from element "vout" (qos): ...
    _BUS_LINE = re.compile(r'^Got message #\d+ from (?:element|pipeline|pad|bin|object) '
                           r'"([^"]*)" \(([\w-]+)\)')
    # 要素名 → 画面に出す呼び名
    _QOS_NAMES = (("vout", "出力で破棄"), ("decklinkvideosink", "出力で破棄"),
                  ("decklinkvideosrc", "入力の取りこぼし"), ("comp", "合成で破棄"))

    def _count_bus_line(self, line: str) -> bool:
        """-m のバスメッセージなら処理して True(=画面には出さない).

        qos は「フレームを捨てた」という知らせ。数えるだけにする。
        警告・エラーは gst-launch が別の行(WARNING:/ERROR:)でも出すので、
        こちらの重複は出さない。それ以外(状態遷移など)は出さない。
        """
        m = self._BUS_LINE.match(line)
        if not m:
            return False
        if m.group(2) == "qos":
            name = m.group(1)
            label = next((lab for key, lab in self._QOS_NAMES if name.startswith(key)),
                         f"{name}で破棄")
            self._qos[label] = self._qos.get(label, 0) + 1
            self._mark_event()
        return True

    def _mark_event(self) -> None:
        if len(self._event_times) < 100_000:
            self._event_times.append(time.monotonic())

    def _report_drops(self, now: float, force: bool = False) -> None:
        """フレームの遅れ・破棄を 10 秒ごとにまとめて知らせる(無ければ何も出さない)."""
        if not force and now - self._drop_report_at < 10.0:
            return
        self._drop_report_at = now
        if self._late or self._dropped or self._qos:
            self._late_total += self._late
            self._dropped_total += self._dropped
            for k, v in self._qos.items():
                self._qos_total[k] = self._qos_total.get(k, 0) + v
            parts = []
            if self._late or self._dropped:
                parts.append(f"出力の予約時刻に遅れ {self._late} / 欠落 {self._dropped}")
            parts += [f"{k} {v}" for k, v in self._qos.items()]
            total = [f"{k} {v}" for k, v in (("遅れ", self._late_total),
                                              ("欠落", self._dropped_total),
                                              *self._qos_total.items()) if v]
            self.on_log("[late] フレームが乱れました: " + " / ".join(parts)
                        + f"(累計 {' / '.join(total)})。"
                        "続く場合は calibrate_burnin.bat で余裕を測り直してください")
            self._late = self._dropped = 0
            self._qos = {}

    def drop_summary(self, skip_first_s: float = 5.0) -> dict:
        """これまでの遅れ・破棄の合計(calibrate 用).

        起動直後の数秒は数えない(立ち上がりの乱れで毎回「乱れあり」に
        ならないように。calibrate のログ集計と同じ扱い)。
        """
        self._report_drops(time.monotonic(), force=True)
        after = sum(1 for t in self._event_times if t - self._t_start >= skip_first_s)
        return {"events": after, "late": self._late_total,
                "dropped": self._dropped_total, **self._qos_total}

    def _log_loop(self):
        for line in self._proc.stdout:
            line = line.rstrip()
            if self._count_debug_line(line) or self._count_bus_line(line):
                self._report_drops(time.monotonic())
                continue
            self._report_drops(time.monotonic())
            self.on_log("[gst] " + line)
            low = line.lower()
            if "error" in low or "warning" in low or "failed" in low:
                self._errors.append(line)
                del self._errors[:-20]        # 直近20行だけ覚えておく

    # gst の失敗メッセージ → 日本語の原因・対処
    _HINTS = (
        ("failed to schedule", "出力が基準同期(REF/ゲンロック)に乗れていません。"
                               "REFケーブルと Desktop Video Setup の設定を確認してください"),
        ("in use", "DeckLink が他のアプリに使われています。Media Express / "
                   "プレビュー / もう一方の起動バッチを閉じてください"),
        ("not-negotiated", "映像のキャプス交渉に失敗しました。入力映像とテロップで"
                           "インターレースの指定が食い違っている可能性があります。"
                           "解消しない場合はバッチの EXTRA に --deinterlace を"
                           "指定してみてください"),
        ("internal data stream error", "上流の要素が停止しました。直前の "
                                       "not-negotiated / エラー行を確認してください"),
        ("failed to connect to host", "gst から本体(Python)への localhost 接続が"
                                      "できませんでした。ファイアウォール/セキュリティ製品が"
                                      "loopback を遮っていないか確認してください"),
        ("could not open resource", "gst から本体(Python)への localhost 接続が"
                                    "できませんでした(同上)"),
        ("no such element", "GStreamer が Complete で入っていません。"
                            "Runtime と Development を【Complete】で入れ直してください"),
        ("not configured to support", "そのデバイスでは入力と出力を同時に使えません。"
                                      "Desktop Video Setup で半二重/全二重(Duplex)の設定を"
                                      "見直すか、入出力を別デバイスに分けてください"),
        ("mode", "入力または出力のフォーマット指定が合っていない可能性があります"
                 "（VMODE / MODE を実際の信号に合わせてください）"),
    )

    def diagnose(self) -> str:
        """gst が落ちた理由の見立てを返す(見つからなければ空文字)."""
        if not self._errors:
            return ""
        out = ["", "=" * 60, "  gst-launch が停止しました。直近のメッセージ:", "=" * 60]
        out += ["  " + e for e in self._errors[-8:]]
        hits, seen = [], set()
        for line in self._errors:
            low = line.lower()
            for key, hint in self._HINTS:
                if key in low and hint not in seen:
                    seen.add(hint)
                    hits.append(hint)
        if hits:
            out += ["-" * 60, "  考えられる原因:"]
            out += [f"   ・{h}" for h in hits]
        out += ["-" * 60,
                "  ※ 映像出力が失敗すると、同じパイプライン内の音声取り込みも"
                "一緒に止まります(GPSが受からなくなります)。",
                "  ※ 入力側だけを切り分けるには check_signal.bat を実行してください。",
                "=" * 60, ""]
        return "\n".join(out)

    def wait(self):
        if self._proc:
            rc = self._proc.wait()
            t = getattr(self, "_log_thread", None)
            if t is not None:
                t.join(timeout=3.0)           # 残りのログを読み切ってから集計する
            self._report_drops(time.monotonic(), force=True)
            if rc != 0 and not getattr(self, "_stopping", False):
                msg = self.diagnose()
                if msg:
                    self.on_log(msg)
                else:
                    self.on_log(f"\n[gst] 終了コード {rc} で停止しました。"
                                "上のログを確認してください。")

    def stop(self):
        self._stopping = True
        if self._proc and self._proc.poll() is None:
            try:
                self._proc.terminate()
            except OSError:
                pass
        if self._audio_srv:
            self._audio_srv.close()
        if self._video_srv:
            self._video_srv.close()
