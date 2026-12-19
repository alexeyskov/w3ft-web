#!/usr/bin/env python3
"""Local launcher navigation/layout checks; no original game execution."""
import asyncio
import tempfile
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aiohttp import web
from playwright.async_api import async_playwright
from server.app import create_app
from browser_smoke import fixture_runtime, wait_for

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / 'var/qa/launcher-tabs-2026-11-24'


async def check_navigation(browser, base):
    context = await browser.new_context(viewport={'width':1440,'height':1000}, locale='ru-RU')
    errors = []
    try:
        page = await context.new_page()
        page.on('pageerror', lambda error: errors.append(str(error)))
        await fixture_runtime(page, '''
          export async function runDiagnostics(options) {
            if(window.navigationFail) throw new Error('Navigation startup failure');
            options.onFrame({frames:1, ...options.resolution});
            return {async stop(){}, async finish(){options.onReport({fixture:true});}};
          }
        ''')
        await page.add_init_script("if(!localStorage.getItem('wc3-launch-settings'))localStorage.setItem('wc3-launch-settings',JSON.stringify({version:3,fullscreen:false}))")
        await page.goto(base)
        await wait_for(page, '!document.getElementById("launch").disabled')
        assert await page.locator('#pane-play').is_visible()
        assert await page.locator('.side').count() == 0
        assert await page.locator('[data-tab]').count() == 7
        await page.locator('#tab-game').click()
        assert await page.locator('input[name="aspect-ratio"]').evaluate_all('items=>items.map(i=>i.value)') == ['16:9','16:10','4:3']
        assert await page.locator('input[name="aspect-ratio"]:checked').input_value() == '16:9'
        await page.locator('input[name="aspect-ratio"][value="16:10"]').check()
        assert await page.locator('#resolution').input_value() == '1600x1000'
        assert await page.locator('#resolution option').evaluate_all('items=>items.every(o=>{const [w,h]=o.value.split("x").map(Number);return w*10===h*16;})')
        await page.locator('#resolution').select_option('1920x1200')
        await page.reload()
        await wait_for(page, '!document.getElementById("launch").disabled')
        await page.locator('#tab-game').click()
        assert await page.locator('input[name="aspect-ratio"]:checked').input_value() == '16:10'
        assert await page.locator('#resolution').input_value() == '1920x1200'
        await page.locator('input[name="aspect-ratio"][value="4:3"]').check()
        await page.locator('#resolution').select_option('800x600')
        await page.locator('input[name="aspect-ratio"][value="16:10"]').check()
        assert await page.locator('#resolution').input_value() == '1920x1200'
        await page.locator('#reset-settings').click()
        assert await page.locator('input[name="aspect-ratio"]:checked').input_value() == '16:9'
        # An existing v3 profile has no 16:10 slot; initialize it without losing its settings.
        await page.evaluate("localStorage.setItem('wc3-launch-settings',JSON.stringify({version:3,aspectRatio:'4:3',resolution:'1024x768',fullscreen:false,aspectResolutions:{'4:3':'1024x768','16:9':'1920x1080'}}))")
        await page.reload()
        await wait_for(page, '!document.getElementById("launch").disabled')
        await page.locator('#tab-game').click()
        assert await page.locator('#resolution').input_value() == '1024x768'
        await page.locator('input[name="aspect-ratio"][value="16:10"]').check()
        assert await page.locator('#resolution').input_value() == '1600x1000'
        for language in ['ru','en']:
            await page.locator('#language').select_option(language)
            assert await page.locator('#primary-tabs').get_attribute('aria-label') == ('Разделы сайта' if language=='ru' else 'Site sections')
            assert await page.locator('#tab-game').inner_text() == ('Настройки' if language=='ru' else 'Settings')
            for tab in ['play','saves','maps','online','game','controls','about']:
                await page.locator(f'#tab-{tab}').click()
                assert await page.locator(f'#pane-{tab}').is_visible()
                assert await page.locator('.content > [role=tabpanel]:visible').count() == 1
                if tab == 'maps':
                    headings = await page.locator('#pane-maps section h2 [data-i18n]').all_text_contents()
                    assert headings == (['Загруженные карты', 'Загруженные кампании'] if language == 'ru'
                                        else ['Uploaded maps', 'Uploaded campaigns'])
                    assert await page.locator('#import-campaigns').get_attribute('accept') == '.w3n'
            await page.locator('#info-tab-credits').click()
            assert await page.locator('#info-pane-credits').is_visible()
            assert await page.locator('#tab-about').get_attribute('aria-selected') == 'true'
            await page.locator('#info-tab-credits').press('Home')
            assert await page.locator('#info-pane-about').is_visible()
            await page.locator('#tab-about').press('Home')
            assert await page.locator('#pane-play').is_visible()
            location=page.url
            await page.locator('#agreement-open').click()
            assert await page.locator('#user-agreement').is_visible()
            await page.locator('#agreement-close').click()
            assert page.url==location and await page.locator('#launch').is_enabled()
            await page.locator('#changelog-open').click()
            heading = ' '.join((await page.locator('#changelog .changelog-release').first.inner_text()).split())
            assert heading == ('Версия' if language=='ru' else 'Version')+' 0.1.5 10.12.2026', heading
            await page.keyboard.press('Escape')
            assert await page.locator('#changelog').is_hidden()
            await page.evaluate('document.activeElement.blur()')
            assert await page.locator('#changelog ul').first.locator('li').count() == 2
            await page.screenshot(path=str(OUTPUT/f'{browser.browser_type.name}-play-{language}.png'),full_page=True)
            await page.locator('#tab-about').click()
            await page.screenshot(path=str(OUTPUT/f'{browser.browser_type.name}-about-{language}.png'),full_page=True)
        for width in [1024,820,768,390,320]:
            await page.set_viewport_size({'width':width,'height':844})
            for tab in ['play','maps','game','about']:
                await page.locator(f'#tab-{tab}').click()
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth'), (width,tab)
                bounds=await page.locator(f'#tab-{tab}').bounding_box()
                assert bounds['x']>=0 and bounds['x']+bounds['width']<=width+1, (width,tab,bounds)
            if width in [390,320]:
                await page.locator('#tab-play').click()
                await page.screenshot(path=str(OUTPUT/f'{browser.browser_type.name}-play-{width}.png'),full_page=True)
        await page.set_viewport_size({'width':1440,'height':1000})
        await page.locator('#tab-game').click()
        await page.evaluate('document.activeElement.blur()')
        await page.locator('body').press('Enter')
        await wait_for(page, 'document.body.dataset.phase === "running"')
        await page.locator('#stop-diagnostic').click()
        await wait_for(page, '!document.getElementById("launch").disabled')
        assert await page.locator('#pane-play').is_visible()
        await page.evaluate('window.navigationFail=true')
        await page.locator('#launch').click()
        await wait_for(page, 'document.body.dataset.phase === "error"')
        assert await page.locator('#pane-play').is_visible()
        assert 'Navigation startup failure' in await page.locator('#launch-message').inner_text()
        await page.locator('#tab-about').click()
        assert await page.locator('#info-pane-about').is_visible(), 'An error must not lock navigation'
        assert not errors, errors
        print(browser.browser_type.name, 'navigation, bilingual changelog, mobile, Enter launch and error recovery passed',flush=True)
    finally:
        await context.close()


async def main():
    OUTPUT.mkdir(parents=True,exist_ok=True)
    async with async_playwright() as playwright:
        for engine in ['chromium','webkit']:
            with tempfile.TemporaryDirectory() as temp:
                root=Path(temp)
                runner=web.AppRunner(create_app(activity_dir=root/'activity',issues_dir=root/'issues',admin_password_hash=''))
                await runner.setup()
                try:
                    await web.TCPSite(runner,'127.0.0.1',0).start()
                    browser=await getattr(playwright,engine).launch()
                    try:
                        await check_navigation(browser,f'http://127.0.0.1:{runner.addresses[0][1]}')
                    finally:
                        await browser.close()
                finally:
                    await runner.cleanup()


if __name__ == '__main__':
    asyncio.run(main())
