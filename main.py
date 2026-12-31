"""OF Viewer 起動用。  使い方: python main.py [結果ファイルまたはフォルダ]"""
import sys

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from ofviewer.window import Window


def main():
    app = QApplication(sys.argv)
    window = Window()
    window.show()
    if len(sys.argv) > 1:
        QTimer.singleShot(0, lambda: window.open_path(sys.argv[1]))
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
