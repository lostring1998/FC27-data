# -*- coding: utf-8 -*-
"""FC27 球员数据增量更新（quick 模式用，替代每天跑 20-30 分钟的全量）。

原理：
1. fut.gg 官方 sitemap（sitemap-player-detail-27.xml，每 URL 带独立 lastmod）
   就是现成的变更日志——新卡在 sitemap 里、被更新的卡 lastmod 会变。
2. 阈值过滤：以基线数据（futgg_items.json）里最新的 createdAt 日期为界，
   sitemap 中 lastmod 早于该日期的条目是 FC26 残留/已下架等噪音，直接跳过
   （sitemap 实测有 ~2000 条这种幽灵条目）。每周 full 全量对账兜底。
3. 只对"新增/变更"的卡按 basePlayerEaId 分组并行调
   all-versions/{basePlayerEaId}/ 接口拿完整数据（含全部 34 项属性、
   PlayStyle、稀有度、图片路径，无需 EA 数据源）。
4. 合并进现有 futgg_items.json 与 players.json；特殊卡半身像清单同步更新，
   图片内容变化的卡删除旧文件，让 fetch_photos 自动重新下载。
5. 另外每天抽查 rating 前 60 名（列表 API 前 2 页）的字段差异，
   兜底捕捉 sitemap lastmod 不变的"原地升级"卡（如评分提升）。

每周仍建议跑一次 full 做全量对账（EA 新增球员、下架卡清理等）。

输出：
  - 更新 futgg_items.json / players.json / card_photo_manifest.json / rarity_map.json
"""
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_players as fp  # noqa: E402  复用常量、网络与工具函数

SITEMAP = 'https://www.fut.gg/sitemap-player-detail-27.xml'
LIST_API = 'https://www.fut.gg/api/fut/players/v2/27/'
ALL_VERSIONS = 'https://www.fut.gg/api/fut/players/v2/all-versions/{}/'
R2_MANIFEST = 'https://r2.fut.gg/27/manifest.json'

ITEMS_PATH = os.path.join(fp.RAW, 'futgg_items.json')
PLAYERS_PATH = os.path.join(fp.PACK_DIR, 'players.json')
CARD_MANIFEST_PATH = os.path.join(fp.RAW, 'card_photo_manifest.json')
RARITY_MAP_PATH = os.path.join(fp.RAW, 'rarity_map.json')
PRICES_PATH = os.path.join(fp.RAW, 'prices.json')
PS_CAT_PATH = os.path.join(fp.RAW, 'playstyles_catalog.json')

# all-versions 的 attributeXxx 扁平键 → App subStats 键（与 EA_SUB_MAP 目标键一致）
ATTR_MAP = {
    'Acceleration': 'acceleration', 'SprintSpeed': 'sprintSpeed',
    'Finishing': 'finishing', 'ShotPower': 'shotPower', 'LongShots': 'longShots',
    'Volleys': 'volleys', 'Penalties': 'penalties', 'Positioning': 'positioning',
    'Vision': 'vision', 'Crossing': 'crossing', 'FkAccuracy': 'fkAccuracy',
    'ShortPassing': 'shortPassing', 'LongPassing': 'longPassing',
    'Curve': 'curve', 'Dribbling': 'dribbling', 'Agility': 'agility',
    'Balance': 'balance', 'Reactions': 'reactions', 'BallControl': 'ballControl',
    'Composure': 'composure', 'Interceptions': 'interceptions',
    'HeadingAccuracy': 'headingAccuracy', 'DefensiveAwareness': 'defAwareness',
    'StandingTackle': 'standingTackle', 'SlidingTackle': 'slidingTackle',
    'Jumping': 'jumping', 'Stamina': 'stamina', 'Strength': 'strength',
    'Aggression': 'aggression', 'GkDiving': 'gkDiving', 'GkHandling': 'gkHandling',
    'GkKicking': 'gkKicking', 'GkPositioning': 'gkPositioning',
    'GkReflexes': 'gkReflexes',
}


def load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:  # noqa: BLE001
            fp.log(f'警告：{path} 解析失败({e})，按空数据处理')
    return default


def futgg_get_retry(url, attempts=3, waits=(15, 30)):
    """fut.gg 请求带退避重试（应对临时限流 403）。"""
    last = None
    for i, wait in enumerate((0,) + waits):
        if wait:
            fp.log(f'    retry {i} in {wait}s: {last}')
            time.sleep(wait)
        try:
            return fp.futgg_get(url)
        except Exception as e:  # noqa: BLE001
            last = f'{type(e).__name__}: {str(e)[:80]}'
    raise RuntimeError(f'failed after retries: {url} ({last})')


def fetch_sitemap():
    """抓全部 sitemap 分页 -> {eaId: (lastmod, baseEaId)}。"""
    out = {}
    p = 1
    while p <= 40:
        url = SITEMAP if p == 1 else f'{SITEMAP}?p={p}'
        txt = futgg_get_retry(url)
        locs = re.findall(r'<loc>(.*?)</loc>', txt)
        if not locs:
            break
        mods = re.findall(r'<lastmod>(.*?)</lastmod>', txt)
        n = 0
        for i, loc in enumerate(locs):
            m = re.search(r'/players/(\d+)-[^/]*?/27-(\d+)/', loc)
            if m and i < len(mods):
                out[int(m.group(2))] = (mods[i][:10], int(m.group(1)))
                n += 1
        fp.log(f'  sitemap p{p}: {n} urls')
        if len(locs) < 1000:
            break
        p += 1
    return out


def card_sig(it):
    """卡片关键字段指纹，用于检测原地升级。"""
    fsv2 = it.get('faceStatsV2') or {}
    return (
        it.get('overall'),
        tuple((fsv2.get(k) or 0) for k in
              ('facePace', 'faceShooting', 'facePassing', 'faceDribbling',
               'faceDefending', 'facePhysicality',
               'gkFaceDiving', 'gkFaceHandling', 'gkFaceKicking',
               'gkFaceReflexes', 'gkFaceSpeed', 'gkFacePositioning')),
        tuple(sorted(it.get('playStyleEaIds') or [])),
        tuple(sorted(it.get('playStylePlusEaIds') or [])),
        it.get('rarityEaId'),
    )


def top_page_changes(known_by_ea, pages=2):
    """抽查列表 API 前 N 页，返回字段有变化的 eaId 集合（兜底原地升级）。"""
    changed = set()
    for p in range(1, pages + 1):
        try:
            rows = json.loads(fp.futgg_get(f'{LIST_API}?page={p}')).get('data') or []
        except Exception as e:  # noqa: BLE001
            fp.log(f'  抽查 page {p} 失败({e})，跳过')
            continue
        for it in rows:
            old = known_by_ea.get(it.get('eaId'))
            if old and card_sig(it) != card_sig(old):
                changed.add(it['eaId'])
        if len(rows) < 30:
            break
    return changed


def load_rarity_images():
    """fc-core-data（R2 直连）→ {rarityEaId: {imagePath, smallPath, name}}。"""
    try:
        man = json.loads(fp.futgg_get(R2_MANIFEST))
        core = json.loads(fp.futgg_get(
            f'https://r2.fut.gg/27/fc-core-data.v1.{man["fc-core-data"]}.json'))
        out = {}
        for r in core.get('rarities') or []:
            ea = r.get('eaId')
            if ea is None:
                continue
            out[ea] = {
                'name': r.get('name') or '',
                'imagePath': r.get('imagePath') or '',
                'smallPath': (r.get('compactImagePath') or r.get('smallImagePath')
                              or r.get('compactRarityImagePath') or ''),
            }
        return out
    except Exception as e:  # noqa: BLE001
        fp.log(f'警告：fc-core-data 拉取失败({e})，新稀有度卡板留空')
        return {}


def normalize(v, pos_map, rarity_imgs):
    """all-versions 记录 → 与列表 API 相同形状的原始 item。"""
    rar = v.get('rarity') or {}
    rar_name = rar.get('name') or ''
    rid = rar.get('eaId')
    pos_code = pos_map.get(v.get('position'), '')
    if not pos_code:
        pos_code = 'GK' if (v.get('gkFaceDiving') or 0) > 40 else ''
    is_gk = pos_code == 'GK'
    fsv2 = {}
    for _, src in (fp.GK_FACE_MAP if is_gk else fp.FACE_MAP):
        fsv2[src] = v.get(src)
    img = rarity_imgs.get(rid) or {}
    rating = v.get('overall') or 0
    foot_code = {1: 'Right', 2: 'Left'}.get(v.get('foot'), '')
    q = ('gold' if rating >= 75 else 'silver' if rating >= 65 else 'bronze')
    frame = fp.frame_key_for(rid, rar_name, q)
    return {
        'eaId': v.get('eaId'),
        'basePlayerEaId': v.get('basePlayerEaId'),
        'overall': rating,
        'commonName': (v.get('nickname') or v.get('commonName') or '').strip(),
        'cardName': (v.get('commonName') or '').strip(),
        'firstName': v.get('firstName') or '',
        'lastName': v.get('lastName') or '',
        'rarityName': rar_name,
        'rarityEaId': rid,
        'rarityImagePath': img.get('imagePath') or '',
        'compactRarityImagePath': img.get('smallPath') or '',
        'imagePath': v.get('imagePath') or '',
        'position': pos_code,
        'positionId': v.get('position'),
        'alternativePositionIds': v.get('alternativePositionIds') or [],
        'foot': foot_code,
        'weakFoot': v.get('weakFoot') or 0,
        'skillMoves': v.get('skillMoves') or 0,
        'height': v.get('height') or 0,
        'accelerateType': v.get('accelerateType') or '',
        'playStyleEaIds': v.get('playstyles') or [],
        'playStylePlusEaIds': v.get('playstylesPlus') or [],
        'nation': v.get('nation') or {},
        'league': v.get('league') or {},
        'uniqueClub': v.get('uniqueClub') or {},
        'club': v.get('club') or {},
        'quality': fp.quality_of(rating).upper(),
        'isIcon': 'icon' in rar_name.lower(),
        'isHero': 'hero' in rar_name.lower(),
        'isSpecial': frame != 'gold',
        'faceStatsV2': fsv2,
        '_subStats': sub_from_attrs(v),   # attribute* 扁平键只存在于原始记录
        'createdAt': v.get('createdAt') or '',
    }


def sub_from_attrs(v):
    out = {}
    for attr, key in ATTR_MAP.items():
        val = v.get('attribute' + attr)
        if isinstance(val, (int, float)):
            out[key] = int(val)
    return out


def build_record(it, prices, photos, ps_cat, pos_map, card_manifest):
    """复刻 fetch_players.merge() 的单卡建记录逻辑。"""
    item_ea = it.get('eaId') or 0
    base_ea = it.get('basePlayerEaId') or item_ea
    rar = it.get('rarityName') or ''

    fsv2 = it.get('faceStatsV2') or {}
    is_gk = (it.get('position') == 'GK')
    pairs = fp.GK_FACE_MAP if is_gk else fp.FACE_MAP
    six = [int(fsv2.get(src) or 0) for _, src in pairs]
    sub = it.get('_subStats') or {}

    ps_ids = it.get('playStyleEaIds') or []
    psp_ids = it.get('playStylePlusEaIds') or []
    ps = [ps_cat[i]['name'] for i in ps_ids if i in ps_cat]
    psp = [ps_cat[i]['name'] for i in psp_ids if i in ps_cat]

    nat, lg = fp.obj_name(it.get('nation')), fp.obj_name(it.get('league'))
    club = fp.obj_name(it.get('uniqueClub')) or fp.obj_name(it.get('club'))
    chem = 'icon' if it.get('isIcon') else ('hero' if it.get('isHero') else None)
    price = int(prices.get(item_ea, 0) or 0)

    alts = [pos_map[i] for i in (it.get('alternativePositionIds') or [])
            if i in pos_map]
    foot = {'Right': 'R', 'Left': 'L'}.get(it.get('foot') or '', '')
    acc = it.get('accelerateType') or ''

    r = {
        'itemId': item_ea, 'playerId': base_ea,
        'name': fp.display_name(it),
        'fullName': ((it.get('firstName') or '') + ' ' +
                     (it.get('lastName') or '')).strip(),
        'rating': it.get('overall') or 0,
        'ggRating': round((it.get('overall') or 0) / 10.0, 1),
        'primaryPositions': [it.get('position') or ''],
        'alternatePositions': alts,
        'nationId': nat, 'leagueId': lg, 'clubId': club,
        'rareType': (it.get('quality') or 'gold').lower(),
        'frameKey': fp.frame_key_for(it.get('rarityEaId'), rar,
                                     it.get('quality')),
        'pace': six[0], 'shooting': six[1], 'passing': six[2],
        'dribbling': six[3], 'defending': six[4], 'physical': six[5],
        'weakFoot': it.get('weakFoot') or 0,
        'skillMoves': it.get('skillMoves') or 0,
    }
    if foot:
        r['preferredFoot'] = foot
    if it.get('height'):
        r['height'] = it.get('height')
    r['price'] = price
    if chem:
        r['specialChemType'] = chem
    if acc:
        r['acceleRate'] = acc.lower()
    if ps:
        r['playStyles'] = ps
    if psp:
        r['playStylesPlus'] = psp
    if sub:
        r['subStats'] = sub
    if r['rating'] < 75 and r['frameKey'] == 'gold':
        r.pop('subStats', None)  # 银/铜卡体积控制，与全量管道一致

    photo_pid = base_ea if base_ea in photos else (
        item_ea if item_ea in photos else None)
    if photo_pid:
        r['photoUrl'] = f'pack/photos/p{photo_pid}.webp'
    if str(item_ea) in card_manifest:
        # 特殊卡半身像：数据包落盘路径，App 从 filesDir/pack/card_photos/<itemId>.webp 读取
        r['cardPhotoUrl'] = f'pack/card_photos/{item_ea}.webp'
    return r


def main():
    fp.log('=== 增量球员数据（sitemap 变更检测）===')
    items = load_json(ITEMS_PATH, [])
    if not items:
        fp.log('futgg_items.json 为空（无全量基线），跳过增量——先跑一次 full')
        return 0
    records = load_json(PLAYERS_PATH, [])
    if not records:
        fp.log('players.json 为空，跳过增量')
        return 0
    card_manifest = load_json(CARD_MANIFEST_PATH, {})
    rarity_map = load_json(RARITY_MAP_PATH, {})
    prices = {int(k): v for k, v in load_json(PRICES_PATH, {}).items()}
    ps_cat = {int(k): v for k, v in
              load_json(PS_CAT_PATH, {}).items()}
    if not ps_cat:
        try:
            ps_cat = {int(p['eaId']): p for p in json.loads(
                fp.futgg_get('https://www.fut.gg/api/fut/playstyles/'))['data']}
        except Exception as e:  # noqa: BLE001
            fp.log(f'警告：PlayStyle 目录不可用({e})，名称留空')

    known_by_ea = {}
    pos_map = {}
    for it in items:
        ea = it.get('eaId')
        if ea:
            known_by_ea[ea] = it
        pid, code = it.get('positionId'), it.get('position')
        if pid is not None and code and pid not in pos_map:
            pos_map[pid] = code
    photos = fp.photo_ids()

    # 1. sitemap 全量 diff + 阈值过滤（FC26 残留条目的 lastmod 停在旧日期）
    fp.log('抓取 sitemap …')
    sm = fetch_sitemap()
    baseline_date = max(((it.get('createdAt') or '')[:10] for it in items),
                        default='')
    fp.log(f'sitemap 共 {len(sm)} 张（本地基线 {len(known_by_ea)}，'
           f'基线日期 {baseline_date or "无"}）')
    new_eas = [ea for ea, (lastmod, _b) in sm.items()
               if ea not in known_by_ea and lastmod >= baseline_date]
    chg_eas = []
    for ea, (lastmod, _base) in sm.items():
        old = known_by_ea.get(ea)
        if old:
            created = (old.get('createdAt') or '')[:10]
            if lastmod > created:
                chg_eas.append(ea)
    fp.log(f'新增 {len(new_eas)} 张，lastmod 变更 {len(chg_eas)} 张')

    # 2. 高分卡抽查（兜底原地升级）
    spot = top_page_changes(known_by_ea)
    extra = spot - set(new_eas) - set(chg_eas)
    if extra:
        fp.log(f'抽查发现额外变更 {len(extra)} 张')
    chg_eas = sorted(set(chg_eas) | extra)

    # 3. basePlayerEaId 分组拉取 all-versions
    bases = {}
    for ea in set(new_eas) | set(chg_eas):
        sm_base = sm.get(ea, (None, None))[1]
        old = known_by_ea.get(ea)
        base = sm_base or (old or {}).get('basePlayerEaId') or ea
        bases.setdefault(int(base), set()).add(ea)
    fp.log(f'需拉取 {len(bases)} 名球员的版本数据')

    rarity_imgs = load_rarity_images() if (new_eas or chg_eas) else {}
    fetched, missing = {}, []

    def fetch_base(base):
        try:
            data = json.loads(futgg_get_retry(
                ALL_VERSIONS.format(base))).get('data') or []
            return base, data, None
        except Exception as e:  # noqa: BLE001
            return base, None, f'{type(e).__name__}: {e}'

    base_list = sorted(bases)
    n_err = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        for i, (base, data, err) in enumerate(ex.map(fetch_base, base_list), 1):
            if err is not None:
                n_err += 1
                missing.extend(bases[base])
                if n_err <= 5:
                    fp.log(f'  base={base} 拉取失败: {err}')
            else:
                by_ea = {}
                for v in data:
                    if str(v.get('slug') or '').startswith('27-'):
                        by_ea[v.get('eaId')] = v
                # fut.gg 数据库口径对齐：全量列表 API（?page=N）自
                # 2026-12-03 起默认只返回市场卡（hasPrice=True，约 1 万张，
                # 与官网列表一致）。增量新卡同口径：仅收录官方标记为
                # 可交易（hasPrice）的版本；纯 SBC/任务不可交易版本不进库
                by_ea = {ea: v for ea, v in by_ea.items() if v.get('hasPrice')}
                for ea in bases[base]:
                    if ea in by_ea:
                        fetched[ea] = normalize(by_ea[ea], pos_map,
                                                rarity_imgs)
                # sitemap 的 27- URL 有时携带旧代 alias eaId（fut.gg URL
                # 不规范），按 sitemap eaId 匹配不上时改按 all-versions 的
                # 真实 eaId 补收：base 名下基线没有的真 27- 版本一并纳入
                for ea, v in by_ea.items():
                    if ea not in fetched and ea not in known_by_ea:
                        fetched[ea] = normalize(v, pos_map, rarity_imgs)
                # 仅当接口完全没有 FC27 数据（by_ea 空）才算 missing；
                # 匹配不上的多为 sitemap alias eaId 噪音，上面已按真实
                # eaId 补收，不再误报
                if not by_ea:
                    missing.extend(bases[base])
            if i % 50 == 0 or i == len(base_list):
                fp.log(f'  进度 {i}/{len(base_list)}，累计 {len(fetched)} 张')
    if n_err > 5:
        fp.log(f'  …共 {n_err} 个 base 拉取失败')
    if missing:
        fp.log(f'未能获取 {len(missing)} 张（FC26 残留或接口缺失），保留旧数据')

    if not fetched:
        fp.log('无新增/变更卡，数据保持不变')
        return 0

    # 4. 合并 futgg_items.json
    items_by_ea = {it.get('eaId'): it for it in items}
    for ea, nit in fetched.items():
        items_by_ea[ea] = nit
    with open(ITEMS_PATH, 'w', encoding='utf-8') as f:
        json.dump(list(items_by_ea.values()), f, ensure_ascii=False,
                  separators=(',', ':'))

    # 5. 特殊卡半身像清单：新增条目；imagePath 变化的删旧文件触发重下
    changed_photo = 0
    for ea, it in fetched.items():
        img = it.get('imagePath') or ''
        is_special = it.get('isSpecial') and bool(img)
        old_url = card_manifest.get(str(ea))
        if is_special:
            url = (img if img.startswith('http')
                   else 'https://game-assets.fut.gg/' + img.lstrip('/'))
            if old_url != url:
                dest = os.path.join(fp.RAW, 'photo_pack', 'card_photos',
                                    f'{ea}.webp')
                if os.path.exists(dest):
                    os.remove(dest)
                card_manifest[str(ea)] = url
                changed_photo += 1
        elif old_url:
            del card_manifest[str(ea)]  # 不再是特殊卡，移除
    if changed_photo:
        with open(CARD_MANIFEST_PATH, 'w', encoding='utf-8') as f:
            json.dump(card_manifest, f, ensure_ascii=False, indent=0)
        fp.log(f'半身像清单更新 {changed_photo} 张（旧文件已删，photos 步骤自动重下）')

    # 6. 重建受影响的记录，更新 players.json
    rec_by_item = {r['itemId']: r for r in records}
    updated = 0
    for ea, it in fetched.items():
        rec = build_record(it, prices, photos, ps_cat, pos_map, card_manifest)
        rec_by_item[ea] = rec
        updated += 1
    records = sorted(rec_by_item.values(),
                     key=lambda r: (-r['rating'], r['name']))

    # 特殊卡细分属性兜底：缓存里存的是每个特殊卡版本 game=27 的官方属性，
    # 覆盖掉可能从基础卡继承来的错误 subStats（全量脚本已内置同样逻辑）。
    av_path = os.path.join(fp.RAW, 'allversions_substats.json')
    if os.path.exists(av_path):
        av = json.load(open(av_path, encoding='utf-8'))
        sub_by_item = {}
        for versions in av.values():
            for iid, sub in versions.items():
                sub_by_item[int(iid)] = sub
        fixed = 0
        for r in records:
            if r.get('itemId') == r.get('playerId'):
                continue
            sub = sub_by_item.get(r.get('itemId'))
            if sub and sub != r.get('subStats'):
                r['subStats'] = sub
                fixed += 1
        if fixed:
            fp.log(f'特殊卡 subStats 缓存覆盖 {fixed} 张')

    with open(PLAYERS_PATH, 'w', encoding='utf-8') as f:
        json.dump(records, f, ensure_ascii=False, separators=(',', ':'))
    size_mb = os.path.getsize(PLAYERS_PATH) / 1e6
    fp.log(f'players.json 更新 {updated} 张，共 {len(records)} 条 ({size_mb:.1f} MB)')

    # 7. rarity_map：补充新稀有度（卡板管道用）
    added_r = 0
    for it in fetched.values():
        rid = it.get('rarityEaId')
        rar = it.get('rarityName') or ''
        if rar and rid is not None and rid not in rarity_map:
            mk = f'r{rid}' if rid else (it.get('quality') or 'gold').lower()
            rarity_map[rid if rid else mk] = {
                'name': rar, 'frameKey': mk,
                'frameUrlPath': it.get('rarityImagePath') or '',
                'smallUrlPath': it.get('compactRarityImagePath') or ''}
            added_r += 1
    if added_r:
        with open(RARITY_MAP_PATH, 'w', encoding='utf-8') as f:
            json.dump(rarity_map, f, ensure_ascii=False, indent=1)
        fp.log(f'rarity_map 新增 {added_r} 种稀有度')

    fp.log(f'--- 增量完成：新增/变更 {updated} 张 ---')
    return 0


if __name__ == '__main__':
    sys.exit(main())
