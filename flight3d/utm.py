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

Inverse UTM (WGS84) in numpy, Krüger series as given e.g. in
Karney (2011) / the UTM reference formulas. Accuracy is far below 1 mm
inside a zone. Used so the 3D flight export does not depend on PROJ for
the most common case (SRTM in EPSG:4326).
"""

import numpy as np

_A_WGS84 = 6378137.0
_F_WGS84 = 1 / 298.257223563
_K0 = 0.9996
_E0 = 500000.0


def utm_to_lonlat(easting, northing, zone, north=True):
    """Arrays of UTM easting/northing (metres) -> (lon, lat) in degrees."""
    a, f = _A_WGS84, _F_WGS84
    n = f / (2 - f)
    big_a = a / (1 + n) * (1 + n ** 2 / 4 + n ** 4 / 64)
    beta = (n / 2 - 2 * n ** 2 / 3 + 37 * n ** 3 / 96,
            n ** 2 / 48 + n ** 3 / 15,
            17 * n ** 3 / 480)
    delta = (2 * n - 2 * n ** 2 / 3 - 2 * n ** 3,
             7 * n ** 2 / 3 - 8 * n ** 3 / 5,
             56 * n ** 3 / 15)
    n0 = 0.0 if north else 10000000.0
    xi = (np.asarray(northing, dtype=np.float64) - n0) / (_K0 * big_a)
    eta = (np.asarray(easting, dtype=np.float64) - _E0) / (_K0 * big_a)
    xi_p, eta_p = xi.copy(), eta.copy()
    for j, b in enumerate(beta, start=1):
        xi_p -= b * np.sin(2 * j * xi) * np.cosh(2 * j * eta)
        eta_p -= b * np.cos(2 * j * xi) * np.sinh(2 * j * eta)
    chi = np.arcsin(np.sin(xi_p) / np.cosh(eta_p))
    phi = chi.copy()
    for j, d in enumerate(delta, start=1):
        phi += d * np.sin(2 * j * chi)
    lam0 = np.radians(zone * 6 - 183)
    lam = lam0 + np.arctan2(np.sinh(eta_p), np.cos(xi_p))
    return np.degrees(lam), np.degrees(phi)
