"""
inline_playwright.py 的封鎖偵測與 state 合併測試（不連網、不需要 Playwright 瀏覽器）。

執行: python -m pytest tests/
"""

import asyncio
import json
import os
import sys
import types
from datetime import datetime

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES = os.path.join(ROOT, 'tests', 'fixtures')
sys.path.insert(0, ROOT)

import inline_playwright as ip  # noqa: E402


def fixture(name):
    with open(os.path.join(FIXTURES, name), encoding='utf-8') as f:
        return f.read()


# ---------- 假的 Playwright page ----------

class FakeEl:
    def __init__(self, **attrs):
        self.attrs = attrs

    async def get_attribute(self, key):
        return self.attrs.get(key)

    async def click(self):
        pass


class FakeLocator:
    first = property(lambda self: self)

    async def count(self):
        return 0


class FakePage:
    def __init__(self, html, title, selectors=None, single=None):
        self.html = html
        self._title = title
        self.selectors = selectors or {}
        self.single = single or {}

    async def goto(self, url, **kw):
        pass

    async def content(self):
        return self.html

    async def title(self):
        return self._title

    async def query_selector_all(self, sel):
        return self.selectors.get(sel, [])

    async def query_selector(self, sel):
        return self.single.get(sel)

    def locator(self, sel):
        return FakeLocator()


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def _sleep(*a, **k):
        return None
    monkeypatch.setattr(ip.asyncio, 'sleep', _sleep)


def run(coro):
    return asyncio.run(coro)


INLINE_URL = 'https://inline.app/booking/test'
CT_URL = 'https://www.catchtable.net/shop/test'


# ---------- 1. 封鎖偵測 ----------

def test_inline_denied_page_is_error_not_empty():
    html = fixture('inline_denied.html')
    page = FakePage(html, 'Access to this page has been denied')
    assert run(ip.check_restaurant(page, 'X', INLINE_URL, 2)) is None


def test_inline_page_without_calendar_is_error():
    page = FakePage('<html><head><title>inline</title></head><body>' + 'x' * 20000 + '</body></html>', 'inline')
    assert run(ip.check_restaurant(page, 'X', INLINE_URL, 2)) is None


def test_inline_calendar_page_still_parses_dates():
    html = fixture('inline_calendar.html')
    days = [
        FakeEl(**{'data-date': '2026-12-10', 'data-cy': 'bt-cal-day'}),
        FakeEl(**{'data-date': '2026-12-11', 'data-cy': 'bt-cal-day', 'disabled': ''}),
        FakeEl(**{'data-date': '2026-12-12', 'data-cy': 'bt-cal-day', 'aria-disabled': 'true'}),
    ]
    page = FakePage(html, 'inline 訂位', selectors={'[data-date]': days})
    assert run(ip.check_restaurant(page, 'X', INLINE_URL, 2)) == ['2026-12-10']


def test_inline_fully_booked_calendar_is_empty_list():
    html = fixture('inline_calendar.html')
    days = [FakeEl(**{'data-date': '2026-12-11', 'disabled': ''})]
    page = FakePage(html, 'inline 訂位', selectors={'[data-date]': days})
    assert run(ip.check_restaurant(page, 'X', INLINE_URL, 2)) == []


def test_catchtable_denied_page_is_error():
    html = fixture('inline_denied.html')
    page = FakePage(html, 'Access to this page has been denied')
    assert run(ip.check_restaurant(page, 'X', CT_URL, 2)) is None


def test_catchtable_without_reserve_button_is_error():
    page = FakePage('<html><title>CATCH TABLE</title></html>', 'CATCH TABLE')
    assert run(ip.check_restaurant(page, 'X', CT_URL, 2)) is None


def test_catchtable_without_calendar_after_reserve_is_error():
    page = FakePage('<html></html>', 'CATCH TABLE',
                    single={'button:has-text("Reserve")': FakeEl()})
    assert run(ip.check_restaurant(page, 'X', CT_URL, 2)) is None


def test_catchtable_calendar_parses_dates():
    year = datetime.now(ip.TZ_TAIPEI).year
    label_ok = datetime(year, 12, 29).strftime('%A, %b %d, %Y')
    label_off = datetime(year, 12, 30).strftime('%A, %b %d, %Y')
    days = [FakeEl(**{'aria-label': label_ok}), FakeEl(**{'aria-label': label_off, 'aria-disabled': 'true'})]
    sel = f'[aria-label*="{year}"], [aria-label*="{year + 1}"]'
    page = FakePage('<html></html>', 'CATCH TABLE',
                    selectors={sel: days},
                    single={'button:has-text("Reserve")': FakeEl()})
    assert run(ip.check_restaurant(page, 'X', CT_URL, 2)) == [f'{year}-12-29']


# ---------- 2-4. run_check：state 合併、連續失敗告警、時區 ----------

class _FakeAsyncPlaywright:
    async def __aenter__(self):
        ctx = types.SimpleNamespace(
            add_init_script=_async_none,
            new_page=lambda: _async_value(object()),
        )
        browser = types.SimpleNamespace(
            new_context=lambda **kw: _async_value(ctx),
            close=_async_none,
        )
        return types.SimpleNamespace(
            chromium=types.SimpleNamespace(launch=lambda **kw: _async_value(browser))
        )

    async def __aexit__(self, *a):
        return False


async def _async_none(*a, **k):
    return None


async def _async_value(v):
    return v


@pytest.fixture
def harness(monkeypatch, tmp_path):
    """把 Playwright、設定、通知、state 檔都換成假的；回傳控制物件。"""
    fake_mod = types.ModuleType('playwright.async_api')
    fake_mod.async_playwright = _FakeAsyncPlaywright
    monkeypatch.setitem(sys.modules, 'playwright', types.ModuleType('playwright'))
    monkeypatch.setitem(sys.modules, 'playwright.async_api', fake_mod)

    state_path = tmp_path / 'monitor_state.json'
    monkeypatch.setattr(ip, 'STATE_PATH', str(state_path))

    config = {
        'inline': {'enabled': True, 'restaurants': [
            {'name': 'A', 'url': INLINE_URL + '/a'},
            {'name': 'B', 'url': INLINE_URL + '/b'},
        ]},
        'telegram': {'enabled': True, 'chat_id': '1'},
    }
    monkeypatch.setattr(ip, 'load_config', lambda: config)
    monkeypatch.setattr(ip, 'require_notify_channel', lambda c: None)

    h = types.SimpleNamespace(results={}, telegrams=[], emails=[], state_path=state_path)
    monkeypatch.setattr(ip, 'send_telegram', lambda cfg, text: h.telegrams.append(text))
    monkeypatch.setattr(ip, 'send_email', lambda cfg, subj, body: h.emails.append(subj))

    async def fake_check(page, name, url, pax):
        return h.results[name]
    monkeypatch.setattr(ip, 'check_restaurant', fake_check)

    def write_state(s):
        state_path.write_text(json.dumps(s), encoding='utf-8')

    def read_state():
        return json.loads(state_path.read_text(encoding='utf-8'))

    h.write_state = write_state
    h.read_state = read_state
    h.run = lambda: asyncio.run(ip.run_check())
    return h


def test_failed_restaurant_keeps_old_dates(harness):
    harness.write_state({'inline_available': {'A': ['2026-12-10'], 'B': ['2026-12-20']}})
    harness.results = {'A': None, 'B': ['2026-12-20']}
    harness.run()
    assert harness.read_state()['inline_available'] == {'A': ['2026-12-10'], 'B': ['2026-12-20']}

    # A 恢復後回報同樣日期，不應重複通知
    harness.results = {'A': ['2026-12-10'], 'B': ['2026-12-20']}
    harness.run()
    assert harness.emails == []


def test_last_checked_is_taipei_time(harness):
    harness.results = {'A': [], 'B': []}
    harness.run()
    ts = datetime.fromisoformat(harness.read_state()['inline_last_checked'])
    assert ts.utcoffset() is not None and ts.utcoffset().total_seconds() == 8 * 3600


def test_consecutive_block_alerts_once_then_again_after_recovery(harness):
    threshold = ip.BLOCK_ALERT_THRESHOLD

    def block_alerts():
        return [t for t in harness.telegrams if '檢查失敗' in t]
    harness.results = {'A': None, 'B': []}

    for _ in range(threshold - 1):
        harness.run()
    assert block_alerts() == []
    assert harness.read_state()['inline_failures']['A']['count'] == threshold - 1

    harness.run()
    assert len(block_alerts()) == 1 and 'A' in block_alerts()[0]

    for _ in range(3):
        harness.run()
    assert len(block_alerts()) == 1, 'should not spam while still blocked'

    harness.results = {'A': ['2026-12-10'], 'B': []}
    harness.run()
    assert 'A' not in harness.read_state().get('inline_failures', {})

    harness.results = {'A': None, 'B': []}
    for _ in range(threshold):
        harness.run()
    assert len(block_alerts()) == 2
