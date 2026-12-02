import assert from 'node:assert/strict'
import test from 'node:test'
import { readDemoLoginLink } from '../../src/modules/identity/model/demoLoginLink.js'

/** 用浏览器 URL 语义验证地址清理和刷新。 */
function openLink(url) {
  const browser = {
    location: new URL(url),
    history: { replaceState(_state, _title, path) { browser.location = new URL(path, browser.location) } }
  }
  const prefill = readDemoLoginLink(browser)
  return { prefill, url: browser.location.href, refreshed: readDemoLoginLink(browser) }
}

test('HTTP 和 HTTPS 预填任意账号，清理地址且刷新不恢复密码', () => {
  for (const scheme of ['http', 'https']) {
    const origin = scheme + '://demo.example'
    const hash = new URLSearchParams({ account: 'guest', password: '+#& 密码' })
    assert.deepEqual(openLink(origin + '/auth/local-link#' + hash), {
      prefill: { loginId: 'guest', password: '+#& 密码' },
      url: origin + '/login', refreshed: null
    })
  }
})

test('可单独提供账号或密码，忽略其他参数，普通页面保持原地址', () => {
  const entry = 'http://demo.example/auth/local-link#'
  assert.deepEqual(openLink(entry + 'account=demo&other=value').prefill,
    { loginId: 'demo', password: '' })
  assert.deepEqual(openLink(entry + 'password=fixture').prefill,
    { loginId: '', password: 'fixture' })
  assert.equal(openLink(entry).prefill, null)
  const url = 'http://demo.example/login#ordinary'
  assert.deepEqual(openLink(url), { prefill: null, url, refreshed: null })
})
