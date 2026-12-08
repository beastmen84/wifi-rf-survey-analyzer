"""Wi-Fi scan backends and normalization of observed networks."""

import re
import os
import unicodedata
import subprocess
import sys
import time
from collections import Counter
from statistics import median

from app_core.logging import log_event, log_exception
from app_core.constants import SCAN_DETAIL_FIELDNAMES, WIFI_SCAN_ATTEMPTS, WIFI_SCAN_DELAY_SECONDS, WIFI_SCAN_PROFILES
from wifi.signal import dbm_to_percent, percent_to_dbm
from wifi.band import get_row_band, infer_band_from_channel, infer_band_from_frequency_mhz, normalize_band, normalize_frequency_mhz
from wifi.evidence import PROVENANCE_FIELDS, integer, observation_key, ssid_text, valid_signal, fresh_observation
from wifi.native_scan import scan_and_wait, read_bss_list, filetime_now
from wifi.adapters import adapter_identity

NETSH_SCAN_TIMEOUT_SECONDS = 15


class WifiScanError(RuntimeError):
    def __init__(self, message_key):
        self.message_key = message_key
        super().__init__(message_key)


class WifiScanCancelled(RuntimeError):
    """A discarded acquisition; never trigger a backend fallback."""


def check_scan_cancelled(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise WifiScanCancelled()


class ScanBatch(list):
    """List-compatible result, carrying the outcome independently of BSS rows."""
    def __init__(self, rows=(), capture=None):
        super().__init__(rows)
        self.capture = capture or {}


def netsh_command(*arguments):
    root = os.environ.get("SystemRoot", r"C:\Windows")
    executable = os.path.join(root, "System32", "netsh.exe") if sys.platform.startswith("win") else "netsh"
    return [executable, "wlan", "show", *arguments]


def netsh_field(line):
    """Normalize field labels, never the SSID value (EN/IT/FR/ES)."""
    match = re.match(r"^([^:]+?)\s*:\s*(.*)$", line.strip())
    if not match:
        return "", ""
    key = "".join(c for c in unicodedata.normalize("NFKD", match[1].lower())
                  if not unicodedata.combining(c))
    key = re.sub(r"\s+", " ", key).strip()
    labels = {
        "nome": "name", "nom": "name", "nombre": "name",
        "stato": "state", "etat": "state", "estado": "state",
        "segnale": "signal", "senal": "signal",
        "canale": "channel", "canal": "channel",
        "banda": "band", "bande": "band",
        "frequenza": "frequency", "frequence": "frequency", "frecuencia": "frequency",
        "tipo frequenza radio": "radio type", "tipo di radio": "radio type",
        "type de radio": "radio type", "tipo de radio": "radio type",
        "autenticazione": "authentication", "authentification": "authentication",
        "autenticacion": "authentication",
        "crittografia": "encryption", "chiffrement": "encryption", "cifrado": "encryption",
    }
    key = labels.get(key, key)
    if key == "ssid":
        # Netsh uses one separating space after ':'; further spaces are identity.
        value = line.lstrip().split(":", 1)[1]
        return key, value[1:] if value.startswith(" ") else value
    return key, match[2].strip()


def decode_netsh_output(output):
    if isinstance(output, str):
        return output
    output = output or b""
    if output.startswith((b"\xff\xfe", b"\xfe\xff")):
        return output.decode("utf-16", errors="replace")
    try:
        return output.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Console applications on Windows commonly return the OEM code page.
        return output.decode("oem" if sys.platform.startswith("win") else "cp850", errors="replace")


def scan_wifi(backend="auto", show_errors=True, adapter_id=None, progress=None, cancel_event=None, *,
              attempts=WIFI_SCAN_ATTEMPTS):
    check_scan_cancelled(cancel_event)
    # A pinned receiver requires a native scan. Netsh cannot prove that the
    # snapshot came from the requested GUID, so it must never be a fallback.
    if adapter_id:
        if backend == "netsh":
            raise WifiScanError("capture_adapter_native_required")
        return scan_wifi_lswifi(show_errors=show_errors, adapter_id=adapter_id, progress=progress,
                               cancel_event=cancel_event, attempts=attempts), "lswifi"
    if backend == "lswifi":
        return scan_wifi_lswifi(show_errors=show_errors, progress=progress, cancel_event=cancel_event,
                               attempts=attempts), "lswifi"

    if backend == "netsh":
        return scan_wifi_netsh(show_errors=show_errors), "netsh"

    try:
        networks = scan_wifi_lswifi(show_errors=False, progress=progress, cancel_event=cancel_event, attempts=attempts)
        return networks, "lswifi"
    except WifiScanError:
        check_scan_cancelled(cancel_event)
        return scan_wifi_netsh(show_errors=show_errors), "netsh fallback"


def get_connected_ssid():
    return get_connected_ssid_lswifi() or get_connected_ssid_netsh()


def get_connected_network():
    return get_connected_network_lswifi() or get_connected_network_netsh() or {}


def get_connected_ssid_lswifi():
    connected = get_connected_network_lswifi()
    return connected.get("ssid", "") if connected else None


def get_connected_network_lswifi():
    try:
        from lswifi import wlanapi as lswifi_wlanapi

        interfaces = lswifi_wlanapi.WLAN.get_wireless_interfaces()
        for _interface_index, interface in interfaces.items():
            connected = get_lswifi_connected_network(lswifi_wlanapi, interface)
            if connected.get("ssid"):
                return connected
    except Exception:
        return None

    return None


def decode_lswifi_ssid(value):
    value = lswifi_value(value, "")
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            # This label is longer than the 32-byte SSID limit and cannot collide
            # with a real network name. The original bytes are stored separately.
            value = "<Non-UTF8 SSID; original bytes (hex): " + value.hex() + ">"
    return ssid_text(value)


def get_connected_ssid_netsh():
    connected = get_connected_network_netsh()
    return connected.get("ssid", "") if connected else None


def get_connected_network_netsh():
    try:
        result = subprocess.run(
            netsh_command("interfaces"),
            capture_output=True,
            timeout=5,
            **hidden_subprocess_kwargs(),
        )

        return parse_netsh_interfaces_output(result.stdout) if getattr(result, "returncode", 0) == 0 else {}

    except Exception:
        return None

    return None


def parse_netsh_interfaces_output(output):
    interfaces = []
    fields = {}

    for line in decode_netsh_output(output).splitlines():
        key, value = netsh_field(line)
        if key == "name" and fields:
            interfaces.append(fields)
            fields = {}
        if key:
            fields[key] = value
    interfaces.append(fields)
    for fields in interfaces:
        connected = parse_netsh_interface_fields(fields)
        if connected:
            return connected
    return {}


def parse_netsh_interface_fields(fields):
    state = fields.get("state", "")
    if state and state.casefold() not in {"connected", "connesso", "connessa", "connecté", "connecte", "conectado"}:
        return {}

    ssid = ssid_text(fields.get("ssid", ""))
    bssid = clean_bssid_text(fields.get("ap bssid") or fields.get("bssid"))
    if not ssid and not bssid:
        return {}

    return {
        "ssid": ssid,
        "bssid": bssid,
        "channel": clean_scan_text(fields.get("channel", "")),
        "band": normalize_band(fields.get("band", "")),
        "radio": clean_scan_text(fields.get("radio type", "")),
        "signal_percent": parse_percent(fields.get("signal", "")),
        "signal_dbm": parse_netsh_rssi(fields.get("rssi", "")),
        "backend": "netsh",
    }


def hidden_subprocess_kwargs():
    if not sys.platform.startswith("win") or not hasattr(subprocess, "STARTUPINFO"):
        return {}

    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
    kwargs = {"startupinfo": startupinfo}
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if creationflags:
        kwargs["creationflags"] = creationflags
    return kwargs


def scan_wifi_netsh(show_errors=True):
    try:
        log_event("scan_wifi_netsh start", logger_name="wifi_scanner")
        scans = []

        # netsh exposes a snapshot without BSS host timestamps. Repeated polling
        # cannot establish independent measurements, so acquire one honest snapshot.
        for attempt in range(1):
            result = subprocess.run(
                netsh_command("networks", "mode=bssid"),
                capture_output=True,
                timeout=NETSH_SCAN_TIMEOUT_SECONDS,
                **hidden_subprocess_kwargs(),
            )
            if getattr(result, "returncode", 0) != 0:
                raise WifiScanError("wifi_scan_failed")
            connected = get_connected_network_netsh()
            networks = mark_connected_networks(parse_netsh_output(result.stdout), connected)
            scans.extend(annotate_raw_scan_samples(networks, attempt + 1, "netsh"))


        for sample in scans:
            sample.update(freshness="unknown", signal_kind="estimated", adapter_id="")
        networks = merge_wifi_scans(scans, 1)
        if not networks:
            raise WifiScanError("wifi_scan_failed")  # A cached empty snapshot proves no absence.
        log_event(
            f"scan_wifi_netsh done networks={len(networks)} raw_samples={len(scans)}",
            logger_name="wifi_scanner",
        )
        return ScanBatch(networks, {"status": "unverified", "backend": "netsh",
                                   "freshness": "unknown", "attempts": 1})

    except subprocess.TimeoutExpired as exc:
        log_exception("scan_wifi_netsh timed out", exc, logger_name="wifi_scanner")
        raise WifiScanError("wifi_scan_timeout") from exc
    except Exception as e:
        log_exception("scan_wifi_netsh failed", e, logger_name="wifi_scanner")
        report_scan_error(show_errors, "Errore scan Wi-Fi", e)
        if isinstance(e, WifiScanError):
            raise
        raise WifiScanError("wifi_scan_failed") from e


def scan_wifi_lswifi(show_errors=True, adapter_id=None, progress=None, cancel_event=None, *, attempts=WIFI_SCAN_ATTEMPTS):
    if type(attempts) is not int or attempts not in WIFI_SCAN_PROFILES.values():
        raise ValueError("Unsupported Wi-Fi scan count")
    pinned_receiver = bool(adapter_id)
    try:
        log_event(f"scan_wifi_lswifi start attempts={attempts}", logger_name="wifi_scanner")
        from lswifi import wlanapi as lswifi_wlanapi

        scans = []
        interfaces = lswifi_wlanapi.WLAN.get_wireless_interfaces()
        if adapter_id:
            interface = next((item for item in interfaces.values()
                              if adapter_identity(item.guid) == adapter_identity(adapter_id)), None)
            if interface is None:
                raise WifiScanError("capture_adapter_unavailable")
            if getattr(interface, "state_string", "") == "not_ready":
                raise WifiScanError("capture_adapter_unavailable")
        else:
            if not interfaces:
                raise WifiScanError("wifi_scan_failed")
            # Compatibility for unpinned service callers; the workspace pins
            # a receiver before starting every point capture.
            ranked = sorted(interfaces.values(), key=lambda interface: (
                not bool(get_lswifi_connected_network(lswifi_wlanapi, interface)), str(interface.guid)))
            interface = ranked[0]
        adapter_id = str(interface.guid)
        outcomes, successful_reads, cached_rows, invalid_rows = [], 0, 0, 0
        for attempt in range(attempts):
            check_scan_cancelled(cancel_event)
            if progress:
                progress(dict(stage="scanning", attempt=attempt + 1, total=attempts,
                              completed=attempt, successful_reads=successful_reads,
                              fresh_samples=len({observation_key(row) for row in scans}), cached_excluded=cached_rows))
            outcome = scan_and_wait(lswifi_wlanapi, interface)
            check_scan_cancelled(cancel_event)
            outcome["attempt"] = attempt + 1
            outcomes.append(outcome)
            if outcome["status"] == "complete":
                try:
                    bss_list = read_bss_list(lswifi_wlanapi, interface)
                except Exception:
                    outcome["status"] = "read_failed"
                    bss_list = None
                if bss_list is not None:
                    successful_reads += 1
                connected = get_lswifi_connected_network(lswifi_wlanapi, interface)
                connected_bssids = {connected.get("bssid", "")} if connected.get("bssid") else set()
                observed_at = filetime_now()
                parsed = parse_lswifi_bss_list(bss_list or [], connected_bssids=connected_bssids)
                invalid_rows += len(bss_list or []) - len(parsed)
                for sample in parsed:
                    stamp = integer(sample.get("host_timestamp"))
                    fresh = stamp is not None and outcome["started"] <= stamp <= observed_at
                    sample.update(adapter_id=adapter_id, freshness="fresh" if fresh else "cached",
                        signal_kind="direct", observed_at=observed_at, scan_started_at=outcome["started"],
                        scan_completed_at=outcome["completed"], scan_attempt=attempt + 1, backend="lswifi")
                    if fresh:
                        scans.append(sample)
                    else:
                        cached_rows += 1
            if progress:
                progress(dict(stage="scanning", attempt=attempt + 1, total=attempts,
                              completed=attempt + 1, successful_reads=successful_reads,
                              fresh_samples=len({observation_key(row) for row in scans}), cached_excluded=cached_rows))
            if attempt < attempts - 1:
                if cancel_event is not None:
                    cancel_event.wait(WIFI_SCAN_DELAY_SECONDS)
                else:
                    time.sleep(WIFI_SCAN_DELAY_SECONDS)
        check_scan_cancelled(cancel_event)
        if not successful_reads or (not scans and (cached_rows or invalid_rows)):
            raise WifiScanError("capture_adapter_scan_failed" if pinned_receiver else "wifi_scan_failed")
        if invalid_rows:
            for sample in scans:
                sample["capture_quality"] = "incomplete"
        networks = merge_wifi_scans(scans, attempts)
        log_event(
            f"scan_wifi_lswifi done networks={len(networks)} fresh_samples={len(scans)} cached_excluded={cached_rows}",
            logger_name="wifi_scanner",
        )
        return ScanBatch(networks, {"status": "complete" if successful_reads == attempts else "partial",
            "backend": "lswifi", "adapter_id": adapter_id, "freshness": "fresh",
            "expected_attempts": attempts, "attempts": outcomes, "successful_reads": successful_reads, "cached_excluded": cached_rows,
            "invalid_records": invalid_rows})

    except WifiScanCancelled:
        raise
    except Exception as e:
        log_exception("scan_wifi_lswifi failed", e, logger_name="wifi_scanner")
        report_scan_error(show_errors, "Errore scan Wi-Fi lswifi", e)
        if isinstance(e, WifiScanError):
            raise
        raise WifiScanError("capture_adapter_scan_failed" if pinned_receiver else "wifi_scan_failed") from e


def report_scan_error(show_errors, title, error):
    if show_errors:
        print(f"{title}: {error}", file=sys.stderr)


def annotate_raw_scan_samples(networks, scan_attempt, backend):
    for network in networks:
        network["scan_attempt"] = scan_attempt
        network["backend"] = backend

    return networks


def get_lswifi_connected_bssids(lswifi_wlanapi, interface):
    connected = get_lswifi_connected_network(lswifi_wlanapi, interface)
    normalized = normalize_bssid(connected.get("bssid", ""))
    return {normalized} if normalized else set()


def get_lswifi_connected_network(lswifi_wlanapi, interface):
    try:
        _raw_result, connection = lswifi_wlanapi.WLAN.query_interface(interface, "current_connection")
    except Exception:
        connection = {}

    if not isinstance(connection, dict) or connection.get("isState") != "connected":
        return {}

    association = connection.get("wlanAssociationAttributes") or {}
    bssid = clean_bssid_text(association.get("dot11Bssid"))
    if not bssid:
        try:
            bssid = clean_bssid_text(lswifi_wlanapi.WLAN.get_connected_bssid(interface))
        except Exception:
            bssid = ""

    return {
        "ssid": decode_lswifi_ssid(association.get("dot11Ssid")),
        "bssid": bssid,
        "radio": format_lswifi_radio(association.get("dot11PhyType")) or clean_scan_text(association.get("dot11PhyType")),
        "signal_percent": parse_percent(association.get("wlanSignalQuality")),
        "backend": "lswifi",
    }


def normalize_bssid(value):
    return re.sub(r"[^0-9a-f]", "", str(value or "").lower())


def clean_bssid_text(value):
    if isinstance(value, (bytes, bytearray)):
        return ":".join(f"{byte:02x}" for byte in bytes(value)[:6])

    return clean_scan_text(value)


def parse_percent(value):
    match = re.search(r"-?\d+", str(value or ""))
    if not match:
        return ""

    try:
        return int(match.group(0))
    except ValueError:
        return ""


def parse_netsh_rssi(value):
    match = re.search(r"-?\d+", str(value or ""))
    if not match:
        return ""

    try:
        return float(match.group(0))
    except ValueError:
        return ""


def lswifi_value(value, default=""):
    return getattr(value, "value", value if value is not None else default)


def clean_scan_text(value):
    value = lswifi_value(value, "")
    text = str(value if value is not None else "").strip()

    if text.lower() in {"", "--", "-", "none", "unknown", "n/a", "na"}:
        return ""

    return text


def parse_lswifi_bss_list(bss_list, connected_bssids=None):
    networks = []
    connected_bssids = {
        normalize_bssid(bssid)
        for bssid in (connected_bssids or set())
        if normalize_bssid(bssid)
    }

    for item in bss_list:
        raw_ssid = getattr(item, "ssid_bytes", None)
        ssid = decode_lswifi_ssid(raw_ssid if raw_ssid is not None else getattr(item, "ssid", ""))
        bssid = clean_scan_text(getattr(item, "bssid", ""))

        if not bssid:
            continue

        try:
            signal_dbm = float(lswifi_value(getattr(item, "rssi", None)))
        except (TypeError, ValueError):
            continue
        if not valid_signal(signal_dbm):
            log_event("Rejected BSS with invalid RSSI", logger_name="wifi_scanner")
            continue

        channel = clean_scan_text(getattr(item, "channel_number", ""))
        frequency_mhz = get_lswifi_frequency_mhz(item)
        channel_width_mhz = get_lswifi_channel_width_mhz(item)
        band = get_lswifi_band(item, channel, frequency_mhz)
        radio_status = "valid" if get_row_band(dict(band=band, channel=channel, frequency_mhz=frequency_mhz)) else "invalid"
        radio = format_lswifi_radio(getattr(item, "phy_type", None))
        extra_details = get_lswifi_extra_details(item, frequency_mhz)

        networks.append({
            "ssid": ssid,
            "ssid_hex": raw_ssid.hex() if isinstance(raw_ssid, bytes) else "",
            "bssid": bssid,
            "signal_percent": dbm_to_percent(signal_dbm),
            "signal_dbm": signal_dbm,
            "channel": channel,
            "channel_width_mhz": channel_width_mhz,
            "band": band,
            "radio": radio,
            "radio_status": radio_status,
            "host_timestamp": integer(lswifi_value(getattr(item, "host_timestamp", None))) or "",
            "channel_geometry": "discontiguous" if channel_width_mhz == "80+80" else "",
            "secondary_channel_offset": get_lswifi_secondary_offset(item),
            "is_connected": normalize_bssid(bssid) in connected_bssids,
            **extra_details,
        })

    return networks


def get_lswifi_secondary_offset(item):
    marking = str(lswifi_value(getattr(item, "channel_marking", "")))
    return 1 if marking == "+" else -1 if marking == "-" else ""


def mark_connected_networks(networks, connected):
    connected_bssid = normalize_bssid((connected or {}).get("bssid"))
    if not connected_bssid:
        return networks

    for network in networks:
        if normalize_bssid(network.get("bssid")) == connected_bssid:
            network["is_connected"] = True
        else:
            network.setdefault("is_connected", False)

    return networks


def get_lswifi_channel_width_mhz(item):
    for attribute_name in ("channel_width", "channel_width_mhz", "width", "bandwidth"):
        raw_value = getattr(item, attribute_name, None)
        width = normalize_channel_width_mhz(lswifi_value(raw_value, ""))

        if width:
            return width

    return ""


def get_lswifi_frequency_mhz(item):
    for attribute_name in (
        "frequency_mhz",
        "center_frequency_mhz",
        "channel_frequency",
        "frequency",
        "center_frequency",
        "ch_center_frequency",
        "channel_number",
    ):
        raw_value = getattr(item, attribute_name, None)
        if attribute_name == "channel_number" and not hasattr(raw_value, "frequency"):
            continue

        for value in get_lswifi_frequency_candidates(raw_value):
            frequency = format_frequency_mhz(value)
            if frequency:
                return frequency

    return ""


def get_lswifi_frequency_candidates(value):
    if value is None:
        return []

    candidates = []
    for attribute_name in ("frequency", "value"):
        if hasattr(value, attribute_name):
            candidates.append(getattr(value, attribute_name))

    candidates.append(value)
    return candidates


def format_frequency_mhz(value):
    frequency = normalize_frequency_mhz(value)
    if frequency is None:
        return ""

    if abs(frequency - round(frequency)) < 0.001:
        return str(int(round(frequency)))

    return f"{frequency:.3f}".rstrip("0").rstrip(".")


def get_lswifi_band(item, channel, frequency_mhz=""):
    for attribute_name in ("band", "frequency_band", "wifi_band"):
        band = normalize_band(lswifi_value(getattr(item, attribute_name, ""), ""))
        if band:
            return band

    if frequency_mhz:
        band = infer_band_from_frequency_mhz(frequency_mhz)
        if band:
            return band

    for attribute_name in ("channel_frequency", "frequency_mhz", "frequency", "center_frequency", "center_frequency_mhz"):
        band = infer_band_from_frequency_mhz(lswifi_value(getattr(item, attribute_name, ""), ""))
        if band:
            return band

    return infer_band_from_channel(channel)


def get_lswifi_extra_details(item, frequency_mhz=""):
    return {
        "frequency_mhz": frequency_mhz,
        "security": get_lswifi_text(item, "security"),
        "auth": get_lswifi_text(item, "auth", "authentication"),
        "encryption": get_lswifi_text(item, "encryption", "cipher"),
        "pmf": get_lswifi_text(item, "pmf"),
        "country_code": get_lswifi_text(item, "country_code"),
        "spatial_streams": get_lswifi_text(item, "spatial_streams"),
        "stations": get_lswifi_text(item, "stations"),
        "channel_utilization": get_lswifi_text(item, "utilization", "channel_utilization"),
        "wifi_modes": get_lswifi_list_text(item, "modes"),
        "amendments": get_lswifi_list_text(item, "amendments"),
        "vendor": get_lswifi_vendor(item),
        "model": get_lswifi_model(item),
        "ap_name": get_lswifi_text(item, "apname", "ap_name", "device_name"),
    }


def get_lswifi_text(item, *attribute_names):
    for attribute_name in attribute_names:
        text = clean_scan_text(getattr(item, attribute_name, None))
        if text:
            return text

    return ""


def get_lswifi_list_text(item, attribute_name):
    value = getattr(item, attribute_name, None)
    elements = getattr(value, "elements", None)
    if elements is not None:
        return format_scan_list(elements)

    if isinstance(value, (list, tuple, set)):
        return format_scan_list(value)

    return clean_scan_text(value)


def format_scan_list(values):
    clean_values = sorted({
        str(value).strip()
        for value in values
        if str(value).strip()
    })
    return "/".join(clean_values)


def get_lswifi_vendor(item):
    vendor = get_lswifi_text(item, "vendor", "manufacturer", "oui_vendor", "bssid_vendor")
    if vendor:
        return vendor

    return extract_lswifi_information_element_value(item, "manufacturer")


def get_lswifi_model(item):
    model = get_lswifi_text(item, "model", "model_name", "model_number")
    if model:
        return model

    return (
        extract_lswifi_information_element_value(item, "model name")
        or extract_lswifi_information_element_value(item, "model number")
    )


def extract_lswifi_information_element_value(item, label):
    label_pattern = re.escape(label).replace(r"\ ", r"\s+")
    pattern = re.compile(rf"^\s*{label_pattern}\s*:\s*(.+)$", re.IGNORECASE | re.MULTILINE)

    for information_element in getattr(item, "information_elements", []) or []:
        decoded = clean_scan_text(getattr(information_element, "decoded", ""))
        if not decoded:
            continue

        match = pattern.search(decoded)
        if match:
            return clean_scan_text(match.group(1))

    return ""


def normalize_channel_width_mhz(value):
    text = str(value or "").strip()

    if not text or text == "--":
        return ""

    if "80+80" in text:
        return "80+80"

    match = re.search(r"(20|40|80|160|320)", text)
    if not match:
        return ""

    return int(match.group(1))


def format_lswifi_radio(phy_type):
    amendment = str(getattr(phy_type, "amendment", "") or "").strip()
    name = str(getattr(phy_type, "name", "") or "").strip()

    if amendment:
        return f"802.11{amendment}"

    if "802.11" in name:
        match = re.search(r"802\.11([a-z]+)", name)
        if match:
            return f"802.11{match.group(1)}"

    return name


def merge_wifi_scans(networks, samples_total=1):
    merged_networks = {}

    for network in networks:
        key = (
            ssid_text(network.get("ssid")),
            normalize_merge_text(network.get("bssid")).lower(),
            normalize_merge_text(network.get("channel")),
            get_row_band(network),
            network.get("ssid_hex", ""), network.get("adapter_id", ""),
        )
        merged_networks.setdefault(key, []).append(network)

    aggregated_networks = []

    for samples in merged_networks.values():
        valid_samples = []
        signal_values = []
        observations, attempts = set(), set()
        for sample in samples:
            try:
                signal_dbm = float(sample.get("signal_dbm", ""))
            except (TypeError, ValueError):
                continue
            if not valid_signal(signal_dbm):
                continue
            key = observation_key(sample)
            attempt = integer(sample.get("scan_attempt"))
            if key is not None and key in observations or attempt is not None and attempt in attempts:
                continue
            if key is not None:
                observations.add(key)
            if attempt is not None:
                attempts.add(attempt)
            valid_samples.append((sample, signal_dbm))
            signal_values.append(signal_dbm)

        if not signal_values:
            continue

        signal_median = float(median(signal_values))
        signal_max = max(signal_values)
        signal_min = min(signal_values)
        representative = max(valid_samples, key=lambda item: item[1])[0]
        fresh = [s for s, _ in valid_samples if fresh_observation(s) and observation_key(s)]
        samples_seen = len(fresh)
        scan_confidence = samples_seen / max(1, samples_total) if 0 <= samples_seen <= samples_total else 0.0

        widths = {str(s.get("channel_width_mhz", "")) for s, _ in valid_samples}
        aggregated_networks.append({
            "ssid": representative.get("ssid", ""),
            "bssid": representative.get("bssid", ""),
            "signal_percent": dbm_to_percent(signal_median),
            "signal_dbm": signal_median,
            "signal_median_dbm": signal_median,
            "signal_max_dbm": signal_max,
            "signal_min_dbm": signal_min,
            "signal_samples_dbm": ";".join(format_dbm_sample(value) for value in signal_values),
            "samples_seen": samples_seen,
            "samples_total": samples_total,
            "scan_confidence": round(scan_confidence, 3),
            "channel": representative.get("channel", ""),
            "channel_width_mhz": most_common_non_empty(samples, "channel_width_mhz") if len(widths) == 1 else "",
            "band": get_row_band(representative),
            "radio": most_common_non_empty(samples, "radio"),
            "is_connected": any(bool(sample.get("is_connected")) for sample in samples),
            **{field: most_common_non_empty(samples, field) for field in SCAN_DETAIL_FIELDNAMES},
            **{field: representative.get(field, "") for field in PROVENANCE_FIELDS},
            "radio_status": "valid" if get_row_band(representative) else "invalid",
            "freshness": "fresh" if samples_seen == len(signal_values) and samples_seen else "unknown",
            "raw_samples": samples
        })

    return aggregated_networks


def normalize_merge_text(value):
    return str(value or "").strip()


def most_common_non_empty(samples, key):
    values = [
        str(sample.get(key, "")).strip()
        for sample in samples
        if str(sample.get(key, "")).strip()
    ]

    if not values:
        return ""

    return Counter(values).most_common(1)[0][0]


def most_common_row_band(samples):
    values = []
    for sample in samples:
        band = get_row_band(sample)
        if band:
            values.append(band)

    if not values:
        return ""

    return Counter(values).most_common(1)[0][0]


def format_dbm_sample(value):
    return str(int(value)) if float(value).is_integer() else f"{value:.1f}"


def parse_netsh_output(output):
    networks = []

    current_ssid = None
    current_bssid = None
    current_signal = None
    current_channel = None
    current_radio = None
    current_auth = None
    current_encryption = None
    current_band = ""
    current_frequency = ""

    def append_current_network():
        if current_ssid is not None and current_bssid and current_signal is not None and 0 <= current_signal <= 100:
            security = " / ".join(value for value in (current_auth, current_encryption) if value)
            networks.append({
                "ssid": current_ssid,
                "bssid": current_bssid,
                "signal_percent": current_signal,
                "signal_dbm": percent_to_dbm(current_signal),
                "channel": current_channel,
                "channel_width_mhz": "",
                "band": get_row_band(dict(band=current_band, frequency_mhz=current_frequency, channel=current_channel)),
                "frequency_mhz": current_frequency,
                "radio": current_radio,
                "security": security,
                "auth": current_auth or "",
                "encryption": current_encryption or "",
            })

    for line in decode_netsh_output(output).splitlines():
        line = line.lstrip()
        ssid_match = re.match(r"SSID\s+\d+\s*:(?: )?(.*)$", line)
        if ssid_match:
            append_current_network()
            current_ssid = ssid_match.group(1)
            current_bssid = None
            current_signal = None
            current_channel = None
            current_radio = None
            current_auth = None
            current_encryption = None
            current_band = ""
            current_frequency = ""
            continue

        bssid_match = re.match(r"BSSID\s+\d+\s+:\s+(.*)", line)
        if bssid_match:
            append_current_network()
            current_bssid = bssid_match.group(1).strip()
            current_signal = None
            current_channel = None
            current_radio = None
            current_band = ""
            current_frequency = ""
            continue

        key, value = netsh_field(line)
        if key == "authentication":
            current_auth = value
        elif key == "encryption":
            current_encryption = value
        elif key == "signal":
            signal = parse_percent(value)
            current_signal = signal if signal != "" else None
        elif key == "channel":
            current_channel = value
        elif key == "radio type":
            current_radio = value
        elif key == "band":
            current_band = normalize_band(value)
        elif key in {"frequency", "frequency mhz"}:
            current_frequency = format_frequency_mhz(value)

    append_current_network()

    return networks
