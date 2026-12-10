"""Display the packaged Antrack user manual."""

import re
from pathlib import Path

from PyQt5.QtCore import QUrl
from PyQt5.QtGui import QImage, QTextCursor, QTextDocument
from PyQt5.QtWidgets import QDialog, QDialogButtonBox, QTextBrowser, QVBoxLayout


class _ManualBrowser(QTextBrowser):
    def __init__(self, manual: Path, parent: QDialog):
        super().__init__(parent)
        self._image_widths: list[tuple[int, int]] = []
        self.missing_images: list[str] = []
        self.setOpenExternalLinks(True)
        self.document().setDocumentMargin(16)
        self.setMarkdown(manual.read_text(encoding="utf-8"))
        self._load_images(manual.parent)
        self._fit_images()

    def _load_images(self, directory: Path) -> None:
        document = self.document()
        block = document.begin()
        while block.isValid():
            fragments = block.begin()
            while not fragments.atEnd():
                fragment = fragments.fragment()
                text_format = fragment.charFormat()
                if text_format.isImageFormat():
                    name = text_format.toImageFormat().name()
                    image = QImage(str(directory / name))
                    if image.isNull():
                        self.missing_images.append(name)
                    else:
                        document.addResource(QTextDocument.ImageResource, QUrl(name), image)
                        self._image_widths.append((fragment.position(), image.width()))
                fragments += 1
            block = block.next()

    def _fit_images(self) -> None:
        document = self.document()
        width = max(1, self.viewport().width() - 2 * document.documentMargin())
        cursor = QTextCursor(document)
        for position, natural_width in self._image_widths:
            cursor.setPosition(position)
            cursor.movePosition(QTextCursor.NextCharacter, QTextCursor.KeepAnchor)
            image_format = cursor.charFormat().toImageFormat()
            fitted_width = min(width, natural_width)
            if image_format.width() != fitted_width:
                image_format.setWidth(fitted_width)
                cursor.setCharFormat(image_format)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_images()


class UserManualDialog(QDialog):
    """Read the same Markdown file in source, wheel and frozen installs."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Antrack User Manual")
        self.resize(850, 650)

        manual = Path(__file__).resolve().parent.parent / "USER_MANUAL.md"
        self.browser = _ManualBrowser(manual, self)
        self._add_heading_anchors()

        buttons = QDialogButtonBox(QDialogButtonBox.Close, parent=self)
        buttons.rejected.connect(self.close)
        layout = QVBoxLayout(self)
        layout.addWidget(self.browser)
        layout.addWidget(buttons)

    def _add_heading_anchors(self) -> None:
        # Qt imports Markdown links but does not generate headings' GitHub anchors.
        block = self.browser.document().begin()
        while block.isValid():
            if block.blockFormat().headingLevel() and block.text():
                anchor = re.sub(r"[^\w -]", "", block.text().lower()).replace(" ", "-")
                cursor = QTextCursor(block)
                cursor.movePosition(QTextCursor.NextCharacter, QTextCursor.KeepAnchor)
                char_format = cursor.charFormat()
                char_format.setAnchor(True)
                char_format.setAnchorNames([anchor])
                cursor.mergeCharFormat(char_format)
            block = block.next()
