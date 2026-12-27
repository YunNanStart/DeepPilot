# -*- coding: utf-8 -*-
"""Canonical zero-offset line-art cat geometry shared by BOTH:
1) Screen overlay atomic SDF scene (`ink.draw` shape="scene", stroke_poly ops)
2) Real-mouse multi-point smooth drag drawing in apps like mspaint (`pdrag ...` strokes)

Every connection uses mathematically shared anchors in ONE normalized space (head radius R = 1.0,
head center at (0, 0), y down in screen coords):
- Ears are part of ONE single closed head+ears silhouette (bases on exact circle angles; head top arc and
  cheek/chin arc lie on the head circle -> zero ear/head crossing or gap).
- Nose bottom vertex NT -> philtrum line -> mouth hub MB: MB is the EXACT shared start point of both omega
  mouth Bezier arcs; NT is EXACTLY nose vertex and philtrum start.
- Compact pear-shaped body outer contour runs continuously from left neck anchor ON head circle around
  hips & belly to right neck anchor ON head circle.
- Front leg bottoms lie EXACTLY on belly_pt(u) analytic curve (no floating paws).
- Tail starts at an EXACT sample vertex of the drawn right body polyline (`==` tuple equality -> 0.000px gap).
- Whiskers start outside eyes and mouth/nose (0 segment intersections with any facial feature).
"""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class NormStroke:
    pts: list[tuple[float, float]]
    w_rel: float  # stroke width in units of head radius R
    color: str
    closed: bool
    role: str = ""


INK = "#1F2937"
ACCENT = "#E11D48"


def circle_pt(deg: float, r: float = 1.0) -> tuple[float, float]:
    a = math.radians(deg)
    return (r * math.cos(a), r * math.sin(a))


def lerp_pt(a: tuple[float, float], b: tuple[float, float], t: float) -> tuple[float, float]:
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)


def bary(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float], wa: float, wb: float, wc: float) -> tuple[float, float]:
    return (a[0] * wa + b[0] * wb + c[0] * wc, a[1] + (0.0),) if False else (a[0] * wa + b[0] * wb + c[0] * wc, a[1] * wa + b[1] * wb + c[1] * wc)


def arc_pts(deg0: float, deg1: float, n: int, r: float = 1.0) -> list[tuple[float, float]]:
    return [circle_pt(deg0 + (deg1 - deg0) * (i / n), r) for i in range(n + 1)]


def quad_pt(p0: tuple[float, float], c: tuple[float, float], p2: tuple[float, float], t: float) -> tuple[float, float]:
    u = 1.0 - t
    return (
        u * u * p0[0] + 2 * u * t * c[0] + t * t * p2[0],
        u * u * p0[1] + 2 * u * t * c[1] + t * t * p2[1],
    )


def quad_bezier(p0: tuple[float, float], c: tuple[float, float], p2: tuple[float, float], n: int) -> list[tuple[float, float]]:
    return [quad_pt(p0, c, p2, i / n) for i in range(n)] + [p2]


def cubic_pt(p0, c1, c2, p3, t: float) -> tuple[float, float]:
    u = 1.0 - t
    b0 = u * u * u
    b1 = 3 * u * u * t
    b2 = 3 * u * t * t
    b3 = t * t * t
    return (
        b0 * p0[0] + b1 * c1[0] + b2 * c2[0] + b3 * p3[0],
        b0 * p0[1] + b1 * c1[1] + b2 * c2[1] + b3 * p3[1],
    )


def cubic_bezier(p0, c1, c2, p3, n: int) -> list[tuple[float, float]]:
    return [cubic_pt(p0, c1, c2, p3, i / n) for i in range(n)] + [p3]


def ellipse_loop(cx: float, cy: float, rx: float, ry: float, n: int) -> list[tuple[float, float]]:
    return [(cx + rx * math.cos(2 * math.pi * i / n), cy + ry * math.sin(2 * math.pi * i / n)) for i in range(n)]


# ---- Shared topology constants (single source of truth) ----
TH_L_OUT = -158.0
TH_L_IN = -120.0
TH_R_IN = -60.0
TH_R_OUT = -22.0
L1 = circle_pt(TH_L_OUT)
L2 = circle_pt(TH_L_IN)
R2 = circle_pt(TH_R_IN)
R1 = circle_pt(TH_R_OUT)
LTIP = circle_pt(-139.0, 1.43)
RTIP = circle_pt(-41.0, 1.43)

EYE_L = (-0.32, -0.16)
EYE_R = (0.32, -0.16)
EYE_RX, EYE_RY = 0.104, 0.114

NOSE_L = (-0.065, 0.088)
NOSE_R = (0.065, 0.088)
NOSE_TIP = (0.0, 0.142)
MOUTH_HUB = (0.0, 0.202)

NECK_L = circle_pt(150.0)
NECK_R = circle_pt(30.0)
BL = (-1.02, 2.12)
BR = (1.02, 2.12)
BELLY_CTRL = (0.0, 2.25)
BODY_N_SEG = 18
LEFT_SIDE_C1 = (-1.04, 0.98)
LEFT_SIDE_C2 = (-1.12, 1.70)
RIGHT_SIDE_C1 = (1.12, 1.70)
RIGHT_SIDE_C2 = (1.04, 0.98)
TAIL_ROOT_IDX = 4


def right_body_side_pts() -> list[tuple[float, float]]:
    """Sampled points from BR (index 0) up to NECK_R (index 18)."""
    return cubic_bezier(BR, RIGHT_SIDE_C1, RIGHT_SIDE_C2, NECK_R, BODY_N_SEG)


def belly_pt(u: float) -> tuple[float, float]:
    return quad_pt(BL, BELLY_CTRL, BR, u)


def build_norm_strokes() -> list[NormStroke]:
    strokes: list[NormStroke] = []

    def sp(pts, w, col, closed=False, role=""):
        strokes.append(NormStroke(
            pts=[(float(x), float(y)) for x, y in pts],
            w_rel=float(w), color=col, closed=bool(closed), role=role,
        ))

    # 1) Head + ears outer silhouette (ONE closed curve, exact circle arcs between ears and around chin)
    l1_a = lerp_pt(L1, LTIP, 0.90)
    l1_b = lerp_pt(L2, LTIP, 0.90)
    l_tip_mid = lerp_pt(l1_a, l1_b, 0.5)
    r2_a = lerp_pt(R2, RTIP, 0.90)
    r1_a = lerp_pt(R1, RTIP, 0.90)
    r_tip_mid = lerp_pt(r2_a, r1_a, 0.5)
    hl: list[tuple[float, float]] = [L1, l1_a, l_tip_mid, l1_b, L2]
    hl.extend(arc_pts(TH_L_IN, TH_R_IN, 8)[1:])
    hl.extend([r2_a, r_tip_mid, r1_a, R1])
    hl.extend(arc_pts(TH_R_OUT, TH_L_OUT + 360.0, 46)[1:])
    sp(hl, 0.048, INK, closed=True, role="head_outline")

    # 2) Inner ears (strictly interior barycentric coords -> never touch outer outline)
    for side, (A, Tp, B) in zip(("inner_ear_l", "inner_ear_r"), [(L1, LTIP, L2), (R1, RTIP, R2)]):
        sp([bary(A, Tp, B, 0.56, 0.14, 0.30), bary(A, Tp, B, 0.19, 0.62, 0.19), bary(A, Tp, B, 0.30, 0.14, 0.56)],
           0.03, ACCENT, closed=False, role=side)

    # 3) Eyes
    sp(ellipse_loop(EYE_L[0], EYE_L[1], EYE_RX, EYE_RY, 22), 0.04, INK, closed=True, role="eye_l")
    sp(ellipse_loop(EYE_R[0], EYE_R[1], EYE_RX, EYE_RY, 22), 0.04, INK, closed=True, role="eye_r")

    # 4) Nose + philtrum + omega mouth (exact shared anchors NOSE_TIP and MOUTH_HUB)
    sp([NOSE_L, NOSE_R, NOSE_TIP], 0.034, ACCENT, closed=True, role="nose")
    sp([NOSE_TIP, MOUTH_HUB], 0.032, INK, closed=False, role="philtrum")
    sp(quad_bezier(MOUTH_HUB, (-0.12, 0.31), (-0.26, 0.24), 10), 0.035, INK, closed=False, role="mouth_l")
    sp(quad_bezier(MOUTH_HUB, (0.12, 0.31), (0.26, 0.24), 10), 0.035, INK, closed=False, role="mouth_r")

    # 5) Whiskers (start x=±0.50 clear of eyes & mouth; end past cheeks at ±1.20)
    wspecs = [((-1.0, 0.05), (-1.2, -0.01)), ((1.0, 0.05), (1.2, -0.01))]
    for side in (-1.0, 1.0):
        for y0, y1 in [(0.05, -0.01), (0.16, 0.16), (0.27, 0.33)]:
            x0, x1 = side * 0.50, side * 1.20
            ctrl = ((x0 + x1) * 0.5, (y0 + y1) * 0.5 - 0.006)
            sp(quad_bezier((x0, y0), ctrl, (x1, y1), 4), 0.031, INK, closed=False, role=f"whisker_{int(side)}_{y0}")
    _ = wspecs

    # 6) Compact body + belly contour (one continuous stroke NECK_L -> hips -> belly -> NECK_R)
    left_side = cubic_bezier(NECK_L, LEFT_SIDE_C1, LEFT_SIDE_C2, BL, BODY_N_SEG)
    belly = quad_bezier(BL, BELLY_CTRL, BR, 16)
    right_side_up = right_body_side_pts()
    body_pts: list[tuple[float, float]] = list(left_side) + belly[1:] + right_side_up[1:]
    sp(body_pts, 0.048, INK, closed=False, role="body")

    # 7) Front legs (bottom endpoints lie EXACTLY on belly_pt(u))
    for side, u in (("leg_l", 0.34), ("leg_r", 0.66)):
        bpt = belly_pt(u)
        top = (bpt[0] * 0.93, bpt[1] - 0.45)
        sp(quad_bezier(top, (bpt[0] * 0.99, (top[1] + bpt[1]) * 0.5), bpt, 8), 0.04, INK, closed=False, role=side)

    # 8) Tail attached at EXACT body polyline vertex index (left_side(19) + belly(16 more) -> BR..NECK_R starts at index 35)
    rbody = right_body_side_pts()
    t0 = rbody[TAIL_ROOT_IDX]  # exact vertex present in body_pts
    tail = cubic_bezier(t0, (1.80, 2.24), (1.86, 1.32), (1.38, 1.26), 22)
    sp(tail, 0.045, INK, closed=False, role="tail")

    return strokes


def norm_bbox(strokes: list[NormStroke] | None = None) -> tuple[float, float, float, float]:
    st = strokes if strokes is not None else build_norm_strokes()
    xs = [x for s in st for x, _ in s.pts]
    ys = [y for s in st for _, y in s.pts]
    return (min(xs), min(ys), max(xs), max(ys))


def cat_polylines_in_box(cx: float, cy: float, max_w: float, max_h: float) -> list[tuple[list[tuple[float, float]], bool]]:
    """Place normalized cat centered at (cx, cy) fitting inside max_w x max_h."""
    st = build_norm_strokes()
    minx, miny, maxx, maxy = norm_bbox(st)
    scale_r = min(max_w / max(maxx - minx, 1e-6), max_h / max(maxy - miny, 1e-6))
    mid_x = (minx + maxx) * 0.5
    mid_y = (miny + maxy) * 0.5
    return [([(cx + (u - mid_x) * scale_r, cy + (v - mid_y) * scale_r) for (u, v) in s.pts], s.closed) for s in st]


def cat_scene_ops_from_geom(cx: float, cy: float, total_height: float) -> list[dict]:
    """Build schema-valid `stroke_poly` ops for overlay atomic scene from canonical geometry."""
    st = build_norm_strokes()
    minx, miny, maxx, maxy = norm_bbox(st)
    scale_r = float(total_height) / max(maxy - miny, 1e-6)
    mid_x = (minx + maxx) * 0.5
    mid_y = (miny + maxy) * 0.5
    ops: list[dict] = []
    for s in st:
        pts = [[round(cx + (u - mid_x) * scale_r, 1), round(cy + (v - mid_y) * scale_r, 1)] for (u, v) in s.pts]
        w_px = round(max(2.2, s.w_rel * scale_r), 1)
        ops.append({
            "kind": "stroke_poly",
            "pts": pts,
            "width": w_px,
            "color": s.color,
            "closed": s.closed,
            "smooth": False,
            "alpha": 1.0,
        })
    return ops
