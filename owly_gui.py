#!/usr/bin/env python3
"""Native PySide6 desktop frontend for AirDrop via Owly 0.5.0 on Qualcomm WCN7850."""

from __future__ import annotations

import ipaddress
import os
import re
import shutil
import sys
import tomllib
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, QProcess, QTimer, QUrl
from PySide6.QtGui import QAction, QDesktopServices, QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from directdrop_tab import DirectDropTab

BASE_DIR = Path(__file__).resolve().parent
LOAD_DRIVER_SCRIPT = BASE_DIR / "04-load-patched-ath12k.sh"
RESTORE_DRIVER_SCRIPT = BASE_DIR / "05-restore-stock-ath12k.sh"
SWITCH_MODE_SCRIPT = BASE_DIR / "06-switch-mode.sh"
INSTALL_AUTOSTART_SCRIPT = BASE_DIR / "07-install-autostart.sh"
UNINSTALL_AUTOSTART_SCRIPT = BASE_DIR / "08-uninstall-autostart.sh"
AUTOSTART_UNIT_LINK = Path(
    "/etc/systemd/system/multi-user.target.wants/ath12k-airdrop.service"
)
DRIVERS_TOML = Path("/etc/owly/drivers.toml")
ATH12K_TAINT_PATH = Path("/sys/module/ath12k/taint")
WIFI7_TAINT_PATH = Path("/sys/module/ath12k_wifi7/taint")
WIFI_IFACE = "wlp195s0"
LOG_FILE = BASE_DIR / "owly-gui.log"

MODE_OPTIONS = [
    ("exclusive", "exclusive — empfohlen (stabil, WLAN kurz pausiert)"),
    ("concurrent", "concurrent — experimentell (Dual-Channel)"),
    ("shared", "shared — nur wenn WLAN-Router auf Kanal 6/44/149"),
]

BROWSE_LINE_RE = re.compile(r'^([0-9a-fA-F:]+)\s+"([^"]*)"\s+\(([^)]+)\)\s*$')
BROWSE_FALLBACK_RE = re.compile(r'^(\S+)\s+(.+?)\s+\(([^)]+)\)\s*$')
WANTS_TO_SEND_RE = re.compile(r'^"((?:\\.|[^"\\])*)"\s+\("((?:\\.|[^"\\])*)"\)\s+wants to send:$')


def owly_cmd(args: list[str]) -> tuple[str, list[str]]:
    """Run owly with line-buffered stdout via stdbuf when available."""
    stdbuf = shutil.which("stdbuf")
    if stdbuf:
        return stdbuf, ["-oL", "owly", *args]
    return "owly", args


def mac_from_airdrop_addr(addr: str) -> str | None:
    """Extract the AWDL peer MAC from an Apple IPv6 link-local endpoint on port 8770."""
    m = re.match(r'^\[([^\]]+)\]:(\d+)$', addr.strip())
    if not m or int(m.group(2)) != 8770:
        return None
    host = m.group(1).split("%", 1)[0]
    try:
        ip = ipaddress.IPv6Address(host)
    except ValueError:
        return None
    iid = ip.packed[8:16]
    if iid[3] != 0xFF or iid[4] != 0xFE:
        return None
    mac_bytes = bytes([iid[0] ^ 0x02, iid[1], iid[2], iid[5], iid[6], iid[7]])
    return ":".join(f"{b:02x}" for b in mac_bytes)


def read_driver_state() -> tuple[bool, str]:
    """Return (is_patched, description) from sysfs taint flags."""
    if not ATH12K_TAINT_PATH.exists():
        return False, "Nicht geladen"
    try:
        taint_a = ATH12K_TAINT_PATH.read_text(encoding="utf-8").strip()
        taint_w = (
            WIFI7_TAINT_PATH.read_text(encoding="utf-8").strip()
            if WIFI7_TAINT_PATH.exists()
            else ""
        )
    except OSError:
        return False, "Unbekannt"

    if "O" in taint_a and "O" in taint_w:
        return True, f"Gepatcht ({taint_a})"
    return False, "Stock-Treiber"


def is_autostart_enabled() -> bool:
    """Return True if the systemd boot unit for loading patched ath12k is enabled."""
    return AUTOSTART_UNIT_LINK.exists()


def read_owly_mode() -> str:
    """Read configured mode from /etc/owly/drivers.toml."""
    if not DRIVERS_TOML.exists():
        return "Standard"
    try:
        data = tomllib.loads(DRIVERS_TOML.read_text(encoding="utf-8"))
        drv = data.get("drivers", {}).get("ath12k_wifi7_pci", {})
        mode = drv.get("mode")
        if isinstance(mode, str) and mode:
            return mode
    except (OSError, tomllib.TOMLDecodeError):
        pass
    return "unbekannt"


def set_badge(label: QLabel, text: str, tone: str) -> None:
    """Style a status pill with readable colors for both light and dark Plasma themes."""
    palette = {
        "ok": ("#1e6f3d", "#e7f6ec", "#4ca36d"),
        "warn": ("#8a5300", "#fff4df", "#d49b38"),
        "err": ("#9c1c1c", "#fdeaea", "#d46a6a"),
        "idle": ("#3a4149", "#eef1f4", "#b8c0c8"),
    }
    fg, bg, border = palette.get(tone, palette["idle"])
    label.setText(text)
    label.setStyleSheet(
        f"QLabel {{ color: {fg}; background-color: {bg}; border: 1px solid {border}; "
        "border-radius: 10px; padding: 3px 10px; font-weight: bold; }"
    )


class FileDropListWidget(QListWidget):
    """QListWidget supporting drag-and-drop of local files from Dolphin/desktop."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        if not event.mimeData().hasUrls():
            super().dropEvent(event)
            return
        added = False
        for url in event.mimeData().urls():
            if url.isLocalFile():
                path = url.toLocalFile()
                if os.path.isfile(path):
                    self.add_unique_file(path)
                    added = True
        if added:
            event.acceptProposedAction()

    def add_unique_file(self, path: str) -> None:
        existing = {
            self.item(i).data(Qt.ItemDataRole.UserRole)
            for i in range(self.count())
        }
        if path in existing:
            return
        item = QListWidgetItem(f"{Path(path).name}  ({path})")
        item.setData(Qt.ItemDataRole.UserRole, path)
        item.setToolTip(path)
        self.addItem(item)


class OwlyWindow(QMainWindow):
    """Main desktop window for managing patched driver, Owly radio, receive, browse, and send."""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("AirDrop (Owly — Qualcomm WCN7850)")
        self.resize(1080, 760)
        self.setMinimumSize(880, 640)

        # Managed child processes
        self.radio_proc: QProcess | None = None
        self.receive_proc: QProcess | None = None
        self.browse_proc: QProcess | None = None
        self.send_proc: QProcess | None = None
        self.admin_proc: QProcess | None = None
        self.wifi_probe_proc: QProcess | None = None

        self._line_buffers: dict[int, bytearray] = {}
        self._recv_err_buf = bytearray()
        self._radio_ready = False
        self._radio_stopping = False
        self._last_peers_raw: str | None = None
        self._pending_sender: str = ""
        self._pending_model: str = ""
        self._pending_items: list[str] = []
        self._collecting_offer = False
        self._known_receivers: dict[str, dict] = {}
        self._active_mode: str = ""
        self._after_radio_stop_cb = None
        self._send_queue: list[tuple[str, str]] = []
        self._send_files: list[str] = []
        self._send_total: int = 0
        self._send_ok: int = 0
        self._send_failed: int = 0
        self._send_current_name: str = ""
        self._send_last_reason: str = ""
        self._send_last_code: int = 0
        self._close_after_radio_stop: bool = False
        self._close_after_link_stop: bool = False

        self._stop_kill_timer = QTimer(self)
        self._stop_kill_timer.setSingleShot(True)
        self._stop_kill_timer.setInterval(45000)
        self._stop_kill_timer.timeout.connect(self._force_kill_radio_if_hung)

        self._log_file_initialized = False
        self._build_ui()
        self._refresh_system_status(sync_combo=True)

        self._status_timer = QTimer(self)
        self._status_timer.setInterval(3000)
        self._status_timer.timeout.connect(self._refresh_system_status)
        self._status_timer.start()

    def _build_ui(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setSpacing(10)
        root.setContentsMargins(12, 12, 12, 12)

        self.tabs = QTabWidget()
        airdrop_page = QWidget()
        airdrop_layout = QVBoxLayout(airdrop_page)
        airdrop_layout.setSpacing(10)
        airdrop_layout.setContentsMargins(6, 6, 6, 6)

        # 1. System & Driver bar
        sys_box = QGroupBox("System & Treiber")
        sys_layout = QVBoxLayout(sys_box)

        pills_row = QHBoxLayout()
        self.driver_badge = QLabel("Treiber: …")
        self.mode_badge = QLabel("Modus: …")
        self.wifi_badge = QLabel("WLAN: …")
        pills_row.addWidget(QLabel("Treiber:"))
        pills_row.addWidget(self.driver_badge)
        pills_row.addSpacing(10)
        pills_row.addWidget(QLabel("Modus:"))
        pills_row.addWidget(self.mode_badge)
        pills_row.addSpacing(10)
        pills_row.addWidget(QLabel(f"WLAN ({WIFI_IFACE}):"))
        pills_row.addWidget(self.wifi_badge)
        pills_row.addStretch(1)
        sys_layout.addLayout(pills_row)

        actions_row = QHBoxLayout()
        self.btn_load_driver = QPushButton("Gepatchten Treiber laden")
        self.btn_load_driver.clicked.connect(self._on_load_driver)
        actions_row.addWidget(self.btn_load_driver)

        self.btn_autostart = QPushButton("Autostart aktivieren")
        self.btn_autostart.clicked.connect(self._on_toggle_autostart)
        actions_row.addWidget(self.btn_autostart)

        actions_row.addSpacing(12)
        actions_row.addWidget(QLabel("Radio-Modus:"))
        self.mode_combo = QComboBox()
        for key, label in MODE_OPTIONS:
            self.mode_combo.addItem(label, key)
        self.mode_combo.currentIndexChanged.connect(self._update_mode_apply_button)
        actions_row.addWidget(self.mode_combo, 1)

        self.btn_apply_mode = QPushButton("Modus übernehmen")
        self.btn_apply_mode.clicked.connect(self._on_apply_mode)
        actions_row.addWidget(self.btn_apply_mode)

        actions_row.addSpacing(12)
        self.btn_restore_stock = QPushButton("WLAN-Reset / Stock")
        self.btn_restore_stock.clicked.connect(self._on_restore_stock)
        actions_row.addWidget(self.btn_restore_stock)
        sys_layout.addLayout(actions_row)
        airdrop_layout.addWidget(sys_box)

        # 2. Radio control bar
        radio_box = QGroupBox("AirDrop-Radio (awdl0)")
        radio_row = QHBoxLayout(radio_box)

        self.btn_radio = QPushButton("AirDrop starten")
        self.btn_radio.setMinimumHeight(40)
        self.btn_radio.setMinimumWidth(190)
        self.btn_radio.setStyleSheet("QPushButton { font-weight: 700; font-size: 14px; }")
        self.btn_radio.clicked.connect(self._on_toggle_radio)
        radio_row.addWidget(self.btn_radio)

        self.radio_badge = QLabel("Aus")
        set_badge(self.radio_badge, "Aus", "idle")
        radio_row.addWidget(self.radio_badge)

        self.peers_badge = QLabel("Peers: —")
        set_badge(self.peers_badge, "Peers: —", "idle")
        radio_row.addWidget(self.peers_badge)

        self.chk_auto_receive = QCheckBox("Empfang beim Start automatisch aktivieren")
        self.chk_auto_receive.setChecked(True)
        radio_row.addWidget(self.chk_auto_receive)
        radio_row.addStretch(1)
        airdrop_layout.addWidget(radio_box)

        # 3. Main split workspace: Receive | Send
        splitter = QSplitter(Qt.Orientation.Horizontal)

        # Left pane: Receive
        recv_box = QGroupBox("Empfangen (Apple → Laptop)")
        recv_layout = QVBoxLayout(recv_box)

        dir_row = QHBoxLayout()
        dir_row.addWidget(QLabel("Zielordner:"))
        self.dir_edit = QLineEdit(str(Path.home() / "Downloads"))
        dir_row.addWidget(self.dir_edit, 1)
        btn_pick_dir = QPushButton("Ordner…")
        btn_pick_dir.clicked.connect(self._on_pick_dir)
        dir_row.addWidget(btn_pick_dir)
        btn_open_dir = QPushButton("Öffnen")
        btn_open_dir.clicked.connect(self._on_open_dir)
        dir_row.addWidget(btn_open_dir)
        recv_layout.addLayout(dir_row)

        recv_ctrl_row = QHBoxLayout()
        self.btn_receive = QPushButton("Empfang starten")
        self.btn_receive.setEnabled(False)
        self.btn_receive.clicked.connect(self._on_toggle_receive)
        recv_ctrl_row.addWidget(self.btn_receive)

        self.chk_auto_accept = QCheckBox("Automatisch annehmen")
        self.chk_auto_accept.toggled.connect(self._on_auto_accept_toggled)
        recv_ctrl_row.addWidget(self.chk_auto_accept)

        self.recv_status_label = QLabel("Nicht aktiv")
        recv_ctrl_row.addStretch(1)
        recv_ctrl_row.addWidget(self.recv_status_label)
        recv_layout.addLayout(recv_ctrl_row)

        # Pending request card
        self.request_frame = QFrame()
        self.request_frame.setFrameShape(QFrame.Shape.StyledPanel)
        self.request_frame.setVisible(False)
        req_layout = QVBoxLayout(self.request_frame)
        self.request_title_label = QLabel("Eingehende AirDrop-Anfrage")
        self.request_title_label.setStyleSheet("font-weight: 700;")
        self.request_items_label = QLabel("")
        self.request_items_label.setWordWrap(True)
        req_btn_row = QHBoxLayout()
        self.btn_accept_req = QPushButton("Annehmen")
        self.btn_accept_req.clicked.connect(lambda: self._answer_request(True))
        self.btn_decline_req = QPushButton("Ablehnen")
        self.btn_decline_req.clicked.connect(lambda: self._answer_request(False))
        req_btn_row.addWidget(self.btn_accept_req)
        req_btn_row.addWidget(self.btn_decline_req)
        req_btn_row.addStretch(1)
        req_layout.addWidget(self.request_title_label)
        req_layout.addWidget(self.request_items_label)
        req_layout.addLayout(req_btn_row)
        recv_layout.addWidget(self.request_frame)

        recv_layout.addWidget(QLabel("Empfangene Dateien & Links (Doppelklick zum Öffnen):"))
        self.received_list = QListWidget()
        self.received_list.itemDoubleClicked.connect(self._on_open_received_item)
        recv_layout.addWidget(self.received_list, 1)
        splitter.addWidget(recv_box)

        # Right pane: Browse & Send
        send_box = QGroupBox("Senden (Laptop → Apple)")
        send_layout = QVBoxLayout(send_box)
        send_layout.setSpacing(8)

        browse_row = QHBoxLayout()
        self.btn_browse = QPushButton("Geräte suchen (12 s)")
        self.btn_browse.setEnabled(False)
        self.btn_browse.clicked.connect(self._on_browse)
        browse_row.addWidget(self.btn_browse)
        self.browse_status_label = QLabel("Radio muss aktiv sein")
        browse_row.addWidget(self.browse_status_label, 1)
        send_layout.addLayout(browse_row)

        send_layout.addWidget(QLabel("Gefundene Geräte (Strg+Klick für mehrere):"))
        self.devices_list = QTreeWidget()
        self.devices_list.setHeaderLabels(["Gerät", "ID", "Adresse"])
        self.devices_list.setRootIsDecorated(False)
        self.devices_list.setAlternatingRowColors(True)
        self.devices_list.setUniformRowHeights(True)
        self.devices_list.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.devices_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.devices_list.setMinimumHeight(230)
        header = self.devices_list.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.devices_list.itemSelectionChanged.connect(self._update_send_button_state)
        send_layout.addWidget(self.devices_list, 2)

        send_layout.addWidget(QLabel("Dateien zum Senden (oder hierher ziehen):"))
        files_btn_row = QHBoxLayout()
        self.btn_add_files = QPushButton("Dateien wählen…")
        self.btn_add_files.clicked.connect(self._on_add_files)
        files_btn_row.addWidget(self.btn_add_files)
        self.btn_remove_files = QPushButton("Entfernen")
        self.btn_remove_files.clicked.connect(self._on_remove_selected_files)
        files_btn_row.addWidget(self.btn_remove_files)
        self.btn_clear_files = QPushButton("Leeren")
        self.btn_clear_files.clicked.connect(self._on_clear_files)
        files_btn_row.addWidget(self.btn_clear_files)
        files_btn_row.addStretch(1)
        send_layout.addLayout(files_btn_row)

        self.send_files_list = FileDropListWidget()
        self.send_files_list.setMinimumHeight(110)
        self.send_files_list.model().rowsInserted.connect(self._update_send_button_state)
        self.send_files_list.model().rowsRemoved.connect(self._update_send_button_state)
        send_layout.addWidget(self.send_files_list, 1)

        send_btn_row = QHBoxLayout()
        self.btn_send = QPushButton("An ausgewähltes Gerät senden")
        self.btn_send.setEnabled(False)
        self.btn_send.setMinimumHeight(34)
        self.btn_send.clicked.connect(self._on_send)
        send_btn_row.addWidget(self.btn_send)
        self.send_status_label = QLabel("")
        send_btn_row.addWidget(self.send_status_label, 1)
        send_layout.addLayout(send_btn_row)
        splitter.addWidget(send_box)

        splitter.setSizes([440, 600])
        airdrop_layout.addWidget(splitter, 1)

        # 4. Log drawer (built before DirectDropTab so startup messages appear in log_view)
        log_box = QGroupBox("Protokoll")
        log_layout = QVBoxLayout(log_box)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(400)
        self.log_view.setMaximumHeight(130)
        self.log_view.setStyleSheet("font-family: monospace; font-size: 11px;")
        log_layout.addWidget(self.log_view)
        log_tools = QHBoxLayout()
        log_tools.addStretch(1)
        btn_clear_log = QPushButton("Log leeren")
        btn_clear_log.clicked.connect(self.log_view.clear)
        log_tools.addWidget(btn_clear_log)
        log_layout.addLayout(log_tools)

        self.tabs.addTab(airdrop_page, "Apple AirDrop (Owly)")
        self.directdrop_tab = DirectDropTab(
            BASE_DIR,
            self._log,
            is_airdrop_active_cb=lambda: self.radio_proc is not None,
            stop_airdrop_cb=self._stop_radio_then,
        )
        self.tabs.addTab(self.directdrop_tab, "DirectDrop (Linux ↔ Linux · 5 GHz)")
        root.addWidget(self.tabs, 1)
        root.addWidget(log_box)

        quit_act = QAction("Beenden", self)
        quit_act.setShortcut("Ctrl+Q")
        quit_act.triggered.connect(self.close)
        self.addAction(quit_act)

    def _log(self, msg: str) -> None:
        now = datetime.now()
        stamp = now.strftime("%H:%M:%S")
        file_stamp = now.strftime("%Y-%m-%d %H:%M:%S")
        lines = msg.splitlines()
        for line in lines:
            self.log_view.appendPlainText(f"[{stamp}] {line}")
        try:
            if not self._log_file_initialized:
                self._log_file_initialized = True
                if LOG_FILE.exists() and LOG_FILE.stat().st_size > 512 * 1024:
                    LOG_FILE.write_text("", encoding="utf-8")
            with LOG_FILE.open("a", encoding="utf-8") as fh:
                for line in lines:
                    fh.write(f"[{file_stamp}] {line}\n")
        except OSError:
            pass

    def _refresh_system_status(self, sync_combo: bool = False) -> None:
        patched, driver_text = read_driver_state()
        set_badge(self.driver_badge, driver_text, "ok" if patched else "warn")

        mode = read_owly_mode()
        self._active_mode = mode
        tone = "ok" if mode == "concurrent" else "idle"
        set_badge(self.mode_badge, mode, tone)
        if sync_combo and not self.admin_proc:
            idx = self.mode_combo.findData(mode)
            if idx >= 0:
                self.mode_combo.setCurrentIndex(idx)
        self._update_mode_apply_button()
        self._update_autostart_button()

        self._probe_wifi_status()

    def _update_autostart_button(self) -> None:
        if is_autostart_enabled():
            self.btn_autostart.setText("Autostart: Aktiv (aus)")
            self.btn_autostart.setToolTip(
                "Lädt den gepatchten Treiber bei jedem Boot automatisch. Klicken zum Deaktivieren."
            )
            self.btn_autostart.setStyleSheet(
                "QPushButton { color: #1e6f3d; background-color: #e7f6ec; "
                "border: 1px solid #4ca36d; border-radius: 6px; padding: 5px 10px; "
                "font-weight: bold; }"
            )
        else:
            self.btn_autostart.setText("Autostart aktivieren")
            self.btn_autostart.setToolTip(
                "Richtet einen systemd-Dienst ein, der den gepatchten Treiber bei jedem Boot lädt."
            )
            self.btn_autostart.setStyleSheet("")

    def _update_mode_apply_button(self) -> None:
        selected = str(self.mode_combo.currentData() or "")
        pending = bool(selected and selected != self._active_mode)
        if self.admin_proc is not None:
            self.btn_apply_mode.setEnabled(False)
            return
        if pending:
            self.btn_apply_mode.setEnabled(True)
            self.btn_apply_mode.setText("Modus übernehmen (aktivieren)")
            self.btn_apply_mode.setStyleSheet(
                "QPushButton { background-color: #2563eb; color: #ffffff; "
                "border: 1px solid #1d4ed8; border-radius: 6px; padding: 5px 12px; "
                "font-weight: bold; }"
            )
        else:
            self.btn_apply_mode.setEnabled(False)
            self.btn_apply_mode.setText("Modus übernehmen")
            self.btn_apply_mode.setStyleSheet("")

    def _probe_wifi_status(self) -> None:
        if self.wifi_probe_proc is not None:
            return
        proc = QProcess(self)
        self.wifi_probe_proc = proc
        proc.finished.connect(self._on_wifi_probe_finished)
        proc.start("nmcli", ["-t", "-f", "DEVICE,STATE,CONNECTION", "dev", "status"])

    def _on_wifi_probe_finished(self) -> None:
        proc = self.wifi_probe_proc
        self.wifi_probe_proc = None
        if not proc:
            return
        out = bytes(proc.readAllStandardOutput()).decode("utf-8", errors="replace")
        state_text = "Unbekannt"
        tone = "idle"
        for line in out.splitlines():
            parts = line.split(":", 2)
            if len(parts) == 3 and parts[0] == WIFI_IFACE:
                dev_state, conn = parts[1], parts[2]
                if dev_state == "connected":
                    state_text = f"Verbunden ({conn})" if conn else "Verbunden"
                    tone = "ok"
                elif dev_state in ("connecting", "configuring"):
                    state_text = "Verbindet…"
                    tone = "warn"
                else:
                    state_text = f"Getrennt ({dev_state})"
                    tone = "warn"
                break
        set_badge(self.wifi_badge, state_text, tone)
        proc.deleteLater()

    # --- Privileged maintenance actions (via pkexec) ---

    def _set_admin_busy(self, busy: bool) -> None:
        self.btn_load_driver.setEnabled(not busy)
        self.btn_autostart.setEnabled(not busy)
        self.btn_restore_stock.setEnabled(not busy)
        self.mode_combo.setEnabled(not busy)
        if busy:
            self.btn_apply_mode.setEnabled(False)
        else:
            self._update_mode_apply_button()

    def _run_pkexec_script(self, script: Path, args: list[str], title: str) -> None:
        if self.admin_proc is not None:
            QMessageBox.information(self, "Bitte warten", "Es läuft bereits eine System-Aktion.")
            return
        if not script.exists():
            QMessageBox.critical(self, "Skript fehlt", f"Nicht gefunden:\n{script}")
            return

        if self.radio_proc is not None:
            self._log(f"Stoppe AirDrop-Radio vor '{title}'…")
            self._after_radio_stop_cb = lambda: self._launch_pkexec(script, args, title)
            self._stop_radio()
            return

        self._launch_pkexec(script, args, title)

    def _launch_pkexec(self, script: Path, args: list[str], title: str) -> None:
        self._set_admin_busy(True)
        self._log(f"Starte {title}: pkexec {script.name} {' '.join(args)}")
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.admin_proc = proc
        proc.readyReadStandardOutput.connect(
            lambda p=proc: self._log(
                bytes(p.readAllStandardOutput()).decode("utf-8", errors="replace").rstrip()
            )
        )
        proc.finished.connect(
            lambda code, _st, t=title, p=proc: self._on_admin_finished(t, code, p)
        )
        proc.start("pkexec", [str(script), *args])

    def _on_admin_finished(self, title: str, code: int, proc: QProcess) -> None:
        rem = bytes(proc.readAllStandardOutput()).decode("utf-8", errors="replace").strip()
        if rem:
            self._log(rem)
        self.admin_proc = None
        proc.deleteLater()
        self._set_admin_busy(False)
        self._refresh_system_status(sync_combo=True)
        if code == 0:
            self._log(f"'{title}' erfolgreich abgeschlossen.")
        elif code in (126, 127):
            self._log(f"'{title}' abgebrochen oder Authentifizierung fehlgeschlagen (Exit {code}).")
        else:
            QMessageBox.warning(
                self,
                f"{title} fehlgeschlagen",
                f"Befehl endete mit Exit-Code {code}.\nDetails siehe Protokoll.",
            )

    def _on_load_driver(self) -> None:
        self._run_pkexec_script(LOAD_DRIVER_SCRIPT, [], "Gepatchten Treiber laden")

    def _on_toggle_autostart(self) -> None:
        if is_autostart_enabled():
            reply = QMessageBox.question(
                self,
                "Boot-Autostart deaktivieren",
                "Soll der automatische Start des gepatchten Treibers beim Booten entfernt werden?",
            )
            if reply == QMessageBox.StandardButton.Yes:
                self._run_pkexec_script(
                    UNINSTALL_AUTOSTART_SCRIPT, [], "Autostart deaktivieren"
                )
        else:
            self._run_pkexec_script(
                INSTALL_AUTOSTART_SCRIPT, [], "Autostart aktivieren"
            )

    def _on_apply_mode(self) -> None:
        mode = self.mode_combo.currentData()
        if not mode:
            return
        self._run_pkexec_script(SWITCH_MODE_SCRIPT, [str(mode)], f"Modus → {mode}")

    def _on_restore_stock(self) -> None:
        reply = QMessageBox.question(
            self,
            "WLAN-Reset & Stock-Treiber",
            "Soll das AirDrop-Radio gestoppt, der Stock-Treiber geladen und ein PCIe-Reset "
            "der WLAN-Karte durchgeführt werden?",
        )
        if reply == QMessageBox.StandardButton.Yes:
            self._run_pkexec_script(
                RESTORE_DRIVER_SCRIPT, ["--pci-reset"], "WLAN-Reset / Stock-Treiber"
            )

    # --- Radio lifecycle (`owly radio up`) ---

    def _on_toggle_radio(self) -> None:
        if self.radio_proc is None:
            self._start_radio()
        else:
            self._stop_radio()

    def _start_radio(self) -> None:
        if self.radio_proc is not None:
            return
        if self.directdrop_tab.is_link_active():
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("DirectDrop-Link aktiv")
            box.setText(
                "DirectDrop (Wi-Fi Direct) nutzt aktuell die WLAN-Karte.\n"
                "Soll der DirectDrop-Link zuerst getrennt und dann AirDrop gestartet werden?"
            )
            btn_stop = box.addButton(
                "DirectDrop trennen && starten", QMessageBox.ButtonRole.AcceptRole
            )
            box.addButton("Abbrechen", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(btn_stop)
            box.exec()
            if box.clickedButton() == btn_stop:
                self.directdrop_tab.stop_link_async(self._start_radio)
            return
        patched, _ = read_driver_state()
        if not patched:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("Stock-Treiber aktiv")
            box.setText(
                "Aktuell ist der Standard-Treiber (Stock) aktiv — nach einem Neustart muss "
                "der gepatchte Treiber erst wieder in den RAM geladen werden."
            )
            btn_load = box.addButton(
                "Gepatchten Treiber laden", QMessageBox.ButtonRole.AcceptRole
            )
            btn_anyway = box.addButton(
                "Trotzdem starten", QMessageBox.ButtonRole.DestructiveRole
            )
            box.addButton("Abbrechen", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(btn_load)
            box.exec()
            clicked = box.clickedButton()
            if clicked == btn_load:
                self._on_load_driver()
                return
            if clicked != btn_anyway:
                return

        self._radio_ready = False
        self._radio_stopping = False
        self._last_peers_raw = None
        self.btn_radio.setEnabled(True)
        self.btn_radio.setText("AirDrop stoppen")
        set_badge(self.radio_badge, "Wird gestartet…", "warn")
        set_badge(self.peers_badge, "Peers: —", "idle")
        self._log("Starte: owly radio up")

        prog, cmd_args = owly_cmd(["radio", "up"])
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.radio_proc = proc
        self._line_buffers[id(proc)] = bytearray()
        proc.readyReadStandardOutput.connect(
            lambda p=proc: self._read_lines_stdout(p, self._handle_radio_line)
        )
        proc.finished.connect(lambda code, _st, p=proc: self._on_radio_finished(code, p))
        proc.start(prog, cmd_args)

    def _stop_radio_then(self, cb) -> None:
        if self.radio_proc is None:
            cb()
            return
        self._after_radio_stop_cb = cb
        self._stop_radio()

    def _stop_radio(self) -> None:
        self._stop_receive()
        self._stop_browse()
        self._stop_send()
        if self.radio_proc is None or self._radio_stopping:
            return
        self._radio_stopping = True
        self.btn_radio.setEnabled(False)
        set_badge(self.radio_badge, "Stoppt & verbindet WLAN…", "warn")
        self._log("Beende AirDrop-Radio sauber (warte auf WLAN-Reconnect)…")
        self.radio_proc.terminate()
        self._stop_kill_timer.start(45000)

    def _force_kill_radio_if_hung(self) -> None:
        if self.radio_proc is not None and self._radio_stopping:
            self._log("Radio-Prozess reagiert nach 45 s nicht — erzwinge Beendigung.")
            self.radio_proc.kill()

    def _handle_radio_line(self, line: str) -> None:
        if "awdl0 is up:" in line:
            self._radio_ready = True
            mode = read_owly_mode()
            set_badge(self.radio_badge, f"Aktiv (awdl0, {mode})", "ok")
            self.btn_receive.setEnabled(True)
            self.btn_browse.setEnabled(True)
            self.browse_status_label.setText("Bereit")
            self._update_send_button_state()
            self._log(line)
            if self.chk_auto_receive.isChecked() and self.receive_proc is None:
                self._start_receive()
            return

        if line.startswith("peers:"):
            peers_part = line.split("peers:", 1)[1].strip()
            if peers_part == "none":
                set_badge(self.peers_badge, "Peers: keine", "idle")
                peer_sig = "none"
            else:
                peers = [p.strip() for p in peers_part.split(",") if p.strip()]
                set_badge(self.peers_badge, f"Peers: {len(peers)}", "ok")
                peer_sig = ",".join(sorted(p.split()[0] for p in peers))
            if peer_sig != self._last_peers_raw:
                self._last_peers_raw = peer_sig
                self._log(line)
            return

        self._log(line)

    def _on_radio_finished(self, code: int, proc: QProcess) -> None:
        self._stop_kill_timer.stop()
        self._flush_remaining_lines(proc, self._handle_radio_line)
        self._line_buffers.pop(id(proc), None)
        self.radio_proc = None
        self._radio_ready = False
        was_stopping = self._radio_stopping
        self._radio_stopping = False
        proc.deleteLater()

        self._stop_receive()
        self._stop_browse()
        self.btn_radio.setEnabled(True)
        self.btn_radio.setText("AirDrop starten")
        self.btn_receive.setEnabled(False)
        self.btn_browse.setEnabled(False)
        self.browse_status_label.setText("Radio muss aktiv sein")
        set_badge(self.peers_badge, "Peers: —", "idle")
        self._update_send_button_state()

        if was_stopping or code == 0:
            set_badge(self.radio_badge, "Aus", "idle")
            self._log("AirDrop-Radio gestoppt.")
        else:
            set_badge(self.radio_badge, f"Fehler (Exit {code})", "err")
            self._log(f"AirDrop-Radio unerwartet beendet (Exit-Code {code}).")

        self._refresh_system_status()
        if self._close_after_radio_stop:
            self._close_after_radio_stop = False
            self._after_radio_stop_cb = None
            QTimer.singleShot(0, self.close)
            return
        if self._after_radio_stop_cb is not None:
            cb = self._after_radio_stop_cb
            self._after_radio_stop_cb = None
            cb()
            return
        QTimer.singleShot(5000, self._ensure_wifi_reconnected)

    def _ensure_wifi_reconnected(self) -> None:
        if self.radio_proc is not None or self.admin_proc is not None:
            return
        if not self.wifi_badge.text().startswith("Getrennt"):
            return
        self._log("WLAN noch getrennt — starte automatischen Reconnect (nmcli)…")
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        proc.finished.connect(lambda _c, _s, p=proc: p.deleteLater())
        proc.start("nmcli", ["device", "connect", WIFI_IFACE])

    # --- Receiving (`owly receive --dir <dir>`) ---

    def _on_pick_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "Zielordner für AirDrop-Empfang wählen", self.dir_edit.text()
        )
        if chosen:
            self.dir_edit.setText(chosen)

    def _on_open_dir(self) -> None:
        path = Path(self.dir_edit.text()).expanduser()
        if path.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _on_toggle_receive(self) -> None:
        if self.receive_proc is None:
            self._start_receive()
        else:
            self._stop_receive()

    def _on_auto_accept_toggled(self, _checked: bool) -> None:
        if self.receive_proc is not None and self._radio_ready:
            self._stop_receive()
            QTimer.singleShot(250, self._start_receive)

    def _start_receive(self) -> None:
        if self.receive_proc is not None or not self._radio_ready:
            return
        target_dir = Path(self.dir_edit.text()).expanduser()
        target_dir.mkdir(parents=True, exist_ok=True)

        args = ["receive", "--dir", str(target_dir)]
        if self.chk_auto_accept.isChecked():
            args.append("--accept")

        self.btn_receive.setText("Empfang stoppen")
        self.dir_edit.setEnabled(False)
        self.recv_status_label.setText("Startet…")
        self._recv_err_buf.clear()
        self._pending_sender = ""
        self._pending_model = ""
        self._pending_items.clear()
        self._collecting_offer = False
        self._log(f"Starte: owly {' '.join(args)}")

        prog, cmd_args = owly_cmd(args)
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.SeparateChannels)
        self.receive_proc = proc
        self._line_buffers[id(proc)] = bytearray()
        proc.readyReadStandardOutput.connect(
            lambda p=proc: self._read_lines_stdout(p, self._handle_receive_stdout_line)
        )
        proc.readyReadStandardError.connect(
            lambda p=proc: self._read_receive_stderr(p)
        )
        proc.finished.connect(lambda code, _st, p=proc: self._on_receive_finished(code, p))
        proc.start(prog, cmd_args)

    def _stop_receive(self) -> None:
        proc = self.receive_proc
        if proc is None:
            return
        self._collecting_offer = False
        self._pending_items.clear()
        self.request_frame.setVisible(False)
        if not self.chk_auto_accept.isChecked():
            proc.closeWriteChannel()
        proc.terminate()

    def _on_receive_finished(self, code: int, proc: QProcess) -> None:
        self._flush_remaining_lines(proc, self._handle_receive_stdout_line)
        self._line_buffers.pop(id(proc), None)
        self.receive_proc = None
        proc.deleteLater()
        self._collecting_offer = False
        self._pending_items.clear()
        self.request_frame.setVisible(False)
        self.btn_receive.setText("Empfang starten")
        self.dir_edit.setEnabled(True)
        self.recv_status_label.setText("Nicht aktiv" if code == 0 else f"Beendet ({code})")

    def _read_receive_stderr(self, proc: QProcess) -> None:
        self._recv_err_buf.extend(bytes(proc.readAllStandardError()))
        while b"\n" in self._recv_err_buf:
            idx = self._recv_err_buf.index(b"\n")
            line = bytes(self._recv_err_buf[:idx]).decode("utf-8", errors="replace").rstrip("\r")
            del self._recv_err_buf[: idx + 1]
            self._handle_receive_stderr_line(line)

        # `accept? [y/N] ` is printed via eprint! without a trailing newline
        tail = self._recv_err_buf.decode("utf-8", errors="replace")
        if "accept? [y/N]" in tail:
            self._recv_err_buf.clear()
            self._handle_receive_stderr_line(tail.strip())

    def _handle_receive_stderr_line(self, raw_line: str) -> None:
        line = raw_line.strip()
        if not line:
            return

        if "receiving as " in raw_line:
            self.recv_status_label.setText("Sichtbar & empfangsbereit")
            self._log(line)
            return

        m = WANTS_TO_SEND_RE.match(line)
        if m:
            self._pending_sender = m.group(1)
            self._pending_model = m.group(2)
            self._pending_items = []
            self._collecting_offer = True
            self._log(f"[receive] {line}")
            return

        if self._collecting_offer and raw_line.startswith("  "):
            self._pending_items.append(line)
            self._log(f"[receive]   {line}")
            return

        if "accept? [y/N]" in line:
            self._collecting_offer = False
            if not self.chk_auto_accept.isChecked():
                self._show_pending_request()
            return

        self._collecting_offer = False
        if "transfer failed:" in line:
            reason = line.split("transfer failed:", 1)[1].strip()
            short = reason if len(reason) <= 45 else reason[:42] + "…"
            self.recv_status_label.setText(f"Abgebrochen: {short}")
            self.request_frame.setVisible(False)
        elif any(
            marker in line
            for marker in ("timed out", "the request was withdrawn")
        ):
            self.request_frame.setVisible(False)
        self._log(f"[receive] {line}")

    def _show_pending_request(self) -> None:
        sender_label = self._pending_sender or "Unbekannt"
        if self._pending_model:
            sender_label = f"{sender_label} ({self._pending_model})"
        self.request_title_label.setText(f"AirDrop von {sender_label} (ca. 15 s Zeit)")
        self.request_items_label.setText(
            "\n".join(f"• {x}" for x in self._pending_items) or "• Datei / Element"
        )
        self.request_frame.setVisible(True)
        self.raise_()
        self.activateWindow()

    def _answer_request(self, accept: bool) -> None:
        if self.receive_proc is None:
            return
        self.receive_proc.write(b"y\n" if accept else b"n\n")
        self.request_frame.setVisible(False)
        self._log(
            f"Anfrage von {self._pending_sender or 'Gerät'} "
            f"{'angenommen' if accept else 'abgelehnt'}."
        )

    def _handle_receive_stdout_line(self, line: str) -> None:
        stripped = line.strip()
        if not stripped:
            return
        self.request_frame.setVisible(False)
        if stripped.startswith('"') and stripped.endswith('"') and "://" in stripped:
            url_str = stripped[1:-1]
            item = QListWidgetItem(f"Link: {url_str}")
            item.setData(Qt.ItemDataRole.UserRole, ("url", url_str))
            self.received_list.insertItem(0, item)
            self._log(f"Link empfangen: {url_str}")
        else:
            item = QListWidgetItem(f"Datei: {Path(stripped).name}  ({stripped})")
            item.setData(Qt.ItemDataRole.UserRole, ("file", stripped))
            self.received_list.insertItem(0, item)
            self._log(f"Empfangen: {stripped}")

    def _on_open_received_item(self, item: QListWidgetItem) -> None:
        data = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(data, tuple) or len(data) != 2:
            return
        kind, value = data
        if kind == "file":
            QDesktopServices.openUrl(QUrl.fromLocalFile(value))

    # --- Browse & Send (`owly browse --seconds 12`, `owly send`) ---

    def _on_browse(self) -> None:
        if not self._radio_ready or self.browse_proc is not None:
            return
        self._known_receivers.clear()
        self.devices_list.clear()
        self.btn_browse.setEnabled(False)
        self.browse_status_label.setText("Suche Geräte in der Nähe…")
        self._log("Starte: owly browse --seconds 12")

        prog, cmd_args = owly_cmd(["browse", "--seconds", "12"])
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.SeparateChannels)
        self.browse_proc = proc
        self._line_buffers[id(proc)] = bytearray()
        proc.readyReadStandardOutput.connect(
            lambda p=proc: self._read_lines_stdout(p, self._handle_browse_line)
        )
        proc.readyReadStandardError.connect(lambda p=proc: self._read_proc_stderr(p, "browse"))
        proc.finished.connect(lambda code, _st, p=proc: self._on_browse_finished(code, p))
        proc.start(prog, cmd_args)

    def _stop_browse(self) -> None:
        if self.browse_proc is not None:
            self.browse_proc.terminate()

    def _handle_browse_line(self, line: str) -> None:
        m = BROWSE_LINE_RE.match(line) or BROWSE_FALLBACK_RE.match(line)
        if not m:
            self._log(f"[browse] {line}")
            return
        rec_id, name, addr = m.group(1), m.group(2), m.group(3)
        name = name.strip().strip('"')
        if not rec_id or rec_id in self._known_receivers:
            return

        self._known_receivers[rec_id] = {"id": rec_id, "name": name, "address": addr}
        item = QTreeWidgetItem([name or rec_id, rec_id, addr])
        item.setData(0, Qt.ItemDataRole.UserRole, rec_id)
        item.setToolTip(0, f"{name} ({rec_id}) — {addr}")
        self.devices_list.addTopLevelItem(item)
        if self.devices_list.topLevelItemCount() == 1:
            self.devices_list.setCurrentItem(item)
        self._log(f"Gerät gefunden: {name} ({rec_id})")
        self._update_send_button_state()

    def _on_browse_finished(self, code: int, proc: QProcess) -> None:
        self._flush_remaining_lines(proc, self._handle_browse_line)
        self._line_buffers.pop(id(proc), None)
        self.browse_proc = None
        proc.deleteLater()
        self.btn_browse.setEnabled(self._radio_ready)
        count = self.devices_list.topLevelItemCount()
        if count > 0:
            self.browse_status_label.setText(f"{count} Gerät(e) gefunden")
        elif code == 0:
            if self._last_peers_raw and self._last_peers_raw != "none":
                self.browse_status_label.setText(
                    "0 Geräte (Apple-Gerät auf 'Für jeden 10 Min.' stellen)"
                )
            else:
                self.browse_status_label.setText("Keine Geräte gefunden")
        else:
            self.browse_status_label.setText(f"Suche beendet (Exit {code})")

    def _on_add_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Dateien für AirDrop auswählen", str(Path.home())
        )
        for p in paths:
            self.send_files_list.add_unique_file(p)

    def _on_remove_selected_files(self) -> None:
        for item in self.send_files_list.selectedItems():
            row = self.send_files_list.row(item)
            self.send_files_list.takeItem(row)
        self._update_send_button_state()

    def _on_clear_files(self) -> None:
        self.send_files_list.clear()
        self._update_send_button_state()

    def _update_send_button_state(self) -> None:
        selected = self.devices_list.selectedItems()
        count = len(selected)
        self.btn_send.setText(
            f"An {count} Geräte senden" if count > 1 else "An ausgewähltes Gerät senden"
        )
        has_files = self.send_files_list.count() > 0
        can_send = (
            self._radio_ready
            and count > 0
            and has_files
            and self.send_proc is None
            and not self._send_queue
        )
        self.btn_send.setEnabled(can_send)

    def _on_send(self) -> None:
        if not self._radio_ready or self.send_proc is not None or self._send_queue:
            return
        selected = self.devices_list.selectedItems()
        if not selected:
            return
        targets = [
            (item.text(0), str(item.data(0, Qt.ItemDataRole.UserRole)))
            for item in selected
        ]
        files = [
            str(self.send_files_list.item(i).data(Qt.ItemDataRole.UserRole))
            for i in range(self.send_files_list.count())
        ]
        if not files:
            return

        self._send_queue = targets
        self._send_files = files
        self._send_total = len(targets)
        self._send_ok = 0
        self._send_failed = 0
        self._start_next_send()

    def _start_next_send(self) -> None:
        if not self._send_queue or not self._radio_ready:
            self._send_queue.clear()
            self._update_send_button_state()
            self._set_final_send_status()
            return

        dev_name, rec_id = self._send_queue.pop(0)
        idx = self._send_total - len(self._send_queue)
        self._send_current_name = dev_name
        self._send_last_reason = ""
        self._send_last_code = 0

        addr = str(self._known_receivers.get(rec_id, {}).get("address") or "")
        direct_mac = mac_from_airdrop_addr(addr)
        if direct_mac:
            args = ["send", "--mac", direct_mac, "--", *self._send_files]
            target_desc = f"--mac {direct_mac}"
        else:
            args = ["send", "--to", rec_id, "--", *self._send_files]
            target_desc = f"--to {rec_id}"

        if self._send_total > 1:
            self.send_status_label.setText(f"Sende an {idx}/{self._send_total}: {dev_name}…")
        else:
            self.send_status_label.setText(f"Sende an {dev_name}…")
        self._log(
            f"Starte ({idx}/{self._send_total}): owly send {target_desc} "
            f"[{dev_name}] -- ({len(self._send_files)} Datei(en))"
        )

        prog, cmd_args = owly_cmd(args)
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.send_proc = proc
        self._line_buffers[id(proc)] = bytearray()
        self._update_send_button_state()
        proc.readyReadStandardOutput.connect(
            lambda p=proc: self._read_lines_stdout(p, self._handle_send_line)
        )
        proc.finished.connect(lambda code, _st, p=proc: self._on_send_finished(code, p))
        proc.start(prog, cmd_args)

    def _handle_send_line(self, line: str) -> None:
        # Strip carriage-return progress updates and keep the latest fragment
        cleaned = line.rsplit("\r", 1)[-1].strip()
        if not cleaned:
            return
        if cleaned.startswith("failed:"):
            self._send_last_reason = cleaned.split("failed:", 1)[1].strip()
        elif cleaned.startswith("owly:"):
            self._send_last_reason = cleaned.split("owly:", 1)[1].strip()
        elif cleaned == "declined":
            self._send_last_reason = "Vom Empfänger abgelehnt"
        self._log(f"[send] {cleaned}")

    def _set_final_send_status(self) -> None:
        if self._send_total <= 1:
            if self._send_ok == 1:
                self.send_status_label.setText("Erfolgreich gesendet")
            elif self._send_failed == 1:
                if self._send_last_reason:
                    short = (
                        self._send_last_reason
                        if len(self._send_last_reason) <= 55
                        else self._send_last_reason[:52] + "…"
                    )
                    self.send_status_label.setText(f"Fehlgeschlagen: {short}")
                elif self._send_last_code == 1:
                    self.send_status_label.setText("Vom Empfänger abgelehnt")
                else:
                    self.send_status_label.setText("Sendung fehlgeschlagen")
            return
        if self._send_failed == 0:
            self.send_status_label.setText(
                f"Erfolgreich an {self._send_ok}/{self._send_total} Geräte gesendet"
            )
        else:
            self.send_status_label.setText(
                f"Fertig: {self._send_ok} erfolgreich, {self._send_failed} fehlgeschlagen"
            )

    def _stop_send(self) -> None:
        self._send_queue.clear()
        if self.send_proc is not None:
            self.send_proc.terminate()

    def _on_send_finished(self, code: int, proc: QProcess) -> None:
        self._flush_remaining_lines(proc, self._handle_send_line)
        self._line_buffers.pop(id(proc), None)
        self.send_proc = None
        proc.deleteLater()

        name = self._send_current_name or "Gerät"
        self._send_last_code = code
        if code == 0:
            self._send_ok += 1
            self._log(f"AirDrop an {name} abgeschlossen.")
        else:
            self._send_failed += 1
            detail = f": {self._send_last_reason}" if self._send_last_reason else ""
            self._log(f"AirDrop an {name} fehlgeschlagen (Exit {code}{detail}).")

        if self._send_queue and self._radio_ready:
            self._start_next_send()
        else:
            self._send_queue.clear()
            self._update_send_button_state()
            self._set_final_send_status()

    # --- Shared stream helpers & shutdown cleanup ---

    def _read_lines_stdout(self, proc: QProcess, handler) -> None:
        buf = self._line_buffers.setdefault(id(proc), bytearray())
        buf.extend(bytes(proc.readAllStandardOutput()))
        while b"\n" in buf:
            idx = buf.index(b"\n")
            raw_line = bytes(buf[:idx]).decode("utf-8", errors="replace").rstrip("\r")
            del buf[: idx + 1]
            if raw_line.strip():
                handler(raw_line)

    def _flush_remaining_lines(self, proc: QProcess, handler) -> None:
        buf = self._line_buffers.get(id(proc))
        if not buf:
            return
        rem = bytes(buf).decode("utf-8", errors="replace").strip()
        buf.clear()
        if rem:
            handler(rem)

    def _read_proc_stderr(self, proc: QProcess, tag: str) -> None:
        err = bytes(proc.readAllStandardError()).decode("utf-8", errors="replace").strip()
        if err:
            self._log(f"[{tag}] {err}")

    def closeEvent(self, event) -> None:
        """Stop AirDrop cleanly before closing so owly always finishes Wi-Fi restoration."""
        if self.radio_proc is not None:
            if not self._close_after_radio_stop:
                self._close_after_radio_stop = True
                self._log("Fenster wird geschlossen — stoppe zuerst AirDrop und verbinde WLAN neu…")
                self._stop_radio()
                event.ignore()
                return

            reply = QMessageBox.question(
                self,
                "WLAN wird wiederhergestellt",
                "AirDrop wird noch beendet, damit sich das WLAN sauber neu verbindet.\n"
                "Wirklich sofort abbrechen? (WLAN muss sonst evtl. manuell verbunden werden.)",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self._stop_kill_timer.stop()
            self.radio_proc.kill()
            self.radio_proc.waitForFinished(1000)

        if self.directdrop_tab.is_link_active() and not self._close_after_link_stop:
            reply = QMessageBox.question(
                self,
                "DirectDrop-Link aktiv",
                "Der DirectDrop-Link (Wi-Fi Direct) ist noch aktiv.\n"
                "Soll er beim Beenden sauber getrennt werden?",
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Yes,
            )
            if reply == QMessageBox.StandardButton.Cancel:
                event.ignore()
                return
            if reply == QMessageBox.StandardButton.Yes:
                self._close_after_link_stop = True
                self.directdrop_tab.stop_link_async(lambda: QTimer.singleShot(0, self.close))
                event.ignore()
                return

        self.directdrop_tab.shutdown()
        self._status_timer.stop()
        if self.wifi_probe_proc is not None:
            self.wifi_probe_proc.waitForFinished(500)
            if self.wifi_probe_proc is not None:
                self.wifi_probe_proc.kill()
                self.wifi_probe_proc.waitForFinished(500)
        self._stop_receive()
        self._stop_browse()
        self._stop_send()
        if self.receive_proc is not None:
            self.receive_proc.waitForFinished(1000)
        super().closeEvent(event)


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("AirDrop (Owly)")
    app.setDesktopFileName("owly-airdrop")
    win = OwlyWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
