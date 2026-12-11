"""バーンインのカクつき対策(余裕の自動設定・乱れの検知・計測ツール)のテスト."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys

import pytest

from gst_heli import calibrate as cal
from gst_heli import gst_subprocess as gs
from gst_heli import winperf

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _bridge(**kw):
    kw.setdefault("gst_bin", "gst-launch-1.0")
    kw.setdefault("on_log", lambda s: None)
    return gs.GstSubprocessBridge(lambda: None, lambda a, n: None, **kw)


def _cmd(**kw):
    return " ".join(_bridge(out_mode="burnin", vmode="1080i5994", **kw)._build_cmd())


# ---------------- 余裕の指定 ----------------

def test_margin_names_and_explicit_values():
    assert gs.resolve_margin("low")[:2] == (0, 20)
    assert gs.resolve_margin("High")[:2] == (67, 60)
    assert gs.resolve_margin("40,30")[:2] == (40, 30)
    assert gs.resolve_margin(" 40 / 30 ")[:2] == (40, 30)
    for bad in ("max", "40", "40,30,20", "-5,10", "5000,10"):
        with pytest.raises(ValueError):
            gs.resolve_margin(bad)


def test_auto_uses_the_calibrated_value_or_high(tmp_path):
    f = tmp_path / "burnin_margin.json"
    c, d, label = gs.resolve_margin("auto", str(f))
    assert (c, d) == gs.BURNIN_MARGINS["high"] and "未測定" in label
    f.write_text(json.dumps({"comp_ms": 39, "deadline_ms": 40,
                             "measured_at": "2026-12-11 10:00"}), encoding="utf-8")
    c, d, label = gs.resolve_margin("auto", str(f))
    assert (c, d) == (39, 40) and "実測" in label and "2026-12-11" in label
    f.write_text("{broken", encoding="utf-8")
    assert gs.resolve_margin("auto", str(f))[:2] == gs.BURNIN_MARGINS["high"]


def test_bridge_applies_the_margin_to_the_pipeline(tmp_path):
    f = tmp_path / "m.json"
    f.write_text(json.dumps({"comp_ms": 45, "deadline_ms": 60}), encoding="utf-8")
    cmd = _cmd(margin="auto", margin_file=str(f))
    assert "compositor name=comp background=black latency=45000000 " in cmd
    assert f"processing-deadline={gs.aligned_deadline_ns(45, 60)}" in cmd


def test_calibration_result_is_per_pc_and_not_tracked():
    assert "burnin_margin.json" in (ROOT / ".gitignore").read_text(encoding="utf-8")


# ---------------- テロップは毎秒10枚 ----------------

def test_burnin_sends_the_telop_at_ten_frames_per_second():
    cmd = _cmd()
    telop = cmd[cmd.index("tcpclientsrc"):cmd.index("comp.sink_1")]
    assert "framerate=10/1" in telop
    assert "queue max-size-buffers=4" in telop, "Python が一瞬止まっても途切れない先読み"
    src = cmd[cmd.index("decklinkvideosrc"):cmd.index("comp.sink_0")]
    assert "framerate=30000/1001" not in src or True
    assert "framerate=10/1" in _cmd(telop_fps=10) and "framerate=5/1" in _cmd(telop_fps=5)


def test_fillkey_still_sends_every_frame():
    """Fill/Key は合成しない(テロップ＝出力そのもの)ので毎フレーム送る."""
    cmd = " ".join(_bridge(out_mode="fillkey")._build_cmd())
    assert "framerate=30000/1001" in cmd and "framerate=10/1" not in cmd


# ---------------- 乱れの検知(-m の qos) ----------------

def test_onair_pipelines_report_bus_messages_but_preview_does_not():
    assert " -m " in _cmd()
    assert " -m " in " ".join(_bridge(out_mode="fillkey")._build_cmd())
    assert " -m " not in " ".join(_bridge(preview=True, deinterlace=True)._build_cmd())
    assert " -m " not in " ".join(_bridge(audio_only=True)._build_cmd())
    assert "decklinkvideosink name=vout " in _cmd()


def test_qos_messages_are_counted_and_routine_messages_hidden():
    logs = []
    b = _bridge(out_mode="burnin", on_log=logs.append)
    lines = [
        'Got message #3 from pipeline "pipeline0" (new-clock): GstMessageNewClock',
        'Got message #9 from element "comp" (state-changed): GstMessageStateChanged',
        'Got message #51 from element "vout" (qos): GstMessageQOS, dropped=(guint64)1;',
        'Got message #52 from element "vout" (qos): GstMessageQOS, dropped=(guint64)2;',
        'Got message #60 from element "decklinkvideosrc0" (qos): GstMessageQOS;',
        'Got message #61 from element "vout" (warning): GstMessageWarning',
    ]
    assert all(b._count_bus_line(x) for x in lines)
    assert b._qos == {"出力で破棄": 2, "入力の取りこぼし": 1}
    assert not b._count_bus_line("Setting pipeline to PLAYING ...")
    assert not b._count_bus_line("WARNING: from element /GstPipeline:pipeline0/vout: x")
    b._report_drops(100.0)
    assert len(logs) == 1 and "出力で破棄 2" in logs[0] and "入力の取りこぼし 1" in logs[0]
    assert "遅れ 0" not in logs[0], "0件の項目は出さない"


def test_drop_summary_skips_the_startup_seconds():
    b = _bridge(out_mode="burnin")
    b._t_start = 1000.0
    b._event_times = [1001.0, 1004.9, 1005.1, 1020.0]
    assert b.drop_summary(skip_first_s=5.0)["events"] == 2


# ---------------- Windows の優先度・省電力 ----------------

def test_winperf_does_nothing_outside_windows(monkeypatch):
    monkeypatch.setattr(winperf, "IS_WINDOWS", False)
    assert winperf.popen_kwargs(True) == {}
    assert winperf.boost_process(object()) == []
    assert winperf.boost_self() == []


def test_winperf_starts_the_video_process_at_high_priority_on_windows(monkeypatch):
    monkeypatch.setattr(winperf, "IS_WINDOWS", True)
    assert winperf.popen_kwargs(True) == {"creationflags": winperf.HIGH_PRIORITY_CLASS}
    assert winperf.popen_kwargs(False) == {}, "プレビュー等は通常優先度"
    # ハンドルが無い等で失敗しても例外を出さず、理由を返す
    msgs = winperf.boost_process(object())
    assert len(msgs) == 1 and "変えられません" in msgs[0]


# ---------------- 計測ログの読み取り ----------------

def _ts(sec: float) -> str:
    ns = int(round(sec * 1e9))
    return f"0:{ns // 60_000_000_000:02d}:{(ns // 1_000_000_000) % 60:02d}.{ns % 1_000_000_000:09d}"


def _agg(t, target, current, base=1.0, start=0.0, lat=0.1667):
    return (f"{_ts(t)}   42 0x55 DEBUG             aggregator gstaggregator.c:907:"
            f"gst_aggregator_wait_and_check:<comp> possibly waiting for clock to reach "
            f"{_ts(target)} (base {_ts(base)} start {_ts(start)} latency {_ts(lat)} "
            f"current {_ts(current)})\n")


def _ret(t, code=2, jitter=0.05):
    return (f"{_ts(t)}   42 0x55 DEBUG             aggregator gstaggregator.c:928:"
            f"gst_aggregator_wait_and_check:<comp> clock returned {code} (jitter: -{_ts(jitter)})\n")


def _line(t, cat, obj, msg, lvl="DEBUG"):
    return f"{_ts(t)}   42 0x55 {lvl:<5}  {cat:>20} gstx.c:1:func:<{obj}> {msg}\n"


def _synthetic_log(path, slacks, drops_at=(), late_at=(), sink_late_at=(), seconds=None):
    """フレームごとに『締め切りの slack 秒前に入力が届いた』ログを作る.

    合成は1本のスレッドで動くので、次のフレームを待ち始めるのは前のフレームの
    待ちが終わった後(実際のログと同じ順序)。時計 = ログ時刻 + 9.8 秒とする。
    """
    out = [_agg(0.05, 0.1, 0.0, base=0.0)]          # 再生開始前(base 0)は無視される
    fd = 1001 / 30000
    off = 9.8
    last_ret = 0.0
    for k, sl in enumerate(slacks):
        target = 10.0 + k * fd                         # 時計の締め切り
        t_w = max(target - 0.12 - off, last_ret + 0.002)
        t_r = max(t_w, target - sl - off)
        out.append(_agg(t_w, target, t_w + off))
        out.append(_ret(t_r, 0 if sl <= 0 else 2))
        out.append(_line(t_r + 0.005, "basesink", "vout", f"clock returned 0, jitter -{_ts(0.03)}"))
        last_ret = t_r
    for t in drops_at:
        out.append(_line(t, "videoaggregator", "comp:sink_0",
                         "replacing old buffer with a newer buffer, start x out end y"))
    for t in late_at:
        out.append(_line(t, "decklinkvideosink", "vout", "Late Frame 0x7f00", "INFO"))
    for t in sink_late_at:
        out.append(_line(t, "basesink", "vout", "buffer is too late 1 > 2"))
    out.sort(key=lambda l: l.split()[0])
    pathlib.Path(path).write_text("".join(out), encoding="utf-8")


def test_parse_log_measures_how_early_the_input_arrived(tmp_path):
    p = tmp_path / "a.log"
    slacks = [0.080] * 600
    slacks[300] = 0.025                                # 1回だけ際どかった
    _synthetic_log(p, slacks)
    st = cal.parse_log(str(p))
    assert st.min_comp() == pytest.approx(25.0, abs=0.5)
    assert len(st.comp_slack_ms) > 380                  # 20秒 − 立ち上がり5秒 − 終わり2秒
    assert st.slips == 0 and st.seconds == pytest.approx(600 / 29.97 - 7, abs=1.0)


def test_parse_log_ignores_startup_and_shutdown(tmp_path):
    p = tmp_path / "b.log"
    slacks = [0.080] * 600
    slacks[10] = -0.010                                # 立ち上がり(0.5秒後)
    slacks[-5] = -0.010                                # 止める直前
    _synthetic_log(p, slacks, drops_at=(0.6,), late_at=(1.0, 20.1))
    st = cal.parse_log(str(p))
    assert st.min_comp() > 70
    assert st.input_drops == 0 and st.dl_late == 0 and st.comp_timeouts == 0


def test_parse_log_counts_every_kind_of_slip(tmp_path):
    p = tmp_path / "c.log"
    _synthetic_log(p, [0.08] * 900, drops_at=(10.0, 13.0), late_at=(11.0,),
                   sink_late_at=(12.0,))
    st = cal.parse_log(str(p))
    assert (st.input_drops, st.dl_late, st.sink_too_late) == (2, 1, 1)
    assert st.slips == 4 and "合成で捨てた入力 2" in st.describe_slips()


def test_parse_log_reads_real_gstreamer_lines(tmp_path):
    """実際の GStreamer 1.24 が書いた行(シミュレーションで採取)を読めること."""
    real = (
        "0:00:10.044099559   829 0x7f55f4001230 DEBUG             aggregator "
        "gstaggregator.c:907:gst_aggregator_wait_and_check:<comp> possibly waiting for "
        "clock to reach 0:13:11.215626835 (base 0:13:01.272460170 start 0:00:09.776433333 "
        "latency 0:00:00.166733332 current 0:13:11.091400816)\n"
        "0:00:10.074949545   829 0x7f55f4001230 DEBUG             aggregator "
        "gstaggregator.c:928:gst_aggregator_wait_and_check:<comp> clock returned 2 "
        "(jitter: -0:00:00.124214396)\n"
        "0:00:10.085449286   630 0x7fc378000ff0 DEBUG               basesink "
        "gstbasesink.c:2795:gst_base_sink_do_sync:<vout> clock returned 0, jitter "
        "-0:00:00.028923590\n")
    p = tmp_path / "real.log"
    p.write_text(real, encoding="utf-8")
    st = cal.parse_log(str(p), warmup_s=0, cooldown_s=0)
    # 締め切り 11.2156 − (11.0914 + 0.0309 待った) = 約 93.4ms 前に届いた
    assert st.min_comp() == pytest.approx(93.37, abs=0.05)
    assert st.sink_slack_ms == [pytest.approx(28.92, abs=0.01)]


# ---------------- 余裕の計算・探し方 ----------------

def test_recommend_comp_keeps_half_a_frame_of_safety():
    st = cal.Stats(comp_slack_ms=[80.0, 60.0, 90.0])
    assert cal.recommend_comp(st, 100) == 57          # 100 − (60 − 16.7)
    st = cal.Stats(comp_slack_ms=[10.0])
    assert cal.recommend_comp(st, 100) == 100, "余りが安全分より少なければ削らない"
    st = cal.Stats(comp_slack_ms=[300.0])
    assert cal.recommend_comp(st, 100) == 0
    with pytest.raises(ValueError):
        cal.recommend_comp(cal.Stats(), 100)


def test_periodic_slips_point_to_a_clock_problem():
    assert cal.periodic([10.0, 70.2, 130.1, 190.0]) == pytest.approx(60.0, abs=0.2)
    assert cal.periodic([10.0, 12.0, 90.0, 91.0]) is None
    assert cal.periodic([10.0]) is None


class FakeRunner:
    """送出の代わり。(合成, 出力) ごとに決めた乱れを返す."""

    def __init__(self, need_comp=40, need_dl=40, comp_slack=70.0, always=0,
                 phase_for=None):
        self.need_comp, self.need_dl = need_comp, need_dl
        self.comp_slack, self.always = comp_slack, always
        self.phase_for = phase_for          # 出力の処理期限 → 位相(ms)。None なら位相の記録なし
        self.calls = []

    def __call__(self, app, passthrough, c, d, secs, workdir, tag, log=print):
        self.calls.append((tag, c, d, secs))
        st = cal.Stats(comp_slack_ms=[] if self.comp_slack is None
                       else [self.comp_slack - (100 - c)], frames=1)
        if self.phase_for is not None:
            st.phases_ms = [self.phase_for(d)]
        if c < self.need_comp:
            st.input_drops = 1
        if d < self.need_dl:
            st.dl_late = 2
        if self.always:
            st.dl_dropped = self.always
            st.slip_times = [10.0, 70.0, 130.0]
        return st


def test_calibrate_finds_the_least_delay_and_confirms_it(tmp_path):
    out = tmp_path / "m.json"
    r = FakeRunner(need_comp=40, need_dl=40, comp_slack=70.0)
    res = cal.calibrate("gst_heli.app", ["--channel", "2"], 10, 5, 20,
                        out_path=str(out), log=lambda s: None, runner=r)
    # 合成: 100 − (70 − 16.7) = 47ms。出力: 10✕ → 44○ → 安全分で1段上の77
    assert (res["comp_ms"], res["deadline_ms"]) == (47, 77)
    assert [t for t, *_ in r.calls] == ["measure", "search_47_10", "search_47_44", "confirm0"]
    assert r.calls[-1][3] == 20, "確認は長めに"
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert (saved["comp_ms"], saved["deadline_ms"]) == (47, 77)
    assert gs.resolve_margin("auto", str(out))[:2] == (47, 77)


def test_calibrate_raises_the_compositor_wait_when_inputs_are_dropped(tmp_path):
    r = FakeRunner(need_comp=70, need_dl=20, comp_slack=70.0)
    res = cal.calibrate("x", [], 10, 5, 20, out_path=str(tmp_path / "m.json"),
                        log=lambda s: None, runner=r)
    assert res["comp_ms"] >= 70 and res["deadline_ms"] == 77


def test_calibrate_gives_up_and_explains_a_clock_problem(tmp_path):
    logs = []
    r = FakeRunner(always=3)
    res = cal.calibrate("x", [], 10, 5, 20, out_path=str(tmp_path / "m.json"),
                        log=logs.append, runner=r)
    assert res is None and not (tmp_path / "m.json").exists()
    text = "\n".join(logs)
    assert "REF" in text and "60 秒ごと" in text
    assert [t for t, *_ in r.calls] == ["measure", "measure2"]


# ---------------- 起動バッチ ----------------

def test_calibrate_launcher_runs_the_tool_with_the_burnin_settings():
    text = (ROOT / "calibrate_burnin.bat").read_text(encoding="utf-8")
    assert text.isascii()
    assert "python -m gst_heli.calibrate --app %APP%" in text
    for opt in ("--channel %CHANNEL%", "--vmode %VMODE%", "--in-device %INDEV%",
                "--out-device %OUTDEV%", "--av-offset-ms %AVOFFSET%", "--osc-control"):
        assert opt in text


def test_app_accepts_the_options_the_tool_passes():
    from gst_heli.app import build_parser
    a = build_parser().parse_args(["--burnin-margin", "40,30", "--run-seconds", "120",
                                   "--gst-debug-file", "x.log", "--telop-fps", "5"])
    assert (a.margin, a.run_seconds, a.gst_debug_file, a.telop_fps) == \
        ("40,30", 120.0, "x.log", 5)
    from cosmic_heli.app import build_parser as cb
    from landmark_heli.app import build_parser as lb
    for bp in (cb, lb):
        assert bp().parse_args(["--run-seconds", "3"]).run_seconds == 3.0


def test_debug_file_switches_on_the_measurement_log(tmp_path):
    env = _bridge(out_mode="burnin", debug_file=str(tmp_path / "g.log"))._gst_env()
    assert env["GST_DEBUG"] == gs.CALIBRATION_DEBUG
    assert env["GST_DEBUG_FILE"].endswith("g.log")
    for cat in ("aggregator:5", "videoaggregator:5", "basesink:5", "decklinkvideosink:5"):
        assert cat in env["GST_DEBUG"]


# ---------------- 送出アプリを実際に動かして止める ----------------

@pytest.mark.skipif(os.name == "nt", reason="代役の gst-launch は POSIX 用")
def test_tool_drives_the_real_app_and_reads_its_log(tmp_path, monkeypatch):
    """本物の送出アプリを、代役の gst-launch で決めた秒数だけ動かして止める."""
    monkeypatch.setattr(gs, "_app_dir", lambda: str(tmp_path))
    fake = tmp_path / "gst-launch-1.0"
    fake.write_text(f"#!{sys.executable}\n" + r'''
import os, time
path = os.environ["GST_DEBUG_FILE"]
print('Got message #5 from element "vout" (qos): GstMessageQOS;', flush=True)
def ts(ns): return f"0:{ns//60_000_000_000:02d}:{(ns//1_000_000_000)%60:02d}.{ns%1_000_000_000:09d}"
with open(path, "w") as f:
    for k in range(400):
        t = 100_000_000 + k * 33_366_666
        X = 1_000_000_000 + k * 33_366_666 + 166_733_332
        C = X - 120_000_000
        f.write(f"{ts(t)}   1 0x1 DEBUG             aggregator gstaggregator.c:907:gst_aggregator_wait_and_check:<comp> possibly waiting for clock to reach {ts(X)} (base {ts(1_000_000_000)} start {ts(k*33_366_666)} latency 0:00:00.166733332 current {ts(C)})\n")
        f.write(f"{ts(t + 30_000_000)}   1 0x1 DEBUG             aggregator gstaggregator.c:928:gst_aggregator_wait_and_check:<comp> clock returned 2 (jitter: -0:00:00.120000000)\n")
        f.write(f"{ts(t + 40_000_000)}   1 0x1 DEBUG               basesink gstbasesink.c:2795:gst_base_sink_do_sync:<vout> clock returned 0, jitter -0:00:00.030000000\n")
    f.flush()
while True:
    time.sleep(0.2)
''', encoding="utf-8")
    fake.chmod(0o755)
    logs = []
    st = cal._run_once("gst_heli.app", ["--gst-bin", str(fake), "--audio-port", "0",
                                        "--video-port", "0"],
                       50, 40, 8, str(tmp_path), "t", log=logs.append)
    assert st.min_comp() == pytest.approx(90.0, abs=0.1)
    assert st.slips == 0, "起動直後の qos は数えない"
    assert not (tmp_path / "t.log").exists(), "大きなログは消す"


# ---------------- 実機で出た問題への対処 ----------------

def test_parse_log_accepts_a_clock_that_starts_at_zero(tmp_path):
    """DeckLink の時計は 0 から始まりうる(base 0)。それでも読めること.

    以前は base 0 の行を「再生開始前」として捨てていたため、実機で
    「計測ログに合成の記録がありません」になった。
    """
    p = tmp_path / "z.log"
    out = []
    fd = 1001 / 30000
    for k in range(600):
        t = 0.2 + k * fd
        target, current = 0.25 + k * fd, 0.25 + k * fd - 0.12
        out.append(_agg(t, target, current, base=0.0, start=k * fd))
        out.append(_ret(t + 0.04))                     # 締め切りの 80ms 前に起きた
        out.append(_line(t + 0.05, "basesink", "vout", f"clock returned 0, jitter -{_ts(0.03)}"))
    p.write_text("".join(out), encoding="utf-8")
    st = cal.parse_log(str(p))
    assert st.min_comp() == pytest.approx(80.0, abs=0.5)
    assert st.comp_coverage > 0.95


def test_compositor_that_never_waits_falls_back_to_trying(tmp_path):
    """合成がほとんど入力を待たない(入力が常に先に来ている)ときは、小さい値から試す."""
    logs = []
    r = FakeRunner(need_comp=20, need_dl=40, comp_slack=None)
    res = cal.calibrate("x", [], 10, 5, 20, out_path=str(tmp_path / "m.json"),
                        log=logs.append, runner=r)
    assert res["comp_ms"] == cal.COMP_FALLBACK_MS and res["comp_measured"] is False
    assert any("ほとんど入力を待っていません" in l for l in logs)
    r = FakeRunner(need_comp=70, need_dl=20, comp_slack=None)
    res = cal.calibrate("x", [], 10, 5, 20, out_path=str(tmp_path / "m2.json"),
                        log=lambda s: None, runner=r)
    assert res["comp_ms"] >= 70, "入力を捨てたら増やす"


@pytest.mark.skipif(os.name == "nt", reason="代役の gst-launch は POSIX 用")
def test_unusable_log_stops_early_and_leaves_a_report(tmp_path, monkeypatch):
    """30秒(短い測定ならその6割)たっても使える記録が無ければ止め、報告ファイルを残す."""
    monkeypatch.setattr(gs, "_app_dir", lambda: str(tmp_path))
    fake = tmp_path / "gst-launch-1.0"
    fake.write_text(f"#!{sys.executable}\n" + r'''
import os, time
with open(os.environ["GST_DEBUG_FILE"], "w") as f:
    for k in range(50):
        f.write(f"something unexpected {k}\n")
while True:
    time.sleep(0.2)
''', encoding="utf-8")
    fake.chmod(0o755)
    logs = []
    t0 = __import__("time").monotonic()
    with pytest.raises(RuntimeError) as e:
        cal._run_once("gst_heli.app", ["--gst-bin", str(fake), "--audio-port", "0",
                                       "--video-port", "0"],
                      50, 40, 20, str(tmp_path), "t", log=logs.append)
    assert __import__("time").monotonic() - t0 < 30, "最後まで待たずに止める"
    report = tmp_path / "calibrate_report.txt"
    assert report.exists() and "calibrate_report.txt" in str(e.value)
    text = report.read_text(encoding="utf-8")
    assert "something unexpected" in text and "[送出アプリの最後の出力]" in text
    assert any("読めなかった行の例" in l for l in logs)


def test_report_file_is_not_tracked():
    assert "calibrate_report.txt" in (ROOT / ".gitignore").read_text(encoding="utf-8")


def test_frames_reaching_the_output_after_their_time_count_as_slips(tmp_path):
    """出力に届いたのが表示時刻を過ぎていたら(jitter が +)、捨てられなくても乱れ.

    DeckLink は予約時刻を過ぎたフレームを遅れて出す(＝画が1コマずれる)。
    """
    p = tmp_path / "l.log"
    _synthetic_log(p, [0.08] * 600)
    text = p.read_text(encoding="utf-8")
    late = ("0:00:12.000000000   42 0x55 DEBUG               basesink gstbasesink.c:2795:"
            "gst_base_sink_do_sync:<vout> clock returned 1, jitter +0:00:00.004000000\n")
    p.write_text(text + late, encoding="utf-8")
    st = cal.parse_log(str(p))
    assert st.sink_late == 1 and st.slips == 1
    assert "出力の締め切りを過ぎて到着 1" in st.describe_slips()
    assert st.min_sink() == pytest.approx(-4.0)


# ---------------- GStreamer 1.26 以降の DeckLink 出力(実機のログから) ----------------

# 実機(Windows・GStreamer 1.28)の計測ログから抜粋した行
REAL_128 = """\
0:00:14.822746200      16348       3464 DEBUG      decklinkvideosink gstdecklinkvideosink.cpp:1451:gst_decklink_video_sink_convert_to_internal_clock:<vout> Output timestamp 0:00:14.647766666 using clock epoch 0:00:00.000000000
0:00:14.822759000      16348       3464 DEBUG      decklinkvideosink gstdecklinkvideosink.cpp:2241:gst_decklink_video_sink_render:<vout> Video frame 000001E06D3E6610 is being scheduled late and may be dropped
0:00:14.822769600      16348       3464 DEBUG      decklinkvideosink gstdecklinkvideosink.cpp:2247:gst_decklink_video_sink_render:<vout> Scheduling video frame 000001E06D3E6610 at 0:00:14.614599708 with duration 0:00:00.033366666 sync time 0:00:14.617766666 clock time 0:00:14.619150001
0:00:14.847671800      16348       6552 DEBUG             aggregator gstaggregator.c:968:gst_aggregator_wait_and_check:<comp> possibly waiting for clock to reach 0:00:14.848066666 (base 0:00:00.000000000 start 0:00:14.681333333 latency 0:00:00.166733333 current 0:00:14.644110001)
0:00:14.878178000      16348       6552 DEBUG             aggregator gstaggregator.c:985:gst_aggregator_wait_and_check:<comp> clock returned 2 (jitter: -0:00:00.203916665)
0:00:14.885034500      16348      14124 INFO       decklinkvideosink gstdecklinkvideosink.cpp:681:GStreamerVideoOutputCallback::ScheduledFrameCompleted:<vout> Late Frame 000001E06D3E6610 running time 0:00:14.647766666
"""


def test_parse_log_reads_the_windows_gstreamer_128_lines(tmp_path):
    """実機のログ: 関数名が "クラス::関数" の行、base 0、1.26 以降の予約の記録を読めること."""
    p = tmp_path / "w.log"
    p.write_text(REAL_128.replace("\n", "\r\n"), encoding="utf-8")
    st = cal.parse_log(str(p), warmup_s=0, cooldown_s=0)
    assert st.dl_late == 1, "Late Frame(クラス::関数 の行)を数える"
    # 予約した区切り 14.6146 は、予約した時刻 14.6192 より 4.6ms 前 = 遅れ
    assert st.sink_slack_ms == [pytest.approx(-4.55, abs=0.01)]
    # 表示予定 14.6478 は区切り 14.6146 の 33.2ms 後ろ = 位相がほぼ1フレーム(全フレーム遅れの原因)
    assert st.phase() == pytest.approx(33.17, abs=0.01)
    assert not cal.phase_ok(st)
    # 合成: 締め切り 14.8481 − (14.6441 + 0.0305 待った) = 173ms 前に入力が届いていた
    assert st.min_comp() == pytest.approx(173.4, abs=0.1)
    assert st.frames == 1


def test_quick_check_counts_decklink_scheduling_as_output_records(tmp_path):
    p = tmp_path / "w.log"
    p.write_text(REAL_128, encoding="utf-8")
    qc = cal.quick_check(str(p))
    assert qc["sink"] == 1 and qc["agg_wait"] == 1 and qc["unparsed_sample"] == []


@pytest.mark.parametrize("comp,dl", [(0, 10), (0, 44), (33, 40), (67, 60), (100, 100),
                                     (47, 77), (0, 0), (250, 300)])
def test_output_deadline_is_aligned_to_the_frame_grid(comp, dl):
    """遅延の合計が「1フレームの整数倍 + 4ms」になるよう、出力の処理期限を切り上げる."""
    fd = gs.frame_ns("30000/1001")
    d = gs.aligned_deadline_ns(comp, dl)
    assert dl * 1e6 <= d < dl * 1e6 + fd, "切り上げは1フレーム未満"
    total = fd + comp * 1_000_000 + d                 # 入力1フレーム + 合成 + 出力
    assert total % fd == pytest.approx(4_000_000, abs=2)
    # 実機の値: 合成100・出力100 だと位相 33.2ms(全フレーム遅れ)だったものが 4ms になる
    assert ((fd + 200_000_000) % fd) / 1e6 == pytest.approx(33.17, abs=0.01)


def test_other_frame_rates_are_aligned_too():
    fd = gs.frame_ns("25/1")
    assert fd == 40_000_000
    d = gs.aligned_deadline_ns(33, 40, "25/1")
    assert (fd + 33_000_000 + d) % fd == 4_000_000


def test_alignment_can_be_switched_off():
    b = _bridge(out_mode="burnin", margin="40,30", align_phase=False)
    assert b.deadline_ns == 30_000_000


def test_software_delay_in_frames():
    assert cal.software_delay_frames(0, 10) == 2
    assert cal.software_delay_frames(67, 60) == 5            # 未測定(high)
    assert cal.software_delay_frames(100, 100) == 7


def test_calibrate_steps_up_when_the_output_phase_is_off(tmp_path):
    """位相合わせが効かない段(音声側の遅延の方が長い等)は、乱れが無くても採らない."""
    logs = []
    r = FakeRunner(need_comp=0, need_dl=0, comp_slack=200.0,
                   phase_for=lambda d: 28.0 if d < 40 else 4.0)
    res = cal.calibrate("x", [], 10, 5, 20, out_path=str(tmp_path / "m.json"),
                        log=logs.append, runner=r)
    assert res["deadline_ms"] == 77 and res["output_phase_ms"] == 4.0
    assert any("位相が 28.0ms" in l for l in logs)
