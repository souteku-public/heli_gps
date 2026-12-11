"""オフライン地図ウィンドウ(ヘリ位置・撮影地点プロット).

インターネット接続なしで、同梱の市区町村境界(国土数値情報由来)を
ベクター地図として描画し、現在のヘリ位置をマーカー表示する。

音声4ch版(マップ通信データ)では**撮影地点**も描く:

    赤い三角   機体(「機体」と高度[フィート]を添える)
    黄色の十字 撮影地点(推定誤差の円と、いま放送に出している文字を添える)
    点線       機体 → 撮影地点(カメラの向き)
    灰色の十字 撮影地点(参考): 計算はできたが放送には使っていない
               (標高データが無い・俯角が浅い等)

    from ui_map import MapWindow
    mw = MapWindow(root, palette)
    mw.update_position(lat, lon, address, alt=...)  # /heli/position 受信ごと
    mw.update_shot(lat, lon, error_m, label, used)   # /heli/shot 受信ごと(4ch版)

境界データの読み込み(数MB)は初回のみ・別スレッドで行う。
"""

from __future__ import annotations

import math
import threading
import tkinter as tk
from tkinter import ttk


class MapWindow:
    def __init__(self, parent, palette: dict | None = None):
        p = palette or {}
        self.bg = "#0b1020"          # 地図の地(濃紺)
        self.land = "#1b2440"        # 陸(面)
        self.line = "#3a4a78"        # 市区町村境
        self.prefc = "#64d2ff"       # 都道府県境(色を変える)
        self.heli = "#ff3b30"        # ヘリ(赤)
        self.trailc = "#ff9f0a"      # 軌跡(橙)
        self.shotc = "#ffd60a"       # 撮影地点(黄)
        self.shot_ref = "#8e8e93"    # 撮影地点(参考・灰)
        self.placec = "#30d158"      # 選んだ場所の範囲(緑)
        self.ink = "#e8e8ee"          # 地図の地は常に暗いので、文字は明るい色に固定
        self.label = "#aab4d4"       # 地名ラベル
        self._muni = None            # コード→[pref, city]

        self.top = tk.Toplevel(parent)
        self.top.title("位置の地図(オフライン・モニタ専用。放送には出ません)")
        self.top.configure(bg=p.get("bg", "#f5f5f7"))
        self.top.geometry("720x760")

        self.W, self.H = 700, 660
        self.span = 0.40             # 画面横に収める経度[度](ズームで変える)
        self.center = None           # (lon, lat)
        self.follow = tk.BooleanVar(value=True)
        self.trail: list[tuple[float, float]] = []
        self.lookup = None
        self._loading = True
        self._last_pos = None
        self._addr = ""
        self._alt = None
        self._shot = None            # (lon, lat, 誤差m, 添える文字, 放送に使っているか)
        self._shot_mode = False      # 撮影地点を描くアプリ(4ch版)か
        self._place = None           # (lon, lat, 半径m, 名称) 選んだ場所(場所名版)

        bar = ttk.Frame(self.top); bar.pack(fill="x", padx=10, pady=(10, 4))
        ttk.Button(bar, text="－", width=3, command=lambda: self.zoom(1.4)).pack(side="left")
        ttk.Button(bar, text="＋", width=3, command=lambda: self.zoom(1 / 1.4)).pack(side="left", padx=(4, 10))
        ttk.Checkbutton(bar, text="追従", variable=self.follow).pack(side="left")
        self.info = ttk.Label(bar, text="地図データを読み込み中…")
        self.info.pack(side="right")

        self.canvas = tk.Canvas(self.top, width=self.W, height=self.H,
                                bg=self.bg, highlightthickness=0)
        self.canvas.pack(padx=10, pady=(0, 10), fill="both", expand=True)
        self.canvas.bind("<Configure>", self._on_resize)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Button-4>", lambda e: self.zoom(1 / 1.2))
        self.canvas.bind("<Button-5>", lambda e: self.zoom(1.2))

        self._drawn_once = False
        threading.Thread(target=self._load, daemon=True).start()
        self.top.after(300, self._tick)

    # ---- データ読み込み(別スレッド。UI描画はメインスレッドの_tickで) ----
    def _load(self):
        try:
            from nnn_decoder.geocode import OfflineMuniLookup, _load_muni_table
            lk = OfflineMuniLookup()
            self._muni = _load_muni_table()
        except Exception as e:
            lk = None
            self._load_err = str(e)
        self.lookup = lk
        self._loading = False

    def _name(self, cd: str) -> str:
        """市区町村コード→市区町村名(短縮ラベル用)."""
        if not self._muni:
            return ""
        try:
            e = self._muni.get(str(int(cd)))
        except Exception:
            e = None
        return e[1] if e else ""

    def _tick(self):
        # メインスレッドで読み込み完了を検知して1回描画(スレッド安全)
        if not self.alive():
            return
        if not self._loading and not self._drawn_once:
            self._drawn_once = True
            self._redraw()
        self.top.after(400, self._tick)

    def alive(self) -> bool:
        try:
            return bool(self.top.winfo_exists())
        except Exception:
            return False

    # ---- 操作 ----
    def zoom(self, factor: float):
        self.span = max(0.02, min(6.0, self.span * factor))
        self._redraw()

    def _on_wheel(self, e):
        self.zoom(1 / 1.2 if e.delta > 0 else 1.2)

    def _on_resize(self, e):
        self.W, self.H = e.width, e.height
        self._redraw()

    def update_position(self, lat: float, lon: float, address: str = "", alt=None):
        if not self.alive():
            return
        self._last_pos = (lon, lat)
        self._addr = address or ""
        self._alt = alt
        if self.center is None or self.follow.get():
            self.center = self._follow_point()
        if not self.trail or self._dist(self.trail[-1], (lon, lat)) > 0.0005:
            self.trail.append((lon, lat))
            if len(self.trail) > 600:
                self.trail = self.trail[-600:]
        self._redraw()

    def update_shot(self, lat, lon, error_m=None, label: str = "", used: bool = True):
        """撮影地点を更新する。lat が None なら消す(計算できなかったとき)."""
        if not self.alive():
            return
        self._shot_mode = True
        self._shot = None if lat is None else (lon, lat, error_m, label or "", bool(used))
        if self.follow.get() and self._last_pos is not None:
            self.center = self._follow_point()
        self._redraw()

    def update_place(self, lat=None, lon=None, radius_m: float = 0.0, name: str = ""):
        """選んだ場所(場所名版)の範囲を描く。lat が None なら消す."""
        if not self.alive():
            return
        new = None if lat is None else (lon, lat, radius_m, name)
        if new != self._place:
            self._place = new
            self._redraw()

    def _follow_point(self):
        """追従するときの地図の中心: 機体と撮影地点の中間(両方が見えるように)."""
        if self._last_pos is None:
            return self.center
        if self._shot is not None:
            return ((self._last_pos[0] + self._shot[0]) / 2,
                    (self._last_pos[1] + self._shot[1]) / 2)
        return self._last_pos

    def _meters_to_px(self, m: float) -> float:
        px_lon, _ = self._scales()
        return m / (111320 * math.cos(math.radians(self.center[1]))) * px_lon

    def _label(self, x, y, text, color, tag, dy=-14, left=False):
        """読みやすいよう座布団付きの文字(left=True なら印の左側に置く)."""
        c = self.canvas
        tid = c.create_text(x - 12 if left else x + 12, y + dy, text=text,
                            anchor="e" if left else "w", fill="#ffffff",
                            font=("", 12, "bold"), tags=(tag,))
        bb = c.bbox(tid)
        if bb:
            rid = c.create_rectangle(bb[0] - 4, bb[1] - 2, bb[2] + 4, bb[3] + 2,
                                     fill="#000000", outline=color, tags=(tag,))
            c.tag_lower(rid, tid)
        return tid

    @staticmethod
    def _dist(a, b):
        return math.hypot(a[0] - b[0], a[1] - b[1])

    # ---- 投影 ----
    def _scales(self):
        cx_lon, cy_lat = self.center
        px_per_lon = self.W / self.span
        px_per_lat = px_per_lon / max(0.2, math.cos(math.radians(cy_lat)))
        return px_per_lon, px_per_lat

    def _project(self, lon, lat):
        cx_lon, cy_lat = self.center
        px_lon, px_lat = self._scales()
        x = self.W / 2 + (lon - cx_lon) * px_lon
        y = self.H / 2 - (lat - cy_lat) * px_lat
        return x, y

    def _view_bbox(self):
        cx_lon, cy_lat = self.center
        px_lon, px_lat = self._scales()
        half_lon = (self.W / 2) / px_lon
        half_lat = (self.H / 2) / px_lat
        return (cx_lon - half_lon, cy_lat - half_lat,
                cx_lon + half_lon, cy_lat + half_lat)

    # ---- 描画 ----
    def _redraw(self):
        if not self.alive():
            return
        c = self.canvas
        c.delete("all")
        if self._loading:
            c.create_text(self.W / 2, self.H / 2, text="地図データを読み込み中…",
                          fill=self.ink, font=("", 12))
            return
        if self.lookup is None:
            c.create_text(self.W / 2, self.H / 2,
                          text="地図データを読み込めませんでした",
                          fill=self.heli, font=("", 12))
            return
        if self.center is None:
            c.create_text(self.W / 2, self.H / 2,
                          text="GPS受信待ち(位置を受信すると地図を表示)",
                          fill=self.ink, font=("", 12))
            return

        lon0, lat0, lon1, lat1 = self._view_bbox()
        m = (lon1 - lon0) * 0.1
        geoms = self.lookup.geoms_in_view(lon0 - m, lat0 - m, lon1 + m, lat1 + m)
        labels = []                       # (cx, cy, wpx, name) ラベル候補
        for cd, rings in geoms:
            gx0 = gy0 = 1e9; gx1 = gy1 = -1e9
            for xs, ys in rings:
                pts = []
                for k in range(len(xs)):
                    x, y = self._project(xs[k], ys[k])
                    pts.append(x); pts.append(y)
                    gx0 = min(gx0, x); gx1 = max(gx1, x)
                    gy0 = min(gy0, y); gy1 = max(gy1, y)
                if len(pts) >= 6:
                    c.create_polygon(*pts, fill=self.land, outline=self.line,
                                     width=1)
            # 画面上で十分大きい自治体だけ地名ラベル候補に
            if (gx1 - gx0) > 55 and (gy1 - gy0) > 22:
                nm = self._name(cd)
                if nm:
                    labels.append(((gx0 + gx1) / 2, (gy0 + gy1) / 2, gx1 - gx0, nm))

        # 都道府県境(色を変えて上に描く)
        for xs, ys in self.lookup.pref_borders_in_view(lon0 - m, lat0 - m,
                                                        lon1 + m, lat1 + m):
            pts = []
            for k in range(len(xs)):
                x, y = self._project(xs[k], ys[k])
                pts.append(x); pts.append(y)
            if len(pts) >= 4:
                c.create_line(*pts, fill=self.prefc, width=2)

        # 地名ラベル(近い順に最大30件。重なりは簡易間引き)
        placed = []
        for cx, cy, wpx, nm in sorted(
                labels, key=lambda t: (t[0] - self.W / 2) ** 2 + (t[1] - self.H / 2) ** 2):
            if len(placed) >= 30:
                break
            if any(abs(cx - px) < 46 and abs(cy - py) < 16 for px, py in placed):
                continue
            placed.append((cx, cy))
            c.create_text(cx, cy, text=nm, fill=self.label, font=("", 9))

        # 軌跡
        if len(self.trail) >= 2:
            tp = []
            for lon, lat in self.trail:
                x, y = self._project(lon, lat)
                tp.append(x); tp.append(y)
            c.create_line(*tp, fill=self.trailc, width=2, smooth=True)

        # 選んだ場所の範囲(場所名版)
        if self._place is not None:
            plon, plat, prad, pname = self._place
            x, y = self._project(plon, plat)
            r = max(4.0, self._meters_to_px(prad))
            c.create_oval(x - r, y - r, x + r, y + r, outline=self.placec, width=2,
                          dash=(6, 4), tags=("place",))
            c.create_text(x, y - r - 10, text=pname, fill=self.placec,
                          font=("", 11, "bold"), tags=("place",))

        if self._last_pos is not None:
            ax, ay = self._project(*self._last_pos)
            # 機体 → 撮影地点 の点線(カメラの向き)
            if self._shot is not None:
                sx, sy = self._project(self._shot[0], self._shot[1])
                col = self.shotc if self._shot[4] else self.shot_ref
                c.create_line(ax, ay, sx, sy, fill=col, width=2, dash=(4, 4),
                              tags=("los",))
            # 機体(赤い三角)
            c.create_polygon(ax, ay - 9, ax - 8, ay + 7, ax + 8, ay + 7,
                             fill=self.heli, outline="#ffffff", width=1,
                             tags=("aircraft",))
            if self._shot_mode:
                alt = (f"  高度 {self._alt / 0.3048:,.0f}ft"
                       if self._alt is not None else "")
                # 文字は撮影地点と反対側に置く(点線や撮影地点の文字と重ならないよう)
                left = False
                dy = -14
                if self._shot is not None:
                    sx, sy = self._project(self._shot[0], self._shot[1])
                    left = sx > ax
                    dy = 16 if sy < ay else -14
                self._label(ax, ay, "機体" + alt, self.heli, "aircraft_label",
                            dy=dy, left=left)
            else:
                place = (self._addr or "").replace("上空", "")
                if place:
                    self._label(ax, ay, place, self.heli, "aircraft_label")

        # 撮影地点(十字・誤差の円・放送中の文字)
        if self._shot is not None:
            slon, slat, err, text, used = self._shot
            sx, sy = self._project(slon, slat)
            col = self.shotc if used else self.shot_ref
            if err and err > 0:
                r = max(6.0, self._meters_to_px(err))
                c.create_oval(sx - r, sy - r, sx + r, sy + r, outline=col, width=1,
                              tags=("shot",))
            c.create_line(sx - 12, sy, sx + 12, sy, fill=col, width=3, tags=("shot",))
            c.create_line(sx, sy - 12, sx, sy + 12, fill=col, width=3, tags=("shot",))
            head = "撮影地点" if used else "撮影地点(参考・放送に未使用)"
            left = dy = None
            if self._last_pos is not None:
                ax, ay = self._project(*self._last_pos)
                left = sx < ax
                dy = 16 if sy >= ay else -14
            self._label(sx, sy, head + (f"  {text}" if text else ""), col,
                        "shot_label", dy=dy if dy is not None else 16, left=bool(left))
        elif self._shot_mode and self._last_pos is not None:
            c.create_text(self.W - 12, 14, text="撮影地点: 計算できません", anchor="ne",
                          fill=self.shot_ref, font=("", 11, "bold"), tags=("shot_none",))

        # 凡例(4ch版)
        if self._shot_mode:
            lx, ly = 14, 14
            c.create_rectangle(lx - 6, ly - 8, lx + 230, ly + 46, fill="#000000",
                               outline=self.line, tags=("legend",))
            c.create_polygon(lx + 6, ly - 4, lx, ly + 7, lx + 12, ly + 7,
                             fill=self.heli, tags=("legend",))
            c.create_text(lx + 22, ly + 2, text="機体", anchor="w", fill="#ffffff",
                          font=("", 10), tags=("legend",))
            c.create_line(lx, ly + 24, lx + 12, ly + 24, fill=self.shotc, width=3,
                          tags=("legend",))
            c.create_line(lx + 6, ly + 18, lx + 6, ly + 30, fill=self.shotc, width=3,
                          tags=("legend",))
            c.create_text(lx + 22, ly + 24, text="撮影地点(円は推定誤差)", anchor="w",
                          fill="#ffffff", font=("", 10), tags=("legend",))
            c.create_line(lx + 120, ly + 2, lx + 150, ly + 2, fill=self.shotc, width=2,
                          dash=(4, 4), tags=("legend",))
            c.create_text(lx + 156, ly + 2, text="カメラの向き", anchor="w",
                          fill="#ffffff", font=("", 10), tags=("legend",))

        # スケールバー(概算)
        # 画面幅の 1/4 程度に収まる区切りのよい長さを選ぶ
        for km in (0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50, 100):
            seg = self._meters_to_px(km * 1000)
            if seg >= self.W / 8:
                break
        if 20 < seg < self.W:
            y0 = self.H - 24
            c.create_line(16, y0, 16 + seg, y0, fill=self.ink, width=2, tags=("scale",))
            c.create_text(16 + seg / 2, y0 - 10,
                          text=f"{km:g} km" if km >= 1 else f"{km * 1000:.0f} m",
                          fill=self.ink, font=("", 9), tags=("scale",))

        if self._last_pos is not None:
            lon, lat = self._last_pos
            if self._shot_mode:
                if self._shot is not None:
                    d = self._ground_m(self._last_pos, self._shot[:2])
                    txt = f"機体→撮影地点 水平 {d / 1000:.2f}km"
                else:
                    txt = "撮影地点: —"
            else:
                txt = f"{self._addr}   {lat:.5f}, {lon:.5f}   (span {self.span:.2f}°)"
            self.info.config(text=txt)

    @staticmethod
    def _ground_m(a, b) -> float:
        """2点(経度, 緯度)の水平距離[m](近距離の近似)."""
        lat0 = math.radians((a[1] + b[1]) / 2)
        dx = (b[0] - a[0]) * 111320 * math.cos(lat0)
        dy = (b[1] - a[1]) * 110540
        return math.hypot(dx, dy)
