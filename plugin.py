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

Plugin entry: translator, toolbar button and entries in the Plugins menu.
"""

import os

from qgis.core import QgsSettings
from qgis.PyQt.QtCore import QCoreApplication, QTranslator
from qgis.PyQt.QtGui import QIcon

from .compat import ICON_HELP, QAction
from .dialog import MapReelDialog
from .help import close_help, show_help, ui_language

PLUGIN_DIR = os.path.dirname(__file__)


def migrate_settings(new='map_reel', old=('video_animator', 'zoom_video')):
    """Take over the settings of a former plugin name once ("Video Animator",
    before that "Zoom Video"). The most recent old name that has settings wins."""
    s = QgsSettings()
    s.beginGroup(new)
    has_new = bool(s.childKeys())
    s.endGroup()
    if has_new:
        return
    for name in old:
        s.beginGroup(name)
        values = {k: s.value(k) for k in s.childKeys()}
        s.endGroup()
        if values:
            for key, value in values.items():
                s.setValue('{}/{}'.format(new, key), value)
            return


class MapReelPlugin:

    def __init__(self, iface):
        self.iface = iface
        self.action = None
        self.help_action = None
        self.dialog = None
        self.menu = None
        self.translator = None
        migrate_settings()
        self._install_translator()

    def _install_translator(self):
        qm = os.path.join(PLUGIN_DIR, 'i18n', 'map_reel_{}.qm'.format(ui_language()))
        if os.path.exists(qm):
            self.translator = QTranslator()
            if self.translator.load(qm):
                QCoreApplication.installTranslator(self.translator)
            else:
                self.translator = None

    def initGui(self):
        self.menu = QCoreApplication.translate('MapReelPlugin', '&MapReel')
        icon = QIcon(os.path.join(PLUGIN_DIR, 'icon.svg'))
        self.action = QAction(
            icon, QCoreApplication.translate('MapReelPlugin', 'MapReel …'),
            self.iface.mainWindow())
        self.action.triggered.connect(self.run)
        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToMenu(self.menu, self.action)

        help_icon = self.iface.mainWindow().style().standardIcon(ICON_HELP)
        self.help_action = QAction(
            help_icon, QCoreApplication.translate('MapReelPlugin', 'Help'),
            self.iface.mainWindow())
        self.help_action.triggered.connect(lambda: show_help(self.iface.mainWindow()))
        self.iface.addPluginToMenu(self.menu, self.help_action)

    def unload(self):
        close_help()
        if self.dialog is not None:
            self.dialog.reject()
            self.dialog.deleteLater()
            self.dialog = None
        self.iface.removePluginMenu(self.menu, self.help_action)
        self.iface.removePluginMenu(self.menu, self.action)
        self.iface.removeToolBarIcon(self.action)
        if self.translator is not None:
            QCoreApplication.removeTranslator(self.translator)
            self.translator = None

    def run(self):
        if self.dialog is None:
            self.dialog = MapReelDialog(self.iface)
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()
