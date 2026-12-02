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
    quotaSpent: 7, quotaReserved: 0, retryable: false, warningCount: 1,
    warnings: [{ source: 'mostPopular', sourceKey: 'category:여행/이벤트', status: 'unavailable', httpStatus: 404, reason: 'http_404', attempts: 1 }],
    sourceStatus: { youtubeData: 'partial', formatVerification: 'complete', aiLabels: 'disabled_basic_mode' },
    opportunities: [opportunity], createdAt: '2026-12-02T10:14:18Z', ...overrides,
  }
}

function mockApi(scan) {
  global.fetch = vi.fn(async input => {
    const url = new URL(String(input))
    let payload = {}
    if (url.pathname.endsWith('/youtube-comments/channels')) payload = { channels: [{ id: 37, title: 'JP Channel' }] }
    else if (url.pathname.endsWith('/prompts')) payload = { active_version: 'v1', versions: { v1: {} } }
    else if (url.pathname.endsWith('/niche-research/v2/scans')) payload = { scans: [{ ...scan, opportunities: undefined, warnings: undefined }] }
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
  await screen.findByText('TRẠNG THÁI SCAN')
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
    const intervalSpy = vi.spyOn(window, 'setInterval')
    await openHistory()

    expect(screen.getByText(/1 nguồn không khả dụng/)).toBeTruthy()
    expect(screen.getAllByText('250.000 views').length).toBeGreaterThan(0)
    expect(screen.getAllByText(/1.200 median/).length).toBeGreaterThan(0)
    expect(screen.queryByText(/% confidence/)).toBeNull()
    expect(screen.queryByText('niche-opportunity-v1')).toBeNull()
    expect(screen.getByText(/aiLabels: Tắt trong Basic/)).toBeTruthy()
    expect(intervalSpy.mock.calls.some(([, delay]) => delay === 2500)).toBe(false)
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
})
