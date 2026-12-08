"""Continuous maps require spatial support and preserve unknown point evidence."""
from dataclasses import replace

import numpy as np
import pandas as pd
import pytest
from PIL import Image

from exporting.live_pdf import build_live_pdf_interference_figure
from maps.config import MapConfig
from maps.heatmap import get_channel_map_points, interpolate_signal_grid
from maps.live_renderer import build_result_cache_key
from maps.rendering import CHANNEL_SEQUENCE_24, CHANNEL_SEQUENCE_5, CHANNEL_SEQUENCE_6, get_channel_color
from qt_ui.qt_live_map import render_live_map_payload
from survey.store import SurveySession
from tests._common import build_row
from tests.test_capture_adapter import qt_app, wait_until, window
from translations.i18n import translate

AP = "02:00:00:00:00:10"
NEIGHBOR = "02:00:00:00:01:10"
LABELS = {"signal_title": "Coverage", "interference_title": "Interference"}
CONFIG = MapConfig(ssid="Office", band="2.4", max_distance_px=75)


def observation(index, x, y, dbm, *, bssid=AP, ssid="Office", channel=1, band="2.4"):
    return dict(build_row(f"p{index}", ssid, bssid, dbm, channel, band), x=x, y=y)


@pytest.mark.parametrize("ys", [[100, 100, 100], [100, 100, 106]])
def test_sparse_coverage_keeps_measurements_without_extrapolated_shading(ys):
    points = [observation(i, x, y, dbm)
              for i, (x, y, dbm) in enumerate(zip([100, 200, 300], ys, [-80, -90, -80]))]
    plan = Image.new("RGB", (410, 220), "white")
    config = replace(CONFIG, color_scale="auto", usable_only=True)
    result = render_live_map_payload(pd.DataFrame(points), config, plan, LABELS)
    assert result["surface_available"] is False
    assert result["scale_payload"] is None
    assert np.asarray(result["image"]).min() == 255
    assert [(row["x"], row["y"]) for row in result["point_infos"]] == list(zip([100, 200, 300], ys))


def test_live_tab_displays_a_single_measured_point(window, qt_app, tmp_path):
    image = tmp_path / "plan.png"
    Image.new("RGB", (100, 100), "white").save(image)
    window.live_auto_check.setChecked(False)
    window.session = SurveySession()
    window.session.rows = [observation(0, 40, 50, -67)]
    window.session.metadata["map_file"] = str(image)
    window.tabs.setCurrentIndex(1)
    window.refresh_live_controls()
    window.update_live_preview()
    wait_until(qt_app, lambda: window.live_thread is None)
    assert len(window.live_view.marker_items) == 1
    assert window.live_status_label.text() == window.tr("live_preview_points_only")


@pytest.mark.parametrize("method", ["linear", "rbf"])
def test_grid_is_bounded_and_smoothing_stays_inside_supported_triangles(method):
    grid_x, grid_y = np.mgrid[0:200:201j, 0:200:201j]
    result = interpolate_signal_grid(
        [25, 100, 140, 45, 80], [25, 30, 95, 140, 80], [-80, -90, -85, -92, np.nan],
        grid_x, grid_y, method=method, max_distance_px=100, smoothing_sigma=4,
    )
    assert np.isnan(result[0, 0]) and np.isnan(result[30, 200])
    assert np.isfinite(result[80, 80])
    assert np.nanmin(result) >= -92 and np.nanmax(result) <= -80


def test_unknown_interference_marker_preserves_the_known_surface_in_preview_and_pdf():
    rows = []
    for index, (x, y) in enumerate([(30, 30), (100, 30), (30, 110), (100, 110)]):
        rows.append(observation(index, x, y, -50))
        rows.append(observation(index, x, y, -60 - index * 6, bssid=NEIGHBOR, ssid="Neighbor"))
    unknown = dict(observation(4, 65, 75, -55), channel_width_mhz="")
    plan = Image.new("RGB", (140, 140), "white")
    config = replace(CONFIG, map_type="interference", interference_mode="all")
    known_df, combined_df = pd.DataFrame(rows), pd.DataFrame([*rows, unknown])
    before = render_live_map_payload(known_df, config, plan, LABELS)
    after = render_live_map_payload(combined_df, config, plan, LABELS)
    assert after["surface_available"] and before["image"].tobytes() == after["image"].tobytes()
    assert len(after["point_infos"]) == 5 and after["point_infos"][-1]["color"] == "#6b7280"
    tr = lambda key: translate("en", key)
    figure, risks = build_live_pdf_interference_figure(combined_df, plan, config, tr, "en", {}, [])
    try:
        assert figure.axes[0].images[-1].get_array().count() > 0
        assert risks["risk"].isna().sum() == 1
        assert any(np.array_equal(item.get_offsets(), [[65, 75]]) for item in figure.axes[0].collections)
    finally:
        import matplotlib.pyplot as plt
        plt.close(figure)


def test_cached_coverage_tracks_alias_and_provenance_changes():
    df = pd.DataFrame([observation(i, x, y, -55)
                       for i, (x, y) in enumerate([(20, 20), (100, 20), (60, 100)])])
    plan = Image.new("RGB", (120, 120), "white")
    config = replace(CONFIG, ap_group_map=((AP, "office-ap"),))
    before = render_live_map_payload(df, config, plan, LABELS, aliases={"office-ap": "Before alias"})
    after = render_live_map_payload(df, config, plan, LABELS, aliases={"office-ap": "After alias"})
    limited = render_live_map_payload(df.assign(freshness="cached"),
                                      config, plan, LABELS, aliases={"office-ap": "After alias"})
    assert "Before alias" in before["point_infos"][0]["tooltip"]
    assert "After alias" in after["point_infos"][0]["tooltip"]
    assert "100%" in after["point_infos"][0]["tooltip"] and "0%" in limited["point_infos"][0]["tooltip"]
    assert after["image"].tobytes() != limited["image"].tobytes()


def test_map_cache_detects_small_background_and_boundary_edits():
    df = pd.DataFrame()
    plan = Image.new("RGB", (400, 400), "white")
    mask = Image.new("RGBA", plan.size, (255, 255, 255, 255))
    key = build_result_cache_key(df, CONFIG, plan, LABELS, mask)
    mask.putpixel((200, 200), (0, 0, 0, 0))
    masked_key = build_result_cache_key(df, CONFIG, plan, LABELS, mask)
    assert masked_key != key
    plan.putpixel((100, 100), (0, 0, 0))
    assert build_result_cache_key(df, CONFIG, plan, LABELS, mask) != masked_key


def test_channel_colors_are_distinct_and_equal_rssi_is_order_independent():
    bands = (("2.4", CHANNEL_SEQUENCE_24), ("5", CHANNEL_SEQUENCE_5), ("6", CHANNEL_SEQUENCE_6))
    colors = [get_channel_color(channel, band) for band, channels in bands for channel in channels]
    assert len(set(colors)) == len(colors)
    points = [
        observation(0, 20, 20, -60, channel=36, band="5"),
        observation(0, 20, 20, -60, bssid=NEIGHBOR, channel=44, band="5"),
    ]
    for rows in (points, points[::-1]):
        assert get_channel_map_points(pd.DataFrame(rows), "Office", "5").iloc[0].channel == 36
