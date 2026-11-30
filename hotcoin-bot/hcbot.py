"""
Hotcoin 全自动现货交易机器人

机器人自己决定：交易哪些币、用哪套策略、什么时候买卖、买多少。
你只设两条硬线：本金（BUDGET_USDT）和最大亏损（MAX_LOSS_USDT）。

工作方式：
1. 选币：成交额足够大、买卖价差小的 USDT 交易对（排除稳定币、黄金币）。
2. 策略池：12 套策略变体（突破 / 回调抄底 / 均线趋势 / 放量长阳 × 不同参数）。
3. 启动时用最近约 1.7 天的 5 分钟 K 线把每套策略在每个币上回测一遍，计算扣费后的成绩。
4. 运行中所有策略继续"影子交易"（不动钱，只记账），成绩实时更新。
5. 只有成绩达标（样本够多、扣费后平均为正、盈亏比够高）的前几名策略可以动真钱；
   成绩变差会自动被换下来。没有策略达标时，机器人就不交易。
6. 风控：亏到 MAX_LOSS_USDT 自动清仓停机；单笔风险、持仓数、每小时笔数都有上限。

用法：
  python hcbot.py              # 模拟盘：真实行情，虚拟 200 USDT
  python hcbot.py --live       # 实盘：需要 .env 里的 API Key
  python hcbot.py --selftest   # 离线自检（模拟行情 + 模拟交易所，测试下单流程）
"""

import argparse
import asyncio
import json
import math
import os
import random
import sys
import time
from collections import deque
from dataclasses import dataclass, asdict
from pathlib import Path
from statistics import mean, pstdev

from hotcoin import Hotcoin, HotcoinError
from strategies import default_variants, simulate_exit, Exit, FAMILY_CN

HERE = Path(__file__).resolve().parent
EXCLUDE = {"usdc", "fdusd", "usd1", "tusd", "dai", "usde", "usdd", "pyusd", "busd", "usdp", "eurc",
           "paxg", "xaut", "wbtc", "steth", "weth"}


# =========================================================================== 配置
def load_dotenv(path: Path):
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():  # 兼容记事本保存的 BOM
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


@dataclass
class Config:
    access_key: str = ""
    secret_key: str = ""
    passphrase: str = ""
    budget_usdt: float = 200.0
    max_loss_usdt: float = 100.0
    run_hours: float = 24.0              # 0 = 一直运行
    max_open: int = 3
    position_usdt: float = 60.0          # 单笔上限
    min_position_usdt: float = 30.0      # 单笔下限（交易所最低 15 USDT，留余量防止部分成交后卖不掉）
    risk_per_trade_pct: float = 2.0      # 单笔最多亏本金的百分之几（按止损距离倒推仓位）
    max_trades_per_hour: int = 12
    fee_rate: float = 0.002              # 每边手续费（按你的费率等级修改）
    slippage_bps: float = 10             # 每边滑点估计
    min_quote_vol: float = 1_000_000     # 24 小时成交额下限（USDT）
    max_spread_bps: float = 20
    max_symbols: int = 40
    min_trades: int = 20                 # 策略至少要有这么多笔样本才能上实盘
    min_profit_factor: float = 1.15
    top_k: int = 3                       # 同时允许几套策略动真钱
    steps: str = "900,3600"              # 策略池使用的 K 线周期（秒），机器人自己选
    order_timeout: int = 15

    @classmethod
    def from_env(cls):
        c = cls()
        for name in c.__dataclass_fields__:
            v = os.environ.get(name.upper())
            if v not in (None, ""):
                setattr(c, name, type(getattr(c, name))(v))
        return c

    def public(self):
        return {k: v for k, v in asdict(self).items() if k not in ("access_key", "secret_key", "passphrase")}


# =========================================================================== 日志
class Log:
    def __init__(self, tag):
        d = HERE / "logs"
        d.mkdir(exist_ok=True)
        self.path = d / f"{tag}-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
        self.f = self.path.open("a", encoding="utf-8")
        self.listeners = []

    def event(self, kind, **data):
        rec = {"t": round(time.time(), 3), "kind": kind, **data}
        self.f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        self.f.flush()
        for cb in self.listeners:
            cb({"type": "event", **rec})
        short = " ".join(f"{k}={v}" for k, v in data.items() if k not in ("cfg", "board"))
        print(f"[{time.strftime('%H:%M:%S')}] {kind:<10} {short}", flush=True)


def floor_to(x, prec):
    q = 10 ** prec
    return math.floor(x * q + 1e-9) / q


def ceil_to(x, prec):
    q = 10 ** prec
    return math.ceil(x * q - 1e-9) / q


# =========================================================================== 成交通道
class PaperBroker:
    """模拟成交：按当前买一/卖一价 ± 滑点成交，扣手续费。"""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.usdt = cfg.budget_usdt
        self.coins = {}

    async def usdt_free(self):
        return self.usdt

    async def buy(self, sym, info, usdt, tk):
        px = tk["ask"] * (1 + self.cfg.slippage_bps / 1e4)
        qty = floor_to(usdt / px, info["amount_prec"])
        cost = qty * px
        if qty <= 0 or cost > self.usdt:
            return None
        self.usdt -= cost
        got = qty * (1 - self.cfg.fee_rate)
        self.coins[sym] = self.coins.get(sym, 0) + got
        return {"qty": got, "avg": px, "fee": cost * self.cfg.fee_rate, "spent": cost, "order": "paper"}

    async def sell(self, sym, info, qty, tk, attempt=0):
        qty = min(qty, self.coins.get(sym, 0))
        px = tk["bid"] * (1 - self.cfg.slippage_bps * (1 + attempt) / 1e4)
        if qty <= 0:
            return None
        self.coins[sym] -= qty
        got = qty * px * (1 - self.cfg.fee_rate)
        self.usdt += got
        return {"qty": qty, "avg": px, "fee": qty * px * self.cfg.fee_rate, "received": got, "order": "paper"}


class LiveBroker:
    """实盘：用"可立即成交的限价单"代替市价单（防止滑点失控），超时撤单，按实际成交记账。"""

    def __init__(self, cfg: Config, ex, log):
        self.cfg, self.ex, self.log = cfg, ex, log

    async def usdt_free(self):
        b = await self.ex.balances()
        return b.get("usdt", {}).get("free", 0.0)

    async def _run_order(self, sym, side, price, qty):
        oid = await self.ex.place_limit(sym, side, price, qty)
        deadline = time.time() + self.cfg.order_timeout
        o = None
        while time.time() < deadline:
            await asyncio.sleep(1.0)
            try:
                o = await self.ex.order(oid)
            except HotcoinError as e:
                self.log.event("warn", err=f"查单失败 {oid}: {e}")
                continue
            if o["status"] in (3, 5, 8):
                return oid, o
        try:
            await self.ex.cancel(oid)
        except HotcoinError as e:
            self.log.event("warn", err=f"撤单失败 {oid}: {e}")
        for _ in range(10):  # 撤单是异步的，等最终状态
            await asyncio.sleep(1.0)
            try:
                o = await self.ex.order(oid)
                if o["status"] in (3, 5, 8):
                    return oid, o
            except HotcoinError:
                pass
        raise HotcoinError(f"订单 {oid} 状态未确认，请到 Hotcoin 手动检查")

    async def buy(self, sym, info, usdt, tk):
        price = ceil_to(tk["ask"] * (1 + self.cfg.slippage_bps / 1e4), info["price_prec"])
        qty = floor_to(usdt / price, info["amount_prec"])
        if qty <= 0 or qty * price < info["min_notional"] or qty < info["min_amount"]:
            return None
        oid, o = await self._run_order(sym, "buy", price, qty)
        if o["filled"] <= 0:
            return None
        avg = o["quote"] / o["filled"] if o["quote"] > 0 else price
        bal = await self.ex.balances()
        free = bal.get(info["base"].lower(), {}).get("free", o["filled"])
        got = min(o["filled"], free) if free > 0 else o["filled"]
        return {"qty": got, "avg": avg, "fee": o["filled"] * avg * self.cfg.fee_rate,
                "spent": o["filled"] * avg, "order": oid}

    async def sell(self, sym, info, qty, tk, attempt=0):
        bal = await self.ex.balances()
        free = bal.get(info["base"].lower(), {}).get("free", 0.0)
        qty = floor_to(min(qty, free), info["amount_prec"])
        price = floor_to(tk["bid"] * (1 - self.cfg.slippage_bps * (1 + 2 * attempt) / 1e4), info["price_prec"])
        if qty <= 0:
            return None
        if qty * price < info["min_notional"]:
            return {"qty": qty, "avg": price, "fee": 0, "received": 0, "dust": True, "order": None}
        oid, o = await self._run_order(sym, "sell", price, qty)
        if o["filled"] <= 0:
            return None
        avg = o["quote"] / o["filled"] if o["quote"] > 0 else price
        fee = o["fee"] if o["fee"] else o["filled"] * avg * self.cfg.fee_rate
        return {"qty": o["filled"], "avg": avg, "fee": fee, "received": o["filled"] * avg - fee, "order": oid}


# =========================================================================== 机器人
class Bot:
    def __init__(self, cfg: Config, ex, broker, log, live):
        self.cfg, self.ex, self.broker, self.log, self.live = cfg, ex, broker, log, live
        self.steps = sorted(int(x) for x in str(cfg.steps).split(",") if x.strip())
        self.variants = default_variants(self.steps)
        self.vmap = {v.name: v for v in self.variants}
        self.info = {}            # 交易对精度等
        self.tk = {}              # 最新 ticker
        self.universe = []
        self.bars = {}            # (symbol, step) -> list of closed bars
        self.shadow = {}          # (variant, symbol) -> 影子持仓
        self.trades = {v.name: [] for v in self.variants}  # 每笔扣费后收益率 + 来源
        self.live_set = []
        self.pos = {}             # 实盘持仓 symbol -> dict
        self.closed = []
        self.dust = {}            # 卖不掉的零碎币 symbol -> 数量
        self.realized = 0.0
        self.fees = 0.0
        self.equity_curve = deque(maxlen=20000)
        self.signals = deque(maxlen=200)
        self.entry_times = deque()
        self.paused = False
        self.flatten_req = False
        self.stop_reason = None
        self.halted = False
        self.started = time.time()
        self.end_at = self.started + cfg.run_hours * 3600 if cfg.run_hours > 0 else None
        self.listeners = []
        self.feed_ok = False
        self.phase = "启动中"
        self.lock = asyncio.Lock()

    def emit(self, msg):
        for cb in self.listeners:
            cb(msg)

    @property
    def cost(self):
        return self.cfg.fee_rate + self.cfg.slippage_bps / 1e4

    # ------------------------------------------------------------------ 选币
    async def pick_universe(self):
        self.info = await self.ex.symbols()
        self.tk = await self.ex.tickers()
        cands = []
        for s, t in self.tk.items():
            i = self.info.get(s)
            if not i or i["quote"] != "usdt" or i["base"] in EXCLUDE:
                continue
            if any(i["base"].endswith(x) for x in ("3l", "3s", "5l", "5s", "up", "down", "bull", "bear")):
                continue
            spread = (t["ask"] - t["bid"]) / t["last"] * 1e4 if t["last"] else 1e9
            if t["qvol"] >= self.cfg.min_quote_vol and 0 <= spread <= self.cfg.max_spread_bps:
                cands.append((t["qvol"], s))
        cands.sort(reverse=True)
        new = [s for _, s in cands[: self.cfg.max_symbols]]
        keep = [s for s in self.pos if s not in new]  # 有持仓的币保留
        self.universe = new + keep
        self.log.event("universe", n=len(self.universe), top=",".join(self.universe[:10]))

    # ------------------------------------------------------------------ K 线
    def closed_only(self, bars, step):
        now = time.time() + self.ex.clock_offset_ms / 1000
        return [b for b in bars if b[0] + step <= now - 2]

    async def fetch_bars(self, s, step):
        try:
            self.bars[(s, step)] = self.closed_only(await self.ex.klines(s, step), step)[-500:]
        except (HotcoinError, OSError, asyncio.TimeoutError) as e:
            self.log.event("warn", err=f"{s} {step // 60}分钟 K 线加载失败: {e}")

    async def load_history(self):
        total = len(self.universe) * len(self.steps)
        i = 0
        for step in self.steps:
            for s in self.universe:
                await self.fetch_bars(s, step)
                i += 1
                self.phase = f"加载 K 线 {i}/{total}"

    # ------------------------------------------------------------------ 回测 / 影子交易
    def step_shadow(self, v, sym, bars_upto, source):
        """用最新一根已收盘 K 线推进某策略在某币上的影子持仓。"""
        key = (v.name, sym)
        bar = bars_upto[-1]
        sh = self.shadow.get(key)
        if sh:
            done, px, why = simulate_exit(sh["entry"], sh["exit"], bar, sh["state"])
            if done:
                ret = (px * (1 - self.cost)) / (sh["entry"] * (1 + self.cost)) - 1
                self.trades[v.name].append({"r": ret, "src": source, "t": bar[0], "sym": sym, "why": why})
                del self.shadow[key]
            return None
        ex = v.signal(bars_upto[-150:])
        if ex:
            self.shadow[key] = {"entry": bar[4], "exit": ex, "state": {"peak": bar[4], "bars": 0}}
            return ex
        return None

    def backtest(self):
        t0 = time.time()
        for step in self.steps:
            vs = [v for v in self.variants if v.step == step]
            for s in self.universe:
                bars = self.bars.get((s, step)) or []
                for i in range(130, len(bars)):
                    window = bars[max(0, i - 149): i + 1]
                    for v in vs:
                        self.step_shadow(v, s, window, "回测")
        self.rank()
        self.log.event("backtest", secs=round(time.time() - t0, 1),
                       trades=sum(len(x) for x in self.trades.values()),
                       live=",".join(self.live_set) or "无达标策略")

    def vstats(self, name):
        rs = [x["r"] for x in self.trades[name]]
        n = len(rs)
        if not n:
            return {"n": 0, "win": 0, "avg": 0, "pf": 0, "total": 0, "score": -1, "recent": 0}
        wins = [r for r in rs if r > 0]
        losses = [-r for r in rs if r <= 0]
        pf = (sum(wins) / sum(losses)) if losses and sum(losses) > 0 else (9.99 if wins else 0)
        m = mean(rs)
        se = pstdev(rs) / math.sqrt(n) if n > 1 else abs(m)
        recent = rs[-10:]
        return {"n": n, "win": len(wins) / n, "avg": m, "pf": min(pf, 9.99), "total": sum(rs),
                "score": m - se, "recent": mean(recent)}

    def rank(self):
        board = []
        for v in self.variants:
            st = self.vstats(v.name)
            v.stats = st
            ok = (st["n"] >= self.cfg.min_trades and st["avg"] > 0
                  and st["pf"] >= self.cfg.min_profit_factor and st["recent"] > -0.01)
            board.append((ok, st["score"], v.name))
        board.sort(key=lambda x: (x[0], x[1]), reverse=True)
        new_live = [name for ok, _, name in board if ok][: self.cfg.top_k]
        if new_live != self.live_set:
            self.log.event("lineup", live=",".join(new_live) or "无达标策略（暂停开新仓）",
                           before=",".join(self.live_set) or "-")
        self.live_set = new_live

    # ------------------------------------------------------------------ 主循环
    async def bar_loop(self):
        base = min(self.steps)
        last_universe = time.time()
        while not self.halted:
            now = time.time() + self.ex.clock_offset_ms / 1000
            await asyncio.sleep(base - (now % base) + 6)  # 收盘后 6 秒再取，确保 K 线已经定稿
            if self.halted:
                break
            if time.time() - last_universe > 3600:
                await self.pick_universe()
                for step in self.steps:
                    for s in self.universe:
                        if (s, step) not in self.bars:
                            await self.fetch_bars(s, step)
                last_universe = time.time()
            now = time.time() + self.ex.clock_offset_ms / 1000
            due = [st for st in self.steps if (now % st) < base]  # 这一刻刚收盘的周期
            await self.on_bars(due or [base])

    async def on_bars(self, steps):
        cands = []
        for step in steps:
            vs = [v for v in self.variants if v.step == step]
            for s in list(self.universe):
                try:
                    fresh = self.closed_only(await self.ex.klines(s, step), step)
                except (HotcoinError, OSError, asyncio.TimeoutError) as e:
                    self.log.event("warn", err=f"{s} K 线失败: {e}")
                    continue
                old = self.bars.get((s, step), [])
                last_t = old[-1][0] if old else 0
                new = [b for b in fresh if b[0] > last_t]
                for b in new:
                    old.append(b)
                    window = old[-150:]
                    for v in vs:
                        ex = self.step_shadow(v, s, window, "影子")
                        if ex and v.name in self.live_set and b is new[-1]:
                            cands.append((v, s, ex))
                self.bars[(s, step)] = old[-600:]
                p = self.pos.get(s)
                if p and new and p["step"] == step:
                    p["bars"] += len(new)
        self.rank()
        for v, s, ex in cands:
            self.signals.appendleft({"t": time.time(), "sym": s, "variant": v.name,
                                     "live": True, "stop": ex.stop, "target": ex.target})
        cands.sort(key=lambda c: self.vmap[c[0].name].stats.get("score", 0), reverse=True)
        for v, s, ex in cands:
            await self.try_enter(v, s, ex)
        self.emit({"type": "bars"})

    async def try_enter(self, v, s, ex: Exit):
        reason = None
        now = time.time()
        while self.entry_times and now - self.entry_times[0] > 3600:
            self.entry_times.popleft()
        if self.halted or self.stop_reason:
            reason = "已停机"
        elif self.paused:
            reason = "已暂停开仓"
        elif s in self.pos:
            reason = "已持有该币"
        elif len(self.pos) >= self.cfg.max_open:
            reason = "持仓数已满"
        elif len(self.entry_times) >= self.cfg.max_trades_per_hour:
            reason = "本小时开仓次数已满"
        size = 0.0
        if not reason:
            risk = self.cfg.budget_usdt * self.cfg.risk_per_trade_pct / 100
            size = min(self.cfg.position_usdt, risk / max(ex.stop + 2 * self.cost, 0.002))
            free_budget = self.cash()
            size = min(size, free_budget - 1)
            floor_ = max(self.cfg.min_position_usdt, self.info[s]["min_notional"] * 1.3)
            if size < floor_:
                reason = f"仓位 {size:.1f} 低于下限 {floor_:.0f}"
        if reason:
            self.log.event("skip", sym=s, variant=v.name, why=reason)
            return
        tk = self.tk.get(s)
        if not tk:
            return
        self.entry_times.append(now)
        try:
            if self.live and await self.broker.usdt_free() < size:
                self.log.event("skip", sym=s, variant=v.name, why="交易所 USDT 余额不足")
                return
            fill = await self.broker.buy(s, self.info[s], size, tk)
        except (HotcoinError, OSError, asyncio.TimeoutError) as e:
            self.log.event("buy_fail", sym=s, variant=v.name, err=str(e))
            return
        if not fill:
            self.log.event("buy_fail", sym=s, variant=v.name, err="未成交")
            return
        min_sell = self.info[s]["min_notional"] * 1.15
        if fill["spent"] < min_sell:  # 只成交了一小部分，补单到能卖出的金额
            try:
                more = await self.broker.buy(s, self.info[s], max(size - fill["spent"], min_sell - fill["spent"] + 2),
                                             self.tk.get(s, tk))
            except (HotcoinError, OSError, asyncio.TimeoutError) as e:
                more = None
                self.log.event("warn", err=f"{s} 补单失败: {e}")
            if more:
                q = fill["qty"] + more["qty"]
                fill = {"qty": q, "avg": (fill["spent"] + more["spent"]) / (fill["spent"] / fill["avg"] + more["spent"] / more["avg"]),
                        "fee": fill["fee"] + more["fee"], "spent": fill["spent"] + more["spent"],
                        "order": f"{fill['order']},{more['order']}"}
            if fill["spent"] < min_sell:
                self.log.event("warn", err=f"{s} 成交金额 {fill['spent']:.2f} 偏小，卖出时可能留下零碎币")
        self.fees += fill["fee"]
        self.pos[s] = {"sym": s, "variant": v.name, "qty": fill["qty"], "entry": fill["avg"],
                       "cost": fill["spent"], "exit": asdict(ex), "peak": fill["avg"], "bars": 0,
                       "step": v.step,
                       "opened": time.time(), "buy_order": fill["order"], "closing": False}
        self.log.event("buy", sym=s, variant=v.name, usdt=round(fill["spent"], 2), px=fill["avg"],
                       stop=f"-{ex.stop:.2%}", target=f"+{ex.target:.2%}" if ex.target else "-")

    def cash(self):
        return self.cfg.budget_usdt + self.realized - sum(p["cost"] for p in self.pos.values())

    def equity(self):
        val = sum(p["qty"] * self.tk.get(s, {}).get("bid", p["entry"]) for s, p in self.pos.items())
        return self.cash() + val

    async def tick_loop(self):
        n = 0
        while True:
            try:
                self.tk = await self.ex.tickers()
                self.feed_ok = True
            except (HotcoinError, OSError, asyncio.TimeoutError) as e:
                self.feed_ok = False
                self.log.event("warn", err=f"行情失败: {e}")
            await self.manage_positions()
            eq = self.equity()
            self.equity_curve.append((round(time.time()), round(eq, 4)))
            await self.guards(eq)
            n += 1
            if self.listeners:
                self.emit({"type": "state", **self.snapshot()})
            if self.halted and not self.pos:
                self.phase = "已停机"
            await asyncio.sleep(5)

    async def manage_positions(self):
        for s, p in list(self.pos.items()):
            if p["closing"]:
                continue
            tk = self.tk.get(s)
            if not tk:
                continue
            px = tk["bid"]
            ex = p["exit"]
            entry = p["entry"]
            p["peak"] = max(p["peak"], tk["last"])
            stop_px = entry * (1 - ex["stop"])
            if ex["trail_start"] and p["peak"] >= entry * (1 + ex["trail_start"]):
                stop_px = max(stop_px, p["peak"] * (1 - ex["trail"]))
            why = None
            if self.flatten_req or self.halted or self.stop_reason:
                why = "清仓"
            elif px <= stop_px:
                why = "移动止盈" if stop_px > entry * (1 - ex["stop"]) else "止损"
            elif ex["target"] and px >= entry * (1 + ex["target"]):
                why = "止盈"
            elif p["bars"] >= ex["max_bars"]:
                why = "超时"
            if why:
                p["closing"] = True
                asyncio.create_task(self.exit_position(s, why))
        self.flatten_req = False

    async def exit_position(self, s, why):
        p = self.pos[s]
        remaining = p["qty"]
        received = fee = 0.0
        sold = 0.0
        dust = False
        for attempt in range(4):
            tk = self.tk.get(s)
            if not tk:
                await asyncio.sleep(3)
                continue
            try:
                fill = await self.broker.sell(s, self.info[s], remaining, tk, attempt)
            except (HotcoinError, OSError, asyncio.TimeoutError) as e:
                self.log.event("sell_fail", sym=s, attempt=attempt, err=str(e))
                await asyncio.sleep(3)
                continue
            if not fill:
                await asyncio.sleep(2)
                continue
            if fill.get("dust"):
                val = fill["qty"] * tk["bid"]
                self.dust[s] = self.dust.get(s, 0) + fill["qty"]
                self.log.event("dust", sym=s, qty=fill["qty"], value=round(val, 3),
                               note="不足交易所最低 15 USDT，无法卖出，留在账户（按市价计入权益）")
                sold += fill["qty"]
                received += val
                remaining = 0
                dust = True
                break
            sold += fill["qty"]
            received += fill["received"]
            fee += fill["fee"]
            remaining = max(0.0, remaining - fill["qty"])
            if remaining * tk["bid"] < max(1.0, self.info[s]["min_notional"] * 0.5):
                remaining = 0
                break
        if remaining > 0 and sold == 0 and not dust:
            p["closing"] = False
            self.log.event("sell_fail", sym=s, err="多次卖出失败，下一轮重试")
            return
        cost_part = p["cost"] if remaining <= 0 else p["cost"] * (sold / p["qty"])
        pnl = received - cost_part
        self.realized += pnl
        self.fees += fee
        rec = {"sym": s, "variant": p["variant"], "why": why, "opened": round(p["opened"]),
               "closed": round(time.time()), "entry": p["entry"],
               "exit": (received + fee) / sold if sold else 0, "cost": round(cost_part, 4),
               "pnl": round(pnl, 4), "ret": round(pnl / cost_part, 5) if cost_part else 0,
               "cum": round(self.realized, 4)}
        self.closed.append(rec)
        if remaining > 0:  # 部分卖出：剩余继续持有
            p["qty"] = remaining
            p["cost"] -= cost_part
            p["closing"] = False
        else:
            del self.pos[s]
        self.log.event("sell", sym=s, variant=p["variant"], why=why, pnl=round(pnl, 3),
                       ret=f"{rec['ret']:+.2%}", total=round(self.realized, 3))

    async def guards(self, eq):
        floor_eq = self.cfg.budget_usdt - self.cfg.max_loss_usdt
        if not self.halted and eq <= floor_eq:
            self.halted = True
            self.stop_reason = f"触发最大亏损（权益 {eq:.2f} ≤ {floor_eq:.2f}）"
            self.log.event("halt", why=self.stop_reason)
        if not self.stop_reason and self.end_at and time.time() >= self.end_at:
            self.stop_reason = "运行时间到"
            self.halted = True
            self.log.event("halt", why=self.stop_reason)

    # ------------------------------------------------------------------ 界面
    def snapshot(self):
        board = []
        for v in self.variants:
            st = v.stats or self.vstats(v.name)
            live_n = sum(1 for t in self.trades[v.name] if t["src"] == "影子")
            board.append({"name": v.name, "family": FAMILY_CN[v.family], "desc": v.desc,
                          "n": st["n"], "win": round(st["win"], 3), "avg": round(st["avg"], 5),
                          "pf": round(st["pf"], 2), "total": round(st["total"], 4),
                          "score": round(st["score"], 5), "recent": round(st["recent"], 5),
                          "shadow_n": live_n, "live": v.name in self.live_set,
                          "open_shadow": sum(1 for (vn, _) in self.shadow if vn == v.name)})
        board.sort(key=lambda x: (x["live"], x["score"]), reverse=True)
        uni = []
        for s in self.universe:
            t = self.tk.get(s, {})
            if not t:
                continue
            uni.append({"sym": s, "last": t["last"], "chg": t["change"], "qvol": t["qvol"],
                        "spread": round((t["ask"] - t["bid"]) / t["last"] * 1e4, 1) if t["last"] else None,
                        "held": s in self.pos})
        positions = []
        for s, p in self.pos.items():
            bid = self.tk.get(s, {}).get("bid", p["entry"])
            positions.append({**{k: p[k] for k in ("sym", "variant", "qty", "entry", "cost", "exit", "peak",
                                                   "bars", "opened", "closing")},
                              "bid": bid, "value": round(p["qty"] * bid, 4),
                              "upnl": round(p["qty"] * bid - p["cost"], 4),
                              "ret": round(bid / p["entry"] - 1, 5) if p["entry"] else 0})
        eq = self.equity()
        return {"now": round(time.time()), "live": self.live, "phase": self.phase,
                "started": round(self.started), "end_at": round(self.end_at) if self.end_at else None,
                "paused": self.paused, "halted": self.halted, "stop_reason": self.stop_reason,
                "feed_ok": self.feed_ok, "equity": round(eq, 4), "realized": round(self.realized, 4),
                "unrealized": round(eq - self.cash() - sum(p["cost"] for p in self.pos.values()), 4),
                "fees": round(self.fees, 4), "budget": self.cfg.budget_usdt,
                "floor": self.cfg.budget_usdt - self.cfg.max_loss_usdt,
                "trades_n": len(self.closed), "wins": sum(1 for c in self.closed if c["pnl"] > 0),
                "board": board, "universe": uni, "positions": positions,
                "closed": self.closed[-200:], "signals": list(self.signals)[:50],
                "equity_curve": list(self.equity_curve)[-3000:], "cfg": self.cfg.public(),
                "live_set": self.live_set}

    def get_bars(self, sym, step=None):
        return self.bars.get((sym, step or min(self.steps)), [])[-300:]

    def control(self, action):
        if action == "pause":
            self.paused = True
        elif action == "resume":
            self.paused = False
        elif action == "flatten":
            self.flatten_req = True
        elif action == "stop":
            self.stop_reason = self.stop_reason or "手动停止"
            self.halted = True
        else:
            return False
        self.log.event("control", action=action)
        return True

    async def run(self):
        self.log.event("start", live=self.live, cfg=self.cfg.public())
        self.phase = "选币中"
        for attempt in range(5):
            try:
                await self.pick_universe()
                break
            except (HotcoinError, OSError, asyncio.TimeoutError) as e:
                self.log.event("warn", err=f"连不上 Hotcoin（第 {attempt + 1} 次）: {e}")
                if attempt == 4:
                    raise SystemExit("无法连接 Hotcoin。国内网络请先设置代理，例如：\n"
                                     "  set HTTPS_PROXY=http://127.0.0.1:7890   (Windows)\n"
                                     "  export HTTPS_PROXY=http://127.0.0.1:7890 (Mac)")
                await asyncio.sleep(5)
        self.phase = "加载 K 线"
        await self.load_history()
        self.phase = "回测中"
        await asyncio.to_thread(self.backtest)
        self.phase = "运行中"
        tick = asyncio.create_task(self.tick_loop())
        bars = asyncio.create_task(self.bar_loop())
        while not (self.halted and not self.pos):
            await asyncio.sleep(2)
        bars.cancel()
        await asyncio.sleep(6)
        tick.cancel()
        self.phase = "已停机"
        self.summary()

    def summary(self):
        n = len(self.closed)
        out = {"结束原因": self.stop_reason, "成交笔数": n,
               "胜率": f"{sum(1 for c in self.closed if c['pnl'] > 0) / n:.0%}" if n else "-",
               "已实现盈亏 USDT": round(self.realized, 3), "手续费 USDT": round(self.fees, 3),
               "期末权益 USDT": round(self.equity(), 3),
               "最终实盘策略": ",".join(self.live_set) or "无"}
        self.log.event("summary", **out)
        print("\n====== 总结 ======")
        for k, v in out.items():
            print(f"{k}: {v}")
        print(f"日志: {self.log.path}")
        if self.live:
            print("提醒：到 Hotcoin 核对一遍余额和挂单。")


# =========================================================================== 离线自检
class FakeHotcoin:
    """模拟交易所：随机游走行情 + 会部分成交/不成交的订单撮合，用来测下单和异常处理。"""

    def __init__(self, n_symbols=12, step=300, seed=3):
        self.rng = random.Random(seed)
        self.step = step
        self.clock_offset_ms = 0
        self.t0 = time.time()
        self.speed = 60.0  # 模拟时间加速倍数
        self.syms = {}
        self.orders = {}
        self.next_id = 1000
        self.bal = {"usdt": {"free": 200.0, "frozen": 0.0}}
        for i in range(n_symbols):
            base = f"sim{i}"
            px = self.rng.uniform(0.5, 50)
            bars = []
            t = (int(time.time()) // step) * step - 520 * step
            for _ in range(520):
                o = px
                drift = self.rng.gauss(0.0004 if i % 3 == 0 else 0, 0.006)
                c = max(0.0001, o * (1 + drift))
                h = max(o, c) * (1 + abs(self.rng.gauss(0, 0.003)))
                l = min(o, c) * (1 - abs(self.rng.gauss(0, 0.003)))
                qv = abs(self.rng.gauss(50000, 20000)) * (4 if abs(drift) > 0.012 else 1)
                bars.append([t, o, h, l, c, qv / c, qv])
                px, t = c, t + step
            self.syms[f"{base}_usdt"] = {"bars": bars, "px": px, "base": base}
            self.bal[base] = {"free": 0.0, "frozen": 0.0}

    async def start(self):
        pass

    async def close(self):
        pass

    async def symbols(self):
        return {s: {"base": d["base"], "quote": "usdt", "price_prec": 6, "amount_prec": 4,
                    "min_amount": 0, "min_notional": 15.0} for s, d in self.syms.items()}

    def _advance(self):
        for d in self.syms.values():
            d["px"] *= 1 + self.rng.gauss(0, 0.0025)

    async def tickers(self):
        self._advance()
        return {s: {"last": d["px"], "bid": d["px"] * 0.9997, "ask": d["px"] * 1.0003, "change": 0,
                    "qvol": 5_000_000, "high": d["px"], "low": d["px"]} for s, d in self.syms.items()}

    async def klines(self, symbol, step=300):
        d = self.syms[symbol]
        b = d["bars"]
        now = time.time()
        while b[-1][0] + step <= now - 2:
            o = b[-1][4]
            c = d["px"]
            b.append([b[-1][0] + step, o, max(o, c) * 1.002, min(o, c) * 0.998, c, 1000, 1000 * c])
        return [list(x) for x in b[-500:]]

    async def balances(self):
        return json.loads(json.dumps(self.bal))

    async def place_limit(self, symbol, side, price, amount):
        oid = self.next_id
        self.next_id += 1
        d = self.syms[symbol]
        fill_ratio = self.rng.choice([1.0, 1.0, 1.0, 0.6, 0.0])
        filled = round(amount * fill_ratio, 4)
        if side == "buy":
            cost = filled * price
            if cost > self.bal["usdt"]["free"]:
                raise HotcoinError("余额不足")
            self.bal["usdt"]["free"] -= cost
            self.bal[d["base"]]["free"] += filled * (1 - 0.002)
            fee = filled * 0.002
        else:
            filled = min(filled, self.bal[d["base"]]["free"])
            self.bal[d["base"]]["free"] -= filled
            self.bal["usdt"]["free"] += filled * price * (1 - 0.002)
            fee = filled * price * 0.002
        self.orders[oid] = {"count": amount, "filled": filled, "price": price, "fee": fee,
                            "status": 3 if filled == amount else 2 if filled > 0 else 1}
        return oid

    async def cancel(self, oid):
        o = self.orders[oid]
        o["status"] = 8 if o["filled"] > 0 else 5

    async def order(self, oid):
        o = self.orders[oid]
        return {"status": o["status"], "filled": o["filled"], "count": o["count"],
                "quote": o["filled"] * o["price"], "fee": o["fee"], "price": o["price"], "raw": {}}


# =========================================================================== 入口
async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--no-dashboard", action="store_true")
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--minutes", type=float, default=None, help="覆盖运行时长（分钟）")
    args = ap.parse_args()
    load_dotenv(HERE / ".env")
    cfg = Config.from_env()
    if args.minutes is not None:
        cfg.run_hours = args.minutes / 60

    if args.selftest:
        cfg.steps = "20,60"         # 20 秒 / 60 秒一根 K 线，加快测试
        cfg.min_trades = 5
        cfg.min_profit_factor = 1.0
        cfg.order_timeout = 3
        if args.minutes is None:
            cfg.run_hours = 3 / 60
        ex = FakeHotcoin(step=20)
        log = Log("selftest")
        broker, live = LiveBroker(cfg, ex, log), True
    else:
        ex = Hotcoin(cfg.access_key, cfg.secret_key, cfg.passphrase)
        if args.live:
            if not (cfg.access_key and cfg.secret_key):
                sys.exit("实盘需要在 .env 里填 ACCESS_KEY 和 SECRET_KEY")
            print(f"实盘模式：本金 {cfg.budget_usdt} USDT，亏到 {cfg.budget_usdt - cfg.max_loss_usdt} USDT 自动停机，"
                  f"运行 {cfg.run_hours or '不限'} 小时。")
            if input("确认开始？输入 YES：").strip() != "YES":
                return
            log = Log("live")
            broker, live = LiveBroker(cfg, ex, log), True
        else:
            log = Log("paper")
            broker, live = PaperBroker(cfg), False
    await ex.start()

    if args.live:  # 启动前检查 Key 是否可用
        try:
            b = await ex.balances()
            usdt = b.get("usdt", {}).get("free", 0)
            print(f"API Key 正常，可用 USDT：{usdt}")
            if usdt < cfg.budget_usdt * 0.5:
                print("警告：可用 USDT 不足本金的一半")
        except HotcoinError as e:
            sys.exit(f"API Key 检查失败：{e}")

    bot = Bot(cfg, ex, broker, log, live)
    dash = None
    if not args.no_dashboard:
        from dashboard import Dashboard
        dash = Dashboard(bot, port=args.port)
        await dash.start()
    try:
        await bot.run()
        if dash:
            bot.emit({"type": "state", **bot.snapshot()})
            print("机器人已停止，看盘界面保留中，按 Ctrl+C 退出。", flush=True)
            await asyncio.Event().wait()
    finally:
        if dash:
            await dash.stop()
        await ex.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n已中断。实盘的话请到 Hotcoin 检查是否还有持仓或挂单。")
