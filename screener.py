#!/usr/bin/env python3
"""
Market Signal AI — AI-powered S&P 500 Stock Screener
=====================================================
Signals: Fundamental | Technical | News Sentiment | Risk
Output:  Self-contained HTML dashboard

Usage:
    python screener.py                    # All S&P 500 (~15 min)
    python screener.py --sample 50        # Random 50 stocks (~2 min)
    python screener.py --tickers AAPL MSFT NVDA
    python screener.py --sample 100 --output my_screen.html

NOT FINANCIAL ADVICE. For educational/demo purposes only.
"""

import yfinance as yf
import pandas as pd
import numpy as np
import json
import sys
import os
import time
import argparse
import random
import html as html_mod
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

# ── Optional VADER sentiment ──────────────────────────────────────────────────
try:
    from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer
    VADER_AVAILABLE = True
except ImportError:
    VADER_AVAILABLE = False

# ══════════════════════════════════════════════════════════════════════════════
# 1. UNIVERSE
# ══════════════════════════════════════════════════════════════════════════════

SP500_FALLBACK = [
    'AAPL','MSFT','NVDA','AMZN','GOOGL','META','TSLA','BRK-B','JPM','V',
    'UNH','XOM','JNJ','MA','PG','HD','MRK','CVX','AVGO','LLY','ABBV',
    'KO','PEP','COST','BAC','TMO','CSCO','WMT','ACN','ABT','MCD','ADBE',
    'CRM','TXN','DHR','LIN','WFC','INTC','AMD','QCOM','PM','NEE','RTX',
    'NFLX','ORCL','LOW','BMY','UPS','MS','GS','CAT','HON','BA','SPGI',
    'BLK','AXP','INTU','SYK','GILD','ISRG','MDLZ','PLD','CI','AMAT',
    'NOW','REGN','ELV','CB','ADI','VRTX','TJX','LRCX','DE','PANW','MU',
    'UBER','ABNB','SNOW','PLTR','CRWD','ZS','DDOG','MELI','SHOP','COIN',
]

def get_sp500_tickers() -> list[str]:
    try:
        url = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
        tables = pd.read_html(url)
        tickers = tables[0]['Symbol'].str.replace('.', '-', regex=False).tolist()
        print(f"Fetched {len(tickers)} S&P 500 tickers from Wikipedia.")
        return tickers
    except Exception as e:
        print(f"Warning: Wikipedia fetch failed ({e}). Using fallback list.", file=sys.stderr)
        return SP500_FALLBACK


# ══════════════════════════════════════════════════════════════════════════════
# 2. TECHNICAL INDICATORS
# ══════════════════════════════════════════════════════════════════════════════

def calc_rsi(prices: pd.Series, period: int = 14) -> float:
    if len(prices) < period + 1:
        return 50.0
    delta = prices.diff().dropna()
    gain = delta.clip(lower=0).rolling(period).mean()
    loss = (-delta.clip(upper=0)).rolling(period).mean()
    rs = gain / loss.replace(0, np.nan)
    rsi = 100 - (100 / (1 + rs))
    val = rsi.dropna()
    return float(val.iloc[-1]) if len(val) else 50.0


def calc_macd(prices: pd.Series) -> dict:
    ema12 = prices.ewm(span=12, adjust=False).mean()
    ema26 = prices.ewm(span=26, adjust=False).mean()
    macd_line = ema12 - ema26
    signal_line = macd_line.ewm(span=9, adjust=False).mean()
    histogram = macd_line - signal_line
    h = float(histogram.iloc[-1]) if len(histogram) else 0.0
    return {
        'histogram': round(h, 5),
        'crossover': 1 if h > 0 else -1,
        'strength': min(abs(h), 5.0),
    }


def calc_momentum(prices: pd.Series, period: int = 20) -> float:
    if len(prices) < period + 1:
        return 0.0
    return float((prices.iloc[-1] / prices.iloc[-period] - 1) * 100)


def calc_52w_position(prices: pd.Series) -> float:
    """Where current price sits in the 52-week range (0=low, 100=high)."""
    if len(prices) < 2:
        return 50.0
    lo, hi = prices.min(), prices.max()
    if hi == lo:
        return 50.0
    return float((prices.iloc[-1] - lo) / (hi - lo) * 100)


# ══════════════════════════════════════════════════════════════════════════════
# 3. NEWS SENTIMENT
# ══════════════════════════════════════════════════════════════════════════════

_POS = {
    'beat','beats','surge','surges','growth','strong','record','upgrade','buy',
    'bullish','profit','gain','rally','soars','rises','boost','outperform',
    'positive','expansion','accelerate','breakthrough','partnership','dividend',
    'buyback','raises','guidance','record','exceeds','approved','launch',
}
_NEG = {
    'miss','misses','drop','drops','decline','weak','downgrade','sell','bearish',
    'loss','cut','warning','falls','slumps','concern','risk','lawsuit',
    'investigation','recession','layoffs','bankruptcy','fraud','disappoints',
    'slowing','headwinds','probe','charges','fine','recall','breach','hack',
}


def score_news_sentiment(news_items: list, analyzer=None) -> float:
    """Returns compound sentiment in [-1, +1]."""
    headlines = [item.get('title', '') for item in (news_items or [])[:15] if item.get('title')]
    if not headlines:
        return 0.0

    if analyzer and VADER_AVAILABLE:
        scores = [analyzer.polarity_scores(h)['compound'] for h in headlines]
        return float(np.mean(scores))

    # Keyword fallback
    scores = []
    for h in headlines:
        words = set(h.lower().split())
        pos = len(words & _POS)
        neg = len(words & _NEG)
        total = pos + neg
        if total:
            scores.append((pos - neg) / total)
    return float(np.mean(scores)) if scores else 0.0


# ══════════════════════════════════════════════════════════════════════════════
# 4. SIGNAL SCORING  (each returns 0–100)
# ══════════════════════════════════════════════════════════════════════════════

def score_fundamental(info: dict) -> float:
    s = 50.0

    pe = info.get('trailingPE') or info.get('forwardPE')
    if pe and 0 < pe < 300:
        if 8 <= pe <= 20:     s += 15
        elif 20 < pe <= 35:   s += 8
        elif 35 < pe <= 60:   s += 2
        elif pe > 80:         s -= 10

    eps_g = info.get('earningsGrowth')
    if eps_g is not None:
        if eps_g > 0.30:      s += 18
        elif eps_g > 0.15:    s += 12
        elif eps_g > 0.05:    s += 6
        elif eps_g < -0.15:   s -= 15
        elif eps_g < 0:       s -= 6

    rev_g = info.get('revenueGrowth')
    if rev_g is not None:
        if rev_g > 0.20:      s += 12
        elif rev_g > 0.08:    s += 6
        elif rev_g < -0.05:   s -= 8

    margin = info.get('profitMargins')
    if margin is not None:
        if margin > 0.25:     s += 10
        elif margin > 0.12:   s += 5
        elif margin < 0:      s -= 12

    roe = info.get('returnOnEquity')
    if roe is not None:
        if roe > 0.20:        s += 5
        elif roe < 0:         s -= 5

    return max(0.0, min(100.0, s))


def score_technical(rsi: float, macd: dict, momentum: float) -> float:
    s = 50.0

    # RSI
    if 35 <= rsi <= 55:       s += 15
    elif 55 < rsi <= 65:      s += 8
    elif 30 <= rsi < 35:      s += 10   # Oversold recovery zone
    elif rsi < 30:            s += 5    # Deep oversold — risky
    elif rsi > 75:            s -= 18
    elif rsi > 65:            s -= 6

    # MACD crossover
    if macd['crossover'] > 0:
        s += 14 + min(6, macd['strength'] * 3)
    else:
        s -= 10

    # 20-day price momentum
    if 3 <= momentum <= 12:   s += 15
    elif 12 < momentum <= 25: s += 8
    elif momentum > 25:       s += 2    # Overextended
    elif -5 <= momentum < 0:  s -= 5
    elif -15 <= momentum < -5:s -= 12
    else:                     s -= 20   # Strong downtrend

    return max(0.0, min(100.0, s))


def score_risk(info: dict, beta: float) -> float:
    s = 65.0

    b = beta or 1.0
    if b < 0.6:    s += 10
    elif b < 1.0:  s += 5
    elif b > 2.0:  s -= 22
    elif b > 1.5:  s -= 12

    de = info.get('debtToEquity')
    if de is not None:
        if de < 30:    s += 12
        elif de < 80:  s += 5
        elif de > 300: s -= 22
        elif de > 150: s -= 12
        elif de > 100: s -= 6

    short_pct = info.get('shortPercentOfFloat')
    if short_pct is not None:
        sp = short_pct * 100
        if sp > 25:   s -= 22
        elif sp > 15: s -= 14
        elif sp > 10: s -= 7
        elif sp < 3:  s += 6

    cr = info.get('currentRatio')
    if cr is not None:
        if cr > 2.5:  s += 5
        elif cr < 0.8:s -= 8

    return max(0.0, min(100.0, s))


def composite(fund: float, tech: float, sent_raw: float, risk: float) -> float:
    sent_norm = (sent_raw + 1.0) / 2.0 * 100.0
    return round(fund * 0.30 + tech * 0.30 + sent_norm * 0.20 + risk * 0.20, 1)


# ══════════════════════════════════════════════════════════════════════════════
# 5. PER-TICKER SCREENER
# ══════════════════════════════════════════════════════════════════════════════

def screen_ticker(args: tuple) -> dict | None:
    ticker, analyzer = args
    try:
        stock = yf.Ticker(ticker)
        info = stock.info or {}

        price = info.get('regularMarketPrice') or info.get('currentPrice')
        if not price:
            return None

        hist = stock.history(period="6mo", auto_adjust=True)
        if hist.empty or len(hist) < 35:
            return None

        prices = hist['Close']

        rsi    = calc_rsi(prices)
        macd   = calc_macd(prices)
        mom    = calc_momentum(prices, 20)
        w52pos = calc_52w_position(prices)
        beta   = float(info.get('beta') or 1.0)

        news = []
        try:
            news = list(stock.news or [])
        except Exception:
            pass

        sent_raw = score_news_sentiment(news, analyzer)
        fund     = score_fundamental(info)
        tech     = score_technical(rsi, macd, mom)
        risk     = score_risk(info, beta)
        comp     = composite(fund, tech, sent_raw, risk)

        # yfinance sometimes returns change % as decimal, sometimes as percent
        chg = float(info.get('regularMarketChangePercent') or 0)
        if abs(chg) < 2 and abs(chg) > 0:  # Likely decimal form (0.02 = 2%)
            chg *= 100

        def safe_float(v, scale=1.0, default=0.0) -> float:
            return round(float(v) * scale, 2) if v is not None else default

        return {
            'ticker':            ticker,
            'name':              (info.get('longName') or info.get('shortName') or ticker)[:42],
            'sector':            info.get('sector') or 'Unknown',
            'industry':          info.get('industry') or 'Unknown',
            'price':             round(float(price), 2),
            'change_pct':        round(chg, 2),
            'market_cap_b':      safe_float(info.get('marketCap'), 1/1e9),
            'pe_ratio':          round(float(info.get('trailingPE') or info.get('forwardPE') or 0), 1),
            'eps_growth_pct':    safe_float(info.get('earningsGrowth'), 100),
            'rev_growth_pct':    safe_float(info.get('revenueGrowth'), 100),
            'profit_margin_pct': safe_float(info.get('profitMargins'), 100),
            'roe_pct':           safe_float(info.get('returnOnEquity'), 100),
            'beta':              round(beta, 2),
            'debt_equity':       safe_float(info.get('debtToEquity')),
            'short_pct':         safe_float(info.get('shortPercentOfFloat'), 100),
            'current_ratio':     safe_float(info.get('currentRatio')),
            'rsi':               round(rsi, 1),
            'macd_bullish':      macd['crossover'] > 0,
            'momentum_20d':      round(mom, 1),
            'w52_position':      round(w52pos, 1),
            'sentiment_raw':     round(sent_raw, 3),
            'news_count':        len(news),
            'fundamental_score': round(fund, 1),
            'technical_score':   round(tech, 1),
            'risk_score':        round(risk, 1),
            'sentiment_score':   round((sent_raw + 1) / 2 * 100, 1),
            'composite_score':   comp,
            'signal':            'BUY' if comp >= 68 else 'HOLD' if comp >= 52 else 'AVOID',
            'screened_at':       datetime.now().strftime('%Y-%m-%d %H:%M'),
        }
    except Exception:
        return None


# ══════════════════════════════════════════════════════════════════════════════
# 6. HTML DASHBOARD GENERATOR
# ══════════════════════════════════════════════════════════════════════════════

def score_color(score: float) -> str:
    if score >= 70: return '#22c55e'
    if score >= 55: return '#f59e0b'
    return '#ef4444'

def signal_badge_html(signal: str) -> str:
    colors = {'BUY': ('#22c55e', '#052e16'), 'HOLD': ('#f59e0b', '#1c1107'), 'AVOID': ('#ef4444', '#1c0505')}
    bg, fg_text = colors.get(signal, ('#6b7280', '#1f2937'))
    return f'<span style="background:{bg};color:{fg_text};padding:2px 10px;border-radius:12px;font-weight:700;font-size:0.75rem">{signal}</span>'

def score_bar_html(score: float, width: int = 60) -> str:
    color = score_color(score)
    filled = int(score / 100 * width)
    return (
        f'<div style="display:inline-flex;align-items:center;gap:6px">'
        f'<div style="width:{width}px;height:6px;background:#1f2937;border-radius:3px;overflow:hidden">'
        f'<div style="width:{filled}px;height:6px;background:{color};border-radius:3px"></div></div>'
        f'<span style="color:{color};font-weight:600;font-size:0.8rem">{score:.0f}</span>'
        f'</div>'
    )

def generate_dashboard(results: list, screened_at: str) -> str:
    buy_count  = sum(1 for r in results if r['signal'] == 'BUY')
    hold_count = sum(1 for r in results if r['signal'] == 'HOLD')
    avoid_count= sum(1 for r in results if r['signal'] == 'AVOID')
    top5       = [r for r in results if r['signal'] == 'BUY'][:5]

    # Sector breakdown data for chart
    sector_scores: dict[str, list] = {}
    for r in results:
        sector_scores.setdefault(r['sector'], []).append(r['composite_score'])
    sector_avg = {k: round(float(np.mean(v)), 1) for k, v in sector_scores.items()}
    sector_avg_sorted = dict(sorted(sector_avg.items(), key=lambda x: -x[1]))

    # All sectors for filter
    all_sectors = sorted({r['sector'] for r in results} - {'Unknown'})
    sector_options = '\n'.join(f'<option value="{html_mod.escape(s)}">{html_mod.escape(s)}</option>' for s in all_sectors)

    # Score distribution data
    score_buckets = [0]*10
    for r in results:
        bucket = min(9, int(r['composite_score'] // 10))
        score_buckets[bucket] += 1

    # Top picks cards
    def top_card(r: dict) -> str:
        chg_color = '#22c55e' if r['change_pct'] >= 0 else '#ef4444'
        chg_sign  = '+' if r['change_pct'] >= 0 else ''
        macd_txt  = '▲ Bullish' if r['macd_bullish'] else '▼ Bearish'
        macd_c    = '#22c55e' if r['macd_bullish'] else '#ef4444'
        sent_txt  = '😊' if r['sentiment_raw'] > 0.1 else '😐' if r['sentiment_raw'] > -0.1 else '😟'
        return f'''
        <div class="top-card">
          <div style="display:flex;justify-content:space-between;align-items:flex-start">
            <div>
              <div style="font-size:1.5rem;font-weight:800;color:#f1f5f9">{html_mod.escape(r["ticker"])}</div>
              <div style="font-size:0.75rem;color:#94a3b8;margin-top:2px">{html_mod.escape(r["name"][:30])}</div>
              <div style="font-size:0.7rem;color:#64748b">{html_mod.escape(r["sector"])}</div>
            </div>
            <div style="text-align:right">
              <div style="font-size:1.2rem;font-weight:700;color:#f1f5f9">${r["price"]:,.2f}</div>
              <div style="color:{chg_color};font-size:0.8rem;font-weight:600">{chg_sign}{r["change_pct"]:.2f}%</div>
              {signal_badge_html("BUY")}
            </div>
          </div>
          <div style="margin-top:14px">
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px">
              <span style="color:#94a3b8;font-size:0.7rem">COMPOSITE</span>
              {score_bar_html(r["composite_score"], 80)}
            </div>
          </div>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-top:12px;font-size:0.72rem">
            <div style="color:#94a3b8">RSI: <span style="color:#e2e8f0">{r["rsi"]:.1f}</span></div>
            <div style="color:{macd_c}">{macd_txt}</div>
            <div style="color:#94a3b8">P/E: <span style="color:#e2e8f0">{r["pe_ratio"] or "—"}</span></div>
            <div style="color:#94a3b8">EPS: <span style="color:#22c55e">{r["eps_growth_pct"]:+.1f}%</span></div>
            <div style="color:#94a3b8">Momentum: <span style="color:#e2e8f0">{r["momentum_20d"]:+.1f}%</span></div>
            <div style="color:#94a3b8">Sentiment {sent_txt}: <span style="color:#e2e8f0">{r["sentiment_score"]:.0f}</span></div>
          </div>
        </div>'''

    top_cards_html = '\n'.join(top_card(r) for r in top5) if top5 else '<p style="color:#64748b">No BUY signals found in this sample.</p>'

    # Table rows
    def table_row(r: dict) -> str:
        chg_c   = '#22c55e' if r['change_pct'] >= 0 else '#ef4444'
        chg_s   = '+' if r['change_pct'] >= 0 else ''
        macd_c  = '#22c55e' if r['macd_bullish'] else '#ef4444'
        macd_t  = '▲' if r['macd_bullish'] else '▼'
        rsi_c   = '#ef4444' if r['rsi'] > 70 else '#22c55e' if r['rsi'] < 35 else '#94a3b8'
        sent_c  = '#22c55e' if r['sentiment_raw'] > 0.05 else '#ef4444' if r['sentiment_raw'] < -0.05 else '#94a3b8'
        return f'''<tr data-sector="{html_mod.escape(r["sector"])}" data-signal="{r["signal"]}" data-score="{r["composite_score"]}">
          <td style="font-weight:700;color:#f1f5f9">{html_mod.escape(r["ticker"])}</td>
          <td style="color:#94a3b8;font-size:0.8rem;max-width:160px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="{html_mod.escape(r["name"])}">{html_mod.escape(r["name"][:22])}</td>
          <td style="color:#64748b;font-size:0.78rem">{html_mod.escape(r["sector"][:18])}</td>
          <td style="text-align:right">${r["price"]:,.2f}</td>
          <td style="text-align:right;color:{chg_c}">{chg_s}{r["change_pct"]:.2f}%</td>
          <td style="text-align:center">{signal_badge_html(r["signal"])}</td>
          <td style="text-align:center">{score_bar_html(r["composite_score"], 55)}</td>
          <td style="text-align:center">{score_bar_html(r["fundamental_score"], 45)}</td>
          <td style="text-align:center">{score_bar_html(r["technical_score"], 45)}</td>
          <td style="text-align:center">{score_bar_html(r["sentiment_score"], 45)}</td>
          <td style="text-align:center">{score_bar_html(r["risk_score"], 45)}</td>
          <td style="text-align:right;color:{rsi_c}">{r["rsi"]:.1f}</td>
          <td style="text-align:center;color:{macd_c};font-weight:700">{macd_t}</td>
          <td style="text-align:right;color:{'#22c55e' if r['momentum_20d'] > 0 else '#ef4444'}">{r["momentum_20d"]:+.1f}%</td>
          <td style="text-align:right;color:#94a3b8">{r["pe_ratio"] or '—'}</td>
          <td style="text-align:right;color:{'#22c55e' if r['eps_growth_pct'] > 0 else '#ef4444'}">{r["eps_growth_pct"]:+.1f}%</td>
          <td style="text-align:right;color:{sent_c}">{r["sentiment_score"]:.0f}</td>
          <td style="text-align:right;color:#94a3b8">{r["beta"]:.2f}</td>
          <td style="text-align:right;color:#94a3b8">{r["short_pct"]:.1f}%</td>
        </tr>'''

    rows_html = '\n'.join(table_row(r) for r in results)

    # Chart data as JSON
    sector_labels = json.dumps(list(sector_avg_sorted.keys()))
    sector_data   = json.dumps(list(sector_avg_sorted.values()))
    sector_colors = json.dumps([score_color(v) for v in sector_avg_sorted.values()])
    dist_labels   = json.dumps([f'{i*10}-{i*10+10}' for i in range(10)])
    dist_data     = json.dumps(score_buckets)

    return f'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Market Signal AI — {html_mod.escape(screened_at[:10])}</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js"></script>
<style>
  *,*::before,*::after{{box-sizing:border-box;margin:0;padding:0}}
  body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#030712;color:#e2e8f0;min-height:100vh}}
  ::-webkit-scrollbar{{height:5px;width:5px;background:#0f172a}}
  ::-webkit-scrollbar-thumb{{background:#334155;border-radius:3px}}
  .header{{background:linear-gradient(135deg,#0f172a 0%,#1e293b 100%);border-bottom:1px solid #1e293b;padding:20px 32px;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px}}
  .logo{{display:flex;align-items:center;gap:10px}}
  .logo-icon{{width:36px;height:36px;background:linear-gradient(135deg,#3b82f6,#8b5cf6);border-radius:8px;display:flex;align-items:center;justify-content:center;font-size:1.2rem}}
  .logo h1{{font-size:1.25rem;font-weight:800;color:#f8fafc}}
  .logo span{{font-size:0.7rem;color:#64748b;display:block;margin-top:-2px}}
  .header-meta{{font-size:0.78rem;color:#475569;text-align:right}}
  .disclaimer{{background:#1c0505;border:1px solid #7f1d1d;color:#fca5a5;padding:10px 32px;font-size:0.75rem;text-align:center}}
  .main{{padding:28px 32px;max-width:1800px;margin:0 auto}}
  .stat-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:16px;margin-bottom:28px}}
  .stat-card{{background:#0f172a;border:1px solid #1e293b;border-radius:12px;padding:18px;text-align:center}}
  .stat-value{{font-size:2.2rem;font-weight:800;line-height:1}}
  .stat-label{{font-size:0.72rem;color:#64748b;margin-top:6px;text-transform:uppercase;letter-spacing:.05em}}
  .section-title{{font-size:1rem;font-weight:700;color:#94a3b8;text-transform:uppercase;letter-spacing:.08em;margin-bottom:16px}}
  .top-picks{{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:16px;margin-bottom:32px}}
  .top-card{{background:#0f172a;border:1px solid #1e293b;border-radius:14px;padding:18px;transition:border-color .2s}}
  .top-card:hover{{border-color:#3b82f6}}
  .charts-row{{display:grid;grid-template-columns:1fr 1fr;gap:20px;margin-bottom:28px}}
  @media(max-width:900px){{.charts-row{{grid-template-columns:1fr}}}}
  .chart-card{{background:#0f172a;border:1px solid #1e293b;border-radius:12px;padding:20px}}
  .chart-card canvas{{max-height:220px}}
  .filter-bar{{display:flex;flex-wrap:wrap;gap:12px;align-items:center;margin-bottom:18px;background:#0f172a;border:1px solid #1e293b;border-radius:10px;padding:14px 18px}}
  .filter-bar select,.filter-bar input{{background:#1e293b;border:1px solid #334155;color:#e2e8f0;padding:6px 12px;border-radius:6px;font-size:0.82rem;outline:none}}
  .filter-bar select:focus,.filter-bar input:focus{{border-color:#3b82f6}}
  .filter-bar label{{font-size:0.78rem;color:#64748b}}
  .table-wrap{{overflow-x:auto;border-radius:12px;border:1px solid #1e293b;background:#0a0f1a}}
  table{{width:100%;border-collapse:collapse;font-size:0.82rem}}
  thead th{{background:#0f172a;color:#64748b;font-size:0.68rem;text-transform:uppercase;letter-spacing:.07em;padding:11px 12px;white-space:nowrap;cursor:pointer;user-select:none;border-bottom:1px solid #1e293b;position:sticky;top:0;z-index:1}}
  thead th:hover{{color:#94a3b8}}
  thead th.sorted-asc::after{{content:" ▲";opacity:.7}}
  thead th.sorted-desc::after{{content:" ▼";opacity:.7}}
  tbody tr{{border-bottom:1px solid #0f172a;transition:background .1s}}
  tbody tr:hover{{background:#0f172a}}
  tbody td{{padding:9px 12px;white-space:nowrap}}
  .footer{{text-align:center;padding:24px;color:#374151;font-size:0.72rem;border-top:1px solid #1e293b;margin-top:32px}}
  #resultCount{{font-size:0.78rem;color:#475569;margin-left:auto}}
</style>
</head>
<body>

<div class="header">
  <div class="logo">
    <div class="logo-icon">📡</div>
    <div>
      <h1>Market Signal AI</h1>
      <span>AI-Powered Stock Screener</span>
    </div>
  </div>
  <div class="header-meta">
    Screened: {html_mod.escape(screened_at)}<br>
    Universe: S&amp;P 500 | Signals: Fundamental · Technical · Sentiment · Risk
  </div>
</div>

<div class="disclaimer">
  ⚠️ NOT FINANCIAL ADVICE — Educational &amp; demo purposes only. Do not make investment decisions based on this tool.
</div>

<div class="main">

  <!-- STAT CARDS -->
  <div class="stat-grid">
    <div class="stat-card">
      <div class="stat-value" style="color:#22c55e">{buy_count}</div>
      <div class="stat-label">Buy Signals</div>
    </div>
    <div class="stat-card">
      <div class="stat-value" style="color:#f59e0b">{hold_count}</div>
      <div class="stat-label">Hold</div>
    </div>
    <div class="stat-card">
      <div class="stat-value" style="color:#ef4444">{avoid_count}</div>
      <div class="stat-label">Avoid</div>
    </div>
    <div class="stat-card">
      <div class="stat-value" style="color:#94a3b8">{len(results)}</div>
      <div class="stat-label">Total Screened</div>
    </div>
    <div class="stat-card">
      <div class="stat-value" style="color:#3b82f6">{round(np.mean([r["composite_score"] for r in results]),1) if results else 0}</div>
      <div class="stat-label">Avg Score</div>
    </div>
  </div>

  <!-- TOP PICKS -->
  <div class="section-title">🔥 Top Buy Signals</div>
  <div class="top-picks">
    {top_cards_html}
  </div>

  <!-- CHARTS -->
  <div class="charts-row">
    <div class="chart-card">
      <div class="section-title">Avg Score by Sector</div>
      <canvas id="sectorChart"></canvas>
    </div>
    <div class="chart-card">
      <div class="section-title">Score Distribution</div>
      <canvas id="distChart"></canvas>
    </div>
  </div>

  <!-- FILTER BAR -->
  <div class="filter-bar">
    <label>Signal:
      <select id="filterSignal" onchange="applyFilters()">
        <option value="">All</option>
        <option value="BUY">BUY</option>
        <option value="HOLD">HOLD</option>
        <option value="AVOID">AVOID</option>
      </select>
    </label>
    <label>Sector:
      <select id="filterSector" onchange="applyFilters()">
        <option value="">All Sectors</option>
        {sector_options}
      </select>
    </label>
    <label>Search:
      <input type="text" id="searchBox" placeholder="Ticker or name..." oninput="applyFilters()" style="width:160px">
    </label>
    <span id="resultCount"></span>
  </div>

  <!-- MAIN TABLE -->
  <div class="table-wrap">
    <table id="mainTable">
      <thead>
        <tr>
          <th onclick="sortTable(0)">Ticker</th>
          <th onclick="sortTable(1)">Name</th>
          <th onclick="sortTable(2)">Sector</th>
          <th onclick="sortTable(3)">Price</th>
          <th onclick="sortTable(4)">Chg %</th>
          <th onclick="sortTable(5)">Signal</th>
          <th onclick="sortTable(6)">Score</th>
          <th onclick="sortTable(7)">Fundmtl</th>
          <th onclick="sortTable(8)">Tech</th>
          <th onclick="sortTable(9)">Sntmnt</th>
          <th onclick="sortTable(10)">Risk</th>
          <th onclick="sortTable(11)">RSI</th>
          <th onclick="sortTable(12)">MACD</th>
          <th onclick="sortTable(13)">Mom20d</th>
          <th onclick="sortTable(14)">P/E</th>
          <th onclick="sortTable(15)">EPS G%</th>
          <th onclick="sortTable(16)">Sent</th>
          <th onclick="sortTable(17)">Beta</th>
          <th onclick="sortTable(18)">Short%</th>
        </tr>
      </thead>
      <tbody id="tableBody">
        {rows_html}
      </tbody>
    </table>
  </div>

</div>

<div class="footer">
  Market Signal AI &mdash; Generated {html_mod.escape(screened_at)} &mdash;
  Data: Yahoo Finance via yfinance &mdash; NOT FINANCIAL ADVICE
</div>

<script>
// ── Chart: Sector ────────────────────────────────────────────
const sectorLabels = {sector_labels};
const sectorData   = {sector_data};
const sectorColors = {sector_colors};

new Chart(document.getElementById('sectorChart'), {{
  type: 'bar',
  data: {{
    labels: sectorLabels,
    datasets: [{{ data: sectorData, backgroundColor: sectorColors, borderRadius: 4 }}]
  }},
  options: {{
    responsive: true, plugins: {{ legend: {{ display: false }} }},
    scales: {{
      x: {{ ticks: {{ color: '#64748b', font: {{ size: 10 }} }}, grid: {{ color: '#1e293b' }} }},
      y: {{ min: 0, max: 100, ticks: {{ color: '#64748b' }}, grid: {{ color: '#1e293b' }} }}
    }}
  }}
}});

// ── Chart: Distribution ──────────────────────────────────────
const distLabels = {dist_labels};
const distData   = {dist_data};
const distColors = distLabels.map((_,i) => i >= 7 ? '#22c55e' : i >= 5 ? '#f59e0b' : '#ef4444');

new Chart(document.getElementById('distChart'), {{
  type: 'bar',
  data: {{
    labels: distLabels,
    datasets: [{{ data: distData, backgroundColor: distColors, borderRadius: 4 }}]
  }},
  options: {{
    responsive: true, plugins: {{ legend: {{ display: false }} }},
    scales: {{
      x: {{ ticks: {{ color: '#64748b', font: {{ size: 10 }} }}, grid: {{ color: '#1e293b' }} }},
      y: {{ ticks: {{ color: '#64748b' }}, grid: {{ color: '#1e293b' }} }}
    }}
  }}
}});

// ── Filtering ────────────────────────────────────────────────
function applyFilters() {{
  const sig    = document.getElementById('filterSignal').value.toLowerCase();
  const sector = document.getElementById('filterSector').value.toLowerCase();
  const query  = document.getElementById('searchBox').value.toLowerCase();
  const rows   = document.querySelectorAll('#tableBody tr');
  let visible  = 0;
  rows.forEach(row => {{
    const rowSig    = (row.dataset.signal || '').toLowerCase();
    const rowSector = (row.dataset.sector || '').toLowerCase();
    const rowText   = row.textContent.toLowerCase();
    const match = (
      (!sig    || rowSig === sig) &&
      (!sector || rowSector === sector) &&
      (!query  || rowText.includes(query))
    );
    row.style.display = match ? '' : 'none';
    if (match) visible++;
  }});
  document.getElementById('resultCount').textContent = `Showing ${{visible}} of ${{rows.length}} stocks`;
}}

applyFilters();

// ── Sorting ──────────────────────────────────────────────────
let sortCol = 6, sortAsc = false;

function sortTable(col) {{
  const tbody = document.getElementById('tableBody');
  const rows  = Array.from(tbody.querySelectorAll('tr'));
  const ths   = document.querySelectorAll('thead th');

  if (sortCol === col) {{ sortAsc = !sortAsc; }}
  else {{ sortCol = col; sortAsc = false; }}

  ths.forEach((th, i) => {{
    th.classList.remove('sorted-asc', 'sorted-desc');
    if (i === col) th.classList.add(sortAsc ? 'sorted-asc' : 'sorted-desc');
  }});

  rows.sort((a, b) => {{
    const aText = a.cells[col]?.textContent.trim() || '';
    const bText = b.cells[col]?.textContent.trim() || '';
    const aNum  = parseFloat(aText.replace(/[^0-9.\-+]/g, ''));
    const bNum  = parseFloat(bText.replace(/[^0-9.\-+]/g, ''));
    let cmp     = isNaN(aNum) || isNaN(bNum) ? aText.localeCompare(bText) : aNum - bNum;
    return sortAsc ? cmp : -cmp;
  }});

  rows.forEach(r => tbody.appendChild(r));
}}
</script>

</body>
</html>'''


# ══════════════════════════════════════════════════════════════════════════════
# 7. MAIN
# ══════════════════════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(
        description='Market Signal AI — AI-powered S&P 500 screener',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='''
Examples:
  python screener.py --sample 50              # Quick demo (≈2 min)
  python screener.py --tickers AAPL MSFT NVDA # Specific stocks
  python screener.py                          # Full S&P 500 (≈15 min)
  python screener.py --sample 100 --workers 8 --output screen.html
        '''
    )
    parser.add_argument('--sample',  type=int, default=0,   help='Random N stocks from S&P 500')
    parser.add_argument('--tickers', nargs='+',              help='Specific ticker(s) to screen')
    parser.add_argument('--workers', type=int, default=5,   help='Parallel workers (default 5)')
    parser.add_argument('--output',  default='dashboard.html', help='Output HTML path')
    args = parser.parse_args()

    analyzer = SentimentIntensityAnalyzer() if VADER_AVAILABLE else None
    if not VADER_AVAILABLE:
        print("Note: vaderSentiment not installed — using keyword sentiment fallback.")
        print("      Install: pip install vaderSentiment")

    # Resolve ticker list
    if args.tickers:
        tickers = [t.upper() for t in args.tickers]
    else:
        tickers = get_sp500_tickers()
        if args.sample > 0:
            tickers = random.sample(tickers, min(args.sample, len(tickers)))

    total = len(tickers)
    print(f"\n{'='*60}")
    print(f"  Market Signal AI — Screening {total} stocks")
    print(f"  Workers: {args.workers} | VADER: {'✓' if VADER_AVAILABLE else '✗ (keyword fallback)'}")
    print(f"{'='*60}\n")

    results = []
    failed  = 0
    start   = time.time()

    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {executor.submit(screen_ticker, (t, analyzer)): t for t in tickers}
        for i, future in enumerate(as_completed(futures), 1):
            ticker = futures[future]
            try:
                result = future.result(timeout=30)
                if result:
                    results.append(result)
                    c, s = result['composite_score'], result['signal']
                    sig_icon = {'BUY': '🟢', 'HOLD': '🟡', 'AVOID': '🔴'}.get(s, '⚪')
                    print(f"  [{i:3d}/{total}] {ticker:7s} | {sig_icon} {s:5s} | Score: {c:5.1f} "
                          f"| F:{result['fundamental_score']:4.0f} T:{result['technical_score']:4.0f} "
                          f"R:{result['risk_score']:4.0f} | RSI:{result['rsi']:5.1f}")
                else:
                    failed += 1
                    print(f"  [{i:3d}/{total}] {ticker:7s} | ⚫ no data")
            except Exception as e:
                failed += 1
                print(f"  [{i:3d}/{total}] {ticker:7s} | ⚫ error: {e}")

    elapsed = time.time() - start
    print(f"\n{'='*60}")
    print(f"  Done in {elapsed:.0f}s — {len(results)} screened, {failed} failed")

    if not results:
        print("  No results. Exiting.")
        sys.exit(1)

    results.sort(key=lambda x: x['composite_score'], reverse=True)

    buys = [r for r in results if r['signal'] == 'BUY']
    print(f"  BUY: {len(buys)} | HOLD: {sum(1 for r in results if r['signal']=='HOLD')} | AVOID: {sum(1 for r in results if r['signal']=='AVOID')}")
    if buys:
        print(f"  Top picks: {', '.join(r['ticker'] for r in buys[:8])}")
    print(f"{'='*60}")

    screened_at = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    html_out    = generate_dashboard(results, screened_at)

    outpath = args.output
    with open(outpath, 'w', encoding='utf-8') as f:
        f.write(html_out)

    print(f"\n  Dashboard → {os.path.abspath(outpath)}")
    print("  Open the HTML file in any browser.\n")


if __name__ == '__main__':
    main()
