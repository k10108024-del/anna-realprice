# -*- coding: utf-8 -*-
"""
實價登錄「查房價」資料產生器（中彰投，按行政區拆檔）
======================================================
從內政部開放資料下載台中市、彰化縣、南投縣近兩年的買賣資料，
每個行政區存成一個小檔，網頁選到哪一區才下載那一區，網站才不會變慢。

產出：
  data/index.js       縣市與行政區目錄
  data/B-01.js ...    各行政區的成交清單（前 12 欄）
  data/B-01-d.js ...  明細欄位（點開某一筆、或用電梯／管理組織篩選時才載入）＋歷次標記
  data/B-01-x-0.js …  土地／建物／車位附表，每 400 筆一個檔（附表很大，點開某一筆只讀那一片）
  data/h/*.js         歷次（build_history.py）
  data/summary.json   各行政區近 12 個月行情摘要（官網 worker 寫進實價登錄頁，給搜尋引擎、AI 讀）
由 tools/update.py 呼叫
"""
import csv, io, json, os, re, datetime, statistics, urllib.request
from build_home import BAD, cn_num, roc_to_date, FW
import lvr, build_history

# 2026-11-15 擴全台（原本只有中彰投 B、N、M；網頁縣市選單照這個順序，中彰投排前面）
_C = [('B', '台中市'), ('N', '彰化縣'), ('M', '南投縣'), ('A', '台北市'), ('F', '新北市'), ('C', '基隆市'), ('H', '桃園市'),
      ('O', '新竹市'), ('J', '新竹縣'), ('K', '苗栗縣'), ('P', '雲林縣'), ('I', '嘉義市'), ('Q', '嘉義縣'), ('D', '台南市'),
      ('E', '高雄市'), ('T', '屏東縣'), ('G', '宜蘭縣'), ('U', '花蓮縣'), ('V', '台東縣'), ('X', '澎湖縣'), ('W', '金門縣'), ('Z', '連江縣')]
COUNTIES = [(c, n, list(dict.fromkeys([n.replace('台', '臺'), n]))) for c, n in _C]
QUARTERS = 8          # 抓幾季（兩年，給走勢圖用）
X_CHUNK = 400         # 附表每幾筆切一個檔
OUT_DIR = os.path.join(os.path.dirname(__file__), '..', 'data')
M2_TO_PING = 0.3025

# 型態代碼（網頁用同一份順序）
TYPES = ['透天', '華廈', '大樓', '公寓', '套房', '店面', '辦公', '廠房', '其他', '土地']


def type_of(x):
    if x['交易標的'] == '土地':
        return 9
    b = x['建物型態']
    for key, code in (('透天', 0), ('華廈', 1), ('住宅大樓', 2), ('公寓', 3), ('套房', 4),
                      ('店面', 5), ('辦公', 6), ('工廠', 7), ('廠辦', 7), ('倉庫', 7)):
        if b.startswith(key):
            return code
    return 8


def road_of(addr, names, district):
    """路段：門牌只留到路／街／巷弄（行情分析的路段比較、AI 小幫手用；完整門牌另外放第 11 欄）"""
    a = addr.translate(FW)
    for n in names + [district]:
        a = a.replace(n, '')
    a = re.sub('[-]', '', a)   # 地政造字，瀏覽器顯示不出來
    m = (re.match(r'(.+?(?:路|街|大道)(?:[一二三四五六七八九十]+段)?(?:\d+巷)?(?:\d+弄)?)', a)
         or re.match(r'(\D+?巷(?:\d+弄)?)', a))
    if m:
        return m.group(1)
    m = re.match(r'(\D+?段)', a)            # 土地只有地段，例如「成功段」
    return m.group(1) if m else ''


def zone_of(x):
    """使用分區：都市土地寫分區（住宅區、商業區…），非都市土地寫編定（乙種建築用地…）。"""
    z = (x['都市土地使用分區'] or '').replace('都市：', '').replace('其他:', '')
    if z:
        return z
    return '／'.join(v for v in (x['非都市土地使用分區'], x['非都市土地使用編定']) if v)


def slim(r):
    """明細欄位瘦身：12.0 寫成 12、「0」寫成空字串，尾端的空值省略。"""
    r = [int(v) if isinstance(v, float) and v.is_integer() else v for v in r]
    r = ['' if v == '0' else v for v in r]
    while r and r[-1] in ('', 0):
        r.pop()
    return r


def land_no(code):
    """地號 00410000 → 41；00410001 → 41-1"""
    if not code or not code.isdigit() or len(code) != 8:
        return code or ''
    m, sub = int(code[:4]), int(code[4:])
    return f'{m}-{sub}' if sub else f'{m}'


def attach_zone(z):
    """附表的使用分區：「非都市：鄉村區 ; 非都市編定：乙種建築用地」→「鄉村區／乙種建築用地」；「都市：其他:住宅區」→「住宅區」
    （網頁看到有「／」就當非都市，分兩行寫回「非都市：…」「非都市編定：…」）"""
    z = (z or '').strip()
    if z.startswith('非都市'):
        parts = [p.split('：', 1)[-1].strip() for p in z.split(';') if p.strip()]
        return '／'.join(p for p in parts if p)
    return z.replace('都市：', '', 1).replace('其他:', '').strip()


def attach_rows(k, attach):
    """一筆成交的三份附表 → [土地明細, 建物明細, 車位明細]（都沒有就是空陣列）"""
    lands = [[(a['土地位置'] or '') + (land_no(a.get('地號')) + '地號' if a.get('地號') else ''),
              round(num(a['土地移轉面積平方公尺']) * M2_TO_PING, 2),
              attach_zone(a['使用分區或編定']),
              f"{a['權利人持分分子']}/{a['權利人持分分母']}" if a.get('權利人持分分母') and a['權利人持分分母'] != '1' else '全部',
              a.get('移轉情形') or '']
             for a in attach.get('land', {}).get(k, [])]
    blds = [[a['建物分層'] or '', round(num(a['建物移轉面積平方公尺']) * M2_TO_PING, 2), a['主要用途'] or '', a['主要建材'] or '',
             a['建築完成日期'] or '', a['總層數'] or '', a['屋齡'] or '', a.get('移轉情形') or '']
            for a in attach.get('build', {}).get(k, [])]
    parks = [[a['車位類別'] or '', round(num(a['車位價格']) / 10000, 1), round(num(a['車位面積平方公尺']) * M2_TO_PING, 2), a['車位所在樓層'] or '']
             for a in attach.get('park', {}).get(k, [])]
    return [lands, blds, parks]


def num(v):
    try:
        return float(v or 0)
    except ValueError:
        return 0.0


SUM_TYPES = [0, 1, 2, 3, 9]   # 行情摘要列哪些型態：透天、華廈、大樓、公寓、土地
SUM_MIN_N = 5                  # 筆數少於這個不列中位數（跟網頁總覽一樣）


def digest(dists_rows, latest):
    """行情摘要（官網實價登錄頁寫進網頁給搜尋引擎、AI 讀）：各行政區近 12 個月、各型態的筆數與單價中位數。
    含車位又沒有單獨標價的成交單價會偏低，不算進中位數（同網頁「只看單價可比」）；特殊交易（第 16 欄）整筆不算。"""
    m = latest.year * 12 + latest.month - 1 - 11   # 最新成交月份往回 11 個月，共 12 個月
    start = f'{m // 12}{m % 12 + 1:02d}01'
    out = []
    for name, lst in dists_rows:
        year = [r for r in lst if r[0] >= start and not r[16]]
        types = []
        for t in SUM_TYPES:
            v = sorted(r[4] for r in year if r[1] == t and r[4] > 0 and not (r[10] and not r[15] > 0))
            if len(v) >= SUM_MIN_N:
                types.append({'t': TYPES[t], 'n': len(v), 'med': round(statistics.median(v), 1)})
        out.append({'name': name, 'n': len(year), 'types': types})
    return out


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    index = {'updated': datetime.date.today().isoformat(), 'types': TYPES, 'counties': []}
    latest = None
    all_dists = []   # (縣市, [(行政區, 成交列)…])，給行情摘要用
    for code, cname, names in COUNTIES:
        attach = {}
        rows = lvr.load_county(code, QUARTERS, attach)
        hist = build_history.merge(code, names, rows)   # 歷次累積檔（2012 年起）合併這次讀到的成交

        seen, by_dist = set(), {}
        for x in rows:
            if x['編號'] in seen:
                continue
            seen.add(x['編號'])
            # 2026-12-02 特殊交易不再排除：列表照列並標「特殊交易」，統計（中位數、行情摘要）才排除
            if x['交易標的'] == '車位' or not x['單價元平方公尺']:
                continue
            d = roc_to_date(x['交易年月日'])
            if not d or d > datetime.date.today():   # 2026-11-15 全台後遇到日期打錯成未來（屏東 117 年），會把整個期間往後推
                continue
            latest = max(latest or d, d)
            t = type_of(x)
            built = roc_to_date(x['建築完成年月'])
            age = round((d - built).days / 365.25) if built and t != 9 else None
            if age is not None and age < 0:   # 預售屋：簽約時還沒蓋好，屋齡是負的 → 不寫
                age = None
            bld = num(x['建物移轉總面積平方公尺']) - num(x['車位移轉總面積平方公尺'])
            fl, tot = x['移轉層次'], cn_num(x['總樓層數'])
            if t == 9:
                floor = ''
            elif fl.startswith('全') or t == 0:
                floor = f'共{tot}' if tot else ''
            else:
                f1 = cn_num(fl.split('，')[0].replace('層', ''))
                floor = f'{f1 or ""}/{tot}' if tot else ''
            by_dist.setdefault(x['鄉鎮市區'], []).append([
                d.strftime('%Y%m%d'),                                   # 0 成交日
                t,                                                      # 1 型態代碼
                road_of(x['土地位置建物門牌'], names, x['鄉鎮市區']),     # 2 路段
                round(int(x['總價元'] or 0) / 10000),                    # 3 總價（萬）
                round(float(x['單價元平方公尺']) * 3.305785 / 10000, 1),  # 4 單價（萬/坪）
                round(bld * M2_TO_PING, 1) if t != 9 else 0,            # 5 建坪
                round(num(x['土地移轉總面積平方公尺']) * M2_TO_PING, 1),  # 6 地坪
                floor,                                                  # 7 樓別
                age,                                                    # 8 屋齡
                x['建物現況格局-房'] or '',                              # 9 房數
                1 if x['車位類別'] else 0,                               # 10 含車位
                build_history.clean_addr(x['土地位置建物門牌'], names, x['鄉鎮市區']),   # 11 完整門牌
                # ↓ 點開明細才用到的欄位（明細檔的第 0 欄起）
                x.get('建物現況格局-廳') or '',                           # 12 廳
                x.get('建物現況格局-衛') or '',                           # 13 衛
                x['車位類別'] or '',                                     # 14 車位類別
                round(num(x['車位總價元']) / 10000, 1),                   # 15 車位總價（萬）
                x['主要用途'] or '',                                     # 16 主要用途
                x['主要建材'] or '',                                     # 17 主要建材
                1 if x['有無管理組織'] == '有' else 0,                    # 18 管理組織
                {'有': 1, '無': 0}.get(x.get('電梯', ''), ''),           # 19 電梯（舊資料沒有這欄）
                round(num(x.get('主建物面積')) * M2_TO_PING, 1),          # 20 主建物（坪）
                round(num(x.get('附屬建物面積')) * M2_TO_PING, 1),        # 21 附屬建物（坪）
                round(num(x.get('陽台面積')) * M2_TO_PING, 1),            # 22 陽台（坪）
                zone_of(x),                                             # 23 使用分區
                x['交易筆棟數'] or '',                                   # 24 交易筆棟數
                x['備註'].strip('；; ') if x['備註'] else '',            # 25 備註
                built.strftime('%Y%m') if built else '',                # 26 完工年月
                round(num(x['車位移轉總面積平方公尺']) * M2_TO_PING, 1),  # 27 車位坪數
            ] + attach_rows(x['編號'], attach) + [                     # 28 土地明細 29 建物明細 30 車位明細
                build_history.addr_key(x, names),                       # 31 歷次鍵（下面換成分片名＋鍵，沒有歷次就空白）
                1 if any(b in (x['備註'] or '') for b in BAD) else 0,   # 32 特殊交易
            ])

        dists, fid_of = [], {}
        order = sorted(by_dist.items(), key=lambda kv: -len(kv[1]))
        for i, (name, lst) in enumerate(order):
            fid_of[name] = f'{code}-{i + 1:02d}'
        marks = build_history.export(code, hist, fid_of)
        for i, (name, lst) in enumerate(order):
            fid = fid_of[name]
            lst.sort(key=lambda r: r[0], reverse=True)
            for r in lst:   # 歷次鍵：有歷次的換成「分片|鍵」，網頁直接知道要讀哪個檔
                sh = marks.get((name, r[31]))
                r[31] = f'{sh}|{r[31]}' if sh else ''
            # 列表檔只放前 12 欄（網頁一進來就要讀，越小越好）；明細欄位放「-d」（第 16 欄是歷次鍵）；
            # 附表放「-x-片」，每 400 筆一片；三種檔順序相同
            # 列表第 12 欄＝特殊交易（不是就省略，舊格式照樣能讀）
            files = [(fid, [r[:12] + ([1] if r[32] else []) for r in lst]), (fid + '-d', [slim(r[12:28] + [r[31]]) for r in lst])]
            for n in range(0, len(lst), X_CHUNK):
                files.append((f'{fid}-x-{n // X_CHUNK}', [r[28:31] for r in lst[n:n + X_CHUNK]]))
            for f in os.listdir(OUT_DIR):   # 先清掉這一區舊的附表片（筆數變少時片數也會變少）
                if f.startswith(fid + '-x-'):
                    os.remove(os.path.join(OUT_DIR, f))
            for fn, data in files:
                with open(os.path.join(OUT_DIR, fn + '.js'), 'w', encoding='utf-8') as f:
                    f.write('/* 自動產生，請勿手動修改 */\nwindow.RP_LOAD&&RP_LOAD(' + json.dumps(fn) + ',' +
                            json.dumps(data, ensure_ascii=False, separators=(',', ':')) + ');\n')
            dists.append({'f': fid, 'name': name, 'n': len(lst)})
        index['counties'].append({'code': code, 'name': cname, 'districts': dists})
        all_dists.append((cname, [(name, [r[:16] + [r[32]] for r in lst]) for name, lst in order]))
        print(f'{cname}：{len(dists)} 個行政區，{sum(d["n"] for d in dists)} 筆')

    index['latest'] = latest.strftime('%Y-%m') if latest else ''
    with open(os.path.join(OUT_DIR, 'index.js'), 'w', encoding='utf-8') as f:
        f.write('/* 自動產生，請勿手動修改 */\nwindow.RP_INDEX=' + json.dumps(index, ensure_ascii=False, separators=(',', ':')) + ';\n')
    if latest:
        m = latest.year * 12 + latest.month - 1 - 11
        summary = {'updated': index['updated'], 'period': [f'{m // 12}-{m % 12 + 1:02d}', index['latest']],
                   'counties': [{'name': c, 'districts': digest(ds, latest)} for c, ds in all_dists]}
        with open(os.path.join(OUT_DIR, 'summary.json'), 'w', encoding='utf-8') as f:
            json.dump(summary, f, ensure_ascii=False, separators=(',', ':'))
    print('完成 →', os.path.abspath(OUT_DIR))


if __name__ == '__main__':
    main()
