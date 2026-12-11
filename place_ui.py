"""制御UIの「場所の候補」パネルと、場所リストの編集画面.

場所名スーパー(landmark_ui.py)でだけ使う。control_ui.ControlUI に
混ぜ込む形(Mixin)にしてあり、音声3ch用・音声4ch用の画面には現れない。

考え方
------
  * 送出アプリが 0.5 秒ごとに「撮影地点」を知らせてくる(/heli/place)。
  * このUIが場所リスト(places.csv)から近い場所を探し、候補のボタンにする。
  * ボタンを押すと、その名称が住所の代わりに放送へ出る(**即時反映**)。
  * 候補の並びは撮影地点が動くたびに変わる。押そうとした瞬間に並びが
    変わって別の場所を押してしまわないよう、**マウスが候補の上にある間は
    並びを固定する**。
"""

from __future__ import annotations

import json
import shutil
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

from landmark_heli.places import (DEFAULT_RADIUS_M, Place, candidates, fmt_dist,
                                  load_places, make_place, save_places)

HERE = Path(__file__).resolve().parent
PLACES_PATH = HERE / "places.csv"              # 利用者の場所リスト(Git管理外)
PLACES_SAMPLE = HERE / "places_sample.csv"     # 同梱の見本
N_CANDIDATES = 5
PLACE_DEFAULTS = dict(auto=True, release=300, search=2000)


def ensure_places_file(path: Path | None = None, sample: Path | None = None) -> bool:
    """場所リストが無ければ見本から作る。作ったら True."""
    path = Path(path) if path is not None else PLACES_PATH
    sample = Path(sample) if sample is not None else PLACES_SAMPLE
    if path.exists() or not sample.exists():
        return False
    shutil.copyfile(sample, path)
    return True


class PlacePanelMixin:
    """ControlUI に「場所の候補」を足す(self.P["places"] が真のときだけ使う)."""

    # ---------- 準備 ----------
    def _init_places(self, saved: dict) -> None:
        self.PL = dict(PLACE_DEFAULTS)
        if isinstance(saved.get("places"), dict):
            self.PL.update({k: v for k, v in saved["places"].items() if k in self.PL})
        self.places: list[Place] = []
        self.place_errors: list[str] = []
        self._cands: list = []
        self._ref = ("none", None, None, None)     # (種類, 緯度, 経度, 誤差m)
        self._place_on = False
        self._place_name = ""
        self._editor = None
        self._places_created = ensure_places_file()
        self._reload_places()

    def _reload_places(self) -> None:
        self.places, self.place_errors = load_places(str(PLACES_PATH))

    def _store_places(self) -> None:
        save_places(str(PLACES_PATH), self.places)

    # ---------- 画面 ----------
    def _build_candidates(self, parent) -> None:
        s = self._section(parent, "場所の候補（撮影地点の近くにある、場所リストの名称）",
                          padx=10, pady=(4, 0))
        left = ttk.Frame(s)
        left.pack(side="left", fill="y", padx=(0, 16))
        right = ttk.Frame(s)
        right.pack(side="left", fill="both", expand=True)

        fam = self._pal("family", "")
        sz = self._palette.get("sz") if self._palette else None
        self.place_now = tk.Label(left, text="住所を表示中", fg="white", anchor="w",
                                  bg=self._pal("neutral", "#8e8e93"),
                                  font=(fam, sz(12) if sz else 12, "bold"),
                                  width=30, padx=8)
        self.place_now.pack(anchor="w", fill="x", ipady=3)
        small = (fam, sz(10) if sz else 10)
        self.place_note = self._tk_label(left, text="候補を押すと、住所の代わりにその名称を出します",
                                         anchor="w", justify="left", font=small)
        self.place_note.pack(anchor="w", fill="x", pady=(2, 2))
        self.place_ref = self._tk_label(left, text="基準: ―", anchor="w", font=small)
        self.place_ref.pack(anchor="w", fill="x")

        fr = ttk.Frame(left)
        fr.pack(anchor="w", fill="x", pady=(4, 0))
        self.place_back = ttk.Button(fr, text="住所に戻す", style="Compact.TButton",
                                     command=self._place_back, state="disabled")
        self.place_back.pack(side="left")
        ttk.Button(fr, text="場所リストを編集…", style="Compact.TButton",
                   command=self._open_place_editor).pack(side="left", padx=(8, 0))

        fr = ttk.Frame(left)
        fr.pack(anchor="w", fill="x", pady=(2, 0))
        self.place_auto = tk.BooleanVar(value=bool(self.PL["auto"]))

        def on_auto():
            self.PL["auto"] = bool(self.place_auto.get())
            self.osc.send("/heli/ctrl/Placeauto", 1 if self.PL["auto"] else 0)
        ttk.Checkbutton(fr, text="離れたら自動で住所に戻す", variable=self.place_auto,
                        command=on_auto).pack(side="left")
        self.place_release = tk.IntVar(value=int(self.PL["release"]))

        def on_release():
            try:
                v = max(0, min(20000, int(self.place_release.get())))
            except (tk.TclError, ValueError):
                return
            self.PL["release"] = v
            self.osc.send("/heli/ctrl/Placerelease", float(v))
        self._spinbox(fr, self.place_release, 0, 20000, on_release, width=6, inc=50)
        ttk.Label(fr, text="m").pack(side="left")

        # 候補(固定で5行。行が増減して他の部品が動かないように)
        self.cand_frame = right
        self.cand_btns = []
        try:                                      # 候補は左寄せ(名称の頭をそろえる)
            ttk.Style(self.root).configure("Cand.TButton", anchor="w")
            ttk.Style(self.root).layout("Cand.TButton",
                                        ttk.Style(self.root).layout("Compact.TButton"))
            cfg = ttk.Style(self.root).configure("Compact.TButton") or {}
            ttk.Style(self.root).configure("Cand.TButton", **{**cfg, "anchor": "w"})
            cand_style = "Cand.TButton"
        except tk.TclError:
            cand_style = "Compact.TButton"
        for i in range(N_CANDIDATES):
            b = ttk.Button(right, text="", style=cand_style, state="disabled",
                           command=lambda i=i: self._choose_candidate(i))
            b.pack(fill="x", pady=1)
            self.cand_btns.append(b)
        self._show_candidates()

    # ---------- 送出アプリからの状態 ----------
    def _on_place_status(self, args) -> None:
        on, name, dist, state, kind, lat, lon, err = args[:8]
        self._place_on, self._place_name = bool(on), str(name)
        self._ref = (kind, lat if kind != "none" else None,
                     lon if kind != "none" else None, err if err >= 0 else None)
        ok, warn, neutral = (self._pal("ok", "#1a9d47"), self._pal("warn", "#d23b3b"),
                             self._pal("neutral", "#8e8e93"))
        if on:
            self.place_now.config(text=f"「{name}」を表示中", bg=ok)
            if dist >= 0:
                self.place_note.config(text=f"撮影地点は中心から {fmt_dist(dist)}")
            else:
                self.place_note.config(text="※撮影地点が取れず、離れたかどうか確認できません")
        elif state == "released":
            self.place_now.config(text="離れたので住所に戻しました", bg=warn)
            self.place_note.config(text=f"（直前まで「{name}」を表示）")
        else:
            self.place_now.config(text="住所を表示中", bg=neutral)
            self.place_note.config(text="候補を押すと、住所の代わりにその名称を出します")
        self.place_back.config(state="normal" if on else "disabled")
        if kind == "shot":
            self.place_ref.config(
                text="基準: 撮影地点" + (f"（誤差 約{err:.0f}m）" if err >= 0 else ""))
        elif kind == "aircraft":
            self.place_ref.config(text="基準: 機体位置（撮影地点が取れていません。参考）")
        else:
            self.place_ref.config(text="基準: ―（未受信）")
        self._refresh_candidates()
        if self._editor is not None:
            self._editor.on_reference()
        self._map_place()

    def _map_place(self) -> None:
        """地図に、いま名称を出している場所の範囲を描く(出していなければ消す)."""
        mw = getattr(self, "map_win", None)
        if mw is None or not mw.alive():
            return
        p = next((q for q in self.places if q.name == self._place_name), None) \
            if self._place_on else None
        try:
            if p is None:
                mw.update_place(None)
            else:
                mw.update_place(p.lat, p.lon, p.radius_m, p.name)
        except Exception:
            pass

    def _pointer_on_candidates(self) -> bool:
        try:
            w = self.root.winfo_containing(*self.root.winfo_pointerxy())
        except (tk.TclError, KeyError):
            return False
        while w is not None:
            if w is self.cand_frame:
                return True
            w = getattr(w, "master", None)
        return False

    def _refresh_candidates(self, force: bool = False) -> None:
        if not force and self._pointer_on_candidates():
            return                                # 押し間違い防止: 並びを固定
        kind, lat, lon, err = self._ref
        if lat is None:
            self._cands = []
        else:
            self._cands = candidates(self.places, lat, lon, limit=N_CANDIDATES,
                                     search_m=float(self.PL["search"]),
                                     error_m=float(err or 0.0))
        self._show_candidates()

    def _show_candidates(self) -> None:
        for i, b in enumerate(self.cand_btns):
            if i < len(self._cands):
                c = self._cands[i]
                mark = "● " if (self._place_on and c.place.name == self._place_name) else ""
                b.config(text=mark + c.label(), state="normal")
            else:
                b.config(text="", state="disabled")
        if not self._cands:
            if not self.places:
                msg = "場所リストが空です。「場所リストを編集…」で登録してください"
            elif self._ref[1] is None:
                msg = f"（位置を受信すると候補が出ます。登録 {len(self.places)} 件）"
            else:
                msg = (f"（{fmt_dist(float(self.PL['search']))} 以内に登録された場所は"
                       f"ありません。登録 {len(self.places)} 件）")
            self.cand_btns[0].config(text=msg)
        if self.place_errors:
            self.cand_btns[-1].config(
                text=f"※場所リストに読めない行が {len(self.place_errors)} 件あります"
                     "（「場所リストを編集…」で確認）")

    # ---------- 操作 ----------
    def _choose_candidate(self, i: int) -> None:
        if i >= len(self._cands):
            return
        self._send_place(self._cands[i].place)

    def _send_place(self, p: Place) -> None:
        self.osc.send("/heli/ctrl/Place", json.dumps(
            {"name": p.name, "lat": p.lat, "lon": p.lon, "radius": p.radius_m},
            ensure_ascii=False))

    def _place_back(self) -> None:
        self.osc.send("/heli/ctrl/Placeon", 0)

    def _broadcast_places(self) -> None:
        """起動時: 名称表示は**必ずOFF**から始める(前回の名称が出たままにならないように)."""
        self.osc.send("/heli/ctrl/Placeon", 0)
        self.osc.send("/heli/ctrl/Placeauto", 1 if self.PL["auto"] else 0)
        self.osc.send("/heli/ctrl/Placerelease", float(self.PL["release"]))

    def _open_place_editor(self) -> None:
        if self._editor is not None:
            self._editor.lift()
            return
        self._editor = PlaceEditor(self)


class PlaceEditor:
    """場所リストの編集画面。変更は**その場で places.csv に保存**する."""

    COLS = (("name", "名称", 340), ("lat", "緯度", 170), ("lon", "経度", 180),
            ("radius", "半径m", 110), ("note", "メモ", 380))

    def __init__(self, ui: PlacePanelMixin):
        self.ui = ui
        top = self.top = tk.Toplevel(ui.root)
        top.title("場所リストの編集")
        top.minsize(900, 500)                     # 大きさは中身に合わせる
        top.configure(bg=ui._pal("bg", "#f5f5f7"))
        top.protocol("WM_DELETE_WINDOW", self.close)
        sz = ui._palette.get("sz") if ui._palette else None

        head = ttk.Frame(top)
        head.pack(fill="x", padx=10, pady=(8, 2))
        self.count_lbl = ttk.Label(head, text="")
        self.count_lbl.pack(side="left")
        ttk.Button(head, text="ファイルを読み直す", style="Compact.TButton",
                   command=self.reload).pack(side="right")
        ttk.Label(top, text=f"保存先: {PLACES_PATH}").pack(anchor="w", padx=10)
        ttk.Label(top, text="変更はその場で保存されます。Excel で直接編集したときは「ファイルを読み直す」"
                  ).pack(anchor="w", padx=10)

        mid = ttk.Frame(top)
        mid.pack(fill="both", expand=True, padx=10, pady=4)
        style = ttk.Style(top)
        style.configure("Places.Treeview", rowheight=sz(22) if sz else 26)
        self.tree = ttk.Treeview(mid, columns=[c[0] for c in self.COLS],
                                 show="headings", selectmode="browse",
                                 style="Places.Treeview", height=8)
        for key, label, width in self.COLS:
            self.tree.heading(key, text=label)
            self.tree.column(key, width=width, anchor="w" if key in ("name", "note") else "e")
        vsb = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        form = ttk.LabelFrame(top, text="追加・書き換え")
        form.pack(fill="x", padx=10, pady=(2, 4))
        self.v_name, self.v_latlon = tk.StringVar(), tk.StringVar()
        self.v_radius, self.v_note = tk.StringVar(value=f"{DEFAULT_RADIUS_M:g}"), tk.StringVar()
        for label, var, hint in (
                ("名称", self.v_name, "放送に出る文字"),
                ("緯度, 経度", self.v_latlon, "例 35.8949, 139.6308（地図からコピーして貼り付け可）"),
                ("半径m", self.v_radius, "この名称で呼んでよい範囲（建物100〜200／空港・湖1000〜）"),
                ("メモ", self.v_note, "放送には出ません")):
            fr = ttk.Frame(form)
            fr.pack(fill="x", pady=1)
            ttk.Label(fr, text=label, width=10).pack(side="left")
            ttk.Entry(fr, textvariable=var, width=30).pack(side="left")
            ttk.Label(fr, text=hint).pack(side="left", padx=(8, 0))
        fr = ttk.Frame(form)
        fr.pack(fill="x", pady=(4, 2))
        ttk.Button(fr, text="新しく追加", style="Compact.TButton",
                   command=self.add).pack(side="left")
        ttk.Button(fr, text="選んだ行を書き換え", style="Compact.TButton",
                   command=self.update).pack(side="left", padx=(8, 0))
        ttk.Button(fr, text="選んだ行を削除", style="Compact.TButton",
                   command=self.delete).pack(side="left", padx=(8, 0))
        self.here_btn = ttk.Button(fr, text="いまの撮影地点を入れる", style="Compact.TButton",
                                   command=self.use_reference, state="disabled")
        self.here_btn.pack(side="left", padx=(24, 0))
        ttk.Button(fr, text="閉じる", style="Compact.TButton",
                   command=self.close).pack(side="right")
        self.msg = tk.Label(top, text="", anchor="w", justify="left",
                            font=(ui._pal("family", ""), sz(11) if sz else 11),
                            bg=ui._pal("bg", "#f5f5f7"), fg=ui._pal("warn", "#d23b3b"))
        self.msg.pack(fill="x", padx=10, pady=(0, 8))
        self.refresh()
        self.on_reference()

    # ---- 表示 ----
    def lift(self):
        try:
            self.top.lift()
            self.top.focus_force()
        except tk.TclError:
            pass

    def close(self):
        self.ui._editor = None
        self.top.destroy()

    def refresh(self, select: int | None = None):
        self.tree.delete(*self.tree.get_children())
        for i, p in enumerate(self.ui.places):
            self.tree.insert("", "end", iid=str(i), values=(
                p.name, f"{p.lat:.6f}", f"{p.lon:.6f}", f"{p.radius_m:g}", p.note))
        if select is not None and 0 <= select < len(self.ui.places):
            self.tree.selection_set(str(select))
            self.tree.see(str(select))
        self.count_lbl.config(text=f"登録 {len(self.ui.places)} 件")
        if self.ui.place_errors:
            self.say("読めなかった行（ファイルを直してから「読み直す」）:\n"
                     + "\n".join(self.ui.place_errors[:4]))
        self.ui._refresh_candidates(force=True)

    def say(self, text: str, ok: bool = False):
        self.msg.config(text=text, fg=self.ui._pal("ok" if ok else "warn", "#d23b3b"))

    def on_reference(self):
        kind = self.ui._ref[0]
        self.here_btn.config(state="normal" if kind == "shot" else "disabled")

    def _selected(self) -> int | None:
        sel = self.tree.selection()
        return int(sel[0]) if sel else None

    def _on_select(self, _e=None):
        i = self._selected()
        if i is None or i >= len(self.ui.places):
            return
        p = self.ui.places[i]
        self.v_name.set(p.name)
        self.v_latlon.set(f"{p.lat:.6f}, {p.lon:.6f}")
        self.v_radius.set(f"{p.radius_m:g}")
        self.v_note.set(p.note)

    # ---- 操作 ----
    def _from_form(self) -> Place | None:
        try:
            return make_place(self.v_name.get(), self.v_latlon.get(),
                              self.v_radius.get(), self.v_note.get())
        except ValueError as e:
            self.say(str(e))
            return None

    def _commit(self, text: str, select: int | None = None):
        try:
            self.ui._store_places()
        except OSError as e:
            self.say(f"保存できませんでした: {e}（Excel で開いたままになっていませんか）")
            return
        self.ui.place_errors = []
        self.refresh(select)
        self.say(text, ok=True)

    def add(self):
        p = self._from_form()
        if p is None:
            return
        if any(q.name == p.name for q in self.ui.places):
            self.say(f"同じ名称「{p.name}」がすでにあります。書き換える場合は行を選んで「選んだ行を書き換え」")
            return
        self.ui.places.append(p)
        self._commit(f"追加しました: {p.name}", len(self.ui.places) - 1)

    def update(self):
        i = self._selected()
        if i is None:
            self.say("書き換える行を選んでください")
            return
        p = self._from_form()
        if p is None:
            return
        self.ui.places[i] = p
        self._commit(f"書き換えました: {p.name}", i)

    def delete(self):
        i = self._selected()
        if i is None:
            self.say("削除する行を選んでください")
            return
        name = self.ui.places[i].name
        if not messagebox.askyesno("削除の確認", f"「{name}」を場所リストから削除しますか？",
                                   parent=self.top):
            return
        del self.ui.places[i]
        self._commit(f"削除しました: {name}")

    def use_reference(self):
        kind, lat, lon, _err = self.ui._ref
        if kind != "shot" or lat is None:
            self.say("撮影地点が取れていません")
            return
        self.v_latlon.set(f"{lat:.6f}, {lon:.6f}")
        self.say("いまの撮影地点を入れました。名称と半径を入れて「新しく追加」を押してください", ok=True)

    def reload(self):
        self.ui._reload_places()
        self.refresh()
        if not self.ui.place_errors:
            self.say(f"読み直しました（{len(self.ui.places)} 件）", ok=True)
