"""
inline.app 空位監控 - Playwright 版本

使用 Playwright 載入頁面，繞過 PX bot 偵測，讀取可用日期/時段。
"""

import asyncio
import json
import os
import sys
import re
import smtplib
import requests
from datetime import datetime, timezone, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from config_loader import load_dotenv, load_config, require_notify_channel

load_dotenv()

TZ_TAIPEI = timezone(timedelta(hours=8))

STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'monitor_state.json')

# 同一家餐廳連續幾次檢查失敗（被擋 / 找不到日曆）就發 Telegram 告警
BLOCK_ALERT_THRESHOLD = 3

# 被 bot 防護擋下時的頁面標題特徵（小寫比對）
_BLOCK_TITLE_MARKERS = ('access to this page', 'denied')


def load_state():
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH, 'r', encoding='utf-8') as f:
            return json.load(f)
    return {}


def save_state(state):
    with open(STATE_PATH, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def send_email(config, subject, body):
    email_cfg = config.get('email', {})
    if not email_cfg.get('enabled'):
        return
    try:
        msg = MIMEMultipart()
        msg['From'] = email_cfg['from']
        msg['To'] = email_cfg['to']
        msg['Subject'] = subject
        msg.attach(MIMEText(body, 'plain'))
        server = smtplib.SMTP(email_cfg['smtp_server'], email_cfg['smtp_port'])
        server.starttls()
        password = os.environ.get('EMAIL_PASSWORD') or email_cfg.get('password', '')
        server.login(email_cfg['from'], password)
        server.send_message(msg)
        server.quit()
        print(f"   ✉️  Email 已寄出")
    except Exception as e:
        print(f"   ⚠️  Email 失敗: {e}")


def send_telegram(config, text):
    token = os.environ.get('TELEGRAM_BOT_TOKEN', '')
    chat_id = config.get('telegram', {}).get('chat_id', '')
    if not token or not chat_id:
        return
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={'chat_id': chat_id, 'text': text},
            timeout=10
        )
        if resp.ok:
            print(f"   📱 Telegram 已發送")
        else:
            print(f"   ⚠️  Telegram 失敗: {resp.text[:100]}")
    except Exception as e:
        print(f"   ⚠️  Telegram 失敗: {e}")


def detect_block(content, title):
    """
    判斷頁面是不是 bot 防護的封鎖頁，是的話回傳原因字串，否則回傳 None。
    封鎖頁不能當成「0 個可用日期」，否則會一直誤報「無空位」。
    """
    t = (title or '').strip().lower()
    if any(m in t for m in _BLOCK_TITLE_MARKERS):
        return f'封鎖頁（標題: {title}）'
    if 'id="px-captcha"' in content:
        return 'PX captcha 頁'
    if 'px.js' in content and len(content) < 10000:
        return f'被 PX 擋住（頁面 {len(content)} bytes）'
    return None


def has_inline_calendar(content):
    """inline.app 訂位頁有沒有渲染出日曆（客滿時日期仍存在，只是 disabled）"""
    return 'data-cy="bt-cal-day"' in content or 'data-date=' in content


async def check_restaurant(page, name, url, pax):
    """
    載入訂位頁面，回傳可用日期列表。
    支援 inline.app、Google Maps Reserve、Catch Table 三種 URL。
    回傳 None 表示這次檢查失敗（被擋、找不到日曆、例外），呼叫端不可當成「無空位」。
    """
    print(f"\n  {name}")
    print(f"     URL: {url}")

    try:
        await page.goto(url, wait_until='domcontentloaded', timeout=30000)
        await asyncio.sleep(3)

        content = await page.content()

        # Google Maps Reserve
        if 'google.com/maps/reserve' in url:
            slots = _parse_google_reserve_slots(content)
            print(f"     找到 {len(slots)} 個可用時段: {slots[:5]}")
            return slots

        title = await page.title()
        print(f"     頁面標題: {title}")

        blocked = detect_block(content, title)
        if blocked:
            print(f"     ❌ {blocked}")
            return None

        # Catch Table
        if 'catchtable.net' in url or 'catchtable.co.kr' in url:
            dates = await _check_catchtable(page, pax)
            if dates is None:
                return None
            print(f"     找到 {len(dates)} 個可用日期: {dates[:5]}")
            return dates

        # inline.app
        if pax:
            await _select_pax(page, pax)
            await asyncio.sleep(2)

        if not has_inline_calendar(await page.content()):
            print("     ❌ 找不到日曆元素（可能被擋或改版）")
            return None

        available_dates = await _get_available_dates(page)
        print(f"     找到 {len(available_dates)} 個可用日期: {available_dates[:5]}")
        return available_dates

    except Exception as e:
        print(f"     錯誤: {e}")
        return None


async def _check_catchtable(page, pax):
    """
    Catch Table 日曆爬取：點 Reserve → 直接讀取 DOM 中所有可用日期。
    找不到 Reserve 按鈕或日曆（通常是被擋）回傳 None，不是空列表。
    """
    available = []
    try:
        # 點 Reserve 按鈕
        reserve_btn = await page.query_selector('button:has-text("Reserve")')
        if not reserve_btn:
            print("     ❌ 找不到 Reserve 按鈕（可能被擋或改版）")
            return None
        await reserve_btn.click()
        await asyncio.sleep(3)

        # 日曆 DOM 一次全部載入，直接讀取今年與明年的日期元素
        year = datetime.now(TZ_TAIPEI).year
        days = await page.query_selector_all(f'[aria-label*="{year}"], [aria-label*="{year + 1}"]')
        if not days:
            print("     ❌ 找不到日曆元素（可能被擋或改版）")
            return None
        for day in days:
            label = await day.get_attribute('aria-label')
            if not label:
                continue
            disabled = await day.get_attribute('aria-disabled')
            cls = await day.get_attribute('class') or ''
            if disabled == 'true' or 'disabled' in cls.lower() or 'inactive' in cls.lower():
                continue
            # 解析 "Tuesday, Apr 1, 2026" 格式
            for fmt in ['%A, %b %d, %Y', '%A, %B %d, %Y']:
                try:
                    from datetime import datetime as dt2
                    d = dt2.strptime(label.strip(), fmt)
                    available.append(d.strftime('%Y-%m-%d'))
                    break
                except Exception:
                    pass

    except Exception as e:
        print(f"     Catch Table 錯誤: {e}")
        return None

    return sorted(list(set(available)))


def _parse_google_reserve_slots(html):
    """從 Google Reserve 頁面 HTML 解析可用時段，回傳 'YYYY-MM-DD HH:MM' 列表"""
    raw = re.findall(r'start_sec(?:\\u003d|=)(\d{9,11})', html)
    slots = []
    for t in sorted(set(raw)):
        dt = datetime.fromtimestamp(int(t), tz=TZ_TAIPEI)
        slots.append(dt.strftime('%Y-%m-%d %H:%M'))
    return slots


async def _select_pax(page, pax):
    """選擇人數"""
    try:
        # 嘗試各種人數選擇器
        selectors = [
            f'button[data-pax="{pax}"]',
            f'[data-testid="pax-{pax}"]',
            f'button:has-text("{pax} 人")',
            f'button:has-text("{pax}人")',
        ]
        for sel in selectors:
            try:
                btn = page.locator(sel).first
                if await btn.count() > 0:
                    await btn.click()
                    return
            except Exception:
                pass

        # 嘗試 select 元素
        try:
            select = page.locator('select').first
            if await select.count() > 0:
                await select.select_option(str(pax))
        except Exception:
            pass
    except Exception:
        pass


async def _get_available_dates(page):
    """讀取所有可用日期"""
    available = []

    # 方法一：找有 data-date 且非 disabled 的元素
    try:
        days = await page.query_selector_all('[data-date]')
        for day in days:
            date = await day.get_attribute('data-date')
            disabled = await day.get_attribute('disabled')
            aria_disabled = await day.get_attribute('aria-disabled')
            aria_label = await day.get_attribute('aria-label') or ''

            if date and disabled is None and aria_disabled != 'true':
                if '今日已停止接受' not in aria_label and '不可訂位' not in aria_label:
                    available.append(date)
    except Exception:
        pass

    # 方法二：找 .available 或 .is-available class 的日期
    if not available:
        try:
            days = await page.query_selector_all('.day.available, .calendar-day.available, [class*="available"]')
            for day in days:
                date = await day.get_attribute('data-date')
                if date:
                    available.append(date)
        except Exception:
            pass

    # 方法三：找 button 裡面的日期文字（部分版本）
    if not available:
        try:
            cells = await page.query_selector_all('td:not([aria-disabled="true"]) button, td:not(.disabled) button')
            for cell in cells:
                date = await cell.get_attribute('data-date')
                if date:
                    available.append(date)
        except Exception:
            pass

    return sorted(list(set(available)))


async def run_check(headless=True):
    """執行所有 inline 餐廳檢查"""
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        print("❌ 請先安裝 playwright: pip install playwright && playwright install chromium")
        return

    config = load_config()
    inline_cfg = config.get('inline', {})

    if not inline_cfg.get('enabled'):
        print("ℹ️  inline 監控未啟用（config.json inline.enabled = false）")
        return

    restaurants = [r for r in inline_cfg.get('restaurants', []) if r.get('enabled', True)]
    if not restaurants:
        print("ℹ️  沒有啟用的 inline 餐廳")
        return

    require_notify_channel(config)

    print(f"\n[{datetime.now(TZ_TAIPEI).strftime('%H:%M:%S')}] 開始掃描 {len(restaurants)} 家 inline 餐廳")

    state = load_state()
    old_inline = state.get('inline_available', {})
    new_inline = {}  # 只放這次檢查成功的餐廳
    failed = {}      # name -> url，這次檢查失敗的餐廳

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=headless,
            args=[
                '--no-sandbox',
                '--disable-blink-features=AutomationControlled',
                '--disable-dev-shm-usage',
                '--disable-gpu',
            ]
        )

        context = await browser.new_context(
            user_agent='Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            viewport={'width': 1280, 'height': 800},
            locale='zh-TW',
            timezone_id='Asia/Taipei',
            extra_http_headers={
                'Accept-Language': 'zh-TW,zh;q=0.9',
                'sec-ch-ua': '"Not_A Brand";v="8", "Chromium";v="120"',
                'sec-ch-ua-mobile': '?0',
                'sec-ch-ua-platform': '"macOS"',
            }
        )

        # 隱藏 webdriver 特徵
        await context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
            Object.defineProperty(navigator, 'languages', { get: () => ['zh-TW', 'zh', 'en'] });
            window.chrome = { runtime: {} };
        """)

        page = await context.new_page()

        for restaurant in restaurants:
            name = restaurant['name']
            url = restaurant['url']
            pax = restaurant.get('pax', 2)

            dates = await check_restaurant(page, name, url, pax)
            if dates is not None:
                new_inline[name] = dates
            else:
                failed[name] = url

            await asyncio.sleep(3)

        await browser.close()

    # 比對新舊狀態，找出新增日期
    print(f"\n{'='*50}")
    print("比對結果：")
    any_new = False
    for name, dates in new_inline.items():
        old_dates = set(old_inline.get(name, []))
        new_dates = [d for d in dates if d not in old_dates]
        if new_dates:
            any_new = True
            print(f"  🆕 {name}: 新增 {len(new_dates)} 個日期 {new_dates[:3]}")
            url = next((r['url'] for r in restaurants if r['name'] == name), '')
            _notify(config, name, url, new_dates)
        else:
            status = f"{len(dates)} 天有位" if dates else "無空位"
            print(f"  — {name}: {status}（無新增）")

    if not any_new:
        print("  → 無新空位")

    if failed:
        print(f"  ⚠️  {len(failed)} 家檢查失敗，保留上次狀態: {', '.join(failed)}")

    # 更新狀態：失敗的餐廳保留舊日期，避免恢復後把舊日期當新空位重複通知
    state['inline_available'] = merge_inline_state(old_inline, new_inline)
    failures = state.setdefault('inline_failures', {})
    now_iso = datetime.now(TZ_TAIPEI).isoformat()
    for restaurant in restaurants:
        name = restaurant['name']
        ok = name not in failed
        if record_check_result(failures, name, ok, now_iso):
            _notify_blocked(config, name, restaurant['url'], failures[name])
    state['inline_last_checked'] = now_iso
    save_state(state)
    print("\n✅ 完成")


def merge_inline_state(old_inline, new_inline):
    """以舊 state 為底，只覆蓋這次檢查成功的餐廳"""
    merged = dict(old_inline)
    merged.update(new_inline)
    return merged


def record_check_result(failures, name, ok, now_iso, threshold=BLOCK_ALERT_THRESHOLD):
    """
    更新某餐廳的連續失敗紀錄（就地修改 failures），回傳這次是否該發告警。
    同一段連續失敗只告警一次；成功一次就清掉紀錄，之後再失敗會重新計數。
    """
    if ok:
        failures.pop(name, None)
        return False
    entry = failures.setdefault(name, {'count': 0, 'since': now_iso, 'alerted': False})
    entry['count'] += 1
    entry['last_failed'] = now_iso
    if entry['count'] >= threshold and not entry['alerted']:
        entry['alerted'] = True
        return True
    return False


def _notify_blocked(config, name, url, entry):
    msg = f"""⚠️ inline 監控連續 {entry['count']} 次檢查失敗

餐廳: {name}
從 {entry['since']} 開始失敗（可能被網站的 bot 防護擋下，或頁面改版）。
這段期間不會收到這家餐廳的空位通知。

網址: {url}
"""
    print(f"  🚨 {name}: 連續 {entry['count']} 次失敗，發送告警")
    send_telegram(config, msg)


def _notify(config, name, url, new_dates):
    date_lines = '\n'.join(f'  • {d}' for d in new_dates)
    msg = f"""🎉 inline.app 發現空位！

餐廳: {name}

新增可訂日期:
{date_lines}

立即訂位: {url}
"""
    send_email(config, f"🎉 {name} 有位置了！", msg)
    send_telegram(config, msg)


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--no-headless', action='store_true', help='顯示瀏覽器視窗（本地測試用）')
    args = parser.parse_args()
    asyncio.run(run_check(headless=not args.no_headless))
