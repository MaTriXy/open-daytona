"""Render the README's figures into docs/assets/: the project page's favicon, results chart and architecture diagram
(light and dark), the terminal demo (animated SVG from demo.cast, a real asciinema recording) and the 1280x640
social-preview card. The lockup (lockup-light.svg, lockup-dark.svg: the sandbox-tray icon beside the wordmark in IBM
Plex Mono SemiBold, converted to outlines) is not drawn here; it is checked in as is, and the social card embeds it.

usage: uv run --with resvg-py python docs/assets/src/render_assets.py
       (with plain python3 it writes every SVG and skips social-preview.png, the one raster, which needs resvg-py)

Results figures (seconds, medians), from replays of the same 1,536 recorded terminal-agent RL episodes, every command
timed from the same client machine:
  command round trip   open-daytona 0.070 (with CPU admission, the default)   Daytona 0.156
  sandbox ready        open-daytona 4.0   (1,536 at once, before admission)   Daytona 32.1
"""
import json
import os
import re
from xml.sax.saxutils import escape

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SANS = "-apple-system, BlinkMacSystemFont, 'Segoe UI', 'Noto Sans', Helvetica, Arial, sans-serif"
MONO = "ui-monospace, SFMono-Regular, 'SF Mono', Menlo, Consolas, 'Liberation Mono', monospace"

THEMES = {
    "light": dict(text="#1f2328", text2="#59636e", muted="#818b98", grid="#d1d9e0", panel="#f6f8fa",
                  border="#d1d9e0", ours="#2a78d6", base="#eb6834", ours_soft="#ddeafb", box="#ffffff"),
    "dark": dict(text="#e6edf3", text2="#9198a1", muted="#6e7681", grid="#30363d", panel="#151b23",
                 border="#3d444d", ours="#3987e5", base="#d95926", ours_soft="#0f2a4a", box="#0d1117"),
}


def write(name, body):
    with open(os.path.join(OUT, name), "w") as f:
        f.write(body)


def t(x, y, s, size=14, fill="#000", weight=400, anchor="start", family=SANS, extra=""):
    return ('<text x="%g" y="%g" font-family="%s" font-size="%g" font-weight="%d" fill="%s" text-anchor="%s"%s>%s'
            '</text>' % (x, y, family, size, weight, fill, anchor, extra, escape(s)))


# ---------------------------------------------------------------- favicon: the lockup's sandbox tray, simplified
def render_favicon():
    """The lockup's icon is an open tray of teal sand with a > prompt in it. At 16 and 32 px the prompt smears into
    the sand, so the favicon leaves it out and draws the tray with a thicker wall and a larger mound. The colours
    follow the browser's light or dark scheme."""
    write("favicon.svg",
          '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 4 128 128" width="128" height="128">'
          '<title>open-daytona</title>'
          '<style>.t{stroke:#1F2328}.s{fill:#0F766E}'
          '@media (prefers-color-scheme: dark){.t{stroke:#F0F6FC}.s{fill:#2DD4BF}}</style>'
          '<path class="t" d="M11 30 V88 a18 18 0 0 0 18 18 H99 a18 18 0 0 0 18 -18 V30" fill="none" stroke-width="16" '
          'stroke-linecap="round" stroke-linejoin="round"/>'
          '<path class="s" d="M25 58 Q64 38 103 58 V84 a8 8 0 0 1 -8 8 H33 a8 8 0 0 1 -8 -8 Z"/></svg>\n')


# ---------------------------------------------------------------- results chart: two panels, each its own scale
def render_results(mode, narrow=False):
    """narrow: the two panels stacked, 480 wide, for phone screens (the project page picks it by width)."""
    c = THEMES[mode]
    W, H = (480, 470) if narrow else (960, 250)
    panels = [
        ("Command round trip, median", "open-daytona with CPU admission; 172k commands", [("open-daytona", 0.070, "0.070 s"),
                                                                 ("Daytona", 0.156, "0.156 s")], 0.2, ["0", "0.1", "0.2 s"]),
        ("Sandbox ready after create, median", "open-daytona with all 1,536 at once", [("open-daytona", 4.0, "4.0 s"),
                                                                       ("Daytona", 32.1, "32.1 s")], 40, ["0", "20", "40 s"]),
    ]
    o = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %d %d" width="%d" height="%d">' % (W, H, W, H),
         '<title>Median command round trip and sandbox create time, open-daytona and Daytona</title>']
    pw, gap = 440, 80
    for k, (title, sub, rows, vmax, ticks) in enumerate(panels):
        x0, y0 = (20, k * 230) if narrow else (k * (pw + gap), 0)
        o.append('<g transform="translate(0 %d)">' % y0)
        lab_w = 112
        bx0, bx1 = x0 + lab_w, x0 + pw - 70
        o.append(t(x0, 26, title, 17, c["text"], 600))
        o.append(t(x0, 48, sub + "; lower is better", 13, c["text2"]))
        top, band = 78, 58
        for i, tk in enumerate(ticks):
            gx = bx0 + (bx1 - bx0) * i / (len(ticks) - 1)
            o.append('<line x1="%g" y1="%g" x2="%g" y2="%g" stroke="%s" stroke-width="1"/>'
                     % (gx, top - 6, gx, top + band * 2 + 4, c["grid"]))
            o.append(t(gx, top + band * 2 + 24, tk, 12, c["muted"], 400, "middle"))
        for i, (name, v, label) in enumerate(rows):
            y = top + i * band + 12
            col = c["ours"] if i == 0 else c["base"]
            w = (bx1 - bx0) * v / vmax
            o.append('<path d="M%g %g h%g a4 4 0 0 1 4 4 v16 a4 4 0 0 1 -4 4 h%g z" fill="%s"/>'
                     % (bx0, y, w - 4, -(w - 4), col))
            o.append(t(bx0 - 12, y + 17, name, 14, c["text"], 600 if i == 0 else 400, "end"))
            o.append(t(bx0 + w + 8, y + 17, label, 14, c["text"], 600))
        o.append("</g>")
    o.append("</svg>\n")
    write("results-%s%s.svg" % (mode, "-narrow" if narrow else ""), "".join(o))


# ---------------------------------------------------------------- architecture
def box(x, y, w, h, c, fill=None, stroke=None, rx=10, dash=False):
    return ('<rect x="%g" y="%g" width="%g" height="%g" rx="%g" fill="%s" stroke="%s" stroke-width="1.5"%s/>'
            % (x, y, w, h, rx, fill or c["box"], stroke or c["border"], ' stroke-dasharray="6 5"' if dash else ""))


def arrow(x1, y1, x2, y2, c, color=None):
    col = color or c["text2"]
    return ('<line x1="%g" y1="%g" x2="%g" y2="%g" stroke="%s" stroke-width="1.8"/>'
            '<path d="M%g %g l-9 -5 v10 z" fill="%s"/>' % (x1, y1, x2 - 8, y2, col, x2, y2, col))


def render_arch(mode):
    c = THEMES[mode]
    W, H = 960, 470
    o = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %d %d" width="%d" height="%d">' % (W, H, W, H),
         '<title>open-daytona architecture: clients, gateway, Slurm pilot jobs running gVisor sandboxes</title>']
    # clients
    o.append(box(10, 120, 190, 210, c))
    o.append(t(105, 150, "RL rollout workers", 15, c["text"], 600, "middle"))
    for i, (a, b) in enumerate([("daytona SDK", "0.x and 2.x, unmodified"), ("sbxclient.py", "stdlib Python client"),
                                ("rl_adapter.py", "asyncio sandbox object")]):
        y = 168 + i * 52
        o.append(box(24, y, 162, 42, c, c["panel"], c["border"], 7))
        o.append(t(105, y + 18, a, 13, c["text"], 600, "middle", MONO))
        o.append(t(105, y + 34, b, 11.5, c["text2"], 400, "middle"))
    o.append(arrow(200, 225, 262, 225, c))
    o.append(t(231, 214, "HTTP", 11.5, c["text2"], 400, "middle"))
    # gateway
    o.append(box(262, 100, 220, 250, c, c["ours_soft"], c["ours"]))
    o.append(t(372, 130, "gateway.py", 16, c["text"], 700, "middle", MONO))
    o.append(t(372, 149, "one HTTP endpoint for the pool", 12, c["text2"], 400, "middle"))
    for i, (a, b) in enumerate([("/v1, /api, /api/v2", "own API + both Daytona protocols"),
                                ("CPU admission", "FIFO queue, 0.8 core per sandbox"),
                                ("placement", "least loaded node, cached image")]):
        y = 166 + i * 58
        o.append(box(276, y, 192, 48, c, c["box"], c["border"], 7))
        o.append(t(372, y + 20, a, 13, c["text"], 600, "middle"))
        o.append(t(372, y + 37, b, 11.5, c["text2"], 400, "middle"))
    o.append(arrow(482, 225, 540, 225, c))
    o.append(t(511, 214, "HTTP", 11.5, c["text2"], 400, "middle"))
    # cluster
    o.append(box(540, 16, 410, 440, c, c["panel"], c["border"], 14, dash=True))
    o.append(t(560, 42, "Slurm cluster, as an ordinary user", 15, c["text"], 600))
    o.append(t(560, 61, "no root, no Docker, no subuid range, no delegated cgroup", 12, c["text2"]))
    for i in range(3):
        y = 78 + i * 112
        o.append(box(556, y, 378, 100, c))
        o.append(t(570, y + 22, "pilot job %d" % i, 13, c["text"], 600))
        o.append(t(920, y + 22, "sbxd.py under unshare -Ur", 12, c["text2"], 400, "end", MONO))
        for j in range(4):
            sx = 570 + j * 89
            if j == 3:
                o.append(t(sx + 40, y + 66, "…", 18, c["muted"], 400, "middle"))
                continue
            o.append('<rect x="%g" y="%g" width="80" height="54" rx="6" fill="%s" stroke="%s" stroke-width="1.5"/>'
                     % (sx, y + 34, c["ours_soft"], c["ours"]))
            o.append(t(sx + 40, y + 56, "gVisor", 12, c["text"], 600, "middle"))
            o.append(t(sx + 40, y + 73, "sandbox", 11.5, c["text2"], 400, "middle"))
    o.append(box(556, 414, 378, 32, c, c["box"], c["border"], 7))
    o.append(t(745, 435, "shared image cache: each image built once per pool", 12, c["text2"], 400, "middle"))
    o.append("</svg>\n")
    write("architecture-%s.svg" % mode, "".join(o))


# ---------------------------------------------------------------- terminal demo from the asciinema cast
def cast_frames(path):
    lines = open(path).read().splitlines()
    t_now, frames, screen = 0.0, [], [[]]
    for ln in lines[1:]:
        dt, kind, data = json.loads(ln)
        t_now += dt
        if kind != "o":
            continue
        if "\x1b[2J" in data:
            screen = [[]]
            data = data.split("\x1b[2J", 1)[1]
        i = 0
        while i < len(data):
            if data.startswith("\x1b[1;32m", i):
                screen[-1].append(("p", "")); i += 7; continue
            if data.startswith("\x1b[0m", i):
                i += 4; continue
            ch = data[i]; i += 1
            if ch == "\r":
                continue
            if ch == "\n":
                screen.append([]); continue
            kind_ = "p" if screen[-1] and screen[-1][-1][0] == "p" and screen[-1][-1][1] == "" else "t"
            if kind_ == "p":
                screen[-1][-1] = ("p", ch)
            else:
                screen[-1].append(("t", ch))
        shown = [list(l) for l in screen]
        while len(shown) > 1 and not shown[-1] and not shown[-2]:   # the blank lines after the last output
            shown.pop()
        frames.append((t_now, shown))
    return frames, t_now


def render_demo():
    frames, end = cast_frames(os.path.join(os.path.dirname(os.path.abspath(__file__)), "demo.cast"))
    hold = 4.0
    total = end + hold
    W, fs, lh, top, left = 980, 14, 21, 64, 22
    rows = max(len(s) for _, s in frames)
    H = top + rows * lh + 20
    css = [".f{opacity:0;animation-duration:%.2fs;animation-iteration-count:infinite;"
           "animation-timing-function:step-end}" % total]
    body = []
    for k, (ts, scr) in enumerate(frames):
        te = frames[k + 1][0] if k + 1 < len(frames) else total
        a, b = 100 * ts / total, 100 * te / total
        if b - a < 0.05 and k + 1 < len(frames):
            continue
        css.append("@keyframes k%d{0%%{opacity:0}%.3f%%{opacity:1}%.3f%%{opacity:0}}.k%d{animation-name:k%d}"
                   % (k, a, b, k, k) if b < 100 else
                   "@keyframes k%d{0%%{opacity:0}%.3f%%{opacity:1}}.k%d{animation-name:k%d}" % (k, a, k, k))
        g = ['<g class="f k%d">' % k]
        for r, line in enumerate(scr):
            if not line:
                continue
            y = top + r * lh
            spans = []
            for kind, ch in line:
                if kind == "p":
                    spans.append('<tspan fill="#5ad08a" font-weight="700">$</tspan>')
                else:
                    spans.append(escape(ch))
            g.append('<text x="%d" y="%d" xml:space="preserve">%s</text>' % (left, y, "".join(spans)))
        last = scr[-1]
        cx = left + 8.43 * sum(1 if k_ == "t" else 2 for k_, _ in last) if last else left
        g.append('<rect class="cur" x="%g" y="%d" width="8" height="17" fill="#e6edf3"/>' % (cx, top + (len(scr) - 1) * lh - 13))
        g.append("</g>")
        body.append("".join(g))
    svg = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %d %d" width="%d" height="%d">' % (W, H, W, H),
           '<title>Terminal recording: the unmodified daytona 2.3.0 SDK creates a sandbox on open-daytona, runs a '
           'command in it and deletes it</title>',
           "<style>%s</style>" % "".join(css),
           '<rect width="%d" height="%d" rx="12" fill="#161b22"/>' % (W, H),
           '<rect width="%d" height="36" rx="12" fill="#21262d"/><rect y="24" width="%d" height="12" fill="#21262d"/>' % (W, W),
           '<circle cx="22" cy="18" r="6" fill="#ff5f57"/><circle cx="42" cy="18" r="6" fill="#febc2e"/>'
           '<circle cx="62" cy="18" r="6" fill="#28c840"/>',
           t(W / 2, 23, "daytona SDK 2.3.0 → open-daytona gateway → gVisor sandbox", 13, "#9198a1", 400, "middle"),
           '<g font-family="%s" font-size="%d" fill="#e6edf3">' % (MONO, fs)] + body + ["</g></svg>\n"]
    write("demo.svg", "".join(svg))


# ---------------------------------------------------------------- social preview, 1280 x 640
def render_social():
    W, H = 1280, 640
    with open(os.path.join(OUT, "lockup-light.svg")) as f:
        lockup = f.read()
    lw = float(re.search(r'viewBox="0 0 ([\d.]+) ', lockup).group(1))
    inner = re.sub(r"^<svg[^>]*>|</svg>\s*$", "", lockup.strip())
    inner = re.sub(r"<title>.*?</title>", "", inner)
    k = 820 / lw
    o = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %d %d" width="%d" height="%d">' % (W, H, W, H),
         '<rect width="%d" height="%d" fill="#ffffff"/>' % (W, H),
         '<g transform="translate(%g 78) scale(%.4f)">%s</g>' % ((W - 820) / 2, k, inner),
         t(W / 2, 296, "High-fidelity agent sandboxes on any hardware you already have", 34, "#59636e", 400, "middle",
           family="'IBM Plex Sans', " + SANS)]
    stats = [("0.070 s", "median command round trip", "Daytona: 0.156 s"),
             ("1,536", "recorded RL episodes replayed", "0 lost to an infrastructure error"),
             ("21/21 · 20/20", "SDK checks pass", "daytona 0.234.0 · 2.3.0")]
    for i, (big, l1, l2) in enumerate(stats):
        x = 96 + i * 372
        o.append('<rect x="%d" y="356" width="348" height="132" rx="14" fill="#f6f8fa" stroke="#d1d9e0"/>' % x)
        o.append(t(x + 24, 410, big, 38, "#0f766e", 700))
        o.append(t(x + 24, 442, l1, 20, "#1f2328", 400))
        o.append(t(x + 24, 468, l2, 18, "#59636e", 400))
    o.append(t(96, 580, "github.com/andylizf/open-daytona", 20, "#59636e", 400))
    o.append(t(1184, 580, "Not affiliated with Daytona Platforms, Inc.", 18, "#818b98", 400, "end"))
    o.append("</svg>\n")
    write("social-preview.svg", "".join(o))


if __name__ == "__main__":
    render_favicon()
    for m in THEMES:
        render_results(m)
        render_results(m, narrow=True)
        render_arch(m)
    render_demo()
    render_social()
    try:
        import resvg_py
        png = resvg_py.svg_to_bytes(svg_path=os.path.join(OUT, "social-preview.svg"))
        with open(os.path.join(OUT, "social-preview.png"), "wb") as f:
            f.write(bytes(png))
    except ImportError:
        print("resvg-py not installed: social-preview.png not rewritten")
    print("wrote", sorted(f for f in os.listdir(OUT) if f.endswith(".svg")))
