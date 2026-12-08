"""Qt live map scene, tooltips, marker rendering, and render worker."""

from io import BytesIO
from copy import deepcopy

import pandas as pd
from PIL import Image
from PySide6.QtCore import QBuffer, QIODevice, QObject, QPointF, QRectF, QSize, Qt, Signal, Slot
from PySide6.QtGui import (
    QBrush,
    QColor,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
    QPolygonF,
)
from PySide6.QtWidgets import (
    QApplication,
    QGraphicsEllipseItem,
    QGraphicsItemGroup,
    QGraphicsPathItem,
    QGraphicsPixmapItem,
    QGraphicsPolygonItem,
    QGraphicsScene,
    QGraphicsView,
    QWidget,
)

from app_core.logging import log_event, log_exception
from ap.groups import AP_ROLE_TEST, build_dominant_ap_group_labels, format_ap_label, normalize_ap_role
from ap.positioning import (
    AP_POSITION_MISSING,
    AP_POSITION_NO_SCALE,
    AP_POSITION_OK,
    AP_POSITION_STRONG_FAR,
    AP_POSITION_UNEXPECTED_DOMINANT,
    AP_POSITION_WEAK_CLOSE,
    analyze_dominant_ap_position,
)
from app_core.constants import SURVEY_FIELDNAMES
from app_core.units import format_distance_meters
from survey.plan_drawing import render_plan_drawing
from maps.heatmap import get_channel_map_points, get_dominant_ap_points
from maps.live_renderer import render_live_continuous_map
from maps.rendering import (
    get_channel_band_prefix,
    get_channel_color,
    get_channel_display_band,
    get_channel_display_sort_key,
    get_channel_label_identity,
    get_limited_bssid_color_map,
    should_label_channel_point,
    should_label_dominant_point,
)
from qt_ui.qt_floorplan import (
    AP_MARKER_BASE_SIZE,
    FOCUS_POINT_DEFAULT_ZOOM_LEVEL,
    format_ap_tooltip,
    load_ap_position_icon,
)
from qt_ui.pdf_floorplan import render_pdf_page_to_pil_image
from qt_ui.qt_tooltips import build_html_tooltip, tooltip_section


LIVE_POINT_MARKER_BASE_SIZE = 14


class LiveMapRenderWorker(QObject):
    finished = Signal(object, object)
    failed = Signal(str, object)

    def __init__(
        self,
        rows,
        map_file,
        config,
        translations,
        aliases=None,
        ap_groups=None,
        px_per_meter=None,
        boundary_mask_image=None,
        plan_segments=None,
        plan_labels=None,
        plan_curves=None,
        plan_annotations=None,
        plan_layers=None,
    ):
        super().__init__()
        self.rows = deepcopy(list(rows or []))
        self.map_file = map_file
        self.config = config
        self.translations = translations
        self.aliases = deepcopy(aliases or {})
        self.ap_groups = deepcopy(list(ap_groups or []))
        self.request = None
        self.px_per_meter = px_per_meter
        self.boundary_mask_image = boundary_mask_image
        self.plan_segments = deepcopy(plan_segments)
        self.plan_labels = deepcopy(plan_labels)
        self.plan_curves = deepcopy(plan_curves)
        self.plan_annotations = deepcopy(plan_annotations)
        self.plan_layers = deepcopy(plan_layers)

    @Slot()
    def run(self):
        try:
            log_event(
                f"qt live render worker start map_type={self.config.map_type} band={self.config.band}",
                logger_name="live_map",
            )
            bg_image = load_floorplan_image(self.map_file)
            bg_image = render_plan_drawing(bg_image, self.plan_segments, self.plan_labels, self.plan_curves, self.plan_annotations, layers=self.plan_layers)
            df = pd.DataFrame(self.rows, columns=SURVEY_FIELDNAMES)
            payload = render_live_map_payload(
                df=df,
                config=self.config,
                bg_image=bg_image,
                translations=self.translations,
                aliases=self.aliases,
                ap_groups=self.ap_groups,
                px_per_meter=self.px_per_meter,
                boundary_mask_image=self.boundary_mask_image,
            )
        except Exception as exc:
            log_exception("qt live render worker failed", exc, logger_name="live_map")
            self.failed.emit(str(exc), self.request)
            return

        point_count = len(payload.get("point_infos", [])) if payload else 0
        log_event(
            f"qt live render worker done payload={bool(payload)} points={point_count}",
            logger_name="live_map",
        )
        self.finished.emit(payload, self.request)


class LiveMapView(QGraphicsView):
    backgroundClicked = Signal()
    zoomChanged = Signal(float)

    def __init__(self):
        super().__init__()
        self.scene = QGraphicsScene(self)
        self.setScene(self.scene)
        self.pixmap_item = None
        self.marker_items = []
        self.marker_items_by_id = {}
        self.marker_highlight_item = None
        self.ap_marker_items = []
        self.zoom_level = 1.0
        self._pan_last_pos = None
        self._pan_cursor_active = False
        self._click_press_pos = None
        self._click_press_on_marker = False
        self.ap_position_icon = load_ap_position_icon()
        self.focus_marker_zoom_level = FOCUS_POINT_DEFAULT_ZOOM_LEVEL
        self.gradient_legend = LiveGradientLegendWidget(self.viewport())
        self.gradient_legend.setFixedSize(122, 220)
        self.gradient_legend.hide()

        self.setObjectName("liveMapView")
        self.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setBackgroundBrush(QBrush(Qt.GlobalColor.darkGray))
        self.viewport().setCursor(Qt.CursorShape.ArrowCursor)

    def clear(self):
        self.scene.clear()
        self.pixmap_item = None
        self.marker_items = []
        self.marker_items_by_id = {}
        self.marker_highlight_item = None
        self.ap_marker_items = []
        self.zoom_level = 1.0
        self._click_press_pos = None
        self._click_press_on_marker = False
        self.end_pan()
        self.clear_gradient_legend()
        self.zoomChanged.emit(self.zoom_level)

    def set_payload(self, payload):
        self.clear()
        if not payload:
            return

        pixmap = pil_to_qpixmap(payload["image"])
        self.pixmap_item = QGraphicsPixmapItem(pixmap)
        self.scene.addItem(self.pixmap_item)
        self.scene.setSceneRect(pixmap.rect())
        self.add_markers(payload.get("point_infos", []))
        self.add_ap_markers(payload.get("ap_infos", []))
        self.resetTransform()
        self.zoom_level = 1.0
        self.fit_to_view()

    def add_markers(self, point_infos):
        for index, info in enumerate(point_infos):
            try:
                x = float(info.get("x"))
                y = float(info.get("y"))
            except (TypeError, ValueError):
                continue

            item = self.create_marker_item(info)
            marker_id = str(info.get("marker_id") or f"marker-{index}")
            item.setData(0, marker_id)
            item.setData(1, {"x": x, "y": y})
            item.setPos(x, y)
            item.setZValue(20)
            tooltip = info.get("tooltip")
            if tooltip:
                item.setToolTip(str(tooltip))
            self.scene.addItem(item)
            self.marker_items.append(item)
            self.marker_items_by_id[marker_id] = item

    def add_ap_markers(self, ap_infos):
        for info in ap_infos:
            try:
                x = float(info.get("x"))
                y = float(info.get("y"))
            except (TypeError, ValueError):
                continue

            item = self.create_ap_marker_item(info)
            item.setPos(x, y)
            item.setZValue(30)
            tooltip = info.get("tooltip")
            if tooltip:
                item.setToolTip(str(tooltip))
            self.scene.addItem(item)
            self.ap_marker_items.append(item)

    def create_ap_marker_item(self, info):
        if info.get("highlight"):
            return self.create_highlighted_ap_marker_item(info)

        if self.ap_position_icon and not self.ap_position_icon.isNull():
            pixmap = self.ap_position_icon
            item = QGraphicsPixmapItem(pixmap)
            item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
            item.setOffset(-pixmap.width() / 2, -pixmap.height() / 2)
            max_source_size = max(pixmap.width(), pixmap.height())
            if max_source_size > 0:
                item.setScale(AP_MARKER_BASE_SIZE / max_source_size)
            return item

        radius = AP_MARKER_BASE_SIZE / 2
        item = QGraphicsEllipseItem(-radius, -radius, radius * 2, radius * 2)
        item.setBrush(QBrush(QColor(str(info.get("color") or "#0d6efd"))))
        item.setPen(QPen(Qt.GlobalColor.white, 1.6))
        return item

    def create_highlighted_ap_marker_item(self, info):
        group = QGraphicsItemGroup()
        ring_radius = AP_MARKER_BASE_SIZE / 2 + 6
        ring = QGraphicsEllipseItem(-ring_radius, -ring_radius, ring_radius * 2, ring_radius * 2)
        ring.setBrush(QBrush(Qt.BrushStyle.NoBrush))
        ring.setPen(QPen(QColor("#f1c40f"), 3.0))
        group.addToGroup(ring)

        if self.ap_position_icon and not self.ap_position_icon.isNull():
            pixmap = self.ap_position_icon
            icon = QGraphicsPixmapItem(pixmap)
            icon.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
            icon.setOffset(-pixmap.width() / 2, -pixmap.height() / 2)
            max_source_size = max(pixmap.width(), pixmap.height())
            if max_source_size > 0:
                icon.setScale(AP_MARKER_BASE_SIZE / max_source_size)
            group.addToGroup(icon)
        else:
            radius = AP_MARKER_BASE_SIZE / 2
            marker = QGraphicsEllipseItem(-radius, -radius, radius * 2, radius * 2)
            marker.setBrush(QBrush(QColor(str(info.get("color") or "#0d6efd"))))
            marker.setPen(QPen(Qt.GlobalColor.white, 1.6))
            group.addToGroup(marker)

        return group

    def create_marker_item(self, info):
        shape = str(info.get("shape") or "circle")
        color = QColor(str(info.get("color") or "#111111"))
        outline = QColor(str(info.get("outline") or "#ffffff"))
        outline_width = float(info.get("outline_width") or 1.2)
        radius = LIVE_POINT_MARKER_BASE_SIZE / 2

        if shape == "triangle":
            polygon = QPolygonF([
                QPointF(0, -radius),
                QPointF(radius, radius),
                QPointF(-radius, radius),
            ])
            item = QGraphicsPolygonItem(polygon)
        elif shape == "cross":
            path = QPainterPath()
            path.moveTo(-radius, -radius)
            path.lineTo(radius, radius)
            path.moveTo(radius, -radius)
            path.lineTo(-radius, radius)
            item = QGraphicsPathItem(path)
        else:
            item = QGraphicsEllipseItem(-radius, -radius, radius * 2, radius * 2)

        if shape == "cross":
            item.setBrush(QBrush(Qt.BrushStyle.NoBrush))
            item.setPen(QPen(outline, max(1.6, outline_width)))
        else:
            item.setBrush(QBrush(color))
            item.setPen(QPen(outline, outline_width))
        return item

    def clear_marker_highlight(self):
        if self.marker_highlight_item is not None:
            self.scene.removeItem(self.marker_highlight_item)
            self.marker_highlight_item = None

    def highlight_marker(self, marker_id):
        self.clear_marker_highlight()
        item = self.marker_items_by_id.get(str(marker_id or ""))
        if item is None:
            return False

        radius = LIVE_POINT_MARKER_BASE_SIZE / 2 + 6
        highlight = QGraphicsEllipseItem(-radius, -radius, radius * 2, radius * 2)
        highlight.setBrush(QBrush(Qt.BrushStyle.NoBrush))
        highlight.setPen(QPen(QColor("#f1c40f"), 3.0))
        highlight.setPos(item.scenePos())
        highlight.setZValue(35)
        self.scene.addItem(highlight)
        self.marker_highlight_item = highlight
        return True

    def focus_marker(self, marker_id):
        item = self.marker_items_by_id.get(str(marker_id or ""))
        if item is None:
            return False

        self.highlight_marker(marker_id)
        point = item.scenePos()
        target_zoom = self.focus_target_zoom_level()
        current_zoom = max(self.transform().m11(), self.transform().m22(), self.zoom_level)
        if current_zoom < target_zoom:
            self.set_zoom(target_zoom)

        self.centerOn(point)
        self.position_scene_point_in_viewport(point, 0.5, 0.5)
        return True

    def set_focus_marker_zoom_percent(self, percent):
        try:
            zoom_level = float(percent) / 100.0
        except (TypeError, ValueError):
            zoom_level = FOCUS_POINT_DEFAULT_ZOOM_LEVEL

        self.focus_marker_zoom_level = min(2.0, max(1.0, zoom_level))

    def focus_target_zoom_level(self):
        return self.focus_marker_zoom_level

    def position_scene_point_in_viewport(self, point, x_fraction, y_fraction):
        viewport_rect = self.viewport().rect()
        if viewport_rect.isEmpty():
            return

        target_x = viewport_rect.left() + int(round(viewport_rect.width() * x_fraction))
        target_y = viewport_rect.top() + int(round(viewport_rect.height() * y_fraction))
        current_pos = self.mapFromScene(point)
        horizontal_bar = self.horizontalScrollBar()
        vertical_bar = self.verticalScrollBar()
        horizontal_bar.setValue(horizontal_bar.value() + current_pos.x() - target_x)
        vertical_bar.setValue(vertical_bar.value() + current_pos.y() - target_y)

    def marker_at_view_position(self, position):
        if not self.marker_items:
            return False

        scene_pos = self.mapToScene(position)
        tolerance = max(2.0, 5.0 / max(self.zoom_level, 0.1))
        for item in self.marker_items:
            if item.sceneBoundingRect().adjusted(-tolerance, -tolerance, tolerance, tolerance).contains(scene_pos):
                return True
        return False

    def zoom_in(self):
        self.set_zoom(self.zoom_level * 1.25)

    def zoom_out(self):
        self.set_zoom(self.zoom_level / 1.25)

    def set_zoom(self, zoom_level):
        if self.pixmap_item is None:
            return

        zoom_level = min(8.0, max(0.1, zoom_level))
        factor = zoom_level / self.zoom_level
        self.zoom_level = zoom_level
        self.scale(factor, factor)
        self.refresh_viewport_overlays()
        self.zoomChanged.emit(self.zoom_level)

    def fit_to_view(self):
        if self.pixmap_item is None:
            return

        self.fitInView(self.scene.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)
        transform = self.transform()
        self.zoom_level = max(transform.m11(), transform.m22())
        self.refresh_viewport_overlays()
        self.zoomChanged.emit(self.zoom_level)

    def set_gradient_legend(self, scale_payload):
        self.gradient_legend.set_scale_payload(scale_payload)
        self.position_gradient_legend()
        self.gradient_legend.show()
        self.gradient_legend.raise_()

    def clear_gradient_legend(self):
        self.gradient_legend.clear()
        self.gradient_legend.hide()

    def position_gradient_legend(self):
        viewport_size = self.viewport().size()
        width = max(112, min(128, viewport_size.width() // 5))
        height = max(156, min(230, viewport_size.height() - 28))
        self.gradient_legend.setFixedSize(width, height)
        self.gradient_legend.move(
            max(12, viewport_size.width() - width - 14),
            max(12, viewport_size.height() - height - 14),
        )
        self.gradient_legend.raise_()
        self.gradient_legend.update()

    def refresh_viewport_overlays(self):
        if not self.gradient_legend.isHidden():
            self.position_gradient_legend()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.refresh_viewport_overlays()

    def scrollContentsBy(self, dx, dy):
        super().scrollContentsBy(dx, dy)
        self.refresh_viewport_overlays()

    def can_pan(self):
        return (
            self.pixmap_item is not None
            and (
                self.horizontalScrollBar().maximum() > self.horizontalScrollBar().minimum()
                or self.verticalScrollBar().maximum() > self.verticalScrollBar().minimum()
            )
        )

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            press_pos = event.position().toPoint()
            self._click_press_pos = press_pos
            self._click_press_on_marker = self.marker_at_view_position(press_pos)
            if self.can_pan():
                self.begin_pan(press_pos)
                event.accept()
                return

        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._pan_last_pos is not None:
            current_pos = event.position().toPoint()
            delta = current_pos - self._pan_last_pos
            self._pan_last_pos = current_pos
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - delta.x())
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() - delta.y())
            event.accept()
            return

        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._pan_last_pos is not None:
            should_clear_selection = self.should_clear_selection_from_click(event.position().toPoint())
            self.reset_click_tracking()
            self.end_pan()
            event.accept()
            if should_clear_selection:
                self.backgroundClicked.emit()
            return

        should_clear_selection = False
        if event.button() == Qt.MouseButton.LeftButton:
            should_clear_selection = self.should_clear_selection_from_click(event.position().toPoint())
            self.reset_click_tracking()

        super().mouseReleaseEvent(event)
        if should_clear_selection:
            self.backgroundClicked.emit()

    def leaveEvent(self, event):
        self.end_pan()
        self.reset_click_tracking()
        super().leaveEvent(event)

    def should_clear_selection_from_click(self, release_pos):
        if self._click_press_pos is None:
            return False

        is_click = (release_pos - self._click_press_pos).manhattanLength() <= QApplication.startDragDistance()
        if not is_click:
            return False

        clicked_marker = self._click_press_on_marker or self.marker_at_view_position(release_pos)
        return not clicked_marker

    def reset_click_tracking(self):
        self._click_press_pos = None
        self._click_press_on_marker = False

    def begin_pan(self, position):
        self._pan_last_pos = position
        self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
        if not self._pan_cursor_active:
            QApplication.setOverrideCursor(Qt.CursorShape.ClosedHandCursor)
            self._pan_cursor_active = True

    def end_pan(self):
        self._pan_last_pos = None
        self.viewport().setCursor(Qt.CursorShape.ArrowCursor)
        if self._pan_cursor_active:
            QApplication.restoreOverrideCursor()
            self._pan_cursor_active = False

    def wheelEvent(self, event):
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            if event.angleDelta().y() > 0:
                self.zoom_in()
            else:
                self.zoom_out()
            event.accept()
            return
        if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            delta = event.angleDelta().y() or event.angleDelta().x()
            if delta:
                scroll_bar = self.horizontalScrollBar()
                scroll_bar.setValue(scroll_bar.value() - delta)
                event.accept()
                return

        super().wheelEvent(event)


def load_floorplan_image(file_path):
    if str(file_path).lower().endswith(".pdf"):
        return render_pdf_page_to_pil_image(file_path)

    return Image.open(file_path).convert("RGB")


def pil_to_qpixmap(image):
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    pixmap = QPixmap()
    pixmap.loadFromData(buffer.getvalue(), "PNG")
    return pixmap


def qimage_to_pil_image(image):
    if image is None or image.isNull():
        return None

    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    try:
        image.save(buffer, "PNG")
        data = bytes(buffer.data())
    finally:
        buffer.close()
    return Image.open(BytesIO(data)).convert("RGBA")


def create_marker_icon(color, shape="circle", outline_only=False):
    pixmap = QPixmap(18, 18)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    marker_color = QColor(str(color or "#7f8c8d"))
    pen = QPen(marker_color if outline_only else QColor("#1f2933"), 1.4)
    painter.setPen(pen)
    painter.setBrush(QBrush(Qt.BrushStyle.NoBrush if outline_only else marker_color))

    if shape == "triangle":
        polygon = QPolygonF([
            QPointF(9, 3),
            QPointF(15, 15),
            QPointF(3, 15),
        ])
        painter.drawPolygon(polygon)
    else:
        painter.drawEllipse(3, 3, 12, 12)
    painter.end()
    return QIcon(pixmap)


class LiveGradientLegendWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.scale_payload = {}
        self.setMinimumHeight(180)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)

    def sizeHint(self):
        return QSize(122, 220)

    def set_scale_payload(self, scale_payload):
        self.scale_payload = dict(scale_payload or {})
        self.update()

    def clear(self):
        self.scale_payload = {}
        self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self.scale_payload:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        background = QColor(self.palette().color(QPalette.ColorRole.Window))
        background.setAlpha(235)
        border = QColor(self.palette().color(QPalette.ColorRole.Mid))
        text = QColor(self.palette().color(QPalette.ColorRole.WindowText))
        panel_rect = QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
        painter.setPen(QPen(border, 1))
        painter.setBrush(QBrush(background))
        painter.drawRoundedRect(panel_rect, 6, 6)

        margin = 10
        bar_width = 22
        label_gap = 8
        rect = QRectF(margin, margin, bar_width, max(40, self.height() - margin * 2))
        gradient = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        for position, color in gradient_stops(str(self.scale_payload.get("cmap", ""))):
            gradient.setColorAt(position, QColor(color))

        painter.fillRect(rect, QBrush(gradient))
        painter.setPen(QPen(border, 1))
        painter.setBrush(QBrush(Qt.BrushStyle.NoBrush))
        painter.drawRoundedRect(rect, 3, 3)

        suffix = str(self.scale_payload.get("suffix", ""))
        max_label = f"{format_value(self.scale_payload.get('max'))}{suffix}"
        min_label = f"{format_value(self.scale_payload.get('min'))}{suffix}"
        midpoint = midpoint_label(self.scale_payload, suffix)
        text_left = rect.right() + label_gap
        text_width = max(20, self.width() - int(text_left) - margin)

        painter.setPen(text)
        metrics = painter.fontMetrics()
        painter.drawText(
            QRectF(text_left, rect.top() - 2, text_width, metrics.height() + 4),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            max_label,
        )
        painter.drawText(
            QRectF(text_left, rect.center().y() - metrics.height() / 2, text_width, metrics.height() + 4),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            midpoint,
        )
        painter.drawText(
            QRectF(text_left, rect.bottom() - metrics.height() - 2, text_width, metrics.height() + 4),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            min_label,
        )
        painter.end()


def gradient_stops(cmap):
    if cmap == "RdYlGn_r":
        return (
            (0.0, "#d94343"),
            (0.5, "#f2d33b"),
            (1.0, "#25a865"),
        )

    return (
        (0.0, "#25a865"),
        (0.5, "#f2d33b"),
        (1.0, "#d94343"),
    )


def midpoint_label(scale_payload, suffix):
    try:
        minimum = float(scale_payload.get("min"))
        maximum = float(scale_payload.get("max"))
    except (TypeError, ValueError):
        return ""

    return f"{format_value((minimum + maximum) / 2)}{suffix}"


def render_live_map_payload(
    df,
    config,
    bg_image,
    translations,
    aliases=None,
    ap_groups=None,
    px_per_meter=None,
    boundary_mask_image=None,
):
    if config.is_channel:
        payload = build_channel_payload(df, config, bg_image, translations, aliases or {})
        return attach_ap_position_markers(
            payload,
            ap_groups or [],
            aliases or {},
            translations,
            selected_group=config.ap_group_filter,
        )

    if config.is_dominant:
        payload = build_dominant_payload(
            df,
            config,
            bg_image,
            translations,
            aliases or {},
            ap_groups or [],
            px_per_meter,
        )
        return attach_ap_position_markers(payload, ap_groups or [], aliases or {}, translations)

    payload = render_live_continuous_map(
        df,
        config,
        bg_image,
        translations,
        lambda map_type, row, raw_rows: build_live_tooltip(
            map_type,
            row,
            raw_rows,
            translations,
            aliases or {},
        ),
        get_color_scale_limits,
        boundary_mask_image=boundary_mask_image,
        aliases=aliases,
    )
    return attach_ap_position_markers(
        payload,
        ap_groups or [],
        aliases or {},
        translations,
        selected_group=config.ap_group_filter,
    )


def attach_ap_position_markers(payload, ap_groups, aliases, translations, selected_group=""):
    if not payload:
        return payload

    payload["ap_infos"] = build_ap_position_marker_infos(
        ap_groups,
        aliases,
        translations,
        selected_group=selected_group,
    )
    return payload


def build_ap_position_marker_infos(ap_groups, aliases, translations, selected_group=""):
    ap_infos = []
    selected_group = str(selected_group or "")
    for group in ap_groups or []:
        if normalize_ap_role(group.get("role")) == AP_ROLE_TEST:
            continue

        position = group.get("position") or {}
        if position.get("symbol_id"):
            continue  # Bound APs are painted in their visible drawing layer.
        try:
            x = int(position.get("x"))
            y = int(position.get("y"))
        except (TypeError, ValueError):
            continue

        group_id = str(group.get("group_id", ""))
        label = str(group.get("alias", "")).strip() or format_group_label(group_id, aliases)
        ap_infos.append({
            "x": x,
            "y": y,
            "label": label,
            "highlight": bool(selected_group and group_id == selected_group),
            "tooltip": build_ap_position_tooltip(group, label, x, y, translations),
        })
    return ap_infos


def build_ap_position_tooltip(group, label, x, y, translations):
    return format_ap_tooltip(group, label, x, y, translations)

def build_channel_payload(df, config, bg_image, translations, aliases):
    channel_df = get_channel_map_points(
        df,
        config.ssid,
        config.band,
        ap_group_map=config.ap_group_map,
        ap_group_roles=config.ap_group_roles,
        ap_group_filter=config.ap_group_filter,
        ap_group_channel_overrides=config.ap_group_channel_overrides,
    )
    if channel_df.empty:
        return None

    point_infos = []
    legend_items = []
    previous_channel = None
    for _index, row in channel_df.iterrows():
        marker_id = f"channel-{len(point_infos)}"
        channel = row.get("channel", "")
        display_band = get_channel_display_band(row, config.band)
        color = get_channel_color(channel, display_band)
        label = format_channel_legend_label(row, aliases, config.band)
        sort_key = get_channel_display_sort_key(channel, display_band) + (str(label).casefold(),)
        point_info = {
            "marker_id": marker_id,
            "x": float(row["x"]),
            "y": float(row["y"]),
            "color": color,
            "outline": "black",
            "outline_width": 1,
            "legend_label": label,
            "legend_sort_key": sort_key,
            "tooltip": build_channel_tooltip(row, config, translations, aliases),
        }
        if should_label_channel_point(row, previous_channel, config.point_label_mode, config.band):
            legend_items.append({
                "label": label,
                "color": color,
                "sort_key": sort_key,
                "marker_id": marker_id,
                "x": float(row["x"]),
                "y": float(row["y"]),
            })
        point_infos.append(point_info)
        previous_channel = get_channel_label_identity(row, config.band)

    scale_payload = None
    if config.point_label_mode != "none" and legend_items:
        legend_items = sorted(legend_items, key=lambda item: item.get("sort_key", ()))
        scale_payload = {
            "kind": "swatches",
            "title": translations.get("channel_title", "AP channels"),
            "items": legend_items,
        }
    return {
        "image": bg_image.copy(),
        "point_infos": point_infos,
        "scale_payload": scale_payload,
    }


def build_dominant_payload(df, config, bg_image, translations, aliases, ap_groups, px_per_meter):
    dominant_df = get_dominant_ap_points(
        df,
        config.ssid,
        config.band,
        ap_group_map=config.ap_group_map,
        ap_group_roles=config.ap_group_roles,
    )
    if dominant_df.empty:
        return None

    color_map, _visible_ap_groups, _hidden_ap_count = get_limited_bssid_color_map(dominant_df)
    group_labels = build_dominant_ap_group_labels(dominant_df, aliases)
    legend_items = []
    point_infos = []

    previous_group = None
    previous_roaming_overlap = False
    for _index, row in dominant_df.iterrows():
        marker_id = f"dominant-{len(point_infos)}"
        position_analysis = analyze_dominant_ap_position(row, ap_groups, px_per_meter=px_per_meter)
        position_warning_color = get_ap_position_warning_color(position_analysis)
        label = group_labels.get(
            row.get("dominant_ap_group", ""),
            format_ap_label(row.get("dominant_bssid", ""), aliases, row.get("dominant_ap_group", "")),
        )
        color = color_map.get(row.get("dominant_ap_group", ""), "#7f8c8d")
        point_info = {
            "marker_id": marker_id,
            "x": float(row["x"]),
            "y": float(row["y"]),
            "color": color,
            "outline": "#f1c40f" if row.get("roaming_overlap") else "black",
            "outline_width": 1,
            "shape": "triangle" if position_warning_color else "circle",
            "legend_label": label,
            "tooltip": build_dominant_tooltip(row, config, translations, aliases, position_analysis),
        }
        if should_label_dominant_point(
            row,
            previous_group,
            previous_roaming_overlap,
            config.point_label_mode,
        ):
            legend_items.append({
                "label": label,
                "color": color,
                "shape": "triangle" if position_warning_color else "circle",
                "sort_key": (str(label).casefold(),),
                "marker_id": marker_id,
                "x": float(row["x"]),
                "y": float(row["y"]),
            })
        point_infos.append(point_info)
        previous_group = row.get("dominant_ap_group", "")
        previous_roaming_overlap = bool(row.get("roaming_overlap"))

    scale_payload = None
    if config.point_label_mode != "none" and legend_items:
        legend_items = sorted(legend_items, key=lambda item: item.get("sort_key", ()))
        scale_payload = {
            "kind": "swatches",
            "title": translations.get("dominant_title", "Dominant AP"),
            "items": legend_items,
        }
    return {
        "image": bg_image.copy(),
        "point_infos": point_infos,
        "scale_payload": scale_payload,
    }


def get_color_scale_limits(grid_z, config):
    if getattr(config, "is_interference", False):
        if getattr(config, "color_scale", "fixed") == "auto":
            finite_values = grid_z[pd.notna(grid_z)]
            if len(finite_values):
                vmin = float(finite_values.min())
                vmax = float(finite_values.max())
                if vmax - vmin < 5:
                    center = (vmin + vmax) / 2
                    return max(0, center - 2.5), min(100, center + 2.5)
                return max(0, vmin), min(100, vmax)
        return 0, 100

    if getattr(config, "color_scale", "fixed") == "auto":
        finite_values = grid_z[pd.notna(grid_z)]
        if len(finite_values):
            return float(finite_values.min()), float(finite_values.max())

    return -90, -40


def build_live_tooltip(map_type, row, raw_rows, translations, aliases=None):
    aliases = aliases or {}
    if map_type == "interference":
        rows = [
            tooltip_section(translations.get("tooltip_section_location", "Location")),
            ("x/y", f"{format_value(row.get('x'))}, {format_value(row.get('y'))}"),
            tooltip_section(translations.get("tooltip_section_interference", "Interference")),
            (translations.get("risk", "Risk"), f"{format_value(row.get('risk'))}%"
                if pd.notna(row.get("risk")) else translations.get("rf_unknown", "RF overlap undetermined")),
            (
                translations.get("scan_confidence", "Confidence"),
                format_scan_confidence_percent(row.get("scan_confidence", "")),
            ),
            tooltip_section(translations.get("tooltip_section_serving_ap", "Serving AP")),
            (
                translations.get("serving_ap", "Serving AP"),
                format_ap_label(row.get("serving_bssid", ""), aliases, row.get("serving_ap_group", "")),
            ),
        ]
        serving_signal = format_dbm_value(row.get("serving_signal_dbm", ""))
        if serving_signal != "-":
            rows.append((translations.get("serving_signal", "Serving Signal"), serving_signal))
        rows.append(
            (
                translations.get("serving_channel", "Serving channel"),
                format_channel_with_width_and_band(
                    row.get("serving_channel"),
                    row.get("serving_channel_width_mhz"),
                    row.get("serving_band", ""),
                ),
            )
        )
        interferer_bssid = row.get("strongest_interferer_bssid", "")
        if format_value(interferer_bssid) != "-":
            rows.extend([
                tooltip_section(translations.get("tooltip_section_interferer", "Interferer")),
                (
                    translations.get("interferer", "Interferer"),
                    format_ap_label(
                        interferer_bssid,
                        aliases,
                        row.get("strongest_interferer_ap_group", ""),
                    ),
                ),
                (
                    translations.get("interferer_ssid", "Interfering SSID"),
                    row.get("strongest_interferer_ssid", ""),
                ),
                (
                    translations.get("interferer_signal", "Interfering Signal"),
                    format_dbm_value(row.get("strongest_interferer_dbm", "")),
                ),
                (
                    translations.get("interferer_channel", "Interferer channel"),
                    format_channel_with_width_and_band(
                        row.get("strongest_interferer_channel"),
                        row.get("strongest_interferer_channel_width_mhz"),
                        row.get("strongest_interferer_band", ""),
                    ),
                ),
            ])
            overlap = format_interference_overlap(row.get("strongest_interferer_overlap", ""))
            if overlap != "-":
                rows.append((translations.get("interference_overlap", "Overlap"), overlap))
        interferer_count = format_positive_int(row.get("interferer_count", ""))
        if interferer_count and int(interferer_count) > 1:
            rows.append((translations.get("interference_contributors", "Interferers"), interferer_count))
        ignored = format_interference_ignored_counts(row, translations)
        if ignored:
            rows.append((translations.get("interference_ignored", "Ignored"), ignored))
        channel_change_notes = build_interference_channel_change_notes(row, translations, aliases)
        if channel_change_notes:
            rows.append(tooltip_section(translations.get("tooltip_section_analysis", "Analysis")))
            rows.append((translations.get("channel_change", "Channel Change"), channel_change_notes))
        return build_html_tooltip(
            translations.get("interference_title", "AP interference"),
            rows,
            "#d73027",
        )

    rows = [
        tooltip_section(translations.get("tooltip_section_identity", "Identity")),
        ("SSID", row.get("ssid", "-")),
        tooltip_section(translations.get("tooltip_section_location", "Location")),
        ("x/y", f"{format_value(row.get('x'))}, {format_value(row.get('y'))}"),
        tooltip_section(translations.get("tooltip_section_signal", "Signal")),
        (translations.get("signal", "Signal"), f"{format_value(row.get('signal_dbm'))} dBm"),
        (
            translations.get("coverage_aggregation", "Aggregation"),
            format_coverage_aggregation(row, translations),
        ),
        (translations.get("samples", "Samples"), format_coverage_samples(row)),
        (
            translations.get("scan_confidence", "Confidence"),
            format_scan_confidence_percent(row.get("scan_confidence", "")),
        ),
    ]
    reference_bssid = row.get("coverage_reference_bssid", "")
    if format_value(reference_bssid) != "-":
        rows.append(tooltip_section(translations.get("tooltip_section_reference", "Reference")))
        rows.append((
            translations.get("reference_ap", "AP"),
            format_ap_label(
                reference_bssid,
                aliases,
                row.get("coverage_reference_ap_group", ""),
            ),
        ))
    reference_channel = row.get("coverage_reference_channel", "")
    if format_value(reference_channel) != "-":
        rows.append((
            translations.get("reference_channel", "Channel"),
            format_channel_with_width_and_band(
                reference_channel,
                row.get("coverage_reference_channel_width_mhz", ""),
                row.get("coverage_reference_band", ""),
            ),
        ))

    return build_html_tooltip(
        translations.get("signal_title", "Signal coverage"),
        rows,
        "#111111",
    )


def build_channel_tooltip(row, config, translations, aliases):
    rows = [
        tooltip_section(translations.get("tooltip_section_identity", "Identity")),
        ("SSID", config.ssid),
        tooltip_section(translations.get("tooltip_section_location", "Location")),
        ("x/y", f"{format_value(row.get('x'))}, {format_value(row.get('y'))}"),
        tooltip_section(translations.get("tooltip_section_radio", "Radio")),
        (
            translations.get("reference_ap", "AP"),
            format_ap_label(row.get("bssid", ""), aliases, row.get("ap_group", "")),
        ),
        (translations.get("ap_group_role", "Role"), format_ap_role(row.get("ap_role"), translations)),
        (
            translations.get("reference_channel", "Channel"),
            format_channel_with_width_and_band(
                row.get("channel"),
                row.get("channel_width_mhz"),
                row.get("band", ""),
            ),
        ),
        (translations.get("signal", "Signal"), format_dbm_value(row.get("signal_dbm"))),
        (translations.get("samples", "Samples"), format_coverage_samples(row)),
        (
            translations.get("scan_confidence", "Confidence"),
            format_scan_confidence_percent(row.get("scan_confidence", "")),
        ),
    ]
    channel_change_note = build_single_channel_change_note(
        row,
        "",
        row.get("bssid", ""),
        row.get("ap_group", ""),
        translations,
        aliases,
    )
    if channel_change_note:
        rows.append(tooltip_section(translations.get("tooltip_section_analysis", "Analysis")))
        rows.append((translations.get("channel_change", "Channel Change"), channel_change_note))

    return build_html_tooltip(
        translations.get("channel_title", "AP channels"),
        rows,
        get_channel_color(row.get("channel", ""), get_channel_display_band(row, config.band)),
    )


def build_dominant_tooltip(row, config, translations, aliases, position_analysis):
    position_rows = build_position_tooltip_rows(position_analysis, translations, aliases)
    rows = [
        tooltip_section(translations.get("tooltip_section_identity", "Identity")),
        ("SSID", config.ssid),
        tooltip_section(translations.get("tooltip_section_location", "Location")),
        ("x/y", f"{format_value(row.get('x'))}, {format_value(row.get('y'))}"),
        tooltip_section(translations.get("tooltip_section_dominant_ap", "Dominant AP")),
        (
            translations.get("reference_ap", "AP"),
            format_ap_label(row.get("dominant_bssid", ""), aliases, row.get("dominant_ap_group", "")),
        ),
        (
            translations.get("ap_group_role", "Role"),
            format_ap_role(row.get("dominant_ap_role"), translations),
        ),
        (
            translations.get("reference_channel", "Channel"),
            format_channel_with_width_and_band(
                row.get("dominant_channel"),
                row.get("dominant_channel_width_mhz"),
                row.get("dominant_band", ""),
            ),
        ),
        (translations.get("signal", "Signal"), format_dbm_value(row.get("dominant_signal_dbm"))),
        (translations.get("samples", "Samples"), format_named_samples(row, "dominant")),
        (
            translations.get("scan_confidence", "Confidence"),
            format_scan_confidence_percent(row.get("dominant_scan_confidence", "")),
        ),
    ]
    if row.get("second_bssid", ""):
        rows.extend([
            tooltip_section(translations.get("tooltip_section_second_ap", "Second AP")),
            (
                translations.get("second_ap", "Second AP"),
                format_ap_label(row.get("second_bssid", ""), aliases, row.get("second_ap_group", "")),
            ),
            (
                translations.get("second_ap_role", "Second AP role"),
                format_ap_role(row.get("second_ap_role"), translations) if row.get("second_ap_role") else "-",
            ),
            (
                translations.get("second_channel", "Second Channel"),
                format_channel_with_width_and_band(
                    row.get("second_channel"),
                    row.get("second_channel_width_mhz"),
                    row.get("second_band", ""),
                ),
            ),
            (translations.get("second_signal", "Second Signal"), format_dbm_value(row.get("second_signal_dbm"))),
            (translations.get("second_samples", "Second Samples"), format_named_samples(row, "second")),
            (
                translations.get("second_confidence", "Second confidence"),
                format_scan_confidence_percent(row.get("second_scan_confidence", "")),
            ),
            (translations.get("signal_delta", "Delta"), f"{format_value(row.get('delta_db'))} dB"),
        ])
        if row.get("roaming_overlap"):
            rows.append((
                translations.get("roaming_overlap", "Roaming Overlap"),
                translations.get("dominant_map_roaming_overlap", "Delta <= 5 dB"),
            ))
    if position_rows:
        rows.append(tooltip_section(translations.get("tooltip_section_position", "Position")))
        rows.extend(position_rows)
    return build_html_tooltip(
        translations.get("dominant_title", "Dominant AP"),
        rows,
        "#f1c40f" if row.get("roaming_overlap") else "#34495e",
    )


def build_position_tooltip_rows(analysis, translations, aliases=None):
    if not analysis or analysis.get("status") == AP_POSITION_MISSING:
        return []

    rows = [
        (
            translations.get("ap_position_distance", "AP distance"),
            format_ap_position_distance(analysis, "dominant", translations),
        )
    ]
    nearest_group = analysis.get("nearest_ap_group", "")
    dominant_group = analysis.get("dominant_ap_group", "")
    if nearest_group and nearest_group != dominant_group:
        rows.append((
            translations.get("ap_position_nearest", "Nearest physical AP"),
            f"{format_group_label(nearest_group, aliases or {})} "
            f"({format_ap_position_distance(analysis, 'nearest', translations)})",
        ))
    rows.append((
        translations.get("ap_position_analysis", "Position analysis"),
        format_ap_position_status(analysis, translations),
    ))
    return rows


def format_channel_legend_label(row, aliases, selected_band="all"):
    band_prefix = ""
    if selected_band == "all":
        band_prefix = get_channel_band_prefix(row.get("channel", ""), get_channel_display_band(row, selected_band))
    label_prefix = f"{band_prefix} " if band_prefix else ""
    return (
        f"{label_prefix}CH {format_value(row.get('channel'))} - "
        f"{format_ap_label(row.get('bssid', ''), aliases, row.get('ap_group', ''))}"
    )


def format_group_label(group_id, aliases):
    return aliases.get(str(group_id), "") or str(group_id or "-")


def format_channel_with_width(channel, width):
    channel_label = format_value(channel)
    width_label = format_value(width)
    if width_label == "-":
        return f"CH {channel_label}"
    return f"CH {channel_label} / {width_label} MHz"


def format_channel_with_width_and_band(channel, width, band):
    channel_label = format_channel_with_width(channel, width)
    band_label = format_band_value(band)
    if band_label == "-":
        return channel_label
    return f"{channel_label} / {band_label}"


def format_band_value(band):
    value = format_value(band)
    if value in {"2.4", "5", "6"}:
        return f"{value} GHz"
    return value


def format_coverage_aggregation(row, translations):
    aggregation = str(row.get("coverage_aggregation", "") or "").strip().lower()
    if not aggregation:
        return "-"
    return translations.get(f"aggregation_{aggregation}", aggregation)


def format_coverage_samples(row):
    samples_seen = format_value(row.get("samples_seen", ""))
    samples_total = format_value(row.get("samples_total", ""))
    if samples_seen == "-" or samples_total == "-":
        return "-"
    return f"{samples_seen}/{samples_total}"


def format_dbm_value(value):
    formatted = format_value(value)
    if formatted == "-":
        return "-"
    return f"{formatted} dBm"


def format_scan_confidence_percent(value):
    try:
        confidence = float(value)
    except (TypeError, ValueError):
        return "-"

    if pd.isna(confidence):
        return "-"

    confidence = max(0.0, min(1.0, confidence)) * 100.0
    return f"{format_value(confidence)}%"


def format_interference_overlap(value):
    try:
        overlap = float(value)
    except (TypeError, ValueError):
        return "-"

    if pd.isna(overlap):
        return "-"

    return f"{format_value(max(0.0, min(1.0, overlap)) * 100.0)}%"


def format_positive_int(value):
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return ""
    return str(number) if number > 0 else ""


def format_interference_ignored_counts(row, translations):
    parts = []
    same_ap_count = format_positive_int(row.get("same_physical_ap_ignored_count", ""))
    if same_ap_count:
        parts.append(
            f"{translations.get('interference_ignored_same_ap', 'same AP')}: {same_ap_count}"
        )
    test_ap_count = format_positive_int(row.get("test_ap_ignored_count", ""))
    if test_ap_count:
        parts.append(
            f"{translations.get('interference_ignored_test_ap', 'test AP')}: {test_ap_count}"
        )
    return ", ".join(parts)


def format_ap_role(role, translations):
    return translations.get(f"ap_group_role_{normalize_ap_role(role)}", str(role or "-"))


def format_named_samples(row, prefix):
    samples_seen = format_value(row.get(f"{prefix}_samples_seen", ""))
    samples_total = format_value(row.get(f"{prefix}_samples_total", ""))
    if samples_seen == "-" or samples_total == "-":
        return "-"
    return f"{samples_seen}/{samples_total}"


def get_ap_position_warning_color(analysis):
    warnings = analysis.get("warnings", []) if analysis else []
    if not warnings:
        return ""

    if AP_POSITION_STRONG_FAR in warnings or AP_POSITION_WEAK_CLOSE in warnings:
        return "#d62728"
    return "#ff7f0e"


def format_ap_position_distance(analysis, key, translations):
    distance_m = analysis.get(f"{key}_distance_m")
    if distance_m is not None:
        return format_distance_meters(distance_m, translations.get("_measurement_system", "metric"))

    distance_px = analysis.get(f"{key}_distance_px")
    if distance_px is not None:
        return translations.get("ap_position_distance_px", "{distance} px").format(
            distance=int(round(distance_px))
        )
    return "-"


def format_ap_position_status(analysis, translations):
    warnings = analysis.get("warnings", [])
    if warnings:
        return "; ".join(
            translations.get(ap_position_warning_translation_key(warning), warning)
            for warning in warnings
        )

    status = analysis.get("status")
    if status == AP_POSITION_NO_SCALE:
        return translations.get("ap_position_no_scale", "Scale not calibrated")
    if status == AP_POSITION_OK:
        return translations.get("ap_position_ok", "Consistent")
    return "-"


def ap_position_warning_translation_key(warning):
    return {
        AP_POSITION_STRONG_FAR: "ap_position_strong_far",
        AP_POSITION_WEAK_CLOSE: "ap_position_weak_close",
        AP_POSITION_UNEXPECTED_DOMINANT: "ap_position_unexpected_dominant",
    }.get(warning, "ap_position_unknown_warning")


def build_interference_channel_change_notes(row, translations, aliases):
    notes = []
    for prefix in ("serving", "strongest_interferer"):
        if prefix == "serving":
            bssid = row.get("serving_bssid", "")
            group = row.get("serving_ap_group", "")
        else:
            bssid = row.get("strongest_interferer_bssid", "")
            group = row.get("strongest_interferer_ap_group", "")
        note = build_single_channel_change_note(
            row,
            f"{prefix}_",
            bssid,
            group,
            translations,
            aliases,
        )
        if note and note not in notes:
            notes.append(note)
    return notes


def build_single_channel_change_note(row, prefix, bssid, group, translations, aliases):
    status = str(row.get(f"{prefix}channel_change_status", ""))
    source = str(row.get(f"{prefix}channel_change_source", ""))
    if source != "manual" and status != "clean":
        return ""
    if format_value(bssid) == "-":
        return ""

    current = format_value(row.get(f"{prefix}channel_change_current_channel", ""))
    if current == "-":
        return ""

    if source == "manual":
        observed = format_value(row.get(f"{prefix}channel_change_observed_channels", ""))
        template = translations.get(
            "channel_change_manual_note",
            "{ap} uses manual analysis channel {current}; observed channels: {channels}.",
        )
        return template.format(
            ap=format_ap_label(bssid, aliases, group),
            channels=observed,
            current=current,
        )

    previous = format_value(row.get(f"{prefix}channel_change_previous_channels", ""))
    if previous == "-":
        return ""

    template = translations.get(
        "channel_change_note",
        "{ap} changed channel during the survey ({channels} -> {current}); latest channel {current} is used.",
    )
    return template.format(
        ap=format_ap_label(bssid, aliases, group),
        channels=previous,
        current=current,
    )


def format_value(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value if value not in (None, "") else "-")

    if pd.isna(number):
        return "-"
    if number.is_integer():
        return str(int(number))
    return f"{number:.1f}"
