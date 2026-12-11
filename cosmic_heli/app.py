"""音声4ch(マップ通信データ)用 スーパー送出アプリ.

    # V/K出し(Fill&Key)
    python -m cosmic_heli.app --source decklink --output decklink --osc-control
    # バーンイン(入力映像に焼き込んで1本で出力)
    python -m cosmic_heli.app --source decklink --output decklink \\
        --output-mode burnin --osc-control

制御UIは cosmic_ui.py。音声3ch(NNN)用の gst_heli.app / control_ui.py とは
ポートも設定ファイルも別にしてあり、取り違えて操作することはない。
"""

from __future__ import annotations

import os
import time

from gst_heli import app as base

from .decoder_core import CosmicConfig, CosmicDecoder

CTRL_PORT, STATUS_PORT = 9011, 9012          # 3ch用(9001/9002)と分ける
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class CosmicOscControl(base.OscControl):
    """3ch用の設定に加えて、撮影地点・手入力まわりを受ける."""

    def _apply(self, name, val):
        c = self.cfg
        if name == "Possource":
            c.position_source = "aircraft" if val == "aircraft" else "shot"
        elif name == "Shotfallback":
            c.shot_fallback = val if val in ("aircraft", "hold", "blank") \
                else "aircraft"
        elif name == "Shotsuffix":
            c.shot_suffix = val or ""
        elif name == "Manualtext":
            c.manual_text = val or ""
        elif name == "Manualon":
            c.manual_on = bool(int(float(val)))
        elif name == "Mindepression":
            c.min_depression_deg = max(1.0, min(89.0, float(val)))
        elif name == "Geoid":
            c.geoid_height_m = float(val)
        else:
            super()._apply(name, val)


class CosmicStatusSender(base.StatusSender):
    """3ch用の状態に加えて、撮影地点の状態(/heli/shot)を送る."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._last_shot = 0.0

    def send(self, decoder, text: str):
        super().send(decoder, text)
        if self._osc is None:
            return
        now = time.monotonic()
        if now - self._last_shot < self._interval:
            return
        self._last_shot = now
        st = decoder.status()
        try:
            self._osc.send_raw(
                "/heli/shot", str(st["kind"]), str(st["shot_quality"]),
                float(st["depression"] if st["depression"] is not None else -1.0),
                float(st["error_m"] if st["error_m"] is not None else -1.0),
                str(st["station"]), str(st["shot_reason"]),
                # 地図に撮影地点を描くための座標(無いときは -999)
                float(st["shot_lat"] if st["shot_lat"] is not None else -999.0),
                float(st["shot_lon"] if st["shot_lon"] is not None else -999.0))
        except Exception:
            pass


def make_decoder(args, cfg_cls=CosmicConfig, decoder_cls=CosmicDecoder):
    """設定とデコーダを作る。場所名版(landmark_heli)はクラスだけ差し替えて使う."""
    from cosmic_decoder.dem import MeshElevation
    short = getattr(args, "addr_style", "short") == "short"
    cfg = cfg_cls(
        fs=args.rate, channel=args.channel, geo_mode=args.geo_mode,
        addr_level=args.addr_level,
        stale_timeout=args.stale_timeout, hold_timeout=args.hold_timeout,
        drop_pref_suffix=short, drop_muni_suffix=False,
        addr_sep="・" if short else "",
        addr_suffix_on=not args.no_addr_suffix,
        position_source=args.position, shot_fallback=args.shot_fallback,
        shot_suffix=args.shot_suffix, min_depression_deg=args.min_depression,
        headfom_reject=args.headfom_reject, geoid_height_m=args.geoid_height)
    dem = MeshElevation(args.dem)
    if cfg.position_source == "shot" and not dem.available():
        print("=" * 62, flush=True)
        print("  【注意】標高タイルがありません: " + args.dem, flush=True)
        print("  撮影地点は標高が分からないと大きく外すため、標高タイルの無い", flush=True)
        print("  範囲では**機体位置**を表示します(設定「撮影地点を出せないとき」)。", flush=True)
        print("  build_dem.bat で用意してください(docs/COSMIC_DEM.md §3)。", flush=True)
        print("=" * 62, flush=True)
    return cfg, decoder_cls(cfg, dem)


ENGINE = dict(make_decoder=make_decoder, status_cls=CosmicStatusSender,
              ctrl_cls=CosmicOscControl)


def build_parser():
    ap = base.build_parser()
    ap.description = "音声4ch(マップ通信データ)用 スーパー送出"
    ap.set_defaults(channel=3, ctrl_port=CTRL_PORT, status_port=STATUS_PORT)
    ap.add_argument("--position", default="shot", choices=["shot", "aircraft"],
                    help="出す位置: shot=撮影地点(既定) / aircraft=機体位置")
    ap.add_argument("--shot-fallback", default="aircraft",
                    choices=["aircraft", "hold", "blank"],
                    help="撮影地点を出せないとき: aircraft=機体位置(既定) / "
                         "hold=直前を保つ / blank=出さない")
    ap.add_argument("--shot-suffix", default="",
                    help="撮影地点のとき末尾に付ける語(例: 付近)。既定は付けない")
    ap.add_argument("--min-depression", type=float, default=15.0,
                    help="これより俯角が浅いと撮影地点を使わない[度]")
    ap.add_argument("--headfom-reject", type=float, default=10.0,
                    help="HeadFOM がこれを超えたら撮影地点を使わない")
    ap.add_argument("--geoid-height", type=float, default=0.0,
                    help="機体GPS高度が楕円体高のときの補正[m](標高なら0)")
    ap.add_argument("--dem", default=os.path.join(HERE, "dem"),
                    help="標高タイルのフォルダ(build_dem で作成)")
    return ap


def main():
    args = build_parser().parse_args()
    if args.source == "wav" and not args.wav:
        raise SystemExit("--source wav には --wav <file> が必要です")
    base.run(args, **ENGINE)


if __name__ == "__main__":
    main()
