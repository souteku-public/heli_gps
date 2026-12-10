"""音声4ch(コスミック マップ通信データ)用のスーパー送出アプリ.

音声3ch(NNN)用の gst_heli とは**別のアプリ**。マップシステムを積んだ機体の
映像でだけ使う。違いは次の2点で、描画とSDI送出は gst_heli の部品を使う。

  * 復調: MSK → NRZI/HDLC(AX.25) → :MOD 電文   (cosmic_decoder)
  * 出す位置: 機体の真下ではなく、**カメラが見ている場所(撮影地点)**

    python -m cosmic_heli.app --source decklink --output decklink --osc-control
    python cosmic_ui.py
"""
