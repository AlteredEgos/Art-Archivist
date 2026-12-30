"""Read-only source registration options for the desktop gallery."""

from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QLabel, QVBoxLayout,
)


class SourceRegistrationDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Source options")
        layout = QVBoxLayout(self)
        policy_label = QLabel("How should files already here enter the library?")
        self.policy_box = QComboBox(self)
        for label, policy in (
            ("Inbox", "inbox"),
            ("Reviewed", "reviewed"),
            ("Ignore Until Modified", "ignore_until_modified"),
        ):
            self.policy_box.addItem(label, policy)
        policy_label.setBuddy(self.policy_box)
        self.policy_box.setAccessibleName("Existing file policy")
        layout.addWidget(policy_label)
        layout.addWidget(self.policy_box)

        self.recursive_box = QCheckBox("Include subfolders", self)
        self.recursive_box.setChecked(True)
        layout.addWidget(self.recursive_box)
        hint = QLabel("Uncheck to scan only files directly inside this folder.", self)
        hint.setWordWrap(True)
        layout.addWidget(hint)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
