import { useCallback, useEffect, useMemo, useState } from 'react'
import './CompetitorRadar.css'
import PublicationTimePicker from './PublicationTimePicker'
import { formatDateTimeAMPM, formatTimeZoneLabel } from './publicationTime'

const SERVICE = 'http://127.0.0.1:8080'
const API = `${SERVICE}/api`

function errorMessage(payload, fallback) {
  const detail = payload?.detail
  if (typeof detail === 'string') return detail
  if (detail?.message) {
    const missing = Array.isArray(detail.missing_configuration)
      ? ` Thiếu: ${detail.missing_configuration.join(', ')}.`
      : ''
    return detail.message + missing
  }
  return payload?.error || fallback
}

async function request(path, options = {}) {
  const response = await fetch(`${API}${path}`, options)
  const payload = await response.json().catch(() => ({}))
  if (!response.ok) throw new Error(errorMessage(payload, `HTTP ${response.status}`))
  return payload
}

async function requestHealth() {
  const response = await fetch(`${SERVICE}/health`)
  const payload = await response.json().catch(() => ({}))
  if (!response.ok) throw new Error(errorMessage(payload, `HTTP ${response.status}`))
  return payload
}

function formatDate(value, timeZone) {
  if (!value) return '—'
  return formatDateTimeAMPM(value, { includeSeconds: true, timeZone })
}

function statusLabel(status) {
  return ({
    enabled: 'Đang chạy', paused: 'Tạm dừng', reserved: 'Đã giữ chỗ', queued: 'Đang chờ',
    processing: 'Đang xử lý', generation_complete: 'Đã tạo nội dung', qc_passed: 'QC đạt',
    needs_attention: 'Cần xử lý', scheduled: 'Đã lên lịch', published: 'Đã đăng',
    duplicate: 'Đã có video', error: 'Lỗi',
  })[status] || status || '—'
}

function scanSourceLabel(source) {
  return ({
    rss: 'RSS + xác minh',
    proxy_html: 'Proxy HTML',
    gpm_browser: 'GPM Browser',
  })[source] || 'Chưa quét'
}

function usageModes(voice) {
  return voice.casting_profile?.usage_modes ||
    (voice.casting_profile?.auto_cast ? ['multi_guest'] : ['single_narrator'])
}

function promptLabel(promptVersions, promptVersion) {
  return promptVersions?.[promptVersion]?.name || promptVersion || '—'
}

export default function CompetitorRadar({ onOpenJobCenter }) {
  const [rules, setRules] = useState([])
  const [history, setHistory] = useState([])
  const [prompts, setPrompts] = useState({ active_version: '', versions: {} })
  const [channels, setChannels] = useState([])
  const [voices, setVoices] = useState([])
  const [radarHealth, setRadarHealth] = useState(null)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [report, setReport] = useState(null)
  const [castSelections, setCastSelections] = useState({})
  const [form, setForm] = useState({
    competitor: '', prompt_version: '', target_youtube_channel_id: '',
    publication_mode: 'inherit', window_mode: 'learned', start: '08:00', end: '22:00',
    guest_voice_pool: '',
    content_format: 'long', dispatch_mode: 'production',
    enabled: true,
  })

  const load = useCallback(async () => {
    const [ruleData, historyData, promptData, channelData, voiceData, healthData] = await Promise.all([
      request('/competitors/rules'),
      request('/competitors/history?limit=100'),
      request('/prompts'),
      request('/youtube-comments/channels'),
      request('/tts/voices?status=active'),
      requestHealth(),
    ])
    setRules(ruleData.rules || [])
    setHistory(historyData.dispatches || [])
    setPrompts(promptData || { active_version: '', versions: {} })
    setChannels(channelData.channels || channelData.items || channelData || [])
    setVoices(voiceData.items || [])
    setRadarHealth(healthData.competitor_radar_health || null)
    const availablePools = [...new Set((voiceData.items || []).flatMap(voice =>
      usageModes(voice).includes('multi_guest') ? (voice.casting_profile?.voice_pools || []) : []
    ))].sort()
    setForm(current => ({
      ...current,
      prompt_version: current.prompt_version || promptData.active_version || Object.keys(promptData.versions || {})[0] || '',
      guest_voice_pool: current.guest_voice_pool || availablePools[0] || '',
    }))
  }, [])

  useEffect(() => {
    load().catch(err => setError(err.message))
    const timer = setInterval(() => load().catch(() => {}), 15000)
    return () => clearInterval(timer)
  }, [load])

  const promptOptions = useMemo(() => Object.entries(prompts.versions || {}), [prompts])
  const formTargetChannel = useMemo(() => {
    const selectedPrompt = prompts.versions?.[form.prompt_version]
    const targetId = form.target_youtube_channel_id || selectedPrompt?.default_youtube_channel_id
    return channels.find(channel => String(channel.id) === String(targetId || '')) || null
  }, [channels, form.prompt_version, form.target_youtube_channel_id, prompts.versions])
  const formTargetTimezone = formTargetChannel?.publication_timezone || 'Asia/Ho_Chi_Minh'
  const guestPoolOptions = useMemo(() => {
    const pools = new Map()
    voices.forEach(voice => {
      if (!usageModes(voice).includes('multi_guest')) return
      const voicePools = voice.casting_profile?.voice_pools || []
      voicePools.forEach(pool => {
        const current = pools.get(pool) || { id: pool, voices: [] }
        current.voices.push(voice)
        pools.set(pool, current)
      })
    })
    return [...pools.values()].sort((left, right) => left.id.localeCompare(right.id))
  }, [voices])
  const sourceVoiceModel = radarHealth?.source_voice_model

  const run = async (key, action, message) => {
    setBusy(key)
    setError('')
    setNotice('')
    try {
      const value = await action()
      if (message) setNotice(message)
      await load()
      return value
    } catch (err) {
      setError(err.message)
      return null
    } finally {
      setBusy('')
    }
  }

  const createRule = event => {
    event.preventDefault()
    const payload = {
      competitor: form.competitor.trim(),
      prompt_version: form.prompt_version,
      target_youtube_channel_id: form.target_youtube_channel_id ? Number(form.target_youtube_channel_id) : null,
      publication_mode: form.publication_mode,
      window_mode: form.window_mode,
      guest_voice_pool: form.guest_voice_pool,
      manual_windows: form.window_mode === 'manual'
        ? [{ days: [0, 1, 2, 3, 4, 5, 6], start: form.start, end: form.end }]
        : [],
      enabled: form.enabled,
      content_format: form.content_format,
      dispatch_mode: form.dispatch_mode,
    }
    return run('create', () => request('/competitors/rules', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
    }), `Đã tạo rule ${form.content_format}; Radar lấy baseline đúng format${form.dispatch_mode === 'monitor_only' ? ' và chỉ theo dõi' : ''}.`).then(result => {
      if (result) setForm(current => ({ ...current, competitor: '' }))
    })
  }

  const changeStatus = (rule, action) => run(`status-${rule.id}`, () =>
    request(`/competitors/rules/${rule.id}/status`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ action }),
    }), action === 'pause' ? 'Đã tạm dừng rule.' : 'Đã bật lại rule và xếp lượt quét.')

  const scanNow = rule => run(`scan-${rule.id}`, () =>
    request(`/competitors/rules/${rule.id}/scan`, { method: 'POST' }),
  'Đã xếp lượt quét ngay vào Job Center.')

  const changeGuestPool = (rule, guestVoicePool) => run(`pool-${rule.id}`, () =>
    request(`/competitors/rules/${rule.id}`, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ guest_voice_pool: guestVoicePool }),
    }), 'Đã cập nhật nhóm giọng khách cho rule.')

  const enableProduction = rule => {
    if (!confirm(`Chuyển ${rule.competitor_title || rule.competitor_youtube_channel_id} từ chỉ theo dõi sang production? Video mới đúng format có thể tạo job sản xuất.`)) return
    run(`production-${rule.id}`, () => request(`/competitors/rules/${rule.id}`, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ dispatch_mode: 'production', confirm_production: true }),
    }), 'Đã xác nhận chuyển rule sang production.')
  }

  const deleteRule = rule => {
    if (!confirm(`Xóa rule theo dõi ${rule.competitor_title || rule.competitor_youtube_channel_id}?`)) return
    run(`delete-${rule.id}`, () => request(`/competitors/rules/${rule.id}`, { method: 'DELETE' }), 'Đã xóa rule Radar.')
  }

  const openReport = async item => {
    if (!item.video_id) return
    setBusy(`report-${item.id}`)
    setError('')
    try {
      const [casting, qc] = await Promise.all([
        request(`/competitors/videos/${item.video_id}/casting`),
        request(`/competitors/videos/${item.video_id}/qc`),
      ])
      setReport({ item, casting, qc: qc.reviews || [] })
      setCastSelections({})
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy('')
    }
  }

  const approveCasting = async () => {
    if (!report?.casting?.can_approve) return
    const unresolved = report.casting.unresolved_roles || []
    if (unresolved.some(role => !castSelections[role.speaker_key])) return
    setBusy(`approve-${report.item.video_id}`)
    setError('')
    try {
      await request(`/competitors/videos/${report.item.video_id}/casting/approve`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          assignments: unresolved.map(role => ({
            speaker_key: role.speaker_key,
            voice_id: castSelections[role.speaker_key],
          })),
        }),
      })
      setNotice('Đã lưu casting và tiếp tục đúng job Radar đang chờ.')
      setReport(null)
      setCastSelections({})
      await load()
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy('')
    }
  }

  const recastStale = async () => {
    setBusy('recast-stale')
    setError('')
    try {
      const preview = await request('/competitors/casting/recast-stale', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ dry_run: true }),
      })
      if (!preview.eligible_count) {
        setNotice('Không có casting cũ đủ điều kiện recast; video đã có audio/đã đăng được giữ nguyên.')
        return
      }
      if (!confirm(`Có ${preview.eligible_count} video chưa đăng và chưa submit TTS. Tiến hành recast?`)) return
      const result = await request('/competitors/casting/recast-stale', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ dry_run: false }),
      })
      setNotice(`Đã recast ${result.recast_count}; ${result.attention_count} video chuyển sang chờ duyệt.`)
      await load()
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy('')
    }
  }

  return (
    <div className="radar-page">
      <header className="radar-heading">
        <div>
          <h1>Competitor Radar</h1>
          <p>Theo dõi video dài mới, tự động tạo nội dung và kiểm tra chất lượng trước khi phát hành.</p>
        </div>
        <div className="radar-heading-actions">
          <button disabled={busy === 'recast-stale'} onClick={recastStale}>{busy === 'recast-stale' ? 'Đang kiểm tra…' : 'Recast casting cũ'}</button>
          <button onClick={() => load().catch(err => setError(err.message))}>↻ Làm mới</button>
          <button onClick={onOpenJobCenter}>Mở Job Center</button>
        </div>
      </header>

      {sourceVoiceModel && <div className={`radar-model-health ${sourceVoiceModel.status || 'missing'}`}>
        <span className={`radar-status ${sourceVoiceModel.status || 'missing'}`}>Model âm sắc: {sourceVoiceModel.status || 'missing'}</span>
        <span>Revision <code>{sourceVoiceModel.revision || '—'}</code></span>
        <span>SHA256 <code>{sourceVoiceModel.checksum || '—'}</code></span>
        {sourceVoiceModel.status === 'invalid' && sourceVoiceModel.actual_checksum && <span>Thực tế <code>{sourceVoiceModel.actual_checksum}</code></span>}
        <span>Source fallback: {sourceVoiceModel.benchmark?.mode || 'advisory'}</span>
      </div>}

      {error && <div className="radar-alert error">{error}</div>}
      {notice && <div className="radar-alert success">{notice}</div>}

      <form className="radar-card radar-create" onSubmit={createRule}>
        <div className="radar-card-title">
          <div><h2>Thêm đối thủ</h2><small>Theo dõi Long-form hoặc Shorts riêng biệt; live và premiere luôn bị loại.</small></div>
          <label className="radar-toggle"><input type="checkbox" checked={form.enabled} onChange={event => setForm({ ...form, enabled: event.target.checked })} /> Bật tự động</label>
        </div>
        <div className="radar-form-grid">
          <label className="wide">URL / @handle / Channel ID
            <input required value={form.competitor} onChange={event => setForm({ ...form, competitor: event.target.value })} placeholder="https://youtube.com/@doi-thu" />
          </label>
          <label>Bộ prompt
            <select required value={form.prompt_version} onChange={event => setForm({ ...form, prompt_version: event.target.value })}>
              {promptOptions.map(([id, prompt]) => <option key={id} value={id}>{prompt.name || id}</option>)}
            </select>
          </label>
          <label>Kênh đích
            <select value={form.target_youtube_channel_id} onChange={event => setForm({ ...form, target_youtube_channel_id: event.target.value })}>
              <option value="">Theo bộ prompt</option>
              {channels.map(channel => <option key={channel.id} value={channel.id}>{channel.title}</option>)}
            </select>
          </label>
          <label>Phát hành
            <select value={form.publication_mode} onChange={event => setForm({ ...form, publication_mode: event.target.value })}>
              <option value="inherit">Theo bộ prompt</option><option value="schedule">Lên lịch</option><option value="public">Đăng ngay Public</option>
            </select>
          </label>
          <label>Format
            <select value={form.content_format} onChange={event => setForm({ ...form, content_format: event.target.value })}>
              <option value="long">Long-form</option><option value="shorts">Shorts (isShort=true)</option>
            </select>
          </label>
          <label>Chế độ dispatch
            <select value={form.dispatch_mode} onChange={event => setForm({ ...form, dispatch_mode: event.target.value })}>
              <option value="production">Production</option><option value="monitor_only">Monitor only</option>
            </select>
          </label>
          <label>Nhóm giọng khách
            <select required value={form.guest_voice_pool} onChange={event => setForm({ ...form, guest_voice_pool: event.target.value })}>
              <option value="">Chọn nhóm giọng an toàn</option>
              {guestPoolOptions.map(pool => <option key={pool.id} value={pool.id}>{pool.id} · {pool.voices.length} giọng</option>)}
            </select>
          </label>
          <label>Khung quét
            <select value={form.window_mode} onChange={event => setForm({ ...form, window_mode: event.target.value })}>
              <option value="learned">Tự học giờ đăng</option><option value="manual">Khung giờ thủ công</option>
            </select>
          </label>
          {form.window_mode === 'manual' && <>
            <label style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>Bắt đầu · {formatTimeZoneLabel(formTargetTimezone)} <PublicationTimePicker value={form.start || '08:00'} onChange={val => setForm({ ...form, start: val })} /></label>
            <label style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>Kết thúc · {formatTimeZoneLabel(formTargetTimezone)} <PublicationTimePicker value={form.end || '22:00'} onChange={val => setForm({ ...form, end: val })} /></label>
          </>}
        </div>
        <div className="radar-create-footer">
          <small>{guestPoolOptions.length ? 'Radar chỉ auto-cast các giọng khách trong nhóm đã chọn.' : 'Chưa có nhóm giọng khách. Hãy cấp quyền và nhóm trong mục TTS.'}</small>
          <button className="primary" disabled={busy === 'create' || (form.dispatch_mode === 'production' && !form.guest_voice_pool)}>{busy === 'create' ? 'Đang resolve qua GPM…' : 'Tạo rule tự động'}</button>
        </div>
      </form>

      <section className="radar-card">
        <div className="radar-card-title"><div><h2>Watch rules</h2><small>{rules.length} rule · Long-form/Shorts tách riêng · baseline không sinh video lịch sử</small></div></div>
        {!rules.length ? <p className="radar-empty">Chưa có đối thủ nào được theo dõi.</p> : <div className="radar-rule-grid">
          {rules.map(rule => <article className="radar-rule" key={rule.id}>
            <div className="radar-rule-head">
              <div><h3>{rule.competitor_title || rule.competitor_handle || rule.competitor_youtube_channel_id}</h3><small>{promptLabel(prompts.versions, rule.prompt_version)} → {rule.target_channel_title}</small></div>
              <span className={`radar-status ${rule.status}`}>{statusLabel(rule.status)}</span>
            </div>
            <dl>
              <div><dt>Baseline</dt><dd>{rule.baseline_complete ? `${rule.baseline_video_count} ${rule.content_format === 'shorts' ? 'Shorts' : 'video dài'}` : 'Chưa lấy'}</dd></div>
              <div><dt>Format</dt><dd>{rule.content_format === 'shorts' ? 'Shorts' : 'Long-form'}</dd></div>
              <div><dt>Dispatch</dt><dd>{rule.dispatch_mode || 'production'}</dd></div>
              <div><dt>Phát hành</dt><dd>{rule.publication_mode}</dd></div>
              <div><dt>Lần quét tới</dt><dd>{formatDate(rule.next_scan_at, rule.target_publication_timezone)}</dd></div>
              <div><dt>Nhịp quét</dt><dd>{rule.window_mode === 'manual' ? 'Thủ công' : 'Tự học'}</dd></div>
              <div><dt>Nguồn quét</dt><dd>{scanSourceLabel(rule.last_scan_source)}</dd></div>
              <div><dt>RSS</dt><dd>{rule.rss_retry_after ? `Thử lại ${formatDate(rule.rss_retry_after, rule.target_publication_timezone)}` : (rule.rss_failure_count ? `${rule.rss_failure_count} lần lỗi` : 'Sẵn sàng')}</dd></div>
              <div><dt>Nhóm giọng khách</dt><dd>{rule.guest_voice_pool || 'Chưa cấu hình'}</dd></div>
            </dl>
            {rule.last_error && <p className="radar-inline-error">{rule.last_error}</p>}
            <div className="radar-actions">
              <select
                aria-label={`Nhóm giọng khách cho ${rule.competitor_title || rule.id}`}
                value={rule.guest_voice_pool || ''}
                disabled={busy === `pool-${rule.id}`}
                onChange={event => changeGuestPool(rule, event.target.value)}
              >
                <option value="">Chọn nhóm giọng</option>
                {guestPoolOptions.map(pool => <option key={pool.id} value={pool.id}>{pool.id} · {pool.voices.length} giọng</option>)}
              </select>
              <button disabled={busy === `scan-${rule.id}`} onClick={() => scanNow(rule)}>Quét ngay</button>
              {rule.dispatch_mode === 'monitor_only' && <button disabled={busy === `production-${rule.id}`} onClick={() => enableProduction(rule)}>Xác nhận Production</button>}
              <button disabled={busy === `status-${rule.id}`} onClick={() => changeStatus(rule, rule.status === 'enabled' ? 'pause' : 'resume')}>{rule.status === 'enabled' ? 'Tạm dừng' : 'Bật lại'}</button>
              <button className="danger" disabled={busy === `delete-${rule.id}`} onClick={() => deleteRule(rule)}>Xóa</button>
            </div>
          </article>)}
        </div>}
      </section>

      <section className="radar-card">
        <div className="radar-card-title"><div><h2>Lịch sử phát hiện</h2><small>Mỗi video nguồn × bộ prompt chỉ có một dispatch.</small></div></div>
        <div className="radar-table-wrap"><table className="radar-table"><thead><tr><th>Video nguồn</th><th>Đối thủ</th><th>Prompt</th><th>Phát hiện</th><th>Trạng thái</th><th>Báo cáo</th></tr></thead>
          <tbody>{history.map(item => <tr key={item.id}>
            <td><a href={item.source_url} target="_blank" rel="noreferrer">{item.source_title || item.youtube_video_id}</a></td>
            <td>{item.competitor_title}</td><td>{promptLabel(prompts.versions, item.prompt_version)}</td><td>{formatDate(item.created_at, item.target_publication_timezone)}</td>
            <td><span className={`radar-status ${item.status}`}>{statusLabel(item.status)}</span>{item.error && <small className="radar-row-error">{item.error}</small>}</td>
            <td><button disabled={!item.video_id || busy === `report-${item.id}`} onClick={() => openReport(item)}>Casting &amp; QC</button></td>
          </tr>)}</tbody>
        </table>{!history.length && <p className="radar-empty">Chưa có video mới sau baseline.</p>}</div>
      </section>

      {report && <div className="radar-modal-backdrop" onClick={() => setReport(null)}><section className="radar-modal" onClick={event => event.stopPropagation()}>
        <div className="radar-card-title"><div><h2>Báo cáo video #{report.item.video_id}</h2><small>{report.item.source_title}</small></div><button onClick={() => setReport(null)}>Đóng</button></div>
        <h3>Casting <small>v{report.casting.casting_version || 1}</small></h3>
        {report.casting.source_voice_profile?.status === 'error' ? <div className="radar-casting-evidence error">
          <b>Phân tích âm sắc tự động chưa sẵn sàng.</b> Cần duyệt casting thủ công.
          {report.casting.source_voice_profile.failure_code ? ` · ${report.casting.source_voice_profile.failure_code}` : ''}
          {report.casting.source_voice_profile.error_id ? ` · Mã lỗi ${report.casting.source_voice_profile.error_id}` : ''}
        </div> : report.casting.source_voice_profile?.status && <div className="radar-casting-evidence">
          <b>Âm sắc giọng nguồn:</b> {report.casting.source_voice_profile.gender !== 'any' ? report.casting.source_voice_profile.gender : (report.casting.source_voice_profile.predicted_timbre || 'chưa xác định')}
          {' · '}confidence {Math.round((report.casting.source_voice_profile.confidence || 0) * 100)}%
          {' · '}{report.casting.source_voice_profile.status}
        </div>}
        {!(report.casting.assignments || []).length ? <p className="radar-empty">Chưa có casting report.</p> : <table className="radar-table"><thead><tr><th>Nhân vật</th><th>Giọng</th><th>Confidence</th><th>Điểm</th><th>Nguồn</th></tr></thead><tbody>
          {(report.casting.assignments || []).map(item => <tr key={item.id}><td>{item.speaker_name || item.speaker_key}</td><td>{item.voice_name || voices.find(voice => voice.id === item.voice_id)?.name || 'Giọng không còn trong danh mục'}</td><td>{Math.round((item.confidence || 0) * 100)}%</td><td>{item.match_score}</td><td>{item.source}</td></tr>)}
        </tbody></table>}
        {(report.casting.unresolved_roles || []).length > 0 && <div className="radar-casting-review">
          <p>Tool chưa có đủ bằng chứng để tự chọn. Hãy duyệt từng vai trước khi TTS bắt đầu.</p>
          {(report.casting.unresolved_roles || []).map(role => {
            const candidateGroup = (report.casting.candidates || []).find(group => group.speaker_key === role.speaker_key)
            return <label key={role.speaker_key}>{role.speaker_name || role.speaker_key}
              <small>{role.gender || 'any'} · {Math.round((role.confidence || 0) * 100)}%</small>
              <select value={castSelections[role.speaker_key] || ''} onChange={event => setCastSelections(current => ({ ...current, [role.speaker_key]: event.target.value }))}>
                <option value="">Chọn giọng</option>
                {(candidateGroup?.items || []).map(candidate => {
                  const selectedByAnotherRole = Object.entries(castSelections).some(([speakerKey, voiceId]) => speakerKey !== role.speaker_key && voiceId === candidate.voice_id)
                  return <option key={candidate.voice_id} value={candidate.voice_id} disabled={selectedByAnotherRole}>{candidate.voice_name} · {candidate.casting_profile?.gender || 'any'} · {candidate.casting_profile?.age_group || 'any'}</option>
                })}
              </select>
            </label>
          })}
          <button className="primary" disabled={!report.casting.can_approve || (report.casting.unresolved_roles || []).some(role => !castSelections[role.speaker_key]) || busy === `approve-${report.item.video_id}`} onClick={approveCasting}>
            {busy === `approve-${report.item.video_id}` ? 'Đang lưu…' : 'Lưu & tiếp tục'}
          </button>
        </div>}
        <h3>Auto QC</h3>
        {!report.qc.length ? <p className="radar-empty">Chưa chạy Auto QC.</p> : report.qc.map(review => <article className="radar-review" key={review.id}>
          <div><b>Lần {review.attempt}: {statusLabel(review.status)}</b><span>{review.repair_stage ? `Repair: ${review.repair_stage}` : ''}</span></div>
          {Object.entries(review.checks || {}).map(([key, check]) => <p key={key} className={check.passed ? 'pass' : 'fail'}>{check.passed ? '✓' : '✕'} {key}: {check.detail}</p>)}
          {review.error && <small className="radar-inline-error">{review.error}</small>}
        </article>)}
      </section></div>}
    </div>
  )
}
