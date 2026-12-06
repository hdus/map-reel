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

Input of a map size: real width of the visible map area in km, or a map
scale 1:N. One unit is shown at a time (chosen for the whole dialog).

The scale is the true ground scale of the picture, for a pixel of
0.0254/96 m (96 dpi, as QGIS uses for rendering): ground width =
N × image width (px) × 0.0254 / 96.
"""

from qgis.PyQt.QtCore import pyqtSignal
from qgis.PyQt.QtWidgets import QDoubleSpinBox, QHBoxLayout, QWidget

DPI = 96.0
UNIT_KM = 'km'
UNIT_SCALE = 'scale'


def scale_to_km(scale, width_px):
    return scale * width_px * 0.0254 / DPI / 1000.0


def km_to_scale(km, width_px):
    return km * 1000.0 * DPI / (width_px * 0.0254)


class MapSizeEdit(QWidget):
    """Width in km or scale 1:N; the value typed in the shown unit is kept
    (switching the unit converts it for the current image width)."""

    valueChanged = pyqtSignal()

    def __init__(self, km, km_range=(0.01, 20000.0), decimals=2, tooltip='', parent=None):
        super().__init__(parent)
        self.unit = UNIT_KM
        self.sp_km = QDoubleSpinBox()
        self.sp_km.setRange(*km_range)
        self.sp_km.setDecimals(decimals)
        self.sp_km.setSuffix(' km')
        self.sp_km.setValue(km)
        self.sp_scale = QDoubleSpinBox()
        self.sp_scale.setRange(100.0, 1e9)
        self.sp_scale.setDecimals(0)
        self.sp_scale.setPrefix('1 : ')
        self.sp_scale.setGroupSeparatorShown(True)
        self.sp_scale.setSingleStep(1000.0)
        self.sp_scale.setValue(25000.0)
        for sp in (self.sp_km, self.sp_scale):
            sp.setToolTip(tooltip)
            sp.valueChanged.connect(lambda *_: self.valueChanged.emit())
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.sp_km)
        lay.addWidget(self.sp_scale)
        self.sp_scale.hide()

    def set_unit(self, unit, width_px):
        """Show the other unit; its value is converted from the current one."""
        if unit == self.unit:
            return
        if unit == UNIT_SCALE:
            self.sp_scale.setValue(round(km_to_scale(self.sp_km.value(), width_px), -1))
        else:
            self.sp_km.setValue(scale_to_km(self.sp_scale.value(), width_px))
        self.show_unit(unit)

    def show_unit(self, unit):
        """Show unit without converting (values are stored per unit)."""
        self.unit = unit
        self.sp_km.setVisible(unit == UNIT_KM)
        self.sp_scale.setVisible(unit == UNIT_SCALE)

    def width_km(self, width_px):
        """Real width of the map area for an image width_px pixels wide."""
        if self.unit == UNIT_SCALE:
            return scale_to_km(self.sp_scale.value(), width_px)
        return self.sp_km.value()

    def set_km(self, km, width_px):
        """Set from a measured width (e.g. the current map view)."""
        if self.unit == UNIT_SCALE:
            self.sp_scale.setValue(round(km_to_scale(km, width_px), -1))
        else:
            self.sp_km.setValue(km)

    def values(self):
        return self.sp_km.value(), self.sp_scale.value()

    def set_values(self, km, scale):
        self.sp_km.setValue(km)
        self.sp_scale.setValue(scale)
