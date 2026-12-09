"""標高データ(DEM)の供給元.

撮影地点の算出には**地面の標高**が要る。機体の高度だけ分かっても、
その下の地面が海面なのか標高800mの尾根なのかで、見下ろした先の
位置は大きくずれるため(山間部では数百m規模)。

ここは「緯度経度を渡すと標高[m]が返る」という**差し替え可能な窓口**に
しておき、実際のデータは運用側で選べるようにする。

データ源の選択肢
----------------
**国土数値情報「標高・傾斜度5次メッシュ」G04-d (国土交通省)** ← 既定
    約250mメッシュ。使用許諾条件は「**商用可**」(出典・加工者等を
    表示のうえ、複製物の再配布を含む商用利用が可能)。
    10mメッシュを正解とした模擬山地での比較では撮影地点のズレは
    中央値12m程度で、ジンバル角度由来の誤差(数十〜百数十m)より小さい。
    同じ国土数値情報の3次メッシュ(約1km)では粗すぎる(90%点で140m超)。

    【注意】2026-11-27 の国土交通省の回答は**「行政区域」データに
    ついてのもの**で、このデータセットを直接カバーしてはいない。
    原典は国土地理院の基盤地図情報(承認番号つき)。本プロジェクトでは
    **タイルを同梱・再配布せず、各局が自分でダウンロードして変換する**
    (build_dem.py)。詳細は docs/COSMIC_DEM.md。

**基盤地図情報 数値標高モデル(国土地理院) 10m / 5m メッシュ**
    精度は圧倒的に良いが、**測量成果**にあたる。
    「地理院タイル等の測量成果は不使用」という現在の整理
    (docs/LICENSING.md)が崩れるため、**測量法29条・30条の
    承認要否を再確認してから**使うこと。

**海面(標高0m)固定**
    `ConstantElevation(0.0)`。沿岸・平野部の暫定運用向け。
    山間部では使えない。
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass

import numpy as np


class Elevation:
    """標高供給元の共通インタフェース."""

    #: このデータの水平解像度[m]の目安。レイマーチの刻み幅に使う。
    resolution_m: float = 250.0

    def elevation(self, lat: float, lon: float) -> float | None:
        """標高[m]。範囲外・欠測なら None."""
        raise NotImplementedError

    def __call__(self, lat: float, lon: float) -> float | None:
        return self.elevation(lat, lon)


@dataclass
class ConstantElevation(Elevation):
    """どこでも同じ標高を返す(海面固定などの暫定運用・試験用)."""

    value: float = 0.0
    resolution_m: float = 1000.0

    def elevation(self, lat: float, lon: float) -> float | None:
        return self.value


class GridElevation(Elevation):
    """等間隔の緯度経度グリッドで標高を持つDEM.

    国土数値情報のメッシュ標高でも、他のDEMでも、
    「南西端の緯度経度」「刻み幅」「2次元配列」に直せばここに載る。

    grid[i][j] が
        緯度 = lat0 + i * dlat
        経度 = lon0 + j * dlon
    の標高[m]。欠測は NaN。
    """

    def __init__(self, grid, lat0: float, lon0: float,
                 dlat: float, dlon: float):
        self.grid = np.asarray(grid, dtype=np.float64)
        if self.grid.ndim != 2:
            raise ValueError("grid は2次元配列であること")
        self.lat0, self.lon0 = float(lat0), float(lon0)
        self.dlat, self.dlon = float(dlat), float(dlon)
        # 刻み幅[度] → おおよその距離[m]。南北は約111km/度。
        mid_lat = lat0 + dlat * self.grid.shape[0] / 2.0
        ns = abs(dlat) * 111_320.0
        ew = abs(dlon) * 111_320.0 * math.cos(math.radians(mid_lat))
        self.resolution_m = max(1.0, min(ns, ew))

    def elevation(self, lat: float, lon: float) -> float | None:
        """双一次補間で標高を返す(メッシュの階段状のギザつきを抑える)."""
        fi = (lat - self.lat0) / self.dlat
        fj = (lon - self.lon0) / self.dlon
        n, m = self.grid.shape
        if not (0 <= fi <= n - 1 and 0 <= fj <= m - 1):
            return None
        i0, j0 = int(math.floor(fi)), int(math.floor(fj))
        i1, j1 = min(i0 + 1, n - 1), min(j0 + 1, m - 1)
        ti, tj = fi - i0, fj - j0
        g = self.grid
        v = ((1 - ti) * (1 - tj) * g[i0, j0] + (1 - ti) * tj * g[i0, j1]
             + ti * (1 - tj) * g[i1, j0] + ti * tj * g[i1, j1])
        if not np.isfinite(v):
            return None
        return float(v)


# ---------------------------------------------------------------------------
# 国土数値情報「標高・傾斜度5次メッシュ」(G04-d) 用
# ---------------------------------------------------------------------------
#
# 標準地域メッシュの5次メッシュ(約250m)。1次メッシュ(緯度40分×経度1度)を
#   2次: 8×8 → 3次: 10×10 → 4次: 2×2 → 5次: 2×2
# と分割したもので、1次メッシュ1枚は **320×320 セル**になる。
#   1セル = 緯度 7.5秒 × 経度 11.25秒
# 4次・5次の番号は 1=南西 2=南東 3=北西 4=北東。

MESH5_LAT_STEP = 7.5 / 3600.0        # [度]
MESH5_LON_STEP = 11.25 / 3600.0      # [度]
MESH5_TILE = 320                     # 1次メッシュ1枚の一辺のセル数


def mesh1_of(lat: float, lon: float) -> int:
    """その地点を含む1次メッシュコード(4桁)."""
    return int(math.floor(lat * 1.5)) * 100 + (int(math.floor(lon)) - 100)


def mesh1_origin(mesh1: int) -> tuple[float, float]:
    """1次メッシュの南西端の緯度経度."""
    p, u = divmod(int(mesh1), 100)
    return p / 1.5, u + 100.0


def mesh5_cell(code: str) -> tuple[int, int, int]:
    """5次メッシュコード(10桁) → (1次メッシュ, 行, 列).

    行は南→北、列は西→東に数えた 0〜319。
    """
    code = code.strip()
    if len(code) != 10 or not code.isdigit():
        raise ValueError(f"5次メッシュコードではありません: {code!r}")
    r2, c2 = int(code[4]), int(code[5])
    r3, c3 = int(code[6]), int(code[7])
    d4, d5 = int(code[8]), int(code[9])
    if not (r2 < 8 and c2 < 8 and 1 <= d4 <= 4 and 1 <= d5 <= 4):
        raise ValueError(f"5次メッシュコードの値が範囲外: {code!r}")
    row = ((r2 * 10 + r3) * 2 + (d4 - 1) // 2) * 2 + (d5 - 1) // 2
    col = ((c2 * 10 + c3) * 2 + (d4 - 1) % 2) * 2 + (d5 - 1) % 2
    return int(code[:4]), row, col


def tile_path(dirpath: str, mesh1: int) -> str:
    return os.path.join(dirpath, f"dem5_{int(mesh1):04d}.npz")


def sea_marker_path(dirpath: str, mesh1: int) -> str:
    return os.path.join(dirpath, f"dem5_{int(mesh1):04d}.sea")


class MeshElevation(Elevation):
    """5次メッシュ(250m)標高タイルのフォルダから標高を引く.

    タイルは ``python -m cosmic_decoder.build_dem`` が作る
    ``dem5_<1次メッシュ>.npz``。必要になった1次メッシュだけ読み込む。

    返す値の区別(呼び出し側の安全判断に使う):
      * タイルがあり値もある        → その標高
      * タイルはあるがセルが欠測    → 0.0 (海・データ未整備の水域)
      * 陸の無い1次メッシュ(.sea)   → 0.0
      * **タイルが用意されていない** → None
        (未取得の範囲。海面と決めつけると山間部で大きく外すため、
         「分からない」と返して上位で品質を落とす)
    """

    resolution_m = 250.0

    def __init__(self, dirpath: str):
        self.dirpath = dirpath
        self._tiles: dict[int, np.ndarray | None | bool] = {}

    def available(self) -> bool:
        """タイルが1枚でもあるか."""
        try:
            return any(n.startswith("dem5_") and n.endswith(".npz")
                       for n in os.listdir(self.dirpath))
        except OSError:
            return False

    def _tile(self, mesh1: int):
        t = self._tiles.get(mesh1, "?")
        if not isinstance(t, str):
            return t
        t = None
        p = tile_path(self.dirpath, mesh1)
        if os.path.exists(p):
            try:
                with np.load(p) as z:
                    arr = np.asarray(z["elev"], dtype=np.float32)
                if arr.shape == (MESH5_TILE, MESH5_TILE):
                    t = arr
            except Exception:
                t = None
        elif os.path.exists(sea_marker_path(self.dirpath, mesh1)):
            t = False                      # 陸の無いメッシュ = 海
        self._tiles[mesh1] = t
        return t

    def _cell(self, gr: int, gc: int) -> float | None:
        """全国通しのセル番号(行・列)から標高を引く."""
        p, r = divmod(gr, MESH5_TILE)
        u, c = divmod(gc, MESH5_TILE)
        t = self._tile(p * 100 + u)
        if t is None:
            return None
        if t is False:
            return 0.0
        v = float(t[r, c])
        return 0.0 if v != v else v        # NaN(欠測) は海面扱い

    def elevation(self, lat: float, lon: float) -> float | None:
        # セル中心を格子点とみなして双一次補間(メッシュ境界もまたぐ)
        fr = lat / MESH5_LAT_STEP - 0.5
        fc = (lon - 100.0) / MESH5_LON_STEP - 0.5
        r0, c0 = math.floor(fr), math.floor(fc)
        tr, tc = fr - r0, fc - c0
        here = self._cell(math.floor(fr + 0.5), math.floor(fc + 0.5))
        if here is None:
            return None                    # その地点のタイル自体が無い
        acc = wsum = 0.0
        for dr, wr in ((0, 1.0 - tr), (1, tr)):
            for dc, wc in ((0, 1.0 - tc), (1, tc)):
                v = self._cell(r0 + dr, c0 + dc)
                if v is None:              # 隣のタイルだけ無い → 重みから外す
                    continue
                acc += v * wr * wc
                wsum += wr * wc
        return acc / wsum if wsum > 1e-9 else here


def default_dem(dirpath: str | None = None) -> Elevation:
    """既定の標高供給元。タイルがあれば MeshElevation、無ければ海面固定."""
    if dirpath is None:
        dirpath = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "dem")
    m = MeshElevation(dirpath)
    return m if m.available() else ConstantElevation(0.0)
