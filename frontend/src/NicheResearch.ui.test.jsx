import React from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

import NicheResearch from './NicheResearch'


const opportunity = {
  id: 'op-1', label: 'Du lịch Nhật Bản', userLabel: '', contentFormat: 'long',
  groupingSource: 'category', sampleChannelCount: 4, sampleVideoCount: 18,
  score: null, confidence: null, trend: '', shortlisted: false,
  breakdown: { rawEvidence: { totalViews: 250000, medianViews: 1200 } },
}

function scanFixture(overrides = {}) {
  return {
    id: 'scan-1', mode: 'discover', regionCode: 'JP', languageCode: 'ko',
    analyticsMode: 'basic', status: 'completed', stage: 'completed', progress: 100,
    formats: ['long'], completionKind: 'complete', failedStage: '',
    quotaSpent: 7, quotaReserved: 0, retryable: false, warningCount: 1,
    warnings: [{ source: 'mostPopular', sourceKey: 'category:여행/이벤트', status: 'unavailable', httpStatus: 404, reason: 'http_404', attempts: 1 }],
    sourceStatus: { youtubeData: 'partial', formatVerification: 'complete', aiLabels: 'disabled_basic_mode' },
    callLedger: { verification: { channelsPlanned: 4, channelsProcessed: 4, candidateVideos: 20, verifiedVideos: 18, unknownVideos: 2, lastHeartbeatAt: '2026-12-02T10:14:18Z' } },
    opportunities: [opportunity], createdAt: '2026-12-02T10:14:18Z', ...overrides,
  }
}

function mockApi(scan) {
  global.fetch = vi.fn(async (input, init = {}) => {
    const url = new URL(String(input))
    let payload = {}
    if (url.pathname.endsWith('/youtube-comments/channels')) payload = { channels: [{ id: 37, title: 'JP Channel' }] }
    else if (url.pathname.endsWith('/prompts')) payload = { active_version: 'v1', versions: { v1: {} } }
    else if (url.pathname.endsWith('/niche-research/v2/scans')) payload = init.method === 'POST' ? { ...scan, status: 'queued', stage: 'preflight', progress: 0, opportunities: [] } : { scans: [{ ...scan, opportunities: undefined, warnings: undefined }] }
    else if (url.pathname.endsWith(`/niche-research/v2/scans/${scan.id}`)) payload = scan
    else if (url.pathname.endsWith('/niche-research/v2/settings')) payload = { analyticsApproved: false, defaultRegionCode: 'VN', defaultLanguageCode: 'vi', defaultMarketTimezone: 'Asia/Ho_Chi_Minh' }
    else if (url.pathname.endsWith('/niche-research/v2/score-catalog')) payload = { formulaVersion: 'niche-opportunity-v1', thresholds: {} }
    else if (url.pathname.endsWith('/niche-research/v2/watchlists')) payload = { watchlists: [] }
    else if (url.pathname.endsWith('/niche-research/v2/capabilities')) payload = {
      oauth: { status: 'complete' }, proxy: { status: 'complete' }, gpm: { status: 'complete' }, youtubeData: { status: 'complete' },
      quota: { usedUnits: 7, reservedUnits: 0, remainingUnits: 1993, dailyLimit: 2000, reservationEstimates: { discover: 880, validate: 380, seedByCount: { 1: 380 } } },
    }
    return { ok: true, status: 200, json: async () => payload }
  })
}

async function openHistory() {
  render(<NicheResearch />)
  const historyButton = await screen.findByRole('button', { name: /discover · JP\/ko/i })
  fireEvent.click(historyButton)
  await waitFor(() => expect(screen.getAllByText('Du lịch Nhật Bản').length).toBeGreaterThan(0))
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('Niche Research hardening UI', () => {
  test('shows partial source diagnostics and only raw evidence in Basic mode', async () => {
    const scan = scanFixture()
    mockApi(scan)
    const timeoutSpy = vi.spyOn(window, 'setTimeout')
    await openHistory()

    expect(screen.getByText(/1 nguồn không khả dụng/)).toBeTruthy()
    expect(screen.getAllByText('250.000 views').length).toBeGreaterThan(0)
    expect(screen.getAllByText(/1.200 median/).length).toBeGreaterThan(0)
    expect(screen.queryByText(/% confidence/)).toBeNull()
    expect(screen.queryByText('niche-opportunity-v1')).toBeNull()
    expect(screen.getByText(/aiLabels: Tắt trong Basic/)).toBeTruthy()
    expect(timeoutSpy.mock.calls.some(([, delay]) => delay === 4000)).toBe(false)
    expect(global.fetch.mock.calls.some(([input]) => String(input).endsWith('/niche-research/sessions'))).toBe(false)
  })

  test('labels a failed in-place action as Retry scan', async () => {
    const scan = scanFixture({
      status: 'failed', stage: 'failed', progress: 15, retryable: true,
      warningCount: 0, warnings: [], opportunities: [], error: 'Nguồn upstream không khả dụng.',
      sourceStatus: { youtubeData: 'failed', formatVerification: 'not_run', aiLabels: 'disabled_basic_mode' },
    })
    mockApi(scan)
    render(<NicheResearch />)
    fireEvent.click(await screen.findByRole('button', { name: /discover · JP\/ko/i }))

    expect(await screen.findByRole('button', { name: 'Retry scan' })).toBeTruthy()
    expect(screen.getByText(/formatVerification: Chưa chạy/)).toBeTruthy()
    expect(screen.queryByText(/0% confidence/)).toBeNull()
  })

  test('does not offer Retry for a non-retryable configuration failure', async () => {
    const scan = scanFixture({
      status: 'failed', stage: 'failed', failedStage: 'preflight', progress: 5,
      failureCode: 'proxy_isolation_failed', retryable: false,
      warningCount: 0, warnings: [], opportunities: [], error: 'Proxy isolation failed.',
      sourceStatus: { youtubeData: 'not_run', formatVerification: 'not_run', aiLabels: 'disabled_basic_mode' },
    })
    mockApi(scan)
    render(<NicheResearch />)
    fireEvent.click(await screen.findByRole('button', { name: /discover · JP\/ko/i }))

    expect(await screen.findByRole('button', { name: 'Sửa preflight' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Retry scan' })).toBeNull()
    expect(screen.getByText(/Stage gây lỗi:/)).toBeTruthy()
  })

  test('requires one format and sends a single-format Discover payload', async () => {
    const scan = scanFixture({ warningCount: 0, warnings: [] })
    mockApi(scan)
    render(<NicheResearch />)

    const run = await screen.findByRole('button', { name: 'Discover opportunities' })
    const longRadio = screen.getByRole('radio', { name: 'Long-form' })
    const shortsRadio = screen.getByRole('radio', { name: 'Shorts' })
    expect(longRadio.checked).toBe(false)
    expect(shortsRadio.checked).toBe(false)
    expect(run.disabled).toBe(true)

    fireEvent.click(longRadio)
    await waitFor(() => expect(run.disabled).toBe(false))
    fireEvent.click(run)
    await waitFor(() => {
      const requestCall = global.fetch.mock.calls.find(([input, init]) => String(input).endsWith('/niche-research/v2/scans') && init?.method === 'POST')
      expect(requestCall).toBeTruthy()
      expect(JSON.parse(requestCall[1].body).formats).toEqual(['long'])
    })
  })

  test('requires one format and sends a single-format Validate payload', async () => {
    const scan = scanFixture({ mode: 'validate', warningCount: 0, warnings: [] })
    mockApi(scan)
    render(<NicheResearch />)
    fireEvent.click(await screen.findByRole('button', { name: 'Validate' }))

    const validate = screen.getByRole('button', { name: 'Validate with evidence' })
    expect(validate.disabled).toBe(true)
    fireEvent.change(screen.getByPlaceholderText(/Lịch sử La Mã/), { target: { value: 'Tokyo travel' } })
    fireEvent.click(screen.getByRole('radio', { name: 'Shorts' }))
    await waitFor(() => expect(validate.disabled).toBe(false))
    fireEvent.click(validate)

    await waitFor(() => {
      const requestCall = global.fetch.mock.calls.find(([input, init]) => String(input).endsWith('/niche-research/v2/scans') && init?.method === 'POST')
      expect(requestCall).toBeTruthy()
      const payload = JSON.parse(requestCall[1].body)
      expect(payload.mode).toBe('validate')
      expect(payload.seeds).toEqual(['Tokyo travel'])
      expect(payload.formats).toEqual(['shorts'])
    })
  })

  test('shows format and live verification progress for a running scan', async () => {
    const scan = scanFixture({
      status: 'running', stage: 'format_verification', progress: 58,
      warningCount: 0, warnings: [], opportunities: [],
      callLedger: { verification: {
        channelsPlanned: 10, channelsProcessed: 3, candidateVideos: 14,
        verifiedVideos: 8, unknownVideos: 6, currentPhase: 'watch_page',
        lastHeartbeatAt: '2026-12-02T10:14:18Z',
      } },
    })
    mockApi(scan)
    render(<NicheResearch />)
    fireEvent.click(await screen.findByRole('button', { name: /discover · JP\/ko/i }))

    expect((await screen.findAllByText('Long-form')).length).toBeGreaterThan(0)
    expect(screen.getByText('3 / 10 channels')).toBeTruthy()
    expect(screen.getByText(/8 verified · 14 candidates · 6 unknown/)).toBeTruthy()
    expect(screen.getByText('Bước: watch_page')).toBeTruthy()
  })

  test('shows partial completion separately from a complete empty scan', async () => {
    const scan = scanFixture({
      completionKind: 'partial', warningCount: 1, opportunities: [],
    })
    mockApi(scan)
    render(<NicheResearch />)
    fireEvent.click(await screen.findByRole('button', { name: /discover · JP\/ko/i }))

    expect(await screen.findByText('SCAN HOÀN TẤT MỘT PHẦN')).toBeTruthy()
    expect(screen.getByText(/hoàn tất với evidence hiện có/)).toBeTruthy()
    expect(screen.getByText(/hoàn tất một phần nhưng evidence còn lại chưa đủ/)).toBeTruthy()
  })
})
