#!/usr/bin/env python3
"""netwatch — terminal network monitor & diagnostics"""

import sys, threading, json, time, os, base64, io, socket, subprocess, re, statistics
from datetime import datetime
from pathlib import Path
from urllib.request import urlopen, Request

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
DATA_DIR = Path.home() / ".netwatch"
DATA_DIR.mkdir(exist_ok=True)
HIST_FILE = DATA_DIR / "history.json"

SPINNER = ["⠋","⠙","⠹","⠸","⠼","⠴","⠦","⠧","⠇","⠏"]
_ansi   = AnsiDecoder()
MAX_LIVE = 120  # keep 2 min of ping samples

# ── Persistence ────────────────────────────────────────────────────────────────
def _load():
    try: return json.loads(HIST_FILE.read_text())
    except: return []

def _save(h): HIST_FILE.write_text(json.dumps(h, indent=2))

# ── Low-level network helpers ──────────────────────────────────────────────────
def _kitty():
    return os.environ.get("TERM_PROGRAM","") in ("ghostty","kitty") \
        or "KITTY_WINDOW_ID" in os.environ

def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except:
        return "127.0.0.1"
    finally:
        s.close()

def gateway():
    try:
        r = subprocess.run(["netstat", "-nr"], capture_output=True, text=True, timeout=5)
        for line in r.stdout.splitlines():
            if line.startswith("default") or line.startswith("0.0.0.0"):
                parts = line.split()
                if len(parts) >= 2 and re.match(r"\d+\.\d+\.\d+\.\d+", parts[1]):
                    return parts[1]
    except:
        pass
    return ""

def tcp_rtt(host, port=443, timeout=2.0):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        t0 = time.perf_counter()
        s.connect((host, port))
        return (time.perf_counter() - t0) * 1000
    except:
        return None
    finally:
        s.close()

def ping_stats(host="1.1.1.1", count=10):
    """Returns (min, avg, max, jitter_ms, loss_pct)."""
    rtts, lost = [], 0
    for _ in range(count):
        r = tcp_rtt(host)
        (lost := lost + 1) if r is None else rtts.append(r)
        time.sleep(0.08)
    if not rtts:
        return None, None, None, None, 100.0
    j = statistics.stdev(rtts) if len(rtts) > 1 else 0.0
    return min(rtts), sum(rtts)/len(rtts), max(rtts), j, lost/count*100

def dns_ms(resolver, domain="google.com", timeout=3):
    try:
        r = subprocess.run(
            ["dig", f"@{resolver}", domain, "+stats",
             f"+time={timeout}", "+tries=1"],
            capture_output=True, text=True, timeout=timeout+2
        )
        for line in r.stdout.splitlines():
            if "Query time" in line:
                return int(line.split(":")[1].strip().split()[0])
    except:
        pass
    return None

# ── Device discovery ───────────────────────────────────────────────────────────
def arp_devices():
    out = []
    try:
        r = subprocess.run(["arp", "-a"], capture_output=True, text=True, timeout=5)
        for line in r.stdout.splitlines():
            m = re.match(r"(\S+)\s+\((\d+\.\d+\.\d+\.\d+)\)\s+at\s+(\S+)", line)
            if m:
                hostname, ip, mac = m.groups()
                if ":" in mac:
                    out.append({"hostname": hostname, "ip": ip,
                                "mac": mac, "vendor": "", "ping": "—"})
    except:
        pass
    return out

def nmap_sweep(subnet, on_found=None):
    devs = []
    try:
        proc = subprocess.run(
            ["nmap", "-sn", "-T4", "--host-timeout", "5s", subnet],
            capture_output=True, text=True, timeout=120
        )
        cur = None
        for line in proc.stdout.splitlines():
            if "Nmap scan report for" in line:
                if cur: devs.append(cur)
                rest = line.split("for ", 1)[1].strip()
                if "(" in rest:
                    hn = rest.split("(")[0].strip(); ip = rest.split("(")[1].rstrip(")")
                else:
                    hn = rest; ip = rest
                cur = {"hostname": hn, "ip": ip, "mac": "", "vendor": "", "ping": "—"}
                if on_found: on_found(ip)
            elif cur and "MAC Address:" in line:
                rest = line.split("MAC Address: ", 1)[1]
                parts = rest.split(" ", 1)
                cur["mac"] = parts[0]
                cur["vendor"] = parts[1].strip("()") if len(parts) > 1 else ""
        if cur: devs.append(cur)
    except FileNotFoundError:
        pass
    except Exception:
        pass
    return devs

def nmap_portscan(ip, on_line=None):
    try:
        proc = subprocess.Popen(
            ["nmap", "-sT", "-sV", "-T4", "--top-ports", "100",
             "--host-timeout", "30s", ip],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        lines = []
        for line in proc.stdout:
            line = line.rstrip()
            lines.append(line)
            if on_line: on_line(line)
        proc.wait(timeout=90)
        return "\n".join(lines)
    except FileNotFoundError:
        return "nmap not found — install with: brew install nmap"
    except Exception as e:
        return f"Error: {e}"

def run_traceroute(target="1.1.1.1", on_hop=None):
    hops = []
    try:
        proc = subprocess.Popen(
            ["traceroute", "-n", "-m", "20", "-w", "2", target],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        for line in proc.stdout:
            line = line.rstrip()
            if not line or "traceroute to" in line: continue
            parts = line.split()
            if not parts: continue
            n = parts[0]
            if len(parts) >= 2 and parts[1] == "*":
                hop = {"n": n, "ip": "*", "ms": []}
            else:
                ip = parts[1] if len(parts) > 1 else "*"
                ms_vals = []
                for p in parts[2:]:
                    try: ms_vals.append(float(p))
                    except: pass
                hop = {"n": n, "ip": ip, "ms": ms_vals}
            hops.append(hop)
            if on_hop: on_hop(hop)
        proc.wait(timeout=120)
    except Exception:
        pass
    return hops

# ── Speed test (Cloudflare) ────────────────────────────────────────────────────
def _req(url, data=None):
    h = {"User-Agent": "netwatch/0.1"}
    if data is not None:
        h["Content-Type"] = "application/octet-stream"
        h["Content-Length"] = str(len(data))
    return Request(url, data=data, headers=h)

def run_speed_test(on_upd):
    on_upd("Fetching network info…")
    isp = country = colo = ""
    try:
        with urlopen(_req("https://ipinfo.io/json"), timeout=8) as r:
            info = json.loads(r.read())
            org = info.get("org",""); isp = org.split(" ",1)[1] if " " in org else org
            country = info.get("country","")
    except: pass
    try:
        with urlopen(_req("https://1.1.1.1/cdn-cgi/trace"), timeout=8) as r:
            for line in r.read().decode().splitlines():
                if line.startswith("colo="): colo = line.split("=",1)[1]
    except: pass

    on_upd("Measuring ping, jitter & packet loss…")
    p_min, p_avg, p_max, jitter, loss = ping_stats("1.1.1.1", 10)

    on_upd("Testing DNS resolvers…")
    dns_res = {}
    for name, ip in [("Cloudflare","1.1.1.1"),("Google","8.8.8.8"),("Quad9","9.9.9.9")]:
        dns_res[name] = dns_ms(ip)

    on_upd(f"Ping: {p_avg:.0f} ms  Jitter: {jitter:.1f} ms — Testing download ↓")
    dl_speeds = []
    for i in range(3):
        try:
            t0 = time.perf_counter()
            with urlopen(_req("https://speed.cloudflare.com/__down?bytes=10000000"),
                         timeout=30) as r:
                n = len(r.read())
            mbps = n * 8 / (time.perf_counter() - t0) / 1e6
            dl_speeds.append(mbps)
            on_upd(f"↓ {mbps:.1f} Mbps ({i+1}/3) — download…")
        except: pass
    dl = max(dl_speeds) if dl_speeds else 0.0

    on_upd(f"↓ {dl:.1f} Mbps — Testing upload ↑")
    payload = b"A" * 3_000_000
    ul_speeds = []
    for _ in range(2):
        try:
            t0 = time.perf_counter()
            with urlopen(_req("https://speed.cloudflare.com/__up", payload),
                         timeout=60) as r:
                r.read()
            mbps = len(payload) * 8 / (time.perf_counter() - t0) / 1e6
            ul_speeds.append(mbps)
        except: pass
    ul = max(ul_speeds) if ul_speeds else 0.0

    return {
        "ts":       datetime.now().isoformat(timespec="seconds"),
        "ping_min": round(p_min or 0, 1),
        "ping_avg": round(p_avg or 0, 1),
        "ping_max": round(p_max or 0, 1),
        "jitter":   round(jitter or 0, 1),
        "loss":     round(loss or 0, 1),
        "download": round(dl, 2),
        "upload":   round(ul, 2),
        "dns":      dns_res,
        "isp":      isp,
        "country":  country,
        "server":   f"Cloudflare {colo}" if colo else "Cloudflare",
    }

# ── matplotlib charts ──────────────────────────────────────────────────────────
def _hist_chart(history):
    try:
        import matplotlib; matplotlib.use("Agg")
        import matplotlib.pyplot as mplt, matplotlib.gridspec as gridspec
    except ImportError:
        return None
    bg, panel, grid = "#1e1e2e", "#181825", "#313244"
    n = min(len(history), 20); items = history[-n:]
    labels, dl_v, ul_v, ping_v = [], [], [], []
    for r in items:
        try:    labels.append(datetime.fromisoformat(r["ts"]).strftime("%m/%d\n%H:%M"))
        except: labels.append("")
        dl_v.append(r.get("download", 0) or 0)
        ul_v.append(r.get("upload", 0) or 0)
        ping_v.append(r.get("ping_avg", r.get("ping", 0)) or 0)
    xs = list(range(n))
    fig = mplt.figure(figsize=(16, 8), facecolor=bg)
    gs  = gridspec.GridSpec(2, 1, figure=fig, height_ratios=[3, 2], hspace=0.12)
    ax_s = fig.add_subplot(gs[0]); ax_p = fig.add_subplot(gs[1], sharex=ax_s)
    def _sty(ax):
        ax.set_facecolor(panel); ax.tick_params(colors="#6c7086", labelsize=8)
        for sp in ax.spines.values(): sp.set_color(grid)
        ax.grid(color=grid, linewidth=0.5, alpha=0.6)
    _sty(ax_s); _sty(ax_p)
    w2 = 0.35
    ax_s.bar([x-w2/2 for x in xs], dl_v, width=w2, color="#89b4fa", alpha=0.85, label="Download")
    ax_s.bar([x+w2/2 for x in xs], ul_v, width=w2, color="#a6e3a1", alpha=0.85, label="Upload")
    ax_s.set_ylabel("Mbps", color="#6c7086", fontsize=8)
    ax_s.set_title("  Speed History", color="#cdd6f4", fontsize=11, fontweight="bold", loc="left", pad=6)
    ax_s.legend(facecolor=panel, edgecolor=grid, labelcolor="#cdd6f4", fontsize=8, loc="upper right")
    ax_s.set_xticks(xs); ax_s.set_xticklabels([]); ax_s.yaxis.set_tick_params(labelcolor="#6c7086")
    ax_p.plot(xs, ping_v, color="#f9e2af", linewidth=1.8, marker="o", markersize=4)
    ax_p.fill_between(xs, ping_v, 0, alpha=0.15, color="#f9e2af")
    ax_p.set_ylabel("Ping (ms)", color="#6c7086", fontsize=8)
    ax_p.set_xticks(xs); ax_p.set_xticklabels(labels, color="#6c7086", fontsize=7)
    ax_p.yaxis.set_tick_params(labelcolor="#6c7086")
    fig.tight_layout(pad=0.5)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=120, bbox_inches="tight", facecolor=bg)
    mplt.close(fig); return buf.getvalue()

# ── Display helpers ────────────────────────────────────────────────────────────
def _bar(v, cap, w=32):
    if not v: return "─" * w
    pct = min(v/cap, 1.0); n = int(pct*w)
    return "█"*n + "░"*(w-n)

def _grade(mbps):
    if mbps >= 500: return "S+","#a6e3a1"
    if mbps >= 200: return "A", "#a6e3a1"
    if mbps >= 100: return "B", "#f9e2af"
    if mbps >= 50:  return "C", "#f9e2af"
    if mbps >= 25:  return "D", "#fab387"
    return "F","#f38ba8"

def _pclr(ms):
    if ms < 20:  return "#a6e3a1"
    if ms < 50:  return "#f9e2af"
    if ms < 100: return "#fab387"
    return "#f38ba8"

# ── Chart widget ───────────────────────────────────────────────────────────────
class ChartWidget(Widget):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._png: bytes | None = None
        self._seq = ""; self._lines = []

    def set_png(self, png):
        self._png = png; self._lines = []; self._seq = self._enc(png); self.refresh()

    def set_ansi(self, txt):
        self._png = None; self._seq = ""; self._lines = list(_ansi.decode(txt)) if txt else []; self.refresh()

    def clear(self):
        self._png = None; self._seq = ""; self._lines = []; self.refresh()

    def _enc(self, png):
        w = max(self.size.width,1); h = max(self.size.height,1)
        data = base64.standard_b64encode(png).decode()
        chunks = [data[i:i+4096] for i in range(0,len(data),4096)]
        out = []
        for i,c in enumerate(chunks):
            m = 0 if i==len(chunks)-1 else 1
            if i==0: out.append(f"\x1b_Ga=T,f=100,c={w},r={h},m={m},q=2;{c}\x1b\\")
            else:    out.append(f"\x1b_Gm={m},q=2;{c}\x1b\\")
        return "".join(out)

    def render_line(self, y):
        w = max(self.size.width,1); bg = Segment(" "*w)
        if self._seq:
            return Strip([Segment(self._seq,None,True),bg]) if y==0 else Strip([bg])
        if self._lines and y < len(self._lines):
            try: return Strip.from_rich_text(self._lines[y], cell_length=w)
            except: pass
        return Strip([bg])

    def on_resize(self, _):
        if self._png: self._seq = self._enc(self._png)
        self.refresh()

# ── App ────────────────────────────────────────────────────────────────────────
class NetWatchApp(App):
    CSS = """
    Screen { background: #1e1e2e; }
    Header { background: #181825; color: #cdd6f4; }
    Footer { background: #181825; color: #585b70; }
    #main { height: 1fr; }
    #left { width: 22; border-right: solid #313244; }
    #dev-hdr { height: 1; background: #313244; color: #89b4fa; padding: 0 1; }
    ListView { background: #1e1e2e; border: none; }
    ListItem { background: #1e1e2e; color: #cdd6f4; padding: 0 1; height: 1; }
    ListItem:hover { background: #313244; }
    ListItem.--highlight { background: #45475a; color: #89b4fa; }
    #right { width: 1fr; }
    #net-line { height: 1; padding: 0 2; margin-top: 1; }
    TabbedContent { height: 1fr; }
    TabPane { padding: 0 1; }
    DataTable { height: 1fr; }
    #chart-hist { height: 1fr; }
    #live-chart { height: 1fr; }
    #speed-sc { height: 1fr; }
    #scan-sc  { height: 1fr; }
    #trace-sc { height: 1fr; }
    #dns-sc   { height: 1fr; }
    #status { height: 1; padding: 0 2; color: #585b70; }
    """

    BINDINGS = [
        Binding("r", "speed",       "Speed Test",  priority=True),
        Binding("d", "devs",        "Scan Devs",   priority=True),
        Binding("s", "portscan",    "Port Scan",   priority=True),
        Binding("t", "trace",       "Traceroute",  priority=True),
        Binding("l", "live",        "Live Ping",   priority=True),
        Binding("q", "quit",        "Quit",        priority=True),
        Binding("j", "cursor_down", "↓",           show=False),
        Binding("k", "cursor_up",   "↑",           show=False),
    ]

    def __init__(self):
        super().__init__()
        self._history = _load()
        self._devices = []
        self._local_ip = ""; self._gw = ""; self._isp = ""
        self._busy = False
        self._spin_idx = 0; self._spinner = None
        self._live_on = False
        self._live_rtts: list = []
        self._live_lost = 0; self._live_total = 0
        self._live_timer = None

    # ── Compose ───────────────────────────────────────────────────────────────
    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal(id="main"):
            with Vertical(id="left"):
                yield Static("  Devices  d=scan", id="dev-hdr")
                yield ListView(id="dev-list")
            with Vertical(id="right"):
                yield Static("", id="net-line")
                with TabbedContent(id="tabs"):
                    with TabPane("Speed", id="tab-speed"):
                        with ScrollableContainer(id="speed-sc"):
                            yield Static("", id="speed-content")
                    with TabPane("Live", id="tab-live"):
                        yield ChartWidget(id="live-chart")
                    with TabPane("Devices", id="tab-devices"):
                        yield DataTable(id="dev-tbl", zebra_stripes=True)
                    with TabPane("Scan", id="tab-scan"):
                        with ScrollableContainer(id="scan-sc"):
                            yield Static("", id="scan-content")
                    with TabPane("Trace", id="tab-trace"):
                        with ScrollableContainer(id="trace-sc"):
                            yield Static("", id="trace-content")
                    with TabPane("DNS", id="tab-dns"):
                        with ScrollableContainer(id="dns-sc"):
                            yield Static("", id="dns-content")
                    with TabPane("History", id="tab-hist"):
                        yield ChartWidget(id="chart-hist")
                yield Static("", id="status")
        yield Footer()

    def on_mount(self):
        self.query_one("#dev-tbl", DataTable).add_columns(
            "IP", "Hostname", "MAC", "Vendor", "Ping"
        )
        self._draw_speed_placeholder()
        self._draw_net_line()
        threading.Thread(target=self._fetch_net_info, daemon=True).start()
        if self._history:
            threading.Thread(target=self._draw_hist_chart, daemon=True).start()
        self._status("r=speed  d=scan devs  s=port scan  t=traceroute  l=live ping  q=quit")

    # ── Net info ──────────────────────────────────────────────────────────────
    def _fetch_net_info(self):
        ip = local_ip(); gw = gateway(); isp = ""
        try:
            with urlopen(_req("https://ipinfo.io/json"), timeout=8) as r:
                info = json.loads(r.read())
                org = info.get("org",""); isp = org.split(" ",1)[1] if " " in org else org
        except: pass
        self.call_from_thread(self._set_net_info, ip, gw, isp)

    def _set_net_info(self, ip, gw, isp):
        self._local_ip = ip; self._gw = gw; self._isp = isp
        self._draw_net_line()

    def _draw_net_line(self):
        parts = []
        if self._local_ip: parts.append(f"[bold #cdd6f4]{self._local_ip}[/bold #cdd6f4]")
        if self._gw:       parts.append(f"GW [#89b4fa]{self._gw}[/#89b4fa]")
        if self._isp:      parts.append(f"[#6c7086]{self._isp}[/#6c7086]")
        if self._devices:  parts.append(f"[#6c7086]· {len(self._devices)} devices[/#6c7086]")
        try: self.query_one("#net-line").update("  " + "   ".join(parts))
        except: pass

    # ── Speed tab ─────────────────────────────────────────────────────────────
    def _draw_speed_placeholder(self):
        r = self._history[-1] if self._history else None
        self._render_speed(r)

    def _render_speed(self, r):
        if not r:
            self.query_one("#speed-content").update(
                "\n\n  [#6c7086]No tests yet — press [bold #89b4fa]r[/bold #89b4fa] to run.[/#6c7086]")
            return
        dl   = r.get("download",0) or 0;  ul  = r.get("upload",0) or 0
        pavg = r.get("ping_avg", r.get("ping",0)) or 0
        pmn  = r.get("ping_min", pavg) or pavg
        pmx  = r.get("ping_max", pavg) or pavg
        jit  = r.get("jitter",0) or 0;    loss = r.get("loss",0) or 0
        dns  = r.get("dns",{}) or {};      isp  = r.get("isp","") or ""
        srv  = r.get("server","") or "";   country = r.get("country","") or ""
        ts   = r.get("ts","")
        try:    ts_s = datetime.fromisoformat(ts).strftime("%Y-%m-%d %H:%M:%S")
        except: ts_s = ts
        grade, gc = _grade(dl);  pc = _pclr(pavg)
        lc = "#a6e3a1" if loss==0 else "#f9e2af" if loss<5 else "#f38ba8"
        R = 20
        body = (
            f"\n"
            f"  [bold #89b4fa]── Download ─────────────────────────────────[/bold #89b4fa]\n"
            f"  [bold #cdd6f4]{dl:.1f}[/bold #cdd6f4] [#6c7086]Mbps[/#6c7086]"
            f"   [bold {gc}]{grade}[/bold {gc}]\n"
            f"  [#89b4fa]{_bar(dl,1000)}[/#89b4fa]\n\n"
            f"  [bold #89b4fa]── Upload ───────────────────────────────────[/bold #89b4fa]\n"
            f"  [bold #cdd6f4]{ul:.1f}[/bold #cdd6f4] [#6c7086]Mbps[/#6c7086]\n"
            f"  [#a6e3a1]{_bar(ul,500)}[/#a6e3a1]\n\n"
            f"  [bold #89b4fa]── Latency ──────────────────────────────────[/bold #89b4fa]\n"
            f"  {'Ping (avg)':<{R}}[{pc}]{pavg:.0f} ms[/{pc}]\n"
            f"  {'Ping min / max':<{R}}{pmn:.0f} / {pmx:.0f} ms\n"
            f"  {'Jitter':<{R}}{jit:.1f} ms\n"
            f"  {'Packet Loss':<{R}}[{lc}]{loss:.1f}%[/{lc}]\n"
        )
        if dns:
            body += f"\n  [bold #89b4fa]── DNS Resolvers ─────────────────────────────[/bold #89b4fa]\n"
            for name, ms in dns.items():
                body += f"  {name:<{R}}{ms} ms\n" if ms is not None else f"  {name:<{R}}timeout\n"
        body += (
            f"\n  [bold #89b4fa]── Connection ───────────────────────────────[/bold #89b4fa]\n"
            f"  {'Server':<{R}}{srv}{', '+country if country else ''}\n"
            f"  {'ISP':<{R}}{isp or '—'}\n"
            f"  {'Tested':<{R}}{ts_s}\n"
        )
        self.query_one("#speed-content").update(body)

    # ── Speed test action ─────────────────────────────────────────────────────
    def action_speed(self):
        if self._busy: return
        self._start_busy()
        threading.Thread(target=self._speed_thread, daemon=True).start()

    def _speed_thread(self):
        try:
            result = run_speed_test(lambda m: self.call_from_thread(self._upd, m))
            self.call_from_thread(self._speed_done, result)
        except Exception as e:
            self.call_from_thread(self._fail, str(e))

    def _speed_done(self, r):
        self._stop_busy()
        if r.get("isp"): self._isp = r["isp"]; self._draw_net_line()
        self._history.append(r); _save(self._history)
        self._render_speed(r)
        self._status(
            f"Done — ↓ {r['download']:.1f} Mbps  ↑ {r['upload']:.1f} Mbps  "
            f"ping {r['ping_avg']:.0f} ms  jitter {r['jitter']:.1f} ms  loss {r['loss']:.1f}%"
        )
        threading.Thread(target=self._draw_hist_chart, daemon=True).start()

    # ── Live ping tab ─────────────────────────────────────────────────────────
    def action_live(self):
        if self._live_on:
            self._live_on = False
            if self._live_timer: self._live_timer.stop(); self._live_timer = None
            self._status("Live monitor stopped")
            return
        self._live_on = True
        self._live_rtts = []; self._live_lost = 0; self._live_total = 0
        self._live_timer = self.set_interval(1.0, self._live_tick)
        try: self.query_one("#tabs", TabbedContent).active = "tab-live"
        except: pass
        self._status("Live ping → 1.1.1.1   l=stop")
        threading.Thread(target=self._live_thread, daemon=True).start()

    def _live_thread(self):
        while self._live_on:
            rtt = tcp_rtt("1.1.1.1", 443, 2)
            self._live_total += 1
            if rtt is None: self._live_lost += 1
            self._live_rtts.append(rtt)
            if len(self._live_rtts) > MAX_LIVE: self._live_rtts.pop(0)
            time.sleep(0.9)

    def _live_tick(self):
        if not self._live_on: return
        rtts = self._live_rtts[-60:]
        good = [r for r in rtts if r is not None]
        if not good: return
        loss_pct = self._live_lost / max(self._live_total, 1) * 100
        avg = sum(good) / len(good)
        jit = statistics.stdev(good) if len(good) > 1 else 0.0
        area = self.query_one("#live-chart", ChartWidget)
        w = max(area.size.width or 80, 40); h = max(area.size.height or 20, 10)
        ys = [r if r is not None else 0 for r in rtts]
        xs = list(range(len(ys)))
        try:
            plt.clf(); plt.plotsize(w, h)
            plt.plot(xs, ys, color="cyan")
            plt.ylim(0, max(max(ys)*1.3, 50))
            plt.title(
                f"Live Ping → 1.1.1.1    "
                f"avg {avg:.0f} ms    jitter {jit:.1f} ms    loss {loss_pct:.0f}%"
            )
            try:    txt = plt.build()
            except AttributeError:
                buf = io.StringIO(); old=sys.stdout; sys.stdout=buf
                plt.show(); sys.stdout=old; txt=buf.getvalue()
            area.set_ansi(txt)
        except Exception: pass

    # ── Device scan ───────────────────────────────────────────────────────────
    def action_devs(self):
        if self._busy: return
        self._start_busy()
        threading.Thread(target=self._devs_thread, daemon=True).start()

    def _devs_thread(self):
        ip = local_ip()
        subnet = ".".join(ip.split(".")[:3]) + ".0/24"
        self.call_from_thread(self._upd, "ARP table…")
        devs = arp_devices()
        self.call_from_thread(self._update_devs, devs[:])

        self.call_from_thread(self._upd, f"nmap sweep {subnet}…")
        nmap_devs = nmap_sweep(
            subnet,
            on_found=lambda a: self.call_from_thread(self._upd, f"Found {a}")
        )
        # merge
        seen = {d["ip"]: d for d in devs}
        for nd in nmap_devs:
            if nd["ip"] in seen:
                if nd.get("vendor"):   seen[nd["ip"]]["vendor"] = nd["vendor"]
                if nd.get("hostname") and nd["hostname"] != nd["ip"]:
                    seen[nd["ip"]]["hostname"] = nd["hostname"]
            else:
                seen[nd["ip"]] = nd
        devs = list(seen.values())

        # ping each
        for d in devs:
            rtt = tcp_rtt(d["ip"], 80, 1) or tcp_rtt(d["ip"], 443, 1)
            d["ping"] = f"{rtt:.0f} ms" if rtt else "—"

        self.call_from_thread(self._devs_done, devs)

    def _update_devs(self, devs):
        self._devices = devs; self._rebuild_dev_list(); self._draw_net_line()

    def _devs_done(self, devs):
        self._stop_busy(); self._devices = devs
        self._rebuild_dev_list(); self._draw_dev_table(); self._draw_net_line()
        try: self.query_one("#tabs", TabbedContent).active = "tab-devices"
        except: pass
        self._status(f"Found {len(devs)} devices — select one then press s=port scan")

    def _rebuild_dev_list(self):
        lv = self.query_one("#dev-list", ListView)
        for _ in range(len(list(lv.query(ListItem)))): lv.pop(0)
        me = local_ip(); gw = self._gw
        for d in self._devices:
            ip = d.get("ip","")
            tag = " ◀" if ip == me else (" ⬟" if ip == gw else "")
            lv.append(ListItem(Label(f"{ip}{tag}")))

    def _draw_dev_table(self):
        tbl = self.query_one("#dev-tbl", DataTable); tbl.clear()
        me = local_ip(); gw = self._gw
        for d in self._devices:
            ip = d.get("ip","")
            tag = ""
            if ip == me:  tag = " [#a6e3a1](you)[/#a6e3a1]"
            elif ip == gw: tag = " [#89b4fa](gateway)[/#89b4fa]"
            tbl.add_row(
                f"{ip}{tag}",
                (d.get("hostname","") or "—")[:24],
                (d.get("mac","")     or "—"),
                (d.get("vendor","")  or "—")[:22],
                d.get("ping","—"),
            )

    # ── Port scan ─────────────────────────────────────────────────────────────
    def action_portscan(self):
        if self._busy: return
        lv = self.query_one("#dev-list", ListView)
        idx = lv.index
        if idx is None or not self._devices:
            self._status("Run d=scan devs first, then select a device from the left list")
            return
        ip = self._devices[idx].get("ip","")
        if not ip: return
        self._start_busy()
        try: self.query_one("#tabs", TabbedContent).active = "tab-scan"
        except: pass
        self.query_one("#scan-content").update(
            f"  [bold #89b4fa]nmap -sT -sV {ip}[/bold #89b4fa]\n\n"
            f"  [#6c7086]Scanning…[/#6c7086]"
        )
        self._status(f"{SPINNER[0]} Port scanning {ip}…")
        threading.Thread(target=self._scan_thread, args=(ip,), daemon=True).start()

    def _scan_thread(self, ip):
        lines = []
        def on_line(l):
            lines.append(l)
            self.call_from_thread(self._scan_update, ip, lines[:])
        output = nmap_portscan(ip, on_line=on_line)
        self.call_from_thread(self._scan_done, ip, output)

    def _scan_update(self, ip, lines):
        self._render_scan(ip, lines)
        self._upd(f"Port scanning {ip}… ({len(lines)} lines)")

    def _scan_done(self, ip, output):
        self._stop_busy()
        self._render_scan(ip, output.splitlines())
        self._status(f"Port scan of {ip} complete")

    def _render_scan(self, ip, lines):
        body = f"  [bold #89b4fa]nmap -sT -sV {ip}[/bold #89b4fa]\n\n"
        for line in lines:
            if "open" in line:    body += f"  [#a6e3a1]{line}[/#a6e3a1]\n"
            elif "filtered" in line or "closed" in line:
                body += f"  [#585b70]{line}[/#585b70]\n"
            else:
                body += f"  {line}\n"
        self.query_one("#scan-content").update(body)

    # ── Traceroute ────────────────────────────────────────────────────────────
    def action_trace(self):
        if self._busy: return
        self._start_busy()
        target = "1.1.1.1"
        try: self.query_one("#tabs", TabbedContent).active = "tab-trace"
        except: pass
        self.query_one("#trace-content").update(
            f"  [#6c7086]Tracing route to {target}…[/#6c7086]")
        self._status(f"{SPINNER[0]} Traceroute to {target}…")
        threading.Thread(target=self._trace_thread, args=(target,), daemon=True).start()

    def _trace_thread(self, target):
        hops = []
        def on_hop(h):
            hops.append(h)
            self.call_from_thread(self._render_trace, target, hops[:])
            self.call_from_thread(self._upd, f"Traceroute… hop {len(hops)}")
        run_traceroute(target, on_hop=on_hop)
        self.call_from_thread(self._trace_done, target, hops)

    def _trace_done(self, target, hops):
        self._stop_busy(); self._render_trace(target, hops)
        self._status(f"Traceroute to {target} — {len(hops)} hops")

    def _render_trace(self, target, hops):
        lines = [f"  [bold #89b4fa]traceroute to {target}[/bold #89b4fa]\n"]
        max_ms = max((max(h["ms"]) for h in hops if h.get("ms")), default=100)
        BW = 24
        for h in hops:
            n = h.get("n","?"); ip = h.get("ip","*"); ms = h.get("ms",[])
            if ip == "*" or not ms:
                lines.append(f"  [#6c7086]{n:>2}  {'*':<18}   * * *[/#6c7086]")
            else:
                avg = sum(ms)/len(ms); clr = _pclr(avg)
                filled = int(avg/max(max_ms,1)*BW)
                bar = "█"*filled + "░"*(BW-filled)
                ms_s = "  ".join(f"{m:.1f} ms" for m in ms)
                lines.append(f"  [{clr}]{n:>2}[/{clr}]  {ip:<18}  [{clr}]{bar}[/{clr}]  {ms_s}")
        self.query_one("#trace-content").update("\n".join(lines))

    # ── DNS comparison ────────────────────────────────────────────────────────
    def _run_dns(self):
        if self._busy: return
        self._busy = True
        self.query_one("#dns-content").update("[#6c7086]Testing DNS resolvers…[/#6c7086]")
        threading.Thread(target=self._dns_thread, daemon=True).start()

    def _dns_thread(self):
        resolvers = [
            ("Cloudflare", "1.1.1.1"),
            ("Google",     "8.8.8.8"),
            ("Quad9",      "9.9.9.9"),
            ("OpenDNS",    "208.67.222.222"),
        ]
        domains = ["google.com", "github.com", "cloudflare.com"]
        results = {}
        for name, ip in resolvers:
            times = [t for d in domains if (t := dns_ms(ip, d)) is not None]
            results[name] = {"ip": ip, "times": times,
                             "avg": sum(times)/len(times) if times else None}
        self.call_from_thread(self._dns_done, results)

    def _dns_done(self, results):
        self._busy = False
        best = min((r["avg"] for r in results.values() if r["avg"]), default=None)
        R = 12
        lines = [
            f"  [bold #89b4fa]── DNS Resolver Benchmark ─────────────────────────[/bold #89b4fa]\n",
            f"  {'Resolver':<{R}} {'IP':<18} {'Avg':<10} {'google':<9} {'github':<9} cloudflare\n",
            f"  {'─'*62}\n",
        ]
        for name, r in results.items():
            avg = r["avg"]; ts = r["times"]
            avg_s = f"{avg:.0f} ms" if avg is not None else "timeout"
            clr = "#a6e3a1" if avg and avg==best else "#cdd6f4"
            star = " ★" if avg and avg==best else ""
            row = f"  [{clr}]{name:<{R}}[/{clr}] {r['ip']:<18} {avg_s:<10}"
            for ms in ts: row += f" {ms:<9}"
            row += star
            lines.append(row)
        self.query_one("#dns-content").update("\n".join(lines))
        self._status("DNS benchmark complete")

    # ── History chart ─────────────────────────────────────────────────────────
    def _draw_hist_chart(self):
        if not self._history: return
        if _kitty():
            png = _hist_chart(self._history)
            if png:
                self.call_from_thread(
                    lambda: self.query_one("#chart-hist", ChartWidget).set_png(png))
                return
        n = min(len(self._history), 20); items = self._history[-n:]
        dl   = [r.get("download",0) or 0 for r in items]
        ul   = [r.get("upload",0)   or 0 for r in items]
        ping = [r.get("ping_avg", r.get("ping",0)) or 0 for r in items]
        xs = list(range(n))
        area = self.query_one("#chart-hist", ChartWidget)
        w = max(area.size.width or 80, 40); h = max(area.size.height or 20, 14)
        try:
            plt.clf(); plt.subplots(2,1)
            plt.subplot(1,1); plt.plotsize(w, int(h*0.65))
            plt.bar(xs, dl, color="blue",  label="Download (Mbps)")
            plt.bar(xs, ul, color="green", label="Upload (Mbps)")
            plt.title("Speed History")
            plt.subplot(2,1); plt.plotsize(w, int(h*0.35))
            plt.plot(xs, ping, color="yellow"); plt.title("Ping avg (ms)")
            try:    txt = plt.build()
            except AttributeError:
                buf=io.StringIO(); old=sys.stdout; sys.stdout=buf
                plt.show(); sys.stdout=old; txt=buf.getvalue()
            self.call_from_thread(
                lambda: self.query_one("#chart-hist", ChartWidget).set_ansi(txt))
        except Exception: pass

    # ── Tab switch ────────────────────────────────────────────────────────────
    def on_tabbed_content_tab_activated(self, e: TabbedContent.TabActivated):
        try:    pid = e.pane.id
        except: pid = str(e.tab.id)
        if pid == "tab-hist":
            threading.Thread(target=self._draw_hist_chart, daemon=True).start()
        elif pid == "tab-dns":
            self._run_dns()

    # ── Shared helpers ────────────────────────────────────────────────────────
    def _start_busy(self):
        self._busy = True; self._spin_idx = 0
        self._spinner = self.set_interval(0.1, self._tick)

    def _stop_busy(self):
        self._busy = False
        if self._spinner: self._spinner.stop(); self._spinner = None

    def _tick(self): self._spin_idx += 1

    def _upd(self, msg):
        sp = SPINNER[self._spin_idx % len(SPINNER)]
        self._status(f"{sp} {msg}")

    def _fail(self, msg):
        self._stop_busy()
        self._status(f"[bold #f38ba8]Error:[/bold #f38ba8] {msg}")

    def action_cursor_down(self): self.query_one("#dev-list", ListView).action_cursor_down()
    def action_cursor_up(self):   self.query_one("#dev-list", ListView).action_cursor_up()

    def _status(self, msg):
        try: self.query_one("#status").update(f"[#585b70]{msg}[/#585b70]")
        except: pass


def run():
    NetWatchApp().run()

if __name__ == "__main__":
    run()
