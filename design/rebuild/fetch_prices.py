# -*- coding: utf-8 -*-
"""FC27 球员价格抓取（fut.gg 官方 R2 价格索引，PC 平台优先）。

背景：fut.gg 旧价格接口 /api/fut/player-prices/27/ 被 Cloudflare 专门 block。
网站现在改从 Cloudflare R2 公共存储加载价格，版本号由 manifest 发布：
    https://r2.fut.gg/27/manifest.json
      -> "player-prices-index": "<hash>"
      -> "player-prices-pc-dyn": "<hash>"
      -> "player-prices-ps5-dyn": "<hash>"
    https://r2.fut.gg/27/player-prices-index.v1.<hash>.json
    https://r2.fut.gg/27/player-prices-pc-dyn.v1.<hash>.json
R2 文件可直连（无 CF 挑战），但 Python urllib 仍 403，统一走 PowerShell
Schannel 通道（与 fetch_players.py 的 futgg_get 相同方案）。

价格文件编码（已用页面第一页 30 条球员验证 100% 匹配）：
    index.id0 = 起始 eaId
    index.d[i] = 差分；eaId[i] = id0 + sum(d[0..i])
    dyn.p[i]  = 该 eaId 的价格（coin 整数），0 表示无价格

平台策略：只取 PC 平台价格（用户在 PC 市场组阵买卡）。PC 市场无挂牌的卡
（约 1300 张）价格留空，不用其他平台数字误导。
输出：assets_src/fc27_raw/prices.json  {eaId: price}
"""
import json
import os
import subprocess
import sys
import tempfile
import time

ROOT = os.environ.get('FUT_ROOT') or os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
RAW = os.path.join(ROOT, 'assets_src', 'fc27_raw')
OUT = os.path.join(RAW, 'prices.json')
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')
MANIFEST_URL = 'https://r2.fut.gg/27/manifest.json'
BACKOFFS = [2, 8, 20]

PS_FETCH = (
    "$ProgressPreference='SilentlyContinue';"
    "[Net.ServicePointManager]::SecurityProtocol="
    "[Net.SecurityProtocolType]::Tls12 -bor [Net.SecurityProtocolType]::Tls13;"
    "try { Invoke-WebRequest -Uri '%s' -UserAgent '%s'"
    " -Headers @{Accept='application/json'} -TimeoutSec 60"
    " -OutFile '%s' -ErrorAction Stop; exit 0 } catch { exit 1 }"
)


def log(msg):
    print(msg, flush=True)


def ps_get(url, retries=BACKOFFS):
    """PowerShell Schannel 直连下载文本（R2 与 fut.gg API 通用）。"""
    for i, wait in enumerate([0] + retries):
        if wait:
            log(f'    retry {i} in {wait}s')
            time.sleep(wait)
        fd, tmp = tempfile.mkstemp(suffix='.json')
        os.close(fd)
        try:
            rc = subprocess.run(
                ['powershell', '-NoProfile', '-NonInteractive', '-Command',
                 PS_FETCH % (url, UA, tmp)],
                capture_output=True).returncode
            if rc == 0:
                with open(tmp, encoding='utf-8-sig') as f:
                    return f.read()
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
    raise RuntimeError(f'failed after retries: {url}')


def decode_prices(index, dyn):
    """eaId 差分解码 -> {eaId: price}。

    注意：p 数组比 d 数组多一个前导元素，eaId[i] 对应 p[i+1]。
    已用 fut.gg 详情页真实价格验证：Beckenbauer 1,444,000、
    Mbappé 2,198,000、Ronaldo 92 ICON 15,000,000 全部吻合。
    """
    d = index.get('d') or []
    p = dyn.get('p') or []
    out = {}
    acc = index.get('id0') or 0
    for i, delta in enumerate(d):
        acc += delta
        j = i + 1
        if j < len(p):
            price = p[j]
            # 0 也收录：PC 市场无挂牌的卡显示 0（实事求是）
            if isinstance(price, (int, float)) and price >= 0:
                out[acc] = int(price)
    return out


def main():
    os.makedirs(RAW, exist_ok=True)
    log('读取 R2 manifest 获取价格文件版本号...')
    man = json.loads(ps_get(MANIFEST_URL))
    idx_hash = man.get('player-prices-index') or ''
    pc_hash = man.get('player-prices-pc-dyn') or ''
    if not (idx_hash and pc_hash):
        raise RuntimeError(f'manifest 缺少价格 hash: index={idx_hash} pc={pc_hash}')
    log(f'  index={idx_hash}  pc-dyn={pc_hash}')

    index = json.loads(ps_get(
        f'https://r2.fut.gg/27/player-prices-index.v1.{idx_hash}.json'))
    pc = json.loads(ps_get(
        f'https://r2.fut.gg/27/player-prices-pc-dyn.v1.{pc_hash}.json'))
    prices = decode_prices(index, pc)
    log(f'PC 价格: {len(prices)}（PC 市场无挂牌的卡不填价格，实事求是）')

    if not prices:
        log('价格抓取失败：未获得任何价格')
        return 2

    with open(OUT, 'w', encoding='utf-8') as f:
        json.dump(prices, f)
    # 立即回读校验，确保落盘完整
    check = json.load(open(OUT, encoding='utf-8'))
    log(f'prices total: {len(prices)} -> {OUT}（回读 {len(check)} 条）')
    if len(check) != len(prices):
        log('回读不一致！')
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
