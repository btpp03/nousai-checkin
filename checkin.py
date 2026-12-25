#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""nousai.site Discord #check-in 全自动签到（GA 无人值守版）

流程:
  1. discord.py-self 登录用户账号（Authorization 值 = Discord 用户 token）
  2. 发送原生 slash command /checkin
  3. gateway 原始事件捕获 ephemeral 回复 (captcha.jpg + 按钮)
  4. 下载图片 -> ddddocr beta 识别；长度异常时回退 tesseract 连通域分割 OCR
  5. 点击 "Type the code" -> 捕获 modal -> 提交验证码
  6. 读取机器人结果，失败则点 "New picture" 重试

用法:
  export DISCORD_TOKEN='...'
  python3 checkin.py
  # 可选: DISCORD_PROXY=http://user:pass@host:port  DISCORD_CHANNEL_ID=...  DISCORD_BOT_ID=...
  # 退出码: 0 = 签到成功/已签到有效; 1 = 失败（触发 GA 红 run / 告警）
"""

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import urllib.request
from collections import deque

import numpy as np
from PIL import Image, ImageFilter
import discord

CHANNEL_ID = int(os.environ.get("DISCORD_CHANNEL_ID", "1585000678734954589"))
BOT_ID = int(os.environ.get("DISCORD_BOT_ID", "1575743656495939584"))
CAPTCHA_DIR = "/tmp/discord_checkin"
os.makedirs(CAPTCHA_DIR, exist_ok=True)


# ------------------------ error flatten 容错 ------------------------
def _patch_errors():
    """discord.py-self 的 _flatten_error_dict 遇到 list-of-list 会崩，导致 HTTPException 丢失 body"""
    import discord.errors as de

    def safe(d, key=""):
        try:
            return _orig(d, key)
        except Exception:
            return {key or "errors": str(d)[:400]}

    _orig = de._flatten_error_dict
    de._flatten_error_dict = safe


# ---------------------------- OCR ----------------------------
_DDDD = None


def ocr_captcha_dddd(path):
    """用 ddddocr (beta 模型) 识别整张验证码"""
    global _DDDD
    if _DDDD is None:
        import ddddocr
        _DDDD = ddddocr.DdddOcr(show_ad=False, beta=True)
    with open(path, "rb") as f:
        return _DDDD.classification(f.read()).strip().upper()


def _comps_of(arr):
    h, w = arr.shape
    seen = np.zeros_like(arr, bool)
    comps = []
    for y in range(h):
        for x in range(w):
            if arr[y, x] and not seen[y, x]:
                q = deque([(y, x)])
                seen[y, x] = True
                ys, xs = [], []
                while q:
                    cy, cx = q.popleft()
                    ys.append(cy)
                    xs.append(cx)
                    for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                        ny, nx = cy + dy, cx + dx
                        if 0 <= ny < h and 0 <= nx < w and arr[ny, nx] and not seen[ny, nx]:
                            seen[ny, nx] = True
                            q.append((ny, nx))
                comps.append((min(xs), min(ys), max(xs), max(ys), len(xs)))
    return comps


def _ocr_char(path):
    outs = []
    for psm in (10, 8, 7):
        r = subprocess.run(
            ["tesseract", path, "stdout", "--psm", str(psm),
             "-c", "tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"],
            capture_output=True, text=True,
        )
        s = r.stdout.strip().replace("\n", "")
        if s:
            outs.append(s[0])
    return max(set(outs), key=outs.count) if outs else ""


def ocr_captcha(path, verbose=True):
    img = Image.open(path).convert("RGB")
    a = np.array(img).astype(int)
    R, G, B = a[:, :, 0], a[:, :, 1], a[:, :, 2]
    white = (R > 190) & (G > 170) & (B > 150)
    dark = (R < 120) & (G < 80)
    union = white | dark

    m = Image.fromarray((union * 255).astype("uint8"))
    mm = m.filter(ImageFilter.MinFilter(5)).filter(ImageFilter.MaxFilter(5))
    arr = np.array(mm) > 128
    comps = _comps_of(arr)
    big = sorted(c for c in comps if (c[3] - c[1]) > 40 and c[4] > 200)
    small = [c for c in comps if c not in big]

    merged = []
    for x0, y0, x1, y1, n in big:
        for sx0, sy0, sx1, sy1, sn in small:
            if sx1 < x0 - 10 or sx0 > x1 + 10:
                continue
            gap = max(sy0 - y1, y0 - sy1)
            if gap <= 8 and sn >= 500:
                x0, y0, x1, y1 = min(x0, sx0), min(y0, sy0), max(x1, sx1), max(y1, sy1)
        merged.append((x0, y0, x1, y1))
    merged.sort()

    mask_img = Image.fromarray((union * 255).astype("uint8"))
    chars = []
    for i, (x0, y0, x1, y1) in enumerate(merged):
        pad = 14
        cx0, cy0 = max(0, x0 - pad), max(0, y0 - pad)
        cx1, cy1 = min(a.shape[1], x1 + pad), min(a.shape[0], y1 + pad)
        im = mask_img.crop((cx0, cy0, cx1, cy1)).convert("L")
        canvas = Image.new("L", (im.width * 2 + 40, im.height * 2 + 40), 255)
        canvas.paste(im.resize((im.width * 2, im.height * 2)), (20, 20))
        p = os.path.join(CAPTCHA_DIR, f"char_{i}.png")
        canvas.save(p)
        c = _ocr_char(p)
        chars.append(c)
        if verbose:
            print(f"  char{i} bbox=({x0},{y0},{x1},{y1}) -> {c!r}")
    return "".join(chars)


def _valid_code(code):
    return bool(re.fullmatch(r"[A-Z0-9]{4,12}", code or ""))


def ocr_captcha_auto(path):
    """ddddocr 优先，结果非纯字母数字/长度异常时回退 tesseract 连通域分割"""
    try:
        code = ocr_captcha_dddd(path)
        if _valid_code(code):
            return code
        print(f"[!] ddddocr 结果 {code!r} 不合法, 回退 tesseract")
    except Exception as e:
        print(f"[!] ddddocr 异常 {type(e).__name__}: {str(e)[:200]}, 回退 tesseract")
    return ocr_captcha(path, verbose=False)


# ---------------------------- bot ----------------------------
class CheckinClient(discord.Client):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.msg_q = asyncio.Queue()
        self.modal_q = asyncio.Queue()
        self.ch = None
        self.ok = False

    async def on_ready(self):
        try:
            await asyncio.wait_for(self.run_flow(), timeout=240)
        except Exception:
            import traceback
            traceback.print_exc()
        finally:
            await self.close()

    # ---- gateway raw events ----
    async def on_socket_raw_receive(self, msg):
        try:
            d = json.loads(msg)
        except Exception:
            return
        t = d.get("t")
        dd = d.get("d") or {}
        if t in ("MESSAGE_CREATE", "MESSAGE_UPDATE"):
            if (str(dd.get("channel_id")) == str(CHANNEL_ID)
                    and str(dd.get("webhook_id")) == str(BOT_ID)):
                await self.msg_q.put((t, dd))
        elif t == "INTERACTION_MODAL_CREATE":
            await self.modal_q.put(dd)

    async def wait_msg(self, pred, timeout=15):
        """取队列中满足 pred 的消息 payload"""
        end = asyncio.get_event_loop().time() + timeout
        while True:
            left = end - asyncio.get_event_loop().time()
            if left <= 0:
                return None
            try:
                t, dd = await asyncio.wait_for(self.msg_q.get(), left)
            except asyncio.TimeoutError:
                return None
            if pred(t, dd):
                return dd

    async def send_checkin(self):
        cmds = await self.ch.application_commands()
        cmd = next(c for c in cmds if c.name == "checkin")
        i = await cmd(self.ch)
        print("[*] /checkin 已发送, interaction=", i.id)

    async def get_captcha_msg(self):
        """等带附件的 ephemeral 消息"""
        dd = await self.wait_msg(
            lambda t, d: bool(d.get("attachments")) and bool(d.get("components")),
            timeout=15,
        )
        if dd is None:
            raise RuntimeError("未收到 captcha 消息")
        return dd

    async def download_captcha(self, msg_payload):
        att = msg_payload["attachments"][0]
        url = att["url"]
        path = os.path.join(CAPTCHA_DIR, f"captcha_{int(asyncio.get_event_loop().time()*1000)}.jpg")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as resp, open(path, "wb") as f:
            f.write(resp.read())
        print("[*] 验证码已下载:", path, os.path.getsize(path), "bytes")
        return path

    def _find_button(self, payload, prefix):
        for row in payload.get("components", []):
            for c in row.get("components", []):
                cid = c.get("custom_id") or ""
                if cid.startswith(prefix):
                    return cid
        return None

    async def click_button(self, payload, custom_id, expect_modal=True):
        """发送 component 交互 (点击按钮)；expect_modal 时等 INTERACTION_MODAL_CREATE"""
        nonce = discord.utils._generate_nonce()
        message = self._connection.create_message(channel=self.ch, data=payload)
        data = {
            "component_type": 2,
            "custom_id": custom_id,
        }
        await self._connection.http.interact(
            discord.InteractionType.component,
            data,
            self.ch,
            message=message,
            nonce=nonce,
        )
        if not expect_modal:
            return None
        try:
            return await asyncio.wait_for(self.modal_q.get(), 12)
        except asyncio.TimeoutError:
            return None

    async def submit_modal(self, modal_payload, code):
        nonce = discord.utils._generate_nonce()
        # 按 modal 原始结构构造 submitted components (兼容新式 type 18 label 包装)
        comps = []
        for c in modal_payload.get("components", []):
            if c.get("type") == 18 and isinstance(c.get("component"), dict):
                inner = c["component"]
                sub = {"type": inner.get("type", 4),
                       "custom_id": inner.get("custom_id", "code"),
                       "value": code}
                if "id" in inner:
                    sub["id"] = inner["id"]
                item = {"type": 18, "id": c.get("id"), "component": sub}
                if c.get("label"):
                    item["label"] = c["label"]
                comps.append(item)
        if not comps:
            comps = [{"type": 1, "components": [{"type": 4, "custom_id": "code", "value": code}]}]
        data = {
            "id": str(modal_payload["id"]),
            "custom_id": modal_payload["custom_id"],
            "components": comps,
        }
        try:
            await self._connection.http.interact(
                discord.InteractionType.modal_submit,
                data,
                self.ch,
                nonce=nonce,
                application_id=BOT_ID,
            )
        except Exception as e:
            print("[INTERACT_ERR]", type(e).__name__, getattr(e, "status", None),
                  getattr(e, "json", None) or getattr(e, "text", None) or str(e)[:300])
            raise
        print("[*] 已提交验证码:", code)

    async def run_flow(self):
        self.ch = await self.fetch_channel(CHANNEL_ID)
        print("[*] 已登录:", self.user, "频道:", self.ch)

        await self.send_checkin()
        payload = await self.get_captcha_msg()
        print("[*] 收到 captcha 消息:", (payload.get("content") or "").replace("\n", " | ")[:120])

        for attempt in range(1, 11):
            print(f"\n===== 第 {attempt} 次 =====")
            path = await self.download_captcha(payload)
            code = ocr_captcha_auto(path)
            print(f"[*] OCR 结果: {code!r}")

            if not _valid_code(code):
                print("[!] OCR 结果不合法, 重发 /checkin")
                await self.send_checkin()
                payload = await self.get_captcha_msg()
                continue

            answer_id = self._find_button(payload, "checkin:answer:")
            if not answer_id:
                raise RuntimeError("找不到 Type the code 按钮")
            modal = await self.click_button(payload, answer_id)
            if not modal:
                raise RuntimeError("未收到 modal")
            print("[*] 收到 modal:", modal.get("custom_id"))

            # 清掉队列里的旧消息
            while not self.msg_q.empty():
                self.msg_q.get_nowait()

            await self.submit_modal(modal, code)

            result = await self.wait_msg(
                lambda t, d: bool(d.get("content")) or bool(d.get("attachments")),
                timeout=12,
            )
            if not result:
                print("[!] 没等到回复, 重发 /checkin")
                await self.send_checkin()
                payload = await self.get_captcha_msg()
                continue

            content = result.get("content") or ""
            print("[+] 机器人回复:", content.replace("\n", " | ")[:200])

            if "wasn't it" in content.lower():
                if result.get("attachments"):
                    payload = result
                    if not self._find_button(payload, "checkin:answer:"):
                        more = await self.wait_msg(
                            lambda t, d: bool(d.get("attachments")) and bool(d.get("components")),
                            timeout=5,
                        )
                        if more:
                            payload = more
                    print("[!] 验证码错误, 用新图继续")
                    continue
                print("[!] 验证码错误, 重发 /checkin")
                await self.send_checkin()
                payload = await self.get_captcha_msg()
                continue

            if result.get("attachments"):
                payload = result
                continue

            print("[+] 签到成功!")
            self.ok = True
            return

        print("[-] 多次尝试仍未成功")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--token", default=os.environ.get("DISCORD_TOKEN", ""))
    ap.add_argument("--token-file", default="")
    args = ap.parse_args()

    token = args.token.strip()
    if not token and args.token_file:
        with open(args.token_file, "r", encoding="utf-8") as f:
            token = f.readline().strip()
    if not token:
        print("缺少 token: 设置 DISCORD_TOKEN 或 --token-file")
        sys.exit(1)

    kw = {"enable_debug_events": True}
    proxy = os.environ.get("DISCORD_PROXY", "").strip()
    if proxy:
        kw["proxy"] = proxy
    c = CheckinClient(**kw)
    _patch_errors()
    try:
        asyncio.run(c.start(token))
    except Exception as e:
        print("EXIT_ERR", type(e).__name__, str(e)[:300])
        sys.exit(1)
    sys.exit(0 if c.ok else 1)


if __name__ == "__main__":
    main()
