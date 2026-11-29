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

Integrated help: shows help/<lang>.html in a QTextBrowser window.
"""

import configparser
import os
import re
from html import escape

from qgis.core import QgsSettings
from qgis.PyQt.QtCore import QLocale, QUrl
from qgis.PyQt.QtWidgets import QDialog, QDialogButtonBox, QTextBrowser, QVBoxLayout

from .compat import BUTTON_CLOSE

PLUGIN_DIR = os.path.dirname(__file__)
HELP_DIR = os.path.join(PLUGIN_DIR, 'help')


def ui_language():
    """Two-letter code of the QGIS user interface language."""
    locale = QgsSettings().value('locale/userLocale', '') or QLocale().name()
    return str(locale)[:2].lower()


def help_file():
    path = os.path.join(HELP_DIR, '{}.html'.format(ui_language()))
    return path if os.path.exists(path) else os.path.join(HELP_DIR, 'en.html')


def plugin_metadata():
    """[general] section of metadata.txt (version, author, email, ...)."""
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(os.path.join(PLUGIN_DIR, 'metadata.txt'), encoding='utf-8')
    return dict(cp['general']) if cp.has_section('general') else {}


def help_html():
    """Help page of the UI language; {{key}} is replaced by the metadata value,
    so the About section always shows the installed version."""
    with open(help_file(), encoding='utf-8') as f:
        html = f.read()
    meta = plugin_metadata()
    return re.sub(r'\{\{(\w+)\}\}', lambda m: escape(meta.get(m.group(1), '')), html)


class HelpDialog(QDialog):

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(self.tr('MapReel – Help'))
        self.resize(760, 720)
        lay = QVBoxLayout(self)
        self.browser = QTextBrowser()
        self.browser.setOpenExternalLinks(True)
        self.browser.setSearchPaths([HELP_DIR, PLUGIN_DIR])        # images, e.g. icon.svg
        self.browser.document().setBaseUrl(QUrl.fromLocalFile(help_file()))
        self.browser.setHtml(help_html())
        lay.addWidget(self.browser)
        buttons = QDialogButtonBox(BUTTON_CLOSE)
        buttons.rejected.connect(self.close)
        lay.addWidget(buttons)


_help_dialog = None


def show_help(parent=None):
    """Open (or raise) the single, non-modal help window."""
    global _help_dialog
    if _help_dialog is None:
        _help_dialog = HelpDialog(parent)
    _help_dialog.show()
    _help_dialog.raise_()
    _help_dialog.activateWindow()


def close_help():
    global _help_dialog
    if _help_dialog is not None:
        _help_dialog.close()
        _help_dialog.deleteLater()
        _help_dialog = None
