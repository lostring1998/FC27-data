# -*- coding: utf-8 -*-
"""生成 App 一键更新用的发布包（清单 + 整包 zip）。

产物（assets_src/fc27_raw/release/）：
  update_manifest.json   远程清单（小，托管在网站根，App 先拉它比对版本）
  fut_squad_pack.zip     数据包（大，含 pack/ 前缀，解压到 filesDir/ 即生效）

zip 内结构：
  pack/players.json          全量球员数据
  pack/photo_metrics.json    图片锚点
  pack/meta.json             数据包版本信息
  pack/photos/p<id>.webp     普通球员头像（EA）
  pack/card_photos/<item>.webp  特殊卡半身像（fut.gg）

App 端 UpdateChecker：拉 update_manifest.json → 版本不同则拉 zip →
校验 sha256 → 解压到 filesDir → 读取端 filesDir 优先，立即生效。
"""
import hashlib
import json
import os
import time
import zipfile

# 路径：优先环境变量 FUT_ROOT（CI），否则按脚本位置推导（本地 D:\fut-squad-app）
ROOT = os.environ.get('FUT_ROOT') or os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
RAW = os.path.join(ROOT, 'assets_src', 'fc27_raw')
PACK = os.path.join(ROOT, 'app', 'src', 'main', 'assets', 'pack')
OUT = os.path.join(RAW, 'release')
ZIP_PATH = os.path.join(OUT, 'fut_squad_pack.zip')
MANIFEST_PATH = os.path.join(OUT, 'update_manifest.json')
VERSION = time.strftime('fc27.%Y%m%d')


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def main():
    os.makedirs(OUT, exist_ok=True)
    photo_pack = os.path.join(RAW, 'photo_pack')

    # zip 内的相对路径 -> 磁盘实际路径
    entries = []
    # 数据文件（pack/ 根）
    src_players = os.path.join(PACK, 'players.json')
    if os.path.exists(src_players):
        entries.append(('pack/players.json', src_players))
    # 锚点：新数据包优先（4475 条，key 纯数字），回退内置旧版
    src_metrics = os.path.join(photo_pack, 'photo_metrics.json')
    if not os.path.exists(src_metrics):
        src_metrics = os.path.join(PACK, 'photo_metrics.json')
    if os.path.exists(src_metrics):
        entries.append(('pack/photo_metrics.json', src_metrics))

    # 图片（来自 photo_pack）；players.json 已裁剪为 UT 市场卡，
    # 未被引用的头像/半身像不打包（死重清理）
    import re as _re
    used = set()
    try:
        with open(src_players, encoding='utf-8') as _f:
            for _r in json.load(_f):
                m = _re.search(r'p(\d+)\.(?:webp|png)$', _r.get('photoUrl') or '')
                if m:
                    used.add(f'p{m.group(1)}.webp')
                cp = _r.get('cardPhotoUrl') or ''
                if cp:
                    used.add(cp.rsplit('/', 1)[-1])
    except Exception:  # noqa: BLE001
        used = None  # 引用解析失败则不过滤
    for sub in ['photos', 'card_photos']:
        d = os.path.join(photo_pack, sub)
        if os.path.isdir(d):
            for name in sorted(os.listdir(d)):
                if used is not None and name not in used:
                    continue
                entries.append((f'pack/{sub}/{name}', os.path.join(d, name)))

    # 动态稀有度卡板（fetch_frames.py 产出）-> pack/frames/（排除 .raw.png 原始大图）
    dyn_dir = os.path.join(RAW, 'dynamic_frames')
    if os.path.isdir(dyn_dir):
        for name in sorted(os.listdir(dyn_dir)):
            if name.endswith('.png') and not name.endswith('.raw.png'):
                entries.append((f'pack/frames/{name}', os.path.join(dyn_dir, name)))

    # meta.json：让 App 读取到新版本号
    meta_path = os.path.join(OUT, '_meta_tmp.json')
    n_photo = sum(1 for r, _ in entries if r.startswith('pack/photos/'))
    n_card = sum(1 for r, _ in entries if r.startswith('pack/card_photos/'))
    with open(meta_path, 'w', encoding='utf-8') as f:
        json.dump({
            'version': VERSION,
            'count': n_photo + n_card,
            'generatedAt': time.strftime('%Y-%m-%d'),
            'note': f'球员 {len(json.load(open(os.path.join(PACK, "players.json"), encoding="utf-8")))} · 头像 {n_photo} · 半身像 {n_card}',
        }, f, ensure_ascii=False)
    entries.append(('pack/meta.json', meta_path))

    with zipfile.ZipFile(ZIP_PATH, 'w', zipfile.ZIP_STORED, allowZip64=True) as z:
        for rel, src in entries:
            z.write(src, rel)
    os.remove(meta_path)

    zip_sha = sha256_file(ZIP_PATH)
    zip_size = os.path.getsize(ZIP_PATH)
    # zipUrl 留占位，部署后由 deploy 脚本/人工替换 <BASE> 为实际托管前缀
    man = {
        'version': VERSION,
        'generatedAt': time.strftime('%Y-%m-%d'),
        'players': len(json.load(open(os.path.join(PACK, 'players.json'), encoding='utf-8'))),
        'avatars': n_photo,
        'cardPhotos': n_card,
        'zipUrl': '<BASE>/fut_squad_pack.zip',
        'sha256': zip_sha,
        'size': zip_size,
    }
    with open(MANIFEST_PATH, 'w', encoding='utf-8') as f:
        json.dump(man, f, ensure_ascii=False, indent=2)

    print(f'VERSION {VERSION}')
    print(f'ZIP {ZIP_PATH} ({zip_size/1e6:.1f} MB, sha256={zip_sha[:16]}…)')
    print(f'MANIFEST {MANIFEST_PATH}')
    print(f'files: {len(entries)} (photos={n_photo}, cardPhotos={n_card})')
    print('NEXT: 部署 release/ 到静态托管，把 MANIFEST_URL 与 zipUrl 的 <BASE> 替换为真实地址')


if __name__ == '__main__':
    main()
