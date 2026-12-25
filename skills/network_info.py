"""Network information — IP, wifi, connectivity"""
SKILL_NAME = "network_info"
SKILL_TRIGGERS = ["my ip", "ip address", "wifi", "network info", "internet speed",
                  "am i online", "what network"]
SKILL_DESCRIPTION = "Show network info, IP address, wifi status"
SKILL_MCP_EXPOSE = True

import socket
import subprocess
import requests

import codec_portable


def _first_ipv4() -> str:
    """Return the first non-loopback IPv4 from en0..en9."""
    for i in range(10):
        iface = f"en{i}"
        try:
            r = subprocess.run(["ipconfig", "getifaddr", iface],
                               capture_output=True, text=True, timeout=3)
            ip = r.stdout.strip()
            if ip and not ip.startswith("127."):
                return f"{ip} ({iface})"
        except Exception:
            continue
    return ""


def _wifi_info() -> str:
    """Try to get current Wi-Fi SSID — iterate interfaces, skip ethernet errors."""
    for i in range(10):
        iface = f"en{i}"
        try:
            r = subprocess.run(["networksetup", "-getairportnetwork", iface],
                               capture_output=True, text=True, timeout=3)
            out = (r.stdout or "").strip()
            if out and "not a Wi-Fi" not in out and "not associated" not in out.lower():
                return out.replace("Current Wi-Fi Network: ", f"[{iface}] ")
        except Exception:
            continue
    return "WiFi: not connected (wired/ethernet only)"


def _own_ipv4() -> str:
    """This computer's address on its network. A UDP socket only asks which way it would go: nothing is sent."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # an address kept for examples (RFC 5737)
            return s.getsockname()[0]
    except OSError:
        return ""


def _wifi_on_windows() -> str:
    import codec_win
    name = codec_win.wifi_name()
    return f"WiFi: {name}" if name else ("WiFi: no name (not connected, or location access is off in "
                                          "Windows' privacy settings)")


def run(task, app="", ctx=""):
    info = []
    ip = _own_ipv4() if codec_portable.WINDOWS else _first_ipv4()
    if ip:
        info.append(f"Local IP: {ip}")
    try:
        r = requests.get("https://api.ipify.org", timeout=5)
        info.append(f"Public IP: {r.text}")
    except Exception:
        info.append("Public IP: offline")
    info.append(_wifi_on_windows() if codec_portable.WINDOWS else _wifi_info())

    # The Wi-Fi name and the ipify reply are outside text: the result is only
    # returned, never put in a Terminal or AppleScript command (S-01). The old
    # Terminal window never opened (its script did not compile).
    return "\n".join(info) if info else "Could not get network info"
