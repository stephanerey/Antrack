"""Display the packaged Antrack user manual."""

import re
from pathlib import Path

from PyQt5.QtGui import QTextCursor
from PyQt5.QtWidgets import QDialog, QDialogButtonBox, QTextBrowser, QVBoxLayout


class UserManualDialog(QDialog):
    """Read the same Markdown file in source, wheel and frozen installs."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Antrack User Manual")
        self.resize(850, 650)

        manual = Path(__file__).resolve().parent.parent / "USER_MANUAL.md"
        self.browser = QTextBrowser(self)
        self.browser.setOpenExternalLinks(True)
        self.browser.document().setDocumentMargin(16)
        self.browser.setMarkdown(manual.read_text(encoding="utf-8"))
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
