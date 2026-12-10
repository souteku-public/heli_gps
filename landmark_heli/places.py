"""場所リスト(places.csv)と、撮影地点の近くの候補選び.

場所リストは利用者が自分で持つ表で、1行が1つの場所:

    名称, 緯度, 経度, 半径m, メモ

  * 緯度・経度は 10進の度(WGS84)。Google マップ等で場所を右クリックして
    出る「35.8949, 139.6308」をそのまま使える。
  * 半径m は「この範囲を撮っていたらこの名称で呼んでよい」広さ。
    建物なら 100〜200、空港や湖なら 1000 以上、という決め方。
  * Excel で開いて編集してよい。Excel の「CSV(コンマ区切り)」は Shift_JIS、
    「CSV UTF-8」は UTF-8 で保存されるが、**どちらでも読める**。
"""

from __future__ import annotations

import csv
import math
import os
import re
import unicodedata
from dataclasses import dataclass

HEADER = ["名称", "緯度", "経度", "半径m", "メモ"]
DEFAULT_RADIUS_M = 200.0
# 日本周辺のおおよその範囲(入力ミスの検出用)
LAT_RANGE = (20.0, 46.5)
LON_RANGE = (122.0, 154.5)


@dataclass
class Place:
    name: str
    lat: float
    lon: float
    radius_m: float = DEFAULT_RADIUS_M
    note: str = ""


@dataclass
class Candidate:
    place: Place
    index: int            # 場所リスト内の位置
    dist_m: float         # 基準点から場所の中心まで
    edge_m: float         # 基準点から「範囲の縁」まで(範囲内なら 0)
    inside: bool          # 基準点が範囲の中にあるか
    bearing: str          # 基準点から見た方角(8方位)

    def label(self) -> str:
        where = "範囲内" if self.inside else f"{self.bearing}へ {fmt_dist(self.edge_m)}"
        return f"{self.place.name}　（{where}・中心まで {fmt_dist(self.dist_m)}）"


def fmt_dist(m: float) -> str:
    return f"{m / 1000:.1f}km" if m >= 1000 else f"{m:.0f}m"


# ---------------- 距離・方角 ----------------

def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """2点間の距離[m](球面。数十km までなら誤差は 0.5% 以下)."""
    r = 6371008.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


_DIRS = ["北", "北東", "東", "南東", "南", "南西", "西", "北西"]


def bearing_label(lat1: float, lon1: float, lat2: float, lon2: float) -> str:
    """点1 から見た 点2 の方角(8方位)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    deg = (math.degrees(math.atan2(y, x)) + 360.0) % 360.0
    return _DIRS[int((deg + 22.5) // 45) % 8]


# ---------------- 候補選び ----------------

def candidates(places: list[Place], lat: float, lon: float, *,
               limit: int = 5, search_m: float = 2000.0,
               error_m: float = 0.0) -> list[Candidate]:
    """基準点(撮影地点)の近くにある場所を、選びやすい順に返す.

    並べ方:
      1. 基準点が**範囲の中**にある場所。半径の小さい(=より具体的な)順。
         例: 「さいたま新都心」(半径800m)より「さいたまスーパーアリーナ」
         (半径150m)を上に出す。
      2. 範囲の外だが近い場所。範囲の縁までの距離が短い順。

    search_m より遠い場所は出さない。撮影地点の誤差(error_m)ぶんは
    「範囲内」の判定を甘くする(誤差のせいで候補から漏れないように)。
    """
    out: list[Candidate] = []
    for i, p in enumerate(places):
        d = distance_m(lat, lon, p.lat, p.lon)
        edge = max(0.0, d - p.radius_m)
        if edge > search_m + error_m:
            continue
        out.append(Candidate(p, i, d, edge, edge <= error_m,
                             bearing_label(lat, lon, p.lat, p.lon)))
    out.sort(key=lambda c: (0, c.place.radius_m, c.dist_m) if c.inside
             else (1, c.edge_m, c.dist_m))
    return out[:limit]


# ---------------- 緯度経度の読み取り ----------------

_NUM = r"[-+]?\d+(?:\.\d+)?"
_DMS = re.compile(
    r"(\d+)\s*[°度]\s*(\d+)\s*['′分]\s*(\d+(?:\.\d+)?)\s*[\"″秒]?\s*([NSEW北南東西]?)",
    re.I)


def _norm(text: str) -> str:
    """全角数字・全角記号を半角にそろえる."""
    return unicodedata.normalize("NFKC", str(text)).strip()


def parse_latlon(text: str) -> tuple[float, float]:
    """「35.8949, 139.6308」や度分秒表記から (緯度, 経度) を取り出す.

    地図サイトからコピーした文字をそのまま貼り付けられるようにしてある。
    緯度と経度が逆(139.63, 35.89)でも、日本の範囲から判断して入れ替える。
    読めないとき・日本の外のときは ValueError(理由つき)。
    """
    t = _norm(text)
    dms = _DMS.findall(t)
    if len(dms) >= 2:
        vals = []
        for d, m, s, hemi in dms[:2]:
            v = int(d) + int(m) / 60.0 + float(s) / 3600.0
            if hemi.upper() in ("S", "W", "南", "西"):
                v = -v
            vals.append(v)
    else:
        nums = re.findall(_NUM, t)
        if len(nums) < 2:
            raise ValueError("緯度と経度の2つの数字が要ります（例: 35.8949, 139.6308）")
        vals = [float(nums[0]), float(nums[1])]
    lat, lon = vals
    if not (LAT_RANGE[0] <= lat <= LAT_RANGE[1]) and LAT_RANGE[0] <= lon <= LAT_RANGE[1]:
        lat, lon = lon, lat                       # 逆に入っている
    check_latlon(lat, lon)
    return lat, lon


def check_latlon(lat: float, lon: float) -> None:
    if not (LAT_RANGE[0] <= lat <= LAT_RANGE[1] and LON_RANGE[0] <= lon <= LON_RANGE[1]):
        raise ValueError(f"日本の範囲から外れています（緯度 {lat:.4f} / 経度 {lon:.4f}）")


def make_place(name: str, latlon: str, radius: str = "", note: str = "") -> Place:
    """入力欄の文字から Place を作る。だめなら ValueError(理由つき)."""
    name = str(name).strip()
    if not name:
        raise ValueError("名称を入れてください")
    lat, lon = parse_latlon(latlon)
    r = _norm(radius)
    try:
        radius_m = float(r) if r else DEFAULT_RADIUS_M
    except ValueError:
        raise ValueError(f"半径は数字(m)で入れてください: {radius!r}") from None
    if not (10.0 <= radius_m <= 50000.0):
        raise ValueError("半径は 10〜50000 m の範囲で入れてください")
    return Place(name, lat, lon, radius_m, str(note).strip())


# ---------------- CSV の読み書き ----------------

def _read_text(path: str) -> str:
    raw = open(path, "rb").read()
    for enc in ("utf-8-sig", "cp932"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def load_places(path: str) -> tuple[list[Place], list[str]]:
    """場所リストを読む。(場所の一覧, 読めなかった行の説明) を返す.

    読めない行があっても止めず、読めた行だけ使う(1行の入力ミスで
    全部の候補が出なくなるのを避ける)。
    """
    if not os.path.exists(path):
        return [], []
    places: list[Place] = []
    errors: list[str] = []
    rows = csv.reader(_read_text(path).splitlines())
    for n, row in enumerate(rows, 1):
        cells = [c.strip() for c in row]
        if not any(cells):
            continue
        if cells[0].startswith("#"):
            continue
        if n == 1 and cells[0] in ("名称", "name", "Name"):
            continue                              # 見出し行
        cells += [""] * (5 - len(cells))
        try:
            places.append(make_place(cells[0], f"{cells[1]}, {cells[2]}",
                                     cells[3], cells[4]))
        except ValueError as e:
            errors.append(f"{n}行目「{cells[0] or '(名称なし)'}」: {e}")
    return places, errors


def save_places(path: str, places: list[Place]) -> None:
    """場所リストを書く(UTF-8 BOM つき = Excel でそのまま開ける).

    書きかけのファイルが残らないよう、別名で書いてから置き換える。
    """
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(HEADER)
        for p in places:
            w.writerow([p.name, f"{p.lat:.6f}", f"{p.lon:.6f}",
                        f"{p.radius_m:g}", p.note])
    os.replace(tmp, path)
