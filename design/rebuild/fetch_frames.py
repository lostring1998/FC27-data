"""官方卡面拉取器（fut.gg 素材 CDN 直链）。

【来源】game-assets.fut.gg 的官方稀有度卡板（EA 原版素材，fut.gg card creator
同源）。curl/Python 会被 Cloudflare 按 TLS 指纹拦截，因此下载统一走
Windows 原生 TLS 栈（powershell Invoke-WebRequest），并做限速（约 6s/张，
连续 4 张后触发 403 需冷却 20s）。

【URL 发现方法】任一该稀有度的球员详情页（fut.gg/players/...）页头
Tracker 图标引用 <rarity>.<hash>.png 的 rarities-level-0-large；新稀有度
打开一个球员页把 URL 抄进 SOURCES 即可。

用法：
    python fetch_frames.py            # 下载缺失 + 归一化入库 + 更新清单
    python fetch_frames.py --local    # 只从 frames_raw_official 缓存归一化
    python fetch_frames.py --check    # 查看来源与状态

入库动作：裁掉透明边距 → 拉伸到 738x1019（与 CardSpec 坐标基准一致，
轻微纵横比变化换锚点全板一致）→ assets/frames/<key>.png → manifest.json
（sha256 + theme，App 一键更新按同一清单结构做增量下发）。
"""
import hashlib
import json
import os
import subprocess
import sys

from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
RAW_DIR = os.path.join(HERE, 'frames_raw_official')
OUT_DIR = os.path.join(HERE, '..', '..', 'app', 'src', 'main', 'assets', 'frames')

TARGET_W, TARGET_H = 738, 1019
CDN = 'https://game-assets.fut.gg/'

# frameKey -> (CDN 路径, 主题)。size=large 优先；只有 small 的注明。
SOURCES = {
    'thunderstruck': ('2027/rarities-level-0-large/33.26d527b1ba61524435971d0006214ce75af3d831230c3e470651b94b4a4e72e8.png', 'dark'),
    'totw':          ('2027/rarities-level-3-large/3.8d10186879dd5b45cc2f71c7a4a2b525d10d0b9f82ea61e1623542185794860a.png', 'dark'),
    'otw':           ('2027/rarities-level-0-large/150.a1b6faa80553d8c0e0998e19d009db958b8b07b9814a85126b443c1b7e5e7487.png', 'dark'),
    'future_stars':  ('2027/rarities-level-0-large/71.1cc0648615e09c1eb533770249c32b11cb62a8bf7d185af8fb646c1fecba8257.png', 'dark'),
    'heroes':        ('2027/rarities-level-0-large/72.d77e4f522b688dfc90bd70cdaeadd9350dfdfa4ea324a28497963f1197577c53.png', 'dark'),
    'icon':          ('2027/rarities-level-0-large/12.bfcdcd3305884da938cffb054b615c8c8f06c4e80160180dc1671a423bf24969.png', 'light'),
    'ts_icon':       ('2027/rarities-level-0-small/157.82d8ec112561751e304b25bfea19b587688a97a2b99c80882a16761747bd5d9d.png', 'light'),
    'scream_hero':   ('2027/rarities-level-0-small/168.7d16f61216d21e1f265f67add3692d5c13237f6bb9608a2175d1924d8c1f44e6.png', 'dark'),
}

MANIFEST_VERSION = '2026.12.2-official'


def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def ps_download(url, dest):
    """Windows 原生 TLS 下载（curl/urllib 的 TLS 指纹会被 Cloudflare 403）。"""
    ps = (
        "$ProgressPreference='SilentlyContinue';"
        "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12;"
        "Invoke-WebRequest -Uri '%s' -UserAgent 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126'"
        " -TimeoutSec 60 -OutFile '%s'" % (url, dest)
    )
    subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', ps], check=True)


def fetch_raw(key, rel):
    os.makedirs(RAW_DIR, exist_ok=True)
    dest = os.path.join(RAW_DIR, f'{key}.png')
    if os.path.exists(dest) and os.path.getsize(dest) > 10000:
        print(f'  复用缓存 {key}')
        return dest
    url = CDN + rel
    print(f'  下载 {key} <- {rel}')
    try:
        ps_download(url, dest)
    except subprocess.CalledProcessError:
        # 403：限速冷却后重试一次
        import time
        print('    403，冷却 25s 后重试…')
        time.sleep(25)
        ps_download(url, dest)
    return dest


def normalize(im):
    """裁掉透明边距并拉伸到 738x1019（板撑满画布，CardSpec 锚点全板一致）。"""
    bbox = im.getbbox()
    if bbox:
        im = im.crop(bbox)
    return im.resize((TARGET_W, TARGET_H), Image.LANCZOS)


def load_manifest():
    p = os.path.join(OUT_DIR, 'manifest.json')
    if os.path.exists(p):
        with open(p, encoding='utf-8') as f:
            return json.load(f)
    return {'version': MANIFEST_VERSION, 'baseW': TARGET_W, 'baseH': TARGET_H, 'frames': {}}


def main():
    check_only = '--check' in sys.argv
    local_only = '--local' in sys.argv
    manifest = load_manifest()

    if check_only:
        for k, (rel, theme) in SOURCES.items():
            have = '✓' if k in manifest['frames'] else '✗'
            print(f'  {have} {k:14s} {theme:5s} {rel}')
        return

    os.makedirs(OUT_DIR, exist_ok=True)
    n = 0
    for i, (key, (rel, theme)) in enumerate(SOURCES.items()):
        if local_only:
            raw = os.path.join(RAW_DIR, f'{key}.png')
            if not os.path.exists(raw):
                print(f'  跳过 {key}：本地无缓存（去掉 --local 联网下载）')
                continue
        else:
            if i:
                import time
                time.sleep(6)   # 限速：连续请求 4 张左右会 403
            raw = fetch_raw(key, rel)
        im = normalize(Image.open(raw).convert('RGBA'))
        out = os.path.join(OUT_DIR, f'{key}.png')
        im.save(out, optimize=True)
        manifest['frames'][key] = {
            'file': f'{key}.png', 'theme': theme, 'w': TARGET_W, 'h': TARGET_H,
            'sha256': sha256(out), 'bytes': os.path.getsize(out),
            'source': CDN + rel,
        }
        n += 1
        print(f'  入库 {key}（theme={theme}）')

    # gold 永远保留本地高清官方原版（738 原生，不从 576 CDN 版降级覆盖）
    gold = os.path.join(OUT_DIR, 'gold.png')
    if os.path.exists(gold):
        manifest['frames']['gold'] = {
            'file': 'gold.png', 'theme': 'light', 'w': TARGET_W, 'h': TARGET_H,
            'sha256': sha256(gold), 'bytes': os.path.getsize(gold),
            'note': 'local hi-res original (EA official)',
        }

    # 清掉 AI 重绘时代的旧板
    for stale in ('legend.png',):
        p = os.path.join(OUT_DIR, stale)
        if os.path.exists(p):
            os.remove(p)
            print(f'  移除旧板 {stale}')
        manifest['frames'].pop(stale.rsplit('.', 1)[0], None)

    manifest['version'] = MANIFEST_VERSION
    manifest['generatedAt'] = '2026-12-02'
    manifest['baseW'], manifest['baseH'] = TARGET_W, TARGET_H
    manifest['source'] = 'game-assets.fut.gg 官方稀有度卡板（EA 原版素材）'
    with open(os.path.join(OUT_DIR, 'manifest.json'), 'w', encoding='utf-8') as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    print(f'完成：入库 {n} 张，清单共 {len(manifest["frames"])} 张卡面')


def fetch_dynamic():
    """数据包动态卡板：按 rarity_map.json 的官方卡板 URL 逐稀有度下载，
    归一化后写入数据包打包目录 pack/frames/<frameKey>.png，App 一键更新
    热替换（frameBitmap 优先读 filesDir/pack/frames/）。与 fetch_players.py
    扩充的 FRAME_RULES frameKey 一一对应。"""
    import time
    root = os.environ.get('FUT_ROOT') or os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    rm_path = os.path.join(root, 'assets_src', 'fc27_raw', 'rarity_map.json')
    out_dir = os.path.join(root, 'assets_src', 'fc27_raw', 'dynamic_frames')
    if not os.path.exists(rm_path):
        print('fetch_dynamic: 无 rarity_map.json，跳过动态卡板')
        return
    rm = json.load(open(rm_path, encoding='utf-8'))
    # frameKey -> 官方卡板 URL。注意 rarity_map 里存的 frameKey 可能是旧映射
    # 的产物（新稀有度曾被默认成 gold），这里按稀有度名称用当前 FRAME_RULES
    # 现算，保证与新数据的 frameKey 一致。
    import fetch_players as fp
    by_key = {}
    for rid, r in rm.items():
        key = fp.frame_key(r.get('name') or '')
        url = r.get('frameUrlPath') or ''
        if key and url and key not in by_key:
            by_key[key] = url if url.startswith('http') else CDN + url.lstrip('/')
    # 仅补充 assets/frames/ 固定 10 种之外的新稀有度
    static = set(SOURCES) | {'gold', 'toty'}
    todo = {k: u for k, u in by_key.items() if k not in static}
    if not todo:
        print('fetch_dynamic: 动态卡板无新增')
        return
    os.makedirs(out_dir, exist_ok=True)
    n = 0
    for i, (key, url) in enumerate(sorted(todo.items())):
        raw = os.path.join(out_dir, f'{key}.raw.png')
        out = os.path.join(out_dir, f'{key}.png')
        if os.path.exists(out) and os.path.getsize(out) > 10000:
            continue
        if not os.path.exists(raw) or os.path.getsize(raw) < 10000:
            if i:
                time.sleep(6)   # 与固定卡板同限速策略
            try:
                ps_download(url, raw)
            except Exception as e:  # noqa: BLE001
                print(f'  下载失败 {key}: {e}（冷却重试一次）')
                time.sleep(25)
                try:
                    ps_download(url, raw)
                except Exception:  # noqa: BLE001
                    continue
        try:
            normalize(Image.open(raw).convert('RGBA')).save(out, optimize=True)
            n += 1
            print(f'  动态卡板入库 {key}')
        except Exception as e:  # noqa: BLE001
            print(f'  归一化失败 {key}: {e}')
    print(f'fetch_dynamic 完成：新入库 {n} 张动态卡板 -> dynamic_frames/ '
          f'（build_release 打包为 pack/frames/）')


if __name__ == '__main__':
    main()
    # 动态卡板（rarity_map 驱动）随 frames 步骤自动跑；--local 离线模式跳过
    if '--local' not in sys.argv:
        fetch_dynamic()
