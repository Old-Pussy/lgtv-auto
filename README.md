# lgtv-auto — Linux & LG webOS TV Power / Input Automation

English | [简体中文](README.zh-CN.md)

Automated power and input synchronization between a Linux desktop (`systemd`, compatible with `NetworkManager`, `systemd-networkd`, `dhcpcd`, `iwd`, etc.) and 2018+ LG webOS TVs (e.g., C1 / C2 / C3 / C4 / G3) over LG's encrypted IP Control protocol (TCP port `9761` + AES-128) and Wake-on-LAN.

Written in pure Python with no external control binary required, allowing direct inspection of the TV's current input and signal state (`CURRENT_APP`) before powering it off.

## Features

![lgtv-auto Decision Flow](docs/workflow-en.png)

### Quick Summary

- **Boot / Resume**
  - TV ON with an active source or built-in app → **Do nothing** (won't interrupt whatever is playing).
  - TV ON but on an external `No Signal` screen (`Signal:No`) → **Switch directly to your PC input** (`target_input`, e.g., `hdmi3`).
  - TV OFF → **Wake via WoL** and automatically switch to your PC input.
- **Suspend / Hibernate / Poweroff**
  - TV on another active HDMI or built-in app (YouTube / Netflix) → **Leave TV ON**.
  - TV on PC input (`target_input`) or external `No Signal` → **Switch to fallback input** (e.g., `hdmi1`) and check its signal (up to `fallback_probe_timeout`, default `1.0 s`):
    - Active signal (`Signal:Yes`) → **Stay on that input and keep TV ON**.
    - No signal (`Signal:No`) → **Power off TV**. *(Set `switch_to_active_fallback_on_poweroff = false` to power off immediately without switching.)*
- **Reboot** → **Skipped** (TV stays on so you can see boot/BIOS screens).
- **Desktop Hotkey** (`lgtv-auto toggle-input`) → One-key toggle between `hdmi3` ⇄ `hdmi1` (~15 ms, passwordless).

<details>
<summary>How it integrates with systemd &amp; Linux networking</summary>

- **Suspend / Hibernate**: Holds a `systemd-logind` `sleep` delay inhibitor and runs on `PrepareForSleep(true)` while the wired NIC is still active.
- **Resume**: Listens for `PrepareForSleep(false)` and waits until the NIC reports `carrier=1` and the LAN gateway/TV is genuinely reachable before probing—independent of which network manager you use.
- **Poweroff vs. Reboot**: Runs in `ExecStop` ordered before network services (`network.target`, `NetworkManager`, `systemd-networkd`, `dhcpcd`, `iwd`) stop, and inspects `systemctl list-jobs` to trigger only on `poweroff.target` / `halt.target`.

</details>

## Requirements

- Linux with `systemd` (`systemd-logind`)
- Python 3.10+
- System Python packages:
  - `cryptography` (Arch: `python-cryptography`; Debian/Ubuntu: `python3-cryptography`; Fedora: `python3-cryptography`)
  - PyGObject / `gi` (Arch: `python-gobject`; Debian/Ubuntu: `python3-gi`; Fedora: `python3-gobject`)

## Step 1: Enable IP Control on Your LG TV

1. **Wired Ethernet is strongly recommended**, along with a **static DHCP lease** for the TV's wired MAC address on your router.
2. On the TV remote, open **All Settings**, highlight the **Network / Connection** menu (do not open it), and quickly press **`82888`** to enter the hidden **IP Control Settings** menu.
3. Turn on **Network IP Control** and **Wake on LAN**.
4. Select **Generate Keycode** and note down the 8-character code (watch out for digit `0` vs. letter `O`; do not press *Generate Keycode* again later, as doing so immediately invalidates the old code).

## Step 2: Configure and Install

All device-specific settings (IP, MAC, keycode, inputs, timeouts, and behavior flags) are isolated in a standalone INI config file.

### Option A: Arch Linux (`makepkg` / `pacman`)

```bash
# Build and install as a native pacman package
makepkg -si

# 1. Edit the installed configuration file
sudo $EDITOR /etc/lgtv-auto.conf

# 2. Allow your desktop user to read /etc/lgtv-auto.conf (for passwordless hotkeys)
sudo chgrp "$USER" /etc/lgtv-auto.conf

# 3. Enable and start the systemd service
sudo systemctl enable --now lgtv-auto.service
```

To uninstall later: `sudo pacman -R lgtv-auto` (or `sudo pacman -Rn lgtv-auto` to remove config backup too).

### Option B: Generic Linux (`install.sh`)

```bash
# 1. Copy the template config and fill in your TV details
cp lgtv-auto.conf.example lgtv-auto.conf
$EDITOR lgtv-auto.conf

# 2. Install and enable the systemd service
sudo ./install.sh
```

> Notes:
> - `.gitignore` ignores `lgtv-auto.conf`, preventing accidental commits of your personal IP, MAC, or keycode.
> - `install.sh` installs `/etc/lgtv-auto.conf` with mode `0640` owned by `root:<your-group>` (automatically inferred from `SUDO_USER`, or customizable via `--group`), allowing your desktop user to run `lgtv-auto` and trigger hotkeys **without `sudo`**.

## Step 3: Bind a Desktop Hotkey (e.g., HDMI3 ↔ HDMI1)

Set the input list in `/etc/lgtv-auto.conf` under `[tv]`:

```ini
toggle_inputs = hdmi3, hdmi1
```

For example, in **KDE Plasma**:
1. Open **System Settings → Keyboard → Shortcuts → Add New → Command or Script**.
2. Set the command to:
   ```bash
   lgtv-auto toggle-input
   ```
   (You can also override inputs per shortcut, e.g., `lgtv-auto toggle-input hdmi3 hdmi1` or `lgtv-auto input hdmi1`.)
3. Assign your preferred key combination (e.g., `Meta+F1` or `Ctrl+Alt+H`).

> Tip: Desktop environment shortcuts only fire when unlocked. As long as your keyboard stays connected to this PC, pressing the same hotkey blindly while viewing another HDMI source switches right back to your PC input.

## CLI Usage & Troubleshooting

```bash
# Inspect TV state, current input, signal status, and safe-poweroff decision
lgtv-auto status

# Dry-run safe power-off check (does not turn off the TV)
lgtv-auto safe-off --dry-run

# Dry-run input toggle (does not switch inputs)
lgtv-auto toggle-input --dry-run

# Switch directly to a specific input
lgtv-auto input hdmi1
lgtv-auto input hdmi3

# View daemon logs for boot/shutdown/sleep/resume events
journalctl -u lgtv-auto.service -n 50 --no-pager
```

### Common Issues

- **Why does the TV briefly switch to the fallback HDMI (e.g., `HDMI1`) before powering off when it has no signal?**: LG's IP Control protocol (port `9761`) only exposes `Signal:Yes/No` for the currently active input, and many powered-off/sleeping devices still keep HDMI Hot Plug asserted (`Hot plug:Connected Signal:No`), so the TV must switch to that port for up to `fallback_probe_timeout` (default `1.0 s`) to verify whether video is actually present. To skip this check and power off directly (~15 ms), set `switch_to_active_fallback_on_poweroff = false` in `/etc/lgtv-auto.conf`.
- **Custom HDMI labels / PC Mode icon getting reset**: On LG webOS TVs, the legacy `INPUT_SELECT hdmiX` command can overwrite custom input labels. By default (`input_switch_method = auto`), `lgtv-auto` switches `hdmi1`–`hdmi4` via `APP_LAUNCH com.webos.app.hdmiX` to preserve custom names and icons, falling back to `INPUT_SELECT` automatically if a TV does not accept `APP_LAUNCH`.
- **`TV closed connection without response`**: Usually caused by a mismatched keycode (commonly confusing digit `0` with capital letter `O`) or accidentally clicking *Generate Keycode* again on the TV.
- **Why not `/usr/lib/systemd/system-sleep/`?**: With `NetworkManager`, `system-sleep` hooks typically run after `NetworkManager` has already put the network interface to sleep. Holding a `systemd-logind` `sleep` delay inhibitor allows `lgtv-auto` to query and power off the TV in ~15 ms upon `PrepareForSleep(true)` before the link goes down.
- **Port `9761` occasionally stops responding**: LG webOS's background IP Control daemon can occasionally hang; a normal remote power-off only enters standby. Unplugging the TV from wall power for 60 seconds performs a cold reset and restores it.

## Uninstall

```bash
sudo ./uninstall.sh          # Keeps /etc/lgtv-auto.conf
sudo ./uninstall.sh --purge  # Removes /etc/lgtv-auto.conf as well
```

## License & Acknowledgments

This project is licensed under the **MIT + NO CLAUDE License (MITNC-1.0)** (`SPDX-License-Identifier: LicenseRef-MITNC-1.0`). See the [LICENSE](LICENSE) file for the full license text.

Special thanks to **[WesSouza/lgtv-ip-control](https://github.com/WesSouza/lgtv-ip-control)** (licensed under the MIT License), which inspired this project and provided invaluable reference for LG webOS's encrypted IP Control protocol, commands, and response formats.
