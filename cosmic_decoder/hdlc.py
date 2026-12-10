"""HDLC(AX.25形式)フレームの復号.

実機の収録音声を解析して分かった、マップ通信データの実際の伝送方式。
仕様書(92-10543-01)には電文の中身しか書かれていないが、音声の上では

    MSK 1200bps (1200/1800Hz)
      └ NRZI 符号        … 0 = 周波数が変わる / 1 = 変わらない
          └ HDLC フレーム … フラグ 7Eh で区切り、ビットスタッフィング、
                             末尾に FCS(CRC-16/X.25)
              └ AX.25 UI フレーム … 宛先・送信元(各7バイト)、03h、F0h
                  └ 情報部 = ":MOD" + BCD 46バイト (終端の CR LF は付かない)

という入れ子になっている。**調歩同期(スタート/ストップビット)ではない**。

NRZI は「変化の有無」だけを見るので、信号の極性が反転していても
影響を受けない。また FCS があるため、仕様書の電文単体(チェックサム無し)
よりずっと強い誤り検出が効く。FCS の合わないフレームは捨てる。
"""

from __future__ import annotations

from dataclasses import dataclass

FLAG = 0x7E


def crc_x25(data: bytes) -> int:
    """CRC-16/X.25 (HDLC の FCS)."""
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc ^ 0xFFFF


class HdlcDecoder:
    """復調器のビット列(レベル)を流し込むと、FCS の合ったフレームを返す.

    返すのは FCS を除いたフレーム本体(アドレス〜情報部)。
    """

    MAX_BITS = 8 * 600          # これを超えたら同期外れとみなして捨てる

    def __init__(self):
        self._last = None       # 直前のレベル(NRZI 用)
        self._ones = 0          # 連続した 1 の数
        self._buf: list[int] = []
        self._in_frame = False
        self.frames_ok = 0
        self.frames_bad = 0     # フラグで区切れたが FCS 等が合わなかった数

    def reset(self) -> None:
        self.__init__()

    def process(self, level_bits) -> list[bytes]:
        out: list[bytes] = []
        buf = self._buf
        for lv in level_bits:
            bit = 1 if lv == self._last else 0      # NRZI
            self._last = lv
            if bit:
                self._ones += 1
                if self._ones > 6:                  # 1が7個以上 = アボート/無信号
                    buf.clear()
                    self._in_frame = False
                else:
                    buf.append(1)
                continue
            if self._ones == 5:
                pass                                # スタッフビット。捨てる
            elif self._ones == 6:                   # フラグ(0111111 0)
                if self._in_frame:
                    frame = self._finish(buf[:-7])  # フラグ自身の7ビットを除く
                    if frame is not None:
                        out.append(frame)
                buf.clear()
                self._in_frame = True
            else:
                buf.append(0)
            self._ones = 0
            if len(buf) > self.MAX_BITS:
                buf.clear()
                self._in_frame = False
        return out

    def _finish(self, bits: list[int]) -> bytes | None:
        if len(bits) < 32:                          # フラグの連続(中身なし)
            return None
        if len(bits) % 8:
            self.frames_bad += 1
            return None
        data = bytes(sum(bits[i + k] << k for k in range(8))   # LSBファースト
                     for i in range(0, len(bits), 8))
        body, fcs = data[:-2], data[-2] | (data[-1] << 8)
        if crc_x25(body) != fcs:
            self.frames_bad += 1
            return None
        self.frames_ok += 1
        return body


@dataclass
class Ax25Frame:
    dest: str
    source: str
    control: int
    pid: int | None
    info: bytes


def _callsign(addr: bytes) -> str:
    call = "".join(chr(b >> 1) for b in addr[:6]).strip()
    ssid = (addr[6] >> 1) & 0x0F
    return f"{call}-{ssid}" if ssid else call


def parse_ax25(frame: bytes) -> Ax25Frame | None:
    """AX.25 フレームを分解する。AX.25 として読めなければ None."""
    n = 0
    while True:                                     # アドレス部は7バイト単位
        if n + 7 > len(frame):
            return None
        last = frame[n + 6] & 1                     # 最後のアドレスは LSB=1
        n += 7
        if last:
            break
        if n > 70:
            return None
    if n < 14 or n >= len(frame):
        return None
    control = frame[n]
    n += 1
    pid = None
    if control & 0xEF == 0x03 and n < len(frame):   # UI フレームは PID を持つ
        pid = frame[n]
        n += 1
    return Ax25Frame(_callsign(frame[0:7]), _callsign(frame[7:14]),
                     control, pid, frame[n:])


def encode_frame(body: bytes, level: int = 1, preamble_flags: int = 7,
                 postamble_flags: int = 3) -> list[int]:
    """フレーム本体を HDLC + NRZI のレベル列にする(試験信号の生成用)."""
    data = body + crc_x25(body).to_bytes(2, "little")
    bits: list[int] = []
    flag = [0, 1, 1, 1, 1, 1, 1, 0]
    for _ in range(preamble_flags):
        bits += flag
    ones = 0
    for b in data:
        for k in range(8):
            v = (b >> k) & 1
            bits.append(v)
            ones = ones + 1 if v else 0
            if ones == 5:
                bits.append(0)                      # ビットスタッフィング
                ones = 0
    for _ in range(postamble_flags):
        bits += flag
    out = []
    for v in bits:                                  # NRZI: 0 で反転
        if v == 0:
            level ^= 1
        out.append(level)
    return out


def ax25_ui(dest: str, source: str, info: bytes) -> bytes:
    """AX.25 UI フレーム本体を作る(試験信号の生成用)."""
    def addr(call: str, last: bool) -> bytes:
        return bytes((ord(c) << 1) & 0xFF for c in call.ljust(6)[:6]) + \
            bytes([0x60 | (1 if last else 0)])
    return addr(dest, False) + addr(source, True) + b"\x03\xf0" + info
