"""Hitomede のコマンドライン。  使い方: python cli.py capabilities --json"""
import sys

from hitomede.cli import main

if __name__ == "__main__":
    sys.exit(main())
