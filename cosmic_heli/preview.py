"""音声4ch用の見た目確認プレビュー(SDI出力なし・REF不要).

    python -m cosmic_heli.preview --osc-control
"""

from gst_heli import preview as base

from .app import ENGINE, build_parser


def main():
    base.main(parser_factory=build_parser, **ENGINE)


if __name__ == "__main__":
    main()
