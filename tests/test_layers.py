"""住所・時刻・局名の3レイヤ描画と、レイヤ別OSC制御のテスト."""

import os
import pathlib
import sys
import time

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gst_heli.app import OscControl
from gst_heli.decoder_core import HeliConfig
from gst_heli.fonts import classify_font
from gst_heli.renderer import (Layer, LayerSet, SuperRenderer, SuperStyle,
                               build_layers, clock_text)


# ---------------- フォントのライセンス区分 ----------------

@pytest.mark.parametrize("path,want", [
    (r"C:\Windows\Fonts\YuGothB.ttc", "os"),
    (r"C:\Windows\Fonts\meiryo.ttc", "os"),
    (r"C:\Windows\Fonts\BIZ-UDGothicR.ttc", "os"),
    # 市販フォントを全ユーザー向けに入れると C:\Windows\Fonts に入るが、
    # Windows同梱ではないので "other"(EULA要確認)に分類されること
    (r"C:\Windows\Fonts\A-OTF-FutoGoB101Pro-Bold.otf", "other"),
    (r"C:\Users\x\AppData\Local\Microsoft\Windows\Fonts\Foo.otf", "other"),
    ("/usr/share/fonts/opentype/ipafont-gothic/ipag.ttf", "os"),
    (os.path.expanduser("~/.fonts/whatever.ttf"), "other"),
])
def test_classify_font(path, want):
    assert classify_font(path) == want


def test_bundled_font_is_classified_bundled():
    from gst_heli.renderer import bundled_fonts
    fonts = bundled_fonts()
    assert fonts, "同梱フォントが見つからない(fonts/ が空?)"
    for p in fonts:
        assert classify_font(p) == "bundled"


def test_list_fonts_hides_other_by_default():
    from gst_heli.fonts import list_system_fonts
    safe = list_system_fonts(include_other=False)
    assert all(k != "other" for _n, _p, k in safe)
    assert any(k == "bundled" for _n, _p, k in safe)


# ---------------- レイヤの組み立て ----------------

def test_build_layers_respects_on_flags():
    # 既定は3項目とも表示、局名は「日本テレビ」
    ls = LayerSet()
    assert ls.station_text == "日本テレビ"
    assert [l.key for l in build_layers(ls, "東京・港上空")] == \
        ["addr", "clock", "station"]
    ls.clock_on = False
    ls.station_on = False
    assert [l.key for l in build_layers(ls, "東京・港上空")] == ["addr"]
    # 空文字のレイヤは出さない
    ls.clock_on = True
    ls.station_on = True
    ls.station_text = ""
    assert [l.key for l in build_layers(ls, "")] == ["clock"]


def test_clock_format():
    t = time.struct_time((2026, 11, 4, 12, 34, 56, 0, 308, 0))
    assert clock_text("hm", "off", t) == "12:34"
    assert clock_text("hms", "off", t) == "12:34:56"
    assert clock_text("bogus", "off", t) == "12:34"      # 不正値は分まで


def test_clock_date():
    t = time.struct_time((2026, 11, 4, 12, 34, 56, 0, 308, 0))
    assert clock_text("hm", "slash", t) == "11/4 12:34"
    assert clock_text("hm", "kanji", t) == "11月4日 12:34"
    assert clock_text("hms", "slash", t) == "11/4 12:34:56"
    assert clock_text("hm", "bogus", t) == "12:34"       # 不正値は日付なし


# ---------------- 描画 ----------------

def _renderer():
    return SuperRenderer(640, 360, SuperStyle())


def test_layers_are_placed_independently():
    r = _renderer()
    a = SuperStyle(font_size=40, margin_x=20, margin_y=20, align_x="left")
    b = SuperStyle(font_size=40, margin_x=620, margin_y=300, align_x="right")
    bb_a = r.layer_bbox(Layer("addr", "あいう", a))
    bb_b = r.layer_bbox(Layer("clock", "12:34", b))
    assert bb_a[0] == 20 and bb_a[1] == 20            # 左上を基準に右下へ伸びる
    assert bb_b[2] == 620                             # 右寄せは右端が基準
    assert bb_b[1] == 300
    assert bb_a[2] < bb_b[0]                          # 重ならない


def test_opacity_scales_alpha():
    r = _renderer()
    base = dict(font_size=60, margin_x=20, margin_y=20)
    full = r.render_layers([Layer("addr", "あ", SuperStyle(**base))])
    r2 = _renderer()
    half = r2.render_layers([Layer("addr", "あ", SuperStyle(opacity=128, **base))])
    assert int(full[:, :, 3].max()) == 255
    assert int(half[:, :, 3].max()) == 128


def test_render_layers_returns_independent_arrays():
    """前フレームが後から書き換わらないこと(送出スレッドと競合するため)."""
    r = _renderer()
    st = SuperStyle(font_size=60, margin_x=20, margin_y=20)
    f1 = r.render_layers([Layer("addr", "あ", st)])
    before = f1.copy()
    r.render_layers([Layer("addr", "い", st)])
    assert np.array_equal(f1, before)


def test_layer_cache_reuses_unchanged_layer():
    """時刻だけ変えたとき、住所レイヤは再ラスタライズされないこと."""
    r = _renderer()
    addr = SuperStyle(font_size=40, margin_x=20, margin_y=20)
    clock = SuperStyle(font_size=40, margin_x=20, margin_y=200)
    lays = [Layer("addr", "東京都港区上空", addr), Layer("clock", "12:34:56", clock)]
    r.render_layers(lays)
    cached_addr = r._layer_cache["addr"][1]
    lays[1] = Layer("clock", "12:34:57", clock)
    r.render_layers(lays)
    assert r._layer_cache["addr"][1] is cached_addr    # 同じ配列オブジェクト


def test_moving_a_layer_does_not_rerasterize():
    r = _renderer()
    st = SuperStyle(font_size=40, margin_x=20, margin_y=20)
    r.render_layers([Layer("addr", "あ", st)])
    cached = r._layer_cache["addr"][1]
    st.margin_x = 300                                  # 位置だけ変更
    r.render_layers([Layer("addr", "あ", st)])
    assert r._layer_cache["addr"][1] is cached


def test_render_backward_compatible():
    r = SuperRenderer(640, 360, SuperStyle(font_size=40, margin_x=20, margin_y=20))
    f = r.render("東京都港区上空")
    assert f.shape == (360, 640, 4)
    assert int(f[:, :, 3].max()) == 255


# ---------------- OSC 制御 ----------------

def _ctrl():
    """ソケットを開かずに _apply だけ試す OscControl."""
    cfg = HeliConfig(fs=48000, baud=1200, channel=0)
    style = SuperStyle()
    ls = LayerSet(addr=style)
    c = OscControl.__new__(OscControl)
    c.cfg, c.style, c.layers, c.mstyle, c.on_change = cfg, style, ls, None, None
    c._color, c._stroke = {}, {}
    return c, cfg, ls


def test_legacy_osc_names_target_address_layer():
    """接頭辞なしの旧名は住所レイヤに効く(TouchDesigner版との後方互換)."""
    c, _cfg, ls = _ctrl()
    c._apply("Fontsize", 120)
    c._apply("Posx", 300)
    c._apply("Alignx", "center")
    c._apply("Opacity", 0.5)
    assert ls.addr.font_size == 120
    assert ls.addr.margin_x == 300
    assert ls.addr.align_x == "center"
    assert ls.addr.opacity == 127
    # 他のレイヤは無傷
    assert ls.clock.font_size == 72 and ls.clock.margin_x == 80


def test_prefixed_osc_names_target_their_layer():
    c, _cfg, ls = _ctrl()
    c._apply("Clockfontsize", 70)
    c._apply("Clockposx", 1800)
    c._apply("Clockalignx", "right")
    c._apply("Clockopacity", 0.8)
    c._apply("Stationfontsize", 52)
    c._apply("Stationfontweight", "Black")
    assert (ls.clock.font_size, ls.clock.margin_x, ls.clock.align_x) == (70, 1800, "right")
    assert ls.clock.opacity == 204
    assert ls.station.font_size == 52 and ls.station.font_weight == "Black"
    assert ls.addr.font_size == 72      # 住所は変わっていない


def test_layer_colors_do_not_leak_between_layers():
    """色は成分ごとに届くので、レイヤ間で混ざらないこと."""
    c, _cfg, ls = _ctrl()
    for comp, v in (("r", 1.0), ("g", 0.0), ("b", 0.0)):
        c._apply(f"Stationfontcolor{comp}", v)
    for comp, v in (("r", 0.0), ("g", 0.0), ("b", 1.0)):
        c._apply(f"Fontcolor{comp}", v)
    assert ls.station.color == (255, 0, 0)
    assert ls.addr.color == (0, 0, 255)


def test_layer_on_off_and_clock_format():
    c, _cfg, ls = _ctrl()
    c._apply("Clockon", 1)
    c._apply("Stationon", 1)
    c._apply("Superon", 0)
    c._apply("Clockformat", "hm")
    c._apply("Stationtext", "日本テレビ")
    assert ls.clock_on and ls.station_on and not ls.addr_on
    assert ls.clock_format == "hm"
    assert ls.station_text == "日本テレビ"
    c._apply("Clockformat", "bogus")
    assert ls.clock_format == "hm"      # 不正値は分まで
    c._apply("Clockdate", "slash")
    assert ls.clock_date == "slash"
    c._apply("Clockdate", "bogus")
    assert ls.clock_date == "off"


def test_address_settings_not_confused_with_layer_prefix():
    """Addrlevel 等の住所設定が、レイヤ名の解釈に吸われないこと."""
    c, cfg, ls = _ctrl()
    c._apply("Addrlevel", "citygun")
    c._apply("Textformat", "{address}付近")
    c._apply("Geomode", "auto")
    c._apply("Audiochan", 4)
    assert cfg.addr_level == "citygun"
    assert cfg.text_format == "{address}付近"
    assert cfg.geo_mode == "auto" and cfg.channel == 4
    assert ls.addr.font_size == 72      # レイヤは無傷


# ---------------- 住所の見せ方 ----------------

def _addr(pref, city, **kw):
    from nnn_decoder.geocode import Address
    return Address(pref=pref, city=city, **kw)


@pytest.mark.parametrize("pref,want", [
    ("千葉県", "千葉"), ("東京都", "東京"), ("大阪府", "大阪"),
    ("京都府", "京都"), ("神奈川県", "神奈川"), ("鹿児島県", "鹿児島"),
    ("北海道", "北海道"),            # 「北海」にしてはいけない
])
def test_strip_pref_suffix(pref, want):
    from nnn_decoder.geocode import Address
    assert Address.strip_pref_suffix(pref) == want


@pytest.mark.parametrize("name,want", [
    ("鴨川市", "鴨川"), ("千代田区", "千代田"), ("大町町", "大町"),
    ("市川市", "市川"),              # 先頭の「市」は残す
    ("四日市市", "四日市"), ("野々市市", "野々市"),
    ("東村", "東村"),                # 2文字以下になるなら外さない
])
def test_strip_muni_suffix(name, want):
    from nnn_decoder.geocode import Address
    assert Address.strip_muni_suffix(name) == want


def test_address_short_style():
    a = _addr("千葉県", "鴨川市")
    assert a.text("muni") == "千葉県鴨川市"
    assert a.text("muni", drop_pref_suffix=True, drop_muni_suffix=True,
                  sep="・") == "千葉・鴨川"


def test_address_short_style_offshore():
    a = _addr("茨城県", "鹿嶋市", offshore=True)
    assert a.text("muni", "沖", drop_pref_suffix=True,
                  drop_muni_suffix=True, sep="・") == "茨城・鹿嶋沖"
    assert a.text("muni", "沿岸", drop_pref_suffix=True,
                  drop_muni_suffix=True, sep="・") == "茨城・鹿嶋沿岸"
    assert a.text("muni", "", drop_pref_suffix=True,
                  drop_muni_suffix=True, sep="・") == "茨城・鹿嶋"


def test_address_short_style_designated_city():
    a = _addr("神奈川県", "横浜市緑区")
    assert a.text("muni") == "神奈川県横浜市"
    assert a.text("muni", drop_pref_suffix=True, drop_muni_suffix=True,
                  sep="・") == "神奈川・横浜"
    # city レベルは区まで出す。接尾辞は末尾の1文字だけ外す
    assert a.text("city", drop_pref_suffix=True, drop_muni_suffix=True,
                  sep="・") == "神奈川・横浜市緑"


def test_address_short_style_gun():
    a = _addr("北海道", "当別町", gun="石狩郡")
    assert a.text("citygun", drop_pref_suffix=True, drop_muni_suffix=True,
                  sep="・") == "北海道・石狩郡当別"


def test_decoder_text_format_and_suffix():
    from types import SimpleNamespace
    from gst_heli.decoder_core import HeliConfig, HeliDecoder
    cfg = HeliConfig(fs=48000, baud=1200, channel=0)
    d = HeliDecoder.__new__(HeliDecoder)
    d.cfg = cfg
    d._geo = SimpleNamespace(current=_addr("千葉県", "鴨川市"))
    pkt = SimpleNamespace(alt_m=300.0, lat_wgs84=35.1, lon_wgs84=140.1,
                          satellites=8)
    # 既定: 都道府県の接尾辞だけ省き、市区町村の接尾辞は残す
    assert d._format(pkt) == "千葉・鴨川市上空"
    cfg.addr_suffix_on = False
    assert d._format(pkt) == "千葉・鴨川市"
    cfg.addr_suffix_on = True
    # 市区町村の接尾辞も省く設定
    cfg.drop_muni_suffix = True
    assert d._format(pkt) == "千葉・鴨川上空"
    cfg.drop_muni_suffix = False
    # 従来形(接尾辞あり・区切りなし)にも戻せること
    cfg.drop_pref_suffix = False
    cfg.addr_sep = ""
    assert d._format(pkt) == "千葉県鴨川市上空"
    cfg.drop_pref_suffix = True
    cfg.addr_sep = "・"
    cfg.addr_suffix = "付近"
    assert d._format(pkt) == "千葉・鴨川市付近"
    # 旧形式の書式文字列でも落ちないこと(後方互換)
    cfg.addr_suffix = "上空"
    cfg.text_format = "{address}上空"
    assert d._format(pkt) == "千葉・鴨川市上空"


def test_address_osc_controls():
    c, cfg, _ls = _ctrl()
    c._apply("Addrdroppref", 1)
    c._apply("Addrdropmuni", 1)
    c._apply("Addrsep", "・")
    c._apply("Addroffshore", "沿岸")
    c._apply("Addrsuffix", "上空")
    c._apply("Addrsuffixon", 0)
    assert cfg.drop_pref_suffix and cfg.drop_muni_suffix
    assert cfg.addr_sep == "・" and cfg.offshore_suffix == "沿岸"
    assert cfg.addr_suffix == "上空" and cfg.addr_suffix_on is False


# ---------------- 縦並べ直し ----------------

def test_stack_vertically_no_overlap():
    from gst_heli.renderer import LAYER_KEYS, stack_vertically
    ls = LayerSet()
    ls.addr.font_size = 96          # サイズがバラバラでも重ならないこと
    ls.clock.font_size = 48
    ls.station.margin_x = 999       # 位置がずれていても揃うこと
    styles = {k: ls.style(k) for k in LAYER_KEYS}
    stack_vertically(styles, LAYER_KEYS, x=80, top=600, align="left")
    ys = [styles[k].margin_y for k in LAYER_KEYS]
    assert ys == [600, 600 + int(96 * 1.3), 600 + int(96 * 1.3) + int(48 * 1.3)] \
        or ys[0] == 600 and ys[1] > ys[0] and ys[2] > ys[1]
    assert all(styles[k].margin_x == 80 for k in LAYER_KEYS)
    assert all(styles[k].align_x == "left" for k in LAYER_KEYS)


def test_stack_vertically_keeps_lines_apart_when_rendered():
    """実際に描いたときに行が重ならないこと."""
    from gst_heli.renderer import LAYER_KEYS, stack_vertically
    ls = LayerSet()
    styles = {k: ls.style(k) for k in LAYER_KEYS}
    stack_vertically(styles, LAYER_KEYS, x=20, top=20, align="left")
    r = SuperRenderer(1920, 1080, SuperStyle())
    boxes = [r.layer_bbox(Layer(k, "千葉・鴨川上空", styles[k]))
             for k in LAYER_KEYS]
    for a, b in zip(boxes, boxes[1:]):
        assert a[3] < b[1], f"行が重なっている: {a} と {b}"


# ---------------- localhost ポートの確保 ----------------

def test_tcpserver_falls_back_when_port_is_taken():
    """希望ポートが他プロセスに使われていたら、空きポートへ自動で移ること.

    Windows の SO_REUSEADDR は「他プロセスが待ち受け中のポートにも重ねて
    bind できる」挙動のため、以前はここで bind だけ成功し、gst 側が
    『接続が拒否されました』になっていた。
    """
    import socket
    from gst_heli.gst_subprocess import _TcpServer

    squat = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    squat.bind(("127.0.0.1", 0))
    squat.listen(1)
    taken = squat.getsockname()[1]
    srv = None
    try:
        srv = _TcpServer(taken, lambda c, s: None, label="test")
        assert srv.port != taken, "使用中のポートを掴んでしまっている"
        # 移った先に本当に接続できること
        c = socket.create_connection(("127.0.0.1", srv.port), timeout=3)
        c.close()
    finally:
        if srv:
            srv.close()
        squat.close()


def test_tcpserver_uses_requested_port_when_free():
    import socket
    from gst_heli.gst_subprocess import _TcpServer

    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    free = probe.getsockname()[1]
    probe.close()
    srv = _TcpServer(free, lambda c, s: None, label="test")
    try:
        assert srv.port == free
    finally:
        srv.close()


def test_audio_only_pipeline_has_no_output():
    """切り分けモードは SDI 出力要素を一切含まないこと(REF不要・安全)."""
    from gst_heli.gst_subprocess import GstSubprocessBridge
    b = GstSubprocessBridge(lambda: None, lambda a, n: None, audio_only=True,
                            vmode="1080i5994", gst_bin="gst-launch-1.0")
    cmd = " ".join(b._build_cmd())
    assert "decklinkvideosink" not in cmd
    assert "decklinkaudiosink" not in cmd
    assert "autovideosink" not in cmd
    assert "decklinkvideosrc" in cmd and "decklinkaudiosrc" in cmd
    assert "mode=1080i5994" in cmd


# ---------------- インターレース映像と compositor ----------------

def _burnin_cmd(**kw):
    from gst_heli.gst_subprocess import GstSubprocessBridge
    b = GstSubprocessBridge(lambda: None, lambda a, n: None, out_mode="burnin",
                            vmode="1080i5994", gst_bin="gst-launch-1.0", **kw)
    return " ".join(b._build_cmd())


def test_burnin_keeps_1080i_and_matches_both_compositor_inputs():
    """既定: 入力は 1080i のまま。テロップ側を interleaved に揃える.

    compositor は 2 入力のインターレース指定が食い違うと交渉に失敗する
    (not-negotiated)。画質を落とさないため、入力を変換するのではなく
    テロップ側を合わせる。
    """
    cmd = _burnin_cmd()
    src = cmd[cmd.index("decklinkvideosrc"):cmd.index("comp.sink_0")]
    telop = cmd[cmd.index("tcpclientsrc"):cmd.index("comp.sink_1")]
    assert "deinterlace" not in src, "既定で入力を変換してはいけない(画質が落ちる)"
    assert "interlaced=true" in telop, "テロップ側が入力とそろっていない"
    assert "interlace-mode=interleaved" in cmd, "出力が 1080i になっていない"


def test_burnin_deinterlace_option_matches_both_inputs_too():
    """--deinterlace のときは両方 progressive でそろえること."""
    cmd = _burnin_cmd(deinterlace=True)
    src = cmd[cmd.index("decklinkvideosrc"):cmd.index("comp.sink_0")]
    telop = cmd[cmd.index("tcpclientsrc"):cmd.index("comp.sink_1")]
    assert "deinterlace" in src
    assert "interlaced=true" not in telop, "入力は progressive なのにテロップが i"


def test_preview_deinterlaces_for_pc_display():
    """プレビューはPC画面で見るのでデインターレースする(両入力 progressive)."""
    from gst_heli.gst_subprocess import GstSubprocessBridge
    b = GstSubprocessBridge(lambda: None, lambda a, n: None, preview=True,
                            vmode="1080i5994", gst_bin="gst-launch-1.0",
                            deinterlace=True)      # preview.py と同じ指定
    cmd = " ".join(b._build_cmd())
    src = cmd[cmd.index("decklinkvideosrc"):cmd.index("comp.sink_0")]
    telop = cmd[cmd.index("tcpclientsrc"):cmd.index("comp.sink_1")]
    assert "deinterlace" in src
    assert "interlaced=true" not in telop


def test_bridge_default_does_not_touch_the_picture():
    """コンストラクタ既定は「画に手を加えない」であること.

    ここが True だと、既定に頼った呼び出し側と明示指定した側で食い違い、
    compositor の交渉が失敗する(実際にこの不具合が起きた)。
    """
    import inspect
    from gst_heli.gst_subprocess import GstSubprocessBridge
    sig = inspect.signature(GstSubprocessBridge.__init__)
    assert sig.parameters["deinterlace"].default is False


def test_preview_module_asks_for_deinterlace_explicitly():
    """preview.py が既定任せにせず明示的に指定していること."""
    import pathlib as _p
    src = _p.Path(__file__).resolve().parent.parent / "gst_heli" / "preview.py"
    assert "deinterlace=True" in src.read_text(encoding="utf-8")


@pytest.mark.parametrize("deinterlace", [False, True])
def test_burnin_pipeline_actually_negotiates(tmp_path, deinterlace):
    """生成したパイプラインを実際に gst-launch で流し、交渉が通ることを確かめる.

    DeckLink 部分だけ videotestsrc / fakesink に差し替える。
    GStreamer が無い環境では skip。
    """
    import re
    import shutil
    import subprocess
    if not shutil.which("gst-launch-1.0"):
        pytest.skip("GStreamer が無い環境")

    telop = tmp_path / "telop.bgra"
    telop.write_bytes(bytes(1920 * 1080 * 4) * 3)

    line = _burnin_cmd(deinterlace=deinterlace)
    line = re.sub(r"decklinkvideosrc [^!]*!",
                  'videotestsrc num-buffers=3 ! "video/x-raw,format=UYVY,'
                  'width=1920,height=1080,framerate=30000/1001,'
                  'interlace-mode=interleaved" !', line)
    line = re.sub(r"tcpclientsrc [^!]*!", f"filesrc location={telop} !", line)
    line = re.sub(r"decklinkvideosink.*?keyer-mode=off", "fakesink", line)
    line = re.sub(r"decklinkaudiosrc [^!]*!",
                  'audiotestsrc num-buffers=10 ! '
                  '"audio/x-raw,rate=48000,channels=8" !', line)
    line = re.sub(r"tcpclientsink \S+ \S+ \S+", "fakesink", line)
    line = re.sub(r"decklinkaudiosink \S+ \S+", "fakesink", line)

    r = subprocess.run(line, shell=True, capture_output=True, text=True,
                       timeout=120)
    out = r.stdout + r.stderr
    assert "not-negotiated" not in out, out[-800:]
    assert "ERROR" not in out, out[-800:]


# ---------------- バーンインの色を変えないこと ----------------

def test_burnin_pins_an_alpha_yuv_compositor_format():
    """compositor の出力フォーマットを必ず固定すること.

    指定しないと BGRA / colorimetry 不明で交渉され、入力(UYVY/bt709,
    限定レンジ)が RGB を経由して戻されるため、テロップの無い素通し部分まで
    色が変わる(実測で白が 253→235 に切り詰められた)。
    アルファ合成が要るので、YUV かつアルファを持つ形式でなければならない。
    """
    from gst_heli.gst_subprocess import GstSubprocessBridge
    cmd = _burnin_cmd()
    comp = cmd[cmd.index("compositor"):]
    fmt = comp.split("video/x-raw,format=")[1].split()[0]
    assert fmt in ("A422", "AYUV"), f"色を保てない合成フォーマット: {fmt}"
    # アルファ無しの形式は真っ黒になるので、取り違えを防ぐ
    assert fmt not in ("UYVY", "Y42B", "I422", "NV16")


def test_comp_format_auto_is_ayuv():
    """auto は AYUV(色が完全に保たれ、かつ最も軽い形式)を使うこと.

    実測: AYUV + chroma-mode=none は入力と 100% 一致し、CPU 時間も最小。
    A422 は compositor 内部で色差が作り直され、細かい色差模様がなまるうえ
    約4割重い。gst を起動して調べる必要も無い。
    """
    from gst_heli.gst_subprocess import GstSubprocessBridge
    b = GstSubprocessBridge(lambda: None, lambda a, n: None,
                            out_mode="burnin", gst_bin="gst-launch-1.0",
                            on_log=lambda s: None)
    assert b._resolve_comp_format() == "AYUV"
    assert "video/x-raw,format=AYUV" in _burnin_cmd()
    assert "video/x-raw,format=A422" in _burnin_cmd(comp_format="A422")


def test_comp_format_can_be_overridden():
    """明示指定した場合はそれを使い、空なら従来どおり指定しない."""
    assert "video/x-raw,format=AYUV" in _burnin_cmd(comp_format="AYUV")
    assert "video/x-raw,format=" not in \
        _burnin_cmd(comp_format="").split("compositor")[1]


def test_fillkey_output_is_untouched_by_the_compositor_fix():
    """Fill&Key 側は compositor を通らないので影響を受けないこと."""
    from gst_heli.gst_subprocess import GstSubprocessBridge
    b = GstSubprocessBridge(lambda: None, lambda a, n: None, out_mode="fillkey",
                            gst_bin="gst-launch-1.0")
    cmd = " ".join(b._build_cmd())
    assert "compositor" not in cmd
    assert "video-format=8bit-bgra" in cmd     # Key(アルファ)を保つため


# ---------------- 映像送出の負荷(カクつき対策) ----------------

def _bridge_for_bgra(w=64, h=32):
    from gst_heli.gst_subprocess import GstSubprocessBridge
    return GstSubprocessBridge(lambda: None, lambda a, n: None,
                               width=w, height=h, gst_bin="gst-launch-1.0")


def test_to_bgra_matches_the_straightforward_conversion():
    """最適化しても RGBA→BGRA の結果が変わらないこと."""
    rng = np.random.default_rng(0)
    b = _bridge_for_bgra()
    for _ in range(3):
        f = rng.integers(0, 256, (32, 64, 4), dtype=np.uint8)
        want = np.ascontiguousarray(f[:, :, [2, 1, 0, 3]]).tobytes()
        assert b._to_bgra(f) == want


def test_to_bgra_reuses_the_result_for_the_same_frame():
    """同じフレームなら変換をやり直さないこと.

    1920x1080 の変換は約17ms で、29.97fps の猶予 33.4ms の半分を占める。
    毎フレームやると制御UIを立ち上げたときに送出が間に合わず、映像が
    カクつく原因になっていた(UIを閉じると直る、という症状)。
    current_frame() は中身が変わらない限り同じ配列を返すので、
    オブジェクトの同一性だけ見れば再変換を省ける。
    """
    b = _bridge_for_bgra()
    f = np.zeros((32, 64, 4), np.uint8)
    first = b._to_bgra(f)
    assert b._to_bgra(f) is first, "同じフレームなのに作り直している"


def test_to_bgra_reconverts_when_the_frame_changes():
    """別のフレームが来たら必ず変換し直すこと(古い画が残らない)."""
    b = _bridge_for_bgra()
    a = np.zeros((32, 64, 4), np.uint8)
    c = np.full((32, 64, 4), 200, np.uint8)
    first = b._to_bgra(a)
    assert b._to_bgra(c) != first
    # 元のフレームに戻したときも正しい結果になること
    assert b._to_bgra(a) == first


def test_renderer_returns_a_new_array_each_time_it_redraws():
    """送出側の同一性キャッシュが成り立つ前提を固定する.

    render_layers がバッファを使い回すようになると、中身が変わったのに
    同じオブジェクトが返り、古いテロップが出続けてしまう。
    """
    from gst_heli.renderer import SuperRenderer, SuperStyle, Layer
    st = SuperStyle(font_size=24)
    r = SuperRenderer(320, 180, st)
    a = r.render_layers([Layer("addr", "あ", st)])
    b = r.render_layers([Layer("addr", "い", st)])
    assert a is not b


# ---------------- 取扱説明書に書いた動作 ----------------

def test_stale_text_appears_20s_after_signal_is_lost():
    """受信途絶から約20秒で「受信途絶時の表示」に切り替わること.

    取扱説明書(docs/USER_MANUAL.md)にこの20秒を明記しているので、
    既定値を動かしたらここで気づけるようにしておく。
      5秒  = 受信中ではないと判定(ランプが赤に)
      +15秒 = 直前スーパーの保持(瞬断でテロップが消えないように)
    """
    import threading
    from types import SimpleNamespace
    from gst_heli import decoder_core as dc

    clock = {"t": 1000.0}
    orig = dc.time
    dc.time = SimpleNamespace(monotonic=lambda: clock["t"])
    try:
        cfg = dc.HeliConfig(fs=48000, baud=1200, channel=2,
                            stale_text="＜GPS受信なし＞")
        assert cfg.stale_timeout + cfg.hold_timeout == 20.0

        d = dc.HeliDecoder.__new__(dc.HeliDecoder)
        d.cfg = cfg
        d._lock = threading.Lock()
        d._held_text, d._held_time = "", 0.0
        d._geo = SimpleNamespace(current=SimpleNamespace(
            text=lambda *a, **k: "千葉・鴨川市", offshore=False))
        d._last_pkt = SimpleNamespace(alt_m=300.0, lat_wgs84=35.1,
                                      lon_wgs84=140.1, satellites=8)
        d._last_time = clock["t"]

        switched = None
        for i in range(0, 300):                 # 0.1秒刻みで30秒ぶん
            clock["t"] = 1000.0 + i * 0.1
            if d.current_text() == cfg.stale_text:
                switched = i * 0.1
                break
        assert switched is not None, "いつまでも切り替わらない"
        assert 19.5 <= switched <= 20.5, f"切替が {switched} 秒(20秒のはず)"
    finally:
        dc.time = orig


def test_user_manual_exists_and_states_the_timing():
    """取扱説明書があり、途絶時の動作が書かれていること."""
    import pathlib as _p
    doc = (_p.Path(__file__).resolve().parent.parent
           / "docs" / "USER_MANUAL.md")
    assert doc.exists(), "取扱説明書が無い"
    t = doc.read_text(encoding="utf-8")
    for must in ("20秒", "受信途絶時の表示", "決定（反映）", "音声ch"):
        assert must in t, f"説明書に『{must}』の説明が無い"


# ---------------- 今回の既定値と地図スーパーの撤去 ----------------

def test_defaults_are_the_short_address_style():
    """既定は「千葉・鴨川市上空」.

    都道府県の接尾辞(県・都・府)は省くが、**市区町村の接尾辞は残す**。
    """
    from gst_heli.decoder_core import HeliConfig
    c = HeliConfig(fs=48000, baud=1200, channel=0)
    assert c.drop_pref_suffix is True
    assert c.drop_muni_suffix is False
    assert c.addr_sep == "・"
    assert c.addr_suffix == "上空" and c.addr_suffix_on is True
    assert c.offshore_drop_suffix is False     # 海上の末尾除去は既定OFF


def test_offshore_drop_suffix_only_affects_offshore():
    from types import SimpleNamespace
    from gst_heli.decoder_core import HeliConfig, HeliDecoder
    pkt = SimpleNamespace(alt_m=300.0, lat_wgs84=35.1, lon_wgs84=140.1,
                          satellites=8)

    def fmt(addr, **kw):
        cfg = HeliConfig(fs=48000, baud=1200, channel=0, **kw)
        d = HeliDecoder.__new__(HeliDecoder)
        d.cfg = cfg
        d._geo = SimpleNamespace(current=addr)
        return d._format(pkt)

    land = _addr("千葉県", "鴨川市")
    sea = _addr("茨城県", "鹿嶋市", offshore=True)
    # OFF(既定): 海上にも末尾が付く
    assert fmt(sea) == "茨城・鹿嶋市沖上空"
    # ON: 海上のときだけ末尾が消える。陸上は変わらない。
    assert fmt(sea, offshore_drop_suffix=True) == "茨城・鹿嶋市沖"
    assert fmt(land, offshore_drop_suffix=True) == "千葉・鴨川市上空"
    # 「沿岸」でも同じ
    assert fmt(sea, offshore_suffix="沿岸",
               offshore_drop_suffix=True) == "茨城・鹿嶋市沿岸"


def test_station_name_default():
    ls = LayerSet()
    assert ls.station_text == "日本テレビ"
    assert ls.station_on is True


def test_layers_default_to_a_vertical_stack():
    """既定は3項目とも同じ位置・同じ文字サイズ・同じ色で縦並び."""
    ls = LayerSet()
    styles = [ls.style(k) for k in ("addr", "clock", "station")]
    assert len({s.font_size for s in styles}) == 1
    assert len({s.color for s in styles}) == 1
    assert len({s.margin_x for s in styles}) == 1
    ys = [s.margin_y for s in styles]
    assert ys == sorted(ys) and len(set(ys)) == 3
    # 下端セーフエリア(1080*0.95=1026)に収まること
    r = SuperRenderer(1920, 1080, SuperStyle())
    boxes = [r.layer_bbox(l) for l in build_layers(ls, "千葉・鴨川上空")]
    assert all(b[3] < 1026 for b in boxes), boxes
    for a, b in zip(boxes, boxes[1:]):
        assert a[3] < b[1], f"行が重なっている: {a} {b}"


def test_map_super_is_gone_from_the_broadcast_path():
    """地図を放送映像に重ねる経路が存在しないこと(絶対に乗せない)."""
    import inspect
    from gst_heli import app
    src = inspect.getsource(app)
    for token in ("map_compose", "MapStyle", "MapRenderer", "mstyle", "map_on"):
        assert token not in src, f"app.py に {token} が残っている"


def test_licensing_docs_do_not_claim_a_map_feature_that_was_removed():
    """権利関係の資料が、削除済みの地図機能を「ある」と書いていないこと.

    ここが古いままだと、資料を読んで判断を誤るだけでなく、官公庁への
    照会文（docs/terms/gsi_inquiry_91803.md §5 に文案がある）に
    実在しない機能の説明が入ったまま送られてしまう。実際に一度そうなった。
    """
    import pathlib as _p
    root = _p.Path(__file__).resolve().parent.parent
    assert not (root / "gst_heli" / "map_render.py").exists(), \
        "map_render.py が復活している。復活させるなら本テストも見直すこと"

    # 「いま地図が放送に出せる」と読める表現。将来の再実装を語る文は
    # 「再実装」「削除済み」等の文脈語を伴うので、断定形だけを禁じる。
    stale = [
        "運用者が ON/OFF を選択できます",      # 照会文案の誤記
        "実装済み・消去不可",                  # 焼き込みクレジットの誤記
        "地図インセット下部に自動描画され",
    ]
    for name in ("LICENSING.md", "ATTRIBUTION.md", "DATA_PROVENANCE.md",
                 "terms/gsi_inquiry_91803.md"):
        text = (root / "docs" / name).read_text(encoding="utf-8")
        for phrase in stale:
            assert phrase not in text, \
                f"docs/{name} に削除済み機能の記述『{phrase}』が残っている"


def test_map_osc_messages_are_ignored():
    """古いUIから Map* が届いても何も起きないこと."""
    c, cfg, ls = _ctrl()
    before = (ls.addr.margin_x, ls.addr.font_size, cfg.addr_level)
    for name in ("Mapon", "Mapx", "Mapy", "Mapw", "Maph", "Mapspan", "Maptrail"):
        c._apply(name, 1)
    assert (ls.addr.margin_x, ls.addr.font_size, cfg.addr_level) == before


# ---------------- バーンインのカクつき対策(スレッド分割・時間の余裕) ----------------

def _video_part(cmd):
    return cmd[:cmd.index("decklinkaudiosrc")]


def test_burnin_splits_the_work_across_threads():
    """入力変換・合成・出力変換が queue で区切られ、別スレッドで動くこと.

    queue が無いと「合成＋出力の色変換」が1本のスレッドに直列で載り、
    1フレームの持ち時間(33ms)の大半を使い切る。PC が少し忙しいだけで
    DeckLink の予約時刻に間に合わず、同じ絵が繰り返される(カクつき)。
    """
    cmd = _video_part(_burnin_cmd())
    src = cmd[cmd.index("decklinkvideosrc"):cmd.index("comp.sink_0")]
    telop = cmd[cmd.index("tcpclientsrc"):cmd.index("comp.sink_1")]
    out = cmd[cmd.index("compositor"):]
    assert src.count("queue ") == 2, "取り込み→変換→合成 が区切られていない"
    assert telop.count("queue ") == 1
    assert out.count("queue ") == 2, "合成→変換→出力 が区切られていない"
    # 溜め込んで遅延を増やさない・捨てない
    assert "max-size-buffers=3" in cmd and "leaky" not in cmd


def test_burnin_converts_the_input_before_the_compositor():
    """入力の色変換は compositor の手前(別スレッド)で済ませること.

    合成用の形式を指定しないと videoconvert は素通しし、変換が compositor の
    内部(=合成と同じスレッド)で行われてしまう。
    """
    cmd = _burnin_cmd()
    src = cmd[cmd.index("decklinkvideosrc"):cmd.index("comp.sink_0")]
    assert "videoconvert chroma-mode=none ! video/x-raw,format=AYUV !" in src


@pytest.mark.parametrize("margin,lat,deadline", [
    ("low", 0, 20), ("normal", 33, 40), ("high", 67, 60)])
def test_burnin_margin_sets_latency_and_deadline(margin, lat, deadline):
    """時間の余裕(--burnin-margin)がパイプラインに反映されること.

    出力の処理期限は、出力の位相がそろう値に切り上げて渡す(gst_subprocess 参照)。
    """
    from gst_heli.gst_subprocess import aligned_deadline_ns
    cmd = _video_part(_burnin_cmd(margin=margin))
    if lat:
        assert f"compositor name=comp background=black latency={lat}000000 " in cmd
    else:
        assert "latency=" not in cmd
    assert f"processing-deadline={aligned_deadline_ns(lat, deadline)}" in cmd


def test_burnin_margin_default_is_auto_and_rejects_unknown():
    import inspect
    from gst_heli.gst_subprocess import GstSubprocessBridge
    sig = inspect.signature(GstSubprocessBridge.__init__)
    assert sig.parameters["margin"].default == "auto"
    with pytest.raises(ValueError):
        GstSubprocessBridge(lambda: None, lambda a, n: None, margin="max",
                            gst_bin="gst-launch-1.0")


def test_fillkey_pipeline_has_no_margin_settings():
    """Fill&Key 側は合成をしないので、余裕の設定は入らないこと."""
    from gst_heli.gst_subprocess import GstSubprocessBridge
    b = GstSubprocessBridge(lambda: None, lambda a, n: None, out_mode="fillkey",
                            gst_bin="gst-launch-1.0", margin="high")
    cmd = " ".join(b._build_cmd())
    assert "processing-deadline" not in cmd and "latency=" not in cmd
    assert "format=bgra" in cmd


# ---------------- テロップを合成用の形式で送る ----------------

@pytest.mark.parametrize("kw,wire,needs_convert", [
    ({}, "ayuv", False),
    ({"comp_format": "A422"}, "a422", False),
    ({"comp_format": ""}, "bgra", True),          # GStreamer 任せのときは従来どおり
])
def test_burnin_telop_wire_format(kw, wire, needs_convert):
    """バーンインでは gst 側でテロップを毎フレーム色変換させないこと."""
    cmd = _burnin_cmd(**kw)
    telop = cmd[cmd.index("tcpclientsrc"):cmd.index("comp.sink_1")]
    assert f"format={wire} " in telop
    assert ("videoconvert" in telop) is needs_convert


def test_only_burnin_uses_a_yuv_wire_format():
    from gst_heli.gst_subprocess import GstSubprocessBridge
    mk = lambda **kw: GstSubprocessBridge(lambda: None, lambda a, n: None,
                                          gst_bin="gst-launch-1.0", **kw)
    assert mk(out_mode="burnin")._telop_wire_format() == "ayuv"
    assert mk(out_mode="fillkey")._telop_wire_format() == "bgra"   # Key=アルファが要る
    assert mk(out_mode="burnin", preview=True, deinterlace=True)._telop_wire_format() == "bgra"
    assert mk(out_mode="burnin", audio_only=True)._telop_wire_format() == "bgra"


def _sample_telop(w=64, h=32):
    f = np.zeros((h, w, 4), np.uint8)
    f[4:8, 10:20] = (255, 255, 255, 255)        # 白
    f[20:24, 30:50] = (255, 0, 0, 128)          # 半透明の赤
    return f


def test_rgba_to_ayuv_values():
    """BT.709・限定レンジ・ストレートアルファで変換されること."""
    from gst_heli.gst_subprocess import rgba_to_ayuv
    f = _sample_telop()
    a = np.frombuffer(rgba_to_ayuv(f), np.uint8).reshape(32, 64, 4)
    assert tuple(a[5, 15]) == (255, 235, 128, 128), "白は Y=235・無彩色"
    assert tuple(a[21, 40]) == (128, 63, 102, 240), "赤(アルファは乗算しない)"
    assert tuple(a[0, 0]) == (0, 16, 128, 128), "何も無い所は透明な黒"
    assert (a[:, :, 0] == f[:, :, 3]).all(), "アルファはそのまま"


def test_rgba_to_a422_layout_and_values():
    from gst_heli.gst_subprocess import rgba_to_a422, a422_frame_size
    f = _sample_telop()
    raw = np.frombuffer(rgba_to_a422(f), np.uint8)
    assert raw.size == a422_frame_size(64, 32) == 64 * 32 * 3
    y = raw[:2048].reshape(32, 64)
    u = raw[2048:3072].reshape(32, 32)
    v = raw[3072:4096].reshape(32, 32)
    al = raw[4096:].reshape(32, 64)
    assert (y[5, 15], u[5, 7], v[5, 7]) == (235, 128, 128)
    assert (y[21, 40], u[21, 20], v[21, 20]) == (63, 102, 240)
    assert (y[0, 0], u[0, 0], v[0, 0], al[0, 0]) == (16, 128, 128, 0)
    assert (al == f[:, :, 3]).all()


def test_yuv_conversion_of_an_empty_frame_is_transparent_black():
    from gst_heli.gst_subprocess import rgba_to_ayuv, rgba_to_a422
    z = np.zeros((32, 64, 4), np.uint8)
    a = np.frombuffer(rgba_to_ayuv(z), np.uint8).reshape(32, 64, 4)
    assert (a == (0, 16, 128, 128)).all()
    raw = np.frombuffer(rgba_to_a422(z), np.uint8)
    assert (raw[:2048] == 16).all() and (raw[2048:4096] == 128).all() and (raw[4096:] == 0).all()


def test_yuv_conversion_does_not_depend_on_where_the_picture_is():
    """絵のある範囲だけ計算する最適化が、結果を変えないこと(端・奇数位置も)."""
    from gst_heli.gst_subprocess import rgba_to_ayuv, rgba_to_a422
    rng = np.random.default_rng(1)
    full = rng.integers(0, 256, (32, 64, 4), dtype=np.uint8)
    full[:, :, 3] |= 1                                  # 全画素に絵がある
    ref_ayuv = np.frombuffer(rgba_to_ayuv(full), np.uint8).reshape(32, 64, 4)
    ref_y = np.frombuffer(rgba_to_a422(full), np.uint8)[:2048].reshape(32, 64)
    for r0, r1, c0, c1 in [(0, 3, 0, 5), (29, 32, 59, 64), (10, 11, 33, 34), (5, 20, 7, 41)]:
        part = np.zeros_like(full)
        part[r0:r1, c0:c1] = full[r0:r1, c0:c1]
        a = np.frombuffer(rgba_to_ayuv(part), np.uint8).reshape(32, 64, 4)
        assert (a[r0:r1, c0:c1] == ref_ayuv[r0:r1, c0:c1]).all()
        y = np.frombuffer(rgba_to_a422(part), np.uint8)[:2048].reshape(32, 64)
        assert (y[r0:r1, c0:c1] == ref_y[r0:r1, c0:c1]).all()


def test_to_yuv_reuses_the_result_for_the_same_frame(monkeypatch):
    """同じフレームなら変換をやり直さないこと(_to_bgra と同じ考え方)."""
    from gst_heli import gst_subprocess as g
    b = g.GstSubprocessBridge(lambda: None, lambda a, n: None, width=64, height=32,
                              out_mode="burnin", gst_bin="gst-launch-1.0")
    b._wire = b._telop_wire_format()
    f = _sample_telop()
    first = b._to_yuv(f)
    assert len(first) == 64 * 32 * 4
    monkeypatch.setattr(g, "rgba_to_ayuv", lambda *a, **k: pytest.fail("再変換している"))
    assert b._to_yuv(f) is first


def test_yuv_conversion_agrees_with_gstreamer(tmp_path):
    """自前の変換が GStreamer の videoconvert と同じ色になること(±2 以内)."""
    import shutil
    import subprocess
    if not shutil.which("gst-launch-1.0"):
        pytest.skip("GStreamer が無い環境")
    from gst_heli.gst_subprocess import rgba_to_ayuv, rgba_to_a422
    w, h = 320, 64
    rng = np.random.default_rng(5)
    f = np.zeros((h, w, 4), np.uint8)
    for i in range(8):                                   # 8色の帯(各 40 画素幅)
        f[:, i * 40:(i + 1) * 40, :3] = rng.integers(0, 256, 3)
    f[:, :, 3] = 255
    (tmp_path / "in.bgra").write_bytes(np.ascontiguousarray(f[:, :, [2, 1, 0, 3]]).tobytes())
    for fmt, mine in (("AYUV", rgba_to_ayuv(f)), ("A422", rgba_to_a422(f))):
        out = tmp_path / f"out.{fmt}"
        subprocess.run(["gst-launch-1.0", "-q", "filesrc", f"location={tmp_path / 'in.bgra'}", "!",
                        "rawvideoparse", "format=bgra", f"width={w}", f"height={h}", "!",
                        "videoconvert", "!",
                        f"video/x-raw,format={fmt},colorimetry=bt709,chroma-site=mpeg2", "!",
                        "filesink", f"location={out}"], check=True, timeout=60)
        ref = np.frombuffer(out.read_bytes(), np.uint8).astype(int)
        got = np.frombuffer(mine, np.uint8).astype(int)
        assert ref.size == got.size
        if fmt == "AYUV":
            d = np.abs(ref - got).reshape(h, w, 4)[:, 4:-4]
            # 帯の境目(色差の扱いが実装で違う)を除く
            keep = np.ones(w - 8, bool)
            for i in range(1, 8):
                keep[i * 40 - 4 - 2:i * 40 - 4 + 2] = False
            assert d[:, keep].max() <= 2
        else:
            assert np.abs(ref - got)[:w * h].max() <= 2          # 輝度


def test_burnin_passthrough_is_bit_exact(tmp_path):
    """生成したパイプラインを実際に流し、テロップの無い部分が入力と完全一致すること.

    スーパーホワイト/スーパーブラック、グラデーション、1画素単位の色ノイズを
    含む絵で確かめる(色ノイズは A422 だと一致しない。AYUV＋chroma-mode=none
    を既定にしている理由)。
    """
    import re
    import shutil
    import subprocess
    if not shutil.which("gst-launch-1.0"):
        pytest.skip("GStreamer が無い環境")
    from gst_heli.gst_subprocess import GstSubprocessBridge, rgba_to_ayuv
    W, H, N = 1920, 1080, 3
    rng = np.random.default_rng(3)
    f = np.empty((H, W, 2), np.uint8)
    f[:, :, 1] = np.linspace(1, 254, W).astype(np.uint8)[None, :]
    f[:, 0::2, 0] = np.linspace(1, 254, H).astype(np.uint8)[:, None]
    f[:, 1::2, 0] = np.linspace(254, 1, H).astype(np.uint8)[:, None]
    f[300:500] = rng.integers(1, 255, (200, W, 2), dtype=np.uint8)
    f[0:100, :, 1] = 253
    f[100:200, :, 1] = 4
    (tmp_path / "in.uyvy").write_bytes(f.tobytes() * N)
    rgba = np.zeros((H, W, 4), np.uint8)
    rgba[900:1000, 200:1700] = (20, 20, 20, 160)
    rgba[920:980, 240:1200] = (255, 255, 255, 255)
    (tmp_path / "telop.raw").write_bytes(rgba_to_ayuv(rgba) * N)

    b = GstSubprocessBridge(lambda: None, lambda a, n: None, out_mode="burnin",
                            vmode="1080i5994", gst_bin="gst-launch-1.0",
                            on_log=lambda s: None)
    assert b._telop_wire_format() == "ayuv"
    line = " ".join(b._build_cmd())
    line = re.sub(r"decklinkvideosrc [^!]*!",
                  f"filesrc location={tmp_path / 'in.uyvy'} ! rawvideoparse format=uyvy "
                  f"width={W} height={H} framerate=30000/1001 interlaced=true "
                  "colorimetry=bt709 !", line)
    line = re.sub(r"tcpclientsrc [^!]*!", f"filesrc location={tmp_path / 'telop.raw'} !", line)
    # decklinkvideosink(8bit-yuv)と同じ caps を要求して書き出す
    line = re.sub(r"decklinkvideosink.*?keyer-mode=off( processing-deadline=\d+)?",
                  '"video/x-raw,format=UYVY,colorimetry=bt709,chroma-site=mpeg2" ! '
                  f"filesink location={tmp_path / 'out.uyvy'}", line)
    line = line[:line.index("decklinkaudiosrc")]
    r = subprocess.run(line, shell=True, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, (r.stdout + r.stderr)[-800:]
    out = np.fromfile(tmp_path / "out.uyvy", np.uint8)
    n = out.size // (W * H * 2)
    assert n >= N
    # テロップ(10枚/秒)は入力より長く続くので、入力が終わった後のフレームは比べない
    n = N
    out = out[:n * W * H * 2].reshape(n, H, W, 2)
    clear = np.ones((H, W), bool)
    clear[896:1004, 196:1704] = False               # テロップの周辺を除く
    assert (out[:, clear] == f[clear]).all(), "素通し部分が入力と一致しない"
    assert out[1, 950, 600, 1] == 235, "白文字が 100% 白(235)になっていない"
    assert out[1, 910, 1500, 1] < f[910, 1500, 1], "半透明の帯が乗っていない"


# ---------------- 出力の時間切れを数えて知らせる ----------------

_DBG = ("0:00:12.345678901  4321 0x55d5c0 {lvl:<5} decklinkvideosink "
        "gstdecklinkvideosink.cpp:210:ScheduledFrameCompleted:<decklinkvideosink0> {msg}")


def _bridge_with_log():
    from gst_heli.gst_subprocess import GstSubprocessBridge
    logs = []
    b = GstSubprocessBridge(lambda: None, lambda a, n: None, out_mode="burnin",
                            gst_bin="gst-launch-1.0", on_log=logs.append)
    return b, logs


def test_late_and_dropped_frames_are_counted_not_echoed():
    """DeckLink の「遅れ/欠落」はデバッグログにしか出ない。数えるだけで画面には出さない."""
    b, logs = _bridge_with_log()
    assert b._count_debug_line(_DBG.format(lvl="INFO", msg="Late Frame 0x7f00"))
    assert b._count_debug_line(_DBG.format(lvl="INFO", msg="Late Frame 0x7f01"))
    assert b._count_debug_line(_DBG.format(lvl="INFO", msg="Dropped Frame 0x7f02"))
    assert b._count_debug_line(_DBG.format(lvl="DEBUG", msg="Completed frame 0x7f03"))
    assert (b._late, b._dropped) == (2, 1)
    assert logs == []


def test_ordinary_gst_output_and_warnings_are_still_shown():
    b, _ = _bridge_with_log()
    assert not b._count_debug_line("Setting pipeline to PLAYING ...")
    assert not b._count_debug_line("ERROR: from element /GstPipeline:pipeline0/...: boom")
    assert not b._count_debug_line(_DBG.format(lvl="WARN", msg="Failed to schedule frame: 0x80004005"))


def test_drop_report_is_periodic_and_silent_when_clean():
    b, logs = _bridge_with_log()
    b._report_drops(100.0)
    assert logs == [], "問題が無いときは何も出さない"
    b._late, b._dropped = 3, 1
    b._report_drops(105.0)
    assert logs == [], "10秒に1回だけ"
    b._report_drops(111.0)
    assert len(logs) == 1 and "遅れ 3" in logs[0] and "欠落 1" in logs[0]
    assert "calibrate_burnin.bat" in logs[0]
    b._late = 2
    b._report_drops(112.0, force=True)               # 終了時は残りを必ず出す
    assert "累計 遅れ 5" in logs[-1]


def test_gst_env_enables_the_sink_log_only_when_outputting(monkeypatch):
    from gst_heli.gst_subprocess import GstSubprocessBridge
    monkeypatch.delenv("GST_DEBUG", raising=False)
    mk = lambda **kw: GstSubprocessBridge(lambda: None, lambda a, n: None,
                                          gst_bin="gst-launch-1.0", **kw)
    assert mk(out_mode="burnin")._gst_env()["GST_DEBUG"] == "decklinkvideosink:4"
    assert mk(out_mode="fillkey")._gst_env()["GST_DEBUG"] == "decklinkvideosink:4"
    assert "GST_DEBUG" not in mk(audio_only=True)._gst_env()
    assert "GST_DEBUG" not in mk(preview=True, deinterlace=True)._gst_env()
    assert "GST_DEBUG" not in mk(drop_monitor=False)._gst_env()
    monkeypatch.setenv("GST_DEBUG", "3")             # 利用者の指定を上書きしない
    assert mk(out_mode="burnin")._gst_env()["GST_DEBUG"] == "3"


def test_app_exposes_the_burnin_margin_option():
    from gst_heli.app import build_parser
    assert build_parser().parse_args([]).margin == "auto"
    assert build_parser().parse_args(["--burnin-margin", "high"]).margin == "high"
    for bat in ("start_heli_burnin.bat", "start_cosmic_burnin.bat",
                "start_landmark_burnin.bat"):
        text = (pathlib.Path(__file__).resolve().parent.parent / bat).read_text(encoding="utf-8")
        assert "--burnin-margin %MARGIN%" in text and 'set "MARGIN=auto"' in text
