#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
iKUUU 机场每日签到 - 浏览器自动登录版

ikuuu 现在随机返回三种 GeeTest V4 验证码：
  nine  九宫格（选 N 个与参考图标相同的格子）
  click 文字点选（按参考图顺序点击指定的字）
  icon  图标点选（暂不处理，答错后会自动换题）

v6 关键结论（本地实测，判据是服务端返回，不只是客户端 isReady）：
  1. 九宫格改用「拼图 + 逐格判定」：把参考图标和 9 个格子拼成一张带编号的图，
     一次调用让模型对 9 格逐格输出「是/否」。实测 19/20 通过。
     旧做法是「参考图命名 + 9 格逐个命名 + 字符串匹配」，要 10 次调用，
     名称一旦同义（闹钟/时钟）就错配，实测 0/8。
  2. 模型必须用 glm-4.1v-thinking-flash。同题同图对比：glm-4v-flash 约 50%，
     thinking 版 95%。后者慢（10~25s/次）但免费，值得等。
  3. 题型是每次加载页面重新抽的（实测 15 次：icon 7 / word 5 / nine 3），
     所以策略是「重新加载换题型」，最多 16 次，抽到九宫格就解。
  4. 服务端强制校验：不带 captcha_result 提交 /auth/login 直接返回 captcha_failed。
     已用假账号端到端实测：解完提交返回 user_not_found（而不是 captcha_failed），
     证明 token 真的被服务端接受，不是只骗过前端。

v5 修复（必须保留，否则拼图里的图全是黑的）：
  极验的提示图是「RGB 全 0 + alpha 变化」的 RGBA PNG，直接 convert('RGB')
  会得到一张纯黑图，模型只能瞎猜。open_img() 统一先合成到白底。

环境变量：
  IKUUU_EMAIL      必填，账号邮箱
  IKUUU_PASSWD     必填，账号密码
  IKUUU_DOMAINS    可选，逗号分隔域名，默认 ikuuu.top,ikuuu.pw,ikuuu.org
  ZHIPU_API_KEY    必填（否则九宫格无解），智谱免费视觉模型 Key
  ZHIPU_MODEL      可选，默认 glm-4.1v-thinking-flash
  SCKEY            可选，Server酱密钥
  PUSHPLUS_TOKEN   可选，PushPlus 密钥
"""
import base64
import io
import json
import os
import random
import re
import sys
import time

import requests

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:
    Image = ImageDraw = ImageFont = None

try:
    import ddddocr
except Exception:
    ddddocr = None

# ddddocr 自己依赖 numpy + opencv，这里直接复用，不需要额外安装
try:
    import cv2
    import numpy as np
except Exception:
    cv2 = None
    np = None

# === 强制 UTF-8 输出 ===
if sys.stdout.encoding != 'utf-8':
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8')

from playwright.sync_api import sync_playwright

# === 配置 ===
EMAIL = os.environ.get('IKUUU_EMAIL', '').strip()
PASSWD = os.environ.get('IKUUU_PASSWD', '').strip()
DOMAINS_RAW = os.environ.get('IKUUU_DOMAINS', '').strip()
DOMAINS = [d.strip() for d in DOMAINS_RAW.split(',') if d.strip()] if DOMAINS_RAW else [
    'ikuuu.top', 'ikuuu.pw', 'ikuuu.org',
]
ZHIPU_API_KEY = os.environ.get('ZHIPU_API_KEY', '').strip()
# 视觉模型可切换：glm-4v-flash 快（约 1s）但弱；glm-4.1v-thinking-flash 慢（10~25s）但判断更准。
# 两者都免费，用 ZHIPU_MODEL 环境变量切换。
VLM_MODEL = os.environ.get('ZHIPU_MODEL', 'glm-4.1v-thinking-flash').strip() \
    or 'glm-4.1v-thinking-flash'
SCKEY = os.environ.get('SCKEY', '').strip()
PUSHPLUS_TOKEN = os.environ.get('PUSHPLUS_TOKEN', '').strip()

VERSION = 'v6.0-2026-11-29'

# 当前正在处理的域名，fetch_image 用它拼 referer
_CUR_DOMAIN = DOMAINS[0] if DOMAINS else 'ikuuu.top'

UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36')

MAX_PAGE_LOADS = 16     # 单域名内最多重新加载几次登录页（每次都会重新抽验证码题型）
DOMAIN_RETRY = 2        # 单个域名最多整体尝试几次
# 模板匹配的定位置信度下限。低于这个分就不硬点（点了也是白送一次失败）。
# 实测：字形复杂时真匹配在 0.55~0.65，简单字（元/茶）只有 0.44 左右，
# 所以阈值不能定太高，否则汉字点选永远不敢出手。
MIN_LOCATE_SCORE = 0.26
_LAST_DOM_DUMPED = False
# 视觉模型调用总量上限，防止连续失败烧穿免费额度
MAX_VLM_CALLS = 500
_vlm_calls = 0

# 九宫格里这些回答代表"没有可用物体"，不参与匹配
def push(title, content):
    """推送通知（Server酱 / PushPlus 二选一）"""
    if SCKEY and SCKEY != '1':
        try:
            requests.post(f'https://sctapi.ftqq.com/{SCKEY}.send',
                          data={'title': title, 'desp': content}, timeout=10)
            print('Server酱推送完成')
        except Exception as e:
            print(f'推送失败: {e}')
    elif PUSHPLUS_TOKEN and PUSHPLUS_TOKEN != '1':
        try:
            requests.post('http://www.pushplus.plus/send',
                          json={'token': PUSHPLUS_TOKEN, 'title': title,
                                'content': content, 'template': 'json'}, timeout=10)
            print('PushPlus 推送完成')
        except Exception as e:
            print(f'推送失败: {e}')
    else:
        print('未配置消息推送')


def captcha_ready(page):
    """极验是否已经完成验证（页面 JS 暴露了 Captcha.isReady()）"""
    try:
        return bool(page.evaluate(
            "() => !!(window.Captcha && typeof window.Captcha.isReady === 'function'"
            " && window.Captcha.isReady())"))
    except Exception:
        return False


def click_first(page, selectors, timeout=2500):
    """依次尝试多个选择器，点到第一个可见元素就返回 True"""
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible():
                loc.click(timeout=timeout)
                print(f'  点击元素: {sel}')
                return True
        except Exception:
            continue
    return False


# ---------------------------------------------------------------- 视觉模型

def vlm_chat(prompt, images, retries=2):
    """调用智谱 OpenAI 兼容接口，images 为图片字节列表，返回文本"""
    global _vlm_calls
    if _vlm_calls >= MAX_VLM_CALLS:
        print(f'[验证码] 视觉模型调用已达上限 {MAX_VLM_CALLS} 次，跳过')
        return ''
    content = [{'type': 'text', 'text': prompt}]
    for img in images:
        if not img:
            continue
        b64 = base64.b64encode(img).decode('utf-8')
        content.append({'type': 'image_url',
                        'image_url': {'url': f'data:image/png;base64,{b64}'}})

    last_err = None
    for i in range(retries + 1):
        _vlm_calls += 1
        try:
            resp = requests.post(
                'https://open.bigmodel.cn/api/paas/v4/chat/completions',
                headers={'Authorization': f'Bearer {ZHIPU_API_KEY}',
                         'Content-Type': 'application/json'},
                json={'model': VLM_MODEL, 'temperature': 0.01,
                      'messages': [{'role': 'user', 'content': content}]},
                timeout=120,
            )
            result = resp.json()
            if 'error' in result:
                msg = str(result['error'])
                last_err = msg
                # 429 / 限流：退避后重试
                if i < retries and ('429' in msg or 'rate' in msg.lower()
                                    or '频繁' in msg or '1305' in msg):
                    time.sleep(1.5 * (i + 1))
                    continue
                print(f'[验证码] 视觉模型返回错误: {msg[:160]}')
                return ''
            text = result['choices'][0]['message']['content'] or ''
            # thinking 系列会在答案外包一层 <|begin_of_box|>...</|end_of_box|>
            text = re.sub(r'<\|[^|]*\|>', '', text)
            return text.strip()
        except Exception as e:
            last_err = f'{type(e).__name__}: {e}'
            if i < retries:
                time.sleep(1.5 * (i + 1))
                continue
    print(f'[验证码] 视觉模型调用失败: {last_err}')
    return ''


# ---------------------------------------------------------------- 图像工具

def open_img(data):
    """
    图片字节 -> PIL RGB。带 alpha 的图先合成到白底。

    【关键】极验的参考字图是「RGB 全 0 + alpha 变化」的 PNG。
    直接 convert('RGB') 会把整张图变成纯黑，模型只能瞎猜
    （v4 日志里的「请输入：jfdl」「灰色字母」就是这么来的）。
    """
    if not data or Image is None:
        return None
    try:
        im = Image.open(io.BytesIO(data))
        if im.mode in ('RGBA', 'LA', 'P'):
            im = im.convert('RGBA')
            canvas = Image.new('RGBA', im.size, (255, 255, 255, 255))
            im = Image.alpha_composite(canvas, im)
        return im.convert('RGB')
    except Exception:
        return None


def img_to_png(img):
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return buf.getvalue()


def fetch_image(url, referer=None):
    """下载极验的背景图资源（原始分辨率，比元素截图更清晰）。
    referer 必须跟当前域名一致：写死 ikuuu.top 时，.pw/.org 的图会取不到，
    只能退化成元素截图，截到的是 yqkx/jfdl 这种随机字母占位符。"""
    if not url or not url.startswith('http'):
        return None
    ref = referer or f'https://{_CUR_DOMAIN}/'
    try:
        r = requests.get(url, timeout=15,
                         headers={'user-agent': UA, 'referer': ref})
        if r.ok and len(r.content) > 100:
            return r.content
    except Exception:
        pass
    return None


def shot_el(page, selector, idx=0):
    """对第 idx 个匹配元素截图，失败返回 None"""
    try:
        loc = page.locator(selector)
        if loc.count() <= idx:
            return None
        return loc.nth(idx).screenshot(timeout=3000)
    except Exception:
        return None


def warm_channel(img):
    """
    R + G - 2B 通道。

    极验 word 型的汉字是「棕黄描边 + 暗褐填充」，偏暖；背景是蓝绿灰的
    彩色噪点，偏冷。两者相减后汉字变成亮块、背景被压平，笔画一下就清楚了。
    实测这一步比任何灰度/边缘预处理都有效（灰度上 ddddocr、RapidOCR 都是 0 个框，
    暖色通道上肉眼直接可读）。
    """
    if cv2 is None or np is None or img is None:
        return None
    a = np.asarray(img.convert('RGB'), dtype=np.float32)
    w = a[:, :, 0] + a[:, :, 1] - 2.0 * a[:, :, 2]
    w = cv2.GaussianBlur(w, (0, 0), 1.2)
    mn, mx = float(w.min()), float(w.max())
    if mx - mn < 1e-3:
        return None
    return ((w - mn) / (mx - mn)).astype(np.float32)


def glyph_template(png_bytes):
    """
    参考字 PNG -> 「描边正权重 − 0.6×内芯」的零均值模板。

    这个形状是实测出来的，不是猜的：暖色通道里字形呈现为**亮描边 + 偏暗填充**，
    所以模板必须边缘给正权重、内部给负权重。
    - 直接拿实心字形当模板（正权重铺满）：合成图上 0/3，误差 70~110px
    - 换成 ring - 0.6*core：合成图上 3/3，误差 2~3px
    """
    if cv2 is None or np is None or Image is None or not png_bytes:
        return None
    try:
        im = Image.open(io.BytesIO(png_bytes))
        if im.mode != 'RGBA':
            im = im.convert('RGBA')
        alpha = np.asarray(im.getchannel('A'), dtype=np.float32) / 255.0
    except Exception:
        return None
    if alpha.shape[0] < 16 or alpha.shape[1] < 16:
        return None

    m = (alpha > 0.4).astype(np.uint8)
    k = np.ones((3, 3), np.uint8)
    ring = (cv2.dilate(m, k, iterations=2) - m).astype(np.float32)
    core = cv2.erode(m, k, iterations=1).astype(np.float32)
    t = cv2.GaussianBlur(ring - 0.6 * core, (0, 0), 1.2)
    t = t - t.mean()
    return t if float(np.abs(t).sum()) > 1e-3 else None


def match_glyph(warm, tpl, topk=12,
                scales=None, angles=None):
    """
    在暖色通道上做多尺度 + 多角度模板匹配，返回候选 [(score, cx, cy, w, h)]。

    字形大小和旋转每个字都不一样（实测同一张图里 0.75~0.95、-15°~+10°），
    所以必须扫一遍。300x200 的图跑 11x11 组合只要几十毫秒。

    【极性】同一通道里字的极性会变：有的题字是亮的（暖色描边），
    有的题字是暗的。因为 corr(-T, I) == -corr(T, I)，
    取 max(最大正相关, -最小负相关) 就能一次覆盖两种极性，不用跑两遍。
    """
    if cv2 is None or np is None or warm is None or tpl is None:
        return []
    if scales is None:
        scales = np.arange(0.65, 1.16, 0.05)
    if angles is None:
        angles = range(-25, 26, 5)

    H, W = warm.shape
    h0, w0 = tpl.shape
    found = []
    for s in scales:
        for ang in angles:
            nw, nh = int(round(w0 * s)), int(round(h0 * s))
            if nw < 20 or nh < 20 or nh >= H or nw >= W:
                continue
            t = cv2.resize(tpl, (nw, nh), interpolation=cv2.INTER_AREA)
            m = cv2.getRotationMatrix2D((nw / 2.0, nh / 2.0), ang, 1.0)
            t = cv2.warpAffine(t, m, (nw, nh))
            if float(t.std()) < 1e-6:
                continue
            res = cv2.matchTemplate(warm, t.astype(np.float32), cv2.TM_CCOEFF_NORMED)
            mn, mx, mnloc, mxloc = cv2.minMaxLoc(res)
            if mx >= -mn:
                score, loc = float(mx), mxloc
            else:
                score, loc = float(-mn), mnloc
            found.append((score, loc[0] + nw / 2.0, loc[1] + nh / 2.0, nw, nh))
    found.sort(key=lambda x: -x[0])
    return found[:topk]


def assign_positions(per_char, gap=0.65):
    """
    把候选位置分配给各个待点字：分数从高到低贪心取，同一个位置不能给两个字用。
    不做这个约束的话，字形相近的两个字会一起挤到图上最像的那一块。
    """
    pool = []
    for ci, cands in enumerate(per_char):
        for sc, cx, cy, w, h in cands:
            pool.append((sc, ci, cx, cy, max(w, h)))
    pool.sort(key=lambda t: -t[0])

    chosen = [None] * len(per_char)
    taken = []
    for sc, ci, cx, cy, size in pool:
        if chosen[ci] is not None:
            continue
        if any(abs(cx - tx) < gap * (size + ts) / 2.0 and
               abs(cy - ty) < gap * (size + ts) / 2.0 for tx, ty, ts in taken):
            continue
        chosen[ci] = (sc, cx, cy)
        taken.append((cx, cy, size))
    return chosen


# ---------------------------------------------------------------- OCR 定位

_DET = None
_DET_TRIED = False
_OCR = None
_OCR_TRIED = False




def get_ocr():
    """懒加载 ddddocr 的单字分类器（免费，比调 API 快得多）"""
    global _OCR, _OCR_TRIED
    if _OCR_TRIED:
        return _OCR
    _OCR_TRIED = True
    if ddddocr is None:
        return None
    for kwargs in ({'show_ad': False}, {}):
        try:
            _OCR = ddddocr.DdddOcr(**kwargs)
            print('[验证码] 单字分类器已就绪 (ddddocr)')
            return _OCR
        except TypeError:
            continue
        except Exception as e:
            print(f'[验证码] 单字分类器初始化失败: {type(e).__name__}: {e}')
            return None
    return None






def classify_char(img_bytes):
    """ddddocr 单字分类（免费），失败返回空串"""
    ocr = get_ocr()
    if ocr is None or not img_bytes:
        return ''
    try:
        r = (ocr.classification(img_bytes) or '').strip()
    except Exception:
        return ''
    # 只接受单个汉字，多字说明这一块框住了两个以上字符
    cs = re.findall(r'[\u4e00-\u9fff]', r)
    return cs[0] if len(cs) == 1 else ''










# ---------------------------------------------------------------- DOM 判型

def dump_geetest_dom(page):
    """把页面上所有 geetest 相关元素的真实结构打印到日志（关键诊断）"""
    try:
        nodes = page.evaluate("""() => {
            const all = Array.from(document.querySelectorAll('*'));
            const out = [];
            for (const el of all) {
                const cls = (el.className && el.className.toString()) || '';
                if (!/geetest|captcha|verify/i.test(cls)) continue;
                const r = el.getBoundingClientRect();
                if (r.width < 5 || r.height < 5) continue;
                const cs = getComputedStyle(el);
                out.push({
                    tag: el.tagName,
                    cls: cls.slice(0, 140),
                    x: Math.round(r.x), y: Math.round(r.y),
                    w: Math.round(r.width), h: Math.round(r.height),
                    vis: cs.visibility, disp: cs.display,
                    text: (el.innerText || '').trim().slice(0, 40)
                });
            }
            return out.slice(0, 60);
        }""")
        print(f'[诊断] geetest 元素共 {len(nodes)} 个:')
        for n in nodes:
            print(f"   {n['tag']:6s} [{n['x']},{n['y']} {n['w']}x{n['h']}] "
                  f"{n['cls']}" + (f" | {n['text']}" if n['text'] else ''))
    except Exception as e:
        print(f'[诊断] DOM dump 失败: {e}')


def captcha_state(page):
    """一次性读出验证码类型、区域、格子、题目等结构化信息"""
    try:
        return page.evaluate("""() => {
            const q = s => document.querySelector(s);
            const rect = el => {
                if (!el) return null;
                const r = el.getBoundingClientRect();
                return {x: r.x, y: r.y, w: r.width, h: r.height};
            };
            const bgOf = el => {
                if (!el) return '';
                const v = getComputedStyle(el).backgroundImage || '';
                const m = v.match(/url\\(["']?(.*?)["']?\\)/);
                return m ? m[1] : '';
            };
            // 极验 V4 参考图在 <img src>（原图 128~200px），background-image 恒为 none。
            const nineEl = q('.geetest_subitem.geetest_nine');
            const clickEl = q('.geetest_subitem.geetest_click');
            const iconEl = q('.geetest_subitem.geetest_icon');
            const winEl = q('.geetest_window');
            const bgEl = q('.geetest_bg');
            const tipsEl = q('.geetest_text_tips');
            const quesEl = q('.geetest_ques_tips');
            const quesImgs = quesEl ? Array.from(quesEl.querySelectorAll('img')) : [];
            const tiles = Array.from(document.querySelectorAll('.geetest_item_wrap'));
            return {
                nine: !!nineEl, click: !!clickEl, icon: !!iconEl,
                nineRect: rect(nineEl), clickRect: rect(clickEl),
                winRect: rect(winEl), bgRect: rect(bgEl),
                tileCount: tiles.length,
                tips: tipsEl ? (tipsEl.innerText || '').trim() : '',
                quesBg: bgOf(quesEl),
                // word 型每个待点字是一张独立的 64x65 PNG，有几个字就有几个 img
                quesSrcs: quesImgs.map(i => i.currentSrc || i.src || '').filter(Boolean),
                quesSrc: quesImgs.length ? (quesImgs[0].currentSrc || quesImgs[0].src || '') : '',
                quesImgOk: quesImgs.length > 0 && quesImgs.every(i => i.complete && i.naturalWidth > 4),
                bgSrc: bgOf(bgEl),
                quesRect: rect(quesEl),
                hasQues: !!quesEl,
                commit: !!q('.geetest_commit'),
            };
        }""")
    except Exception as e:
        print(f'[诊断] 读取验证码状态失败: {e}')
        return {}




def detect_subtype(st):
    """
    细分题型。DOM 类名不够用：汉字点选和图标点选都挂在 .geetest_subitem.geetest_click 上，
    只能靠提示图的来源区分——
      nerualpic/original_word_pic/...  -> word  （每个字一张 64x65 的汉字位图）
      nerualpic/<分类名>/...            -> icon  （128x128 的分类图标）
    实测 15 次加载：icon 7 / word 5 / nine 3，所以这个区分必须做对。
    """
    if st.get('nine'):
        return 'nine'
    srcs = st.get('quesSrcs') or []
    if any('original_word_pic' in s for s in srcs):
        return 'word'
    if srcs:
        return 'icon'
    if st.get('icon'):
        return 'icon'
    if st.get('click'):
        return 'click'
    return None


def refresh_captcha(page):
    """点极验的刷新按钮换一道题（识别不确定时比硬猜划算）"""
    try:
        btn = page.locator('.geetest_refresh').first
        if btn.count() and btn.is_visible():
            btn.click(timeout=2000)
            print('[验证码] 已刷新换题')
            page.wait_for_timeout(1300)
            return True
    except Exception:
        pass
    return False


# ---------------------------------------------------------------- 文本匹配

def parse_count(tips):
    """从「选 3 个符合右图的图片」里解析出需要选几个"""
    m = re.search(r'(\d+)\s*个', tips or '')
    if m:
        n = int(m.group(1))
        if 1 <= n <= 9:
            return n
    return 3


# ---------------------------------------------------------------- 九宫格拼图

# 每格 200x172（原图 192x166，略放大），编号画在格子左上角
NINE_CW, NINE_CH, NINE_GAP, NINE_HEAD = 200, 172, 12, 150


def nine_font(size):
    """只画数字和 REF，不用中文字体（GitHub Actions 上没有中文字体，会变成方框）"""
    for p in ('/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
              '/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf',
              'C:/Windows/Fonts/arialbd.ttf'):
        try:
            return ImageFont.truetype(p, size)
        except Exception:
            continue
    return ImageFont.load_default()


def fit_cell(img, w, h):
    """等比缩放后居中贴到白底上，避免不同格子尺寸不一导致错位"""
    im = img.copy()
    im.thumbnail((w, h), Image.LANCZOS)
    canvas = Image.new('RGB', (w, h), (255, 255, 255))
    canvas.paste(im, ((w - im.width) // 2, (h - im.height) // 2))
    return canvas


def nine_badge(d, x, y, num, font):
    d.rectangle([x + 4, y + 4, x + 44, y + 38], fill=(0, 0, 0))
    d.text((x + 13, y + 4), str(num), font=font, fill=(255, 255, 255))


def nine_sheet(ref_png, cells_png, cand=None):
    """
    拼图：把参考图标和格子放进同一张图，让模型一次看全、直接比对。

    cand=None  -> 3x3 全量图，格子编号 1-9
    cand=[...] -> 候选横排，候选从左到右编号 1..n（用于多选收窄 / 少选补足）

    为什么要拼图：v4/v5 的做法是「参考图命名 + 9 格逐个命名 + 字符串匹配」，
    要 10 次调用，而且名称一旦同义（闹钟/时钟）就错配。拼成一张图后
    模型能直接对照，1 次调用、实测通过率从 0/8 提到 19/20。
    """
    if Image is None or ImageDraw is None:
        return None
    ref = open_img(ref_png)
    if ref is None:
        return None
    font = nine_font(26)

    if cand is None:
        W = 3 * NINE_CW + 4 * NINE_GAP
        H = NINE_HEAD + 3 * NINE_CH + 4 * NINE_GAP
    else:
        W = NINE_HEAD + len(cand) * (NINE_CW + NINE_GAP) + NINE_GAP
        H = max(NINE_HEAD, NINE_CH + 2 * NINE_GAP)
    canvas = Image.new('RGB', (W, H), (255, 255, 255))
    d = ImageDraw.Draw(canvas)

    # 参考图标固定在左上角红框里
    ry = (NINE_HEAD - 112) // 2
    canvas.paste(fit_cell(ref, 112, 112), (NINE_GAP, ry))
    d.rectangle([NINE_GAP, ry, NINE_GAP + 111, ry + 111], outline=(200, 0, 0), width=3)
    d.text((NINE_GAP + 130, ry + 36), 'REF', font=nine_font(34), fill=(200, 0, 0))

    if cand is None:
        d.line([0, NINE_HEAD, W, NINE_HEAD], fill=(150, 150, 150), width=2)
        for i, png in enumerate(cells_png):
            row, col = divmod(i, 3)
            x = NINE_GAP + col * (NINE_CW + NINE_GAP)
            y = NINE_HEAD + NINE_GAP + row * (NINE_CH + NINE_GAP)
            im = open_img(png)
            if im is not None:
                canvas.paste(fit_cell(im, NINE_CW, NINE_CH), (x, y))
            d.rectangle([x, y, x + NINE_CW, y + NINE_CH],
                        outline=(190, 190, 190), width=2)
            nine_badge(d, x, y, i + 1, font)
    else:
        y = (H - NINE_CH) // 2
        for k, orig in enumerate(cand):
            x = NINE_HEAD + NINE_GAP + k * (NINE_CW + NINE_GAP)
            im = open_img(cells_png[orig - 1])
            if im is not None:
                canvas.paste(fit_cell(im, NINE_CW, NINE_CH), (x, y))
            d.rectangle([x, y, x + NINE_CW, y + NINE_CH],
                        outline=(190, 190, 190), width=2)
            nine_badge(d, x, y, k + 1, font)

    buf = io.BytesIO()
    canvas.save(buf, format='PNG')
    return buf.getvalue()


NINE_PROMPT = (
    '图中最上方左侧红框里是「参考图标」（可能是简笔画或线条图），'
    '下面是 3x3 九宫格，每个格子的左上角有黑色编号 1-9。\n'
    '请逐个判断每个格子里的主要物体，是否与参考图标属于同一类物体。'
    '物体种类相同就算「是」；颜色、角度、材质、照片与简笔画的差别都不影响判断。\n'
    '必须对全部 9 个格子都给出判断，严格按下面格式输出 9 行，'
    '不要写任何解释、不要写别的：\n'
    '1=是\n2=否\n3=否\n4=否\n5=是\n6=否\n7=否\n8=是\n9=否'
)

NINE_PROMPT_STRICT = (
    '参考图标在图片左上角红框内，九宫格编号在每个格子左上角。\n'
    '只输出 9 行，每行格式为「编号=是」或「编号=否」，编号 1 到 9 各一行。\n'
    '不要解释，不要总结，不要计算，不要输出任何其他文字。'
)

NINE_PICK_PROMPT = (
    '最左边红框里是「参考图标」。右边是若干候选格子，从左到右依次编号 1 到 {n}，'
    '编号就印在每个格子左上角。\n'
    '请从中挑出与参考图标属于同一类物体的 {count} 个格子，'
    '必须恰好输出 {count} 个编号（范围 1-{n}），英文逗号分隔，不要解释。'
)


def parse_nums(text, limit=9):
    """按出现顺序取出 1-9 的编号，去重"""
    out = []
    for m in re.findall(r'\d+', text or ''):
        v = int(m)
        if 1 <= v <= 9 and v not in out:
            out.append(v)
            if len(out) >= limit:
                break
    return out


def parse_verdicts(text):
    """解析「1=是 / 2=否」逐格判断，返回判定为是的编号"""
    yes = []
    for m in re.finditer(r'(\d)\s*[=:：.、,，]\s*(是|否|yes|no|Y|N)', text or '', re.I):
        i = int(m.group(1))
        if 1 <= i <= 9 and m.group(2).lower() in ('是', 'yes', 'y') and i not in yes:
            yes.append(i)
    return yes


def pick_subset(ref, cells, cand, count):
    """候选重编号 1..n 后让模型挑 count 个，返回原始格子编号（1 基）"""
    if not cand or count <= 0:
        return []
    sheet = nine_sheet(ref, cells, cand=cand)
    if sheet is None:
        return []
    raw = vlm_chat(NINE_PICK_PROMPT.format(count=count, n=len(cand)), [sheet])
    pos = [p for p in parse_nums(raw, len(cand)) if p <= len(cand)][:count]
    print(f'  候选 {cand} 回答 {raw!r} -> 位置 {pos}')
    out = []
    for p in pos:
        v = cand[p - 1]
        if v not in out:
            out.append(v)
    return out



def load_ref_image(st, page, max_wait=3):
    """
    取参考图（题目图），并等它从占位符变成真正的图。
    占位状态下 VLM 会读到随机字母（yqkx/jfdl），必须跳过。
    返回图片字节，失败返回 None。
    """
    ref = None
    for _ in range(max_wait):
        src = st.get('quesSrc') or st.get('quesBg')
        # 没有 img 元素、或 img 还没加载完：此时截到的是 yqkx/jfdl 这类随机字母占位符，先等
        need_wait = (not src) or (st.get('quesSrc') and not st.get('quesImgOk'))
        if need_wait:
            page.wait_for_timeout(900)
            st = captcha_state(page)
            src = st.get('quesSrc') or st.get('quesBg')
        ref = fetch_image(src)
        if not ref:
            ref = shot_el(page, '.geetest_ques_tips')
        if ref:
            return ref
        page.wait_for_timeout(700)
        st = captcha_state(page)
    return ref


# ---------------------------------------------------------------- 九宫格

def solve_nine(page, st):
    """九宫格：拼图 + 逐格判定 + 候选收窄 + 按元素点击（零坐标）"""
    need = parse_count(st.get('tips'))
    print(f'[验证码] 九宫格，需选 {need} 个 | 原始题目: {st.get("tips")!r}')

    # 1) 参考图标（等它从占位符变成真图）
    ref = load_ref_image(st, page)
    if not ref:
        print('[验证码] 未取到参考图，放弃本轮')
        return False

    # 2) 逐格截图（每格单独截，避免整图切分错位）
    n = st.get('tileCount') or 0
    if n < 9:
        print(f'[验证码] 格子数量异常: {n}')
        return False
    cells = [shot_el(page, '.geetest_item_wrap', i) for i in range(n)]
    if any(c is None for c in cells):
        print('[验证码] 格子截图失败')
        return False

    # 3) 拼成一张图，一次调用让模型逐格判是/否
    sheet = nine_sheet(ref, cells)
    if sheet is None:
        print('[验证码] 拼图失败（PIL 不可用？）')
        return False
    yes = parse_verdicts(vlm_chat(NINE_PROMPT, [sheet]))
    print(f'[验证码] 逐格判定: {yes}')

    # thinking 模型偶尔会开始长篇解释、9 行格式跑偏，用更硬的提示再要一次
    if len(yes) < need:
        yes2 = parse_verdicts(vlm_chat(NINE_PROMPT_STRICT, [sheet]))
        print(f'[验证码] 严格重问: {yes2}')
        if len(yes2) > len(yes):
            yes = yes2

    # 4) 多选收窄 / 少选补足，保证正好 need 个
    idx = yes[:need]
    if len(yes) > need:
        print(f'[验证码] 判出 {len(yes)} 个 > 需选 {need}，收窄')
        picked = pick_subset(ref, cells, yes, need)
        if len(picked) == need:
            idx = picked
    elif len(yes) < need:
        rest = [i + 1 for i in range(n) if (i + 1) not in yes]
        lack = need - len(yes)
        print(f'[验证码] 只判出 {len(yes)} 个，从剩余 {rest} 补选 {lack} 个')
        idx = yes + pick_subset(ref, cells, rest, lack)

    idx = sorted(set(idx))[:need]
    print(f'[验证码] 最终点击格子: {idx}')
    if not idx:
        return False

    # 5) 按 DOM 元素点击，不做任何坐标换算
    for i in idx:
        tile = page.locator('.geetest_item_wrap').nth(i - 1)
        try:
            tile.click(timeout=3000)
            print(f'  点击格子 {i}')
        except Exception:
            # 格子上面盖着 geetest_ghost 覆盖层时常规点击会被判"被遮挡"，强制点兜底
            try:
                tile.click(timeout=2000, force=True)
                print(f'  点击格子 {i}（force）')
            except Exception as e:
                print(f'  点击格子 {i} 失败: {e}')
        time.sleep(random.uniform(0.3, 0.6))

    # 少数变体需要手动确认
    if st.get('commit'):
        page.wait_for_timeout(300)
        click_first(page, ['.geetest_commit', '.geetest_btn_commit'])
    return True


# ---------------------------------------------------------------- 文字点选（word 型）

def read_ref_chars(st, page):
    """
    读参考字。极验 word 型在 ques_tips 里放的是**每个字一张** 64x65 PNG
    （黑字 + 透明底），有几个字就有几个 <img>，顺序就是点击顺序。

    以前只取第一张、或截 72x24 的整条，等于把三个字压成 24px 再让模型猜，
    必然得到「请输入：jfdl」这种幻觉。现在逐张下载 + 白底合成 + ddddocr，
    实测 3/3 全对，一次 API 都不用调。
    """
    srcs = st.get('quesSrcs') or []
    if not srcs:
        return []

    refs = []
    for i, u in enumerate(srcs[:6]):
        data = fetch_image(u)
        if not data:
            print(f'[验证码] 第 {i + 1} 张参考字下载失败')
            return []
        flat = open_img(data)
        if flat is None:
            print(f'[验证码] 第 {i + 1} 张参考字解码失败')
            return []
        pad = Image.new('RGB', (flat.width + 20, flat.height + 20), (255, 255, 255))
        pad.paste(flat, (10, 10))
        f = max(2.0, min(6.0, 200.0 / max(flat.width, flat.height)))
        big = pad.resize((int(pad.width * f), int(pad.height * f)), Image.LANCZOS)
        ch = classify_char(img_to_png(big))
        if not ch:
            print(f'[验证码] 第 {i + 1} 张参考字识别为空')
            return []
        refs.append({'char': ch, 'png': data})
    return refs


def fresh_window_rect(page, tries=5):
    """
    读点选区域的**实时**位置。

    极验弹窗有入场动画（transform: scale 0.96 -> 1）。动画途中读到的
    getBoundingClientRect 是偏小且带小数的，实测拿到过
    `287.66x191.86 @ (496.17,503.85)`，而稳定后是 `300x200 @ (490,499)`。
    拿前者算坐标，四个角会系统性偏移最多 12px，点选题必错。
    这里连续读到两次相同才认。
    """
    last, rect = None, {}
    for _ in range(tries):
        st = captcha_state(page)
        rect = st.get('winRect') or st.get('bgRect') or {}
        cur = tuple(round(float(rect.get(k) or 0), 1) for k in ('x', 'y', 'w', 'h'))
        if cur == last and cur[2] > 40 and cur[3] > 40:
            return rect
        last = cur
        page.wait_for_timeout(250)
    return rect


def solve_click(page, st):
    """
    文字点选（word 型）：参考字逐张 OCR -> 暖色通道模板匹配定位 -> 依次点击。

    为什么用模板匹配而不是 OCR 定位：这张背景图是彩色噪点照片 + 棕黄描边的字，
    ddddocr 的检测器和 RapidOCR 在上面都是 0 个框（实测）。但模板匹配有一个
    OCR 没有的优势——我们手里就是这几个字的原始字形位图，直接拿它去比对。
    通道选 R+G-2B 是因为字偏暖、背景偏冷，相减后字变成亮块、噪声被压平。

    返回值：True 已提交 / False 硬失败 / None 已刷新换题（不占答错次数）
    """
    box = st.get('winRect') or st.get('bgRect') or st.get('clickRect')
    if not box or box.get('w', 0) < 40:
        print('[验证码] 未取到点选区域')
        return False

    if cv2 is None or np is None:
        print('[验证码] 缺少 opencv/numpy（ddddocr 会带上，请检查依赖是否装全）')
        return False

    # 1) 参考字
    refs = []
    for attempt in range(3):
        refs = read_ref_chars(st, page)
        if refs:
            break
        if st.get('quesImgOk') is False:
            page.wait_for_timeout(900)
            st = captcha_state(page)
            continue
        break
    if not refs:
        print('[验证码] 参考字读取失败，刷新换题')
        return None if refresh_captcha(page) else False
    print('[验证码] 待点字: ' + ''.join(r['char'] for r in refs))

    # 2) 背景原图（300x200，比元素截图干净，也没有 devicePixelRatio 缩放）
    bg = fetch_image(st.get('bgSrc'))
    img = open_img(bg) if bg else None
    if img is None:
        img = open_img(shot_el(page, '.geetest_bg') or shot_el(page, '.geetest_window'))
    if img is None:
        print('[验证码] 背景图获取失败')
        return False

    warm = warm_channel(img)
    if warm is None:
        print('[验证码] 暖色通道计算失败')
        return False

    # 3) 逐字定位
    per_char = [match_glyph(warm, glyph_template(r['png'])) for r in refs]
    chosen = assign_positions(per_char)

    if any(c is None for c in chosen):
        miss = [refs[i]['char'] for i, c in enumerate(chosen) if c is None]
        print(f'[验证码] 有字没能定位: {"".join(miss)}，刷新换题')
        return None if refresh_captcha(page) else False

    scores = [c[0] for c in chosen]
    print('[验证码] 定位分数: ' + ' '.join(f'{s:.2f}' for s in scores))
    if min(scores) < MIN_LOCATE_SCORE:
        print(f'[验证码] 最低分 {min(scores):.2f} 低于阈值，不硬点，刷新换题')
        return None if refresh_captcha(page) else False

    # 4) 点击（坐标全部来自模板匹配，模型不参与定位）
    #    点击前必须重新读一次窗口位置：st 是刚弹窗时读的，可能还在入场动画里
    box = fresh_window_rect(page)
    if not box or box.get('w', 0) < 40:
        print('[验证码] 点选区域位置读取失败')
        return False
    sx = box['w'] / float(img.width)
    sy = box['h'] / float(img.height)
    print(f'[验证码] 点选区域 {box["w"]:.0f}x{box["h"]:.0f} @ '
          f'({box["x"]:.0f},{box["y"]:.0f}) 缩放 {sx:.3f}')
    for (score, cx, cy), r in zip(chosen, refs):
        px, py = box['x'] + cx * sx, box['y'] + cy * sy
        page.mouse.click(px, py)
        print(f'  点击「{r["char"]}」@ ({px:.0f},{py:.0f}) 分={score:.2f}')
        time.sleep(random.uniform(0.35, 0.7))

    page.wait_for_timeout(300)
    if not click_first(page, ['.geetest_commit', '.geetest_btn_commit',
                              '.geetest_commit_btn', 'text=确定']):
        print('[验证码] 未找到确认按钮（部分变体自动提交）')
    return True


def vlm_solve(page, domain):
    """判定验证码类型并求解，返回是否通过"""
    global _LAST_DOM_DUMPED
    if not ZHIPU_API_KEY:
        print('[验证码] 未配置 ZHIPU_API_KEY')
        return False

    safe = domain.replace('.', '_')

    if not _LAST_DOM_DUMPED:
        dump_geetest_dom(page)
        _LAST_DOM_DUMPED = True

    page.wait_for_timeout(600)  # 等弹窗动画稳定

    # 整页截图留档，便于事后排查
    try:
        with open(f'captcha_{safe}.png', 'wb') as f:
            f.write(page.screenshot())
    except Exception as e:
        print(f'[验证码] 整页截图失败: {e}')

    st = captcha_state(page)
    subtype = detect_subtype(st)
    print(f'[验证码] 题型: {subtype or "未识别"}')

    if subtype == 'nine':
        ok = solve_nine(page, st)
    elif subtype == 'word':
        ok = solve_click(page, st)
    elif subtype == 'icon':
        print('[验证码] 图标点选解不了，交给上层重新加载换题型')
        ok = False
    else:
        print('[验证码] 未识别的验证码类型')
        ok = False

    if ok is None:
        return None          # 已刷新换题，本轮不计失败
    if not ok:
        return False

    # 等极验回调结果
    for _ in range(12):
        if captcha_ready(page):
            print('[验证码] 通过')
            return True
        page.wait_for_timeout(400)
    return False


def try_domain(domain):
    """在单个域名上完成登录 + 签到，返回 (是否成功, 消息)"""
    global _CUR_DOMAIN
    _CUR_DOMAIN = domain
    print(f'\n--- 域名 {domain} ---')
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=['--disable-blink-features=AutomationControlled', '--no-sandbox'],
        )
        # device_scale_factor=2：截图清晰一倍，mouse.click 仍用 CSS 像素，互不影响
        context = browser.new_context(
            user_agent=UA, viewport={'width': 1280, 'height': 800},
            device_scale_factor=2, locale='zh-CN',
        )
        context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
        page = context.new_page()

        ok = False
        word_tries = 0

        # 极验的题型是每次加载页面重新抽的（实测 15 次：icon 7 / word 5 / nine 3）。
        # 在解不出的题型上反复刷新是白费时间，直接重新加载换一道更划算。
        for load_i in range(MAX_PAGE_LOADS):
            page.goto(f'https://{domain}/auth/login',
                      wait_until='domcontentloaded', timeout=30000)
            page.wait_for_timeout(2000 if load_i == 0 else 1400)

            page.fill('#email', EMAIL)
            page.fill('#password', PASSWD)

            # 点极验按钮触发验证（无感验证点一下就过；点选题会弹窗）
            click_first(page, [
                '.geetest_btn_click', '.geetest_tip',
                '[class*="geetest_btn"]', '[class*="geetest"] button',
            ])

            # 无感验证：最多等 3 秒
            for _ in range(6):
                if captcha_ready(page):
                    ok = True
                    break
                page.wait_for_timeout(500)
            if ok:
                print('[验证码] 无感验证直接通过')
                break

            st = captcha_state(page)
            subtype = detect_subtype(st)
            print(f'[验证码] 第 {load_i + 1}/{MAX_PAGE_LOADS} 次加载，题型: '
                  f'{subtype or "未识别"}')

            # 九宫格：三个题型里唯一有可能靠免费视觉模型解出来的（选图靠语义匹配）
            if subtype == 'nine':
                if vlm_solve(page, domain) is True:
                    ok = True
                    break
                continue

            # 汉字点选：实测定位只能中 2/3，通过率极低，只当彩票给一次机会
            if subtype == 'word' and word_tries < 1:
                word_tries += 1
                if vlm_solve(page, domain) is True:
                    ok = True
                    break
                continue

            # icon / 未识别：免费方案解不了，重新加载换题型
            page.wait_for_timeout(400)

        if not ok:
            try:
                page.screenshot(path=f'captcha_fail_{domain.replace(".", "_")}.png')
            except Exception:
                pass
            browser.close()
            return False, '验证码未通过（截图已保存）'
        print('[验证码] 已通过')

        # 提交登录。把 /auth/login 的返回体打出来：失败时能一眼区分
        # 「验证码没过」(captcha_failed) 和「账号密码错」(user_not_found / password_error)
        login_body = ''
        try:
            with page.expect_response(
                    lambda r: '/auth/login' in r.url, timeout=30000) as info:
                click_first(page, ['button[type="submit"]', '.login', 'button.login'])
            login_body = info.value.text()
            print(f'[登录] 服务端返回: {login_body[:200]}')
        except Exception as e:
            print(f'[登录] 未捕获到登录响应: {type(e).__name__}')
            click_first(page, ['button[type="submit"]', '.login', 'button.login'])
        page.wait_for_timeout(5000)

        if 'captcha_failed' in login_body:
            print('[登录] 服务端判定验证码无效（前端 isReady 通过但服务端不认）')

        href = page.url
        print(f'[登录] 当前页面: {href}')
        cookies = context.cookies()

        # 登录没成就别再往下走：拿不到有效 cookie，签到只会返回一坨 HTML，
        # 报错信息还看不出真正原因（实测就是这样：Expecting value: line 2 column 1）
        try:
            lj = json.loads(login_body) if login_body else {}
        except Exception:
            lj = {}
        if isinstance(lj, dict) and lj:
            if lj.get('result') == 'captcha_failed':
                browser.close()
                return False, '服务端判定验证码无效（前端过了但服务端不认）'
            if lj.get('phase') == 'password' and lj.get('result') not in (None, 'ok'):
                browser.close()
                return False, f'登录被拒: {lj.get("result")}（账号或密码不对）'
        browser.close()

    if not cookies:
        return False, '未获取到 cookie'

    # 用拿到的 cookie 签到
    session = requests.Session()
    for c in cookies:
        if c.get('name') and c.get('value'):
            session.cookies.set(c['name'], c['value'], domain=domain)
    try:
        resp = session.post(
            f'https://{domain}/user/checkin',
            headers={'origin': f'https://{domain}', 'user-agent': UA,
                     'x-requested-with': 'XMLHttpRequest'},
            timeout=20,
        )
    except Exception as e:
        return False, f'签到请求异常: {e}'

    if resp.status_code != 200:
        return False, f'签到 HTTP {resp.status_code}: {resp.text[:120]}'
    try:
        result = resp.json()
    except Exception:
        return False, f'签到返回非 JSON（多半是没登录成功）: {resp.text[:120]}'

    print(f'[签到] 返回: {result}')
    msg = result.get('msg', str(result))
    ret = result.get('ret')
    if ret in (0, 1) or '成功' in msg or '重复' in msg or '已经' in msg:
        return True, msg
    # 登录响应用 phase=authenticated，签到若返回这个也算成功
    if result.get('phase') == 'authenticated':
        return True, msg
    return False, f'签到返回异常: {msg} (ret={ret})'


def main():
    print(f'=== iKUUU 每日签到 [{VERSION}] ===')
    print('（如果你的日志里看不到上面这行版本号，说明跑的还不是这份代码）')
    if not EMAIL or not PASSWD:
        print('[FATAL] 未设置 IKUUU_EMAIL / IKUUU_PASSWD')
        push('❌ ikuuu 签到失败', '未配置账号密码，请检查 Secrets')
        return False

    print(f'账号: {EMAIL}')
    print(f'候选域名: {", ".join(DOMAINS)}')
    print(f'视觉模型: {VLM_MODEL if ZHIPU_API_KEY else "未配置（仅支持无感验证）"}')
    print(f'文字检测: {"ddddocr" if ddddocr else "未安装（点选题成功率低）"}')

    for domain in DOMAINS:
        for attempt in range(1, DOMAIN_RETRY + 1):
            try:
                ok, msg = try_domain(domain)
            except Exception as e:
                ok, msg = False, f'异常: {type(e).__name__}: {e}'
            if ok:
                print(f'✅ 签到成功 [{domain}]: {msg}')
                push('✅ ikuuu 签到成功', f'域名: {domain}\n{msg}\n邮箱: {EMAIL}')
                return True
            print(f'[{domain}] 第 {attempt} 次失败: {msg}')
            if attempt < DOMAIN_RETRY:
                time.sleep(3)

    print('[ERROR] 所有域名均签到失败')
    push('❌ ikuuu 签到失败',
         f'所有域名尝试完毕仍失败。\n账号: {EMAIL}\n'
         f'请到 Actions 下载 captcha_*.png 截图查看验证码类型。')
    return False


if __name__ == '__main__':
    success = main()
    sys.exit(0 if success else 1)
