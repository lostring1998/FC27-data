# -*- coding: utf-8 -*-
"""官方球员图片数据包生成器（两类图，勿混用）：

  1) 普通球员头像：EA ratings CDN（pulse.ea.com），Python 直连 + AVIF 协商，16 并发
     -> assets/.../photo_pack/photos/p<playerId>.webp
  2) 特殊卡半身像：fut.gg player-item（带球衣/动作/卡边框），Cloudflare JS Challenge，
     只能真实浏览器过 -> Playwright + 系统 Edge，page context 内 fetch 二进制
     -> assets/.../photo_pack/card_photos/<itemId>.webp

关键经验（2026-12-03，勿回退）：
  - 403 不是限速：S3 AccessDenied = 文件不存在，直接跳过不重试。
  - fut.gg URL 拼接：imagePath = '2027/player-item/xxx.webp'，
    正确 = 'https://game-assets.fut.gg/' + imagePath（早期多拼了一层 2027/ 导致全 403）。
  - fut.gg 图片域 CF JS Challenge：urllib / PowerShell / curl_cffi 全 403，
    只有 Playwright + Edge headless（--disable-blink-features=AutomationControlled）能过。
  - AVIF 协商：Accept 必须是完整浏览器串（含 image/avif），单独 image/webp 无效。

用法：
  python fetch_photos.py              # 两类都拉（头像 Top 4000 + 全部特殊卡）
  python fetch_photos.py --avatars    # 只拉 EA 头像
  python fetch_photos.py --cards      # 只拉特殊卡半身像
  python fetch_photos.py --avatars --all   # 全量 19789 头像

产物：assets_src/fc27_raw/photo_pack/ + photo_pack.zip（manifest 含 sha256）
"""
import asyncio
import base64
import hashlib
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed

from PIL import Image

# 路径：优先环境变量 FUT_ROOT（CI），否则按脚本位置推导（本地 D:\fut-squad-app）
ROOT = os.environ.get('FUT_ROOT') or os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
PACK_DIR = os.path.join(ROOT, 'app', 'src', 'main', 'assets', 'pack')
RAW = os.path.join(ROOT, 'assets_src', 'fc27_raw')
AVATAR_MANIFEST = os.path.join(RAW, 'photo_manifest.json')
CARD_MANIFEST = os.path.join(RAW, 'card_photo_manifest.json')
OUT = os.path.join(ROOT, 'assets_src', 'fc27_raw', 'photo_pack')
ZIP_PATH = os.path.join(ROOT, 'assets_src', 'fc27_raw', 'photo_pack.zip')
# Edge：优先显式路径，否则常见的两个安装位置
EDGE = os.environ.get('FUT_EDGE') or next(
    (p for p in [r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
                 r'C:\Program Files\Microsoft\Edge\Application\msedge.exe']
     if os.path.exists(p)),
    r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe')
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')
AVATAR_HEADERS = {
    'User-Agent': UA,
    'Accept': 'image/avif,image/webp,image/apng,image/*,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.9',
    'Referer': 'https://www.ea.com/games/ea-sports-fc/ratings',
}
SIZE = 200
QUALITY = 82
WORKERS = 16
VERSION = 'fc27-photos-2'


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def to_webp(raw, size=SIZE):
    im = Image.open(io.BytesIO(raw)).convert('RGBA')
    if im.width != size:
        im = im.resize((size, size), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, 'WEBP', quality=QUALITY, method=4)
    return buf.getvalue(), im.getbbox()


def target_ids(mode):
    """返回本次要拉的图片 ID 列表。"""
    args = sys.argv[1:]
    players = json.load(open(os.path.join(PACK_DIR, 'players.json'), encoding='utf-8'))
    order = {p['playerId']: i for i, p in enumerate(players)}
    result = {'avatars': [], 'cards': []}
    if mode in ('both', 'avatars'):
        av = json.load(open(AVATAR_MANIFEST, encoding='utf-8'))
        ids = [int(k) for k in av]
        if '--all' in args:
            pass
        else:
            # 只拉 players.json 实际引用的卡（数据集已裁剪为 fut.gg 市场
            # 卡 ~1 万张，对应头像全部下发；不再按评分截断 Top 4000）
            ids = [i for i in ids if i in order]
        result['avatars'] = [(pid, av[str(pid)]) for pid in ids]
    if mode in ('both', 'cards'):
        cm = json.load(open(CARD_MANIFEST, encoding='utf-8'))
        result['cards'] = [(int(k), v) for k, v in cm.items()]
    return result


def fetch_avatar(item):
    pid, url = item
    dest = os.path.join(OUT, 'photos', f'p{pid}.webp')
    if os.path.exists(dest) and os.path.getsize(dest) > 500:
        return 'avatars', pid, None, 'skip'
    try:
        r = urllib.request.urlopen(
            urllib.request.Request(url, headers=AVATAR_HEADERS), timeout=25)
        raw = r.read()
    except urllib.error.HTTPError as e:
        return 'avatars', pid, None, 'missing' if e.code == 403 else f'http{e.code}'
    except Exception as e:  # noqa: BLE001
        return 'avatars', pid, None, f'net:{type(e).__name__}'
    try:
        data, bbox = to_webp(raw)
        if len(data) < 500:
            return 'avatars', pid, None, 'too-small'
        metric = [int(bbox[1]), int(bbox[3]), round((bbox[0] + bbox[2]) / 2.0, 1)] if bbox else None
        return 'avatars', pid, (data, metric), 'ok'
    except Exception as e:  # noqa: BLE001
        return 'avatars', pid, None, f'img:{type(e).__name__}'


async def fetch_cards_browser(items):
    """Playwright + Edge 批量 fetch 特殊卡半身像（过 Cloudflare JS Challenge）。"""
    from playwright.async_api import async_playwright
    out = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            executable_path=EDGE, headless=True,
            args=['--disable-blink-features=AutomationControlled'])
        ctx = await browser.new_context(
            viewport={'width': 1280, 'height': 900}, user_agent=UA)
        page = await ctx.new_page()
        # 预热：访问一张图让 CF 挑战通过，cookie 留在 page context
        warm = items[0][1]
        try:
            await page.goto(warm, wait_until='load', timeout=60000)
            await page.wait_for_timeout(2000)
        except Exception as e:  # noqa: BLE001
            print(f'  browser warmup failed: {e}', flush=True)
        for i, (item_id, url) in enumerate(items, 1):
            dest = os.path.join(OUT, 'card_photos', f'{item_id}.webp')
            if os.path.exists(dest) and os.path.getsize(dest) > 500:
                out.append(('cards', item_id, None, 'skip'))
                continue
            try:
                b64 = await page.evaluate("""async (u) => {
                    const r = await fetch(u);
                    if (!r.ok) return null;
                    const b = await r.arrayBuffer();
                    const u8 = new Uint8Array(b);
                    let s = '';
                    for (let i = 0; i < u8.length; i++) s += String.fromCharCode(u8[i]);
                    return btoa(s);
                }""", url)
                if not b64:
                    out.append(('cards', item_id, None, 'http'))
                    continue
                raw = base64.b64decode(b64)
                data, bbox = to_webp(raw)
                metric = ([int(bbox[1]), int(bbox[3]), round((bbox[0] + bbox[2]) / 2.0, 1)]
                          if bbox else None)
                out.append(('cards', item_id, (data, metric), 'ok'))
            except Exception as e:  # noqa: BLE001
                out.append(('cards', item_id, None, f'err:{type(e).__name__}'))
                # 浏览器上下文崩了就重启 page，避免后续全部失败
                if 'Target closed' in str(e) or 'closed' in str(e).lower():
                    try:
                        page = await ctx.new_page()
                        await page.goto(items[0][1], wait_until='load', timeout=60000)
                        await page.wait_for_timeout(1500)
                    except Exception:
                        pass
            if i % 100 == 0:
                print(f'  cards {i}/{len(items)}', flush=True)
        await browser.close()
    return out


def build_zip():
    files = []
    for root, _dirs, names in os.walk(OUT):
        for name in names:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, OUT).replace('\\', '/')
            if rel == 'manifest.json':
                continue
            data = open(full, 'rb').read()
            files.append({'path': rel, 'sha256': sha256(data), 'size': len(data)})
    man = {
        'version': VERSION, 'generatedAt': time.strftime('%Y-%m-%d'),
        'count': len(files), 'files': files,
    }
    json.dump(man, open(os.path.join(OUT, 'manifest.json'), 'w', encoding='utf-8'),
              ensure_ascii=False, separators=(',', ':'))
    with zipfile.ZipFile(ZIP_PATH, 'w', zipfile.ZIP_STORED) as z:
        for f in files:
            z.write(os.path.join(OUT, f['path'].replace('/', os.sep)), f['path'])
        z.writestr('manifest.json', json.dumps(man, ensure_ascii=False, separators=(',', ':')))
    return man


def main():
    args = sys.argv[1:]
    mode = 'avatars' if '--avatars' in args else ('cards' if '--cards' in args else 'both')
    os.makedirs(os.path.join(OUT, 'photos'), exist_ok=True)
    os.makedirs(os.path.join(OUT, 'card_photos'), exist_ok=True)

    targets = target_ids(mode)
    mp = os.path.join(OUT, 'photo_metrics.json')
    metrics = json.load(open(mp, encoding='utf-8')) if os.path.exists(mp) else {}

    def save(results):
        counts = {}
        for kind, ident, result, status in results:
            counts[status] = counts.get(status, 0) + 1
            if result is not None:
                data, metric = result
                subdir = 'photos' if kind == 'avatars' else 'card_photos'
                name = f'p{ident}.webp' if kind == 'avatars' else f'{ident}.webp'
                with open(os.path.join(OUT, subdir, name), 'wb') as f:
                    f.write(data)
                if metric:
                    # key 与 CardPaint 查找一致：头像 p<id>，半身像 <itemId>
                    key = f'p{ident}' if kind == 'avatars' else str(ident)
                    metrics[key] = metric
        return counts

    t0 = time.time()
    counts = {}
    if targets['avatars']:
        print(f'avatars: {len(targets["avatars"])} targets, {WORKERS} workers', flush=True)
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            futs = [ex.submit(fetch_avatar, a) for a in targets['avatars']]
            for i, fut in enumerate(as_completed(futs), 1):
                try:
                    c = save([fut.result()])
                    for k, v in c.items():
                        counts[k] = counts.get(k, 0) + v
                except Exception as e:  # noqa: BLE001  单个失败不影响整批
                    counts['err:batch'] = counts.get('err:batch', 0) + 1
                if i % 1000 == 0:
                    print(f'  avatars {i}/{len(futs)} {counts}', flush=True)
        json.dump(metrics, open(mp, 'w', encoding='utf-8'))

    if targets['cards']:
        print(f'cards: {len(targets["cards"])} targets (browser)', flush=True)
        results = asyncio.run(fetch_cards_browser(targets['cards']))
        c = save(results)
        for k, v in c.items():
            counts[k] = counts.get(k, 0) + v
        json.dump(metrics, open(mp, 'w', encoding='utf-8'))

    man = build_zip()
    print(f'DONE {counts} | {man["count"]} files, zip {os.path.getsize(ZIP_PATH)/1e6:.1f}MB '
          f'in {time.time()-t0:.0f}s', flush=True)
    print(f'  -> {OUT}\n  -> {ZIP_PATH}', flush=True)


if __name__ == '__main__':
    main()
