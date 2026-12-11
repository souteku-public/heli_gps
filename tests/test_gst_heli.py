"""GStreamer版アプリの中核(描画・復調→文字列)の試験.

GStreamer本体(gi)には依存しない部分だけを検証する。
"""

import numpy as np
import pytest

from gst_heli.decoder_core import HeliConfig, HeliDecoder
from gst_heli.renderer import SuperRenderer, SuperStyle
from nnn_decoder.modulator import encode_position_to_audio


def test_renderer_shape_and_alpha():
    r = SuperRenderer(1920, 1080, SuperStyle(font_size=80))
    rgba = r.render("千葉県千葉市上空")
    assert rgba.shape == (1080, 1920, 4)
    assert rgba.dtype == np.uint8
    assert rgba[:, :, 3].max() == 255      # 文字部分は不透明
    assert rgba[0, 0, 3] == 0              # 隅は透過(=Key)

    # 空文字は完全透過
    empty = r.render("")
    assert empty[:, :, 3].max() == 0


def test_decoder_core_end_to_end():
    fs = 48000
    cfg = HeliConfig(fs=fs, baud=1200, channel=0, geo_mode="offline",
                     addr_level="muni", text_format="{address}上空")
    dec = HeliDecoder(cfg)
    try:
        audio = encode_position_to_audio(
            fs, baud=1200, lat_dms="354027", lon_dms="1394510", alt_m=500)
        for i in range(0, len(audio), 800):
            dec.feed(audio[i:i + 800])
        # 少し待って住所解決(オフラインなので即時のはず)
        import time
        for _ in range(20):
            if dec.status()["address"]:
                break
            time.sleep(0.05)
        st = dec.status()
        assert st["receiving"] is True
        assert st["lat"] is not None
        text = dec.current_text()
        assert text.endswith("上空")
        # 既定は接尾辞を省いた短縮形(例「東京・千代田上空」)。
        # 区切りの「・」が入り、都道府県の接尾辞は落ちている。
        assert "・" in text
        assert not any(f"{suf}・" in text for suf in ("都", "道", "府", "県"))
    finally:
        dec.close()


def test_decoder_core_format_altitude():
    """{alt} は機体の高度をフィートで、{alt_m} はメートルで差し込む."""
    fs = 48000
    cfg = HeliConfig(fs=fs, channel=0, text_format="{address} 高度{alt}ft({alt_m}m)")
    dec = HeliDecoder(cfg)
    try:
        audio = encode_position_to_audio(fs, lat_dms="354027", lon_dms="1394510", alt_m=620)
        for i in range(0, len(audio), 800):
            dec.feed(audio[i:i + 800])
        import time
        time.sleep(0.3)
        assert "高度2034ft(620m)" in dec.current_text()     # 620 / 0.3048 = 2034.1
    finally:
        dec.close()


def test_manual_place_name_in_the_3ch_app():
    """音声3ch版でも、地名の手入力が自動の住所より優先して出ること."""
    fs = 48000
    cfg = HeliConfig(fs=fs, channel=0)
    dec = HeliDecoder(cfg)
    try:
        assert dec.current_text() == "", "受信前は何も出ない"
        cfg.manual_text = "東京湾アクアライン"
        assert dec.current_text() == "", "優先のチェックが入るまでは出さない"
        cfg.manual_on = True
        assert dec.current_text() == "東京湾アクアライン", "受信していなくても出す"
        assert dec.status()["manual"] is True
        audio = encode_position_to_audio(fs, lat_dms="354027", lon_dms="1394510", alt_m=620)
        for i in range(0, len(audio), 800):
            dec.feed(audio[i:i + 800])
        import time
        time.sleep(0.3)
        assert dec.current_text() == "東京湾アクアライン", "受信中でも手入力が優先"
        cfg.manual_text = ""
        assert dec.current_text().endswith("上空"), "空の手入力ではスーパーを消さない"
        cfg.manual_text, cfg.manual_on = "東京湾アクアライン", False
        assert dec.current_text().endswith("上空")
        assert dec.status()["manual"] is False
    finally:
        dec.close()


def test_3ch_osc_control_accepts_the_manual_text():
    from gst_heli.app import OscControl
    from gst_heli.renderer import SuperStyle
    cfg = HeliConfig()
    ctl = OscControl(cfg, SuperStyle(), port=0)
    try:
        ctl._apply("Manualtext", "羽田空港")
        ctl._apply("Manualon", 1)
        assert (cfg.manual_text, cfg.manual_on) == ("羽田空港", True)
        ctl._apply("Manualon", "0")
        assert cfg.manual_on is False
    finally:
        ctl.close()


def test_offshore_label_only_from_one_kilometre_off_the_coast():
    """「沖」は陸(海岸線)から1km以上離れてから。境目では行ったり来たりしない."""
    import math
    from nnn_decoder.geocode import OfflineMuniLookup, ReverseGeocoder
    assert HeliConfig().offshore_min_m == 1000.0
    lk = OfflineMuniLookup()
    lat, lon = 35.55, 140.40                       # 九十九里浜(山武市)から東へ
    while lk.lookup_cd(lat, lon) is not None:
        lon += 0.0005
    kx = 111320 * math.cos(math.radians(lat))

    def at(dist_from_shore_m):                    # 海岸線からの(直角方向の)距離
        lo = lon
        while lk.nearest(lat, lo)[1] < dist_from_shore_m:
            lo += 10 / kx
        return lo

    g = ReverseGeocoder(min_interval_s=0, min_move_m=0)
    a = g.lookup(lat, at(500), force=True)
    assert a.offshore is False and a.text("muni") == "千葉県山武市"
    a = g.lookup(lat, at(1020), force=True)
    assert a.offshore is True and a.text("muni") == "千葉県山武市沖"
    a = g.lookup(lat, at(900), force=True)
    assert a.offshore is True, "一度沖になったら 800m まで戻さない"
    a = g.lookup(lat, at(780), force=True)
    assert a.offshore is False
    a = g.lookup(lat, at(950), force=True)
    assert a.offshore is False, "1km に戻るまでは沖を付けない"
    # 陸の上はもちろん沖ではない
    assert g.lookup(35.55, 140.40, force=True).offshore is False


def test_distance_to_the_coast_uses_the_edges_not_just_the_corners():
    """境界の頂点の間隔が広くても、辺までの距離で測ること."""
    from nnn_decoder.geocode import OfflineMuniLookup
    ring = ([139.0, 139.1, 139.1, 139.0, 139.0], [35.0, 35.0, 35.1, 35.1, 35.0])
    d = OfflineMuniLookup._min_dist_m_to_rings(139.05, 34.99, [ring])
    assert d == pytest.approx(1105, abs=5)               # 南の辺まで 0.01度 ≒ 1.1km
