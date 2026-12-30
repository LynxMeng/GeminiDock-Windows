"""gd_web.py — Gemini 网页版（gemini.google.com）页面驱动层。

通过 CDP 在页面内执行一组自愈式 JS（多选择器回退），完成：
  · 登录态 / 页面就绪检测
  · 新建对话、打开指定对话（conv_id）
  · 验证草稿为空并在已绑定的主文档内输入，至多点击发送一次
  · 附件上传（input[type=file] + DOM.setFileInputFiles）
  · 等待回答生成结束（stop 按钮 + 文本稳定双判据）
  · 提取回答 Markdown（保留代码块围栏）

页面脚本仅在经过来源验证的主文档隔离世界内运行，不接触登录页面。
"""

from __future__ import annotations

import time
import re
import secrets
from pathlib import Path
from urllib.parse import urlsplit
from typing import Callable

from gd_cdp import CDPError, CDPSession, WebSocketError, origin_matches, trusted_origin

# --------------------------------------------------------------------------- #
# 注入页面的 JS 库（ES2017，无外部依赖）
# --------------------------------------------------------------------------- #

_JS_LIB = r"""
(() => {
  if (window.__gd && window.__gd.version === 10) return true;
  const GD = {};
  GD.version = 10;

  // 可见性判定：注意不能只看 getClientRects().length——Quill 的隐藏 ql-clipboard 也有 1px 盒子且位于屏幕外很左侧
  GD.vis = (el) => {
    if (!el) return false;
    let rects;
    try { rects = el.getClientRects(); } catch (e) { return false; }
    if (!rects.length) return false;
    const r = rects[0];
    if (r.right < -5000 || r.bottom < -5000) return false;
    const cs = getComputedStyle(el);
    return cs.visibility !== 'hidden' && cs.display !== 'none';
  };
  GD.txt = (el) => ((el && (el.innerText || el.textContent)) || '').trim();
  GD.isHiddenHelper = (el) => !!el && !!el.closest && !!el.closest('.ql-clipboard, .cdk-visually-hidden, .assistive-tech-only');

  GD.composer = () => {
    const sels = [
      '[data-test-id="prompt-input"]',
      'rich-textarea .ql-editor[contenteditable="true"]',
      '.ql-editor[contenteditable="true"]',
      'rich-textarea div[contenteditable="true"]',
      'div[contenteditable="true"][role="textbox"]',
      'div[contenteditable="true"]',
      'textarea',
    ];
    for (const s of sels) {
      const els = [...document.querySelectorAll(s)].filter((el) => GD.vis(el) && !GD.isHiddenHelper(el));
      if (els.length) return els[els.length - 1];
    }
    return null;
  };

  GD.sendButton = () => {
    const sels = [
      'button.send-button',
      'button[aria-label*="发送"]',
      '[role="button"][aria-label*="发送"]',
      'button[aria-label*="Send"]',
      '[role="button"][aria-label*="Send"]',
      '[data-test-id*="send-button"]',
      '[data-test-id*="send_button"]',
      'button[aria-label*="提交"]',
      'button[aria-label*="Submit"]',
    ];
    for (const s of sels) {
      const els = [...document.querySelectorAll(s)].filter(GD.vis);
      if (els.length) return els[els.length - 1];
    }
    return null;
  };

  GD.stopVisible = () => {
    const sels = [
      'button[aria-label*="停止"]',
      '[role="button"][aria-label*="停止"]',
      'button[aria-label*="Stop"]',
      '[role="button"][aria-label*="Stop"]',
      '[data-test-id*="stop"]',
      'button.stop-button',
    ];
    for (const s of sels) {
      if ([...document.querySelectorAll(s)].some(GD.vis)) return true;
    }
    const b = GD.sendButton();
    if (b) {
      const al = (b.getAttribute('aria-label') || '') + ' ' + (b.textContent || '');
      if (/stop|停止/i.test(al)) return true;
      if (b.querySelector('[fonticon="stop"], .stop-icon')) return true;
    }
    return false;
  };

  // 把一条回答容器转成 Markdown 文本：保留 <pre> 代码块围栏，剔除按钮/思考过程等噪声
  GD.toMd = (el) => {
    let clone;
    try { clone = el.cloneNode(true); } catch (e) { return GD.txt(el); }
    const drop = [
      'button', '[role="button"]', 'svg', 'message-actions', 'sources-carousel', 'response-footer', '.response-footer',
      '.cdk-visually-hidden', 'mat-icon', 'model-thoughts', '.thoughts', '.thoughts-container',
      '.loading-indicator', '.avatar', 'extensions-bottom-sheet', 'citation-info',
      '[aria-label="引用"]', '.sources-list',
    ];
    clone.querySelectorAll(drop.join(',')).forEach((n) => n.remove());

    const makeFence = (lang, codeText) => {
      const el = document.createElement('div');
      el.style.whiteSpace = 'pre-wrap';   // 防止 innerText 把围栏里的换行折叠成空格
      el.textContent = '\n```' + (lang || '') + '\n' + codeText.replace(/\n+$/, '') + '\n```\n';
      return el;
    };

    // 新版 React 前端：div[data-testid="code-block"] 包着语言标签/复制按钮 + <pre><code>
    clone.querySelectorAll('[data-testid="code-block"]').forEach((block) => {
      const pre = block.querySelector('pre');
      if (!pre) return;
      const code = pre.querySelector('code');
      let lang = pre.getAttribute('data-lang') || '';
      if (!lang && code) {
        const m = (code.className || '').match(/language-([\w+#.-]+)/);
        if (m) lang = m[1];
      }
      if (!lang) {
        const headTxt = ((block.firstElementChild && block.firstElementChild.innerText) || '').trim();
        const m = headTxt.match(/^([A-Za-z+#]{2,20})\b/);
        if (m) lang = m[1].toLowerCase();
      }
      const t = ((code || pre).innerText || (code || pre).textContent || '');
      block.replaceWith(makeFence(lang, t));
    });

    // 经典 Angular 前端（以及未被 code-block 包裹的零散 pre）
    clone.querySelectorAll('pre').forEach((pre) => {
      const code = pre.querySelector('code');
      let t = ((code || pre).innerText || (code || pre).textContent || '');
      let lang = pre.getAttribute('data-lang') || '';
      if (!lang && code) {
        const m = (code.className || '').match(/language-([\w+#.-]+)/);
        if (m) lang = m[1];
      }
      pre.replaceWith(makeFence(lang, t));
    });
    clone.querySelectorAll('br').forEach((br) => br.replaceWith('\n'));

    // 挂到屏幕外读取 innerText，才能拿到块级换行
    const host = document.createElement('div');
    host.style.cssText = 'position:fixed;left:-99999px;top:0;width:900px;opacity:0;pointer-events:none;white-space:normal;';
    host.setAttribute('aria-hidden', 'true');
    host.appendChild(clone);
    document.body.appendChild(host);
    let out = '';
    try { out = host.innerText || host.textContent || ''; } finally { host.remove(); }
    return out.replace(/\u00a0/g, ' ').replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
  };

  GD.responseEls = () => {
    const sels = [
      '[data-test-id="model-response"]',   // 新版 React 前端
      'model-response',                    // 经典 Angular 前端
      'message-content',
      '[data-model-response-turn-id]',
      '[data-response-index]',
    ];
    for (const s of sels) {
      const els = [...document.querySelectorAll(s)].filter(GD.vis);
      if (els.length) return els;
    }
    return [];
  };

  // 新版 React 前端每轮回答带 data-turn-status（streaming / settled 等）
  // 是否访客（未登录）：页面上能看到"登录 / Sign in"入口即视为访客
  GD.guest = () => {
    const sels = ['[data-test-id="sign-in-button"]', '[data-test-id="mavatar-sign-in-button"]', 'a[href*="ServiceLogin"]', 'a[href*="accounts.google.com"]'];
    for (const s of sels) {
      if ([...document.querySelectorAll(s)].some(GD.vis)) return true;
    }
    const btns = [...document.querySelectorAll('button, [role="button"]')].filter(GD.vis);
    return btns.some((b) => /^(登录|Sign in)$/i.test((b.innerText || '').trim()));
  };

  // 当前页面用的是哪套前端：新版 React（data-test-id 原子类）还是经典 Angular（自定义元素）
  GD.ui = () => {
    if (document.querySelector('[data-test-id="chat-container"], [data-test-id="prompt-input"], [data-test-id="model-response"]')) return 'react';
    if (document.querySelector('rich-textarea, model-response, message-content, chat-window')) return 'angular';
    return 'unknown';
  };

  GD.turnStatus = () => {
    const els = [...document.querySelectorAll('[data-test-id="model-response"][data-turn-status], [data-turn-status]')];
    if (!els.length) return '';
    return els[els.length - 1].getAttribute('data-turn-status') || '';
  };
  GD.responses = () => GD.responseEls().map(GD.toMd);

  GD.hash = (s) => {
    let h = 5381;
    for (let i = 0; i < s.length; i++) { h = ((h << 5) + h + s.charCodeAt(i)) | 0; }
    return (h >>> 0).toString(16) + ':' + s.length;
  };

  GD.account = () => {
    const host = location.hostname || '';
    if (host.includes('accounts.google.com') || /\/ServiceLogin/i.test(location.href)) return 'login_required';
    if (GD.composer()) return 'ok';
    const signIn = [...document.querySelectorAll('a[href*="accounts.google.com"], a[href*="ServiceLogin"], a[href*="signin"]')].find(GD.vis);
    if (signIn) return 'login_required';
    return 'loading';
  };

  GD.state = () => {
    const comp = GD.composer();
    const els = GD.responseEls();
    let last = '';
    if (els.length) {
      try { last = GD.toMd(els[els.length - 1]); } catch (e) { last = ''; }
    }
    const b = GD.sendButton();
    return {
      url: location.href,
      title: document.title || '',
      account: GD.account(),
      composer: !!comp,
      composerLen: comp ? ((comp.isContentEditable ? (comp.innerText || comp.textContent || '') : (comp.value || '')) || '').replace(/\u200b/g, '').trim().length : 0,
      sendButton: !!b,
      sendDisabled: !b || !!b.disabled || b.getAttribute('aria-disabled') === 'true',
      stop: GD.stopVisible(),
      turn: GD.turnStatus(),
      ui: GD.ui(),
      guest: GD.guest(),
      count: els.length,
      lastLen: last.length,
      lastHash: GD.hash(last),
      convId: (location.pathname.match(/\/app\/([A-Za-z0-9_-]+)/) || [])[1] || '',
    };
  };

  GD.lastText = () => {
    const els = GD.responseEls();
    if (!els.length) return '';
    return GD.toMd(els[els.length - 1]);
  };

  // 聚焦输入框并全选已有内容（随后由 Input.insertText 覆盖写入）
  GD.focusComposer = () => {
    const ed = GD.composer();
    if (!ed) return false;
    try { ed.focus(); } catch (e) {}
    try {
      if (ed.isContentEditable) {
        const sel = window.getSelection();
        const range = document.createRange();
        range.selectNodeContents(ed);
        sel.removeAllRanges();
        sel.addRange(range);
      } else if (typeof ed.select === 'function') {
        ed.select();
      }
    } catch (e) {}
    return true;
  };

  GD.execInsert = (text) => {
    const ed = GD.composer();
    if (!ed) return { ok: false, reason: 'no_composer' };
    GD.focusComposer();
    let ok = false;
    try { ok = document.execCommand('insertText', false, text); } catch (e) { ok = false; }
    const len = ((ed.isContentEditable ? (ed.innerText || ed.textContent || '') : (ed.value || '')) || '').replace(/\u200b/g, '').trim().length;
    return { ok: !!ok, len: len };
  };

  GD.pasteText = (text) => {
    const ed = GD.composer();
    if (!ed) return { ok: false, reason: 'no_composer' };
    GD.focusComposer();
    try {
      const dt = new DataTransfer();
      dt.setData('text/plain', text);
      const ev = new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true });
      ed.dispatchEvent(ev);
    } catch (e) { return { ok: false, reason: String(e) }; }
    const len = ((ed.isContentEditable ? (ed.innerText || ed.textContent || '') : (ed.value || '')) || '').replace(/\u200b/g, '').trim().length;
    return { ok: len > 0, len: len };
  };

  GD.send = () => {
    const b = GD.sendButton();
    if (!b) return { ok: false, reason: 'no_send_button' };
    if (b.disabled || b.getAttribute('aria-disabled') === 'true') return { ok: false, reason: 'send_disabled' };
    try { b.click(); } catch (e) { return { ok: false, reason: String(e) }; }
    return { ok: true };
  };

  GD.fileInput = () => document.querySelector('input[type="file"]');
  GD.clickUpload = () => {
    const sels = [
      'button[aria-label*="上传"]', 'button[aria-label*="添加文件"]', 'button[aria-label*="附加"]',
      'button[aria-label*="Upload"]', 'button[aria-label*="Add files"]', 'button[aria-label*="Attach"]',
      'button[aria-label*="添加图片"]',
    ];
    for (const s of sels) {
      const b = [...document.querySelectorAll(s)].find(GD.vis);
      if (b) { b.click(); return true; }
    }
    return false;
  };

  // 模型切换（实验性）：点开模型选择器，在菜单项里按名称匹配
  GD.modelButton = () => {
    const sels = [
      '[data-test-id="model-picker"]', 'button[data-test-id="model-picker"]',
      'button[aria-label*="模型"]', 'button[aria-label*="Model"]', 'button[aria-label*="切换模型"]',
    ];
    for (const s of sels) {
      const b = [...document.querySelectorAll(s)].find(GD.vis);
      if (b) return b;
    }
    return null;
  };
  GD.openModelMenu = () => {
    const b = GD.modelButton();
    if (!b) return { ok: false, reason: 'no_model_button' };
    b.click();
    return { ok: true };
  };
  GD.pickModel = (label) => {
    const low = String(label || '').toLowerCase();
    const items = [...document.querySelectorAll('[role="menuitem"], [role="option"], [role="menuitemradio"], [role="menu"] button')].filter(GD.vis);
    const matches = items.filter((el) => {
      return low && (GD.txt(el).trim().toLowerCase() === low || (el.getAttribute('aria-label') || '').trim().toLowerCase() === low);
    });
    if (matches.length !== 1) return {ok:false, reason:'no_unique_match'};
    const hit = matches[0];
    hit.click();
    return { ok: true, picked: label };
  };
  GD.modelIs = (label) => {
    const b = GD.modelButton();
    if (!b) return false;
    const norm = v => String(v || '').trim().toLowerCase();
    return [GD.txt(b), b.getAttribute('aria-label'), b.getAttribute('data-model-name')].some(v => norm(v) === norm(label));
  };

  // Per-document state is kept in a named CDP isolated world, not in the site's JS world.
  GD.value = () => {
    const ed = GD.composer();
    const v = ed && (ed.isContentEditable ? ed.innerText : ed.value);
    return String(v || '').replace(/\r\n/g, '\n');
  };
  GD.emptyComposer = () => {
    const ed = GD.composer();
    if (!ed) return false;
    if (!ed.isContentEditable) return ed.value === '';
    // A BR-only placeholder can render as a newline. Whitespace typed by the user is a draft.
    return ed.textContent === '' && !ed.querySelector('img,video,input,[contenteditable="false"]');
  };
  GD.fileNames = () => Array.from(GD.fileInput()?.files || [], f => f.name);
  GD.receipts = () => Array.from(document.querySelectorAll(
    '[data-upload-status="complete"][data-file-name], [data-upload-status="uploaded"][data-file-name]'
  )).filter(GD.vis).map(el => el.getAttribute('data-file-name'));
  GD.userEls = () => {
    for (const sel of ['user-query', '[data-test-id="user-query"]', '[data-test-id="user-message"]',
                       '[data-message-author-role="user"]', '[data-user-turn-id]']) {
      const els = Array.from(document.querySelectorAll(sel)).filter(GD.vis);
      if (els.length) return els;
    }
    return [];
  };
  GD.normPrompt = s => String(s || '').replace(/\s+/g, ' ').trim();
  GD.userText = el => GD.normPrompt(GD.txt(el.querySelector(
    '.query-text,[data-test-id="user-message-content"],.query-content') || el));
  GD.sameNames = (a, b) => a.length === b.length && a.slice().sort().every((v, i) => v === b.slice().sort()[i]);
  GD.begin = (id) => {
    if (!GD.emptyComposer() || GD.stopVisible() || GD.fileNames().length || GD.receipts().length)
      return false;
    GD.tx = {id, path: location.pathname, before: GD.responseEls(), users: GD.userEls(), sent: false, reply: null};
    return true;
  };
  GD.bound = (id) => {
    const t = GD.tx;
    if (!t || t.id !== id) return false;
    if (location.pathname === t.path) return true;
    if (t.sent && !t.before.length && /^\/app\/?$/.test(t.path) &&
        /^\/app\/[A-Za-z0-9_-]+\/?$/.test(location.pathname)) {
      t.path = location.pathname;
      return true;
    }
    return false;
  };
  GD.sameHistory = (t, current) => t.before.every((el, i) => el === current[i]);
  GD.submitOnce = (id, prompt, names) => {
    const t = GD.tx, els = GD.responseEls(), users = GD.userEls();
    if (!GD.bound(id) || t.sent || GD.stopVisible() || GD.value().trim() !== prompt.trim() ||
        !GD.sameNames(GD.receipts(), names) || users.length !== t.users.length ||
        !t.users.every((el,i) => el === users[i]) || t.before.length !== els.length || !GD.sameHistory(t, els))
      return {ok:false, reason:'target, draft, attachment or conversation changed'};
    const b = GD.sendButton();
    if (!b || b.disabled || b.getAttribute('aria-disabled') === 'true') return {ok:false, reason:'no enabled send button'};
    t.prompt = GD.normPrompt(prompt);
    t.sent = true;  // Set before the sole possible delivery; never synthesize Enter or replay the click.
    b.click();
    return {ok:true};
  };
  GD.fresh = (id, withText) => {
    const t = GD.tx, els = GD.responseEls();
    if (!GD.bound(id)) throw Error('GD_TARGET_CHANGED');
    if (!t.sent || els.length !== t.before.length + 1 || !GD.sameHistory(t, els)) return null;
    const el = els[els.length - 1];
    // A larger response count alone does not establish ownership. Require exactly
    // one new user turn, its rendered text equal to our submitted draft, followed
    // by the new response in the same connected document.
    const users = GD.userEls();
    if (users.length !== t.users.length + 1 || !t.users.every((u,i) => u === users[i])) return null;
    const user = users[users.length - 1];
    if (!user.isConnected || !el.isConnected || GD.userText(user) !== t.prompt ||
        !(user.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING)) return null;
    if (t.before.includes(el) || (t.reply && t.reply !== el)) return null;
    t.reply = el;
    const text = GD.toMd(el);
    return {size:text.length, sig:GD.hash(text), stop:GD.stopVisible(),
            turn:el.getAttribute('data-turn-status') || GD.turnStatus(), composer:!!GD.composer(),
            convId:(location.pathname.match(/^\/app\/([A-Za-z0-9_-]+)\/?$/) || [])[1] || '',
            url:location.href, ui:GD.ui(), text:withText ? text : null};
  };
  window.__gd = GD;
  return true;
})();
"""


class WebError(RuntimeError):
    """网页驱动通用错误。exit_code 与 CLI 退出码对应。"""

    exit_code = 11


class NotLoggedIn(WebError):
    exit_code = 11


class PageNotReady(WebError):
    exit_code = 11


class ConvNotFound(WebError):
    exit_code = 13


class SendFailed(WebError):
    exit_code = 14


class MaybeSent(SendFailed):
    """Click may have reached the service. Caller must not retry automatically."""


class UntrustedPage(WebError):
    """No prompt, attachment or response may cross this origin/document boundary."""


class SessionSetupError(WebError):
    """会话或任务模式准备失败（无法新建对话 / 切换任务模式 / 附加文件夹）。对齐原版退出码 12。"""
    exit_code = 12


class ReplyTimeout(WebError):
    exit_code = 124

    def __init__(self, message: str, partial: str = ""):
        super().__init__(message)
        self.partial = partial


_EMPTY_STATE = {
    "account": "loading", "composer": False, "composerLen": 0, "sendButton": False, "sendDisabled": True,
    "stop": False, "turn": "", "ui": "", "guest": False, "count": 0, "lastLen": 0, "lastHash": "", "url": "", "convId": "",
}


class GeminiWeb:
    def __init__(self, cdp: CDPSession, port: int | None = None, prefix: str | None = None,
                 *, test_origin: str | None = None):
        self.cdp, self.port, self.prefix = cdp, port, prefix
        self.origin = trusted_origin(test_origin)
        self.last_error = ""
        self._world = "GeminiDock-" + secrets.token_hex(12)
        self._doc = None
        self._turn = None
        self._expected_path = None
        cdp.call("Page.enable")

    def account_binding(self) -> str:
        # No verified stable account identity in this adapter. Guest badges/profile paths
        # are not credentials and cannot authorize cross-run conversation recovery.
        return ""

    def _frame(self) -> dict:
        return (self.cdp.call("Page.getFrameTree").get("frameTree") or {}).get("frame") or {}

    def _eval(self, expr: str, *, by_value: bool = True, bound: bool = True):
        # Browser-owned frame URL, document-scoped remote object, and an in-world
        # origin check. Navigation races invalidate the object instead of targeting a new tab.
        frame = self._frame()
        if not origin_matches(frame.get("url"), self.origin):
            raise UntrustedPage("目标页不在已验证来源；已停止")
        key = (frame.get("id"), frame.get("loaderId"))
        if not all(key):
            raise UntrustedPage("缺少当前主文档标识")
        origin = _js_str(self.origin)
        guard = ("window.top === window && location.origin === " + origin +
                 " && !location.username && !location.password")
        if not self._doc or self._doc[:2] != key:
            if self._turn:
                raise UntrustedPage("发送期间主文档已更换；请人工确认，不重发")
            world = self.cdp.call("Page.createIsolatedWorld", {"frameId": key[0], "worldName": self._world})
            # Install only in the verified top-level context; never inject in login/third-party frames.
            guarded_lib = "(()=>{if(!(" + guard + "))return null;" + _JS_LIB + ";return document})()"
            init = self.cdp.call("Runtime.evaluate", {"contextId": world["executionContextId"],
                                 "expression": guarded_lib, "returnByValue": False})
            obj = (init.get("result") or {}).get("objectId")
            if not obj or init.get("exceptionDetails"):
                raise UntrustedPage("无法取得经过验证的网页文档")
            self._doc = (*key, obj)
        check = guard + " && document===this && this.defaultView===window"
        if self._turn and bound:
            check += " && window.__gd.bound(" + _js_str(self._turn) + ")"
        fn = "function(){if(!(" + check + "))throw Error('GD_TARGET_CHANGED');return (" + expr + ");}"
        params = {"objectId": self._doc[2], "functionDeclaration": fn,
                  "returnByValue": by_value, "userGesture": True}
        res = self.cdp.call("Runtime.callFunctionOn", params)
        if res.get("exceptionDetails"):
            desc = str(res["exceptionDetails"].get("exception", {}).get("description", ""))
            if "GD_TARGET_CHANGED" in desc:
                raise UntrustedPage("目标来源、会话或文档已变化；已停止")
            raise CDPError("已验证页面的操作未能完成")
        return (res.get("result") or {}).get("value" if by_value else "objectId")

    def state(self) -> dict:
        # A sign-in redirect may be recognized using browser metadata only. Do not
        # inspect the account page, its DOM, credentials, cookies or storage.
        if origin_matches(self._frame().get("url"), "https://accounts.google.com"):
            return dict(_EMPTY_STATE, account="login_required")
        return self._eval("window.__gd.state()") or dict(_EMPTY_STATE)

    def _wait_document(self, timeout: float, ready_states: tuple[str, ...], what: str, settle_sec: float = 1.2) -> dict:
        """轮询直到文档加载完成、到达期望状态，并稳定保持 settle_sec（避开 SPA 水合未完成就发消息）。"""
        deadline = time.monotonic() + timeout
        last_url = ""
        first_ok_at: float | None = None
        while time.monotonic() < deadline:
            try:
                if origin_matches(self._frame().get("url"), "https://accounts.google.com"):
                    raise NotLoggedIn("登录尚未完成；请手动登录")
                ready = self._eval("document.readyState")
            except CDPError:
                first_ok_at = None
                time.sleep(0.3)
                continue
            if ready in ("interactive", "complete"):
                st = self.state()
                last_url = st.get("url") or last_url
                if st.get("account") == "login_required":
                    raise NotLoggedIn(f"Gemini 网页处于未登录状态（{last_url or 'accounts.google.com'}），请先运行：geminidock login")
                if st.get("account") in ready_states and ready == "complete":
                    now = time.monotonic()
                    if first_ok_at is None:
                        first_ok_at = now
                    elif now - first_ok_at >= settle_sec:
                        return st
                else:
                    first_ok_at = None
            time.sleep(0.4)
        raise PageNotReady(f"等待页面就绪超时（{what}，当前地址：{last_url or '未知'}）")

    def navigate(self, url: str, timeout: float = 45.0) -> None:
        if not origin_matches(url, self.origin):
            raise UntrustedPage("拒绝导航到未授权来源")
        res = self.cdp.call("Page.navigate", {"url": url}, timeout=min(timeout, 20.0))
        if res.get("errorText") or res.get("isDownload"):
            raise PageNotReady("目标页面导航失败")
        self._doc = self._turn = self._expected_path = None
        time.sleep(0.5)

    # ------------------------------------------------------------------ #
    # 会话
    # ------------------------------------------------------------------ #

    def open_new_chat(self, base_url: str, timeout: float = 45.0) -> dict:
        self.navigate(base_url.rstrip("/") + "/app")
        st = self._wait_document(timeout, ("ok",), "新建对话")
        if urlsplit(st.get("url") or "").path.rstrip("/") != "/app" or st.get("convId") or st.get("count"):
            raise ConvNotFound("未能确认新对话为空；拒绝沿用其他对话")
        self._expected_path = urlsplit(st["url"]).path
        return st

    def open_conversation(self, base_url: str, conv_id: str, timeout: float = 45.0) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", conv_id):
            raise ConvNotFound("无效的对话标识")
        self.navigate(f"{base_url.rstrip('/')}/app/{conv_id}")
        st = self._wait_document(timeout, ("ok",), f"打开对话 {conv_id}")
        # 等历史消息加载稳定（连续两次计数一致）并等生成态结束
        deadline = time.monotonic() + 25.0
        prev = -1
        stable = 0
        while time.monotonic() < deadline:
            st = self.state()
            if st.get("stop"):
                prev = -1
                stable = 0
            elif st.get("count") == prev and st.get("count", 0) >= 0 and not st.get("stop"):
                stable += 1
                if stable >= 3:
                    break
            else:
                prev = st.get("count", 0)
                stable = 0
            time.sleep(0.4)
        if st.get("convId") != conv_id or urlsplit(st.get("url") or "").path.rstrip("/") != f"/app/{conv_id}":
            raise ConvNotFound("当前页面与指定对话不符")
        self._expected_path = urlsplit(st["url"]).path
        return st

    def open_existing_conversation(self, fingerprint: str, timeout: float = 20.0) -> dict:
        """不导航，直接沿用当前标签页上的已有对话（新版 React 前端没有 /app/<id> 路由）。"""
        st = self._wait_document(timeout, ("ok",), "校验当前对话", settle_sec=0.8)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = self.state()
            try:
                found = self._eval("!!document.body && document.body.innerText.includes(%s)" % _js_str(fingerprint))
            except CDPError:
                found = False
            if fingerprint and found and int(st.get("count") or 0) >= 1:
                self._expected_path = urlsplit(st["url"]).path
                return st
            time.sleep(0.5)
        raise ConvNotFound(f"当前标签页里不是目标对话（未找到标记「{fingerprint}」），可能已被新任务顶替或页面已刷新；请重新 dispatch 派发。")

    # ------------------------------------------------------------------ #
    # 输入与发送
    # ------------------------------------------------------------------ #

    def fill_prompt(self, text: str) -> None:
        # Do not select/delete pre-existing text or issue browser-global input events.
        arg = _js_str(text)
        for method in ("execInsert", "pasteText"):
            result = self._eval("(()=>{const g=window.__gd;if(!g.emptyComposer())return false;"
                                f"g.{method}({arg});return g.value().trim()==={arg}.trim()}})()")
            if result:
                return
            if not self._eval("window.__gd.emptyComposer()"):
                break
        raise SendFailed("提示词写入未核实；没有清除草稿或发送")

    def upload_files(self, paths: list[str], wait_sec: float = 4.0) -> tuple[bool, str]:
        if not paths:
            return True, ""
        names = [Path(p).name for p in paths]
        if len(set(names)) != len(names):
            return False, "同名附件无法分别核对：" + "，".join(names)
        for p in paths:
            try:
                if not Path(p).is_file():
                    raise OSError("不是普通文件")
                with open(p, "rb"):
                    pass
            except OSError as exc:
                return False, f"附件不可读取：{Path(p).name} ({type(exc).__name__})"
        if not self._eval("!!window.__gd.fileInput()"):
            self._eval("window.__gd.clickUpload()")
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline and not self._eval("!!window.__gd.fileInput()"):
                time.sleep(0.15)
        obj = self._eval("window.__gd.fileInput()", by_value=False)
        if not obj:
            return False, "页面没有可核验的文件输入框：" + "，".join(names)
        self._eval("true")  # verify just before assigning local paths to this pinned DOM node
        try:
            self.cdp.call("DOM.setFileInputFiles", {"files": paths, "objectId": obj}, timeout=15)
        except CDPError:
            return False, "未能选择附件：" + "，".join(names)
        finally:
            try:
                self.cdp.call("Runtime.releaseObject", {"objectId": obj})
            except CDPError:
                pass
        deadline = time.monotonic() + wait_sec
        while time.monotonic() < deadline:
            received = self._eval("window.__gd.receipts()") or []
            if sorted(received) == sorted(names):
                return True, ""
            time.sleep(0.15)
        return False, "没有收到逐文件上传完成确认：" + "，".join(names)

    def _try_select_model(self, model: str) -> tuple[bool, str]:
        model = (model or "").strip()
        if not model:
            return True, ""
        try:
            opened = self._eval("window.__gd.openModelMenu()")
            if not (opened and opened.get("ok")):
                return False, "未找到模型选择按钮"
            time.sleep(0.5)
            picked = self._eval("window.__gd.pickModel(%s)" % _js_str(model))
            if picked and picked.get("ok"):
                time.sleep(0.3)
                if self._eval("window.__gd.modelIs(%s)" % _js_str(model)):
                    return True, model
                return False, "无法核验当前已选模型"
            opts = (picked or {}).get("options") or []
            return False, "模型菜单里没有匹配项，可选：" + " / ".join(map(str, opts[:10]))
        except CDPError as exc:
            return False, f"切换模型异常：{exc}"

    # ------------------------------------------------------------------ #
    # 主流程：发送并等待完整回答
    # ------------------------------------------------------------------ #

    def ask(
        self,
        prompt: str,
        *,
        attach: list[str] | None = None,
        model: str = "",
        timeout_sec: float = 900.0,
        stable_sec: float = 1.6,
        poll_sec: float = 0.7,
        on_sent: Callable[[dict], None] | None = None,
        before_send: Callable[[], None] | None = None,
        log: Callable[[str], None] | None = None,
    ) -> dict:
        """在当前已就绪的对话页发送 prompt 并等待回答完毕。

        返回 {text, conv_id, url, model_note}；超时抛 ReplyTimeout（带 partial）。
        """
        say = log or (lambda *_: None)
        st = self.state()
        if st.get("account") == "login_required":
            raise NotLoggedIn("Gemini 网页未登录，请先运行：geminidock login")
        if not st.get("composer"):
            st = self._wait_document(20.0, ("ok",), "等待输入框就绪")

        model_note = ""
        token = secrets.token_hex(16)
        arg = _js_str(token)
        expected = _js_str(self._expected_path) if self._expected_path else "location.pathname"
        if not self._eval(f"location.pathname === {expected} && window.__gd.begin({arg})"):
            raise SendFailed("会话已变化、正在生成或已有草稿/附件；未更改原内容")
        self._turn = token
        try:
            if model:
                ok, note = self._try_select_model(model)
                if ok:
                    say(f"已切换模型：{note}")
                else:
                    raise SendFailed(f"指定的模型无法核实；未发送：{note}")
            if attach:
                ok, why = self.upload_files(attach)
                if not ok:
                    raise SendFailed(why)
            self.fill_prompt(prompt)
            names = _js_str([Path(p).name for p in attach or []])
            if before_send:
                before_send()
            try:
                delivery = self._eval(f"window.__gd.submitOnce({arg},{_js_str(prompt)},{names})")
            except (CDPError, WebSocketError, OSError) as exc:
                raise MaybeSent("无法确认唯一一次提交的结果；请人工检查，不自动重发") from exc
            if not (delivery and delivery.get("ok")):
                raise SendFailed("没有发送：输入框、附件、发送按钮或会话状态未通过校验")
            say("已单次点击发送，等待可归属本轮的回答…")
            deadline = time.monotonic() + timeout_sec
            sig, since, notified = None, None, False
            while time.monotonic() < deadline:
                snap = self._eval(f"window.__gd.fresh({arg},false)")
                if not snap:
                    sig, since = None, None
                else:
                    if not notified and on_sent:
                        on_sent(snap)
                        notified = True
                    turn = str(snap.get("turn") or "").lower()
                    if turn in {"error", "failed", "cancelled", "canceled", "aborted"}:
                        raise MaybeSent("服务端报告本轮失败或取消；不自动重发")
                    if snap.get("stop") or turn not in {"", "settled", "complete", "completed"}:
                        sig, since = None, None
                    elif snap.get("size") and snap.get("composer"):
                        if sig != snap.get("sig") or since is None:
                            sig, since = snap.get("sig"), time.monotonic()
                        if time.monotonic() - since >= stable_sec:
                            result = self._eval(f"window.__gd.fresh({arg},true)")
                            if (result and result.get("sig") == sig and not result.get("stop")
                                    and result.get("turn") == snap.get("turn") and result.get("text")):
                                return {"text":result["text"].strip()+"\n", "conv_id":result.get("convId", ""),
                                        "url":result.get("url", ""), "ui":result.get("ui", ""), "model_note":model_note}
                time.sleep(max(0.01, min(poll_sec, max(0, deadline - time.monotonic()))))
            # Revalidate this exact new node (not merely "latest text") at timeout.
            result = self._eval(f"window.__gd.fresh({arg},true)")
            partial = (result or {}).get("text") or ""
            raise ReplyTimeout(f"等待本轮回答超时；仅保存已确认属于本轮的 {len(partial)} 个字符，不自动重发", partial)
        finally:
            self._turn = None


def _js_str(text) -> str:
    import json

    return json.dumps(text, ensure_ascii=False)
