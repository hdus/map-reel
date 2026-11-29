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

Locates external programs (ffmpeg, Blender) on Linux, Windows and macOS.

QGIS started from the desktop (macOS Finder/Dock, Windows start menu) does
not see the PATH of a terminal, so besides PATH the usual install locations
are searched. A macOS app bundle (Blender.app) is resolved to the program
inside it.
"""

import glob
import os
import re
import shutil
import sys

WINDOWS = sys.platform.startswith('win')
MACOS = sys.platform == 'darwin'


def _program_files():
    dirs = [os.environ.get(k) for k in ('ProgramFiles', 'ProgramW6432', 'ProgramFiles(x86)', 'LOCALAPPDATA')]
    return [d for d in dict.fromkeys(dirs) if d]


def _newest(paths):
    """Existing files, the one with the highest version number in its path first."""
    def key(p):
        return [int(n) for n in re.findall(r'\d+', p)]
    files = [p for p in paths if os.path.isfile(p)]
    return sorted(files, key=key, reverse=True)


def resolve_program(path):
    """Program file for a path the user chose: a macOS .app bundle is
    resolved to its executable. Returns '' if nothing usable is found."""
    path = (path or '').strip().strip('"')
    if not path:
        return ''
    if path.endswith('.app') or path.endswith('.app/'):
        app = path.rstrip('/')
        name = os.path.splitext(os.path.basename(app))[0]
        for cand in (os.path.join(app, 'Contents', 'MacOS', name),
                     os.path.join(app, 'Contents', 'MacOS', 'Blender')):
            if os.path.isfile(cand):
                return cand
        return ''
    if os.path.isfile(path):
        return path
    return shutil.which(path) or ''


def find_ffmpeg():
    found = shutil.which('ffmpeg')
    if found:
        return found
    cands = []
    if WINDOWS:
        for base in _program_files():
            cands += glob.glob(os.path.join(base, 'ffmpeg*', 'bin', 'ffmpeg.exe'))
            cands += glob.glob(os.path.join(base, 'Microsoft', 'WinGet', 'Packages', '*FFmpeg*',
                                            '*', 'bin', 'ffmpeg.exe'))
        cands += [r'C:\ffmpeg\bin\ffmpeg.exe']
        # OSGeo4W / QGIS installers sometimes ship ffmpeg next to Python
        cands += [os.path.join(os.path.dirname(sys.executable), 'ffmpeg.exe')]
    else:
        cands += ['/opt/homebrew/bin/ffmpeg', '/usr/local/bin/ffmpeg', '/opt/local/bin/ffmpeg',
                  '/usr/bin/ffmpeg', '/snap/bin/ffmpeg']
    found = _newest(cands)
    return found[0] if found else ''


def find_blender():
    found = shutil.which('blender')
    if found:
        return found
    cands = []
    if WINDOWS:
        for base in _program_files():
            cands += glob.glob(os.path.join(base, 'Blender Foundation', 'Blender*', 'blender.exe'))
        cands += glob.glob(os.path.join(os.environ.get('ProgramFiles(x86)', ''), 'Steam', 'steamapps',
                                        'common', 'Blender', 'blender.exe'))
    elif MACOS:
        home = os.path.expanduser('~')
        apps = glob.glob('/Applications/Blender*.app')
        apps += glob.glob(os.path.join(home, 'Applications', 'Blender*.app'))
        cands += [resolve_program(app) for app in apps]
    else:
        cands += ['/snap/bin/blender', '/usr/bin/blender', '/usr/local/bin/blender',
                  '/var/lib/flatpak/exports/bin/org.blender.Blender']
        cands += glob.glob(os.path.expanduser('~/blender*/blender'))
        cands += glob.glob('/opt/blender*/blender')
    found = _newest(c for c in cands if c)
    return found[0] if found else ''
