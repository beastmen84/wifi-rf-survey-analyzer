"""Matplotlib drawing helpers shared by static map exports."""

from colorsys import hsv_to_rgb

from matplotlib.lines import Line2D
from math import isfinite

from wifi.band import get_row_band, normalize_band

MAX_REFERENCE_ROWS = 10
MAX_LEGEND_ITEMS = 8
OTHER_AP_COLOR = "#6c757d"
BAND_SORT_ORDER = {"2.4": 0, "5": 1, "6": 2}

CATEGORICAL_PALETTE = [
    "#0072B2",  # blue
    "#D55E00",  # vermillion
    "#009E73",  # green
    "#CC79A7",  # purple
    "#E69F00",  # orange
    "#56B4E9",  # sky blue
    "#882255",  # wine
    "#44AA99",  # teal
    "#AA4499",  # magenta
    "#117733",  # dark green
    "#332288",  # indigo
    "#DDCC77",  # ochre
    "#88CCEE",  # light cyan
    "#CC6677",  # rose
    "#999933",  # olive
    "#661100",  # brown
    "#6699CC",  # steel blue
    "#AA4466",  # raspberry
    "#4477AA",  # muted blue
    "#228833",  # vivid green
    "#EE6677",  # coral
    "#BBBB44",  # yellow green
    "#66CCEE",  # cyan
    "#AA3377",  # fuchsia
]

AP_PALETTE = CATEGORICAL_PALETTE

CHANNEL_SEQUENCE_24 = [1, 6, 11, 2, 3, 4, 5, 7, 8, 9, 10, 12, 13, 14]
CHANNEL_SEQUENCE_5 = [
    36, 40, 44, 48,
    52, 56, 60, 64,
    100, 104, 108, 112,
    116, 120, 124, 128,
    132, 136, 140, 144,
    149, 153, 157, 161,
    165, 169, 173, 177
]
CHANNEL_SEQUENCE_6 = [2] + list(range(1, 234, 4))
CHANNEL_COLOR_SEQUENCE = CHANNEL_SEQUENCE_24 + CHANNEL_SEQUENCE_5 + CHANNEL_SEQUENCE_6


def get_indexed_color(value, palette=CATEGORICAL_PALETTE):
    try:
        index = int(value)
    except (TypeError, ValueError):
        index = sum(ord(char) for char in str(value))

    return palette[index % len(palette)]


def get_channel_color(channel, band):
    try:
        channel_number = int(float(channel))
    except (TypeError, ValueError, OverflowError):
        return "#7f8c8d"

    sequence = get_channel_sequence_for_band(band)
    if channel_number in sequence:
        index = get_channel_palette_offset(band) + sequence.index(channel_number)
        if index < len(CATEGORICAL_PALETTE):
            return CATEGORICAL_PALETTE[index]
        # Extend the palette for higher channels with evenly spaced hues.
        hue = (index * 0.618033988749895) % 1
        rgb = hsv_to_rgb(hue, 0.67, 0.78)
        return "#" + "".join(f"{round(component * 255):02x}" for component in rgb)

    return get_indexed_color(channel_number)


def get_channel_palette_offset(band):
    band = normalize_band(band)
    if band == "5":
        return len(CHANNEL_SEQUENCE_24)
    if band == "6":
        return len(CHANNEL_SEQUENCE_24) + len(CHANNEL_SEQUENCE_5)
    return 0


def get_channel_band_prefix(channel, band=""):
    band = normalize_band(band)
    if band == "2.4":
        return "2.4G"
    if band == "5":
        return "5G"
    if band == "6":
        return "6G"

    try:
        channel_number = int(float(channel))
    except (TypeError, ValueError):
        return ""

    if 1 <= channel_number <= 14:
        return "2.4G"

    if channel_number >= 36:
        return "5G"

    return ""


def get_channel_sequence_for_band(band):
    band = normalize_band(band)
    if band == "2.4":
        return CHANNEL_SEQUENCE_24
    if band == "5":
        return CHANNEL_SEQUENCE_5
    if band == "6":
        return CHANNEL_SEQUENCE_6
    return CHANNEL_COLOR_SEQUENCE


def get_bssid_suffix(bssid):
    parts = str(bssid or "").split(":")
    if len(parts) >= 2:
        return ":".join(parts[-2:])

    text = str(bssid or "")
    return text[-5:] if text else "-"


def get_ap_group_suffix(ap_group):
    parts = str(ap_group or "").split(":")
    if len(parts) >= 2:
        return ":".join(parts[-2:])

    text = str(ap_group or "")
    return text[-5:] if text else "-"


def get_bssid_color_map(bssids):
    return {
        bssid: AP_PALETTE[index % len(AP_PALETTE)]
        for index, bssid in enumerate(sorted(bssids))
    }


def get_limited_bssid_color_map(dominant_df, limit=MAX_LEGEND_ITEMS):
    counts = dominant_df["dominant_ap_group"].value_counts()
    primary_groups = list(counts.head(limit).index)
    color_map = {
        ap_group: AP_PALETTE[index % len(AP_PALETTE)]
        for index, ap_group in enumerate(primary_groups)
    }

    for ap_group in counts.index:
        color_map.setdefault(ap_group, OTHER_AP_COLOR)

    return color_map, primary_groups, max(0, len(counts) - len(primary_groups))


def create_marker_legend_handle(label, color):
    return Line2D(
        [0],
        [0],
        marker="o",
        color="w",
        label=label,
        markerfacecolor=color,
        markeredgecolor="black",
        markersize=6
    )


def build_channel_legend_handles(channel_df, band, intermediate_label, format_value, other_label="Altri"):
    handles = []
    entries = []
    seen = set()
    for _index, row in channel_df.iterrows():
        identity = get_channel_label_identity(row, band)
        if identity is None or identity in seen:
            continue
        seen.add(identity)
        row_band, channel = identity
        entries.append((row_band, channel))

    entries = sorted(
        entries,
        key=lambda item: get_channel_display_sort_key(item[1], item[0]),
    )
    visible_entries = entries[:MAX_LEGEND_ITEMS]
    for row_band, channel in visible_entries:
        channel_label = format_value(channel)
        band_prefix = get_channel_band_prefix(channel, row_band) if band == "all" else ""
        label_prefix = f"{band_prefix} " if band_prefix else ""
        handles.append(
            create_marker_legend_handle(
                f"{label_prefix}CH {channel_label}",
                get_channel_color(channel, row_band or band)
            )
        )
    if len(entries) > len(visible_entries):
        handles.append(create_marker_legend_handle(other_label, "#7f8c8d"))

    return handles


def get_channel_sort_key(channel, band):
    try:
        channel_number = int(float(channel))
    except (TypeError, ValueError):
        return (99, str(channel))

    sequence = get_channel_sequence_for_band(band)

    if channel_number in sequence:
        return (0, sequence.index(channel_number))

    return (1, channel_number)


def get_channel_display_band(row, selected_band):
    band = normalize_band(selected_band)
    return band or get_row_band(row)


def get_channel_display_sort_key(channel, band):
    normalized_band = normalize_band(band)
    return (
        BAND_SORT_ORDER.get(normalized_band, 99),
        *get_channel_sort_key(channel, normalized_band),
    )


def build_interference_legend_handles(low_label, medium_label, high_label):
    return [
        create_marker_legend_handle(f"0-30 {low_label}", "#1a9850"),
        create_marker_legend_handle(f"30-60 {medium_label}", "#fee08b"),
        create_marker_legend_handle(f"60-100 {high_label}", "#d73027"),
    ]


def build_dominant_ap_legend_handles(
    dominant_df,
    color_map,
    roaming_label,
    other_label="Altri",
    group_labels=None,
    position_warning_label=None
):
    group_labels = group_labels or {}
    handles = []
    visible_groups = [
        ap_group
        for ap_group, color in color_map.items()
        if color != OTHER_AP_COLOR
    ]
    for ap_group in visible_groups[:MAX_LEGEND_ITEMS]:
        handles.append(
            create_marker_legend_handle(
                group_labels.get(ap_group, get_ap_group_suffix(ap_group)),
                color_map.get(ap_group, "#7f8c8d")
            )
        )

    if any(color == OTHER_AP_COLOR for color in color_map.values()):
        handles.append(create_marker_legend_handle(other_label, OTHER_AP_COLOR))

    if dominant_df.get("roaming_overlap", []).any():
        handles.append(
            Line2D(
                [0],
                [0],
                marker="o",
                color="w",
                label=roaming_label,
                markerfacecolor="#ffffff",
                markeredgecolor="#f1c40f",
                markeredgewidth=2,
                markersize=6
            )
        )

    if position_warning_label and dominant_df.get("ap_position_has_warning", []).any():
        handles.append(
            Line2D(
                [0],
                [0],
                marker="^",
                color="w",
                label=position_warning_label,
                markerfacecolor="#d62728",
                markeredgecolor="black",
                markersize=7
            )
        )

    return handles


def add_reference_table(ax, rows, title, overflow_label=None, max_rows=MAX_REFERENCE_ROWS):
    if not rows:
        return

    total_rows = len(rows)
    visible_rows = rows[:max_rows]

    if total_rows > max_rows:
        visible_rows.append({
            "ref": "+",
            "label": overflow_label or f"{total_rows - max_rows} more in CSV report"
        })

    table_rows = []
    for row in visible_rows:
        table_rows.append([str(row["ref"]), str(row["label"])])

    table_height = min(0.22, max(0.11, 0.038 * (len(table_rows) + 1)))
    table = ax.table(
        cellText=table_rows,
        colLabels=["#", title],
        cellLoc="left",
        colLoc="left",
        loc="bottom",
        colWidths=[0.08, 0.92],
        bbox=[0.02, -0.12 - table_height, 0.96, table_height]
    )
    table.auto_set_font_size(False)
    table.set_fontsize(6.2)
    table.scale(1, 1.15)

    for cell in table.get_celld().values():
        cell.set_edgecolor("#d0d0d0")
        cell.set_linewidth(0.5)

    ax.figure.subplots_adjust(bottom=0.16 + table_height)


def annotate_channel_references(ax, channel_df, format_value, mode="auto", band="all", labels=None):
    labels = labels or {}
    references = []
    previous_channel = None

    for _index, row in channel_df.iterrows():
        channel_value = row.get("channel", "")
        if not should_label_channel_point(row, previous_channel, mode, band):
            previous_channel = get_channel_label_identity(row, band)
            continue

        channel = format_value(row.get("channel", ""))
        width = format_value(row.get("channel_width_mhz", ""))
        row_band = get_row_band(row)
        band_prefix = get_channel_band_prefix(row.get("channel", ""), row_band) if band == "all" else ""
        label_prefix = f"{band_prefix} " if band_prefix else ""
        channel_word = labels.get("channel", "CH")
        width_word = labels.get("width", "width")
        label = f"{label_prefix}{channel_word} {channel}"
        if width != "-":
            label = f"{label}, {width_word} {width} MHz"

        ref = len(references) + 1
        if ref <= MAX_REFERENCE_ROWS:
            annotate_reference_number(ax, row["x"], row["y"], ref)
        references.append({"ref": ref, "label": label})
        previous_channel = get_channel_label_identity(row, band)

    return references


def should_label_channel_point(row, previous_channel, mode, band):
    if mode == "none":
        return False
    if mode == "all":
        return True

    current_identity = get_channel_label_identity(row, band)
    if current_identity is None:
        return mode in {"auto", "critical"}

    identity_band, channel = current_identity
    is_intermediate_24 = identity_band == "2.4" and channel not in {1, 6, 11}
    previous_identity = normalize_channel_label_identity(previous_channel, band)
    changed_channel = previous_identity is None or current_identity != previous_identity

    if mode == "critical":
        return is_intermediate_24 and changed_channel

    return changed_channel


def get_channel_label_identity(row, band):
    try:
        channel = int(float(row.get("channel", "")))
    except (TypeError, ValueError):
        return None

    identity_band = get_row_band(row) if band == "all" else normalize_band(band)
    return identity_band, channel


def normalize_channel_label_identity(value, band):
    if isinstance(value, tuple) and len(value) == 2:
        return value

    try:
        channel = int(float(value))
    except (TypeError, ValueError):
        return None

    return normalize_band(band), channel


def annotate_dominant_ap_references(ax, dominant_df, format_value, mode="auto", labels=None):
    labels = labels or {}
    references = []
    previous_bssid = None
    previous_roaming_overlap = False

    for _index, row in dominant_df.iterrows():
        ap_group = row.get("dominant_ap_group", "")
        roaming_overlap = bool(row.get("roaming_overlap"))
        if not should_label_dominant_point(row, previous_bssid, previous_roaming_overlap, mode):
            previous_bssid = ap_group
            previous_roaming_overlap = roaming_overlap
            continue

        ap_word = labels.get("ap", "AP")
        label = f"{ap_word} {get_ap_group_suffix(row.get('dominant_ap_group', ''))}"

        if row.get("roaming_overlap"):
            delta = format_value(row.get("delta_db", ""))
            delta_word = labels.get("delta", "delta")
            label = f"{label}, {delta_word} {delta} dB"

        ref = len(references) + 1
        if ref <= MAX_REFERENCE_ROWS:
            annotate_reference_number(ax, row["x"], row["y"], ref)
        references.append({"ref": ref, "label": label})
        previous_bssid = ap_group
        previous_roaming_overlap = roaming_overlap

    return references


def should_label_dominant_point(row, previous_bssid, previous_roaming_overlap=False, mode="auto"):
    if mode == "none":
        return False
    if mode == "all":
        return True

    is_roaming_overlap = bool(row.get("roaming_overlap"))
    changed_bssid = previous_bssid is None or row.get("dominant_ap_group", "") != previous_bssid
    starts_roaming_overlap = is_roaming_overlap and not previous_roaming_overlap

    if mode == "critical":
        return starts_roaming_overlap

    return changed_bssid or starts_roaming_overlap


def annotate_interference_references(ax, risk_df, format_value, mode="critical", limit=3, labels=None):
    if mode == "none":
        return []

    labels = labels or {}
    references = []
    sorted_points = risk_df.sort_values("risk", ascending=False)
    top_points = sorted_points if mode == "all" else sorted_points.head(limit)

    for _index, row in top_points.iterrows():
        risk_value = float(row.get("risk", 0) or 0)
        if not isfinite(risk_value) or risk_value < 30:
            continue

        risk_word = labels.get("risk", "Risk")
        channel_word = labels.get("channel_short", "CH")
        serving_ssid = str(row.get("ssid", "") or "-")
        interferer_ssid = str(row.get("strongest_interferer_ssid", "") or "-")
        serving_channel = format_value(row.get("serving_channel", ""))
        interferer_channel = format_value(row.get("strongest_interferer_channel", ""))
        label = f"{risk_word} {risk_value:.0f}%"

        interferer_label = interferer_ssid
        if interferer_channel != "-":
            interferer_label = f"{interferer_label} {channel_word} {interferer_channel}"

        serving_label = serving_ssid
        if serving_channel != "-":
            serving_label = f"{serving_label} {channel_word} {serving_channel}"

        if interferer_label != "-" or serving_label != "-":
            label = f"{label}, {interferer_label} -> {serving_label}"

        ref = len(references) + 1
        if ref <= MAX_REFERENCE_ROWS:
            annotate_reference_number(ax, row["x"], row["y"], ref)
        references.append({"ref": ref, "label": label})

    return references


def annotate_point(ax, x, y, label):
    ax.annotate(
        label,
        xy=(x, y),
        xytext=(6, -8),
        textcoords="offset points",
        fontsize=6,
        fontweight="bold",
        color="#111111",
        bbox={
            "boxstyle": "round,pad=0.18",
            "facecolor": "white",
            "edgecolor": "#333333",
            "alpha": 0.74,
            "linewidth": 0.7
        },
        zorder=4
    )


def annotate_reference_number(ax, x, y, number):
    ax.annotate(
        str(number),
        xy=(x, y),
        xytext=(4, -4),
        textcoords="offset points",
        ha="center",
        va="center",
        fontsize=4.3,
        fontweight="bold",
        color="#111111",
        bbox={
            "boxstyle": "circle,pad=0.06",
            "facecolor": "white",
            "edgecolor": "#333333",
            "alpha": 0.92,
            "linewidth": 0.55
        },
        zorder=5
    )
