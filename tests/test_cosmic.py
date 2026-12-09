"""コスミック マップ通信データの解析と、撮影地点算出のテスト."""

from __future__ import annotations

import math

import numpy as np
import pytest

from cosmic_decoder import (ConstantElevation, GridElevation, MapParser,
                            ShotConfig, ShotPoint, ShotRejected, offset_latlon,
                            parse, shooting_point)
from cosmic_decoder.packet import ANC_LEN, MOD_LEN

# ---------------- 電文の組み立て(試験用) ----------------


def _bcd(digits: str) -> bytes:
    assert len(digits) % 2 == 0
    return bytes(int(digits[i]) * 16 + int(digits[i + 1])
                 for i in range(0, len(digits), 2))


def _latlon_digits(deg: float, deg_digits: int) -> str:
    sign = "1" if deg < 0 else "0"
    deg = abs(deg)
    d = int(deg)
    m_f = (deg - d) * 60.0
    m = int(m_f)
    s_f = (m_f - m) * 60.0
    s = int(s_f)
    cs = int(round((s_f - s) * 100.0))
    if cs == 100:                      # 繰り上がり
        cs, s = 0, s + 1
    return f"{sign}{d:0{deg_digits}d}{m:02d}{s:02d}{cs:02d}"


def _signed_digits(v: float) -> str:
    return f"{'1' if v < 0 else '0'}{int(abs(v)):02d}{int(round(abs(v) % 1 * 10))}"


def _dddd_digits(v: float) -> str:
    return f"{int(v):03d}{int(round(v % 1 * 10))}"


def make_mod(lat=35.6, lon=139.7, alt=500, g_head=90.0, g_pitch=-45.0,
             head_fom=1.0, station=2, kind="MOD", mobiles=None) -> bytes:
    """試験用の :MOD / :ANC 電文を作る."""
    d = ""
    d += "0000"                                   # 系列番号
    d += f"00{station:02d}"                       # 機体番号
    d += _latlon_digits(lat, 3)
    d += _latlon_digits(lon, 3)
    d += f"{int(alt):04d}"                        # 高度
    d += _signed_digits(0.0)                      # 機体ROLL
    d += _signed_digits(0.0)                      # 機体PITCH
    d += _dddd_digits(0.0)                        # 機体方位
    d += _dddd_digits(80.0)                       # 機体速度
    d += _signed_digits(0.0)                      # ジンバルROLL
    d += _signed_digits(g_pitch)                  # ジンバルPITCH
    d += _dddd_digits(g_head)                     # ジンバル方位
    d += "0010" + "01"                            # ズーム 1.0, x1
    d += "07"                                     # INSモード AirNavigation
    d += f"{int(head_fom):02d}{int(round(head_fom % 1 * 100)):02d}"
    d += _signed_digits(0.0) * 2                  # ads RO/PI
    d += _dddd_digits(0.0)                        # ads AZ
    d += "0120"                                   # ads SPD
    d += "0005"                                   # 受信基地ID
    if kind == "ANC":
        for (mlat, mlon, malt) in (mobiles or [(35.0, 139.0, 10)] * 4):
            d += _latlon_digits(mlat, 3) + _latlon_digits(mlon, 3) + f"{malt:04d}"
    return b":" + kind.encode() + _bcd(d) + b"\x0d\x0a"


# ---------------- 電文の解析 ----------------


def test_mod_packet_round_trips():
    pkt = parse(make_mod(lat=35.6895, lon=139.6917, alt=450,
                         g_head=123.4, g_pitch=-38.0, station=2))
    assert pkt.kind == "MOD"
    assert pkt.station == "NTV(JA00AX)"
    assert pkt.lat == pytest.approx(35.6895, abs=1e-4)
    assert pkt.lon == pytest.approx(139.6917, abs=1e-4)
    assert pkt.alt_m == 450
    assert pkt.gimbal_heading == pytest.approx(123.4, abs=0.05)
    assert pkt.gimbal_pitch == pytest.approx(-38.0, abs=0.05)
    assert pkt.ins_mode_name == "AirNavigation"


def test_packet_lengths_match_the_spec():
    assert len(make_mod()) == MOD_LEN
    assert len(make_mod(kind="ANC")) == ANC_LEN


def test_anc_packet_carries_mobile_positions():
    mob = [(35.1, 139.1, 10), (35.2, 139.2, 20),
           (35.3, 139.3, 30), (35.4, 139.4, 40)]
    pkt = parse(make_mod(kind="ANC", mobiles=mob))
    assert pkt.kind == "ANC" and pkt.mobiles is not None
    assert pkt.mobiles[0][0] == pytest.approx(35.1, abs=1e-4)
    assert pkt.mobiles[3][1] == pytest.approx(139.4, abs=1e-4)


def test_south_and_west_signs():
    pkt = parse(make_mod(lat=-33.87, lon=-70.5))
    assert pkt.lat < 0 and pkt.lon < 0


def test_parser_recovers_from_garbage_and_split_feeds():
    """ごみや途中分割があっても電文を拾えること."""
    good = make_mod(lat=35.5, lon=139.5)
    p = MapParser()
    assert p.feed(b"\xff\x00:XYZ garbage") == []
    out = p.feed(good[:20])
    assert out == []                      # 途中までなので持ち越し
    out = p.feed(good[20:] + b"\x99\x99" + good)
    assert len(out) == 2
    assert p.packets_ok == 2


def test_parser_rejects_non_bcd_body():
    bad = bytearray(make_mod())
    bad[10] = 0xAB                        # BCDに現れない値
    p = MapParser()
    assert p.feed(bytes(bad)) == []
    assert p.packets_error >= 1


# ---------------- 測地計算 ----------------


def test_offset_latlon_matches_known_distances():
    """緯度1分=約1852m(1海里)、東西は cos(緯度) 倍になること."""
    lat, lon = 35.0, 139.0
    la, lo = offset_latlon(lat, lon, 0.0, 1852.0)      # 真北へ1海里
    assert (la - lat) * 60.0 == pytest.approx(1.0, abs=0.005)
    assert lo == pytest.approx(lon, abs=1e-9)
    la, lo = offset_latlon(lat, lon, 90.0, 1852.0)     # 真東へ1海里
    assert la == pytest.approx(lat, abs=1e-6)
    assert (lo - lon) * 60.0 * math.cos(math.radians(35.0)) == \
        pytest.approx(1.0, abs=0.01)


def test_offset_latlon_round_trip():
    la, lo = offset_latlon(36.0, 138.0, 237.0, 12_000.0)
    back_la, back_lo = offset_latlon(la, lo, 237.0 - 180.0, 12_000.0)
    assert back_la == pytest.approx(36.0, abs=1e-4)
    assert back_lo == pytest.approx(138.0, abs=1e-4)


# ---------------- 撮影地点 ----------------


def test_flat_ground_matches_the_closed_form():
    """平地なら 水平距離 = 対地高度 / tan(俯角) に一致すること."""
    for depression in (20.0, 30.0, 45.0, 60.0, 80.0):
        r = shooting_point(35.0, 139.0, 600.0, 90.0, -depression,
                           ConstantElevation(0.0))
        assert isinstance(r, ShotPoint)
        want = 600.0 / math.tan(math.radians(depression))
        assert r.ground_range_m == pytest.approx(want, rel=0.01)
        assert r.ground_elev_m == pytest.approx(0.0, abs=1.0)


def test_bearing_is_followed():
    """ジンバル方位の向きへ出ること(真東なら経度だけ増える)."""
    r = shooting_point(35.0, 139.0, 500.0, 90.0, -45.0, ConstantElevation(0.0))
    assert isinstance(r, ShotPoint)
    assert r.lon > 139.0
    assert r.lat == pytest.approx(35.0, abs=1e-4)
    r = shooting_point(35.0, 139.0, 500.0, 0.0, -45.0, ConstantElevation(0.0))
    assert isinstance(r, ShotPoint)
    assert r.lat > 35.0
    assert r.lon == pytest.approx(139.0, abs=1e-4)


def test_pitch_sign_does_not_matter():
    """下向きを正とする機材でも負とする機材でも同じ結果になること."""
    a = shooting_point(35.0, 139.0, 500.0, 45.0, -30.0, ConstantElevation(0.0))
    b = shooting_point(35.0, 139.0, 500.0, 45.0, +30.0, ConstantElevation(0.0))
    assert isinstance(a, ShotPoint) and isinstance(b, ShotPoint)
    assert a.ground_range_m == pytest.approx(b.ground_range_m, rel=1e-6)


def _ramp_dem(height=800.0):
    """東へ行くほど高くなる斜面(山間部の模擬).

    経度139.0で標高0m、139.1(約9km東)で height m。
    """
    lons = np.linspace(139.0, 139.2, 201)
    grid = np.tile(np.clip((lons - 139.0) / 0.1, 0, 1) * height, (21, 1))
    return GridElevation(grid, lat0=34.9, lon0=139.0, dlat=0.01, dlon=0.001)


def test_rising_terrain_pulls_the_point_closer():
    """上り斜面を見下ろすと、平地より手前で地面に当たること.

    これが山間部で効く本質。平地の式で解くと斜面の奥を指してしまう。
    """
    dem = _ramp_dem(800.0)
    flat = shooting_point(35.0, 139.0, 1500.0, 90.0, -20.0,
                          ConstantElevation(0.0))
    hill = shooting_point(35.0, 139.0, 1500.0, 90.0, -20.0, dem)
    assert isinstance(flat, ShotPoint) and isinstance(hill, ShotPoint)
    assert hill.ground_range_m < flat.ground_range_m
    assert hill.ground_elev_m > 100.0          # 斜面の上で当たっている
    # 交点の標高が、その地点のDEM標高と一致していること(整合性)
    assert dem.elevation(hill.lat, hill.lon) == \
        pytest.approx(hill.ground_elev_m, abs=5.0)


def test_valley_floor_elevation_is_used():
    """谷底(標高の低い所)を見れば、その標高で交点が決まること."""
    dem = ConstantElevation(300.0)             # 一様に標高300m
    r = shooting_point(35.0, 139.0, 1300.0, 180.0, -45.0, dem)
    assert isinstance(r, ShotPoint)
    # 対地高度は 1300-300=1000m なので水平距離も1000m
    assert r.ground_range_m == pytest.approx(1000.0, rel=0.02)
    assert r.ground_elev_m == pytest.approx(300.0, abs=1.0)


def test_shallow_depression_is_rejected():
    """俯角が浅いときは棄却されること(誤差が大きすぎるため)."""
    r = shooting_point(35.0, 139.0, 500.0, 90.0, -5.0, ConstantElevation(0.0))
    assert isinstance(r, ShotRejected)
    assert "俯角" in r.reason


def test_large_headfom_is_rejected():
    """HeadFOM が大きいときは棄却されること(仕様書の警告に従う)."""
    r = shooting_point(35.0, 139.0, 500.0, 90.0, -45.0, ConstantElevation(0.0),
                       head_fom=50.0)
    assert isinstance(r, ShotRejected)
    assert "HeadFOM" in r.reason


def test_no_intersection_within_range_is_rejected():
    """最大距離内で地面に当たらなければ棄却されること."""
    cfg = ShotConfig(min_depression_deg=1.0, max_range_m=2000.0)
    r = shooting_point(35.0, 139.0, 3000.0, 90.0, -2.0, ConstantElevation(0.0),
                       cfg=cfg)
    assert isinstance(r, ShotRejected)


def test_aircraft_below_ground_is_rejected():
    r = shooting_point(35.0, 139.0, 100.0, 90.0, -45.0,
                       ConstantElevation(500.0))
    assert isinstance(r, ShotRejected)
    assert "地面より低い" in r.reason


def test_error_estimate_grows_as_depression_shallows():
    """俯角が浅いほど推定誤差が大きくなること."""
    errs = []
    for dep in (70.0, 45.0, 25.0, 16.0):
        r = shooting_point(35.0, 139.0, 500.0, 90.0, -dep,
                           ConstantElevation(0.0), head_fom=1.0)
        assert isinstance(r, ShotPoint)
        errs.append(r.error_m)
    assert errs == sorted(errs), f"誤差が単調増加していない: {errs}"


def test_quality_flags_poor_when_error_is_large():
    cfg = ShotConfig(warn_error_m=1.0)        # わざと厳しく
    r = shooting_point(35.0, 139.0, 500.0, 90.0, -45.0, ConstantElevation(0.0),
                       cfg=cfg)
    assert isinstance(r, ShotPoint) and r.quality == "poor"


def test_geoid_correction_shifts_the_result():
    """楕円体高を渡す機材向けに、ジオイド高の補正が効くこと."""
    base = shooting_point(35.0, 139.0, 536.0, 90.0, -45.0, ConstantElevation(0.0))
    corr = shooting_point(35.0, 139.0, 536.0, 90.0, -45.0, ConstantElevation(0.0),
                          cfg=ShotConfig(geoid_height_m=36.0))
    assert isinstance(base, ShotPoint) and isinstance(corr, ShotPoint)
    assert corr.ground_range_m == pytest.approx(500.0, rel=0.02)
    assert base.ground_range_m > corr.ground_range_m


def test_end_to_end_from_packet_to_shot_point():
    """電文 → 解析 → 撮影地点、までつながること."""
    pkt = parse(make_mod(lat=35.70, lon=139.70, alt=800,
                         g_head=180.0, g_pitch=-40.0, head_fom=1.5))
    r = shooting_point(pkt.lat, pkt.lon, pkt.alt_m,
                       pkt.gimbal_heading, pkt.gimbal_pitch,
                       ConstantElevation(0.0), head_fom=pkt.head_fom)
    assert isinstance(r, ShotPoint)
    assert r.lat < pkt.lat                    # 真南を向いている
    assert r.ground_range_m == pytest.approx(800.0 / math.tan(math.radians(40.0)),
                                             rel=0.02)


# ---------------- UART(8ビット対応) ----------------


def _bits_for(byte: int, data_bits: int, parity: str) -> list[int]:
    """1文字ぶんのUARTビット列を作る(LSBファースト)."""
    bits = [0]                                     # スタート
    bits += [(byte >> i) & 1 for i in range(data_bits)]
    if parity != "none":
        ones = bin(byte & ((1 << data_bits) - 1)).count("1") & 1
        bits.append(ones ^ 1 if parity == "odd" else ones)
    bits.append(1)                                 # ストップ
    return bits


@pytest.mark.parametrize("data_bits,parity", [
    (7, "even"), (8, "none"), (8, "even"), (8, "odd"),
])
def test_uart_round_trips_each_framing(data_bits, parity):
    from nnn_decoder.uart import UartDecoder
    hi = (1 << data_bits) - 1
    values = [0x00, 0x3A, 0x4D, 0x55, hi]
    bits = []
    for v in values:
        bits += _bits_for(v, data_bits, parity)
    d = UartDecoder(data_bits=data_bits, parity=parity)
    got = [b.value for b in d.process([1] * 12 + bits)]
    assert got == values


def test_uart_8bit_carries_bcd_values_that_7bit_cannot():
    """BCDの 0x99 は7bitでは運べず、8bitなら運べること.

    コスミックのマップ通信データはBCDなので8bitが要る。
    """
    from nnn_decoder.uart import UartDecoder
    bits = _bits_for(0x99, 8, "none")
    assert [b.value for b in UartDecoder(8, "none").process([1] * 12 + bits)] \
        == [0x99]
    assert 0x99 > 0x7F                 # 7bitの範囲を超えている


def test_uart_default_is_unchanged_for_nnn():
    """既定は従来どおり 7bit+偶数パリティであること(NNN側に影響しない)."""
    import inspect
    from nnn_decoder.uart import UartDecoder
    sig = inspect.signature(UartDecoder.__init__)
    assert sig.parameters["data_bits"].default == 7
    assert sig.parameters["parity"].default == "even"
    assert UartDecoder().char_bits == 10
