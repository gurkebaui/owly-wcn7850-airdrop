#!/usr/bin/env bash
set -euo pipefail

if [[ ${EUID} -ne 0 ]]; then
  echo "Bitte mit sudo ausführen: sudo $0" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RPM_PATH="${SCRIPT_DIR}/owly-0.5.0-1.x86_64.rpm"
RADIO_CONF="${SCRIPT_DIR}/config/radio.toml"
DRIVERS_CONF="${SCRIPT_DIR}/config/drivers.toml"

if [[ ! -f "${RPM_PATH}" ]]; then
  echo "Fehler: ${RPM_PATH} nicht gefunden." >&2
  exit 1
fi

echo "==> [1/5] Installiere owly RPM und hostapd..."
dnf install -y "${RPM_PATH}" hostapd

echo "==> [2/5] Installiere Konfiguration nach /etc/owly/..."
install -d -m 0755 /etc/owly
install -m 0644 "${RADIO_CONF}" /etc/owly/radio.toml
install -m 0644 "${DRIVERS_CONF}" /etc/owly/drivers.toml

echo "==> [3/5] Prüfe firewalld für AirDrop (TCP 8771) und DirectDrop (TCP 9470, UDP 9471)..."
if systemctl is-active --quiet firewalld; then
  DEFAULT_ZONE="$(firewall-cmd --get-default-zone)"
  PORTS="$(firewall-cmd --zone="${DEFAULT_ZONE}" --list-ports || true)"
  RELOAD=0
  if echo " ${PORTS} " | grep -qE " (8771/tcp|1025-65535/tcp) "; then
    echo "    TCP 8771 ist in Zone '${DEFAULT_ZONE}' bereits erlaubt (${PORTS})."
  else
    echo "    Öffne TCP 8771 in Zone '${DEFAULT_ZONE}'..."
    firewall-cmd --zone="${DEFAULT_ZONE}" --add-port=8771/tcp --permanent
    RELOAD=1
  fi
  if ! echo " ${PORTS} " | grep -qE " (9470/tcp|1025-65535/tcp) "; then
    echo "    Öffne TCP 9470 in Zone '${DEFAULT_ZONE}'..."
    firewall-cmd --zone="${DEFAULT_ZONE}" --add-port=9470/tcp --permanent
    RELOAD=1
  fi
  if ! echo " ${PORTS} " | grep -qE " (9471/udp|1025-65535/udp) "; then
    echo "    Öffne UDP 9471 in Zone '${DEFAULT_ZONE}'..."
    firewall-cmd --zone="${DEFAULT_ZONE}" --add-port=9471/udp --permanent
    RELOAD=1
  fi
  if [[ ${RELOAD} -eq 1 ]]; then
    firewall-cmd --reload
  fi
else
  echo "    firewalld ist nicht aktiv, übersprungen."
fi

echo "==> [4/5] Bereinige alte DirectDrop NetworkManager-Ausnahme und lade System-Dienste neu..."
if [[ -f /etc/NetworkManager/conf.d/99-directdrop.conf ]]; then
  rm -f /etc/NetworkManager/conf.d/99-directdrop.conf
fi
systemctl daemon-reload
if systemctl is-active --quiet NetworkManager; then
  nmcli general reload conf
fi

echo "==> [5/5] Starte owly doctor..."
owly doctor || true
