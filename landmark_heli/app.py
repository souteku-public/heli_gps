"""場所名スーパー(音声4ch・候補から選ぶ)送出アプリ.

    # V/K出し(Fill&Key)
    python -m landmark_heli.app --source decklink --output decklink --osc-control
    # バーンイン(入力映像に焼き込んで1本で出力)
    python -m landmark_heli.app --source decklink --output decklink \\
        --output-mode burnin --osc-control

制御UIは landmark_ui.py。音声3ch用(9001/9002)・音声4ch用(9011/9012)とは
ポートも設定ファイルも別なので、取り違えて操作することはない。
"""

from __future__ import annotations

import json
import time

from cosmic_heli import app as cosmic
from gst_heli import app as base

from .decoder_core import LandmarkConfig, LandmarkDecoder

CTRL_PORT, STATUS_PORT = 9021, 9022


class LandmarkOscControl(cosmic.CosmicOscControl):
    """音声4ch用の設定に加えて、場所の選択を受ける.

        /heli/ctrl/Place      '{"name": "…", "lat": 35.89, "lon": 139.63, "radius": 150}'
                              → その名称を出し始める
        /heli/ctrl/Placeon    0 → 住所表示に戻す
        /heli/ctrl/Placeauto  1/0 → 離れたら自動で戻す/戻さない
        /heli/ctrl/Placerelease <m> → 範囲の外に何m離れたら戻すか
    """

    def _apply(self, name, val):
        c = self.cfg
        if name == "Place":
            d = json.loads(val)
            c.select_place(d["name"], d["lat"], d["lon"], d.get("radius", 200.0))
        elif name == "Placeon":
            if not bool(int(float(val))):
                c.clear_place()
        elif name == "Placeauto":
            c.place_auto_release = bool(int(float(val)))
        elif name == "Placerelease":
            c.place_release_m = max(0.0, min(20000.0, float(val)))
        else:
            super()._apply(name, val)


class LandmarkStatusSender(cosmic.CosmicStatusSender):
    """音声4ch用の状態に加えて、候補探しの基準点と場所の状態(/heli/place)を送る."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._last_place = 0.0

    def send(self, decoder, text: str):
        super().send(decoder, text)
        if self._osc is None:
            return
        now = time.monotonic()
        if now - self._last_place < self._interval:
            return
        self._last_place = now
        st = decoder.status()
        f = lambda v: float(v) if v is not None else -1.0
        try:
            self._osc.send_raw(
                "/heli/place", int(st["place_on"]), str(st["place_name"]),
                f(st["place_dist"]), str(st["place_state"]),
                str(st["ref_kind"]), f(st["ref_lat"]), f(st["ref_lon"]),
                f(st["ref_error"]))
        except Exception:
            pass


def make_decoder(args):
    cfg, dec = cosmic.make_decoder(args, LandmarkConfig, LandmarkDecoder)
    cfg.place_release_m = args.place_release
    cfg.place_auto_release = not args.no_place_auto_release
    return cfg, dec


ENGINE = dict(make_decoder=make_decoder, status_cls=LandmarkStatusSender,
              ctrl_cls=LandmarkOscControl)


def build_parser():
    ap = cosmic.build_parser()
    ap.description = "場所名スーパー(音声4ch・候補から選ぶ)送出"
    ap.set_defaults(ctrl_port=CTRL_PORT, status_port=STATUS_PORT)
    ap.add_argument("--place-release", type=float, default=300.0,
                    help="選んだ場所の範囲から撮影地点がこれ以上[m]離れたら"
                         "住所表示に戻す(既定300)")
    ap.add_argument("--no-place-auto-release", action="store_true",
                    help="離れても自動では住所表示に戻さない")
    return ap


def main():
    args = build_parser().parse_args()
    if args.source == "wav" and not args.wav:
        raise SystemExit("--source wav には --wav <file> が必要です")
    base.run(args, **ENGINE)


if __name__ == "__main__":
    main()
