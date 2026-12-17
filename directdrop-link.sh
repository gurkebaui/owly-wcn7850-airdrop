#!/usr/bin/env bash
set -euo pipefail

NM_DIRECTDROP_CONF="/etc/NetworkManager/conf.d/99-directdrop.conf"

require_root() {
  if [[ ${EUID} -ne 0 ]]; then
    echo "Bitte mit sudo/pkexec ausführen: sudo $0 $*" >&2
    exit 1
  fi
}

check_owly_conflict() {
  if [[ -d /sys/class/net/owlygo0 || -d /sys/class/net/owlymon0 || -d /sys/class/net/owlyibss0 ]]; then
    echo "Fehler: AirDrop (owly) ist noch aktiv. Bitte zuerst AirDrop stoppen, bevor DirectDrop gestartet wird." >&2
    exit 1
  fi
}

run_nm_p2p() {
  DIRECTDROP_ARGS_JSON="$(python3 -c 'import json,sys; print(json.dumps(sys.argv[1:]))' "$@")" \
  python3 - <<'PY'
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

try:
    import dbus
except ImportError:
    print(
        "Fehler: Python-Paket 'python3-dbus' fehlt. Bitte installieren (sudo dnf install python3-dbus).",
        file=sys.stderr,
    )
    sys.exit(1)

NM_BUS = "org.freedesktop.NetworkManager"
NM_PATH = "/org/freedesktop/NetworkManager"
NM_IFACE = "org.freedesktop.NetworkManager"
DEV_IFACE = "org.freedesktop.NetworkManager.Device"
P2P_IFACE = "org.freedesktop.NetworkManager.Device.WifiP2P"
PEER_IFACE = "org.freedesktop.NetworkManager.WifiP2PPeer"
PROPS_IFACE = "org.freedesktop.DBus.Properties"

NM_DEVICE_TYPE_WIFI_P2P = 30
WPS_METHOD_PBC = 4

CONF_FILE = Path("/etc/NetworkManager/conf.d/99-directdrop.conf")
STATE_DIR = Path.home() / ".cache" / "directdrop"
STATE_FILE = STATE_DIR / "state.json"

STATE_NAMES = {
    0: "Unbekannt",
    10: "Nicht verwaltet",
    20: "Nicht verfügbar",
    30: "Getrennt",
    40: "Vorbereiten",
    50: "P2P-Verhandlung / WPS",
    60: "Authentifizierung erforderlich",
    70: "IP-Konfiguration",
    80: "IP-Prüfung",
    90: "Sekundäre Verbindung",
    100: "Verbunden",
    110: "Wird getrennt",
    120: "Fehlgeschlagen",
}

args = json.loads(os.environ.get("DIRECTDROP_ARGS_JSON", "[]"))
subcmd = args[0] if args else ""


def get_own_p2p_mac() -> str:
    p = subprocess.run(["iw", "dev"], capture_output=True, text=True)
    if p.returncode != 0:
        return ""
    cur_addr = ""
    for line in p.stdout.splitlines():
        s = line.strip()
        if s.startswith("Interface ") or s.startswith("Unnamed/"):
            cur_addr = ""
        elif s.startswith("addr "):
            cur_addr = s.split(None, 1)[1].strip()
        elif s == "type P2P-device" and cur_addr:
            return cur_addr
    return ""


def find_stale_ifaces() -> list[str]:
    net_dir = Path("/sys/class/net")
    stale = []
    if not net_dir.exists():
        return stale
    for entry in sorted(net_dir.iterdir()):
        name = entry.name
        if name == "ddrop0" or (name.startswith("p2p-") and not name.startswith("p2p-dev-")):
            stale.append(name)
    return stale


def find_p2p_device(bus):
    nm = dbus.Interface(bus.get_object(NM_BUS, NM_PATH), NM_IFACE)
    for dev_path in nm.GetDevices():
        dev_path_s = str(dev_path)
        props = dbus.Interface(bus.get_object(NM_BUS, dev_path_s), PROPS_IFACE)
        dtype = int(props.Get(DEV_IFACE, "DeviceType"))
        if dtype == NM_DEVICE_TYPE_WIFI_P2P:
            return dev_path_s
    return None


def get_dev_state(bus, dev_path: str) -> int:
    props = dbus.Interface(bus.get_object(NM_BUS, dev_path), PROPS_IFACE)
    return int(props.Get(DEV_IFACE, "State"))


def get_dev_ip_iface(bus, dev_path: str) -> str:
    props = dbus.Interface(bus.get_object(NM_BUS, dev_path), PROPS_IFACE)
    return str(props.Get(DEV_IFACE, "IpInterface") or "")


def read_peer_info(bus, peer_path: str) -> dict | None:
    try:
        props = dbus.Interface(bus.get_object(NM_BUS, peer_path), PROPS_IFACE)
        name = str(props.Get(PEER_IFACE, "Name") or "").strip()
        mac = str(props.Get(PEER_IFACE, "HwAddress") or "").strip().upper()
        strength = int(props.Get(PEER_IFACE, "Strength"))
        if not mac:
            return None
        return {
            "path": peer_path,
            "name": name or mac,
            "mac": mac,
            "strength": strength,
        }
    except dbus.DBusException:
        return None


def list_peers(bus, dev_path: str) -> list[dict]:
    props = dbus.Interface(bus.get_object(NM_BUS, dev_path), PROPS_IFACE)
    peer_paths = [str(p) for p in props.Get(P2P_IFACE, "Peers")]
    out = []
    for pp in peer_paths:
        info = read_peer_info(bus, pp)
        if info is not None:
            out.append(info)
    return out


def extract_mac(text: str) -> str:
    m = re.search(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})", text or "")
    return m.group(1).upper() if m else ""


def disconnect_nm_p2p(bus, dev_path: str) -> None:
    p2p = dbus.Interface(bus.get_object(NM_BUS, dev_path), P2P_IFACE)
    try:
        p2p.StopFind()
    except dbus.DBusException:
        pass
    try:
        if get_dev_state(bus, dev_path) >= 40:
            dbus.Interface(bus.get_object(NM_BUS, dev_path), DEV_IFACE).Disconnect()
    except dbus.DBusException:
        pass
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        try:
            if get_dev_state(bus, dev_path) <= 30:
                break
        except dbus.DBusException:
            break
        time.sleep(0.15)


def perform_root_cleanup(bus, dev_path: str | None) -> None:
    if CONF_FILE.exists():
        CONF_FILE.unlink()
        subprocess.run(["nmcli", "general", "reload", "conf"], capture_output=True)
    if dev_path:
        disconnect_nm_p2p(bus, dev_path)
    for ifname in find_stale_ifaces():
        subprocess.run(["ip", "link", "set", ifname, "down"], capture_output=True)
        subprocess.run(["iw", "dev", ifname, "del"], capture_output=True)
    run_dir = Path("/run/directdrop")
    if run_dir.exists():
        subprocess.run(["rm", "-rf", str(run_dir)], capture_output=True)
    if STATE_FILE.exists():
        try:
            STATE_FILE.unlink()
        except OSError:
            pass


def read_state_file() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def write_state_file(data: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(data), encoding="utf-8")


def remove_state_file() -> None:
    try:
        STATE_FILE.unlink()
    except OSError:
        pass


def describe_iw_link(ifname: str) -> tuple[int | None, int | None, str, str, int]:
    if not ifname or not Path(f"/sys/class/net/{ifname}").exists():
        return None, None, "", "", 0
    p_iw = subprocess.run(["iw", "dev", ifname, "info"], capture_output=True, text=True)
    mf = re.search(r"channel\s+(\d+)\s+\((\d+)\s+MHz\),\s*width:\s*([^,\n]+)", p_iw.stdout)
    chan = int(mf.group(1)) if mf else None
    freq = int(mf.group(2)) if mf else None
    width = mf.group(3).strip() if mf else ""

    p_sta = subprocess.run(["iw", "dev", ifname, "station", "dump"], capture_output=True, text=True)
    stations = len(re.findall(r"^Station\s+", p_sta.stdout, flags=re.M))
    mr = re.search(r"tx bitrate:\s*(.+)", p_sta.stdout)
    bitrate = mr.group(1).strip() if mr else ""
    return chan, freq, width, bitrate, stations


try:
    bus = dbus.SystemBus()
    dev_path = find_p2p_device(bus)
except dbus.DBusException as e:
    if subcmd == "status":
        print(
            json.dumps(
                {
                    "active": False,
                    "iface": "",
                    "role": "",
                    "mode": "",
                    "ssid": "",
                    "ip": "",
                    "freq": None,
                    "channel": None,
                    "width": "",
                    "bitrate": "",
                    "connected_stations": 0,
                    "own_p2p_mac": get_own_p2p_mac(),
                    "needs_cleanup": bool(CONF_FILE.exists() or find_stale_ifaces()),
                }
            )
        )
        sys.exit(0)
    print(f"Fehler: NetworkManager D-Bus nicht erreichbar: {e}", file=sys.stderr)
    sys.exit(1)

if subcmd == "status":
    own_mac = get_own_p2p_mac()
    stale = find_stale_ifaces()
    state = get_dev_state(bus, dev_path) if dev_path else 0
    ip_iface = get_dev_ip_iface(bus, dev_path) if (dev_path and state == 100) else ""
    active = bool(state == 100 and ip_iface and Path(f"/sys/class/net/{ip_iface}").exists())
    needs_cleanup = bool(CONF_FILE.exists() or (stale and not active))
    saved = read_state_file() if active else {}

    ip_addr = ""
    chan = freq = None
    width = bitrate = ""
    stations = 0
    if active:
        p_ip = subprocess.run(["ip", "-4", "-o", "addr", "show", ip_iface], capture_output=True, text=True)
        mi = re.search(r"inet\s+([0-9.]+)", p_ip.stdout)
        ip_addr = mi.group(1) if mi else saved.get("ip", "")
        chan, freq, width, bitrate, stations = describe_iw_link(ip_iface)

    role = saved.get("role", "")
    if active and not role:
        if ip_addr == "10.213.42.1":
            role = "host"
        elif ip_addr == "10.213.42.2":
            role = "client"

    mode = saved.get("mode", "Wi-Fi Direct (NM)" if active else "")
    peer_label = saved.get("peer_name") or saved.get("peer_mac") or ""

    print(
        json.dumps(
            {
                "active": active,
                "iface": ip_iface if active else "",
                "role": role,
                "mode": mode,
                "ssid": peer_label,
                "ip": ip_addr,
                "freq": freq,
                "channel": chan,
                "width": width,
                "bitrate": bitrate,
                "connected_stations": stations,
                "own_p2p_mac": own_mac,
                "needs_cleanup": needs_cleanup,
            }
        )
    )
    sys.exit(0)

if subcmd == "cleanup":
    if os.geteuid() != 0:
        print(f"Bitte mit sudo/pkexec ausführen: sudo {sys.argv[0]} cleanup", file=sys.stderr)
        sys.exit(1)
    perform_root_cleanup(bus, dev_path)
    print("==> Veraltete P2P-Reste bereinigt.", flush=True)
    sys.exit(0)

if not dev_path:
    print(
        "Fehler: Kein Wi-Fi P2P-Gerät (p2p-dev-*) in NetworkManager gefunden.",
        file=sys.stderr,
    )
    sys.exit(1)

if subcmd == "stop":
    disconnect_nm_p2p(bus, dev_path)
    remove_state_file()
    print("==> DirectDrop-Link beendet.", flush=True)
    sys.exit(0)

if subcmd == "scan":
    timeout_s = 15
    if len(args) >= 2:
        try:
            timeout_s = max(5, min(30, int(args[1])))
        except ValueError:
            timeout_s = 15

    p2p = dbus.Interface(bus.get_object(NM_BUS, dev_path), P2P_IFACE)
    try:
        p2p.StartFind(dbus.Dictionary({"timeout": dbus.Int32(timeout_s)}, signature="sv"))
    except dbus.DBusException as e:
        print(json.dumps({"own_p2p_mac": get_own_p2p_mac(), "peers": [], "error": str(e)}))
        sys.exit(1)

    start = time.monotonic()
    peers: list[dict] = []
    while time.monotonic() - start < 5.0:
        peers = list_peers(bus, dev_path)
        if peers and (time.monotonic() - start) >= 2.5:
            break
        time.sleep(0.25)

    try:
        p2p.StopFind()
    except dbus.DBusException:
        pass

    peers.sort(key=lambda item: item.get("strength", 0), reverse=True)
    print(
        json.dumps(
            {
                "own_p2p_mac": get_own_p2p_mac(),
                "peers": [
                    {"name": p["name"], "mac": p["mac"], "strength": p["strength"]}
                    for p in peers
                ],
            }
        )
    )
    sys.exit(0)

if subcmd in ("host", "join"):
    role = "host" if subcmd == "host" else "client"
    ip_addr = "10.213.42.1" if subcmd == "host" else "10.213.42.2"
    target_arg = args[1] if len(args) >= 2 else ""
    target_mac = extract_mac(target_arg)

    if get_dev_state(bus, dev_path) >= 40:
        print("==> Trenne vorherige P2P-Verbindung...", flush=True)
        disconnect_nm_p2p(bus, dev_path)

    stale = find_stale_ifaces()
    state_now = get_dev_state(bus, dev_path)
    has_blocker = bool(CONF_FILE.exists() or (stale and state_now <= 30))
    if has_blocker:
        if os.geteuid() == 0:
            print("==> Bereinige veraltete P2P-Interfaces / NM-Regel...", flush=True)
            perform_root_cleanup(bus, dev_path)
        else:
            reasons = []
            if stale:
                reasons.append(f"veraltete Interfaces: {', '.join(stale)}")
            if CONF_FILE.exists():
                reasons.append(str(CONF_FILE))
            print(
                f"Hinweis: Einmalige Bereinigung nötig ({'; '.join(reasons)}).",
                file=sys.stderr,
            )
            sys.exit(42)

    if state_now <= 20:
        print(
            "Fehler: Das Wi-Fi P2P-Gerät in NetworkManager ist aktuell nicht verfügbar (WLAN aktiviert?).",
            file=sys.stderr,
        )
        sys.exit(1)

    p2p = dbus.Interface(bus.get_object(NM_BUS, dev_path), P2P_IFACE)
    try:
        p2p.StartFind(dbus.Dictionary({"timeout": dbus.Int32(35)}, signature="sv"))
    except dbus.DBusException as e:
        print(f"Fehler beim Starten der P2P-Suche: {e}", file=sys.stderr)
        sys.exit(1)

    if target_mac:
        print(f"==> Suche P2P-Partner {target_mac} (bis 35 s — auf dem anderen Laptop ebenfalls starten)...", flush=True)
    else:
        print("==> Suche P2P-Partner automatisch (bis 35 s — auf dem anderen Laptop ebenfalls starten)...", flush=True)

    seen_macs: set[str] = set()
    chosen_peer: dict | None = None
    search_deadline = time.monotonic() + 35.0

    while time.monotonic() < search_deadline:
        peers = list_peers(bus, dev_path)
        for peer in peers:
            mac = peer["mac"]
            if mac not in seen_macs:
                seen_macs.add(mac)
                print(f"    P2P-Gerät gefunden: {peer['name']} ({mac}, Signal={peer['strength']}%)", flush=True)
            if target_mac:
                if mac == target_mac:
                    chosen_peer = peer
                    break
            else:
                chosen_peer = peer
                break
        if chosen_peer is not None:
            break
        time.sleep(0.3)

    if chosen_peer is None:
        try:
            p2p.StopFind()
        except dbus.DBusException:
            pass
        print(
            "Fehler: Kein Wi-Fi Direct Partner gefunden — auf dem anderen Laptop ebenfalls innerhalb von ~30 s DirectDrop starten!",
            file=sys.stderr,
        )
        sys.exit(1)

    peer_mac = chosen_peer["mac"]
    peer_name = chosen_peer["name"]
    peer_obj = chosen_peer["path"]

    print(
        f"==> Verbinde via NetworkManager Wi-Fi Direct ({'Host 10.213.42.1' if role == 'host' else 'Client 10.213.42.2'}) "
        f"mit '{peer_name}' ({peer_mac})...",
        flush=True,
    )

    conn = dbus.Dictionary(
        {
            "connection": dbus.Dictionary(
                {
                    "id": dbus.String("DirectDrop-P2P"),
                    "uuid": dbus.String(str(uuid.uuid4())),
                    "type": dbus.String("wifi-p2p"),
                    "autoconnect": dbus.Boolean(False),
                },
                signature="sv",
            ),
            "wifi-p2p": dbus.Dictionary(
                {
                    "peer": dbus.String(peer_mac),
                    "wps-method": dbus.UInt32(WPS_METHOD_PBC),
                },
                signature="sv",
            ),
            "ipv4": dbus.Dictionary(
                {
                    "method": dbus.String("manual"),
                    "never-default": dbus.Boolean(True),
                    "address-data": dbus.Array(
                        [
                            dbus.Dictionary(
                                {
                                    "address": dbus.String(ip_addr),
                                    "prefix": dbus.UInt32(24),
                                },
                                signature="sv",
                            )
                        ],
                        signature="a{sv}",
                    ),
                },
                signature="sv",
            ),
            "ipv6": dbus.Dictionary(
                {
                    "method": dbus.String("disabled"),
                },
                signature="sv",
            ),
        },
        signature="sa{sv}",
    )

    nm = dbus.Interface(bus.get_object(NM_BUS, NM_PATH), NM_IFACE)
    try:
        nm.AddAndActivateConnection2(
            conn,
            dbus.ObjectPath(dev_path),
            dbus.ObjectPath(peer_obj),
            dbus.Dictionary({"persist": dbus.String("volatile")}, signature="sv"),
        )
    except dbus.DBusException as e:
        try:
            p2p.StopFind()
        except dbus.DBusException:
            pass
        print(f"Fehler beim Starten der P2P-Verbindung: {e}", file=sys.stderr)
        sys.exit(1)

    act_deadline = time.monotonic() + 45.0
    last_state = -1
    entered_activating = False
    while time.monotonic() < act_deadline:
        st = get_dev_state(bus, dev_path)
        if st >= 40:
            entered_activating = True
        if st != last_state:
            last_state = st
            print(f"    Status: {STATE_NAMES.get(st, str(st))} ({st})", flush=True)
        if st == 100:
            ip_iface = get_dev_ip_iface(bus, dev_path)
            chan, freq, width, _, _ = describe_iw_link(ip_iface)
            iw_desc = f"Ch {chan} ({freq} MHz, {width})" if chan and freq else "Wi-Fi Direct"
            mode_str = f"Wi-Fi Direct ({iw_desc})"
            write_state_file(
                {
                    "role": role,
                    "iface": ip_iface,
                    "ip": ip_addr,
                    "peer_mac": peer_mac,
                    "peer_name": peer_name,
                    "mode": mode_str,
                }
            )
            print(
                f"==> DirectDrop aktiv auf {ip_iface} ({iw_desc}), Rolle={role}, IP={ip_addr}, Partner={peer_name} ({peer_mac})",
                flush=True,
            )
            sys.exit(0)
        if st == 120 or (entered_activating and st <= 30):
            disconnect_nm_p2p(bus, dev_path)
            print(
                f"Fehler: Wi-Fi Direct Aushandlung fehlgeschlagen (Status={STATE_NAMES.get(st, str(st))}).",
                file=sys.stderr,
            )
            sys.exit(1)
        time.sleep(0.25)

    disconnect_nm_p2p(bus, dev_path)
    print(
        f"Fehler: Zeitüberschreitung (45 s) beim Verbinden mit {peer_name} ({peer_mac}).",
        file=sys.stderr,
    )
    sys.exit(1)

print("Verwendung: directdrop-link.sh <host [PEER_MAC] | join [PEER_MAC] | scan [SEK] | stop | cleanup | status>", file=sys.stderr)
sys.exit(2)
PY
}

SUBCMD="${1:-}"
shift || true
case "${SUBCMD}" in
  host|join)
    check_owly_conflict
    run_nm_p2p "${SUBCMD}" "$@"
    ;;
  scan|stop|status)
    run_nm_p2p "${SUBCMD}" "$@"
    ;;
  cleanup)
    require_root "$@"
    run_nm_p2p cleanup "$@"
    ;;
  *)
    echo "Verwendung: $0 <host [PEER_MAC] | join [PEER_MAC] | scan [SEK] | stop | cleanup | status>" >&2
    exit 2
    ;;
esac
