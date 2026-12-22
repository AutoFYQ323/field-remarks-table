# -*- coding: utf-8 -*-
from ...i18n import tr
from ...qt_compat import run_exec
"""Field mapping copy UI (full version)."""
import html
from collections import Counter

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QBrush, QColor, QFont, QPalette
from qgis.PyQt.QtWidgets import (
    QDialog,
    QVBoxLayout,
    QHBoxLayout,
    QFormLayout,
    QGroupBox,
    QComboBox,
    QTableWidget,
    QTableWidgetItem,
    QPushButton,
    QCheckBox,
    QLabel,
    QHeaderView,
    QMessageBox,
    QAbstractItemView,
    QWidget,
    QFileDialog,
    QListWidget,
    QListWidgetItem,
    QDialogButtonBox,
    QScrollArea,
    QFrame,
    QSizePolicy,
)
from qgis.core import QgsLayerTreeNode, QgsProject

from .layer_utils import (
    FILTER_ALL,
    FILTER_POINT,
    FILTER_LINE,
    FILTER_POLYGON,
    FILTER_LABELS,
    list_vector_layers,
    layer_display_label,
    layer_matches_filter,
    field_type_label,
)
from .layer_source import (
    VECTOR_OPEN_FILTER,
    query_file_sublayers,
    sublayer_label,
    load_vector_layer,
    add_layer_to_project,
    LOADED_PROP,
    _FIELD_MAP_GROUP,
)
from .clipboard_source import (
    read_clipboard_text,
    ask_clipboard_crs,
    prepare_clipboard_features,
    build_clipboard_layer,
)
from .field_transfer import (
    transfer_features,
    geometry_types_compatible,
    auto_match_target_to_source,
    field_fill_stats,
    geometry_family,
)
from .mapping_store import load_mapping_config, save_mapping_config


def skip_label():
    return tr("（不映射）")


DUP_COMBO_STYLE = (
    "QComboBox { background: #ffebee; color: #c62828; font-weight: bold;"
    " border: 1px solid #e57373; }"
)
_RED = QColor("#c62828")
_GREEN = QColor("#2e7d32")
_FILE_PREFIX = "file:"


def _text_color(widget):
    palette = widget.palette()
    role = getattr(QPalette, "Text", None)
    if role is None:
        nested = getattr(QPalette, "ColorRole", None)
        role = getattr(nested, "Text", None) if nested is not None else None
    if role is None:
        return QColor("#202020")
    try:
        return palette.color(role)
    except Exception:
        return QColor("#202020")


def _foreground_role():
    nested = getattr(Qt, "ItemDataRole", None)
    if nested is not None:
        role = getattr(nested, "ForegroundRole", None)
        if role is not None:
            return role
    return getattr(Qt, "ForegroundRole", None)


def _family_of(mode):
    text = str(mode or FILTER_ALL)
    if text.startswith(_FILE_PREFIX):
        text = text.split(":", 1)[1]
    if text in (FILTER_POINT, FILTER_LINE, FILTER_POLYGON, FILTER_ALL):
        return text
    return FILTER_ALL


def _plain_label(family):
    return tr(FILTER_LABELS.get(family, "全部"))


def _file_label(family):
    return {
        FILTER_ALL: tr("全部-文件加载"),
        FILTER_POINT: tr("仅点-文件加载"),
        FILTER_LINE: tr("仅线-文件加载"),
        FILTER_POLYGON: tr("仅面-文件加载"),
    }.get(family, tr("全部-文件加载"))


class NoWheelComboBox(QComboBox):
    def wheelEvent(self, event):
        event.ignore()


class SublayerPickDialog(QDialog):
    def __init__(self, path, sublayers, parent=None):
        super().__init__(parent)
        self.path = path
        self.sublayers = sublayers
        self.selected = None
        self.setWindowTitle(tr("选择子图层"))
        self.setMinimumWidth(420)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr("文件包含多个图层，请选择要加载的图层：")))
        self.list_widget = QListWidget()
        for i, sl in enumerate(sublayers):
            self.list_widget.addItem(QListWidgetItem(sublayer_label(sl, i)))
        self.list_widget.setCurrentRow(0)
        layout.addWidget(self.list_widget)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _accept(self):
        row = self.list_widget.currentRow()
        if row < 0:
            QMessageBox.warning(self, tr("字段映射复制"), tr("请选择一个子图层。"))
            return
        self.selected = self.sublayers[row]
        self.accept()


class TransferTab(QWidget):
    def __init__(self, parent_dialog):
        super().__init__()
        self.parent_dialog = parent_dialog
        self._building_table = False
        self._syncing_filter = False
        self._fill_stats = {}
        self._fill_stats_layer_id = None
        self._saved = load_mapping_config()
        # Clipboard source layer: kept out of the project on purpose so no
        # 「剪贴板要素」layer shows up in the legend; it only appears in the
        # source list while this window lives.
        self._clip_layer = None
        self._init_ui()
        self._apply_saved_filter()
        self._apply_saved_options()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        self.layer_box = QGroupBox(tr("图层选择"))
        layer_box = self.layer_box
        layer_form = QFormLayout(layer_box)

        self.source_filter = self._make_filter_combo()
        self.target_filter = self._make_filter_combo()
        self.source_combo = QComboBox()
        self.target_combo = QComboBox()

        source_row = QHBoxLayout()
        source_row.addWidget(self.source_filter)
        source_row.addWidget(self.source_combo, 1)
        self.load_file_btn = QPushButton(tr("从文件加载…"))
        source_row.addWidget(self.load_file_btn)
        self.load_clip_btn = QPushButton(tr("从剪贴板加载"))
        self.load_clip_btn.setToolTip(
            tr('读取 QGIS「复制要素」的剪贴板（WKT/WKB 表格、GeoJSON 或纯 WKT），'
               '询问源坐标系后建成临时图层并自动选为源图层。')
        )
        source_row.addWidget(self.load_clip_btn)

        target_row = QHBoxLayout()
        target_row.addWidget(self.target_filter)
        target_row.addWidget(self.target_combo, 1)

        self.lbl_source_row = QLabel(tr("源图层"))
        self.lbl_target_row = QLabel(tr("目标图层"))
        layer_form.addRow(self.lbl_source_row, source_row)
        layer_form.addRow(self.lbl_target_row, target_row)
        layout.addWidget(layer_box)

        self.lbl_unused = QLabel(tr("未匹配源字段："))
        self.lbl_unused.setWordWrap(True)
        self.lbl_unused.setTextFormat(Qt.TextFormat.RichText)
        self.lbl_unused.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.lbl_unused.setStyleSheet(
            "background:#fafafa; border: none; padding: 2px 6px; color:#37474f;"
        )
        unused_box = QScrollArea()
        unused_box.setWidget(self.lbl_unused)
        unused_box.setWidgetResizable(True)
        unused_box.setMaximumHeight(40)
        unused_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        unused_box.setFrameShape(QFrame.Shape.StyledPanel)
        unused_box.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        unused_box.setStyleSheet(
            "QScrollArea { background:#fafafa; border: 1px solid #cfd8dc; border-radius: 4px; }"
        )
        layout.addWidget(unused_box)

        self.chk_fuzzy = QCheckBox(tr("模糊匹配"))
        self.chk_fuzzy.setChecked(True)
        self.chk_fuzzy.setToolTip(
            tr('用于「按名称自动匹配」：去掉空格/下划线后仍唯一，或一方名称包含另一方且只能唯一配对时才自动填入。')
        )
        self.chk_hide_matched = QCheckBox(tr("隐藏已匹配源字段"))
        self.chk_hide_matched.setChecked(True)
        self.chk_hide_matched.setToolTip(
            tr('开启时：已经配给某一目标字段的源字段，不再出现在其它行的下拉里。关闭后可把同一源字段配给多个目标字段，重复项会标红。')
        )

        self.auto_match_btn = QPushButton(tr("按名称自动匹配"))
        self.clear_map_btn = QPushButton(tr("清空映射"))
        self.refresh_btn = QPushButton(tr("刷新图层列表"))
        self.save_btn = QPushButton(tr("保存"))
        self.transfer_btn = QPushButton(tr("开始复制"))
        map_btn_row = QHBoxLayout()
        map_btn_row.addWidget(self.chk_fuzzy)
        map_btn_row.addWidget(self.chk_hide_matched)
        map_btn_row.addWidget(self.auto_match_btn)
        map_btn_row.addWidget(self.clear_map_btn)
        map_btn_row.addStretch()
        map_btn_row.addWidget(self.refresh_btn)
        map_btn_row.addWidget(self.save_btn)
        map_btn_row.addWidget(self.transfer_btn)
        layout.addLayout(map_btn_row)

        self.mapping_table = QTableWidget(0, 4)
        self.mapping_table.setHorizontalHeaderLabels(
            [tr("目标字段"), tr("目标类型"), tr("目标别名"), tr("源字段")]
        )
        self.mapping_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.mapping_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.mapping_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.mapping_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.mapping_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.mapping_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.mapping_table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.mapping_table.setMinimumSize(0, 0)
        layout.addWidget(self.mapping_table, 1)

        self.opt_box = QGroupBox(tr("复制选项"))
        opt_box = self.opt_box
        opt_layout = QHBoxLayout(opt_box)
        self.only_selected_cb = QCheckBox(tr("仅复制源图层中选中的要素"))
        self.reproject_cb = QCheckBox(tr("坐标系不同时自动重投影到目标图层"))
        self.reproject_cb.setChecked(True)
        opt_layout.addWidget(self.only_selected_cb)
        opt_layout.addWidget(self.reproject_cb)
        opt_layout.addStretch()
        layout.addWidget(opt_box)

        self.source_filter.currentIndexChanged.connect(self._on_source_filter_changed)
        self.target_filter.currentIndexChanged.connect(self._on_target_filter_changed)
        self.source_combo.currentIndexChanged.connect(self._on_layer_changed)
        self.target_combo.currentIndexChanged.connect(self._on_layer_changed)
        self.chk_hide_matched.toggled.connect(self._rebuild_source_combos)
        self.auto_match_btn.clicked.connect(self._auto_match)
        self.clear_map_btn.clicked.connect(self._clear_mapping)
        self.refresh_btn.clicked.connect(self._refresh_all)
        self.save_btn.clicked.connect(self._save_clicked)
        self.load_file_btn.clicked.connect(self._load_from_file)
        self.load_clip_btn.clicked.connect(self._load_from_clipboard)
        self.transfer_btn.clicked.connect(self._run_transfer)

    def apply_language(self):
        self.layer_box.setTitle(tr("图层选择"))
        self.lbl_source_row.setText(tr("源图层"))
        self.lbl_target_row.setText(tr("目标图层"))
        self.load_file_btn.setText(tr("从文件加载…"))
        self.load_clip_btn.setText(tr("从剪贴板加载"))
        self.load_clip_btn.setToolTip(
            tr('读取 QGIS「复制要素」的剪贴板（WKT/WKB 表格、GeoJSON 或纯 WKT），'
               '询问源坐标系后建成临时图层并自动选为源图层。')
        )
        self.chk_fuzzy.setText(tr("模糊匹配"))
        self.chk_fuzzy.setToolTip(
            tr('用于「按名称自动匹配」：去掉空格/下划线后仍唯一，或一方名称包含另一方且只能唯一配对时才自动填入。')
        )
        self.chk_hide_matched.setText(tr("隐藏已匹配源字段"))
        self.chk_hide_matched.setToolTip(
            tr('开启时：已经配给某一目标字段的源字段，不再出现在其它行的下拉里。关闭后可把同一源字段配给多个目标字段，重复项会标红。')
        )
        self.auto_match_btn.setText(tr("按名称自动匹配"))
        self.clear_map_btn.setText(tr("清空映射"))
        self.refresh_btn.setText(tr("刷新图层列表"))
        self.save_btn.setText(tr("保存"))
        self.transfer_btn.setText(tr("开始复制"))
        self.mapping_table.setHorizontalHeaderLabels(
            [tr("目标字段"), tr("目标类型"), tr("目标别名"), tr("源字段")]
        )
        self.opt_box.setTitle(tr("复制选项"))
        self.only_selected_cb.setText(tr("仅复制源图层中选中的要素"))
        self.reproject_cb.setText(tr("坐标系不同时自动重投影到目标图层"))
        self._rebuild_filters()
        self.refresh_layers()
        self._rebuild_source_combos()

    def _make_filter_combo(self):
        combo = QComboBox()
        for key in (FILTER_ALL, FILTER_POINT, FILTER_LINE, FILTER_POLYGON):
            combo.addItem(tr(FILTER_LABELS[key]), key)
        return combo

    def _filter_mode(self, combo):
        return combo.currentData() or FILTER_ALL

    def _in_field_map_group(self, layer):
        if layer is None:
            return False
        try:
            node = QgsProject.instance().layerTreeRoot().findLayer(layer.id())
        except Exception:
            return False
        parent = node
        shown = tr(_FIELD_MAP_GROUP)
        while parent is not None:
            try:
                parent = parent.parent()
            except Exception:
                return False
            if parent is None:
                return False
            try:
                if parent.nodeType() != QgsLayerTreeNode.NodeType.NodeGroup:
                    continue
                name = parent.name() or ""
            except Exception:
                continue  # nosec B112
            if name in (_FIELD_MAP_GROUP, shown):
                return True
        return False

    def _loaded_here(self, layer):
        if layer is None:
            return False
        clip = getattr(self, "_clip_layer", None)
        if clip is not None:
            try:
                if layer.id() == clip.id():
                    return True
            except Exception:
                pass  # nosec B110
        try:
            if str(layer.customProperty(LOADED_PROP) or "") == "1":
                return True
        except Exception:
            pass  # nosec B110
        return self._in_field_map_group(layer)

    def _file_layers(self):
        found = []
        seen = set()
        for layer in list_vector_layers(FILTER_ALL):
            if self._loaded_here(layer):
                found.append(layer)
                seen.add(layer.id())
        clip = self._clip_layer
        if clip is not None and clip.id() not in seen and self._loaded_here(clip):
            found.append(clip)
        return found

    def _file_families(self):
        found = set()
        for layer in self._file_layers():
            family = geometry_family(layer)
            if family:
                found.add(family)
        return found

    def _layer_matches_mode(self, layer, mode):
        family = _family_of(mode)
        if str(mode or "").startswith(_FILE_PREFIX) and not self._loaded_here(layer):
            return False
        if family == FILTER_ALL:
            return True
        return geometry_family(layer) == family or layer_matches_filter(layer, family)

    def _paint_layer_item(self, combo, layer):
        role = _foreground_role()
        if role is None or combo.count() < 1:
            return
        color = _RED if self._loaded_here(layer) else _GREEN
        combo.setItemData(combo.count() - 1, QBrush(color), role)

    def _select_mode(self, combo, mode):
        mode = str(mode or FILTER_ALL)
        index = combo.findData(mode)
        if index < 0:
            index = combo.findData(_family_of(mode))
        if index < 0:
            index = 0
        combo.setCurrentIndex(index)

    def _preferred_source_mode(self, family):
        family = _family_of(family)
        files = self._file_layers()
        if family == FILTER_ALL:
            if files:
                return _FILE_PREFIX + FILTER_ALL
            return FILTER_ALL
        if family in self._file_families():
            return _FILE_PREFIX + family
        return family

    def _rebuild_filters(self):
        source_mode = self.source_filter.currentData() or FILTER_ALL
        target_mode = self.target_filter.currentData() or FILTER_ALL
        families = self._file_families()
        files = self._file_layers()
        self._syncing_filter = True
        self.source_filter.blockSignals(True)
        self.target_filter.blockSignals(True)
        self.source_filter.clear()
        self.target_filter.clear()
        for family in (FILTER_ALL, FILTER_POINT, FILTER_LINE, FILTER_POLYGON):
            self.source_filter.addItem(_plain_label(family), family)
            self.target_filter.addItem(_plain_label(family), family)
        if files:
            self.source_filter.addItem(_file_label(FILTER_ALL), _FILE_PREFIX + FILTER_ALL)
            for family in (FILTER_POINT, FILTER_LINE, FILTER_POLYGON):
                if family in families:
                    self.source_filter.addItem(_file_label(family), _FILE_PREFIX + family)
        self._select_mode(self.source_filter, source_mode)
        self._select_mode(self.target_filter, _family_of(target_mode))
        self.source_filter.blockSignals(False)
        self.target_filter.blockSignals(False)
        self._syncing_filter = False

    def _refresh_all(self):
        self._rebuild_filters()
        self.refresh_layers()

    def _apply_saved_filter(self):
        mode = self._saved.get("filter_mode")
        idx = self.source_filter.findData(mode)
        if idx < 0:
            return
        self._syncing_filter = True
        self.source_filter.blockSignals(True)
        self.target_filter.blockSignals(True)
        self.source_filter.setCurrentIndex(idx)
        self.target_filter.setCurrentIndex(idx)
        self.source_filter.blockSignals(False)
        self.target_filter.blockSignals(False)
        self._syncing_filter = False

    def _apply_saved_options(self):
        if "only_selected" in self._saved:
            self.only_selected_cb.setChecked(bool(self._saved["only_selected"]))
        if "reproject" in self._saved:
            self.reproject_cb.setChecked(bool(self._saved["reproject"]))
        if "fuzzy_match" in self._saved:
            self.chk_fuzzy.setChecked(bool(self._saved["fuzzy_match"]))
        if "hide_matched" in self._saved:
            self.chk_hide_matched.blockSignals(True)
            self.chk_hide_matched.setChecked(bool(self._saved["hide_matched"]))
            self.chk_hide_matched.blockSignals(False)

    def _on_source_filter_changed(self, index):
        if self._syncing_filter:
            return
        family = _family_of(self.source_filter.currentData())
        self._syncing_filter = True
        self._select_mode(self.target_filter, family)
        self._syncing_filter = False
        self.refresh_layers()

    def _on_target_filter_changed(self, index):
        if self._syncing_filter:
            return
        mode = self._preferred_source_mode(self.target_filter.currentData())
        self._syncing_filter = True
        self._select_mode(self.source_filter, mode)
        self._syncing_filter = False
        self.refresh_layers()

    def refresh_layers(self):
        current_source = self.source_combo.currentData()
        current_target = self.target_combo.currentData()

        self._rebuild_filters()
        self.source_combo.blockSignals(True)
        self.target_combo.blockSignals(True)
        self.source_combo.clear()
        self.target_combo.clear()

        source_mode = self._filter_mode(self.source_filter)
        target_mode = _family_of(self._filter_mode(self.target_filter))
        for layer in list_vector_layers(FILTER_ALL):
            if not self._layer_matches_mode(layer, source_mode):
                continue
            self.source_combo.addItem(layer_display_label(layer, with_count=True), layer.id())
            self._paint_layer_item(self.source_combo, layer)
        # The clipboard layer is not in the project: add it to the source list
        # only, so users can map from it without a stray legend layer.
        clip = self._clip_layer
        if clip is not None and self._layer_matches_mode(clip, source_mode):
            self.source_combo.addItem(layer_display_label(clip, with_count=True), clip.id())
            self._paint_layer_item(self.source_combo, clip)
        for layer in list_vector_layers(target_mode):
            self.target_combo.addItem(layer_display_label(layer), layer.id())
            self._paint_layer_item(self.target_combo, layer)

        if not self._restore_combo(self.source_combo, current_source):
            self._restore_layer_combo(
                self.source_combo,
                self._saved.get("source_layer_id"),
                self._saved.get("source_layer_name"),
            )
        if not self._restore_combo(self.target_combo, current_target):
            self._restore_layer_combo(
                self.target_combo,
                self._saved.get("target_layer_id"),
                self._saved.get("target_layer_name"),
            )

        self.source_combo.blockSignals(False)
        self.target_combo.blockSignals(False)
        self._rebuild_mapping_table()

    def _restore_combo(self, combo, layer_id):
        if not layer_id:
            return False
        idx = combo.findData(layer_id)
        if idx >= 0:
            combo.setCurrentIndex(idx)
            return True
        return False

    def _restore_layer_combo(self, combo, layer_id, layer_name):
        if self._restore_combo(combo, layer_id):
            return True
        if layer_name:
            clip = self._clip_layer
            for i in range(combo.count()):
                item_id = combo.itemData(i)
                layer = QgsProject.instance().mapLayer(item_id)
                if layer is None and clip is not None and item_id == clip.id():
                    layer = clip
                if layer is not None and layer.name() == layer_name:
                    combo.setCurrentIndex(i)
                    return True
        combo.setCurrentIndex(-1)
        return False

    def _current_layer(self, combo):
        layer_id = combo.currentData()
        if not layer_id:
            return None
        clip = self._clip_layer
        if clip is not None and layer_id == clip.id():
            return clip
        return QgsProject.instance().mapLayer(layer_id)

    def _on_layer_changed(self):
        self._rebuild_mapping_table()

    def _source_field_names(self):
        layer = self._current_layer(self.source_combo)
        if not layer:
            return []
        return [f.name() for f in layer.fields()]

    def _source_fill_stats(self):
        layer = self._current_layer(self.source_combo)
        if not layer:
            self._fill_stats = {}
            self._fill_stats_layer_id = None
            return {}
        if self._fill_stats_layer_id == layer.id() and self._fill_stats:
            return self._fill_stats
        self._fill_stats = field_fill_stats(layer)
        self._fill_stats_layer_id = layer.id()
        return self._fill_stats

    def _source_field_label(self, name):
        filled, total = self._source_fill_stats().get(name, (0, 0))
        return "{}({}/{})".format(name, filled, total)

    def _make_source_combo(self, keep_name="", used_others=None):
        combo = NoWheelComboBox()
        combo.addItem(skip_label(), "")
        hide_used = self.chk_hide_matched.isChecked()
        used_others = used_others or set()
        for src_name in self._source_field_names():
            if hide_used and src_name and src_name != keep_name and src_name in used_others:
                continue
            combo.addItem(self._source_field_label(src_name), src_name)
        if keep_name and combo.findData(keep_name) < 0:
            combo.addItem(self._source_field_label(keep_name), keep_name)
        combo.currentIndexChanged.connect(self._on_mapping_combo_changed)
        return combo

    def _on_mapping_combo_changed(self):
        if self._building_table:
            return
        self._rebuild_source_combos()

    def _rebuild_source_combos(self):
        if self._building_table:
            return
        rows = list(self._iter_mapping_combos())
        used_map = {row: combo.currentData() or "" for row, combo in rows}
        self._building_table = True
        for row, _combo in rows:
            keep = used_map.get(row) or ""
            used_others = set(name for other, name in used_map.items() if other != row and name)
            new_combo = self._make_source_combo(keep_name=keep, used_others=used_others)
            idx = new_combo.findData(keep) if keep else 0
            new_combo.blockSignals(True)
            new_combo.setCurrentIndex(idx if idx >= 0 else 0)
            new_combo.blockSignals(False)
            self.mapping_table.setCellWidget(row, 3, new_combo)
        self._building_table = False
        self._refresh_mapping_status()

    def _refresh_mapping_status(self):
        source_names = self._source_field_names()
        used = []
        for _row, combo in self._iter_mapping_combos():
            used.append(combo.currentData() or "")
        counts = Counter(name for name in used if name)
        dup_names = {name for name, count in counts.items() if count > 1}
        normal = _text_color(self)

        for row, combo in self._iter_mapping_combos():
            name = combo.currentData() or ""
            item = self.mapping_table.item(row, 0)
            if item is not None:
                font = QFont(item.font())
                font.setBold(not name)
                item.setFont(font)
                item.setForeground(QBrush(_RED if not name else normal))
            if name in dup_names:
                combo.setStyleSheet(DUP_COMBO_STYLE)
                combo.setToolTip(
                    tr("源字段「{}」已被 {} 个目标字段使用").format(name, counts[name])
                )
            else:
                combo.setStyleSheet("")
                combo.setToolTip(self._source_field_label(name) if name else "")

        lines = []
        unused = [name for name in source_names if name not in counts]
        if self._current_layer(self.source_combo) is None:
            lines.append(tr("未匹配源字段：请先选择源图层"))
        elif not unused:
            lines.append(tr("未匹配源字段：无"))
        else:
            parts = [
                '<span style="color:#37474f;">{}</span>'.format(html.escape(name))
                for name in unused
            ]
            lines.append(tr("未匹配源字段（{}）：{}").format(len(unused), "、".join(parts)))

        if dup_names:
            dup_parts = [
                '<span style="color:#c62828; font-weight:bold;">{}（{}）</span>'.format(
                    html.escape(name), counts[name]
                )
                for name in source_names
                if name in dup_names
            ]
            lines.append(
                tr("重复使用源字段（{}）：{}").format(len(dup_names), "、".join(dup_parts))
            )
        self.lbl_unused.setText("<br>".join(lines))

    def _rebuild_mapping_table(self):
        self._building_table = True
        self._fill_stats = {}
        self._fill_stats_layer_id = None
        target_layer = self._current_layer(self.target_combo)
        self.mapping_table.setRowCount(0)

        if target_layer is None:
            self._building_table = False
            self._refresh_mapping_status()
            return

        fields = target_layer.fields()
        self.mapping_table.setRowCount(len(fields))
        for row, field in enumerate(fields):
            self.mapping_table.setItem(row, 0, QTableWidgetItem(field.name()))
            self.mapping_table.setItem(row, 1, QTableWidgetItem(field_type_label(field)))
            alias = field.alias() or "—"
            self.mapping_table.setItem(row, 2, QTableWidgetItem(alias if alias else "—"))

            combo = self._make_source_combo()
            saved_src = (self._saved.get("mapping") or {}).get(field.name())
            combo.blockSignals(True)
            if saved_src:
                saved_idx = combo.findData(saved_src)
                if saved_idx >= 0:
                    combo.setCurrentIndex(saved_idx)
            combo.blockSignals(False)
            self.mapping_table.setCellWidget(row, 3, combo)

        self._building_table = False
        self._rebuild_source_combos()

    def _iter_mapping_combos(self):
        for row in range(self.mapping_table.rowCount()):
            combo = self.mapping_table.cellWidget(row, 3)
            if combo is not None:
                yield row, combo

    def _auto_match(self):
        target_layer = self._current_layer(self.target_combo)
        if target_layer is None:
            return
        target_names = [field.name() for field in target_layer.fields()]
        mapping = auto_match_target_to_source(
            target_names,
            self._source_field_names(),
            fuzzy=self.chk_fuzzy.isChecked(),
        )
        source_names = self._source_field_names()
        self._building_table = True
        for row, combo in self._iter_mapping_combos():
            src_name = mapping.get(target_names[row], "")
            combo.blockSignals(True)
            combo.clear()
            combo.addItem(skip_label(), "")
            for src_opt in source_names:
                combo.addItem(self._source_field_label(src_opt), src_opt)
            idx = combo.findData(src_name) if src_name else 0
            combo.setCurrentIndex(idx if idx >= 0 else 0)
            combo.blockSignals(False)
        self._building_table = False
        self._rebuild_source_combos()

    def _clear_mapping(self):
        self._building_table = True
        for _, combo in self._iter_mapping_combos():
            combo.setCurrentIndex(0)
        self._building_table = False
        self._rebuild_source_combos()

    def _collect_mapping(self):
        target_layer = self._current_layer(self.target_combo)
        if target_layer is None:
            return {}
        mapping = {}
        fields = target_layer.fields()
        for row, combo in self._iter_mapping_combos():
            src_name = combo.currentData()
            if src_name:
                mapping[fields.at(row).name()] = src_name
        return mapping

    def _collect_mapping_for_save(self):
        mapping = dict(self._saved.get("mapping") or {})
        target_layer = self._current_layer(self.target_combo)
        if target_layer is None:
            return mapping
        fields = target_layer.fields()
        for row, combo in self._iter_mapping_combos():
            mapping[fields.at(row).name()] = combo.currentData() or ""
        return mapping

    def _build_save_payload(self):
        source = self._current_layer(self.source_combo)
        target = self._current_layer(self.target_combo)
        return {
            "filter_mode": self._filter_mode(self.source_filter),
            "source_layer_id": source.id() if source else "",
            "source_layer_name": source.name() if source else "",
            "target_layer_id": target.id() if target else "",
            "target_layer_name": target.name() if target else "",
            "mapping": self._collect_mapping_for_save(),
            "only_selected": self.only_selected_cb.isChecked(),
            "reproject": self.reproject_cb.isChecked(),
            "fuzzy_match": self.chk_fuzzy.isChecked(),
            "hide_matched": self.chk_hide_matched.isChecked(),
        }

    def _persist_config(self, silent=True):
        payload = self._build_save_payload()
        ok, error = save_mapping_config(payload)
        if ok:
            self._saved = payload
        return ok, error

    def _save_clicked(self):
        ok, error = self._persist_config()
        if ok:
            QMessageBox.information(self, tr("字段映射复制"), tr("已保存当前图层选择和字段映射。"))
        else:
            QMessageBox.critical(self, tr("字段映射复制"), tr("保存失败：{}").format(error))

    def _load_from_file(self):
        path, _ = QFileDialog.getOpenFileName(self, tr("选择矢量文件"), "", VECTOR_OPEN_FILTER)
        if not path:
            return

        sublayers = query_file_sublayers(path)
        if not sublayers:
            QMessageBox.warning(
                self,
                tr("字段映射复制"),
                tr('无法读取该文件或未包含矢量图层。\nKMZ 已尝试直接打开、读取压缩包内 KML，以及解压后再读。\n请确认文件能被 QGIS「数据源管理器」打开。'),
            )
            return

        sublayer = sublayers[0]
        if len(sublayers) > 1:
            dlg = SublayerPickDialog(path, sublayers, self)
            if run_exec(dlg) != QDialog.DialogCode.Accepted:
                return
            sublayer = dlg.selected

        layer, error = load_vector_layer(path, sublayer)
        if layer is None:
            QMessageBox.critical(self, tr("字段映射复制"), error)
            return

        add_layer_to_project(layer)
        self._rebuild_filters()
        self.refresh_layers()
        idx = self.source_combo.findData(layer.id())
        if idx >= 0:
            self.source_combo.setCurrentIndex(idx)
        QMessageBox.information(self, tr("字段映射复制"), tr("已加载图层：{}").format(layer.name()))

    def _select_loaded_source(self, layer):
        """Put a freshly loaded layer into the source combo, relaxing the filter."""
        self._rebuild_filters()
        if not self._layer_matches_mode(layer, self._filter_mode(self.source_filter)):
            mode = self._preferred_source_mode(geometry_family(layer) or FILTER_ALL)
            idx = self.source_filter.findData(mode)
            if idx < 0:
                idx = self.source_filter.findData(FILTER_ALL)
            if idx >= 0 and idx != self.source_filter.currentIndex():
                self.source_filter.setCurrentIndex(idx)
            else:
                self.refresh_layers()
        else:
            self.refresh_layers()
        idx = self.source_combo.findData(layer.id())
        if idx >= 0:
            self.source_combo.setCurrentIndex(idx)

    def _load_from_clipboard(self):
        """Build an in-memory source layer from the QGIS Copy-Features clipboard."""
        prepared, error = prepare_clipboard_features(read_clipboard_text())
        if error:
            QMessageBox.warning(self, tr("字段映射复制"), error)
            return

        crs = ask_clipboard_crs(self)
        if crs is None:
            return
        if not crs.isValid():
            QMessageBox.warning(self, tr("字段映射复制"), tr("请指定有效的坐标系。"))
            return

        layer, info, error = build_clipboard_layer(prepared, crs)
        if error or layer is None:
            QMessageBox.critical(
                self, tr("字段映射复制"), error or tr("无法创建临时图层。")
            )
            return

        # Deliberately NOT added to the project: no 「剪贴板要素」 layer in the
        # legend. It lives only in this window's source list until it closes.
        self._clip_layer = layer
        self._select_loaded_source(layer)

        lines = [
            tr("已从剪贴板加载 {} 条要素，已作为源图层（不放进图层列表）。").format(info["added"]),
            tr("坐标系：{}。").format(info["crs_text"] or tr("未指定")),
        ]
        if info["skipped_empty"]:
            lines.append(tr("跳过空几何 {} 条。").format(info["skipped_empty"]))
        if info["skipped_invalid"]:
            lines.append(tr("跳过无法识别的几何 {} 条。").format(info["skipped_invalid"]))
        if info["skipped_other"]:
            lines.append(tr("跳过几何类型不同的要素 {} 条。").format(info["skipped_other"]))
        QMessageBox.information(self, tr("字段映射复制"), "\n".join(lines))

    def _run_transfer(self):
        self._persist_config(silent=True)

        source_layer = self._current_layer(self.source_combo)
        target_layer = self._current_layer(self.target_combo)

        if source_layer is None or target_layer is None:
            QMessageBox.warning(self, tr("字段映射复制"), tr("请先选择源图层和目标图层。"))
            return
        if source_layer.id() == target_layer.id():
            QMessageBox.warning(self, tr("字段映射复制"), tr("源图层与目标图层不能相同。"))
            return

        allow_mismatch = False
        if not geometry_types_compatible(source_layer, target_layer):
            reply = QMessageBox.question(
                self, tr("字段映射复制"), tr("源与目标几何类型不同，仍要继续吗？"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
            allow_mismatch = True

        mapping = self._collect_mapping()
        if not mapping:
            reply = QMessageBox.question(
                self, tr("字段映射复制"), tr("未配置字段映射，将只复制几何。是否继续？"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

        result = transfer_features(
            source_layer, target_layer, mapping,
            only_selected=self.only_selected_cb.isChecked(),
            reproject=self.reproject_cb.isChecked(),
            allow_mismatch=allow_mismatch,
        )

        if result["success"]:
            msg = tr("成功复制 {} 条要素到「{}」。").format(result["copied"], target_layer.name())
            if result["skipped"]:
                msg += tr("\n跳过 {} 条。").format(result["skipped"])
            QMessageBox.information(self, tr("字段映射复制"), msg)
        else:
            QMessageBox.critical(self, tr("字段映射复制"), tr("复制失败：\n") + "\n".join(result["errors"]))
