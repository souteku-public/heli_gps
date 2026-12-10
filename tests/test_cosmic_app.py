"""音声4ch(マップ通信データ)用アプリのテスト.

3ch(NNN)用とは別アプリであること、撮影地点の採否と退避、手入力、
起動バッチ(V/K出し・バーンイン)の配線を確かめる。
"""

from __future__ import annotations

import pathlib
import time
from types import SimpleNamespace

import numpy as np
import pytest

from cosmic_decoder import ConstantElevation, MeshElevation
from cosmic_heli.decoder_core import CosmicConfig, CosmicDecoder
from test_cosmic import _hdlc_audio

ROOT = pathlib.Path(__file__).resolve().parent.parent


class FakeGeo:
    """住所検索の代役。渡された位置を記録し、決まった住所を返す."""

    def __init__(self, offshore=False):
        self.submitted: list[tuple[float, float]] = []
        self.current = None
        self._offshore = offshore

    def submit(self, lat, lon):
        self.submitted.append((lat, lon))
        self.current = SimpleNamespace(
            text=lambda *a, **k: "神奈川・箱根町", offshore=self._offshore)

    def close(self):
        pass


def _decoder(dem=None, **cfg):
    d = CosmicDecoder(CosmicConfig(fs=48000.0, **cfg),
                      dem if dem is not None else ConstantElevation(0.0))
    d._geo.close()
    d._geo = FakeGeo()
    return d


def _run(d, **audio):
    x = _hdlc_audio(n=4, **audio)
    for i in range(0, len(x), 4800):
        d.feed(x[i:i + 4800])
    return d


# ---------------- 出す位置の決め方 ----------------


def test_shows_the_shooting_point_not_the_aircraft_position():
    """既定では、機体の真下ではなく撮影地点の住所を引くこと."""
    d = _run(_decoder())
    assert d.packets_ok == 4
    lat, lon = d._geo.submitted[-1]
    pkt = d._last_pkt
    assert (lat, lon) != (pkt.lat, pkt.lon)
    # 俯角71.5°・方位108°(東南東)なので、撮影地点は機体より東・やや南
    assert lon > pkt.lon and lat < pkt.lat
    assert d.status()["kind"] == "shot"
    assert d.current_text() == "神奈川・箱根町"        # 撮影地点には「上空」を付けない


def test_shot_suffix_is_applied_only_to_the_shooting_point():
    d = _run(_decoder(shot_suffix="付近"))
    assert d.current_text() == "神奈川・箱根町付近"


def test_aircraft_position_mode_uses_the_position_below_with_joukuu():
    d = _run(_decoder(position_source="aircraft"))
    pkt = d._last_pkt
    assert d._geo.submitted[-1] == (pkt.lat, pkt.lon)
    assert d.status()["kind"] == "aircraft"
    assert d.current_text() == "神奈川・箱根町上空"


@pytest.mark.parametrize("fallback,kind,text", [
    ("aircraft", "aircraft", "神奈川・箱根町上空"),
    ("blank", "none", ""),
])
def test_without_elevation_data_the_shooting_point_is_not_used(tmp_path, fallback,
                                                               kind, text):
    """標高タイルの無い範囲では撮影地点を使わず、設定どおりに退避すること.

    標高が分からないまま海面と仮定すると山間部で数百m外すため。
    """
    d = _run(_decoder(dem=MeshElevation(str(tmp_path)), shot_fallback=fallback))
    assert d.status()["kind"] == kind
    assert d.status()["shot_quality"] == "poor"
    assert d.current_text() == text
    if fallback == "aircraft":
        pkt = d._last_pkt
        assert d._geo.submitted[-1] == (pkt.lat, pkt.lon)
    else:
        assert d._geo.submitted == []


def test_hold_fallback_keeps_the_previous_address(tmp_path):
    """「直前の表示を保つ」では、新しい位置で住所を引き直さないこと."""
    d = _decoder(dem=MeshElevation(str(tmp_path)), shot_fallback="hold")
    d._geo.submit(35.0, 139.0)                 # 以前に出していた住所がある状態
    n = len(d._geo.submitted)
    _run(d)
    assert len(d._geo.submitted) == n          # 引き直していない
    assert d.status()["kind"] == "hold"
    assert d.current_text() == "神奈川・箱根町"


def test_shallow_depression_falls_back_to_the_aircraft_position():
    d = _decoder(min_depression_deg=80.0)      # 71.5°は「浅い」扱いにする
    _run(d)
    assert d.status()["kind"] == "aircraft"
    assert "俯角" in d.status()["shot_reason"]


def test_non_navigating_ins_mode_is_not_trusted():
    """INSが航法中でないとき(整列中など)はジンバル角を信用しないこと."""
    d = _decoder()
    x = _hdlc_audio(n=3)
    for i in range(0, len(x), 4800):
        d.feed(x[i:i + 4800])
    d._last_pkt.ins_mode = 4                   # Fine Align
    kind, _pos = d._choose(d._last_pkt, d._shot)
    assert kind == "aircraft"


# ---------------- 手入力 ----------------


def test_manual_text_overrides_everything_when_enabled():
    d = _run(_decoder())
    d.cfg.manual_text = "さいたまスーパーアリーナ"
    assert d.current_text() == "神奈川・箱根町"        # まだ優先していない
    d.cfg.manual_on = True
    assert d.current_text() == "さいたまスーパーアリーナ"
    assert d.status()["kind"] == "manual"
    d.cfg.manual_on = False
    assert d.current_text() == "神奈川・箱根町"


def test_manual_text_is_shown_even_without_reception():
    d = _decoder(manual_on=True, manual_text="中継準備中")
    assert d.packets_ok == 0
    assert d.current_text() == "中継準備中"


def test_empty_manual_text_does_not_blank_the_super():
    """手入力が空のまま優先にしても、自動の住所が消えないこと."""
    d = _run(_decoder(manual_on=True, manual_text=""))
    assert d.current_text() == "神奈川・箱根町"


# ---------------- 制御(OSC)と別アプリであること ----------------


def _ctrl():
    from cosmic_heli.app import CosmicOscControl
    from gst_heli.renderer import LayerSet, SuperStyle
    cfg = CosmicConfig(fs=48000.0)
    c = CosmicOscControl.__new__(CosmicOscControl)
    c.cfg, c.style = cfg, SuperStyle()
    c.layers = LayerSet(addr=c.style)
    c._color, c._stroke = {}, {}
    return c, cfg


def test_osc_control_handles_the_4ch_settings_and_the_shared_ones():
    c, cfg = _ctrl()
    c._apply("Possource", "aircraft")
    c._apply("Shotfallback", "blank")
    c._apply("Shotsuffix", "付近")
    c._apply("Manualtext", "テスト")
    c._apply("Manualon", 1)
    assert (cfg.position_source, cfg.shot_fallback, cfg.shot_suffix) == \
        ("aircraft", "blank", "付近")
    assert cfg.manual_text == "テスト" and cfg.manual_on is True
    c._apply("Shotfallback", "???")            # 不正な値は安全側へ
    assert cfg.shot_fallback == "aircraft"
    c._apply("Addrsep", "")                    # 3chと共通の設定も効く
    c._apply("Fontsize", 90)
    assert cfg.addr_sep == "" and c.style.font_size == 90


def test_4ch_app_uses_its_own_ports_channel_and_settings_file():
    """3ch用と取り違えて操作しないよう、ポートと設定ファイルが別であること."""
    import control_ui
    from cosmic_heli.app import build_parser
    from gst_heli.app import build_parser as nnn_parser
    a, n = build_parser().parse_args([]), nnn_parser().parse_args([])
    assert a.channel == 3 and n.channel == 2          # CH4 と CH3
    assert (a.ctrl_port, a.status_port) != (n.ctrl_port, n.status_port)
    p = control_ui.PROFILES
    assert (p["cosmic"]["ctrl_port"], p["cosmic"]["status_port"]) == \
        (a.ctrl_port, a.status_port)
    assert (p["nnn"]["ctrl_port"], p["nnn"]["status_port"]) == \
        (n.ctrl_port, n.status_port)
    assert p["cosmic"]["config"] != p["nnn"]["config"]
    assert p["cosmic"]["audio_ch"] == 4 and p["nnn"]["audio_ch"] == 3


def test_status_text_tells_the_operator_what_is_on_air():
    import control_ui
    f = control_ui.ControlUI._describe_shot
    assert "撮影地点を表示中" in f("shot", "good", 60.7, 29.0, "NTV(JA04YP)", "")
    assert "俯角61°" in f("shot", "good", 60.7, 29.0, "", "")
    t = f("aircraft", "poor", 60.0, -1.0, "NTV(JA04YP)",
          "標高データの無い範囲です(海面とみなして計算)。")
    assert "機体位置を表示中" in t and "標高データの無い範囲です" in t
    assert "手入力" in f("manual", "", -1.0, -1.0, "", "")


# ---------------- 送出まで通す ----------------


def test_engine_renders_the_shooting_point_text_into_the_frame():
    """4ch用の部品を差し込んだ送出エンジンが、文字の入ったフレームを作ること."""
    from cosmic_heli.app import ENGINE, build_parser
    from gst_heli.app import make_engine
    args = build_parser().parse_args(["--source", "wav", "--wav", "x.wav",
                                      "--clock", "off", "--station-text", "",
                                      "--status-port", "59312"])
    eng = make_engine(args, **ENGINE)
    d = eng["decoder"]
    assert isinstance(d, CosmicDecoder) and eng["cfg"].channel == 3
    d._dem = ConstantElevation(780.0)
    x = _hdlc_audio(n=4, alt=1296)              # 地面(780m)より上を飛ぶ
    m = np.zeros((len(x), 8))
    m[:, 3] = x                                 # 音声4chに載せる
    for i in range(0, len(m), 4800):
        d.feed_interleaved(m[i:i + 4800].reshape(-1), 8)
    for _ in range(50):                         # 住所検索は別スレッド
        if d.current_text():
            break
        time.sleep(0.1)
    assert d.current_text() == "神奈川・箱根町"
    frame = eng["current_frame"]()
    assert frame.shape == (1080, 1920, 4) and frame[..., 3].any()
    d.close()


# ---------------- 起動バッチ ----------------


@pytest.mark.parametrize("bat,mode", [("start_cosmic_gst.bat", "fillkey"),
                                      ("start_cosmic_burnin.bat", "burnin")])
def test_4ch_launchers_start_the_4ch_app_and_ui(bat, mode):
    t = (ROOT / bat).read_text(encoding="utf-8")
    assert "python -m cosmic_heli.app" in t and "gst_heli.app" not in t
    assert f"--output-mode {mode}" in t
    assert 'set "CHANNEL=3"' in t                      # 0始まりで CH4
    assert "cosmic_ui.py" in t
    assert "pythonw control_ui.py" not in t            # 3ch用UIを開かない


@pytest.mark.parametrize("bat,mode", [("start_heli_gst.bat", "fillkey"),
                                      ("start_heli_burnin.bat", "burnin")])
def test_3ch_launchers_are_unchanged(bat, mode):
    t = (ROOT / bat).read_text(encoding="utf-8")
    assert "python -m gst_heli.app" in t and "cosmic" not in t
    assert f"--output-mode {mode}" in t and 'set "CHANNEL=2"' in t
    assert "control_ui.py" in t
