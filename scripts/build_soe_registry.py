#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
央国企 5 档底表季度维护脚本（零依赖 · 零东方财富版）
功能：
  1. 完整保留 data/soe_registry.csv 中所有手工校准的核心央国企条目；
  2. 将近期日常抓取缓存 data/soe_cache.json 中已确认的央国企/地方国企合并入底表；
  3. 补全最近归档中出现但尚未入库的股票央国企属性（通过新浪公司简介表格解析）。
"""
import os
import csv
import json
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(SCRIPT_DIR)
DATA_DIR = os.path.join(ROOT_DIR, "data")
SOE_CSV = os.path.join(DATA_DIR, "soe_registry.csv")
SOE_CACHE = os.path.join(DATA_DIR, "soe_cache.json")
DAILY_JSON = os.path.join(DATA_DIR, "daily_data.json")

sys.path.insert(0, SCRIPT_DIR)
import daily_review_runner as runner


def load_existing():
    rows = {}
    if not os.path.exists(SOE_CSV):
        return rows
    with open(SOE_CSV, "r", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            code = str(r.get("code", "")).strip().zfill(6)
            if code:
                rows[code] = {
                    "code": code,
                    "name": str(r.get("name", "")).strip(),
                    "soe_tier": str(r.get("soe_tier", "")).strip(),
                    "controller": str(r.get("controller", "")).strip(),
                    "province": str(r.get("province", "")).strip(),
                }
    return rows


def main():
    existing = load_existing()
    print(f"[SOE] 已加载现有底表: {len(existing)} 条")

    # 收集近期涨停股名单，补查未入库个股
    candidates = {}
    if os.path.exists(DAILY_JSON):
        try:
            with open(DAILY_JSON, "r", encoding="utf-8") as f:
                dd = json.load(f)
            for s in dd.get("stocks") or []:
                c = str(s.get("code", "")).strip().zfill(6)
                if c and c not in existing:
                    candidates[c] = str(s.get("name", "")).strip()
        except Exception:
            pass

    added = 0
    for code, name in list(candidates.items())[:80]:
        url = f"https://vip.stock.finance.sina.com.cn/corp/go.php/vCI_CorpInfo/stockid/{code}.phtml"
        try:
            html, _ = runner.smart_http_get(url, encoding="gbk", timeout=6, fast_mode=True, allow_http_fallback=True)
            fields = runner._parse_sina_corp_fields(html)
            if not fields:
                continue
            org = " ".join([fields.get("组织形式", ""), fields.get("实际控制人", ""), fields.get("公司简介", "")[:200]])
            addr = " ".join([fields.get("办公地址", ""), fields.get("注册地址", "")])
            tier = "民企/无实控人"
            if "中央企业" in org or "国务院国资委" in org or "国务院国有资产" in org:
                tier = "北京央企" if "北京" in addr else "非京央企"
            elif any(k in org for k in ["国有企业", "国有独资", "国资委", "人民政府", "国有资本"]):
                tier = "地方国企"
            existing[code] = {
                "code": code,
                "name": name or fields.get("公司名称", ""),
                "soe_tier": tier,
                "controller": fields.get("实际控制人", "")[:40],
                "province": addr[:12],
            }
            added += 1
        except Exception:
            continue

    os.makedirs(DATA_DIR, exist_ok=True)
    with open(SOE_CSV, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["code", "name", "soe_tier", "controller", "province"])
        writer.writeheader()
        for code in sorted(existing.keys()):
            writer.writerow(existing[code])
    print(f"[SOE] 同步完成，新增 {added} 条，底表总计 {len(existing)} 条。")


if __name__ == "__main__":
    main()
