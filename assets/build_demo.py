#!/usr/bin/env python3
"""
Build the peerlink README animation as a Lottie JSON file, then render it to GIF / MP4.

Everything is vector: text is converted to glyph outlines (so the JSON has no font dependency and plays
identically in lottie-web, rlottie, Skottie and the LottieFiles player).

Requirements (dev only, not needed to use peerlink):
    pip install rlottie-python pillow fonttools imageio-ffmpeg
Fonts (both SIL OFL): Inter 500/700 and JetBrains Mono 500/700 as .woff or .ttf, e.g. from
    npm i @fontsource/inter @fontsource/jetbrains-mono   (node_modules/@fontsource/*/files/*-latin-*-normal.woff)

Usage:
    python3 build_demo.py --inter-500 ... --inter-700 ... --mono-500 ... --mono-700 ... --out assets
"""
import argparse, json, os, sys

W, H, FR = 960, 540, 25
DURATION = 14.0
OP = int(DURATION * FR)


def f(sec):
    return round(sec * FR)


# ---------------------------------------------------------------- palette
def hexc(h, a=1.0):
    h = h.lstrip("#")
    return [round(int(h[i:i + 2], 16) / 255, 4) for i in (0, 2, 4)] + [a]


BG = "#0d1117"
PANEL = "#161b22"
PANEL_BAR = "#1c2330"
BORDER = "#30363d"
TEXT = "#e6edf3"
DIM = "#8b949e"
ORANGE = "#e58a6a"   # session API (macA)
BLUE = "#58a6ff"     # session Frontend (winB)
GREEN = "#3fb950"


# ---------------------------------------------------------------- fonts -> outlines
from fontTools.ttLib import TTFont
from fontTools.pens.basePen import BasePen


class _Pen(BasePen):
    def __init__(self, gs):
        super().__init__(gs)
        self.contours = []
        self.cur = None

    def _moveTo(self, pt):
        self.cur = [[pt, (0, 0), (0, 0)]]

    def _lineTo(self, pt):
        self.cur.append([pt, (0, 0), (0, 0)])

    def _curveToOne(self, c1, c2, pt):
        last = self.cur[-1]
        last[2] = (c1[0] - last[0][0], c1[1] - last[0][1])
        self.cur.append([pt, (c2[0] - pt[0], c2[1] - pt[1]), (0, 0)])

    def _qCurveToOne(self, q, pt):
        p0 = self.cur[-1][0]
        c1 = (p0[0] + 2 / 3 * (q[0] - p0[0]), p0[1] + 2 / 3 * (q[1] - p0[1]))
        c2 = (pt[0] + 2 / 3 * (q[0] - pt[0]), pt[1] + 2 / 3 * (q[1] - pt[1]))
        self._curveToOne(c1, c2, pt)

    def _closePath(self):
        c = self.cur
        if len(c) > 1 and c[0][0] == c[-1][0]:
            c[0][1] = c[-1][1]
            c.pop()
        self.contours.append(c)
        self.cur = None

    _endPath = _closePath


class Font:
    def __init__(self, path):
        self.tt = TTFont(path)
        self.gs = self.tt.getGlyphSet()
        self.cmap = self.tt.getBestCmap()
        self.upm = self.tt["head"].unitsPerEm
        self.cache = {}

    def glyph(self, ch):
        if ch not in self.cache:
            name = self.cmap.get(ord(ch))
            if name is None:
                raise KeyError(f"glyph {ch!r} missing in font")
            pen = _Pen(self.gs)
            self.gs[name].draw(pen)
            self.cache[ch] = (self.tt["hmtx"][name][0], pen.contours)
        return self.cache[ch]

    def width(self, s, size, track=0.0):
        return sum(self.glyph(c)[0] for c in s) * size / self.upm + track * len(s)


# ---------------------------------------------------------------- lottie primitives
class KF(list):
    """Keyframes: [(frame, value, ease_out_of_this_key), ...]; ease in {'lin','out','inout','back','hold'}."""


EASES = {
    "lin": ((0.0, 0.0), (1.0, 1.0)),
    "out": ((0.33, 1.0), (0.68, 1.0)),
    "inout": ((0.65, 0.0), (0.35, 1.0)),
    "back": ((0.34, 1.56), (0.64, 1.0)),
}


def r2(v, n=2):
    return round(v, n)


def prop(v):
    if isinstance(v, KF):
        ks = []
        for i, (t, val, ease) in enumerate(v):
            val = list(val) if isinstance(val, (list, tuple)) else [val]
            k = {"t": t, "s": [r2(x, 3) for x in val]}
            if i < len(v) - 1:
                if ease == "hold":
                    k["h"] = 1
                else:
                    (ox, oy), (ix, iy) = EASES[ease]
                    n = len(val)
                    k["o"] = {"x": [ox] * n, "y": [oy] * n}
                    k["i"] = {"x": [ix] * n, "y": [iy] * n}
            ks.append(k)
        return {"a": 1, "k": ks}
    if isinstance(v, (list, tuple)):
        return {"a": 0, "k": [r2(x, 3) for x in v]}
    return {"a": 0, "k": r2(v, 3)}


def tr(p=(0, 0), a=(0, 0), s=(100, 100), r=0, o=100):
    return {"ty": "tr", "p": prop(p), "a": prop(a), "s": prop(s), "r": prop(r), "o": prop(o), "sk": prop(0), "sa": prop(0)}


def fill(color, opacity=100):
    return {"ty": "fl", "c": prop(hexc(color)[:3] + [1]), "o": prop(opacity), "r": 1}


def stroke(color, w, opacity=100, dash=None, cap=2, join=2):
    d = {"ty": "st", "c": prop(hexc(color)[:3] + [1]), "o": prop(opacity), "w": prop(w), "lc": cap, "lj": join, "ml": 4}
    if dash:
        on, off, offset = dash
        d["d"] = [
            {"n": "d", "nm": "dash", "v": prop(on)},
            {"n": "g", "nm": "gap", "v": prop(off)},
            {"n": "o", "nm": "offset", "v": prop(offset)},
        ]
    return d


def group(items, name="g", **trkw):
    return {"ty": "gr", "nm": name, "it": items + [tr(**trkw)]}


def rect(cx, cy, w, h, rad=0, fc=None, fo=100, sc=None, sw=1.5, so=100, name="rect", **trkw):
    items = [{"ty": "rc", "d": 1, "s": prop([w, h]), "p": prop([cx, cy]), "r": prop(rad)}]
    if sc:
        items.append(stroke(sc, sw, so))
    if fc:
        items.append(fill(fc, fo))
    return group(items, name, **trkw)


def ellipse(cx, cy, rx, ry=None, fc=None, fo=100, sc=None, sw=1.5, so=100, name="ellipse", **trkw):
    ry = rx if ry is None else ry
    items = [{"ty": "el", "d": 1, "s": prop([rx * 2, ry * 2]), "p": prop([cx, cy])}]
    if sc:
        items.append(stroke(sc, sw, so))
    if fc:
        items.append(fill(fc, fo))
    return group(items, name, **trkw)


def poly(points, color, w, closed=False, name="poly", opacity=100, dash=None, trim=None, **trkw):
    n = len(points)
    v = [[r2(x), r2(y)] for x, y in points]
    z = [[0, 0]] * n
    items = [{"ty": "sh", "ks": {"a": 0, "k": {"c": closed, "v": v, "i": z, "o": z}}}]
    if trim is not None:
        items.append({"ty": "tm", "s": prop(0), "e": prop(trim), "o": prop(0), "m": 1})
    items.append(stroke(color, w, opacity, dash))
    return group(items, name, **trkw)


def text(font, s, x, y, size, color, anchor="l", track=0.0, typed=None, opacity=100, name=None):
    """Return list of glyph groups. typed=(start_frame, chars_per_sec) reveals one glyph at a time."""
    width = font.width(s, size, track)
    x0 = x - (width / 2 if anchor == "c" else width if anchor == "r" else 0)
    sc = size / font.upm
    groups, pen = [], x0
    for i, ch in enumerate(s):
        adv, contours = font.glyph(ch)
        if contours:
            items = []
            for c in contours:
                items.append({"ty": "sh", "ks": {"a": 0, "k": {
                    "c": True,
                    "v": [[r2(n[0][0] * sc, 1), r2(-n[0][1] * sc, 1)] for n in c],
                    "i": [[r2(n[1][0] * sc, 1), r2(-n[1][1] * sc, 1)] for n in c],
                    "o": [[r2(n[2][0] * sc, 1), r2(-n[2][1] * sc, 1)] for n in c],
                }}})
            items.append(fill(color))
            if typed:
                t0 = typed[0] + i * FR / typed[1]
                o = KF([(0, 0, "hold"), (round(t0), 100, "lin")])
            else:
                o = opacity
            groups.append(group(items, f"{name or 'txt'}-{ch}", p=(r2(pen, 1), r2(y, 1)), o=o))
        pen += adv * sc + track
    return groups


# ---------------------------------------------------------------- scene
class Comp:
    def __init__(self):
        self.layers = []  # painting order, bottom first

    def add(self, name, shapes, ip=0, op=OP, p=(0, 0), a=(0, 0), s=(100, 100), o=100, r=0):
        self.layers.append({
            "ddd": 0, "ty": 4, "nm": name, "sr": 1,
            "ks": {"o": prop(o), "r": prop(r), "p": prop(p), "a": prop(a), "s": prop(s)},
            "ao": 0, "shapes": list(reversed(shapes)), "ip": max(0, ip), "op": op, "st": 0, "bm": 0,
        })

    def emit(self):
        out = []
        for i, l in enumerate(reversed(self.layers)):
            l = dict(l)
            l["ind"] = i + 1
            out.append(l)
        return {
            "v": "5.7.4", "fr": FR, "ip": 0, "op": OP, "w": W, "h": H, "ddd": 0,
            "nm": "peerlink - LAN messaging for Claude Code sessions", "assets": [], "layers": out, "markers": [],
        }


def fade(t0, dur=0.35, to=100, frm=0):
    return KF([(f(t0), frm, "out"), (f(t0 + dur), to, "lin")])


def fade_inout(t_in, t_out, d_in=0.3, d_out=0.3):
    return KF([(f(t_in) - 1, 0, "lin") if f(t_in) > 0 else (0, 0, "lin"),
               (f(t_in) + f(d_in), 100, "hold"), (f(t_out), 100, "lin"), (f(t_out) + f(d_out), 0, "lin")])


def pop(t0, dur=0.45, frm=90):
    return KF([(f(t0), (frm, frm), "back"), (f(t0 + dur), (100, 100), "lin")])


def build(fonts):
    sans5, sans7, mono5, mono7 = fonts
    c = Comp()

    # ----- background
    c.add("bg", [rect(W / 2, H / 2, W, H, 0, fc=BG, name="bg")])

    # ----- panels
    PY, PH, PW = 100, 292, 310
    AX, BX = 36, 614

    def panel(px, title_s, t_pop):
        sh = [
            rect(px + PW / 2, PY + PH / 2, PW, PH, 14, fc=PANEL, sc=BORDER, sw=1.5, name="panel"),
            rect(px + PW / 2, PY + 18, PW - 3, 36, 13, fc=PANEL_BAR, name="bar"),
            rect(px + PW / 2, PY + 30, PW - 3, 12, 0, fc=PANEL_BAR, name="bar-fill"),
            ellipse(px + 20, PY + 18, 5, fc="#ff5f56", name="dot-r"),
            ellipse(px + 38, PY + 18, 5, fc="#ffbd2e", name="dot-y"),
            ellipse(px + 56, PY + 18, 5, fc="#27c93f", name="dot-g"),
        ]
        sh += text(sans5, title_s, px + PW / 2 + 22, PY + 23, 14, DIM, anchor="c", name="bar-title")
        cx, cy = px + PW / 2, PY + PH / 2
        c.add("panel-" + title_s.split()[0], sh, ip=f(t_pop), p=(cx, cy), a=(cx, cy), s=pop(t_pop, 0.5, 90), o=fade(t_pop, 0.4))

    panel(AX, "macA  ·  macOS", 0.45)
    panel(BX, "winB  ·  Windows", 0.6)

    # ----- relay chips + link
    CH_W, CH_H, CY = 60, 30, PY + 118
    chipA_x, chipB_x = AX + PW + 10 + CH_W / 2, BX - 10 - CH_W / 2
    for nm, cx, t in (("chip-relay-A", chipA_x, 1.1), ("chip-relay-B", chipB_x, 1.2)):
        sh = [rect(cx, CY, CH_W, CH_H, 8, fc=PANEL_BAR, sc=BORDER, sw=1.5, name="chip")]
        sh += text(mono5, "relay", cx, CY + 5, 13, TEXT, anchor="c", name="chip-t")
        c.add(nm, sh, ip=f(t), p=(cx, CY), a=(cx, CY), s=pop(t, 0.4, 70), o=fade(t, 0.3))

    lx0, lx1 = chipA_x + CH_W / 2, chipB_x - CH_W / 2
    c.add("lan-link", [poly([(lx0, CY), (lx1, CY)], BLUE, 2.5, name="link", trim=KF([(f(1.4), 0, "out"), (f(2.0), 100, "lin")]),
                            dash=(7, 7, KF([(0, 0, "lin"), (OP, -14 * 40, "lin")])))], ip=f(1.4), o=100)
    lab = "same LAN  ·  no cloud"
    c.add("lan-label", text(mono5, lab, (lx0 + lx1) / 2, CY - 26, 12, DIM, anchor="c", name="lan-label"), ip=f(1.8), o=fade(1.8, 0.4))
    # tiny lock icon above label
    cxm = (lx0 + lx1) / 2
    c.add("lock", [
        rect(cxm, CY - 60 + 4, 12, 9, 2, fc=DIM, name="lock-body"),
        poly([(cxm - 3.5, CY - 60 - 0.5), (cxm - 3.5, CY - 60 - 4), (cxm + 3.5, CY - 60 - 4), (cxm + 3.5, CY - 60 - 0.5)], DIM, 2, name="lock-shackle"),
    ], ip=f(1.8), o=fade(1.8, 0.4))

    # ----- captions
    def caption(s, t_in, t_out):
        c.add("caption", text(sans5, s, W / 2, 452, 21, TEXT, anchor="c", name="cap"), ip=f(t_in) - 1, op=f(t_out) + f(0.4) + 1,
              p=KF([(f(t_in), (0, 8), "out"), (f(t_in + 0.4), (0, 0), "lin")]), o=fade_inout(t_in, t_out, 0.4, 0.3))

    caption("Remote sessions show up in ListAgents like local ones", 1.7, 3.7)
    caption("Messages hop over your LAN: no cloud, no internet", 3.9, 6.3)
    caption("Replies come back the same way", 6.5, 9.7)

    # ----- panel A content
    ax0 = AX + 24
    c.add("A-cmd1", text(mono5, "> ListAgents", ax0, PY + 66, 15, TEXT, typed=(f(1.9), 40), name="A-cmd1"), ip=f(1.9) - 1)
    c.add("A-row-local", text(mono5, "API", ax0 + 14, PY + 98, 15, ORANGE, name="A-row1") + text(mono5, "local", AX + PW - 24, PY + 98, 13, DIM, anchor="r", name="A-row1b"),
          ip=f(2.4), o=fade(2.4, 0.3))
    hl_y = PY + 128
    c.add("A-row-remote", [rect(AX + PW / 2, hl_y - 5, PW - 28, 28, 7, fc=BLUE, fo=14, name="hl")]
          + text(mono5, "winB/Frontend", ax0 + 14, PY + 129, 15, BLUE, name="A-row2")
          + [rect(AX + PW - 24 - 29, hl_y - 6, 58, 20, 10, sc=BLUE, sw=1.2, name="pill")]
          + text(mono5, "remote", AX + PW - 24 - 29, hl_y - 1.5, 12, BLUE, anchor="c", name="A-row2b"),
          ip=f(2.7), o=fade(2.7, 0.3), p=KF([(f(2.7), (-8, 0), "out"), (f(3.1), (0, 0), "lin")]))
    c.add("A-cmd2", text(mono5, "> SendMessage winB/Frontend", ax0, PY + 172, 15, TEXT, typed=(f(3.95), 40), name="A-cmd2"), ip=f(3.95) - 1)

    def bubble(cx, cy, w, h, color, msg, t, size=14, check=False, name="bubble"):
        sh = [rect(cx, cy, w, h, 12, fc=color, fo=16, sc=color, sw=1.4, name="bub")]
        tx = cx - w / 2 + 14
        sh += text(mono5, msg, tx, cy + 5, size, TEXT, name="bub-t")
        if check:
            kx, ky = cx + w / 2 - 22, cy
            sh.append(poly([(kx - 6, ky), (kx - 2, ky + 5), (kx + 6, ky - 5)], GREEN, 2.6, name="check"))
        c.add(name, sh, ip=f(t), p=(cx, cy), a=(cx, cy), s=pop(t, 0.45, 80), o=fade(t, 0.3))

    out_msg = "Is the /users endpoint ready?"
    bw = mono5.width(out_msg, 14) + 28
    bubble(AX + 24 + bw / 2, PY + 205, bw, 36, ORANGE, out_msg, 4.75, name="A-bubble-out")
    rep_msg = "Yes: live on staging"
    rw = mono5.width(rep_msg, 14) + 28 + 28
    bubble(AX + 24 + rw / 2, PY + 248, rw, 36, BLUE, rep_msg, 9.1, check=True, name="A-bubble-reply")

    # ----- panel B content
    bx0 = BX + 24
    c.add("B-status", [ellipse(bx0 + 5, PY + 61, 5, fc=GREEN, name="live")] + text(mono5, "Frontend", bx0 + 20, PY + 66, 15, TEXT, name="B-status") + text(mono5, "idle", BX + PW - 24, PY + 66, 13, DIM, anchor="r", name="B-status2"),
          ip=f(1.2), o=fade(1.2, 0.4))
    c.add("B-from", text(mono5, "from macA/API", bx0, PY + 104, 12, DIM, name="B-from"), ip=f(6.25), o=fade(6.25, 0.3))
    bubble(bx0 + bw / 2, PY + 128, bw, 36, ORANGE, out_msg, 6.25, name="B-bubble-in")
    # typing dots
    dots = []
    for i in range(3):
        base = f(6.8) + i * 3
        kfs = [(f(6.7), 40, "inout")]
        t = base
        for _ in range(3):
            kfs += [(t, 40, "inout"), (t + 5, 100, "inout"), (t + 10, 40, "inout")]
            t += 12
        kfs = KF(sorted({k[0]: k for k in kfs}.values()))
        dots.append(ellipse(bx0 + 10 + i * 16, PY + 178, 4.5, fc=BLUE, name=f"dot{i}", o=kfs))
    c.add("B-typing", dots, ip=f(6.7), op=f(7.4), o=100)
    rep_x = bx0 + rw / 2
    bubble(rep_x, PY + 178, rw, 36, BLUE, rep_msg, 7.4, check=True, name="B-bubble-reply")

    # ----- packets
    def packet(color, pts, name):
        # pts: list of (time_sec, (x,y)); segments eased lin/out
        for k, (lag, scale, op_) in enumerate(((0, 1.0, 100), (2, 0.75, 55), (4, 0.5, 28))):
            kfs = KF([(f(t) + lag, xy, "lin" if 0 < j < len(pts) - 2 else "inout") for j, (t, xy) in enumerate(pts)])
            sh = [ellipse(0, 0, 14 * scale, fc=color, fo=22, name="glow"), ellipse(0, 0, 8 * scale, fc=color, name="core")]
            end = f(pts[-1][0]) + lag
            fo = KF([(f(pts[0][0]) + lag, op_, "hold"), (end - 4, op_, "lin"), (end, 0, "lin")])
            c.add(f"{name}-{k}", sh, ip=f(pts[0][0]) + lag, op=end + 1, p=kfs, o=fo)

    packet(ORANGE, [(5.0, (AX + 24 + bw, PY + 205)), (5.3, (chipA_x, CY)), (6.0, (chipB_x, CY)), (6.3, (bx0 + 6, PY + 128))], "packet-out")
    packet(BLUE, [(7.8, (rep_x + rw / 2 - 10, PY + 178)), (8.1, (chipB_x, CY)), (8.8, (chipA_x, CY)), (9.1, (AX + 24 + rw - 10, PY + 248))], "packet-back")

    # relay "ping" rings
    def ring(cx, t, color, name):
        c.add(name, [ellipse(cx, CY, 22, 15, sc=color, sw=2, name="ring")], ip=f(t), op=f(t + 0.5), p=(cx, CY), a=(cx, CY),
              s=KF([(f(t), (60, 60), "out"), (f(t + 0.5), (170, 170), "lin")]), o=KF([(f(t), 80, "out"), (f(t + 0.5), 0, "lin")]))

    ring(chipA_x, 5.3, ORANGE, "ring1")
    ring(chipB_x, 6.0, ORANGE, "ring2")
    ring(chipB_x, 8.1, BLUE, "ring3")
    ring(chipA_x, 8.8, BLUE, "ring4")

    # ----- fade scene out, closing card
    c.add("cover", [rect(W / 2, H / 2, W, H, 0, fc=BG, name="cover")], ip=f(9.7), o=KF([(f(9.7), 0, "inout"), (f(10.3), 100, "lin")]))

    # ----- title (above the cover so it stays visible on frame 0 and fades back in for a seamless loop)
    title = "Claude Code sessions that talk across machines"
    c.add("title", text(sans7, title, W / 2, 62, 32, TEXT, anchor="c", name="title"),
          o=KF([(0, 100, "hold"), (f(9.7), 100, "lin"), (f(10.1), 0, "hold"), (f(13.6), 0, "lin"), (OP - 1, 100, "lin")]))

    cx = W / 2
    c.add("closing-brand", text(sans7, "peerlink", cx, 232, 78, TEXT, anchor="c", track=-1.5, name="brand")
          + [ellipse(cx + sans7.width("peerlink", 78, -1.5) / 2 + 12, 230 - 8, 7, fc=ORANGE, name="brand-dot")],
          ip=f(10.3), p=KF([(f(10.3), (0, 14), "out"), (f(10.9), (0, 0), "lin")]), o=KF([(f(10.3), 0, "out"), (f(10.8), 100, "hold"), (f(13.6), 100, "lin"), (f(14.0) - 1, 0, "lin")]))
    sub = "Let Claude Code sessions message each other across your LAN."
    c.add("closing-sub", text(sans5, sub, cx, 282, 21, DIM, anchor="c", name="sub"),
          ip=f(10.7), o=KF([(f(10.7), 0, "out"), (f(11.1), 100, "hold"), (f(13.6), 100, "lin"), (f(14.0) - 1, 0, "lin")]))

    feats = ["Zero dependencies", "macOS · Linux · Windows", "Stays on your LAN"]
    gap, hgt = 14, 32
    widths = [sans5.width(s, 15) + 34 for s in feats]
    xs, x = [], cx - (sum(widths) + gap * (len(widths) - 1)) / 2
    for w_ in widths:
        xs.append(x + w_ / 2)
        x += w_ + gap
    sh = []
    for s, w_, xc in zip(feats, widths, xs):
        sh.append(rect(xc, 336, w_, hgt, 16, fc=PANEL, sc=BORDER, sw=1.3, name="chip"))
        sh += text(sans5, s, xc, 341, 15, TEXT, anchor="c", name="feat")
    c.add("closing-feats", sh, ip=f(11.1), p=KF([(f(11.1), (0, 10), "out"), (f(11.6), (0, 0), "lin")]),
          o=KF([(f(11.1), 0, "out"), (f(11.5), 100, "hold"), (f(13.6), 100, "lin"), (f(14.0) - 1, 0, "lin")]))

    cmd = "github.com/mehmetraufoguz/peerlink"
    cw = mono5.width(cmd, 17) + 56
    sh = [rect(cx, 400, cw, 44, 10, fc=PANEL, sc=BLUE, sw=1.5, name="cmd-box")]
    sh += text(mono5, cmd, cx, 406, 17, BLUE, anchor="c", name="cmd")
    c.add("closing-cmd", sh, ip=f(11.5), p=KF([(f(11.5), (0, 10), "out"), (f(12.0), (0, 0), "lin")]),
          o=KF([(f(11.5), 0, "out"), (f(11.9), 100, "hold"), (f(13.6), 100, "lin"), (f(14.0) - 1, 0, "lin")]))

    return c.emit()


# ---------------------------------------------------------------- render
def render_frames(json_path, width, height, frames=None):
    from rlottie_python import LottieAnimation

    anim = LottieAnimation.from_file(json_path)
    total = anim.lottie_animation_get_totalframe()
    for i in (range(total) if frames is None else frames):
        yield anim.render_pillow_frame(frame_num=i, width=width, height=height).convert("RGB")


def write_gif(json_path, out_path, width=800):
    """Flat-colour UI animation: one shared 256-colour palette, no dithering, delta-encoded frames."""
    from PIL import Image

    height = round(width * H / W)
    frames = list(render_frames(json_path, width, height))
    sample = frames[:: max(1, len(frames) // 14)]
    # a swatch strip of the brand colours keeps small saturated shapes (traffic lights, checkmark) from being merged away
    keys = [BG, PANEL, PANEL_BAR, BORDER, TEXT, DIM, ORANGE, BLUE, GREEN, "#ff5f56", "#ffbd2e", "#27c93f"]
    strip_h = 48
    sheet = Image.new("RGB", (width, height * len(sample) + strip_h))
    for i, im in enumerate(sample):
        sheet.paste(im, (0, i * height))
    for i, k in enumerate(keys):
        sheet.paste(Image.new("RGB", (width // len(keys) + 1, strip_h), k), (i * (width // len(keys)), height * len(sample)))
    pal = sheet.quantize(colors=256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    q = [im.quantize(palette=pal, dither=Image.Dither.NONE) for im in frames]
    q[0].save(out_path, save_all=True, append_images=q[1:], duration=round(1000 / FR), loop=0, optimize=True, disposal=1)
    return len(frames)


def write_mp4(json_path, out_path, width=1920):
    import subprocess, imageio_ffmpeg

    height = round(width * H / W)
    cmd = [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
           "-s", f"{width}x{height}", "-r", str(FR), "-i", "-", "-c:v", "libx264", "-preset", "slow", "-crf", "17",
           "-pix_fmt", "yuv420p", "-movflags", "+faststart", out_path]
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    for im in render_frames(json_path, width, height):
        p.stdin.write(im.tobytes())
    p.stdin.close()
    return p.wait()


def write_social(json_path, out_path):
    """1280x640 PNG for GitHub's social preview: the closing card, cropped to 2:1."""
    im = next(render_frames(json_path, 1280, 720, frames=[f(13.2)]))
    im.crop((0, 40, 1280, 680)).save(out_path, optimize=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--inter-500", required=True)
    ap.add_argument("--inter-700", required=True)
    ap.add_argument("--mono-500", required=True)
    ap.add_argument("--mono-700", required=True)
    ap.add_argument("--out", default="assets")
    ap.add_argument("--only", choices=["json", "gif", "mp4", "social"], nargs="*", default=["json", "gif", "mp4", "social"])
    ap.add_argument("--gif-width", type=int, default=800)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    jp = os.path.join(a.out, "peerlink-demo.json")
    if "json" in a.only:
        fonts = [Font(p) for p in (a.inter_500, a.inter_700, a.mono_500, a.mono_700)]
        doc = build(fonts)
        with open(jp, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, separators=(",", ":"))
        print(f"{jp}: {os.path.getsize(jp) / 1024:.0f} KiB, {len(doc['layers'])} layers")
    if "gif" in a.only:
        gp = os.path.join(a.out, "peerlink-demo.gif")
        n = write_gif(jp, gp, a.gif_width)
        print(f"{gp}: {os.path.getsize(gp) / 1024:.0f} KiB, {n} frames")
    if "mp4" in a.only:
        mp = os.path.join(a.out, "peerlink-demo.mp4")
        write_mp4(jp, mp)
        print(f"{mp}: {os.path.getsize(mp) / 1024:.0f} KiB")
    if "social" in a.only:
        sp = os.path.join(a.out, "social-preview.png")
        write_social(jp, sp)
        print(f"{sp}: {os.path.getsize(sp) / 1024:.0f} KiB")


if __name__ == "__main__":
    main()
