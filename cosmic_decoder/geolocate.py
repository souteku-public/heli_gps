"""撮影地点(カメラが見ている地上の点)の算出.

コスミックのマップ通信データには**撮影地点そのものは入っていない**。
入っているのは機体の位置・高度と、ジンバル(防振カメラ)の向きで、
撮影地点はそこから「カメラの光軸を地面まで伸ばした交点」として計算する。

        機体 ●
             |＼  θ=俯角(ジンバルPITCHの伏せ角)
             |  ＼
      対地高度|    ＼ 光軸
             |      ＼
        ─────┴────────＊──────  地面
                水平距離d    撮影地点

平地なら d = 対地高度 / tan(θ) で済むが、**山間部ではこれが成り立たない**。
地面の標高が場所ごとに違ううえ、手前の尾根が遠くの谷を隠すためである。
そこで本モジュールは閉じた式を使わず、**光軸に沿って刻みながら進み、
最初に地面とぶつかった点**を交点とする(レイマーチ)。これで

  * 地面の起伏がそのまま反映される
  * 手前の尾根で遮られる場合も、見えている手前側が選ばれる

という、山間部で正しい振る舞いになる。

精度の限界について
------------------
俯角が浅いほど距離が伸び、角度の誤差が地上で何倍にも拡大する。
対地高度300mでの概算:

    俯角45°  水平距離  300m   ジンバル1°ズレ → 地上 約10m
    俯角20°  水平距離  824m                  → 約46m
    俯角10°  水平距離 1701m                  → 約174m
    俯角 5°  水平距離 3429m                  → 約689m

浅い俯角では市区町村を取り違えうるので、既定で俯角15°未満は棄却する。
また仕様書自身が「HeadFOM が大きいときジンバル情報の信頼性が非常に低い」
と警告しているため、HeadFOM による足切りも設けている。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .dem import ConstantElevation, Elevation

_A = 6378137.0                      # WGS84 長半径
_F = 1.0 / 298.257223563            # 扁平率
_E2 = _F * (2.0 - _F)


def _radii(lat_rad: float) -> tuple[float, float]:
    """子午線曲率半径 M と卯酉線曲率半径 N."""
    s = math.sin(lat_rad)
    w = math.sqrt(1.0 - _E2 * s * s)
    return _A * (1.0 - _E2) / (w ** 3), _A / w


def offset_latlon(lat: float, lon: float, bearing_deg: float,
                  distance_m: float) -> tuple[float, float]:
    """ある地点から方位・距離だけ離れた地点の緯度経度.

    数十km以内なら、曲率半径を中点緯度で取り直す方法で
    1m以下の精度が出る(球近似だと30kmで百m級ずれる)。
    """
    br = math.radians(bearing_deg)
    dn = distance_m * math.cos(br)       # 北向き成分[m]
    de = distance_m * math.sin(br)       # 東向き成分[m]
    lat2 = lat
    for _ in range(2):                   # 中点緯度で2回ならし
        mid = math.radians((lat + lat2) / 2.0)
        m, _n = _radii(mid)
        lat2 = lat + math.degrees(dn / m)
    mid = math.radians((lat + lat2) / 2.0)
    _m, n = _radii(mid)
    coslat = math.cos(mid)
    if abs(coslat) < 1e-12:              # 極近傍(実運用では来ない)
        return lat2, lon
    return lat2, lon + math.degrees(de / (n * coslat))


@dataclass
class ShotConfig:
    """撮影地点算出の設定(安全弁を含む)."""

    #: これより俯角が浅いと棄却する[度]。浅いほど誤差が急増するため。
    min_depression_deg: float = 15.0
    #: 光軸を追う最大の水平距離[m]。これを超えたら棄却。
    max_range_m: float = 30_000.0
    #: DEMが欠測だったときに使う標高[m](海上を想定)
    missing_elevation_m: float = 0.0
    #: 機体GPS高度が楕円体高のとき、標高へ直すために引くジオイド高[m]。
    #: 日本付近は概ね30〜40m。標高が入っている機材なら0のままでよい。
    geoid_height_m: float = 0.0
    #: ジンバル俯角の見込み誤差[度](誤差半径の推定に使う)
    pitch_sigma_deg: float = 0.5
    #: HeadFOM を方位の見込み誤差[度]として扱う際の下限
    heading_sigma_floor_deg: float = 0.5
    #: これを超える HeadFOM は信頼できないとして棄却
    headfom_reject: float = 10.0
    #: 推定誤差半径がこれを超えたら quality="poor" にする[m]
    warn_error_m: float = 300.0
    #: 標高データ自体の見込み誤差[m](1kmメッシュなら大きめに)
    elevation_sigma_m: float = 50.0


@dataclass
class ShotPoint:
    """算出された撮影地点."""

    lat: float
    lon: float
    ground_elev_m: float         # 交点の地面標高
    ground_range_m: float        # 機体直下からの水平距離
    slant_range_m: float         # 斜距離(機体から交点まで)
    depression_deg: float        # 使用した俯角
    bearing_deg: float           # 使用した方位
    error_m: float               # 推定誤差半径(1σ相当)
    quality: str                 # "good" / "poor"
    reason: str = ""             # 補足(poor の理由など)
    occluded: bool = False       # 手前の地形で遮られた交点か


@dataclass
class ShotRejected:
    """撮影地点を出すべきでないと判断した場合."""

    reason: str
    quality: str = "rejected"
    #: 参考値(判定に使った俯角。取れないときは None)
    depression_deg: float | None = None


def shooting_point(
    lat: float,
    lon: float,
    alt_m: float,
    gimbal_heading_deg: float,
    gimbal_pitch_deg: float,
    dem: Elevation | None = None,
    *,
    head_fom: float | None = None,
    cfg: ShotConfig | None = None,
) -> ShotPoint | ShotRejected:
    """機体の位置姿勢から、カメラが見ている地上の点を求める.

    Parameters
    ----------
    lat, lon, alt_m:
        機体の緯度経度と高度。高度は**標高**(平均海面基準)であること。
        楕円体高しか得られない機材なら ``cfg.geoid_height_m`` で補正する。
    gimbal_heading_deg:
        ジンバル方位角[度]。**真北0°・時計回り**(仕様書の【地軸】基準)。
        地軸安定なので機首方位を足す必要はない。
    gimbal_pitch_deg:
        ジンバルPITCH[度]。下向きを負とする機材・正とする機材の両方が
        あるため、符号は見ずに絶対値を俯角として扱う。
    dem:
        標高の供給元。省略すると標高0m(海面)固定。
        **山間部では必ずDEMを渡すこと**。
    head_fom:
        仕様書の HeadFOM。方位の信頼度指標として足切りに使う。

    Returns
    -------
    ShotPoint か ShotRejected。棄却されたら**スーパーを出さない**か、
    機体位置の表示へ退避すること。誤った地名を出すより安全。
    """
    cfg = cfg or ShotConfig()
    dem = dem or ConstantElevation(0.0)

    # --- 入口の足切り ---------------------------------------------
    if head_fom is not None and head_fom > cfg.headfom_reject:
        return ShotRejected(
            f"HeadFOM={head_fom:.2f} が大きく、ジンバル方位が信頼できません")

    # 下向きを負とする機材と正とする機材があるので絶対値を取る。
    depression = abs(float(gimbal_pitch_deg))
    if depression < cfg.min_depression_deg:
        return ShotRejected(
            f"俯角 {depression:.1f}° が浅く、誤差が大きすぎます"
            f"(しきい値 {cfg.min_depression_deg:.0f}°)",
            depression_deg=depression)
    if depression >= 90.0:
        depression = 89.999          # 真下。tan の発散を避ける

    bearing = float(gimbal_heading_deg) % 360.0
    h_air = float(alt_m) - cfg.geoid_height_m       # 機体の標高
    tan_t = math.tan(math.radians(depression))

    # --- 光軸に沿って進み、最初に地面とぶつかる点を探す -----------
    # 刻み幅はDEMの解像度の半分(粗いDEMで無駄に細かく刻まない)。
    step = max(10.0, min(getattr(dem, "resolution_m", 250.0) / 2.0, 250.0))

    def ray_alt(s: float) -> float:
        """水平距離 s における光軸の標高."""
        return h_air - s * tan_t

    nodata = [0]                             # 標高が引けなかった回数

    def ground(s: float) -> float:
        la, lo = offset_latlon(lat, lon, bearing, s)
        e = dem.elevation(la, lo)
        if e is None:
            nodata[0] += 1
            return cfg.missing_elevation_m
        return e

    s_prev = 0.0
    d_prev = ray_alt(0.0) - ground(0.0)     # 光軸と地面の高度差
    if d_prev <= 0.0:
        return ShotRejected("機体が地面より低い位置にあります(高度または標高が不正)",
                            depression_deg=depression)

    hit = None
    s = step
    while s <= cfg.max_range_m:
        d = ray_alt(s) - ground(s)
        if d <= 0.0:                         # ここで地面を突き抜けた
            lo_s, hi_s = s_prev, s
            for _ in range(40):              # 二分法で1m以下まで詰める
                mid = 0.5 * (lo_s + hi_s)
                if ray_alt(mid) - ground(mid) > 0.0:
                    lo_s = mid
                else:
                    hi_s = mid
                if hi_s - lo_s < 1.0:
                    break
            hit = 0.5 * (lo_s + hi_s)
            break
        s_prev, d_prev = s, d
        s += step

    if hit is None:
        return ShotRejected(
            f"{cfg.max_range_m / 1000:.0f}km 以内で地面と交わりません"
            "(俯角が浅すぎるか、高度・標高が不正)",
            depression_deg=depression)

    t_lat, t_lon = offset_latlon(lat, lon, bearing, hit)
    elev = ground(hit)
    h_agl = h_air - elev                      # 交点における対地高度
    slant = math.hypot(hit, h_air - elev)

    # 平地として解いたときの距離と比べ、大きく手前なら地形に遮られている
    flat = (h_air - cfg.missing_elevation_m) / tan_t if tan_t > 0 else hit
    occluded = hit < flat * 0.9

    # --- 誤差の見積もり -------------------------------------------
    # 距離方向: 俯角の誤差と標高の誤差が効く
    sin_t = math.sin(math.radians(depression))
    sig_pitch = math.radians(cfg.pitch_sigma_deg)
    err_range = abs(h_agl) / max(sin_t * sin_t, 1e-6) * sig_pitch
    err_elev = cfg.elevation_sigma_m / max(tan_t, 1e-6)
    # 横方向: 方位の誤差が距離に比例して効く
    sig_head = math.radians(max(head_fom if head_fom is not None else 0.0,
                                cfg.heading_sigma_floor_deg))
    err_cross = hit * sig_head
    error = math.sqrt(err_range ** 2 + err_elev ** 2 + err_cross ** 2)

    quality, reason = "good", ""
    if error > cfg.warn_error_m:
        quality = "poor"
        reason = f"推定誤差 約{error:.0f}m。地名の取り違えに注意"
    if occluded and quality == "good":
        reason = "手前の地形で遮られた位置です"
    if nodata[0]:
        # 標高タイルが用意されていない範囲を海面とみなして計算している。
        # 山間部なら数百m外れうるので、良好とは言わない。
        quality = "poor"
        reason = "標高データの無い範囲です(海面とみなして計算)。" + reason

    return ShotPoint(lat=t_lat, lon=t_lon, ground_elev_m=elev,
                     ground_range_m=hit, slant_range_m=slant,
                     depression_deg=depression, bearing_deg=bearing,
                     error_m=error, quality=quality, reason=reason,
                     occluded=occluded)
