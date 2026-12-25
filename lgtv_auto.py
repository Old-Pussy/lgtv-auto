#!/usr/bin/env python3
"""
LG webOS TV Auto Power & Input Control (Boot / Shutdown / Sleep / Wake / Hotkey)

Controls an LG webOS TV via the encrypted IP Control protocol (TCP port 9761)
and Wake-on-LAN (UDP port 9), with systemd-logind PrepareForSleep inhibitor
support and systemd shutdown differentiation (poweroff/halt vs reboot).
"""

from __future__ import annotations

import argparse
import configparser
import dataclasses
import hashlib
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

DEFAULT_CONFIG_PATH = "/etc/lgtv-auto.conf"
LG_KEY_SALT = bytes([99, 97, 184, 14, 155, 220, 166, 99, 141, 7, 32, 242, 204, 86, 143, 185])
LG_KEY_ITERATIONS = 1 << 14  # 16384
LG_KEY_LENGTH = 16
LG_BLOCK_SIZE = 16

VALID_INPUTS = (
    "hdmi1",
    "hdmi2",
    "hdmi3",
    "hdmi4",
    "dtv",
    "atv",
    "cadtv",
    "catv",
    "av",
    "component",
)

HDMI_INPUTS = ("hdmi1", "hdmi2", "hdmi3", "hdmi4")
VALID_SWITCH_METHODS = ("auto", "app_launch", "input_select")

INPUT_TO_APP = {
    "hdmi1": "com.webos.app.hdmi1",
    "hdmi2": "com.webos.app.hdmi2",
    "hdmi3": "com.webos.app.hdmi3",
    "hdmi4": "com.webos.app.hdmi4",
    "dtv": "com.webos.app.livetv",
    "atv": "com.webos.app.livetv",
    "cadtv": "com.webos.app.livetv",
    "catv": "com.webos.app.livetv",
    "av": "com.webos.app.externalinput.av1",
    "component": "com.webos.app.externalinput.component",
}

LOG = logging.getLogger("lgtv-auto")


class LGTVError(Exception):
    """Base error for LG IP Control operations."""


class LGTVConnectionClosedError(LGTVError):
    """TV closed the TCP socket without sending data (often wrong keycode)."""


class LGTVProtocolError(LGTVError):
    """Unexpected or malformed response from TV."""


def input_to_app_id(input_name: str) -> str:
    name = input_name.strip().lower()
    return INPUT_TO_APP.get(name, f"com.webos.app.{name}")


def parse_input_list(raw: str) -> tuple[str, ...]:
    items = [item.strip().lower() for item in raw.split(",") if item.strip()]
    for item in items:
        if item not in VALID_INPUTS:
            raise ValueError(
                f"Invalid input {item!r} in toggle_inputs; valid choices: {', '.join(VALID_INPUTS)}"
            )
    return tuple(items)


@dataclasses.dataclass(frozen=True)
class Config:
    host: str
    mac: str
    keycode: str
    port: int = 9761
    wol_broadcast: str = "255.255.255.255"
    wol_port: int = 9
    target_input: str = "hdmi1"
    target_app: str = "com.webos.app.hdmi1"
    toggle_inputs: tuple[str, ...] = ("hdmi1", "hdmi2")
    fallback_inputs: tuple[str, ...] = ()
    arp_fallback: bool = True

    poweroff_on_target_app: bool = True
    poweroff_on_no_signal: bool = True
    switch_to_active_fallback_on_poweroff: bool = True
    switch_input_only_when_woken: bool = True
    switch_input_on_no_signal_when_wake: bool = True
    skip_poweroff_on_reboot: bool = True
    input_switch_method: str = "auto"

    connect_timeout: float = 1.5
    command_timeout: float = 2.0
    network_wait_timeout: float = 20.0
    wake_timeout: float = 25.0
    input_switch_retries: int = 4
    input_switch_retry_delay: float = 1.5
    fallback_probe_timeout: float = 1.0

    @classmethod
    def load(cls, path: str) -> "Config":
        cp = configparser.ConfigParser()
        read_files = cp.read(path, encoding="utf-8")
        if not read_files:
            raise FileNotFoundError(f"Config file not found: {path}")

        if not cp.has_section("tv"):
            raise ValueError(f"Missing [tv] section in {path}")

        tv = cp["tv"]
        beh = cp["behavior"] if cp.has_section("behavior") else None
        tmo = cp["timeouts"] if cp.has_section("timeouts") else None

        def _getbool(sec, key, default):
            return sec.getboolean(key, fallback=default) if sec is not None else default

        def _getfloat(sec, key, default):
            return sec.getfloat(key, fallback=default) if sec is not None else default

        def _getint(sec, key, default):
            return sec.getint(key, fallback=default) if sec is not None else default

        host = tv.get("host", "").strip()
        if not host:
            raise ValueError(f"Missing tv.host in {path}")

        keycode = tv.get("keycode", "").strip()
        if not re.fullmatch(r"[A-Z0-9]{8}", keycode) or keycode == "XXXXXXXX":
            raise ValueError(
                f"Invalid or placeholder keycode in {path}: set the 8-char code from TV IP Control settings"
            )

        mac = tv.get("mac", "").strip()
        if not re.fullmatch(r"([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}", mac):
            raise ValueError(f"Invalid MAC address format in {path}: {mac!r}")

        target_input = tv.get("target_input", fallback="hdmi1").strip().lower()
        if target_input not in VALID_INPUTS:
            raise ValueError(
                f"Invalid tv.target_input {target_input!r}; valid choices: {', '.join(VALID_INPUTS)}"
            )

        target_app = tv.get("target_app", fallback="").strip() or input_to_app_id(target_input)

        toggle_raw = tv.get("toggle_inputs", fallback="").strip()
        toggle_inputs = parse_input_list(toggle_raw) if toggle_raw else (target_input,)

        fallback_raw = beh.get("fallback_inputs", fallback="").strip() if beh is not None else ""
        if fallback_raw:
            fallback_inputs = parse_input_list(fallback_raw)
        else:
            fallback_inputs = tuple(inp for inp in toggle_inputs if inp != target_input)

        switch_method = (
            beh.get("input_switch_method", fallback="auto").strip().lower()
            if beh is not None
            else "auto"
        )
        if switch_method not in VALID_SWITCH_METHODS:
            raise ValueError(
                f"Invalid behavior.input_switch_method {switch_method!r}; "
                f"valid choices: {', '.join(VALID_SWITCH_METHODS)}"
            )

        return cls(
            host=host,
            mac=mac,
            keycode=keycode,
            port=tv.getint("port", fallback=9761),
            wol_broadcast=tv.get("wol_broadcast", fallback="255.255.255.255").strip(),
            wol_port=tv.getint("wol_port", fallback=9),
            target_input=target_input,
            target_app=target_app,
            toggle_inputs=toggle_inputs,
            fallback_inputs=fallback_inputs,
            arp_fallback=tv.getboolean("arp_fallback", fallback=True),
            poweroff_on_target_app=_getbool(beh, "poweroff_on_target_app", True),
            poweroff_on_no_signal=_getbool(beh, "poweroff_on_no_signal", True),
            switch_to_active_fallback_on_poweroff=_getbool(
                beh, "switch_to_active_fallback_on_poweroff", True
            ),
            switch_input_only_when_woken=_getbool(beh, "switch_input_only_when_woken", True),
            switch_input_on_no_signal_when_wake=_getbool(
                beh, "switch_input_on_no_signal_when_wake", True
            ),
            skip_poweroff_on_reboot=_getbool(beh, "skip_poweroff_on_reboot", True),
            input_switch_method=switch_method,
            connect_timeout=_getfloat(tmo, "connect_timeout", 1.5),
            command_timeout=_getfloat(tmo, "command_timeout", 2.0),
            network_wait_timeout=_getfloat(tmo, "network_wait_timeout", 20.0),
            wake_timeout=_getfloat(tmo, "wake_timeout", 25.0),
            input_switch_retries=_getint(tmo, "input_switch_retries", 4),
            input_switch_retry_delay=_getfloat(tmo, "input_switch_retry_delay", 1.5),
            fallback_probe_timeout=_getfloat(tmo, "fallback_probe_timeout", 1.0),
        )


@dataclasses.dataclass(frozen=True)
class TVState:
    reachable: bool
    power_on: bool
    app: Optional[str] = None
    hot_plug: Optional[str] = None
    signal: Optional[bool] = None
    hdcp: Optional[str] = None
    hdcp_status: Optional[str] = None
    raw: str = ""
    resolved_host: str = ""


def lookup_ip_by_mac(mac: str) -> Optional[str]:
    """Lookup current IPv4 address for a MAC address via /proc/net/arp."""
    target = mac.lower().replace("-", ":")
    arp_path = Path("/proc/net/arp")
    if not arp_path.exists():
        return None
    try:
        lines = arp_path.read_text(encoding="utf-8").splitlines()[1:]
    except OSError:
        return None
    for line in lines:
        parts = line.split()
        if len(parts) >= 4 and parts[3].lower() == target and parts[2] != "0x0":
            return parts[0]
    return None


def _hex_le_to_ipv4(hex_str: str) -> str:
    val = int(hex_str, 16)
    return socket.inet_ntoa(val.to_bytes(4, byteorder="little"))


def get_default_route_info() -> tuple[Optional[str], Optional[str]]:
    """Return (iface, gateway_ipv4) for the active IPv4 default route from /proc/net/route."""
    route_path = Path("/proc/net/route")
    if not route_path.exists():
        return None, None
    try:
        lines = route_path.read_text(encoding="utf-8").splitlines()[1:]
    except OSError:
        return None, None

    best: Optional[tuple[int, str, str]] = None
    for line in lines:
        parts = line.split()
        if len(parts) < 8:
            continue
        iface, dest, gw, flags_hex, _, _, metric_str = parts[:7]
        flags = int(flags_hex, 16)
        # RTF_UP (0x1) | RTF_GATEWAY (0x2) and default destination 0.0.0.0
        if dest == "00000000" and (flags & 0x3) == 0x3:
            metric = int(metric_str)
            gw_ip = _hex_le_to_ipv4(gw)
            if best is None or metric < best[0]:
                best = (metric, iface, gw_ip)

    if best is None:
        return None, None
    return best[1], best[2]


def is_interface_link_up(iface: str) -> bool:
    """Check Linux sysfs carrier and operstate for a network interface."""
    net_dir = Path("/sys/class/net") / iface
    try:
        carrier = (net_dir / "carrier").read_text(encoding="utf-8").strip()
        operstate = (net_dir / "operstate").read_text(encoding="utf-8").strip()
        return carrier == "1" and operstate in ("up", "unknown")
    except OSError:
        return False


def is_gateway_reachable(gateway_ip: str) -> bool:
    """
    Confirm L2/L3 LAN packet forwarding by probing the router gateway.
    Uses ICMP ping first, then falls back to TCP connect (ECONNREFUSED also proves L3 reachability).
    """
    try:
        proc = subprocess.run(
            ["ping", "-c", "1", "-W", "1", gateway_ip],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=1.5,
            check=False,
        )
        if proc.returncode == 0:
            return True
    except (OSError, subprocess.SubprocessError):
        pass

    for port in (53, 80, 443):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(0.5)
        try:
            err = sock.connect_ex((gateway_ip, port))
            if err in (0, 111):  # 0=connected, 111=ECONNREFUSED (router actively replied)
                return True
        except OSError:
            pass
        finally:
            sock.close()
    return False


def parse_current_app(response: str, resolved_host: str) -> TVState:
    """Parse LG IP Control CURRENT_APP response into structured TVState."""
    text = response.strip()
    if not text:
        return TVState(reachable=True, power_on=False, raw=response, resolved_host=resolved_host)

    pairs: dict[str, str] = {}
    for match in re.finditer(r"([\w\s]+?):(\S+)", text):
        pairs[match.group(1).strip()] = match.group(2).strip()

    app = pairs.get("APP")
    if not app:
        raise LGTVProtocolError(f"Failed to parse CURRENT_APP response: {response!r}")

    signal_raw = pairs.get("Signal")
    signal_val: Optional[bool] = None
    if signal_raw is not None:
        if signal_raw.lower() == "yes":
            signal_val = True
        elif signal_raw.lower() == "no":
            signal_val = False

    return TVState(
        reachable=True,
        power_on=True,
        app=app,
        hot_plug=pairs.get("Hot plug"),
        signal=signal_val,
        hdcp=pairs.get("HDCP"),
        hdcp_status=pairs.get("HDCP Status"),
        raw=text,
        resolved_host=resolved_host,
    )


def choose_next_toggle_input(current_app: Optional[str], inputs: tuple[str, ...]) -> str:
    """
    Choose the next input in the toggle cycle.
    - If current_app matches inputs[i], returns inputs[(i + 1) % len(inputs)].
    - Otherwise returns inputs[0] (the primary/PC input).
    """
    if not inputs:
        raise ValueError("toggle_inputs must not be empty")
    if current_app:
        for idx, inp in enumerate(inputs):
            if current_app == input_to_app_id(inp):
                return inputs[(idx + 1) % len(inputs)]
    return inputs[0]


class LGTVClient:
    """Encrypted LG IP Control client with pre-derived AES-128 key."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._key = hashlib.pbkdf2_hmac(
            "sha256",
            cfg.keycode.encode("utf-8"),
            LG_KEY_SALT,
            LG_KEY_ITERATIONS,
            LG_KEY_LENGTH,
        )

    def _encrypt(self, command: str) -> bytes:
        msg = (command + "\r").encode("utf-8")
        if len(msg) % LG_BLOCK_SIZE == 0:
            msg += b" "
        rem = len(msg) % LG_BLOCK_SIZE
        if rem != 0:
            pad = LG_BLOCK_SIZE - rem
            msg += bytes([pad]) * pad

        iv = os.urandom(LG_BLOCK_SIZE)
        ecb = Cipher(algorithms.AES(self._key), modes.ECB()).encryptor()
        iv_enc = ecb.update(iv) + ecb.finalize()

        cbc = Cipher(algorithms.AES(self._key), modes.CBC(iv)).encryptor()
        data_enc = cbc.update(msg) + cbc.finalize()
        return iv_enc + data_enc

    def _decrypt(self, payload: bytes) -> str:
        if len(payload) < 2 * LG_BLOCK_SIZE or len(payload) % LG_BLOCK_SIZE != 0:
            raise LGTVProtocolError(
                f"Invalid encrypted response length {len(payload)}: {payload.hex()}"
            )
        ecb = Cipher(algorithms.AES(self._key), modes.ECB()).decryptor()
        iv = ecb.update(payload[:LG_BLOCK_SIZE]) + ecb.finalize()

        cbc = Cipher(algorithms.AES(self._key), modes.CBC(iv)).decryptor()
        plain = cbc.update(payload[LG_BLOCK_SIZE:]) + cbc.finalize()
        return plain.split(b"\n", 1)[0].decode("utf-8", errors="replace")

    def _candidate_hosts(self) -> list[str]:
        hosts = [self.cfg.host]
        if self.cfg.arp_fallback:
            arp_ip = lookup_ip_by_mac(self.cfg.mac)
            if arp_ip and arp_ip not in hosts:
                hosts.append(arp_ip)
        return hosts

    def _open_socket(self, timeout: Optional[float] = None) -> tuple[socket.socket, str]:
        conn_timeout = timeout if timeout is not None else self.cfg.connect_timeout
        last_err: Optional[OSError] = None
        for host in self._candidate_hosts():
            try:
                sock = socket.create_connection((host, self.cfg.port), timeout=conn_timeout)
                sock.settimeout(self.cfg.command_timeout)
                return sock, host
            except OSError as exc:
                last_err = exc
        assert last_err is not None
        raise last_err

    def _send_on_socket(self, sock: socket.socket, command: str) -> str:
        sock.sendall(self._encrypt(command))
        resp = sock.recv(4096)
        if not resp:
            raise LGTVConnectionClosedError(
                f"TV closed connection without response for {command!r} (check keycode)"
            )
        return self._decrypt(resp)

    def send_command(self, command: str, connect_timeout: Optional[float] = None) -> tuple[str, str]:
        sock, host = self._open_socket(timeout=connect_timeout)
        try:
            return self._send_on_socket(sock, command), host
        finally:
            sock.close()

    def get_state(self, connect_timeout: Optional[float] = None) -> TVState:
        try:
            resp, host = self.send_command("CURRENT_APP", connect_timeout=connect_timeout)
            return parse_current_app(resp, resolved_host=host)
        except OSError:
            return TVState(reachable=False, power_on=False, resolved_host=self.cfg.host)

    def get_volume(self) -> Optional[int]:
        resp, _ = self.send_command("CURRENT_VOL")
        m = re.fullmatch(r"VOL:(\d+)", resp.strip())
        return int(m.group(1)) if m else None

    def send_wol(self, count: int = 3, interval: float = 0.25) -> None:
        mac_bytes = bytes.fromhex(self.cfg.mac.replace(":", "").replace("-", ""))
        packet = b"\xff" * 6 + mac_bytes * 16
        targets = [self.cfg.wol_broadcast]
        if "255.255.255.255" not in targets:
            targets.append("255.255.255.255")

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            for idx in range(count):
                for addr in targets:
                    try:
                        sock.sendto(packet, (addr, self.cfg.wol_port))
                    except OSError as exc:
                        LOG.debug("WoL sendto %s:%d failed: %s", addr, self.cfg.wol_port, exc)
                if idx + 1 < count:
                    time.sleep(interval)
        finally:
            sock.close()

    def should_power_off(self, state: TVState) -> tuple[bool, str]:
        if not state.reachable:
            return False, "TV is unreachable (likely already off)"
        if not state.power_on:
            return False, "TV is already in standby/off (empty CURRENT_APP)"

        if self.cfg.poweroff_on_target_app and state.app == self.cfg.target_app:
            return True, f"current app matches target ({state.app})"

        if self.cfg.poweroff_on_no_signal and state.signal is False:
            return True, f"current external input has no signal (app={state.app}, Signal=No)"

        return (
            False,
            f"TV is actively used on another source (app={state.app}, signal={state.signal})",
        )

    def fallback_candidates_for_state(self, state: TVState) -> tuple[str, ...]:
        """
        Return fallback inputs to probe before powering off.
        Excludes the current app if we are already on it with no signal.
        """
        if not self.cfg.switch_to_active_fallback_on_poweroff or not self.cfg.fallback_inputs:
            return ()
        return tuple(
            inp
            for inp in self.cfg.fallback_inputs
            if input_to_app_id(inp) != state.app
        )

    def _switch_commands_for_input(self, input_name: str) -> list[str]:
        """
        Build ordered IP Control command(s) for switching to `input_name`.
        In 'auto' mode, HDMI1-4 prefer APP_LAUNCH (preserves custom HDMI labels/PC mode)
        with automatic fallback to INPUT_SELECT if the TV rejects APP_LAUNCH.
        """
        target = input_name.strip().lower()
        app_cmd = f"APP_LAUNCH {input_to_app_id(target)}"
        sel_cmd = f"INPUT_SELECT {target}"
        method = self.cfg.input_switch_method
        if method == "input_select":
            return [sel_cmd]
        if method == "app_launch":
            return [app_cmd]
        # auto: prefer APP_LAUNCH for HDMI1-4, INPUT_SELECT for tuner/analog inputs
        if target in HDMI_INPUTS:
            return [app_cmd, sel_cmd]
        return [sel_cmd]

    def _switch_input_on_socket(
        self,
        sock: socket.socket,
        input_name: str,
    ) -> tuple[bool, str, str]:
        """
        Send input-switch command(s) on an open socket.
        Returns (ok, command_used, last_response).
        """
        cmds = self._switch_commands_for_input(input_name)
        last_cmd = cmds[0]
        last_resp = ""
        for idx, cmd in enumerate(cmds):
            last_cmd = cmd
            last_resp = self._send_on_socket(sock, cmd)
            if last_resp.strip() == "OK":
                return True, cmd, last_resp
            if idx + 1 < len(cmds):
                LOG.warning(
                    "%s returned %r; falling back to %s",
                    cmd,
                    last_resp,
                    cmds[idx + 1],
                )
        return False, last_cmd, last_resp

    def _probe_fallback_input(
        self,
        sock: socket.socket,
        host: str,
        candidate: str,
    ) -> tuple[bool, socket.socket]:
        """
        Switch TV to `candidate` and poll CURRENT_APP to determine if it has an active signal.
        Returns (has_active_signal, active_socket).
        """
        expected_app = input_to_app_id(candidate)
        ok, cmd_used, resp = self._switch_input_on_socket(sock, candidate)
        if not ok:
            LOG.warning("Fallback %s returned %r; skipping candidate", cmd_used, resp)
            return False, sock

        probe_start = time.monotonic()
        deadline = probe_start + self.cfg.fallback_probe_timeout
        last_state: Optional[TVState] = None

        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.25, remaining))
            try:
                raw_app = self._send_on_socket(sock, "CURRENT_APP")
            except OSError:
                # Reconnect once if TV dropped the socket during input switch
                sock.close()
                sock, host = self._open_socket()
                raw_app = self._send_on_socket(sock, "CURRENT_APP")

            cur = parse_current_app(raw_app, resolved_host=host)
            last_state = cur
            if cur.app != expected_app:
                continue

            if cur.signal is True:
                LOG.info(
                    "Fallback input %s has active signal (%.2fs): raw=%r",
                    candidate,
                    time.monotonic() - probe_start,
                    cur.raw,
                )
                return True, sock

            if cur.hot_plug and cur.hot_plug.lower() == "disconnected" and cur.signal is False:
                LOG.info(
                    "Fallback input %s is disconnected (%.2fs): raw=%r",
                    candidate,
                    time.monotonic() - probe_start,
                    cur.raw,
                )
                return False, sock

        LOG.info(
            "Fallback input %s has no active signal after %.2fs (last=%r)",
            candidate,
            time.monotonic() - probe_start,
            last_state.raw if last_state else "",
        )
        return False, sock

    def safe_power_off(self, dry_run: bool = False) -> bool:
        """
        Query CURRENT_APP and power off the TV if configured safety conditions are met.
        If `switch_to_active_fallback_on_poweroff` is enabled, probes fallback inputs
        (e.g. HDMI1) first: if a fallback input has an active signal, stays on that
        input instead of powering off the TV.
        Returns True if TV was powered off (or would be in dry_run), False otherwise.
        """
        t0 = time.monotonic()
        try:
            sock, host = self._open_socket()
        except OSError as exc:
            LOG.info("Skip power off: cannot reach TV (%s)", exc)
            return False

        try:
            raw_app = self._send_on_socket(sock, "CURRENT_APP")
            state = parse_current_app(raw_app, resolved_host=host)
            ok, reason = self.should_power_off(state)
            if not ok:
                LOG.info(
                    "Skip power off [%s] (%.1fms): %s | raw=%r",
                    host,
                    (time.monotonic() - t0) * 1000,
                    reason,
                    state.raw,
                )
                return False

            candidates = self.fallback_candidates_for_state(state)
            if dry_run:
                if candidates:
                    LOG.info(
                        "[DRY-RUN] Would probe fallback input(s) [%s] for active signal; "
                        "if none active, send POWER off to %s (%.1fms): %s | raw=%r",
                        ",".join(candidates),
                        host,
                        (time.monotonic() - t0) * 1000,
                        reason,
                        state.raw,
                    )
                else:
                    LOG.info(
                        "[DRY-RUN] Would send POWER off to %s (%.1fms): %s | raw=%r",
                        host,
                        (time.monotonic() - t0) * 1000,
                        reason,
                        state.raw,
                    )
                return True

            for candidate in candidates:
                has_signal, sock = self._probe_fallback_input(sock, host, candidate)
                if has_signal:
                    LOG.info(
                        "Keeping TV [%s] ON on fallback input %s instead of powering off (total %.1fms)",
                        host,
                        candidate,
                        (time.monotonic() - t0) * 1000,
                    )
                    return False

            resp = self._send_on_socket(sock, "POWER off")
            elapsed_ms = (time.monotonic() - t0) * 1000
            if resp.strip() != "OK":
                LOG.warning("POWER off returned %r (%.1fms)", resp, elapsed_ms)
                return False
            LOG.info(
                "Powered off TV [%s] (%.1fms): %s | raw=%r",
                host,
                elapsed_ms,
                reason,
                state.raw,
            )
            return True
        except LGTVError as exc:
            LOG.error("LG protocol error during safe_power_off: %s", exc)
            return False
        except OSError as exc:
            LOG.error("Socket error during safe_power_off: %s", exc)
            return False
        finally:
            sock.close()

    def set_input(self, input_name: str, dry_run: bool = False) -> bool:
        target = input_name.strip().lower()
        if target not in VALID_INPUTS:
            raise ValueError(
                f"Invalid input {target!r}; valid choices: {', '.join(VALID_INPUTS)}"
            )
        if dry_run:
            LOG.info(
                "[DRY-RUN] Would switch TV input to %s via %s",
                target,
                self._switch_commands_for_input(target)[0],
            )
            return True

        sock, host = self._open_socket()
        try:
            ok, cmd_used, resp = self._switch_input_on_socket(sock, target)
            if not ok:
                LOG.error("%s returned %r", cmd_used, resp)
                return False
            LOG.info("Switched TV [%s] input to %s (%s)", host, target, cmd_used)
            return True
        finally:
            sock.close()

    def toggle_input(
        self,
        inputs: Optional[tuple[str, ...]] = None,
        dry_run: bool = False,
    ) -> bool:
        """
        Query CURRENT_APP and switch to the next input in `inputs` over ONE TCP connection.
        """
        cycle = inputs if inputs else self.cfg.toggle_inputs
        if len(cycle) < 2:
            raise ValueError(
                "toggle-input requires at least 2 inputs (set tv.toggle_inputs in config or pass CLI args)"
            )

        t0 = time.monotonic()
        try:
            sock, host = self._open_socket()
        except OSError as exc:
            LOG.error("Cannot reach TV to toggle input: %s", exc)
            return False

        try:
            raw_app = self._send_on_socket(sock, "CURRENT_APP")
            state = parse_current_app(raw_app, resolved_host=host)
            if not state.power_on:
                LOG.warning("TV [%s] is in standby/off; cannot toggle input", host)
                return False

            next_input = choose_next_toggle_input(state.app, cycle)
            if dry_run:
                LOG.info(
                    "[DRY-RUN] Would toggle TV [%s] input: %s -> %s via %s (cycle=%s, %.1fms)",
                    host,
                    state.app,
                    next_input,
                    self._switch_commands_for_input(next_input)[0],
                    ",".join(cycle),
                    (time.monotonic() - t0) * 1000,
                )
                return True

            ok, cmd_used, resp = self._switch_input_on_socket(sock, next_input)
            elapsed_ms = (time.monotonic() - t0) * 1000
            if not ok:
                LOG.error("%s returned %r (%.1fms)", cmd_used, resp, elapsed_ms)
                return False
            LOG.info(
                "Toggled TV [%s] input: %s -> %s via %s (%.1fms)",
                host,
                state.app,
                next_input,
                cmd_used,
                elapsed_ms,
            )
            return True
        except LGTVError as exc:
            LOG.error("LG protocol error during toggle_input: %s", exc)
            return False
        except OSError as exc:
            LOG.error("Socket error during toggle_input: %s", exc)
            return False
        finally:
            sock.close()

    def wait_for_network(self) -> bool:
        """
        Wait until the LAN interface is truly forwarding packets (not just IP assigned):
        1. Non-loopback IPv4 route exists for the TV subnet;
        2. Outgoing NIC reports carrier=1 and operstate=up;
        3. Either the TV port or the LAN default gateway actively responds.
        """
        t0 = time.monotonic()
        deadline = t0 + self.cfg.network_wait_timeout
        while time.monotonic() < deadline:
            # 1. Confirm local IPv4 route exists
            has_local_ip = False
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.connect((self.cfg.host, self.cfg.port))
                local_ip = sock.getsockname()[0]
                has_local_ip = bool(local_ip and not local_ip.startswith("127."))
            except OSError:
                has_local_ip = False
            finally:
                sock.close()

            if not has_local_ip:
                time.sleep(0.4)
                continue

            # 2. Confirm NIC carrier/operstate and live LAN forwarding
            iface, gateway = get_default_route_info()
            if iface and not is_interface_link_up(iface):
                time.sleep(0.4)
                continue

            # Short-circuit if TV itself already accepts TCP
            try:
                probe_sock = socket.create_connection((self.cfg.host, self.cfg.port), timeout=0.5)
                probe_sock.close()
                LOG.info(
                    "LAN ready via %s (TV directly reachable after %.1fs)",
                    iface or "unknown",
                    time.monotonic() - t0,
                )
                return True
            except OSError:
                pass

            if gateway and is_gateway_reachable(gateway):
                LOG.info(
                    "LAN ready via %s (gateway %s reachable after %.1fs)",
                    iface or "unknown",
                    gateway,
                    time.monotonic() - t0,
                )
                return True

            if not gateway:
                # Isolated LAN without a default gateway: link is up + IPv4 assigned
                LOG.info(
                    "LAN ready via %s (no default gateway; link up after %.1fs)",
                    iface or "unknown",
                    time.monotonic() - t0,
                )
                return True

            time.sleep(0.4)
        return False

    def wake_and_switch(self, wait_network: bool = False, dry_run: bool = False) -> bool:
        """
        Ensure TV is awake.
        - If TV is already ON: leave it untouched (per switch_input_only_when_woken).
        - If TV is OFF: wake via WoL, wait for TV boot, then switch input to target_input.
        """
        if wait_network:
            if not self.wait_for_network():
                LOG.warning(
                    "LAN not confirmed ready after %.1fs; aborting wake to avoid misdetecting TV state",
                    self.cfg.network_wait_timeout,
                )
                return False

        # Probe TV state (with 1 brief retry in case fresh ARP resolution takes a moment)
        state = TVState(reachable=False, power_on=False, resolved_host=self.cfg.host)
        for attempt in range(2):
            try:
                state = self.get_state(connect_timeout=self.cfg.connect_timeout)
            except LGTVError as exc:
                LOG.error("Failed to query TV state before wake: %s", exc)
                return False
            if state.reachable:
                break
            if attempt == 0:
                time.sleep(0.5)

        if state.power_on:
            if state.app == self.cfg.target_app:
                LOG.info(
                    "TV is already ON [%s] on target input (%s, signal=%s)",
                    state.resolved_host,
                    self.cfg.target_input,
                    state.signal,
                )
                return True

            if self.cfg.switch_input_on_no_signal_when_wake and state.signal is False:
                LOG.info(
                    "TV is ON [%s] on %s with no signal (Signal=No); switching to %s",
                    state.resolved_host,
                    state.app,
                    self.cfg.target_input,
                )
                return self._switch_to_target_input(dry_run=dry_run)

            if not self.cfg.switch_input_only_when_woken:
                LOG.info(
                    "TV is already ON [%s] (app=%s); switching to %s per config",
                    state.resolved_host,
                    state.app,
                    self.cfg.target_input,
                )
                return self._switch_to_target_input(dry_run=dry_run)

            LOG.info(
                "TV is already ON [%s] (app=%s, signal=%s); leaving current input untouched",
                state.resolved_host,
                state.app,
                state.signal,
            )
            return True

        if dry_run:
            LOG.info(
                "[DRY-RUN] TV appears OFF; would send WoL to %s via %s and switch to %s",
                self.cfg.mac,
                self.cfg.wol_broadcast,
                self.cfg.target_input,
            )
            return True

        LOG.info(
            "TV appears OFF; sending Wake-on-LAN to %s (broadcast=%s)",
            self.cfg.mac,
            self.cfg.wol_broadcast,
        )
        self.send_wol(count=3, interval=0.3)

        deadline = time.monotonic() + self.cfg.wake_timeout
        resent_wol = False
        woke_state: Optional[TVState] = None

        while time.monotonic() < deadline:
            time.sleep(1.0)
            try:
                cur = self.get_state(connect_timeout=1.0)
            except LGTVError as exc:
                LOG.debug("Transient error while waiting for TV boot: %s", exc)
                cur = TVState(reachable=False, power_on=False)

            if cur.power_on:
                woke_state = cur
                break

            if not resent_wol and (deadline - time.monotonic()) < (self.cfg.wake_timeout * 0.6):
                LOG.info("TV not awake yet; sending second Wake-on-LAN burst")
                self.send_wol(count=2, interval=0.3)
                resent_wol = True

        if woke_state is None:
            LOG.error("TV did not come online within %.1fs after Wake-on-LAN", self.cfg.wake_timeout)
            return False

        LOG.info(
            "TV woke up [%s] (app=%s, signal=%s)",
            woke_state.resolved_host,
            woke_state.app,
            woke_state.signal,
        )

        if woke_state.app == self.cfg.target_app:
            LOG.info("TV is already on target input (%s)", self.cfg.target_input)
            return True

        return self._switch_to_target_input(dry_run=False)

    def _switch_to_target_input(self, dry_run: bool = False) -> bool:
        if dry_run:
            LOG.info(
                "[DRY-RUN] Would switch TV input to %s via %s",
                self.cfg.target_input,
                self._switch_commands_for_input(self.cfg.target_input)[0],
            )
            return True

        for attempt in range(1, self.cfg.input_switch_retries + 1):
            try:
                sock, host = self._open_socket()
                try:
                    ok, cmd_used, resp = self._switch_input_on_socket(sock, self.cfg.target_input)
                finally:
                    sock.close()
                if ok:
                    LOG.info(
                        "Switched TV [%s] input to %s (%s)",
                        host,
                        self.cfg.target_input,
                        cmd_used,
                    )
                    return True
                LOG.warning(
                    "Attempt %d/%d: %s returned %r",
                    attempt,
                    self.cfg.input_switch_retries,
                    cmd_used,
                    resp,
                )
            except (OSError, LGTVError) as exc:
                LOG.warning(
                    "Attempt %d/%d: switch to %s failed: %s",
                    attempt,
                    self.cfg.input_switch_retries,
                    self.cfg.target_input,
                    exc,
                )
            if attempt < self.cfg.input_switch_retries:
                time.sleep(self.cfg.input_switch_retry_delay)

        LOG.error("Failed to switch TV input to %s after retries", self.cfg.target_input)
        return False


def detect_shutdown_action() -> str:
    """
    Inspect systemd's active job queue to distinguish poweroff/halt vs reboot vs manual stop.
    Returns one of: 'poweroff', 'reboot', 'manual'.
    """
    try:
        proc = subprocess.run(
            ["systemctl", "list-jobs", "--no-legend", "--no-pager"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        LOG.warning("Failed to query systemd jobs: %s", exc)
        return "manual"

    starting_units: set[str] = set()
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[2] == "start":
            starting_units.add(parts[1])

    if starting_units & {"reboot.target", "kexec.target"}:
        return "reboot"
    if starting_units & {"poweroff.target", "halt.target"}:
        return "poweroff"
    return "manual"


def run_daemon(client: LGTVClient, boot_wake: bool = True) -> int:
    """
    Resident daemon holding a systemd-logind sleep delay inhibitor so TV power-off
    runs BEFORE sleep.target and BEFORE NetworkManager finishes suspending the NIC.
    """
    import gi

    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib

    bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
    inhibitor_fd: Optional[int] = None
    fd_lock = threading.Lock()
    wake_lock = threading.Lock()

    def acquire_inhibitor() -> None:
        nonlocal inhibitor_fd
        with fd_lock:
            if inhibitor_fd is not None:
                return
            try:
                res, fd_list = bus.call_with_unix_fd_list_sync(
                    "org.freedesktop.login1",
                    "/org/freedesktop/login1",
                    "org.freedesktop.login1.Manager",
                    "Inhibit",
                    GLib.Variant(
                        "(ssss)",
                        (
                            "sleep",
                            "LG TV Auto Control",
                            "Check TV state and power off before sleep",
                            "delay",
                        ),
                    ),
                    GLib.VariantType("(h)"),
                    Gio.DBusCallFlags.NONE,
                    5000,
                    None,
                    None,
                )
                handle_idx = res.unpack()[0]
                inhibitor_fd = fd_list.steal_fds()[handle_idx]
                LOG.info("Acquired systemd-logind sleep delay inhibitor (fd=%d)", inhibitor_fd)
            except Exception as exc:
                LOG.error("Failed to acquire sleep delay inhibitor: %s", exc)

    def release_inhibitor() -> None:
        nonlocal inhibitor_fd
        with fd_lock:
            if inhibitor_fd is not None:
                try:
                    os.close(inhibitor_fd)
                except OSError:
                    pass
                LOG.info("Released systemd-logind sleep delay inhibitor (fd=%d)", inhibitor_fd)
                inhibitor_fd = None

    def run_wake_async(reason: str) -> None:
        def _worker() -> None:
            if not wake_lock.acquire(blocking=False):
                LOG.info("Wake task already in progress; skipping duplicate (%s)", reason)
                return
            try:
                LOG.info("Running wake flow (%s)", reason)
                client.wake_and_switch(wait_network=True, dry_run=False)
            except Exception as exc:
                LOG.exception("Unhandled error in wake flow (%s): %s", reason, exc)
            finally:
                wake_lock.release()

        threading.Thread(target=_worker, name=f"wake-{reason}", daemon=True).start()

    def on_prepare_for_sleep(_conn, _sender, _path, _iface, _signal, params) -> None:
        going_to_sleep = bool(params.unpack()[0])
        if going_to_sleep:
            LOG.info("Received PrepareForSleep(true); checking TV before suspend/hibernate")
            try:
                client.safe_power_off(dry_run=False)
            except Exception as exc:
                LOG.exception("Unhandled error during pre-sleep power off: %s", exc)
            finally:
                release_inhibitor()
        else:
            LOG.info("Received PrepareForSleep(false); system resumed")
            acquire_inhibitor()
            run_wake_async("resume")

    sub_id = bus.signal_subscribe(
        "org.freedesktop.login1",
        "org.freedesktop.login1.Manager",
        "PrepareForSleep",
        "/org/freedesktop/login1",
        None,
        Gio.DBusSignalFlags.NONE,
        on_prepare_for_sleep,
    )

    acquire_inhibitor()

    if boot_wake:
        run_wake_async("boot")

    loop = GLib.MainLoop()

    def _stop_handler(signum, _frame) -> None:
        LOG.info("Received signal %d; shutting down daemon", signum)
        GLib.idle_add(loop.quit)

    signal.signal(signal.SIGTERM, _stop_handler)
    signal.signal(signal.SIGINT, _stop_handler)

    try:
        LOG.info("LG TV Auto Control daemon running")
        loop.run()
    finally:
        bus.signal_unsubscribe(sub_id)
        release_inhibitor()
    return 0


def cmd_status(client: LGTVClient) -> int:
    try:
        state = client.get_state()
    except LGTVError as exc:
        LOG.error("Error querying TV: %s", exc)
        return 1

    print(f"Host configured : {client.cfg.host}")
    print(f"Host resolved   : {state.resolved_host}")
    print(f"MAC             : {client.cfg.mac}")
    print(f"Target input    : {client.cfg.target_input} ({client.cfg.target_app})")
    print(f"Toggle cycle    : {' <-> '.join(client.cfg.toggle_inputs)}")
    fb_label = ", ".join(client.cfg.fallback_inputs) if client.cfg.fallback_inputs else "(none)"
    print(
        f"Fallback inputs : {fb_label} "
        f"(switch_on_poweroff={client.cfg.switch_to_active_fallback_on_poweroff})"
    )
    print(f"Reachable       : {state.reachable}")
    print(f"Power ON        : {state.power_on}")
    if state.power_on:
        print(f"APP             : {state.app}")
        print(f"Hot plug        : {state.hot_plug}")
        print(f"Signal          : {state.signal}")
        print(f"HDCP            : {state.hdcp} (Status: {state.hdcp_status})")
        try:
            vol = client.get_volume()
            print(f"Volume          : {vol}")
        except (OSError, LGTVError):
            pass
    should_off, reason = client.should_power_off(state)
    print(f"Safe to poweroff: {should_off} ({reason})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="lgtv-auto",
        description="LG webOS TV automation for boot/shutdown/sleep/wake and input hotkeys",
    )
    p.add_argument(
        "-c",
        "--config",
        default=DEFAULT_CONFIG_PATH,
        help=f"Path to INI config file (default: {DEFAULT_CONFIG_PATH})",
    )
    p.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")

    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="Inspect TV status and safe-poweroff decision")

    p_off = sub.add_parser(
        "safe-off",
        help="Power off TV only if current output is target HDMI or no signal",
    )
    p_off.add_argument("--dry-run", action="store_true", help="Evaluate only, do not send POWER off")

    p_wake = sub.add_parser(
        "wake",
        help="Wake TV via WoL if off and switch to target input; leave alone if already on",
    )
    p_wake.add_argument(
        "--wait-network",
        action="store_true",
        help="Wait for LAN route before probing/waking",
    )
    p_wake.add_argument("--dry-run", action="store_true", help="Evaluate only, do not send WoL/input")

    p_input = sub.add_parser("input", help="Switch TV to a specific input source")
    p_input.add_argument("source", choices=VALID_INPUTS, help="Target input source (e.g. hdmi1, hdmi3)")
    p_input.add_argument("--dry-run", action="store_true", help="Evaluate only, do not switch input")

    p_toggle = sub.add_parser(
        "toggle-input",
        help="Toggle TV input across configured tv.toggle_inputs (or optional CLI input list)",
    )
    p_toggle.add_argument(
        "inputs",
        nargs="*",
        choices=VALID_INPUTS,
        help="Optional override input cycle (e.g. hdmi3 hdmi1); defaults to tv.toggle_inputs in config",
    )
    p_toggle.add_argument("--dry-run", action="store_true", help="Evaluate only, do not switch input")

    p_shut = sub.add_parser(
        "shutdown-hook",
        help="Systemd ExecStop hook: runs safe-off only on poweroff/halt (skips reboot/manual stop)",
    )
    p_shut.add_argument("--dry-run", action="store_true", help="Evaluate only, do not send POWER off")

    p_daemon = sub.add_parser(
        "daemon",
        help="Run resident daemon for boot wake and systemd-logind sleep/resume hooks",
    )
    p_daemon.add_argument(
        "--no-boot-wake",
        action="store_true",
        help="Do not trigger wake check immediately on daemon startup",
    )
    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )

    try:
        cfg = Config.load(args.config)
    except Exception as exc:
        LOG.error("Configuration error: %s", exc)
        return 2

    client = LGTVClient(cfg)

    if args.command == "status":
        return cmd_status(client)

    if args.command == "safe-off":
        client.safe_power_off(dry_run=args.dry_run)
        return 0

    if args.command == "wake":
        ok = client.wake_and_switch(wait_network=args.wait_network, dry_run=args.dry_run)
        return 0 if ok else 1

    if args.command == "input":
        ok = client.set_input(args.source, dry_run=args.dry_run)
        return 0 if ok else 1

    if args.command == "toggle-input":
        override = tuple(args.inputs) if args.inputs else None
        try:
            ok = client.toggle_input(inputs=override, dry_run=args.dry_run)
        except ValueError as exc:
            LOG.error("%s", exc)
            return 2
        return 0 if ok else 1

    if args.command == "shutdown-hook":
        action = detect_shutdown_action()
        LOG.info("shutdown-hook detected action=%s", action)
        if action == "reboot" and cfg.skip_poweroff_on_reboot:
            LOG.info("System is rebooting; skipping TV power off")
            return 0
        if action == "manual":
            LOG.info("Service stopped manually (not poweroff/halt); skipping TV power off")
            return 0
        client.safe_power_off(dry_run=args.dry_run)
        return 0

    if args.command == "daemon":
        return run_daemon(client, boot_wake=not args.no_boot_wake)

    return 2


if __name__ == "__main__":
    sys.exit(main())
