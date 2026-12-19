"""
中继核心：QQ (OneBot v11 正向 WebSocket) <-> ChatGPT 网页端 (Playwright 控制本机浏览器)
由 app.py 的网页界面启动 / 停止，所有日志和状态通过 emit 推送给界面。
"""

import asyncio
import base64
import json
import re
import socket
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import aiohttp
from playwright.async_api import async_playwright, TimeoutError as PWTimeout

DEFAULT_CONFIG = {
    "onebot_ws": "ws://127.0.0.1:3001",
    "onebot_token": "",
    "allowed_users": [],        # 允许私聊触发的 QQ 号，空 = 所有人
    "allowed_groups": [],       # 允许触发的群号，空 = 不响应群
    "group_trigger": "at",      # "at" = 需要 @机器人；其他字符串 = 前缀
    "chatgpt_url": "https://chatgpt.com/",
    "browser_channel": "chrome",  # chrome / msedge
    "reply_timeout": 300,
    "max_msg_len": 1500,
    "reply_mode": "auto",         # auto = 有表格/图表/配图/选项或长文时截图发送；text = 总是文字；screenshot = 总是截图
    "shot_with_text": True,       # 发截图时，再附上文字版（长的合并转发），方便复制
    "auto_start": True,           # 打开程序后自动点“启动”
    "napcat_autostart": True,     # 启动时如果 NapCat 没在运行，自动打开它
    "napcat_dir": "",             # NapCat 文件夹，空 = 自动在程序旁边查找
    "napcat_qq": "",              # 机器人 QQ 号，填了就用快速登录（免扫码）
    "napcat_close_on_exit": True, # 退出程序时关掉由本程序打开的 NapCat
}

NAPCAT_WEBUI_PORT = 6099
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")  # NapCat 输出里的颜色控制符


def port_open(host, port):
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex((host, port)) == 0

# ChatGPT 页面选择器（网页改版时只需要改这里）；每项用逗号写了新旧两版页面的写法
SEL_INPUT = ('textarea[name="prompt"], #prompt-textarea, textarea[placeholder*="ChatGPT"], '
             '[contenteditable="true"][aria-label*="ChatGPT"], [role="textbox"][aria-label*="ChatGPT"], '
             '[contenteditable="true"][data-placeholder*="ChatGPT"], '
             '[contenteditable="true"]:has([data-placeholder*="ChatGPT"]), '
             '[contenteditable="true"]:has([placeholder*="ChatGPT"])')
SEL_SEND = ('button[aria-label="发送消息"], button[aria-label="Send message"], #composer-submit-button, '
            '[data-testid="send-button"], button[aria-label*="发送"], button[aria-label*="Send"], '
            'form button[type="submit"]')
SEL_STOP = ('button[aria-label="停止生成"], button[aria-label*="停止"], button[aria-label^="Stop"], '
            '[data-testid="stop-button"]')
SEL_ASSISTANT = ('[data-chatgpt-search-unit-key$=":assistant"], li[data-message-role="assistant"], '
                 '[data-message-author-role="assistant"]')
SEL_REPLY_TEXT = '[data-markdown-copy="contents"], [data-assistant-markdown-root], .markdown'
SEL_COPY = 'button[aria-label="复制"], button[aria-label="Copy"], [data-testid="copy-turn-action-button"]'
SEL_IMAGE_INPUT = 'input[type="file"][multiple][accept*="image"], input[type="file"][accept*="image"]'
SEL_ATTACHMENT = 'button[aria-label^="移除"], button[aria-label^="Remove"]'  # 输入框里每个附件都有一个“移除”按钮

# 输入框里的附件缩略图是否都加载完了（上传中的图片还没有尺寸）
ATTACH_READY_JS = """() => {
  const box = document.querySelector('[contenteditable="true"], textarea[name="prompt"]');
  const form = box && box.closest('form');
  if (!form) return true;
  return [...form.querySelectorAll('img')].every(i => i.complete && i.naturalWidth > 0)
    && !form.querySelector('[role="progressbar"], [aria-busy="true"]');
}"""

# 一次性读取最后一条回复的状态。回复文字可能在 shadow DOM 里，所以手动遍历 shadowRoot 取文字。
# 登录后的新版页面每一轮对话有 data-talvt-turn-state，文字、图片、拒绝提示都按“最后一轮”来取；
# 图片回复没有正式的回复块，图片直接挂在这一轮里。
SNAPSHOT_JS = """([selAssistant, selText, selStop, selCopy]) => {
  const SKIP = '[data-conversation-role], [data-user-message-bubble], [data-markdown-copy="exclude"]';
  const deepText = node => {
    if (node.nodeType === Node.TEXT_NODE) return node.textContent;
    if (node.nodeType !== Node.ELEMENT_NODE) return '';
    if (['SCRIPT', 'STYLE', 'BUTTON', 'SVG'].includes(node.tagName.toUpperCase())) return '';
    if (node.matches(SKIP)) return '';  // “ChatGPT 说：ChatGPT”这类隐藏标题、用户自己的消息
    let s = '';
    const kids = node.shadowRoot ? node.shadowRoot.childNodes : node.childNodes;
    for (const c of kids) s += deepText(c);
    const block = /^(P|DIV|LI|H[1-6]|PRE|TR|BR|BLOCKQUOTE|UL|OL|TABLE|SECTION)$/.test(node.tagName);
    return block ? s + '\\n' : s;
  };
  const deepAll = (root, sel, out = []) => {
    root.querySelectorAll(sel).forEach(e => out.push(e));
    root.querySelectorAll('*').forEach(e => { if (e.shadowRoot) deepAll(e.shadowRoot, sel, out); });
    return out;
  };
  const clean = t => t.replace(/^\\s*ChatGPT\\s*说[:：]\\s*/, '').replace(/\\n{3,}/g, '\\n\\n').trim();
  // 用户自己发的图（附件缩略图）不能当成回复发回去：在用户消息里面、或排在用户消息前面的都算用户的
  const USER = '[data-user-message-bubble], [data-chatgpt-search-unit-key$=":user"], [data-conversation-role="user"]';
  const isUserSide = e => {
    if (e.closest(USER)) return true;
    const turn = e.closest('[data-talvt-turn-state]');
    const u = turn && [...turn.querySelectorAll(USER)].pop();
    return !!u && !(u.compareDocumentPosition(e) & Node.DOCUMENT_POSITION_FOLLOWING);
  };
  const bigImgs = root => deepAll(root, 'img')
    .filter(i => i.complete && i.naturalWidth >= 200 && i.naturalHeight >= 200)
    .filter(i => !isUserSide(i))
    .map(i => i.currentSrc || i.src).filter((s, k, a) => s && a.indexOf(s) === k);

  const all = document.querySelectorAll(selAssistant);
  const msg = all[all.length - 1];
  const lastOf = (root, sel) => { const l = root.querySelectorAll(sel); return l[l.length - 1]; };
  // 旧版页面：按顺序尝试，取第一个有文字的
  let text = '';
  for (const el of msg ? [...selText.split(',').map(s => lastOf(msg, s)), msg] : []) {
    if (el && (text = clean(deepText(el)))) break;
  }
  const imgs = msg ? bigImgs(msg) : [];

  const turns = document.querySelectorAll('[data-talvt-turn-state]');
  const lastTurn = turns[turns.length - 1];
  let turnText = '', userText = '', turnImgs = [];
  if (lastTurn) {
    userText = [...lastTurn.querySelectorAll('[data-user-message-bubble]')]
      .map(e => [...e.childNodes].map(c => c.textContent).join('')).join(' ');
    turnText = clean(deepText(lastTurn));
    turnImgs = bigImgs(lastTurn);
  }
  // 画图进度：页面上的百分比文字，或者进度条的 aria-valuenow
  let progress = null, imgPending = false;
  const scope = lastTurn || msg;
  if (scope) {
    const bar = deepAll(scope, '[role="progressbar"][aria-valuenow]')[0];
    progress = bar ? Math.round(+bar.getAttribute('aria-valuenow')) : null;
    // 还没画完的图：图片占位/模糊预览（未加载完或尺寸还小的 img、canvas）
    // 只看页面上占地较大的（≥150px），排除引用链接旁的小图标
    imgPending = deepAll(scope, 'img, canvas').some(e => !isUserSide(e) &&
      e.getBoundingClientRect().width >= 150 &&
      (e.tagName === 'CANVAS' || !e.complete || e.naturalWidth < 200));
  }
  // 每一轮的唯一标识。长对话里页面只保留最近几轮，轮数不会变多，只能靠标识判断是不是新的一轮
  const keyEl = lastTurn && lastTurn.closest('[data-turn-key]');
  const userUnit = lastTurn && lastTurn.querySelector('[data-chatgpt-search-unit-key$=":user"][data-chatgpt-search-message-ids]');
  const turnKey = keyEl ? keyEl.getAttribute('data-turn-key')
                : userUnit ? userUnit.getAttribute('data-chatgpt-search-message-ids') : null;
  return {
    count: all.length, text, imgs, turns: turns.length, turnKey, turnText, userText, turnImgs, progress, imgPending,
    turnState: lastTurn ? lastTurn.getAttribute('data-talvt-turn-state') : null,
    complete: !!(msg && msg.hasAttribute('data-message-complete')),
    generating: !!document.querySelector(selStop),
    copies: document.querySelectorAll(selCopy).length,
  };
}"""


# ---- 回复截图：把网页上最新一条回复按原样截成图，表格、图表、配图、选项都能保留

# 找到最新一条回复，标记出来，并判断它是不是“富内容”（有表格/图片/图表/选项，或者文字很长、带列表标题）
SHOT_PREP_JS = """() => {
  document.querySelectorAll('[data-relay-shot]').forEach(e => e.removeAttribute('data-relay-shot'));
  const turns = document.querySelectorAll('[data-talvt-turn-state]');
  const t = turns[turns.length - 1];
  const units = t ? t.querySelectorAll('[data-chatgpt-search-unit-key$=":assistant"]') : [];
  const el = units[units.length - 1];
  if (!el) return null;
  el.setAttribute('data-relay-shot', '1');
  // 截图期间隐藏悬浮的“滚动到底部”箭头，不然会被截进图里
  if (!document.getElementById('relay-shot-style')) {
    const st = document.createElement('style'); st.id = 'relay-shot-style';
    st.textContent = 'button[aria-label*="滚动到底部"], button[aria-label*="Scroll to bottom"] {visibility: hidden !important}';
    document.head.appendChild(st);
  }
  const big = s => [...el.querySelectorAll(s)].filter(e => e.getBoundingClientRect().width >= 80);
  const rich = {
    table: el.querySelectorAll('table').length, img: big('img').length, svg: big('svg').length,
    canvas: el.querySelectorAll('canvas').length, iframe: el.querySelectorAll('iframe').length,
    choice: el.querySelectorAll('input[type=radio], input[type=checkbox], [role=radio], [role=checkbox]').length,
    lists: el.querySelectorAll('li, h1, h2, h3, h4').length,
  };
  return {rich, textLen: el.innerText.length, height: el.getBoundingClientRect().height};
}"""

# 算出回复在屏幕上“没被顶栏和输入框挡住”、并且还没截过的部分（done = 回复顶部往下已经截了多少像素）
SHOT_STEP_JS = """done => {
  const el = document.querySelector('[data-relay-shot]');
  if (!el) return null;
  let sc = el.parentElement;
  while (sc && !(/(auto|scroll)/.test(getComputedStyle(sc).overflowY) && sc.scrollHeight > sc.clientHeight)) sc = sc.parentElement;
  const cr = sc ? sc.getBoundingClientRect() : {top: 0, bottom: innerHeight};
  const r = el.getBoundingClientRect();
  // 顶部吸顶栏：从容器顶部往下探，直到点到的不再是 sticky/fixed 元素
  let top = Math.max(cr.top, 0);
  const x = r.left + r.width / 2;
  for (let y = top; y < top + 200; y += 4) {
    let h = document.elementFromPoint(x, y), fixed = false;
    for (let a = h; a && a !== document.body; a = a.parentElement) {
      const p = getComputedStyle(a).position;
      if (p === 'sticky' || p === 'fixed') { fixed = true; break; }
    }
    if (!fixed) { top = y; break; }
  }
  const box = document.querySelector('[contenteditable="true"], textarea[name="prompt"]');
  const form = box && box.closest('form');
  const bottomLimit = Math.min(cr.bottom, innerHeight, form ? form.getBoundingClientRect().top - 12 : innerHeight);
  // 还没截的部分的顶端被顶栏挡住了：先往回滚一点
  if (r.top + done < top - 1) return {scrollBy: r.top + done - top};
  const visTop = Math.max(r.top + done, top), visBottom = Math.min(r.bottom, bottomLimit);
  return {
    clip: {x: Math.max(0, r.left - 12), y: visTop, width: r.width + 24, height: Math.max(0, visBottom - visTop)},
    done: visBottom - r.top, remaining: r.bottom - visBottom, viewH: bottomLimit - top,
  };
}"""

SHOT_SCROLL_JS = """dy => {
  const el = document.querySelector('[data-relay-shot]');
  let sc = el.parentElement;
  while (sc && !(/(auto|scroll)/.test(getComputedStyle(sc).overflowY) && sc.scrollHeight > sc.clientHeight)) sc = sc.parentElement;
  if (dy === null) {  // 先把回复顶部滚到可见区域顶部
    el.scrollIntoView({block: 'start'});
  } else if (sc) { sc.scrollTop += dy; } else { scrollBy(0, dy); }
}"""

# 把几段截图在浏览器里拼成长图，导出 JPEG（比 PNG 小很多，QQ 发送更快）；太长就拆成几张
SHOT_STITCH_JS = """async ([parts, maxH]) => {
  const imgs = await Promise.all(parts.map(b64 => new Promise(r => { const i = new Image();
    i.onload = () => r(i); i.src = 'data:image/png;base64,' + b64; })));
  const out = []; let group = [], h = 0;
  const flush = () => {
    if (!group.length) return;
    const c = document.createElement('canvas');
    c.width = Math.max(...group.map(i => i.width)); c.height = group.reduce((s, i) => s + i.height, 0);
    const g = c.getContext('2d'); g.fillStyle = '#fff'; g.fillRect(0, 0, c.width, c.height);
    let y = 0; for (const i of group) { g.drawImage(i, 0, y); y += i.height; }
    out.push(c.toDataURL('image/jpeg', 0.92).split(',')[1]); group = []; h = 0;
  };
  for (const i of imgs) { if (h + i.height > maxH) flush(); group.push(i); h += i.height; }
  flush();
  return out;
}"""


# 最新一轮不在屏幕里时才滚过去（一直滚会让页面不停往下跳）
SCROLL_JS = """() => {
  const turns = document.querySelectorAll('[data-talvt-turn-state], li[data-message-role], [data-message-author-role]');
  const last = turns[turns.length - 1];
  if (!last) return;
  const r = last.getBoundingClientRect();
  if (r.bottom > innerHeight + 40 || r.bottom < 0) last.scrollIntoView({block: 'end'});
}"""


class ChatGPT:
    def __init__(self, cfg, ctx, data_dir, log):
        self.cfg = cfg
        self.data_dir = data_dir  # 出问题时页面快照存这里
        self.log = log
        self.page = None
        self._ctx = ctx  # 程序窗口的浏览器，ChatGPT 在里面占一个标签页

    def _input(self):
        return self.page.locator(SEL_INPUT).locator("visible=true").first

    async def _wait_input(self, hint_after=None):
        """等输入框出现；hint_after 秒后还没出现就提示一次（页面可能改版了）。"""
        hinted = False
        start = time.time()
        while True:
            try:
                await self._input().wait_for(timeout=5_000)
                return
            except PWTimeout:
                if hint_after and not hinted and time.time() - start > hint_after:
                    self.log("还没找到 ChatGPT 输入框。如果你已经登录、页面也能正常打字，"
                             "说明 ChatGPT 网页改版了，需要更新选择器", "warn")
                    await self._dump_page()
                    hinted = True
                if not hint_after and time.time() - start > 60:
                    raise TimeoutError("ChatGPT 页面加载超时（找不到输入框）")

    async def _dump_page(self):
        """找不到元素时，把页面上的输入框信息写进日志，并保存页面快照，方便更新选择器。"""
        try:
            items = await self.page.evaluate("""() => [...document.querySelectorAll(
                    'textarea, input[type=text], [contenteditable="true"], [role="textbox"]')]
                .filter(e => e.offsetParent)
                .map(e => [e.tagName.toLowerCase(), e.id && '#' + e.id,
                           ...['name', 'aria-label', 'placeholder', 'data-placeholder', 'contenteditable', 'role']
                              .filter(a => e.getAttribute(a)).map(a => `${a}="${e.getAttribute(a)}"`),
                           (e.querySelector('[data-placeholder]') || {}).dataset?.placeholder &&
                              'child-placeholder="' + e.querySelector('[data-placeholder]').dataset.placeholder + '"']
                    .filter(Boolean).join(' '))""")
            self.log("页面上的输入框：" + (" | ".join(items) or "一个都没有"), "warn")
            path = self.data_dir / "debug_page.html"
            path.write_text(await self.page.content(), encoding="utf-8")
            self.log(f"页面快照已保存到 {path}", "warn")
        except Exception as e:
            self.log(f"保存页面信息失败：{e}", "warn")

    async def start(self, page=None):
        """page：原生窗口右侧内嵌的 ChatGPT 页面；不给就在浏览器窗口里新开一个标签页。"""
        try:  # 兜底读回复时要用剪贴板
            await self._ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin="https://chatgpt.com")
        except Exception:
            pass
        self.owns_page = page is None  # 自己开的标签页，停止时要关掉；内嵌的那块不能关
        self.page = page or await self._ctx.new_page()
        self.log("ChatGPT 页面已连接。没登录的话请在窗口右侧登录 ChatGPT，登录后会自动继续")
        await self._goto(self.cfg["chatgpt_url"])
        await self._wait_input(hint_after=20)

    async def _goto(self, url):
        """网络慢时多等一会儿并重试；页面元素出来就够了，不等全部资源加载完。"""
        for attempt in range(3):
            try:
                await self.page.goto(url, wait_until="domcontentloaded", timeout=90_000)
                return
            except Exception as e:
                if attempt == 2:
                    raise
                self.log(f"打开 ChatGPT 页面失败（{str(e).splitlines()[0]}），重试中…", "warn")
                await asyncio.sleep(3)

    async def open_conversation(self, url):
        """切换到指定对话；url 为空则新开对话。"""
        if self.page.is_closed():  # ChatGPT 标签页被手动关掉了，重新开一个
            self.log("ChatGPT 标签页被关掉了，重新打开", "warn")
            self.page = await self._ctx.new_page()
        target = url or self.cfg["chatgpt_url"]
        if self.page.url.rstrip("/") != target.rstrip("/"):
            await self._goto(target)
        await self._wait_input()

    async def ask(self, text, image_paths=(), progress=None):
        """发送文字和图片，返回 (回复文字, 回复里的图片bytes列表, 当前对话url)。
        progress：可选的 async 回调，画图过程中会被调用来汇报进度。"""
        page = self.page
        before = await self._snapshot()

        await self._clear_composer()
        if image_paths:
            await self._attach_images(image_paths)
        if text:
            await self._input().fill(text)
        await asyncio.sleep(0.5)
        # 发送前再确认一次图片还在（草稿同步可能把它冲掉了），不在就重新挂上
        if image_paths and await self._composer().locator(SEL_ATTACHMENT).count() < len(image_paths):
            self.log("发送前发现图片从输入框里消失了，重新上传", "warn")
            await self._clear_composer()
            await self._attach_images(image_paths)
            if text:
                await self._input().fill(text)
            await asyncio.sleep(0.5)

        # 图片上传期间发送按钮不可点，等它变为可用；找不到发送按钮就按回车
        send = page.locator(SEL_SEND).locator("visible=true").first
        deadline = time.time() + (120 if image_paths else 6)
        while True:
            try:
                if await send.is_enabled(timeout=1_000):
                    await send.click()
                    break
            except PWTimeout:
                pass
            if time.time() > deadline:
                await self._input().press("Enter")
                break
            await asyncio.sleep(0.5)

        # 等新的一轮出现：有新回复，或者有新的一轮对话（拒绝/报错提示只会出现在新一轮里，不算回复）
        deadline = time.time() + self.cfg["reply_timeout"]
        sent = re.sub(r"\s+", "", text)[:15]
        wait_start = last_diag = time.time()
        while True:
            snap = await self._snapshot()
            mine = not sent or sent in re.sub(r"\s+", "", snap["userText"])
            if snap["turnKey"] or before.get("turnKey"):
                # 新版页面：最后一轮换成了另一轮，并且里面是刚发的消息
                new_turn = snap["turnKey"] and snap["turnKey"] != before.get("turnKey") and mine
            else:
                new_turn = snap["turns"] > before["turns"] and mine
            if new_turn or (not snap["turns"] and snap["count"] > before["count"]):
                break
            if time.time() - last_diag > 20:
                last_diag = time.time()
                self.log(f"仍在等待新的一轮出现：已等 {int(time.time() - wait_start)} 秒，"
                         f"最后一轮的用户消息={snap['userText'][:20]!r}")
            if time.time() > deadline:
                await self._dump_reply()
                raise TimeoutError("等待 ChatGPT 开始回复超时（没识别到回复，详情见日志）")
            await asyncio.sleep(0.5)

        # 生成结束的判断：有内容、停止按钮消失、内容稳定一会儿，并且
        #   新版页面：这一轮被标记为 complete（画图时会持续一两分钟，期间不能提前结束）
        #   旧版页面：消息标记完成，或内容连续 3 秒不变
        last, stable_since = None, time.time()
        started = time.time()
        drawing_since = last_report = None
        last_pct = None
        empty_done_since = None  # 页面已标记完成、却读不到内容的起始时间
        last_diag = time.time()
        while True:
            if time.time() > deadline:
                self.log("回复超时，返回当前已生成的内容", "warn")
                break
            snap = await self._snapshot()
            if snap["turns"]:
                fallback = snap["text"] if snap["count"] > before["count"] else ""
                current = (snap["turnText"] or fallback, snap["turnImgs"])
            else:
                current = (snap["text"], snap["imgs"])

            # 等得久了每 20 秒在日志里写一次状态，卡住时能看出是哪个条件没满足
            if time.time() - last_diag > 20:
                last_diag = time.time()
                self.log(f"仍在等待回复：本轮状态={snap['turnState']}，生成中={snap['generating']}，"
                         f"文字={len(current[0])}字，图片={len(current[1])}张，已等 {int(time.time() - started)} 秒")

            # 兜底：页面说这一轮已完成、也没在生成，但 8 秒都读不到内容 → 跳出去用“复制”按钮读
            if snap["turnState"] == "complete" and not snap["generating"] and not (current[0] or current[1]):
                empty_done_since = empty_done_since or time.time()
                if time.time() - empty_done_since > 8:
                    self.log("页面显示已回复完，但读不到内容，改用复制按钮读取", "warn")
                    last = current
                    break
            else:
                empty_done_since = None

            # 画图进度：画的过程中每隔一段时间回一次，百分比有明显变化时提前回
            # 只认“正在创建图像 12% / 正在勾勒草图”这类短状态行或进度条；
            # 正文里的百分比、加载中的配图都不算（以前会把图文回复误判成画图，重复刷进度）
            status = current[0].strip().splitlines()[0] if current[0].strip() else ""
            status_hit = len(status) < 40 and re.search(
                r"(正在|创建|生成|绘制|勾勒|渲染|creating|generating).{0,10}(图|画|image)", status, re.I)
            drawing = snap["turnState"] != "complete" and (snap["progress"] is not None or status_hit)
            if drawing and progress:
                now = time.time()
                if drawing_since is None:
                    drawing_since = now
                    self.log(f"ChatGPT 正在画图（页面显示：{status or '无文字'}）")
                m = re.search(r"(\d{1,3})\s*%", status) if status_hit else None
                pct = snap["progress"] if snap["progress"] is not None else (int(m.group(1)) if m else None)
                due = last_report is None and now - drawing_since > 5
                due = due or (last_report is not None and now - last_report > 15)
                jump = pct is not None and last_pct is not None and pct - last_pct >= 25 and now - last_report > 6
                if (due or jump) and pct is not None and pct == last_pct:
                    due = jump = now - last_report > 30  # 百分比没变就别重复发同一句，30 秒后改报用时
                    pct = None if due else pct
                if due or jump:
                    msg = f"🎨 正在画图… {pct}%" if pct is not None else f"🎨 正在画图…（已用 {int(now - started)} 秒）"
                    try:
                        await progress(msg)
                    except Exception as e:
                        self.log(f"发送画图进度失败：{e}", "warn")
                    last_report = now
                    last_pct = pct if pct is not None else last_pct
            if current != last:
                last, stable_since = current, time.time()
            elif not snap["generating"] and (current[0] or current[1]):
                stable = time.time() - stable_since
                if snap["turns"]:
                    done = snap["turnState"] == "complete" and stable > 1.5
                else:
                    done = snap["complete"] or snap["copies"] > before["copies"] or stable > 3
                if done:
                    break
            await asyncio.sleep(0.8)
        text_out, srcs = (last or ("", [], 0))[:2]
        if not text_out and not srcs:
            text_out = await self._copy_reply()
        # 去掉开头的“思考了 31s / 已思考 12 秒 / Thought for 8s”
        text_out = re.sub(r"^\s*(已?思考(了|中)?\s*\d+\s*(s|秒)|thought for \d+\s*s(econds)?)\s*", "",
                          text_out, flags=re.I)
        text_out = text_out.strip()

        # 回复格式：富内容（表格/图表/配图/选项/长文）截图发送，排版和网页上一样；纯文字照常发文字
        mode = self.cfg.get("reply_mode", "auto")
        if mode != "text":
            shots = await self._screenshot_reply(force=(mode == "screenshot"))
            if shots:
                self.log(f"回复以截图发送（{len(shots)} 张）")
                return text_out, shots, page.url, True

        images = []
        for src in srcs:
            data = await self._download(src)
            if data:
                images.append(data)
        return text_out, images, page.url, False

    async def _screenshot_reply(self, force=False):
        """截取最新一条回复。不需要截图（纯文字短回复、纯画图回复）时返回空列表。"""
        page = self.page
        cdp = None
        try:
            info = await page.evaluate(SHOT_PREP_JS)
            if not info:
                return []  # 画图回复没有正文块，走原图发送
            rich = info["rich"]
            is_rich = (rich["table"] or rich["img"] or rich["svg"] or rich["canvas"] or rich["iframe"]
                       or rich["choice"] or (info["textLen"] > 600 and rich["lists"] >= 3))
            if not (force or is_rich):
                return []
            # 截图期间把页面临时切到 2 倍分辨率（布局不变，只是像素翻倍），手机上看才清楚
            try:
                cdp = await page.context.new_cdp_session(page)
                await cdp.send("Emulation.setDeviceMetricsOverride",
                               {"width": 0, "height": 0, "deviceScaleFactor": 2, "mobile": False})
            except Exception as e:
                cdp = None
                self.log(f"切换高清截图失败，用普通分辨率：{e}", "warn")
            await page.evaluate(SHOT_SCROLL_JS, None)
            await asyncio.sleep(1.0)  # 等页面按高分辨率重新渲染（图片会换成更清晰的版本）
            parts, done = [], 0
            for _ in range(30):  # 最多 30 轮，防止死循环
                step = await page.evaluate(SHOT_STEP_JS, done)
                if not step:
                    break
                if "scrollBy" in step:
                    await page.evaluate(SHOT_SCROLL_JS, step["scrollBy"])
                    await asyncio.sleep(0.4)
                    continue
                if step["clip"]["height"] < 4:
                    if step["remaining"] <= 1:
                        break
                    await page.evaluate(SHOT_SCROLL_JS, max(40, min(step["remaining"], step["viewH"] - 4)))
                    await asyncio.sleep(0.6)
                    continue
                await page.evaluate("""() => Promise.race([new Promise(r => setTimeout(r, 4000)),
                    Promise.all([...document.querySelectorAll('[data-relay-shot] img')].filter(i => !i.complete)
                      .map(i => new Promise(r => { i.onload = i.onerror = r; })))])""")
                if cdp:  # 直接让浏览器截（Playwright 自带的截图会把 2 倍图又缩回 1 倍）
                    r = await cdp.send("Page.captureScreenshot",
                                       {"format": "png", "clip": dict(step["clip"], scale=1)})
                    parts.append(r["data"])
                else:
                    png = await page.screenshot(clip=step["clip"], animations="disabled")
                    parts.append(base64.b64encode(png).decode())
                done = step["done"]
                if step["remaining"] <= 1:
                    break
                await page.evaluate(SHOT_SCROLL_JS, max(40, min(step["remaining"], step["viewH"] - 4)))
                await asyncio.sleep(0.6)  # 等新露出来的部分渲染
            if not parts:
                return []
            stitched = await page.evaluate(SHOT_STITCH_JS, [parts, 12000])
            return [base64.b64decode(s) for s in stitched]
        except Exception as e:
            self.log(f"截图回复失败，改为发送文字：{str(e).splitlines()[0][:150]}", "warn")
            return []
        finally:
            try:
                await page.evaluate("() => document.getElementById('relay-shot-style')?.remove()")
            except Exception:
                pass
            if cdp:
                try:
                    await cdp.send("Emulation.clearDeviceMetricsOverride")
                    await cdp.detach()
                except Exception:
                    pass

    def _composer(self):
        return self.page.locator("form").filter(has=self.page.locator(SEL_INPUT)).last

    async def _clear_composer(self):
        """清掉输入框里残留的附件和文字。ChatGPT 会保存草稿（刷新也还在），不清的话会跟着下一条消息一起发出去。"""
        chips = self._composer().locator(SEL_ATTACHMENT)
        for _ in range(20):
            if not await chips.count():
                break
            n = await chips.count()
            btn = chips.first
            try:  # “移除”按钮要鼠标移上去才显示，先悬停，不行就强制点
                await btn.hover(timeout=2_000, force=True)
                await btn.click(timeout=2_000, force=True)
            except Exception:
                try:
                    await btn.evaluate("b => b.click()")
                except Exception:
                    break
            for _ in range(10):
                if await chips.count() < n:
                    break
                await asyncio.sleep(0.2)
            else:
                break
        if await chips.count():
            self.log("输入框里有清不掉的附件，可能会跟着消息一起发出去", "warn")
        try:
            await self._input().fill("")
        except Exception:
            pass

    async def _attach_images(self, image_paths):
        """上传图片，并等它们真正出现在输入框里、处理完，再继续打字发送。
        不等的话，有文字时发送按钮立刻可点，消息会在图片挂上去之前就发出去。"""
        page = self.page
        # 页面还在“正在加载个人资料/更早的消息”时，会用同步回来的草稿覆盖输入框，刚挂上的图片可能被冲掉
        for _ in range(10):  # 最多等 5 秒（这个提示有时会一直挂着），剩下的交给下面的重试
            if not await page.evaluate("() => [...document.querySelectorAll('[role=alert],[role=status]')]"
                                       ".some(a => /正在加载|Loading/.test(a.innerText))"):
                break
            await asyncio.sleep(0.5)

        files = [str(p) for p in image_paths]
        for attempt in range(1, 4):
            # 每次都重新找输入框所在的表单，只用它里面的上传控件
            # （对话里之前生成的图片“编辑”也带有上传控件，用错了图片就不会进输入框）
            composer = self._composer()
            attached = composer.locator(SEL_ATTACHMENT)
            try:
                n0 = await attached.count()
                await composer.locator(SEL_IMAGE_INPUT).first.set_input_files(files, timeout=10_000)
            except Exception as e:
                self.log(f"上传图片失败（第 {attempt} 次）：{str(e).splitlines()[0][:120]}", "warn")
                await asyncio.sleep(2)
                continue
            deadline = time.time() + 12
            while await attached.count() < n0 + len(files) and time.time() < deadline:
                await asyncio.sleep(0.5)
            if await attached.count() >= n0 + len(files):
                break
            self.log(f"图片 12 秒内没出现在输入框里，重新上传（第 {attempt} 次）", "warn")
        else:
            raise RuntimeError("图片没能上传到 ChatGPT（试了 3 次都没出现在输入框里）")

        deadline = time.time() + 60
        while not await page.evaluate(ATTACH_READY_JS):
            if time.time() > deadline:
                raise RuntimeError("图片上传到 ChatGPT 超时")
            await asyncio.sleep(0.5)
        await asyncio.sleep(1.5)  # 缩略图出来后还要一点时间完成上传

    async def _snapshot(self):
        # 回复要在可见区域才会渲染完，所以最多每 3 秒检查一次是否需要滚过去
        if time.time() - getattr(self, "_last_scroll", 0) > 3:
            self._last_scroll = time.time()
            try:
                await self.page.evaluate(SCROLL_JS)
            except Exception:
                pass
        try:
            return await self.page.evaluate(SNAPSHOT_JS, [SEL_ASSISTANT, SEL_REPLY_TEXT, SEL_STOP, SEL_COPY])
        except Exception as e:  # 页面跳转中，或者页面结构变了导致脚本出错
            if time.time() - getattr(self, "_last_snap_err", 0) > 30:
                self._last_snap_err = time.time()
                self.log(f"读取页面状态出错：{str(e).splitlines()[0][:200]}", "warn")
            return {"count": 0, "text": "", "imgs": [], "turns": 0, "turnKey": None, "turnText": "", "userText": "", "turnImgs": [],
                    "turnState": None, "complete": False, "generating": True, "copies": 0,
                    "progress": None, "imgPending": False, "error": True}

    async def _copy_reply(self):
        """读不到文字时的兜底：点最后一条回复的“复制”按钮，从剪贴板读，读完恢复原剪贴板内容。"""
        page = self.page
        try:
            btn = page.locator(SEL_COPY).last
            if not await btn.count():
                return ""
            await page.bring_to_front()
            old = await page.evaluate("() => navigator.clipboard.readText().catch(() => null)")
            await btn.click(timeout=5_000)
            await asyncio.sleep(0.5)
            text = await page.evaluate("() => navigator.clipboard.readText()")
            if old is not None:
                await page.evaluate("t => navigator.clipboard.writeText(t)", old)
            return text or ""
        except Exception as e:
            self.log(f"通过复制按钮读取回复失败：{e}", "warn")
            return ""

    async def _dump_reply(self):
        """识别不到回复时，把页面上和消息相关的标记写进日志，方便更新选择器。"""
        try:
            info = await self.page.evaluate("""() => {
                const names = new Set();
                document.querySelectorAll('main *, [role=main] *').forEach(e => [...e.attributes].forEach(a => {
                    if (/role|message|turn|assistant|markdown/i.test(a.name + a.value)) names.add(a.name + '=' + a.value.slice(0, 40));
                }));
                return [...names].slice(0, 40).join(' | ');
            }""")
            self.log("页面上的消息标记：" + (info or "无"), "warn")
            path = self.data_dir / "debug_page.html"
            path.write_text(await self.page.content(), encoding="utf-8")
            self.log(f"页面快照已保存到 {path}", "warn")
        except Exception as e:
            self.log(f"保存页面信息失败：{e}", "warn")

    async def _download(self, src):
        try:
            if src.startswith(("blob:", "data:")):
                b64 = await self.page.evaluate("""async s => {
                    const b = await (await fetch(s)).blob();
                    return await new Promise(r => { const f = new FileReader();
                        f.onload = () => r(f.result.split(',')[1]); f.readAsDataURL(b); });
                }""", src)
                return base64.b64decode(b64)
            resp = await self._ctx.request.get(src)  # 共用浏览器的登录 cookie
            if resp.ok:
                return await resp.body()
        except Exception as e:
            self.log(f"下载回复图片失败：{e}", "warn")
        return None

    async def close(self):
        """只关自己开的 ChatGPT 标签页，程序窗口还留着。"""
        if getattr(self, "owns_page", False) and self.page and not self.page.is_closed():
            await self.page.close()


class AppWindow:
    """程序唯一的窗口：一个由本程序控制的浏览器窗口，第一个标签页是控制台，ChatGPT 在第二个标签页。
    关掉这个窗口就等于退出程序。"""

    ARGS = ["--disable-blink-features=AutomationControlled"]

    def __init__(self, profile_dir, log):
        self.profile_dir = profile_dir
        self.log = log
        self.ctx = None
        self.console = None
        self.console_url = None
        self._pw = None

    async def open(self, console_url, channel, on_close):
        self.console_url = console_url
        self._pw = await async_playwright().start()
        last_err = None
        # 设置里选的浏览器打不开，就换另一个（Edge 是 Win10/11 自带的）
        for ch in dict.fromkeys([channel, "msedge", "chrome"]):
            try:
                self.ctx = await self._pw.chromium.launch_persistent_context(
                    user_data_dir=str(self.profile_dir), channel=ch, headless=False, no_viewport=True,
                    args=self.ARGS, chromium_sandbox=True,  # 开沙盒，去掉“不受支持的命令行标志 --no-sandbox”提示条
                    ignore_default_args=["--enable-automation"])
                break
            except Exception as e:
                last_err = e
        if not self.ctx:
            raise last_err
        self.ctx.on("close", lambda *_: on_close())
        self.console = self.ctx.pages[0] if self.ctx.pages else await self.ctx.new_page()
        await self.console.goto(console_url)

    async def focus_console(self):
        if not self.console or self.console.is_closed():
            self.console = await self.ctx.new_page()
            await self.console.goto(self.console_url)
        await self.console.bring_to_front()

    async def close(self):
        try:
            if self.ctx:
                await self.ctx.close()
        except Exception:
            pass
        if self._pw:
            await self._pw.stop()


class CdpWindow:
    """原生窗口（desktop.Shell）模式：通过 WebView2 的调试端口连上窗口里的页面。
    窗口本身由 desktop.Shell 管，这里只负责让 Playwright 能操作右侧的 ChatGPT。"""

    def __init__(self, cdp_port, console_url, shell, log):
        self.cdp_port = cdp_port
        self.console_url = console_url
        self.shell = shell
        self.log = log
        self.ctx = None
        self._browser = None
        self._pw = None

    async def open(self, *_args, **_kwargs):
        self._pw = await async_playwright().start()
        last_err = None
        for _ in range(60):  # 窗口和 WebView2 启动需要几秒
            try:
                self._browser = await self._pw.chromium.connect_over_cdp(f"http://127.0.0.1:{self.cdp_port}")
                self.ctx = self._browser.contexts[0]
                return
            except Exception as e:
                last_err = e
                await asyncio.sleep(1)
        raise RuntimeError(f"连不上程序窗口里的浏览器：{last_err}")

    async def gpt_page(self):
        """右侧那块：不是控制台的那个页面。"""
        for _ in range(30):
            for p in self.ctx.pages:
                if not p.url.startswith(self.console_url):
                    return p
            await asyncio.sleep(1)
        raise RuntimeError("找不到窗口右侧的 ChatGPT 页面")

    async def focus_console(self):
        self.shell.focus()

    async def close(self):
        try:
            if self._browser:
                await self._browser.close()  # 只断开连接，窗口由 Shell 关
        except Exception:
            pass
        if self._pw:
            await self._pw.stop()


class Bridge:
    def __init__(self, data_dir, emit):
        self.data_dir = data_dir
        self.config_path = data_dir / "config.json"
        self.sessions_path = data_dir / "sessions.json"
        self.emit = emit  # emit(dict) 推送给界面
        self.cfg = self.load_config()
        self.sessions = self._load_json(self.sessions_path, {})
        self.running = False
        self.qq_connected = False
        self.gpt_ready = False
        self.self_id = None
        self.handled = 0
        self.gpt = None
        self.ws = None
        self._pending = {}  # echo -> 等待 NapCat 回应的 future
        self.queue = None
        self.tasks = []
        self.window = None          # AppWindow，由 app.py 设置
        self.napcat_proc = None
        self.napcat_lines = []      # NapCat 最近的输出，界面刷新后也能看到
        self.napcat_webui = None    # NapCat 后台地址（带 token），从它的输出里抓
        self.napcat_external = False  # NapCat 是不是别处打开的（那样就看不到它的输出）

    # ---------------- 配置 / 状态

    @staticmethod
    def _load_json(path, default):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return default

    def load_config(self):
        cfg = dict(DEFAULT_CONFIG)
        cfg.update(self._load_json(self.config_path, {}))
        return cfg

    def save_config(self, new_cfg):
        cfg = dict(DEFAULT_CONFIG)
        cfg.update({k: v for k, v in new_cfg.items() if k in DEFAULT_CONFIG})
        self.cfg = cfg
        self.config_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    def save_sessions(self):
        self.sessions_path.write_text(json.dumps(self.sessions, ensure_ascii=False, indent=2), encoding="utf-8")
        self.emit({"type": "sessions", "sessions": self.sessions})

    def status(self):
        return {
            "type": "status",
            "running": self.running,
            "qq_connected": self.qq_connected,
            "gpt_ready": self.gpt_ready,
            "self_id": self.self_id,
            "queue": self.queue.qsize() if self.queue else 0,
            "handled": self.handled,
        }

    def push_status(self):
        self.emit(self.status())

    def log(self, text, level="info"):
        self.emit({"type": "log", "time": time.strftime("%H:%M:%S"), "level": level, "text": text})

    # ---------------- 启停

    async def start(self):
        if self.running:
            return
        self.running = True
        self.queue = asyncio.Queue()
        self.push_status()
        if self.cfg["napcat_autostart"]:
            self.launch_napcat()
        self.tasks = [asyncio.create_task(self._run_gpt()), asyncio.create_task(self._run_qq())]

    async def stop(self):
        if not self.running:
            return
        self.running = False
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks = []
        if self.gpt:
            try:
                await self.gpt.close()
            except Exception:
                pass
            self.gpt = None
        self.qq_connected = self.gpt_ready = False
        self.log("已停止")
        self.push_status()

    # ---------------- NapCat

    def find_napcat(self):
        if self.cfg["napcat_dir"]:
            candidates = [Path(self.cfg["napcat_dir"])]
        else:  # data 目录在 exe 旁边，NapCat 一般在 exe 旁边或上一层
            base = self.data_dir.parent
            candidates = [base / "NapCat", base.parent / "NapCat"]
        for d in candidates:
            if (d / "index.js").exists() and (d / "node.exe").exists():
                return d
        return None

    def launch_napcat(self):
        ws = urlparse(self.cfg["onebot_ws"])
        host, port = ws.hostname or "127.0.0.1", ws.port or 3001
        if self.napcat_proc and self.napcat_proc.poll() is None:
            return
        if port_open(host, port) or port_open("127.0.0.1", NAPCAT_WEBUI_PORT):
            self.log("NapCat 已在运行")
            self.napcat_external = True
            self._napcat_line("NapCat 不是由本程序打开的，这里看不到它的输出。"
                              "想在这里看，就先关掉那个 NapCat 再重新启动本程序。")
            return
        if host not in ("127.0.0.1", "localhost"):
            return  # NapCat 在别的机器上，不管
        d = self.find_napcat()
        if not d:
            self.log("没找到 NapCat 文件夹（需要包含 node.exe 和 index.js），请在设置里填写 NapCat 文件夹，"
                     "或手动打开 NapCat", "warn")
            return
        args = [str(d / "node.exe"), "index.js"]
        qq = str(self.cfg["napcat_qq"]).strip()
        if qq:
            args += ["-q", qq]
        # 不弹黑色窗口，输出收进控制台的 NapCat 面板
        self.napcat_external = False
        self.napcat_proc = subprocess.Popen(args, cwd=d, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                            stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        loop = asyncio.get_running_loop()
        threading.Thread(target=self._read_napcat, args=(self.napcat_proc, loop), daemon=True).start()
        self.log(f"已在后台打开 NapCat（{d}）" + ("，正在快速登录" if qq else "，首次使用请在 NapCat 面板里扫码登录"),
                 "ok")

    def _read_napcat(self, proc, loop):
        """后台线程：一行行读 NapCat 的输出，转给界面。"""
        for raw in iter(proc.stdout.readline, b""):
            line = ANSI_RE.sub("", raw.decode("utf-8", "replace")).rstrip()
            if line:
                loop.call_soon_threadsafe(self._napcat_line, line)
        loop.call_soon_threadsafe(self._napcat_line, f"NapCat 已退出（退出码 {proc.wait()}）")

    def _napcat_line(self, line):
        self.napcat_lines.append(line)
        del self.napcat_lines[:-300]
        m = re.search(r"WebUi User Panel Url:\s*(http://127\.0\.0\.1:\d+/webui\?token=\S+)", line)
        if m:
            self.napcat_webui = m.group(1)
        qr = bool(re.search(r"二维码|qrcode|扫码", line, re.I)) and "登录成功" not in line
        self.emit({"type": "napcat", "text": line, "webui": self.napcat_webui, "qr": qr})

    def napcat_qr_path(self):
        d = self.find_napcat()
        p = d / "napcat" / "cache" / "qrcode.png" if d else None
        return p if p and p.exists() else None

    def close_napcat(self):
        if self.napcat_proc and self.napcat_proc.poll() is None:
            subprocess.run(["taskkill", "/PID", str(self.napcat_proc.pid), "/T", "/F"],
                           capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        self.napcat_proc = None

    async def shutdown(self):
        """退出程序时调用。"""
        await self.stop()
        if self.cfg["napcat_close_on_exit"]:
            self.close_napcat()

    async def _run_gpt(self):
        try:
            if not self.window or not self.window.ctx:
                raise RuntimeError("程序窗口没打开")
            self.gpt = ChatGPT(self.cfg, self.window.ctx, self.data_dir, self.log)
            # 原生窗口模式用右侧内嵌的页面；浏览器窗口模式（兜底）新开标签页
            page = await self.window.gpt_page() if hasattr(self.window, "gpt_page") else None
            await self.gpt.start(page)
            self.gpt_ready = True
            self.log("ChatGPT 已就绪", "ok")
            self.push_status()
            await self._worker()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            msg = str(e).splitlines()[0]
            if "Executable doesn't exist" in str(e) or "is not found" in str(e):
                msg = f"找不到浏览器 {self.cfg['browser_channel']}，请在设置里换成另一个浏览器"
            elif "user data directory is already in use" in str(e).lower():
                msg = "浏览器资料目录被占用，请关掉之前打开的那个自动化浏览器窗口再试"
            self.log(f"浏览器启动失败：{msg}", "error")
            asyncio.create_task(self.stop())

    # ---------------- QQ 侧

    async def _run_qq(self):
        headers = {}
        if self.cfg["onebot_token"]:
            headers["Authorization"] = f"Bearer {self.cfg['onebot_token']}"
        warned = False
        async with aiohttp.ClientSession() as http:
            while self.running:
                try:
                    async with http.ws_connect(self.cfg["onebot_ws"], headers=headers,
                                               heartbeat=30, max_msg_size=0) as ws:
                        self.ws = ws
                        self.qq_connected = True
                        warned = False
                        self.log(f"已连接 QQ（{self.cfg['onebot_ws']}）", "ok")
                        self.push_status()
                        async for msg in ws:
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                data = json.loads(msg.data)
                                fut = self._pending.get(str(data.get("echo"))) if "echo" in data else None
                                if fut and not fut.done():
                                    fut.set_result(data)  # 接口调用的回应
                                else:
                                    # 放到单独任务里处理，接收循环不能被卡住，否则等不到接口回应
                                    asyncio.create_task(self._on_event(data))
                            elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                break
                    self.log("QQ 连接断开，5 秒后重连", "warn")
                except asyncio.CancelledError:
                    raise
                except aiohttp.WSServerHandshakeError as e:
                    if e.status in (401, 403):
                        self.log("QQ 连接被拒绝：Token 不对，请检查设置", "error")
                    else:
                        self.log(f"QQ 连接失败：{e}", "error")
                except (aiohttp.ClientError, OSError) as e:
                    if not warned:
                        self.log("连不上 QQ 机器人，请确认 NapCat 已登录并开启了 WebSocket 服务端，"
                                 f"地址是 {self.cfg['onebot_ws']}（会自动重试）", "warn")
                        warned = True
                self.ws = None
                if self.qq_connected:
                    self.qq_connected = False
                    self.push_status()
                await asyncio.sleep(5)

    async def _call(self, action, **params):
        """调用 NapCat 接口并等它回应，失败时抛出异常（以前发完不管，发送失败也看不出来）。"""
        if not self.ws:
            raise RuntimeError("QQ 未连接，消息没发出去")
        self._echo = getattr(self, "_echo", 0) + 1
        echo = str(self._echo)
        fut = asyncio.get_running_loop().create_future()
        self._pending[echo] = fut
        try:
            await self.ws.send_str(json.dumps({"action": action, "params": params, "echo": echo}))
            resp = await asyncio.wait_for(fut, 30)
        except asyncio.TimeoutError:
            raise RuntimeError(f"NapCat 30 秒没回应（{action}）")
        finally:
            self._pending.pop(echo, None)
        if resp.get("status") != "ok":
            raise RuntimeError(f"{action} 失败：{resp.get('message') or resp.get('wording') or resp.get('retcode')}")
        return resp.get("data")

    def _parse(self, ev):
        """返回 (会话key, 回复目标, 提问文本, 图片url列表)；不需要处理时返回 None。"""
        if ev.get("post_type") != "message" or ev.get("user_id") == self.self_id:
            return None
        segs = ev.get("message")
        if isinstance(segs, str):  # 上报格式为 string 时的兜底
            segs = [{"type": "text", "data": {"text": re.sub(r"\[CQ:[^\]]+\]", "", segs)}}]
        text = "".join(s["data"].get("text", "") for s in segs if s.get("type") == "text").strip()
        images = [s["data"]["url"] for s in segs if s.get("type") == "image" and s["data"].get("url")]
        at_me = any(s.get("type") == "at" and str(s["data"].get("qq")) == str(self.self_id) for s in segs)
        nick = (ev.get("sender") or {}).get("nickname", "")

        if ev.get("message_type") == "private":
            uid = ev["user_id"]
            if self.cfg["allowed_users"] and uid not in self.cfg["allowed_users"]:
                return None
            return f"private:{uid}", {"user_id": uid, "label": f"私聊 {nick}({uid})"}, text, images

        if ev.get("message_type") == "group":
            gid = ev["group_id"]
            if gid not in self.cfg["allowed_groups"]:
                return None
            trigger = self.cfg["group_trigger"] or "at"
            if trigger == "at":
                if not at_me:
                    return None
            elif text.startswith(trigger):
                text = text[len(trigger):].strip()
            else:
                return None
            return f"group:{gid}", {"group_id": gid, "reply_to": ev.get("message_id"),
                                    "label": f"群 {gid} / {nick}"}, text, images
        return None

    async def _on_event(self, ev):
        if "self_id" in ev and ev["self_id"] != self.self_id:
            self.self_id = ev["self_id"]
            self.push_status()
        parsed = self._parse(ev)
        if not parsed or not (parsed[2] or parsed[3]):
            return
        await self.queue.put(parsed)
        self.push_status()
        try:
            if not self.gpt_ready:
                await self._reply(parsed[1], "ChatGPT 还没准备好，消息已排队")
            elif self.queue.qsize() > 1:
                await self._reply(parsed[1], f"排队中，前面还有 {self.queue.qsize() - 1} 条")
        except Exception as e:
            self.log(f"发送排队提示失败：{e}", "warn")

    async def _reply(self, target, text, images=()):
        if target.get("ui"):  # 来自界面的测试消息
            if images:
                text += f"\n\n（回复里还有 {len(images)} 张图片，测试提问不显示图片）"
            target["future"].set_result(text)
            return
        size = max(100, int(self.cfg["max_msg_len"]))
        chunks = [text[i:i + size] for i in range(0, len(text), size)]
        if not chunks and not images:
            chunks = ["(空回复)"]
        image_msgs = [[{"type": "image", "data": {"file": "base64://" + base64.b64encode(img).decode()}}]
                      for img in images]

        # 太长的回复（要拆成多条的）打包成一条“合并转发”消息，不刷屏，也不容易因为连发被拦
        if len(chunks) > 1:
            try:
                await self._send_forward(target, chunks)
                chunks = []
            except Exception as e:
                self.log(f"合并转发失败（{e}），改为分段发送", "warn")

        msgs = [[{"type": "text", "data": {"text": c}}] for c in chunks] + image_msgs
        for i, msg in enumerate(msgs):
            try:
                await self._send_one(target, msg, quote=(i == 0))
            except Exception as e:
                is_image = msg[-1]["type"] == "image"
                if is_image and "Timeout" in str(e):
                    # NapCat 等 QQ 上传大图超时就报失败，但 QQ 其实还在传，过一会儿图会发出来
                    self.log("图片较大，发送可能延迟（NapCat 等待超时，图片通常稍后会发出）", "warn")
                    continue
                self.log(f"发送到 QQ 失败（第 {i + 1}/{len(msgs)} 条）：{e}", "error")
                if i == 0 and len(msgs) == 1 and not images:
                    raise
            await asyncio.sleep(0.8)  # 避免发太快被风控

    async def _send_one(self, target, msg, quote=False):
        if "group_id" in target:
            if quote and target.get("reply_to"):
                msg = [{"type": "reply", "data": {"id": str(target["reply_to"])}}] + msg
            await self._call("send_group_msg", group_id=target["group_id"], message=msg)
        else:
            await self._call("send_private_msg", user_id=target["user_id"], message=msg)

    async def _send_forward(self, target, chunks):
        nodes = [{"type": "node", "data": {"name": "ChatGPT", "uin": str(self.self_id or 10000),
                                           "content": [{"type": "text", "data": {"text": c}}]}}
                 for c in chunks]
        if "group_id" in target:
            await self._call("send_group_forward_msg", group_id=target["group_id"], messages=nodes)
            if target.get("reply_to"):  # 合并转发不能引用，再补一条短消息说明是回复谁的
                await self._send_one(target, [{"type": "text", "data": {"text": "回复较长，已合并转发 ↑"}}], quote=True)
        else:
            await self._call("send_private_forward_msg", user_id=target["user_id"], messages=nodes)

    # ---------------- 处理队列

    async def _worker(self):
        """串行处理：网页只有一个输入框，同一时间只能问一个问题。"""
        while True:
            key, target, text, image_urls = await self.queue.get()
            self.push_status()
            try:
                if text in ("/new", "/重置"):
                    self.sessions.pop(key, None)
                    self.save_sessions()
                    await self._reply(target, "已开启新对话")
                    continue
                pics = f"[图片×{len(image_urls)}] " if image_urls else ""
                self.log(f"{target['label']} 问：{pics}{text[:80]}", "in")
                image_paths = await self._download_images(image_urls)
                await self.gpt.open_conversation(self.sessions.get(key, {}).get("url"))
                async def report(msg, target=target):
                    self.log(f"{target['label']} ← {msg}")
                    await self._reply(target, msg)
                answer, images, url, as_shot = await self.gpt.ask(text, image_paths,
                                                                  progress=None if target.get("ui") else report)
                for p in image_paths:
                    p.unlink(missing_ok=True)
                if "/c/" in url or "/uc/" in url:
                    self.sessions[key] = {"url": url, "label": target["label"], "time": time.strftime("%m-%d %H:%M")}
                    self.save_sessions()
                pics = f" [截图×{len(images)}]" if as_shot else f" [图片×{len(images)}]" if images else ""
                self.log(f"GPT 答：{answer[:80]}{'…' if len(answer) > 80 else ''}{pics}", "out")
                if as_shot and target.get("ui"):
                    await self._reply(target, answer + f"\n\n（这条回复在 QQ 里会以 {len(images)} 张截图发送）")
                elif as_shot:
                    await self._reply(target, "", images)
                    if self.cfg.get("shot_with_text", True) and answer:
                        # 截图方便看，文字方便复制；长的会自动合并转发，不刷屏
                        await self._reply(target, answer)
                else:
                    await self._reply(target, answer, images)
                self.handled += 1
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.log(f"处理出错：{e}", "error")
                try:
                    await self._reply(target, f"出错了：{e}")
                except Exception:
                    pass
            finally:
                self.queue.task_done()
                self.push_status()

    async def _download_images(self, urls):
        """把 QQ 图片下载到 data/tmp，返回本地路径列表。"""
        tmp = self.data_dir / "tmp"
        tmp.mkdir(exist_ok=True)
        paths = []
        async with aiohttp.ClientSession() as http:
            for i, url in enumerate(urls):
                try:
                    async with http.get(url, timeout=aiohttp.ClientTimeout(total=60)) as r:
                        r.raise_for_status()
                        data = await r.read()
                except Exception as e:
                    self.log(f"下载 QQ 图片失败：{e}", "warn")
                    continue
                ext = ".png" if data[1:4] == b"PNG" else ".gif" if data[:3] == b"GIF" else ".jpg"
                path = tmp / f"{int(time.time() * 1000)}_{i}{ext}"
                path.write_bytes(data)
                paths.append(path)
        return paths

    async def test_ask(self, text):
        """界面上的“测试提问”：直接问 GPT，不经过 QQ。"""
        if not self.running:
            raise RuntimeError("请先点“启动”")
        fut = asyncio.get_running_loop().create_future()
        await self.queue.put(("ui:test", {"ui": True, "future": fut, "label": "界面测试"}, text, []))
        self.push_status()
        return await fut

    def reset_session(self, key=None):
        if key:
            self.sessions.pop(key, None)
        else:
            self.sessions.clear()
        self.save_sessions()
