"""Explicit catalog-only Character group writes and history inspection."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QLabel,
                               QPlainTextEdit, QPushButton, QVBoxLayout)
from shiboken6 import isValid as qt_is_valid


def submit_character_group(window, dialog, batch_id, *, preview=None, group=None):
    """The caller freezes the displayed effects before invalidating the gallery."""
    undo = group is not None
    operation = "undo_character_batch" if undo else "apply_character_batch"
    args = (batch_id, group) if undo else (preview, batch_id)
    dialog.feedback.setText(f"Saving catalog changes for group {batch_id}…")

    def report(message):
        if window._closing:
            return
        if qt_is_valid(dialog) and dialog.isVisible():
            dialog.feedback.setText(message)
        else:
            window.statusBar().showMessage(message)

    def received(reply):
        if reply.status == "ok" and reply.value.get("batch_id") == batch_id:
            verb = "Removed the added credit from" if undo else "Added the Character to"
            count = reply.value["changed_count"]
            total = reply.value["target_count"]
            if qt_is_valid(dialog) and dialog.isVisible():
                if undo:
                    dialog.effects.setPlainText("\n".join(
                        f"{m['position'] + 1}. " + ("Kept existing credit" if m["was_assigned"]
                                                   else "Removed added credit") +
                        f" · {m['captured_path']!r} · ID {m['asset_id']!r}"
                        for m in group["members"]))
                else:
                    dialog.effects.setPlainText("\n".join(
                        f"{n}. " + ("Already assigned" if e.already_assigned else "Added credit") +
                        f" · {e.path!r} · ID {e.target.asset_id!r}"
                        for n, e in enumerate(preview.effects, 1)))
            report(f"{verb} {count} of {total} artworks. Saved group {batch_id}.")
            return
        if reply.status in ("refused", "catalog_replaced", "catalog_unavailable"):
            report(f"Request refused. {reply.message} Close and reopen to review.")
            return
        # An opaque write can commit before a result is lost. Never resubmit it.
        uncertain = f"Outcome unknown for group {batch_id}. {reply.message}"
        report(uncertain)

        def reconciled(record):
            state = "undone" if record["undone"] else "recorded"
            report(f"Catalog rechecked. Group {batch_id} is {state}. Review history before continuing.")

        window._legacy(f"character-reconcile:{batch_id}", "get_character_batch", (batch_id,),
                       callback=reconciled,
                       on_error=lambda error: report(f"{uncertain} {error} Check history and preview again."))

    window._mutate_catalog(operation, args, callback=received)


class CharacterHistoryDialog(QDialog):
    """Inspect one durable group independently of gallery filters and selection."""

    def __init__(self, window):
        super().__init__(window)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("Character assignment history")
        self.resize(780, 510)
        self._window = window
        self._epoch = 0
        self._group = None
        self._submitted = False
        layout = QVBoxLayout(self)
        note = QLabel("Recent groups include artworks outside the current gallery. "
                      "Undo removes only credits added by the displayed group.")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.groups = QComboBox()
        self.groups.setAccessibleName("Recent Character assignment groups")
        self.groups.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.groups.addItem("Choose a group to inspect", None)
        self.groups.currentIndexChanged.connect(self._select)
        layout.addWidget(self.groups)
        self.feedback = QLabel("Loading recent character assignments…")
        self.feedback.setTextFormat(Qt.TextFormat.PlainText)
        self.feedback.setWordWrap(True)
        layout.addWidget(self.feedback)
        self.effects = QPlainTextEdit()
        self.effects.setReadOnly(True)
        self.effects.setAccessibleName("Character assignment group and reversal effects")
        layout.addWidget(self.effects, 1)
        self.undo_button = QPushButton("Undo entire displayed character assignment")
        self.undo_button.setEnabled(False)
        self.undo_button.clicked.connect(self.undo)
        layout.addWidget(self.undo_button)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
        window.model.actionabilityChanged.connect(self._view_changed)

    def load(self):
        def loaded(rows):
            for row in rows:
                state = "undone" if row["undone"] else "recorded"
                self.groups.addItem(f"{row['recorded_at']} · {row['character_name']!r} · "
                                    f"{row['changed_count']} added · {state} · {row['batch_id']}",
                                    row["batch_id"])
            self.feedback.setText("Choose a group to see all affected artworks." if rows else
                                  "No character assignment groups recorded.")
        self._read("list_character_batches", (), loaded)

    def _read(self, name, args, publish):
        epoch = self._epoch

        def current():
            return self.isVisible() and epoch == self._epoch and not self._submitted

        def failed(error):
            if current():
                self.feedback.setText(f"Cannot verify character history. {error}")

        self._window._legacy("character-history", name, args, owner=self,
                             callback=lambda value: publish(value) if current() else None,
                             on_error=failed)

    def _view_changed(self, ready):
        if not ready and not self._submitted:
            self._epoch += 1
            self.groups.setEnabled(False)
            self._group = None
            self.effects.clear()
            self.undo_button.setEnabled(False)
            self.feedback.setText("Gallery changed. Close and reopen history.")

    def _select(self):
        self._epoch += 1
        self._group = None
        self.undo_button.setEnabled(False)
        self.effects.clear()
        batch_id = self.groups.currentData()
        if not batch_id:
            self.feedback.setText("Choose a group to inspect.")
            return
        self.feedback.setText("Checking the entire group…")

        def display(group):
            if group["batch_id"] != batch_id or self.groups.currentData() != batch_id:
                return
            lines = [f"{group['character_name']!r} · Character ID {group['character_id']!r}",
                     f"Group {batch_id} · {group['changed_count']} added of {group['target_count']}", ""]
            for member in group["members"]:
                effect = "Preserve existing credit" if member["was_assigned"] else "Added by this group"
                if group["eligible"] and not member["was_assigned"]:
                    effect = "Would remove added credit"
                lines.extend((f"{member['position'] + 1}. {effect} · {member['captured_path']!r}",
                              f"ID {member['asset_id']!r} · recorded revision {member['expected_revision']}"
                              f" · current revision {member['current_revision']}", ""))
            self.effects.setPlainText("\n".join(lines))
            if group["undone"]:
                self.feedback.setText("This group has already been undone.")
            elif not group["eligible"]:
                self.feedback.setText("Undo unavailable. The recorded group no longer matches the catalog.")
            else:
                self._group = group
                self.undo_button.setEnabled(True)
                self.feedback.setText("Review all members before undoing the displayed group.")

        self._read("get_character_batch", (batch_id,), display)

    def undo(self):
        window = self._window
        group = self._group
        if (self._submitted or not self.isVisible() or not self.undo_button.isEnabled()
                or not group or group["batch_id"] != self.groups.currentData()
                or not window.model._actionable or window._mutation_pending):
            return
        self._submitted = True
        self.groups.setEnabled(False)
        self.undo_button.setEnabled(False)
        submit_character_group(window, self, group["batch_id"], group=group)
