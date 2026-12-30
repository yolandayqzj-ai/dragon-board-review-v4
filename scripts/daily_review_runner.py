#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
龙头打板盘后复盘终端 · V4.0 全自动云端/本地双用引擎（零依赖 · 零东方财富）
支持：
  1. GitHub Actions 每天北京时间 18:30 自动跑盘并更新 data/daily_data.json 与 data/archive/
  2. Windows 本地双击「本地运行更新数据.bat」直接抓取（零 pip 依赖，兼容 Python 3.8~3.15+）
     并自动导出自带当日数据的单文件 HTML 到 output/ 供发微信手机查看。

数据源（全程绕开东方财富）：
  - 市场指数 / 封单资金 / 封成比 / 换手率 / 流通市值 / 今日涨跌幅：腾讯财经 (qt.gtimg.cn)
  - 涨停池 / 炸板池 / 跌停池 / 昨日涨停池：
      主源：选股宝公开池 -> 备源1：同花顺公开涨停池 -> 备源2：新浪行情排行+腾讯实时兜底
  - 龙虎榜游资席位：新浪财经龙虎榜（多表隔离解析买卖前五）
  - 央国企 5 档属性：data/soe_registry.csv 校准底表 + 新浪公司简介表格（带熔断与本地缓存）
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

SOE_NAME_KEYWORDS = [
    "中国", "中铁", "中交", "中船", "中航", "中核", "中粮", "中煤", "中铝",
    "中石油", "中石化", "中海油", "电科", "航天", "国投", "国电", "华能", "华电", "大唐", "国家",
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
        headers["Accept"] = "application/json, text/javascript, */*; q=0.01"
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
            return raw.decode(encoding, errors="ignore"), ch_name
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
                return raw.decode(encoding, errors="ignore"), ch_name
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
    if not text:
        return 1
    s = str(text)
    if "首板" in s:
        return 1
    m = re.search(r"(\d+)\s*连板", s)
    if m:
        return int(m.group(1))
    m2 = re.search(r"(\d+)\s*天\s*(\d+)\s*板", s)
    if m2:
        return int(m2.group(2))
    m3 = re.search(r"(\d+)\s*板", s)
    if m3:
        return int(m3.group(1))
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


# ================= 3. 腾讯财经公开行情与大盘指数 =================
def fetch_market_indices_tencent():
    """通过腾讯财经获取主要指数及最近交易日日期"""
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
        zt_list.append({
            "code": code,
            "name": str(x.get("stock_chi_name", "")).strip(),
            "boards": boards,
            "board_text": board_text,
            "first_time": format_any_time(x.get("first_limit_up")),
            "last_time": format_any_time(x.get("last_limit_up")),
            "breaks": safe_int(x.get("break_limit_up_times"), 0),
            "sector": sec,
            "reason": reason_txt,
            "seal_yi": 0.0,
            "pct_chg": round(safe_float(x.get("change_percent")) * 100, 2),
        })

    zb_list = []
    for x in zb_raw:
        sec, _ = _extract_xgb_sector_reason(x)
        zb_list.append({
            "code": str(x.get("symbol", "")).split(".")[0].strip(),
            "name": str(x.get("stock_chi_name", "")).strip(),
            "sector": sec,
        })

    dt_list = [{"code": str(x.get("symbol", "")).split(".")[0].strip(), "name": str(x.get("stock_chi_name", "")).strip()} for x in dt_raw]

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


def _fetch_ths_pool_all(endpoint, date_str):
    all_rows = []
    used_ch = ""
    for page in range(1, 11):
        url = (
            f"https://data.10jqka.com.cn/dataapi/limit_up/{endpoint}"
            f"?page={page}&limit=100&filter=HS,GEM2STAR&date={date_str}"
        )
        text, ch = smart_http_get(url, encoding="utf-8", timeout=8)
        used_ch = ch
        if not text.lstrip().startswith("{"):
            raise RuntimeError(f"同花顺返回非JSON: {text[:60]}")
        payload = json.loads(text)
        if payload.get("status_code") != 0:
            raise RuntimeError(f"同花顺 status_code={payload.get('status_code')}")
        data_obj = payload.get("data") or {}
        info = data_obj.get("info") or []
        all_rows.extend(info)
        total_pages = safe_int((data_obj.get("page") or {}).get("count"), 0)
        if len(info) < 100 or (total_pages > 0 and page >= total_pages):
            break
    return all_rows, used_ch


def _find_prev_trade_date_ths(curr_date_str):
    dt = datetime.datetime.strptime(curr_date_str, "%Y%m%d")
    for _ in range(10):
        dt -= datetime.timedelta(days=1)
        if dt.weekday() >= 5:
            continue
        cand = dt.strftime("%Y%m%d")
        try:
            rows, _ = _fetch_ths_pool_all("limit_up_pool", cand)
            if rows:
                return cand, rows
        except Exception:
            continue
    return "", []


def load_pools_from_ths(target_date):
    active_date = target_date
    zt_raw, ch = _fetch_ths_pool_all("limit_up_pool", active_date)
    if not zt_raw:
        dt = datetime.datetime.strptime(target_date, "%Y%m%d")
        for _ in range(5):
            dt -= datetime.timedelta(days=1)
            if dt.weekday() >= 5:
                continue
            cand = dt.strftime("%Y%m%d")
            zt_raw, ch = _fetch_ths_pool_all("limit_up_pool", cand)
            if zt_raw:
                active_date = cand
                break
    if not zt_raw:
        return None, f"同花顺涨停池为空（通道: {ch}）"

    zb_raw, dt_raw, prev_raw = [], [], []
    zb_ok, dt_ok = True, True
    try:
        zb_raw, _ = _fetch_ths_pool_all("open_limit_pool", active_date)
    except Exception as sub_err:
        print(f"  [提示] 同花顺炸板池暂未获取: {sub_err}")
        zb_ok = False
    try:
        dt_raw, _ = _fetch_ths_pool_all("lower_limit_pool", active_date)
    except Exception as sub_err:
        print(f"  [提示] 同花顺跌停池暂未获取: {sub_err}")
        dt_ok = False
    try:
        prev_date, prev_raw = _find_prev_trade_date_ths(active_date)
    except Exception as sub_err:
        print(f"  [提示] 同花顺昨日涨停池暂未获取: {sub_err}")
        prev_date = ""

    zt_list = []
    for r in zt_raw:
        code = str(r.get("code", "")).strip()[:6]
        if not code:
            continue
        raw_hd = str(r.get("high_days") or "").strip()
        boards = parse_boards_from_text(raw_hd)
        raw_reason = str(r.get("reason_type") or "").strip()
        sector = raw_reason.split("+")[0].strip() if raw_reason else "其他"
        order_amt = safe_float(r.get("order_amount"), 0.0)
        zt_list.append({
            "code": code,
            "name": str(r.get("name", "")).strip(),
            "boards": boards,
            "board_text": raw_hd or f"{boards}板",
            "first_time": format_any_time(r.get("first_limit_up_time")),
            "last_time": format_any_time(r.get("last_limit_up_time")),
            "breaks": safe_int(r.get("open_num"), 0),
            "sector": sector or "其他",
            "reason": raw_reason,
            "seal_yi": round(order_amt / 1e8, 2) if order_amt > 0 else 0.0,
            "pct_chg": round(safe_float(r.get("change_rate"), 0.0), 2),
        })

    zb_list = [{
        "code": str(r.get("code", "")).strip()[:6],
        "name": str(r.get("name", "")).strip(),
        "sector": (str(r.get("reason_type") or "").split("+")[0].strip() or "其他"),
    } for r in zb_raw]

    dt_list = [{"code": str(r.get("code", "")).strip()[:6], "name": str(r.get("name", "")).strip()} for r in dt_raw]

    prev_list = []
    for r in prev_raw:
        code = str(r.get("code", "")).strip()[:6]
        if not code:
            continue
        prev_list.append({
            "code": code,
            "name": str(r.get("name", "")).strip(),
            "prev_lb": parse_boards_from_text(r.get("high_days")),
            "sector": (str(r.get("reason_type") or "").split("+")[0].strip() or "其他"),
            "pct_chg": 0.0,
        })

    # 备源缺失连板高度/板块时，用腾讯日K线与东财行业接口补全
    if zt_list and all(x["boards"] <= 1 for x in zt_list):
        bmap = compute_boards_map(zt_list, active_date)
        if bmap:
            for x in zt_list:
                b = bmap.get(x["code"], 0)
                if b >= 1:
                    x["boards"] = b
                    x["board_text"] = f"{b}板"
            print(f"  [补算] 腾讯日K线补算连板高度：{sum(1 for x in zt_list if x['boards'] >= 2)} 只 ≥2 板")
    filled = fill_missing_sectors(zt_list) + fill_missing_sectors(zb_list)
    if filled:
        print(f"  [补算] 行业板块补全（同花顺F10/东财）：{filled} 只")
    if prev_list and prev_date and all(x["prev_lb"] <= 1 for x in prev_list):
        pmap = compute_boards_map(prev_list, prev_date)
        for x in prev_list:
            b = pmap.get(x["code"], 0)
            if b >= 1:
                x["prev_lb"] = b
        print(f"  [补算] 昨日涨停池连板高度补算完成（{prev_date}）")
    fill_missing_sectors(prev_list)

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
                "first_time": "--:--",
                "last_time": "--:--",
                "breaks": 0,
                "sector": "待核对",
                "reason": "兜底行情模式，仅确认收盘涨停",
                "seal_yi": q["seal_yi"],
                "pct_chg": q["pct_chg"],
            })
        elif lu > 0 and q["high"] > 0 and abs(q["high"] - lu) <= 0.005 and q["price"] < lu - 0.005:
            zb_list.append({"code": code, "name": q["name"], "sector": "待核对"})
        elif ld > 0 and abs(q["price"] - ld) <= 0.005:
            dt_list.append({"code": code, "name": q["name"]})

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


# ================= 4b. 连板高度补算（腾讯日K线）+ 东方财富股池（含连板/首封/板块/封单） =================
EM_UT = "7eea3edcaed734bea9cbfc24409ed989"
_KLINE_CACHE = {}
_SECTOR_CACHE = {}


def _fetch_tx_kline(code, days=45, symbol=""):
    """腾讯日K线（不复权），返回 [[日期, 开, 收, 高, 低, 量(手)], ...]；失败返回 []"""
    sym = symbol or to_tx_symbol(code)
    if sym in _KLINE_CACHE:
        return _KLINE_CACHE[sym]
    rows = []
    try:
        url = f"https://web.ifzq.gtimg.cn/appstock/app/kline/kline?param={sym},day,,,{days}"
        text, _ = smart_http_get(url, encoding="utf-8", timeout=8, allow_http_fallback=True)
        payload = json.loads(text)
        node = (payload.get("data") or {}).get(sym) or {}
        rows = node.get("day") or node.get("qfqday") or []
    except Exception:
        rows = []
    _KLINE_CACHE[sym] = rows
    return rows


def count_boards_from_kline(code, name, date_str):
    """按日K线倒推连板数：自 date_str 起向前连续「收盘价 = 涨停价」的天数"""
    rows = _fetch_tx_kline(code)
    target = re.sub(r"\D", "", str(date_str or ""))
    if not rows or not target:
        return 0
    idx = -1
    for i, r in enumerate(rows):
        if re.sub(r"\D", "", str(r[0])) == target:
            idx = i
            break
    if idx <= 0:
        return 0
    n = 0
    for i in range(idx, 0, -1):
        try:
            prev_close = safe_float(rows[i - 1][2])
            close = safe_float(rows[i][2])
        except Exception:
            break
        if prev_close <= 0 or close <= 0:
            break
        lu, _ = calc_limit_prices(code, name, prev_close)
        if lu > 0 and abs(close - lu) <= 0.011:
            n += 1
        else:
            break
    return n


def compute_boards_map(rows, date_str):
    """rows: [{code, name}] -> {code: 连板数}（仅返回能算出的）"""
    out = {}
    for r in rows:
        code = str(r.get("code") or "").strip()[:6]
        if not code or code in out:
            continue
        b = count_boards_from_kline(code, str(r.get("name") or ""), date_str)
        if b > 0:
            out[code] = b
        time.sleep(0.03)
    return out


def fetch_sector_eastmoney(code):
    """东方财富个股行业板块（f127 行业 / f128 地区），失败返回空串"""
    c = str(code).strip()[:6]
    if not c:
        return ""
    if c in _SECTOR_CACHE:
        return _SECTOR_CACHE[c]
    secid = f"1.{c}" if c.startswith(("6", "9")) else f"0.{c}"
    sector = ""
    try:
        url = f"https://push2.eastmoney.com/api/qt/stock/get?secid={secid}&fields=f57,f58,f127,f128"
        text, _ = smart_http_get(url, encoding="utf-8", timeout=6)
        payload = json.loads(text)
        d = payload.get("data") or {}
        sector = str(d.get("f127") or d.get("f128") or "").strip()
    except Exception:
        sector = ""
    _SECTOR_CACHE[c] = sector
    return sector


def fetch_sector_ths(code):
    """同花顺 F10 申万行业（稳定可用），返回二级行业名，失败返回空串"""
    c = str(code).strip()[:6]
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
            parts = [p.strip() for p in re.split(r"[—\-–]", raw) if p.strip()]
            sector = parts[-1] if parts else raw
    except Exception:
        sector = ""
    if sector:
        _SECTOR_CACHE[c] = sector
    return sector


def fetch_sector(code):
    """行业板块：同花顺 F10 优先，东方财富兜底"""
    s = fetch_sector_ths(code)
    if s:
        return s
    return fetch_sector_eastmoney(code)


def fill_missing_sectors(rows, bad_values=("其他", "", "待核对")):
    """为缺失板块的个股补行业板块，返回补全条数"""
    filled = 0
    for x in rows:
        if str(x.get("sector") or "") in bad_values:
            s = fetch_sector(x.get("code"))
            if s:
                x["sector"] = s
                filled += 1
            time.sleep(0.03)
    return filled


def build_historical_quotes(codes, date_str, live_quotes=None):
    """历史交易日还原：用腾讯日K线取当日收盘价/涨跌幅/换手率/流通市值（封单资金等盘中字段不可得）"""
    live_quotes = live_quotes or {}
    target = re.sub(r"\D", "", str(date_str or ""))
    out = {}
    if not target:
        return out
    for code in codes:
        c = str(code).strip()[:6]
        if not c or c in out:
            continue
        rows = _fetch_tx_kline(c)
        idx = -1
        for i, r in enumerate(rows):
            if re.sub(r"\D", "", str(r[0])) == target:
                idx = i
                break
        if idx <= 0:
            continue
        try:
            prev_close = safe_float(rows[idx - 1][2])
            close = safe_float(rows[idx][2])
            high = safe_float(rows[idx][3])
            low = safe_float(rows[idx][4])
            vol_lots = safe_float(rows[idx][5])
        except Exception:
            continue
        if prev_close <= 0 or close <= 0:
            continue
        live = live_quotes.get(c) or {}
        price_live = safe_float(live.get("price"), 0.0)
        float_cap_live = safe_float(live.get("float_cap_yi"), 0.0)
        shares = (float_cap_live * 1e8 / price_live) if (price_live > 0 and float_cap_live > 0) else 0.0
        turnover = round(vol_lots * 100 / shares * 100, 2) if shares > 0 else 0.0
        float_cap_yi = round(close * shares / 1e8, 2) if shares > 0 else 0.0
        lu, ld = calc_limit_prices(c, str(live.get("name") or ""), prev_close)
        out[c] = {
            "name": str(live.get("name") or ""),
            "price": close,
            "prev_close": prev_close,
            "high": high,
            "low": low,
            "pct_chg": round((close / prev_close - 1) * 100, 2),
            "amount_yi": round(vol_lots * 100 * close / 1e8, 2),
            "turnover": turnover,
            "float_cap_yi": float_cap_yi,
            "limit_up": lu,
            "limit_down": ld,
            "seal_yi": 0.0,
            "seal_ratio": 0.0,
        }
        time.sleep(0.03)
    return out


def build_historical_indices(date_str):
    """历史交易日还原指数收盘价与涨跌幅"""
    target = re.sub(r"\D", "", str(date_str or ""))
    out = []
    if not target:
        return out
    for sym, name in [("sh000001", "上证指数"), ("sz399001", "深证成指"),
                      ("sz399006", "创业板指"), ("bj899050", "北证50")]:
        rows = _fetch_tx_kline("", symbol=sym)
        idx = -1
        for i, r in enumerate(rows):
            if re.sub(r"\D", "", str(r[0])) == target:
                idx = i
                break
        if idx <= 0:
            continue
        try:
            prev_close = safe_float(rows[idx - 1][2])
            close = safe_float(rows[idx][2])
        except Exception:
            continue
        if prev_close <= 0 or close <= 0:
            continue
        out.append({
            "symbol": sym,
            "name": name,
            "price": round(close, 2),
            "pct_chg": round((close / prev_close - 1) * 100, 2),
            "amount_yi": 0.0,
        })
    return out


def _fetch_em_pool(endpoint, pagesize=200):
    url = (f"https://push2ex.eastmoney.com/{endpoint}?ut={EM_UT}&dpt=wz.ztzt"
           f"&Pageindex=0&pagesize={pagesize}&sort=fbt%3Aasc")
    text, ch = smart_http_get(url, encoding="utf-8", timeout=10)
    if not text.lstrip().startswith("{"):
        raise RuntimeError(f"东财返回非JSON: {text[:60]}")
    payload = json.loads(text)
    if payload.get("rc") not in (0, None):
        raise RuntimeError(f"东财 rc={payload.get('rc')}")
    data = payload.get("data") or {}
    return (data.get("pool") or []), re.sub(r"\D", "", str(data.get("qdate") or "")), ch


def _is_session_closed(date_str):
    """该交易日是否已收盘（北京时间 15:05 之后），避免把盘中数据当成收盘数据"""
    d = re.sub(r"\D", "", str(date_str or ""))
    if not d:
        return False
    now = beijing_now()
    today = now.strftime("%Y%m%d")
    if d < today:
        return True
    if d > today:
        return False
    return (now.hour, now.minute) >= (15, 5)


def _build_prev_list_from_ths(active_date):
    """用同花顺历史池取上一交易日涨停名单 + 腾讯K线补算其连板高度"""
    prev_date, prev_rows = _find_prev_trade_date_ths(active_date)
    if not prev_rows:
        return []
    brief = [{"code": str(r.get("code") or "").strip()[:6], "name": str(r.get("name") or "").strip()} for r in prev_rows]
    bmap = compute_boards_map(brief, prev_date)
    prev_list = []
    for raw, r in zip(prev_rows, brief):
        if not r["code"]:
            continue
        sector = str(raw.get("reason_type") or "").split("+")[0].strip()
        if not sector:
            sector = fetch_sector(r["code"]) or "其他"
        prev_list.append({
            "code": r["code"],
            "name": r["name"],
            "prev_lb": bmap.get(r["code"], 1) or 1,
            "sector": sector,
            "pct_chg": 0.0,
        })
    return prev_list


def load_pools_from_eastmoney(target_date, explicit_date=""):
    zt_raw, qdate, ch = _fetch_em_pool("getTopicZTPool")
    if not zt_raw:
        return None, "东财涨停池为空"
    if not _is_session_closed(qdate):
        return None, f"东财股池为 {qdate} 盘中数据（尚未收盘），跳过以免把盘中当收盘"
    want = re.sub(r"\D", "", explicit_date or "")
    if want and want != qdate:
        return None, f"东财股池仅提供最新交易日({qdate})，无法回补 {want}"

    zb_raw, dt_raw = [], []
    zb_ok, dt_ok = True, True
    try:
        zb_raw, _, _ = _fetch_em_pool("getTopicZBPool")
    except Exception as sub_err:
        print(f"  [提示] 东财炸板池暂未获取: {sub_err}")
        zb_ok = False
    try:
        dt_raw, _, _ = _fetch_em_pool("getTopicDTPool")
    except Exception as sub_err:
        print(f"  [提示] 东财跌停池暂未获取: {sub_err}")
        dt_ok = False

    zt_list = []
    for x in zt_raw:
        code = str(x.get("c") or "").strip()[:6]
        if not code:
            continue
        lbc = safe_int(x.get("lbc"), 1) or 1
        zttj = x.get("zttj") or {}
        days = safe_int(zttj.get("days"), 0)
        ct = safe_int(zttj.get("ct"), 0)
        board_text = f"{days}天{ct}板" if (days > ct >= 2) else f"{lbc}板"
        sector = str(x.get("hybk") or "").strip() or "其他"
        zt_list.append({
            "code": code,
            "name": str(x.get("n") or "").strip(),
            "boards": lbc,
            "board_text": board_text,
            "first_time": format_any_time(x.get("fbt")),
            "last_time": format_any_time(x.get("lbt")),
            "breaks": safe_int(x.get("zbc"), 0),
            "sector": sector,
            "reason": sector,
            "seal_yi": round(safe_float(x.get("fund"), 0.0) / 1e8, 2),
            "pct_chg": round(safe_float(x.get("zdp"), 0.0), 2),
        })

    zb_list = [{
        "code": str(x.get("c") or "").strip()[:6],
        "name": str(x.get("n") or "").strip(),
        "sector": (str(x.get("hybk") or "").strip() or "其他"),
    } for x in zb_raw if str(x.get("c") or "").strip()]

    dt_list = [{
        "code": str(x.get("c") or "").strip()[:6],
        "name": str(x.get("n") or "").strip(),
    } for x in dt_raw if str(x.get("c") or "").strip()]

    prev_list = _build_prev_list_from_ths(qdate)

    return {
        "source_name": "东方财富股池",
        "channel": ch,
        "partial": False,
        "zb_ok": zb_ok,
        "dt_ok": dt_ok,
        "data_date": qdate,
        "zt": zt_list,
        "zb": zb_list,
        "dt": dt_list,
        "prev": prev_list,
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

    print("[2/4] 自动切换备源1：东方财富股池（含连板/首封/板块/封单）...")
    try:
        res, err = load_pools_from_eastmoney(target_date=target_date, explicit_date=explicit_date)
        if res:
            print(f"  -> 成功（通道: {res['channel']} | 日期: {res['data_date']} | 涨停 {len(res['zt'])} / 炸板 {len(res['zb'])} / 跌停 {len(res['dt'])} / 昨涨停 {len(res['prev'])}）")
            return res, errors
        errors.append(f"东财: {err}")
        print(f"  [跳过] {err}")
    except Exception as e:
        errors.append(f"东财: {e}")
        print(f"  [跳过] 东财失败: {e}")

    print("[3/4] 自动切换备源2：同花顺公开涨停池（历史日期可用，缺连板/首封时用腾讯K线补算）...")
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

    print("[4/4] 自动切换备源3：新浪行情榜 + 腾讯财经兜底...")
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


# ================= 5. 新浪龙虎榜游资扫描（读取 data/youzi_seats.json） =================
def _strip_tags(html_frag):
    txt = re.sub(r"<[^>]+>", " ", html_frag)
    return re.sub(r"\s+", " ", txt).strip()


def _parse_sina_lhb_detail(html_text):
    cleaned = re.sub(r"<(script|style)[^>]*>[\s\S]*?</\1>", "", html_text, flags=re.IGNORECASE)
    buy_chunks, sell_chunks = [], []
    for m in re.finditer(r"(买入|卖出)金额最大的前\s*5\s*名([\s\S]*?)</table\s*>", cleaned, flags=re.IGNORECASE):
        if m.group(1) == "买入":
            buy_chunks.append(_strip_tags(m.group(2)))
        else:
            sell_chunks.append(_strip_tags(m.group(2)))
    if not buy_chunks and not sell_chunks:
        for m in re.finditer(r"(买入|卖出)营业部([\s\S]{0,1800})", cleaned):
            if m.group(1) == "买入":
                buy_chunks.append(_strip_tags(m.group(2)))
            else:
                sell_chunks.append(_strip_tags(m.group(2)))
    return " ".join(buy_chunks), " ".join(sell_chunks)


def load_youzi_rules():
    cfg = load_json_file(YOUZI_SEATS_JSON, {})
    seats = cfg.get("seats") or []
    if seats:
        return seats
    return [
        {"alias": "安贞门", "role": "neg", "score": -15, "style": "做空扣分预警", "keywords": ["安贞门"]},
        {"alias": "三哥", "role": "neg", "score": -12, "style": "三板出货扣分预警", "keywords": ["三板哥", "东川路", "联储证券宁波", "华源证券深圳"]},
        {"alias": "彩田路", "role": "pos", "score": 8, "style": "科技主线猛攻", "keywords": ["彩田路"]},
        {"alias": "桑田路", "role": "pos", "score": 8, "style": "老牌一线打板", "keywords": ["桑田路"]},
        {"alias": "野哥", "role": "pos", "score": 6, "style": "短线打板标注", "keywords": ["溧阳路", "野哥"]},
    ]


def fetch_lhb_seats_sina(date_str, target_codes, seat_rules):
    lhb_map = {}
    fmt_date = yyyymmdd_to_iso(date_str)
    try:
        list_url = f"https://vip.stock.finance.sina.com.cn/q/go.php/vInvestConsult/kind/lhb/index.phtml?tradedate={fmt_date}"
        list_html, _ = smart_http_get(list_url, encoding="gbk", timeout=10, allow_http_fallback=True)
        lhb_codes = set(re.findall(r"(?:symbol|stockid)=(?:sh|sz|bj)?(\d{6})", list_html, flags=re.IGNORECASE))
        # 新浪每日详情列表页的代码出现在 lookup_n.php?q=XXXXXX 与 showDetail('01','XXXXXX',...) 中
        lhb_codes |= set(re.findall(r"lookup_n\.php\?q=(\d{6})", list_html, flags=re.IGNORECASE))
        type_pairs = re.findall(r"showDetail\('([^']*)','(\d{6})'", list_html)
        lhb_codes |= set(code for _, code in type_pairs)
        type_map = {code: typ for typ, code in type_pairs}
        if not lhb_codes:
            print("  [提示] 新浪龙虎榜暂无该日数据（通常 17:00 后公布）")
            return lhb_map
    except Exception as e:
        print(f"  [提示] 新浪龙虎榜列表暂不可用: {e}")
        return lhb_map

    hit_codes = [c for c in target_codes if c in lhb_codes]
    print(f"  -> 涨停股中有 {len(hit_codes)} 只登上新浪龙虎榜，正在解析游资席位...")

    fail_streak = 0
    for code in hit_codes:
        if fail_streak >= 4:
            print("  [提示] 龙虎榜详情连续失败，跳过剩余个股以防卡顿。")
            break
        matched_tags = []
        # 席位明细由列表页 JS 通过 JSONP 接口异步加载，直接取该接口（原 ggtj 页面只有统计无席位）
        typ = type_map.get(code, "01")
        url = ("https://vip.stock.finance.sina.com.cn/q/api/jsonp.php/var%20details=/"
               f"InvestConsultService.getLHBComBSData?symbol={code}&tradedate={fmt_date}&type={typ}")
        try:
            raw, _ = smart_http_get(url, encoding="utf-8", timeout=8, fast_mode=True, allow_http_fallback=True)
            m = re.search(r"var\s+details\s*=\s*\(([\s\S]*?)\)\s*;", raw)
            if not m:
                fail_streak += 1
                continue
            payload = json.loads(m.group(1))
            fail_streak = 0
            blocks = {
                "买": " ".join(str(x.get("comName") or "") for x in (payload.get("buy") or [])),
                "卖": " ".join(str(x.get("comName") or "") for x in (payload.get("sell") or [])),
            }
            for side_char, block_text in blocks.items():
                if not block_text:
                    continue
                for rule in seat_rules:
                    alias = rule.get("alias", "")
                    role = rule.get("role", "info")
                    base_score = safe_float(rule.get("score", 0))
                    kws = rule.get("keywords") or []
                    if any(kw in block_text for kw in kws):
                        if not any(t["name"] == alias and t["side"] == side_char for t in matched_tags):
                            if role in ("neg", "warn"):
                                applied = base_score
                            elif role == "pos":
                                applied = base_score if side_char == "买" else 0
                            else:
                                applied = base_score if side_char == "买" else 0
                            matched_tags.append({
                                "name": alias,
                                "side": side_char,
                                "label": f"{alias}({side_char})",
                                "role": role,
                                "score": applied,
                                "style": rule.get("style", ""),
                            })
            time.sleep(0.08)
        except Exception:
            fail_streak += 1
            continue

        if matched_tags:
            lhb_map[code] = matched_tags

    print(f"  -> 游资席位匹配完成，命中关注/预警游资个股 {len(lhb_map)} 只。")
    return lhb_map


# ================= 6. 央国企 5 档识别（校准底表 + 新浪公司简介） =================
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
    for m in re.finditer(r"<td[^>]*>([\s\S]*?)</td>\s*<td[^>]*>([\s\S]*?)</td>", cleaned, flags=re.IGNORECASE):
        k = _strip_tags(m.group(1)).replace("：", "").replace(":", "").strip()
        v = _strip_tags(m.group(2)).strip()
        if any(tag in k for tag in ["公司名称", "组织形式", "办公地址", "注册地址", "实际控制人", "机构类型", "公司简介"]):
            fields[k] = v
    return fields


def enrich_soe_tags(records):
    reg = load_soe_registry()
    cache = load_json_file(SOE_CACHE_JSON, {})
    if not isinstance(cache, dict):
        cache = {}

    fail_streak = 0
    updated_cache = False

    for item in records:
        code = item["code"]
        name = item["name"]

        if code in reg:
            item["soe"] = reg[code]
            continue
        if code in cache and cache[code] in ("", "国企", "地方国企", "央企", "非京央企", "京属央企", "北京央企"):
            item["soe"] = cache[code]
            continue

        tag = ""
        if name not in SOE_NAME_EXCLUDE and any(k in name for k in SOE_NAME_KEYWORDS):
            tag = "央企"

        if fail_streak >= 3:
            item["soe"] = tag
            continue

        url = f"https://vip.stock.finance.sina.com.cn/corp/go.php/vCI_CorpInfo/stockid/{code}.phtml"
        try:
            html, _ = smart_http_get(url, encoding="gbk", timeout=6, fast_mode=True, allow_http_fallback=True)
            fields = _parse_sina_corp_fields(html)
            if fields:
                fail_streak = 0
                org_txt = " ".join([
                    fields.get("组织形式", ""),
                    fields.get("实际控制人", ""),
                    fields.get("机构类型", ""),
                    fields.get("公司简介", "")[:200],
                ])
                addr_txt = " ".join([fields.get("办公地址", ""), fields.get("注册地址", "")])
                if not tag:
                    if "中央企业" in org_txt or "国务院国资委" in org_txt or "国务院国有资产" in org_txt:
                        tag = "央企"
                    elif any(k in org_txt for k in ["国有企业", "国有独资", "国资委", "人民政府", "国有资本"]):
                        tag = "地方国企"
                if tag == "央企" and "北京" in addr_txt:
                    tag = "北京央企"
                cache[code] = tag
                updated_cache = True
            else:
                fail_streak += 1
            time.sleep(0.05)
        except Exception:
            fail_streak += 1

        item["soe"] = tag

    if updated_cache:
        os.makedirs(DATA_DIR, exist_ok=True)
        try:
            with open(SOE_CACHE_JSON, "w", encoding="utf-8") as f:
                json.dump(cache, f, ensure_ascii=False, indent=2)
        except Exception:
            pass


# ================= 7. 打分引擎与情绪周期 =================
def calc_score(row, overrides=None):
    details = []
    total = 0.0

    lb = int(row["boards"])
    s_lb = min(lb * 15, 75)
    total += s_lb
    details.append(f"连板({lb}板): +{s_lb}")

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
    """将当日数据注入 index.html 模板，生成可直接拖进微信在手机打开的单文件 HTML"""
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
    print("   龙头打板复盘终端 V4.0 - 网络连通性诊断")
    print("==========================================")
    print(f"Python: {sys.version.split()[0]} | OpenSSL: {ssl.OPENSSL_VERSION}")
    print(f"OP_IGNORE_UNEXPECTED_EOF: {hasattr(ssl, 'OP_IGNORE_UNEXPECTED_EOF')} | curl: {CURL_BIN or '未找到'}")
    print("-" * 42)

    date_str = get_default_date()
    fmt_date = yyyymmdd_to_iso(date_str)
    tests = [
        ("腾讯大盘指数", "https://qt.gtimg.cn/q=sh000001,sz399001", "gbk", True),
        ("选股宝涨停池", "https://flash-api.xuangubao.cn/api/pool/detail?pool_name=limit_up", "utf-8", False),
        ("同花顺涨停池", f"https://data.10jqka.com.cn/dataapi/limit_up/limit_up_pool?page=1&limit=10&filter=HS,GEM2STAR&date={date_str}", "utf-8", False),
        ("新浪涨幅排行", "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData?page=1&num=5&sort=changepercent&asc=0&node=hs_a", "gbk", True),
        ("新浪龙虎榜", f"https://vip.stock.finance.sina.com.cn/q/go.php/vInvestConsult/kind/lhb/index.phtml?tradedate={fmt_date}", "gbk", True),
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
    today = beijing_now().strftime("%Y%m%d")
    if not explicit_date and not _is_session_closed(target_date):
        # 盘中运行：改为抓取上一个已收盘交易日，避免把盘中数据当成收盘数据发布
        d = datetime.datetime.strptime(target_date, "%Y%m%d") - datetime.timedelta(days=1)
        while d.weekday() >= 5:
            d -= datetime.timedelta(days=1)
        print(f"  [提示] {target_date} 尚未收盘，改为抓取上一交易日 {d.strftime('%Y%m%d')} 的收盘数据。")
        target_date = d.strftime("%Y%m%d")
    print("==========================================")
    print(f"龙头打板盘后复盘引擎 V4.0 启动 | 目标日期: {target_date}")
    print(f"OpenSSL: {ssl.OPENSSL_VERSION} | curl兜底: {'可用' if CURL_BIN else '不可用'}")
    print("==========================================")

    # 1. 拉取大盘指数并确认最近交易日
    indices, idx_date = fetch_market_indices_tencent()
    if not explicit_date and not force and idx_date and idx_date != target_date and target_date == today:
        print(f"  [提示] 腾讯指数最新交易日为 {idx_date}（今日 {target_date} 可能为节假日休市）。")
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print("  [跳过] GitHub Actions 定时任务检测到非交易日，跳过更新。")
            return None
        target_date = idx_date

    # 2. 多源抓取涨停/炸板/跌停/昨日涨停池
    pool_data, pool_errors = fetch_all_pools(target_date, explicit_date=re.sub(r"\D", "", explicit_date or ""))
    if not pool_data:
        msg = "所有数据源（选股宝、东方财富、同花顺、新浪+腾讯）均未能获取有效涨停数据：\n" + "\n".join("  - " + e for e in pool_errors)
        raise RuntimeError(msg)

    zt_list = pool_data["zt"]
    zb_list = pool_data["zb"]
    dt_list = pool_data["dt"]
    prev_list = pool_data["prev"]
    zt_codes = [x["code"] for x in zt_list]
    prev_codes = [x["code"] for x in prev_list]

    # 3. 腾讯财经批量补齐封单资金、封成比、换手率、流通市值与真实涨跌幅
    print("[4/4] 正在通过腾讯财经拉取封单资金/换手率，并扫描新浪龙虎榜游资...")
    tx_quotes, q_date = fetch_tencent_quotes(zt_codes + prev_codes)
    active_date = re.sub(r"\D", "", explicit_date or "") or pool_data.get("data_date") or q_date or idx_date or target_date
    active_date_iso = yyyymmdd_to_iso(active_date)

    # 3b. 目标日不是实时行情日（例如补跑历史交易日）时，用腾讯日K线还原当日收盘数据
    historical_mode = False
    if active_date and q_date and active_date != q_date:
        print(f"  [提示] 腾讯实时行情为 {q_date}，与目标交易日 {active_date} 不一致，改用日K线还原当日收盘数据（封单资金/封成比等盘中字段不可得）。")
        hq = build_historical_quotes(zt_codes + prev_codes, active_date, tx_quotes)
        if hq:
            tx_quotes = hq
            q_date = active_date
            historical_mode = True
            h_idx = build_historical_indices(active_date)
            if h_idx:
                indices = h_idx
        else:
            print("  [警告] 日K线还原失败，仍沿用实时行情（数值可能与目标交易日不符）。")

    # 4. 整理炸板池（按板块）
    broken_by_sector = {}
    for x in zb_list:
        sec = x.get("sector") or "其他"
        if sec not in broken_by_sector:
            broken_by_sector[sec] = {"count": 0, "names": []}
        broken_by_sector[sec]["count"] += 1
        if x.get("name"):
            broken_by_sector[sec]["names"].append(x["name"])

    # 5. 计算昨日连板晋级率、一进二晋级率、核按钮预警与昨日连板明细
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
        pct_chg = tx_quotes.get(code, {}).get("pct_chg", x.get("pct_chg", 0.0))

        if prev_lb >= 2:
            prev_lb_total += 1
            promoted = code in today_zt_set
            if promoted:
                prev_lb_promoted += 1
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
                "pct_chg": pct_chg,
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

    # 6. 新浪龙虎榜扫描
    seat_rules = load_youzi_rules()
    lhb_map = fetch_lhb_seats_sina(active_date, zt_codes, seat_rules)

    # 7. 组装涨停股记录 + 央国企识别 + 打分
    overrides = load_json_file(OVERRIDES_JSON, {})
    custom_notes = overrides.get("custom_notes") or {}

    records = []
    for x in zt_list:
        code = x["code"]
        q = tx_quotes.get(code, {})
        seal_yi = q.get("seal_yi", 0.0)
        if seal_yi <= 0 and x.get("seal_yi", 0.0) > 0:
            seal_yi = x["seal_yi"]
        records.append({
            "code": code,
            "name": x["name"] or q.get("name", code),
            "boards": x["boards"],
            "board_text": x.get("board_text") or f"{x['boards']}板",
            "first_time": x["first_time"],
            "last_time": x["last_time"],
            "breaks": x["breaks"],
            "seal_yi": seal_yi,
            "seal_ratio": q.get("seal_ratio", 0.0),
            "turnover": q.get("turnover", 0.0),
            "float_cap_yi": q.get("float_cap_yi", 0.0),
            "pct_chg": q.get("pct_chg", x.get("pct_chg", 0.0)),
            "sector": x.get("sector") or "其他",
            "reason": x.get("reason") or "",
            "note": custom_notes.get(code, ""),
            "soe": "",
            "youzi": lhb_map.get(code, []),
        })

    enrich_soe_tags(records)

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
        "version": "V4.0-AUTO",
        "initialized": True,
        "trade_date": active_date_iso,
        "generated_at": beijing_now().strftime("%Y-%m-%d %H:%M:%S CST"),
        "source": f"{pool_data['source_name']} + 腾讯财经 + 新浪龙虎榜",
        "channel": ", ".join(sorted(USED_CHANNELS)) if USED_CHANNELS else pool_data.get("channel", ""),
        "partial": bool(pool_data.get("partial")),
        "historical": historical_mode,
        "zb_ok": zb_ok,
        "dt_ok": dt_ok,
        "message": "",
        "market": {
            "indices": indices,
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
    print(f"\n[完成] 已更新 data/daily_data.json 与历史归档 ({active_date_iso}) | 共 {total_zt} 只涨停股")

    if export_html:
        out_html = export_standalone_html(payload)
        if out_html:
            print(f"[完成] 已生成单文件离线复盘页: {os.path.abspath(out_html)}")
            print("       可直接拖进微信发到手机打开，或启动「本地预览网页.bat」在电脑浏览器查看！")
    return payload


def main():
    parser = argparse.ArgumentParser(description="龙头打板盘后复盘终端 V4.0 数据引擎")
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
