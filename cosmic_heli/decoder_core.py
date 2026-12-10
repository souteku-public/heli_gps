"""音声 → 撮影地点 → スーパー文字列(音声4ch・マップ通信データ用).

gst_heli.decoder_core.HeliDecoder と同じ使い方(feed / current_text / status)
にしてあるので、送出側(描画・SDI出力)はそのまま共用できる。

出す位置の決め方
----------------
既定は**撮影地点**(カメラが見ている地上の点)。ただし次のときは
撮影地点を信用できないので、設定(shot_fallback)に従って退避する。

  * 俯角が浅い(既定15°未満) … 誤差が大きい
  * HeadFOM が大きい / INSモードが航法中でない … ジンバル角が信用できない
  * その場所の標高データが無い … 山間部で数百m外しうる

    shot_fallback = "aircraft"  機体の真下の地名を出す(末尾は「上空」) ← 既定
                    "hold"      直前に出していた地名を保つ
                    "blank"     何も出さない

オペレーターが文字を直接入れる**手入力**(manual_on)が最優先。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

import numpy as np

from cosmic_decoder.dem import Elevation, MeshElevation
from cosmic_decoder.geolocate import ShotConfig, ShotPoint, shooting_point
from cosmic_decoder.pipeline import MapPipeline
from gst_heli.decoder_core import HeliConfig, HeliDecoder
from nnn_decoder.geocode import AsyncReverseGeocoder

INS_NAVIGATING = 7          # INSモード: AirNavigation(航法中)


@dataclass
class CosmicConfig(HeliConfig):
    channel: int = 3                  # 音声4ch(0始まり)
    position_source: str = "shot"     # "shot"=撮影地点 / "aircraft"=機体位置
    shot_fallback: str = "aircraft"   # 撮影地点を出せないとき
    shot_suffix: str = ""             # 撮影地点のとき末尾に付ける語(例「付近」)
    manual_text: str = ""             # 手入力の文字
    manual_on: bool = False           # 手入力を自動の住所より優先する
    # 撮影地点の計算条件
    min_depression_deg: float = 15.0
    headfom_reject: float = 10.0
    geoid_height_m: float = 0.0       # 機体高度が楕円体高のときの補正[m]


class CosmicDecoder(HeliDecoder):
    """音声4chのマップ通信データ → スーパー文字列。スレッドセーフ."""

    def __init__(self, cfg: CosmicConfig, dem: Elevation | None = None):
        self.cfg = cfg
        self._pipe = MapPipeline(cfg.fs)
        self._geo = AsyncReverseGeocoder(mode=cfg.geo_mode)
        self._lock = threading.Lock()
        self._last_pkt = None
        self._last_time = 0.0
        self.packets_ok = 0
        self._held_text = ""
        self._held_time = 0.0
        self._dem = dem if dem is not None else MeshElevation("")
        self._shot = None             # 直近の計算結果(ShotPoint / ShotRejected)
        self._kind = "none"           # いま出している位置の種類
        self._suffix_kind = "shot"    # 住所に付ける末尾の種類(shot / aircraft)

    def set_sample_rate(self, fs: float) -> None:
        self.cfg.fs = fs
        self._pipe = MapPipeline(fs)

    # ---- 位置の決定 ----
    def _shot_config(self) -> ShotConfig:
        c = self.cfg
        return ShotConfig(min_depression_deg=c.min_depression_deg,
                          headfom_reject=c.headfom_reject,
                          geoid_height_m=c.geoid_height_m)

    def _choose(self, pkt, shot) -> tuple[str, tuple[float, float] | None]:
        """(出す位置の種類, 住所を引く緯度経度 or None)."""
        c = self.cfg
        if c.position_source != "shot":
            return "aircraft", (pkt.lat, pkt.lon)
        ok = (isinstance(shot, ShotPoint) and shot.quality == "good"
              and pkt.ins_mode == INS_NAVIGATING)
        if ok:
            return "shot", (shot.lat, shot.lon)
        if c.shot_fallback == "hold":
            return "hold", None
        if c.shot_fallback == "blank":
            return "none", None
        return "aircraft", (pkt.lat, pkt.lon)

    def feed(self, mono: np.ndarray) -> None:
        for pkt in self._pipe.process(np.asarray(mono, dtype=np.float64)):
            shot = shooting_point(pkt.lat, pkt.lon, pkt.alt_m,
                                  pkt.gimbal_heading, pkt.gimbal_pitch,
                                  self._dem, head_fom=pkt.head_fom,
                                  cfg=self._shot_config())
            kind, pos = self._choose(pkt, shot)
            with self._lock:
                self._last_pkt = pkt
                self._last_time = time.monotonic()
                self.packets_ok += 1
                self._shot = shot
                self._kind = kind
                if pos is not None:
                    self._suffix_kind = kind
            if pos is not None:
                self._geo.submit(*pos)

    # ---- 文字列 ----
    def _format(self, pkt) -> str:
        c = self.cfg
        if self._kind == "none":
            return ""
        addr_s = self.address_text()
        if not addr_s:
            return ""
        if self._suffix_kind == "aircraft":
            suffix = c.addr_suffix if c.addr_suffix_on else ""
            if suffix and c.offshore_drop_suffix and self._is_offshore():
                suffix = ""
        else:
            suffix = c.shot_suffix
        try:
            return c.text_format.format(
                address=addr_s, suffix=suffix, alt=f"{pkt.alt_m:.0f}",
                lat=f"{pkt.lat:.5f}", lon=f"{pkt.lon:.5f}", sats="-",
                station=pkt.station, speed=f"{pkt.speed_kt:.0f}",
                zoom=f"{pkt.zoom:.1f}")
        except Exception:
            return addr_s + suffix

    def current_text(self) -> str:
        c = self.cfg
        if c.manual_on and c.manual_text:
            return c.manual_text                    # 手入力が最優先
        return super().current_text()

    # ---- 状態(制御UIへ) ----
    def status(self) -> dict:
        with self._lock:
            pkt, shot, kind = self._last_pkt, self._shot, self._kind
            age = (time.monotonic() - self._last_time) if pkt else 1e9
        c = self.cfg
        good = isinstance(shot, ShotPoint)
        return {
            "receiving": pkt is not None and age < c.stale_timeout,
            "lat": pkt.lat if pkt else None,
            "lon": pkt.lon if pkt else None,
            # 生値の欄(3ch用は東京測地系)。こちらは元からWGS84なので同じ値
            "lat_tokyo": pkt.lat if pkt else None,
            "lon_tokyo": pkt.lon if pkt else None,
            "alt": pkt.alt_m if pkt else None,
            # 制御UIの「測位」欄: 航法中=正常(0)、それ以外=バックアップ(1)
            "fix": (0 if pkt.ins_mode == INS_NAVIGATING else 1) if pkt else None,
            "sats": None,
            "address": self.address_text() or None,
            "packets_ok": self.packets_ok,
            # ここから音声4ch固有
            "kind": "manual" if (c.manual_on and c.manual_text) else kind,
            "station": pkt.station if pkt else "",
            "head_fom": pkt.head_fom if pkt else None,
            "ins_mode": pkt.ins_mode_name if pkt else "",
            "shot_lat": shot.lat if good else None,
            "shot_lon": shot.lon if good else None,
            "shot_quality": (shot.quality if shot is not None else ""),
            "shot_reason": (shot.reason if shot is not None else ""),
            "depression": (shot.depression_deg if shot is not None
                           and shot.depression_deg is not None else None),
            "error_m": shot.error_m if good else None,
        }
