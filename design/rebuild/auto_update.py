# -*- coding: utf-8 -*-
"""云端全自动更新编排器（GitHub Actions / 本地均可运行）。

一条命令完成：拉取球员数据 → 官方卡板 → 徽章 → 头像/半身像 → 打包 → 生成清单。
产物位于 release/，由 workflow 推到 gh-pages 分支，App 从固定 URL 拉取。

用法：
    python design/rebuild/auto_update.py                 # 快速模式（球员数据用缓存）
    python design/rebuild/auto_update.py --mode full     # 全量（重抓 fut.gg + EA，20-30 分钟）
    python design/rebuild/auto_update.py --steps photos,build  # 只跑指定步骤（调试用）

环境变量：
    FUT_ROOT          项目根目录（CI 里由 workflow 注入 ${{ github.workspace }}）
    FUT_BASE_URL      公网发布前缀，例如 https://<user>.github.io/<repo>
                      注入后 manifest 的 zipUrl 会写成 <BASE>/fut_squad_pack.zip
    FUT_MODE          full / quick（默认 quick；--mode 优先）
"""

import argparse
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get('FUT_ROOT') or os.path.dirname(os.path.dirname(HERE))
MODE = 'quick'  # 由 main() 解析后覆盖，run_step 传给子脚本（full 时强制重拉列表）
RELEASE_DIR = os.path.join(ROOT, 'assets_src', 'fc27_raw', 'release')
MANIFEST_PATH = os.path.join(RELEASE_DIR, 'update_manifest.json')

# 每个模式的执行步骤；full 比 quick 多拉球员数据和徽章
STEPS_QUICK = ['prices', 'players-inc', 'substats', 'substats-fix', 'frames', 'photos', 'build']
STEPS_FULL = ['players', 'prices', 'substats', 'substats-fix', 'frames', 'badges', 'photos', 'build']
STEP_SCRIPT = {
    'players': ('fetch_players.py', '球员数据（fut.gg + EA 全量）'),
    'players-inc': ('fetch_players_incremental.py', '球员数据增量（sitemap 新卡/变更）'),
    'substats': ('fetch_substats_fix.py', '小数据补齐（EA 源 + fut.gg all-versions）'),
    'substats-fix': ('fetch_substats_allversions.py', '特殊卡细分属性修正（all-versions 缓存）'),
    'prices':  ('fetch_prices.py', '球员价格（PC，fut.gg R2 索引）'),
    'frames':  ('fetch_frames.py', '官方卡板'),
    'badges':  ('fetch_badges_v2.py', '徽章'),
    'photos':  ('fetch_photos.py', '头像 + 特殊卡半身像'),
    'build':   ('build_release.py', '打包发布包'),
}
# 失败不中断整条流水线的非关键步骤
NON_CRITICAL = {'prices', 'players-inc', 'substats'}


def log(msg):
    print(f'[{time.strftime("%H:%M:%S")}] {msg}', flush=True)


def run_step(step):
    script, label = STEP_SCRIPT[step]
    path = os.path.join(HERE, script)
    if not os.path.exists(path):
        raise FileNotFoundError(f'缺少脚本：{path}')
    log(f'=== {label} ===')
    env = dict(os.environ, PYTHONIOENCODING='utf-8', FUT_MODE=MODE)
    proc = subprocess.run([sys.executable, path], cwd=ROOT, env=env)
    if proc.returncode != 0:
        if step in NON_CRITICAL:
            log(f'--- {label} 失败（非关键步骤，继续）---')
            return
        raise RuntimeError(f'{script} 退出码 {proc.returncode}')
    log(f'--- {label} 完成 ---')


def patch_manifest(base_url):
    """把 manifest 的 zipUrl 占位 <BASE> 替换成真实公网前缀。"""
    if not os.path.exists(MANIFEST_PATH):
        raise FileNotFoundError(f'清单未生成：{MANIFEST_PATH}')
    with open(MANIFEST_PATH, encoding='utf-8') as f:
        man = json.load(f)
    if base_url:
        base = base_url.rstrip('/')
        man['zipUrl'] = f'{base}/fut_squad_pack.zip'
        log(f'zipUrl -> {man["zipUrl"]}')
    else:
        man['zipUrl'] = man.get('zipUrl', '').replace('<BASE>/', '')
        log('未配置 FUT_BASE_URL，zipUrl 保持相对路径（仅本地/导入测试用）')
    with open(MANIFEST_PATH, 'w', encoding='utf-8') as f:
        json.dump(man, f, ensure_ascii=False, indent=2)
    return man


def write_summary(man):
    """写一份人类可读的更新摘要，供 Release 页面/日志展示。"""
    path = os.path.join(RELEASE_DIR, 'UPDATE_INFO.txt')
    text = (
        f"FC27 数据自动更新\n"
        f"版本：{man.get('version', '')}\n"
        f"生成时间：{man.get('generatedAt', '')}\n"
        f"球员：{man.get('players', 0)} 名\n"
        f"头像：{man.get('avatars', 0)} 张\n"
        f"特殊卡半身像：{man.get('cardPhotos', 0)} 张\n"
        f"数据包：{man.get('size', 0) / 1e6:.1f} MB\n"
        f"SHA-256：{man.get('sha256', '')}\n"
    )
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text)
    log(f'摘要 -> {path}')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--mode', choices=['quick', 'full'],
                    default=os.environ.get('FUT_MODE', 'quick'))
    ap.add_argument('--steps', help='逗号分隔的步骤名，覆盖 mode 默认步骤')
    ap.add_argument('--base-url', default=os.environ.get('FUT_BASE_URL', ''))
    args = ap.parse_args()

    global MODE
    MODE = args.mode

    steps = args.steps.split(',') if args.steps else (
        STEPS_FULL if args.mode == 'full' else STEPS_QUICK)
    steps = [s.strip() for s in steps if s.strip()]
    unknown = [s for s in steps if s not in STEP_SCRIPT]
    if unknown:
        ap.error(f'未知步骤：{unknown}，可选 {list(STEP_SCRIPT)}')

    # 云端全新仓库只有脚本，没有 app/assets 目录。脚本要往这些路径写产物，先建好。
    required_dirs = [
        os.path.join(ROOT, 'app', 'src', 'main', 'assets', 'pack'),
        os.path.join(ROOT, 'app', 'src', 'main', 'assets', 'badges'),
        os.path.join(ROOT, 'app', 'src', 'main', 'assets', 'frames'),
        os.path.join(ROOT, 'assets_src', 'fc27_raw'),
        os.path.join(ROOT, 'assets_src', 'fc27_raw', 'photo_pack'),
        os.path.join(ROOT, 'assets_src', 'fc27_raw', 'release'),
        os.path.join(HERE, 'frames_raw_official'),
    ]
    for d in required_dirs:
        os.makedirs(d, exist_ok=True)

    log(f'开始自动更新：mode={args.mode} steps={steps}')
    log(f'ROOT={ROOT}')
    t0 = time.time()
    try:
        for step in steps:
            run_step(step)
        man = patch_manifest(args.base_url)
        write_summary(man)
        log(f'全部完成，耗时 {int(time.time() - t0)} 秒')
        log(f'版本 {man.get("version")} · 球员 {man.get("players")} · '
            f'头像 {man.get("avatars")} · 半身像 {man.get("cardPhotos")}')
    except Exception as e:  # noqa: BLE001
        log(f'失败：{e}')
        sys.exit(1)


if __name__ == '__main__':
    main()
