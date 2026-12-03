# -*- coding: utf-8 -*-
"""FC27 全量球员数据拉取与合并。

两个数据源（都走官方/官方镜像通道）：

1. fut.gg 内部 API（UT 卡片视角，约 1 万张卡）
   - https://www.fut.gg/api/fut/players/v2/27/?page=N   每页 30 条
     提供：稀有度(rarityName/rarityEaId/rarityImagePath=官方卡板直链)、价格、
           六维(faceStatsV2，GK 用 gkFace*)、位置/副位置、花式/逆足、身高、
           PlayStyle eaId 列表(含 +)、加速类型、isIcon/isHero
   - https://www.fut.gg/api/fut/playstyles/             PlayStyle eaId→名称
2. EA 官方 ratings 库（球员视角，19,789 人）
   - https://www.ea.com/games/ea-sports-fc/ratings?page=N  每页 100 人（SSR HTML）
     提供：34 项全部详细属性、官方半身像 URL(avatarUrl)、国籍/联赛/俱乐部、
           PlayStyle 名称与是否 +、惯用脚

合并规则：
- 以 fut.gg 的 UT 卡为主体，按 eaId/basePlayerEaId 关联 EA 详细属性；
- EA 里有而 fut.gg 缺的（银/铜等）补成基础金/银/铜卡；
- 输出：
  - app/src/main/assets/pack/players.json   （App 数据包，紧凑 JSON）
  - assets_src/fc27_raw/photo_manifest.json （官方半身像 URL 清单，供一键更新）
  - assets_src/fc27_raw/rarity_map.json     （稀有度→官方卡板直链，供卡板管道）
"""
import gzip
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import glob
import urllib.request

# 路径：优先环境变量 FUT_ROOT（CI），否则按脚本位置推导（本地 D:\fut-squad-app）
ROOT = os.environ.get('FUT_ROOT') or os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
RAW = os.path.join(ROOT, 'assets_src', 'fc27_raw')
PACK_DIR = os.path.join(ROOT, 'app', 'src', 'main', 'assets', 'pack')
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')

FUTGG_PAGE_DELAY = 1.1
EA_PAGE_DELAY = 0.7
BACKOFFS = [2, 8, 20, 30, 30]

# EA stats 键名 → App subStats 键名
EA_SUB_MAP = {
    'acceleration': 'acceleration', 'sprintSpeed': 'sprintSpeed',
    'finishing': 'finishing', 'shotPower': 'shotPower', 'longShots': 'longShots',
    'volleys': 'volleys', 'penalties': 'penalties', 'positioning': 'positioning',
    'vision': 'vision', 'crossing': 'crossing',
    'freeKickAccuracy': 'fkAccuracy', 'shortPassing': 'shortPassing',
    'longPassing': 'longPassing', 'curve': 'curve', 'dribbling': 'dribbling',
    'agility': 'agility', 'balance': 'balance', 'reactions': 'reactions',
    'ballControl': 'ballControl', 'composure': 'composure',
    'interceptions': 'interceptions', 'headingAccuracy': 'headingAccuracy',
    'defensiveAwareness': 'defAwareness', 'standingTackle': 'standingTackle',
    'slidingTackle': 'slidingTackle', 'jumping': 'jumping', 'stamina': 'stamina',
    'strength': 'strength', 'aggression': 'aggression',
    'gkDiving': 'gkDiving', 'gkHandling': 'gkHandling', 'gkKicking': 'gkKicking',
    'gkPositioning': 'gkPositioning', 'gkReflexes': 'gkReflexes',
}
# 六维键（EA ratings 页面字段）
EA_FACE = {'pac': 'pace', 'sho': 'shooting', 'pas': 'passing',
           'dri': 'dribbling', 'def': 'defending', 'phy': 'physical'}
# fut.gg GK 六维：App 六字段 <- fut.gg gkFace*（DIV HAN KIC REF SPD POS）
# 元组 = (App 字段, fut.gg faceStatsV2 键)
GK_FACE_MAP = [('pace', 'gkFaceDiving'), ('shooting', 'gkFaceHandling'),
               ('passing', 'gkFaceKicking'), ('dribbling', 'gkFaceReflexes'),
               ('defending', 'gkFaceSpeed'), ('physical', 'gkFacePositioning')]
FACE_MAP = [('pace', 'facePace'), ('shooting', 'faceShooting'),
            ('passing', 'facePassing'), ('dribbling', 'faceDribbling'),
            ('defending', 'faceDefending'), ('physicality', 'facePhysicality')]

# rarityName（小写）→ App frameKey，按优先级排序
# （Thunderstruck ICON 先于 ICON；Ultimate Scream Hero 先于 Hero）
FRAME_RULES = [
    ('thunderstruck icon', 'ts_icon'),
    ('icon', 'icon'),
    ('scream', 'scream_hero'),
    ('hero', 'heroes'),
    ('thunderstruck', 'thunderstruck'),
    ('ones to watch', 'otw'),
    ('team of the week', 'totw'),
    ('future stars', 'future_stars'),
    ('team of the year', 'toty'),
    ('toty', 'toty'),
]


def log(msg):
    print(msg, flush=True)


def http_get(url, timeout=40):
    req = urllib.request.Request(url, headers={
        'User-Agent': UA, 'Accept': 'text/html,application/json,*/*',
        'Accept-Encoding': 'gzip', 'Accept-Language': 'en-US,en;q=0.9'})
    r = urllib.request.urlopen(req, timeout=timeout)
    raw = r.read()
    if r.headers.get('Content-Encoding') == 'gzip':
        raw = gzip.decompress(raw)
    return raw.decode('utf-8', 'replace')


# fut.gg（含 Cloudflare）会按 TLS 指纹 403 掉 curl/urllib，
# 与 fetch_frames.py 相同：统一走 Windows 原生 TLS 栈（PowerShell 子进程）。
PS_FETCH = (
    "$ProgressPreference='SilentlyContinue';"
    "[Net.ServicePointManager]::SecurityProtocol="
    "[Net.SecurityProtocolType]::Tls12 -bor [Net.SecurityProtocolType]::Tls13;"
    "try { Invoke-WebRequest -Uri '%s' -UserAgent '%s'"
    " -Headers @{Accept='application/json'} -TimeoutSec 60"
    " -OutFile '%s' -ErrorAction Stop; exit 0 } catch { exit 1 }"
)


def futgg_get(url):
    fd, tmp = tempfile.mkstemp(suffix='.json')
    os.close(fd)
    try:
        ps = PS_FETCH % (url, UA, tmp)
        rc = subprocess.run(
            ['powershell', '-NoProfile', '-NonInteractive', '-Command', ps],
            capture_output=True,
        ).returncode
        if rc != 0:
            raise RuntimeError('futgg_get failed (likely 403/rate limit)')
        with open(tmp, encoding='utf-8-sig') as f:
            return f.read()
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def get_with_retry(url, parser, fetcher=http_get):
    """parser(raw_text) -> value；异常/解析失败按 BACKOFFS 退避重试。"""
    last = None
    for i, wait in enumerate([0] + BACKOFFS):
        if wait:
            log(f'    retry {i} in {wait}s: {last}')
            time.sleep(wait)
        try:
            return parser(fetcher(url))
        except Exception as e:  # noqa: BLE001
            last = f'{type(e).__name__}: {e}'
    raise RuntimeError(f'failed after retries: {url} ({last})')


# ---------------- fut.gg ----------------

def fetch_playstyles_catalog():
    cache = os.path.join(RAW, 'playstyles_catalog.json')
    if os.path.exists(cache):
        return json.load(open(cache, encoding='utf-8'))

    def parse(txt):
        j = json.loads(txt)
        out = {}
        for it in j.get('data', []):
            ea = it.get('eaId')
            if ea is not None:
                out[ea] = {'name': it.get('name'), 'slug': it.get('slug') or
                           re.sub(r'[^a-z0-9]+', '_', (it.get('name') or '').lower()).strip('_')}
        return out

    data = get_with_retry('https://www.fut.gg/api/fut/playstyles/', parse,
                          fetcher=futgg_get)
    json.dump(data, open(cache, 'w', encoding='utf-8'))
    log(f'playstyles catalog: {len(data)}')
    return data


def fetch_futgg_players():
    cache = os.path.join(RAW, 'futgg_items.json')
    if os.path.exists(cache):
        log('futgg items: use cache')
        return json.load(open(cache, encoding='utf-8'))

    items, page = [], 1
    while True:
        def parse(txt, p=page):
            j = json.loads(txt)
            return j.get('data') or [], j.get('next')

        url = f'https://www.fut.gg/api/fut/players/v2/27/?page={page}'
        data, nxt = get_with_retry(url, parse, fetcher=futgg_get)
        if not data:
            break
        items.extend(data)
        log(f'fut.gg page {page}: +{len(data)} (total {len(items)})')
        if not nxt:
            break
        page += 1
        time.sleep(FUTGG_PAGE_DELAY)
    json.dump(items, open(cache, 'w', encoding='utf-8'))
    log(f'fut.gg items total: {len(items)}')
    return items


def fetch_prices():
    """fut.gg 价格索引：/api/fut/player-prices/27/?page=N。
    列表接口（players/v2）只对极少数卡内嵌 price，价格主体在这个端点。"""
    cache = os.path.join(RAW, 'prices.json')
    if os.path.exists(cache):
        log('prices: use cache')
        return json.load(open(cache, encoding='utf-8'))

    out, page = {}, 1
    empty_streak = 0
    while page <= 400:
        def parse(txt, p=page):
            j = json.loads(txt)
            rows = j.get('data') or []
            return rows, j.get('next')

        url = f'https://www.fut.gg/api/fut/player-prices/27/?page={page}'
        try:
            rows, nxt = get_with_retry(url, parse, fetcher=futgg_get)
        except RuntimeError as e:
            log(f'prices page {page} failed permanently: {e}; stop')
            break
        if not rows:
            empty_streak += 1
            if empty_streak >= 2:
                break
        else:
            empty_streak = 0
            for r in rows:
                ea = r.get('eaId')
                pr = r.get('price')
                if ea and isinstance(pr, (int, float)) and pr > 0:
                    out[int(ea)] = int(pr)
            log(f'prices page {page}: +{len(rows)} (total {len(out)})')
        if not nxt:
            break
        page += 1
        time.sleep(FUTGG_PAGE_DELAY)
    json.dump(out, open(cache, 'w', encoding='utf-8'))
    log(f'prices total: {len(out)}')
    return out


# ---------------- EA ratings ----------------

def fetch_ea_ratings():
    cache = os.path.join(RAW, 'ea_ratings.json')
    if os.path.exists(cache):
        log('ea ratings: use cache')
        return json.load(open(cache, encoding='utf-8'))

    players, page = [], 1
    total = None
    while True:
        def parse(txt):
            m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', txt, re.S)
            if not m:
                raise ValueError('no NEXT_DATA')
            j = json.loads(m.group(1))
            rd = j['props']['pageProps']['ratingDetails']
            return rd.get('items') or [], rd.get('totalItems')

        url = f'https://www.ea.com/games/ea-sports-fc/ratings?page={page}'
        try:
            data, tot = get_with_retry(url, parse)
        except RuntimeError as e:
            log(f'EA page {page} failed permanently: {e}; stop here')
            break
        if total is None:
            total = tot
            log(f'EA totalItems: {total}')
        if not data:
            break
        players.extend(data)
        log(f'EA page {page}: +{len(data)} (total {len(players)})')
        if total and len(players) >= total:
            break
        page += 1
        time.sleep(EA_PAGE_DELAY)
    json.dump(players, open(cache, 'w', encoding='utf-8'))
    log(f'EA players total: {len(players)}')
    return players


# ---------------- merge ----------------

def pos_code_map(items):
    m = {}
    for it in items:
        pid, code = it.get('positionId'), it.get('position')
        if pid is not None and code and pid not in m:
            m[pid] = code
    return m


def frame_key(rarity_name):
    n = (rarity_name or '').lower()
    for frag, key in FRAME_RULES:
        if frag in n:
            return key
    return 'gold'


def quality_of(rating):
    if rating >= 75:
        return 'gold'
    if rating >= 65:
        return 'silver'
    return 'bronze'


def sub_from_ea(stats):
    out = {}
    for src, dst in EA_SUB_MAP.items():
        v = stats.get(src)
        if isinstance(v, dict) and v.get('value') is not None:
            out[dst] = int(v['value'])
        elif isinstance(v, (int, float)):
            out[dst] = int(v)
    return out


def display_name(it):
    for k in ('cardName', 'commonName'):
        v = (it.get(k) or '').strip()
        if v:
            return v
    last = (it.get('lastName') or '').strip()
    first = (it.get('firstName') or '').strip()
    return last or (first + ' ' + last).strip() or 'Unknown'


def obj_name(o):
    if not isinstance(o, dict):
        return ''
    for k in ('name', 'label'):
        v = o.get(k)
        if v:
            return str(v)
    return ''


def photo_ids():
    s = set()
    for f in glob.glob(os.path.join(PACK_DIR, 'photos', 'p*.png')):
        m = re.search(r'p(\d+)\.png$', f)
        if m:
            s.add(int(m.group(1)))
    return s


def merge():
    os.makedirs(RAW, exist_ok=True)
    os.makedirs(PACK_DIR, exist_ok=True)   # 全新仓库无 app/ 目录，写 players.json 前必须建
    ps_cat = fetch_playstyles_catalog()
    futgg = fetch_futgg_players()
    ea = fetch_ea_ratings()
    try:
        prices = fetch_prices()
    except Exception as e:  # noqa: BLE001
        log(f'prices unavailable ({e}); keep embedded ones')
        prices = {}

    photos = photo_ids()
    pcm = pos_code_map(futgg)
    log(f'position id map: {pcm}')

    ea_by_id = {}
    for p in ea:
        pid = p.get('id')
        if pid is not None:
            ea_by_id[pid] = p

    rarity_map, photo_manifest, card_photo_manifest = {}, {}, {}
    used_ea = set()
    records, unmatched_stats = [], 0

    def base_rec(it_ea_id, item_ea_id, name, full, rating, poss, alts, nat, lg, club,
                 six, sub, ps, psp, wf, sm, foot, height, price, frame, rare, chem, acc):
        r = {
            'itemId': item_ea_id, 'playerId': it_ea_id,
            'name': name, 'fullName': full, 'rating': rating,
            'ggRating': round(rating / 10.0, 1),
            'primaryPositions': poss, 'alternatePositions': alts,
            'nationId': nat, 'leagueId': lg, 'clubId': club,
            'rareType': rare, 'frameKey': frame,
            'pace': six[0], 'shooting': six[1], 'passing': six[2],
            'dribbling': six[3], 'defending': six[4], 'physical': six[5],
            'weakFoot': wf, 'skillMoves': sm,
        }
        if foot:
            r['preferredFoot'] = foot
        if height:
            r['height'] = height
        if price:
            r['price'] = price
        if chem:
            r['specialChemType'] = chem
        if acc:
            r['acceleRate'] = acc
        if ps:
            r['playStyles'] = ps
        if psp:
            r['playStylesPlus'] = psp
        if sub:
            r['subStats'] = sub
        return r

    for it in futgg:
        item_ea = it.get('eaId') or 0
        base_ea = it.get('basePlayerEaId') or item_ea
        used_ea.add(base_ea)
        used_ea.add(item_ea)

        rar = it.get('rarityName') or ''
        rid = it.get('rarityEaId')
        if rar and rid is not None and rid not in rarity_map:
            rarity_map[rid] = {'name': rar, 'frameKey': frame_key(rar),
                               'frameUrlPath': it.get('rarityImagePath') or '',
                               'smallUrlPath': it.get('compactRarityImagePath') or ''}

        fsv2 = it.get('faceStatsV2') or {}
        is_gk = (it.get('position') == 'GK')
        pairs = GK_FACE_MAP if is_gk else FACE_MAP
        # 元组第二个元素才是 fut.gg faceStatsV2 的键名
        six = [int(fsv2.get(src) or 0) for _, src in pairs]

        e = ea_by_id.get(base_ea)
        sub = {}
        if e:
            sub = sub_from_ea(e.get('stats') or {})
        if not sub:
            unmatched_stats += 1

        ps_ids = it.get('playStyleEaIds') or []
        psp_ids = it.get('playStylePlusEaIds') or []
        ps = [ps_cat[i]['name'] for i in ps_ids if i in ps_cat]
        psp = [ps_cat[i]['name'] for i in psp_ids if i in ps_cat]

        nat, lg = obj_name(it.get('nation')), obj_name(it.get('league'))
        club = obj_name(it.get('uniqueClub')) or obj_name(it.get('club'))
        chem = 'icon' if it.get('isIcon') else ('hero' if it.get('isHero') else None)
        price = it.get('price') or 0
        if isinstance(price, str):
            price = int(price) if price.isdigit() else 0
        price = int(prices.get(item_ea, price) or 0)

        alts = [pcm[i] for i in (it.get('alternativePositionIds') or []) if i in pcm]
        foot = {'Right': 'R', 'Left': 'L'}.get(it.get('foot') or '', '')
        acc = it.get('accelerateType') or ''

        # 特殊卡半身像：fut.gg player-item，按 itemId 存独立清单（必须是修正后的拼接）
        img_path = it.get('imagePath') or ''
        is_special_card = (it.get('isSpecial') or frame_key(rar) != 'gold')
        if img_path and is_special_card:
            full_url = (img_path if img_path.startswith('http')
                        else 'https://game-assets.fut.gg/' + img_path.lstrip('/'))
            card_photo_manifest[str(item_ea)] = full_url
        photo_pid = base_ea if base_ea in photos else (item_ea if item_ea in photos else None)
        photo_url = f'pack/photos/p{photo_pid}.png' if photo_pid else None
        rec = base_rec(base_ea, item_ea, display_name(it),
                       ((it.get('firstName') or '') + ' ' + (it.get('lastName') or '')).strip(),
                       it.get('overall') or 0,
                       [it.get('position') or ''], alts, nat, lg, club,
                       six, sub, ps, psp, it.get('weakFoot') or 0, it.get('skillMoves') or 0,
                       foot, it.get('height') or 0, price,
                       frame_key(rar), (it.get('quality') or 'gold').lower(), chem,
                       acc.lower() if acc else '')
        if photo_url:
            rec['photoUrl'] = photo_url
        if str(item_ea) in card_photo_manifest:
            # 特殊卡半身像：数据包落盘路径，App 从 filesDir/pack/card_photos/<itemId>.webp 读取
            rec['cardPhotoUrl'] = f'pack/card_photos/{item_ea}.webp'
        records.append(rec)

    # EA 里有而 fut.gg 缺的（银/铜/女足球员等）：补成基础卡
    extra = 0
    for pid, e in ea_by_id.items():
        if pid in used_ea:
            continue
        used_ea.add(pid)
        extra += 1
        stats = e.get('stats') or {}
        six = [int((stats.get(k) or {}).get('value') or 0) for k in
               ('pac', 'sho', 'pas', 'dri', 'def', 'phy')]
        rating = e.get('overallRating') or 0
        ps, psp = [], []
        for ab in e.get('playerAbilities') or []:
            t = ((ab.get('type') or {}).get('id') or '')
            nm = ab.get('label') or ''
            if not nm:
                continue
            (psp if t == 'playStylePlus' else ps).append(nm)
        poss = [((e.get('position') or {}).get('shortLabel') or '')]
        alts = [a.get('shortLabel') for a in e.get('alternatePositions') or []
                if a.get('shortLabel')]
        nat, lg = obj_name(e.get('nationality')), obj_name(e.get('league'))
        club = obj_name(e.get('team'))
        foot = 'R' if e.get('preferredFoot') == 1 else ('L' if e.get('preferredFoot') == 2 else '')
        h = e.get('height')
        height = int(h) if str(h).isdigit() else 0
        full = ((e.get('firstName') or '') + ' ' + (e.get('lastName') or '')).strip()
        name = (e.get('commonName') or e.get('lastName') or full or 'Unknown').strip()
        avatar = e.get('avatarUrl') or ''
        photo_url = f'pack/photos/p{pid}.png' if pid in photos else None
        if avatar:
            # EA 官方头像无条件覆盖 fut.gg 卡面图：后者被 Cloudflare 挡，且是特殊卡专属图
            photo_manifest[str(pid)] = avatar
        rec = base_rec(pid, pid, name, full, rating, [p for p in poss if p],
                       [a for a in alts if a], nat, lg, club,
                       six, sub_from_ea(stats), ps, psp,
                       e.get('weakFootAbility') or 0, e.get('skillMoves') or 0,
                       foot, height, 0, 'gold', quality_of(rating), None, '')
        if photo_url:
            rec['photoUrl'] = photo_url
        records.append(rec)

    # 注意：fut.gg player-item 是特殊卡半身像，与 EA 头像两类图，不混入 photo_manifest。
    # 半身像按 itemId 单独存 card_photo_manifest（上面的循环已生成）。

    records.sort(key=lambda r: (-r['rating'], r['name']))

    # 体积控制：银卡/铜卡（rating<75 且无特殊卡面）不写入 subStats（34 项明细），
    # 详情页会优雅降级为只显示六维；金卡/特殊卡全量保留。整体体积约减半。
    trimmed = 0
    for r in records:
        if r.get('subStats') and r['rating'] < 75 and r['frameKey'] == 'gold':
            del r['subStats']
            trimmed += 1
    log(f'subStats trimmed for {trimmed} silver/bronze records')

    out_path = os.path.join(PACK_DIR, 'players.json')
    old = os.path.join(RAW, 'players_v1_backup.json')
    if os.path.exists(out_path) and not os.path.exists(old):
        json.dump(json.load(open(out_path, encoding='utf-8')),
                  open(old, 'w', encoding='utf-8'))
        log('old players.json backed up -> players_v1_backup.json')
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(records, f, ensure_ascii=False, separators=(',', ':'))

    # EA 官方头像：全部 19789 人（无 Cloudflare，Python 直连）
    for e in ea:
        pid = e.get('id')
        if pid and e.get('avatarUrl'):
            photo_manifest[str(pid)] = e['avatarUrl']
    json.dump(photo_manifest, open(os.path.join(RAW, 'photo_manifest.json'), 'w',
                                   encoding='utf-8'), ensure_ascii=False, indent=0)
    json.dump(card_photo_manifest, open(os.path.join(RAW, 'card_photo_manifest.json'), 'w',
                                        encoding='utf-8'), ensure_ascii=False, indent=0)
    json.dump(rarity_map, open(os.path.join(RAW, 'rarity_map.json'), 'w',
                               encoding='utf-8'), ensure_ascii=False, indent=1)

    size_mb = os.path.getsize(out_path) / 1e6
    log(f'--- DONE: {len(records)} players ({size_mb:.1f} MB) -> {out_path}')
    log(f'extra EA-only players: {extra}, fut.gg records without EA substats: {unmatched_stats}')
    log(f'rarities: {len(rarity_map)}, photo manifest: {len(photo_manifest)}')
    by_frame = {}
    for r in records:
        by_frame[r['frameKey']] = by_frame.get(r['frameKey'], 0) + 1
    log('frames: ' + json.dumps(by_frame))


if __name__ == '__main__':
    merge()
