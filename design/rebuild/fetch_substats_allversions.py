# -*- coding: utf-8 -*-
"""批量修正特殊卡 subStats。

背景：fetch_players.py 用 basePlayerEaId 去 EA 评分库匹配小数据，导致
1264 张特殊卡拿到的是基础球员的细分属性（六维对、细分错）。

本脚本对每个受影响的 basePlayerEaId 调 fut.gg all-versions 接口，
按 game='27' + eaId 精确匹配每个特殊卡版本，用 attributeXxx 覆盖其 subStats。

curl/urllib 会被 Cloudflare 按 TLS 指纹 403；复用 fetch_players.futgg_get
（PowerShell 原生 TLS 栈），与项目其它抓取脚本一致。
"""
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_players as fp  # noqa: E402

ROOT = fp.ROOT
PACK = os.path.join(ROOT, 'app', 'src', 'main', 'assets', 'pack')
RAW = fp.RAW
PLAYERS = os.path.join(PACK, 'players.json')
CACHE = os.path.join(RAW, 'allversions_substats.json')
ITEMS = os.path.join(RAW, 'futgg_items.json')
ALL_VERSIONS = 'https://www.fut.gg/api/fut/players/v2/all-versions/{}/'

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


def attrs_to_sub(v):
    out = {}
    for attr, key in ATTR_MAP.items():
        val = v.get('attribute' + attr)
        if isinstance(val, (int, float)):
            out[key] = int(val)
    return out


def fetch_one(base):
    """返回 {itemId: subStats}，按 game=27 过滤。"""
    url = ALL_VERSIONS.format(base)
    for attempt in range(3):
        try:
            txt = fp.futgg_get(url)
            data = json.loads(txt).get('data') or []
            out = {}
            for v in data:
                if str(v.get('game')) != '27':
                    continue
                iid = v.get('eaId')
                if not iid:
                    continue
                sub = attrs_to_sub(v)
                if sub:
                    out[int(iid)] = sub
            return out
        except Exception as e:  # noqa: BLE001
            if attempt == 2:
                fp.log(f'  FAIL base={base}: {str(e)[:80]}')
                return {}
            time.sleep(2 ** attempt)
    return {}


def main():
    recs = json.load(open(PLAYERS, encoding='utf-8'))
    items = json.load(open(ITEMS, encoding='utf-8'))
    base_of = {it.get('eaId'): (it.get('basePlayerEaId') or it.get('eaId'))
               for it in items}

    # 需要修正的卡：有 subStats、且 itemId != basePlayerEaId
    targets, bases = [], set()
    for r in recs:
        iid = r.get('itemId')
        bid = base_of.get(iid)
        if not r.get('subStats') or not bid or bid == iid:
            continue
        targets.append((r, iid, bid))
        bases.add(bid)

    fp.log(f'需修正特殊卡 {len(targets)} 张，涉及 basePlayerEaId {len(bases)} 个')

    cache = {}
    if os.path.exists(CACHE):
        cache = json.load(open(CACHE, encoding='utf-8'))
        fp.log(f'已有缓存 {len(cache)} 个球员')

    todo = sorted(b for b in bases if str(b) not in cache)
    fp.log(f'待抓取 {len(todo)} 个球员')
    if todo:
        done = 0
        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = {ex.submit(fetch_one, b): b for b in todo}
            for fut in as_completed(futs):
                b = futs[fut]
                cache[str(b)] = fut.result()
                done += 1
                if done % 50 == 0:
                    fp.log(f'  进度 {done}/{len(todo)}')
                    json.dump(cache, open(CACHE, 'w', encoding='utf-8'),
                              ensure_ascii=False)
        json.dump(cache, open(CACHE, 'w', encoding='utf-8'), ensure_ascii=False)
        fp.log(f'抓取完成，缓存 {len(cache)} 个球员')

    # 写回（注意：json 序列化会把内层 int key 转成 str，必须用 str(iid) 查询）
    fixed, missing, unchanged = 0, 0, 0
    for r, iid, bid in targets:
        versions = cache.get(str(bid), {})
        sub = versions.get(str(iid)) or versions.get(iid)
        if not sub:
            missing += 1
            continue
        if sub == r['subStats']:
            unchanged += 1
            continue
        r['subStats'] = sub
        fixed += 1

    json.dump(recs, open(PLAYERS, 'w', encoding='utf-8'), ensure_ascii=False,
              separators=(',', ':'))
    fp.log(f'写回完成：修正 {fixed}，无数据 {missing}，原本已正确 {unchanged}')


if __name__ == '__main__':
    main()
