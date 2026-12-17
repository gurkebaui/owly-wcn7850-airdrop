#!/usr/bin/env python3
"""Reusable DirectDrop (5 GHz Wi-Fi Direct & LAN) QWidget tab for Owly GUIs."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import threading
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, QProcess, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from directdrop_core import (
    DEFAULT_PORT,
    DirectDropServer,
    DiscoveryService,
    derive_token,
    probe_peer,
    send_paths,
)

CONFIG_PATH = Path.home() / ".config" / "directdrop" / "config.json"


def generate_pairing() -> tuple[str, str]:
    """Generate a clean default Wi-Fi Direct SSID and 8-digit pairing code."""
    suffix = secrets.token_hex(2).upper()
    digits = "".join(str(secrets.randbelow(10)) for _ in range(8))
    return f"DIRECT-DD-{suffix}", f"{digits[:4]}-{digits[4:]}"


def _format_size(num_bytes: int) -> str:
    val = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{num_bytes} B"


def _set_badge(label: QLabel, text: str, tone: str) -> None:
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


def _detect_managed_wifi_iface() -> str:
    net_dir = Path("/sys/class/net")
    if not net_dir.exists():
        return ""
    for entry in sorted(net_dir.iterdir()):
        if entry.name in ("lo", "ddrop0") or entry.name.startswith(("owly", "p2p-")):
            continue
        if (entry / "wireless").exists():
            return entry.name
    return ""


class _QtBridge(QObject):
    offer_requested = Signal(str, list)
    recv_progress = Signal(str, str, int, int, float, bool, str)
    received_committed = Signal(str, str, int, float)
    send_progress = Signal(int, int, str, int, int, float)
    send_finished = Signal(bool, str, list)
    log_signal = Signal(str)


class PathDropListWidget(QListWidget):
    """QListWidget accepting both files and folders via drag-and-drop."""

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
                p = url.toLocalFile()
                if os.path.exists(p):
                    self.add_unique_path(p)
                    added = True
        if added:
            event.acceptProposedAction()

    def add_unique_path(self, path: str) -> None:
        existing = {
            self.item(i).data(Qt.ItemDataRole.UserRole)
            for i in range(self.count())
        }
        if path in existing:
            return
        p = Path(path)
        prefix = "[Ordner]" if p.is_dir() else "[Datei]"
        item = QListWidgetItem(f"{prefix} {p.name}  ({path})")
        item.setData(Qt.ItemDataRole.UserRole, path)
        item.setToolTip(path)
        self.addItem(item)


class DirectDropTab(QWidget):
    """Tab widget for 5 GHz Wi-Fi Direct (P2P-GO/client) and LAN file/folder transfers."""

    def __init__(
        self,
        base_dir: Path,
        log_cb: Callable[[str], None],
        is_airdrop_active_cb: Callable[[], bool] | None = None,
        stop_airdrop_cb: Callable[[Callable[[], None]], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._base_dir = Path(base_dir)
        self._link_script = self._base_dir / "directdrop-link.sh"
        self._log_cb = log_cb
        self._is_airdrop_active_cb = is_airdrop_active_cb
        self._stop_airdrop_cb = stop_airdrop_cb
        self._wifi_iface = _detect_managed_wifi_iface()
        self._config = self._load_config()

        self.admin_proc: QProcess | None = None
        self.scan_proc: QProcess | None = None
        self.status_proc: QProcess | None = None
        self.wifi_proc: QProcess | None = None
        self._after_link_stop_cb: Callable[[], None] | None = None
        self._pending_link_retry: tuple[list[str], str] | None = None

        self._link_active = False
        self._sending = False
        self._send_cancel = threading.Event()
        self._offer_lock = threading.Lock()
        self._offer_event: threading.Event | None = None
        self._offer_decision = False

        self.bridge = _QtBridge(self)
        self.bridge.offer_requested.connect(self._on_offer_requested)
        self.bridge.recv_progress.connect(self._on_recv_progress)
        self.bridge.received_committed.connect(self._on_received_committed)
        self.bridge.send_progress.connect(self._on_send_progress)
        self.bridge.send_finished.connect(self._on_send_finished)
        self.bridge.log_signal.connect(self._log)

        self._build_ui()

        dl_dir = Path(self._config["download_dir"]).expanduser()
        dl_dir.mkdir(parents=True, exist_ok=True)
        self.server = DirectDropServer(
            download_dir=dl_dir,
            token=self._current_token(),
            port=DEFAULT_PORT,
            auto_accept=bool(self._config.get("auto_accept", True)),
            on_offer=self._server_on_offer,
            on_progress=lambda s, n, d, t, m, done, err: self.bridge.recv_progress.emit(
                s, n, d, t, m, done, err
            ),
            on_received=lambda p, k, b, m: self.bridge.received_committed.emit(
                str(p), k, b, m
            ),
        )
        try:
            port = self.server.start()
            self._log(f"[DirectDrop] Empfänger aktiv auf Port {port} (TCP {port} + UDP 9471).")
        except OSError as exc:
            self._log(
                f"[DirectDrop] Hinweis: Port {DEFAULT_PORT} bereits belegt ({exc}); "
                "LAN-/Client-Senden bleibt verfügbar."
            )

        self.discovery = DiscoveryService(self._current_token, http_port=self.server.port)
        self.discovery.start()

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(2000)
        self._poll_timer.timeout.connect(self._poll_status)
        self._poll_timer.start()
        self._poll_status()

    def _log(self, msg: str) -> None:
        self._log_cb(msg)

    def _load_config(self) -> dict:
        default_ssid, default_psk = generate_pairing()
        cfg = {
            "ssid": default_ssid,
            "psk": default_psk,
            "partner_mac": "",
            "download_dir": str(Path.home() / "Downloads"),
            "auto_accept": True,
            "last_peer_ip": "",
        }
        if CONFIG_PATH.exists():
            try:
                loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cfg.update({k: v for k, v in loaded.items() if k in cfg})
            except Exception:
                pass
        return cfg

    def _save_config(self) -> None:
        self._config["ssid"] = self.ssid_edit.text().strip()
        self._config["psk"] = self.psk_edit.text().strip()
        if hasattr(self, "partner_combo"):
            self._config["partner_mac"] = self.partner_combo.currentText().strip()
        self._config["download_dir"] = self.dir_edit.text().strip()
        self._config["auto_accept"] = self.chk_auto_accept.isChecked()
        self._config["last_peer_ip"] = self.manual_ip_edit.text().strip()
        try:
            CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
            CONFIG_PATH.write_text(json.dumps(self._config, indent=2), encoding="utf-8")
            os.chmod(CONFIG_PATH, 0o600)
        except OSError:
            pass

    def _current_token(self) -> str:
        return derive_token(self.ssid_edit.text(), self.psk_edit.text())

    def _on_pairing_changed(self) -> None:
        if hasattr(self, "server"):
            self.server.token = self._current_token()
        self._save_config()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(10)
        root.setContentsMargins(6, 6, 6, 6)

        # 1. Direct Wi-Fi Link & Pairing Bar
        link_box = QGroupBox("Direkt-Verbindung (5 GHz Wi-Fi Direct — WLAN bleibt verbunden)")
        link_layout = QVBoxLayout(link_box)

        pills_row = QHBoxLayout()
        self.link_badge = QLabel("Aus (LAN-Modus)")
        self.peer_badge = QLabel("Keiner gefunden")
        self.wifi_badge = QLabel("…")
        pills_row.addWidget(QLabel("Direkt-Link:"))
        pills_row.addWidget(self.link_badge)
        pills_row.addSpacing(10)
        pills_row.addWidget(QLabel("Partner:"))
        pills_row.addWidget(self.peer_badge)
        pills_row.addSpacing(10)
        iface_lbl = self._wifi_iface or "WLAN"
        pills_row.addWidget(QLabel(f"WLAN ({iface_lbl}):"))
        pills_row.addWidget(self.wifi_badge)
        pills_row.addStretch(1)
        link_layout.addLayout(pills_row)

        p2p_row = QHBoxLayout()
        p2p_row.addWidget(QLabel("Eigene P2P-MAC:"))
        self.own_p2p_label = QLabel("…")
        self.own_p2p_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        p2p_row.addWidget(self.own_p2p_label)

        p2p_row.addSpacing(8)
        p2p_row.addWidget(QLabel("P2P-Partner:"))
        self.partner_combo = QComboBox()
        self.partner_combo.setEditable(True)
        self.partner_combo.setMinimumWidth(230)
        if self.partner_combo.lineEdit() is not None:
            self.partner_combo.lineEdit().setPlaceholderText("AUTO (automatisch suchen)")
        saved_partner = str(self._config.get("partner_mac") or "").strip()
        if saved_partner:
            self.partner_combo.addItem(saved_partner)
            self.partner_combo.setCurrentText(saved_partner)
        else:
            self.partner_combo.setCurrentText("")
        self.partner_combo.editTextChanged.connect(lambda _t: self._save_config())
        p2p_row.addWidget(self.partner_combo)

        self.btn_p2p_scan = QPushButton("P2P suchen")
        self.btn_p2p_scan.setToolTip("Sucht sichtbare Wi-Fi Direct Geräte über NetworkManager.")
        self.btn_p2p_scan.clicked.connect(self._on_p2p_scan)
        p2p_row.addWidget(self.btn_p2p_scan)

        p2p_row.addSpacing(10)
        self.btn_host = QPushButton("Host starten")
        self.btn_host.setMinimumHeight(34)
        self.btn_host.setStyleSheet("QPushButton { font-weight: 700; }")
        self.btn_host.setToolTip(
            "Verbindet über NetworkManager Wi-Fi Direct als Host (10.213.42.1) — ohne Root-Passwort."
        )
        self.btn_host.clicked.connect(self._on_start_host)
        p2p_row.addWidget(self.btn_host)

        self.btn_join = QPushButton("Verbinden")
        self.btn_join.setMinimumHeight(34)
        self.btn_join.setStyleSheet("QPushButton { font-weight: 700; }")
        self.btn_join.setToolTip(
            "Verbindet über NetworkManager Wi-Fi Direct als Client (10.213.42.2) — ohne Root-Passwort."
        )
        self.btn_join.clicked.connect(self._on_join_host)
        p2p_row.addWidget(self.btn_join)

        self.btn_stop_link = QPushButton("Trennen")
        self.btn_stop_link.setMinimumHeight(34)
        self.btn_stop_link.setEnabled(False)
        self.btn_stop_link.clicked.connect(self._on_stop_link)
        p2p_row.addWidget(self.btn_stop_link)
        p2p_row.addStretch(1)
        link_layout.addLayout(p2p_row)

        pair_row = QHBoxLayout()
        pair_row.addWidget(QLabel("Übertragungs-Code (SSID / Schlüssel):"))
        self.ssid_edit = QLineEdit(self._config["ssid"])
        self.ssid_edit.setMaximumWidth(155)
        self.ssid_edit.textChanged.connect(self._on_pairing_changed)
        pair_row.addWidget(self.ssid_edit)

        self.psk_edit = QLineEdit(self._config["psk"])
        self.psk_edit.setMaximumWidth(120)
        self.psk_edit.textChanged.connect(self._on_pairing_changed)
        pair_row.addWidget(self.psk_edit)

        btn_copy = QPushButton("Code kopieren")
        btn_copy.setToolTip("Kopiert SSID:Passwort für deinen Banknachbarn.")
        btn_copy.clicked.connect(self._on_copy_code)
        pair_row.addWidget(btn_copy)

        btn_paste = QPushButton("Einfügen")
        btn_paste.setToolTip("Fügt SSID:Passwort aus der Zwischenablage ein.")
        btn_paste.clicked.connect(self._on_paste_code)
        pair_row.addWidget(btn_paste)

        btn_new = QPushButton("Neu")
        btn_new.setToolTip("Erzeugt eine neue zufällige SSID und einen neuen 8-stelligen Code.")
        btn_new.clicked.connect(self._on_new_code)
        pair_row.addWidget(btn_new)
        pair_row.addStretch(1)

        link_layout.addLayout(pair_row)
        root.addWidget(link_box)

        # 2. Split workspace: Receive | Send
        splitter = QSplitter(Qt.Orientation.Horizontal)

        recv_box = QGroupBox("Empfangen (Partner → Du)")
        recv_layout = QVBoxLayout(recv_box)

        dir_row = QHBoxLayout()
        dir_row.addWidget(QLabel("Zielordner:"))
        self.dir_edit = QLineEdit(self._config["download_dir"])
        dir_row.addWidget(self.dir_edit, 1)
        btn_pick_dir = QPushButton("Ordner…")
        btn_pick_dir.clicked.connect(self._on_pick_dir)
        dir_row.addWidget(btn_pick_dir)
        btn_open_dir = QPushButton("Öffnen")
        btn_open_dir.clicked.connect(self._on_open_dir)
        dir_row.addWidget(btn_open_dir)
        recv_layout.addLayout(dir_row)

        recv_opt_row = QHBoxLayout()
        self.chk_auto_accept = QCheckBox("Automatisch annehmen (empfohlen für Direkt-Link)")
        self.chk_auto_accept.setChecked(bool(self._config.get("auto_accept", True)))
        self.chk_auto_accept.toggled.connect(self._on_auto_accept_toggled)
        recv_opt_row.addWidget(self.chk_auto_accept)
        recv_opt_row.addStretch(1)
        recv_layout.addLayout(recv_opt_row)

        self.offer_frame = QFrame()
        self.offer_frame.setFrameShape(QFrame.Shape.StyledPanel)
        self.offer_frame.setVisible(False)
        offer_layout = QVBoxLayout(self.offer_frame)
        self.offer_title_label = QLabel("Eingehende Übertragung")
        self.offer_title_label.setStyleSheet("font-weight: 700;")
        self.offer_items_label = QLabel("")
        self.offer_items_label.setWordWrap(True)
        offer_btns = QHBoxLayout()
        btn_acc = QPushButton("Annehmen")
        btn_acc.clicked.connect(lambda: self._answer_offer(True))
        btn_dec = QPushButton("Ablehnen")
        btn_dec.clicked.connect(lambda: self._answer_offer(False))
        offer_btns.addWidget(btn_acc)
        offer_btns.addWidget(btn_dec)
        offer_btns.addStretch(1)
        offer_layout.addWidget(self.offer_title_label)
        offer_layout.addWidget(self.offer_items_label)
        offer_layout.addLayout(offer_btns)
        recv_layout.addWidget(self.offer_frame)

        recv_prog_row = QHBoxLayout()
        self.recv_progress = QProgressBar()
        self.recv_progress.setRange(0, 100)
        self.recv_progress.setValue(0)
        self.recv_status_label = QLabel("Bereit (Port 9470)")
        recv_prog_row.addWidget(self.recv_progress, 1)
        recv_prog_row.addWidget(self.recv_status_label)
        recv_layout.addLayout(recv_prog_row)

        recv_layout.addWidget(QLabel("Empfangene Dateien & Ordner (Doppelklick zum Öffnen):"))
        self.received_list = QListWidget()
        self.received_list.itemDoubleClicked.connect(self._on_open_received_item)
        recv_layout.addWidget(self.received_list, 1)
        splitter.addWidget(recv_box)

        send_box = QGroupBox("Senden (Du → Partner)")
        send_layout = QVBoxLayout(send_box)

        peer_row = QHBoxLayout()
        peer_row.addWidget(QLabel("Zielgerät:"))
        self.peer_combo = QComboBox()
        self.peer_combo.currentIndexChanged.connect(self._update_send_button)
        peer_row.addWidget(self.peer_combo, 1)
        peer_row.addWidget(QLabel("oder IP:"))
        self.manual_ip_edit = QLineEdit(self._config.get("last_peer_ip", ""))
        self.manual_ip_edit.setPlaceholderText("z. B. 10.213.42.1 oder LAN-IP")
        self.manual_ip_edit.setMaximumWidth(175)
        self.manual_ip_edit.textChanged.connect(self._on_manual_ip_changed)
        peer_row.addWidget(self.manual_ip_edit)
        btn_probe = QPushButton("Testen")
        btn_probe.clicked.connect(self._on_probe_manual_ip)
        peer_row.addWidget(btn_probe)
        send_layout.addLayout(peer_row)

        send_layout.addWidget(QLabel("Dateien & Ordner zum Senden (oder per Drag & Drop hierher ziehen):"))
        files_btn_row = QHBoxLayout()
        btn_add_files = QPushButton("Dateien wählen…")
        btn_add_files.clicked.connect(self._on_add_files)
        files_btn_row.addWidget(btn_add_files)
        btn_add_dir = QPushButton("Ordner wählen…")
        btn_add_dir.clicked.connect(self._on_add_folder)
        files_btn_row.addWidget(btn_add_dir)
        btn_remove = QPushButton("Entfernen")
        btn_remove.clicked.connect(self._on_remove_selected)
        files_btn_row.addWidget(btn_remove)
        btn_clear = QPushButton("Leeren")
        btn_clear.clicked.connect(self._on_clear_paths)
        files_btn_row.addWidget(btn_clear)
        files_btn_row.addStretch(1)
        send_layout.addLayout(files_btn_row)

        self.send_list = PathDropListWidget()
        self.send_list.setMinimumHeight(140)
        self.send_list.model().rowsInserted.connect(self._update_send_button)
        self.send_list.model().rowsRemoved.connect(self._update_send_button)
        send_layout.addWidget(self.send_list, 1)

        send_prog_row = QHBoxLayout()
        self.send_progress = QProgressBar()
        self.send_progress.setRange(0, 100)
        self.send_progress.setValue(0)
        self.send_status_label = QLabel("Bereit")
        send_prog_row.addWidget(self.send_progress, 1)
        send_prog_row.addWidget(self.send_status_label)
        send_layout.addLayout(send_prog_row)

        send_btn_row = QHBoxLayout()
        self.btn_send = QPushButton("Jetzt senden")
        self.btn_send.setEnabled(False)
        self.btn_send.setMinimumHeight(34)
        self.btn_send.setStyleSheet("QPushButton { font-weight: 700; }")
        self.btn_send.clicked.connect(self._on_send)
        send_btn_row.addWidget(self.btn_send)
        self.btn_cancel_send = QPushButton("Abbrechen")
        self.btn_cancel_send.setEnabled(False)
        self.btn_cancel_send.clicked.connect(self._on_cancel_send)
        send_btn_row.addWidget(self.btn_cancel_send)
        send_btn_row.addStretch(1)
        send_layout.addLayout(send_btn_row)
        splitter.addWidget(send_box)

        splitter.setSizes([460, 580])
        root.addWidget(splitter, 1)

    def is_link_active(self) -> bool:
        return self._link_active

    def stop_link_async(self, on_done: Callable[[], None] | None = None) -> None:
        if not self.is_link_active():
            if on_done is not None:
                on_done()
            return
        self._after_link_stop_cb = on_done
        self._run_link_script(["stop"], "DirectDrop-Link trennen")

    def shutdown(self) -> None:
        self._poll_timer.stop()
        for proc in (self.status_proc, self.wifi_proc, self.scan_proc):
            if proc is not None and proc.state() != QProcess.ProcessState.NotRunning:
                proc.kill()
                proc.waitForFinished(300)
        self.discovery.stop()
        self.server.stop()

    def _notify_desktop(self, title: str, body: str) -> None:
        notify_bin = shutil.which("notify-send")
        if not notify_bin:
            return
        proc = QProcess(self)
        proc.finished.connect(lambda _c, _s, p=proc: p.deleteLater())
        proc.start(notify_bin, ["-a", "DirectDrop", "-i", "network-wireless", title, body])

    # --- Pairing actions ---

    def _on_copy_code(self) -> None:
        code = f"{self.ssid_edit.text().strip()}:{self.psk_edit.text().strip()}"
        QApplication.clipboard().setText(code)
        self._log(f"[DirectDrop] Pairing-Code kopiert: {code}")

    def _on_paste_code(self) -> None:
        text = QApplication.clipboard().text().strip()
        if ":" not in text:
            QMessageBox.information(
                self,
                "Format-Hinweis",
                "Erwartetes Format in der Zwischenablage: SSID:Passwort\n"
                "(z. B. DIRECT-DD-A1B2:1234-5678)",
            )
            return
        ssid, psk = text.split(":", 1)
        self.ssid_edit.setText(ssid.strip())
        self.psk_edit.setText(psk.strip())
        self._log(f"[DirectDrop] Pairing-Code eingefügt: {ssid.strip()}")

    def _on_new_code(self) -> None:
        ssid, psk = generate_pairing()
        self.ssid_edit.setText(ssid)
        self.psk_edit.setText(psk)
        self._log(f"[DirectDrop] Neuer Pairing-Code erzeugt: {ssid}:{psk}")

    # --- Link control (NetworkManager Wi-Fi P2P D-Bus via directdrop-link.sh) ---

    def _set_link_busy(self, busy: bool) -> None:
        self.btn_host.setEnabled(not busy)
        self.btn_join.setEnabled(not busy)
        self.btn_p2p_scan.setEnabled(not busy)
        self.btn_stop_link.setEnabled(not busy and self._link_active)
        self.partner_combo.setEnabled(not busy and not self._link_active)

    def _on_p2p_scan(self) -> None:
        if self.scan_proc is not None or not self._link_script.exists():
            return
        self.btn_p2p_scan.setEnabled(False)
        self.btn_p2p_scan.setText("Suche…")
        self._log("[DirectDrop] Suche sichtbare Wi-Fi Direct Geräte…")
        proc = QProcess(self)
        self.scan_proc = proc
        proc.finished.connect(lambda _c, _s, p=proc: self._on_p2p_scan_finished(p))
        proc.start(str(self._link_script), ["scan", "12"])

    def _on_p2p_scan_finished(self, proc: QProcess) -> None:
        self.scan_proc = None
        self.btn_p2p_scan.setEnabled(self.admin_proc is None)
        self.btn_p2p_scan.setText("P2P suchen")
        out = bytes(proc.readAllStandardOutput()).decode("utf-8", errors="replace").strip()
        proc.deleteLater()
        try:
            data = json.loads(out)
        except Exception:
            self._log("[DirectDrop] P2P-Suche lieferte keine auswertbaren Daten.")
            return

        own_mac = str(data.get("own_p2p_mac") or "").strip()
        if own_mac:
            self.own_p2p_label.setText(own_mac)

        peers = data.get("peers") or []
        prev_text = self.partner_combo.currentText().strip()
        self.partner_combo.blockSignals(True)
        self.partner_combo.clear()
        for p in peers:
            label = f"{p.get('name') or p.get('mac')} ({p.get('mac')})"
            self.partner_combo.addItem(label, p.get("mac"))
        if prev_text:
            self.partner_combo.setCurrentText(prev_text)
        elif peers:
            self.partner_combo.setCurrentIndex(0)
        self.partner_combo.blockSignals(False)
        self._save_config()

        if peers:
            summary = ", ".join(f"{p.get('name')} ({p.get('mac')})" for p in peers)
            self._log(f"[DirectDrop] P2P-Geräte gefunden: {summary}")
        else:
            self._log(
                "[DirectDrop] Keine P2P-Geräte sichtbar (Partner muss ebenfalls 'Host starten'/'Verbinden' oder 'P2P suchen' drücken)."
            )

    def _ensure_airdrop_stopped_then(self, fn: Callable[[], None]) -> None:
        if self._is_airdrop_active_cb is not None and self._is_airdrop_active_cb():
            reply = QMessageBox.question(
                self,
                "AirDrop-Radio aktiv",
                "Apple AirDrop (owly) nutzt aktuell die WLAN-Karte.\n"
                "Soll AirDrop zuerst gestoppt und DirectDrop gestartet werden?",
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
            if self._stop_airdrop_cb is not None:
                self._stop_airdrop_cb(fn)
                return
        fn()

    def _run_link_script(self, args: list[str], title: str, use_pkexec: bool = False) -> None:
        if self.admin_proc is not None:
            QMessageBox.information(self, "Bitte warten", "Es läuft bereits eine Link-Aktion.")
            return
        if not self._link_script.exists():
            QMessageBox.critical(self, "Skript fehlt", f"Nicht gefunden:\n{self._link_script}")
            return
        self._set_link_busy(True)
        prefix = "pkexec " if use_pkexec else ""
        self._log(f"[DirectDrop] Starte {title}: {prefix}{self._link_script.name} {' '.join(args)}")

        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.admin_proc = proc
        proc.readyReadStandardOutput.connect(
            lambda p=proc: self._log(
                bytes(p.readAllStandardOutput()).decode("utf-8", errors="replace").rstrip()
            )
        )
        proc.finished.connect(
            lambda code, _st, t=title, p=proc, pk=use_pkexec: self._on_link_finished(t, code, p, pk)
        )
        if use_pkexec:
            proc.start("pkexec", [str(self._link_script), *args])
        else:
            proc.start(str(self._link_script), args)

    def _on_link_finished(self, title: str, code: int, proc: QProcess, was_pkexec: bool = False) -> None:
        rem = bytes(proc.readAllStandardOutput()).decode("utf-8", errors="replace").strip()
        if rem:
            self._log(rem)
        self.admin_proc = None
        proc.deleteLater()
        self._poll_status()
        self._set_link_busy(False)

        if code == 42 and not was_pkexec and self._pending_link_retry is not None:
            self._log(
                "[DirectDrop] Einmalige Bereinigung veralteter P2P-Reste erforderlich — starte pkexec cleanup…"
            )
            self._run_link_script(["cleanup"], "P2P-Reste bereinigen", use_pkexec=True)
            return

        if was_pkexec and title == "P2P-Reste bereinigen":
            retry = self._pending_link_retry
            self._pending_link_retry = None
            if code == 0 and retry is not None:
                self._log("[DirectDrop] Bereinigung erfolgreich — starte DirectDrop-Verbindung erneut…")
                self._run_link_script(retry[0], retry[1], use_pkexec=False)
                return
            if code in (126, 127):
                self._log("[DirectDrop] Bereinigung abgebrochen.")
                return

        self._pending_link_retry = None
        if code == 0:
            self._log(f"[DirectDrop] '{title}' abgeschlossen.")
        elif code in (126, 127):
            self._log(f"[DirectDrop] '{title}' abgebrochen.")
        else:
            QMessageBox.warning(
                self,
                f"{title} fehlgeschlagen",
                f"Befehl endete mit Exit-Code {code}.\nDetails siehe Protokoll.",
            )
        if self._after_link_stop_cb is not None:
            cb = self._after_link_stop_cb
            self._after_link_stop_cb = None
            cb()

    def _on_start_host(self) -> None:
        self._save_config()
        partner = self.partner_combo.currentText().strip() or "AUTO"
        args = ["host", partner]
        title = "DirectDrop-Host starten"
        self._pending_link_retry = (args, title)
        self._ensure_airdrop_stopped_then(lambda: self._run_link_script(args, title))

    def _on_join_host(self) -> None:
        self._save_config()
        partner = self.partner_combo.currentText().strip() or "AUTO"
        args = ["join", partner]
        title = "Mit DirectDrop-Host verbinden"
        self._pending_link_retry = (args, title)
        self._ensure_airdrop_stopped_then(lambda: self._run_link_script(args, title))

    def _on_stop_link(self) -> None:
        self._pending_link_retry = None
        self._run_link_script(["stop"], "DirectDrop-Link trennen")

    # --- Periodic status polling ---

    def _poll_status(self) -> None:
        self._refresh_peers_combo()
        self._probe_link_status()
        self._probe_wifi_status()

    def _probe_link_status(self) -> None:
        if self.status_proc is not None or not self._link_script.exists():
            return
        proc = QProcess(self)
        self.status_proc = proc
        proc.finished.connect(self._on_status_finished)
        proc.start(str(self._link_script), ["status"])

    def _on_status_finished(self) -> None:
        proc = self.status_proc
        self.status_proc = None
        if not proc:
            return
        out = bytes(proc.readAllStandardOutput()).decode("utf-8", errors="replace").strip()
        proc.deleteLater()
        try:
            info = json.loads(out)
        except Exception:
            return

        own_mac = str(info.get("own_p2p_mac") or "").strip()
        if own_mac:
            self.own_p2p_label.setText(own_mac)

        active = bool(info.get("active"))
        self._link_active = active
        if self.admin_proc is None:
            self.btn_stop_link.setEnabled(active)
            self.partner_combo.setEnabled(not active)

        if active:
            role = "Host" if info.get("role") == "host" else "Client"
            ch = info.get("channel")
            width = info.get("width") or ""
            bitrate = info.get("bitrate") or ""
            parts = [role]
            if ch:
                band = "5 GHz" if ch >= 36 else "2.4 GHz"
                parts.append(f"{band} Ch {ch}")
            if width:
                parts.append(width)
            if bitrate:
                parts.append(bitrate.split(" MCS", 1)[0])
            ip = info.get("ip") or ""
            if ip:
                parts.append(ip)
            _set_badge(self.link_badge, " · ".join(parts), "ok")
        elif info.get("needs_cleanup"):
            _set_badge(self.link_badge, "Bereinigung nötig (wird auto. ausgeführt)", "warn")
        else:
            _set_badge(self.link_badge, "Aus (LAN-Modus aktiv)", "idle")

    def _probe_wifi_status(self) -> None:
        if not self._wifi_iface or self.wifi_proc is not None:
            return
        proc = QProcess(self)
        self.wifi_proc = proc
        proc.finished.connect(self._on_wifi_finished)
        proc.start("nmcli", ["-t", "-f", "DEVICE,STATE,CONNECTION", "dev", "status"])

    def _on_wifi_finished(self) -> None:
        proc = self.wifi_proc
        self.wifi_proc = None
        if not proc:
            return
        out = bytes(proc.readAllStandardOutput()).decode("utf-8", errors="replace")
        proc.deleteLater()
        text = "Unbekannt"
        tone = "idle"
        for line in out.splitlines():
            parts = line.split(":", 2)
            if len(parts) == 3 and parts[0] == self._wifi_iface:
                st, conn = parts[1], parts[2]
                if st == "connected":
                    text = f"Verbunden ({conn})" if conn else "Verbunden"
                    tone = "ok"
                else:
                    text = st
                    tone = "warn"
                break
        _set_badge(self.wifi_badge, text, tone)

    def _refresh_peers_combo(self) -> None:
        peers = self.discovery.get_peers()
        prev_ip = self.peer_combo.currentData()
        self.peer_combo.blockSignals(True)
        self.peer_combo.clear()
        for p in peers:
            auth_txt = "Code OK" if p.auth_ok else "Falscher Code!"
            label = f"{p.hostname} ({p.ip} · {p.via} · {auth_txt})"
            self.peer_combo.addItem(label, p.ip)
        if prev_ip:
            idx = self.peer_combo.findData(prev_ip)
            if idx >= 0:
                self.peer_combo.setCurrentIndex(idx)
        self.peer_combo.blockSignals(False)

        if peers:
            p0 = peers[0]
            tone = "ok" if p0.auth_ok else "warn"
            _set_badge(self.peer_badge, f"{p0.hostname} ({p0.ip})", tone)
        else:
            _set_badge(self.peer_badge, "Keiner gefunden", "idle")
        self._update_send_button()

    # --- Receive handling ---

    def _on_pick_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "Zielordner für DirectDrop wählen", self.dir_edit.text()
        )
        if chosen:
            self.dir_edit.setText(chosen)
            self.server.download_dir = Path(chosen).expanduser()
            self.server.download_dir.mkdir(parents=True, exist_ok=True)
            self._save_config()

    def _on_open_dir(self) -> None:
        p = Path(self.dir_edit.text()).expanduser()
        if p.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))

    def _on_auto_accept_toggled(self, checked: bool) -> None:
        self.server.auto_accept = checked
        self._save_config()

    def _server_on_offer(self, sender: str, items: list[dict]) -> bool:
        ev = threading.Event()
        with self._offer_lock:
            self._offer_event = ev
            self._offer_decision = False
        self.bridge.offer_requested.emit(sender, items)
        ev.wait(timeout=30.0)
        with self._offer_lock:
            decision = self._offer_decision
            self._offer_event = None
        return decision

    def _on_offer_requested(self, sender: str, items: list[dict]) -> None:
        lines = []
        for it in items:
            kind = "Ordner" if it.get("type") == "tar" else "Datei"
            lines.append(f"• [{kind}] {it.get('name')} ({_format_size(int(it.get('size') or 0))})")
        summary = "\n".join(lines) or "• Elemente"
        self.offer_title_label.setText(f"Eingehend von {sender} (30 s Zeit)")
        self.offer_items_label.setText(summary)
        self.offer_frame.setVisible(True)
        self._notify_desktop(f"DirectDrop von {sender}", summary)

    def _answer_offer(self, accept: bool) -> None:
        self.offer_frame.setVisible(False)
        with self._offer_lock:
            self._offer_decision = accept
            if self._offer_event is not None:
                self._offer_event.set()
        self._log(f"[DirectDrop] Eingehende Anfrage {'angenommen' if accept else 'abgelehnt'}.")

    def _on_recv_progress(
        self, _sender: str, name: str, done_bytes: int, total_bytes: int, mbps: float, done: bool, error: str
    ) -> None:
        if error:
            self.recv_status_label.setText(f"Fehler: {error}")
            self._log(f"[DirectDrop] Empfangsfehler bei {name}: {error}")
            return
        if done:
            self.recv_progress.setValue(100)
            self.recv_status_label.setText(f"Fertig ({mbps:.1f} MB/s, SHA-256 OK)")
            return
        if total_bytes > 0:
            pct = min(99, int((done_bytes * 100) / total_bytes))
            self.recv_progress.setValue(pct)
        self.recv_status_label.setText(f"{name}: {_format_size(done_bytes)} ({mbps:.1f} MB/s)")

    def _on_received_committed(self, path_str: str, kind: str, total_bytes: int, mbps: float) -> None:
        p = Path(path_str)
        tag = "Ordner" if kind == "tar" else "Datei"
        item = QListWidgetItem(
            f"[{tag}] {p.name} ({_format_size(total_bytes)} · {mbps:.1f} MB/s)"
        )
        item.setData(Qt.ItemDataRole.UserRole, path_str)
        item.setToolTip(path_str)
        self.received_list.insertItem(0, item)
        self._log(f"[DirectDrop] Empfangen ({tag}, SHA-256 OK): {path_str} ({mbps:.1f} MB/s)")
        self._notify_desktop("DirectDrop empfangen", f"{p.name} ({mbps:.1f} MB/s)")

    def _on_open_received_item(self, item: QListWidgetItem) -> None:
        path_str = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(path_str, str) and Path(path_str).exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(path_str))

    # --- Send handling ---

    def _on_manual_ip_changed(self) -> None:
        self._save_config()
        self._update_send_button()

    def _on_probe_manual_ip(self) -> None:
        ip = self.manual_ip_edit.text().strip()
        if not ip:
            return
        token = self._current_token()

        def worker() -> None:
            peer = probe_peer(ip, token, port=DEFAULT_PORT, timeout=1.2)
            if peer is None:
                self.bridge.log_signal.emit(f"[DirectDrop] Kein Empfänger unter {ip}:{DEFAULT_PORT} erreichbar.")
            elif peer.auth_ok:
                self.bridge.log_signal.emit(f"[DirectDrop] Partner unter {ip} erreichbar: {peer.hostname} (Code OK).")
            else:
                self.bridge.log_signal.emit(
                    f"[DirectDrop] Partner unter {ip} gefunden ({peer.hostname}), aber Pairing-Code stimmt nicht!"
                )

        threading.Thread(target=worker, daemon=True).start()

    def _on_add_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Dateien für DirectDrop auswählen", str(Path.home())
        )
        for p in paths:
            self.send_list.add_unique_path(p)

    def _on_add_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "Ordner für DirectDrop auswählen", str(Path.home())
        )
        if chosen:
            self.send_list.add_unique_path(chosen)

    def _on_remove_selected(self) -> None:
        for item in self.send_list.selectedItems():
            self.send_list.takeItem(self.send_list.row(item))
        self._update_send_button()

    def _on_clear_paths(self) -> None:
        self.send_list.clear()
        self._update_send_button()

    def _selected_target_ip(self) -> str:
        manual = self.manual_ip_edit.text().strip()
        if manual:
            return manual
        data = self.peer_combo.currentData()
        return str(data) if data else ""

    def _update_send_button(self) -> None:
        target = self._selected_target_ip()
        has_items = self.send_list.count() > 0
        self.btn_send.setEnabled(bool(target) and has_items and not self._sending)
        self.btn_cancel_send.setEnabled(self._sending)

    def _on_send(self) -> None:
        target_ip = self._selected_target_ip()
        if not target_ip or self._sending:
            return
        paths = [
            Path(str(self.send_list.item(i).data(Qt.ItemDataRole.UserRole)))
            for i in range(self.send_list.count())
        ]
        paths = [p for p in paths if p.exists()]
        if not paths:
            return

        self._sending = True
        self._send_cancel.clear()
        self.send_progress.setValue(0)
        self.send_status_label.setText(f"Verbinde mit {target_ip}…")
        self._update_send_button()
        self._log(f"[DirectDrop] Sende {len(paths)} Element(e) an {target_ip}:{DEFAULT_PORT}…")
        token = self._current_token()

        def worker() -> None:
            try:
                results = send_paths(
                    peer_ip=target_ip,
                    token=token,
                    paths=paths,
                    port=DEFAULT_PORT,
                    progress_cb=lambda idx, tot, name, done, est, mbps: self.bridge.send_progress.emit(
                        idx, tot, name, done, est, mbps
                    ),
                    cancel_event=self._send_cancel,
                )
                self.bridge.send_finished.emit(True, "", results)
            except Exception as exc:
                self.bridge.send_finished.emit(False, str(exc), [])

        threading.Thread(target=worker, daemon=True).start()

    def _on_cancel_send(self) -> None:
        if self._sending:
            self._send_cancel.set()
            self.send_status_label.setText("Breche ab…")

    def _on_send_progress(
        self, idx: int, tot: int, name: str, done_bytes: int, est_bytes: int, mbps: float
    ) -> None:
        if est_bytes > 0:
            pct = min(99, int((done_bytes * 100) / est_bytes))
            self.send_progress.setValue(pct)
        self.send_status_label.setText(
            f"[{idx}/{tot}] {name}: {_format_size(done_bytes)} ({mbps:.1f} MB/s)"
        )

    def _on_send_finished(self, ok: bool, err: str, results: list) -> None:
        self._sending = False
        self._update_send_button()
        if ok:
            self.send_progress.setValue(100)
            avg_mbps = (
                sum(r["mbps"] for r in results) / len(results) if results else 0.0
            )
            self.send_status_label.setText(
                f"Fertig: {len(results)} Element(e), Ø {avg_mbps:.1f} MB/s (SHA-256 OK)"
            )
            for r in results:
                self._log(
                    f"[DirectDrop] Gesendet: {r['name']} ({_format_size(r['bytes'])}, "
                    f"{r['mbps']:.1f} MB/s, SHA-256={r['sha256'][:12]}…)"
                )
        else:
            self.send_status_label.setText(f"Fehlgeschlagen: {err}")
            self._log(f"[DirectDrop] Senden fehlgeschlagen: {err}")
