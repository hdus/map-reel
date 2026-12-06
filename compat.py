"""
Copyright 2026 Dr. Horst Duester

        begin                : 2026-08-12
        email                : horst.duester@kappasys.ch

/***************************************************************************
 *                                                                         *
 *   This program is free software; you can redistribute it and/or modify  *
 *   it under the terms of the GNU General Public License as published by  *
 *   the Free Software Foundation; either version 2 of the License, or     *
 *   (at your option) any later version.                                   *
 *                                                                         *
 ***************************************************************************/

Compatibility layer for QGIS 3 (Qt5 / PyQt5) and QGIS 4 (Qt6 / PyQt6).

PyQt6 only knows fully scoped enums (QDialogButtonBox.ButtonRole.ActionRole),
PyQt5 accepts them too; some QGIS enums moved between versions. Every value
is resolved once here: the scoped / new name first, the old one as fallback.
"""

from qgis.core import Qgis
from qgis.gui import QgsFileWidget, QgsVertexMarker
from qgis.PyQt.QtCore import QProcess, Qt
from qgis.PyQt.QtGui import QImage, QPainter
from qgis.PyQt.QtWidgets import QDialogButtonBox, QFrame, QMessageBox, QStyle

try:                                    # Qt6: QAction lives in QtGui
    from qgis.PyQt.QtGui import QAction  # noqa: F401
except ImportError:                     # Qt5
    from qgis.PyQt.QtWidgets import QAction  # noqa: F401


def qenum(owner, scoped, fallback=None):
    """owner.<scoped path>, e.g. 'ButtonRole.ActionRole'; if that does not
    exist, owner.<fallback> (default: the last part of the scoped path)."""
    obj = owner
    try:
        for part in scoped.split('.'):
            obj = getattr(obj, part)
        return obj
    except AttributeError:
        obj = owner
        for part in (fallback or scoped.split('.')[-1]).split('.'):
            obj = getattr(obj, part)
        return obj


def _geometry_type(new, old):
    gt = getattr(Qgis, 'GeometryType', None)            # QGIS >= 3.30
    if gt is not None and hasattr(gt, new):
        return getattr(gt, new)
    from qgis.core import QgsWkbTypes                    # QGIS < 3.30
    return getattr(QgsWkbTypes, old)


# Qt
ROLE_ACTION = qenum(QDialogButtonBox, 'ButtonRole.ActionRole')
ROLE_REJECT = qenum(QDialogButtonBox, 'ButtonRole.RejectRole')
ROLE_HELP = qenum(QDialogButtonBox, 'ButtonRole.HelpRole')
BUTTON_CLOSE = qenum(QDialogButtonBox, 'StandardButton.Close')
MSG_YES = qenum(QMessageBox, 'StandardButton.Yes')
PROC_NOT_RUNNING = qenum(QProcess, 'ProcessState.NotRunning')
PROC_FAILED_TO_START = qenum(QProcess, 'ProcessError.FailedToStart')
PROC_MERGED = qenum(QProcess, 'ProcessChannelMode.MergedChannels')
FRAME_NONE = qenum(QFrame, 'Shape.NoFrame')
SCROLL_OFF = qenum(Qt, 'ScrollBarPolicy.ScrollBarAlwaysOff')
NO_BRUSH = qenum(Qt, 'BrushStyle.NoBrush')
ROUND_CAP = qenum(Qt, 'PenCapStyle.RoundCap')
PEN_DASH = qenum(Qt, 'PenStyle.DashLine')
ROUND_JOIN = qenum(Qt, 'PenJoinStyle.RoundJoin')
KEEP_ASPECT_IGNORE = qenum(Qt, 'AspectRatioMode.IgnoreAspectRatio')
SMOOTH_SCALE = qenum(Qt, 'TransformationMode.SmoothTransformation')
SMOOTH_PIXMAP = qenum(QPainter, 'RenderHint.SmoothPixmapTransform')
ANTIALIAS = qenum(QPainter, 'RenderHint.Antialiasing')
ICON_HELP = qenum(QStyle, 'StandardPixmap.SP_DialogHelpButton')
IMG_ARGB32 = qenum(QImage, 'Format.Format_ARGB32')

# QGIS
FILE_GET_DIR = qenum(QgsFileWidget, 'StorageMode.GetDirectory')
FILE_GET_FILE = qenum(QgsFileWidget, 'StorageMode.GetFile')
MARKER_CROSS = qenum(QgsVertexMarker, 'IconType.ICON_CROSS')
GEOM_POINT = _geometry_type('Point', 'PointGeometry')
GEOM_LINE = _geometry_type('Line', 'LineGeometry')


def raster_layer_filter():
    lf = getattr(Qgis, 'LayerFilter', None)              # QGIS >= 3.34
    if lf is not None and hasattr(lf, 'RasterLayer'):
        return lf.RasterLayer
    from qgis.core import QgsMapLayerProxyModel
    return qenum(QgsMapLayerProxyModel, 'Filter.RasterLayer')
