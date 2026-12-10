"""音声 → 撮影地点 → スーパー文字列。選んだ「場所の名称」を住所の代わりに出す.

音声4ch用(cosmic_heli.CosmicDecoder)に次を足したもの:

  * オペレーターが制御UIで選んだ場所(名称・中心・半径)を覚え、
    住所の代わりにその名称を出す。
  * 撮影地点がその場所から離れたら、**自動で住所表示に戻す**。
    カメラが別の場所を向いたのに古い名称が出続ける事故を防ぐ。

出すものの優先順位:  手入力 ＞ 選んだ場所の名称 ＞ 住所(撮影地点/機体位置)

名称を「自動で」選ぶことはしない。候補を出すのは制御UIで、選ぶのは人。
"""

from __future__ import annotations

from dataclasses import dataclass

from cosmic_decoder.geolocate import ShotPoint
from cosmic_heli.decoder_core import INS_NAVIGATING, CosmicConfig, CosmicDecoder

from .places import distance_m


@dataclass
class LandmarkConfig(CosmicConfig):
    place_on: bool = False            # 選んだ場所の名称を出しているか
    place_name: str = ""
    place_lat: float = 0.0
    place_lon: float = 0.0
    place_radius_m: float = 200.0
    # 撮影地点が「範囲の縁から place_release_m 以上」離れた状態が
    # place_release_count 回(=約 n 秒)続いたら、住所表示に戻す。
    place_auto_release: bool = True
    place_release_m: float = 300.0
    place_release_count: int = 3
    place_gen: int = 0                # 選び直すたびに増える(デコーダへの合図)

    # ---- 場所の選択(制御UIから。OSC受信スレッドで呼ばれる) ----
    def select_place(self, name: str, lat: float, lon: float,
                     radius_m: float = 200.0) -> None:
        self.place_name = str(name).strip()
        self.place_lat, self.place_lon = float(lat), float(lon)
        self.place_radius_m = max(1.0, float(radius_m))
        self.place_on = bool(self.place_name)
        self.place_gen += 1

    def clear_place(self) -> None:
        self.place_on = False
        self.place_gen += 1


class LandmarkDecoder(CosmicDecoder):

    def __init__(self, cfg: LandmarkConfig, dem=None):
        super().__init__(cfg, dem)
        self._place_far = 0           # 離れた状態が続いた回数
        self._place_seen = 0          # 最後に確認したときの受信数
        self._place_gen = cfg.place_gen
        self._place_state = "on" if cfg.place_on else "off"   # off / on / released
        self._place_dist = None       # 撮影地点から場所の中心まで[m]

    def _sync_place(self) -> None:
        """制御UIで選び直されていたら、離れた回数などを数え直す(_lock の中で呼ぶ)."""
        c = self.cfg
        if c.place_gen != self._place_gen:
            self._place_gen = c.place_gen
            self._place_far = 0
            self._place_seen = self.packets_ok
            self._place_dist = None
            self._place_state = "on" if c.place_on else "off"

    # ---- 基準にする位置 ----
    def _reference(self):
        """候補探しと「離れたか」の判定に使う位置。(種類, 緯度, 経度, 誤差m).

        撮影地点を信用できるときは撮影地点。できないときは機体位置
        (参考にしかならないので、自動で戻す判定には使わない)。
        """
        pkt, shot = self._last_pkt, self._shot
        if pkt is None:
            return "none", None, None, None
        if (isinstance(shot, ShotPoint) and shot.quality == "good"
                and pkt.ins_mode == INS_NAVIGATING):
            return "shot", shot.lat, shot.lon, shot.error_m
        return "aircraft", pkt.lat, pkt.lon, None

    def feed(self, mono) -> None:
        super().feed(mono)
        c = self.cfg
        with self._lock:
            self._sync_place()
            new = self.packets_ok - self._place_seen
            self._place_seen = self.packets_ok
            if not c.place_on or new <= 0:
                return
            kind, lat, lon, err = self._reference()
            if kind != "shot":
                # 撮影地点が取れない間は「離れたか」を確かめられない。
                # 数え直しはせず、名称は出したままにする(UIに注意を出す)。
                self._place_dist = None
                return
            d = distance_m(lat, lon, c.place_lat, c.place_lon)
            self._place_dist = d
            edge = d - c.place_radius_m - (err or 0.0)   # 誤差ぶんは近い側に見る
            if edge > c.place_release_m:
                self._place_far += new
            else:
                self._place_far = 0
            if c.place_auto_release and self._place_far >= c.place_release_count:
                c.place_on = False
                self._place_state = "released"

    # ---- 文字列 ----
    def _format(self, pkt) -> str:
        c = self.cfg
        if c.place_on and c.place_name:
            return c.place_name
        return super()._format(pkt)

    # ---- 状態(制御UIへ) ----
    def status(self) -> dict:
        st = super().status()
        c = self.cfg
        with self._lock:
            self._sync_place()
            kind, lat, lon, err = self._reference()
            state, dist = self._place_state, self._place_dist
        manual = c.manual_on and bool(c.manual_text)
        if c.place_on and c.place_name and not manual:
            st["kind"] = "place"
        st.update(place_on=bool(c.place_on), place_name=c.place_name,
                  place_state=state, place_dist=dist if c.place_on else None,
                  ref_kind=kind, ref_lat=lat, ref_lon=lon, ref_error=err)
        return st
