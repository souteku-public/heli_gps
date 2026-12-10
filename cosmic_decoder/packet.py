"""コスミックエンジニアリング マップ通信データの解析.

仕様: 管理番号 92-10543-01「JA00AX/JA04YP FPU マップ通信データ」

2種類の電文がある。先頭 0x3A(':')＋コマンド名、終端 0x0D 0x0A の固定長。

    :MOD  52バイト  モデム経由(音声)。機体とジンバルの情報。
    :ANC 100バイト  アンシラリ経由。:MOD の内容＋中継車(移動体)の位置。

中身は**BCD**(1バイトに10進2桁)。そのため先頭・終端バイトは
BCDに現れない値になり、電文の切り出しがしやすい設計になっている。

    【注意】この電文には**チェックサムが無い**。
    検査できるのは「固定長であること」「終端が CR LF であること」
    「全バイトのニブルが 0〜9 であること」の3点のみ。
    BCD妥当性は1バイトあたり誤り検出率が高い(0x0A〜0x0F が無効)ので
    実用上は十分だが、CRCのような強い保証は無いことを踏まえ、
    受信後も値域チェック(parse 時に実施)を併用する。
"""

from __future__ import annotations

from dataclasses import dataclass

MOD_LEN = 52
ANC_LEN = 100
HEAD = 0x3A                      # ':'
TERM = b"\x0d\x0a"

#: NNN機体番号 → 局名(仕様書の別表)
STATIONS = {
    1: "NTV(JA04YP)", 2: "NTV(JA00AX)", 3: "STV", 4: "MMT", 5: "CTV",
    6: "TSB", 7: "SDT", 9: "TeNY", 10: "YTV", 11: "FBS", 12: "HTV",
    14: "YTV(可搬)", 15: "NTV(可搬)",
}

#: INSモード
INS_MODES = {
    0: "Offline", 2: "Init", 4: "Fine Align", 5: "Air Align",
    6: "Transfer Align", 7: "AirNavigation", 8: "CoarseAirAlign", 9: "ETC",
}


class BcdError(ValueError):
    """BCDとして読めないバイトがあった."""


def bcd_digits(buf: bytes) -> str:
    """BCDバイト列を10進数字の文字列にする."""
    out = []
    for b in buf:
        hi, lo = b >> 4, b & 0x0F
        if hi > 9 or lo > 9:
            raise BcdError(f"BCDでないバイト: 0x{b:02X}")
        out.append(chr(48 + hi))
        out.append(chr(48 + lo))
    return "".join(out)


def _latlon(d: str, deg_digits: int) -> float:
    """SODDMMSSss / SDDDMMSSss 形式を10進度にする.

    S=0 が北緯/東経、1 が南緯/西経。末尾2桁は1/100秒。
    """
    sign = -1.0 if d[0] == "1" else 1.0
    deg = int(d[1:1 + deg_digits])
    mi = int(d[1 + deg_digits:3 + deg_digits])
    se = int(d[3 + deg_digits:5 + deg_digits])
    cs = int(d[5 + deg_digits:7 + deg_digits])
    return sign * (deg + mi / 60.0 + (se + cs / 100.0) / 3600.0)


def _signed(d: str) -> float:
    """SDDd 形式(S=0:プラス 1:マイナス、DD=整数部、d=小数部)."""
    sign = -1.0 if d[0] == "1" else 1.0
    return sign * (int(d[1:3]) + int(d[3]) / 10.0)


def _dddd(d: str) -> float:
    """DDDd 形式(DDD=整数部、d=小数部)."""
    return int(d[0:3]) + int(d[3]) / 10.0


@dataclass
class MapPacket:
    """マップ通信データ1件."""

    kind: str                     # "MOD" / "ANC"
    station_id: int
    station: str                  # 局名(別表より)
    lat: float                    # 機体緯度[度] WGS84
    lon: float                    # 機体経度[度]
    alt_m: int                    # 機体GPS高度[m]
    roll: float                   # 機体ROLL[度]
    pitch: float                  # 機体PITCH[度]
    heading: float                # 機体方位[度] 真北0
    speed_kt: float               # 機体速度[ノット]
    gimbal_roll: float            # ジンバルROLL[度]【地軸】
    gimbal_pitch: float           # ジンバルPITCH[度]【地軸】
    gimbal_heading: float         # ジンバル方位[度]【地軸】真北0
    zoom: float                   # ズーム倍率
    zoom_ext: int                 # エクステンダ 1=x1 / 2=x2
    ins_mode: int
    head_fom: float               # 方位の信頼度指標(大きいほど悪い)
    ads_roll: float
    ads_pitch: float
    ads_heading: float
    ads_speed_kmh: int
    base_id: int                  # 受信基地ID
    #: :ANC のみ。中継車の位置 [(lat, lon, alt), ...]（直結/モデムの順）
    mobiles: list[tuple[float, float, int]] | None = None

    @property
    def ins_mode_name(self) -> str:
        return INS_MODES.get(self.ins_mode, f"不明({self.ins_mode})")


def parse(buf: bytes) -> MapPacket:
    """1電文(先頭から終端まで)を解析する."""
    if len(buf) == MOD_LEN and buf[1:4] == b"MOD":
        kind, body_end = "MOD", 50
    elif len(buf) == ANC_LEN and buf[1:4] == b"ANC":
        kind, body_end = "ANC", 98
    else:
        raise ValueError(f"電文長またはコマンド名が不正: {len(buf)}バイト "
                         f"{buf[1:4]!r}")
    if buf[0] != HEAD:
        raise ValueError(f"先頭が ':' ではありません: 0x{buf[0]:02X}")
    if buf[body_end:body_end + 2] != TERM:
        raise ValueError("終端が CR LF ではありません")

    d = bcd_digits(buf[4:body_end])     # 系列番号〜受信基地IDはBCD

    def f(off: int, n: int) -> str:
        """電文先頭からのバイト位置 off の n バイトぶんの数字列."""
        return d[(off - 4) * 2:(off - 4 + n) * 2]

    sid = int(f(6, 2))                  # 00DD(上位1バイトは予約)
    lat = _latlon(f(8, 5), 3)
    lon = _latlon(f(13, 5), 3)
    if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
        raise ValueError(f"緯度経度が範囲外: {lat}, {lon}")

    zoom_s = f(34, 3)                   # DDDDdE
    pkt = MapPacket(
        kind=kind, station_id=sid, station=STATIONS.get(sid, f"ID{sid:02d}"),
        lat=lat, lon=lon, alt_m=int(f(18, 2)),
        roll=_signed(f(20, 2)), pitch=_signed(f(22, 2)),
        heading=_dddd(f(24, 2)), speed_kt=_dddd(f(26, 2)),
        gimbal_roll=_signed(f(28, 2)), gimbal_pitch=_signed(f(30, 2)),
        gimbal_heading=_dddd(f(32, 2)),
        zoom=int(zoom_s[0:4]) + int(zoom_s[4]) / 10.0, zoom_ext=int(zoom_s[5]),
        ins_mode=int(f(37, 1)), head_fom=int(f(38, 2)[0:2]) + int(f(38, 2)[2:4]) / 100.0,
        ads_roll=_signed(f(40, 2)), ads_pitch=_signed(f(42, 2)),
        ads_heading=_dddd(f(44, 2)), ads_speed_kmh=int(f(46, 2)),
        base_id=int(f(48, 2)),
    )
    if kind == "ANC":
        mob = []
        for off in (50, 62, 74, 86):    # 直結RX1 / モデムRX1 / 直結RX2 / モデムRX2
            mob.append((_latlon(f(off, 5), 3), _latlon(f(off + 5, 5), 3),
                        int(f(off + 10, 2))))
        pkt.mobiles = mob
    return pkt


def parse_info(info: bytes) -> MapPacket:
    """HDLC フレームの情報部から電文を取り出して解析する.

    実機では情報部が ":MOD" + BCD 46バイトで、仕様書にある終端の CR LF は
    付いていない(フレームの区切りは HDLC 側が担うため)。付いていても読める。
    """
    i = info.find(b":MOD")
    kind_len = MOD_LEN
    if i < 0:
        i = info.find(b":ANC")
        kind_len = ANC_LEN
    if i < 0:
        raise ValueError("情報部に :MOD / :ANC がありません")
    body = info[i:i + kind_len - 2]
    if len(body) != kind_len - 2:
        raise ValueError(f"電文が短すぎます: {len(body)}バイト")
    return parse(body + TERM)


class MapParser:
    """バイト列を流し込むと電文を取り出すストリーム解析器.

    ``:`` を探して固定長ぶん切り出し、終端とBCDを検査して合えば採用、
    合わなければ1バイト進めて再走査する(同期ずれからの復帰)。
    """

    def __init__(self):
        self._buf = bytearray()
        self.packets_ok = 0
        self.packets_error = 0
        self.last_error: str | None = None

    def feed(self, data: bytes) -> list[MapPacket]:
        self._buf.extend(data)
        out: list[MapPacket] = []
        i = 0
        n = len(self._buf)
        while i < n:
            if self._buf[i] != HEAD:
                i += 1
                continue
            if n - i < 4:
                break                       # コマンド名まで届いていない
            name = bytes(self._buf[i + 1:i + 4])
            want = MOD_LEN if name == b"MOD" else ANC_LEN if name == b"ANC" else 0
            if want == 0:
                i += 1
                continue
            if n - i < want:
                break                       # 電文の途中。次回に持ち越す
            try:
                out.append(parse(bytes(self._buf[i:i + want])))
                self.packets_ok += 1
                i += want
                continue
            except (ValueError, BcdError) as e:
                self.packets_error += 1
                self.last_error = str(e)
                i += 1                      # 偽の ':' だった。1バイト進める
        del self._buf[:i]
        return out
