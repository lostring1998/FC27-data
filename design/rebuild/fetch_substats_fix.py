# -*- coding: utf-8 -*-
"""小数据（34 项属性）补齐步骤。

背景：全量管道的 subStats 来自 EA 数据源（ea_ratings.json），但 EA 数据库
不含传奇卡（icon）、英雄卡（heroes）、TS 传奇等特殊卡 → 这批 75+ 卡的
subStats 一直缺失。银铜卡的小数据 EA 源里有，但曾被体积控制裁掉。

策略（按成本递增）：
1. EA 源匹配（本地缓存，零请求）→ 补大部分银铜卡；
2. 仍缺失的按 basePlayerEaId 分组并行调 fut.gg all-versions 接口
   （含全部 attributeXxx 扁平键，传奇卡也有）→ 补齐剩余。

full/quick 都在球员步骤之后运行；输出直接更新 players.json。
"""
import json
import os
import re
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_players as fp  # noqa: E402
from fetch_players_incremental import futgg_get_retry  # noqa: E402

ALL_VERSIONS = 'https://www.fut.gg/api/fut/players/v2/all-versions/{}/'

# all-versions 的 attributeXxx 扁平键 → App subStats 键（与增量脚本一致）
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

PLAYERS_PATH = os.path.join(fp.PACK_DIR, 'players.json')
EA_CACHE = os.path.join(fp.RAW, 'ea_ratings.json')


def sub_from_attrs(v):
    out = {}
    for attr, key in ATTR_MAP.items():
        val = v.get('attribute' + attr)
        if isinstance(val, (int, float)):
            out[key] = int(val)
    return out


def fix_playstyles(recs):
    """PlayStyle 金/银标回填：本地 players.json 由旧脚本生成时
    playstyles_catalog 缓存键 int/str 不匹配导致全空。以 futgg_items
    原始 playStyleEaIds 为准回填（零请求）。"""
    items_path = os.path.join(fp.RAW, 'futgg_items.json')
    cat_path = os.path.join(fp.RAW, 'playstyles_catalog.json')
    if not (os.path.exists(items_path) and os.path.exists(cat_path)):
        fp.log('playstyles 回填：缺 futgg_items / catalog，跳过')
        return 0
    cat = {int(k): v for k, v in
           json.load(open(cat_path, encoding='utf-8')).items()}
    items = {it.get('eaId'): it
             for it in json.load(open(items_path, encoding='utf-8'))
             if it.get('eaId')}
    fixed = 0
    for r in recs:
        it = items.get(r.get('itemId'))
        if not it:
            continue
        ps = [cat[i]['name'] for i in (it.get('playStyleEaIds') or [])
              if i in cat]
        psp = [cat[i]['name'] for i in (it.get('playStylePlusEaIds') or [])
               if i in cat]
        if ps:
            r['playStyles'] = ps
        if psp:
            r['playStylesPlus'] = psp
        fixed += 1
    return fixed


def fix_frames(recs):
    """卡面 frameKey 重算：旧 FRAME_RULES 缺 FC27 新稀有度（POTM/RTTK/
    Destined for Glory 等 240 张）被默认成 gold。按 futgg_items 的
    rarityName 全量重算（官方卡板随 fetch_frames 动态步骤下发）。"""
    items_path = os.path.join(fp.RAW, 'futgg_items.json')
    if not os.path.exists(items_path):
        return 0
    items = {it.get('eaId'): it
             for it in json.load(open(items_path, encoding='utf-8'))
             if it.get('eaId')}
    changed = 0
    for r in recs:
        it = items.get(r.get('itemId'))
        if not it:
            continue
        nk = fp.frame_key_for(it.get('rarityEaId'),
                              it.get('rarityName') or '',
                              it.get('quality'))
        if nk and nk != r.get('frameKey'):
            r['frameKey'] = nk
            changed += 1
    # rarity_map.json 的 frameKey 字段同步刷新（旧映射产物）
    rm_path = os.path.join(fp.RAW, 'rarity_map.json')
    if os.path.exists(rm_path):
        try:
            rm = json.load(open(rm_path, encoding='utf-8'))
            n_rm = 0
            for rid, r in rm.items():
                try:
                    rid_i = int(rid)
                except (TypeError, ValueError):
                    rid_i = None
                if rid_i:
                    nk = f'r{rid_i}'
                else:
                    # rid=0 的普通卡：按官方卡板 URL 的 level 推品质
                    # （bronze=level-1 / silver=level-2 / gold=level-3）
                    m = re.search(r'level-(\d+)',
                                  r.get('frameUrlPath') or '')
                    lvl = int(m.group(1)) if m else 3
                    nk = {1: 'bronze', 2: 'silver'}.get(lvl, 'gold')
                if nk and nk != r.get('frameKey'):
                    r['frameKey'] = nk
                    n_rm += 1
            if n_rm:
                with open(rm_path, 'w', encoding='utf-8') as f:
                    json.dump(rm, f, ensure_ascii=False, indent=1)
                fp.log(f'rarity_map frameKey 刷新 {n_rm} 条')
        except Exception as e:  # noqa: BLE001
            fp.log(f'警告：rarity_map 刷新失败({e})')
    return changed


def fix_photos(recs):
    """photoUrl 批量回填：photo_ids() 此前只扫 APK assets 的 PNG（182 张），
    数据包的 3520 张 webp 头像没被识别 → 手机上 95% 卡无头像。
    以 photo_pack 实际文件为准回填（photoUrl 统一 .webp 扩展名）。"""
    import glob
    import re
    ids = {}
    for d, pat in ((os.path.join(fp.RAW, 'photo_pack', 'photos'), 'p*.webp'),
                   (os.path.join(fp.PACK_DIR, 'photos'), 'p*.png')):
        for f in glob.glob(os.path.join(d, pat)):
            m = re.search(r'p(\d+)\.(?:webp|png)$', f)
            if m:
                ids[int(m.group(1))] = d
    if not ids:
        return 0
    fixed = 0
    upgraded = 0
    for r in recs:
        cur = r.get('photoUrl')
        if cur:
            # 旧 .png 引用升级为 .webp（数据包里的 webp 画质更高、体积更小）
            m = re.search(r'p(\d+)\.png$', cur)
            if m and int(m.group(1)) in ids:
                r['photoUrl'] = f'pack/photos/p{m.group(1)}.webp'
                upgraded += 1
            continue
        pid = r.get('photo_pid') or r.get('playerId')
        item_ea = r.get('itemId')
        # 头像按 basePlayerEaId（playerId）优先，itemId 兜底
        pid = pid if pid in ids else (item_ea if item_ea in ids else None)
        if pid:
            r['photoUrl'] = f'pack/photos/p{pid}.webp'
            fixed += 1
    if upgraded:
        fp.log(f'photoUrl 旧 .png 引用升级 .webp：{upgraded} 张')
    return fixed


def _save(recs):
    with open(PLAYERS_PATH, 'w', encoding='utf-8') as f:
        json.dump(recs, f, ensure_ascii=False, separators=(',', ':'))
    size_mb = os.path.getsize(PLAYERS_PATH) / 1e6
    fp.log(f'players.json 已写盘：{len(recs)} 条 ({size_mb:.1f} MB)')


def main():
    fp.log('=== 小数据补齐（EA 源 + all-versions）===')
    if not os.path.exists(PLAYERS_PATH):
        fp.log('players.json 不存在，跳过')
        return 0
    with open(PLAYERS_PATH, encoding='utf-8') as f:
        recs = json.load(f)
    missing = [r for r in recs if not r.get('subStats')]
    fp.log(f'当前缺小数据 {len(missing)}/{len(recs)} 张')

    n_ps = fix_playstyles(recs)
    n_fr = fix_frames(recs)
    n_ph = fix_photos(recs)
    fp.log(f'playStyles 回填 {n_ps} 张，frameKey 重算修正 {n_fr} 张，'
           f'photoUrl 回填 {n_ph} 张')

    if not missing:
        _save(recs)
        fp.log('小数据无缺失（playStyles/卡面已修复）')
        return 0

    # 1) EA 源补齐（零网络请求）
    ea_by_id = {}
    if os.path.exists(EA_CACHE):
        try:
            for p in json.load(open(EA_CACHE, encoding='utf-8')):
                pid = p.get('id')
                if pid is not None:
                    ea_by_id[pid] = p
        except Exception as e:  # noqa: BLE001
            fp.log(f'警告：ea_ratings.json 解析失败({e})')
    need_futgg = defaultdict(list)
    fixed_ea = 0
    for r in missing:
        sub = {}
        e = ea_by_id.get(r.get('playerId'))
        if e:
            sub = fp.sub_from_ea(e.get('stats') or {})
        if sub:
            r['subStats'] = sub
            fixed_ea += 1
        else:
            need_futgg[r.get('playerId')].append(r)
    fp.log(f'EA 源补齐 {fixed_ea} 张，剩余 {sum(len(v) for v in need_futgg.values())} 张走 all-versions')

    # 2) all-versions 补齐（按 base 分组并行 + 退避重试）
    fixed_futgg = 0
    if need_futgg:
        bases = sorted(need_futgg)

        def fetch_base(base):
            try:
                data = json.loads(futgg_get_retry(
                    ALL_VERSIONS.format(base))).get('data') or []
            except Exception as e:  # noqa: BLE001
                fp.log(f'  base={base} 拉取失败: {type(e).__name__}: {str(e)[:60]}')
                return None
            best = {}
            for v in data:
                if str(v.get('slug') or '').startswith('27-'):
                    best[v.get('eaId')] = v
            return best

        t0 = time.time()
        with ThreadPoolExecutor(max_workers=8) as ex:
            for i, (base, by_ea) in enumerate(zip(bases, ex.map(fetch_base, bases)), 1):
                if not by_ea:
                    continue
                for r in need_futgg[base]:
                    v = by_ea.get(r.get('itemId'))
                    if v is None:  # itemId 不在则取该 base 的 27- 版本中评分最接近的
                        cand = [x for x in by_ea.values()
                                if (x.get('overall') or 0) == r['rating']]
                        v = cand[0] if len(cand) == 1 else (
                            cand[0] if cand else None)
                    if v is None:
                        continue
                    sub = sub_from_attrs(v)
                    if sub:
                        r['subStats'] = sub
                        fixed_futgg += 1
                if i % 100 == 0 or i == len(bases):
                    fp.log(f'  进度 {i}/{len(bases)}，补齐 {fixed_futgg} 张 '
                           f'({time.time() - t0:.0f}s)')
        fp.log(f'all-versions 补齐 {fixed_futgg} 张')

    still = sum(1 for r in recs if not r.get('subStats'))
    fp.log(f'补齐后仍缺 {still} 张（EA 与 fut.gg 均无属性数据）')

    _save(recs)
    fp.log(f'--- 小数据补齐完成：EA {fixed_ea} + fut.gg {fixed_futgg}，'
           f'剩余缺失 {still} ---')
    return 0


if __name__ == '__main__':
    sys.exit(main())
