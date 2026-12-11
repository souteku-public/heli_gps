"""GStreamer版 ヘリGPSスーパー送出アプリ(TouchDesigner不要).

音源:  SDIエンベデッド音声(decklink) または WAV/映像ファイル
出力:  Fill&Key SDI(decklink) または プレビューPNG連番

制御:  control_ui.py と同じ OSC プロトコル(/heli/ctrl/*)で live 変更可
状態:  /heli/super /heli/position /heli/status を 127.0.0.1:9002 へ送出

使用例:
    # 実機(SDI入力→Fill&Key出力)
    python -m gst_heli.app --source decklink --output decklink

    # ハード無しでロジック確認(WAV→プレビューPNG)
    python -m gst_heli.app --source wav --wav test.wav --output preview \
        --preview-dir out --duration 10
"""

from __future__ import annotations

import argparse
import queue
import socket
import threading
import time

import numpy as np

from nnn_decoder.osc import OscSender, osc_parse

from .decoder_core import HeliConfig, HeliDecoder
from .renderer import (CLOCK_DATES, LAYER_KEYS, LayerSet, SuperRenderer,
                       SuperStyle, build_layers, clock_text, stack_vertically)


class OscControl:
    """control_ui.py からの /heli/ctrl/* を受けて cfg/style を更新.

    レイヤ別の設定は接頭辞で振り分ける:
        Super* … 住所テロップ(接頭辞なしの旧名も住所レイヤへ)
        Clock* … 時刻
        Station* … 局名
    例: /heli/ctrl/Clockfontsize, /heli/ctrl/Stationposx
    """

    # 接頭辞 → レイヤ名。長い方から順に照合する(Station が St... と衝突しないよう)
    _LAYER_PREFIX = (("Station", "station"), ("Clock", "clock"), ("Super", "addr"))

    def __init__(self, cfg: HeliConfig, style: SuperStyle, port: int = 9001,
                 on_change=None, layers: LayerSet | None = None):
        self.cfg = cfg
        self.style = style          # 住所レイヤ(= layers.addr と同一オブジェクト)
        self.layers = layers        # LayerSet(時刻・局名を含む). Noneなら住所のみ
        # 見た目・住所設定が変わったら呼ぶ(描画キャッシュ破棄の合図)。
        # これが無いと、文字列が変わるまで新しい見た目が反映されない。
        self.on_change = on_change
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("0.0.0.0", port))
        self._sock.settimeout(0.3)
        self._stop = False
        # 色は成分ごとに届くので、レイヤ別に途中経過を持っておく
        self._color: dict[str, list] = {}
        self._stroke: dict[str, list] = {}
        threading.Thread(target=self._loop, daemon=True).start()

    # ---- レイヤの取得 ----
    def _style_of(self, layer: str) -> SuperStyle | None:
        if layer == "addr":
            return self.style
        if self.layers is None:
            return None
        return self.layers.style(layer)

    def _apply_layer(self, layer: str, name: str, val) -> None:
        """1レイヤぶんの見た目設定を適用する(接頭辞を外した名前で来る)."""
        s = self._style_of(layer)
        if s is None:
            return
        if name == "Fontsize":
            s.font_size = max(6, int(float(val)))
        elif name == "Alignx":
            s.align_x = val
        elif name == "Aligny":
            s.align_y = val
        elif name == "Posx":
            s.margin_x = int(float(val))
        elif name == "Posy":
            s.margin_y = int(float(val))
        elif name == "Fontpath":
            s.font_path = val or None       # UIが実ファイルパスを直接指定
        elif name == "Font":
            # 旧: フォント名からの推測(Fontpath未使用のとき用)
            if val:
                p = _font_name_to_path(val)
                if p:
                    s.font_path = p
        elif name == "Strokewidth":
            s.stroke_width = max(0, int(float(val)))
        elif name == "Fontweight":
            s.font_weight = val or "Bold"
        elif name == "Opacity":
            # 0.0〜1.0 で受ける(UIは%表示)
            s.opacity = int(max(0.0, min(1.0, float(val))) * 255)
        elif name in ("Fontcolorr", "Fontcolorg", "Fontcolorb"):
            idx = {"Fontcolorr": 0, "Fontcolorg": 1, "Fontcolorb": 2}[name]
            cur = self._color.setdefault(layer, list(s.color))
            cur[idx] = int(max(0.0, min(1.0, float(val))) * 255)
            s.color = tuple(cur)
        elif name in ("Strokecolorr", "Strokecolorg", "Strokecolorb"):
            idx = {"Strokecolorr": 0, "Strokecolorg": 1, "Strokecolorb": 2}[name]
            cur = self._stroke.setdefault(layer, list(s.stroke_color))
            cur[idx] = int(max(0.0, min(1.0, float(val))) * 255)
            s.stroke_color = tuple(cur)

    def _apply(self, name, val):
        c = self.cfg
        # ---- 住所判定・復調まわり(レイヤとは無関係) ----
        if name == "Geomode":
            c.geo_mode = val          # 反映には再起動が必要(geocoderはmode固定)
            return
        if name == "Addrlevel":
            c.addr_level = val
            return
        if name == "Addrdroppref":           # 「千葉県」→「千葉」
            c.drop_pref_suffix = bool(int(float(val)))
            return
        if name == "Addrdropmuni":           # 「鴨川市」→「鴨川」
            c.drop_muni_suffix = bool(int(float(val)))
            return
        if name == "Addrsep":                # 都道府県と市区町村の区切り
            c.addr_sep = val or ""
            return
        if name == "Addroffshore":           # 海上のときの語("沖"/"沿岸"/空)
            c.offshore_suffix = val or ""
            return
        if name == "Addrsuffix":             # 末尾の語("上空"など)
            c.addr_suffix = val or ""
            return
        if name == "Addrsuffixon":           # 末尾の語を付けるか
            c.addr_suffix_on = bool(int(float(val)))
            return
        if name == "Addroffshoredrop":       # 海上では末尾の語を付けない
            c.offshore_drop_suffix = bool(int(float(val)))
            return
        if name == "Textformat":
            c.text_format = val or "{address}{suffix}"
            return
        if name == "Staletext":
            c.stale_text = val
            return
        if name == "Keyon":                  # スーパー出力 ON/OFF(Key)
            on = bool(int(float(val)))
            if on != c.key_on:
                print(f"[key] スーパー出力 {'ON' if on else 'OFF(Key OFF)'}", flush=True)
            c.key_on = on
            return
        if name == "Manualtext":             # 地名の手入力(文字)
            c.manual_text = val or ""
            return
        if name == "Manualon":               # 手入力を自動の住所より優先して出す
            c.manual_on = bool(int(float(val)))
            return
        if name == "Audiochan":
            c.channel = int(val)
            return
        # ---- レイヤのON/OFF・固有設定 ----
        if self.layers is not None:
            ls = self.layers
            if name in ("Superon", "Clockon", "Stationon"):
                setattr(ls, {"Superon": "addr_on", "Clockon": "clock_on",
                             "Stationon": "station_on"}[name],
                        bool(int(float(val))))
                return
            if name == "Clockformat":
                ls.clock_format = val if val in ("hm", "hms") else "hm"
                return
            if name == "Clockdate":
                ls.clock_date = val if val in CLOCK_DATES else "off"
                return
            if name == "Stationtext":
                ls.station_text = val or ""
                return
        # ---- 地図スーパーは廃止 ----
        # 地図を放送映像に重ねる経路は**存在しません**。古いUIから Map* が
        # 届いても何もしない(誤って映像に出さないため)。
        # PC画面で位置を見るには control_ui の「地図」ボタンを使う。
        if name.startswith("Map"):
            return
        # ---- レイヤ別の見た目(接頭辞つき) ----
        for prefix, layer in self._LAYER_PREFIX:
            if name.startswith(prefix):
                # 接頭辞を外した残り("fontsize" 等)を旧名の綴り("Fontsize")へ揃える
                self._apply_layer(layer, name[len(prefix):].capitalize(), val)
                return
        # ---- 接頭辞なしの旧名 = 住所レイヤ(後方互換) ----
        self._apply_layer("addr", name, val)


    def _loop(self):
        while not self._stop:
            try:
                data, _ = self._sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            addr, args = osc_parse(data)
            if addr.startswith("/heli/ctrl/") and args:
                try:
                    self._apply(addr.rsplit("/", 1)[-1], args[0])
                    if self.on_change:
                        self.on_change()   # 次フレームで即再描画させる
                except Exception:
                    pass

    def close(self):
        self._stop = True


def _font_name_to_path(name: str):
    """フォント名(UI選択)→ Windowsのフォントファイルパス(概略対応)."""
    import os
    table = {
        # 再配布可(OFL)を優先
        "Noto Sans JP Bold": "NotoSansJP-Bold.otf",
        "Noto Sans JP": "NotoSansJP-Regular.otf",
        # 環境依存(EULA要確認)
        "Yu Gothic UI": "YuGothM.ttc", "Yu Gothic": "YuGothB.ttc",
        "Meiryo": "meiryo.ttc", "MS Gothic": "msgothic.ttc",
        "BIZ UDPGothic": "BIZ-UDPGothicR.ttc", "游明朝": "yumin.ttf",
        "MS Mincho": "msmincho.ttc",
    }
    fn = table.get(name)
    if fn:
        p = os.path.join(r"C:\Windows\Fonts", fn)
        if os.path.exists(p):
            return p
    return None


class StatusSender:
    """control_ui へ状態を送る.

    位置(/heli/position)と測位状態(/heli/status)は住所文字が変わらなくても
    受信が続く限り定期的(既定 0.5秒ごと)に送り続ける。こうしないと
    control_ui 側が「受信途絶」表示になり、緯度経度もフリーズしてしまう。
    スーパー文字(/heli/super)は変化したときだけ送る。
    """

    def __init__(self, host="127.0.0.1", port=9002, interval_s: float = 0.5):
        try:
            self._osc = OscSender(host, port)
        except Exception:
            self._osc = None
        self._last_text = None
        self._interval = interval_s
        self._last_send = 0.0

    def send(self, decoder: HeliDecoder, text: str):
        if self._osc is None:
            return
        now = time.monotonic()
        text_changed = text != self._last_text
        # 文字が変わらない間引き送信(受信途絶表示・座標フリーズを防ぐ)
        if not text_changed and (now - self._last_send) < self._interval:
            return
        self._last_send = now
        st = decoder.status()
        try:
            # スーパー出力 ON/OFF(Key)。制御UIはこれで表示を合わせる
            self._osc.send_raw("/heli/key", int(bool(decoder.cfg.key_on)))
            if st["lat"] is not None:
                self._osc.send_raw("/heli/position", float(st["lat"]),
                                   float(st["lon"]), float(st["alt"]))
                # 受信状態(1=受信中/0=途絶)を先頭に付けて送る。
                # 定期送信で接続は保ちつつ、UIは実際の受信可否を表示できる。
                self._osc.send_raw("/heli/status", int(bool(st["receiving"])),
                                   int(st["fix"] or 0),
                                   int(st["sats"] if st["sats"] is not None else -1))
            if text_changed:
                self._last_text = text
                self._osc.send_raw("/heli/super", text)
        except Exception:
            pass


def make_engine(args, *, make_decoder=None, status_cls=None, ctrl_cls=None):
    """復調・住所・描画・OSC制御をまとめて用意し、current_frame等を返す.

    本番送出(app)とプレビュー(preview)で共有する。

    音声4ch(マップ通信データ)用の別アプリ(cosmic_heli)も、描画・送出は
    ここを使う。差し替えるのは次の3つだけ:
      make_decoder(args) -> (cfg, decoder)   復調と「どの位置を出すか」
      status_cls                              制御UIへ送る状態
      ctrl_cls                                制御UIから受ける設定
    """
    status_cls = status_cls or StatusSender
    ctrl_cls = ctrl_cls or OscControl
    short = getattr(args, "addr_style", "full") == "short"
    if make_decoder is not None:
        cfg, decoder = make_decoder(args)
    else:
        cfg = HeliConfig(fs=args.rate, baud=args.baud, channel=args.channel,
                         geo_mode=args.geo_mode, addr_level=args.addr_level,
                         datum=getattr(args, "datum", "wgs84"),
                         stale_timeout=getattr(args, "stale_timeout", 5.0),
                         hold_timeout=getattr(args, "hold_timeout", 15.0),
                         drop_pref_suffix=short, drop_muni_suffix=False,
                         addr_sep="・" if short else "",
                         addr_suffix_on=not getattr(args, "no_addr_suffix", False),
                         offshore_min_m=getattr(args, "offshore_min_m", 1000.0))
        decoder = None
    style = SuperStyle(font_size=args.font_size)
    # 住所・時刻・局名の3レイヤ。住所レイヤは style と同一オブジェクトにして、
    # 接頭辞なしの旧OSC名(Fontsize 等)がそのまま住所に効くようにする。
    layers = LayerSet(addr=style)
    clock = getattr(args, "clock", "")
    if clock:                              # 未指定なら LayerSet の既定のまま
        layers.clock_on = clock != "off"
        if layers.clock_on:
            layers.clock_format = clock
    layers.clock_date = getattr(args, "clock_date", "off")
    station = getattr(args, "station_text", None)
    if station is not None:                # 未指定なら既定("日本テレビ")のまま
        layers.station_text = station
        layers.station_on = bool(station)
    if decoder is None:
        decoder = HeliDecoder(cfg)
    renderer = SuperRenderer(args.width, args.height, style)
    status = status_cls(args.status_host, args.status_port)
    blank = np.zeros((args.height, args.width, 4), np.uint8)
    cache = {"sig": None, "telop": blank, "frame": blank,
             "text": None, "style_ver": 0}

    def mark_dirty():
        # 見た目/住所の設定が変わった。次フレームで再描画。
        cache["style_ver"] += 1

    ctrl = (ctrl_cls(cfg, style, args.ctrl_port, on_change=mark_dirty,
                     layers=layers)
            if args.osc_control else None)

    def current_frame():
        """放送に出すフレーム。**文字レイヤだけ**で、地図は一切合成しない."""
        text = decoder.current_text()
        ver = cache["style_ver"]
        # 「どのレイヤに何が出ているか」+ 見た目バージョン を合図に再描画する。
        # 見た目バージョンが無いと「決定」を押しても文字が変わるまで反映されない。
        # 時刻は毎秒(分表示なら毎分)ここで文字列が変わる。
        lays = build_layers(layers, text)
        sig = (ver,) + tuple((l.key, l.text) for l in lays)
        if sig != cache["sig"]:
            cache["sig"] = sig
            cache["text"] = text
            # レイヤ単位でキャッシュしているので、変わったレイヤだけ描き直される
            cache["frame"] = renderer.render_layers(lays)
        # 位置・状態は受信中は定期的に送る(StatusSender側で間引き)。
        # 住所文字が安定しても control_ui が途絶表示にならないようにするため。
        status.send(decoder, text)
        if not cfg.key_on:
            # スーパー OFF(Key OFF): 全面透明のフレームを出す。いつも同じ配列を
            # 返すので、送出側の変換(BGRA/AYUV)は1回だけで済む
            return blank
        return cache["frame"]

    return dict(cfg=cfg, style=style, layers=layers,
                decoder=decoder, renderer=renderer,
                status=status, ctrl=ctrl, cache=cache,
                current_frame=current_frame)


def run(args, **engine_kw):
    eng = make_engine(args, **engine_kw)
    decoder, renderer = eng["decoder"], eng["renderer"]
    ctrl, cache, current_frame = eng["ctrl"], eng["cache"], eng["current_frame"]

    # ---- ファイル(WAV)モードはハード不要 ----
    if args.source == "wav":
        _run_file_mode(args, decoder, renderer, current_frame, cache)
        if ctrl:
            ctrl.close()
        decoder.close()
        return

    # ---- 実機(decklink) ----
    if args.backend == "subprocess":
        # PyGObject不要: gst-launchサブプロセス + TCP
        from .gst_subprocess import GstSubprocessBridge
        bridge = GstSubprocessBridge(
            current_frame,
            lambda arr, n: decoder.feed_interleaved(arr, n),
            in_device=args.in_device, out_device=args.out_device,
            channels=args.channels, rate=int(args.rate),
            width=args.width, height=args.height, mode=args.mode,
            keyer=args.keyer, vconnection=args.vconnection, vmode=args.vmode,
            audio_port=args.audio_port, video_port=args.video_port,
            gst_bin=args.gst_bin, interlace=not args.no_interlace,
            deinterlace=args.deinterlace,
            out_mode=args.output_mode, av_offset_ms=args.av_offset_ms,
            comp_format=getattr(args, "comp_format", "auto"),
            margin=getattr(args, "margin", "auto"),
            telop_fps=getattr(args, "telop_fps", 10),
            debug_file=getattr(args, "gst_debug_file", None),
            drop_monitor=not getattr(args, "no_drop_monitor", False),
            audio_only=getattr(args, "audio_only", False))
        try:
            bridge.start()
        except Exception as e:
            from .gst_subprocess import PortError
            print("\n" + "=" * 60, flush=True)
            print("  起動できませんでした", flush=True)
            print("=" * 60, flush=True)
            print(f"  {e}", flush=True)
            if isinstance(e, PortError):
                print("-" * 60, flush=True)
                print("  ・ヘリGPSの別の窓（送出本体／プレビュー）が開いていませんか。"
                      "全部閉じてからやり直してください", flush=True)
                print("  ・それでも直らない場合は、バッチの AUDIOPORT / VIDEOPORT を"
                      "別の番号に変えてください", flush=True)
            print("=" * 60 + "\n", flush=True)
            raise SystemExit(1)
        if getattr(args, "audio_only", False):
            _audio_only_banner(args)
            threading.Thread(target=_audio_only_report, args=(decoder,),
                             daemon=True).start()
        run_s = float(getattr(args, "run_seconds", 0) or 0)
        if run_s > 0:
            # calibrate 用: 決めた時間だけ動かして止め、乱れの合計を1行で出す
            threading.Timer(run_s, bridge.stop).start()
        try:
            bridge.wait()
        except KeyboardInterrupt:
            pass
        finally:
            bridge.stop()
        if run_s > 0:
            import json as _json
            print("[drop-summary] " + _json.dumps(bridge.drop_summary(),
                                                  ensure_ascii=False), flush=True)
    else:
        # PyGObject(gi)方式
        from .gst_io import DecklinkFillKeyOut, DecklinkAudioIn, main_loop
        out = DecklinkFillKeyOut(current_frame, device_number=args.out_device,
                                 mode=args.mode, width=args.width, height=args.height,
                                 keyer=args.keyer) if args.output == "decklink" else None
        if out:
            out.start()
        audio = DecklinkAudioIn(device_number=args.in_device, channels=args.channels,
                                rate=int(args.rate),
                                on_samples=lambda arr, n: decoder.feed_interleaved(arr, n))
        audio.start()
        loop = main_loop()
        try:
            loop.run()
        except KeyboardInterrupt:
            pass
        finally:
            audio.stop()
            if out:
                out.stop()

    if ctrl:
        ctrl.close()
    decoder.close()


def _audio_only_banner(args):
    print("=" * 62, flush=True)
    print("  GPS受信チェック（SDI出力なし・切り分け用）", flush=True)
    print(f"  入力デバイス={args.in_device}  接続={args.vconnection}  "
          f"映像mode={args.vmode}", flush=True)
    print(f"  GPS音声ch={args.channel + 1}(CH{args.channel + 1})  "
          f"入力ch数={args.channels}  baud={args.baud}", flush=True)
    print("-" * 62, flush=True)
    print("  [audio] ch levels … 各chの音量。GPSのchだけ値が立っていればOK", flush=True)
    print("  [gps]   packets   … 増えていけば復調できています", flush=True)
    print("  終了するには Ctrl+C またはこの窓を閉じてください", flush=True)
    print("=" * 62, flush=True)


def _audio_only_report(decoder, interval_s: float = 2.0):
    """切り分けモードで、復調状況を定期的に表示する."""
    last = -1
    while True:
        time.sleep(interval_s)
        n = decoder.packets_ok
        st = decoder.status()
        if n != last:
            last = n
            print(f"  [gps] packets={n}  受信={st['receiving']}  "
                  f"住所={st['address'] or '—'}", flush=True)
        elif n == 0:
            print("  [gps] packets=0 … まだ1つも復調できていません"
                  "（音声chと入力レベルを確認してください）", flush=True)


def _run_file_mode(args, decoder, renderer, current_frame, cache):
    """ハード無しの検証用: WAVを実時間投入し、プレビューPNGを定期保存."""
    import os
    from nnn_decoder.cli import read_wav

    x, fs = read_wav(args.wav, str(args.channel + 1) if args.channels > 1 else "left")
    decoder.cfg.fs = fs
    # 復調器はfsで作成済み。fsが違えば作り直し
    if abs(fs - args.rate) > 1:
        decoder.set_sample_rate(fs)

    os.makedirs(args.preview_dir, exist_ok=True)
    block = int(fs * 0.1)  # 100ms刻みで実時間投入
    n_blocks = len(x) // block
    saved = 0
    t0 = time.monotonic()
    for i in range(n_blocks):
        decoder.feed(x[i * block:(i + 1) * block])
        # 1秒ごとにプレビュー保存
        if i % 10 == 0:
            frame = current_frame()
            from PIL import Image
            Image.fromarray(frame).save(os.path.join(args.preview_dir, f"super_{saved:04d}.png"))
            saved += 1
            print(f"[{i*0.1:6.1f}s] super={cache['text']!r}  status={decoder.status()['receiving']}")
        if args.realtime:
            target = t0 + (i + 1) * 0.1
            dt = target - time.monotonic()
            if dt > 0:
                time.sleep(dt)
        if args.duration and i * 0.1 >= args.duration:
            break
    print(f"プレビュー {saved} 枚を {args.preview_dir} に保存しました。")


def build_parser():
    ap = argparse.ArgumentParser(description="GStreamer版 ヘリGPSスーパー送出")
    ap.add_argument("--source", choices=["decklink", "wav"], default="decklink")
    ap.add_argument("--output", choices=["decklink", "preview"], default="decklink")
    ap.add_argument("--wav", help="--source wav のときの入力ファイル")
    ap.add_argument("--preview-dir", default="preview_out")
    ap.add_argument("--duration", type=float, default=0, help="file mode: 秒数(0=全部)")
    ap.add_argument("--realtime", action="store_true", help="file mode: 実時間で投入")

    ap.add_argument("--rate", type=float, default=48000)
    ap.add_argument("--baud", type=int, default=1200, choices=[1200, 2400])
    ap.add_argument("--channels", type=int, default=8, help="入力音声ch数")
    ap.add_argument("--channel", type=int, default=2, help="GPS音声ch(0始まり)")
    ap.add_argument("--geo-mode", default="offline", choices=["offline", "auto", "online"])
    ap.add_argument("--addr-level", default="muni",
                    choices=["pref", "muni", "city", "citygun", "town"])
    ap.add_argument("--datum", default="wgs84", choices=["wgs84", "tokyo"],
                    help="NNN座標の測地系。wgs84=変換なし(既定) / tokyo=WGS84へ変換")
    ap.add_argument("--font-size", type=int, default=72)
    ap.add_argument("--clock", default="", choices=["", "off", "hm", "hms"],
                    help="時刻スーパー: off=出さない(既定) / hm=分まで / hms=秒まで。"
                         "時刻は送出PCの時計。放送に出すならNTP同期必須")
    ap.add_argument("--clock-date", default="off",
                    choices=["off", "slash", "kanji"],
                    help="時刻に日付を付ける: off(既定) / slash=11/4 / kanji=11月4日")
    ap.add_argument("--addr-style", default="short",
                    choices=["full", "short"],
                    help="short=「千葉・鴨川市上空」(既定。都道府県の接尾辞だけ省く) / "
                         "full=「千葉県鴨川市上空」(省かない)")
    ap.add_argument("--no-addr-suffix", action="store_true",
                    help="末尾の「上空」を付けない")
    ap.add_argument("--station-text", default=None,
                    help="局名スーパーの文字列(空文字=出さない。未指定=既定のまま)")
    ap.add_argument("--stale-timeout", type=float, default=5.0,
                    help="この秒数を超えたら『受信中』でないと判定")
    ap.add_argument("--hold-timeout", type=float, default=15.0,
                    help="受信途絶後も直近スーパーを保持する秒数(音声瞬断対策)")

    ap.add_argument("--width", type=int, default=1920)
    ap.add_argument("--height", type=int, default=1080)
    ap.add_argument("--mode", default="1080i5994", help="出力 信号フォーマット")
    ap.add_argument("--keyer", default="external", choices=["external", "internal", "off"])
    ap.add_argument("--output-mode", default="fillkey", choices=["fillkey", "burnin"],
                    help="fillkey=Fill&Key出し(外部キーヤー前提) / "
                         "burnin=入力映像+音声にテロップを焼き込んで1本で出力")
    ap.add_argument("--deinterlace", action="store_true",
                    help="burnin時に入力をデインタレースして合成(既定OFF=iのまま重畳)")
    ap.add_argument("--av-offset-ms", type=int, default=0,
                    help="burnin時のA/V補正[ms](+で音声を遅らせる)")
    ap.add_argument("--comp-format", default="auto",
                    help="burnin合成時の中間フォーマット。既定のautoは入力の色を"
                         "そのまま通す形式(A422、無ければAYUV)を自動で選ぶ。"
                         "空文字にすると指定なし=GStreamer任せ(色が変わります)")
    ap.add_argument("--burnin-margin", dest="margin", default="auto",
                    help="burnin時の時間の余裕。auto=calibrate_burnin.bat でこのPCで"
                         "測った値(未測定なら high)/ low / normal / high / "
                         "\"合成ms,出力ms\"。映像と音声が同じだけ遅れるので"
                         "リップシンクは変わらない")
    ap.add_argument("--telop-fps", type=int, default=10,
                    help="burnin時にテロップを送る頻度[枚/秒](既定10)")
    ap.add_argument("--run-seconds", type=float, default=0,
                    help=argparse.SUPPRESS)          # calibrate 用: N秒で止める
    ap.add_argument("--gst-debug-file", default=None,
                    help=argparse.SUPPRESS)          # calibrate 用: 計測ログの書き先
    ap.add_argument("--no-drop-monitor", action="store_true",
                    help="出力が間に合わなかったフレームの集計表示([late]行)を止める")
    ap.add_argument("--offshore-min-m", type=float, default=1000.0,
                    help="「沖」を付けるのは陸からこの距離[m]以上離れてから(既定1000)")
    ap.add_argument("--in-device", type=int, default=0)
    ap.add_argument("--out-device", type=int, default=0)
    # backend / subprocess方式のオプション
    ap.add_argument("--backend", choices=["subprocess", "gi"], default="subprocess",
                    help="subprocess=gst-launch(PyGObject不要,既定) / gi=PyGObject")
    ap.add_argument("--vconnection", default="sdi", help="映像入力コネクション(音声取得に必須)")
    ap.add_argument("--vmode", default="auto", help="映像入力mode(auto=自動検出)")
    ap.add_argument("--audio-port", type=int, default=5001)
    ap.add_argument("--video-port", type=int, default=5002)
    ap.add_argument("--gst-bin", default=None, help="gst-launch-1.0のパス(未指定は自動探索)")
    ap.add_argument("--no-interlace", action="store_true",
                    help="出力caps に interlace-mode=interleaved を付けない")
    ap.add_argument("--audio-only", action="store_true",
                    help="切り分け用: SDI出力を一切行わず、GPS音声の受信だけを確認する。"
                         "ここでGPSが受かれば入力側は正常＝原因は出力側")

    ap.add_argument("--osc-control", action="store_true", help="control_ui からの操作を受ける")
    ap.add_argument("--ctrl-port", type=int, default=9001)
    ap.add_argument("--status-host", default="127.0.0.1")
    ap.add_argument("--status-port", type=int, default=9002)
    return ap


def main():
    args = build_parser().parse_args()
    if args.source == "wav" and not args.wav:
        raise SystemExit("--source wav には --wav <file> が必要です")
    run(args)


if __name__ == "__main__":
    main()
