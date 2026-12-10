"""音声サンプル → マップ通信データ の一気通貫デコーダ.

    MSK復調(1200bps, 1200/1800Hz) → NRZI/HDLC(FCS検査) → AX.25 → 電文解析

伝送方式は実機の収録音声から確認したもの(hdlc.py 参照)。
"""

from __future__ import annotations

import numpy as np

from nnn_decoder.demod import MSKDemodulator

from .hdlc import HdlcDecoder, parse_ax25
from .packet import BcdError, MapPacket, parse_info


class MapPipeline:
    """ストリーミングデコーダ。process() に1チャンネルぶんの音声を渡す."""

    def __init__(self, fs: float, baud: int = 1200,
                 f_mark: float = 1200.0, f_space: float = 1800.0):
        self.demod = MSKDemodulator(fs, baud=baud, f_mark=f_mark, f_space=f_space)
        self.hdlc = HdlcDecoder()
        self.packets_ok = 0
        self.packets_error = 0      # FCS は合ったが電文として読めなかった数
        self.last_error: str | None = None
        self.source: str | None = None      # AX.25 の送信元
        self.dest: str | None = None

    def process(self, samples: np.ndarray) -> list[MapPacket]:
        out: list[MapPacket] = []
        bits = self.demod.process(np.asarray(samples, dtype=np.float64))
        if not bits:
            return out
        for frame in self.hdlc.process(bits):
            ax = parse_ax25(frame)
            info = ax.info if ax is not None else frame
            if ax is not None:
                self.source, self.dest = ax.source, ax.dest
            try:
                out.append(parse_info(info))
                self.packets_ok += 1
            except (ValueError, BcdError) as e:
                self.packets_error += 1
                self.last_error = str(e)
        return out

    @property
    def stats(self) -> dict:
        return {"packets_ok": self.packets_ok,
                "packets_error": self.packets_error,
                "frames_bad_fcs": self.hdlc.frames_bad,
                "last_error": self.last_error}
