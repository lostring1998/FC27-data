# -*- coding: utf-8 -*-
"""生成 App 一键更新用的发布包（清单 + 整包 zip）。【2026-12-05 修复版】

修复点（相对线上版）：
  1) photoUrl 兜底回填：云端打包时若 players.json 的 photoUrl 为 null
     （substats 在 photos 之前跑导致回填失效），本脚本在打包前按
     photo_pack/photos/ 实际存在的头像文件 + photo_manifest.json 回填，
     不再依赖上游步骤顺序。
  2) 头像死重清理改为「实际存在即打包」：不再只打包被 photoUrl 引用的，
     避免 photoUrl 缺失时把全部头像过滤掉（avatars=0 的根因）。
  3) 头像体积控制：ZIP_STORED 下 7136 张原始 webp 约 57MB，整包会超
     GitHub 100MB 单文件上限；改为保持 200px 原尺寸（metrics 按像素锚点，
     不能缩放）、quality 从 82 降到 60 重编码，约 25MB。
  4) JSON 用 ZIP_DEFLATED 压缩：players.json 10.6MB→1.6MB（省 85%）、
     photo_metrics.json 0.23MB→0.05MB。图片已是 webp/png 压缩格式，
     保持 ZIP_STORED 不再压（再压无收益且更慢）。整包约 76MB→40MB。
     App 端 UpdateChecker 用的是 ZipInputStream，原生支持 DEFLATE，无需改 Kotlin。

zip 内结构：
  pack/players.json          全量球员数据（photoUrl 已兜底回填）
  pack/photo_metrics.json    图片锚点
  pack/frame_insets.json     卡板内边界/照片起点锚点（新增卡板必须随包更新）
  pack/meta.json             数据包版本信息
  pack/photos/p<id>.webp     普通球员头像（EA，200px q60）
  pack/card_photos/<item>.webp  特殊卡半身像（fut.gg）
"""
import hashlib
import io
import json
import os
import re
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
VERSION = time.strftime('fc27.%Y%m%d.%H%M')
PHOTO_QUALITY = 60  # 保持 200px 原尺寸，仅降 quality（锚点按像素，禁止缩放）
FRAME_QUALITY = 82  # 卡板 PNG→WEBP 质量（33 张 30.8MB→3.7MB，省 88%）


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def compress_type_for(name):
    """JSON 文本走 DEFLATE（实测省 85%），图片已是压缩格式保持 STORED。"""
    return zipfile.ZIP_DEFLATED if name.lower().endswith('.json') else zipfile.ZIP_STORED


def backfill_photo_urls(players_path, photo_dir, manifest_path):
    """按实际头像文件兜底回填 photoUrl，返回 (修正后并写盘的 players 路径, 回填条数)。

    优先以 photo_pack/photos 里真实存在的文件为准，避免回填到不存在的图；
    photo_manifest.json 作为「本应存在」的补充，仅在文件确实落地时才写入。
    """
    have = set()
    if os.path.isdir(photo_dir):
        for name in os.listdir(photo_dir):
            m = re.match(r'p(\d+)\.webp$', name)
            if m:
                have.add(m.group(1))
    expected = set()
    if os.path.exists(manifest_path):
        try:
            with open(manifest_path, encoding='utf-8') as f:
                expected = set(json.load(f).keys())
        except Exception:  # noqa: BLE001
            pass
    usable = have  # 只回填到真实存在的文件，杜绝空链
    with open(players_path, encoding='utf-8') as f:
        players = json.load(f)
    fixed = 0
    for r in players:
        if r.get('photoUrl'):
            # 已有引用统一规范成 .webp（旧 .png 引用在包里只有 webp 会失效）
            m = re.search(r'p(\d+)\.(?:webp|png)$', r['photoUrl'])
            if m and m.group(1) in have:
                want = f'pack/photos/p{m.group(1)}.webp'
                if r['photoUrl'] != want:
                    r['photoUrl'] = want
                    fixed += 1
            continue
        pid = str(r.get('playerId') or r.get('photo_pid') or '')
        iid = str(r.get('itemId') or '')
        pick = pid if pid in usable else (iid if iid in usable else None)
        if pick:
            r['photoUrl'] = f'pack/photos/p{pick}.webp'
            fixed += 1
    out_path = os.path.join(OUT, '_players_fixed_tmp.json')
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(players, f, ensure_ascii=False, separators=(',', ':'))
    return out_path, fixed, len(players)


def recompress_photo(src_path, quality):
    """保持原尺寸 + 透明通道重编码 webp，返回字节；失败则回退原始字节。

    convert('RGB') 会把 EA 头像的透明底压成黑底（旧包 7136 张全中招），
    必须保留 RGBA；exact=True 防止 PIL 把全透明像素的 RGB 预乘/清零。
    """
    try:
        from PIL import Image
        with Image.open(src_path) as im:
            im = im.convert('RGBA')
            buf = io.BytesIO()
            im.save(buf, 'WEBP', quality=quality, method=4, exact=True)
            data = buf.getvalue()
        if len(data) < 500:
            raise ValueError('too small')
        return data
    except Exception:  # noqa: BLE001
        with open(src_path, 'rb') as f:
            return f.read()


def frame_to_webp(src_path, quality):
    """卡板 PNG 转 RGBA WEBP，返回 (打包名, 字节)；失败回退原 PNG。"""
    try:
        from PIL import Image
        with Image.open(src_path) as im:
            im = im.convert('RGBA')
            buf = io.BytesIO()
            im.save(buf, 'WEBP', quality=quality, method=4, exact=True)
            data = buf.getvalue()
        if len(data) < 500:
            raise ValueError('too small')
        return os.path.basename(src_path)[:-4] + '.webp', data
    except Exception:  # noqa: BLE001
        with open(src_path, 'rb') as f:
            return os.path.basename(src_path), f.read()


def main():
    os.makedirs(OUT, exist_ok=True)
    photo_pack = os.path.join(RAW, 'photo_pack')
    photo_dir = os.path.join(photo_pack, 'photos')

    # ---- 1) 兜底回填 photoUrl，并改用修正版 players.json 打包 ----
    src_players = os.path.join(PACK, 'players.json')
    manifest_src = os.path.join(RAW, 'photo_manifest.json')
    players_pack, n_fixed, n_players = backfill_photo_urls(
        src_players, photo_dir, manifest_src)
    print(f'photoUrl 兜底回填 {n_fixed} 张（球员总数 {n_players}）')

    entries = []
    entries.append(('pack/players.json', players_pack))

    # 卡板锚点必须随包下发：新增稀有度（如 r17/r18/r19/r21）只更新卡板不更新锚点
    # 会让头像/胶囊/金标全部错位。App 端优先读 filesDir/pack/frame_insets.json。
    src_insets = os.path.join(PACK, 'frame_insets.json')
    if os.path.exists(src_insets):
        entries.append(('pack/frame_insets.json', src_insets))

    # 锚点：新数据包优先（4475 条，key 纯数字），回退内置旧版
    src_metrics = os.path.join(photo_pack, 'photo_metrics.json')
    if not os.path.exists(src_metrics):
        src_metrics = os.path.join(PACK, 'photo_metrics.json')
    if os.path.exists(src_metrics):
        entries.append(('pack/photo_metrics.json', src_metrics))

    # ---- 2) 头像：实际存在即打包（不做 photoUrl 引用过滤），重编码控体积 ----
    photo_bytes = {}
    if os.path.isdir(photo_dir):
        for name in sorted(os.listdir(photo_dir)):
            if not name.endswith('.webp'):
                continue
            photo_bytes[name] = recompress_photo(os.path.join(photo_dir, name), PHOTO_QUALITY)
    print(f'头像打包 {len(photo_bytes)} 张（q{PHOTO_QUALITY}）')

    # 特殊卡半身像：仍按 cardPhotoUrl 引用过滤（这类文件少、不做重编码）
    import re as _re
    used_cards = set()
    try:
        with open(players_pack, encoding='utf-8') as _f:
            for _r in json.load(_f):
                cp = _r.get('cardPhotoUrl') or ''
                if cp:
                    used_cards.add(cp.rsplit('/', 1)[-1])
    except Exception:  # noqa: BLE001
        used_cards = None
    card_entries = []
    card_dir = os.path.join(photo_pack, 'card_photos')
    if os.path.isdir(card_dir):
        for name in sorted(os.listdir(card_dir)):
            if used_cards is not None and name not in used_cards:
                continue
            card_entries.append((f'pack/card_photos/{name}', os.path.join(card_dir, name)))

    # ---- 3) 动态卡板：PNG→WEBP(q82)，体积 30.8MB→3.7MB ----
    dyn_dir = os.path.join(RAW, 'dynamic_frames')
    frame_bytes = {}
    if os.path.isdir(dyn_dir):
        for name in sorted(os.listdir(dyn_dir)):
            if name.endswith('.png') and not name.endswith('.raw.png'):
                pack_name, data = frame_to_webp(os.path.join(dyn_dir, name), FRAME_QUALITY)
                frame_bytes[pack_name] = data
    print(f'动态卡板打包 {len(frame_bytes)} 张（q{FRAME_QUALITY}）')

    # 注：徽章库（badges/）不打入数据包——体积 29MB 会顶破 GitHub 100MB 上限，
    #     且新徽章（含 1v1_close_down_plus）已随 APK 内置资源下发，无需热更新。

    # ---- 5) meta.json ----
    meta_path = os.path.join(OUT, '_meta_tmp.json')
    n_photo = len(photo_bytes)
    n_card = len(card_entries)
    with open(meta_path, 'w', encoding='utf-8') as f:
        json.dump({
            'version': VERSION,
            'count': n_photo + n_card,
            'generatedAt': time.strftime('%Y-%m-%d'),
            'note': f'球员 {n_players} · 头像 {n_photo} · 半身像 {n_card} · photoUrl回填 {n_fixed}',
        }, f, ensure_ascii=False)
    entries.append(('pack/meta.json', meta_path))

    # ---- 6) 写 zip：JSON 走 DEFLATE，图片保持 STORED ----
    with zipfile.ZipFile(ZIP_PATH, 'w', zipfile.ZIP_STORED, allowZip64=True) as z:
        for rel, src in entries:
            z.write(src, rel, compress_type=compress_type_for(rel))
        for name, data in photo_bytes.items():
            z.writestr(f'pack/photos/{name}', data, compress_type=zipfile.ZIP_STORED)
        for name, data in frame_bytes.items():
            z.writestr(f'pack/frames/{name}', data, compress_type=zipfile.ZIP_STORED)
        for rel, src in card_entries:
            z.write(src, rel, compress_type=compress_type_for(rel))
    os.remove(meta_path)
    os.remove(players_pack)

    zip_sha = sha256_file(ZIP_PATH)
    zip_size = os.path.getsize(ZIP_PATH)
    man = {
        'version': VERSION,
        'generatedAt': time.strftime('%Y-%m-%d'),
        'players': n_players,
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
    print(f'files: photos={n_photo}, cardPhotos={n_card}, photoUrl回填={n_fixed}')
    print('NEXT: 部署 release/，把 MANIFEST 的 zipUrl <BASE> 替换为真实前缀')


if __name__ == '__main__':
    main()
