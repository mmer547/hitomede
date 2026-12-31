"""OF Viewer のコマンドライン。  使い方: python cli.py capabilities --json"""
import sys

from ofviewer.cli import main

if __name__ == "__main__":
    sys.exit(main())
