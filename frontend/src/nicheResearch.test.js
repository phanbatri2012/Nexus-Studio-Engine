import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'


test('wires Niche Research into the primary app route', async () => {
  const appSource = await readFile(new URL('./App.jsx', import.meta.url), 'utf8')
  const routerSource = await readFile(new URL('./router.js', import.meta.url), 'utf8')

  assert.match(appSource, /import NicheResearch from ['"]\.\/NicheResearch['"]/)
  assert.match(appSource, /activeView === ['"]nicheResearch['"]/)
  assert.match(appSource, /<NicheResearch\s*\/>/)
  assert.match(routerSource, /canonicalPath:\s*['"]\/niche-research['"]/)
})


test('implements the four evidence-first v2 workflows', async () => {
  const source = await readFile(new URL('./NicheResearch.jsx', import.meta.url), 'utf8')

  assert.match(source, /const V2 = ['"]\/niche-research\/v2['"]/)
  assert.match(source, />Discover</)
  assert.match(source, />Opportunities</)
  assert.match(source, />Validate</)
  assert.match(source, />Watchlist/)
  assert.match(source, /MarketSelect/)
  assert.match(source, /findMarketByTimezone/)
  assert.match(source, /mode === ['"]discover['"]/)
  assert.match(source, /seedList\.length/)
  assert.match(source, /validateSeed/)
  assert.match(source, /publishedWithinDays/)
  assert.match(source, /newChannelMaxAgeDays/)
  assert.match(source, /smallChannelMaxSubscribers/)
})


test('locks scans behind isolation, quota, and explicit audit approval', async () => {
  const source = await readFile(new URL('./NicheResearch.jsx', import.meta.url), 'utf8')

  assert.match(source, /['"]oauth['"], ['"]proxy['"], ['"]gpm['"], ['"]youtubeData['"]/)
  assert.match(source, /preflightReady && quotaReady/)
  assert.match(source, /quota\?\.reservationEstimates/)
  assert.doesNotMatch(source, /estimatedSearchCalls \* 100 \+ 80/)
  assert.match(source, /I_HAVE_YOUTUBE_AUDIT_APPROVAL/)
  assert.match(source, /purgeDerived:\s*!approved/)
  assert.match(source, /Basic mode đang bật/)
  assert.match(source, /YouTube Derived Metrics Policy/)
})


test('keeps comparison, watchlist, and Radar handoff bounded and manual', async () => {
  const source = await readFile(new URL('./NicheResearch.jsx', import.meta.url), 'utf8')

  assert.match(source, /current\.length >= 3/)
  assert.match(source, /Chỉ so sánh các opportunity cùng format/)
  assert.match(source, /Update now/)
  assert.match(source, /Không có scheduler tự động/)
  assert.match(source, /current\.channels\.length >= 5/)
  assert.match(source, /paused \+ monitor_only/)
  assert.match(source, /channelIds:/)
  assert.match(source, /scanAction\(['"]cancel['"]\)/)
  assert.match(source, /scanAction\(['"]resume['"]\)/)
})


test('keeps scan polling timed, bounded, and terminal-aware', async () => {
  const source = await readFile(new URL('./NicheResearch.jsx', import.meta.url), 'utf8')

  assert.match(source, /new AbortController\(\)/)
  assert.match(source, /controller\.abort\(\), 10000/)
  assert.match(source, /attempts >= 210/)
  assert.match(source, /failures >= 3/)
  assert.match(source, /ACTIVE_STATUSES\.has\(value\.status\)/)
  assert.match(source, /setTimeout\(poll, 4000\)/)
  assert.match(source, /Refresh/)
})
