"""調歩同期シリアル(UART)デコーダ.

NNNフォーマットのシリアル伝送ビット構成(既定):
    スタートビット: 1bit (0)
    データ        : 7bit ASCII (LSBファースト)
    パリティ      : 1bit 偶数パリティ
    ストップビット: 1bit (1)

モデムのビット列は文字が隙間なく連続するため、文字同期を失うと
「次の0を探す」だけの再同期では誤った位置にロックし続けることがある。
そこでビットバッファを持ち、検証(パリティ+ストップビット)に失敗したら
スタートビット候補の1bit先から再走査するバックトラック方式とする。

**データ長・パリティは可変**にしてある。NNNは7bit+偶数パリティだが、
コスミックのマップ通信データは**BCD(最大 0x99 = 153)**を運ぶため
7bitでは表せず、8bitが必要になる。`UartDecoder(data_bits=8,
parity="none")` のように指定して使う。
"""

from __future__ import annotations

from dataclasses import dataclass

CHAR_BITS = 10  # 既定(start + 7data + parity + stop)の長さ


@dataclass
class UartByte:
    value: int          # データ(data_bits ぶん)
    parity_ok: bool
    framing_ok: bool


class UartDecoder:
    """ビット列からデータを取り出す(バックトラック再同期付き).

    Parameters
    ----------
    data_bits:
        データビット数。NNNは7、コスミック(BCD)は8。
    parity:
        "even"(既定) / "odd" / "none"。"none" のときパリティビットは
        無いものとして扱い、1文字 = start + data + stop になる。
    """

    def __init__(self, data_bits: int = 7, parity: str = "even"):
        if data_bits not in (7, 8):
            raise ValueError("data_bits は 7 か 8")
        if parity not in ("even", "odd", "none"):
            raise ValueError("parity は even / odd / none")
        self.data_bits = int(data_bits)
        self.parity = parity
        self.char_bits = 1 + self.data_bits + (0 if parity == "none" else 1) + 1
        self._bits: list[int] = []
        self.error_count = 0
        # 無信号区間の雑音ビットで延々エラーを数えないよう、
        # 直近に正常文字を受信した直後のバックトラックのみ計上する
        self._bits_since_good = 10 ** 9

    def reset(self) -> None:
        self._bits.clear()
        self._bits_since_good = 10 ** 9

    def process(self, bits: list[int]) -> list[UartByte]:
        self._bits.extend(bits)
        out: list[UartByte] = []
        buf = self._bits
        nb = self.data_bits
        cb = self.char_bits
        has_parity = self.parity != "none"
        want_odd = self.parity == "odd"
        pos = 0
        n = len(buf)
        while True:
            # スタートビット(0)を探す
            while pos < n and buf[pos] != 0:
                pos += 1
            if n - pos < cb:
                break  # ビット不足: 次回に持ち越し
            data = 0
            for i in range(nb):
                data |= (buf[pos + 1 + i] & 1) << i
            if has_parity:
                parity_bit = buf[pos + 1 + nb]
                ones = bin(data).count("1") & 1
                parity_ok = parity_bit == (ones ^ 1 if want_odd else ones)
            else:
                parity_ok = True
            framing_ok = buf[pos + cb - 1] == 1      # ストップビット
            if parity_ok and framing_ok:
                out.append(UartByte(data, True, True))
                pos += cb
                self._bits_since_good = 0
            else:
                # 同期ずれの可能性 → 1bit先から再走査
                if self._bits_since_good < 3 * cb:
                    self.error_count += 1
                self._bits_since_good += 1
                pos += 1
        del buf[:pos]
        return out
