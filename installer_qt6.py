#!/usr/bin/env python3
"""PySide6 GUI front end for the Gentoo stage4 LinuxCNC installer script."""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import QProcess, Qt
from PySide6.QtGui import QColor, QFont, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

ANSI_ESCAPE_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")

# Run as root (via pkexec) to cancel the installer. $1 is the installer's
# process group id (the installer is started under setsid, so pid == pgid).
# Sends SIGINT first so installer.sh traps can clean up, then escalates.
CANCEL_SCRIPT = r'''
pg="$1"
kill -INT -- "-$pg" || exit 1
for s in TERM KILL; do
  for i in 1 2 3 4 5 6 7 8; do
    sleep 0.5
    kill -0 -- "-$pg" 2>/dev/null || exit 0
  done
  kill -"$s" -- "-$pg" 2>/dev/null
done
'''


def _node_is_zram(node: dict) -> bool:
    dev_type = str(node.get("type") or "").lower()
    name = str(node.get("name") or "")
    path = str(node.get("path") or (f"/dev/{name}" if name else ""))
    return dev_type == "zram" or path.startswith("/dev/zram") or name.startswith("zram")


def _subtree_has_mount(node: dict) -> bool:
    if _node_is_zram(node):
        return False

    mountpoint = node.get("mountpoint")
    mountpoints = node.get("mountpoints")
    if mountpoint:
        return True
    if isinstance(mountpoints, list) and any(mp for mp in mountpoints if mp):
        return True

    children = node.get("children")
    if isinstance(children, list):
        return any(_subtree_has_mount(child) for child in children if isinstance(child, dict))

    return False


def detect_block_devices() -> list[str]:
    """Return unmounted non-zram whole block devices (e.g. /dev/sda, /dev/nvme0n1)."""
    try:
        proc = subprocess.run(
            ["lsblk", "-J", "-o", "NAME,PATH,TYPE,MOUNTPOINT,MOUNTPOINTS"],
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(proc.stdout)
    except Exception:
        return []

    devices: list[str] = []
    blockdevices = data.get("blockdevices")
    if not isinstance(blockdevices, list):
        return []

    for node in blockdevices:
        if not isinstance(node, dict):
            continue
        if _node_is_zram(node):
            continue
        if str(node.get("type") or "").lower() != "disk":
            continue
        if _subtree_has_mount(node):
            continue

        name = str(node.get("name") or "")
        path = str(node.get("path") or (f"/dev/{name}" if name else ""))
        if path.startswith("/dev/") and path not in devices:
            devices.append(path)

    return devices


def _compact_form(group: QGroupBox) -> QFormLayout:
    layout = QFormLayout(group)
    layout.setContentsMargins(8, 6, 8, 6)
    layout.setHorizontalSpacing(10)
    layout.setVerticalSpacing(4)
    return layout


class InstallerWindow(QMainWindow):
    """Main window driving installer.sh through QProcess."""

    def __init__(self, script_path: Path) -> None:
        super().__init__()
        self.script_path = script_path
        self.process: QProcess | None = None
        self.killer: QProcess | None = None
        self._pending_answers: list[str] = []
        self._last_prompt_index: int = -1
        self._cancel_requested: bool = False
        self._auto_scroll: bool = True
        self._updating_scroll: bool = False

        self.setWindowTitle("Gentoo LinuxCNC Stage4 Installer")
        self.resize(1120, 860)
        self._build_ui()
        self._refresh_devices()

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(10, 8, 10, 8)
        main_layout.setSpacing(6)

        header = QLabel(
            "<b>Gentoo Stage4 Installer for LinuxCNC</b> — GUI Front End for <code>installer.sh</code>"
        )
        header.setTextFormat(Qt.TextFormat.RichText)
        main_layout.addWidget(header)

        # --- Script & Target Drive ---
        target_group = QGroupBox("Script and Target")
        target_form = _compact_form(target_group)

        script_row = QHBoxLayout()
        script_row.setSpacing(6)
        self.script_edit = QLineEdit(str(self.script_path))
        script_browse_btn = QPushButton("Browse…")
        script_browse_btn.clicked.connect(self._browse_script)
        self.verbose_check = QCheckBox("Verbose output")
        script_row.addWidget(self.script_edit, stretch=1)
        script_row.addWidget(script_browse_btn)
        script_row.addWidget(self.verbose_check)
        target_form.addRow("Script:", script_row)

        drive_row = QHBoxLayout()
        drive_row.setSpacing(6)
        self.drive_combo = QComboBox()
        self.drive_combo.currentTextChanged.connect(self._on_drive_changed)
        refresh_btn = QPushButton("Refresh")
        refresh_btn.clicked.connect(self._refresh_devices)
        drive_row.addWidget(self.drive_combo, stretch=1)
        drive_row.addWidget(refresh_btn)
        target_form.addRow("Drive:", drive_row)

        main_layout.addWidget(target_group)

        # --- Boot, Filesystem, Sizes & Stage4 ---
        storage_group = QGroupBox("Boot and Storage")
        storage_form = _compact_form(storage_group)

        boot_row = QHBoxLayout()
        boot_row.setSpacing(12)
        self.boot_mode_combo = QComboBox()
        self.boot_mode_combo.addItems(["UEFI", "LEGACY"])
        self.boot_mode_combo.currentTextChanged.connect(self._on_boot_mode_changed)
        self.removable_check = QCheckBox("Removable media (--removable for UEFI)")
        boot_row.addWidget(self.boot_mode_combo)
        boot_row.addWidget(self.removable_check)
        boot_row.addStretch()
        storage_form.addRow("Firmware:", boot_row)

        fs_initrd_row = QHBoxLayout()
        fs_initrd_row.setSpacing(12)
        self.fs_combo = QComboBox()
        self.fs_combo.addItems(["EXT4", "F2FS", "BTRFS", "XFS"])
        self.initrd_combo = QComboBox()
        self.initrd_combo.addItems(["TARGETED", "GENERIC"])
        fs_initrd_row.addWidget(self.fs_combo)
        fs_initrd_row.addWidget(QLabel("Initramfs:"))
        fs_initrd_row.addWidget(self.initrd_combo)
        fs_initrd_row.addStretch()
        storage_form.addRow("Filesystem:", fs_initrd_row)

        sizes_row = QHBoxLayout()
        sizes_row.setSpacing(12)
        self.home_size_spin = QSpinBox()
        self.home_size_spin.setRange(4, 16000)
        self.home_size_spin.setValue(4)
        self.home_size_spin.setSuffix(" GB")

        self.root_size_spin = QSpinBox()
        self.root_size_spin.setRange(20, 16000)
        self.root_size_spin.setValue(20)
        self.root_size_spin.setSuffix(" GB")

        sizes_row.addWidget(self.home_size_spin)
        sizes_row.addWidget(QLabel("/ (Root):"))
        sizes_row.addWidget(self.root_size_spin)
        sizes_row.addStretch()
        storage_form.addRow("/home:", sizes_row)

        dir_row = QHBoxLayout()
        dir_row.setSpacing(6)
        self.local_dir_edit = QLineEdit()
        self.local_dir_edit.setPlaceholderText(
            "Leave empty to download stage4 tarballs from GitHub"
        )
        dir_browse_btn = QPushButton("Browse…")
        dir_browse_btn.clicked.connect(self._browse_stage4_dir)
        dir_row.addWidget(self.local_dir_edit, stretch=1)
        dir_row.addWidget(dir_browse_btn)
        storage_form.addRow("Stage4 Dir:", dir_row)

        main_layout.addWidget(storage_group)

        # --- Action Buttons ---
        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        self.start_btn = QPushButton("Start Installation")
        self.start_btn.setStyleSheet("font-weight: bold; padding: 5px 12px;")
        self.start_btn.clicked.connect(self._confirm_and_start)

        self.stop_btn = QPushButton("Cancel (Ctrl+C)")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self._terminate_process)

        clear_btn = QPushButton("Clear Log")
        clear_btn.clicked.connect(self._clear_log)

        btn_row.addWidget(self.start_btn)
        btn_row.addWidget(self.stop_btn)
        btn_row.addStretch()
        btn_row.addWidget(clear_btn)
        main_layout.addLayout(btn_row)

        # --- Console Output ---
        log_group = QGroupBox("Installer Output")
        log_layout = QVBoxLayout(log_group)
        log_layout.setContentsMargins(8, 6, 8, 6)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        mono = QFont("Monospace")
        mono.setStyleHint(QFont.StyleHint.Monospace)
        mono.setPointSize(10)
        self.log_view.setFont(mono)
        self.log_view.setStyleSheet("background-color: #121417; color: #e6edf3;")
        self.log_view.verticalScrollBar().valueChanged.connect(self._on_scroll_changed)
        log_layout.addWidget(self.log_view)
        main_layout.addWidget(log_group, stretch=1)

        self._on_boot_mode_changed(self.boot_mode_combo.currentText())

    def _on_scroll_changed(self, value: int) -> None:
        if self._updating_scroll:
            return
        scrollbar = self.log_view.verticalScrollBar()
        self._auto_scroll = value >= scrollbar.maximum()

    def _browse_script(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Select installer.sh",
            str(self.script_edit.text() or Path.cwd()),
            "Shell Scripts (*.sh);;All Files (*)",
        )
        if file_path:
            self.script_edit.setText(file_path)

    def _browse_stage4_dir(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self,
            "Select Local Stage4 Tarball Directory",
            str(Path.home()),
        )
        if folder:
            self.local_dir_edit.setText(folder)

    def _refresh_devices(self) -> None:
        current = self.drive_combo.currentText().strip()
        devices = detect_block_devices()

        self.drive_combo.blockSignals(True)
        self.drive_combo.clear()
        if devices:
            self.drive_combo.addItems(devices)
            idx = self.drive_combo.findText(current)
            self.drive_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.drive_combo.blockSignals(False)

        self.start_btn.setEnabled(bool(devices))
        self._on_drive_changed(self.drive_combo.currentText())

    def _on_boot_mode_changed(self, mode: str) -> None:
        is_uefi = mode == "UEFI"
        self.removable_check.setEnabled(is_uefi)
        if not is_uefi:
            self.removable_check.setChecked(False)

    def _on_drive_changed(self, drive: str) -> None:
        # Match installer.sh default: F2FS for NVMe drives, EXT4 otherwise
        if drive.strip().startswith("/dev/nvme"):
            self.fs_combo.setCurrentText("F2FS")

    def _clear_log(self) -> None:
        self.log_view.clear()
        self._last_prompt_index = -1
        self._auto_scroll = True

    def _append_log(self, text: str, color: str | None = None) -> None:
        clean = ANSI_ESCAPE_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
        if not clean:
            return

        scrollbar = self.log_view.verticalScrollBar()
        prev_value = scrollbar.value()

        cursor = QTextCursor(self.log_view.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        fmt = cursor.charFormat()
        if color:
            fmt.setForeground(QColor(color))
        else:
            fmt.setForeground(QColor("#e6edf3"))
        cursor.setCharFormat(fmt)
        cursor.insertText(clean)

        self._updating_scroll = True
        try:
            if self._auto_scroll:
                scrollbar.setValue(scrollbar.maximum())
            else:
                scrollbar.setValue(prev_value)
        finally:
            self._updating_scroll = False

    def _validate_inputs(self) -> tuple[bool, str]:
        script = Path(self.script_edit.text().strip())
        if not script.is_file():
            return False, f"Installer script not found:\n{script}"

        drive = self.drive_combo.currentText().strip()
        if not drive or self.drive_combo.currentIndex() < 0 or not drive.startswith("/dev/"):
            return False, "Please select an available whole block device from the dropdown."

        boot_mode = self.boot_mode_combo.currentText()
        if drive.startswith("/dev/nvme") and boot_mode != "UEFI":
            return False, "UEFI firmware mode must be selected for NVMe drives."

        local_dir = self.local_dir_edit.text().strip()
        if local_dir and not Path(local_dir).is_dir():
            return False, f"Specified local stage4 directory does not exist:\n{local_dir}"

        return True, ""

    def _confirm_and_start(self) -> None:
        if self.process and self.process.state() != QProcess.ProcessState.NotRunning:
            QMessageBox.information(self, "Already Running", "An installation process is already running.")
            return

        ok, err_msg = self._validate_inputs()
        if not ok:
            QMessageBox.critical(self, "Invalid Configuration", err_msg)
            return

        drive = self.drive_combo.currentText().strip()
        boot_mode = self.boot_mode_combo.currentText()
        fs_type = self.fs_combo.currentText()
        home_gb = self.home_size_spin.value()
        root_gb = self.root_size_spin.value()
        initrd = self.initrd_combo.currentText()

        reply = QMessageBox.warning(
            self,
            "DESTRUCTIVE ACTION",
            f"<b>ALL DATA ON <code>{drive}</code> WILL BE PERMANENTLY ERASED!</b><br><br>"
            f"<b>Boot Mode:</b> {boot_mode}<br>"
            f"<b>Filesystem:</b> {fs_type}<br>"
            f"<b>Partitions:</b> /home = {home_gb} GB, / = {root_gb} GB<br>"
            f"<b>Initramfs:</b> {initrd}<br><br>"
            f"Are you sure you want to continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        self._start_script()

    def _build_answer_queue(self) -> list[str]:
        """Map answers in exact order of read -r calls in installer.sh."""
        verbose_ans = "YES" if self.verbose_check.isChecked() else "NO"
        boot_mode = self.boot_mode_combo.currentText()
        drive = self.drive_combo.currentText().strip()
        removable_ans = "YES" if (boot_mode == "UEFI" and self.removable_check.isChecked()) else "NO"
        fs_type = self.fs_combo.currentText()
        home_gb = str(self.home_size_spin.value())
        root_gb = str(self.root_size_spin.value())
        initrd = self.initrd_combo.currentText()
        local_dir = self.local_dir_edit.text().strip()

        answers = [
            verbose_ans,   # 1. verbose_prompt
            boot_mode,     # 2. legacy_or_uefi
            drive,         # 3. check_drive_prompt
        ]
        if boot_mode == "UEFI":
            answers.append(removable_ans)  # 4. removable_prompt (UEFI only)
        answers.extend([
            fs_type,       # 5. choose_filesystem
            home_gb,       # 6. partition_sizes -> HOME_PART_SIZE
            root_gb,       # 7. partition_sizes -> ROOT_PART_SIZE
            initrd,        # 8. initrd_type
            local_dir,     # 9. find_or_fetch -> LOCAL_STAGE4_DIR
        ])
        return answers

    def _start_script(self) -> None:
        self._clear_log()
        self._pending_answers = self._build_answer_queue()
        self._cancel_requested = False

        script_path = str(Path(self.script_edit.text().strip()).resolve())
        # setsid makes the installer its own process-group leader, so its pid
        # doubles as the pgid that the cancel script signals.
        setsid_path = shutil.which("setsid") or "/usr/bin/setsid"
        if os.geteuid() == 0:
            program = setsid_path
            args = ["/bin/bash", script_path]
        else:
            pkexec_path = shutil.which("pkexec")
            if not pkexec_path:
                QMessageBox.critical(
                    self,
                    "Root Privileges Required",
                    "This script requires root privileges. Run the GUI as root or install pkexec.",
                )
                return
            program = pkexec_path
            args = [setsid_path, "/bin/bash", script_path]

        self.process = QProcess(self)
        self.process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.process.readyReadStandardOutput.connect(self._on_ready_read)
        self.process.finished.connect(self._on_finished)
        self.process.errorOccurred.connect(self._on_process_error)

        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self._append_log(f"Launching: {program} {' '.join(args)}\n", "#79c0ff")
        self.process.start(program, args)

    def _on_ready_read(self) -> None:
        if not self.process or self._cancel_requested:
            return
        raw = bytes(self.process.readAllStandardOutput()).decode("utf-8", errors="replace")
        self._append_log(raw)

        # Send the next queued response when a new read-prompt block appears
        # and the script has reached the interactive prompt phase.
        full_text = self.log_view.toPlainText()
        prompt_markers = [
            "Enable verbose installation?",
            "Please choose legacy or UEFI for installation.",
            "Please choose your device for the installation",
            "Is this a removable device such as a flash drive?",
            "Please select your choice of filesystem.",
            "Please specify the size for the home partition",
            "Please specify the size for the root partition",
            "Would you like a generic or targeted initramfs?",
            "Specify local directory containing stage4 tarballs",
        ]
        latest_idx = -1
        for marker in prompt_markers:
            pos = full_text.rfind(marker)
            if pos > latest_idx:
                latest_idx = pos

        if latest_idx > self._last_prompt_index and self._pending_answers:
            self._last_prompt_index = latest_idx
            answer = self._pending_answers.pop(0)
            display_ans = answer if answer else "<Enter>"
            self._append_log(f"[GUI -> {display_ans}]\n", "#a5d6ff")
            self.process.write((answer + "\n").encode("utf-8"))

    def _on_process_error(self, error: QProcess.ProcessError) -> None:
        if self._cancel_requested:
            return
        self._append_log(f"\nProcess error: {error.name}\n", "#ff7b72")

    def _on_finished(self, exit_code: int, exit_status: QProcess.ExitStatus) -> None:
        was_cancelled = self._cancel_requested
        self._cancel_requested = False
        self._pending_answers.clear()
        self.start_btn.setEnabled(bool(detect_block_devices()))
        self.stop_btn.setEnabled(False)

        if was_cancelled:
            self._append_log("\nInstallation cancelled by user (Ctrl+C / SIGINT).\n", "#d29922")
            return

        if exit_status == QProcess.ExitStatus.NormalExit and exit_code == 0:
            self._append_log("\nInstaller finished successfully (exit code 0).\n", "#7ee787")
            QMessageBox.information(
                self,
                "Installation Complete",
                "Installation finished successfully.\nDefault password for both 'lcnc' and 'root': gentoo-cnc123",
            )
        else:
            self._append_log(
                f"\nInstaller exited with code {exit_code} ({exit_status.name}).\n",
                "#ff7b72",
            )

    def _terminate_process(self) -> None:
        if not self.process or self.process.state() == QProcess.ProcessState.NotRunning:
            return
        if self.killer and self.killer.state() != QProcess.ProcessState.NotRunning:
            return

        self._cancel_requested = True
        self._pending_answers.clear()
        self.stop_btn.setEnabled(False)
        pgid = int(self.process.processId())
        self._append_log("\nCancelling (SIGINT, escalating to TERM/KILL)...\n", "#d29922")

        cancel_args = ["/bin/bash", "-c", CANCEL_SCRIPT, "cancel", str(pgid)]
        if os.geteuid() == 0:
            program, args = cancel_args[0], cancel_args[1:]
        else:
            program, args = (shutil.which("pkexec") or "pkexec"), cancel_args

        self.killer = QProcess(self)
        self.killer.finished.connect(self._on_killer_finished)
        self.killer.errorOccurred.connect(self._on_killer_error)
        self.killer.start(program, args)

    def _on_killer_finished(self, code: int, status: QProcess.ExitStatus) -> None:
        running = self.process and self.process.state() != QProcess.ProcessState.NotRunning
        if code != 0 and running:
            # Auth dialog dismissed or kill failed; let the user try again.
            self._cancel_requested = False
            self.stop_btn.setEnabled(True)
            self._append_log("Cancel failed or was not authorized; press Cancel to retry.\n", "#ff7b72")

    def _on_killer_error(self, error: QProcess.ProcessError) -> None:
        if error == QProcess.ProcessError.FailedToStart:
            self._cancel_requested = False
            self.stop_btn.setEnabled(True)
            self._append_log("Could not start pkexec for cancel.\n", "#ff7b72")

    def closeEvent(self, event) -> None:
        if self.process and self.process.state() != QProcess.ProcessState.NotRunning:
            QMessageBox.information(
                self,
                "Installer Running",
                "The installer is still running. Press Cancel and wait for it to stop before closing.",
            )
            event.ignore()
            return
        event.accept()


def main() -> int:
    app = QApplication(sys.argv)
    default_script = Path(__file__).resolve().with_name("installer.sh")
    win = InstallerWindow(default_script)
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
