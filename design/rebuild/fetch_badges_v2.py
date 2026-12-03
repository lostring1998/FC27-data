# -*- coding: utf-8 -*-
"""徽章库扩充：从 fut.gg 记录自带的官方素材直链，补齐全部
国旗 / 联赛徽章 / 俱乐部队徽，并入 badges/index.json + layout.json。

现有徽章库只有旧版 100 名球员涉及的 71 张图。本次全量数据里有
~10k 张卡，涉及几百个俱乐部和几十个联赛/足协，卡面三徽章行会大量留空。

归一化基准（与现有 assets/badges 一致，见 export_layout.py）：
  nations: 内容 bbox 等比缩放到高 128 画布，绘制尺寸 = 尺寸 * 43/128
  leagues: 高 128，绘制 = * 64/128
  clubs:   高 256，绘制 = * 66/256

下载走 PowerShell 原生 TLS（Cloudflare 指纹），限速 + 退避重试。
用法：
  python fetch_badges_v2.py           # 下载缺失 + 归一化 + 更新 index/layout
  python fetch_badges_v2.py --check   # 只统计
"""
import json
import os
import subprocess
import tempfile
import time

from PIL import Image

# 路径：优先环境变量 FUT_ROOT（CI），否则按脚本位置推导（本地 D:\fut-squad-app）
ROOT = os.environ.get('FUT_ROOT') or os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
RAW = os.path.join(ROOT, 'assets_src', 'fc27_raw')
BADGE_DIR = os.path.join(ROOT, 'app', 'src', 'main', 'assets', 'badges')
CDN = 'https://game-assets.fut.gg/'
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126'

# kind -> (画布高, 绘制高比) ；绘制高比 = 现有 layout 里 dim.h / 画布高
SPEC = {
    'nations': (128, 43 / 128),
    'leagues': (128, 64 / 128),
    'clubs': (256, 66 / 256),
}
DELAY = 0.9
BACKOFFS = [2, 8, 20, 30, 30]


def log(m):
    print(m, flush=True)


def ps_download(url, dest):
    ps = (
        "$ProgressPreference='SilentlyContinue';"
        "[Net.ServicePointManager]::SecurityProtocol="
        "[Net.SecurityProtocolType]::Tls12 -bor [Net.SecurityProtocolType]::Tls13;"
        "try { Invoke-WebRequest -Uri '%s' -UserAgent '%s' -TimeoutSec 60"
        " -OutFile '%s' -ErrorAction Stop; exit 0 } catch { exit 1 }"
    ) % (url, UA, dest)
    for i, wait in enumerate([0] + BACKOFFS):
        if wait:
            time.sleep(wait)
        rc = subprocess.run(
            ['powershell', '-NoProfile', '-NonInteractive', '-Command', ps],
            capture_output=True).returncode
        if rc == 0:
            return True
        log(f'    retry {i}: {url}')
    return False


def load_json_or(path, default):
    """首次云端运行时这些索引文件还不存在，返回空结构让脚本继续。"""
    if not os.path.exists(path):
        return default
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def collect_targets():
    """从 futgg_items 收集 (kind, name, url_path)，跳过 index 已有的名字。"""
    items = json.load(open(os.path.join(RAW, 'futgg_items.json'), encoding='utf-8'))
    idx = load_json_or(os.path.join(BADGE_DIR, 'index.json'),
                       {'nations': {}, 'leagues': {}, 'clubs': {}})
    out = {}
    for it in items:
        for kind, objkey in (('nations', 'nation'), ('leagues', 'league')):
            o = it.get(objkey)
            name = (o.get('name') or o.get('label') or '') if isinstance(o, dict) else ''
            if not name or name in idx[kind]:
                continue
            path = it.get(f'{objkey}ImagePath')
            if path:
                out[(kind, name)] = path
        # club: uniqueClub 优先（特殊卡），club 兜底
        for key in ('uniqueClub', 'club'):
            o = it.get(key)
            name = (o.get('name') or o.get('label') or '') if isinstance(o, dict) else ''
            if not name or name in idx['clubs']:
                continue
            path = it.get('clubImagePath')
            if path:
                out[('clubs', name)] = path
    return out


def normalize(src, kind, dest):
    """裁透明 bbox → 等比缩放到画布高 → 存 PNG；返回 738 空间的 [w, h]。"""
    H, ratio = SPEC[kind]
    im = Image.open(src).convert('RGBA')
    bbox = im.getbbox()
    if bbox:
        im = im.crop(bbox)
    if im.height <= 0:
        return None
    w = max(1, round(im.width * H / im.height))
    im = im.resize((w, H), Image.LANCZOS)
    os.makedirs(os.path.dirname(dest), exist_ok=True)   # 全新仓库无 badges 目录
    im.save(dest)
    return [round(w * ratio, 1), round(H * ratio, 1)]


def main():
    check_only = '--check' in os.sys.argv
    os.makedirs(BADGE_DIR, exist_ok=True)   # 全新仓库无 app/assets/badges 目录
    targets = collect_targets()
    by_kind = {}
    for (kind, name) in targets:
        by_kind[kind] = by_kind.get(kind, 0) + 1
    log(f'to fetch: {by_kind}')
    if check_only:
        return

    idx = load_json_or(os.path.join(BADGE_DIR, 'index.json'),
                       {'nations': {}, 'leagues': {}, 'clubs': {}})
    lay = load_json_or(os.path.join(BADGE_DIR, 'layout.json'),
                       {'nations': {}, 'leagues': {}, 'clubs': {}})
    for k in ('nations', 'leagues', 'clubs'):
        idx.setdefault(k, {})
        lay.setdefault(k, {})
    for p in ('index.json', 'layout.json'):
        bak = os.path.join(BADGE_DIR, p + '.bak')
        cur = os.path.join(BADGE_DIR, p)
        if not os.path.exists(bak) and os.path.exists(cur):
            with open(cur, encoding='utf-8') as f:
                open(bak, 'w', encoding='utf-8').write(f.read())

    tmpdir = tempfile.mkdtemp()
    ok = fail = 0
    for i, ((kind, name), path) in enumerate(sorted(targets.items())):
        src = os.path.join(tmpdir, 'b.png')
        if not ps_download(CDN + path, src):
            fail += 1
            continue
        fname = f'{kind[:-1]}_{abs(hash(name)) % 10 ** 8}.png'
        dest = os.path.join(BADGE_DIR, fname)
        try:
            dim = normalize(src, kind, dest)
        except Exception as e:  # noqa: BLE001
            log(f'  normalize fail {name}: {e}')
            fail += 1
            continue
        if dim is None:
            fail += 1
            continue
        idx[kind][name] = fname
        lay[kind][name] = dim
        ok += 1
        if ok % 40 == 0:
            log(f'progress {i + 1}/{len(targets)} ok={ok} fail={fail}')
            # 边下边写，中断也能保住已完成的
            json.dump(idx, open(os.path.join(BADGE_DIR, 'index.json'), 'w',
                                encoding='utf-8'), ensure_ascii=False, indent=1)
            json.dump(lay, open(os.path.join(BADGE_DIR, 'layout.json'), 'w',
                                encoding='utf-8'), ensure_ascii=False, indent=1)
        time.sleep(DELAY)

    json.dump(idx, open(os.path.join(BADGE_DIR, 'index.json'), 'w',
                        encoding='utf-8'), ensure_ascii=False, indent=1)
    json.dump(lay, open(os.path.join(BADGE_DIR, 'layout.json'), 'w',
                        encoding='utf-8'), ensure_ascii=False, indent=1)
    counts = {k: len(v) for k, v in idx.items()}
    log(f'DONE ok={ok} fail={fail}; badge counts now {counts}')


if __name__ == '__main__':
    main()
