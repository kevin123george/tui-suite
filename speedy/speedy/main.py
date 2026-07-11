#!/usr/bin/env python3
"""speedy — terminal network speed test TUI"""

import sys, threading, json, time, os, base64, io, socket
from datetime import datetime
from pathlib import Path
from urllib.request import urlopen, Request
from urllib.error import URLError

from rich.ansi import AnsiDecoder
from rich.segment import Segment

import plotext as plt
from textual.app import App, ComposeResult
from textual.widgets import (
    Static, ListView, ListItem, Label,
    Footer, Header, DataTable,
    TabbedContent, TabPane,
)
from textual.widget import Widget
from textual.strip import Strip
from textual.containers import Horizontal, Vertical, ScrollableContainer
from textual.binding import Binding

# ── Paths ──────────────────────────────────────────────────────────────────────
DATA_DIR = Path.home() / ".speedy"
DATA_DIR.mkdir(exist_ok=True)
HIST_FILE = DATA_DIR / "history.json"

# ── Persistence ────────────────────────────────────────────────────────────────
def _load():
    try: return json.loads(HIST_FILE.read_text())
    except: return []

def _save(h): HIST_FILE.write_text(json.dumps(h, indent=2))

# ── Helpers ────────────────────────────────────────────────────────────────────
SPINNER = ["⠋","⠙","⠹","⠸","⠼","⠴","⠦","⠧","⠇","⠏"]

def _speed_bar(mbps, cap=1000, w=32):
    if mbps is None: return "─" * w
    pct = min(mbps / cap, 1.0)
    filled = int(pct * w)
    return "█" * filled + "░" * (w - filled)

def _grade(mbps):
    if mbps >= 500: return "S+", "#a6e3a1"
    if mbps >= 200: return "A",  "#a6e3a1"
    if mbps >= 100: return "B",  "#f9e2af"
    if mbps >= 50:  return "C",  "#f9e2af"
    if mbps >= 25:  return "D",  "#fab387"
    return "F", "#f38ba8"

def _ping_label(ms):
    if ms < 20:  return "Excellent", "#a6e3a1"
    if ms < 50:  return "Good",      "#f9e2af"
    if ms < 100: return "Moderate",  "#fab387"
    return "High", "#f38ba8"

def _kitty_supported():
    return os.environ.get("TERM_PROGRAM","") in ("ghostty","kitty") \
        or "KITTY_WINDOW_ID" in os.environ

_ansi = AnsiDecoder()

# ── Chart widget ────────────────────────────────────────────────────────────────
class ChartWidget(Widget):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._png: bytes | None = None
        self._kitty_seq: str    = ""
        self._ansi_lines: list  = []

    def set_png(self, png: bytes):
        self._png        = png
        self._ansi_lines = []
        self._kitty_seq  = self._encode(png)
        self.refresh()

    def set_plotext(self, text: str):
        self._png        = None
        self._kitty_seq  = ""
        self._ansi_lines = list(_ansi.decode(text)) if text else []
        self.refresh()

    def clear(self):
        self._png = None; self._kitty_seq = ""; self._ansi_lines = []
        self.refresh()

    def _encode(self, png: bytes) -> str:
        w = max(self.size.width, 1); h = max(self.size.height, 1)
        data   = base64.standard_b64encode(png).decode()
        chunks = [data[i:i+4096] for i in range(0, len(data), 4096)]
        parts  = []
        for i, c in enumerate(chunks):
            m = 0 if i == len(chunks)-1 else 1
            if i == 0: parts.append(f"\x1b_Ga=T,f=100,c={w},r={h},m={m},q=2;{c}\x1b\\")
            else:      parts.append(f"\x1b_Gm={m},q=2;{c}\x1b\\")
        return "".join(parts)

    def render_line(self, y: int) -> Strip:
        w  = max(self.size.width, 1)
        bg = Segment(" " * w)
        if self._kitty_seq:
            if y == 0: return Strip([Segment(self._kitty_seq, None, True), bg])
            return Strip([bg])
        if self._ansi_lines and y < len(self._ansi_lines):
            try: return Strip.from_rich_text(self._ansi_lines[y], cell_length=w)
            except Exception: pass
        return Strip([bg])

    def on_resize(self, _):
        if self._png: self._kitty_seq = self._encode(self._png)
        self.refresh()

# ── Matplotlib chart ────────────────────────────────────────────────────────────
def _make_chart(history):
    try:
        import matplotlib; matplotlib.use("Agg")
        import matplotlib.pyplot as mplt
        import matplotlib.gridspec as gridspec
    except ImportError:
        return None

    bg, panel, grid = "#1e1e2e", "#181825", "#313244"
    n     = min(len(history), 20)
    items = history[-n:]

    labels, dl_vals, ul_vals, ping_vals = [], [], [], []
    for r in items:
        ts = r.get("ts","")
        try:
            dt = datetime.fromisoformat(ts)
            labels.append(dt.strftime("%m/%d\n%H:%M"))
        except:
            labels.append(ts[:10])
        dl_vals.append(r.get("download") or 0)
        ul_vals.append(r.get("upload")   or 0)
        ping_vals.append(r.get("ping")   or 0)

    xs = list(range(n))
    fig = mplt.figure(figsize=(16, 8), facecolor=bg)
    gs  = gridspec.GridSpec(2, 1, figure=fig, height_ratios=[3, 2], hspace=0.12)
    ax_s = fig.add_subplot(gs[0])
    ax_p = fig.add_subplot(gs[1], sharex=ax_s)

    def _style(ax):
        ax.set_facecolor(panel)
        ax.tick_params(colors="#6c7086", labelsize=8)
        for sp in ax.spines.values(): sp.set_color(grid)
        ax.grid(color=grid, linewidth=0.5, alpha=0.6)

    _style(ax_s); _style(ax_p)

    w2 = 0.35
    ax_s.bar([x-w2/2 for x in xs], dl_vals, width=w2, color="#89b4fa", alpha=0.85, label="Download")
    ax_s.bar([x+w2/2 for x in xs], ul_vals, width=w2, color="#a6e3a1", alpha=0.85, label="Upload")
    ax_s.set_ylabel("Mbps", color="#6c7086", fontsize=8)
    ax_s.set_title("  Speed History", color="#cdd6f4", fontsize=11,
                   fontweight="bold", loc="left", pad=6)
    ax_s.legend(facecolor=panel, edgecolor=grid, labelcolor="#cdd6f4",
                fontsize=8, loc="upper right")
    ax_s.set_xticks(xs); ax_s.set_xticklabels([])
    ax_s.yaxis.set_tick_params(labelcolor="#6c7086")

    ax_p.plot(xs, ping_vals, color="#f9e2af", linewidth=1.8, marker="o", markersize=4)
    ax_p.fill_between(xs, ping_vals, 0, alpha=0.15, color="#f9e2af")
    ax_p.set_ylabel("Ping (ms)", color="#6c7086", fontsize=8)
    ax_p.set_xticks(xs)
    ax_p.set_xticklabels(labels, color="#6c7086", fontsize=7)
    ax_p.yaxis.set_tick_params(labelcolor="#6c7086")

    fig.tight_layout(pad=0.5)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=120, bbox_inches="tight", facecolor=bg)
    mplt.close(fig)
    return buf.getvalue()

def _make_plotext_chart(history, w, h):
    n     = min(len(history), 20)
    items = history[-n:]
    dl_vals   = [r.get("download") or 0 for r in items]
    ul_vals   = [r.get("upload")   or 0 for r in items]
    ping_vals = [r.get("ping")     or 0 for r in items]
    xs = list(range(n))
    try:
        plt.clf(); plt.subplots(2, 1)
        plt.subplot(1, 1); plt.plotsize(w, int(h * 0.62))
        plt.bar(xs, dl_vals, color="blue", label="Download (Mbps)")
        plt.bar(xs, ul_vals, color="green", label="Upload (Mbps)")
        plt.title("Speed History")
        plt.subplot(2, 1); plt.plotsize(w, int(h * 0.38))
        plt.plot(xs, ping_vals, color="yellow")
        plt.title("Ping (ms)")
        try:    return plt.build()
        except AttributeError:
            old = sys.stdout; sys.stdout = buf = io.StringIO()
            plt.show(); sys.stdout = old; return buf.getvalue()
    except Exception:
        return ""

# ── Main App ────────────────────────────────────────────────────────────────────
class SpeedyApp(App):
    CSS = """
    Screen { background: #1e1e2e; }
    Header { background: #181825; color: #cdd6f4; }
    Footer { background: #181825; color: #585b70; }
    #main  { height: 1fr; }
    #left  { width: 26; border-right: solid #313244; }
    #hist-hdr { height: 1; background: #313244; color: #89b4fa; padding: 0 1; }
    ListView { background: #1e1e2e; border: none; }
    ListItem { background: #1e1e2e; color: #cdd6f4; padding: 0 1; height: 1; }
    ListItem:hover { background: #313244; }
    ListItem.--highlight { background: #45475a; color: #89b4fa; }
    #right { width: 1fr; }
    #isp-line  { height: 1; margin-top: 1; padding: 0 2; color: #6c7086; }
    TabbedContent { height: 1fr; }
    TabPane { padding: 0 1; }
    DataTable { height: 1fr; }
    #chart-area { height: 1fr; }
    #result-sc  { height: 1fr; }
    #status { height: 1; padding: 0 2; color: #585b70; }
    """

    BINDINGS = [
        Binding("r", "run_test",    "Run Test", priority=True),
        Binding("c", "clear_hist",  "Clear",    priority=True),
        Binding("q", "quit",        "Quit",     priority=True),
        Binding("j", "cursor_down", "↓",        show=False),
        Binding("k", "cursor_up",   "↑",        show=False),
    ]

    def __init__(self):
        super().__init__()
        self._history  = _load()
        self._testing  = False
        self._cur      = self._history[-1] if self._history else None
        self._spin_idx = 0
        self._spinner  = None

    # ── Compose ─────────────────────────────────────────────────────────────────
    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal(id="main"):
            with Vertical(id="left"):
                yield Static("  History   r=run test", id="hist-hdr")
                yield ListView(id="hist-list")
            with Vertical(id="right"):
                yield Static("", id="isp-line")
                with TabbedContent(id="tabs"):
                    with TabPane("Results", id="tab-results"):
                        with ScrollableContainer(id="result-sc"):
                            yield Static("", id="result-content")
                    with TabPane("History", id="tab-history"):
                        yield DataTable(id="hist-tbl", zebra_stripes=True)
                    with TabPane("Chart", id="tab-chart"):
                        yield ChartWidget(id="chart-area")
                yield Static("", id="status")
        yield Footer()

    def on_mount(self):
        self.query_one("#hist-tbl", DataTable).add_columns(
            "Time", "Ping", "Download", "Upload", "Server", "ISP"
        )
        self._rebuild_list()
        self._draw_result()
        self._draw_table()
        self._set_isp_line()
        if self._history:
            self._status(
                f"Last test: ↓ {self._cur['download']:.1f} Mbps  "
                f"↑ {self._cur['upload']:.1f} Mbps  "
                f"ping {self._cur['ping']:.0f} ms"
            )
        else:
            self._status("Press [bold #89b4fa]r[/bold #89b4fa] to run your first speed test")

    # ── List ─────────────────────────────────────────────────────────────────────
    def _rebuild_list(self):
        lv = self.query_one("#hist-list", ListView)
        for _ in range(len(list(lv.query(ListItem)))): lv.pop(0)
        for r in reversed(self._history):
            ts = r.get("ts","")
            try:
                lbl = datetime.fromisoformat(ts).strftime("%m/%d %H:%M")
            except:
                lbl = ts[:16]
            dl = r.get("download")
            dl_s = f"{dl:.0f}M" if dl is not None else "?"
            ul = r.get("upload")
            ul_s = f"{ul:.0f}M" if ul is not None else "?"
            lv.append(ListItem(Label(f"{lbl}  ↓{dl_s} ↑{ul_s}")))

    # ── ISP header line ──────────────────────────────────────────────────────────
    def _set_isp_line(self):
        isp = (self._cur or {}).get("isp","")
        isp_part = f"  [#6c7086]{isp}[/#6c7086]" if isp else ""
        self.query_one("#isp-line").update(
            f" [bold #cdd6f4]speedy[/bold #cdd6f4]{isp_part}"
            f"   [#585b70]r=run  c=clear  q=quit[/#585b70]"
        )

    # ── Results tab ──────────────────────────────────────────────────────────────
    def _draw_result(self):
        r = self._cur
        if not r:
            self.query_one("#result-content").update(
                "\n\n  [#6c7086]No tests yet.\n\n"
                "  Press [bold #89b4fa]r[/bold #89b4fa] to run a speed test.[/#6c7086]"
            )
            return

        dl   = r.get("download") or 0
        ul   = r.get("upload")   or 0
        ping = r.get("ping")     or 0
        server  = r.get("server","")
        sponsor = r.get("sponsor","")
        country = r.get("country","")
        isp     = r.get("isp","")
        ts      = r.get("ts","")
        try:    ts_str = datetime.fromisoformat(ts).strftime("%Y-%m-%d %H:%M:%S")
        except: ts_str = ts

        grade, gc = _grade(dl)
        pl, pc    = _ping_label(ping)

        dl_bar = f"[#89b4fa]{_speed_bar(dl, 1000, 32)}[/#89b4fa]"
        ul_bar = f"[#a6e3a1]{_speed_bar(ul,  500, 32)}[/#a6e3a1]"

        R = 18
        body = (
            f"\n"
            f"  [bold #89b4fa]── Download ─────────────────────────────────[/bold #89b4fa]\n"
            f"  [bold #cdd6f4]{dl:.1f}[/bold #cdd6f4] [#6c7086]Mbps[/#6c7086]"
            f"   [bold {gc}]{grade}[/bold {gc}]\n"
            f"  {dl_bar}\n"
            f"\n"
            f"  [bold #89b4fa]── Upload ───────────────────────────────────[/bold #89b4fa]\n"
            f"  [bold #cdd6f4]{ul:.1f}[/bold #cdd6f4] [#6c7086]Mbps[/#6c7086]\n"
            f"  {ul_bar}\n"
            f"\n"
            f"  [bold #89b4fa]── Ping & Latency ───────────────────────────[/bold #89b4fa]\n"
            f"  [{pc}]{ping:.0f} ms[/{pc}]   [{pc}]{pl}[/{pc}]\n"
            f"\n"
            f"  [bold #89b4fa]── Server & ISP ─────────────────────────────[/bold #89b4fa]\n"
            f"  {'Server':<{R}}{server}{', ' + country if country else ''}\n"
            f"  {'Sponsor':<{R}}{sponsor or '—'}\n"
            f"  {'Your ISP':<{R}}{isp or '—'}\n"
            f"  {'Tested':<{R}}{ts_str}\n"
        )
        self.query_one("#result-content").update(body)

    # ── History table ────────────────────────────────────────────────────────────
    def _draw_table(self):
        tbl = self.query_one("#hist-tbl", DataTable)
        tbl.clear()
        for r in reversed(self._history):
            ts = r.get("ts","")
            try:    ts_s = datetime.fromisoformat(ts).strftime("%m/%d %H:%M")
            except: ts_s = ts[:16]
            ping = r.get("ping") or 0
            dl   = r.get("download") or 0
            ul   = r.get("upload")   or 0
            _, pc = _ping_label(ping)
            tbl.add_row(
                ts_s,
                f"[{pc}]{ping:.0f} ms[/{pc}]",
                f"{dl:.1f} Mbps",
                f"{ul:.1f} Mbps",
                (r.get("server","") or "—")[:22],
                (r.get("isp","")    or "—")[:22],
            )

    # ── Chart ────────────────────────────────────────────────────────────────────
    def _reload_chart(self):
        if not self._history: return
        if _kitty_supported():
            png = _make_chart(self._history)
            if png:
                self.call_from_thread(
                    lambda: self.query_one("#chart-area", ChartWidget).set_png(png))
                return
        # plotext fallback
        area = self.query_one("#chart-area", ChartWidget)
        w = max(area.size.width or 80, 60)
        h = max(area.size.height or 24, 16)
        txt = _make_plotext_chart(self._history, w, h)
        if txt:
            self.call_from_thread(
                lambda: self.query_one("#chart-area", ChartWidget).set_plotext(txt))

    # ── Speed test thread ────────────────────────────────────────────────────────
    def action_run_test(self):
        if self._testing: return
        self._testing  = True
        self._spin_idx = 0
        self._spinner  = self.set_interval(0.1, self._tick)
        self._status(f"{SPINNER[0]} Initializing…")
        threading.Thread(target=self._test_thread, daemon=True).start()

    def _tick(self):
        self._spin_idx += 1

    @staticmethod
    def _cf_req(url, data=None, method=None):
        """Cloudflare speed test request with a consistent User-Agent."""
        kwargs = {"headers": {"User-Agent": "speedy/0.1"}}
        if data is not None:
            kwargs["data"]   = data
            kwargs["method"] = method or "POST"
            kwargs["headers"]["Content-Type"]   = "application/octet-stream"
            kwargs["headers"]["Content-Length"] = str(len(data))
        return Request(url, **kwargs)

    def _test_thread(self):
        try:
            # ── metadata (ISP via ipinfo, datacenter via CF trace) ─────────────
            self.call_from_thread(self._upd, "Fetching network info…")
            isp = country = colo = ""
            try:
                with urlopen(
                    self._cf_req("https://ipinfo.io/json"), timeout=8
                ) as r:
                    info = json.loads(r.read())
                    org     = info.get("org","")
                    isp     = org.split(" ",1)[1] if " " in org else org
                    country = info.get("country","")
            except Exception:
                pass
            try:
                with urlopen(
                    self._cf_req("https://1.1.1.1/cdn-cgi/trace"), timeout=8
                ) as r:
                    for line in r.read().decode().splitlines():
                        if line.startswith("colo="):
                            colo = line.split("=",1)[1]
            except Exception:
                pass
            server = f"Cloudflare {colo}" if colo else "Cloudflare"

            # ── ping (TCP RTT to 1.1.1.1:443, best of 5) ──────────────────────
            self.call_from_thread(self._upd, "Measuring ping…")
            rtts = []
            for _ in range(5):
                try:
                    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    s.settimeout(3)
                    t0 = time.perf_counter()
                    s.connect(("1.1.1.1", 443))
                    rtts.append((time.perf_counter() - t0) * 1000)
                    s.close()
                except Exception:
                    pass
            ping = min(rtts) if rtts else 0.0
            self.call_from_thread(
                self._upd, f"Ping: {ping:.0f} ms — Testing download… ↓")

            # ── download (3 × 10 MB from Cloudflare __down) ───────────────────
            dl_speeds = []
            for i in range(3):
                try:
                    url = "https://speed.cloudflare.com/__down?bytes=10000000"
                    t0 = time.perf_counter()
                    with urlopen(self._cf_req(url), timeout=30) as r:
                        received = len(r.read())
                    elapsed = time.perf_counter() - t0
                    mbps = received * 8 / elapsed / 1e6
                    dl_speeds.append(mbps)
                    self.call_from_thread(
                        self._upd,
                        f"Ping: {ping:.0f} ms  ↓ {mbps:.1f} Mbps "
                        f"({i+1}/3) — download…")
                except Exception:
                    pass
            dl = max(dl_speeds) if dl_speeds else 0.0
            self.call_from_thread(
                self._upd,
                f"Ping: {ping:.0f} ms  ↓ {dl:.1f} Mbps — Testing upload… ↑")

            # ── upload (2 × 3 MB POST to Cloudflare __up) ─────────────────────
            ul_speeds = []
            payload   = b"A" * 3_000_000
            for _ in range(2):
                try:
                    t0 = time.perf_counter()
                    with urlopen(
                        self._cf_req("https://speed.cloudflare.com/__up", payload),
                        timeout=60,
                    ) as r:
                        r.read()
                    elapsed = time.perf_counter() - t0
                    mbps = len(payload) * 8 / elapsed / 1e6
                    ul_speeds.append(mbps)
                except Exception:
                    pass
            ul = max(ul_speeds) if ul_speeds else 0.0

            result = {
                "ts":       datetime.now().isoformat(timespec="seconds"),
                "ping":     round(ping, 1),
                "download": round(dl, 2),
                "upload":   round(ul, 2),
                "server":   server,
                "sponsor":  "Cloudflare",
                "country":  country,
                "isp":      isp,
            }
            self.call_from_thread(self._finish, result)
        except Exception as exc:
            self.call_from_thread(self._fail, str(exc))

    def _upd(self, msg: str):
        sp = SPINNER[self._spin_idx % len(SPINNER)]
        self._status(f"{sp} {msg}")

    def _finish(self, result):
        self._testing = False
        if self._spinner: self._spinner.stop(); self._spinner = None
        self._history.append(result)
        _save(self._history)
        self._cur = result
        self._rebuild_list()
        self._draw_result()
        self._draw_table()
        self._set_isp_line()
        self._status(
            f"Done — ↓ {result['download']:.1f} Mbps  "
            f"↑ {result['upload']:.1f} Mbps  "
            f"ping {result['ping']:.0f} ms"
        )
        threading.Thread(target=self._reload_chart, daemon=True).start()

    def _fail(self, msg: str):
        self._testing = False
        if self._spinner: self._spinner.stop(); self._spinner = None
        self._status(f"[bold #f38ba8]Error:[/bold #f38ba8] {msg}")

    # ── Actions ──────────────────────────────────────────────────────────────────
    def action_clear_hist(self):
        if self._testing: return
        self._history.clear(); _save(self._history)
        self._cur = None
        self._rebuild_list()
        self._draw_result()
        self._draw_table()
        self._set_isp_line()
        self.query_one("#chart-area", ChartWidget).clear()
        self._status("History cleared")

    def action_cursor_down(self): self.query_one("#hist-list", ListView).action_cursor_down()
    def action_cursor_up(self):   self.query_one("#hist-list", ListView).action_cursor_up()

    def on_tabbed_content_tab_activated(self, e: TabbedContent.TabActivated):
        try:    pid = e.pane.id
        except: pid = str(e.tab.id)
        if pid == "tab-chart" and self._history:
            threading.Thread(target=self._reload_chart, daemon=True).start()

    def _status(self, msg: str):
        try: self.query_one("#status").update(f"[#585b70]{msg}[/#585b70]")
        except Exception: pass


def run():
    SpeedyApp().run()

if __name__ == "__main__":
    run()
