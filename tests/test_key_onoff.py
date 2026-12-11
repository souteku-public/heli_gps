"""スーパー出力の ON/OFF(Key OFF)と、制御UIが1画面に収まることのテスト."""

from __future__ import annotations

import queue
import time

import numpy as np
import pytest

from cosmic_decoder import ConstantElevation
from test_cosmic import _hdlc_audio


# ---------------- 送出側 ----------------

@pytest.mark.parametrize("app", ["gst_heli.app", "cosmic_heli.app", "landmark_heli.app"])
def test_every_app_accepts_key_on_off(app):
    """3つのアプリすべてで /heli/ctrl/Keyon が効くこと(起動時は ON)."""
    import importlib
    from gst_heli.renderer import SuperStyle
    mod = importlib.import_module(app)
    args = mod.build_parser().parse_args(["--source", "wav", "--wav", "x.wav"])
    ctrl_cls = getattr(mod, "ENGINE", {}).get("ctrl_cls") or mod.OscControl
    cfg, _dec = mod.make_decoder(args) if hasattr(mod, "make_decoder") else (None, None)
    if cfg is None:
        from gst_heli.decoder_core import HeliConfig
        cfg = HeliConfig()
    assert cfg.key_on is True
    ctl = ctrl_cls(cfg, SuperStyle(), port=0)
    try:
        ctl._apply("Keyon", 0)
        assert cfg.key_on is False
        ctl._apply("Keyon", "1")
        assert cfg.key_on is True
    finally:
        ctl.close()
        if _dec is not None:
            _dec.close()


def test_key_off_sends_a_fully_transparent_frame():
    """OFF のあいだは全面透明(Key 全面OFF)。Fill/Key でもバーンインでもスーパーが消える."""
    from cosmic_heli.app import ENGINE, build_parser
    from gst_heli.app import make_engine
    args = build_parser().parse_args(["--source", "wav", "--wav", "x.wav",
                                      "--clock", "off", "--status-port", "59313"])
    eng = make_engine(args, **ENGINE)
    d = eng["decoder"]
    try:
        d._dem = ConstantElevation(780.0)
        x = _hdlc_audio(n=4, alt=1296)
        m = np.zeros((len(x), 8))
        m[:, 3] = x
        for i in range(0, len(m), 4800):
            d.feed_interleaved(m[i:i + 4800].reshape(-1), 8)
        for _ in range(50):
            if d.current_text():
                break
            time.sleep(0.1)
        on = eng["current_frame"]()
        assert on[..., 3].any(), "ON ではスーパーが乗る"
        eng["cfg"].key_on = False
        off1, off2 = eng["current_frame"](), eng["current_frame"]()
        assert off1.shape == on.shape and not off1.any(), "OFF は全面透明(Key も Fill も 0)"
        assert off1 is off2, "同じ配列を返す(送出側の変換が1回で済む)"
        eng["cfg"].key_on = True
        assert eng["current_frame"]()[..., 3].any(), "ON に戻せば元どおり"
    finally:
        d.close()


def test_key_state_is_reported_to_the_ui():
    from gst_heli.app import StatusSender
    from gst_heli.decoder_core import HeliConfig, HeliDecoder
    sent = []
    s = StatusSender("127.0.0.1", 9)
    s._osc = type("O", (), {"send_raw": lambda self, *a: sent.append(a)})()
    d = HeliDecoder(HeliConfig())
    try:
        d.cfg.key_on = False
        s.send(d, "")
        assert ("/heli/key", 0) in sent, "受信前でも状態を知らせる"
    finally:
        d.close()


# ---------------- 制御UI ----------------

def _ui(profile, monkeypatch, tmp_path, saved=None):
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("画面の無い環境")
    import json
    import control_ui
    import place_ui
    import shutil
    from pathlib import Path
    shutil.copy(Path(control_ui.__file__).with_name("places_sample.csv"),
                tmp_path / "places.csv")
    monkeypatch.setattr(place_ui, "PLACES_PATH", tmp_path / "places.csv")
    monkeypatch.setattr(control_ui, "PROFILE", profile)
    cfgp = tmp_path / "ui.json"
    if saved is not None:
        cfgp.write_text(json.dumps(saved), encoding="utf-8")
    monkeypatch.setattr(control_ui, "CONFIG_PATH", cfgp)
    sent = []
    osc = type("Osc", (), {"send": lambda self, a, *v: sent.append((a, *v)),
                           "inbox": queue.Queue(), "close": lambda self: None})()
    if control_ui.ui_theme is not None:
        root._palette = control_ui.ui_theme.apply_theme(root, "light", 2.0)
    ui = control_ui.ControlUI(root, osc)
    return root, ui, sent


@pytest.mark.parametrize("profile", ["nnn", "cosmic", "landmark"])
def test_key_buttons_in_every_app(profile, monkeypatch, tmp_path):
    root, ui, sent = _ui(profile, monkeypatch, tmp_path)
    try:
        assert not any(a == "/heli/ctrl/Keyon" for a, *_ in sent), \
            "起動時に送らない(UIを開き直しても放送中の状態を変えない)"
        assert ui.key_state is None
        ui.key_off_btn.invoke()
        assert sent[-1] == ("/heli/ctrl/Keyon", 0)
        assert ui.key_state is False
        assert ui.canvas.find_withtag("keyoff"), "プレビューに OFF と出す"
        ui._on_status("/heli/key", [1])               # 送出側の状態が正
        assert ui.key_state is True and not ui.canvas.find_withtag("keyoff")
        assert ui.key_on_btn.cget("relief") == "sunken"
        ui.key_on_btn.invoke()
        assert sent[-1] == ("/heli/ctrl/Keyon", 1)
    finally:
        root.destroy()


@pytest.mark.parametrize("profile", ["nnn", "cosmic", "landmark"])
def test_control_ui_fits_one_screen(profile, monkeypatch, tmp_path):
    """1920x1080・文字「大」で、スクロールせずに全部が見えること(既定の開閉で)."""
    root, ui, _sent = _ui(profile, monkeypatch, tmp_path)
    try:
        root.geometry("1920x1080+0+0")
        for _ in range(20):
            root.update()
            time.sleep(0.02)
        if root.winfo_height() < 1000:
            pytest.skip("1920x1080 の画面が無い環境")
        bb = ui._sc.bbox("all")
        assert bb[3] - bb[1] <= ui._sc.winfo_height(), \
            f"{profile}: 中身 {bb[3] - bb[1]}px > 見える高さ {ui._sc.winfo_height()}px"
    finally:
        root.destroy()


def test_look_section_folds_and_remembers(monkeypatch, tmp_path):
    root, ui, _ = _ui("landmark", monkeypatch, tmp_path)
    try:
        assert ui.look_open is False, "場所名版は既定でたたむ"
        ui._toggle_look()
        assert ui.look_open is True and ui.look_body.winfo_manager() == "pack"
        assert ui._collect_settings()["look_open"] is True
    finally:
        root.destroy()
    root, ui, _ = _ui("nnn", monkeypatch, tmp_path, saved={"look_open": False})
    try:
        assert ui.look_open is False and ui.look_body.winfo_manager() == ""
    finally:
        root.destroy()
