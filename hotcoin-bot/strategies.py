"""策略库：每个"策略变体"= 一个策略家族 + 一组参数。

所有策略只做多（现货不能做空），只在 K 线收盘时判断。
入场信号返回出场规则：止损、止盈、移动止盈、最长持有 K 线数（全部以入场价的百分比表示）。

bars 格式：[[t, o, h, l, c, vol, quote_vol], ...]，升序，最后一根是刚收盘的。
"""

from dataclasses import dataclass, field
from math import sqrt


# ---------------------------------------------------------------- 指标
def ema(xs, n):
    if len(xs) < n:
        return None
    k = 2 / (n + 1)
    e = sum(xs[:n]) / n
    for x in xs[n:]:
        e = x * k + e * (1 - k)
    return e


def ema_series(xs, n):
    out = [None] * len(xs)
    if len(xs) < n:
        return out
    k = 2 / (n + 1)
    e = sum(xs[:n]) / n
    out[n - 1] = e
    for i in range(n, len(xs)):
        e = xs[i] * k + e * (1 - k)
        out[i] = e
    return out


def atr_pct(bars, n=14):
    if len(bars) < n + 1:
        return None
    trs = []
    for i in range(len(bars) - n, len(bars)):
        h, l, pc = bars[i][2], bars[i][3], bars[i - 1][4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    c = bars[-1][4]
    return (sum(trs) / n) / c if c else None


def rsi(closes, n=14):
    if len(closes) < n + 1:
        return None
    gains = losses = 0.0
    for i in range(len(closes) - n, len(closes)):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    if losses == 0:
        return 100.0
    rs = gains / losses
    return 100 - 100 / (1 + rs)


def bollinger(closes, n=20, k=2.0):
    if len(closes) < n:
        return None
    w = closes[-n:]
    m = sum(w) / n
    sd = sqrt(sum((x - m) ** 2 for x in w) / n)
    return m - k * sd, m, m + k * sd


# ---------------------------------------------------------------- 信号
MIN_STOP = 0.012       # 止损至少 1.2%
MIN_TARGET_R = 2.0     # 止盈至少是止损的 2 倍


@dataclass
class Exit:
    stop: float          # 止损：跌多少（比例，如 0.02）
    target: float        # 止盈：涨多少；0 表示不设
    trail_start: float   # 浮盈达到多少后启动移动止盈；0 表示不用
    trail: float         # 从最高点回撤多少卖出
    max_bars: int        # 最长持有 K 线数


@dataclass
class Variant:
    name: str
    family: str
    params: dict
    desc: str
    stats: dict = field(default_factory=dict)
    step: int = 900

    def signal(self, bars):
        ex = FAMILIES[self.family](bars, **self.params)
        if ex is None:
            return None
        # 止损/止盈设最小宽度：太窄的话，0.4%+ 的往返成本会吃掉全部利润
        stop = max(ex.stop, MIN_STOP)
        target = max(ex.target, MIN_TARGET_R * stop) if ex.target else 0
        trail = max(ex.trail, MIN_STOP * 0.8) if ex.trail_start else 0
        trail_start = max(ex.trail_start, MIN_STOP) if ex.trail_start else 0
        return Exit(stop=stop, target=target, trail_start=trail_start, trail=trail, max_bars=ex.max_bars)


def breakout(bars, n, vol_mult):
    """突破：收盘价创 n 根新高 + 成交额放大。"""
    if len(bars) < max(n + 2, 30):
        return None
    last = bars[-1]
    prev_high = max(b[2] for b in bars[-n - 1:-1])
    avg_qv = sum(b[6] for b in bars[-n - 1:-1]) / n
    a = atr_pct(bars)
    if not a or avg_qv <= 0:
        return None
    if last[4] > prev_high and last[6] > vol_mult * avg_qv and last[4] > last[1]:
        return Exit(stop=1.5 * a, target=3.5 * a, trail_start=1.5 * a, trail=1.5 * a, max_bars=24)
    return None


def mean_reversion(bars, rsi_th, trend):
    """回调抄底：RSI 超卖 + 跌破布林下轨；trend=True 时只在长期均线上方做。"""
    if len(bars) < 120:
        return None
    closes = [b[4] for b in bars]
    r = rsi(closes)
    bb = bollinger(closes)
    a = atr_pct(bars)
    if r is None or bb is None or not a:
        return None
    lo, mid, _ = bb
    c = closes[-1]
    if trend:
        e = ema(closes, 100)
        if e is None or c < e * 0.99:
            return None
    if r < rsi_th and c < lo:
        tgt = max((mid - c) / c, 1.2 * a)
        return Exit(stop=2.0 * a, target=tgt, trail_start=0, trail=0, max_bars=12)
    return None


def ema_cross(bars, fast, slow):
    """趋势：快线上穿慢线，且价格在 100 均线之上。"""
    if len(bars) < max(slow + 5, 110):
        return None
    closes = [b[4] for b in bars]
    f = ema_series(closes, fast)
    s = ema_series(closes, slow)
    e100 = ema(closes, 100)
    a = atr_pct(bars)
    if None in (f[-1], f[-2], s[-1], s[-2], e100) or not a:
        return None
    if f[-2] <= s[-2] and f[-1] > s[-1] and closes[-1] > e100:
        return Exit(stop=2.0 * a, target=0, trail_start=1.0 * a, trail=2.0 * a, max_bars=48)
    return None


def impulse(bars, min_ret, vol_mult):
    """放量长阳：单根涨幅 ≥ min_ret 且成交额 ≥ vol_mult 倍均值，博延续。"""
    if len(bars) < 30:
        return None
    last = bars[-1]
    ret = last[4] / last[1] - 1 if last[1] else 0
    avg_qv = sum(b[6] for b in bars[-21:-1]) / 20
    a = atr_pct(bars)
    if not a or avg_qv <= 0:
        return None
    upper_wick = (last[2] - last[4]) / (last[2] - last[3]) if last[2] > last[3] else 1
    if ret >= min_ret and last[6] >= vol_mult * avg_qv and upper_wick < 0.35:
        return Exit(stop=1.0 * a, target=2.0 * a, trail_start=1.0 * a, trail=1.0 * a, max_bars=6)
    return None


FAMILIES = {"breakout": breakout, "meanrev": mean_reversion, "emacross": ema_cross, "impulse": impulse}
FAMILY_CN = {"breakout": "突破", "meanrev": "回调抄底", "emacross": "均线趋势", "impulse": "放量长阳"}


def _base_variants():
    v = []
    for n in (12, 36):
        for m in (2.0, 3.0):
            v.append(("突破%d·量%gx" % (n, m), "breakout", {"n": n, "vol_mult": m},
                      f"收盘创 {n} 根新高且成交额 ≥ {m:g} 倍均值"))
    for th in (25, 30):
        for tr in (True, False):
            v.append((f"抄底RSI{th}{'·顺势' if tr else ''}", "meanrev", {"rsi_th": th, "trend": tr},
                      f"RSI<{th} 且跌破布林下轨" + ("，仅在 100 均线上方" if tr else "")))
    for f, s in ((9, 21), (12, 48)):
        v.append((f"均线{f}/{s}", "emacross", {"fast": f, "slow": s},
                  f"EMA{f} 上穿 EMA{s}，价格在 EMA100 上方"))
    for r in (0.01, 0.02):
        v.append((f"长阳{r:.0%}", "impulse", {"min_ret": r, "vol_mult": 3.0},
                  f"单根涨 ≥{r:.0%} 且成交额 ≥3 倍均值"))
    return v


def step_label(step):
    return f"{step // 3600}h" if step % 3600 == 0 else f"{step // 60}m" if step % 60 == 0 else f"{step}s"


def default_variants(steps=(900, 3600)):
    out = []
    for step in steps:
        for name, fam, params, desc in _base_variants():
            out.append(Variant(f"{name}·{step_label(step)}", fam, params, desc, step=step))
    return out


# ---------------------------------------------------------------- 逐根 K 线模拟（回测 & 影子交易）
def simulate_exit(entry, ex: Exit, bar, state):
    """用一根 K 线推进持仓。返回 (是否出场, 出场价, 原因)。state: {"peak", "bars"}。
    保守假设：同一根 K 线里先碰止损、后碰止盈。"""
    o, h, l, c = bar[1], bar[2], bar[3], bar[4]
    state["bars"] += 1
    stop_px = entry * (1 - ex.stop)
    if ex.trail_start and state["peak"] >= entry * (1 + ex.trail_start):
        stop_px = max(stop_px, state["peak"] * (1 - ex.trail))
    if l <= stop_px:
        return True, min(o, stop_px), "移动止盈" if stop_px > entry * (1 - ex.stop) else "止损"
    if ex.target and h >= entry * (1 + ex.target):
        return True, max(o, entry * (1 + ex.target)), "止盈"
    state["peak"] = max(state["peak"], h)
    if state["bars"] >= ex.max_bars:
        return True, c, "超时"
    return False, None, None
