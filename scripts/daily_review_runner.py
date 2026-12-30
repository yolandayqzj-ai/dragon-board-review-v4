#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
龙头打板盘后复盘终端 · V4.1 全自动云端/本地双用引擎（零依赖 · 零东方财富）

V4.1 核心修复与升级：
1. 同花顺三池补全 field / order_field / order_type 参数，并修复翻页提前截断 Bug：
   - 完整提取 high_days（连板/几天几板）、首次/最后封板时间、open_num（破板数）、
     order_amount（封单资金）、amount（成交额）、turnover_rate（换手率）、
     currency_value（流通市值）、reason_type（所属板块/概念）、reason_info（涨停原因）、
     limit_up_type（一字板/T字板/换手板）。
   - 分页改用 total / count + code 去重控制，不再因为单页条数小于请求 limit 而漏抓后续股票。
   - 若某次同花顺接口拒绝 field 参数，自动回退为无 field 请求，保证容错。
2. 彻底修复龙虎榜游资抓取（原 V4.0 新浪 ggtj 实为统计页而非当日明细）：
   - 主源：同花顺每日全量龙虎榜明细页 (data.10jqka.com.cn/ifmarket/lhbggxq/report/{YYYY-MM-DD}/)
   - 备源1：同花顺龙虎榜主页内嵌明细 (data.10jqka.com.cn/market/longhu/)
   - 备源2：新浪每日龙虎榜列表页识别上榜标记，不漏上榜提醒
   - 精准隔离买入前五与卖出前五表格，并提取席位成交金额（万元）。
3. 修复跨日补跑（如次日早盘 9:00 抓昨日收盘）时的盘口污染：
   - 仅当腾讯实时行情日期 == 复盘日期时，才用腾讯实时盘口覆盖封单资金与涨跌幅；
   - 跨日补跑时保留同花顺历史收盘封单/换手/流值，并用腾讯日K线公开接口
     (web.ifzq.gtimg.cn/appstock/app/fqkline/get) 精准补齐昨日连板断板股在该交易日的真实收盘涨跌幅。
4. 增强央国企识别：
   - 将“网络连续失败熔断”与“页面未解析出表格”分离，不再因为 3 只股票缺字段而跳过其余全部股票；
   - 同时兼容 <td> 和 <th> 表格结构，并保留 data/soe_registry.csv 校准底表与增量缓存。
"""
import os
import re
import csv
import sys
import ssl
import gzip
import zlib
import json
import time
import shutil
import datetime
import argparse
import subprocess
import urllib.request
import urllib.error
from decimal import Decimal, ROUND_HALF_UP

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(SCRIPT_DIR) if os.path.basename(SCRIPT_DIR) == "scripts" else SCRIPT_DIR
DATA_DIR = os.path.join(ROOT_DIR, "data")
ARCHIVE_DIR = os.path.join(DATA_DIR, "archive")
OUTPUT_DIR = os.path.join(ROOT_DIR, "output")

SOE_REGISTRY_CSV = os.path.join(DATA_DIR, "soe_registry.csv")
SOE_CACHE_JSON = os.path.join(DATA_DIR, "soe_cache.json")
YOUZI_SEATS_JSON = os.path.join(DATA_DIR, "youzi_seats.json")
OVERRIDES_JSON = os.path.join(DATA_DIR, "manual_overrides.json")
DAILY_JSON = os.path.join(DATA_DIR, "daily_data.json")
ARCHIVE_INDEX_JSON = os.path.join(ARCHIVE_DIR, "index.json")
INDEX_HTML_PATH = os.path.join(ROOT_DIR, "index.html")

THS_FULL_FIELDS = "199112,10,9001,330323,330324,330325,9002,330329,133971,133970,1968584,3475914,9003,9004"

SOE_NAME_KEYWORDS = [
    "中国", "中铁", "中交", "中船", "中航", "中核", "中粮", "中煤", "中铝",
    "中石油", "中石化", "中海油", "电科", "航天", "航发", "兵器", "国投", "国电",
    "华能", "华电", "大唐", "国家", "保利", "五矿", "国药", "中化", "中建材",
]
SOE_NAME_EXCLUDE = {"中国宝安"}

SOE_SCORE_MAP = {
    "北京央企": 12,
    "京属央企": 10,
    "非京央企": 8,
    "央企": 8,
    "地方国企": 5,
    "国企": 5,
}

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

HOST_CHANNEL_CACHE = {}
USED_CHANNELS = set()


# ================= 1. 多通道防 SSL EOF 网络层 =================
def _extract_host(url):
    m = re.match(r"https?://([^/]+)", url)
    return m.group(1).lower() if m else ""


def _build_headers(url, extra_headers=None):
    host = _extract_host(url)
    headers = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Connection": "close",
    }
    if "xuangubao.cn" in host:
        headers["Referer"] = "https://xuangubao.cn/"
        headers["Origin"] = "https://xuangubao.cn"
    elif "10jqka.com.cn" in host:
        headers["Referer"] = "https://data.10jqka.com.cn/datacenterph/limitup/limtupInfo.html"
        headers["Origin"] = "https://data.10jqka.com.cn"
        headers["Accept"] = "application/json, text/html, text/javascript, */*; q=0.01"
    elif "sina.com.cn" in host:
        headers["Referer"] = "https://finance.sina.com.cn/"
        headers["Accept"] = "text/html,application/xhtml+xml,application/json,*/*;q=0.8"
    elif "gtimg.cn" in host:
        headers["Referer"] = "https://gu.qq.com/"
    if extra_headers:
        headers.update(extra_headers)
    return headers


def _make_ssl_context(force_tls12=False):
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    op_ignore = getattr(ssl, "OP_IGNORE_UNEXPECTED_EOF", 0)
    if op_ignore:
        ctx.options |= op_ignore
    if force_tls12:
        if hasattr(ssl, "TLSVersion"):
            try:
                ctx.maximum_version = ssl.TLSVersion.TLSv1_2
            except Exception:
                pass
        try:
            ctx.set_ciphers("DEFAULT@SECLEVEL=1")
        except Exception:
            pass
    return ctx


def _maybe_decompress(raw, content_encoding):
    ce = (content_encoding or "").lower()
    if "gzip" in ce or raw[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(raw)
        except Exception:
            pass
    if "deflate" in ce:
        try:
            return zlib.decompress(raw)
        except Exception:
            try:
                return zlib.decompress(raw, -zlib.MAX_WBITS)
            except Exception:
                pass
    return raw


def _find_curl_bin():
    if os.name == "nt":
        win_curl = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "curl.exe")
        if os.path.exists(win_curl):
            return win_curl
        return shutil.which("curl.exe")
    return shutil.which("curl")


CURL_BIN = _find_curl_bin()


def _urllib_fetch(url, headers, timeout, use_proxy=False, force_tls12=False):
    handlers = []
    if not use_proxy:
        handlers.append(urllib.request.ProxyHandler({}))
    if url.startswith("https://"):
        handlers.append(urllib.request.HTTPSHandler(context=_make_ssl_context(force_tls12=force_tls12)))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers=headers)
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read()
        return _maybe_decompress(raw, resp.headers.get("Content-Encoding", ""))


def _curl_fetch(url, headers, timeout, use_proxy=False):
    if not CURL_BIN:
        raise RuntimeError("系统未找到 curl")
    cmd = [
        CURL_BIN, "-sS", "-L", "--compressed", "--http1.1",
        "--connect-timeout", str(max(3, min(8, timeout))),
        "--max-time", str(timeout),
    ]
    if os.name == "nt":
        cmd.append("--ssl-no-revoke")
    if not use_proxy:
        cmd.extend(["--noproxy", "*"])
    for k, v in headers.items():
        if k.lower() == "connection":
            continue
        cmd.extend(["-H", f"{k}: {v}"])
    cmd.append(url)
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout + 4)
    if proc.returncode != 0:
        err_msg = proc.stderr.decode("utf-8", errors="ignore").strip() or f"curl退出码 {proc.returncode}"
        raise RuntimeError(err_msg)
    if not proc.stdout:
        raise RuntimeError("curl 返回空内容")
    return proc.stdout


def _decode_bytes(raw, encoding="utf-8"):
    if encoding == "auto":
        # 先看 HTML meta charset 或尝试 utf-8，失败则 gbk/gb18030
        head = raw[:1024].decode("ascii", errors="ignore").lower()
        if "gbk" in head or "gb2312" in head or "gb18030" in head:
            return raw.decode("gb18030", errors="ignore")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("gb18030", errors="ignore")
    if encoding.lower() in ("gbk", "gb2312"):
        return raw.decode("gb18030", errors="ignore")
    return raw.decode(encoding, errors="ignore")


def smart_http_get(url, encoding="utf-8", timeout=8, extra_headers=None, fast_mode=False, allow_http_fallback=False):
    host = _extract_host(url)
    headers = _build_headers(url, extra_headers)

    channels = [
        ("urllib-direct", lambda u: _urllib_fetch(u, headers, timeout, use_proxy=False, force_tls12=False)),
        ("urllib-direct-tls12", lambda u: _urllib_fetch(u, headers, timeout, use_proxy=False, force_tls12=True)),
        ("urllib-proxy", lambda u: _urllib_fetch(u, headers, timeout, use_proxy=True, force_tls12=False)),
        ("urllib-proxy-tls12", lambda u: _urllib_fetch(u, headers, timeout, use_proxy=True, force_tls12=True)),
    ]
    if CURL_BIN:
        channels.append(("curl-direct", lambda u: _curl_fetch(u, headers, timeout, use_proxy=False)))
        channels.append(("curl-proxy", lambda u: _curl_fetch(u, headers, timeout, use_proxy=True)))

    cached_ch = HOST_CHANNEL_CACHE.get(host)
    if cached_ch:
        channels.sort(key=lambda x: 0 if x[0] == cached_ch else 1)
        if fast_mode:
            channels = channels[:2]
    elif fast_mode:
        channels = channels[:2]

    errors = []
    for ch_name, fn in channels:
        try:
            raw = fn(url)
            HOST_CHANNEL_CACHE[host] = ch_name
            USED_CHANNELS.add(ch_name)
            return _decode_bytes(raw, encoding), ch_name
        except Exception as e:
            errors.append(f"{ch_name}: {str(e)[:85]}")

    if allow_http_fallback and url.startswith("https://"):
        http_url = "http://" + url[len("https://"):]
        for ch_name, fn in [
            ("http-direct", lambda u: _urllib_fetch(u, headers, timeout, use_proxy=False)),
            ("http-proxy", lambda u: _urllib_fetch(u, headers, timeout, use_proxy=True)),
        ]:
            try:
                raw = fn(http_url)
                USED_CHANNELS.add(ch_name)
                return _decode_bytes(raw, encoding), ch_name
            except Exception as e:
                errors.append(f"{ch_name}: {str(e)[:85]}")

    raise RuntimeError(" | ".join(errors[:4]))


# ================= 2. 时间、代码与解析工具 =================
def beijing_now():
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))


def get_default_date():
    now = beijing_now()
    if now.weekday() == 5:
        now -= datetime.timedelta(days=1)
    elif now.weekday() == 6:
        now -= datetime.timedelta(days=2)
    return now.strftime("%Y%m%d")


def yyyymmdd_to_iso(d):
    s = re.sub(r"\D", "", str(d or ""))
    if len(s) == 8:
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return str(d or "")


def format_any_time(val):
    if val is None or val == "" or val == 0:
        return "--:--"
    s = str(val).strip()
    if ":" in s:
        m = re.search(r"(\d{1,2}:\d{2})", s)
        return m.group(1).zfill(5) if m else "--:--"
    try:
        n = int(float(s))
        if n <= 0:
            return "--:--"
        if n > 10**11:
            n = n // 1000
        if n > 10**8:
            tz_bj = datetime.timezone(datetime.timedelta(hours=8))
            return datetime.datetime.fromtimestamp(n, tz=tz_bj).strftime("%H:%M")
        digits = str(n).zfill(6)
        return f"{digits[:2]}:{digits[2:4]}"
    except Exception:
        return "--:--"


def ts_to_yyyymmdd(val):
    if not val:
        return ""
    try:
        n = int(float(val))
        if n > 10**11:
            n = n // 1000
        if n > 10**8:
            tz_bj = datetime.timezone(datetime.timedelta(hours=8))
            return datetime.datetime.fromtimestamp(n, tz=tz_bj).strftime("%Y%m%d")
    except Exception:
        pass
    return ""


def to_tx_symbol(code):
    c = str(code).strip()
    if c.startswith("920"):
        return f"bj{c}"
    if c.startswith(("6", "9")):
        return f"sh{c}"
    if c.startswith(("0", "3")):
        return f"sz{c}"
    return f"bj{c}"


def round_half_up_2(num):
    return float(Decimal(str(num)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def calc_limit_prices(code, name, prev_close):
    if prev_close <= 0:
        return 0.0, 0.0
    if "ST" in name.upper() and not code.startswith(("300", "301", "688", "689", "4", "8", "920")):
        ratio = 0.05
    elif code.startswith(("4", "8", "920")):
        ratio = 0.30
    elif code.startswith(("300", "301", "688", "689")):
        ratio = 0.20
    else:
        ratio = 0.10
    return round_half_up_2(prev_close * (1 + ratio)), round_half_up_2(prev_close * (1 - ratio))


def parse_boards_from_text(text):
    """解析 '首板' / '3连板' / '3天3板' / '5天4板' / '2板' / '4' 等格式"""
    if text is None or text == "":
        return 1
    s = str(text).strip()
    if not s or "首板" in s:
        return 1
    if s.isdigit():
        return max(1, int(s))
    m = re.search(r"(\d+)\s*连板", s)
    if m:
        return max(1, int(m.group(1)))
    m2 = re.search(r"(\d+)\s*天\s*(\d+)\s*板", s)
    if m2:
        return max(1, int(m2.group(2)))
    m3 = re.search(r"(\d+)\s*板", s)
    if m3:
        return max(1, int(m3.group(1)))
    return 1


def safe_float(val, default=0.0):
    try:
        if val is None or val == "":
            return default
        return float(val)
    except Exception:
        return default


def safe_int(val, default=0):
    try:
        if val is None or val == "":
            return default
        return int(float(val))
    except Exception:
        return default


def load_json_file(path, default):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return default


# ================= 3. 腾讯财经公开行情、指数与历史日K补齐 =================
def fetch_market_indices_tencent():
    sym_map = [
        ("sh000001", "上证指数"),
        ("sz399001", "深证成指"),
        ("sz399006", "创业板指"),
        ("bj899050", "北证50"),
    ]
    url = "https://qt.gtimg.cn/q=" + ",".join(s for s, _ in sym_map)
    indices = []
    latest_date = ""
    try:
        text, _ = smart_http_get(url, encoding="gbk", timeout=8, allow_http_fallback=True)
        raw_map = {}
        for line in text.strip().split(";"):
            if '="' not in line:
                continue
            head, body = line.split('="', 1)
            sym = head.replace("v_", "").strip()
            parts = body.rstrip('"').split("~")
            if len(parts) >= 35:
                raw_map[sym] = parts
        for sym, label in sym_map:
            p = raw_map.get(sym)
            if not p:
                continue
            dt_str = p[30].strip() if len(p) > 30 else ""
            if len(dt_str) >= 8 and dt_str[:8].isdigit() and dt_str[:8] > latest_date:
                latest_date = dt_str[:8]
            indices.append({
                "symbol": sym,
                "name": label,
                "price": round(safe_float(p[3]), 2),
                "pct_chg": round(safe_float(p[32]), 2),
                "amount_yi": round(safe_float(p[37]) / 10000.0, 1) if len(p) > 37 else 0.0,
            })
    except Exception as e:
        print(f"  [提示] 腾讯大盘指数获取异常: {e}")
    return indices, latest_date


def fetch_indices_hist(indices, target_date_iso):
    """
    跨日补跑时用腾讯日K线还原目标交易日的指数收盘价与涨跌幅。
    （V4.1 原实现跨日直接清空 indices，导致页面顶部指数条空白）
    """
    out = []
    for item in indices or []:
        sym = item.get("symbol") or ""
        if not sym:
            out.append(item)
            continue
        row = dict(item)
        row["price"] = None
        row["pct_chg"] = None
        row["amount_yi"] = 0.0
        try:
            url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,,,12,qfq"
            text, _ = smart_http_get(url, encoding="utf-8", timeout=8, fast_mode=True, allow_http_fallback=True)
            payload = json.loads(text)
            stock_obj = (payload.get("data") or {}).get(sym) or {}
            bars = stock_obj.get("qfqday") or stock_obj.get("day") or []
            for idx, bar in enumerate(bars):
                if len(bar) >= 3 and str(bar[0])[:10] == target_date_iso and idx >= 1:
                    close_px = safe_float(bar[2])
                    prev_px = safe_float(bars[idx - 1][2])
                    if close_px > 0:
                        row["price"] = round(close_px, 2)
                        if prev_px > 0:
                            row["pct_chg"] = round((close_px - prev_px) / prev_px * 100.0, 2)
                        row["amount_yi"] = 0.0
                        break
        except Exception:
            pass
        out.append(row)
    return out


_SECTOR_CACHE = {}


def fetch_sector_ths(code):
    """同花顺 F10 申万行业（稳定可用），返回二级行业名，失败返回空串"""
    c = str(code or "").strip()[:6]
    if not c:
        return ""
    if c in _SECTOR_CACHE and _SECTOR_CACHE[c]:
        return _SECTOR_CACHE[c]
    sector = ""
    try:
        url = f"https://basic.10jqka.com.cn/{c}/company.html"
        text, _ = smart_http_get(url, encoding="gbk", timeout=8, allow_http_fallback=True)
        m = re.search(r"所属申万行业：</strong>\s*<span>([^<]+)</span>", text)
        if m:
            raw = m.group(1).strip()
            parts = [x.strip() for x in re.split(r"[—\-–]", raw) if x.strip()]
            sector = parts[-1] if parts else raw
    except Exception:
        sector = ""
    if sector:
        _SECTOR_CACHE[c] = sector
    return sector


def fill_missing_sectors(rows, bad_values=("其他", "", "待核对")):
    """为缺失板块的个股补申万行业，返回补全条数"""
    filled = 0
    for x in rows:
        if str(x.get("sector") or "") in bad_values:
            sec = fetch_sector_ths(x.get("code"))
            if sec:
                x["sector"] = sec
                filled += 1
            time.sleep(0.03)
    return filled


def fetch_tencent_quotes(codes):
    """批量调用腾讯财经公开行情 (qt.gtimg.cn)，单批 60 只"""
    result = {}
    quote_date = ""
    unique_codes = list(dict.fromkeys([str(c).strip() for c in codes if str(c).strip()]))
    batch_size = 60

    for i in range(0, len(unique_codes), batch_size):
        batch = unique_codes[i:i + batch_size]
        query = ",".join(to_tx_symbol(c) for c in batch)
        url = f"https://qt.gtimg.cn/q={query}"
        try:
            text, _ = smart_http_get(url, encoding="gbk", timeout=10, allow_http_fallback=True)
            for line in text.strip().split(";"):
                if '="' not in line:
                    continue
                parts = line.split('="', 1)[1].rstrip('"').split("~")
                if len(parts) < 39:
                    continue
                name = parts[1].strip()
                code = parts[2].strip()
                price = safe_float(parts[3])
                prev_close = safe_float(parts[4])
                bid1_price = safe_float(parts[9])
                bid1_vol = safe_float(parts[10])  # 手
                dt_str = parts[30].strip() if len(parts) > 30 else ""
                if len(dt_str) >= 8 and dt_str[:8].isdigit() and dt_str[:8] > quote_date:
                    quote_date = dt_str[:8]
                pct_chg = round(safe_float(parts[32]), 2)
                high = safe_float(parts[33])
                low = safe_float(parts[34])
                amount_wan = safe_float(parts[37]) if len(parts) > 37 else 0.0
                amount_yi = round(amount_wan / 10000.0, 2)
                turnover = round(safe_float(parts[38]), 2) if len(parts) > 38 else 0.0
                float_cap_yi = round(safe_float(parts[44]), 2) if len(parts) > 44 else 0.0
                lu_price = safe_float(parts[47]) if len(parts) > 47 else 0.0
                ld_price = safe_float(parts[48]) if len(parts) > 48 else 0.0
                if lu_price <= 0 and prev_close > 0:
                    lu_price, ld_price = calc_limit_prices(code, name, prev_close)

                seal_price = bid1_price if bid1_price > 0 else price
                seal_yi = round((bid1_vol * 100 * seal_price) / 1e8, 2) if bid1_vol > 0 else 0.0
                seal_ratio = round(seal_yi / amount_yi * 100, 1) if (seal_yi > 0 and amount_yi > 0) else 0.0

                result[code] = {
                    "name": name,
                    "price": price,
                    "prev_close": prev_close,
                    "high": high,
                    "low": low,
                    "pct_chg": pct_chg,
                    "amount_yi": amount_yi,
                    "turnover": turnover,
                    "float_cap_yi": float_cap_yi,
                    "limit_up": lu_price,
                    "limit_down": ld_price,
                    "seal_yi": seal_yi,
                    "seal_ratio": seal_ratio,
                }
        except Exception as e:
            print(f"  [提示] 腾讯行情批次请求异常: {e}")
    return result, quote_date


def fetch_tencent_hist_pct(code, target_date_iso):
    """
    跨日补跑（例如次日早盘跑昨日收盘）时，用腾讯日K线公开接口获取该股在 target_date_iso 当日的真实收盘涨跌幅。
    """
    sym = to_tx_symbol(code)
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,,,10,qfq"
    try:
        text, _ = smart_http_get(url, encoding="utf-8", timeout=6, fast_mode=True, allow_http_fallback=True)
        payload = json.loads(text)
        stock_obj = (payload.get("data") or {}).get(sym) or {}
        bars = stock_obj.get("qfqday") or stock_obj.get("day") or []
        for idx, bar in enumerate(bars):
            if len(bar) >= 3 and str(bar[0])[:10] == target_date_iso and idx >= 1:
                close_px = safe_float(bar[2])
                prev_px = safe_float(bars[idx - 1][2])
                if prev_px > 0 and close_px > 0:
                    return round((close_px - prev_px) / prev_px * 100.0, 2)
    except Exception:
        pass
    return None


# ================= 4. 三级股池获取引擎（全程避开东方财富） =================
def _extract_xgb_sector_reason(item):
    reason_obj = item.get("surge_reason") or {}
    plates = reason_obj.get("related_plates") or []
    sector = "其他"
    if isinstance(plates, list) and plates:
        pn = plates[0].get("plate_name")
        if pn:
            sector = str(pn).strip()
    reason_txt = str(reason_obj.get("stock_reason") or "").strip()
    return sector, reason_txt


def _fetch_xgb_single(pool_name, explicit_date=""):
    url = f"https://flash-api.xuangubao.cn/api/pool/detail?pool_name={pool_name}"
    if explicit_date:
        url += f"&date={yyyymmdd_to_iso(explicit_date)}"
    text, ch = smart_http_get(url, encoding="utf-8", timeout=8)
    if not text.lstrip().startswith("{"):
        raise RuntimeError(f"选股宝返回非JSON（可能被WAF拦截）: {text[:60]}")
    payload = json.loads(text)
    if payload.get("code") not in (20000, 0, None) and payload.get("data") is None:
        raise RuntimeError(f"选股宝接口异常 code={payload.get('code')} msg={payload.get('message')}")
    return payload.get("data") or [], ch


def load_pools_from_xgb(explicit_date=""):
    zt_raw, ch = _fetch_xgb_single("limit_up", explicit_date)
    if not zt_raw:
        return None, f"选股宝返回空涨停池（通道: {ch}）"

    zb_raw, dt_raw, prev_raw = [], [], []
    zb_ok, dt_ok = True, True
    for sub_name, target in [("limit_up_broken", zb_raw), ("limit_down", dt_raw), ("yesterday_limit_up", prev_raw)]:
        try:
            sub_rows, _ = _fetch_xgb_single(sub_name, explicit_date)
            target.extend(sub_rows)
        except Exception as sub_err:
            print(f"  [提示] 选股宝子池({sub_name})暂未获取: {sub_err}")
            if sub_name == "limit_up_broken":
                zb_ok = False
            if sub_name == "limit_down":
                dt_ok = False

    inferred_date = ""
    zt_list = []
    today_boards_map = {}
    for x in zt_raw:
        code = str(x.get("symbol", "")).split(".")[0].strip()
        if not code:
            continue
        boards = safe_int(x.get("limit_up_days"), 1) or 1
        today_boards_map[code] = boards
        d_cand = ts_to_yyyymmdd(x.get("first_limit_up") or x.get("last_limit_up"))
        if d_cand and d_cand > inferred_date:
            inferred_date = d_cand
        sec, reason_txt = _extract_xgb_sector_reason(x)
        m_days = safe_int(x.get("m_days_n_boards_days"))
        m_boards = safe_int(x.get("m_days_n_boards_boards"))
        board_text = f"{m_days}天{m_boards}板" if (m_days > m_boards >= 2) else f"{boards}板"
        turnover = round(safe_float(x.get("turnover_ratio")) * 100, 2) if safe_float(x.get("turnover_ratio")) <= 1 else round(safe_float(x.get("turnover_ratio")), 2)
        fcap = safe_float(x.get("non_restricted_capital"), 0.0)
        zt_list.append({
            "code": code,
            "name": str(x.get("stock_chi_name", "")).strip(),
            "boards": boards,
            "board_text": board_text,
            "limit_up_type": "",
            "first_time": format_any_time(x.get("first_limit_up")),
            "last_time": format_any_time(x.get("last_limit_up")),
            "breaks": safe_int(x.get("break_limit_up_times"), 0),
            "sector": sec,
            "reason": reason_txt,
            "seal_yi": 0.0,
            "seal_ratio": 0.0,
            "turnover": turnover,
            "float_cap_yi": round(fcap / 1e8, 2) if fcap > 1e5 else round(fcap, 2),
            "pct_chg": round(safe_float(x.get("change_percent")) * 100, 2),
        })

    zb_list = []
    for x in zb_raw:
        sec, _ = _extract_xgb_sector_reason(x)
        zb_list.append({
            "code": str(x.get("symbol", "")).split(".")[0].strip(),
            "name": str(x.get("stock_chi_name", "")).strip(),
            "sector": sec,
            "pct_chg": round(safe_float(x.get("change_percent")) * 100, 2),
        })

    dt_list = [{
        "code": str(x.get("symbol", "")).split(".")[0].strip(),
        "name": str(x.get("stock_chi_name", "")).strip(),
        "pct_chg": round(safe_float(x.get("change_percent")) * 100, 2),
    } for x in dt_raw]

    prev_list = []
    for x in prev_raw:
        code = str(x.get("symbol", "")).split(".")[0].strip()
        if not code:
            continue
        sec, _ = _extract_xgb_sector_reason(x)
        prev_lb = safe_int(x.get("yesterday_limit_up_days"), 0)
        if prev_lb <= 0:
            if code in today_boards_map and today_boards_map[code] >= 2:
                prev_lb = today_boards_map[code] - 1
            else:
                prev_lb = safe_int(x.get("limit_up_days"), 1) or 1
        prev_list.append({
            "code": code,
            "name": str(x.get("stock_chi_name", "")).strip(),
            "prev_lb": prev_lb,
            "sector": sec,
            "pct_chg": round(safe_float(x.get("change_percent")) * 100, 2),
        })

    return {
        "source_name": "选股宝",
        "channel": ch,
        "partial": False,
        "zb_ok": zb_ok,
        "dt_ok": dt_ok,
        "data_date": explicit_date or inferred_date,
        "zt": zt_list,
        "zb": zb_list,
        "dt": dt_list,
        "prev": prev_list,
    }, ""


def _fetch_ths_pool_all(endpoint, date_str, use_fields=True):
    """
    同花顺公开股池分页抓取（V4.1 修复：补全 field 参数 + 修复服务端限页导致提前截断）。
    """
    all_rows = []
    seen_codes = set()
    used_ch = ""
    req_limit = 100

    for page in range(1, 16):
        qs = f"page={page}&limit={req_limit}&filter=HS,GEM2STAR&date={date_str}"
        if use_fields:
            qs += f"&field={THS_FULL_FIELDS}"
            if endpoint == "limit_up_pool":
                qs += "&order_field=330324&order_type=0"
        url = f"https://data.10jqka.com.cn/dataapi/limit_up/{endpoint}?{qs}"
        text, ch = smart_http_get(url, encoding="utf-8", timeout=8)
        used_ch = ch
        if not text.lstrip().startswith("{"):
            raise RuntimeError(f"同花顺返回非JSON: {text[:60]}")
        payload = json.loads(text)
        if payload.get("status_code") != 0:
            if use_fields and page == 1:
                # 若同花顺某子接口拒绝 field，自动降级为无 field 重试
                return _fetch_ths_pool_all(endpoint, date_str, use_fields=False)
            raise RuntimeError(f"同花顺 status_code={payload.get('status_code')} msg={payload.get('status_msg', '')}")

        data_obj = payload.get("data") or {}
        info = data_obj.get("info") or []
        if not info:
            break

        new_added = 0
        for row in info:
            c = str(row.get("code", "")).strip()[:6]
            if c and c not in seen_codes:
                seen_codes.add(c)
                all_rows.append(row)
                new_added += 1

        if new_added == 0:
            break

        page_obj = data_obj.get("page") or {}
        total_items = safe_int(page_obj.get("total") or data_obj.get("total"), 0)
        total_pages = safe_int(page_obj.get("count"), 0)
        server_limit = safe_int(page_obj.get("limit"), 0)

        if total_items > 0 and len(all_rows) >= total_items:
            break
        if total_pages > 0 and page >= total_pages:
            break
        if total_items == 0 and total_pages == 0 and len(info) < (server_limit or req_limit):
            break

    return all_rows, used_ch


def _find_prev_trade_date_ths(curr_date_str):
    dt = datetime.datetime.strptime(curr_date_str, "%Y%m%d")
    for _ in range(12):
        dt -= datetime.timedelta(days=1)
        if dt.weekday() >= 5:
            continue
        cand = dt.strftime("%Y%m%d")
        try:
            rows, _ = _fetch_ths_pool_all("limit_up_pool", cand, use_fields=True)
            if rows:
                return cand, rows
        except Exception:
            continue
    return "", []


def _extract_ths_boards(r):
    """兼容同花顺 high_days / continue_num / limit_up_days 多种字段"""
    raw_hd = str(r.get("high_days") or "").strip()
    if raw_hd:
        b = parse_boards_from_text(raw_hd)
        return b, raw_hd
    cnum = safe_int(r.get("continue_num") or r.get("limit_up_days") or r.get("high_days_value"), 0)
    if cnum >= 1:
        return cnum, ("首板" if cnum == 1 else f"{cnum}连板")
    return 1, "首板"


def _extract_ths_sector(r):
    raw_reason = str(r.get("reason_type") or "").strip()
    if raw_reason:
        sec = re.split(r"[+、,/|；;]", raw_reason)[0].strip()
        if sec:
            return sec, raw_reason
    return "其他", ""


def load_pools_from_ths(target_date):
    active_date = target_date
    zt_raw, ch = _fetch_ths_pool_all("limit_up_pool", active_date, use_fields=True)
    if not zt_raw:
        dt = datetime.datetime.strptime(target_date, "%Y%m%d")
        for _ in range(7):
            dt -= datetime.timedelta(days=1)
            if dt.weekday() >= 5:
                continue
            cand = dt.strftime("%Y%m%d")
            zt_raw, ch = _fetch_ths_pool_all("limit_up_pool", cand, use_fields=True)
            if zt_raw:
                active_date = cand
                break
    if not zt_raw:
        return None, f"同花顺涨停池为空（通道: {ch}）"

    zb_raw, dt_raw, prev_raw = [], [], []
    zb_ok, dt_ok = True, True
    try:
        zb_raw, _ = _fetch_ths_pool_all("open_limit_pool", active_date, use_fields=True)
    except Exception as sub_err:
        print(f"  [提示] 同花顺炸板池暂未获取: {sub_err}")
        zb_ok = False
    try:
        dt_raw, _ = _fetch_ths_pool_all("lower_limit_pool", active_date, use_fields=True)
    except Exception as sub_err:
        print(f"  [提示] 同花顺跌停池暂未获取: {sub_err}")
        dt_ok = False
    prev_date = ""
    try:
        prev_date, prev_raw = _find_prev_trade_date_ths(active_date)
    except Exception as sub_err:
        print(f"  [提示] 同花顺昨日涨停池暂未获取: {sub_err}")

    zt_list = []
    for r in zt_raw:
        code = str(r.get("code", "")).strip()[:6]
        if not code:
            continue
        boards, board_text = _extract_ths_boards(r)
        sector, raw_reason = _extract_ths_sector(r)
        reason_detail = str(r.get("reason_info") or raw_reason or "").strip()
        order_amt = safe_float(r.get("order_amount"), 0.0)
        seal_yi = round(order_amt / 1e8, 2) if order_amt > 0 else 0.0
        fcap_yuan = safe_float(r.get("currency_value"), 0.0)
        fcap_yi = round(fcap_yuan / 1e8, 2) if fcap_yuan > 1e5 else round(fcap_yuan, 2)
        turnover = round(safe_float(r.get("turnover_rate"), 0.0), 2)
        # 同花顺 field 接口不返回 amount（成交额），改用 换手率×流通市值 估算
        amt_yuan = safe_float(r.get("amount"), 0.0)
        if amt_yuan <= 0 and fcap_yuan > 0 and turnover > 0:
            amt_yuan = fcap_yuan * turnover / 100.0
        amt_yi = round(amt_yuan / 1e8, 2) if amt_yuan > 0 else 0.0
        seal_ratio = round(seal_yi / amt_yi * 100, 1) if (seal_yi > 0 and amt_yi > 0) else 0.0
        if seal_ratio > 100.0:
            seal_ratio = 100.0
        zt_list.append({
            "code": code,
            "name": str(r.get("name", "")).strip(),
            "boards": boards,
            "board_text": board_text,
            "limit_up_type": str(r.get("limit_up_type") or "").strip(),
            "first_time": format_any_time(r.get("first_limit_up_time")),
            "last_time": format_any_time(r.get("last_limit_up_time")),
            "breaks": safe_int(r.get("open_num"), 0),
            "sector": sector,
            "reason": reason_detail[:120],
            "seal_yi": seal_yi,
            "seal_ratio": seal_ratio,
            "turnover": turnover,
            "float_cap_yi": fcap_yi,
            "pct_chg": round(safe_float(r.get("change_rate"), 0.0), 2),
        })

    zb_list = []
    for r in zb_raw:
        code = str(r.get("code", "")).strip()[:6]
        if not code:
            continue
        sec, _ = _extract_ths_sector(r)
        zb_list.append({
            "code": code,
            "name": str(r.get("name", "")).strip(),
            "sector": sec,
            "pct_chg": round(safe_float(r.get("change_rate"), 0.0), 2),
        })

    dt_list = []
    for r in dt_raw:
        code = str(r.get("code", "")).strip()[:6]
        if not code:
            continue
        dt_list.append({
            "code": code,
            "name": str(r.get("name", "")).strip(),
            "pct_chg": round(safe_float(r.get("change_rate"), -10.0), 2),
        })

    prev_list = []
    for r in prev_raw:
        code = str(r.get("code", "")).strip()[:6]
        if not code:
            continue
        prev_lb, _ = _extract_ths_boards(r)
        sec, _ = _extract_ths_sector(r)
        prev_list.append({
            "code": code,
            "name": str(r.get("name", "")).strip(),
            "prev_lb": prev_lb,
            "sector": sec,
            "pct_chg": None,  # 后续按真实 active_date 收盘价精准补齐
        })

    lb_ge2 = sum(1 for x in zt_list if x["boards"] >= 2)
    prev_ge2 = sum(1 for x in prev_list if x["prev_lb"] >= 2)
    print(f"  -> 同花顺明细解析: 当日连板(≥2板) {lb_ge2} 只 | 昨日({prev_date or '--'})连板(≥2板) {prev_ge2} 只")

    return {
        "source_name": "同花顺涨停池",
        "channel": ch,
        "partial": False,
        "zb_ok": zb_ok,
        "dt_ok": dt_ok,
        "data_date": active_date,
        "zt": zt_list,
        "zb": zb_list,
        "dt": dt_list,
        "prev": prev_list,
    }, ""


def _fetch_sina_rank(asc=0, pages=3, num=100):
    rows = []
    used_ch = ""
    for p in range(1, pages + 1):
        url = (
            "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
            f"Market_Center.getHQNodeData?page={p}&num={num}&sort=changepercent&asc={asc}&node=hs_a&symbol=&_s_r_a=page"
        )
        text, ch = smart_http_get(url, encoding="gbk", timeout=10, allow_http_fallback=True)
        used_ch = ch
        data = json.loads(text)
        if not isinstance(data, list) or not data:
            break
        rows.extend(data)
        if len(data) < num:
            break
    return rows, used_ch


def load_pools_from_sina_tencent():
    gainers, ch = _fetch_sina_rank(asc=0, pages=3, num=100)
    losers, _ = _fetch_sina_rank(asc=1, pages=2, num=100)
    if not gainers:
        return None, "新浪行情榜返回为空"

    cand_codes = [str(r.get("code", "")).strip() for r in gainers + losers if str(r.get("code", "")).strip().isdigit()]
    quotes, q_date = fetch_tencent_quotes(cand_codes)
    if not quotes:
        return None, "腾讯行情未返回有效数据"

    zt_list, zb_list, dt_list = [], [], []
    seen = set()
    for code, q in quotes.items():
        if code in seen or q["price"] <= 0:
            continue
        seen.add(code)
        lu, ld = q["limit_up"], q["limit_down"]
        if lu > 0 and abs(q["price"] - lu) <= 0.005:
            zt_list.append({
                "code": code,
                "name": q["name"],
                "boards": 1,
                "board_text": "板数待核",
                "limit_up_type": "",
                "first_time": "--:--",
                "last_time": "--:--",
                "breaks": 0,
                "sector": "待核对",
                "reason": "兜底行情模式，仅确认收盘涨停",
                "seal_yi": q["seal_yi"],
                "seal_ratio": q["seal_ratio"],
                "turnover": q["turnover"],
                "float_cap_yi": q["float_cap_yi"],
                "pct_chg": q["pct_chg"],
            })
        elif lu > 0 and q["high"] > 0 and abs(q["high"] - lu) <= 0.005 and q["price"] < lu - 0.005:
            zb_list.append({"code": code, "name": q["name"], "sector": "待核对", "pct_chg": q["pct_chg"]})
        elif ld > 0 and abs(q["price"] - ld) <= 0.005:
            dt_list.append({"code": code, "name": q["name"], "pct_chg": q["pct_chg"]})

    if not zt_list:
        return None, "兜底行情扫描未识别到涨停股"

    return {
        "source_name": "新浪榜+腾讯行情(兜底)",
        "channel": ch,
        "partial": True,
        "zb_ok": True,
        "dt_ok": True,
        "data_date": q_date,
        "zt": zt_list,
        "zb": zb_list,
        "dt": dt_list,
        "prev": [],
    }, ""


def fetch_all_pools(target_date, explicit_date=""):
    errors = []
    print("[1/4] 尝试主源：选股宝公开股池...")
    try:
        res, err = load_pools_from_xgb(explicit_date=explicit_date)
        if res:
            print(f"  -> 成功（通道: {res['channel']} | 涨停 {len(res['zt'])} / 炸板 {len(res['zb'])} / 跌停 {len(res['dt'])} / 昨涨停 {len(res['prev'])}）")
            return res, errors
        errors.append(f"选股宝: {err}")
        print(f"  [跳过] {err}")
    except Exception as e:
        errors.append(f"选股宝: {e}")
        print(f"  [跳过] 选股宝失败: {e}")

    print("[2/4] 自动切换备源1：同花顺公开涨停池...")
    try:
        res, err = load_pools_from_ths(target_date=target_date)
        if res:
            print(f"  -> 成功（通道: {res['channel']} | 日期: {res['data_date']} | 涨停 {len(res['zt'])} / 炸板 {len(res['zb'])} / 跌停 {len(res['dt'])} / 昨涨停 {len(res['prev'])}）")
            return res, errors
        errors.append(f"同花顺: {err}")
        print(f"  [跳过] {err}")
    except Exception as e:
        errors.append(f"同花顺: {e}")
        print(f"  [跳过] 同花顺失败: {e}")

    print("[3/4] 自动切换备源2：新浪行情榜 + 腾讯财经兜底...")
    try:
        res, err = load_pools_from_sina_tencent()
        if res:
            print(f"  -> 成功（通道: {res['channel']} | 兜底实时涨跌停模式）")
            return res, errors
        errors.append(f"新浪+腾讯兜底: {err}")
        print(f"  [跳过] {err}")
    except Exception as e:
        errors.append(f"新浪+腾讯兜底: {e}")
        print(f"  [跳过] 新浪+腾讯兜底失败: {e}")

    return None, errors


# ================= 5. 龙虎榜全量游资席位解析（同花顺主源 + 新浪上榜备源） =================
def _strip_tags(html_frag):
    txt = re.sub(r"<[^>]+>", " ", html_frag)
    return re.sub(r"\s+", " ", txt).strip()


def load_youzi_rules():
    cfg = load_json_file(YOUZI_SEATS_JSON, {})
    seats = cfg.get("seats") or []
    if seats:
        return seats
    return [
        {"alias": "安贞门", "role": "neg", "score": -15, "style": "做空扣分预警", "keywords": ["安贞门"]},
        {"alias": "三哥", "role": "neg", "score": -12, "style": "三板出货扣分预警", "keywords": ["三板哥", "东川路", "联储证券宁波", "华源证券深圳", "天风证券江阴", "招商证券深圳建安路", "信达证券温州瓯江路"]},
        {"alias": "彩田路", "role": "pos", "score": 8, "style": "科技主线猛攻", "keywords": ["彩田路"]},
        {"alias": "桑田路", "role": "pos", "score": 8, "style": "老牌一线打板", "keywords": ["桑田路"]},
        {"alias": "野哥", "role": "pos", "score": 6, "style": "短线打板标注", "keywords": ["溧阳路", "野哥"]},
    ]


def _extract_seats_from_block(block_html, seat_rules):
    """从单个股票的龙虎榜 HTML 块中隔离解析买入/卖出前5表格并匹配游资规则"""
    cleaned = re.sub(r"<(script|style)[^>]*>[\s\S]*?</\1>", "", block_html, flags=re.IGNORECASE)
    buy_rows, sell_rows = [], []

    # 匹配同花顺/新浪通用“买入金额最大的前5名”与“卖出金额最大的前5名”表格
    for m in re.finditer(r"(买入|卖出)(?:金额最大的)?前\s*5\s*名([\s\S]*?)</table\s*>", cleaned, flags=re.IGNORECASE):
        side = "买" if m.group(1) == "买入" else "卖"
        tbl_html = m.group(2)
        for tr in re.findall(r"<tr[^>]*>([\s\S]*?)</tr>", tbl_html, flags=re.IGNORECASE):
            tds = [_strip_tags(td) for td in re.findall(r"<td[^>]*>([\s\S]*?)</td>", tr, flags=re.IGNORECASE)]
            if not tds:
                continue
            row_txt = " ".join(tds)
            if side == "买":
                buy_rows.append((tds[0], tds, row_txt))
            else:
                sell_rows.append((tds[0], tds, row_txt))

    # 备用：按文字边界切分（当 HTML 嵌套非标准时）
    if not buy_rows and not sell_rows:
        m_buy = re.search(r"买入金额最大的前\s*5\s*名([\s\S]*?)(?=卖出金额最大的前\s*5\s*名|$)", cleaned)
        m_sell = re.search(r"卖出金额最大的前\s*5\s*名([\s\S]*)", cleaned)
        if m_buy:
            buy_rows.append(("", [], _strip_tags(m_buy.group(1))))
        if m_sell:
            sell_rows.append(("", [], _strip_tags(m_sell.group(1))))

    matched = []
    for side_char, rows in [("买", buy_rows), ("卖", sell_rows)]:
        for seat_cell, tds, row_txt in rows:
            search_txt = seat_cell if seat_cell else row_txt
            if not search_txt:
                continue
            # 提取同行的买卖金额（万元）
            amt_wan = 0.0
            if len(tds) >= 2:
                col_idx = 1 if side_char == "买" else (2 if len(tds) >= 3 else 1)
                amt_wan = safe_float(re.sub(r"[^\d.-]", "", tds[col_idx]), 0.0)
                if amt_wan <= 0:
                    for cell in tds[1:4]:
                        v = safe_float(re.sub(r"[^\d.-]", "", cell), 0.0)
                        if v > 0:
                            amt_wan = v
                            break

            for rule in seat_rules:
                alias = rule.get("alias", "")
                role = rule.get("role", "info")
                base_score = safe_float(rule.get("score", 0))
                kws = rule.get("keywords") or []
                if any(kw in search_txt for kw in kws):
                    if not any(t["name"] == alias and t["side"] == side_char for t in matched):
                        if role in ("neg", "warn"):
                            applied = base_score
                        else:
                            applied = base_score if side_char == "买" else 0
                        amt_suffix = f" {int(round(amt_wan))}万" if amt_wan >= 100 else ""
                        matched.append({
                            "name": alias,
                            "side": side_char,
                            "label": f"{alias}({side_char}{amt_suffix})",
                            "role": role,
                            "score": applied,
                            "amount_wan": round(amt_wan, 1),
                            "style": rule.get("style", ""),
                        })
    return matched


def _parse_ths_lhb_report_html(html_text, target_set, seat_rules):
    """解析同花顺每日龙虎榜全量 HTML，返回 (lhb_map, on_lhb_codes)"""
    lhb_map = {}
    on_lhb_codes = set()

    # 同花顺全量明细页通常用 stockcont + stockcode="600118" 或 id="ggmx_600118" 分块
    block_pattern = re.compile(
        r'(<div[^>]+(?:stockcode|data-code|id)\s*=\s*["\'](?:ggmx_)?(\d{6})["\'][^>]*>)',
        flags=re.IGNORECASE,
    )
    matches = list(block_pattern.finditer(html_text))
    if not matches:
        # 兼容备用格式：<div class="stockcont" ...> 内含 /market/lhbyy/code/600118/ 或 (600118)
        alt_splits = re.split(r'(?=<div[^>]+class=["\'][^"\']*stockcont[^"\']*["\'])', html_text, flags=re.IGNORECASE)
        for seg in alt_splits:
            if "stockcont" not in seg[:120].lower():
                continue
            mc = re.search(r'(?:stockcode|code|ggmx_)["\'=/_]*(\d{6})', seg[:600], flags=re.IGNORECASE)
            if not mc:
                mc = re.search(r'[（(](\d{6})[)）]', seg[:600])
            if not mc:
                continue
            code = mc.group(1)
            on_lhb_codes.add(code)
            if code in target_set:
                tags = _extract_seats_from_block(seg, seat_rules)
                if tags:
                    lhb_map[code] = tags
        return lhb_map, on_lhb_codes

    for idx, m in enumerate(matches):
        code = m.group(2)
        start = m.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(html_text)
        on_lhb_codes.add(code)
        if code in target_set:
            seg = html_text[start:end]
            tags = _extract_seats_from_block(seg, seat_rules)
            if tags:
                if code in lhb_map:
                    for t in tags:
                        if not any(e["name"] == t["name"] and e["side"] == t["side"] for e in lhb_map[code]):
                            lhb_map[code].append(t)
                else:
                    lhb_map[code] = tags

    return lhb_map, on_lhb_codes


def fetch_lhb_seats(date_str, target_codes, seat_rules):
    """
    抓取龙虎榜游资席位：
    1. 主源：同花顺每日全量龙虎榜明细页 (data.10jqka.com.cn/ifmarket/lhbggxq/report/{YYYY-MM-DD}/)
    2. 备源1：同花顺龙虎榜主页 (data.10jqka.com.cn/market/longhu/)（校验日期一致时使用）
    3. 备源2：新浪每日龙虎榜列表页（识别上榜股名单）
    返回: (lhb_map, on_lhb_target_codes, lhb_source_desc)
    """
    fmt_date = yyyymmdd_to_iso(date_str)
    target_set = set(target_codes)

    # 1. 同花顺每日全量龙虎榜报告（单次请求拿到当天所有上榜股买卖前五）
    ths_report_url = f"https://data.10jqka.com.cn/ifmarket/lhbggxq/report/{fmt_date}/"
    try:
        html_text, ch = smart_http_get(
            ths_report_url,
            encoding="auto",
            timeout=10,
            extra_headers={"Referer": "https://data.10jqka.com.cn/market/longhu/"},
        )
        if html_text and ("买入" in html_text or "stockcode" in html_text or "ggmx_" in html_text):
            lhb_map, on_lhb = _parse_ths_lhb_report_html(html_text, target_set, seat_rules)
            hit_on = sorted(target_set & on_lhb)
            if on_lhb:
                print(
                    f"  -> 同花顺全量龙虎榜成功（通道: {ch} | 全市场 {len(on_lhb)} 只上榜 | "
                    f"涨停上榜 {len(hit_on)} 只 | 命中关注/预警游资 {len(lhb_map)} 只）"
                )
                return lhb_map, set(hit_on), f"同花顺龙虎榜(上榜{len(hit_on)}/命中{len(lhb_map)})"
        print("  [提示] 同花顺龙虎榜该日明细页暂无数据（可能尚未到 17:00 发布时间）。")
    except Exception as e:
        print(f"  [提示] 同花顺龙虎榜全量明细获取异常: {e}")

    # 2. 备源1：同花顺龙虎榜主页（仅当页面日期匹配 fmt_date 时解析）
    try:
        main_html, ch = smart_http_get(
            "https://data.10jqka.com.cn/market/longhu/",
            encoding="auto",
            timeout=10,
            extra_headers={"Referer": "https://data.10jqka.com.cn/"},
        )
        if fmt_date in main_html and ("买入金额最大的前5名" in main_html or "stockcont" in main_html):
            lhb_map, on_lhb = _parse_ths_lhb_report_html(main_html, target_set, seat_rules)
            hit_on = sorted(target_set & on_lhb)
            if on_lhb:
                print(
                    f"  -> 同花顺龙虎榜主页成功（通道: {ch} | 涨停上榜 {len(hit_on)} 只 | "
                    f"命中关注/预警游资 {len(lhb_map)} 只）"
                )
                return lhb_map, set(hit_on), f"同花顺龙虎榜主页(上榜{len(hit_on)}/命中{len(lhb_map)})"
    except Exception as e:
        print(f"  [提示] 同花顺龙虎榜主页获取异常: {e}")

    # 3. 备源2：新浪龙虎榜列表页（至少标出哪些涨停股上了龙虎榜）
    try:
        list_url = f"https://vip.stock.finance.sina.com.cn/q/go.php/vInvestConsult/kind/lhb/index.phtml?tradedate={fmt_date}"
        list_html, ch = smart_http_get(list_url, encoding="gbk", timeout=10, allow_http_fallback=True)
        sina_codes = set(re.findall(r"(?:symbol|stockid)=(?:sh|sz|bj)?(\d{6})", list_html, flags=re.IGNORECASE))
        hit_on = target_set & sina_codes
        if hit_on:
            print(f"  -> 新浪龙虎榜列表识别到 {len(hit_on)} 只涨停股上榜（席位明细暂未获取）。")
            return {}, hit_on, f"新浪龙虎榜列表(上榜{len(hit_on)}只)"
    except Exception as e:
        print(f"  [提示] 新浪龙虎榜列表暂不可用: {e}")

    return {}, set(), "龙虎榜暂未公布或未获取"


# ================= 6. 央国企 5 档识别（校准底表 + 新浪公司简介增强解析） =================
def load_soe_registry():
    reg = {}
    if not os.path.exists(SOE_REGISTRY_CSV):
        return reg
    try:
        with open(SOE_REGISTRY_CSV, "r", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                code = str(row.get("code", "")).strip().zfill(6)
                tier = str(row.get("soe_tier", "")).strip()
                if code:
                    reg[code] = "" if "民企" in tier else tier
    except Exception:
        pass
    return reg


def _parse_sina_corp_fields(html_text):
    cleaned = re.sub(r"<(script|style)[^>]*>[\s\S]*?</\1>", "", html_text, flags=re.IGNORECASE)
    fields = {}
    # 同时兼容 <td>key</td><td>val</td> 与 <th>key</th><td>val</td>
    for m in re.finditer(r"<t[dh][^>]*>([\s\S]*?)</t[dh]>\s*<td[^>]*>([\s\S]*?)</td>", cleaned, flags=re.IGNORECASE):
        k = _strip_tags(m.group(1)).replace("：", "").replace(":", "").strip()
        v = _strip_tags(m.group(2)).strip()
        if any(tag in k for tag in ["公司名称", "组织形式", "办公地址", "注册地址", "实际控制人", "控股股东", "机构类型", "公司简介"]):
            if k not in fields or len(v) > len(fields[k]):
                fields[k] = v
    return fields


def enrich_soe_tags(records):
    reg = load_soe_registry()
    cache = load_json_file(SOE_CACHE_JSON, {})
    if not isinstance(cache, dict):
        cache = {}

    net_fail_streak = 0
    updated_cache = False
    soe_hit_cnt = 0

    for item in records:
        code = item["code"]
        name = item["name"]

        if code in reg:
            item["soe"] = reg[code]
            if item["soe"]:
                soe_hit_cnt += 1
            continue
        if code in cache and cache[code] in ("", "国企", "地方国企", "央企", "非京央企", "京属央企", "北京央企"):
            item["soe"] = cache[code]
            if item["soe"]:
                soe_hit_cnt += 1
            continue

        tag = ""
        if name not in SOE_NAME_EXCLUDE and any(k in name for k in SOE_NAME_KEYWORDS):
            tag = "央企"

        if net_fail_streak < 5:
            url = f"https://vip.stock.finance.sina.com.cn/corp/go.php/vCI_CorpInfo/stockid/{code}.phtml"
            try:
                html, _ = smart_http_get(url, encoding="gbk", timeout=6, fast_mode=True, allow_http_fallback=True)
                net_fail_streak = 0
                fields = _parse_sina_corp_fields(html)
                if fields:
                    org_txt = " ".join([
                        fields.get("组织形式", ""),
                        fields.get("实际控制人", ""),
                        fields.get("控股股东", ""),
                        fields.get("机构类型", ""),
                        fields.get("公司简介", "")[:260],
                    ])
                    addr_txt = " ".join([fields.get("办公地址", ""), fields.get("注册地址", "")])
                    if not tag:
                        if any(k in org_txt for k in ["中央企业", "中央国有企业", "国务院国资委", "国务院国有资产", "中央汇金", "财政部"]):
                            tag = "央企"
                        elif any(k in org_txt for k in ["国有企业", "国有独资", "国有控股", "国资委", "人民政府", "国有资本", "国有资产"]):
                            tag = "地方国企"
                    if tag == "央企" and "北京" in addr_txt:
                        tag = "北京央企"
                    cache[code] = tag
                    updated_cache = True
                time.sleep(0.05)
            except Exception:
                net_fail_streak += 1

        item["soe"] = tag
        if tag:
            soe_hit_cnt += 1

    if updated_cache:
        os.makedirs(DATA_DIR, exist_ok=True)
        try:
            with open(SOE_CACHE_JSON, "w", encoding="utf-8") as f:
                json.dump(cache, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    print(f"  -> 央国企识别完成：命中 {soe_hit_cnt} / {len(records)} 只。")
    return soe_hit_cnt


# ================= 7. 打分引擎与情绪周期 =================
def calc_score(row, overrides=None):
    details = []
    total = 0.0

    lb = int(row["boards"])
    s_lb = min(lb * 15, 75)
    total += s_lb
    details.append(f"连板({row.get('board_text') or str(lb) + '板'}): +{s_lb}")

    ft = row["first_time"]
    if ft == "--:--":
        s_ft = 0
        details.append("首封(未知): +0")
    elif ft <= "09:35":
        s_ft = 20
        details.append(f"首封({ft}): +20")
    elif ft <= "10:00":
        s_ft = 15
        details.append(f"首封({ft}): +15")
    elif ft <= "10:30":
        s_ft = 10
        details.append(f"首封({ft}): +10")
    elif ft <= "13:30":
        s_ft = 5
        details.append(f"首封({ft}): +5")
    else:
        s_ft = 0
        details.append(f"首封({ft}): +0")
    total += s_ft

    seal_yi = row["seal_yi"]
    if seal_yi >= 3.0:
        s_seal = 15
    elif seal_yi >= 1.5:
        s_seal = 10
    elif seal_yi >= 0.5:
        s_seal = 5
    else:
        s_seal = 0
    total += s_seal
    details.append(f"封单({seal_yi:.2f}亿): +{s_seal}")

    breaks = int(row["breaks"])
    if breaks > 0:
        s_brk = -breaks * 6
        total += s_brk
        details.append(f"破板({breaks}次): {s_brk}")

    soe = row.get("soe") or ""
    soe_pts = SOE_SCORE_MAP.get(soe, 0)
    if soe_pts:
        total += soe_pts
        details.append(f"{soe}: +{soe_pts}")

    for yz in row.get("youzi") or []:
        sc = safe_float(yz.get("score", 0))
        if sc != 0:
            total += sc
            sign = "+" if sc > 0 else ""
            details.append(f"{yz['label']}: {sign}{sc:g}")

    if overrides:
        ov_scores = overrides.get("score_overrides") or {}
        if row["code"] in ov_scores:
            ov_val = safe_float(ov_scores[row["code"]])
            if ov_val != 0:
                total += ov_val
                sign = "+" if ov_val > 0 else ""
                details.append(f"人工微调: {sign}{ov_val:g}")
        if row["code"] in set(overrides.get("blacklist_codes") or []):
            total -= 20
            details.append("人工黑名单排雷: -20")

    return round(total, 1), details


def judge_sentiment_cycle(zt_count, seal_rate, max_boards, lb_rate, dt_count, nuclear_count, partial=False, zb_ok=True):
    if partial:
        return "兜底行情模式", "mid"
    if not zb_ok:
        return "部分数据缺失", "mid"
    if nuclear_count >= 2 or dt_count >= 25:
        return "退潮核按钮期", "low"
    if zt_count <= 35 and lb_rate < 25:
        return "冰点试错期", "low"
    if seal_rate >= 75 and lb_rate >= 45 and max_boards >= 5 and dt_count <= 5:
        return "高潮加速期", "high"
    if seal_rate >= 65 and lb_rate >= 30:
        return "主升发酵期", "high"
    if seal_rate < 55 and lb_rate < 25:
        return "分歧退潮期", "low"
    return "震荡修复期", "mid"


# ================= 8. 持久化与单文件 HTML 导出 =================
def save_json_outputs(payload):
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    with open(DAILY_JSON, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    date_iso = payload["trade_date"]
    if date_iso:
        arch_path = os.path.join(ARCHIVE_DIR, f"{date_iso}.json")
        with open(arch_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

        idx = load_json_file(ARCHIVE_INDEX_JSON, {"updated_at": "", "dates": []})
        dates = [d for d in (idx.get("dates") or []) if d != date_iso]
        dates.insert(0, date_iso)
        idx["updated_at"] = payload["generated_at"]
        idx["dates"] = sorted(list(dict.fromkeys(dates)), reverse=True)[:90]
        with open(ARCHIVE_INDEX_JSON, "w", encoding="utf-8") as f:
            json.dump(idx, f, ensure_ascii=False, indent=2)


def export_standalone_html(payload):
    if not os.path.exists(INDEX_HTML_PATH):
        return ""
    with open(INDEX_HTML_PATH, "r", encoding="utf-8") as f:
        tpl = f.read()

    inline_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    marker = "/*__INLINE_DATA_INJECT__*/"
    inject_js = f"window.__INLINE_DATA__ = {inline_json};"
    if marker in tpl:
        out_html = tpl.replace(marker, inject_js, 1)
    else:
        out_html = tpl.replace("<script>", f"<script>\n{inject_js}\n", 1)

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    compact_date = payload["trade_date"].replace("-", "") or get_default_date()
    out_path = os.path.join(OUTPUT_DIR, f"龙头打板复盘_{compact_date}.html")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(out_html)
    return out_path


# ================= 9. 网络诊断模式 (--diag) =================
def run_diagnostics():
    print("==========================================")
    print("   龙头打板复盘终端 V4.1 - 网络连通性诊断")
    print("==========================================")
    print(f"Python: {sys.version.split()[0]} | OpenSSL: {ssl.OPENSSL_VERSION}")
    print(f"OP_IGNORE_UNEXPECTED_EOF: {hasattr(ssl, 'OP_IGNORE_UNEXPECTED_EOF')} | curl: {CURL_BIN or '未找到'}")
    print("-" * 42)

    date_str = get_default_date()
    fmt_date = yyyymmdd_to_iso(date_str)
    tests = [
        ("腾讯大盘指数", "https://qt.gtimg.cn/q=sh000001,sz399001", "gbk", True),
        ("选股宝涨停池", "https://flash-api.xuangubao.cn/api/pool/detail?pool_name=limit_up", "utf-8", False),
        ("同花顺涨停池", f"https://data.10jqka.com.cn/dataapi/limit_up/limit_up_pool?page=1&limit=10&field={THS_FULL_FIELDS}&filter=HS,GEM2STAR&date={date_str}", "utf-8", False),
        ("同花顺龙虎榜", f"https://data.10jqka.com.cn/ifmarket/lhbggxq/report/{fmt_date}/", "auto", False),
        ("腾讯日K线", "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=sh600118,day,,,5,qfq", "utf-8", True),
        ("新浪涨幅排行", "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData?page=1&num=5&sort=changepercent&asc=0&node=hs_a", "gbk", True),
    ]
    lines = [
        f"诊断时间: {beijing_now().strftime('%Y-%m-%d %H:%M:%S CST')}",
        f"Python: {sys.version.split()[0]} | OpenSSL: {ssl.OPENSSL_VERSION} | curl: {CURL_BIN or '未找到'}",
        "",
    ]
    for name, url, enc, allow_http in tests:
        t0 = time.time()
        try:
            text, ch = smart_http_get(url, encoding=enc, timeout=8, allow_http_fallback=allow_http)
            ms = int((time.time() - t0) * 1000)
            msg = f"[OK]   {name:<8} | 通道={ch:<20} | {ms}ms | 字节={len(text)}"
        except Exception as e:
            ms = int((time.time() - t0) * 1000)
            msg = f"[FAIL] {name:<8} | {ms}ms | {e}"
        print(msg)
        lines.append(msg)

    report_path = os.path.join(ROOT_DIR, "diag_report.txt")
    with open(report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print("-" * 42)
    print(f"诊断报告已保存至: {report_path}")


# ================= 10. 主流程 =================
def run_pipeline(explicit_date="", force=False, export_html=False):
    target_date = re.sub(r"\D", "", explicit_date or "") or get_default_date()
    print("==========================================")
    print(f"龙头打板盘后复盘引擎 V4.1 启动 | 目标日期: {target_date}")
    print(f"OpenSSL: {ssl.OPENSSL_VERSION} | curl兜底: {'可用' if CURL_BIN else '不可用'}")
    print("==========================================")

    # 0. 盘中保护：未收盘（北京时间 15:00 前）时，自动改为复盘上一交易日，避免把盘中数据当收盘数据
    if not explicit_date and not force:
        now_bj = beijing_now()
        if now_bj.weekday() < 5 and (now_bj.hour, now_bj.minute) < (15, 0):
            try:
                prev_date, prev_rows = _find_prev_trade_date_ths(target_date)
                if prev_rows:
                    print(f"  [盘中保护] 当前 {now_bj.strftime('%H:%M')} 尚未收盘，自动改为复盘上一交易日 {prev_date}")
                    target_date = prev_date
            except Exception as guard_err:
                print(f"  [提示] 盘中保护检测失败，按原日期继续: {guard_err}")

    # 1. 拉取大盘指数并确认最近交易日
    indices, idx_date = fetch_market_indices_tencent()
    if not explicit_date and not force and idx_date and idx_date != target_date:
        print(f"  [提示] 腾讯指数最新交易日为 {idx_date}（今日 {target_date} 可能为节假日休市）。")
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print("  [跳过] GitHub Actions 定时任务检测到非交易日，跳过更新。")
            return None
        target_date = idx_date

    # 2. 多源抓取涨停/炸板/跌停/昨日涨停池
    pool_data, pool_errors = fetch_all_pools(target_date, explicit_date=re.sub(r"\D", "", explicit_date or ""))
    if not pool_data:
        msg = "所有数据源（选股宝、同花顺、新浪+腾讯）均未能获取有效涨停数据：\n" + "\n".join("  - " + e for e in pool_errors)
        raise RuntimeError(msg)

    zt_list = pool_data["zt"]
    zb_list = pool_data["zb"]
    dt_list = pool_data["dt"]
    prev_list = pool_data["prev"]
    zt_codes = [x["code"] for x in zt_list]
    prev_codes = [x["code"] for x in prev_list]

    # 3. 腾讯财经批量补齐行情（严格校验日期，防止次日早盘盘口污染昨日收盘数据！）
    print("[4/4] 正在核对腾讯行情、补齐历史涨跌幅并扫描龙虎榜游资...")
    tx_quotes, q_date = fetch_tencent_quotes(zt_codes + prev_codes)
    active_date = pool_data.get("data_date") or re.sub(r"\D", "", explicit_date or "") or q_date or idx_date or target_date
    active_date_iso = yyyymmdd_to_iso(active_date)
    tx_same_day = bool(q_date and q_date == active_date)
    if not tx_same_day:
        print(f"  [防污染保护] 腾讯实时行情日期({q_date or '未知'}) != 复盘目标日期({active_date})，保留历史池封单并启用腾讯日K补齐涨跌幅。")

    # 3.5 炸板池/跌停池板块补全（同花顺炸板池 reason_type 常为 null）
    try:
        filled_zb = fill_missing_sectors(zb_list)
        if filled_zb:
            print(f"  [补算] 炸板池板块补全（同花顺F10申万行业）：{filled_zb} 只")
    except Exception as sec_err:
        print(f"  [提示] 炸板池板块补全失败: {sec_err}")

    # 4. 整理炸板池（按板块）
    broken_by_sector = {}
    zb_pct_map = {}
    for x in zb_list:
        sec = x.get("sector") or "其他"
        if sec not in broken_by_sector:
            broken_by_sector[sec] = {"count": 0, "names": []}
        broken_by_sector[sec]["count"] += 1
        if x.get("name"):
            broken_by_sector[sec]["names"].append(x["name"])
        if x.get("pct_chg") is not None:
            zb_pct_map[x["code"]] = x["pct_chg"]

    zt_pct_map = {x["code"]: x.get("pct_chg") for x in zt_list if x.get("pct_chg") is not None}
    dt_pct_map = {x["code"]: x.get("pct_chg", -10.0) for x in dt_list}

    # 5. 计算昨日连板晋级率、一进二晋级率、核按钮预警与昨日连板表现
    today_zt_set = set(zt_codes)
    dt_codes = set(x["code"] for x in dt_list)
    prev_lb_total = prev_lb_promoted = 0
    prev_1b_total = prev_1b_promoted = 0
    prev_lb_list = []
    nuclear_list = []

    for x in prev_list:
        code = x["code"]
        name = x["name"]
        prev_lb = x["prev_lb"]
        sector = x.get("sector") or "其他"

        if prev_lb >= 2:
            prev_lb_total += 1
            promoted = code in today_zt_set
            if promoted:
                prev_lb_promoted += 1

            # 精准确定该股在 active_date 当日的收盘涨跌幅
            pct_chg = None
            if tx_same_day and code in tx_quotes:
                pct_chg = tx_quotes[code]["pct_chg"]
            elif code in zt_pct_map and zt_pct_map[code]:
                pct_chg = zt_pct_map[code]
            elif code in dt_pct_map and dt_pct_map[code]:
                pct_chg = dt_pct_map[code]
            elif code in zb_pct_map and zb_pct_map[code]:
                pct_chg = zb_pct_map[code]
            elif x.get("pct_chg") is not None:
                pct_chg = x["pct_chg"]
            else:
                pct_chg = fetch_tencent_hist_pct(code, active_date_iso)
            if pct_chg is None:
                pct_chg = tx_quotes.get(code, {}).get("pct_chg", 0.0)

            if code in dt_codes:
                status = "核按钮"
                nuclear_list.append(f"{name}({prev_lb}板)")
            elif promoted:
                status = "晋级"
            else:
                status = "断板红盘" if pct_chg >= 0 else "断板绿盘"
            prev_lb_list.append({
                "code": code,
                "name": name,
                "prev_lb": prev_lb,
                "sector": sector,
                "pct_chg": round(safe_float(pct_chg), 2),
                "promoted": promoted,
                "status": status,
            })
        elif prev_lb == 1:
            prev_1b_total += 1
            if code in today_zt_set:
                prev_1b_promoted += 1

    prev_lb_rate = round(prev_lb_promoted / prev_lb_total * 100, 1) if prev_lb_total > 0 else 0.0
    prev_1b_rate = round(prev_1b_promoted / prev_1b_total * 100, 1) if prev_1b_total > 0 else 0.0
    prev_lb_list.sort(key=lambda x: (x["prev_lb"], x["pct_chg"]), reverse=True)

    # 6. 龙虎榜游资扫描（同花顺全量主源 + 新浪上榜备源）
    seat_rules = load_youzi_rules()
    lhb_map, on_lhb_codes, lhb_source_desc = fetch_lhb_seats(active_date, zt_codes, seat_rules)

    # 7. 组装涨停股记录 + 央国企识别 + 打分
    overrides = load_json_file(OVERRIDES_JSON, {})
    custom_notes = overrides.get("custom_notes") or {}

    records = []
    for x in zt_list:
        code = x["code"]
        q = tx_quotes.get(code, {})

        # 当日同天优先取腾讯实时买一封单与成交数据；跨日则优先保留历史股池自带收盘数据
        if tx_same_day:
            seal_yi = q.get("seal_yi", 0.0) or x.get("seal_yi", 0.0)
            seal_ratio = q.get("seal_ratio", 0.0) or x.get("seal_ratio", 0.0)
            turnover = q.get("turnover", 0.0) or x.get("turnover", 0.0)
            float_cap_yi = q.get("float_cap_yi", 0.0) or x.get("float_cap_yi", 0.0)
            pct_chg = q.get("pct_chg", x.get("pct_chg", 0.0))
        else:
            seal_yi = x.get("seal_yi", 0.0) or q.get("seal_yi", 0.0)
            seal_ratio = x.get("seal_ratio", 0.0) or q.get("seal_ratio", 0.0)
            turnover = x.get("turnover", 0.0) or q.get("turnover", 0.0)
            float_cap_yi = x.get("float_cap_yi", 0.0) or q.get("float_cap_yi", 0.0)
            pct_chg = x.get("pct_chg", 0.0) or q.get("pct_chg", 0.0)

        records.append({
            "code": code,
            "name": x["name"] or q.get("name", code),
            "boards": x["boards"],
            "board_text": x.get("board_text") or f"{x['boards']}板",
            "limit_up_type": x.get("limit_up_type") or "",
            "first_time": x["first_time"],
            "last_time": x["last_time"],
            "breaks": x["breaks"],
            "seal_yi": round(safe_float(seal_yi), 2),
            "seal_ratio": round(safe_float(seal_ratio), 1),
            "turnover": round(safe_float(turnover), 2),
            "float_cap_yi": round(safe_float(float_cap_yi), 2),
            "pct_chg": round(safe_float(pct_chg), 2),
            "sector": x.get("sector") or "其他",
            "reason": x.get("reason") or "",
            "note": custom_notes.get(code, ""),
            "soe": "",
            "on_lhb": code in on_lhb_codes,
            "youzi": lhb_map.get(code, []),
        })

    soe_hit_cnt = enrich_soe_tags(records)

    for item in records:
        score, details = calc_score(item, overrides=overrides)
        item["score"] = score
        item["score_details"] = details

    records.sort(key=lambda r: (r["score"], r["boards"], r["seal_yi"]), reverse=True)

    # 8. 游资雷达汇总
    pos_hits, neg_hits, info_hits = [], [], []
    for r in records:
        for yz in r["youzi"]:
            entry = {
                "code": r["code"],
                "name": r["name"],
                "boards": r["boards"],
                "board_text": r["board_text"],
                "sector": r["sector"],
                "score": r["score"],
                "first_time": r["first_time"],
                "seal_yi": r["seal_yi"],
                "soe": r["soe"],
                "youzi_name": yz["name"],
                "side": yz["side"],
                "label": yz["label"],
                "role": yz["role"],
                "yz_score": yz["score"],
                "style": yz.get("style", ""),
            }
            if yz["role"] in ("neg", "warn"):
                neg_hits.append(entry)
            elif yz["role"] == "pos":
                pos_hits.append(entry)
            else:
                info_hits.append(entry)

    total_zt = len(records)
    total_zb = len(zb_list)
    zb_ok = pool_data.get("zb_ok", True)
    dt_ok = pool_data.get("dt_ok", True)
    seal_rate = round(total_zt / (total_zt + total_zb) * 100) if (zb_ok and (total_zt + total_zb) > 0) else None
    max_boards = max((r["boards"] for r in records), default=0)
    top_names = [r["name"] for r in records if r["boards"] == max_boards][:3]

    cycle_label, cycle_level = judge_sentiment_cycle(
        total_zt, seal_rate or 0, max_boards, prev_lb_rate, len(dt_list), len(nuclear_list),
        partial=pool_data.get("partial", False), zb_ok=zb_ok,
    )

    payload = {
        "version": "V4.1-AUTO",
        "initialized": True,
        "trade_date": active_date_iso,
        "generated_at": beijing_now().strftime("%Y-%m-%d %H:%M:%S CST"),
        "source": f"{pool_data['source_name']} + 腾讯财经 + {lhb_source_desc}",
        "lhb_status": lhb_source_desc,
        "soe_hit_count": soe_hit_cnt,
        "channel": ", ".join(sorted(USED_CHANNELS)) if USED_CHANNELS else pool_data.get("channel", ""),
        "partial": bool(pool_data.get("partial")),
        "zb_ok": zb_ok,
        "dt_ok": dt_ok,
        "message": "",
        "market": {
            "indices": indices if tx_same_day else fetch_indices_hist(indices, active_date_iso),
            "zt_count": total_zt,
            "zb_count": total_zb,
            "dt_count": len(dt_list),
            "seal_rate": seal_rate,
            "max_boards": max_boards,
            "top_names": top_names,
            "prev_lb_total": prev_lb_total,
            "prev_lb_promoted": prev_lb_promoted,
            "prev_lb_rate": prev_lb_rate,
            "prev_1b_total": prev_1b_total,
            "prev_1b_promoted": prev_1b_promoted,
            "prev_1b_rate": prev_1b_rate,
            "nuclear_list": nuclear_list,
            "cycle_label": cycle_label,
            "cycle_level": cycle_level,
        },
        "stocks": records,
        "broken_by_sector": broken_by_sector,
        "prev_limit_up": prev_lb_list,
        "youzi_summary": {
            "pos_hits": pos_hits,
            "neg_hits": neg_hits,
            "info_hits": info_hits,
        },
    }

    save_json_outputs(payload)
    print(
        f"\n[完成] 已更新 data/daily_data.json 与归档 ({active_date_iso}) | "
        f"涨停 {total_zt} 只 / 炸板 {total_zb} 只 / 跌停 {len(dt_list)} 只 / 昨日连板 {prev_lb_total} 只"
    )

    if export_html:
        out_html = export_standalone_html(payload)
        if out_html:
            print(f"[完成] 已生成单文件离线复盘页: {os.path.abspath(out_html)}")
    return payload


def main():
    parser = argparse.ArgumentParser(description="龙头打板盘后复盘终端 V4.1 数据引擎")
    parser.add_argument("--date", default="", help="指定交易日 YYYYMMDD 或 YYYY-MM-DD（留空则自动识别最新交易日）")
    parser.add_argument("--force", action="store_true", help="忽略非交易日检查强制运行")
    parser.add_argument("--export-html", action="store_true", help="同时生成自带数据的单文件 HTML 到 output/")
    parser.add_argument("--diag", action="store_true", help="运行网络连通性诊断")
    args = parser.parse_args()

    if args.diag:
        run_diagnostics()
        return

    run_pipeline(explicit_date=args.date, force=args.force, export_html=args.export_html)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"\n[运行失败] {exc}")
        sys.exit(1)
