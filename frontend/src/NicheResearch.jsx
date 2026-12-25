import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import MarketSelect from './MarketSelect'
import { findMarketByTimezone } from './marketConstants'
import './NicheResearch.css'

const API = 'http://127.0.0.1:8080/api'
const V2 = '/niche-research/v2'
const ACTIVE_STATUSES = new Set(['queued', 'running', 'cancelling'])
const APPROVAL_CONFIRMATION = 'I_HAVE_YOUTUBE_AUDIT_APPROVAL'

async function request(path, options = {}) {
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), 10000)
  try {
    const response = await fetch(`${API}${path}`, { ...options, signal: controller.signal })
    const payload = await response.json().catch(() => ({}))
    if (!response.ok) {
      const value = new Error(typeof payload.detail === 'string' ? payload.detail : payload.error || `HTTP ${response.status}`)
      value.code = payload.code || `http_${response.status}`
      value.retryable = Boolean(payload.retryable)
      value.stage = payload.stage || ''
      throw value
    }
    return payload
  } catch (value) {
    if (value?.name === 'AbortError') throw new Error('Request quá 10 giây; hãy kiểm tra kết nối rồi thử lại.')
    throw value
  } finally {
    window.clearTimeout(timer)
  }
}

const jsonOptions = (body, method = 'POST') => ({
  method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
})

const formatText = value => value === 'shorts' ? 'Shorts' : value === 'long' ? 'Long-form' : 'Chưa xác định'
const statusText = value => ({
  complete: 'Sẵn sàng', unavailable: 'Không khả dụng', pending: 'Chờ kiểm tra',
  partial: 'Một phần', basic: 'Basic', deterministic_fallback: 'Nhãn deterministic',
  disabled_basic_mode: 'Tắt trong Basic', not_run: 'Chưa chạy', failed: 'Thất bại',
  cancelled: 'Đã hủy', unknown: 'Chưa xác định', running: 'Đang chạy',
  completed: 'Hoàn tất', queued: 'Đang chờ', cancelling: 'Đang hủy', paused: 'Tạm dừng',
})[value] || value || '—'
const stageText = value => ({
  preflight: 'Kiểm tra điều kiện', source_discovery: 'Thu thập nguồn',
  format_verification: 'Xác minh format', analysis: 'Phân tích evidence',
  completed: 'Hoàn tất', failed: 'Thất bại', cancelled: 'Đã hủy',
  cancelling: 'Đang hủy', paused: 'Tạm dừng', resume: 'Chuẩn bị chạy lại',
})[value] || value || '—'
const scoreText = value => value == null ? 'Ẩn score' : Number(value).toFixed(1)
const numberText = value => Number(value || 0).toLocaleString('vi-VN')
function dateText(value) {
  if (!value) return '—'
  const parsed = new Date(value)
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString('vi-VN')
}
function TabButton({ active, children, onClick }) {
  return <button className={active ? 'active' : ''} onClick={onClick}>{children}</button>
}
function FormatPicker({ value, onChange }) {
  return <fieldset className="format-fieldset"><legend>Chọn đúng một format</legend>{['long', 'shorts'].map(option => <label key={option}><input type="radio" name="niche-content-format" value={option} checked={value === option} onChange={() => onChange(option)} /> {formatText(option)}</label>)}</fieldset>
}

export default function NicheResearch() {
  const [tab, setTab] = useState('discover')
  const [channels, setChannels] = useState([])
  const [prompts, setPrompts] = useState({ active_version: '', versions: {} })
  const [scans, setScans] = useState([])
  const [watchlists, setWatchlists] = useState([])
  const [settings, setSettings] = useState(null)
  const [catalog, setCatalog] = useState(null)
  const [capabilities, setCapabilities] = useState(null)
  const [scan, setScan] = useState(null)
  const [selected, setSelected] = useState(null)
  const [compareIds, setCompareIds] = useState([])
  const [channelId, setChannelId] = useState('')
  const [mode, setMode] = useState('discover')
  const [seedsText, setSeedsText] = useState('')
  const [validateSeed, setValidateSeed] = useState('')
  const [marketTimezone, setMarketTimezone] = useState('')
  const [languageCode, setLanguageCode] = useState('')
  const [format, setFormat] = useState('')
  const [publishedWithinDays, setPublishedWithinDays] = useState(120)
  const [newChannelMaxAgeDays, setNewChannelMaxAgeDays] = useState(365)
  const [smallChannelMaxSubscribers, setSmallChannelMaxSubscribers] = useState(100000)
  const [auditReference, setAuditReference] = useState('')
  const [approvalChecked, setApprovalChecked] = useState(false)
  const [filterFormat, setFilterFormat] = useState('all')
  const [filterText, setFilterText] = useState('')
  const [shortlistOnly, setShortlistOnly] = useState(false)
  const [handoff, setHandoff] = useState(null)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [pollMessage, setPollMessage] = useState('')
  const [pollStopped, setPollStopped] = useState(false)
  const [pollGeneration, setPollGeneration] = useState(0)
  const pollState = useRef({ attempts: 0, failures: 0 })

  const loadBase = useCallback(async () => {
    const [channelData, promptData, scanData, settingData, scoreData, watchData] = await Promise.all([
      request('/youtube-comments/channels'), request('/prompts'), request(`${V2}/scans`),
      request(`${V2}/settings`), request(`${V2}/score-catalog`), request(`${V2}/watchlists`),
    ])
    const channelItems = channelData.channels || channelData.items || channelData || []
    setChannels(channelItems); setPrompts(promptData); setScans(scanData.scans || [])
    setSettings(settingData); setCatalog(scoreData); setWatchlists(watchData.watchlists || [])
    setChannelId(current => current || String(channelItems[0]?.id || ''))
    setMarketTimezone(current => current || settingData.defaultMarketTimezone || 'Asia/Ho_Chi_Minh')
    setLanguageCode(current => current || settingData.defaultLanguageCode || 'vi')
    setAuditReference(current => current || settingData.auditReference || '')
  }, [])

  useEffect(() => { loadBase().catch(value => setError(value.message)) }, [loadBase])
  useEffect(() => {
    if (!channelId) { setCapabilities(null); return }
    request(`${V2}/capabilities?channelId=${encodeURIComponent(channelId)}`)
      .then(setCapabilities).catch(value => { setCapabilities(null); setError(value.message) })
  }, [channelId])

  const loadScan = useCallback(async scanId => {
    const value = await request(`${V2}/scans/${scanId}`)
    setScan(value)
    setScans(current => [value, ...current.filter(item => item.id !== value.id)])
    if (value.opportunities?.length) setSelected(current => value.opportunities.find(item => item.id === current?.id) || value.opportunities[0])
    return value
  }, [])

  useEffect(() => {
    if (!scan?.id || !ACTIVE_STATUSES.has(scan.status)) return undefined
    let disposed = false
    let timer = 0
    pollState.current = { attempts: 0, failures: 0 }
    setPollMessage('')
    setPollStopped(false)
    const poll = async () => {
      if (disposed) return
      if (pollState.current.attempts >= 210) {
        setPollMessage('Đã dừng theo dõi sau 210 lần. Bấm Refresh để kiểm tra lại.')
        setPollStopped(true)
        return
      }
      pollState.current.attempts += 1
      try {
        const value = await loadScan(scan.id)
        pollState.current.failures = 0
        setPollMessage('')
        if (!ACTIVE_STATUSES.has(value.status)) return
      } catch (value) {
        pollState.current.failures += 1
        setPollMessage(`Không cập nhật được scan: ${value.message}`)
        if (pollState.current.failures >= 3) {
          setPollStopped(true)
          return
        }
      }
      timer = window.setTimeout(poll, 4000)
    }
    timer = window.setTimeout(poll, 4000)
    return () => { disposed = true; window.clearTimeout(timer) }
  }, [loadScan, pollGeneration, scan?.id, scan?.status])

  const market = useMemo(() => findMarketByTimezone(marketTimezone), [marketTimezone])
  const regionCode = String(market.id === 'custom' ? settings?.defaultRegionCode || 'VN' : market.id).toUpperCase()
  const preflightReady = Boolean(channelId && ['oauth', 'proxy', 'gpm', 'youtubeData'].every(key => capabilities?.[key]?.status === 'complete'))
  const seedList = useMemo(() => seedsText.split('\n').map(value => value.trim()).filter(Boolean).slice(0, 5), [seedsText])
  const estimates = capabilities?.quota?.reservationEstimates || {}
  const estimatedUnits = mode === 'discover'
    ? Number(estimates.discover || 0)
    : Number(estimates.seedByCount?.[String(Math.max(1, seedList.length))] || 0)
  const validateEstimatedUnits = Number(estimates.validate || 0)
  const quotaReady = Number(capabilities?.quota?.remainingUnits || 0) >= estimatedUnits
  const validateQuotaReady = Number(capabilities?.quota?.remainingUnits || 0) >= validateEstimatedUnits
  const canRun = preflightReady && quotaReady && Boolean(format) && (mode === 'discover' || seedList.length > 0)
  const canValidate = preflightReady && validateQuotaReady && Boolean(format) && validateSeed.trim().length > 0

  const createScan = async (requestedMode, requestedSeeds) => {
    setBusy('scan'); setError(''); setNotice('')
    try {
      const value = await request(`${V2}/scans`, jsonOptions({
        channelId: Number(channelId), mode: requestedMode, seeds: requestedSeeds, regionCode,
        languageCode, marketTimezone, formats: [format], publishedWithinDays, newChannelMaxAgeDays,
        smallChannelMaxSubscribers,
      }))
      setScan(value); setSelected(null); setCompareIds([])
      setScans(current => [value, ...current.filter(item => item.id !== value.id)])
      setTab('opportunities')
      setNotice('Đã khởi chạy scan theo thao tác của bạn. Nexus sẽ không tự chạy lại khi khởi động.')
    } catch (value) { setError(value.message) } finally { setBusy('') }
  }

  const scanAction = async action => {
    if (!scan?.id) return
    setBusy(action); setError('')
    try {
      const value = await request(`${V2}/scans/${scan.id}/${action}`, { method: 'POST' })
      setScan(value); setScans(current => [value, ...current.filter(item => item.id !== value.id)])
    }
    catch (value) { setError(value.message) } finally { setBusy('') }
  }

  const refreshCurrentScan = async () => {
    if (!scan?.id) return
    setBusy('refresh'); setError('')
    try {
      await loadScan(scan.id)
      setPollMessage('')
      setPollStopped(false)
      setPollGeneration(value => value + 1)
    } catch (value) {
      setPollMessage(`Không cập nhật được scan: ${value.message}`)
      setPollStopped(true)
    } finally { setBusy('') }
  }

  const saveApproval = async approved => {
    if (!approved && !window.confirm('Tắt approval sẽ xóa score/trend/summary đã dẫn xuất. Notes và watchlist vẫn được giữ.')) return
    setBusy('approval'); setError('')
    try {
      const value = await request(`${V2}/settings`, jsonOptions({
        analyticsApproved: approved, auditReference: approved ? auditReference : '',
        confirmationText: approved && approvalChecked ? APPROVAL_CONFIRMATION : '', purgeDerived: !approved,
        defaultRegionCode: regionCode, defaultLanguageCode: languageCode, defaultMarketTimezone: marketTimezone,
      }, 'PATCH'))
      setSettings(value); setApprovalChecked(false)
      setNotice(approved ? 'Đã mở Approved analytics cho các scan mới.' : 'Đã trở về Basic mode và xóa derived metrics.')
      if (channelId) setCapabilities(await request(`${V2}/capabilities?channelId=${encodeURIComponent(channelId)}`))
    } catch (value) { setError(value.message) } finally { setBusy('') }
  }

  const loadOpportunity = async item => {
    setSelected(item)
    try { setSelected(await request(`${V2}/opportunities/${item.id}`)) }
    catch (value) { setError(value.message) }
  }

  const patchOpportunity = async (item, changes) => {
    setBusy(`opportunity-${item.id}`)
    try {
      const updated = await request(`${V2}/opportunities/${item.id}`, jsonOptions(changes, 'PATCH'))
      setScan(current => ({ ...current, opportunities: (current?.opportunities || []).map(value => value.id === updated.id ? { ...value, ...updated } : value) }))
      setSelected(current => current?.id === updated.id ? updated : current)
    } catch (value) { setError(value.message) } finally { setBusy('') }
  }

  const toggleCompare = item => {
    setCompareIds(current => {
      if (current.includes(item.id)) return current.filter(id => id !== item.id)
      const currentItems = current.map(id => scan?.opportunities?.find(value => value.id === id)).filter(Boolean)
      if (currentItems.some(value => value.contentFormat !== item.contentFormat)) { setError('Chỉ so sánh các opportunity cùng format.'); return current }
      if (current.length >= 3) { setError('Chỉ so sánh tối đa 3 opportunity.'); return current }
      return [...current, item.id]
    })
  }

  const addWatchlist = async item => {
    setBusy('watchlist-add')
    try {
      await request(`${V2}/watchlists`, jsonOptions({ opportunityId: item.id }))
      const data = await request(`${V2}/watchlists`); setWatchlists(data.watchlists || [])
      setNotice('Đã thêm opportunity vào Watchlist. Watchlist chỉ cập nhật khi bạn bấm Update now.')
    } catch (value) { setError(value.message) } finally { setBusy('') }
  }

  const updateWatchlistNow = async item => {
    setBusy(`watch-${item.id}`)
    try {
      setScan(await request(`${V2}/watchlists/${item.id}/refresh`, jsonOptions({ channelId: Number(channelId) })))
      setTab('opportunities'); setNotice('Đã khởi chạy một Validate scan mới cho Watchlist này.'); await loadBase()
    } catch (value) { setError(value.message) } finally { setBusy('') }
  }
  const removeWatchlist = async item => {
    setBusy(`watch-${item.id}`)
    try { await request(`${V2}/watchlists/${item.id}`, { method: 'DELETE' }); setWatchlists(current => current.filter(value => value.id !== item.id)) }
    catch (value) { setError(value.message) } finally { setBusy('') }
  }

  const evidenceChannels = useMemo(() => {
    const result = new Map()
    for (const item of handoff?.opportunity?.evidence || []) if (item.channelId && !result.has(item.channelId)) result.set(item.channelId, { id: item.channelId, title: item.payload?.channelTitle || item.title || item.channelId })
    return [...result.values()]
  }, [handoff])

  const openHandoff = async item => {
    const detail = item.evidence ? item : await request(`${V2}/opportunities/${item.id}`)
    setHandoff({ opportunity: detail, channels: [], targetChannelId: String(channels[0]?.id || ''), promptVersion: prompts.active_version || Object.keys(prompts.versions || {})[0] || '' })
  }
  const submitHandoff = async () => {
    if (!handoff?.channels?.length) return
    setBusy('handoff')
    try {
      const result = await request(`${V2}/opportunities/${handoff.opportunity.id}/handoff`, jsonOptions({ channelIds: handoff.channels, targetYoutubeChannelId: Number(handoff.targetChannelId), promptVersion: handoff.promptVersion }))
      setNotice(`Handoff hoàn tất: tạo ${result.created?.length || 0}, đã tồn tại ${result.alreadyExists?.length || 0}. Rule luôn paused + monitor_only.`); setHandoff(null)
    } catch (value) { setError(value.message) } finally { setBusy('') }
  }

  const opportunities = useMemo(() => (scan?.opportunities || []).filter(item => {
    if (filterFormat !== 'all' && item.contentFormat !== filterFormat) return false
    if (shortlistOnly && !item.shortlisted) return false
    return `${item.userLabel || ''} ${item.label || ''}`.toLocaleLowerCase('vi').includes(filterText.trim().toLocaleLowerCase('vi'))
  }), [filterFormat, filterText, scan?.opportunities, shortlistOnly])
  const compared = compareIds.map(id => scan?.opportunities?.find(item => item.id === id)).filter(Boolean)
  const isBasicScan = scan ? scan.analyticsMode !== 'approved' : !settings?.analyticsApproved
  const verification = scan?.callLedger?.verification || {}
  const scanFormat = scan?.formats?.[0]
  const emptyOpportunityText = !scan
    ? ''
    : pollStopped
      ? 'Đã mất kết nối theo dõi. Bấm Refresh để lấy trạng thái mới nhất.'
      : ACTIVE_STATUSES.has(scan.status)
        ? scan.stage === 'format_verification'
          ? 'Đang xác minh đúng format; opportunity sẽ xuất hiện sau giai đoạn analysis.'
          : 'Đang thu thập evidence; opportunity sẽ xuất hiện sau giai đoạn analysis.'
        : scan.status === 'failed'
          ? `Scan thất bại tại ${stageText(scan.failedStage || scan.stage)}. Xem lỗi phía trên${scan.retryable ? ' rồi Retry scan.' : ' và sửa preflight/cấu hình trước khi chạy lại.'}`
          : scan.status === 'completed' && scan.completionKind === 'partial'
            ? 'Scan hoàn tất một phần nhưng evidence còn lại chưa đủ để tạo opportunity.'
            : scan.status === 'completed'
              ? 'Scan hoàn tất nhưng chưa đủ evidence để tạo opportunity.'
              : scan.status === 'cancelled'
                ? 'Scan đã hủy trước khi tạo opportunity.'
                : 'Chưa có opportunity.'

  return <div className="niche-research-v2">
    <header className="niche-hero-v2">
      <div><p className="eyebrow">Evidence-first YouTube intelligence</p><h1>Niche Research</h1><p>Tìm ngách từ winner thật, kiểm chứng bằng nhiều channel và luôn truy ngược được về evidence.</p></div>
      <div className={`analytics-badge ${settings?.analyticsApproved ? 'approved' : 'basic'}`}><strong>{settings?.analyticsApproved ? 'Approved analytics' : 'Basic mode'}</strong><span>{regionCode} · {languageCode} · manual only</span></div>
    </header>
    <nav className="niche-tabs" aria-label="Niche Research sections">
      <TabButton active={tab === 'discover'} onClick={() => setTab('discover')}>Discover</TabButton>
      <TabButton active={tab === 'opportunities'} onClick={() => setTab('opportunities')}>Opportunities</TabButton>
      <TabButton active={tab === 'validate'} onClick={() => setTab('validate')}>Validate</TabButton>
      <TabButton active={tab === 'watchlist'} onClick={() => setTab('watchlist')}>Watchlist <span>{watchlists.length}</span></TabButton>
    </nav>
    {error && <div className="niche-alert error">{error}<button onClick={() => setError('')}>×</button></div>}
    {notice && <div className="niche-alert notice">{notice}<button onClick={() => setNotice('')}>×</button></div>}
    {!settings?.analyticsApproved && <div className="basic-banner"><strong>Basic mode đang bật.</strong> Dữ liệu gốc vẫn hiển thị theo query/category; score, breakout, trend, custom cluster và AI label bị khóa theo YouTube policy.</div>}

    {tab === 'discover' && <div className="discover-layout">
      <section className="niche-panel scan-builder">
        <div className="section-heading"><div><p className="step">01</p><h2>Tạo discovery scan</h2></div><span>On-demand</span></div>
        <div className="segmented"><button className={mode === 'discover' ? 'active' : ''} onClick={() => setMode('discover')}>Auto winners-first</button><button className={mode === 'seed' ? 'active' : ''} onClick={() => setMode('seed')}>Keyword / channel seeds</button></div>
        <label>Kênh làm danh tính mạng<select value={channelId} onChange={event => setChannelId(event.target.value)}><option value="">Chọn kênh…</option>{channels.map(channel => <option key={channel.id} value={channel.id}>{channel.title || channel.channel_id}</option>)}</select></label>
        <MarketSelect value={marketTimezone} onChange={setMarketTimezone} label="Thị trường mục tiêu" />
        <div className="two-columns"><label>Ngôn ngữ<select value={languageCode} onChange={event => setLanguageCode(event.target.value)}><option value="vi">Tiếng Việt</option><option value="en">English</option><option value="es">Español</option><option value="pt">Português</option><option value="id">Bahasa Indonesia</option><option value="th">ไทย</option><option value="ja">日本語</option><option value="ko">한국어</option><option value="de">Deutsch</option><option value="fr">Français</option></select></label><label>Cửa sổ xuất bản<select value={publishedWithinDays} onChange={event => setPublishedWithinDays(Number(event.target.value))}><option value="30">30 ngày</option><option value="60">60 ngày</option><option value="120">120 ngày</option><option value="365">365 ngày</option></select></label></div>
        {mode === 'seed' && <label>Keyword hoặc channel URL · tối đa 5 dòng<textarea rows="5" value={seedsText} onChange={event => setSeedsText(event.target.value)} placeholder={'khoa học vũ trụ\nhttps://youtube.com/@channel'} /><small>{seedList.length}/5 seeds</small></label>}
        <FormatPicker value={format} onChange={setFormat} />
        {!format && <p className="inline-warning">Chọn Long-form hoặc Shorts để bật nút chạy.</p>}
        <div className="two-columns"><label>Tuổi channel mới tối đa<input type="number" min="30" max="730" value={newChannelMaxAgeDays} onChange={event => setNewChannelMaxAgeDays(Number(event.target.value))} /><small>ngày</small></label><label>Channel nhỏ tối đa<input type="number" min="1000" max="10000000" value={smallChannelMaxSubscribers} onChange={event => setSmallChannelMaxSubscribers(Number(event.target.value))} /><small>subscriber</small></label></div>
        <button className="primary wide" disabled={!canRun || busy === 'scan'} onClick={() => createScan(mode, mode === 'discover' ? [] : seedList)}>{busy === 'scan' ? 'Đang reserve quota…' : mode === 'discover' ? 'Discover opportunities' : 'Scan seeds'}</button>
      </section>
      <aside className="discover-side">
        <section className="niche-panel preflight-panel"><div className="section-heading"><div><p className="step">02</p><h2>Preflight & quota</h2></div><span>{preflightReady ? 'Ready' : 'Blocked'}</span></div><div className="capability-grid">{['oauth', 'proxy', 'gpm', 'youtubeData'].map(key => <div key={key}><span>{key}</span><strong className={`status-${capabilities?.[key]?.status}`}>{statusText(capabilities?.[key]?.status)}</strong>{capabilities?.[key]?.reason && <small>{capabilities[key].reason}</small>}</div>)}</div><div className="quota-meter"><div><span>Quota còn lại</span><strong>{numberText(capabilities?.quota?.remainingUnits)} / {numberText(capabilities?.quota?.dailyLimit)}</strong></div><progress max={capabilities?.quota?.dailyLimit || 2000} value={capabilities?.quota?.usedUnits || 0} /></div><p className="muted">Đã dùng <b>{numberText(capabilities?.quota?.usedUnits)}</b> · đang reserve <b>{numberText(capabilities?.quota?.reservedUnits)}</b>. Scan này cần reserve tối đa <b>{numberText(estimatedUnits)}</b> units, đã gồm retry budget. Deadline 15 phút.</p>{!quotaReady && <p className="inline-warning">Không đủ quota để reserve scan này.</p>}</section>
        <section className="niche-panel approval-panel"><div className="section-heading"><div><p className="step">03</p><h2>Analytics permission</h2></div><span>{settings?.analyticsApproved ? 'Approved' : 'Basic'}</span></div>{settings?.analyticsApproved ? <><p>Audit reference: <b>{settings.auditReference}</b></p><p className="muted">Xác nhận lúc {dateText(settings.confirmedAt)}. Score chỉ áp dụng cho scan mới.</p><button className="danger" disabled={busy === 'approval'} onClick={() => saveApproval(false)}>Tắt và xóa derived metrics</button></> : <><p className="muted">Chỉ bật nếu YouTube đã phê duyệt custom derived analytics qua compliance audit/quota extension.</p><label>Audit reference<input value={auditReference} onChange={event => setAuditReference(event.target.value)} placeholder="Case ID hoặc approval reference" /></label><label className="confirm-line"><input type="checkbox" checked={approvalChecked} onChange={event => setApprovalChecked(event.target.checked)} /> Tôi xác nhận đã có phê duyệt, không chỉ là đã đọc policy.</label><button disabled={!auditReference.trim() || !approvalChecked || busy === 'approval'} onClick={() => saveApproval(true)}>Mở Approved analytics</button></>}<a href={settings?.policyUrl} target="_blank" rel="noreferrer">Mở YouTube Derived Metrics Policy ↗</a></section>
      </aside>
      <section className="niche-panel history-panel"><div className="section-heading"><div><p className="step">04</p><h2>Scan history</h2></div><span>{scans.length} v2 scans</span></div><div className="history-list">{scans.length ? scans.slice(0, 20).map(item => <button key={item.id} className={scan?.id === item.id ? 'active' : ''} onClick={() => { loadScan(item.id).then(() => setTab('opportunities')).catch(value => setError(value.message)) }}><span><b>{item.mode}</b> · {item.regionCode}/{item.languageCode} · <span className="format-badge">{formatText(item.formats?.[0])}</span></span><small>{item.status}{item.completionKind === 'partial' ? ' · partial' : ''}{item.warningCount ? ` · ${item.warningCount} cảnh báo` : ''} · {dateText(item.createdAt)}</small></button>) : <p className="empty">Chưa có v2 scan.</p>}</div></section>
    </div>}

    {tab === 'opportunities' && <div className="opportunity-workspace">
      <section className="niche-panel scan-status">{scan ? <>
        <div><p className="step">{ACTIVE_STATUSES.has(scan.status) ? 'SCAN ĐANG CHẠY' : scan.status === 'failed' ? 'SCAN THẤT BẠI' : scan.completionKind === 'partial' ? 'SCAN HOÀN TẤT MỘT PHẦN' : 'TRẠNG THÁI SCAN'}</p><div className="scan-title"><h2>{scan.mode} · {scan.regionCode}/{scan.languageCode}</h2><span className="format-badge">{formatText(scanFormat)}</span></div><p>{stageText(scan.stage)} · {statusText(scan.status)} · {scan.progress}%</p>{scan.failedStage && <small>Stage gây lỗi: <b>{stageText(scan.failedStage)}</b></small>}<small>Đã dùng {numberText(scan.quotaSpent)} unit · đang reserve {numberText(scan.quotaReserved)}</small></div>
        <progress max="100" value={scan.progress || 0} />
        <div className="scan-actions">{ACTIVE_STATUSES.has(scan.status) && <button disabled={busy === 'cancel'} onClick={() => scanAction('cancel')}>Cancel</button>}{scan.status === 'failed' && scan.retryable && <button disabled={busy === 'resume'} onClick={() => scanAction('resume')}>Retry scan</button>}{scan.status === 'paused' && <button disabled={busy === 'resume'} onClick={() => scanAction('resume')}>Resume</button>}{scan.status === 'cancelled' && <button disabled={busy === 'resume'} onClick={() => scanAction('resume')}>Run again</button>}{scan.status === 'failed' && !scan.retryable && <button onClick={() => setTab('discover')}>Sửa preflight</button>}</div>
        {scan.stage === 'format_verification' && <div className="verification-progress"><div><strong>{numberText(verification.channelsProcessed)} / {numberText(verification.channelsPlanned)} channels</strong><span>{numberText(verification.verifiedVideos)} verified · {numberText(verification.candidateVideos)} candidates · {numberText(verification.unknownVideos)} unknown</span></div><div><span>{verification.currentPhase ? `Bước: ${verification.currentPhase}` : 'Đang chuẩn bị xác minh'}</span><small>Heartbeat: {dateText(verification.lastHeartbeatAt)}</small></div></div>}
        {pollMessage && <div className="poll-warning"><span>{pollMessage}</span>{pollStopped && <button disabled={busy === 'refresh'} onClick={refreshCurrentScan}>Refresh</button>}</div>}
        {scan.status === 'completed' && scan.completionKind === 'partial' && <div className="partial-banner">Scan đã hoàn tất với evidence hiện có; một số nguồn hoặc verification đã hết ngân sách.</div>}
        <div className="source-pills">{Object.entries(scan.sourceStatus || {}).map(([key, value]) => <span key={key} className={`status-${value}`}>{key}: {statusText(value)}</span>)}</div>
        {scan.warningCount > 0 && <details className="source-warnings"><summary>{scan.warningCount} nguồn không khả dụng · kết quả còn lại vẫn được giữ</summary>{(scan.warnings || []).map((item, index) => <div key={`${item.source}-${item.sourceKey}-${index}`}><b>{item.sourceKey || item.source}</b><span>{item.code ? `${item.code} · ` : ''}{item.httpStatus ? `HTTP ${item.httpStatus}` : item.status} · {item.reason} · {item.attempts} attempt</span></div>)}</details>}
        {scan.error && <p className="inline-warning">{scan.error}</p>}
      </> : <p className="empty">Chọn một scan trong Discover để xem opportunity.</p>}</section>
        {scan && <><section className="opportunity-toolbar"><input value={filterText} onChange={event => setFilterText(event.target.value)} placeholder="Lọc theo tên ngách…" /><select value={filterFormat} onChange={event => setFilterFormat(event.target.value)}><option value="all">Tất cả format</option><option value="long">Long-form</option><option value="shorts">Shorts</option></select><label><input type="checkbox" checked={shortlistOnly} onChange={event => setShortlistOnly(event.target.checked)} /> Shortlist only</label><span>{opportunities.length} opportunities</span></section><div className="opportunity-layout"><div className="opportunity-list">{opportunities.length ? opportunities.map(item => <article key={item.id} className={`opportunity-card ${selected?.id === item.id ? 'selected' : ''}`} onClick={() => loadOpportunity(item)}><div className="card-meta"><span className="format-badge">{formatText(item.contentFormat)}</span><span>{isBasicScan ? item.groupingSource : item.trend || item.groupingSource}</span></div><h3>{item.userLabel || item.label}</h3>{isBasicScan ? <div className="raw-evidence-row"><strong>{numberText(item.breakdown?.rawEvidence?.totalViews)} views</strong><span>{numberText(item.breakdown?.rawEvidence?.medianViews)} median · {item.sampleChannelCount} channels · {item.sampleVideoCount} videos</span></div> : <><div className="score-row"><strong>{scoreText(item.score)}</strong><span>{item.band || item.scoreHiddenReason}</span></div><div className="sample-row"><span>{item.sampleChannelCount} channels</span><span>{item.sampleVideoCount} videos</span><span>{item.confidence}% confidence</span></div></>}<div className="card-actions" onClick={event => event.stopPropagation()}><button className={item.shortlisted ? 'active' : ''} onClick={() => patchOpportunity(item, { shortlisted: !item.shortlisted })}>{item.shortlisted ? '★ Shortlisted' : '☆ Shortlist'}</button><label><input type="checkbox" checked={compareIds.includes(item.id)} onChange={() => toggleCompare(item)} /> Compare</label></div></article>) : <p className="empty">{emptyOpportunityText}</p>}</div>
        {selected ? <aside className="niche-panel evidence-drawer">
          <div className="drawer-heading"><div><span className="format-badge">{formatText(selected.contentFormat)}</span><h2>{selected.userLabel || selected.label}</h2></div><button onClick={() => setSelected(null)}>×</button></div>
          <div className="drawer-actions"><button onClick={() => addWatchlist(selected)} disabled={busy === 'watchlist-add'}>＋ Watchlist</button><button onClick={() => openHandoff(selected).catch(value => setError(value.message))}>Handoff to Radar</button></div>
          {isBasicScan ? <div className="raw-evidence-hero"><strong>{numberText(selected.breakdown?.rawEvidence?.totalViews)} views</strong><span>{numberText(selected.breakdown?.rawEvidence?.medianViews)} median · dữ liệu gốc theo {selected.groupingSource}</span></div> : <><div className="score-hero"><strong>{scoreText(selected.score)}</strong><div><b>{selected.band || 'Score unavailable'}</b><span>{selected.scoreHiddenReason || `${selected.confidence}% confidence · ${selected.trend}`}</span></div></div>{selected.breakdown?.signals && <div className="signal-grid">{Object.entries(selected.breakdown.signals).map(([key, value]) => <div key={key}><span>{key}</span><strong>{Number(value).toFixed(0)}</strong></div>)}</div>}{selected.scoreHiddenReason && <p className="hidden-reason">{selected.scoreHiddenReason}</p>}</>}
          <dl className="evidence-stats"><div><dt>Grouping</dt><dd>{selected.groupingSource}</dd></div><div><dt>Captured</dt><dd>{dateText(selected.capturedAt)}</dd></div><div><dt>Videos</dt><dd>{selected.sampleVideoCount}</dd></div><div><dt>Channels</dt><dd>{selected.sampleChannelCount}</dd></div></dl>
          <label>Nhãn riêng<input value={selected.userLabel || ''} onChange={event => setSelected(current => ({ ...current, userLabel: event.target.value }))} onBlur={() => patchOpportunity(selected, { userLabel: selected.userLabel || '' })} /></label><label>Ghi chú<textarea rows="3" value={selected.notes || ''} onChange={event => setSelected(current => ({ ...current, notes: event.target.value }))} onBlur={() => patchOpportunity(selected, { notes: selected.notes || '' })} /></label>
          <h3>Evidence</h3><div className="evidence-list-v2">{(selected.evidence || []).map(item => <div key={`${item.id}-${item.evidenceType}`}><span>{item.evidenceType} · {item.payload?.formatConfidence || item.source}</span>{item.url ? <a href={item.url} target="_blank" rel="noreferrer">{item.title || item.videoId || item.channelId}</a> : <b>{item.title}</b>}{item.payload?.viewCount != null && <small>{numberText(item.payload.viewCount)} views · {dateText(item.payload.publishedAt)}</small>}</div>)}</div>
        </aside> : <aside className="niche-panel empty-drawer"><p>Chọn một opportunity để xem nguồn chứng minh.</p></aside>}</div>
        {compared.length > 0 && <section className="niche-panel compare-panel-v2"><div className="section-heading"><h2>Compare · {formatText(compared[0].contentFormat)} ({compared.length}/3)</h2><button onClick={() => setCompareIds([])}>Clear</button></div><div>{compared.map(item => <article key={item.id}><h3>{item.userLabel || item.label}</h3>{isBasicScan ? <><strong>{numberText(item.breakdown?.rawEvidence?.totalViews)} views</strong><span>{numberText(item.breakdown?.rawEvidence?.medianViews)} median</span><p>{item.sampleChannelCount} channels · {item.sampleVideoCount} videos</p></> : <><strong>{scoreText(item.score)}</strong><span>{item.band || item.scoreHiddenReason}</span><p>{item.sampleChannelCount} channels · {item.sampleVideoCount} videos · {item.confidence}% confidence</p></>}</article>)}</div></section>}</>}
    </div>}

    {tab === 'validate' && <div className="validate-layout"><section className="niche-panel validate-card"><p className="step">VALIDATE A BET</p><h2>Một keyword hoặc channel</h2><p>Kiểm tra sâu một ý tưởng. Basic mode trả evidence; Approved analytics mới đưa verdict và score.</p><label>Keyword / channel URL<input value={validateSeed} onChange={event => setValidateSeed(event.target.value)} placeholder="Lịch sử La Mã hoặc https://youtube.com/@..." /></label><FormatPicker value={format} onChange={setFormat} />{!format && <p className="inline-warning">Chọn một format để Validate.</p>}<div className="validate-context"><span>{regionCode}/{languageCode}</span><span>{formatText(format)}</span><span>{publishedWithinDays} ngày</span><span>reserve {numberText(validateEstimatedUnits)} units</span></div>{!validateQuotaReady && <p className="inline-warning">Không đủ quota để reserve Validate scan.</p>}<button className="primary wide" disabled={!canValidate || busy === 'scan'} onClick={() => createScan('validate', [validateSeed.trim()])}>{busy === 'scan' ? 'Đang reserve quota…' : 'Validate with evidence'}</button></section><aside className="niche-panel validation-rules"><h2>Verdict rules</h2><ol><li>Median baseline dùng 5–20 video trước cùng format.</li><li>Một breakout là ≥3x baseline; cần ít nhất 3 channel khác nhau.</li><li>Demand tách khỏi outlier và so với market anchors.</li><li>Score bị ẩn nếu thiếu 15 verified videos, 20 anchors hoặc confidence dưới 60%.</li></ol></aside></div>}

    {tab === 'watchlist' && <section className="niche-panel watchlist-panel"><div className="section-heading"><div><p className="step">MANUAL WATCHLIST</p><h2>Saved opportunities</h2></div><span>Không có scheduler tự động</span></div>{watchlists.length ? <div className="watch-grid">{watchlists.map(item => <article key={item.id}><div className="card-meta"><span className="format-badge">{formatText(item.contentFormat)}</span><span>{item.regionCode}/{item.languageCode}</span></div><h3>{item.userLabel || item.label}</h3><p>Refresh gần nhất: {item.lastRefreshScanId ? item.lastRefreshScanId.slice(0, 8) : 'chưa có'}</p><div><button disabled={!preflightReady || busy === `watch-${item.id}`} onClick={() => updateWatchlistNow(item)}>Update now</button><button className="danger-link" onClick={() => removeWatchlist(item)}>Remove</button></div></article>)}</div> : <p className="empty">Chưa lưu opportunity nào. Mở Opportunities và chọn “Watchlist”.</p>}</section>}

    {handoff && <div className="modal-backdrop" role="dialog" aria-modal="true"><div className="niche-modal-v2"><div className="drawer-heading"><div><p className="step">SAFE HANDOFF</p><h2>{handoff.opportunity.label}</h2></div><button onClick={() => setHandoff(null)}>×</button></div><p>Chọn 1–5 evidence channels. Rule mới luôn <b>paused + monitor_only</b> và không khởi chạy scanner.</p><fieldset><legend>Evidence channels</legend>{evidenceChannels.map(item => <label key={item.id}><input type="checkbox" checked={handoff.channels.includes(item.id)} onChange={() => setHandoff(current => ({ ...current, channels: current.channels.includes(item.id) ? current.channels.filter(value => value !== item.id) : current.channels.length >= 5 ? current.channels : [...current.channels, item.id] }))} /> {item.title}</label>)}</fieldset><label>Kênh đích<select value={handoff.targetChannelId} onChange={event => setHandoff(current => ({ ...current, targetChannelId: event.target.value }))}>{channels.map(channel => <option key={channel.id} value={channel.id}>{channel.title || channel.channel_id}</option>)}</select></label><label>Prompt version<select value={handoff.promptVersion} onChange={event => setHandoff(current => ({ ...current, promptVersion: event.target.value }))}>{Object.keys(prompts.versions || {}).map(value => <option key={value}>{value}</option>)}</select></label><div className="modal-actions"><button onClick={() => setHandoff(null)}>Cancel</button><button className="primary" disabled={!handoff.channels.length || !handoff.targetChannelId || !handoff.promptVersion || busy === 'handoff'} onClick={submitHandoff}>Create paused rules</button></div></div></div>}
    {catalog && !isBasicScan && <footer className="formula-footer"><span>{catalog.formulaVersion}</span><span>Breakout ≥ {catalog.thresholds?.breakout}x</span><span>Score gate: {catalog.thresholds?.breakoutChannels} channels · {catalog.thresholds?.verifiedVideos} videos · {catalog.thresholds?.anchorVideos} anchors</span></footer>}
  </div>
}
