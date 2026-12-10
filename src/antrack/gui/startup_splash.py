"""Brand and startup status shown while Antrack loads."""

from PyQt5.QtCore import QRect, Qt
from PyQt5.QtGui import QColor, QFont, QIcon, QLinearGradient, QPainter, QPixmap
from PyQt5.QtWidgets import QApplication, QSplashScreen

from antrack.app_info import APP_AUTHOR, APP_LICENSE, APP_NAME, version


class StartupSplash(QSplashScreen):
    """Hand off from the startup stages to the main window."""

    def __init__(self, icon: QIcon) -> None:
        width, height = 510, 226
        screen = QApplication.primaryScreen()
        scale = screen.devicePixelRatio() if screen is not None else 1.0
        artwork = QPixmap(round(width * scale), round(height * scale))
        artwork.setDevicePixelRatio(scale)

        painter = QPainter(artwork)
        painter.setRenderHint(QPainter.Antialiasing)
        background = QLinearGradient(0, 0, width, height)
        background.setColorAt(0, QColor("#10283d"))
        background.setColorAt(1, QColor("#071522"))
        painter.fillRect(0, 0, width, height, background)
        painter.setPen(QColor("#29465d"))
        painter.drawRect(0, 0, width - 1, height - 1)
        icon.paint(painter, QRect(28, 42, 104, 104))

        font = QApplication.font()
        font.setPixelSize(42)
        font.setWeight(QFont.DemiBold)
        painter.setFont(font)
        painter.setPen(QColor("#edf8ff"))
        painter.drawText(QRect(153, 33, 252, 54), Qt.AlignVCenter, "Antrack")

        font.setPixelSize(17)
        font.setWeight(QFont.Normal)
        painter.setFont(font)
        painter.setPen(QColor("#6de0ed"))
        painter.drawText(154, 105, APP_NAME)
        font.setPixelSize(14)
        painter.setFont(font)
        painter.setPen(QColor("#bacddd"))
        painter.drawText(154, 136, f"{APP_AUTHOR}  ·  {APP_LICENSE}")

        painter.setBrush(QColor("#142c40"))
        painter.setPen(QColor("#31536a"))
        painter.drawRoundedRect(412, 28, 68, 29, 6, 6)
        painter.setPen(QColor("#dceaf4"))
        painter.drawText(QRect(412, 28, 68, 29), Qt.AlignCenter, version)

        painter.fillRect(1, 172, width - 2, 53, QColor("#0a1b2b"))
        painter.fillRect(1, 172, width - 2, 1, QColor("#29465d"))
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#74e5b9"))
        painter.drawEllipse(32, 196, 7, 7)
        painter.end()

        super().__init__(artwork, Qt.WindowStaysOnTopHint)

    def drawContents(self, painter: QPainter) -> None:
        font = self.font()
        font.setPixelSize(14)
        painter.setFont(font)
        painter.setPen(QColor("#a9c0d3"))
        painter.drawText(QRect(50, 173, self.width() - 80, 53), Qt.AlignVCenter, self.message())
