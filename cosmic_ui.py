"""音声4ch(マップ通信データ)用の制御UI.

音声3ch(NNN)用の control_ui.py と画面の作りは同じだが、**別のアプリ**として
動く。窓の題名・設定ファイル(ui_settings_cosmic.json)・通信ポート(9011/9012)
を分けてあるので、3ch用の送出アプリを誤って操作することはない。

    python cosmic_ui.py
"""

import control_ui

if __name__ == "__main__":
    control_ui.main("cosmic")
