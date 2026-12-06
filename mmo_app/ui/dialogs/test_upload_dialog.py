from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)


class TestUploadDialog(QDialog):
    """Run the real TikTok upload for one file, optionally pressing Post."""

    def __init__(self, account: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle(
            f"Test đăng video — {account.get('name') or 'TikTok'}")
        self.setMinimumWidth(560)
        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        intro = QLabel(
            "Chạy luồng đăng TikTok thật với GPM profile của tài khoản này. "
            "Mặc định app vẫn tải video và chờ TikTok xử lý xong, nút Đăng "
            "active, ghi log từng bước rồi dừng trước khi bấm đăng.")
        intro.setWordWrap(True)
        intro.setObjectName("muted")
        layout.addWidget(intro)

        card = QFrame()
        card.setObjectName("card")
        box = QVBoxLayout(card)
        box.setContentsMargins(16, 14, 16, 14)
        form = QFormLayout()
        form.setSpacing(10)
        box.addLayout(form)

        self.file_path = QLineEdit()
        self.file_path.setPlaceholderText(r"D:\video_mmo\video.mp4")
        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.addWidget(self.file_path, 1)
        browse = QPushButton("Chọn file…")
        browse.clicked.connect(self._browse)
        row_layout.addWidget(browse)
        form.addRow("Đường dẫn file", row)

        self.title = QLineEdit()
        self.title.setPlaceholderText("Dòng đầu caption (có thể để trống)")
        form.addRow("Title", self.title)

        self.hashtags = QLineEdit()
        self.hashtags.setPlaceholderText("#review #viral")
        self.hashtags.setText(str(account.get("hashtags") or ""))
        form.addRow("Hashtag", self.hashtags)

        self.publish = QCheckBox("Bấm đăng ở bước cuối")
        self.publish.setChecked(False)
        self.publish.setToolTip(
            "Không tích: chỉ chạy tới khi nút Đăng active và log chi tiết, "
            "sau đó đóng profile.")
        form.addRow("", self.publish)

        hint = QLabel(
            "Title là dòng trên caption; hashtag được chuẩn hoá và nối bên "
            "dưới. Không tích ô trên thì app không bấm đăng và đóng profile "
            "sau khi dừng.")
        hint.setWordWrap(True)
        hint.setObjectName("muted")
        form.addRow("", hint)
        layout.addWidget(card)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).setText("Chạy test")
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _browse(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Chọn video để test đăng",
            self.file_path.text().strip(),
            "Video (*.mp4 *.mov *.mkv *.webm);;Tất cả (*)")
        if path:
            self.file_path.setText(path)

    def _validate_and_accept(self) -> None:
        path = self.file_path.text().strip()
        if not path or not Path(path).is_file():
            QMessageBox.warning(
                self, "Chưa chọn video",
                "Chọn file video tồn tại trước khi chạy test.")
            self.file_path.setFocus()
            return
        self.accept()

    def values(self) -> dict:
        return {
            "path": Path(self.file_path.text().strip()),
            "title": self.title.text().strip(),
            "hashtags": self.hashtags.text().strip(),
            "publish": self.publish.isChecked(),
        }
