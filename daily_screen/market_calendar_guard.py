#!/usr/bin/env python3
"""YHTIS schedule delay-safe market calendar guard. Does not alter trading models.

The official fetcher in screen.py independently verifies the date of both exchanges.
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import json
import os
import sys

CLOSED_2026 = {
    '2026-01-01', '2026-02-12', '2026-02-13',
    '2026-02-16', '2026-02-17', '2026-02-18', '2026-02-19', '2026-02-20',
    '2026-02-27', '2026-04-03', '2026-04-06', '2026-05-01',
    '2026-06-19', '2026-09-25', '2026-09-28', '2026-10-09',
    '2026-10-23', '2026-10-26', '2026-12-25',
}

def last_session(d):
    """d 當天或之前最近的交易日（跳過週末與已知休市日）。"""
    while d.weekday() >= 5 or d.isoformat() in CLOSED_2026:
        d -= timedelta(days=1)
    return d


def decide(now, published=None):
    """決定這次要處理哪個交易日；和 screen.py latest_official 同一規則：台北 18:00 前視為前一天。

    GitHub 排程常延遲到隔天凌晨：以前用「執行當天」判斷，遇到隔天是休市日（例：12/24 的排程在 12/25 凌晨才跑）
    就整天被跳過、之後也不會補。現在一律回推到最近的交易日；只有「該交易日已發布」且碰到週末／休市日才跳過。
    This guard is an optimization only, NOT source validation; screen.py verifies
    TWSE and TPEx independently and fails closed on unexpected/missing data.
    """
    now = now.astimezone(ZoneInfo('Asia/Taipei'))
    base = now.date() if now.hour >= 18 else now.date() - timedelta(days=1)
    target = last_session(base)
    date = target.isoformat()
    off = target != base
    pending = published is None or date > published
    closed = off and not pending
    reason = ('RUN_STRICT_MARKET_FETCH' if not off else
              'CATCH_UP_MISSED_SESSION' if pending else
              'CONFIRMED_CLOSED_DAY' if base.isoformat() in CLOSED_2026 else 'WEEKEND')
    return date, reason, closed


def published_date():
    try:
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'latest.json')
        with open(p, encoding='utf-8') as f:
            return json.load(f).get('AsOfDate')
    except Exception:  # 讀不到就當作尚未發布（照常執行，交給 screen.py 嚴格驗證）
        return None


def main():
    now = datetime.now(ZoneInfo('Asia/Taipei'))
    pub = published_date()
    day, reason, closed = decide(now, pub)
    print(f'YHTIS_MARKET_DAY={day} PUBLISHED={pub} STATUS={reason} SKIP={str(closed).lower()}')
    output = os.getenv('GITHUB_OUTPUT')
    if output:
        with open(output, 'a', encoding='utf-8') as f:
            f.write(f'skip={str(closed).lower()}\n')
            f.write(f'target_date={day}\n')
    return 0

if __name__ == '__main__':
    sys.exit(main())
