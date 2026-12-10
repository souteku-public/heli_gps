"""場所名スーパー(音声4ch・候補から選ぶ)用の制御UI.

音声4ch用(cosmic_ui.py)の画面に「場所の候補」を足したもの。
**別のアプリ**として動く。窓の題名・設定ファイル(ui_settings_landmark.json)・
通信ポート(9021/9022)を分けてあるので、他の送出アプリを誤って操作する
ことはない。

    python landmark_ui.py
"""

import control_ui

if __name__ == "__main__":
    control_ui.main("landmark")
