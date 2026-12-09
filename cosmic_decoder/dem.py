"""標高データ(DEM)の供給元.

撮影地点の算出には**地面の標高**が要る。機体の高度だけ分かっても、
その下の地面が海面なのか標高800mの尾根なのかで、見下ろした先の
位置は大きくずれるため(山間部では数百m規模)。

ここは「緯度経度を渡すと標高[m]が返る」という**差し替え可能な窓口**に
しておき、実際のデータは運用側で選べるようにする。

データ源の選択肢
----------------
**国土数値情報「標高・傾斜度メッシュ」(国土交通省)**
    3次メッシュ=約1km、5次メッシュ=約250m。粗いが、
    **すでに利用条件を確認済みの国土交通省データ**なので、
    権利面の追加確認が要らない(2026-11-27 回答)。
    ただし1kmメッシュの平均標高は急峻な地形では数百mずれうる。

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
