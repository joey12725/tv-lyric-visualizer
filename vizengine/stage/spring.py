"""Exact damped spring, vectorised.

x'' = -w^2 (x - g) - 2 z w x'   solved in closed form for one time step, so it is
frame-rate independent and can be restarted from any position/velocity (nothing ever
resets to zero: retargeting just changes g, w or z).
"""
from __future__ import annotations

import math

import numpy as np


def step(x, v, g, w, z, dt):
    """Advance springs by dt. All arguments broadcast; returns (x, v) as float64 arrays."""
    x = np.asarray(x, dtype=np.float64)
    v = np.asarray(v, dtype=np.float64)
    g = np.asarray(g, dtype=np.float64)
    w = np.maximum(np.asarray(w, dtype=np.float64), 1e-4)
    z = np.asarray(z, dtype=np.float64)
    x, v, g, w, z = np.broadcast_arrays(x, v, g, w, z)
    d = x - g
    out_x = np.empty_like(d)
    out_v = np.empty_like(d)

    under = z < 0.999
    over = z > 1.001
    crit = ~(under | over)

    if under.any():
        w_, z_, d_, v_ = w[under], z[under], d[under], v[under]
        wd = w_ * np.sqrt(1.0 - z_ * z_)
        e = np.exp(-z_ * w_ * dt)
        c = np.cos(wd * dt)
        s = np.sin(wd * dt)
        b = (v_ + z_ * w_ * d_) / wd
        out_x[under] = e * (d_ * c + b * s)
        out_v[under] = e * (v_ * c - (d_ * w_ * w_ + z_ * w_ * v_) / wd * s)
    if crit.any():
        w_, d_, v_ = w[crit], d[crit], v[crit]
        e = np.exp(-w_ * dt)
        b = v_ + w_ * d_
        out_x[crit] = e * (d_ + b * dt)
        out_v[crit] = e * (v_ - b * w_ * dt)
    if over.any():
        w_, z_, d_, v_ = w[over], z[over], d[over], v[over]
        q = np.sqrt(z_ * z_ - 1.0)
        r1 = -w_ * (z_ - q)
        r2 = -w_ * (z_ + q)
        c2 = (v_ - r1 * d_) / (r2 - r1)
        c1 = d_ - c2
        e1 = np.exp(r1 * dt)
        e2 = np.exp(r2 * dt)
        out_x[over] = c1 * e1 + c2 * e2
        out_v[over] = c1 * r1 * e1 + c2 * r2 * e2
    return out_x + g, out_v


def omega_for(duration: float, zeta: float) -> float:
    """Angular frequency so that a spring released at rest reaches its goal after `duration`.

    Under-damped: first crossing of the goal lands exactly on `duration`.
    Critically/over-damped: ~98 % of the way there at `duration`.
    """
    duration = max(duration, 1e-3)
    if zeta < 0.95:
        return (math.pi - math.acos(zeta)) / (duration * math.sqrt(1.0 - zeta * zeta))
    return 5.8 * max(zeta, 1.0) / duration


class Spring:
    """Scalar convenience wrapper (used for dials, carets, flood radius...)."""

    __slots__ = ("x", "v", "g", "w", "z")

    def __init__(self, x=0.0, w=8.0, z=1.0):
        self.x = float(x)
        self.v = 0.0
        self.g = float(x)
        self.w = w
        self.z = z

    def update(self, dt, g=None, w=None, z=None):
        if g is not None:
            self.g = float(g)
        if w is not None:
            self.w = w
        if z is not None:
            self.z = z
        if dt > 0:
            x, v = step(self.x, self.v, self.g, self.w, self.z, dt)
            self.x, self.v = float(x), float(v)
        return self.x


class Spring2:
    """2-D spring (caret)."""

    def __init__(self, x=(0.0, 0.0), w=8.0, z=0.6):
        self.x = np.array(x, dtype=np.float64)
        self.v = np.zeros(2)
        self.g = self.x.copy()
        self.w = w
        self.z = z

    def update(self, dt, g=None, w=None, z=None):
        if g is not None:
            self.g = np.asarray(g, dtype=np.float64)
        if w is not None:
            self.w = w
        if z is not None:
            self.z = z
        if dt > 0:
            self.x, self.v = step(self.x, self.v, self.g, self.w, self.z, dt)
        return self.x
