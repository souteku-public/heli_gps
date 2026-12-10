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


# ---------------- 250mメッシュ標高(国土数値情報 G04-d) ----------------


def _dbf(rows: list[tuple[str, str]]) -> bytes:
    """G04-d と同じ項目構成の最小DBFを作る(試験用)."""
    import struct
    fields = [("G04d_001", 10)] + [(f"G04d_{i:03d}", 7) for i in range(2, 11)]
    rlen = 1 + sum(ln for _n, ln in fields)
    hlen = 32 + 32 * len(fields) + 1
    head = bytearray(32)
    head[0] = 3
    head[4:12] = struct.pack("<IHH", len(rows), hlen, rlen)
    body = bytearray()
    for name, ln in fields:
        fd = bytearray(32)
        fd[0:len(name)] = name.encode()
        fd[11] = ord("C")
        fd[16] = ln
        body += fd
    body += b"\x0d"
    for code, elev in rows:
        rec = b" " + code.encode().ljust(10) + elev.encode().ljust(7)
        body += rec.ljust(rlen, b" ")
    return bytes(head) + bytes(body)


def _g04d_zip(path, mesh1: int, value_of) -> None:
    """1次メッシュ1枚ぶんの G04-d ZIP を作る。value_of(行, 列) → 標高 or None."""
    import zipfile
    rows = []
    for r2 in range(8):
        for c2 in range(8):
            for r3 in range(0, 10, 3):          # 全セルは重いので間引く
                for c3 in range(0, 10, 3):
                    for d4 in (1, 2, 3, 4):
                        for d5 in (1, 2, 3, 4):
                            code = f"{mesh1:04d}{r2}{c2}{r3}{c3}{d4}{d5}"
                            from cosmic_decoder.dem import mesh5_cell
                            _m, r, c = mesh5_cell(code)
                            v = value_of(r, c)
                            rows.append((code, "unknown" if v is None else f"{v:.1f}"))
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(f"G04-d-11_{mesh1:04d}-jgd_ElevationAndSlopeAngleFifthMesh.dbf",
                   _dbf(rows))


def test_mesh5_code_decodes_to_the_right_cell():
    """5次メッシュコードの行・列が標準地域メッシュの定義どおりであること."""
    from cosmic_decoder.dem import mesh1_of, mesh1_origin, mesh5_cell
    assert mesh5_cell("5339000011") == (5339, 0, 0)        # 南西の隅
    assert mesh5_cell("5339000012") == (5339, 0, 1)        # 5次: 2=南東
    assert mesh5_cell("5339000013") == (5339, 1, 0)        # 5次: 3=北西
    assert mesh5_cell("5339000021") == (5339, 0, 2)        # 4次: 2=南東
    assert mesh5_cell("5339779944") == (5339, 319, 319)    # 北東の隅
    # 東京駅(35.681, 139.767)は1次メッシュ5339、3次メッシュ53394611
    assert mesh1_of(35.681, 139.767) == 5339
    lat0, lon0 = mesh1_origin(5339)
    assert lat0 == pytest.approx(35.0 + 20.0 / 60.0) and lon0 == 139.0
    _m, r, c = mesh5_cell("5339461111")
    assert lat0 + r * 7.5 / 3600 <= 35.681 < lat0 + (r + 4) * 7.5 / 3600
    assert lon0 + c * 11.25 / 3600 <= 139.767 < lon0 + (c + 4) * 11.25 / 3600
    with pytest.raises(ValueError):
        mesh5_cell("5339000015")                           # 5次は1〜4


def test_build_dem_converts_g04d_zip_and_lookup_matches(tmp_path):
    """G04-d の ZIP → タイル → 標高の参照、まで通ること."""
    from cosmic_decoder import MeshElevation
    from cosmic_decoder.build_dem import main
    from cosmic_decoder.dem import MESH5_LAT_STEP, MESH5_LON_STEP, mesh1_origin
    src, out = tmp_path / "src", tmp_path / "dem"
    src.mkdir()
    _g04d_zip(src / "G04-d-11_5339-jgd_GML.zip", 5339,
              lambda r, c: None if (r, c) == (0, 0) else 100.0 + r)
    assert main(["--from-zip", str(src), "--out", str(out)]) == 0
    dem = MeshElevation(str(out))
    assert dem.available()
    lat0, lon0 = mesh1_origin(5339)
    # 行12のセル中心(列は同じ値が並ぶので補間しても行で決まる)
    la = lat0 + (12 + 0.5) * MESH5_LAT_STEP
    lo = lon0 + (40 + 0.5) * MESH5_LON_STEP
    assert dem.elevation(la, lo) == pytest.approx(112.0, abs=0.01)
    # "unknown" のセルは海面(0m)として扱う
    assert dem.elevation(lat0 + 0.5 * MESH5_LAT_STEP,
                         lon0 + 0.5 * MESH5_LON_STEP) == pytest.approx(0.0, abs=60)


def test_missing_tile_is_reported_not_assumed_sea(tmp_path):
    """用意していない範囲は None(=分からない)を返し、海と決めつけないこと."""
    from cosmic_decoder import MeshElevation
    from cosmic_decoder.build_dem import main
    from cosmic_decoder.dem import sea_marker_path
    src, out = tmp_path / "src", tmp_path / "dem"
    src.mkdir()
    _g04d_zip(src / "G04-d-11_5339-jgd_GML.zip", 5339, lambda r, c: 500.0)
    main(["--from-zip", str(src), "--out", str(out)])
    dem = MeshElevation(str(out))
    assert dem.elevation(36.2, 138.5) is None              # 5438 は未取得
    # 陸の無いメッシュとして記録されていれば海面(0m)
    open(sea_marker_path(str(out), 5438), "w").close()
    assert MeshElevation(str(out)).elevation(36.2, 138.5) == 0.0


def test_shot_point_is_marked_poor_without_elevation_data(tmp_path):
    """標高タイルの無い範囲で計算した撮影地点は good にしないこと."""
    from cosmic_decoder import MeshElevation
    dem = MeshElevation(str(tmp_path))                     # タイル無し
    r = shooting_point(36.2, 138.5, 2000.0, 90.0, -45.0, dem)
    assert isinstance(r, ShotPoint)
    assert r.quality == "poor" and "標高データ" in r.reason


def test_dem_tiles_are_not_tracked_by_git():
    """標高タイルは同梱・再配布しない(各局が自分で取得する)方針であること."""
    import pathlib as _p
    root = _p.Path(__file__).resolve().parent.parent
    ig = (root / ".gitignore").read_text(encoding="utf-8")
    assert "dem/" in ig and "dem_src/" in ig


# ---------------- 実音声からの判別(probe) ----------------


def _mod_audio(framing=("8N1", 8, "none"), n=12, fs=48000, tones=(1200.0, 1800.0),
               alt=537, speed_zero=False, gap_bits=40):
    """:MOD 電文を n 回くり返した音声を作る(指定の調歩同期・トーンで)."""
    from nnn_decoder.modulator import msk_modulate
    _name, nb, par = framing
    bits = [1] * 200
    for k in range(n):
        pkt = make_mod(lat=35.60 + k * 1e-4, lon=139.70, alt=alt,
                       g_head=120.0, g_pitch=-40.0)
        if speed_zero:                       # 機体速度(+26, 2バイト)を0に
            pkt = pkt[:26] + b"\x00\x00" + pkt[28:]
        for b in pkt:
            bits += _bits_for(b, nb, par)
        bits += [1] * gap_bits
    bits += [1] * 200
    return msk_modulate(bits, fs, 1200, f_mark=tones[0], f_space=tones[1])


@pytest.mark.parametrize("framing", [("8N1", 8, "none"), ("8E1", 8, "even"),
                                     ("8O1", 8, "odd")])
def test_probe_identifies_the_uart_framing(framing):
    """実音声から調歩同期の構成を言い当てること."""
    from cosmic_decoder.probe import run_trials
    x = _mod_audio(framing)
    best = run_trials(x, 48000.0)[0]
    assert best.framing == framing[0]
    assert not best.invert and not best.msb_first
    assert len(best.packets) >= 10
    assert best.packets[0][1].alt_m == 537


def test_probe_identifies_tones_and_polarity():
    """トーン周波数が違う場合・極性が逆の場合も見分けること."""
    from cosmic_decoder.probe import run_trials
    best = run_trials(_mod_audio(tones=(1300.0, 2100.0)), 48000.0)[0]
    assert "V.23" in best.tones and not best.invert
    best = run_trials(_mod_audio(tones=(1800.0, 1200.0)), 48000.0)[0]
    assert "1200/1800" in best.tones and best.invert


def test_probe_reports_nothing_for_noise():
    from cosmic_decoder.probe import report, run_trials
    rng = np.random.default_rng(1)
    x = rng.normal(0, 0.1, 48000 * 2)
    lines = []
    assert report(x, 48000.0, run_trials(x, 48000.0), out=lines.append) is None
    assert any("読めませんでした" in ln for ln in lines)


def test_judge_altitude():
    from cosmic_decoder.probe import judge_altitude
    assert judge_altitude([1.0, -2.0, 3.0, 0.5])[0] == "標高"
    assert judge_altitude([36.0, 38.5, 37.0, 35.0])[0] == "楕円体高"
    assert judge_altitude([5.0])[0] == "不明"                   # 件数不足
    assert judge_altitude([0.0, 80.0, -60.0, 30.0])[0] == "不明"  # ばらつき過大
    assert judge_altitude([17.0, 18.0, 16.5])[0] == "不明"       # どちらとも言えない


def test_probe_judges_altitude_on_the_ground_with_dem():
    """地上区間と地面の標高の突き合わせで、楕円体高を見抜けること."""
    from cosmic_decoder.probe import report, run_trials
    x = _mod_audio(alt=42, speed_zero=True)            # 地上・高度42m
    lines = []
    report(x, 48000.0, run_trials(x, 48000.0), dem=ConstantElevation(5.0),
           out=lines.append)                           # 地面は標高5m → 差+37m
    text = "\n".join(lines)
    assert "【8N1】" in text
    assert "地上区間" in text and "【楕円体高】" in text


def test_probe_cli_end_to_end_with_nnn_cross_check(tmp_path, capsys):
    """8ch WAV(ch3=NNN, ch4=マップ)を読み、NNN高度との比較まで行えること."""
    import wave
    from cosmic_decoder.probe import main
    from nnn_decoder.modulator import encode_position_to_audio
    fs = 48000
    cos = _mod_audio(alt=537, n=30)
    one = encode_position_to_audio(fs, alt_m=500)      # NNN は標高500m
    nnn = np.tile(one, int(len(cos) / len(one)) + 1)[:len(cos)]
    pcm = np.zeros((len(cos), 8), dtype=np.int16)
    pcm[:, 2] = (nnn * 32767).astype(np.int16)
    pcm[:, 3] = (cos * 32767).astype(np.int16)
    p = tmp_path / "rec.wav"
    with wave.open(str(p), "wb") as w:
        w.setnchannels(8); w.setsampwidth(2); w.setframerate(fs)
        w.writeframes(pcm.tobytes())
    assert main([str(p), "--channel", "4", "--nnn-channel", "3",
                 "--dem", str(tmp_path / "nodem")]) == 0
    out = capsys.readouterr().out
    assert "【8N1】" in out
    assert "NNN(GPS受信機)の高度との比較: 【楕円体高】" in out


# ---------------- SDI取り込みからの確認(probe_live) ----------------


def _interleaved(n_ch=8, mod_ch=4, nnn_ch=3, framing=("8E1", 8, "even"), alt=537):
    """ch(mod_ch)にマップ通信データ、ch(nnn_ch)にNNNを載せた多チャンネル音声."""
    from nnn_decoder.modulator import encode_position_to_audio
    cos = _mod_audio(framing, n=30, alt=alt)
    one = encode_position_to_audio(48000, alt_m=500)
    nnn = np.tile(one, int(len(cos) / len(one)) + 1)[:len(cos)]
    m = np.zeros((len(cos), n_ch))
    m[:, mod_ch - 1] = cos
    m[:, nnn_ch - 1] = nnn
    return m


def _feed(probe, m, block=4800):
    for i in range(0, len(m), block):
        probe.on_audio(m[i:i + block].reshape(-1), m.shape[1])


def test_live_probe_reaches_both_verdicts_from_streamed_audio():
    """取り込み音声を流し込むだけで、調歩同期と高度の基準が判定されること."""
    from cosmic_decoder.probe_live import LiveProbe, headline
    probe = LiveProbe(48000.0, channel=4, nnn_channel=3)
    _feed(probe, _interleaved())
    snap = probe.snapshot()
    assert snap["framing"] == "8E1" and snap["sure"]
    assert snap["altitude"] == "楕円体高"          # 537m vs NNN 500m
    assert snap["levels"][3] > 0.1 and snap["levels"][0] == 0.0
    a, b = headline(snap)
    assert "8E1" in a and "確定" in a and "楕円体高" in b


def test_live_probe_wrong_channel_then_switching_recovers():
    """チャンネルが違えば読めず、切り替えると最初からやり直して読めること."""
    from cosmic_decoder.probe_live import LiveProbe, headline
    m = _interleaved(mod_ch=6)
    probe = LiveProbe(48000.0, channel=4, nnn_channel=0)
    _feed(probe, m)
    snap = probe.snapshot()
    assert snap["framing"] is None
    assert "判定中" in headline(snap)[0] and "未判定" in headline(snap)[1]
    probe.set_channels(6, 0)
    assert probe.snapshot()["duration"] == 0.0     # やり直しになっている
    _feed(probe, m)
    assert probe.snapshot()["framing"] == "8E1"


def test_live_probe_saves_a_result_file(tmp_path):
    from cosmic_decoder.probe_live import LiveProbe, save_result
    probe = LiveProbe(48000.0, 4, 3)
    _feed(probe, _interleaved(framing=("8N1", 8, "none"), alt=500))
    path = save_result(probe.snapshot(), "マップ ch4 / NNN ch3", str(tmp_path))
    text = open(path, encoding="utf-8").read()
    assert "伝送方式:  調歩同期 8N1" in text and "高度の基準:  標高" in text
    assert "■ 読めた電文の内容" in text


def test_live_probe_never_builds_an_sdi_output():
    """確認ツールはSDI出力を行わないこと(REF不要で安全に使えるため)."""
    from types import SimpleNamespace
    from gst_heli import gst_subprocess as gs
    from cosmic_decoder.probe_live import LiveProbe, start_capture
    made = {}

    class FakeBridge(gs.GstSubprocessBridge):
        def start(self):
            made["cmd"] = " ".join(self._build_cmd())

    orig = gs.GstSubprocessBridge
    gs.GstSubprocessBridge = FakeBridge
    try:
        args = SimpleNamespace(in_device=0, channels=8, vconnection="sdi",
                               vmode="1080i5994", audio_port=5001,
                               gst_bin="gst-launch-1.0")
        start_capture(LiveProbe(), args, lambda s: None)
    finally:
        gs.GstSubprocessBridge = orig
    assert "decklinkaudiosrc" in made["cmd"] and "channels=8" in made["cmd"]
    assert "decklinkvideosink" not in made["cmd"]
    assert "decklinkaudiosink" not in made["cmd"]


# ---------------- 読めないときの診断 ----------------


def _report_text(x):
    from cosmic_decoder.probe import report, run_trials
    tr = run_trials(x, 48000.0)
    lines = []
    report(x, 48000.0, tr, out=lines.append,
           bits_total=tr[0].bits_total, bits_flips=tr[0].bits_flips)
    return "\n".join(lines)


def test_alternating_idle_pattern_is_recognised():
    """1010…の空送りだけの信号を、データ無しと見抜くこと.

    実機で「強い周波数成分 1500 / 2098 / 902Hz・電文0件」という結果が出た。
    MSK 1200/1800Hz で 1010… を送るとちょうどこの3本になる。
    """
    from cosmic_decoder.probe import dominant_tones
    from nnn_decoder.modulator import msk_modulate
    x = msk_modulate([1, 0] * 6000, 48000, 1200) * 0.3
    tones = sorted(round(f, -2) for f in dominant_tones(x, 48000.0))
    assert tones == [900, 1500, 2100]
    text = _report_text(x)
    assert "1010" in text and "データが載っていない" in text
    assert "55h=100%" in text
    assert '":MOD" 0 回' in text


def test_frames_with_unexpected_length_are_shown_in_hex():
    """目印はあるのに長さが仕様書と違う電文は、実物を16進で示すこと."""
    from nnn_decoder.modulator import msk_modulate
    bits = [1] * 200
    for _ in range(8):
        good = make_mod()
        odd = good[:50] + b"\x12\x34\x56\x78" + good[50:]     # 56バイトの電文
        for b in odd:
            bits += _bits_for(b, 8, "none")
        bits += [1] * 40
    text = _report_text(msk_modulate(bits, 48000, 1200))
    assert "目印は見つかっています" in text
    assert "3A 4D 4F 44" in text                               # ":MOD" の16進
    assert "最多 56 バイト" in text


def test_live_probe_saves_recent_audio(tmp_path):
    import wave
    from cosmic_decoder.probe_live import LiveProbe
    probe = LiveProbe(48000.0, 4, 0)
    with pytest.raises(OSError):
        probe.save_audio(str(tmp_path))                        # まだ音声なし
    m = np.zeros((48000 * 2, 8))
    m[:, 3] = 0.25
    for _ in range(20):                                        # 40秒ぶん流す
        _feed(probe, m)
    path = probe.save_audio(str(tmp_path))
    with wave.open(path) as w:
        assert w.getnchannels() == 1 and w.getframerate() == 48000
        secs = w.getnframes() / 48000
        data = np.frombuffer(w.readframes(100), "<i2")
    assert 29.0 <= secs <= 31.0                                # 直近30秒だけ
    assert abs(int(data[0]) - int(0.25 * 32767)) <= 1


# ---------------- HDLC(AX.25)・NRZI : 実機で確認した伝送方式 ----------------


def _hdlc_audio(n=12, alt=537, level0=1, speed_zero=False, with_crlf=False,
                gap_s=0.5, fs=48000):
    """実機と同じ形(バースト送出・HDLC/NRZI・AX.25 UI)の音声を作る."""
    from cosmic_decoder.hdlc import ax25_ui, encode_frame
    from nnn_decoder.modulator import msk_modulate
    parts = [np.zeros(int(fs * 0.2))]
    level = level0
    for k in range(n):
        pkt = make_mod(lat=35.20 + k * 1e-4, lon=139.03, alt=alt,
                       g_head=108.2, g_pitch=-71.5, head_fom=0.11, station=1)
        if speed_zero:
            pkt = pkt[:26] + b"\x00\x00" + pkt[28:]
        info = pkt if with_crlf else pkt[:-2]          # 実機は CR LF なし
        lv = encode_frame(ax25_ui("CQ", "TEST", info), level=level)
        level = lv[-1] ^ (k & 1)                       # バーストごとに極性が変わりうる
        parts.append(msk_modulate(lv, fs, 1200) * 0.3)
        parts.append(np.zeros(int(fs * gap_s)))        # 搬送波断
    return np.concatenate(parts)


def test_crc_x25_known_value():
    from cosmic_decoder.hdlc import crc_x25
    assert crc_x25(b"123456789") == 0x906E            # CRC-16/X.25 の検査値


def test_hdlc_round_trip_with_bit_stuffing_and_either_polarity():
    """1が続くデータ(スタッフィングが入る)でも、極性が逆でも復号できること."""
    from cosmic_decoder.hdlc import HdlcDecoder, encode_frame
    body = bytes([0xFF, 0xFF, 0x7E, 0x00, 0x3A, 0xFF, 0x7D, 0x55]) * 3
    for level in (0, 1):
        d = HdlcDecoder()
        assert d.process(encode_frame(body, level=level)) == [body]
        assert d.frames_ok == 1 and d.frames_bad == 0


def test_hdlc_drops_frames_with_bad_fcs():
    from cosmic_decoder.hdlc import HdlcDecoder, encode_frame
    lv = encode_frame(b"\x01\x02\x03\x04\x05\x06\x07\x08")
    lv[70] ^= 1                                        # 1ビット壊す
    d = HdlcDecoder()
    assert d.process(lv) == []
    assert d.frames_ok == 0


def test_ax25_addresses_are_decoded():
    from cosmic_decoder.hdlc import ax25_ui, parse_ax25
    ax = parse_ax25(ax25_ui("CQ", "TEST", b":MODxyz"))
    assert ax is not None
    assert (ax.dest, ax.source, ax.control, ax.pid) == ("CQ", "TEST", 0x03, 0xF0)
    assert ax.info == b":MODxyz"


def test_parse_info_accepts_frames_without_crlf():
    """情報部は CR LF なし(実機)でも、あり(仕様書どおり)でも読めること."""
    from cosmic_decoder.packet import parse_info
    pkt = make_mod(lat=35.2056, lon=139.0312, alt=1296)
    assert parse_info(pkt[:-2]).alt_m == 1296
    assert parse_info(pkt).alt_m == 1296
    with pytest.raises(ValueError):
        parse_info(b"\x00" * 50)


def test_map_pipeline_decodes_bursty_hdlc_audio():
    """本番用デコーダが、バースト送出の音声から全フレームを読めること."""
    from cosmic_decoder.pipeline import MapPipeline
    x = _hdlc_audio(n=12)
    p = MapPipeline(48000.0)
    got = []
    for i in range(0, len(x), 4800):
        got += p.process(x[i:i + 4800])
    assert len(got) == 12 and p.stats["frames_bad_fcs"] == 0
    assert got[0].station == "NTV(JA04YP)" and got[0].alt_m == 537
    assert got[0].gimbal_pitch == pytest.approx(-71.5)
    assert (p.source, p.dest) == ("TEST", "CQ")


def test_probe_identifies_hdlc_not_async():
    """確認ツールが HDLC を見分け、調歩同期と取り違えないこと."""
    from cosmic_decoder.probe import framing_verdict, report, run_trials
    x = _hdlc_audio(n=25)
    tr = run_trials(x, 48000.0)
    best, sure = framing_verdict(tr)
    assert best.framing == "HDLC" and sure and len(best.packets) == 25
    lines = []
    report(x, 48000.0, tr, out=lines.append)
    text = "\n".join(lines)
    assert "【HDLC(AX.25)・NRZI】" in text and "調歩同期(スタート/ストップビット)ではなく" in text


def test_live_probe_headline_for_hdlc_with_ground_altitude():
    from cosmic_decoder.probe_live import LiveProbe, headline
    x = _hdlc_audio(n=25, alt=42, speed_zero=True)
    m = np.zeros((len(x), 8))
    m[:, 3] = x
    probe = LiveProbe(48000.0, 4, 0, dem=ConstantElevation(40.0))
    _feed(probe, m)
    snap = probe.snapshot()
    a, b = headline(snap)
    assert "HDLC(AX.25)・NRZI" in a and "確定" in a
    assert "標高" in b                                  # 42m と地面40m → 標高


# ---------------- 標高データの取得(build_dem.bat の対話) ----------------


def _fake_site(monkeypatch, tmp_path, avail, fetched):
    """配布元への通信を差し替える(テストはネットワークに出ない)."""
    from cosmic_decoder import build_dem

    def fake_download(mesh1, src, out, log=print):
        fetched.append(mesh1)
        z = tmp_path / f"G04-d-11_{mesh1:04d}-jgd_GML.zip"
        _g04d_zip(z, mesh1, lambda r, c: 100.0)
        return str(z)

    monkeypatch.setattr(build_dem, "available_meshes", lambda: avail)
    monkeypatch.setattr(build_dem, "download", fake_download)
    monkeypatch.setattr(build_dem.time, "sleep", lambda s: None)
    return build_dem


def test_build_dem_menu_downloads_only_existing_meshes(monkeypatch, tmp_path):
    """地域を選ぶと、その範囲のうち配布元にあるメッシュだけを取得すること."""
    fetched = []
    bd = _fake_site(monkeypatch, tmp_path, {5339, 5340, 6441}, fetched)
    answers = iter(["1", "y"])                       # 関東・甲信越 → 同意
    lines = []
    rc = bd.interactive(str(tmp_path / "src"), str(tmp_path / "dem"),
                        ask=lambda q: next(answers), log=lines.append)
    assert rc == 0
    assert fetched == [5339, 5340]                   # 北海道の 6441 は対象外
    from cosmic_decoder import MeshElevation
    assert MeshElevation(str(tmp_path / "dem")).elevation(35.7, 139.7) is not None
    text = "\n".join(lines)
    assert "利用規約" in text and "2 枚" in text


def test_build_dem_menu_requires_consent(monkeypatch, tmp_path):
    fetched = []
    bd = _fake_site(monkeypatch, tmp_path, {5339}, fetched)
    answers = iter(["1", "n"])
    assert bd.interactive(str(tmp_path / "s"), str(tmp_path / "d"),
                          ask=lambda q: next(answers), log=lambda s: None) == 1
    assert fetched == []                             # 同意が無ければ取得しない


def test_build_dem_menu_explains_offline_procedure(monkeypatch, tmp_path):
    """配布元に繋がらないとき、別のPCで取得して置く手順を案内すること."""
    bd = _fake_site(monkeypatch, tmp_path, None, [])
    lines = []
    answers = iter(["1"])
    rc = bd.interactive(str(tmp_path / "s"), str(tmp_path / "d"),
                        ask=lambda q: next(answers), log=lines.append)
    assert rc == 1
    text = "\n".join(lines)
    assert "接続できません" in text and "別のPC" in text and "KsjTmplt-G04-d" in text


def test_build_dem_auto_converts_hand_placed_zips(tmp_path):
    """dem_src に ZIP を手で置いた場合(オフラインのPC)は、そのまま変換すること."""
    from cosmic_decoder import MeshElevation
    from cosmic_decoder.build_dem import main
    src, out = tmp_path / "dem_src", tmp_path / "dem"
    src.mkdir()
    _g04d_zip(src / "G04-d-11_5339-jgd_GML.zip", 5339, lambda r, c: 50.0)
    assert main(["--auto", "--src", str(src), "--out", str(out)]) == 0
    assert MeshElevation(str(out)).available()


def test_build_dem_bat_runs_the_guided_mode():
    import pathlib as _p
    t = (_p.Path(__file__).resolve().parent.parent / "build_dem.bat").read_text(
        encoding="utf-8")
    assert "cosmic_decoder.build_dem --auto" in t
