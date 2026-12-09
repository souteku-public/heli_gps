"""国土数値情報「標高・傾斜度5次メッシュ」(G04-d) → 標高タイルの作成.

**各局が自分のPCで実行する**ためのツール。標高データは本ソフトに
同梱・再配布しない(権利関係を単純に保つため)。利用する局が国土数値情報
ダウンロードサイトから自分で取得し、ここで読み込みやすい形に変換する。

使い方
------
1) ブラウザで取得したZIPを変換する(推奨。サイトの利用規約に同意のうえ取得)

    https://nlftp.mlit.go.jp/ksj/gml/datalist/KsjTmplt-G04-d.html
    から必要な1次メッシュの ZIP を dem_src フォルダへ保存して:

    python -m cosmic_decoder.build_dem --from-zip dem_src

2) 範囲を指定して取得から変換まで行う

    python -m cosmic_decoder.build_dem --download --bbox 34.8 138.0 37.2 141.0
    python -m cosmic_decoder.build_dem --download --mesh 5339 5340

   ※ 配布元サーバに負荷をかけないよう1件ごとに間隔を空ける。

3) 変換結果の確認

    python -m cosmic_decoder.build_dem --check 35.6251 139.2437

出力は dem/dem5_<1次メッシュ>.npz (320×320 の平均標高[m])。
"""

from __future__ import annotations

import argparse
import glob
import math
import os
import re
import struct
import sys
import time
import urllib.error
import urllib.request
import zipfile

import numpy as np

from .dem import (MESH5_TILE, MeshElevation, mesh1_of, mesh5_cell,
                  sea_marker_path, tile_path)

URL = ("https://nlftp.mlit.go.jp/ksj/gml/data/G04-d/G04-d-11/"
       "G04-d-11_{mesh:04d}-jgd_GML.zip")
ZIP_RE = re.compile(r"G04-d-\d+_(\d{4})-jgd", re.I)
CODE_FIELD, ELEV_FIELD = "G04d_001", "G04d_002"     # メッシュコード / 平均標高


def read_dbf(buf: bytes) -> list[tuple[str, str]]:
    """DBF から (5次メッシュコード, 平均標高の文字列) を取り出す."""
    nrec, hlen, rlen = struct.unpack("<IHH", buf[4:12])
    fields, off = [], 32
    while off < hlen - 1 and buf[off] != 0x0D:
        name = buf[off:off + 11].split(b"\0")[0].decode("ascii", "replace")
        fields.append((name, buf[off + 16]))
        off += 32
    pos, where = 1, {}
    for name, ln in fields:
        where[name] = (pos, ln)
        pos += ln
    if CODE_FIELD not in where or ELEV_FIELD not in where:
        raise ValueError("G04-d の属性(G04d_001/002)が見つかりません")
    (cp, cl), (ep, el) = where[CODE_FIELD], where[ELEV_FIELD]
    out = []
    for i in range(nrec):
        rec = buf[hlen + i * rlen: hlen + (i + 1) * rlen]
        if len(rec) < rlen or rec[:1] == b"*":       # 削除レコード
            continue
        out.append((rec[cp:cp + cl].decode("ascii", "replace").strip(),
                    rec[ep:ep + el].decode("ascii", "replace").strip()))
    return out


def tile_from_zip(path: str) -> tuple[int, np.ndarray, int]:
    """G04-d の ZIP 1個から (1次メッシュ, 標高配列, 有効セル数) を作る."""
    with zipfile.ZipFile(path) as z:
        names = [n for n in z.namelist() if n.lower().endswith(".dbf")]
        if not names:
            raise ValueError("ZIP内に .dbf がありません")
        rows = read_dbf(z.read(names[0]))
    arr = np.full((MESH5_TILE, MESH5_TILE), np.nan, dtype=np.float32)
    mesh1, n = None, 0
    for code, elev in rows:
        try:
            m1, r, c = mesh5_cell(code)
            v = float(elev)                           # "unknown" は例外→欠測
        except ValueError:
            continue
        if mesh1 is None:
            mesh1 = m1
        if m1 != mesh1:
            continue
        arr[r, c] = v
        n += 1
    if mesh1 is None:
        raise ValueError("有効なメッシュが1件もありません")
    return mesh1, arr, n


def convert(zip_path: str, out_dir: str, log=print) -> int | None:
    try:
        mesh1, arr, n = tile_from_zip(zip_path)
    except (ValueError, zipfile.BadZipFile, OSError, struct.error) as e:
        log(f"  [NG] {os.path.basename(zip_path)}: {e}")
        return None
    os.makedirs(out_dir, exist_ok=True)
    np.savez_compressed(tile_path(out_dir, mesh1), elev=arr)
    lo, hi = float(np.nanmin(arr)), float(np.nanmax(arr))
    log(f"  [OK] {mesh1:04d}: {n:>6} セル  標高 {lo:.0f}〜{hi:.0f} m")
    return mesh1


def download(mesh1: int, src_dir: str, out_dir: str, log=print) -> str | None:
    """1次メッシュ1枚を取得する。陸の無いメッシュ(404)は海として記録."""
    os.makedirs(src_dir, exist_ok=True)
    dst = os.path.join(src_dir, f"G04-d-11_{mesh1:04d}-jgd_GML.zip")
    if os.path.exists(dst) and os.path.getsize(dst) > 0:
        return dst
    try:
        with urllib.request.urlopen(URL.format(mesh=mesh1), timeout=120) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            os.makedirs(out_dir, exist_ok=True)
            open(sea_marker_path(out_dir, mesh1), "w").close()
            log(f"  [--] {mesh1:04d}: データなし(陸の無い範囲として記録)")
        else:
            log(f"  [NG] {mesh1:04d}: HTTP {e.code}")
        return None
    except (urllib.error.URLError, OSError) as e:
        log(f"  [NG] {mesh1:04d}: 取得できません ({e})")
        return None
    with open(dst, "wb") as f:
        f.write(data)
    return dst


def meshes_in_bbox(lat0: float, lon0: float, lat1: float, lon1: float) -> list[int]:
    out = []
    p0, p1 = sorted((math.floor(lat0 * 1.5), math.floor(lat1 * 1.5)))
    u0, u1 = sorted((math.floor(lon0), math.floor(lon1)))
    for p in range(p0, p1 + 1):
        for u in range(u0, u1 + 1):
            out.append(p * 100 + (u - 100))
    return out


def main(argv=None) -> int:
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap = argparse.ArgumentParser(
        description="国土数値情報 標高・傾斜度5次メッシュ(G04-d)を標高タイルに変換")
    ap.add_argument("--from-zip", metavar="DIR",
                    help="ブラウザで取得した G04-d の ZIP が入ったフォルダ")
    ap.add_argument("--download", action="store_true",
                    help="配布元から取得して変換する(--bbox か --mesh と併用)")
    ap.add_argument("--bbox", nargs=4, type=float,
                    metavar=("南緯度", "西経度", "北緯度", "東経度"))
    ap.add_argument("--mesh", nargs="+", type=int, help="1次メッシュコード(4桁)")
    ap.add_argument("--out", default=os.path.join(here, "dem"))
    ap.add_argument("--src", default=os.path.join(here, "dem_src"),
                    help="取得した ZIP の保存先")
    ap.add_argument("--check", nargs=2, type=float, metavar=("緯度", "経度"),
                    help="変換済みタイルからその地点の標高を引いて表示")
    args = ap.parse_args(argv)

    if args.check:
        lat, lon = args.check
        e = MeshElevation(args.out).elevation(lat, lon)
        print(f"({lat}, {lon}) 1次メッシュ {mesh1_of(lat, lon):04d}: "
              + ("タイルがありません" if e is None else f"標高 {e:.1f} m"))
        return 0 if e is not None else 1

    done = 0
    if args.from_zip:
        zips = sorted(glob.glob(os.path.join(args.from_zip, "*.zip")))
        zips = [z for z in zips if ZIP_RE.search(os.path.basename(z))]
        if not zips:
            print(f"{args.from_zip} に G04-d の ZIP が見つかりません")
            return 1
        print(f"{len(zips)} 件の ZIP を変換します → {args.out}")
        done = sum(convert(z, args.out) is not None for z in zips)
    elif args.download:
        meshes = list(args.mesh or [])
        if args.bbox:
            meshes += meshes_in_bbox(*args.bbox)
        meshes = sorted(set(meshes))
        if not meshes:
            print("--bbox か --mesh で範囲を指定してください")
            return 1
        print(f"1次メッシュ {len(meshes)} 枚を取得して変換します → {args.out}")
        for i, m in enumerate(meshes):
            fresh = not os.path.exists(
                os.path.join(args.src, f"G04-d-11_{m:04d}-jgd_GML.zip"))
            z = download(m, args.src, args.out)
            if z and convert(z, args.out) is not None:
                done += 1
            if fresh and i + 1 < len(meshes):
                time.sleep(1.0)                      # 配布元への配慮
    else:
        ap.print_help()
        return 1
    print(f"完了: {done} 枚。出典表記と利用条件は docs/COSMIC_DEM.md を参照。")
    return 0 if done else 1


if __name__ == "__main__":
    sys.exit(main())
