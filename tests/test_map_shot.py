"""制御UIの地図に、機体と撮影地点を両方描くことのテスト."""

from __future__ import annotations

import queue
import time

import pytest

from cosmic_decoder import ConstantElevation
from test_cosmic_app import _decoder, _run


def test_sender_passes_the_shooting_point_coordinates_to_the_ui():
    from cosmic_heli.app import CosmicStatusSender
    sent = []
    s = CosmicStatusSender("127.0.0.1", 9)
    s._osc = type("O", (), {"send_raw": lambda self, *a: sent.append(a)})()
    d = _run(_decoder())
    s.send(d, d.current_text())
    shot = [m for m in sent if m[0] == "/heli/shot"][0]
    st = d.status()
    assert len(shot) == 9
    assert shot[7] == pytest.approx(st["shot_lat"]) and shot[8] == pytest.approx(st["shot_lon"])
    assert (shot[7], shot[8]) != (st["lat"], st["lon"]), "機体位置ではなく撮影地点"


def test_sender_marks_a_missing_shooting_point(tmp_path):
    from cosmic_decoder import MeshElevation
    from cosmic_heli.app import CosmicStatusSender
    sent = []
    s = CosmicStatusSender("127.0.0.1", 9)
    s._osc = type("O", (), {"send_raw": lambda self, *a: sent.append(a)})()
    d = _decoder(dem=ConstantElevation(0.0), min_depression_deg=89.0)   # 俯角が浅い扱い
    _run(d)
    s.send(d, d.current_text())
    shot = [m for m in sent if m[0] == "/heli/shot"][0]
    assert shot[7] == -999.0 and shot[8] == -999.0


class FakeMap:
    def __init__(self):
        self.calls = []

    def alive(self):
        return True

    def update_shot(self, *a):
        self.calls.append(("shot", a))

    def update_position(self, *a, **k):
        self.calls.append(("pos", a, k))

    def update_place(self, *a):
        self.calls.append(("place", a))


def _ui(profile, monkeypatch, tmp_path):
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("画面の無い環境")
    import control_ui
    import place_ui
    monkeypatch.setattr(place_ui, "PLACES_PATH", tmp_path / "places.csv")
    monkeypatch.setattr(control_ui, "PROFILE", profile)
    monkeypatch.setattr(control_ui, "CONFIG_PATH", tmp_path / "ui.json")
    osc = type("Osc", (), {"send": lambda self, a, *v: None, "inbox": queue.Queue(),
                           "close": lambda self: None})()
    return root, control_ui.ControlUI(root, osc)


def test_ui_hands_both_positions_to_the_map(monkeypatch, tmp_path):
    root, ui = _ui("cosmic", monkeypatch, tmp_path)
    try:
        ui.map_win = FakeMap()
        ui._on_status("/heli/super", ["神奈川・箱根町"])
        ui._on_status("/heli/position", [35.205, 139.029, 1273.0])
        ui._on_status("/heli/shot", ["shot", "good", 60.0, 42.0, "NTV(JA04YP)", "",
                                     35.2051, 139.0329])
        pos = [c for c in ui.map_win.calls if c[0] == "pos"][-1]
        assert pos[1][:2] == (35.205, 139.029) and pos[2]["alt"] == 1273.0
        shot = [c for c in ui.map_win.calls if c[0] == "shot"][-1][1]
        assert shot == (35.2051, 139.0329, 42.0, "神奈川・箱根町", True)
        # 撮影地点を出せないとき(機体位置を表示中)は「参考」として渡す
        ui._on_status("/heli/shot", ["aircraft", "poor", 10.0, -1.0, "", "俯角が浅い",
                                     35.21, 139.04])
        assert ui.map_win.calls[-1][1] == (35.21, 139.04, None, "", False)
        ui._on_status("/heli/shot", ["aircraft", "", -1.0, -1.0, "", "", -999.0, -999.0])
        assert ui.map_win.calls[-1][1] == (None, None)
        # 旧い送出(6項目)でも落ちない
        ui._on_status("/heli/shot", ["shot", "good", 60.0, 42.0, "", ""])
    finally:
        root.destroy()


def test_map_draws_aircraft_shooting_point_and_line_of_sight(monkeypatch, tmp_path):
    root, ui = _ui("cosmic", monkeypatch, tmp_path)
    try:
        from ui_map import MapWindow
        mw = MapWindow(root, None)
        t0 = time.monotonic()
        while mw._loading and time.monotonic() - t0 < 60:     # 境界データの読み込み待ち
            root.update()
            time.sleep(0.05)
        mw.span = 0.05
        mw.update_position(35.9020, 139.6195, "埼玉・さいたま市", alt=610.0)
        mw.update_shot(35.8951, 139.6310, 35.0, "埼玉・さいたま市", True)
        root.update()
        c = mw.canvas
        texts = [c.itemcget(i, "text") for i in c.find_all() if c.type(i) == "text"]
        assert any(t.startswith("機体") and "2,001ft" in t for t in texts), "高度はフィート"
        assert any(t.startswith("撮影地点") and "さいたま市" in t for t in texts)
        assert c.find_withtag("los") and c.find_withtag("aircraft") and c.find_withtag("legend")
        assert "水平 1.29km" in mw.info.cget("text")
        # 追従すると、機体と撮影地点の中間が中心になる(両方が見える)
        assert mw.center == pytest.approx(((139.6195 + 139.6310) / 2, (35.9020 + 35.8951) / 2))
        # 放送に使っていない撮影地点は「参考」と書く
        mw.update_shot(35.8951, 139.6310, None, "", False)
        root.update()
        texts = [c.itemcget(i, "text") for i in c.find_all() if c.type(i) == "text"]
        assert any("参考" in t for t in texts)
        # 計算できないときは撮影地点を描かず、そう書く
        mw.update_shot(None, None)
        root.update()
        assert not c.find_withtag("shot") and c.find_withtag("shot_none")
        # 場所名版: 選んだ場所の範囲を描く
        mw.update_place(35.8949, 139.6308, 150, "さいたまスーパーアリーナ")
        root.update()
        assert c.find_withtag("place")
    finally:
        root.destroy()


def test_map_for_the_3ch_app_is_unchanged(monkeypatch, tmp_path):
    """音声3ch版(撮影地点なし)は、機体の位置と住所だけを従来どおり描く."""
    root, ui = _ui("nnn", monkeypatch, tmp_path)
    try:
        from ui_map import MapWindow
        mw = MapWindow(root, None)
        t0 = time.monotonic()
        while mw._loading and time.monotonic() - t0 < 60:
            root.update()
            time.sleep(0.05)
        mw.update_position(35.1, 140.1, "千葉・鴨川市上空", alt=300.0)
        root.update()
        c = mw.canvas
        texts = [c.itemcget(i, "text") for i in c.find_all() if c.type(i) == "text"]
        assert "千葉・鴨川市" in texts and not c.find_withtag("legend")
        assert not c.find_withtag("shot") and not c.find_withtag("shot_none")
    finally:
        root.destroy()


def test_3ch_ui_has_a_manual_place_name_and_shows_feet(monkeypatch, tmp_path):
    import queue as _q
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("画面の無い環境")
    import control_ui
    monkeypatch.setattr(control_ui, "PROFILE", "nnn")
    monkeypatch.setattr(control_ui, "CONFIG_PATH", tmp_path / "ui.json")
    sent = []
    osc = type("Osc", (), {"send": lambda self, a, *v: sent.append((a, *v)),
                           "inbox": _q.Queue(), "close": lambda self: None})()
    try:
        ui = control_ui.ControlUI(root, osc)
        assert ("/heli/ctrl/Manualon", 0) in sent, "起動時は必ず手入力OFF"
        assert hasattr(ui, "manual_var") and hasattr(ui, "manualon_var")
        ui.manual_var.set("東京湾アクアライン")
        ui.manualon_var.set(True)
        sent.clear()
        # チェックボックスの操作と同じ処理
        cb = [w for w in _walk(root) if w.winfo_class() == "TCheckbutton"
              and "手入力を優先して出す" in str(w.cget("text"))][0]
        cb.invoke()                      # → OFF
        cb.invoke()                      # → ON
        assert ("/heli/ctrl/Manualtext", "東京湾アクアライン") in sent
        assert sent[-1] == ("/heli/ctrl/Manualon", 1)
        ui._on_status("/heli/position", [35.6, 139.9, 300.0])
        assert "高度 984ft" in ui.info_lbl.cget("text")
        assert "手入力を表示中" in ui.dms_lbl.cget("text")
    finally:
        root.destroy()


def _walk(w):
    yield w
    for c in w.winfo_children():
        yield from _walk(c)
