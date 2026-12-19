"""支持 `python -m apphub` 直接进入命令行入口。"""

from apphub.cli import main


if __name__ == "__main__":
    raise SystemExit(main())
