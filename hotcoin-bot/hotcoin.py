"""Hotcoin 现货 REST 接口（签名 v2，HmacSHA256 + Base64）。

依据：
- 官方文档 https://hotcoinex.github.io/en/spot/introduction.html
- 官方示例 https://github.com/hotcoinexchange/openapi/blob/master/ApiDemo.py
  POST 参数放在表单里，签名串为  METHOD\\nhost\\npath\\nsorted_urlencoded_params
"""

import asyncio
import base64
import hashlib
import hmac
import time
import urllib.parse
from datetime import datetime, timezone

import aiohttp

HOST = "api.hotcoinfin.com"
BASE = f"https://{HOST}"


class HotcoinError(Exception):
    pass


def sign(method: str, path: str, params: dict, secret: str) -> str:
    query = urllib.parse.urlencode(sorted((k, str(v)) for k, v in params.items()))
    payload = "\n".join([method.upper(), HOST, path, query]).encode()
    return base64.b64encode(hmac.new(secret.encode(), payload, hashlib.sha256).digest()).decode()


class RateLimiter:
    def __init__(self, per_sec: float):
        self.gap = 1.0 / per_sec
        self.next = 0.0
        self.lock = asyncio.Lock()

    async def wait(self):
        async with self.lock:
            now = time.monotonic()
            if now < self.next:
                await asyncio.sleep(self.next - now)
            self.next = max(now, self.next) + self.gap


class Hotcoin:
    def __init__(self, access_key: str = "", secret_key: str = "", passphrase: str = ""):
        self.ak, self.sk, self.passphrase = access_key, secret_key, passphrase
        self.http: aiohttp.ClientSession | None = None
        self.clock_offset_ms = 0
        self.public_rl = RateLimiter(8)
        self.private_rl = RateLimiter(6)

    async def start(self):
        # trust_env=True：自动使用 HTTPS_PROXY / HTTP_PROXY 环境变量（国内一般需要代理）
        self.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15),
                                          headers={"lang": "zh_CN"}, trust_env=True)

    async def close(self):
        if self.http:
            await self.http.close()

    # ------------------------------------------------------------------ 基础
    def _ts(self) -> str:
        t = time.time() + self.clock_offset_ms / 1000
        return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    def _sync_clock(self, server_ms):
        try:
            server_ms = int(server_ms)
            if server_ms > 10**12:  # 毫秒
                self.clock_offset_ms = server_ms - int(time.time() * 1000)
        except (TypeError, ValueError):
            pass

    async def _public(self, path, params=None):
        await self.public_rl.wait()
        async with self.http.get(BASE + path, params=params) as r:
            if r.status in (418, 429):
                raise HotcoinError(f"限流 HTTP {r.status}")
            data = await r.json(content_type=None)
        if "time" in data:
            self._sync_clock(data["time"])
        if ("code" in data and str(data["code"]) != "200") or data.get("status") == "error":
            raise HotcoinError(f"{path}: {str(data)[:200]}")
        return data

    async def _private(self, method, path, params=None):
        if not (self.ak and self.sk):
            raise HotcoinError("缺少 API Key")
        await self.private_rl.wait()
        p = {"AccessKeyId": self.ak, "SignatureMethod": "HmacSHA256",
             "SignatureVersion": "2", "Timestamp": self._ts()}
        p.update({k: v for k, v in (params or {}).items() if v is not None})
        p["Signature"] = sign(method, path, p, self.sk)
        headers = {"XH-PASSPHRASE": self.passphrase} if self.passphrase else None
        if method == "GET":
            req = self.http.get(BASE + path, params=p, headers=headers)
        else:
            req = self.http.post(BASE + path, data=p, headers=headers)
        async with req as r:
            if r.status in (418, 429):
                raise HotcoinError(f"限流 HTTP {r.status}")
            text = await r.text()
        try:
            import json
            data = json.loads(text)
        except ValueError:
            raise HotcoinError(f"{path} 非 JSON 响应: {text[:200]}")
        if "time" in data:
            self._sync_clock(data["time"])
        if str(data.get("code")) != "200":
            raise HotcoinError(f"{path}: code={data.get('code')} msg={data.get('msg')}")
        return data.get("data")

    # ------------------------------------------------------------------ 公开
    async def symbols(self) -> dict:
        d = await self._public("/v1/common/symbols")
        out = {}
        for s in d["data"]:
            if s.get("state") not in ("enable", "online"):
                continue
            out[s["symbol"]] = {
                "base": s["baseCurrency"], "quote": s["quoteCurrency"],
                "price_prec": int(s.get("pricePrecision") or 8),
                "amount_prec": int(s.get("amountPrecision") or 4),
                "min_amount": float(s.get("minOrderCount") or 0),
                "min_notional": float(s.get("minOrderAmount") or 0),
            }
        return out

    async def tickers(self) -> dict:
        d = await self._public("/v1/market/ticker")
        out = {}
        for t in d.get("ticker", []):
            try:
                last = float(t["last"])
                out[t["symbol"]] = {
                    "last": last, "bid": float(t.get("buy") or last), "ask": float(t.get("sell") or last),
                    "change": float(t.get("change") or 0),
                    "qvol": float(t.get("amount") or 0) or float(t.get("vol") or 0) * last,
                    "high": float(t.get("high") or last), "low": float(t.get("low") or last),
                }
            except (KeyError, ValueError, TypeError):
                continue
        return out

    async def klines(self, symbol: str, step: int = 300) -> list:
        """返回 [[t_sec, o, h, l, c, vol, quote_vol], ...]，按时间升序。"""
        d = await self._public("/v1/ticker", {"symbol": symbol, "step": step})
        bars = []
        for k in d.get("data") or []:
            try:
                bars.append([int(k[0]) // 1000, float(k[1]), float(k[2]), float(k[3]), float(k[4]),
                             float(k[5]), float(k[6]) if len(k) > 6 else float(k[5]) * float(k[4])])
            except (ValueError, TypeError, IndexError):
                continue
        bars.sort(key=lambda b: b[0])
        return bars

    # ------------------------------------------------------------------ 私有
    async def balances(self) -> dict:
        """{币种(小写): {"free": 可用, "frozen": 冻结}}"""
        d = await self._private("GET", "/v1/balance")
        out = {}
        for w in (d or {}).get("wallet", []):
            sym = (w.get("shortName") or w.get("symbol") or "").lower()
            free = float(w.get("total") or 0)      # 文档：total = Available
            frozen = float(w.get("frozen") or 0)
            out[sym] = {"free": free, "frozen": frozen}
        return out

    async def place_limit(self, symbol, side, price, amount) -> int:
        d = await self._private("POST", "/v1/order/place", {
            "symbol": symbol, "type": side, "tradePrice": price, "tradeAmount": amount, "matchType": 0})
        return int(d["ID"])

    async def cancel(self, order_id):
        await self._private("POST", "/v1/order/cancel", {"id": order_id})

    async def order(self, order_id) -> dict:
        d = await self._private("GET", "/v1/order/detailById", {"id": order_id})
        count = float(d.get("count") or 0)
        left = float(d.get("leftcount") or 0)
        return {
            "status": int(d.get("statusCode") or 0),  # 1未成交 2部分 3全部 4撤单中 5已撤 8部分成交后撤单
            "filled": max(0.0, count - left), "count": count,
            "quote": float(d.get("successamount") or 0),
            "fee": float(d.get("fees") or 0), "price": float(d.get("price") or 0),
            "raw": d,
        }
