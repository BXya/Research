"""
Pump.fun 执行测试机器人（3 小时）

目标：验证"发现新币 -> 筛选 -> 买入 -> 确认到账 -> 卖出 -> 确认清仓"这条链路能不能跑通，
      不是为了赚钱。默认是模拟盘（paper），加 --live 才会动真钱。

数据源：PumpPortal WebSocket（wss://pumpportal.fun/api/data）
下单：  PumpPortal Local Transaction API（本地签名，私钥不离开你的电脑）
上链：  你自己配置的 Solana RPC

用法：
  python bot.py --selftest          # 用模拟数据离线跑一遍逻辑（几十秒）
  python bot.py                     # 模拟盘，接真实行情，不下单
  python bot.py --live              # 实盘，小额真钱
"""

import argparse
import asyncio
import base64
import json
import os
import random
import sys
import time
from collections import deque, OrderedDict
from dataclasses import dataclass, field, asdict
from pathlib import Path

import aiohttp
import websockets

HERE = Path(__file__).resolve().parent
WS_URL = "wss://pumpportal.fun/api/data"
TRADE_URL = "https://pumpportal.fun/api/trade-local"
TOTAL_SUPPLY = 1_000_000_000  # pump.fun 代币总量固定 10 亿


# ----------------------------------------------------------------------------
# 配置
# ----------------------------------------------------------------------------

def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def env(name, default, cast=str):
    v = os.environ.get(name)
    return default if v is None or v == "" else cast(v)


@dataclass
class Config:
    run_hours: float = 3.0
    # 资金与风控
    buy_sol: float = 0.01             # 每笔买入金额
    max_open: int = 1                 # 同时持仓数
    max_trades: int = 10              # 3 小时内最多买几次
    max_loss_sol: float = 0.1         # 钱包余额比开始时少这么多就停机
    # 下单参数
    slippage_pct: int = 15
    priority_fee_sol: float = 0.0002
    # 筛选条件（起始值，需要靠数据调整）
    max_dev_pct: float = 10.0         # 开发者首次买入占总量上限 %
    watch_seconds: int = 20           # 新币出现后观察多久再决定
    max_watch: int = 30               # 同时观察的新币上限
    min_unique_buyers: int = 5        # 观察期内独立买家（不含开发者）
    min_net_buy_sol: float = 1.0      # 观察期内净买入 SOL
    min_mc_sol: float = 30.0          # 入场时市值区间（单位 SOL）
    max_mc_sol: float = 80.0
    max_pump_before_entry: float = 2.0  # 观察期内已涨超这个倍数就不追
    # 出场
    take_profit_pct: float = 40.0
    stop_loss_pct: float = 25.0
    max_hold_seconds: int = 120
    # 连接
    rpc_url: str = "https://api.mainnet-beta.solana.com"
    private_key: str = ""

    @classmethod
    def from_env(cls) -> "Config":
        c = cls()
        for f in c.__dataclass_fields__.values():
            setattr(c, f.name, env(f.name.upper(), getattr(c, f.name), type(getattr(c, f.name))))
        return c


# ----------------------------------------------------------------------------
# 日志
# ----------------------------------------------------------------------------

class Log:
    def __init__(self, tag: str):
        ts = time.strftime("%Y%m%d-%H%M%S")
        d = HERE / "logs"
        d.mkdir(exist_ok=True)
        self.path = d / f"{tag}-{ts}.jsonl"
        self.f = self.path.open("a", encoding="utf-8")
        self.listeners = []

    def event(self, kind: str, **data):
        rec = {"t": round(time.time(), 3), "kind": kind, **data}
        self.f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self.f.flush()
        for cb in self.listeners:
            cb({"type": "event", **rec})
        short = " ".join(f"{k}={v}" for k, v in data.items() if k not in ("raw",))
        print(f"[{time.strftime('%H:%M:%S')}] {kind:<12} {short}", flush=True)


# ----------------------------------------------------------------------------
# 状态
# ----------------------------------------------------------------------------

@dataclass
class Watch:
    mint: str
    symbol: str
    creator: str
    created_at: float
    mc0: float
    last_mc: float
    buyers: set = field(default_factory=set)
    buy_sol: float = 0.0
    sell_sol: float = 0.0
    dev_sold: bool = False


@dataclass
class Position:
    mint: str
    symbol: str
    opened_at: float
    entry_mc: float
    last_mc: float
    cost_sol: float
    buy_sig: str = ""
    closing: bool = False


@dataclass
class Stats:
    seen: int = 0
    rejected_prefilter: int = 0
    rejected_watch: int = 0
    buy_attempts: int = 0
    buy_ok: int = 0
    buy_fail: int = 0
    sell_attempts: int = 0
    sell_ok: int = 0
    sell_fail: int = 0
    buy_latency: list = field(default_factory=list)
    sell_latency: list = field(default_factory=list)
    paper_pnl_sol: float = 0.0
    start_balance: float | None = None
    end_balance: float | None = None


# ----------------------------------------------------------------------------
# 执行器：模拟盘 / 实盘
# ----------------------------------------------------------------------------

class PaperExecutor:
    """模拟成交：按信号时刻的市值成交，扣掉 pump.fun 约 1%、PumpPortal 0.5%、优先费。"""
    FEE_RATE = 0.015

    def __init__(self, cfg: Config):
        self.cfg = cfg

    async def start(self):
        pass

    async def close(self):
        pass

    async def balance(self):
        return None

    async def buy(self, mint):
        await asyncio.sleep(0.4)  # 模拟上链延迟
        return True, "paper-buy", None

    async def sell(self, mint):
        await asyncio.sleep(0.4)
        return True, "paper-sell", None


class LiveExecutor:
    def __init__(self, cfg: Config):
        from solders.keypair import Keypair  # 延迟导入，selftest 不需要
        if not cfg.private_key:
            sys.exit("实盘需要在 .env 里设置 PRIVATE_KEY（建议用专门的新钱包）")
        self.cfg = cfg
        self.kp = Keypair.from_base58_string(cfg.private_key)
        self.pubkey = str(self.kp.pubkey())
        self.http: aiohttp.ClientSession | None = None

    async def start(self):
        self.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))

    async def close(self):
        if self.http:
            await self.http.close()

    async def rpc(self, method, params):
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        async with self.http.post(self.cfg.rpc_url, json=body) as r:
            data = await r.json(content_type=None)
        if "error" in data:
            raise RuntimeError(f"RPC {method}: {data['error']}")
        return data["result"]

    async def balance(self):
        res = await self.rpc("getBalance", [self.pubkey, {"commitment": "confirmed"}])
        return res["value"] / 1e9

    async def token_balance(self, mint):
        res = await self.rpc("getTokenAccountsByOwner", [
            self.pubkey, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        total = 0.0
        for acc in res["value"]:
            total += float(acc["account"]["data"]["parsed"]["info"]["tokenAmount"]["uiAmount"] or 0)
        return total

    async def _trade(self, action, mint, amount, denominated_in_sol, pool):
        from solders.transaction import VersionedTransaction
        payload = {
            "publicKey": self.pubkey,
            "action": action,
            "mint": mint,
            "amount": amount,
            "denominatedInSol": "true" if denominated_in_sol else "false",
            "slippage": self.cfg.slippage_pct,
            "priorityFee": self.cfg.priority_fee_sol,
            "pool": pool,
        }
        async with self.http.post(TRADE_URL, data=payload) as r:
            content = await r.read()
            if r.status != 200:
                raise RuntimeError(f"trade-local {r.status}: {content[:200]!r}")
        unsigned = VersionedTransaction.from_bytes(content)
        signed = VersionedTransaction(unsigned.message, [self.kp])
        b64 = base64.b64encode(bytes(signed)).decode()
        sig = await self.rpc("sendTransaction", [b64, {
            "encoding": "base64", "skipPreflight": True, "maxRetries": 3}])
        return await self._confirm(sig)

    async def _confirm(self, sig, timeout=45):
        deadline = time.time() + timeout
        while time.time() < deadline:
            res = await self.rpc("getSignatureStatuses", [[sig], {"searchTransactionHistory": False}])
            st = res["value"][0]
            if st:
                if st.get("err"):
                    return False, sig, f"链上失败: {st['err']}"
                if st.get("confirmationStatus") in ("confirmed", "finalized"):
                    return True, sig, None
            await asyncio.sleep(1.0)
        return False, sig, "确认超时"

    async def buy(self, mint):
        try:
            ok, sig, err = await self._trade("buy", mint, self.cfg.buy_sol, True, "pump")
            if ok and await self.token_balance(mint) <= 0:
                return False, sig, "交易确认但钱包里没有代币"
            return ok, sig, err
        except Exception as e:
            return False, "", str(e)

    async def sell(self, mint):
        last_err = None
        for attempt, pool in enumerate(["pump", "auto", "auto"]):
            try:
                ok, sig, err = await self._trade("sell", mint, "100%", False, pool)
                if ok:
                    left = await self.token_balance(mint)
                    if left <= 0:
                        return True, sig, None
                    err = f"卖出后仍剩 {left}"
                last_err = err
            except Exception as e:
                last_err = str(e)
            await asyncio.sleep(1.5 * (attempt + 1))
        return False, "", last_err


# ----------------------------------------------------------------------------
# 行情源：真实 / 模拟
# ----------------------------------------------------------------------------

class PumpPortalFeed:
    def __init__(self):
        self.ws = None

    async def __aenter__(self):
        self.ws = await websockets.connect(WS_URL, ping_interval=20, max_size=2**22)
        await self.ws.send(json.dumps({"method": "subscribeNewToken"}))
        return self

    async def __aexit__(self, *a):
        await self.ws.close()

    async def subscribe(self, mint):
        await self.ws.send(json.dumps({"method": "subscribeTokenTrade", "keys": [mint]}))

    async def unsubscribe(self, mint):
        await self.ws.send(json.dumps({"method": "unsubscribeTokenTrade", "keys": [mint]}))

    async def messages(self):
        async for raw in self.ws:
            try:
                yield json.loads(raw)
            except json.JSONDecodeError:
                continue


class SimFeed:
    """离线自检用：随机生成新币和成交，覆盖止盈、止损、超时、开发者砸盘等情况。"""

    def __init__(self, seconds=60):
        self.seconds = seconds
        self.subs = set()
        self.tokens = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        pass

    async def subscribe(self, mint):
        self.subs.add(mint)

    async def unsubscribe(self, mint):
        self.subs.discard(mint)

    async def messages(self):
        rng = random.Random(7)
        end = time.time() + self.seconds
        n = 0
        while time.time() < end:
            await asyncio.sleep(0.05)
            if rng.random() < 0.08:
                n += 1
                mint = f"SIM{n:04d}pump"
                creator = f"dev{n}"
                mc = rng.uniform(28, 32)
                self.tokens[mint] = {"mc": mc, "creator": creator,
                                     "drift": rng.choice([0.03, 0.01, -0.02, 0.0])}
                yield {"txType": "create", "mint": mint, "symbol": f"S{n}", "name": f"Sim {n}",
                       "traderPublicKey": creator, "marketCapSol": mc,
                       "initialBuy": rng.uniform(0, 0.15) * TOTAL_SUPPLY, "pool": "pump"}
            for mint in list(self.subs):
                tk = self.tokens.get(mint)
                if not tk or rng.random() > 0.5:
                    continue
                buy = rng.random() < 0.5 + tk["drift"] * 5
                sol = rng.uniform(0.1, 1.2)
                tk["mc"] *= (1 + (0.02 if buy else -0.02) * sol + tk["drift"])
                trader = tk["creator"] if rng.random() < 0.02 else f"w{rng.randint(1, 400)}"
                yield {"txType": "buy" if buy else "sell", "mint": mint, "solAmount": sol,
                       "traderPublicKey": trader, "marketCapSol": tk["mc"]}


# ----------------------------------------------------------------------------
# 主逻辑
# ----------------------------------------------------------------------------

class Bot:
    def __init__(self, cfg, feed, ex, log, live):
        self.cfg, self.feed, self.ex, self.log, self.live = cfg, feed, ex, log, live
        self.watch: dict[str, Watch] = {}
        self.pos: dict[str, Position] = {}
        self.stats = Stats()
        self.stop_reason = None
        self.tasks = set()
        self.started_at = time.time()
        self.end_at = self.started_at + cfg.run_hours * 3600
        # 看盘界面用的状态
        self.rows: "OrderedDict[str, dict]" = OrderedDict()   # 新币雷达
        self.ticks: dict[str, deque] = {}                    # 每个币的成交（画 K 线）
        self.closed: list[dict] = []                         # 已平仓记录
        self.balance = None
        self.paused = False
        self.flatten_req = False
        self.listeners = []
        self.feed_ok = False
        self.msg_count = 0

    def emit(self, msg):
        for cb in self.listeners:
            cb(msg)

    def set_row(self, mint, **kw):
        r = self.rows.get(mint)
        if r:
            r.update(kw)

    def add_row(self, m, status, reason=""):
        mint = m["mint"]
        self.rows[mint] = {
            "mint": mint, "symbol": m.get("symbol", ""), "name": m.get("name", ""),
            "created": round(time.time(), 2), "mc0": float(m.get("marketCapSol") or 0),
            "mc": float(m.get("marketCapSol") or 0),
            "dev_pct": round(100 * float(m.get("initialBuy") or 0) / TOTAL_SUPPLY, 2),
            "buyers": 0, "net_sol": 0.0, "trades": 0, "status": status, "reason": reason,
        }
        while len(self.rows) > 200:
            old, _ = self.rows.popitem(last=False)
            if old not in self.pos and old not in self.watch:
                self.ticks.pop(old, None)

    def spawn(self, coro):
        t = asyncio.create_task(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)

    # ---- 事件处理 ----
    async def on_create(self, m):
        self.stats.seen += 1
        mint = m["mint"]
        dev_pct = 100 * float(m.get("initialBuy") or 0) / TOTAL_SUPPLY
        reason = None
        if m.get("pool", "pump") != "pump":
            reason = "非 pump 池"
        elif not (m.get("symbol") or "").strip():
            reason = "无代号"
        elif dev_pct > self.cfg.max_dev_pct:
            reason = f"开发者持仓 {dev_pct:.1f}%"
        elif len(self.watch) >= self.cfg.max_watch:
            reason = "观察名单已满"
        elif self.stop_reason or self.paused or self.stats.buy_attempts >= self.cfg.max_trades:
            reason = "暂停开仓" if self.paused else "不再开新仓"
        if reason:
            self.stats.rejected_prefilter += 1
            self.add_row(m, "预筛淘汰", reason)
            return
        self.add_row(m, "观察中")
        self.ticks[mint] = deque(maxlen=5000)
        mc = float(m.get("marketCapSol") or 0)
        self.watch[mint] = Watch(mint, m.get("symbol", ""), m.get("traderPublicKey", ""),
                                 time.time(), mc, mc)
        await self.feed.subscribe(mint)

    async def on_trade(self, m):
        mint = m.get("mint")
        mc = float(m.get("marketCapSol") or 0)
        sol = float(m.get("solAmount") or 0)
        tk = self.ticks.get(mint)
        if tk is not None and mc:
            t = round(time.time(), 3)
            tk.append((t, mc, m["txType"], sol))
            self.emit({"type": "tick", "mint": mint, "t": t, "mc": mc, "side": m["txType"], "sol": sol})
        r = self.rows.get(mint)
        if r and mc:
            r["mc"] = mc
            r["trades"] += 1
        w = self.watch.get(mint)
        if w:
            w.last_mc = mc or w.last_mc
            sol = float(m.get("solAmount") or 0)
            trader = m.get("traderPublicKey", "")
            if m["txType"] == "buy":
                w.buy_sol += sol
                if trader != w.creator:
                    w.buyers.add(trader)
            else:
                w.sell_sol += sol
                if trader == w.creator:
                    w.dev_sold = True
            self.set_row(mint, buyers=len(w.buyers), net_sol=round(w.buy_sol - w.sell_sol, 3))
        p = self.pos.get(mint)
        if p and mc:
            p.last_mc = mc

    # ---- 定时检查 ----
    async def evaluate_watch(self):
        now = time.time()
        for mint, w in list(self.watch.items()):
            if now - w.created_at < self.cfg.watch_seconds:
                continue
            del self.watch[mint]
            net = w.buy_sol - w.sell_sol
            pump = w.last_mc / w.mc0 if w.mc0 else 0
            reason = None
            if w.dev_sold:
                reason = "开发者已卖"
            elif len(w.buyers) < self.cfg.min_unique_buyers:
                reason = f"买家 {len(w.buyers)}"
            elif net < self.cfg.min_net_buy_sol:
                reason = f"净买入 {net:.2f}"
            elif not (self.cfg.min_mc_sol <= w.last_mc <= self.cfg.max_mc_sol):
                reason = f"市值 {w.last_mc:.1f}"
            elif pump > self.cfg.max_pump_before_entry:
                reason = f"已涨 {pump:.1f}x"
            elif self.stop_reason or self.paused or len(self.pos) >= self.cfg.max_open \
                    or self.stats.buy_attempts >= self.cfg.max_trades:
                reason = "暂停开仓" if self.paused else "仓位/次数已满"
            if reason:
                self.stats.rejected_watch += 1
                self.set_row(mint, status="淘汰", reason=reason)
                await self.feed.unsubscribe(mint)
                continue
            self.set_row(mint, status="买入中", reason="")
            self.log.event("signal", mint=mint, sym=w.symbol, buyers=len(w.buyers),
                           net_sol=round(net, 2), mc=round(w.last_mc, 1))
            self.stats.buy_attempts += 1
            self.pos[mint] = Position(mint, w.symbol, now, w.last_mc, w.last_mc, self.cfg.buy_sol)
            self.spawn(self.open_position(mint))

    async def open_position(self, mint):
        p = self.pos[mint]
        t0 = time.time()
        ok, sig, err = await self.ex.buy(mint)
        dt = round(time.time() - t0, 2)
        if ok:
            self.stats.buy_ok += 1
            self.stats.buy_latency.append(dt)
            p.buy_sig, p.opened_at = sig, time.time()
            p.entry_mc = p.last_mc  # 以确认时最新市值为准（实盘近似）
            self.set_row(mint, status="持仓")
            self.log.event("buy_ok", mint=mint, sym=p.symbol, latency=dt, mc=round(p.entry_mc, 1), sig=sig)
        else:
            self.stats.buy_fail += 1
            self.set_row(mint, status="买入失败", reason=str(err)[:40])
            self.log.event("buy_fail", mint=mint, sym=p.symbol, latency=dt, err=err, sig=sig)
            del self.pos[mint]
            await self.feed.unsubscribe(mint)

    async def check_exits(self, force=False):
        now = time.time()
        for mint, p in list(self.pos.items()):
            if p.closing or not p.buy_sig:
                continue
            chg = 100 * (p.last_mc / p.entry_mc - 1) if p.entry_mc else 0
            why = None
            if force or self.flatten_req:
                why = "手动清仓" if self.flatten_req else "到时清仓"
            elif chg >= self.cfg.take_profit_pct:
                why = "止盈"
            elif chg <= -self.cfg.stop_loss_pct:
                why = "止损"
            elif now - p.opened_at >= self.cfg.max_hold_seconds:
                why = "超时"
            if why:
                p.closing = True
                self.set_row(mint, status="卖出中")
                self.spawn(self.close_position(mint, why, chg))
        self.flatten_req = False

    async def close_position(self, mint, why, chg):
        p = self.pos[mint]
        self.stats.sell_attempts += 1
        t0 = time.time()
        ok, sig, err = await self.ex.sell(mint)
        dt = round(time.time() - t0, 2)
        if ok:
            self.stats.sell_ok += 1
            self.stats.sell_latency.append(dt)
            mult = p.last_mc / p.entry_mc if p.entry_mc else 0
            fee = PaperExecutor.FEE_RATE * 2 + 2 * self.cfg.priority_fee_sol / p.cost_sol
            paper = p.cost_sol * (mult * (1 - fee) - 1)
            self.stats.paper_pnl_sol += paper
            self.closed.append({
                "mint": mint, "symbol": p.symbol, "opened": round(p.opened_at, 2),
                "closed": round(time.time(), 2), "entry_mc": round(p.entry_mc, 3),
                "exit_mc": round(p.last_mc, 3), "chg": round(chg, 2), "pnl": round(paper, 6),
                "why": why, "buy_sig": p.buy_sig, "sell_sig": sig, "cost": p.cost_sol,
                "cum": round(self.stats.paper_pnl_sol, 6)})
            self.set_row(mint, status="已平仓", reason=f"{why} {chg:+.0f}%")
            self.log.event("sell_ok", mint=mint, sym=p.symbol, why=why, chg=f"{chg:+.1f}%",
                           est_pnl=round(paper, 5), latency=dt, held=round(time.time() - p.opened_at),
                           sig=sig)
            del self.pos[mint]
            await self.feed.unsubscribe(mint)
        else:
            self.stats.sell_fail += 1
            self.set_row(mint, status="持仓", reason="卖出失败，重试中")
            self.log.event("sell_fail", mint=mint, sym=p.symbol, why=why, err=err)
            p.closing = False  # 下一轮再试

    async def guard(self):
        """停机条件：时间到、亏损超限。"""
        if not self.stop_reason and time.time() >= self.end_at:
            self.stop_reason = "测试时间到"
        if self.live and not self.stop_reason and self.stats.start_balance is not None:
            try:
                bal = await self.ex.balance()
                self.balance = bal
                if bal < self.stats.start_balance - self.cfg.max_loss_sol:
                    self.stop_reason = f"亏损超限（余额 {bal:.4f}）"
            except Exception as e:
                self.log.event("warn", err=f"查余额失败 {e}")
        if not self.stop_reason and self.stats.buy_attempts >= self.cfg.max_trades \
                and not self.pos and not self.watch:
            self.stop_reason = "交易次数用完"

    async def ticker(self):
        n = 0
        while True:
            await asyncio.sleep(1)
            n += 1
            await self.evaluate_watch()
            await self.check_exits(force=bool(self.stop_reason))
            if self.listeners:
                self.emit({"type": "state", **self.snapshot()})
            if n % 15 == 0:
                await self.guard()
            if n % 300 == 0:
                s = self.stats
                self.log.event("status", seen=s.seen, buys=f"{s.buy_ok}/{s.buy_attempts}",
                               sells=f"{s.sell_ok}/{s.sell_attempts}", open=len(self.pos),
                               watching=len(self.watch), left_min=round((self.end_at - time.time()) / 60))
            if self.stop_reason and not self.pos:
                return

    async def run(self):
        await self.ex.start()
        try:
            self.stats.start_balance = self.balance = await self.ex.balance()
            self.log.event("start", live=self.live, balance=self.stats.start_balance,
                           cfg={k: v for k, v in asdict(self.cfg).items() if k != "private_key"})
            tick = asyncio.create_task(self.ticker())
            while not tick.done():
                try:
                    async with self.feed:
                        self.feed_ok = True
                        for mint in list(self.watch) + list(self.pos):  # 重连后补订阅
                            await self.feed.subscribe(mint)
                        async for m in self.feed.messages():
                            if tick.done():
                                break
                            self.msg_count += 1
                            if "mint" not in m or "txType" not in m:
                                continue
                            if m["txType"] == "create":
                                await self.on_create(m)
                            elif m["txType"] in ("buy", "sell"):
                                await self.on_trade(m)
                except (OSError, websockets.WebSocketException) as e:
                    self.feed_ok = False
                    self.log.event("reconnect", err=str(e)[:120])
                    await asyncio.sleep(3)
                    continue
                if isinstance(self.feed, SimFeed):
                    break
            if not tick.done():  # 自检行情结束：强制清仓
                self.stop_reason = self.stop_reason or "行情源结束"
                await asyncio.wait_for(tick, timeout=180)
            if self.tasks:
                await asyncio.gather(*self.tasks, return_exceptions=True)
            self.stats.end_balance = await self.ex.balance()
        finally:
            await self.ex.close()
        self.summary()

    # ---- 看盘界面接口 ----
    def snapshot(self):
        s = self.stats
        avg = lambda xs: round(sum(xs) / len(xs), 2) if xs else None
        now = time.time()
        positions = []
        for p in self.pos.values():
            chg = 100 * (p.last_mc / p.entry_mc - 1) if p.entry_mc and p.buy_sig else 0
            positions.append({
                "mint": p.mint, "symbol": p.symbol, "entry_mc": round(p.entry_mc, 3),
                "mc": round(p.last_mc, 3), "chg": round(chg, 2), "cost": p.cost_sol,
                "held": round(now - p.opened_at) if p.buy_sig else 0,
                "opened": round(p.opened_at, 2), "state": "卖出中" if p.closing else
                ("持仓" if p.buy_sig else "买入中"),
                "est_value": round(p.cost_sol * (1 + chg / 100), 5)})
        return {
            "now": round(now, 2), "live": self.live, "started": round(self.started_at),
            "end_at": round(self.end_at), "paused": self.paused, "stop_reason": self.stop_reason,
            "feed_ok": self.feed_ok, "msgs": self.msg_count,
            "balance": self.balance, "start_balance": s.start_balance,
            "stats": {"seen": s.seen, "rej_pre": s.rejected_prefilter, "rej_watch": s.rejected_watch,
                      "watching": len(self.watch), "buy_attempts": s.buy_attempts, "buy_ok": s.buy_ok,
                      "buy_fail": s.buy_fail, "sell_attempts": s.sell_attempts, "sell_ok": s.sell_ok,
                      "sell_fail": s.sell_fail, "buy_lat": avg(s.buy_latency),
                      "sell_lat": avg(s.sell_latency), "pnl": round(s.paper_pnl_sol, 6),
                      "wins": sum(1 for c in self.closed if c["pnl"] > 0)},
            "cfg": {k: v for k, v in asdict(self.cfg).items() if k not in ("private_key", "rpc_url")},
            "rows": list(reversed(self.rows.values()))[:120],
            "positions": positions,
            "closed": self.closed[-200:],
        }

    def get_ticks(self, mint):
        return list(self.ticks.get(mint, []))

    def control(self, action):
        if action == "pause":
            self.paused = True
        elif action == "resume":
            self.paused = False
        elif action == "flatten":
            self.flatten_req = True
        elif action == "stop":
            self.stop_reason = self.stop_reason or "手动停止"
        else:
            return False
        self.log.event("control", action=action)
        return True

    def summary(self):
        s = self.stats
        avg = lambda xs: round(sum(xs) / len(xs), 2) if xs else None
        out = {
            "结束原因": self.stop_reason,
            "看到新币": s.seen,
            "预筛淘汰": s.rejected_prefilter,
            "观察淘汰": s.rejected_watch,
            "买入 成功/尝试": f"{s.buy_ok}/{s.buy_attempts}",
            "卖出 成功/尝试": f"{s.sell_ok}/{s.sell_attempts}",
            "买入平均确认秒数": avg(s.buy_latency),
            "卖出平均确认秒数": avg(s.sell_latency),
            "按市值估算盈亏 SOL": round(s.paper_pnl_sol, 5),
            "未平仓": [p.mint for p in self.pos.values()],
        }
        if self.live and s.start_balance is not None and s.end_balance is not None:
            out["钱包余额变化 SOL（真实，含所有费用）"] = round(s.end_balance - s.start_balance, 5)
        self.log.event("summary", **out)
        print("\n====== 测试总结 ======")
        for k, v in out.items():
            print(f"{k}: {v}")
        print(f"详细日志: {self.log.path}")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="实盘（动真钱）")
    ap.add_argument("--selftest", action="store_true", help="离线模拟数据自检")
    ap.add_argument("--selftest-seconds", type=int, default=45)
    ap.add_argument("--no-dashboard", action="store_true", help="不启动看盘界面")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()

    load_dotenv(HERE / ".env")
    cfg = Config.from_env()

    if args.selftest:
        cfg.run_hours, cfg.watch_seconds, cfg.max_hold_seconds = 1, 3, 8
        cfg.max_trades, cfg.max_open, cfg.min_net_buy_sol = 6, 2, 0.5
        feed, ex, log, live = SimFeed(seconds=args.selftest_seconds), PaperExecutor(cfg), Log("selftest"), False
    elif args.live:
        ex = LiveExecutor(cfg)
        print(f"实盘模式  钱包 {ex.pubkey}  每笔 {cfg.buy_sol} SOL  最多 {cfg.max_trades} 笔  "
              f"亏损上限 {cfg.max_loss_sol} SOL  时长 {cfg.run_hours} 小时")
        if input("确认开始？输入 YES：").strip() != "YES":
            return
        feed, log, live = PumpPortalFeed(), Log("live"), True
    else:
        feed, ex, log, live = PumpPortalFeed(), PaperExecutor(cfg), Log("paper"), False

    bot = Bot(cfg, feed, ex, log, live)
    dash = None
    if not args.no_dashboard:
        from dashboard import Dashboard
        dash = Dashboard(bot, port=args.port)
        await dash.start()
    try:
        await bot.run()
        if dash:
            bot.emit({"type": "state", **bot.snapshot()})
            print("测试已结束，看盘界面保留中，按 Ctrl+C 退出。", flush=True)
            await asyncio.Event().wait()
    finally:
        if dash:
            await dash.stop()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n已手动中断。若是实盘，请检查钱包里是否还有未卖出的代币。")
