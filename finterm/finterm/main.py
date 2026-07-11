#!/usr/bin/env python3
"""finterm — open-source Bloomberg Terminal"""

import sys, threading, io, json, os, time, base64, subprocess, shutil
from datetime import datetime
from pathlib import Path
from urllib.request import urlopen, Request
from urllib.parse import urlencode
from urllib.error import URLError
from rich.ansi import AnsiDecoder
from rich.segment import Segment
from textual.strip import Strip
from textual.app import App, ComposeResult
from textual.widgets import (
    Static, ListView, ListItem, Label, Footer, Header,
    Input, DataTable, TabbedContent, TabPane,
)
from textual.widget import Widget
from textual.containers import Horizontal, Vertical, ScrollableContainer
from textual.binding import Binding
from textual.screen import ModalScreen

import yfinance as yf
import plotext as plt
import pandas as pd

_ansi = AnsiDecoder()

# ── Paths ─────────────────────────────────────────────────────────────────────
DATA_DIR = Path.home() / ".finterm"
DATA_DIR.mkdir(exist_ok=True)
WL_FILE     = DATA_DIR / "watchlist.json"
PORT_FILE   = DATA_DIR / "portfolio.json"
ALERTS_FILE = DATA_DIR / "alerts.json"

# ── Default watchlist ─────────────────────────────────────────────────────────
DEFAULT_WL = {
    "EQUITIES": [
        {"type":"equity","id":"AAPL", "name":"Apple Inc.",    "sym":"AAPL"},
        {"type":"equity","id":"MSFT", "name":"Microsoft",     "sym":"MSFT"},
        {"type":"equity","id":"NVDA", "name":"NVIDIA",        "sym":"NVDA"},
        {"type":"equity","id":"TSLA", "name":"Tesla",         "sym":"TSLA"},
        {"type":"equity","id":"GOOGL","name":"Alphabet",      "sym":"GOOGL"},
        {"type":"equity","id":"META", "name":"Meta",          "sym":"META"},
        {"type":"equity","id":"AMZN", "name":"Amazon",        "sym":"AMZN"},
        {"type":"equity","id":"JPM",  "name":"JPMorgan",      "sym":"JPM"},
    ],
    "CRYPTO": [
        {"type":"crypto","id":"bitcoin",  "name":"Bitcoin",  "sym":"BTC"},
        {"type":"crypto","id":"ethereum", "name":"Ethereum", "sym":"ETH"},
        {"type":"crypto","id":"solana",   "name":"Solana",   "sym":"SOL"},
        {"type":"crypto","id":"ripple",   "name":"XRP",      "sym":"XRP"},
        {"type":"crypto","id":"dogecoin", "name":"Dogecoin", "sym":"DOGE"},
    ],
    "FOREX": [
        {"type":"forex","id":"EURUSD=X","name":"EUR/USD","sym":"EUR/USD"},
        {"type":"forex","id":"GBPUSD=X","name":"GBP/USD","sym":"GBP/USD"},
        {"type":"forex","id":"USDJPY=X","name":"USD/JPY","sym":"USD/JPY"},
        {"type":"forex","id":"USDCAD=X","name":"USD/CAD","sym":"USD/CAD"},
        {"type":"forex","id":"AUDUSD=X","name":"AUD/USD","sym":"AUD/USD"},
    ],
    "MACRO": [
        {"type":"macro","id":"US:NY.GDP.MKTP.CD", "name":"US GDP",         "sym":"USGDP"},
        {"type":"macro","id":"US:FP.CPI.TOTL.ZG", "name":"US Inflation",   "sym":"USCPI"},
        {"type":"macro","id":"US:SL.UEM.TOTL.ZS", "name":"US Unemployment","sym":"UNEMP"},
        {"type":"macro","id":"CN:NY.GDP.MKTP.CD", "name":"China GDP",      "sym":"CNGDP"},
        {"type":"macro","id":"DE:NY.GDP.MKTP.CD", "name":"Germany GDP",    "sym":"DEGDP"},
    ],
}

TIMEFRAMES = ["1D","1W","1M","3M","1Y","5Y"]
TF_EQUITY  = {"1D":("1d","5m"),"1W":("5d","30m"),"1M":("1mo","1d"),
               "3M":("3mo","1d"),"1Y":("1y","1wk"),"5Y":("5y","1mo")}
TF_CRYPTO  = {"1D":1,"1W":7,"1M":30,"3M":90,"1Y":365,"5Y":1825}
INDICATORS = ["None","SMA20","EMA20","BB","RSI","MACD","VWAP"]
CHART_TYPES = ["line","candle"]

# Screener universes
SC_EQUITIES = [
    "AAPL","MSFT","NVDA","AMZN","GOOGL","META","TSLA","AVGO","JPM","LLY",
    "UNH","XOM","V","PG","MA","HD","CVX","MRK","ABBV","COST",
    "WMT","NFLX","PEP","KO","BAC","DIS","CSCO","ADBE","TMO","CRM",
]
SC_CRYPTO = [
    "bitcoin","ethereum","tether","binancecoin","solana","ripple",
    "cardano","avalanche-2","dogecoin","polkadot","chainlink","litecoin",
]

COINGECKO = "https://api.coingecko.com/api/v3"
WORLDBANK = "https://api.worldbank.org/v2"

TYPE_BADGE = {"equity":"[#89b4fa]EQ[/#89b4fa]","crypto":"[#cba6f7]CR[/]",
              "forex":"[#a6e3a1]FX[/]","macro":"[#f9e2af]MA[/]"}

# ── Technical indicators ──────────────────────────────────────────────────────
def _sma(s, n):  return pd.Series(s).rolling(n).mean().tolist()
def _ema(s, n):  return pd.Series(s).ewm(span=n,adjust=False).mean().tolist()

def _bb(prices, n=20):
    s=pd.Series(prices); m=s.rolling(n).mean(); d=s.rolling(n).std()
    return (m-2*d).tolist(), m.tolist(), (m+2*d).tolist()

def _rsi(prices, n=14):
    s=pd.Series(prices); dif=s.diff()
    g=dif.clip(lower=0).rolling(n).mean()
    l=(-dif.clip(upper=0)).rolling(n).mean()
    return (100-100/(1+g/l)).tolist()

def _macd(prices):
    s=pd.Series(prices)
    e12=s.ewm(span=12,adjust=False).mean(); e26=s.ewm(span=26,adjust=False).mean()
    m=e12-e26; sig=m.ewm(span=9,adjust=False).mean()
    return m.tolist(), sig.tolist(), (m-sig).tolist()

def _vwap(closes, highs, lows, volumes):
    tp=[(h+l+c)/3 for h,l,c in zip(highs,lows,closes)]
    cpv=cv=0.0; result=[]
    for t,v in zip(tp,volumes):
        cpv+=t*(v or 0); cv+=(v or 0)
        result.append(cpv/cv if cv else 0.0)
    return result

def _signals(closes, volumes=None):
    if len(closes)<30: return [], 0, ("N/A","dim")
    sigs=[]; score=0
    rsi_v=_rsi(closes)
    rsi=next((v for v in reversed(rsi_v) if v==v), None)
    if rsi is not None:
        if rsi<30:    desc,s="Oversold — BUY signal",+1
        elif rsi>70:  desc,s="Overbought — SELL signal",-1
        else:         desc,s="Neutral",0
        score+=s; sigs.append(("RSI(14)",f"{rsi:.1f}",desc,s))
    m,sig,hist=_macd(closes)
    lh=next((v for v in reversed(hist) if v==v),None)
    ph=None
    for v in reversed(hist[:-1]):
        if v==v: ph=v; break
    if lh is not None and ph is not None:
        if   lh>0 and ph<=0: desc,s="Bullish crossover",+2
        elif lh<0 and ph>=0: desc,s="Bearish crossover",-2
        elif lh>0:           desc,s="Bullish momentum",+1
        elif lh<0:           desc,s="Bearish momentum",-1
        else:                desc,s="Neutral",0
        score+=s; sigs.append(("MACD",f"{lh:.4f}",desc,s))
    s20=_sma(closes,20); s50=_sma(closes,50)
    sv20=next((v for v in reversed(s20) if v==v),None)
    sv50=next((v for v in reversed(s50) if v==v),None)
    price=closes[-1]
    if sv20 and sv50:
        if   price>sv20>sv50: desc,s="Price > SMA20 > SMA50 — Bullish",+1
        elif price<sv20<sv50: desc,s="Price < SMA20 < SMA50 — Bearish",-1
        elif price>sv20:      desc,s="Above SMA20",+1
        else:                 desc,s="Below SMA20",-1
        score+=s; sigs.append(("SMA 20/50",f"{sv20:.2f}/{sv50:.2f}",desc,s))
    hi=max(closes[-252:]) if len(closes)>=252 else max(closes)
    lo=min(closes[-252:]) if len(closes)>=252 else min(closes)
    pos=(price-lo)/(hi-lo)*100 if hi!=lo else 50
    if   pos>80: desc,s="Near 52W high",-1
    elif pos<20: desc,s="Near 52W low — value zone",+1
    else:        desc,s=f"{pos:.0f}% of 52W range",0
    score+=s; sigs.append(("52W Position",f"{pos:.0f}%",desc,s))
    if volumes and len(volumes)>=20:
        avg=sum(v for v in volumes[-20:] if v)/20
        last=volumes[-1] or 0
        if avg>0:
            ratio=last/avg
            if   ratio>2.0:
                d=+1 if len(closes)>=2 and closes[-1]>=closes[-2] else -1
                desc,s=f"Volume surge {ratio:.1f}x avg",d
            elif ratio>1.5: desc,s=f"High volume {ratio:.1f}x avg",0
            elif ratio<0.5: desc,s=f"Low volume {ratio:.1f}x avg",0
            else:           desc,s=f"Normal volume {ratio:.1f}x avg",0
            score+=s; sigs.append(("Volume",f"{ratio:.1f}x",desc,s))
    if   score>=4:  overall=("STRONG BUY","#a6e3a1")
    elif score>=2:  overall=("BUY","#a6e3a1")
    elif score>=-1: overall=("HOLD","#f9e2af")
    elif score>=-3: overall=("SELL","#f38ba8")
    else:           overall=("STRONG SELL","#f38ba8")
    return sigs, score, overall

# ── Helpers ───────────────────────────────────────────────────────────────────
def _load(p, default):
    try:    return json.loads(Path(p).read_text())
    except: return default

def _save(p, data): Path(p).write_text(json.dumps(data, indent=2))

def _fetch_json(url, timeout=12):
    try:
        req = Request(url, headers={"User-Agent":"finterm/0.1"})
        with urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except Exception:
        return {}

def _fmt_large(v):
    if v is None: return "N/A"
    v=float(v)
    if abs(v)>=1e12: return f"{v/1e12:.2f}T"
    if abs(v)>=1e9:  return f"{v/1e9:.2f}B"
    if abs(v)>=1e6:  return f"{v/1e6:.2f}M"
    if abs(v)>=1e3:  return f"{v/1e3:.1f}K"
    return f"{v:.4f}"

def _kitty_supported():
    return (os.environ.get("TERM_PROGRAM","") in ("ghostty","kitty")
            or "KITTY_WINDOW_ID" in os.environ)

# ── Equity helpers ────────────────────────────────────────────────────────────
def _equity_quick(ticker):
    try:
        fi=yf.Ticker(ticker).fast_info
        p=float(fi.last_price or 0); pc=float(fi.previous_close or p)
        return p, pc
    except: return 0.0, 0.0

def _equity_detail(ticker):
    t=yf.Ticker(ticker)
    try:   info=t.info
    except: info={}
    try:   pre=float(t.fast_info.pre_market_price or 0)
    except: pre=None
    try:   post=float(t.fast_info.post_market_price or 0)
    except: post=None
    return info, pre, post

def _equity_hist(ticker, period="1mo", interval="1d"):
    try:   return yf.Ticker(ticker).history(period=period, interval=interval)
    except: return pd.DataFrame()

def _equity_news(ticker):
    try:   return yf.Ticker(ticker).news or []
    except: return []

# ── Crypto helpers ────────────────────────────────────────────────────────────
def _crypto_prices_batch(ids):
    params=urlencode({"ids":",".join(ids),"vs_currency":"usd",
                       "include_24hr_change":"true","include_market_cap":"true",
                       "include_24hr_vol":"true"})
    return _fetch_json(f"{COINGECKO}/simple/price?{params}")

def _crypto_hist(coin_id, days=30):
    params=urlencode({"vs_currency":"usd","days":days})
    data=_fetch_json(f"{COINGECKO}/coins/{coin_id}/market_chart?{params}")
    return data.get("prices",[]), data.get("total_volumes",[])

def _crypto_info(coin_id):
    url=(f"{COINGECKO}/coins/{coin_id}"
         "?localization=false&tickers=false"
         "&community_data=false&developer_data=false")
    return _fetch_json(url)

def _crypto_markets(ids):
    params=urlencode({"vs_currency":"usd","ids":",".join(ids),
                       "order":"market_cap_desc","per_page":50,
                       "price_change_percentage":"24h"})
    data=_fetch_json(f"{COINGECKO}/coins/markets?{params}")
    return data if isinstance(data, list) else []

# ── Forex helpers ─────────────────────────────────────────────────────────────
def _forex_quick(pair):
    try:
        fi=yf.Ticker(pair).fast_info
        p=float(fi.last_price or 0); pc=float(fi.previous_close or p)
        return p, pc
    except: return 0.0, 0.0

def _forex_hist(pair, period="1mo", interval="1d"):
    try:   return yf.Ticker(pair).history(period=period, interval=interval)
    except: return pd.DataFrame()

# ── Macro helpers ─────────────────────────────────────────────────────────────
def _macro_fetch(country_indicator):
    country, indicator=country_indicator.split(":",1)
    params=urlencode({"format":"json","mrv":20,"per_page":20})
    url=f"{WORLDBANK}/country/{country}/indicator/{indicator}?{params}"
    data=_fetch_json(url)
    if not isinstance(data,list) or len(data)<2: return []
    records=[r for r in (data[1] or []) if r.get("value") is not None]
    return sorted(records, key=lambda x: x["date"])

def _macro_indicator_info(country_indicator):
    _,indicator=country_indicator.split(":",1)
    data=_fetch_json(f"{WORLDBANK}/indicator/{indicator}?format=json")
    if isinstance(data,list) and len(data)>1 and data[1]:
        return data[1][0]
    return {}

# ── Chart rendering ───────────────────────────────────────────────────────────
def _mpl_chart(closes, dates, title, w=160, h=40,
               highs=None, lows=None, opens=None, vols=None,
               indicator="None", chart_type="line"):
    """Universal price chart for equity / crypto / forex."""
    try:
        import matplotlib; matplotlib.use("Agg")
        import matplotlib.pyplot as mplt
        import matplotlib.gridspec as gs
        from matplotlib.patches import Rectangle
    except ImportError: return None
    if not closes: return None

    bg,panel,grid="#1e1e2e","#181825","#313244"
    DPI=100; fw=max(10,w/10); fh=max(5,h/5)
    tfs=max(9,min(16,int(fw*0.72))); lfs=max(7,min(12,int(fw*0.55)))
    kfs=max(6,min(10,int(fw*0.48))); sfs=max(5,min(9,int(fw*0.40)))
    xs=list(range(len(closes)))

    has_vol=vols is not None and any(v for v in vols if v)
    has_sub=indicator in ("RSI","MACD")
    can_cdl=chart_type=="candle" and highs and lows and opens

    ratios=[5]+([1] if has_vol else [])+([1.8] if has_sub else [])
    n_rows=len(ratios)
    fig=mplt.figure(figsize=(fw,fh),facecolor=bg)
    G=gs.GridSpec(n_rows,1,figure=fig,height_ratios=ratios,hspace=0.04)
    ax_p=fig.add_subplot(G[0])
    ax_v=fig.add_subplot(G[1],sharex=ax_p) if has_vol else None
    ax_i=fig.add_subplot(G[-1],sharex=ax_p) if has_sub else None

    def _sty(ax):
        ax.set_facecolor(panel); ax.tick_params(colors="#6c7086",labelsize=kfs)
        for sp in ax.spines.values(): sp.set_color(grid)
        ax.grid(color=grid,linewidth=0.5,alpha=0.6)
        ax.tick_params(axis="x",which="both",bottom=False)

    for a in filter(None,[ax_p,ax_v,ax_i]): _sty(a)
    uc,dc="#a6e3a1","#f38ba8"
    pc=uc if closes[-1]>=closes[0] else dc

    if can_cdl:
        for i,(o,c,hi,lo) in enumerate(zip(opens,closes,highs,lows)):
            clr=uc if c>=o else dc
            ax_p.plot([i,i],[lo,hi],color=clr,linewidth=0.8)
            ax_p.add_patch(Rectangle((i-0.4,min(o,c)),0.8,abs(c-o),
                           facecolor=clr,edgecolor=clr,linewidth=0.3))
    else:
        ax_p.plot(xs,closes,color=pc,linewidth=1.6)
        ax_p.fill_between(xs,closes,min(closes)*0.999,alpha=0.12,color=pc)

    def _legend():
        ax_p.legend(facecolor=panel,edgecolor=grid,labelcolor="#cdd6f4",
                    fontsize=kfs,loc="upper left")

    if indicator=="SMA20":
        ax_p.plot(xs,_sma(closes,20),color="#f9e2af",linewidth=1.1,
                  linestyle="--",label="SMA 20"); _legend()
    elif indicator=="EMA20":
        ax_p.plot(xs,_ema(closes,20),color="#cba6f7",linewidth=1.1,
                  linestyle="--",label="EMA 20"); _legend()
    elif indicator=="BB":
        lo_,mid_,hi_=_bb(closes)
        ax_p.plot(xs,hi_,color=dc,linewidth=0.8,linestyle="--",label="BB+")
        ax_p.plot(xs,mid_,color="#89b4fa",linewidth=0.8,label="mid")
        ax_p.plot(xs,lo_,color=uc,linewidth=0.8,linestyle="--",label="BB−")
        ax_p.fill_between(xs,lo_,hi_,alpha=0.07,color="#89b4fa"); _legend()
    elif indicator=="VWAP" and highs and lows and vols:
        ax_p.plot(xs,_vwap(closes,highs,lows,vols),color="#cba6f7",
                  linewidth=1.3,linestyle="--",label="VWAP"); _legend()

    ret=(closes[-1]-closes[0])/closes[0]*100 if closes[0] else 0
    ax_p.set_title(f"  {title}  ·  {closes[-1]:,.6g}  ({ret:+.2f}%)",
                   color="#cdd6f4",fontsize=tfs,fontweight="bold",loc="left",pad=6)

    n_ticks=min(9,len(dates)); step=max(1,len(dates)//n_ticks)
    locs=list(range(0,len(dates),step))
    for a in filter(None,[ax_p,ax_v,ax_i]): a.set_xticks(locs)
    ax_p.set_xticklabels([])
    date_ax=ax_i if ax_i else (ax_v if ax_v else ax_p)
    date_ax.set_xticklabels([dates[i] for i in locs],
                             rotation=25,ha="right",color="#6c7086",fontsize=sfs)
    if ax_v and ax_v is not date_ax: ax_v.set_xticklabels([])

    if ax_v:
        vc=[uc if i==0 or closes[i]>=closes[i-1] else dc for i in range(len(closes))]
        ax_v.bar(xs,vols,color=vc,alpha=0.85,width=0.85)
        ax_v.set_ylabel("Vol",color="#6c7086",fontsize=sfs)
        ax_v.yaxis.set_tick_params(labelcolor="#6c7086",labelsize=sfs)
    if ax_i:
        if indicator=="RSI":
            rv=_rsi(closes)
            ax_i.plot(xs,rv,color="#f9e2af",linewidth=1.2)
            ax_i.axhline(70,color=dc,linewidth=0.8,linestyle="--",alpha=0.7)
            ax_i.axhline(30,color=uc,linewidth=0.8,linestyle="--",alpha=0.7)
            ax_i.axhline(50,color=grid,linewidth=0.5,linestyle=":")
            ax_i.fill_between(xs,70,rv,where=[v>70 for v in rv],color=dc,alpha=0.2)
            ax_i.fill_between(xs,30,rv,where=[v<30 for v in rv],color=uc,alpha=0.2)
            ax_i.set_ylim(0,100); ax_i.set_ylabel("RSI",color="#6c7086",fontsize=sfs)
        elif indicator=="MACD":
            m_,sig_,h_=_macd(closes)
            ax_i.plot(xs,m_,color="#89b4fa",linewidth=1.1,label="MACD")
            ax_i.plot(xs,sig_,color="#f9e2af",linewidth=1.1,label="Signal")
            bc=[uc if v>=0 else dc for v in h_]
            ax_i.bar(xs,h_,color=bc,alpha=0.65,width=0.85)
            ax_i.axhline(0,color=grid,linewidth=0.5)
            ax_i.set_ylabel("MACD",color="#6c7086",fontsize=sfs)
            ax_i.legend(facecolor=panel,edgecolor=grid,labelcolor="#cdd6f4",
                        fontsize=sfs,loc="upper left")
        ax_i.yaxis.set_tick_params(labelcolor="#6c7086",labelsize=sfs)

    fig.tight_layout(pad=0.6)
    buf=io.BytesIO()
    fig.savefig(buf,format="png",dpi=DPI,bbox_inches="tight",facecolor=fig.get_facecolor())
    mplt.close(fig)
    return buf.getvalue()


def _macro_chart(dates, values, name, w=160, h=40):
    """Bar + line chart for macro time series."""
    try:
        import matplotlib; matplotlib.use("Agg")
        import matplotlib.pyplot as mplt
    except ImportError: return None
    if not dates or not values: return None

    bg,panel,grid="#1e1e2e","#181825","#313244"
    DPI=100; fw=max(10,w/10); fh=max(5,h/5)
    tfs=max(9,min(16,int(fw*0.72))); kfs=max(6,min(10,int(fw*0.48)))
    sfs=max(5,min(9,int(fw*0.40)))
    n=min(len(dates),len(values)); xs=list(range(n))
    vals=[float(v) for v in values[:n]]

    fig,ax=mplt.subplots(figsize=(fw,fh),facecolor=bg)
    ax.set_facecolor(panel)
    for sp in ax.spines.values(): sp.set_color(grid)
    ax.grid(color=grid,linewidth=0.5,alpha=0.6,axis="y")
    ax.tick_params(colors="#6c7086",labelsize=kfs)

    clrs=["#a6e3a1" if v>=0 else "#f38ba8" for v in vals]
    ax.bar(xs,vals,color=clrs,alpha=0.8,width=0.7)
    ax.plot(xs,vals,color="#89b4fa",linewidth=1.6,marker="o",markersize=3,zorder=5)

    step=max(1,n//10); locs=list(range(0,n,step))
    ax.set_xticks(locs)
    ax.set_xticklabels([dates[i] for i in locs],rotation=25,ha="right",
                       color="#6c7086",fontsize=sfs)

    latest=_fmt_large(vals[-1]) if vals else "N/A"
    chg=(vals[-1]-vals[0])/abs(vals[0])*100 if vals and vals[0] else 0
    ax.set_title(f"  {name}  ·  {latest}  ({chg:+.1f}% vs {dates[0]})",
                 color="#cdd6f4",fontsize=tfs,fontweight="bold",loc="left",pad=6)

    fig.tight_layout(pad=0.6)
    buf=io.BytesIO()
    fig.savefig(buf,format="png",dpi=DPI,bbox_inches="tight",facecolor=fig.get_facecolor())
    mplt.close(fig)
    return buf.getvalue()


# ── Claude streaming ──────────────────────────────────────────────────────────
def _stream_claude(prompt, on_text, on_done, on_error):
    if not shutil.which("claude"):
        on_error("claude CLI not found"); return
    cmd=["claude","-p","--output-format","stream-json",
         "--include-partial-messages","--verbose",prompt]
    try:
        proc=subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                              text=True,bufsize=1)
        for line in proc.stdout:
            line=line.strip()
            if not line: continue
            try:
                obj=json.loads(line)
                if obj.get("type")=="stream_event":
                    ev=obj.get("event",{})
                    if ev.get("type")=="content_block_delta":
                        d=ev.get("delta",{})
                        if d.get("type")=="text_delta": on_text(d.get("text",""))
            except: pass
        proc.wait()
        if proc.returncode not in (0,None):
            err=proc.stderr.read().strip()
            if err: on_error(err); return
        on_done()
    except Exception as e: on_error(str(e))


# ── Widgets ───────────────────────────────────────────────────────────────────
class ChartWidget(Widget):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._png: bytes|None = None
        self._kitty_seq: str  = ""
        self._ansi_lines: list = []

    def set_png(self, png: bytes):
        self._png=png; self._ansi_lines=[]
        self._kitty_seq=self._encode(png); self.refresh()

    def set_plotext(self, text: str):
        self._png=None; self._kitty_seq=""
        self._ansi_lines=list(_ansi.decode(text)) if text else []; self.refresh()

    def _encode(self, png: bytes) -> str:
        w=max(self.size.width,1); h=max(self.size.height,1)
        data=base64.standard_b64encode(png).decode()
        chunks=[data[i:i+4096] for i in range(0,len(data),4096)]
        parts=[]
        for i,c in enumerate(chunks):
            m=0 if i==len(chunks)-1 else 1
            if i==0: parts.append(f"\x1b_Ga=T,f=100,c={w},r={h},m={m},q=2;{c}\x1b\\")
            else:    parts.append(f"\x1b_Gm={m},q=2;{c}\x1b\\")
        return "".join(parts)

    def render_line(self, y: int) -> Strip:
        w=max(self.size.width,1); bg=Segment(" "*w)
        if self._kitty_seq:
            if y==0: return Strip([Segment(self._kitty_seq,None,True),bg])
            return Strip([bg])
        if self._ansi_lines and y<len(self._ansi_lines):
            try: return Strip.from_rich_text(self._ansi_lines[y],cell_length=w)
            except: pass
        return Strip([bg])

    def on_resize(self, _):
        if self._png: self._kitty_seq=self._encode(self._png)
        self.refresh()


class StatusBar(Static):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._kitty_del=False

    def request_kitty_delete(self):
        if not _kitty_supported(): return
        self._kitty_del=True; self.refresh()

    def render_line(self, y: int) -> Strip:
        if y==0 and self._kitty_del:
            self._kitty_del=False; w=max(self.size.width,1)
            return Strip([Segment("\x1b_Ga=d,d=A,q=2\x1b\\",None,True),Segment(" "*w)])
        return super().render_line(y)


# ── Options helper ────────────────────────────────────────────────────────────
def _fetch_options(ticker):
    t=yf.Ticker(ticker)
    try:    expiries=list(t.options)
    except: return [], {}
    chains={}
    for exp in expiries[:6]:  # only prefetch first 6 to stay fast
        try:
            ch=t.option_chain(exp)
            chains[exp]=(ch.calls, ch.puts)
        except: pass
    return expiries, chains


# ── Modals ────────────────────────────────────────────────────────────────────
class AddAlertModal(ModalScreen):
    BINDINGS=[("escape","app.pop_screen","Cancel")]
    def __init__(self, asset, current_price):
        super().__init__()
        self._asset=asset; self._price=current_price

    def compose(self) -> ComposeResult:
        sym=self._asset.get("sym") or self._asset["id"]
        p=self._price
        with Vertical(id="modal-box"):
            yield Label(f"[bold #89b4fa]Set Alert — {sym}  (current: {p:.4g})[/]",id="modal-title")
            yield Input(placeholder="Price target  e.g. 220.50",id="alert-price")
            yield Input(placeholder="Direction: above / below",id="alert-dir")
            yield Static("",id="alert-feedback")

    def on_input_submitted(self, e: Input.Submitted):
        if e.input.id=="alert-price":
            self.query_one("#alert-dir").focus(); return
        price_str=self.query_one("#alert-price").value.strip()
        direction=e.value.strip().lower()
        try:
            price=float(price_str)
        except ValueError:
            self.query_one("#alert-feedback").update("[#f38ba8]Invalid price[/]"); return
        if direction not in ("above","below"):
            self.query_one("#alert-feedback").update("[#f38ba8]Type 'above' or 'below'[/]"); return
        self.dismiss({"price":price,"direction":direction})


class AddPositionModal(ModalScreen):
    BINDINGS=[("escape","app.pop_screen","Cancel")]
    def __init__(self, asset):
        super().__init__()
        self._asset=asset

    def compose(self) -> ComposeResult:
        sym=self._asset.get("sym") or self._asset["id"]
        with Vertical(id="modal-box"):
            yield Label(f"[bold #89b4fa]Add Position — {sym}[/]",id="modal-title")
            yield Input(placeholder="Shares / units  e.g. 10.5",id="pos-shares")
            yield Input(placeholder="Avg cost per share  e.g. 150.00",id="pos-cost")
            yield Static("",id="pos-feedback")

    def on_input_submitted(self, e: Input.Submitted):
        if e.input.id=="pos-shares":
            self.query_one("#pos-cost").focus(); return
        shares_str=self.query_one("#pos-shares").value.strip()
        cost_str=e.value.strip()
        try:
            shares=float(shares_str); cost=float(cost_str)
        except ValueError:
            self.query_one("#pos-feedback").update("[#f38ba8]Invalid number[/]"); return
        self.dismiss({"shares":shares,"cost":cost})


# ── Add-asset modal ───────────────────────────────────────────────────────────
class AddAssetModal(ModalScreen):
    BINDINGS=[("escape","app.pop_screen","Cancel")]

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Label("[bold #89b4fa]Add Asset[/bold #89b4fa]",id="modal-title")
            yield Static("Enter ticker (equity), CoinGecko ID (crypto),\n"
                         "YF forex pair, or country:indicator (macro).")
            yield Input(placeholder="e.g.  AAPL  /  bitcoin  /  EURUSD=X  /  US:NY.GDP.MKTP.CD",
                        id="add-input")
            yield Static("",id="add-feedback")

    def on_input_submitted(self, e: Input.Submitted):
        val=e.value.strip()
        if val:
            self.dismiss(val)


# ── Main App ──────────────────────────────────────────────────────────────────
class FintermApp(App):
    TITLE="finterm"
    CSS="""
Screen { background: #1e1e2e; }
Header { background: #181825; color: #89b4fa; }
Footer { background: #181825; color: #585b70; }

#cmd {
    background: #181825; border: tall #313244;
    color: #cdd6f4; height: 3; padding: 0 1;
    dock: top;
}
#cmd:focus { border: tall #89b4fa; }

#main { height: 1fr; }

#left {
    width: 28; background: #181825;
    border-right: solid #313244;
}
#sidebar { height: 1fr; background: #181825; }
ListItem { padding: 0 1; height: 1; background: #181825; }
ListItem:hover { background: #313244; }
ListItem.--highlight { background: #313244; }
ListItem.sidebar-hdr { background: #11111b; padding: 0 0; }
ListItem.sidebar-hdr:hover { background: #11111b; }
ListItem.sidebar-hdr.--highlight { background: #11111b; }

#right { width: 1fr; }
#asset-line { height: 1; padding: 0 1; background: #181825; color: #cdd6f4; }
#price-line  { height: 1; padding: 0 1; background: #181825; }

TabbedContent { height: 1fr; }
TabPane { padding: 0; }

#ch-ctrl { height: 1; padding: 0 1; color: #585b70; background: #11111b; }
ChartWidget { height: 1fr; }
#sig-area  { height: 3; padding: 0 1; color: #cdd6f4; background: #181825; }

#ov-sc  { height: 1fr; }
#ov-content { padding: 1 2; }

#news-sc      { height: 1fr; }
#news-content { padding: 1 2; }
#news-status  { height: 1; color: #585b70; padding: 0 1; }

#ai-sc     { height: 1fr; }
#ai-output { padding: 1 2; }
#ai-input  { height: 3; background: #181825; border: tall #313244; color: #cdd6f4; }
#ai-input:focus { border: tall #cba6f7; }
#ai-status { height: 1; color: #585b70; padding: 0 1; }

#sc-ctrl  { height: 1; color: #585b70; padding: 0 1; background: #11111b; }
#opt-ctrl { height: 1; color: #585b70; padding: 0 1; background: #11111b; }
#port-ctrl    { height: 1; color: #585b70; padding: 0 1; background: #11111b; }
#port-summary { height: 2; padding: 0 1; background: #181825; color: #cdd6f4; }
DataTable { height: 1fr; }

StatusBar { height: 1; background: #181825; color: #585b70; padding: 0 1; }

#modal-box {
    width: 72; height: auto; background: #181825;
    border: thick #89b4fa; padding: 1 2; margin: 4 0;
    align: center middle;
}
#modal-title { height: 1; color: #89b4fa; }
AddAssetModal     { align: center middle; }
AddAlertModal     { align: center middle; }
AddPositionModal  { align: center middle; }
"""

    BINDINGS=[
        Binding("ctrl+r","refresh","Refresh"),
        Binding("ctrl+a","add_asset","Add Asset"),
        Binding("ctrl+d","delete_asset","Remove"),
        Binding("1","tab_overview","Overview",show=False),
        Binding("2","tab_chart","Chart",show=False),
        Binding("3","tab_news","News",show=False),
        Binding("4","tab_ai","AI",show=False),
        Binding("5","tab_screener","Screener",show=False),
        Binding("6","tab_port","Portfolio",show=False),
        Binding("7","tab_options","Options",show=False),
        Binding("i","cycle_indicator","Indicator",show=False),
        Binding("t","cycle_tf","Timeframe",show=False),
        Binding("c","cycle_chart_type","Chart Type",show=False),
        Binding("ctrl+l","add_alert","Alert",show=False),
        Binding("p","add_position","Portfolio+",show=False),
        Binding("q","quit","Quit"),
    ]

    def __init__(self):
        super().__init__()
        raw=_load(WL_FILE, None)
        self._wl=raw if raw else DEFAULT_WL
        self._sidebar_map: list = []   # [{type,id,name,sym}|{type:"hdr",name}]
        self._cur = None               # current asset dict
        self._cur_tf = "1M"
        self._indicator = "None"
        self._chart_type = "line"
        self._chart_size = (160, 40)

        # caches keyed by asset id
        self._price_cache: dict = {}   # id → (price, prev)
        self._detail_cache: dict = {}  # id → {...}
        self._hist_cache: dict = {}    # (id,tf) → (closes,dates,highs,lows,opens,vols)
        self._macro_cache: dict = {}   # id → [{date,value}]
        self._news_cache: dict = {}    # id → news list
        self._ai_buf: dict = {}        # id → ai text
        self._sc_mode = "equity"       # screener mode
        self._sc_cache: dict = {}      # "equity"|"crypto" → rows

        # Portfolio & alerts (loaded from disk in on_mount)
        self._portfolio: list = []     # [{id,type,sym,name,shares,cost}]
        self._alerts: list = []        # [{id,type,sym,name,price,direction,triggered}]

        # Options
        self._options_cache: dict = {} # id → {expiries:[...], chains:{date:(calls,puts)}}
        self._cur_expiry_idx: int = 0

        # Auto-refresh tick counter (shown in status)
        self._refresh_tick: int = 0
        self._last_price_update: str = ""
        _SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
        self._spin_chars = _SPIN

    # ── Compose ───────────────────────────────────────────────────────────────
    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Input(placeholder="Search / jump: type ticker or name and press Enter"
                    "  (Ctrl+A add · Ctrl+D remove · 1-5 tabs · i indicator · t timeframe)",
                    id="cmd")
        with Horizontal(id="main"):
            with Vertical(id="left"):
                yield ListView(id="sidebar")
            with Vertical(id="right"):
                yield Static("finterm  —  open-source Bloomberg Terminal",id="asset-line")
                yield Static("Select an asset from the sidebar",id="price-line")
                with TabbedContent(id="tabs"):
                    with TabPane("Overview",id="tab-overview"):
                        with ScrollableContainer(id="ov-sc"):
                            yield Static("",id="ov-content")
                    with TabPane("Chart",id="tab-chart"):
                        yield Static("",id="ch-ctrl")
                        yield ChartWidget(id="ch-area")
                        yield Static("",id="sig-area")
                    with TabPane("News",id="tab-news"):
                        with ScrollableContainer(id="news-sc"):
                            yield Static("",id="news-content")
                        yield Static("",id="news-status")
                    with TabPane("AI",id="tab-ai"):
                        with ScrollableContainer(id="ai-sc"):
                            yield Static("",id="ai-output")
                        yield Input(placeholder="Ask anything about this asset…",id="ai-input")
                        yield Static("",id="ai-status")
                    with TabPane("Screener",id="tab-screener"):
                        yield Static("",id="sc-ctrl")
                        yield DataTable(id="sc-tbl",zebra_stripes=True,cursor_type="row")
                    with TabPane("Portfolio",id="tab-port"):
                        yield Static("",id="port-ctrl")
                        yield DataTable(id="port-tbl",zebra_stripes=True,cursor_type="row")
                        yield Static("",id="port-summary")
                    with TabPane("Options",id="tab-options"):
                        yield Static("",id="opt-ctrl")
                        yield DataTable(id="opt-tbl",zebra_stripes=True,cursor_type="row")
        yield StatusBar("  finterm 0.2.0  ·  q=quit  1-7=tabs  i=ind  t=tf  c=chart  "
                        "ctrl+l=alert  p=position  ctrl+a=add  ctrl+d=remove  ctrl+r=refresh",
                        id="status")
        yield Footer()

    # ── Mount ─────────────────────────────────────────────────────────────────
    def on_mount(self):
        self._portfolio=_load(PORT_FILE, [])
        self._alerts=_load(ALERTS_FILE, [])
        self._build_sidebar()
        self.set_timer(0.15, self._capture_size)
        self.set_timer(0.3,  self._boot_data)
        self._slow_tick = 0
        self.set_interval(3, self._tick_refresh)

    def _capture_size(self):
        try:
            cw=self.query_one("#ch-area",ChartWidget)
            if cw.size.width>0:
                self._chart_size=(cw.size.width,cw.size.height)
        except: pass

    def _boot_data(self):
        # Select first equity by default
        for item in self._sidebar_map:
            if item.get("type")!="hdr":
                self._select_asset(item); break
        # Batch-load prices for all in background
        threading.Thread(target=self._load_all_prices,daemon=True).start()

    def on_resize(self, _):
        try:
            cw=self.query_one("#ch-area",ChartWidget)
            if cw.size.width>0:
                self._chart_size=(cw.size.width,cw.size.height)
                if cw._png:
                    cw._kitty_seq=cw._encode(cw._png)
                    cw.refresh()
        except: pass

    # ── Sidebar ───────────────────────────────────────────────────────────────
    def _build_sidebar(self):
        self._sidebar_map=[]
        lv=self.query_one("#sidebar",ListView)
        lv.clear()
        for group, items in self._wl.items():
            self._sidebar_map.append({"type":"hdr","name":group})
            lv.append(ListItem(
                Label(f"[bold #89b4fa] {group}[/bold #89b4fa]"),
                classes="sidebar-hdr"
            ))
            for a in items:
                self._sidebar_map.append(a)
                price_txt=self._price_label(a)
                lv.append(ListItem(Label(self._sidebar_label(a,price_txt))))

    def _sidebar_label(self, a, price_txt=""):
        badge=TYPE_BADGE.get(a["type"],"")
        sym=a["sym"] or a["id"]
        if len(sym)>6: sym=sym[:6]
        return f"{badge} [#cdd6f4]{sym:<7}[/#cdd6f4]{price_txt}"

    def _price_label(self, a):
        pid=a["id"]; data=self._price_cache.get(pid)
        if not data: return ""
        p,pc=data
        if p==0: return ""
        chg=(p-pc)/pc*100 if pc else 0
        sym="▲" if chg>=0 else "▼"
        clr="#a6e3a1" if chg>=0 else "#f38ba8"
        if p>1000:     ps=f"{p:,.0f}"
        elif p>1:      ps=f"{p:.2f}"
        else:          ps=f"{p:.5f}"
        return f"[{clr}]{sym}{abs(chg):.1f}%[/{clr}]"

    def _refresh_sidebar_prices(self):
        lv=self.query_one("#sidebar",ListView)
        item_idx=0
        for i,item in enumerate(self._sidebar_map):
            if item.get("type")=="hdr": item_idx+=1; continue
            price_txt=self._price_label(item)
            try:
                li=lv._nodes[item_idx]
                li.query_one(Label).update(self._sidebar_label(item,price_txt))
            except: pass
            item_idx+=1

    # ── Load all prices (background) ──────────────────────────────────────────
    def _load_all_prices(self):
        eq_ids=[a["id"] for g in self._wl.values() for a in g if a["type"]=="equity"]
        fx_ids=[a["id"] for g in self._wl.values() for a in g if a["type"]=="forex"]
        cr_ids=[a["id"] for g in self._wl.values() for a in g if a["type"]=="crypto"]

        for tid in eq_ids:
            try: p,pc=_equity_quick(tid); self._price_cache[tid]=(p,pc)
            except: pass

        for pid in fx_ids:
            try: p,pc=_forex_quick(pid); self._price_cache[pid]=(p,pc)
            except: pass

        if cr_ids:
            try:
                data=_crypto_prices_batch(cr_ids)
                for cid in cr_ids:
                    cd=data.get(cid,{})
                    p=float(cd.get("usd",0)); pc=p/(1+cd.get("usd_24h_change",0)/100) if cd.get("usd_24h_change") else p
                    self._price_cache[cid]=(p,pc)
            except: pass

        self.call_from_thread(self._refresh_sidebar_prices)

    # ── Asset selection ───────────────────────────────────────────────────────
    def _select_asset(self, asset):
        self._cur=asset
        self._update_header(asset)
        atype=asset["type"]
        if atype=="equity":
            threading.Thread(target=self._load_equity,args=(asset,),daemon=True).start()
        elif atype=="crypto":
            threading.Thread(target=self._load_crypto,args=(asset,),daemon=True).start()
        elif atype=="forex":
            threading.Thread(target=self._load_forex,args=(asset,),daemon=True).start()
        elif atype=="macro":
            threading.Thread(target=self._load_macro,args=(asset,),daemon=True).start()

    def _update_header(self, asset):
        data=self._price_cache.get(asset["id"])
        sym=asset["sym"] or asset["id"]
        atype=asset["type"].upper()
        name=asset["name"]
        badge=TYPE_BADGE.get(asset["type"],"")
        self.query_one("#asset-line").update(
            f"{badge} [bold #cdd6f4]{sym}[/bold #cdd6f4]  [#585b70]·[/]  "
            f"[#a6a9bc]{name}[/]  [#585b70]·  {atype}[/]"
        )
        if data:
            p,pc=data; chg=p-pc; pct=(chg/pc*100) if pc else 0
            arrow="▲" if chg>=0 else "▼"
            clr="#a6e3a1" if chg>=0 else "#f38ba8"
            if p>1000:     ps=f"{p:,.2f}"
            elif p>0.01:   ps=f"{p:.4f}"
            else:          ps=f"{p:.8f}"
            # Spinner cycles through chars on each refresh tick to show liveness
            spin=self._spin_chars[self._refresh_tick % len(self._spin_chars)]
            ts=datetime.now().strftime("%H:%M:%S")
            self._last_price_update=ts
            self.query_one("#price-line").update(
                f"[bold #cdd6f4]{ps}[/bold #cdd6f4]  "
                f"[{clr}]{arrow} {abs(chg):,.4g} ({abs(pct):.2f}%)[/{clr}]"
                f"  [#313244]{spin} {ts}[/]"
            )
        else:
            self.query_one("#price-line").update("[#585b70]Loading…[/]")

    # ── Equity loading ────────────────────────────────────────────────────────
    def _load_equity(self, asset):
        aid=asset["id"]
        self.call_from_thread(self._status,f"Loading {aid}…")
        try:
            info,pre,post=_equity_detail(aid)
            self._detail_cache[aid]=(info,pre,post)
            p=float(info.get("currentPrice") or info.get("regularMarketPrice") or 0)
            pc=float(info.get("previousClose") or info.get("regularMarketPreviousClose") or p)
            if p>0: self._price_cache[aid]=(p,pc)
        except: info,pre,post={},None,None
        self.call_from_thread(self._update_header, asset)
        self.call_from_thread(self._draw_equity_overview, asset)
        # Chart
        period,interval=TF_EQUITY.get(self._cur_tf,("1mo","1d"))
        try:
            hist=_equity_hist(aid,period,interval)
            if not hist.empty:
                self._cache_hist(aid,hist)
                self.call_from_thread(self._regen_chart)
        except: pass
        self.call_from_thread(self._status,"")

    def _cache_hist(self, aid, hist):
        closes=list(hist["Close"].values)
        highs =list(hist["High"].values)
        lows  =list(hist["Low"].values)
        opens =list(hist["Open"].values)
        vols  =list(hist["Volume"].values) if "Volume" in hist else []
        dates =[str(d)[:10] for d in hist.index.astype(str)]
        self._hist_cache[(aid,self._cur_tf)]=(closes,dates,highs,lows,opens,vols)

    def _draw_equity_overview(self, asset):
        aid=asset["id"]
        cached=self._detail_cache.get(aid)
        if not cached: return
        info,pre,post=cached

        def g(k,default="N/A"):
            v=info.get(k); return str(v) if v is not None else default

        p=self._price_cache.get(aid,(0,0))[0]
        chg=p-self._price_cache.get(aid,(0,0))[1]
        pct=chg/self._price_cache.get(aid,(0,0))[1]*100 if self._price_cache.get(aid,(0,p))[1] else 0
        clr="#a6e3a1" if chg>=0 else "#f38ba8"
        sym2="▲" if chg>=0 else "▼"

        lines=[
            f"[bold #89b4fa]{'─'*60}[/]",
            f"[bold #cdd6f4]{g('longName','—')}[/bold #cdd6f4]"
            f"  [#585b70]{g('exchange')} · {g('sector')} · {g('industry')}[/]",
            f"[bold #cdd6f4]{p:,.4g}[/bold #cdd6f4]  "
            f"[{clr}]{sym2} {abs(chg):,.4g} ({abs(pct):.2f}%)[/{clr}]",
            "",
        ]
        if pre and pre>0:
            lines.append(f"[#585b70]Pre-market:[/]  [#cdd6f4]{pre:.4f}[/]")
        if post and post>0:
            lines.append(f"[#585b70]After-hours:[/] [#cdd6f4]{post:.4f}[/]")
        lines.append("")

        def row(label, val):
            return f"  [#585b70]{label:<24}[/#585b70] [#cdd6f4]{val}[/#cdd6f4]"

        lines+=[
            f"[bold #89b4fa]MARKET DATA[/]",
            row("Day Range", f"{g('dayLow')} – {g('dayHigh')}"),
            row("52W Range", f"{g('fiftyTwoWeekLow')} – {g('fiftyTwoWeekHigh')}"),
            row("Volume", _fmt_large(info.get("volume"))),
            row("Avg Volume", _fmt_large(info.get("averageVolume"))),
            row("Market Cap", _fmt_large(info.get("marketCap"))),
            row("Beta", g("beta")),
            "",
            f"[bold #89b4fa]VALUATION[/]",
            row("P/E (TTM)", g("trailingPE")),
            row("Forward P/E", g("forwardPE")),
            row("PEG Ratio", g("pegRatio")),
            row("P/S (TTM)", g("priceToSalesTrailing12Months")),
            row("P/B", g("priceToBook")),
            row("EV/EBITDA", g("enterpriseToEbitda")),
            "",
            f"[bold #89b4fa]FINANCIALS[/]",
            row("Revenue", _fmt_large(info.get("totalRevenue"))),
            row("Gross Profit", _fmt_large(info.get("grossProfits"))),
            row("EBITDA", _fmt_large(info.get("ebitda"))),
            row("Net Income", _fmt_large(info.get("netIncomeToCommon"))),
            row("Free Cash Flow", _fmt_large(info.get("freeCashflow"))),
            row("EPS (TTM)", g("trailingEps")),
            row("EPS Fwd", g("forwardEps")),
            "",
            f"[bold #89b4fa]ANALYST[/]",
            row("Target Price", g("targetMeanPrice")),
            row("Recommendation", g("recommendationKey","—").upper()),
            row("# Analysts", g("numberOfAnalystOpinions")),
            row("Dividend Yield", f"{float(info.get('dividendYield',0) or 0)*100:.2f}%"),
            "",
        ]
        desc=info.get("longBusinessSummary","")
        if desc:
            lines+=[f"[bold #89b4fa]DESCRIPTION[/]",""]
            for i in range(0,len(desc),100):
                lines.append(f"  [#a6a9bc]{desc[i:i+100]}[/]")
        self.query_one("#ov-content").update("\n".join(lines))

    # ── Crypto loading ────────────────────────────────────────────────────────
    def _load_crypto(self, asset):
        aid=asset["id"]
        self.call_from_thread(self._status,f"Loading {asset['sym']}…")
        try:
            info=_crypto_info(aid)
            self._detail_cache[aid]=info
            md=info.get("market_data",{})
            p=float(md.get("current_price",{}).get("usd",0) or 0)
            chg24=float(md.get("price_change_percentage_24h",0) or 0)
            pc=p/(1+chg24/100) if chg24 else p
            if p>0: self._price_cache[aid]=(p,pc)
            self.call_from_thread(self._update_header,asset)
            self.call_from_thread(self._draw_crypto_overview,asset)
        except: pass
        days=TF_CRYPTO.get(self._cur_tf,30)
        try:
            prices,vols_raw=_crypto_hist(aid,days)
            if prices:
                closes=[p[1] for p in prices]
                dates=[datetime.fromtimestamp(p[0]/1000).strftime("%Y-%m-%d") for p in prices]
                vols=[v[1] for v in vols_raw] if vols_raw else []
                key=(aid,self._cur_tf)
                self._hist_cache[key]=(closes,dates,None,None,None,vols or None)
                self.call_from_thread(self._regen_chart)
        except: pass
        self.call_from_thread(self._status,"")

    def _draw_crypto_overview(self, asset):
        aid=asset["id"]
        info=self._detail_cache.get(aid)
        if not info: return
        md=info.get("market_data",{})

        def f(k,sub="usd",default="N/A"):
            v=md.get(k,{}); return _fmt_large(v.get(sub)) if isinstance(v,dict) and v.get(sub) else default

        def pct(k,default="N/A"):
            v=md.get(k)
            if v is None: return default
            c="#a6e3a1" if float(v)>=0 else "#f38ba8"
            return f"[{c}]{float(v):+.2f}%[/{c}]"

        p=self._price_cache.get(aid,(0,0))[0]
        chg24=float(md.get("price_change_percentage_24h",0) or 0)
        clr="#a6e3a1" if chg24>=0 else "#f38ba8"
        sym2="▲" if chg24>=0 else "▼"
        rank=info.get("market_cap_rank","—")

        def row(label,val):
            return f"  [#585b70]{label:<26}[/#585b70] [#cdd6f4]{val}[/#cdd6f4]"

        lines=[
            f"[bold #89b4fa]{'─'*60}[/]",
            f"[bold #cdd6f4]{info.get('name','')}[/bold #cdd6f4]  "
            f"[#585b70]({asset['sym']}) · Rank #{rank}[/]",
            f"[bold #cdd6f4]${p:,.6g}[/bold #cdd6f4]  [{clr}]{sym2} {abs(chg24):.2f}%[/{clr}]  24h",
            "",
            f"[bold #89b4fa]MARKET DATA[/]",
            row("Market Cap",    f("market_cap")),
            row("24h Volume",    f("total_volume")),
            row("Circulating",   _fmt_large(md.get("circulating_supply"))),
            row("Total Supply",  _fmt_large(md.get("total_supply"))),
            row("Max Supply",    _fmt_large(md.get("max_supply"))),
            "",
            f"[bold #89b4fa]PRICE PERFORMANCE[/]",
            row("24h Change",    pct("price_change_percentage_24h")),
            row("7d Change",     pct("price_change_percentage_7d")),
            row("30d Change",    pct("price_change_percentage_30d")),
            row("1y Change",     pct("price_change_percentage_1y")),
            row("All-Time High", f"${_fmt_large(md.get('ath',{}).get('usd'))}"),
            row("ATH Date",      str(md.get("ath_date",{}).get("usd","—"))[:10]),
            row("All-Time Low",  f"${_fmt_large(md.get('atl',{}).get('usd'))}"),
            "",
        ]
        desc=info.get("description",{}).get("en","")
        # Strip html tags roughly
        import re; desc=re.sub(r"<[^>]+>","",desc)[:800]
        if desc:
            lines+=[f"[bold #89b4fa]DESCRIPTION[/]",""]
            for i in range(0,len(desc),100):
                lines.append(f"  [#a6a9bc]{desc[i:i+100]}[/]")
        self.query_one("#ov-content").update("\n".join(lines))

    # ── Forex loading ─────────────────────────────────────────────────────────
    def _load_forex(self, asset):
        aid=asset["id"]
        self.call_from_thread(self._status,f"Loading {asset['sym']}…")
        try:
            p,pc=_forex_quick(aid)
            self._price_cache[aid]=(p,pc)
            self.call_from_thread(self._update_header,asset)
            self.call_from_thread(self._draw_forex_overview,asset)
        except: pass
        period,interval=TF_EQUITY.get(self._cur_tf,("1mo","1d"))
        try:
            hist=_forex_hist(aid,period,interval)
            if not hist.empty:
                self._cache_hist(aid,hist)
                self.call_from_thread(self._regen_chart)
        except: pass
        self.call_from_thread(self._status,"")

    def _draw_forex_overview(self, asset):
        aid=asset["id"]
        data=self._price_cache.get(aid)
        if not data: return
        p,pc=data; chg=p-pc; pct=(chg/pc*100) if pc else 0
        clr="#a6e3a1" if chg>=0 else "#f38ba8"
        sym2="▲" if chg>=0 else "▼"

        def row(label,val):
            return f"  [#585b70]{label:<24}[/#585b70] [#cdd6f4]{val}[/#cdd6f4]"

        lines=[
            f"[bold #89b4fa]{'─'*60}[/]",
            f"[bold #cdd6f4]{asset['sym']}[/bold #cdd6f4]  [#585b70]Forex Pair[/]",
            f"[bold #cdd6f4]{p:.5f}[/bold #cdd6f4]  [{clr}]{sym2} {abs(chg):.5f} ({abs(pct):.3f}%)[/{clr}]",
            "",
            f"[bold #89b4fa]PAIR DATA[/]",
            row("Rate",           f"{p:.6f}"),
            row("Previous Close", f"{pc:.6f}"),
            row("Change",         f"[{clr}]{chg:+.6f}[/{clr}]"),
            row("Change %",       f"[{clr}]{pct:+.3f}%[/{clr}]"),
            "",
            f"[#585b70]Load the Chart tab (key: 2) to see historical data.[/]",
        ]
        self.query_one("#ov-content").update("\n".join(lines))

    # ── Macro loading ─────────────────────────────────────────────────────────
    def _load_macro(self, asset):
        aid=asset["id"]
        self.call_from_thread(self._status,f"Loading {asset['name']}…")
        try:
            records=_macro_fetch(aid)
            self._macro_cache[aid]=records
            if records:
                v=float(records[-1]["value"])
                pv=float(records[-2]["value"]) if len(records)>=2 else v
                self._price_cache[aid]=(v,pv)
            self.call_from_thread(self._update_header,asset)
            self.call_from_thread(self._draw_macro_overview,asset)
            # Chart
            if records:
                dates=[r["date"] for r in records]
                vals=[r["value"] for r in records]
                name=asset["name"]
                cw,ch=self._chart_size
                def _render():
                    png=_macro_chart(dates,vals,name,w=cw,h=ch)
                    if png: self.call_from_thread(self._set_png,png)
                threading.Thread(target=_render,daemon=True).start()
        except: pass
        self.call_from_thread(self._status,"")

    def _draw_macro_overview(self, asset):
        aid=asset["id"]
        records=self._macro_cache.get(aid,[])
        if not records:
            self.query_one("#ov-content").update("[#585b70]No data available.[/]")
            return

        country,indicator=aid.split(":",1)
        latest=records[-1]; prev=records[-2] if len(records)>=2 else latest
        lv=float(latest["value"]); pv=float(prev["value"])
        yoy=(lv-pv)/abs(pv)*100 if pv else 0
        clr="#a6e3a1" if yoy>=0 else "#f38ba8"

        def row(label,val):
            return f"  [#585b70]{label:<24}[/#585b70] [#cdd6f4]{val}[/#cdd6f4]"

        lines=[
            f"[bold #89b4fa]{'─'*60}[/]",
            f"[bold #cdd6f4]{asset['name']}[/bold #cdd6f4]  "
            f"[#585b70]World Bank · {indicator}[/]",
            f"[bold #cdd6f4]{_fmt_large(lv)}[/bold #cdd6f4]  "
            f"[{clr}]YoY {yoy:+.2f}%[/{clr}]  ({latest['date']})",
            "",
            f"[bold #89b4fa]HISTORY (latest 10)[/]",
        ]
        for r in reversed(records[-10:]):
            v=float(r["value"])
            lines.append(row(str(r["date"]),_fmt_large(v)))
        lines+=[
            "",
            f"[#585b70]Country: {country.upper()} · Indicator: {indicator}[/]",
            f"[#585b70]Source: World Bank Open Data[/]",
        ]
        self.query_one("#ov-content").update("\n".join(lines))

    # ── Chart ─────────────────────────────────────────────────────────────────
    def _regen_chart(self):
        if not self._cur: return
        aid=self._cur["id"]; atype=self._cur["type"]
        key=(aid,self._cur_tf)
        cw_ctrl=self.query_one("#ch-ctrl")
        cw_ctrl.update(
            f"[#585b70]TF: [#cdd6f4]{self._cur_tf}[/]  "
            f"IND: [#cdd6f4]{self._indicator}[/]  "
            f"TYPE: [#cdd6f4]{self._chart_type}[/]  "
            f"  t=tf  i=ind  c=chart-type[/]"
        )
        if atype=="macro":
            records=self._macro_cache.get(aid,[])
            if not records:
                self.query_one("#sig-area").update("")
                return
            dates=[r["date"] for r in records]
            vals=[r["value"] for r in records]
            name=self._cur["name"]; ww,wh=self._chart_size
            def _r():
                png=_macro_chart(dates,vals,name,w=ww,h=wh)
                if png: self.call_from_thread(self._set_png,png)
            threading.Thread(target=_r,daemon=True).start()
            self.query_one("#sig-area").update("")
            return

        if key not in self._hist_cache:
            self.query_one("#sig-area").update("[#585b70]No chart data.[/]")
            return
        closes,dates,highs,lows,opens,vols=self._hist_cache[key]
        name=f"{self._cur['sym'] or aid}  {self._cur_tf}"
        ww,wh=self._chart_size
        ind=self._indicator; ct=self._chart_type

        def _r():
            png=_mpl_chart(closes,dates,name,w=ww,h=wh,
                           highs=highs,lows=lows,opens=opens,vols=vols,
                           indicator=ind,chart_type=ct)
            if png: self.call_from_thread(self._set_png,png)
        threading.Thread(target=_r,daemon=True).start()

        # Signals
        try:
            sigs,score,overall=_signals(closes,vols)
            if sigs:
                olabel,oclr=overall
                parts=[f"[bold {oclr}]{olabel} ({score:+d})[/bold {oclr}]  "]
                for name_,val_,desc_,s_ in sigs:
                    sc="+" if s_>0 else ("-" if s_<0 else "·")
                    c="#a6e3a1" if s_>0 else ("#f38ba8" if s_<0 else "#585b70")
                    parts.append(f"[{c}]{sc}[/{c}][#6c7086]{name_}[/#6c7086] ")
                self.query_one("#sig-area").update(" ".join(parts))
        except: self.query_one("#sig-area").update("")

    def _set_png(self, png):
        try: self.query_one("#ch-area",ChartWidget).set_png(png)
        except: pass

    # ── News ─────────────────────────────────────────────────────────────────
    def _load_news(self, asset):
        aid=asset["id"]; atype=asset["type"]
        self.call_from_thread(self.query_one("#news-status").update,"[#f9e2af]Loading…[/]")
        try:
            if atype=="equity":
                items=_equity_news(aid)
                self._news_cache[aid]=items
                self.call_from_thread(self._draw_news,asset,items)
            elif atype=="crypto":
                info=self._detail_cache.get(aid) or _crypto_info(aid)
                tickers=info.get("tickers",[]) if info else []
                # CoinGecko doesn't have a news endpoint — show what we have
                self.call_from_thread(
                    self.query_one("#news-content").update,
                    "[#585b70]News for crypto is not available via the free CoinGecko API.\n"
                    "Try searching for the coin on your favourite news site.[/]"
                )
                self.call_from_thread(
                    self.query_one("#news-status").update,
                    "[#585b70]r=refresh[/]"
                )
            else:
                self.call_from_thread(
                    self.query_one("#news-content").update,
                    "[#585b70]News not available for this asset type.[/]"
                )
                self.call_from_thread(
                    self.query_one("#news-status").update,""
                )
        except Exception as e:
            self.call_from_thread(
                self.query_one("#news-status").update,
                f"[#f38ba8]Error: {e}[/]"
            )

    def _draw_news(self, asset, items):
        if not items:
            self.query_one("#news-content").update("[#585b70]No news found.[/]")
            self.query_one("#news-status").update("[#585b70]r=refresh[/]")
            return
        now=time.time(); lines=[]
        for it in items[:20]:
            title=it.get("title","")
            url=it.get("link","")
            ts=it.get("providerPublishTime",0)
            pub=it.get("publisher","")
            if ts:
                age=now-ts
                if   age<3600:    clr="#a6e3a1"; when=f"{int(age/60)}m ago"
                elif age<86400:   clr="#f9e2af"; when=f"{int(age/3600)}h ago"
                elif age<604800:  clr="#6c7086"; when=f"{int(age/86400)}d ago"
                else:             clr="#45475a"; when=f"{int(age/86400)}d ago"
            else: clr="#45475a"; when=""
            lines.append(f"[{clr}]{title}[/{clr}]")
            lines.append(f"  [#585b70]{pub}  {when}[/]")
            lines.append("")
        self.query_one("#news-content").update("\n".join(lines))
        self.query_one("#news-status").update("[#6c7086]r=refresh[/#6c7086]")

    # ── AI ────────────────────────────────────────────────────────────────────
    def _build_ai_context(self):
        if not self._cur: return "No asset selected."
        asset=self._cur; aid=asset["id"]; atype=asset["type"]
        lines=[f"Asset: {asset['name']} ({asset['sym'] or aid}) — {atype.upper()}"]
        data=self._price_cache.get(aid)
        if data:
            p,pc=data; chg=p-pc; pct=(chg/pc*100) if pc else 0
            lines.append(f"Current price: {p:,.6g}  Change: {chg:+,.4g} ({pct:+.2f}%)")
        if atype=="equity":
            det=self._detail_cache.get(aid)
            if det:
                info,pre,post=det
                for k in ["marketCap","trailingPE","forwardPE","revenue",
                           "sector","industry","recommendationKey","targetMeanPrice"]:
                    v=info.get(k)
                    if v is not None: lines.append(f"{k}: {v}")
        elif atype=="crypto":
            info=self._detail_cache.get(aid,{})
            md=info.get("market_data",{})
            if md:
                for k in ["market_cap_rank","market_cap","total_volume",
                           "price_change_percentage_24h","price_change_percentage_7d"]:
                    v=md.get(k,{})
                    if isinstance(v,dict): v=v.get("usd")
                    if v is not None: lines.append(f"{k}: {v}")
        elif atype=="macro":
            records=self._macro_cache.get(aid,[])
            if records:
                for r in records[-5:]:
                    lines.append(f"{r['date']}: {_fmt_large(r['value'])}")
        key=(aid,self._cur_tf)
        if key in self._hist_cache:
            closes=self._hist_cache[key][0]
            if closes and len(closes)>=5:
                lines.append(f"Price history ({self._cur_tf}): "
                             f"{closes[0]:.4g} → {closes[-1]:.4g}  "
                             f"({(closes[-1]-closes[0])/closes[0]*100:+.2f}%)")
        return "\n".join(lines)

    def _start_ai(self, question):
        ctx=self._build_ai_context()
        prompt=(f"You are a professional financial analyst. "
                f"Here is the data for the asset:\n\n{ctx}\n\n"
                f"Question: {question}\n\n"
                f"Provide a concise, insightful analysis.")
        aid=self._cur["id"] if self._cur else "_"
        self._ai_buf[aid]=""
        self.query_one("#ai-output").update("[#585b70]Generating…[/]")
        self.query_one("#ai-status").update("[#f9e2af]AI is thinking…[/]")

        def _on_text(t):
            self._ai_buf[aid]+=t
            self.call_from_thread(
                self.query_one("#ai-output").update,
                self._ai_buf[aid]
            )
        def _on_done():
            self.call_from_thread(
                self.query_one("#ai-status").update,
                "[#6c7086]Done · ask another question below[/]"
            )
        def _on_err(e):
            self.call_from_thread(
                self.query_one("#ai-status").update,
                f"[#f38ba8]{e}[/]"
            )
        threading.Thread(target=_stream_claude,
                         args=(prompt,_on_text,_on_done,_on_err),daemon=True).start()

    # ── Screener ──────────────────────────────────────────────────────────────
    def _draw_screener_ctrl(self):
        mode="EQUITY" if self._sc_mode=="equity" else "CRYPTO"
        self.query_one("#sc-ctrl").update(
            f"[#585b70]Mode: [#cdd6f4]{mode}[/#cdd6f4]"
            f"  e=equity  c=crypto  ctrl+r=refresh[/]"
        )

    def _load_screener(self):
        if self._sc_mode=="equity":
            self._load_sc_equity()
        else:
            self._load_sc_crypto()

    def _load_sc_equity(self):
        self.call_from_thread(self._status,"Loading equity screener…")
        rows=[]
        for sym in SC_EQUITIES:
            try:
                fi=yf.Ticker(sym).fast_info
                p=float(fi.last_price or 0); pc=float(fi.previous_close or p)
                chg=(p-pc)/pc*100 if pc else 0
                mc=float(fi.market_cap or 0) if hasattr(fi,"market_cap") else 0
                rows.append((sym,p,chg,mc))
            except: pass
        self._sc_cache["equity"]=rows
        self.call_from_thread(self._draw_sc_equity,rows)
        self.call_from_thread(self._status,"")

    def _draw_sc_equity(self, rows):
        tbl=self.query_one("#sc-tbl",DataTable)
        tbl.clear(columns=True)
        tbl.add_columns("Symbol","Price","24h%","Mkt Cap")
        for sym,p,chg,mc in sorted(rows,key=lambda x:-abs(x[2]))[:30]:
            pstr=f"{p:,.2f}"; cstr=f"{chg:+.2f}%"; mcstr=_fmt_large(mc) if mc else "N/A"
            tbl.add_row(sym,pstr,cstr,mcstr)

    def _load_sc_crypto(self):
        self.call_from_thread(self._status,"Loading crypto screener…")
        data=_crypto_markets(SC_CRYPTO)
        self._sc_cache["crypto"]=data
        self.call_from_thread(self._draw_sc_crypto,data)
        self.call_from_thread(self._status,"")

    def _draw_sc_crypto(self, data):
        tbl=self.query_one("#sc-tbl",DataTable)
        tbl.clear(columns=True)
        tbl.add_columns("Rank","Name","Price","24h%","Mkt Cap","Volume")
        for coin in data[:25]:
            rank=str(coin.get("market_cap_rank","—"))
            name=coin.get("name","")
            p=float(coin.get("current_price",0) or 0)
            chg=float(coin.get("price_change_percentage_24h",0) or 0)
            mc=_fmt_large(coin.get("market_cap"))
            vol=_fmt_large(coin.get("total_volume"))
            pstr=f"${p:,.4g}"; cstr=f"{chg:+.2f}%"
            tbl.add_row(rank,name,pstr,cstr,mc,vol)

    # ── Auto-refresh ──────────────────────────────────────────────────────────
    def _tick_refresh(self):
        """Called every 3s on UI thread — fast current-asset refresh.
        Every 10th tick (30s) also refreshes the full watchlist + checks alerts."""
        self._slow_tick+=1
        do_full = (self._slow_tick % 10 == 0)
        threading.Thread(target=self._auto_refresh, args=(do_full,), daemon=True).start()

    def _auto_refresh(self, full=False):
        """Background price refresh.
        fast path: only current asset price.
        full path: all watchlist prices + alert checking + sidebar update."""
        self._refresh_tick+=1
        if self._cur:
            aid=self._cur["id"]; atype=self._cur["type"]
            try:
                if atype=="equity":
                    p,pc=_equity_quick(aid); self._price_cache[aid]=(p,pc)
                elif atype=="forex":
                    p,pc=_forex_quick(aid); self._price_cache[aid]=(p,pc)
                elif atype=="crypto":
                    data=_crypto_prices_batch([aid])
                    cd=data.get(aid,{})
                    p=float(cd.get("usd",0))
                    chg=cd.get("usd_24h_change",0) or 0
                    pc=p/(1+chg/100) if chg else p
                    self._price_cache[aid]=(p,pc)
            except: pass
            self.call_from_thread(self._update_header,self._cur)

        if not full: return

        # Full watchlist refresh
        eq_ids=[a["id"] for g in self._wl.values() for a in g if a["type"]=="equity"]
        fx_ids=[a["id"] for g in self._wl.values() for a in g if a["type"]=="forex"]
        cr_ids=[a["id"] for g in self._wl.values() for a in g if a["type"]=="crypto"]
        for tid in eq_ids:
            try: p,pc=_equity_quick(tid); self._price_cache[tid]=(p,pc)
            except: pass
        for pid in fx_ids:
            try: p,pc=_forex_quick(pid); self._price_cache[pid]=(p,pc)
            except: pass
        if cr_ids:
            try:
                data=_crypto_prices_batch(cr_ids)
                for cid in cr_ids:
                    cd=data.get(cid,{})
                    p=float(cd.get("usd",0))
                    chg=cd.get("usd_24h_change",0) or 0
                    pc=p/(1+chg/100) if chg else p
                    self._price_cache[cid]=(p,pc)
            except: pass
        # Check alerts
        fired=[]
        for al in self._alerts:
            if al.get("triggered"): continue
            dat=self._price_cache.get(al["id"])
            if not dat: continue
            p,_=dat
            if ((al["direction"]=="above" and p>=al["price"]) or
                (al["direction"]=="below" and p<=al["price"])):
                al["triggered"]=True; fired.append(al)
        if fired: _save(ALERTS_FILE,self._alerts)
        self._refresh_tick+=1
        self.call_from_thread(self._refresh_sidebar_prices)
        if fired:
            self.call_from_thread(self._notify_alerts,fired)

    def _notify_alerts(self, fired):
        parts=[]
        for al in fired:
            sym=al.get("sym") or al["id"]
            parts.append(f"[bold #f9e2af]ALERT: {sym} {al['direction']} {al['price']:,.4g}[/]")
        self._status("  ".join(parts))
        print("\a", end="", flush=True)  # terminal bell

    # ── Portfolio ─────────────────────────────────────────────────────────────
    def _draw_portfolio_tab(self):
        tbl=self.query_one("#port-tbl",DataTable)
        tbl.clear(columns=True)
        tbl.add_columns("Sym","Type","Shares","Avg Cost","Price","Mkt Value","P&L","P&L%")
        if not self._portfolio:
            self.query_one("#port-ctrl").update(
                "[#585b70]No positions · p=add position  d=remove[/]"
            )
            self.query_one("#port-summary").update("[#585b70]Portfolio is empty.[/]")
            return
        self.query_one("#port-ctrl").update(
            "[#585b70]p=add  d=remove row  ctrl+r=refresh prices[/]"
        )
        total_val=0.0; total_cost=0.0
        for pos in self._portfolio:
            pid=pos["id"]; sym=pos.get("sym") or pid
            shares=float(pos.get("shares",0)); cost=float(pos.get("cost",0))
            dat=self._price_cache.get(pid)
            price=dat[0] if dat else 0.0
            mkt=price*shares; invested=cost*shares
            pl=mkt-invested; pl_pct=(pl/invested*100) if invested else 0
            clr="#a6e3a1" if pl>=0 else "#f38ba8"
            total_val+=mkt; total_cost+=invested
            tbl.add_row(
                sym, pos.get("type","—"),
                f"{shares:,.4g}", f"{cost:,.4g}",
                f"{price:,.4g}", f"{mkt:,.2f}",
                f"[{clr}]{pl:+,.2f}[/{clr}]",
                f"[{clr}]{pl_pct:+.2f}%[/{clr}]",
            )
        total_pl=total_val-total_cost
        total_pct=(total_pl/total_cost*100) if total_cost else 0
        clr="#a6e3a1" if total_pl>=0 else "#f38ba8"
        self.query_one("#port-summary").update(
            f"[bold #cdd6f4]Total Value: ${total_val:,.2f}[/]  "
            f"[{clr}]Unrealized P&L: ${total_pl:+,.2f} ({total_pct:+.2f}%)[/{clr}]  "
            f"[#585b70]Cost Basis: ${total_cost:,.2f}[/]"
        )

    def _add_position(self, shares, cost):
        if not self._cur: return
        asset=self._cur
        pid=asset["id"]
        # Replace existing position for same ticker
        self._portfolio=[p for p in self._portfolio if p["id"]!=pid]
        self._portfolio.append({
            "id":pid,"type":asset["type"],
            "sym":asset.get("sym") or pid,
            "name":asset.get("name",""),
            "shares":shares,"cost":cost,
        })
        _save(PORT_FILE,self._portfolio)

    def _remove_portfolio_row(self):
        tbl=self.query_one("#port-tbl",DataTable)
        row_key=tbl.cursor_row
        if row_key is None or row_key>=len(self._portfolio): return
        self._portfolio.pop(row_key)
        _save(PORT_FILE,self._portfolio)
        self._draw_portfolio_tab()

    # ── Options ───────────────────────────────────────────────────────────────
    def _load_options_tab(self):
        if not self._cur or self._cur["type"] not in ("equity","forex"):
            self.query_one("#opt-ctrl").update(
                "[#585b70]Options available for Equity assets only.[/]"
            )
            self.query_one("#opt-tbl",DataTable).clear(columns=True)
            return
        aid=self._cur["id"]
        self._status(f"Loading options for {aid}…")
        def _fetch():
            cache=self._options_cache.get(aid,{})
            if not cache.get("expiries"):
                expiries,chains=_fetch_options(aid)
                self._options_cache[aid]={"expiries":expiries,"chains":chains}
            self.call_from_thread(self._draw_options)
            self.call_from_thread(self._status,"")
        threading.Thread(target=_fetch,daemon=True).start()

    def _draw_options(self):
        if not self._cur: return
        aid=self._cur["id"]
        cache=self._options_cache.get(aid,{})
        expiries=cache.get("expiries",[])
        if not expiries:
            self.query_one("#opt-ctrl").update("[#585b70]No options data available.[/]")
            return
        idx=min(self._cur_expiry_idx,len(expiries)-1)
        exp=expiries[idx]
        self.query_one("#opt-ctrl").update(
            f"[#585b70]Expiry: [#cdd6f4]{exp}[/#cdd6f4]  "
            f"[{idx+1}/{len(expiries)}]  "
            f"[ / ] to cycle  Calls+Puts shown[/]"
        )
        chains=cache.get("chains",{})
        if exp not in chains:
            self.query_one("#opt-ctrl").update(
                f"[#585b70]Expiry: [#cdd6f4]{exp}[/#cdd6f4] — loading…[/]"
            )
            def _fetch_exp():
                try:
                    t=yf.Ticker(aid); ch=t.option_chain(exp)
                    chains[exp]=(ch.calls,ch.puts)
                    self.call_from_thread(self._draw_options)
                except: pass
            threading.Thread(target=_fetch_exp,daemon=True).start()
            return
        calls_df,puts_df=chains[exp]
        tbl=self.query_one("#opt-tbl",DataTable)
        tbl.clear(columns=True)
        tbl.add_columns("Type","Strike","Bid","Ask","Last","Vol","OI","IV%","ITM")
        cur_p=self._price_cache.get(aid,(0,0))[0]

        def _add_rows(df,label):
            for _,r in df.iterrows():
                strike=float(r.get("strike",0))
                itm=r.get("inTheMoney",False)
                iv=float(r.get("impliedVolatility",0) or 0)*100
                clr="#a6e3a1" if (label=="CALL" and cur_p<strike) else (
                    "#f38ba8" if (label=="PUT" and cur_p>strike) else "#cdd6f4"
                )
                tbl.add_row(
                    f"[{clr}]{label}[/{clr}]",
                    f"{strike:,.2f}",
                    f"{r.get('bid',0):.2f}",
                    f"{r.get('ask',0):.2f}",
                    f"{r.get('lastPrice',0):.2f}",
                    str(int(r.get("volume",0) or 0)),
                    str(int(r.get("openInterest",0) or 0)),
                    f"{iv:.1f}%",
                    "✓" if itm else "",
                )

        try: _add_rows(calls_df,"CALL")
        except: pass
        try: _add_rows(puts_df,"PUT")
        except: pass

    # ── Tab activation ────────────────────────────────────────────────────────
    def on_tabbed_content_tab_activated(self, e: TabbedContent.TabActivated):
        try:    pid=e.pane.id
        except: pid=str(e.tab.id)
        # Clear chart on any non-chart tab
        for wid in ("#ch-area",):
            try:
                self.query_one(wid,ChartWidget)._kitty_seq=""
            except: pass
        self.query_one("#status",StatusBar).request_kitty_delete()

        if pid=="tab-chart":
            try:
                cw=self.query_one("#ch-area",ChartWidget)
                if cw._png:
                    cw._kitty_seq=cw._encode(cw._png); cw.refresh()
                elif self._cur:
                    self._regen_chart()
            except: pass
        elif pid=="tab-news":
            if not self._cur: return
            aid=self._cur["id"]
            if aid in self._news_cache:
                self._draw_news(self._cur,self._news_cache[aid])
            else:
                threading.Thread(target=self._load_news,args=(self._cur,),daemon=True).start()
        elif pid=="tab-ai":
            aid=self._cur["id"] if self._cur else ""
            buf=self._ai_buf.get(aid,"")
            if buf:
                self.query_one("#ai-output").update(buf)
            else:
                self.query_one("#ai-output").update(
                    "[#585b70]Ask a question below to get AI analysis of this asset.[/]"
                )
        elif pid=="tab-screener":
            self._draw_screener_ctrl()
            if self._sc_mode not in self._sc_cache:
                threading.Thread(target=self._load_screener,daemon=True).start()
            else:
                if self._sc_mode=="equity":
                    self._draw_sc_equity(self._sc_cache["equity"])
                else:
                    self._draw_sc_crypto(self._sc_cache["crypto"])
        elif pid=="tab-port":
            self._draw_portfolio_tab()
        elif pid=="tab-options":
            self._load_options_tab()

    # ── ListView events ───────────────────────────────────────────────────────
    def on_list_view_selected(self, e: ListView.Selected):
        idx=self.query_one("#sidebar",ListView).index
        if idx is None or idx>=len(self._sidebar_map): return
        item=self._sidebar_map[idx]
        if item.get("type")=="hdr": return
        self._select_asset(item)

    # ── Input events ──────────────────────────────────────────────────────────
    def on_input_submitted(self, e: Input.Submitted):
        if e.input.id=="cmd":
            val=e.value.strip()
            e.input.clear()
            if val: self._cmd_search(val)
        elif e.input.id=="ai-input":
            val=e.value.strip()
            e.input.clear()
            if val and self._cur:
                self._start_ai(val)

    def _cmd_search(self, query):
        q=query.upper()
        # Search existing watchlist first
        for group,items in self._wl.items():
            for a in items:
                if (a["id"].upper()==q or a.get("sym","").upper()==q
                        or q in a["name"].upper()):
                    self._jump_to_asset(a); return
        # Try adding as equity
        self._status(f"Searching for '{query}'…")
        def _try():
            try:
                p,pc=_equity_quick(query.upper())
                if p>0:
                    asset={"type":"equity","id":query.upper(),
                           "name":query.upper(),"sym":query.upper()}
                    self._wl.setdefault("EQUITIES",[]).append(asset)
                    _save(WL_FILE,self._wl)
                    self.call_from_thread(self._build_sidebar)
                    self.call_from_thread(self._select_asset,asset)
                    self.call_from_thread(self._status,f"Added {query.upper()}")
                else:
                    self.call_from_thread(self._status,f"Not found: {query}")
            except:
                self.call_from_thread(self._status,f"Not found: {query}")
        threading.Thread(target=_try,daemon=True).start()

    def _jump_to_asset(self, asset):
        lv=self.query_one("#sidebar",ListView)
        for i,item in enumerate(self._sidebar_map):
            if item.get("id")==asset["id"]:
                lv.index=i; self._select_asset(asset); return

    # ── Actions ───────────────────────────────────────────────────────────────
    def action_tab_overview(self):
        self.query_one("#tabs",TabbedContent).active="tab-overview"

    def action_tab_chart(self):
        self.query_one("#tabs",TabbedContent).active="tab-chart"

    def action_tab_news(self):
        self.query_one("#tabs",TabbedContent).active="tab-news"

    def action_tab_ai(self):
        self.query_one("#tabs",TabbedContent).active="tab-ai"

    def action_tab_screener(self):
        self.query_one("#tabs",TabbedContent).active="tab-screener"

    def action_cycle_indicator(self):
        idx=(INDICATORS.index(self._indicator)+1)%len(INDICATORS)
        self._indicator=INDICATORS[idx]
        if self._cur: self._regen_chart()

    def action_cycle_tf(self):
        idx=(TIMEFRAMES.index(self._cur_tf)+1)%len(TIMEFRAMES)
        self._cur_tf=TIMEFRAMES[idx]
        if not self._cur: return
        aid=self._cur["id"]; atype=self._cur["type"]
        key=(aid,self._cur_tf)
        if key not in self._hist_cache:
            def _reload():
                if atype=="equity":
                    period,interval=TF_EQUITY.get(self._cur_tf,("1mo","1d"))
                    hist=_equity_hist(aid,period,interval)
                    if not hist.empty:
                        self._cache_hist(aid,hist)
                elif atype in ("crypto",):
                    days=TF_CRYPTO.get(self._cur_tf,30)
                    prices,vols_raw=_crypto_hist(aid,days)
                    if prices:
                        closes=[p[1] for p in prices]
                        dates=[datetime.fromtimestamp(p[0]/1000).strftime("%Y-%m-%d") for p in prices]
                        vols=[v[1] for v in vols_raw] if vols_raw else []
                        self._hist_cache[(aid,self._cur_tf)]=(closes,dates,None,None,None,vols or None)
                elif atype=="forex":
                    period,interval=TF_EQUITY.get(self._cur_tf,("1mo","1d"))
                    hist=_forex_hist(aid,period,interval)
                    if not hist.empty: self._cache_hist(aid,hist)
                self.call_from_thread(self._regen_chart)
            threading.Thread(target=_reload,daemon=True).start()
        else:
            self._regen_chart()

    def action_cycle_chart_type(self):
        self._chart_type="candle" if self._chart_type=="line" else "line"
        if self._cur: self._regen_chart()

    def action_refresh(self):
        if not self._cur: return
        aid=self._cur["id"]
        self._news_cache.pop(aid,None)
        self._detail_cache.pop(aid,None)
        self._hist_cache={k:v for k,v in self._hist_cache.items() if k[0]!=aid}
        self._macro_cache.pop(aid,None)
        self._sc_cache.clear()
        self._select_asset(self._cur)

    def action_add_asset(self):
        def _handle(result):
            if not result: return
            self._add_asset_by_query(result)
        self.push_screen(AddAssetModal(), _handle)

    def _add_asset_by_query(self, query):
        q=query.strip()
        if ":" in q and not q.endswith("=X"):
            asset={"type":"macro","id":q,"name":q,"sym":q}
            self._wl.setdefault("MACRO",[]).append(asset)
        elif q.endswith("=X") or ("USD" in q and len(q)<=10):
            fx=q.upper() if "=X" in q else f"{q}=X"
            asset={"type":"forex","id":fx,"name":q,"sym":q}
            self._wl.setdefault("FOREX",[]).append(asset)
        else:
            # Try crypto first, then equity
            def _try_add():
                info=_crypto_info(q.lower())
                if info and info.get("id"):
                    asset={"type":"crypto","id":info["id"],
                           "name":info.get("name",q),"sym":info.get("symbol","").upper()}
                    self._wl.setdefault("CRYPTO",[]).append(asset)
                    _save(WL_FILE,self._wl)
                    self.call_from_thread(self._build_sidebar)
                    self.call_from_thread(self._select_asset,asset)
                else:
                    p,_=_equity_quick(q.upper())
                    if p>0:
                        asset={"type":"equity","id":q.upper(),"name":q.upper(),"sym":q.upper()}
                        self._wl.setdefault("EQUITIES",[]).append(asset)
                        _save(WL_FILE,self._wl)
                        self.call_from_thread(self._build_sidebar)
                        self.call_from_thread(self._select_asset,asset)
                    else:
                        self.call_from_thread(self._status,f"Could not find asset: {q}")
            threading.Thread(target=_try_add,daemon=True).start()
            return
        _save(WL_FILE,self._wl)
        self._build_sidebar()
        self._select_asset(asset)

    def action_delete_asset(self):
        if not self._cur: return
        aid=self._cur["id"]
        for group in self._wl:
            self._wl[group]=[a for a in self._wl[group] if a["id"]!=aid]
        _save(WL_FILE,self._wl)
        self._build_sidebar()
        # Select next
        for item in self._sidebar_map:
            if item.get("type")!="hdr":
                self._select_asset(item); return
        self._cur=None

    # ── Tab-specific key handling ─────────────────────────────────────────────
    def on_key(self, event):
        try: tab=self.query_one("#tabs",TabbedContent).active
        except: tab=""
        if tab=="tab-screener":
            if event.key=="e" and self._sc_mode!="equity":
                self._sc_mode="equity"; self._draw_screener_ctrl()
                if "equity" not in self._sc_cache:
                    threading.Thread(target=self._load_sc_equity,daemon=True).start()
                else:
                    self._draw_sc_equity(self._sc_cache["equity"])
                event.prevent_default()
            elif event.key=="c" and self._sc_mode!="crypto":
                self._sc_mode="crypto"; self._draw_screener_ctrl()
                if "crypto" not in self._sc_cache:
                    threading.Thread(target=self._load_sc_crypto,daemon=True).start()
                else:
                    self._draw_sc_crypto(self._sc_cache["crypto"])
                event.prevent_default()
        elif tab=="tab-port":
            if event.key=="d":
                self._remove_portfolio_row(); event.prevent_default()
        elif tab=="tab-options":
            if self._cur:
                aid=self._cur["id"]
                expiries=self._options_cache.get(aid,{}).get("expiries",[])
                if event.key=="bracketleft" and expiries:
                    self._cur_expiry_idx=max(0,self._cur_expiry_idx-1)
                    self._draw_options(); event.prevent_default()
                elif event.key=="bracketright" and expiries:
                    self._cur_expiry_idx=min(len(expiries)-1,self._cur_expiry_idx+1)
                    self._draw_options(); event.prevent_default()

    def action_tab_port(self):
        self.query_one("#tabs",TabbedContent).active="tab-port"

    def action_tab_options(self):
        self.query_one("#tabs",TabbedContent).active="tab-options"

    def action_add_alert(self):
        if not self._cur: return
        p=self._price_cache.get(self._cur["id"],(0,0))[0]
        def _handle(result):
            if not result: return
            alert={**self._cur,"price":result["price"],"direction":result["direction"],
                   "triggered":False}
            self._alerts.append(alert)
            _save(ALERTS_FILE,self._alerts)
            sym=self._cur.get("sym") or self._cur["id"]
            self._status(f"Alert set: {sym} {result['direction']} {result['price']:,.4g}")
        self.push_screen(AddAlertModal(self._cur, p), _handle)

    def action_add_position(self):
        if not self._cur: return
        def _handle(result):
            if not result: return
            self._add_position(result["shares"],result["cost"])
            sym=self._cur.get("sym") or self._cur["id"]
            self._status(f"Position saved: {sym} x{result['shares']} @ {result['cost']}")
            try:
                if self.query_one("#tabs",TabbedContent).active=="tab-port":
                    self._draw_portfolio_tab()
            except: pass
        self.push_screen(AddPositionModal(self._cur), _handle)

    # ── Status ────────────────────────────────────────────────────────────────
    def _status(self, msg):
        try: self.query_one("#status",StatusBar).update(msg or
             "  finterm 0.2.0  ·  q=quit  1-7=tabs  i=ind  t=tf  c=chart  "
             "ctrl+l=alert  p=position  ctrl+a=add  ctrl+d=remove  ctrl+r=refresh")
        except: pass


def run():
    FintermApp().run()


if __name__=="__main__":
    run()
