#!/usr/bin/env python3
"""YHTIS 綜合判讀：月營收、消息面、市場廣度、S1／S2 名單、紙上追蹤。

只用標準函式庫。每個來源獨立：抓不到或檢查不過，只影響該來源，其他照常輸出，並在檔案中標明各來源日期。

來源
  月營收：公開資訊觀測站靜態彙總頁 t21sc03（上市 sii／上櫃 otc，與 tw_screener/bigwave/revenue.py 相同格式）。
          檢查：營收、去年同月營收與年增率需互相吻合（≥90% 檔）。
  重大訊息：證交所 OpenAPI t187ap04_L、櫃買 OpenAPI（欄位名稱以關鍵字比對，找不到欄位即不發布並記錄欄位名）。
  新聞標題：Google 新聞 RSS、鉅亨網新聞列表（只存標題、來源、連結、時間）。
  市場廣度：v5_history/rolling 官方行情（自行計算）。

S1／S2 定義與 v5/portfolio_sim.py、exit_test.py、risk_sim.py 回測完全相同：
  REV  = 近 3 個月年增率平均 > 3 個月前的同一數值，且當月營收 ≥ 近 12 個月最高；生效日 = 次月 11 日。
  S1   = REV 生效 7 日內 ＋ 前 5 個交易日（不含當日）漲停過；依前 20 日漲幅排序。
  S2   = REV（生效 75 日內）＋ 收盤 ≥ 近 252 日最高價的 95%；依前 60 日漲幅排序。
  共同 = 近 20 日平均成交值 ≥ 5,000 萬、行情庫內至少 252 個交易日（回測為上市滿 260 日，行情庫只存 260 日故以 252 近似）。
  出場 = 停損 -8%（盤中觸及；跳空則開盤價），不設停利，最長 120 個交易日。部位 = 每筆風險 1% ÷ 8% ＝ 資金 12.5%，最多 8 檔。
"""
from __future__ import annotations

import argparse
import csv
import gzip
import html
import importlib.util
import json
import math
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
ROLL = ROOT / 'v5_history/rolling'
REVD = ROOT / 'v5_history/revenue'
NEWSD = ROOT / 'v5_history/news'
PAPER = ROOT / 'v5_history/paper/signals.csv'
OUT = ROOT / 'v5/intel_latest.json'
CHIP = ROOT / 'v5/chip_latest.json'
TZ = timezone(timedelta(hours=8))
STOCK = re.compile(r'[1-9]\d{3}')
FETCH_PAUSE = 2
KEEP_REV_MONTHS = 18
KEEP_NEWS_DAYS = 30
TOPN = 8
STOP = 0.08
RISK = 0.01
MIN_VAL20 = 5e7
MIN_BARS = 252
DARK_TOP, DARK_MAXPOS, DARK_STOP, DARK_MAXH = 10, 5, 0.10, 40  # 暗黑放空（dark_lab.py 前推：規則 R1、持 5、+10% 回補、40 日）
MAXH = 120
DT_STATS = ROOT / 'v5/backtest/dt_stats.json'
MAIN_CELLS = ROOT / 'v5/backtest/main_cells.json'
LONG_CELLS = ROOT / 'v5/backtest/long_cells.json'  # 長期版：120 日統計  # 主策略：6 因子組合 40 日統計（2019–2024 建表，本機 main_cells40.py 產生）
COMBO = ROOT / 'v5/backtest/combo_prob.json'
TIMING = ROOT / 'v5/backtest/timing_stats.json'
ENTRY = ROOT / 'v5/backtest/entry_stats.json'
# 機率校正（lab_test.py 前推檢驗 2020–2026：每年只用前一年以前的資料建表，再看實際結果；已做單調化）
# 格式：(預測上漲機率下限 %, 實際上漲比例 %)。網站顯示實際比例，排序仍用原始統計。
CALIB = {40: [(0, 45.8), (45, 47.0), (50, 49.5), (55, 52.8), (60, 54.1)],
         120: [(0, 48.7), (60, 58.2)]}


def calib(h, p):
    out = None
    for lo, real in CALIB.get(h, []):
        if p >= lo:
            out = real
    return p if out is None else out


FACTOR_NAMES = {'NH': '近52週高', 'REV': '營收轉強', 'TR': '多頭趨勢', 'RS': '強於大盤', 'LU': '近20日漲停', 'SQ': '波動收斂'}
MAIN_MAXPOS = 20      # 主策略（多因子紀律版）：最多 20 檔，每檔約 5% 資金，全額投入
MAIN_STOP = 0.20      # 收盤跌破進場價 -20%，隔日開盤賣
MAIN_MAXH = 40        # 最長持有 40 個交易日，到期隔日開盤賣（hold_test：30–50 日皆優於 60 日，取中間 40）
MAIN_GAP = 20         # 同一檔 20 個交易日內不重複買
MAIN_RECORD = 40      # 每日記錄排名前 40 名（紙上追蹤依序補滿空位）
LONG_MAXH = 120       # 長期版：同規則，最長持有 120 個交易日（hold_test：年化 18.5%、回撤 -22.5%，勝率 62%）
BW_MODEL = ROOT / 'v5/backtest/bw_model.json'  # 飆股雷達模型（本機 bw_lab.py 以 2019 起全部歷史訓練後匯出）
BW_TOP = 10           # 每日列出／記錄機率前 10 名
BW_MAXPOS = 5         # 紙上追蹤最多 5 檔、每檔 20% 資金
BW_TRAIL = 0.20       # 收盤從持有期最高收盤回落 20% → 隔日開盤賣（不設固定停損；回測停損反而較差）
BW_MAXH = 60          # 最長持有 60 個交易日
VAL_MAXPOS = 15       # 💎估值選股（本機 val_wf2.py 前推驗證 2020–2026：年化 33.4%、回撤 -19%）：最多 15 檔
VAL_TRAIL = 0.20      # 收盤從持有期間最高收盤回落 20% → 隔日開盤賣
VAL_MAXH = 60         # 最長持有 60 個交易日
VAL_CLOSED = {'2026-01-01', '2026-02-12', '2026-02-13', '2026-02-16', '2026-02-17', '2026-02-18', '2026-02-19', '2026-02-20',
              '2026-02-27', '2026-04-03', '2026-04-06', '2026-05-01', '2026-06-19', '2026-09-25', '2026-09-28', '2026-10-09',
              '2026-10-23', '2026-10-26', '2026-12-25'}  # 與 daily_screen/market_calendar_guard.py 相同
MAIN_MODEL = ROOT / 'v5/backtest/main_model.json'  # 中期獲利模型（本機 pro_lab.py：目標 40 日後漲 ≥10%，前推挑出獲利最高的出場）
LONG_MODEL = ROOT / 'v5/backtest/long_model.json'  # 長期獲利模型（目標 120 日後漲 ≥20%）
PRO_YEARS = {'MAIN2': '2020 +65%、2021 +39%、2022 -24%、2023 +53%、2024 +32%、2025 +21%、2026 +24%',
             'LONG2': '2020 +50%、2021 +46%、2022 -26%、2023 +18%、2024 +15%、2025 +31%、2026 +70%'}
LUON_RECORD = 30      # 漲停隔日沖觀察：每日記錄前 30 檔
LUON_COST = 0.00485   # 隔日沖每次來回成本（不適用當沖減半稅）
DT_MIN_VAL20 = 3e8  # 當沖名單：20 日均成交值 >= 3 億


def dt_bucket(r, clv, vr):
    R = '<-5%' if r < -0.05 else '-5~-2%' if r < -0.02 else '-2~0%' if r < 0 else '0~2%' if r < 0.02 else '2~5%' if r < 0.05 else '5~9.5%' if r < 0.095 else '漲停'
    P = '收低' if clv <= 0.33 else '收中' if clv <= 0.67 else '收高'
    V = '量縮' if vr <= 1 else '量增' if vr <= 2 else '爆量'
    return f'{R}|{P}|{V}'


def dt_merge(c):
    nb, nc = c['n_build'] or 0, c['n_check'] or 0
    w = lambda k: round(((c[k + '_build'] or 0) * nb + (c[k + '_check'] or 0) * nc) / (nb + nc) * 100, 1)
    return {'N': int(nb + nc), 'Win': w('win'), 'Mean': w('mean'), 'Up2': w('h2'), 'Dn2': w('l2'),
            'MeanBuild': round(c['mean_build'] * 100, 2), 'MeanCheck': round(c['mean_check'] * 100, 2) if c['mean_check'] is not None else None}


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


screen = load_module('yhtis_screen_for_intel', ROOT / 'daily_screen/screen.py')
_last = [0.0]


def get(url):
    wait = FETCH_PAUSE - (time.time() - _last[0])
    if wait > 0 and _last[0]:
        time.sleep(wait)
    try:
        return screen.fetch(url)
    finally:
        _last[0] = time.time()


def num(s):
    s = str(s).strip().replace(',', '')
    try:
        return float(s)
    except ValueError:
        return None


def atomic_write(p, data: bytes):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + '.new')
    tmp.write_bytes(data)
    tmp.replace(p)


# ---------------- 行情庫 ----------------

def load_rolling(asof=None):
    idx = json.loads((ROLL / 'index.json').read_text(encoding='utf-8'))
    days = [d for d in idx['Days'] if not asof or d <= asof]
    per = {}
    names = {}
    for d in days:
        with gzip.open(ROLL / f'{d}.csv.gz', 'rt', encoding='utf-8') as fh:
            for r in csv.DictReader(fh):
                c = r['code']
                if not STOCK.fullmatch(c):
                    continue
                o, h, l, cl, v = (num(r[k]) for k in ('open', 'high', 'low', 'close', 'volume'))
                if not cl or cl <= 0:
                    continue
                per.setdefault(c, []).append((d, o or cl, h or cl, l or cl, cl, num(r['ref_price']), v or 0.0))
                names[c] = (r['name'], r['market'])
    return days[-1], days, per, names


def features(rows):
    """回測同口徑：除權息還原（ref/前收），漲停以 ref（缺則前收）判斷。"""
    cum = 1.0
    O, H, L, C, LU, VAL = [], [], [], [], [], []
    prev = None
    for (d, o, h, l, c, ref, v) in rows:
        if prev:
            if ref and prev > 0:
                f = ref / prev
                if abs(f - 1) > 0.001:
                    cum *= min(5.0, max(0.2, f))
            base = ref if ref else prev
            LU.append(c / base - 1 >= 0.095)
        else:
            LU.append(False)
        O.append(o / cum); H.append(h / cum); L.append(l / cum); C.append(c / cum)
        VAL.append(c * v)
        prev = c
    return O, H, L, C, LU, VAL


# ---------------- 月營收 ----------------

REV_ROW = re.compile(r"<tr align=right><td align=center>([0-9A-Za-z]+)</td><td align=left>(.*?)</td>((?:<td[^>]*>[^<]*</td>){8})", re.I | re.S)
REV_IND = re.compile(r"產業別：(.*?)</th>")
REV_CELL = re.compile(r"<td[^>]*>([^<]*)</td>", re.I)


class SourceFail(Exception):
    pass


def parse_revenue(text, ym, market):
    toks = sorted([(m.start(), 'I', m) for m in REV_IND.finditer(text)] + [(m.start(), 'R', m) for m in REV_ROW.finditer(text)], key=lambda x: x[0])
    ind, rows, checked, ok = '', [], 0, 0
    for _, k, m in toks:
        if k == 'I':
            ind = m.group(1).strip()
            continue
        v = [num(x) for x in REV_CELL.findall(m.group(3))]
        if len(v) != 8 or v[0] is None:
            continue
        rev, rev_ly, yoy = v[0], v[2], v[4]
        if rev_ly and rev_ly > 0 and yoy is not None:
            checked += 1
            ok += abs((rev / rev_ly - 1) * 100 - yoy) < 0.6
        rows.append({'ym': str(ym), 'market': market, 'code': m.group(1), 'name': re.sub(r'\s+', '', m.group(2)), 'industry': ind,
                     'rev': rev, 'yoy': '' if yoy is None else yoy})
    if len(rows) < 100:
        raise SourceFail(f'REV_TOO_FEW {market} {ym} rows={len(rows)}')
    if checked and ok < 0.9 * checked:
        raise SourceFail(f'REV_IDENTITY_FAIL {market} {ym} ok={ok}/{checked}')
    return rows


def rev_months_have():
    return sorted(p.name[:6] for p in REVD.glob('*.csv.gz'))


def ym_add(ym, k):
    y, m = int(ym[:4]), int(ym[4:6]) + k
    while m <= 0:
        m += 12; y -= 1
    while m > 12:
        m -= 12; y += 1
    return f'{y}{m:02d}'


def fetch_revenue(today: date, log):
    """上個月：每月 1～15 日每天重抓（公司陸續申報），之後只在缺檔時抓；更早的月份只補缺檔。"""
    have = set(rev_months_have())
    last = ym_add(f'{today.year}{today.month:02d}', -1)
    todo = []
    for k in range(0, 3):
        ym = ym_add(last, -k)
        if ym not in have or (k == 0 and today.day <= 15):
            todo.append(ym)
    for ym in todo:
        rows = []
        try:
            for mk in ('sii', 'otc'):
                y, m = int(ym[:4]), int(ym[4:6])
                raw = get(f'https://mopsov.twse.com.tw/nas/t21/{mk}/t21sc03_{y - 1911}_{m}_0.html')
                rows += parse_revenue(raw.decode('big5', errors='replace'), ym, mk)
        except Exception as e:
            log.append(f'營收 {ym} 未取得：{type(e).__name__}: {str(e)[:150]}')
            continue
        p = REVD / f'{ym}.csv.gz'
        old = 0
        if p.exists():
            with gzip.open(p, 'rt', encoding='utf-8') as fh:
                old = sum(1 for _ in csv.DictReader(fh))
        if len(rows) < old:
            log.append(f'營收 {ym} 本次 {len(rows)} 檔少於已存 {old} 檔，保留舊檔')
            continue
        buf = []
        w = csv.DictWriter(_Lines(buf), fieldnames=['ym', 'market', 'code', 'name', 'industry', 'rev', 'yoy'])
        w.writeheader(); w.writerows(rows)
        atomic_write(p, gzip.compress(''.join(buf).encode('utf-8'), mtime=0))
        log.append(f'營收 {ym} OK {len(rows)} 檔')
    for ym in rev_months_have()[:-KEEP_REV_MONTHS]:
        (REVD / f'{ym}.csv.gz').unlink()


class _Lines:
    def __init__(self, buf):
        self.buf = buf

    def write(self, s):
        self.buf.append(s)


def load_revenue():
    rev = {}
    meta = {}
    for ym in rev_months_have():
        with gzip.open(REVD / f'{ym}.csv.gz', 'rt', encoding='utf-8') as fh:
            for r in csv.DictReader(fh):
                rv, yy = num(r['rev']), num(r['yoy'])
                if rv is None:
                    continue
                rev.setdefault(r['code'], {})[ym] = (rv, yy)
                meta[r['code']] = (r['name'], r['industry'])
    return rev, meta


def rev_flags(series):
    """回傳 {ym: (REV, yoy, y3)}；月份需連續（缺月即不判斷，比回測略嚴）。"""
    out = {}
    for ym, (rv, yy) in series.items():
        y3m = [series.get(ym_add(ym, -k)) for k in range(3)]
        y3p = [series.get(ym_add(ym, -k)) for k in range(3, 6)]
        last12 = [series.get(ym_add(ym, -k)) for k in range(12)]
        if any(x is None or x[1] is None for x in y3m + y3p) or any(x is None for x in last12):
            out[ym] = (None, yy, None)
            continue
        y3 = sum(x[1] for x in y3m) / 3
        y3o = sum(x[1] for x in y3p) / 3
        out[ym] = (bool(y3 > y3o and rv >= max(x[0] for x in last12)), yy, round(y3, 2))
    return out


def reff(ym):
    y, m = int(ym[:4]), int(ym[4:6])
    y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return date(y, m, 11)


# ---------------- 消息面 ----------------

POLICY = {
    '政策支撐': ['國安基金', '護盤', '限空', '禁空', '平盤以下不得', '降息', '降準', '四大基金', '勞退基金進場', '穩定股市'],
    '風險事件': ['關稅', '升息', '斷頭', '追繳', '熔斷', '戰爭', '衝突', '飛彈', '崩跌', '重挫', '暴跌', '制裁', '衰退', '違約'],
    '央行／利率': ['央行', '聯準會', 'Fed', 'FOMC', '利率決策'],
}
ANN_POS = re.compile(r'取得.{0,12}(訂單|合約)|簽訂|得標|創.{0,4}新高|調升|上修|擴產|新廠|庫藏股|現金股利|策略聯盟|技術授權|通過.{0,8}認證|獲利成長|轉虧為盈')
ANN_NEG = re.compile(r'虧損|衰退|減資|違約|停工|停產|火災|爆炸|裁罰|罰鍰|下修|跳票|退票|訴訟|資遣|掏空|重編|無法表示意見|保留意見|終止.{0,6}(合約|合作)')
ANN_RISK = re.compile(r'注意交易|處置|變更交易方法|全額交割|暫停交易')


def tone(subject):
    if ANN_RISK.search(subject):
        return '注意'
    p, n = bool(ANN_POS.search(subject)), bool(ANN_NEG.search(subject))
    return '正面' if p and not n else '負面' if n and not p else '中性'


def roc_date(s):
    s = re.sub(r'\D', '', str(s))
    if len(s) == 7:
        return f'{int(s[:3]) + 1911}-{s[3:5]}-{s[5:7]}'
    if len(s) == 8:
        return f'{s[:4]}-{s[4:6]}-{s[6:8]}'
    return ''


def pick(keys, *pats):
    for pat in pats:
        for k in keys:
            if re.search(pat, k.replace(' ', ''), re.I):
                return k
    return None


ANN_URLS = [('TWSE', 'https://openapi.twse.com.tw/v1/opendata/t187ap04_L'),
            ('TPEx', 'https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap04_O'),  # 櫃買 OpenAPI 公司資料一律 mopsfin_ 前綴（t187ap03/05 已實測）
            ('TPEx', 'https://www.tpex.org.tw/openapi/v1/mopsfe_t187ap04_O'),
            ('TPEx', 'https://www.tpex.org.tw/openapi/v1/t187ap04_O')]


def parse_announcements(raw, market):
    data = json.loads(raw.decode('utf-8-sig'))
    if isinstance(data, dict):
        data = next((v for v in data.values() if isinstance(v, list)), [])
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        raise SourceFail(f'ANN_EMPTY {market}')
    keys = list(data[0].keys())
    kc = pick(keys, r'公司代號', r'CompanyCode', r'SecuritiesCompanyCode', r'^Code$', r'代號')
    ks = pick(keys, r'主旨', r'Subject', r'標題', r'Title')
    kd = pick(keys, r'發言日期', r'SpeechDate', r'^Date$', r'出表日期', r'日期')
    kt = pick(keys, r'發言時間', r'SpeechTime', r'時間', r'Time')
    if not (kc and ks and kd):
        raise SourceFail(f'ANN_FIELDS {market} 欄位={keys[:12]}')
    out = []
    for r in data:
        c = str(r.get(kc, '')).strip()
        sub = re.sub(r'\s+', ' ', str(r.get(ks, ''))).strip()
        d = roc_date(r.get(kd, ''))
        if not STOCK.fullmatch(c) or not sub or not d:
            continue
        t = re.sub(r'\D', '', str(r.get(kt, ''))) if kt else ''
        out.append({'Date': d, 'Time': f'{t[:2]}:{t[2:4]}' if len(t) >= 4 else '', 'Code': c, 'Market': market,
                    'Subject': sub[:160], 'Tone': tone(sub)})
    if not out:
        raise SourceFail(f'ANN_NO_ROWS {market} 欄位={keys[:12]}')
    return out


NEWS_URLS = [
    ('Google 新聞', 'https://news.google.com/rss/search?q=' + quote('台股 when:2d') + '&hl=zh-TW&gl=TW&ceid=TW:zh-Hant'),
    ('Google 新聞', 'https://news.google.com/rss/search?q=' + quote('(國安基金 OR 央行 OR 限空 OR 關稅) 股市 when:2d') + '&hl=zh-TW&gl=TW&ceid=TW:zh-Hant'),
    ('鉅亨網', 'https://api.cnyes.com/media/api/v1/newslist/category/tw_stock?limit=60'),
]


def parse_rss(raw):
    t = raw.decode('utf-8', errors='replace')
    items = re.findall(r'<item>(.*?)</item>', t, re.S)
    out = []
    for it in items:
        def tag(n):
            m = re.search(rf'<{n}[^>]*>(.*?)</{n}>', it, re.S)
            return html.unescape(re.sub(r'<!\[CDATA\[|\]\]>', '', m.group(1))).strip() if m else ''
        title, link, pub, src = tag('title'), tag('link'), tag('pubDate'), tag('source')
        if src and title.endswith(' - ' + src):
            title = title[:-len(src) - 3]
        try:
            ts = parsedate_to_datetime(pub).astimezone(TZ).isoformat(timespec='minutes')
        except Exception:
            ts = ''
        if title and link.startswith('http'):
            out.append({'Title': title[:140], 'Link': link, 'Source': src, 'Time': ts})
    if not out:
        raise SourceFail('RSS_NO_ITEMS')
    return out


def parse_cnyes(raw):
    data = json.loads(raw.decode('utf-8'))
    lst = None

    def walk(x, depth=0):
        nonlocal lst
        if lst is not None or depth > 4:
            return
        if isinstance(x, list) and x and isinstance(x[0], dict) and 'title' in x[0]:
            lst = x
            return
        if isinstance(x, dict):
            for v in x.values():
                walk(v, depth + 1)
    walk(data)
    if not lst:
        raise SourceFail('CNYES_NO_LIST')
    out = []
    for r in lst:
        nid, title = r.get('newsId'), str(r.get('title', '')).strip()
        ts = r.get('publishAt')
        try:
            ts = datetime.fromtimestamp(int(ts), TZ).isoformat(timespec='minutes')
        except Exception:
            ts = ''
        if nid and title:
            out.append({'Title': html.unescape(title)[:140], 'Link': f'https://news.cnyes.com/news/id/{nid}', 'Source': '鉅亨網', 'Time': ts})
    if not out:
        raise SourceFail('CNYES_NO_ITEMS')
    return out


def tag_headline(h, name_index):
    tags = [k for k, words in POLICY.items() if any(w.lower() in h['Title'].lower() for w in words)]
    codes = sorted({c for nm, c in name_index if nm in h['Title']} | set(re.findall(r'[（(]([1-9]\d{3})[)）]', h['Title'])))
    return tags, codes[:6]


def news_path(d):
    return NEWSD / f'{d}.json.gz'


def load_news(d):
    p = news_path(d)
    return json.loads(gzip.decompress(p.read_bytes())) if p.exists() else {'Announcements': [], 'Headlines': []}


def fetch_news(asof_now: str, log, status):
    store = load_news(asof_now)
    ann, n_ok = [], 0
    got_market = set()
    for market, url in ANN_URLS:
        if market in got_market:
            continue
        try:
            ann += parse_announcements(get(url), market)
            got_market.add(market)
            n_ok += 1
        except Exception as e:
            log.append(f'重大訊息 {market} 未取得：{type(e).__name__}: {str(e)[:200]}')
    if ann:
        seen = {(a['Code'], a['Date'], a['Subject']) for a in store['Announcements']}
        store['Announcements'] += [a for a in ann if (a['Code'], a['Date'], a['Subject']) not in seen]
        status['announcements'] = {'Markets': sorted(got_market), 'Fetched': len(ann)}
        log.append(f'重大訊息 OK {len(ann)} 則（{"、".join(sorted(got_market))}）')
    heads = []
    for src, url in NEWS_URLS:
        try:
            raw = get(url)
            heads += parse_cnyes(raw) if 'cnyes' in url else parse_rss(raw)
        except Exception as e:
            log.append(f'新聞 {src} 未取得：{type(e).__name__}: {str(e)[:160]}')
    if heads:
        seen = {h['Title'] for h in store['Headlines']}
        for h in heads:
            if h['Title'] not in seen:
                store['Headlines'].append(h)
                seen.add(h['Title'])
        status['headlines'] = {'Fetched': len(heads)}
        log.append(f'新聞標題 OK {len(heads)} 則')
    if ann or heads:
        atomic_write(news_path(asof_now), gzip.compress(json.dumps(store, ensure_ascii=False, separators=(',', ':')).encode(), mtime=0))
    for p in sorted(NEWSD.glob('*.json.gz'))[:-KEEP_NEWS_DAYS]:
        p.unlink()


# ---------------- 紙上追蹤 ----------------

PAPER_FIELDS = ['date', 'strategy', 'rank', 'code', 'name', 'close']


def paper_record(asof, lists):
    rows = []
    if PAPER.exists():
        with PAPER.open(encoding='utf-8') as fh:
            rows = list(csv.DictReader(fh))
    rows = [r for r in rows if r['date'] != asof]
    for strat, lst in lists.items():
        for i, s in enumerate(lst, 1):
            rows.append({'date': asof, 'strategy': strat, 'rank': i, 'code': s['Code'], 'name': s['Name'], 'close': s['Close']})
    buf = []
    w = csv.DictWriter(_Lines(buf), fieldnames=PAPER_FIELDS)
    w.writeheader(); w.writerows(sorted(rows, key=lambda r: (r['date'], r['strategy'], int(r['rank']))))
    atomic_write(PAPER, ''.join(buf).encode('utf-8'))
    return rows


def paper_eval(rows, days, feat, per=None):
    """隔日開盤買（漲 ≥9.5% 視為買不到）、盤中觸及 -8% 停損（跳空以開盤）、最長 120 日；同策略同股 20 日內只算第一次。
    每筆另算同期間「全市場等權」報酬（同一進場日開盤到同一出場日），用來比較是否贏大盤。"""
    pos = {d: i for i, d in enumerate(days)}
    cache = {}

    def mkt(entry, end, at_open):
        k = (entry, end, at_open)
        if k not in cache:
            v = []
            for F in feat.values():
                i, j = F['idx'].get(entry), F['idx'].get(end)
                if i is None or j is None or F['VAL'][i] < 1:
                    continue
                v.append((F['O'][j] if at_open else F['C'][j]) / F['O'][i] - 1)
            cache[k] = sum(v) / len(v) if v else None
        return cache[k]
    out = {}
    for strat in ('STEADY', 'AGGR', 'TOP', 'S1', 'S2'):
        last_sig = {}
        trades = []
        for r in sorted((x for x in rows if x['strategy'] == strat), key=lambda x: (x['date'], int(x['rank']))):
            i = pos.get(r['date'])
            c = r['code']
            if i is None or c not in feat:
                continue
            if c in last_sig and i - last_sig[c] < 20:
                continue
            last_sig[c] = i
            F = feat[c]
            di = F['idx'].get(r['date'])
            t = {'Date': r['date'], 'Code': c, 'Name': r['name'], 'Rank': int(r['rank'])}
            if di is None or di + 1 >= len(F['O']):
                t['Status'] = '待進場'
                trades.append(t)
                continue
            e = di + 1
            if F['O'][e] / F['C'][di] - 1 >= 0.095:
                t['Status'] = '開盤漲停附近買不到'
                trades.append(t)
                continue
            px = F['O'][e]
            stop = px * (1 - STOP)
            t.update({'Entry': F['dates'][e]})
            res = None
            for k in range(e, min(e + MAXH, len(F['O']))):
                if F['L'][k] <= stop:
                    res = (min(F['O'][k], stop) / px - 1, F['dates'][k], '停損', False)
                    break
            if res is None and e + MAXH < len(F['O']):
                res = (F['O'][e + MAXH] / px - 1, F['dates'][e + MAXH], '滿 120 日', True)
            if res:
                t.update({'Status': res[2], 'Exit': res[1], 'Ret': round(res[0] * 100, 2)})
                m = mkt(F['dates'][e], res[1], res[3])
            else:
                t.update({'Status': '持有中', 'Ret': round((F['C'][-1] / px - 1) * 100, 2)})
                held_days = len(F['O']) - e
                raw = per[c] if per and c in per else None
                if raw and len(raw) == len(F['O']):
                    # 停損價換算成「今日價格基準」：還原因子變動（除權息）時一併調整
                    stop_raw = round(px * (1 - STOP) * raw[-1][4] / F['C'][-1], 2)
                    t.update({'EntryPx': raw[e][1], 'StopPx': stop_raw, 'Last': raw[-1][4], 'ToStop': round((stop_raw / raw[-1][4] - 1) * 100, 1)})
                t.update({'Held': held_days, 'Left': MAXH - held_days})
                alerts = []
                if 'ToStop' in t and t['ToStop'] > -3:
                    alerts.append('接近停損')
                if MAXH - held_days <= 10:
                    alerts.append('即將滿 120 日')
                t['Alert'] = alerts
                m = mkt(F['dates'][e], F['dates'][-1], False)
            t['Mkt'] = round(m * 100, 2) if m is not None else None
            trades.append(t)
        done = [t for t in trades if t['Status'] in ('停損', '滿 120 日')]
        held = [t for t in trades if t['Status'] == '持有中']
        ent = [t for t in trades if 'Ret' in t]
        bydate = {}
        for t in ent:
            bydate.setdefault(t['Date'], []).append(t)
        out[strat] = {'Signals': len(trades), 'Closed': len(done), 'Holding': len(held),
                      'ClosedWin': sum(t['Ret'] > 0 for t in done),
                      'ClosedAvg': round(sum(t['Ret'] for t in done) / len(done), 2) if done else None,
                      'Entered': len(ent), 'Win': sum(t['Ret'] > 0 for t in ent),
                      'AvgRet': round(sum(t['Ret'] for t in ent) / len(ent), 2) if ent else None,
                      'AvgMkt': round(sum(t['Mkt'] for t in ent if t['Mkt'] is not None) / max(1, sum(t['Mkt'] is not None for t in ent)), 2) if ent else None,
                      'Beat': sum(t['Mkt'] is not None and t['Ret'] > t['Mkt'] for t in ent),
                      'ByDate': [{'Date': d, 'N': len(v), 'Ret': round(sum(x['Ret'] for x in v) / len(v), 2),
                                  'Mkt': round(sum(x['Mkt'] for x in v if x['Mkt'] is not None) / max(1, sum(x['Mkt'] is not None for x in v)), 2)}
                                 for d, v in sorted(bydate.items())],
                      'Trades': trades[-80:]}
    return out


def paper_main(rows, days, feat, per, today_list, strat='MAIN', maxh=MAIN_MAXH, maxpos=MAIN_MAXPOS, stop=MAIN_STOP, trail=None, gap=MAIN_GAP):
    """主策略紙上追蹤（帳戶模擬）：依記錄日、名次依序補滿 20 個空位；隔日開盤買（開盤漲 ≥9.5% 不買）；
    收盤 ≤ 進場價 × 0.8 → 隔日開盤賣；滿 maxh 個交易日 → 隔日開盤賣；同一檔 20 個交易日內不重複買。
    與 compare_all.py 回測（COMBO 2019–2024 機率表＋紀律規則＋全額投入）相同規則。"""
    pos_g = {d: i for i, d in enumerate(days)}
    sig = {}
    for r in rows:
        if r['strategy'] == strat:
            sig.setdefault(r['date'], []).append(r)
    trades, last_buy = [], {}
    for d in sorted(sig):
        if d not in pos_g:
            continue
        for r in sorted(sig[d], key=lambda x: int(x['rank'])):
            c = r['code']
            F = feat.get(c)
            if not F:
                continue
            di = F['idx'].get(d)
            if di is None or di + 1 >= len(F['O']):
                continue
            e = di + 1
            eg = pos_g.get(F['dates'][e])
            if eg is None:
                continue
            active = [t for t in trades if t['_eg'] <= eg and (t['_xg'] is None or t['_xg'] > eg)]
            if len(active) >= maxpos or any(t['Code'] == c for t in active):
                continue
            if c in last_buy and eg - last_buy[c] < gap:
                continue
            if F['O'][e] / F['C'][di] - 1 >= 0.095:
                continue
            last_buy[c] = eg
            n = len(F['O'])
            px = F['O'][e]
            t = {'Date': d, 'Code': c, 'Name': r['name'], 'Rank': int(r['rank']), 'Entry': F['dates'][e], '_eg': eg, '_xg': None}
            res = None
            stop_hit = None
            peak = px
            for k in range(e, min(e + maxh, n)):
                peak = max(peak, F['C'][k])
                hit_stop = stop is not None and F['C'][k] <= px * (1 - stop)
                hit_trail = trail is not None and F['C'][k] <= peak * (1 - trail)
                if hit_stop or hit_trail:
                    stop_hit = k
                    if k + 1 < n:
                        res = (F['O'][k + 1] / px - 1, k + 1, '停損' if hit_stop else ('回落停利' if F['C'][k] > px else '回落出場'))
                    break
            if res is None and stop_hit is None and e + maxh < n:
                res = (F['O'][e + maxh] / px - 1, e + maxh, f'滿 {maxh} 日')
            if res:
                t.update({'Status': res[2], 'Exit': F['dates'][res[1]], 'Ret': round(res[0] * 100, 2), '_xg': pos_g.get(F['dates'][res[1]])})
            else:
                held = n - e
                t.update({'Status': '持有中', 'Ret': round((F['C'][-1] / px - 1) * 100, 2), 'Held': held, 'Left': maxh - held})
                raw = per.get(c)
                if raw and len(raw) == n:
                    lvl = max(px * (1 - stop) if stop is not None else 0, peak * (1 - trail) if trail is not None else 0)
                    stop_raw = round(lvl * raw[-1][4] / F['C'][-1], 2)
                    t.update({'EntryPx': raw[e][1], 'StopPx': stop_raw, 'Last': raw[-1][4], 'ToStop': round((stop_raw / raw[-1][4] - 1) * 100, 1)})
                alerts = []
                if stop_hit is not None:
                    alerts.append('明日開盤賣出' if trail is not None else '明日開盤停損賣出')
                elif held >= maxh:
                    alerts.append('明日開盤到期賣出')
                elif t.get('ToStop', -99) > -3:
                    alerts.append('接近停損')
                t['Alert'] = alerts
            trades.append(t)
    done = [t for t in trades if t['Status'] != '持有中']
    held = [t for t in trades if t['Status'] == '持有中']
    staying = [t for t in held if not t['Alert'] or t['Alert'] == ['接近停損']]
    nxt = len(days)
    recent = {c for c, g in last_buy.items() if nxt - g < gap}
    holding_codes = {t['Code'] for t in staying}
    free = max(0, maxpos - len(staying))
    buy = [x for x in today_list if x['Code'] not in holding_codes and x['Code'] not in recent][:free]
    ent = trades
    bydate = {}
    for t in ent:
        bydate.setdefault(t['Date'], []).append(t)
    for t in trades:
        t.pop('_eg', None); t.pop('_xg', None)
    acct = round(sum(t['Ret'] for t in ent) / maxpos, 2) if ent else None
    return {'Signals': len(trades), 'Closed': len(done), 'Holding': len(held),
            'ClosedWin': sum(t['Ret'] > 0 for t in done),
            'ClosedAvg': round(sum(t['Ret'] for t in done) / len(done), 2) if done else None,
            'Entered': len(ent), 'Win': sum(t['Ret'] > 0 for t in ent),
            'AvgRet': round(sum(t['Ret'] for t in ent) / len(ent), 2) if ent else None,
            'AvgMkt': None, 'Beat': 0, 'AcctRet': acct,
            'ByDate': [{'Date': d, 'N': len(v), 'Ret': round(sum(x['Ret'] for x in v) / len(v), 2), 'Mkt': None} for d, v in sorted(bydate.items())],
            'Trades': trades[-120:], 'Holdings': held, 'Buy': buy, 'Free': free}


def bw_features(F, raw, rev_st, asof_d, breadth, min_bars=252):
    """飆股雷達特徵：與本機 bw_lab.py（regime_stop_test／compare_all 同口徑）逐項一致；資料不足回傳 None。"""
    C, Hh, L = F['C'], F['H'], F['L']
    n = len(C)
    if n < max(min_bars, 80) or len(raw) != n:
        return None
    vol = [r[6] for r in raw]
    mean = lambda s: sum(s) / len(s)
    val20 = mean(F['VAL'][-20:])
    v5, v20, v60 = mean(vol[-6:-1]), mean(vol[-20:]), mean(vol[-60:])
    if v60 <= 0 or v20 <= 0:
        return None
    bb = []
    for k in range(n - 60, n):
        w = C[k - 19:k + 1]
        m = mean(w)
        sd = (sum((x - m) ** 2 for x in w) / 19) ** 0.5
        bb.append(4 * sd / m)
    sb = sorted(bb)
    med = (sb[29] + sb[30]) / 2
    if med <= 0:
        return None
    ma20, ma60 = mean(C[-20:]), mean(C[-60:])
    clip = lambda x, lo, hi: min(hi, max(lo, x))
    r20 = clip(C[-1] / C[-21] - 1, -0.5, 3)
    lu20 = float(sum(F['LU'][-20:]))
    rev = rev7 = 0.0
    if rev_st:
        last = max((s for s in rev_st if s <= asof_d), default=None)
        if last is not None:
            age = (asof_d - last).days
            rev, rev7 = float(age < 75), float(age <= 7)
    x = [clip(C[-1] / C[-6] - 1, -0.5, 2), r20, clip(C[-1] / C[-61] - 1, -0.7, 5),
         math.log(clip(vol[-1] / v5, 0.05, 20) if v5 > 0 else 20.0), math.log(clip(v20 / v60, 0.1, 10)),
         math.log(clip(bb[-1] / med, 0.1, 10)), clip(C[-1] / max(C[-252:]), 0, 1.5), lu20, rev, rev7,
         math.log(max(val20, 1e6)), math.log(max(raw[-1][4], 1)),
         (C[-1] - L[-1]) / (Hh[-1] - L[-1]) if Hh[-1] > L[-1] else 0.5,
         float(C[-1] > ma20 > ma60), clip(C[-1] / ma20 - 1, -0.5, 1), breadth, rev * lu20, rev * r20]
    return x, val20


def val_pct_rank(vals, ascending=True):
    """同 pandas rank(pct=True, method='average')：None 不排名。"""
    items = sorted((v, k) for k, v in vals.items() if v is not None)
    out, n, i = {}, len(items), 0
    while i < n:
        j = i
        while j + 1 < n and items[j + 1][0] == items[i][0]:
            j += 1
        r = (i + j) / 2 + 1
        for t in range(i, j + 1):
            out[items[t][1]] = (r if ascending else n + 1 - r) / n
        i = j + 1
    return out


def median(xs):
    xs = sorted(xs)
    n = len(xs)
    return None if not n else (xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2)


def val_signal_day(asof, rows):
    """月底選股日：下一個交易日（略過週末與休市日）已是下個月；若上個月沒有記錄（例如休市或排程失敗），月初 7 天內補做。"""
    d = date.fromisoformat(asof)
    n = d + timedelta(days=1)
    while n.weekday() >= 5 or n.isoformat() in VAL_CLOSED:
        n += timedelta(days=1)
    if n.month != d.month:
        return True
    prev = (d.replace(day=1) - timedelta(days=1)).strftime('%Y-%m')
    have = {r['date'][:7] for r in rows if r.get('strategy') == 'VAL'}
    return d.day <= 7 and bool(have) and prev not in have and d.strftime('%Y-%m') not in have


def bw_score(model, x):
    z = model['W'][0] + sum(w * (v - m) / s for w, v, m, s in zip(model['W'][1:], x, model['Mu'], model['Sd']))
    return 1 / (1 + math.exp(-max(-30, min(30, z))))


def bw_calib(model, p):
    out = None
    for lo, real in model.get('Calib', []):
        if p * 100 >= lo:
            out = real
    return out


def luon_eval(rows, feat):
    """漲停隔日沖觀察：訊號日收盤價買（理論值，成交與否未知）→ 隔天開盤賣（另列隔天收盤）。成本 LUON_COST。"""
    out, bydate = [], {}
    for r in rows:
        if r['strategy'] != 'LUON':
            continue
        F = feat.get(r['code'])
        i = F['idx'].get(r['date']) if F else None
        if i is None or i + 1 >= len(F['O']):
            continue
        co, cc = F['O'][i + 1] / F['C'][i] - 1, F['C'][i + 1] / F['C'][i] - 1
        t = {'Date': r['date'], 'Code': r['code'], 'Name': r['name'], 'Rank': int(r['rank']), 'Next': F['dates'][i + 1],
             'CO': round(co * 100, 2), 'CC': round(cc * 100, 2)}
        out.append(t)
        bydate.setdefault(r['date'], []).append(t)
    n = len(out)
    avg = lambda k, v: round(sum(x[k] for x in v) / len(v), 2) if v else None
    return {'Signals': n, 'AvgCO': avg('CO', out), 'AvgCC': avg('CC', out),
            'WinCO': round(sum(x['CO'] > LUON_COST * 100 for x in out) / n * 100, 1) if n else None,
            'NetCO': round(avg('CO', out) - LUON_COST * 100, 2) if n else None,
            'ByDate': [{'Date': d, 'N': len(v), 'CO': avg('CO', v), 'CC': avg('CC', v)} for d, v in sorted(bydate.items())][-30:],
            'Recent': sorted(out, key=lambda x: (x['Date'], x['Rank']), reverse=True)[:40]}


# ---------------- 殖利率／本益比（高股息個股）----------------
YIELD = ROOT / 'v5_history/revenue/yield.json'  # 放在既有提交目錄（每日流程已 git add v5_history/revenue）
DIV_MIN_Y = 5.0       # 殖利率 >= 5%
DIV_MAX_PAYOUT = 0.9  # 配發率（殖利率 × 本益比）<= 90%，避免把老本配光
YIELD_MIN_ROWS = {'TWSE': 600, 'TPEx': 400}


def yield_urls(market, d):
    dt = date.fromisoformat(d)
    if market == 'TWSE':
        q = f'date={dt:%Y%m%d}&selectType=ALL&response=json'
        return [f'https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d?{q}',
                f'https://www.twse.com.tw/exchangeReport/BWIBBU_d?{q}',
                'https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL']
    roc = f'{dt.year - 1911}/{dt:%m/%d}'
    return [f'https://www.tpex.org.tw/www/zh-tw/afterTrading/peQryDate?date={dt:%Y/%m/%d}&response=json',
            f'https://www.tpex.org.tw/web/stock/aftertrading/peratio_analysis/pera_result.php?l=zh-tw&o=json&d={roc}',
            'https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis']


def parse_yield(raw, market):
    """回傳 {code: [殖利率%, 本益比 or None, 淨值比 or None]}；欄位依名稱對應，找不到就丟例外。"""
    doc = json.loads(raw.decode('utf-8-sig') if isinstance(raw, bytes) else raw)
    tables = []
    if isinstance(doc, list) and doc and isinstance(doc[0], dict):
        keys = list(doc[0].keys())
        tables.append((keys, [[r.get(k) for k in keys] for r in doc]))
    elif isinstance(doc, dict):
        if doc.get('fields') and doc.get('data'):
            tables.append((doc['fields'], doc['data']))
        for tb in doc.get('tables') or []:
            if isinstance(tb, dict) and tb.get('fields') and tb.get('data'):
                tables.append((tb['fields'], tb['data']))
        if doc.get('aaData'):  # 櫃買舊版：代號,名稱,本益比,每股股利,股利年度,殖利率(%),股價淨值比
            tables.append((['代號', '名稱', '本益比', '每股股利', '股利年度', '殖利率', '股價淨值比'], doc['aaData']))

    def col(fields, *pats):
        for i, f in enumerate(fields):
            s = str(f)
            if any(re.search(pt, s, re.I) for pt in pats):
                return i
        return None
    for fields, data in tables:
        ci = col(fields, r'代號', r'^Code$', r'CompanyCode', r'SecuritiesCode')
        yi = col(fields, r'殖利率', r'Yield')
        pi = col(fields, r'本益比', r'^PE', r'EarningRatio', r'PEratio')
        bi = col(fields, r'淨值比', r'^PB', r'BookRatio', r'PBratio')
        if ci is None or yi is None:
            continue
        out = {}
        for r in data:
            if len(r) != len(fields):
                continue
            c = str(r[ci]).strip()
            if not STOCK.fullmatch(c):
                continue
            y = num(r[yi])
            if y is None or not 0 <= y <= 40:
                continue
            pe = num(r[pi]) if pi is not None else None
            pb = num(r[bi]) if bi is not None else None
            out[c] = [y, pe if pe and pe > 0 else None, pb if pb and pb > 0 else None]
        if len(out) < YIELD_MIN_ROWS[market]:
            raise ValueError(f'YIELD_ROWS_LOW {market} {len(out)}')
        if sum(1 for v in out.values() if v[0] > 0) < 0.3 * len(out):
            raise ValueError(f'YIELD_MOSTLY_ZERO {market}')
        return out
    raise ValueError(f'YIELD_TABLE_NOT_FOUND {market}')


def fetch_yield(asof, log, status):
    rows, got = {}, []
    for mk in ('TWSE', 'TPEx'):
        errs = []
        for u in yield_urls(mk, asof):
            try:
                rows.update(parse_yield(get(u), mk))
                got.append(mk)
                break
            except Exception as e:
                errs.append(f'{u.split("?")[0].rsplit("/", 1)[-1]}: {type(e).__name__}: {str(e)[:80]}')
        else:
            log.append(f'殖利率 {mk} 未取得：' + ' | '.join(errs))
    status['yield'] = {'Markets': got, 'Rows': len(rows)}
    if 'TWSE' in got:
        atomic_write(YIELD, (json.dumps({'Date': asof, 'Markets': got, 'Rows': rows}, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8'))


def load_yield():
    try:
        return json.loads(YIELD.read_text(encoding='utf-8'))
    except Exception:
        return None


def dmi_series(H, L, C, n=14):
    """Wilder DMI，與研究程式 pandas ewm(alpha=1/14, adjust=False) 相同算法。回傳 (+DI, -DI, ADX 序列)。"""
    al = 1 / n
    atr = pp = nn = adx = None
    pdi = ndi = None
    adxs = []
    for i in range(len(C)):
        if i == 0:
            tr, pdm, ndm = H[0] - L[0], 0.0, 0.0
        else:
            up, dn = H[i] - H[i - 1], L[i - 1] - L[i]
            pdm = up if (up > dn and up > 0) else 0.0
            ndm = dn if (dn > up and dn > 0) else 0.0
            tr = max(H[i] - L[i], abs(H[i] - C[i - 1]), abs(L[i] - C[i - 1]))
        atr = tr if atr is None else (1 - al) * atr + al * tr
        pp = pdm if pp is None else (1 - al) * pp + al * pdm
        nn = ndm if nn is None else (1 - al) * nn + al * ndm
        if i >= n - 1 and atr > 0:
            pdi, ndi = 100 * pp / atr, 100 * nn / atr
            dx = 100 * abs(pdi - ndi) / (pdi + ndi) if pdi + ndi > 0 else 0.0
            adx = dx if adx is None else (1 - al) * adx + al * dx
        adxs.append(adx if i >= 2 * n - 2 else None)
    return pdi, ndi, adxs


def macd_hist_pos(C):
    """MACD 柱 > 0（EMA12−EMA26 與其 9 日 EMA 之差），與研究程式 pandas ewm(span, adjust=False) 相同算法。"""
    a12, a26, a9 = 2 / 13, 2 / 27, 2 / 10
    e12 = e26 = sig = None
    for v in C:
        e12 = v if e12 is None else e12 + a12 * (v - e12)
        e26 = v if e26 is None else e26 + a26 * (v - e26)
        d = e12 - e26
        sig = d if sig is None else sig + a9 * (d - sig)
    return (e12 - e26) - sig > 0


# ---------------- 主流程 ----------------

def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--offline', action='store_true')
    ap.add_argument('--today', help='測試用：台北日期 YYYY-MM-DD')
    ap.add_argument('--asof', help='測試用：只用此日以前的行情（不寫紙上追蹤）')
    a = ap.parse_args(argv)
    now = datetime.now(TZ)
    today = date.fromisoformat(a.today) if a.today else now.date()
    log, status = [], {}
    asof, days, per, names = load_rolling(a.asof)
    if not a.offline:
        fetch_revenue(today, log)
        fetch_news(today.isoformat(), log, status)
        try:
            fetch_yield(asof, log, status)
        except Exception as e:
            log.append(f'殖利率未取得：{type(e).__name__}: {str(e)[:120]}')

    # 價格特徵與廣度
    feat = {}
    dpos = {d: i for i, d in enumerate(days)}
    breadth = {d: [0, 0, 0, 0, 0, 0] for d in days}  # up, down, n, above_ma20, n_ma, limit_up
    for c, rows in per.items():
        O, H, L, C, LU, VAL = features(rows)
        dts = [r[0] for r in rows]
        feat[c] = {'dates': dts, 'idx': {d: i for i, d in enumerate(dts)}, 'O': O, 'H': H, 'L': L, 'C': C, 'LU': LU, 'VAL': VAL}
        for i in range(1, len(rows)):
            d = dts[i]
            j = dpos.get(d)
            if not j or dts[i - 1] != days[j - 1]:
                continue
            ch = C[i] / C[i - 1] - 1
            b = breadth[d]
            b[2] += 1
            b[0] += ch > 0.0005
            b[1] += ch < -0.0005
            b[5] += LU[i]
            if i >= 19:
                b[4] += 1
                b[3] += C[i] > sum(C[i - 19:i + 1]) / 20
    up_series = [(d, b[0] / b[2]) for d, b in breadth.items() if b[2] > 500]
    ma_series = [(d, b[3] / b[4]) for d, b in breadth.items() if b[4] > 500]
    bt = breadth[asof]

    def pct_rank(series, v):
        vals = [x for _, x in series]
        return round(sum(x <= v for x in vals) / len(vals) * 100, 1) if vals else None
    up_pct = bt[0] / bt[2] if bt[2] else None
    ma_pct = bt[3] / bt[4] if bt[4] else None
    ew = None
    rets = []
    for c, F in feat.items():
        i = F['idx'].get(asof)
        if i and F['dates'][i - 1] == days[-2]:
            rets.append(F['C'][i] / F['C'][i - 1] - 1)
    if rets:
        ew = round(sum(rets) / len(rets) * 100, 2)

    # 營收旗標
    rev, rev_meta = load_revenue()
    IND = {c: re.sub(r'（.*$', '', v[1]).replace('金融業', '金融保險業').strip() or '其他' for c, v in rev_meta.items()}
    flags = {c: rev_flags(s) for c, s in rev.items()}
    asof_d = date.fromisoformat(asof)
    rev_now = {}
    for c, fl in flags.items():
        eff = [(reff(ym), ym) for ym in fl if reff(ym) <= asof_d]
        if not eff:
            continue
        rd, ym = max(eff)
        age = (asof_d - rd).days
        if age > 75:
            continue
        r, yy, y3 = fl[ym]
        rev_now[c] = {'YM': ym, 'REV': r, 'REVW': bool(r and age <= 7), 'Yoy': yy, 'Y3': y3, 'Eff': rd.isoformat()}
    latest_ym = rev_months_have()[-1] if rev_months_have() else None

    # S1／S2
    s1, s2 = [], []
    for c, F in feat.items():
        i = F['idx'].get(asof)
        if i is None or i != len(F['C']) - 1 or len(F['C']) < MIN_BARS:
            continue
        val20 = sum(F['VAL'][-20:]) / 20
        if val20 < MIN_VAL20:
            continue
        rv = rev_now.get(c)
        if not rv or not rv['REV']:
            continue
        C = F['C']
        r20 = C[-1] / C[-21] - 1 if len(C) > 20 else None
        r60 = C[-1] / C[-61] - 1 if len(C) > 60 else None
        hi = max(F['H'][-252:])
        nh = C[-1] >= 0.95 * hi
        lu5 = any(F['LU'][-6:-1])
        close = per[c][-1][4]
        item = {'Code': c, 'Name': names[c][0], 'Market': names[c][1], 'Close': close, 'StopRef': round(close * (1 - STOP), 2),
                'R20': round(r20 * 100, 1) if r20 is not None else None, 'R60': round(r60 * 100, 1) if r60 is not None else None,
                'Val20': round(val20 / 1e8, 2), 'RevYM': rv['YM'], 'Yoy': rv['Yoy'], 'Y3': rv['Y3'], 'NearHigh': round(C[-1] / hi * 100, 1)}
        if rv['REVW'] and lu5 and r20 is not None:
            s1.append(item)
        if nh and r60 is not None:
            s2.append(item)
    s1.sort(key=lambda x: (-x['R20'], x['Code']))
    s2.sort(key=lambda x: (-x['R60'], x['Code']))
    s1_all, s2_all = len(s1), len(s2)
    s1, s2 = s1[:TOPN], s2[:TOPN]

    # 消息面整理（近 5 個自然日）
    name_index = [(v[0], c) for c, v in names.items() if len(v[0]) >= 3]
    ann_all, heads_all = [], []
    for k in range(5):
        st = load_news((today - timedelta(days=k)).isoformat())
        ann_all += st['Announcements']
        heads_all += st['Headlines']
    seen = set()
    heads = []
    for h in sorted(heads_all, key=lambda x: x.get('Time') or '', reverse=True):
        if h['Title'] in seen:
            continue
        seen.add(h['Title'])
        tg, codes = tag_headline(h, name_index)
        heads.append({**h, 'Tags': tg, 'Codes': codes})
    heads = heads[:120]
    policy = {}
    for h in heads:
        for t in h['Tags']:
            policy.setdefault(t, []).append(h['Title'])
    _seen = set()
    ann_all = [x for x in ann_all if not ((x['Code'], x['Date'], x['Subject']) in _seen or _seen.add((x['Code'], x['Date'], x['Subject'])))]
    ann_all.sort(key=lambda x: (x['Date'], x['Time']), reverse=True)
    for x in ann_all:
        x['Name'] = names.get(x['Code'], (x.get('Name', ''),))[0]

    chip = {}
    try:
        cj = json.loads(CHIP.read_text(encoding='utf-8'))
        chip = cj.get('Stocks', {})
    except Exception:
        pass

    def chip_brief(c):
        s = chip.get(c) or {}
        return {k: s[k] for k in ('Inst3_5', 'Trust5', 'Foreign5', 'TrustStreak', 'MarginChg', 'Big1000Chg') if k in s}

    for lst in (s1, s2):
        for s in lst:
            s['Chip'] = chip_brief(s['Code'])
            s['Ann'] = [{k: x[k] for k in ('Date', 'Subject', 'Tone')} for x in ann_all if x['Code'] == s['Code']][:3]
            s['News'] = [h['Title'] for h in heads if s['Code'] in h['Codes']][:3]

    stocks = {}
    for c in names:
        e = {}
        if c in rev_now:
            e['Rev'] = rev_now[c]
        a_ = [{k: x[k] for k in ('Date', 'Time', 'Subject', 'Tone')} for x in ann_all if x['Code'] == c][:5]
        if a_:
            e['Ann'] = a_
        n_ = [{k: h[k] for k in ('Title', 'Link', 'Source', 'Time')} for h in heads if c in h['Codes']][:5]
        if n_:
            e['News'] = n_
        if e:
            stocks[c] = e
        if c in IND:
            stocks.setdefault(c, {})['Ind'] = IND[c]

    # 多因子組合上漲機率（表由 v5/backtest/combo_prob.py 以 2019–2026 官方日資料建立）
    combo = None
    try:
        CB = json.loads(COMBO.read_text(encoding='utf-8'))
        F_ = CB['factors']
        elig = {}
        for c, F in feat.items():
            if F['dates'][-1] != asof or len(F['C']) < MIN_BARS:
                continue
            val20 = sum(F['VAL'][-20:]) / 20
            if val20 < MIN_VAL20:
                continue
            C = F['C']
            if len(C) < 121:
                continue
            ma = lambda k, n: sum(C[k - n + 1:k + 1]) / n
            ma20, ma60 = ma(len(C) - 1, 20), ma(len(C) - 1, 60)
            bb = []
            for k in range(len(C) - 60, len(C)):
                w = C[k - 19:k + 1]
                m = sum(w) / 20
                sd = (sum((v - m) ** 2 for v in w) / 19) ** 0.5
                bb.append(4 * sd / m)
            med = sorted(bb)[len(bb) // 2] if len(bb) % 2 else sum(sorted(bb)[len(bb) // 2 - 1:len(bb) // 2 + 1]) / 2
            rv = rev_now.get(c)
            elig[c] = {'NH': C[-1] >= 0.95 * max(F['H'][-252:]), 'REV': bool(rv and rv['REV']), 'TR': C[-1] > ma20 > ma60,
                       'r60': C[-1] / C[-61] - 1, 'LU': any(F['LU'][-20:]), 'SQ': bb[-1] < 0.85 * med, 'val20': val20}
        if elig:
            rs = sorted(v['r60'] for v in elig.values())
            n = len(rs)
            med60 = rs[n // 2] if n % 2 else (rs[n // 2 - 1] + rs[n // 2]) / 2
            rows_c = []
            for c, v in elig.items():
                v['RS'] = v['r60'] > med60
                cell = sum((1 << i) for i, f in enumerate(F_) if v[f])
                st = CB['cells'].get(str(cell))
                if not st or (st.get('n60_build') or 0) < 500:
                    continue
                nb, nc = st['n60_build'] or 0, st.get('n60_check') or 0
                cmb = lambda k: ((st[k + '_build'] or 0) * nb + (st.get(k + '_check') or 0) * nc) / (nb + nc)
                item = {'Code': c, 'Name': names[c][0], 'Close': per[c][-1][4], 'Factors': [FACTOR_NAMES[f] for f in F_ if v[f]],
                        'P20': round(cmb('up20') * 100, 1), 'P60': round(cmb('up60') * 100, 1), 'M20': round(cmb('m20') * 100, 1), 'M60': round(cmb('m60') * 100, 1),
                        'P60Check': round(st['up60_check'] * 100, 1) if st.get('up60_check') is not None else None,
                        'N': int(nb + nc), 'R60': round(v['r60'] * 100, 1), 'Val20': round(v['val20'] / 1e8, 2), 'StopRef': round(per[c][-1][4] * (1 - STOP), 2)}
                rows_c.append(item)
            rows_c.sort(key=lambda x: (-x['P60'], -x['M60'], -x['R60'], x['Code']))
            for i, x in enumerate(rows_c, 1):
                x['Rank'] = i
            base = CB['base']
            combo = {'Top': rows_c[:30], 'Count': len(rows_c), 'All': {x['Code']: {k: x[k] for k in ('Rank', 'P20', 'P60', 'M60', 'Factors', 'N')} for x in rows_c},
                     'Base': {'P20': round((base['build'][0] + base['check'][0]) / 2 * 100, 1), 'P60': round((base['build'][2] + base['check'][2]) / 2 * 100, 1)},
                     'Rule': '6 個因子（近52週高、營收轉強、多頭趨勢、強於大盤、近20日漲停、波動收斂）的 64 種組合，各自統計 2019–2026 隔日開盤買、持有 20／60 日（扣成本 0.485%）的上漲比例；宇宙為 20 日均成交值 ≥ 5,000 萬。',
                     'Validation': '用 2019–2024 建表、2025–2026 檢驗：組合排名相關 0.72；建表排名前 20% 的組合，檢驗期 60 日上漲比例 57%、平均 +10.3%，後 20% 為 46%、+5.9%。同一股票連續多日重複計入，實際獨立樣本較少；機率是同組合的歷史頻率，不是個股保證。'
                                   '　⚠ 前推驗證（all_wf.py，2020–2026，每年只用以前的資料，成本＋滑價 0.785%）：每年重建組合表後，前 20 名照紀律規則（20 檔、收盤 -20% 停損、最長 60 日）年化只有 12.1%、最大回撤 -40.5%；原表的 26% 是用到未來資料的高估。每天前 20 名 60 日後平均只比全市場多 0.5～4.6 個百分點，只當排序參考，不建議單獨照做。'}
    except Exception as e:
        log.append(f'多因子排行未產生：{type(e).__name__}: {str(e)[:120]}')

    # 主策略：多因子紀律版（排序用 main_cells.json：2019–2024 各 6 因子組合「隔日開盤買、40 日後開盤賣」的上漲機率；
    # 回測 hold_test.py：2019–2026 年化約 33%、帳戶最大回撤約 -28%；2025–2026 檢驗期 43% / -21%；30–50 日皆 28–35%）
    def cell_list(path):
        CT = json.loads(path.read_text(encoding='utf-8'))
        out = []
        for c, v in (elig.items() if combo else []):
            cell = sum((1 << i) for i, f in enumerate(CT['factors']) if v[f])
            st = CT['cells'].get(str(cell))
            if not st or st['n'] < CT.get('min_n', 500):
                continue
            close = per[c][-1][4]
            out.append({'Code': c, 'Name': names[c][0], 'Ind': IND.get(c, ''), 'Close': close,
                        'Factors': [FACTOR_NAMES[f] for f in CT['factors'] if v[f]],
                        'Prob': calib(int(CT['H']), round(st['up'] * 100, 1)), 'ProbRaw': round(st['up'] * 100, 1), 'Mean': round(st['m'] * 100, 1),
                        'R60': round(v['r60'] * 100, 1), 'Val20': round(v['val20'] / 1e8, 2),
                        'StopRef': round(close * (1 - MAIN_STOP), 2),
                        '_k': (-st['up'], -st['m'], -v['r60'], c)})
        out.sort(key=lambda x: x['_k'])
        for i, x in enumerate(out, 1):
            x.pop('_k'); x['Rank'] = i
        return out, int(CT['H'])

    # 機率模型共用的 18 個特徵（飆股雷達／中期／長期，與本機 bw_lab.py、pro_lab.py 同口徑）
    FX = {}
    try:
        starts = {}
        for c, fl in flags.items():
            st = [reff(ym) for ym, v in fl.items() if v[0]]
            if st:
                starts[c] = st
        brd = bt[3] / bt[4] if bt[4] else 0.5
        for c, F in feat.items():
            if F['dates'][-1] != asof:
                continue
            fx = bw_features(F, per[c], starts.get(c), asof_d, brd)
            if fx and fx[1] >= MIN_VAL20:
                FX[c] = fx
    except Exception as e:
        log.append(f'模型特徵未產生：{type(e).__name__}: {str(e)[:120]}')

    def model_list(mdl):
        B = mdl['Best']
        cut = min(v for v in (B.get('Stop'), B.get('Trail'), 0.2) if v)
        out = []
        for c, (x, val20) in FX.items():
            s = bw_score(mdl, x)
            close = per[c][-1][4]
            tags = (['營收轉強'] if x[8] else []) + ([f'漲停 {int(x[7])} 次'] if x[7] else []) + (['多頭排列'] if x[13] else []) \
                + (['近52週高'] if x[6] >= 0.95 else []) + (['波動收斂'] if x[5] < -0.3 else [])
            out.append({'Code': c, 'Name': names[c][0], 'Ind': IND.get(c, ''), 'Close': close, 'Factors': tags,
                        'Score': round(s * 100, 2), 'Prob': bw_calib(mdl, s), 'R20': round(x[1] * 100, 1), 'R60': round(x[2] * 100, 1),
                        'Val20': round(val20 / 1e8, 2), 'StopRef': round(close * (1 - cut), 2)})
        out.sort(key=lambda x: (-x['Score'], x['Code']))
        for i, x in enumerate(out, 1):
            x['Rank'] = i
        return out

    pro = {}
    for key, path in (('MAIN2', MAIN_MODEL), ('LONG2', LONG_MODEL)):
        try:
            if path.exists() and FX:
                mdl = json.loads(path.read_text(encoding='utf-8'))
                pro[key] = (mdl, model_list(mdl))
        except Exception as e:
            log.append(f'{key} 模型名單未產生：{type(e).__name__}: {str(e)[:120]}')
    main_list, main_h = [], MAIN_MAXH
    try:
        main_list, main_h = (pro['MAIN2'][1], pro['MAIN2'][0]['H']) if 'MAIN2' in pro else cell_list(MAIN_CELLS)
    except Exception as e:
        log.append(f'主策略名單未產生：{type(e).__name__}: {str(e)[:120]}')
    long_cells = []
    try:
        long_cells = cell_list(LONG_CELLS)[0]
    except Exception as e:
        log.append(f'長期統計表未產生：{type(e).__name__}: {str(e)[:120]}')
    long_list, long_h = long_cells, LONG_MAXH
    if 'LONG2' in pro:
        long_list, long_h = pro['LONG2'][1], pro['LONG2'][0]['H']

    # 高股息個股＋價差：殖利率 >= 5%、有獲利且配發率 <= 90%、20 日均成交值 >= 5,000 萬；
    # 價差面用長期 6 因子組合的 120 日歷史統計（2019–2024，含息還原價）排序，同機率再依殖利率。
    div = None
    try:
        YD = load_yield()
        if YD and (asof_d - date.fromisoformat(YD['Date'])).days <= 7:
            lmap = {x['Code']: x for x in long_cells}
            out = []
            for c, (y, pe, pb) in YD['Rows'].items():
                L_ = lmap.get(c)
                if not L_ or y < DIV_MIN_Y or not pe:
                    continue
                payout = y * pe / 100
                if payout > DIV_MAX_PAYOUT:
                    continue
                out.append({'Code': c, 'Name': L_['Name'], 'Ind': L_['Ind'], 'Close': L_['Close'], 'Yield': round(y, 2),
                            'PE': round(pe, 1), 'PB': (round(pb, 2) if pb else None), 'Payout': round(payout * 100),
                            'Prob': L_['Prob'], 'Mean': L_['Mean'], 'R60': L_['R60'], 'Val20': L_['Val20'], 'Factors': L_['Factors']})
            out.sort(key=lambda x: (-x['Prob'], -x['Yield'], x['Code']))
            for i, x in enumerate(out, 1):
                x['Rank'] = i
            div = {'Date': YD['Date'], 'Markets': YD.get('Markets', []), 'Count': len(out), 'Top': out[:30],
                   'Rule': f'殖利率 ≥ {DIV_MIN_Y:g}%（近一年現金股利 ÷ 股價）、本益比 > 0 且配發率（殖利率 × 本益比）≤ {DIV_MAX_PAYOUT:.0%}、20 日均成交值 ≥ 5,000 萬；依「120 日含息上漲機率」排序（價差面），同機率再比殖利率。',
                   'Note': '殖利率用去年的股利計算，今年可能調整；個股配息多集中在 7～9 月、一年一次。上漲機率為 2019–2024 同條件股票的歷史統計，不是保證。'}
        elif YD:
            log.append(f'殖利率資料過舊（{YD["Date"]}），高股息名單未產生')
    except Exception as e:
        log.append(f'高股息名單未產生：{type(e).__name__}: {str(e)[:120]}')

    # 飆股雷達：前推檢驗（bw_lab.py 2020–2026）每天機率前 5 名有 28% 在 60 日內漲 ≥50%（全市場 11%）
    bw_list, bw_model = [], None
    try:
        if BW_MODEL.exists():
            bw_model = json.loads(BW_MODEL.read_text(encoding='utf-8'))
            for c, (x, val20) in FX.items():
                s = bw_score(bw_model, x)
                close = per[c][-1][4]
                bw_list.append({'Code': c, 'Name': names[c][0], 'Ind': IND.get(c, ''), 'Close': close,
                                'Score': round(s * 100, 2), 'Prob': bw_calib(bw_model, s), 'R20': round(x[1] * 100, 1),
                                'LU20': int(x[7]), 'Rev': bool(x[8]), 'Val20': round(val20 / 1e8, 2),
                                'ExitRef': round(close * (1 - BW_TRAIL), 2)})
            bw_list.sort(key=lambda x: (-x['Score'], x['Code']))
            for i, x in enumerate(bw_list, 1):
                x['Rank'] = i
    except Exception as e:
        log.append(f'飆股雷達未產生：{type(e).__name__}: {str(e)[:120]}')

    # 💎估值選股：同產業相對估值（本益比、淨值比、殖利率、PEG）→ 便宜度；排除虧損／本益比失真／52週低檔／昂貴；
    # 營收轉強＋多頭趨勢兩條件都符合才列入。前推驗證（val_wf2.py，2019–2026 每月底，用當時公布的估值）：120 日超額 +6.1 個百分點、8 年皆正。
    val_rows, val_all = [], {}
    try:
        YD_ = load_yield()
        if YD_ and (asof_d - date.fromisoformat(YD_['Date'])).days <= 7 and combo:
            prev_ym = (asof_d.replace(day=1) - timedelta(days=1)).strftime('%Y%m')
            U = {}
            for c, v in elig.items():
                vy = YD_['Rows'].get(c)
                ind_ = IND.get(c)
                if not vy or not ind_:
                    continue
                y, pe, pb = vy
                ys = [(rev.get(c) or {}).get(ym_add(prev_ym, -k), (None, None))[1] for k in range(12)]
                ys = [x for x in ys if x is not None]
                g12 = max(-50.0, min(100.0, median(ys))) if len(ys) >= 9 else None
                U[c] = {'y': y, 'pe': pe, 'pb': pb, 'ind': ind_, 'g12': g12, 'v': v}
            byind = {}
            for c, u in U.items():
                if u['pe']:
                    byind.setdefault(u['ind'], []).append(u)
            med_ = {k: (median([u['pe'] for u in L_]), median([u['pb'] for u in L_ if u['pb']])) for k, L_ in byind.items()}
            for c, u in U.items():
                mpe, mpb = med_.get(u['ind'], (None, None))
                u['mpe'], u['mpb'] = mpe, mpb
                u['pe_rel'] = u['pe'] / mpe if u['pe'] and mpe else None
                u['pb_rel'] = u['pb'] / mpb if u['pb'] and mpb else None
                u['peg'] = u['pe'] / u['g12'] if u['pe'] and u['g12'] is not None and u['g12'] > 5 else None
            rks = [val_pct_rank({c: u['pe_rel'] for c, u in U.items()}, False), val_pct_rank({c: u['pb_rel'] for c, u in U.items()}, False),
                   val_pct_rank({c: u['y'] for c, u in U.items()}, True), val_pct_rank({c: u['peg'] for c, u in U.items()}, False)]
            for c, u in U.items():
                ps = [r[c] for r in rks if c in r]
                cheap = sum(ps) / len(ps) * 100 if ps else None
                F = feat[c]
                close = per[c][-1][4]
                low52 = F['C'][-1] < 0.75 * max(F['C'][-252:])
                cyc = bool(u['pe'] and (u['pe'] < 6 or (u['pe_rel'] is not None and u['pe_rel'] < 0.35)))
                lab = '虧損' if not u['pe'] else '本益比失真' if cyc else '便宜' if cheap is not None and cheap >= 70 else '昂貴' if cheap is not None and cheap <= 30 else '合理'
                rv_, tr_ = u['v']['REV'], u['v']['TR']
                excl = [x for x, b in (('虧損（無本益比）', not u['pe']), ('本益比低得不正常（景氣高峰／一次性獲利）', cyc), ('股價在 52 週低檔（跌深接刀）', low52)) if b]
                if excl:
                    vd, code_ = '排除：' + '、'.join(excl), 'X'
                elif lab == '昂貴':
                    vd, code_ = '偏貴，不追', 'E'
                elif rv_ and tr_:
                    vd, code_ = '符合：月底選股名單', 'A'
                elif rv_ or tr_:
                    vd, code_ = '差一個條件：缺' + ('多頭趨勢' if rv_ else '營收轉強'), 'B'
                else:
                    vd, code_ = '價格可以但沒動能（價值陷阱風險）', 'C'
                fair = None
                if u['pe'] and u['mpe']:
                    fpe = close / u['pe'] * u['mpe']
                    fpb = close / u['pb'] * u['mpb'] if u['pb'] and u['mpb'] else fpe
                    fair = round(min(close * 1.8, max(close * 0.5, 0.7 * fpe + 0.3 * fpb)), 2)
                ch_ = chip.get(c) or {}
                chips = [k for k, b in (('法人5日買超', (ch_.get('Inst3_5') or 0) > 0), ('千張大戶增加', (ch_.get('Big1000Chg') or 0) > 0),
                                        ('融資減少', (ch_.get('MarginChg') or 0) < 0)) if b]
                rr = lambda x, n=1: round(x, n) if x is not None else None
                val_all[c] = {'Fair': fair, 'Cheap': rr(cheap, 0), 'PE': rr(u['pe']), 'MPE': rr(u['mpe']), 'PB': rr(u['pb'], 2), 'MPB': rr(u['mpb'], 2),
                              'Yld': rr(u['y'], 2), 'G12': rr(u['g12']), 'Lab': lab, 'V': code_, 'Verdict': vd, 'Rev': bool(rv_), 'Tr': bool(tr_),
                              'Low52': bool(low52), 'Chips': chips}
                if code_ == 'A':
                    val_rows.append({'Code': c, 'Name': names[c][0], 'Ind': u['ind'], 'Close': close, 'Fair': fair,
                                     'Up': round((fair / close - 1) * 100) if fair else None, 'Cheap': rr(cheap, 0), 'Lab': lab,
                                     'PE': rr(u['pe']), 'MPE': rr(u['mpe']), 'PB': rr(u['pb'], 2), 'MPB': rr(u['mpb'], 2), 'Yld': rr(u['y'], 2),
                                     'G12': rr(u['g12']), 'Chips': chips, 'Val20': round(u['v']['val20'] / 1e8, 2),
                                     'ExitRef': round(close * (1 - VAL_TRAIL), 2)})
            val_rows.sort(key=lambda x: (-(x['Cheap'] or 0), x['Code']))
            for i, x in enumerate(val_rows, 1):
                x['Rank'] = i
        elif YD_:
            log.append(f'殖利率／本益比資料過舊（{YD_["Date"]}），估值選股未產生')
    except Exception as e:
        log.append(f'估值選股未產生：{type(e).__name__}: {str(e)[:120]}')

    # 漲停隔日沖觀察（理論值）：今日「盤中攻漲停」（收漲停、開盤未漲停），20 日均成交值 >= 5,000 萬，依今日成交值排序。
    # limitup_test.py（2019–2026）：收盤買→隔日開盤賣 每筆平均 +2.2%（未扣成本）、扣成本後勝率 69%；但收漲停多半買單排隊，實際成交率未知。
    luon_list = []
    try:
        for c, rows in per.items():
            if rows[-1][0] != asof or len(rows) < 21:
                continue
            d, o, h, l, cl, ref, v = rows[-1]
            base = ref or rows[-2][4]
            val20 = sum(r[4] * r[6] for r in rows[-20:]) / 20
            if not base or val20 < MIN_VAL20 or cl / base - 1 < 0.095 or o / base - 1 >= 0.095:
                continue
            luon_list.append({'Code': c, 'Name': names[c][0], 'Ind': IND.get(c, ''), 'Close': cl, 'Chg': round((cl / base - 1) * 100, 2),
                              'OpenChg': round((o / base - 1) * 100, 2), 'ValToday': round(cl * v / 1e8, 2), 'Val20': round(val20 / 1e8, 2),
                              'Rev': bool(rev_now.get(c, {}).get('REV'))})
        luon_list.sort(key=lambda x: (-x['ValToday'], x['Code']))
        for i, x in enumerate(luon_list, 1):
            x['Rank'] = i
    except Exception as e:
        log.append(f'漲停隔日沖觀察未產生：{type(e).__name__}: {str(e)[:120]}')

    # 選股：組合搜尋（v5/backtest/combo_search.py，260 組，2019–2024 挑選、2025–2026 驗證）選出的兩組
    picks = None
    try:
        PICK_DEF = [
            {'Key': 'STEADY', 'Name': '穩健組', 'Rule': ['近52週高', '多頭趨勢', '波動收斂', 'ADX上升'],
             'Stats': {'Up60': [55.4, 65.5], 'X60': [3.50, 6.84], 'N': [7649, 1348]}, 'Why': '60 日上漲比例最高的一組'},
            {'Key': 'AGGR', 'Name': '積極組', 'Rule': ['營收轉強', '多頭趨勢', '波動收斂', 'DMI趨勢確認'],
             'Stats': {'Up60': [53.4, 57.3], 'X60': [6.39, 8.78], 'N': [6700, 2052]}, 'Why': '60 日超額報酬最高的一組'}]
        lists = {d['Key']: [] for d in PICK_DEF}
        for c, v in (elig.items() if combo else []):
            F = feat[c]
            pdi, ndi, adxs = dmi_series(F['H'], F['L'], F['C'])
            if adxs[-1] is None or adxs[-6] is None:
                continue
            dit = pdi > ndi and adxs[-1] > 25
            star = macd_hist_pos(F['C'])
            adxup = adxs[-1] > adxs[-6]
            base_item = lambda: {'Code': c, 'Name': names[c][0], 'Ind': IND.get(c, ''), 'Close': per[c][-1][4], 'StopRef': round(per[c][-1][4] * (1 - STOP), 2),
                                 'R60': round(v['r60'] * 100, 1), 'Val20': round(v['val20'] / 1e8, 2), 'ADX': round(adxs[-1], 1),
                                 'PDI': round(pdi, 1), 'NDI': round(ndi, 1), 'Rank': (combo['All'].get(c) or {}).get('Rank'), 'Star': star}
            if v['NH'] and v['TR'] and v['SQ'] and adxup:
                lists['STEADY'].append(base_item())
            if v['REV'] and v['TR'] and v['SQ'] and dit:
                x = base_item(); x['Yoy'] = (rev_now.get(c) or {}).get('Yoy'); lists['AGGR'].append(x)
        for k in lists:
            lists[k].sort(key=lambda x: (not x['Star'], -x['R60'], x['Code']))
        picks = {'Groups': [{**d, 'List': lists[d['Key']][:20], 'Count': len(lists[d['Key']])} for d in PICK_DEF],
                 'Note': '條件定義：近52週高＝收盤 ≥ 近 252 日最高 95%；多頭趨勢＝收盤 > 20 日線 > 60 日線；波動收斂＝布林帶寬 < 近 60 日中位數 × 0.85；'
                         'ADX上升＝ADX(14) 高於 5 日前；DMI趨勢確認＝+DI > -DI 且 ADX > 25；營收轉強＝近 3 月年增率平均上升且營收創 12 月新高（次月 11 日起 75 日內）。'
                         '名單內依 60 日漲幅排序。數字為 2019–2024 建模期 → 2025–2026 驗證期，隔日開盤買、持有 60 日、扣成本 0.485%；60 日超額＝相對同日全市場平均。'
                         '從 260 組中挑出，有選擇偏誤；驗證期偏多頭，實際效果可能略低。'
                         '　✅ 前推驗證（all_wf.py，2020–2026，每年只用以前的資料，成本＋滑價 0.785%）：條件固定、沒有用未來資料建表。穩健組照網站規則（最多 8 檔、盤中 -8% 停損、最長 120 日）2020–2026 年化 36.1%、最大回撤 -35.7%（逐年 +66 +28 -25 +33 +43 +33 +103%）；'
                         '積極組改用紀律規則（20 檔、收盤 -20% 停損、最長 60 日）較好：年化 24.7%、回撤 -37.7%。兩組 7 年每年每天前 10 名 60 日後都贏全市場（穩健組 +1.6～+9.7、積極組 +1.4～+14.1 個百分點）。'}
    except Exception as e:
        log.append(f'選股名單未產生：{type(e).__name__}: {str(e)[:120]}')

    # 當沖統計（隔日 開盤買→收盤賣，扣 0.33%；型態表由 v5/backtest/dt_stats.py 以 2019–2026 官方日資料建立）
    daytrade = None
    try:
        DS = json.loads(DT_STATS.read_text(encoding='utf-8'))
        cells = DS['cells']
        rows_dt = []
        for c, rows in per.items():
            if rows[-1][0] != asof or len(rows) < 21:
                continue
            d, o, h, l, cl, ref, v = rows[-1]
            base = ref or rows[-2][4]
            vm = sum(r[6] for r in rows[-21:-1]) / 20
            val20 = sum(r[4] * r[6] for r in rows[-20:]) / 20
            if not base or h <= l or vm <= 0 or val20 < DT_MIN_VAL20:
                continue
            r_, clv, vr = cl / base - 1, (cl - l) / (h - l), v / vm
            k = dt_bucket(r_, clv, vr)
            if k not in cells:
                continue
            st = dt_merge(cells[k])
            rows_dt.append({'Code': c, 'Name': names[c][0], 'Close': cl, 'Chg': round(r_ * 100, 2), 'VolRatio': round(vr, 2),
                            'Val20': round(val20 / 1e8, 1), 'Pattern': k.replace('|', '・'), **st})
        rows_dt.sort(key=lambda x: (-x['Up2'], -x['Mean'], x['Code']))
        mk = None
        if up_pct is not None:
            mb = '<20%' if up_pct < 0.2 else '20-40%' if up_pct < 0.4 else '40-60%' if up_pct < 0.6 else '60-80%' if up_pct < 0.8 else '>=80%'
            mv = DS['market'][mb]
            mk = {'Bucket': mb, 'Win': round(mv['win'] * 100, 1), 'Mean': round(mv['mean'] * 100, 2), 'Up2': round(mv['h2'] * 100, 1),
                  'Dn2': round(mv['l2'] * 100, 1), 'N': int(mv['n'])}
        short = [x for x in rows_dt if x['Pattern'].startswith('漲停・收高') and x['Pattern'].split('・')[2] in ('量增', '爆量')]
        daytrade = {'Market': mk, 'Top': rows_dt[:12], 'Count': len(rows_dt), 'LimitUpHigh': short[:12],
                    'Rule': '隔日開盤買、收盤賣，扣成本 0.33%；統計 2019–2026 同型態（今日漲跌×收盤位置×量比）、20 日均成交值 ≥ 1 億的歷史結果。',
                    'Finding': '50 種型態扣成本後沒有任何一種「開盤買、收盤賣」兩段期間都賺；全市場平均約 -0.6%／筆，收紅機率約 36%。'
                               '唯一兩段都為正的是反方向：今日漲停、收在高點、帶量的股票，隔日開盤先賣、收盤買回，平均約 +0.3%～+0.5%（未計借券成本與限空措施）。'
                               '　⚠ 前推驗證（all_wf.py，2020–2026，每年只用以前的資料，成本＋滑價 0.785%）：每年用以前的資料挑出「會賺的型態」，隔年 6 年中 4 年反而虧（每筆 -0.3%～-1.5%）。不建議做當沖，本頁只當觀察。'}
    except Exception as e:
        log.append(f'當沖統計未產生：{type(e).__name__}: {str(e)[:120]}')

    # 市場狀態（透明規則，未回測）
    if ma_pct is None:
        state = '資料不足'
    elif ma_pct < 0.30:
        state = '偏弱'
    elif ma_pct >= 0.60:
        state = '偏多'
    else:
        state = '中性'

    entry = None
    try:
        entry = json.loads(ENTRY.read_text(encoding='utf-8'))
    except Exception as e:
        log.append(f'進場方式統計未載入：{type(e).__name__}')
    closes = {c: per[c][-1][4] for c in per if per[c][-1][0] == asof}
    for c, e in stocks.items():
        if c in closes:
            e['Close'] = closes[c]
            F = feat.get(c)
            if F and F['dates'][-1] == asof and len(F['C']) > 21:
                e['Chg'] = round((F['C'][-1] / F['C'][-2] - 1) * 100, 2)
                e['R20'] = round((F['C'][-1] / F['C'][-21] - 1) * 100, 1)
                e['NearHigh'] = round(F['C'][-1] / max(F['H'][-252:]) * 100, 1)

    # 產業分類（官方產業別，取自公開資訊觀測站月營收彙總表）
    sectors = None
    try:
        for lst in [s1, s2] + ([combo['Top']] if combo else []) + ([daytrade['Top'], daytrade['LimitUpHigh']] if daytrade else []):
            for x in lst:
                x['Ind'] = IND.get(x['Code'], '')
        agg = {}
        crank = combo['All'] if combo else {}
        for c, F in feat.items():
            ind = IND.get(c)
            if not ind or F['dates'][-1] != asof or len(F['C']) < 21:
                continue
            g = agg.setdefault(ind, {'Ind': ind, 'N': 0, 'Up': 0, 'LU': 0, 'r1': [], 'r20': [], 'top': []})
            g['N'] += 1
            r1 = F['C'][-1] / F['C'][-2] - 1
            g['r1'].append(r1); g['r20'].append(F['C'][-1] / F['C'][-21] - 1)
            g['Up'] += r1 > 0.0005
            g['LU'] += bool(F['LU'][-1])
            if c in crank and crank[c]['Rank'] <= 50:
                g['top'].append((crank[c]['Rank'], c, names[c][0]))
        rows_s = []
        for g in agg.values():
            if g['N'] < 3:
                continue
            rows_s.append({'Ind': g['Ind'], 'N': g['N'], 'Chg': round(sum(g['r1']) / len(g['r1']) * 100, 2), 'UpPct': round(g['Up'] / g['N'] * 100),
                           'R20': round(sum(g['r20']) / len(g['r20']) * 100, 1), 'LimitUp': g['LU'], 'Top50': len(g['top']),
                           'TopNames': [f'{c} {n}' for _, c, n in sorted(g['top'])[:4]]})
        rows_s.sort(key=lambda x: (-x['Top50'], -x['Chg']))
        sectors = rows_s
    except Exception as e:
        log.append(f'產業分類未產生：{type(e).__name__}: {str(e)[:100]}')
    timing = None
    try:
        TS = json.loads(TIMING.read_text(encoding='utf-8'))
        if ma_pct is not None:
            v = ma_pct * 100
            z = next(z for z in TS['zones'] if z['lo'] <= v < z['hi'])
            timing = {'Zone': z['name'], 'Key': z['key'], 'AboveMA20Pct': round(v, 1), 'Zones': TS['zones'], 'S2Trend': TS['s2_trend'], 'Notes': TS['notes'] + ' 前推逐年（all_wf.py）：恐慌區 2020–2026 每年全市場 60 日後平均都為正（+2.5%～+22%），7 年中 5 年是五區最高或並列最高；過熱區 2024–2025 轉為負，偏弱～偏強三區 2022 年都虧。', 'Source': TS['source']}
    except Exception as e:
        log.append(f'進場時機未產生：{type(e).__name__}: {str(e)[:100]}')
    window = None
    if latest_ym:
        rd = reff(latest_ym)
        window = {'RevYM': latest_ym, 'From': rd.isoformat(), 'To': (rd + timedelta(days=7)).isoformat(), 'Active': 0 <= (asof_d - rd).days <= 7}
    pk = {g['Key']: g['List'][:10] for g in (picks or {}).get('Groups', [])}
    val_sig = False
    try:
        old_rows = list(csv.DictReader(PAPER.open(encoding='utf-8'))) if PAPER.exists() else []
        val_sig = bool(val_rows) and val_signal_day(asof, old_rows)
    except Exception as e:
        log.append(f'估值選股日判斷失敗：{type(e).__name__}')
    paper_rows = paper_record(asof, {**({'MAIN2': pro['MAIN2'][1][:pro['MAIN2'][0]['Best']['TopK']]} if 'MAIN2' in pro else {'MAIN': main_list[:MAIN_RECORD]}),
                                    **({'LONG2': pro['LONG2'][1][:pro['LONG2'][0]['Best']['TopK']]} if 'LONG2' in pro else {'LONG': long_list[:MAIN_RECORD]}), 'LUON': luon_list[:LUON_RECORD], 'BW': bw_list[:BW_TOP], **({'VAL': val_rows} if val_sig else {}), 'TOP': (combo['Top'][:20] if combo else []), 'S1': s1, 'S2': s2, 'STEADY': pk.get('STEADY', []), 'AGGR': pk.get('AGGR', [])}) if not a.asof else []
    paper = paper_eval(paper_rows, days, feat, per)
    def pro_out(key, term, paper_rows):
        """中期／長期獲利模型：依模型 Best 設定（前K名、持股數、出場）做紙上追蹤與明日可買。"""
        mdl, lst = pro[key]
        B = mdl['Best']
        stop, trail, maxh, maxpos, topk = B.get('Stop'), B.get('Trail'), int(B['MaxH']), int(B['MaxPos']), int(B['TopK'])
        pm = paper_main(paper_rows, days, feat, per, lst[:topk], key, maxh, maxpos, stop, trail, 0)
        paper[key[:-1]] = {k: v for k, v in pm.items() if k not in ('Holdings', 'Buy', 'Free')}
        ex = '、'.join(([f'收盤跌破進場價 -{int(stop * 100)}%'] if stop else []) + ([f'收盤從持有期間最高收盤回落 {int(trail * 100)}%'] if trail else []))
        cut = int(min(v for v in (stop, trail, 0.2) if v) * 100)
        thr = int(round(mdl['Thr'] * 100))
        return {'Name': '獲利模型版', 'Term': term, 'H': maxh, 'Count': len(lst), 'Top': lst[:30], 'Buy': pm['Buy'], 'Free': pm['Free'],
                'Holdings': pm['Holdings'], 'MaxPos': maxpos, 'TrainedTo': mdl.get('TrainedTo'),
                'Badge': f'前推年化約 {B["CAGR"]:.0f}%・最大回撤約 {B["MDD"]:.0f}%（含滑價）',
                'Short': f'最多 {maxpos} 檔、每檔約 {100 // maxpos}% 資金；每天只從機率前 {topk} 名依序補空位；隔日開盤買（開盤漲 ≥ 9.5% 不買）；{ex}，或持有滿 {maxh} 個交易日，隔日開盤賣。',
                'RefLabel': f'出場參考 -{cut}%', 'RefNote': (f'出場參考以今日收盤估算；進場後出場價取「進場價 × {1 - stop:g}」與「持有期間最高收盤 × {1 - trail:g}」較高者，股價創高時跟著上移。' if stop and trail
                            else f'出場參考以今日收盤估算；進場後改用「持有期間最高收盤 × {1 - trail:g}」，股價創高時出場價跟著上移。' if trail
                            else f'停損參考以今日收盤估算；實際停損價＝進場價 × {1 - stop:g}。'),
                'ProbLabel': f'{mdl["H"]} 日後漲 ≥{thr}% 機率',
                'Rules': [f'選股：20 日均成交值 ≥ 5,000 萬；18 個價量／營收特徵的機率模型（目標「{mdl["H"]} 日後漲 ≥{thr}%」），每天依機率排序，只取前 {topk} 名',
                          f'持股：最多 {maxpos} 檔，每檔約 {100 // maxpos}% 資金，全額投入（{term}用自己的一筆資金）',
                          '進場：訊號隔日開盤買；開盤漲 ≥ 9.5% 不買；已持有的不重複買',
                          f'出場：{ex} → 隔日開盤賣；否則最多持有 {maxh} 個交易日 → 隔日開盤賣',
                          '紀律：不追加、不攤平、不因消息提早賣；單年可能虧 2～3 成，資金要能放得住'],
                'Backtest': f'前推檢驗（pro_lab.py，每年只用前一年以前的資料訓練再交易，成本 0.485%＋滑價 0.3%）：32 種操作方式中獲利最高者。'
                            f'2020–2026 年化約 {B["CAGR"]}%、最大回撤約 {B["MDD"]}%；2021–2026 年化約 {B["CAGR21"]}%；2025–2026 年化約 {B["CAGR25"]}%。'
                            f'逐年：{B.get("Years") or PRO_YEARS.get(key, "—")}。勝率約 {B["Win"]:.0f}%，靠少數大賺的單子拉高報酬。機率已依前推實測校正。模型訓練資料到 {mdl.get("TrainedTo", "?")}，之後每月用新資料重新訓練。回測不保證未來。'}

    main = None
    try:
        if not paper_rows and PAPER.exists():
            with PAPER.open(encoding='utf-8') as fh:
                paper_rows = list(csv.DictReader(fh))
        if 'MAIN2' in pro:
            main = pro_out('MAIN2', '中期', paper_rows)
        else:
            pm = paper_main(paper_rows, days, feat, per, main_list)
            paper['MAIN'] = {k: v for k, v in pm.items() if k not in ('Holdings', 'Buy', 'Free')}
            main = {'Name': '多因子紀律版', 'Term': '中期', 'H': main_h, 'Count': len(main_list), 'Top': main_list[:30], 'Buy': pm['Buy'], 'Free': pm['Free'],
                    'Holdings': pm['Holdings'], 'MaxPos': MAIN_MAXPOS,
                    'Badge': '前推年化約 16%・最大回撤約 -37%（含滑價）',
                    'Rules': [f'選股：4 碼普通股、20 日均成交值 ≥ 5,000 萬；依 6 因子組合（近52週高、營收轉強、多頭趨勢、強於大盤、近20日漲停、波動收斂）2019–2024 的 {main_h} 日上漲機率排序',
                              '持股：最多 20 檔，每檔約 5% 資金，全額投入',
                              '進場：訊號隔日開盤買；開盤漲 ≥ 9.5% 不買；同一檔 20 個交易日內不重複買',
                              f'出場：收盤跌破進場價 -20% → 隔日開盤賣；否則持有滿 {MAIN_MAXH} 個交易日 → 隔日開盤賣',
                              '紀律：不追加、不攤平、不因消息提早賣，只照上面規則'],
                    'Backtest': f'前推檢驗（lab_test.py，最接近真實）：每年只用前一年以前的資料建表再交易，2020–2026 年化約 18%、加滑價 0.3% 後約 16%，最大回撤約 -37%，2022 年 -16%；同期大盤等權 13%、回撤 -31%。舊版「年化 33%」是建表和測試期重疊造成的高估，已停用。上漲機率已依前推實測校正（原始統計 60% 以上，實際約 54%）。回測不保證未來。'}
    except Exception as e:
        log.append(f'主策略追蹤未產生：{type(e).__name__}: {str(e)[:120]}')
    long_ = None
    try:
        if not paper_rows and PAPER.exists():
            with PAPER.open(encoding='utf-8') as fh:
                paper_rows = list(csv.DictReader(fh))
        if 'LONG2' in pro:
            long_ = pro_out('LONG2', '長期', paper_rows)
        else:
            pl = paper_main(paper_rows, days, feat, per, long_list, 'LONG', LONG_MAXH)
            paper['LONG'] = {k: v for k, v in pl.items() if k not in ('Holdings', 'Buy', 'Free')}
            long_ = {'Name': '多因子穩健版', 'Term': '長期', 'H': long_h, 'Count': len(long_list), 'Top': long_list[:30], 'Buy': pl['Buy'], 'Free': pl['Free'],
                     'Holdings': pl['Holdings'], 'MaxPos': MAIN_MAXPOS,
                     'Badge': '⭐最佳・前推年化約 20%・最大回撤約 -33%（含滑價）',
                     'Rules': [f'選股：同主策略的 6 因子組合，改依 2019–2024 的 {long_h} 日上漲機率排序',
                               '持股：最多 20 檔，每檔約 5% 資金（用另一筆資金，不和中期主策略共用）',
                               '進場：訊號隔日開盤買；開盤漲 ≥ 9.5% 不買；同一檔 20 個交易日內不重複買',
                               f'出場：收盤跌破進場價 -20% → 隔日開盤賣；否則持有滿 {LONG_MAXH} 個交易日 → 隔日開盤賣',
                               '紀律：不追加、不攤平、不因消息提早賣，只照上面規則'],
                     'Backtest': f'前推檢驗（lab_test.py，最接近真實）：2020–2026 年化約 20.5%、加滑價 0.3% 後約 19.7%，最大回撤約 -33%，2022 年 -21%；2025–2026 年化 14%、回撤 -19%。三個策略中前推表現最好，但仍可能與 0050 相當，第二輪實驗比較中。上漲機率已校正：原始 60% 以上的實際約 58%，其餘約 49%。回測不保證未來。'}
    except Exception as e:
        log.append(f'長期追蹤未產生：{type(e).__name__}: {str(e)[:120]}')
    bw = None
    try:
        if bw_model:
            if not paper_rows and PAPER.exists():
                with PAPER.open(encoding='utf-8') as fh:
                    paper_rows = list(csv.DictReader(fh))
            pb = paper_main(paper_rows, days, feat, per, bw_list[:BW_TOP], 'BW', BW_MAXH, BW_MAXPOS, None, BW_TRAIL)
            paper['BW'] = {k: v for k, v in pb.items() if k not in ('Holdings', 'Buy', 'Free')}
            B = bw_model.get('Backtest', {})
            bw = {'Name': '飆股雷達', 'H': BW_MAXH, 'Count': len(bw_list), 'Top': bw_list[:BW_TOP], 'Buy': pb['Buy'], 'Free': pb['Free'],
                  'Holdings': pb['Holdings'], 'MaxPos': BW_MAXPOS, 'Trail': int(BW_TRAIL * 100), 'TrainedTo': bw_model.get('TrainedTo'),
                  'Badge': f'前推年化約 {B.get("CAGR", "?")}%・回撤約 {B.get("MDD", "?")}%',
                  'Rules': ['選股：20 日均成交值 ≥ 5,000 萬；18 個價量／營收特徵的機率模型，每天依「60 日內漲 ≥50% 機率」排序，列前 10 名',
                            f'持股：最多 {BW_MAXPOS} 檔，每檔約 20% 資金',
                            '進場：訊號隔日開盤買（開盤漲 ≥ 9.5% 不買）；同一檔 20 個交易日內不重複買',
                            f'出場：收盤從持有期間最高收盤回落 {int(BW_TRAIL*100)}% → 隔日開盤賣；否則最多持有 {BW_MAXH} 個交易日',
                            '紀律：不設固定停損（回測停損反而較差），但單筆可能先跌 15% 以上，部位要小'],
                  'Backtest': f'前推檢驗（bw_lab.py，每年只用前一年以前的資料訓練）：每天機率前 5 名有 {B.get("Top5Hit", "?")}% 在 60 日內漲 ≥50%（全市場 {B.get("MktHit", "?")}%）。'
                              f'帳戶 2020–2026 年化約 {B.get("CAGR", "?")}%、最大回撤約 {B.get("MDD", "?")}%；去掉 2020 年的 2021–2026 年化約 {B.get("CAGR21", "?")}%。'
                              '勝率約 4 成、靠少數大漲股獲利；約 6 成股票持有期間曾先跌 15%。成本 0.485%＋滑價 0.3%。回測不保證未來。'}
    except Exception as e:
        log.append(f'飆股雷達追蹤未產生：{type(e).__name__}: {str(e)[:120]}')
    dark = None
    try:
        drows = []
        for c, F in feat.items():
            if F['dates'][-1] != asof or len(F['C']) < MIN_BARS or c not in names:
                continue
            C = F['C']
            val20 = sum(F['VAL'][-20:]) / 20
            if val20 < MIN_VAL20 or len(C) < 121:
                continue
            ma20, ma60 = sum(C[-20:]) / 20, sum(C[-60:]) / 60
            rv = rev_now.get(c)
            lo252 = min(C[-252:])
            if not (C[-1] < ma20 < ma60) or (rv and rv['REV']) or C[-1] > lo252 * 1.05:
                continue
            close = per[c][-1][4] if per and c in per else round(C[-1], 2)
            drows.append({'Code': c, 'Name': names[c][0], 'Ind': IND.get(c, ''), 'Close': close, 'R20': round((C[-1] / C[-21] - 1) * 100, 1),
                          'R60': round((C[-1] / C[-61] - 1) * 100, 1), 'Low252': round((C[-1] / lo252 - 1) * 100, 1),
                          'Yoy': (round(rv['Yoy'], 1) if rv and rv.get('Yoy') is not None else None),
                          'CoverRef': round(close * (1 + DARK_STOP), 2), 'Val20': round(val20 / 1e8, 2)})
        drows.sort(key=lambda x: (x['R20'], x['Code']))
        for i, x in enumerate(drows, 1):
            x['Rank'] = i
        dark = {'Name': '暗黑放空', 'Count': len(drows), 'Top': drows[:DARK_TOP], 'MaxPos': DARK_MAXPOS, 'Stop': int(DARK_STOP * 100), 'H': DARK_MAXH,
                'Badge': '避險用・單獨做年化約 1%・搭配多頭 80／20 回撤 -24%→-15%',
                'Rules': ['條件：空頭排列（收盤 < 20 日線 < 60 日線）＋營收沒有轉強＋收盤在 52 週最低價 5% 以內；20 日均成交值 ≥ 5,000 萬',
                          f'選股：符合者依 20 日跌幅排序（跌最多的在前），列前 {DARK_TOP} 名；放空最多 {DARK_MAXPOS} 檔、每檔約 20% 的放空資金',
                          '進場：訊號隔日開盤放空（開盤跌停空不到就跳過）；需要信用帳戶、該股可融券',
                          f'回補：盤中漲到放空價 +{int(DARK_STOP*100)}% 就回補（軋空停損，跳空用開盤價）；否則最多 {DARK_MAXH} 個交易日回補；股東會、除權息前會被強制回補',
                          '用法：搭配多頭整套（飆股＋穩健＋估值）用，放空資金占總資金 20%～30%；單獨做幾乎不賺'],
                'Backtest': '前推驗證（dark_lab.py，2020–2026，成本含融券手續費＋滑價約 0.87%）：單獨放空帳戶年化約 1%、最大回撤約 -36%（128 組設定只有 2 組為正）。'
                            '搭配多頭整套：只做多 42.2%／-23.9%（2022 年 -14%）；多 80／空 20 為 34.8%／-14.6%（2022 年 -7.5%）；多 70／空 30 為 30.8%／-11.9%（2022 年 -4.3%）。'
                            '放空設定是從 128 組中挑最好的，數字偏樂觀。機率模型（預測崩跌）會挑到波動大、反而常大漲的股票，已淘汰。回測不保證未來。'}
    except Exception as e:
        log.append(f'暗黑放空未產生：{type(e).__name__}: {str(e)[:120]}')
    val = None
    try:
        if val_all:
            if not paper_rows and PAPER.exists():
                with PAPER.open(encoding='utf-8') as fh:
                    paper_rows = list(csv.DictReader(fh))
            pv = paper_main(paper_rows, days, feat, per, val_rows if val_sig else [], 'VAL', VAL_MAXH, VAL_MAXPOS, None, VAL_TRAIL, 0)
            paper['VAL'] = {k: v for k, v in pv.items() if k not in ('Holdings', 'Buy', 'Free')}
            cnt = {}
            for x in val_all.values():
                cnt[x['V']] = cnt.get(x['V'], 0) + 1
            val = {'Name': '估值選股', 'SignalDay': val_sig, 'Count': len(val_rows), 'Top': val_rows[:40], 'Buy': pv['Buy'], 'Free': pv['Free'],
                   'Holdings': pv['Holdings'], 'MaxPos': VAL_MAXPOS, 'Trail': int(VAL_TRAIL * 100), 'H': VAL_MAXH, 'Stats': cnt, 'All': val_all,
                   'Badge': '前推年化約 33%・最大回撤約 -19%（含滑價）',
                   'Rules': ['估值：每檔和同產業比本益比、股價淨值比，加上殖利率、本益比÷營收成長（PEG），四項排名平均成「便宜度」0～100：≥70 便宜、≤30 昂貴、其餘合理',
                             '排除：虧損股、本益比低得不正常（<6 倍或低於同業 35%，多半是景氣高峰或一次性獲利）、股價低於 52 週高點 75%（跌深接刀）、昂貴股',
                             '條件：營收轉強（近 3 月年增率上升＋營收創 12 月新高）＋多頭趨勢（收盤 > 20 日線 > 60 日線），兩個都要符合',
                             f'選股：每月最後一個交易日收盤後，符合者依便宜度排序，補滿空位；持股最多 {VAL_MAXPOS} 檔、每檔約 7% 資金',
                             f'出場：收盤從持有期間最高收盤回落 {int(VAL_TRAIL*100)}% → 隔日開盤賣；否則最多持有 {VAL_MAXH} 個交易日',
                             '籌碼（法人買超、千張大戶增加、融資減少）只列參考：沒有歷史資料，未驗證'],
                   'Backtest': '前推驗證（val_hist.py 下載 2018–2026 每月底證交所／櫃買中心公布的本益比、淨值比、殖利率；val_wf.py、val_wf2.py；門檻事先固定、成本 0.485%＋滑價 0.3%）：'
                               '符合名單 120 日後平均贏全市場 6.1 個百分點，2019–2026 每年都贏；帳戶 2020–2026 年化 33.4%、最大回撤 -19.0%，2021–2026 年化 32.6%，2022 年 -5%（大盤 -8%）。'
                               '重點：估值本身不會讓股票漲（只看便宜的股票平均沒有贏），報酬主要來自「營收轉強＋多頭趨勢」；估值的作用是避開昂貴與接刀子，讓回撤從 -28% 降到 -19%。'
                               '「股價在 52 週低檔」的股票即使有兩條件，之後平均也輸大盤。產業分類用目前分類；合理價為同業倍數換算的參考值，未單獨驗證。回測不保證未來。'}
    except Exception as e:
        log.append(f'估值選股追蹤未產生：{type(e).__name__}: {str(e)[:120]}')
    luon = None
    try:
        if not paper_rows and PAPER.exists():
            with PAPER.open(encoding='utf-8') as fh:
                paper_rows = list(csv.DictReader(fh))
        le = luon_eval(paper_rows, feat)
        paper['LUON'] = {k: v for k, v in le.items() if k != 'Recent'}
        luon = {'Term': '短期', 'Today': luon_list[:LUON_RECORD], 'Count': len(luon_list), 'Eval': le,
                'Rule': '今天收漲停、但開盤時還沒漲停（盤中攻上）；20 日均成交值 ≥ 5,000 萬；依今天成交值排序。理論操作：收盤價買、隔天開盤賣。',
                'Backtest': '2019–2026：收在漲停的 21,429 筆，收盤買→隔天開盤賣 每筆平均 +2.2%（未扣成本），但這假設收盤都買得到。實際可做的版本（touch_test.py：盤中一碰漲停就用漲停價買，包含之後打開沒收住的 34%）共 32,617 筆，隔天開盤賣每筆平均只有 +0.31%，低於成本 0.485%，扣成本後勝率 49%；打開沒收住的平均 -3.3%。結論：實際操作不賺錢，本層只做觀察。',
                'Warning': '回測結論：實際做得到的隔日沖（碰到漲停就買）每筆 +0.31%，低於成本 0.485%，長期是虧錢的。漂亮的 +2.2% 只存在於「收盤買不到」的鎖死漲停股。此名單僅供觀察、驗證，不要實際買進。'}
    except Exception as e:
        log.append(f'漲停隔日沖觀察追蹤未產生：{type(e).__name__}: {str(e)[:120]}')
    ann_last = max((x['Date'] for x in ann_all), default=None)  # 官方 OpenAPI 可能延後一天，取最近一個有資料的發言日
    ann_today = [x for x in ann_all if x['Date'] == ann_last]

    rep = {
        'AsOfDate': asof, 'GeneratedTaipei': now.isoformat(timespec='seconds'), 'Sources': status,
        'Market': {'State': state, 'StateRule': '站上 20 日均線股票比例：<30% 偏弱、30～60% 中性、≥60% 偏多（描述用，未回測）',
                   'UpPct': round(up_pct * 100, 1) if up_pct is not None else None, 'UpPctRank': pct_rank(up_series, up_pct) if up_pct is not None else None,
                   'AboveMA20Pct': round(ma_pct * 100, 1) if ma_pct is not None else None, 'AboveMA20Rank': pct_rank(ma_series, ma_pct) if ma_pct is not None else None,
                   'Up': bt[0], 'Down': bt[1], 'N': bt[2], 'LimitUp': bt[5], 'EqualWeightRet': ew, 'RankDays': len(up_series),
                   'Series': [[d, round(u * 100, 1)] for d, u in up_series[-60:]],
                   'Policy': {k: v[:6] for k, v in policy.items()}},
        'Revenue': {'LatestYM': latest_ym, 'Months': len(rev_months_have()), 'S1Window': window, 'Flagged': sum(1 for v in rev_now.values() if v['REV'])},
        'Rules': {'S1': '營收剛轉強（近 3 月年增率平均上升＋營收創 12 月新高，次月 11 日起 7 日內）＋前 5 日漲停過；依 20 日漲幅排序',
                  'S2': '營收轉強（75 日內有效）＋收盤 ≥ 52 週高 95%；依 60 日漲幅排序',
                  'Common': '20 日均成交值 ≥ 5,000 萬；隔日開盤買，開盤漲 ≥9.5% 不買；停損 -8%（盤中觸及），不設停利，最長 120 日；每筆風險 1% → 部位約資金 12.5%，最多 8 檔',
                  'Backtest': '前推驗證（all_wf.py，2020–2026，每年只用以前的資料，成本＋滑價 0.785%）：照上面規則（8 檔、-8% 停損、120 日）S1 年化 18.9%、最大回撤 -55%，S2 年化 14.0%、回撤 -58%；改用紀律規則（20 檔、收盤 -20% 停損、最長 60 日）S1 32.8%／-45%、S2 29.6%／-43%，較好。'
                              'S1 近兩年轉弱（2025 年 -10%，2026 年訊號 60 日後平均輸全市場 2.7 個百分點）；S2 2025–2026 年化 45%。舊版「S1 年化 44%」是挑規則時的高估，已更正。勝率約 2 成，靠少數大賺。'},
        'S1': s1, 'S2': s2, 'S1Count': s1_all, 'S2Count': s2_all,
        'Announcements': ann_today[:200], 'Headlines': heads[:60],
        'Paper': paper,
        'DayTrade': daytrade,
        'Combo': combo,
        'Timing': timing,
        'Sectors': sectors,
        'Picks': picks,
        'Main': main,
        'Val': val,
        'Dark': dark,
        'Long': long_,
        'Luon': luon,
        'BW': bw,
        'Div': div,
        'Entry': entry,
        'Note': '消息面為關鍵字判讀，未經回測，僅供參考；名單非保證獲利。',
        'Log': log, 'Stocks': stocks,
    }
    atomic_write(OUT, (json.dumps(rep, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8'))
    for x in log:
        print(x)
    print(f'INTEL OK {asof} 市場={state} 上漲比例={rep["Market"]["UpPct"]}%(排名 {rep["Market"]["UpPctRank"]}) '
          f'S1={s1_all} S2={s2_all} 營收最新={latest_ym} 重大訊息={len(ann_today)} 新聞={len(heads)}')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as e:
        print('YHTIS INTEL ABORT（已發布檔案未更動）: ' + type(e).__name__ + ': ' + str(e), file=sys.stderr)
        sys.exit(2)
