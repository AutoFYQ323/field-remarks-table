# -*- coding: utf-8 -*-
from ...i18n import tr
"""Core feature transfer logic with field mapping and type coercion."""

import re

from qgis.PyQt.QtCore import QVariant, NULL
from qgis.core import (
    QgsFeature,
    QgsFeatureRequest,
    QgsGeometry,
    QgsCoordinateTransform,
    QgsProject,
    QgsWkbTypes,
    QgsMessageLog,
    Qgis,
)

LOG_TAG = "字段备注表"
_FIELD_SEP_RE = re.compile(r"[\s_\-]+")


def _log(message, level=Qgis.MessageLevel.Info):
    QgsMessageLog.logMessage(message, LOG_TAG, level)


def normalize_field_name(name):
    return _FIELD_SEP_RE.sub("", (name or "").strip().casefold())


def _name_strong_enough(text):
    if not text:
        return False
    cjk = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
    if cjk:
        return len(text) >= 2
    return len(text) >= 3


def _unique_assign(left_names, right_names, pred):
    """Assign left→right only when each side has exactly one remaining candidate."""
    left_cands = {}
    for left in left_names:
        left_cands[left] = [right for right in right_names if pred(left, right)]
    assigned = {}
    for left, cands in left_cands.items():
        if len(cands) != 1:
            continue
        right = cands[0]
        owners = [name for name, cs in left_cands.items() if right in cs]
        if len(owners) == 1:
            assigned[left] = right
    return assigned


def auto_match_target_to_source(target_names, source_names, fuzzy=True):
    """Return dict target_name -> source_name. Auto-match is one-to-one."""
    used_targets = set()
    used_sources = set()
    result = {}

    def remaining_targets():
        return [name for name in target_names if name and name not in used_targets]

    def remaining_sources():
        return [name for name in source_names if name and name not in used_sources]

    def take(mapping):
        for target, source in mapping.items():
            if target in used_targets or source in used_sources:
                continue
            used_targets.add(target)
            used_sources.add(source)
            result[target] = source

    exact = {}
    for target in remaining_targets():
        for source in remaining_sources():
            if target == source and source not in exact.values():
                exact[target] = source
                break
    take(exact)

    take(_unique_assign(
        remaining_targets(),
        remaining_sources(),
        lambda target, source: target.casefold() == source.casefold(),
    ))

    if not fuzzy:
        return result

    take(_unique_assign(
        remaining_targets(),
        remaining_sources(),
        lambda target, source: bool(normalize_field_name(target))
        and normalize_field_name(target) == normalize_field_name(source),
    ))

    def pred_contains(target, source):
        left = normalize_field_name(target)
        right = normalize_field_name(source)
        if not left or not right or left == right:
            return False
        shorter, longer = (left, right) if len(left) <= len(right) else (right, left)
        if not _name_strong_enough(shorter):
            return False
        return shorter in longer

    take(_unique_assign(remaining_targets(), remaining_sources(), pred_contains))
    return result


def value_has_content(value):
    if value is None or value is NULL:
        return False
    if isinstance(value, QVariant):
        if value.isNull():
            return False
        value = value.value()
        if value is None or value is NULL:
            return False
    if isinstance(value, str) and not value.strip():
        return False
    return True


def field_fill_stats(layer):
    """Return {field_name: (filled_count, total_count)} for a vector layer."""
    if layer is None:
        return {}
    try:
        names = [field.name() for field in layer.fields()]
    except Exception:
        return {}
    if not names:
        return {}
    filled = [0] * len(names)
    total = 0
    try:
        request = QgsFeatureRequest().setFlags(QgsFeatureRequest.Flag.NoGeometry)
        request.setSubsetOfAttributes(list(range(len(names))))
        features = layer.getFeatures(request)
    except Exception:
        features = layer.getFeatures()
    for feature in features:
        total += 1
        for index in range(len(names)):
            try:
                value = feature.attribute(index)
            except Exception:
                value = None
            if value_has_content(value):
                filled[index] += 1
    return {names[index]: (filled[index], total) for index in range(len(names))}


def geometry_family(layer):
    """point, line, polygon, or an empty string when the layer has no simple geometry."""
    if layer is None:
        return ""
    try:
        kind = QgsWkbTypes.geometryType(layer.wkbType())
    except Exception:
        return ""
    if kind == QgsWkbTypes.GeometryType.PointGeometry:
        return "point"
    if kind == QgsWkbTypes.GeometryType.LineGeometry:
        return "line"
    if kind == QgsWkbTypes.GeometryType.PolygonGeometry:
        return "polygon"
    return ""


def geometry_type_label(layer):
    try:
        return QgsWkbTypes.displayString(layer.wkbType())
    except Exception:
        return ""


def geometry_types_compatible(source_layer, target_layer):
    source = geometry_family(source_layer)
    target = geometry_family(target_layer)
    if not source or not target:
        return True
    return source == target


def coerce_value(value, target_field):
    """Convert a QVariant value to something assignable to target_field."""
    if value is NULL or value is None:
        return NULL

    target_type = target_field.type()

    try:
        if target_type in (
            QVariant.Int,
            QVariant.UInt,
            QVariant.LongLong,
            QVariant.ULongLong,
        ):
            if isinstance(value, bool):
                number = int(value)
            elif isinstance(value, (int, float)):
                number = int(value)
            else:
                text = str(value).strip()
                if text == "":
                    return NULL
                if "." in text:
                    number = int(float(text))
                else:
                    number = int(text)
            if target_type in (QVariant.Int, QVariant.UInt):
                if number > 2147483647 or number < -2147483648:
                    return NULL
            if target_type in (QVariant.UInt, QVariant.ULongLong) and number < 0:
                return NULL
            return number

        if target_type == QVariant.Double:
            if isinstance(value, bool):
                return float(int(value))
            if isinstance(value, (int, float)):
                return float(value)
            text = str(value).strip()
            if text == "":
                return NULL
            return float(text)

        if target_type == QVariant.String:
            if value is NULL or value is None:
                return NULL
            return _fit_text(str(value), target_field)

        if target_type == QVariant.Bool:
            if isinstance(value, bool):
                return value
            if isinstance(value, (int, float)):
                return bool(value)
            text = str(value).strip().lower()
            if text in ("1", "true", "yes", "y", tr("是")):
                return True
            if text in ("0", "false", "no", "n", tr("否"), ""):
                return False
            return bool(value)

        return value
    except (TypeError, ValueError, OverflowError):
        return NULL


def _fit_text(text, field):
    """Shapefile string width is a byte length. A long value would reject the whole batch."""
    try:
        limit = int(field.length() or 0)
    except Exception:
        limit = 0
    if limit <= 0:
        return text
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[:limit].decode("utf-8", errors="ignore")


def _wkb_flag(name, wkb):
    if wkb is None:
        return False
    probe = getattr(QgsWkbTypes, name, None)
    if not callable(probe):
        return False
    try:
        return bool(probe(wkb))
    except Exception:
        return False


def _with_measure(geom, method, value):
    try:
        abstract = geom.get()
        if abstract is not None and hasattr(abstract, method):
            getattr(abstract, method)(value)
            return geom
    except Exception:
        pass  # nosec B110
    try:
        abstract = geom.constGet().clone()
        getattr(abstract, method)(value)
        return QgsGeometry(abstract)
    except Exception:
        return geom


def _geometry_needs_adapt(target_wkb):
    if target_wkb is None:
        return False
    try:
        kind = QgsWkbTypes.geometryType(target_wkb)
    except Exception:
        return True
    unknown = getattr(QgsWkbTypes.GeometryType, "UnknownGeometry", None)
    none = getattr(QgsWkbTypes.GeometryType, "NullGeometry", None)
    if unknown is not None and kind == unknown:
        return False
    if none is not None and kind == none:
        return False
    return True


def adapt_geometry(geometry, target_wkb):
    """Drop Z/M and match single/multi so a shapefile can accept the geometry."""
    if geometry is None or geometry.isEmpty():
        return None
    geom = QgsGeometry(geometry)
    if geom.isEmpty():
        return None
    try:
        source_wkb = geom.wkbType()
    except Exception:
        return geom
    if _wkb_flag("hasZ", source_wkb) and not _wkb_flag("hasZ", target_wkb):
        try:
            geom.dropZValue()
        except Exception:
            pass  # nosec B110
    if _wkb_flag("hasM", source_wkb) and not _wkb_flag("hasM", target_wkb):
        try:
            geom.dropMValue()
        except Exception:
            pass  # nosec B110
    try:
        source_wkb = geom.wkbType()
    except Exception:
        source_wkb = None
    if _wkb_flag("hasZ", target_wkb) and not _wkb_flag("hasZ", source_wkb):
        geom = _with_measure(geom, "addZValue", 0.0)
    if _wkb_flag("hasM", target_wkb) and not _wkb_flag("hasM", source_wkb):
        geom = _with_measure(geom, "addMValue", 0.0)
    try:
        source_wkb = geom.wkbType()
    except Exception:
        source_wkb = None
    target_multi = _wkb_flag("isMultiType", target_wkb)
    source_multi = _wkb_flag("isMultiType", source_wkb)
    if target_multi and not source_multi:
        try:
            geom.convertToMultiType()
        except Exception:
            pass  # nosec B110
    elif source_multi and not target_multi:
        converted = False
        try:
            converted = bool(geom.convertToSingleType())
        except Exception:
            converted = False
        if not converted:
            try:
                parts = geom.asGeometryCollection()
            except Exception:
                parts = []
            if len(parts) != 1:
                return None
            geom = QgsGeometry(parts[0])
    if geom is None or geom.isEmpty():
        return None
    return geom


def transform_geometry(geometry, source_crs, target_crs):
    if geometry is None or geometry.isEmpty():
        return geometry
    if source_crs == target_crs:
        return QgsGeometry(geometry)
    transform = QgsCoordinateTransform(
        source_crs, target_crs, QgsProject.instance()
    )
    geom = QgsGeometry(geometry)
    geom.transform(transform)
    return geom


def transfer_features(
    source_layer,
    target_layer,
    mapping_by_target_name,
    only_selected=False,
    reproject=True,
    allow_mismatch=False,
):
    """
    Copy features from source_layer to target_layer using field mapping.

    Writes through the data provider so a shapefile gets real feature ids.
    Returns dict with keys: success, copied, skipped, errors (list of str)
    """
    result = {
        "success": False,
        "copied": 0,
        "skipped": 0,
        "errors": [],
    }

    if source_layer is None or target_layer is None:
        result["errors"].append(tr("源图层或目标图层未选择。"))
        return result

    if source_layer.id() == target_layer.id():
        result["errors"].append(tr("源图层与目标图层不能是同一个。"))
        return result

    if not allow_mismatch and not geometry_types_compatible(source_layer, target_layer):
        result["errors"].append(
            tr("几何类型不兼容：源={}，目标={}。").format(
                geometry_type_label(source_layer),
                geometry_type_label(target_layer),
            )
        )
        return result

    source_fields = source_layer.fields()
    target_fields = target_layer.fields()

    if only_selected:
        try:
            features = list(source_layer.getSelectedFeatures())
        except Exception:
            features = []
        if not features:
            result["errors"].append(tr("源图层没有选中的要素。"))
            return result
    else:
        try:
            features = list(source_layer.getFeatures())
        except Exception:
            features = []

    if not features:
        result["errors"].append(tr("源图层没有可复制的要素。"))
        return result

    try:
        editing = bool(target_layer.isEditable())
    except Exception:
        editing = False
    if editing:
        result["errors"].append(tr("目标图层正在编辑。请先保存并关闭编辑，再复制。"))
        return result
    try:
        provider = target_layer.dataProvider()
    except Exception:
        provider = None
    if provider is None:
        result["errors"].append(tr("无法写入目标图层。请检查图层是否只读。"))
        return result
    try:
        provider_fields = provider.fields()
    except Exception:
        provider_fields = target_fields

    source_crs = source_layer.crs()
    target_crs = target_layer.crs()
    need_reproject = bool(reproject) and source_crs != target_crs
    try:
        target_wkb = target_layer.wkbType()
    except Exception:
        target_wkb = None
    adapt = _geometry_needs_adapt(target_wkb)
    new_features = []
    skipped = 0
    for src_feat in features:
        try:
            geom = src_feat.geometry()
        except Exception:
            geom = None
        if geom is None or geom.isEmpty():
            skipped += 1
            continue
        if need_reproject:
            try:
                geom = transform_geometry(geom, source_crs, target_crs)
            except Exception:
                skipped += 1
                continue
        if adapt:
            geom = adapt_geometry(geom, target_wkb)
            if geom is None:
                skipped += 1
                continue
        dst_feat = QgsFeature(provider_fields)
        dst_feat.setGeometry(geom)
        attrs = [NULL] * len(provider_fields)
        for target_index, field in enumerate(target_fields):
            source_name = (mapping_by_target_name or {}).get(field.name())
            if not source_name:
                continue
            provider_index = provider_fields.indexFromName(field.name())
            if provider_index < 0:
                continue
            source_index = source_fields.indexFromName(source_name)
            if source_index < 0:
                continue
            attrs[provider_index] = coerce_value(
                src_feat.attribute(source_index),
                provider_fields.at(provider_index),
            )
        dst_feat.setAttributes(attrs)
        new_features.append(dst_feat)

    if not new_features:
        result["errors"].append(tr("没有有效几何的要素可复制（可能全部被跳过）。"))
        result["skipped"] = skipped
        return result

    try:
        added = provider.addFeatures(new_features)
    except Exception:
        added = False
    if isinstance(added, tuple):
        ok = bool(added[0]) if added else False
        written = added[1] if len(added) > 1 and added[1] else []
    else:
        ok = bool(added)
        written = new_features if ok else []
    if not ok:
        detail = ""
        try:
            detail = str(provider.lastError() or "").strip()
        except Exception:
            detail = ""
        message = tr("写入目标图层失败。")
        if detail:
            message = message + "\n" + detail
        result["errors"].append(message)
        return result

    provider_key = ""
    try:
        provider_key = str(target_layer.providerType() or "").lower()
    except Exception:
        provider_key = ""
    if provider_key != "memory":
        try:
            target_layer.reload()
        except Exception:
            pass  # nosec B110
    try:
        target_layer.updateExtents()
    except Exception:
        pass  # nosec B110
    try:
        target_layer.triggerRepaint()
    except Exception:
        pass  # nosec B110
    try:
        changed = getattr(target_layer, "dataChanged", None)
        if changed is not None:
            changed.emit()
    except Exception:
        pass  # nosec B110
    copied = len(written) if written else len(new_features)
    result["success"] = True
    result["copied"] = copied
    result["skipped"] = skipped + max(0, len(new_features) - copied)

    _log(
        tr("复制完成：{} 条写入「{}」，跳过 {} 条。").format(
            result["copied"], target_layer.name(), result["skipped"]
        )
    )
    return result
