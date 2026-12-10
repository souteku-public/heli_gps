"""場所名スーパー(音声4ch・候補から選ぶ)のテスト.

場所リストの読み書き、候補の選び方、選んだ名称の表示と自動解除、
別アプリとしての配線(ポート・設定ファイル・起動バッチ)を確かめる。
"""

from __future__ import annotations

import json
import pathlib

import pytest

from cosmic_decoder import ConstantElevation, MeshElevation
from landmark_heli.decoder_core import LandmarkConfig, LandmarkDecoder
from landmark_heli.places import (Place, candidates, distance_m, load_places,
                                  make_place, parse_latlon, save_places)
from test_cosmic import _hdlc_audio
from test_cosmic_app import FakeGeo

ROOT = pathlib.Path(__file__).resolve().parent.parent

SSA = Place("さいたまスーパーアリーナ", 35.8949, 139.6308, 150)
SHINTOSHIN = Place("さいたま新都心", 35.8936, 139.6336, 800)
OMIYA = Place("大宮駅", 35.9064, 139.6239, 250)
TOKYO = Place("東京駅", 35.6812, 139.7671, 300)


# ---------------- 緯度経度の読み取り ----------------

@pytest.mark.parametrize("text", [
    "35.8949, 139.6308",
    "35.8949 139.6308",
    "３５．８９４９，１３９．６３０８",            # 全角
    "139.6308, 35.8949",                           # 逆に入っている
    "(35.8949, 139.6308)",
    "緯度 35.8949 経度 139.6308",
])
def test_parse_latlon_accepts_what_people_paste(text):
    assert parse_latlon(text) == pytest.approx((35.8949, 139.6308))


def test_parse_latlon_accepts_degrees_minutes_seconds():
    lat, lon = parse_latlon("35°53'41.6\"N 139°37'50.9\"E")
    assert lat == pytest.approx(35.89489, abs=1e-4)
    assert lon == pytest.approx(139.63081, abs=1e-4)


@pytest.mark.parametrize("text", ["", "35.8949", "abc", "51.5, -0.12", "0, 0"])
def test_parse_latlon_rejects_nonsense_with_a_reason(text):
    with pytest.raises(ValueError) as e:
        parse_latlon(text)
    assert str(e.value)                            # 画面に出す理由がある


def test_make_place_validates_name_and_radius():
    p = make_place(" 東京ドーム ", "35.7056, 139.7519", "", "メモ")
    assert (p.name, p.radius_m, p.note) == ("東京ドーム", 200.0, "メモ")
    for bad in (("", "35.7, 139.7", "100"), ("x", "35.7, 139.7", "abc"),
                ("x", "35.7, 139.7", "5"), ("x", "35.7, 139.7", "99999")):
        with pytest.raises(ValueError):
            make_place(*bad)


# ---------------- 場所リスト(CSV) ----------------

def test_places_round_trip_and_open_in_excel(tmp_path):
    path = tmp_path / "places.csv"
    save_places(str(path), [SSA, Place("羽田空港", 35.5494, 139.7798, 2500, "広い, 例")])
    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), "Excel で文字化けしないよう BOM を付ける"
    got, errors = load_places(str(path))
    assert errors == []
    assert [(p.name, p.radius_m, p.note) for p in got] == [
        ("さいたまスーパーアリーナ", 150.0, ""), ("羽田空港", 2500.0, "広い, 例")]
    assert got[0].lat == pytest.approx(35.8949) and got[0].lon == pytest.approx(139.6308)


def test_places_saved_by_excel_as_shift_jis_are_readable(tmp_path):
    """Excel の「CSV(コンマ区切り)」は Shift_JIS で保存される。それも読めること."""
    path = tmp_path / "places.csv"
    path.write_bytes("名称,緯度,経度,半径m,メモ\r\n東京ドーム,35.7056,139.7519,150,\r\n"
                     .encode("cp932"))
    got, errors = load_places(str(path))
    assert errors == [] and got[0].name == "東京ドーム"


def test_a_bad_row_does_not_lose_the_rest(tmp_path):
    """1行の入力ミスで全部の候補が消えないこと。どの行がだめかは知らせる."""
    path = tmp_path / "places.csv"
    path.write_text("名称,緯度,経度,半径m,メモ\n"
                    "東京ドーム,35.7056,139.7519,150,\n"
                    "どこか,abc,139.7,100,\n"
                    "\n"
                    "# コメント行\n"
                    "半径なし,35.68,139.76\n", encoding="utf-8")
    got, errors = load_places(str(path))
    assert [p.name for p in got] == ["東京ドーム", "半径なし"]
    assert got[1].radius_m == 200.0
    assert len(errors) == 1 and "3行目" in errors[0] and "どこか" in errors[0]


def test_missing_file_is_an_empty_list(tmp_path):
    assert load_places(str(tmp_path / "none.csv")) == ([], [])


def test_bundled_sample_list_is_valid():
    got, errors = load_places(str(ROOT / "places_sample.csv"))
    assert errors == [] and len(got) >= 10
    assert len({p.name for p in got}) == len(got)


def test_users_list_is_not_tracked_but_the_sample_is():
    """利用者の場所リストは更新で上書きされない(Git管理外)。見本だけ同梱."""
    ignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "!places_sample.csv" in ignore and "\nplaces.csv" in ignore
    assert "ui_settings_landmark.json" in ignore


def test_first_run_creates_the_list_from_the_sample(tmp_path):
    from place_ui import ensure_places_file
    sample = tmp_path / "sample.csv"
    save_places(str(sample), [SSA])
    mine = tmp_path / "places.csv"
    assert ensure_places_file(mine, sample) is True
    assert load_places(str(mine))[0][0].name == SSA.name
    save_places(str(mine), [TOKYO])
    assert ensure_places_file(mine, sample) is False, "既にある一覧を見本で上書きしない"
    assert load_places(str(mine))[0][0].name == TOKYO.name


# ---------------- 候補の選び方 ----------------

def test_distance_is_about_right():
    # 東京駅 → さいたまスーパーアリーナ は約 26.8km
    assert distance_m(TOKYO.lat, TOKYO.lon, SSA.lat, SSA.lon) == pytest.approx(26800, rel=0.02)


def test_candidates_put_the_most_specific_place_first():
    """範囲内の場所は、半径の小さい(=具体的な)ものを上に出すこと."""
    places = [TOKYO, OMIYA, SHINTOSHIN, SSA]
    c = candidates(places, 35.8951, 139.6310)
    assert [x.place.name for x in c] == ["さいたまスーパーアリーナ", "さいたま新都心", "大宮駅"]
    assert [x.inside for x in c] == [True, True, False]
    assert c[2].bearing == "北西" and c[2].edge_m == pytest.approx(1100, abs=150)
    assert "範囲内" in c[0].label() and "北西へ" in c[2].label()
    assert c[0].index == 3                        # 元のリスト内の位置


def test_candidates_ignore_far_places_and_respect_the_limit():
    many = [Place(f"場所{i}", 35.8949 + i * 0.001, 139.6308, 50) for i in range(12)]
    c = candidates(many + [TOKYO], 35.8949, 139.6308, limit=5, search_m=2000)
    assert len(c) == 5 and c[0].place.name == "場所0"
    assert all(x.place.name != "東京駅" for x in c)
    assert candidates([TOKYO], 35.8949, 139.6308) == []


def test_position_error_widens_what_counts_as_inside():
    """撮影地点の誤差ぶんは「範囲内」を甘く見る(誤差のせいで候補から漏れない)."""
    lat = SSA.lat + 190 / 111320.0                 # 中心から北へ約190m(範囲の縁から40m外)
    assert candidates([SSA], lat, SSA.lon)[0].inside is False
    assert candidates([SSA], lat, SSA.lon, error_m=60)[0].inside is True


# ---------------- 選んだ名称の表示と自動解除 ----------------

def _decoder(dem=None, **cfg):
    d = LandmarkDecoder(LandmarkConfig(fs=48000.0, **cfg),
                        dem if dem is not None else ConstantElevation(0.0))
    d._geo.close()
    d._geo = FakeGeo()
    return d


def _run(d, n=4, **audio):
    x = _hdlc_audio(n=n, **audio)
    for i in range(0, len(x), 4800):
        d.feed(x[i:i + 4800])
    return d


def _shot(d):
    st = d.status()
    assert st["ref_kind"] == "shot"
    return st["ref_lat"], st["ref_lon"]


def test_nothing_is_shown_automatically():
    """場所の名称は人が選ぶまで出さない。選ばなければ音声4ch版と同じ動き."""
    d = _run(_decoder())
    assert d.current_text() == "神奈川・箱根町"
    st = d.status()
    assert st["place_on"] is False and st["kind"] == "shot" and st["place_state"] == "off"


def test_selected_place_name_replaces_the_address():
    d = _run(_decoder())
    lat, lon = _shot(d)
    d.cfg.select_place("テスト会場", lat, lon, 150)
    _run(d)
    assert d.current_text() == "テスト会場"
    st = d.status()
    assert st["kind"] == "place" and st["place_state"] == "on"
    assert st["place_dist"] < 200
    d.cfg.clear_place()
    assert d.current_text() == "神奈川・箱根町"
    assert d.status()["place_state"] == "off"


def test_place_name_is_released_when_the_camera_moves_away():
    """撮影地点が場所から離れたら、自動で住所表示に戻ること(出しっぱなし防止)."""
    d = _run(_decoder())
    lat, lon = _shot(d)
    d.cfg.select_place("遠くの会場", lat + 0.05, lon, 150)      # 約5.5km 北
    assert d.current_text() == "遠くの会場", "選んだ直後は出る"
    _run(d, n=2)
    assert d.cfg.place_on is True, "1〜2回離れただけでは戻さない(ゆらぎ対策)"
    _run(d, n=2)
    assert d.cfg.place_on is False
    assert d.current_text() == "神奈川・箱根町"
    assert d.status()["place_state"] == "released"


def test_release_distance_and_switch_are_respected():
    d = _run(_decoder(place_release_m=10000.0))
    lat, lon = _shot(d)
    d.cfg.select_place("遠くの会場", lat + 0.05, lon, 150)
    _run(d, n=6)
    assert d.cfg.place_on is True, "解除距離の内側なら出し続ける"

    d = _run(_decoder(place_auto_release=False))
    d.cfg.select_place("遠くの会場", lat + 0.05, lon, 150)
    _run(d, n=6)
    assert d.cfg.place_on is True, "自動解除を切ったら戻さない"


def test_reselecting_restarts_the_count():
    d = _run(_decoder())
    lat, lon = _shot(d)
    d.cfg.select_place("遠くの会場", lat + 0.05, lon, 150)
    _run(d, n=2)
    d.cfg.select_place("遠くの会場", lat + 0.05, lon, 150)      # 押し直し
    _run(d, n=2)
    assert d.cfg.place_on is True


def test_without_a_trusted_shooting_point_the_name_is_kept_but_flagged(tmp_path):
    """撮影地点が取れない(標高タイル無し等)間は、離れたか確かめられない.

    勝手に消さず名称は出したままにし、距離を「不明」で知らせる(UIが注意を出す)。
    """
    d = _run(_decoder(dem=MeshElevation(str(tmp_path))))
    st = d.status()
    assert st["ref_kind"] == "aircraft"
    d.cfg.select_place("どこかの会場", st["ref_lat"] + 0.05, st["ref_lon"], 150)
    _run(d, n=6)
    assert d.cfg.place_on is True
    assert d.status()["place_dist"] is None


def test_manual_text_still_wins_over_the_place_name():
    d = _run(_decoder())
    lat, lon = _shot(d)
    d.cfg.select_place("テスト会場", lat, lon, 150)
    d.cfg.manual_text, d.cfg.manual_on = "手で入れた文字", True
    assert d.current_text() == "手で入れた文字"
    assert d.status()["kind"] == "manual"


# ---------------- 制御(OSC)と別アプリとしての配線 ----------------

def test_osc_control_selects_and_clears_a_place():
    from gst_heli.renderer import SuperStyle
    from landmark_heli.app import LandmarkOscControl
    cfg = LandmarkConfig()
    ctl = LandmarkOscControl(cfg, SuperStyle(), port=0)
    try:
        ctl._apply("Place", json.dumps({"name": "東京ドーム", "lat": 35.7056,
                                        "lon": 139.7519, "radius": 150},
                                       ensure_ascii=False))
        assert (cfg.place_on, cfg.place_name, cfg.place_radius_m) == (True, "東京ドーム", 150.0)
        gen = cfg.place_gen
        ctl._apply("Placeon", 0)
        assert cfg.place_on is False and cfg.place_gen == gen + 1
        ctl._apply("Placeauto", 0)
        ctl._apply("Placerelease", 500.0)
        assert (cfg.place_auto_release, cfg.place_release_m) == (False, 500.0)
        ctl._apply("Shotsuffix", "付近")                 # 音声4ch版の設定も通る
        ctl._apply("Manualtext", "abc")
        assert (cfg.shot_suffix, cfg.manual_text) == ("付近", "abc")
    finally:
        ctl.close()


def test_status_sender_reports_the_reference_point_and_place_state():
    from landmark_heli.app import LandmarkStatusSender
    sent = []
    s = LandmarkStatusSender("127.0.0.1", 9)
    s._osc = type("O", (), {"send_raw": lambda self, *a: sent.append(a)})()
    d = _run(_decoder())
    lat, lon = _shot(d)
    d.cfg.select_place("テスト会場", lat, lon, 150)
    _run(d)
    s.send(d, d.current_text())
    place = [m for m in sent if m[0] == "/heli/place"][0]
    assert place[1:3] == (1, "テスト会場") and place[4] == "on" and place[5] == "shot"
    assert place[6] == pytest.approx(lat) and place[7] == pytest.approx(lon)
    assert len(place) == 9, "制御UIは8項目を読む"


def test_place_name_app_has_its_own_ports_and_settings_file():
    import control_ui
    from cosmic_heli import app as cosmic
    from gst_heli import app as nnn
    from landmark_heli import app as lm
    args = lm.build_parser().parse_args([])
    assert (args.ctrl_port, args.status_port, args.channel) == (9021, 9022, 3)
    ports = {(nnn.build_parser().parse_args([]).ctrl_port),
             cosmic.build_parser().parse_args([]).ctrl_port, args.ctrl_port}
    assert len(ports) == 3, "3つのアプリの制御ポートが重なっていない"
    p = control_ui.PROFILES["landmark"]
    assert (p["ctrl_port"], p["status_port"]) == (9021, 9022)
    assert p["config"] == "ui_settings_landmark.json"
    assert p.get("shot") and p.get("places")
    assert not control_ui.PROFILES["cosmic"].get("places"), "音声4ch版に候補パネルは出さない"
    assert not control_ui.PROFILES["nnn"].get("shot")
    assert len({v["config"] for v in control_ui.PROFILES.values()}) == 3


@pytest.mark.parametrize("bat,mode", [
    ("start_landmark_gst.bat", "--output-mode fillkey"),
    ("start_landmark_burnin.bat", "--output-mode burnin"),
    ("start_landmark_preview.bat", "landmark_heli.preview"),
])
def test_place_name_launchers_start_the_right_app_and_ui(bat, mode):
    text = (ROOT / bat).read_text(encoding="utf-8")
    assert mode in text
    assert "landmark_heli." in text and "landmark_ui.py" in text
    assert "cosmic_heli" not in text and "cosmic_ui.py" not in text
    assert "control_ui.py" not in text.replace("landmark_ui.py", "")
    assert text.isascii(), "バッチは ASCII のみ(文字コードの事故を避ける)"


def test_other_launchers_do_not_start_the_place_name_app():
    for bat in ("start_heli_gst.bat", "start_heli_burnin.bat",
                "start_cosmic_gst.bat", "start_cosmic_burnin.bat"):
        assert "landmark" not in (ROOT / bat).read_text(encoding="utf-8").replace(
            "start_landmark_gst.bat / start_landmark_burnin.bat", "")


# ---------------- 制御UI(画面が使える環境だけ) ----------------

def test_candidate_panel_lists_and_selects(tmp_path, monkeypatch):
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("画面の無い環境")
    import control_ui
    import place_ui
    monkeypatch.setattr(place_ui, "PLACES_PATH", tmp_path / "places.csv")
    monkeypatch.setattr(control_ui, "PROFILE", "landmark")
    monkeypatch.setattr(control_ui, "CONFIG_PATH", tmp_path / "ui.json")
    save_places(str(tmp_path / "places.csv"), [TOKYO, SHINTOSHIN, SSA])
    sent = []
    osc = type("Osc", (), {"send": lambda self, a, *v: sent.append((a, *v)),
                           "inbox": __import__("queue").Queue(),
                           "close": lambda self: None})()
    try:
        ui = control_ui.ControlUI(root, osc)
        assert ("/heli/ctrl/Placeon", 0) in sent, "起動時は必ず住所表示から"
        ui._on_status("/heli/place", [0, "", -1.0, "off", "shot", 35.8951, 139.6310, 40.0])
        assert [c.place.name for c in ui._cands] == ["さいたまスーパーアリーナ", "さいたま新都心"]
        assert "さいたまスーパーアリーナ" in ui.cand_btns[0].cget("text")
        assert str(ui.cand_btns[2].cget("state")) == "disabled"
        ui.cand_btns[0].invoke()
        addr, payload = sent[-1]
        assert addr == "/heli/ctrl/Place"
        assert json.loads(payload) == {"name": "さいたまスーパーアリーナ", "lat": 35.8949,
                                       "lon": 139.6308, "radius": 150.0}
        ui._on_status("/heli/place", [1, "さいたまスーパーアリーナ", 29.0, "on",
                                      "shot", 35.8951, 139.6310, 40.0])
        assert "さいたまスーパーアリーナ" in ui.place_now.cget("text")
        assert str(ui.place_back.cget("state")) == "normal"
        ui.place_back.invoke()
        assert sent[-1] == ("/heli/ctrl/Placeon", 0)
        ui._on_status("/heli/place", [0, "さいたまスーパーアリーナ", -1.0, "released",
                                      "shot", 35.70, 139.75, 40.0])
        assert "戻しました" in ui.place_now.cget("text")
        assert ui._cands == [], "離れた先に登録が無ければ候補は空"
        # 編集画面: 追加 → 保存 → 候補に反映
        ui._open_place_editor()
        ed = ui._editor
        ed.v_name.set("東京ドーム")
        ed.v_latlon.set("35.7056, 139.7519")
        ed.v_radius.set("150")
        ed.add()
        assert [p.name for p in load_places(str(tmp_path / "places.csv"))[0]][-1] == "東京ドーム"
        ed.v_latlon.set("abc")
        ed.v_name.set("だめな行")
        ed.add()
        assert len(ui.places) == 4 and "数字" in ed.msg.cget("text")
        ed.close()
    finally:
        root.destroy()
