# owly-wcn7850-airdrop

Native Apple **AirDrop** (send & receive) on Linux for **Qualcomm WCN7850 / FastConnect 7800** (`ath12k_wifi7_pci`, PCI ID `17cb:1107`) using [`t4t5/owly`](https://github.com/t4t5/owly) `v0.5.0`, an out-of-tree `ath12k` kernel patch, and a native **PySide6 (Qt6)** desktop GUI.

Tested on Fedora Linux 45 (kernels `7.3.8` & `7.3.9`, Secure Boot disabled, SELinux Enforcing).

---

## Why Stock `ath12k` + `owly` Doesn't Work Out of the Box

[`ath12k-wcn7850-airdrop.patch`](ath12k-wcn7850-airdrop.patch) fixes four issues on WCN7850 (`rxdma1_enable == false`, `NO_VIRTUAL_MONITOR`):

1. **Co-located monitor RX (`mac.c`):** Stock `ath12k` never starts `monitor_vdev` beside an active `AP`/`STA`/`P2P-GO` interface because `cfg80211_set_monitor_channel` returns `-EBUSY`. The patch starts/stops the co-located monitor vdev immediately and prefers AWDL social channels (`2437`, `5220`, `5745` MHz).
2. **Injected TX path (`wifi7/hw.c`):** Routes `IEEE80211_TX_CTL_INJECTED` frames via `ath12k_mac_mgmt_tx()` (`WMI_MGMT_TX_SEND_CMDID`), enabling bidirectional AWDL/mDNS/HTTPS traffic in `exclusive` mode without TCL ring hangs or firmware crashes.
3. **RXDMA teardown recovery (`dp_htt.c`):** On monitor stop (`reset == true`), restores `rxdma_ring_sel_config()` and sets `rxmon_disable = true` (`EN_RXMON = 0`) on `HAL_RXDMA_MONITOR_STATUS` so RXDMA buffers are not exhausted ~30s after stopping AirDrop.
4. **RXDMA buffer offset caching (`dp.h`, `dp_htt.c`):** Preserves WCN7850 `HAL_RXDMA_BUF` descriptor offsets and STA filters when starting a co-located monitor.

---

## Desktop GUI Features (`owly_gui.py`)

- **System & Driver Bar:** Live status badges for patched driver (`taint: O`), active `owly` mode, and `wlp195s0` Wi-Fi state. Includes 1-click buttons (`pkexec`) for loading the patched driver, toggling SELinux-safe systemd boot autostart, switching modes, and running a stock/PCIe Wi-Fi reset.
- **Safe AirDrop Radio Control:** Waits cleanly for `owly` to release its radio lease and finish NetworkManager Wi-Fi reconnection (`45 s` timeout), including when closing the window.
- **Receive (`owly receive`):** Target folder picker, optional auto-accept (`--accept`), or interactive Accept/Decline card; double-click received files to open.
- **Send (`owly browse` + `owly send`):**
  - Structured device list (`Gerät | ID | Adresse`) with `Ctrl+Click` / `Shift+Click` **multi-device selection** (sequentially sends to each selected Apple device).
  - Direct `--mac` targeting (skips crowded mDNS/peer scans for port `8770` Apple receivers).
  - Drag & Drop file list.
- **Persistent Log:** Writes diagnostics to `owly-gui.log`.
- **DirectDrop Tab (Linux ↔ Linux · 5 GHz Wi-Fi Direct & LAN):**
  - Integrated second tab (`DirectDrop`) for high-speed file and folder transfers between two Linux laptops (compatible across Qualcomm WCN7850 and Intel `iwlwifi`) while keeping normal Wi-Fi connected and bypassing school/campus client isolation.
  - Uses native NetworkManager Wi-Fi Direct P2P (`org.freedesktop.NetworkManager.Device.WifiP2P` + `AddAndActivateConnection2` without root prompts in normal use) via `directdrop-link.sh`, streams files and folders directly in 1 MiB chunks (`TCP 9470` / `UDP 9471`) with SHA-256 verification, and automatically prevents radio conflicts with `owly`.

---

## Repository Contents

| File / Folder | Purpose |
| --- | --- |
| `ath12k-wcn7850-airdrop.patch` | Minimal 4-file `ath12k` patch against Linux `v7.3.8` (`dp.h`, `dp_htt.c`, `mac.c`, `wifi7/hw.c`) |
| `owly_gui.py` / `launch-airdrop-ui.sh` | PySide6 desktop GUI (Apple AirDrop + DirectDrop tabs) and launcher |
| `directdrop_tab.py` / `directdrop_core.py` | DirectDrop PySide6 tab widget and high-speed HTTP/tar streaming + UDP discovery engine |
| `directdrop-link.sh` | Sets up/tears down Wi-Fi Direct P2P (`10.213.42.1`/`10.213.42.2`) via NetworkManager `WifiP2P` D-Bus beside active Wi-Fi |
| `01-install-owly.sh` | Installs `owly`, `hostapd`, `/etc/owly/` configs, checks firewalld (TCP `8771`), runs `owly doctor` |
| `02-test-monitor-rx.sh` / `03-test-monitor-tuned.sh` | Monitor RX verification scripts |
| `04-load-patched-ath12k.sh` | RAM-only loader (`insmod`) with SELinux `modules_object_t` staging, kernel-update auto-rebuild, and stock rollback |
| `05-restore-stock-ath12k.sh` | Unloads patched modules, optionally PCIe-resets (`--pci-reset`), restores stock `ath12k_wifi7` |
| `06-switch-mode.sh` | Switches `/etc/owly/drivers.toml` between `exclusive`, `concurrent`, and `shared` and updates `/etc/owly/radio.toml` |
| `07-install-autostart.sh` / `08-uninstall-autostart.sh` | SELinux-compatible `systemd` unit (`ath12k-airdrop.service`) to load patched modules on boot |
| `config/` | `radio.toml` (`channels = [44, 6, 149]`, `tx_amsdu = true`) and driver mode overrides |
| `NOTES.md` | Detailed reverse-engineering and kernel debugging notes |

---

## Quickstart (Fedora)

1. **Install `owly` v0.5.0 RPM, `hostapd`, `kernel-devel`, and `PySide6`**:
   - Download `owly` v0.5.0 from [`t4t5/owly` releases](https://github.com/t4t5/owly/releases) into this directory and run:
     ```bash
     sudo ./01-install-owly.sh
     ```
2. **Prepare the `ath12k-build/` out-of-tree source** from your matching Linux kernel tag:
   ```bash
   KVER="$(uname -r | cut -d- -f1)"
   git clone --depth 1 --filter=blob:none --sparse --branch "v${KVER}" \
     https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git ath12k-src-tree
   git -C ath12k-src-tree sparse-checkout set drivers/net/wireless/ath/ath12k
   cp -a ath12k-src-tree/drivers/net/wireless/ath/ath12k ath12k-build
   patch -d ath12k-build -p4 < ath12k-wcn7850-airdrop.patch
   ```
3. **Load patched driver (auto-builds for the running kernel) and optionally enable boot autostart**:
   ```bash
   sudo ./04-load-patched-ath12k.sh
   # Optional: auto-load on every boot (also auto-rebuilds after kernel updates if kernel-devel is installed)
   sudo ./07-install-autostart.sh
   ```
4. **Launch the Desktop GUI**:
   ```bash
   ./launch-airdrop-ui.sh
   ```

---

## Notes & Limitations

- **Apple Visibility:** Apple devices must be set to **Everyone (10 Minutes)** (*„Für jeden (10 Minuten)“*), because *"Contacts Only"* requires an Apple-signed iCloud validation record.
- **Recommended Mode:** `exclusive` on 5 GHz **channel 44** (`5220 MHz`, `channels = [44, 6, 149]`). Wi-Fi disconnects while AirDrop is active and reconnects automatically when stopped. `concurrent` and `shared` (only when your Wi-Fi router is on channel `6`, `44`, or `149`) remain experimental on WCN7850.
- **Secure Boot:** Out-of-tree modules loaded by `04-load-patched-ath12k.sh` are unsigned; Secure Boot must be disabled (or modules signed with a MOK key).
