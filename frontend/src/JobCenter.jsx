import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { openVideoStudioInGpm } from './gpmOpener.js'
import SystemCleanupPanel from './SystemCleanupPanel.jsx'

const DRAIN_MODE_STORAGE_KEY = 'nexus_drain_mode_enabled'
const LEGACY_DRAIN_MODE_STORAGE_KEY = 'autoyt_drain_mode_enabled'

function readDrainModePreference() {
  try {
    const canonical = localStorage.getItem(DRAIN_MODE_STORAGE_KEY)
    const legacy = localStorage.getItem(LEGACY_DRAIN_MODE_STORAGE_KEY)
    if (canonical === null && legacy !== null) {
      localStorage.setItem(DRAIN_MODE_STORAGE_KEY, legacy)
    }
    if (legacy !== null) {
      localStorage.removeItem(LEGACY_DRAIN_MODE_STORAGE_KEY)
    }
    return (canonical ?? legacy) === 'true'
  } catch {
    return false
  }
}
import { formatDateTimeAMPM } from './publicationTime.js'

const API_BASE = 'http://127.0.0.1:8080'
const BULK_ACTIONS = ['retry', 'pause', 'resume', 'cancel', 'force_stop']
const BULK_ACTION_META = {
  retry: { label: 'Chạy lại', pastLabel: 'chạy lại' },
  pause: { label: 'Tạm dừng', pastLabel: 'tạm dừng' },
  resume: { label: 'Tiếp tục', pastLabel: 'tiếp tục' },
  cancel: { label: 'Dừng an toàn', pastLabel: 'dừng an toàn' },
  force_stop: { label: 'Dừng ngay', pastLabel: 'dừng ngay lập tức' }
}

const STATUS_META = {
  queued: { label: 'Đang chờ', color: '#f39c12' },
  running: { label: 'Đang chạy', color: '#2ecc71' },
  retry_wait: { label: 'Chờ tự phục hồi', color: '#4dd0e1' },
  paused: { label: 'Tạm dừng', color: '#f1c40f' },
  awaiting_review: { label: 'Chờ duyệt thủ công', color: '#f5b041' },
  review_blocked: { label: 'Tự kiểm tra không đạt', color: '#ff6b6b' },
  done: { label: 'Hoàn thành', color: '#4dd0e1' },
  completed: { label: 'Hoàn thành', color: '#4dd0e1' },
  error: { label: 'Lỗi', color: '#ff5c5c' },
  failed: { label: 'Lỗi', color: '#ff5c5c' },
  canceled: { label: 'Đã hủy', color: '#999' }
}

function formatDate(value) {
  if (!value) return '—'
  return formatDateTimeAMPM(value, { includeSeconds: true })
}

const PIPELINE_LABELS = {
  title: 'Tiêu đề',
  slug: 'Slug',
  description: 'Mô tả',
  tags: 'Tags',
  pinned_comment: 'Ghim',
  quiz: 'Quiz',
  metadata: 'Metadata',
  chapters: 'Chapter',
  thumbnail_with_text: 'Ảnh có chữ',
  thumbnail_without_text: 'Ảnh không chữ',
  audio: 'Audio',
  video_render: 'Dựng MP4',
  video_qc: 'Kiểm tra chất lượng',
  youtube_upload: 'Upload Private',
  youtube_schedule: 'Đặt lịch'
}

const PUBLISH_STAGE_LABELS = {
  preflight: 'Kiểm tra cấu hình',
  browser_preflight: 'Kiểm tra Profile trình duyệt',
  slot_reserved: 'Đã giữ lịch',
  session_created: 'Đã tạo phiên upload',
  uploading: 'Đang upload',
  uploaded: 'Đã upload Private',
  thumbnail_done: 'Đã gắn thumbnail',
  caption_done: 'Đã gắn phụ đề',
  processing: 'YouTube đang xử lý',
  uploaded_private: 'Đã upload Private',
  scheduled: 'Đã đặt lịch',
  public: 'Đã Public',
  completed: 'Hoàn tất',
  browser_launching: 'Đang mở GPM Browser',
  navigating_studio: 'Đang tải YouTube Studio',
  opening_upload_dialog: 'Đang mở hộp thoại Tải lên',
  filling_details: 'Đang điền thông tin video',
  uploading_thumbnail: 'Đang tải thumbnail',
  monetization_step: 'Đang cài đặt kiếm tiền',
  self_certification: 'Đang tự đánh giá quảng cáo',
  navigating_tabs: 'Đang duyệt các bước',
  visibility_and_publish: 'Đang đặt chế độ hiển thị & lịch',
  finishing_upload: 'Đang hoàn tất',
  waiting_for_public: 'Chờ video Public đủ 1 giờ',
  reconciling_comment: 'Đang đối soát bình luận',
  posted: 'Đã đăng, đang ghim',
  pinned: 'Đã ghim bình luận',
  attention_required: 'Cần xử lý thủ công'
}

const CONFIGURATION_LABELS = {
  default_youtube_channel_id: 'kênh YouTube mặc định',
  youtube_oauth: 'OAuth YouTube',
  gpm_profile_id: 'GPM Profile',
  gpm_profile_exclusive: 'GPM Profile riêng không dùng chung',
  gpm_proxy_info: 'proxy riêng của GPM Profile',
  browser_cdp: 'kết nối tự động hóa CDP của Profile',
  publication_timezone: 'múi giờ đăng',
  publication_slots: 'khung giờ đăng',
  publication_daily_limit: 'giới hạn video mỗi ngày',
  publication_lead_minutes: 'khoảng an toàn trước giờ đăng',
  publication_paused: 'bỏ tạm dừng lịch đăng',
  public_upload_verified: 'xác minh quyền đặt lịch public',
  made_for_kids: 'lựa chọn dành cho trẻ em',
  metadata: 'metadata YouTube',
  final_mp4: 'file MP4',
  captions_srt: 'phụ đề SRT',
  thumbnail: 'thumbnail local',
  local_secret_store: 'kho bí mật DPAPI trên máy'
}

function formatPipeline(pipeline) {
  if (!pipeline) return ''
  const enabledSteps = Object.entries(PIPELINE_LABELS)
    .filter(([key]) => pipeline[key])
    .map(([, label]) => label)
  return enabledSteps.length ? enabledSteps.join(' → ') : 'Không có bước bổ sung'
}

function supportsAction(job, action) {
  if (action === 'cancel') return Boolean(job?.can_cancel)
  if (action === 'fallback_static') return Boolean(job?.can_flow_fallback_static)
  if (action === 'retry_new_flow_project') return Boolean(job?.can_flow_reset_project)
  return Boolean(job?.[`can_${action}`])
}

function isSelectable(job) {
  return BULK_ACTIONS.some(action => supportsAction(job, action))
}

function isWithinSnapshot(job, snapshotAt) {
  return !snapshotAt || !job?.created_at || job.created_at <= snapshotAt
}

function JobCenter({ onOpenVideo, refreshKey }) {
  const [jobs, setJobs] = useState([])
  const [page, setPage] = useState(1)
  const pageSize = 50
  const [counts, setCounts] = useState({ total: 0, active: 0, error: 0 })
  const [filteredTotal, setFilteredTotal] = useState(0)
  const [selectableTotal, setSelectableTotal] = useState(0)
  const [serverActionCounts, setServerActionCounts] = useState({
    retry: 0, pause: 0, resume: 0, cancel: 0, force_stop: 0
  })
  const [listSnapshotAt, setListSnapshotAt] = useState('')
  const [filter, setFilter] = useState('active')
  const [typeFilter, setTypeFilter] = useState('all')
  const [sortOrder, setSortOrder] = useState('start_desc')
  const [searchQuery, setSearchQuery] = useState('')
  const [debouncedSearchQuery, setDebouncedSearchQuery] = useState('')
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [bulkMessage, setBulkMessage] = useState('')
  const [actionId, setActionId] = useState('')
  const [selectedJobs, setSelectedJobs] = useState({})
  const [selectAllMatching, setSelectAllMatching] = useState(false)
  const [excludedJobs, setExcludedJobs] = useState({})
  const [selectionSnapshotAt, setSelectionSnapshotAt] = useState('')
  const [selectionSummary, setSelectionSummary] = useState(null)
  const requestIdRef = useRef(0)
  const selectAllCheckboxRef = useRef(null)
  const [drainMode, setDrainMode] = useState(() => {
    return readDrainModePreference()
      ? { enabled: true, running_jobs_count: 0 }
      : { enabled: false }
  })
  const [togglingDrainMode, setTogglingDrainMode] = useState(false)

  const toggleDrainMode = async (forceValue) => {
    const nextVal = typeof forceValue === 'boolean' ? forceValue : !drainMode?.enabled
    if (nextVal) {
      if (!window.confirm(
        'BẬT CHẾ ĐỘ CHẶN JOB MỚI (CHUẨN BỊ RESTART)?\n\n' +
        '• Các job đang chạy sẽ tiếp tục chạy cho tới khi hoàn tất 100%.\n' +
        '• Hàng đợi đóng lại: hệ thống KHÔNG nhận thêm bất kỳ job mới nào.\n' +
        '• Khi số job đang chạy về 0, bạn có thể chạy "run_nexus_restart.bat" an toàn.'
      )) {
        return
      }
    }
    setTogglingDrainMode(true)
    setError('')

    try {
      localStorage.setItem(DRAIN_MODE_STORAGE_KEY, String(nextVal))
    } catch {}

    const runningCount = jobs.filter(j => ['running', 'processing', 'in_progress'].includes(j.status)).length
    setDrainMode({
      enabled: nextVal,
      running_jobs_count: runningCount,
      safe_to_restart: nextVal && runningCount === 0,
      queued_jobs_count: jobs.filter(j => ['queued', 'retry_wait'].includes(j.status)).length
    })

    if (nextVal) {
      const queuedJobs = jobs.filter(j => j.status === 'queued')
      for (const qJob of queuedJobs) {
        try {
          await fetch(`${API_BASE}/api/jobs/${qJob.raw_id}/pause`, { method: 'POST' })
        } catch {}
      }
    }

    try {
      const response = await fetch(`${API_BASE}/api/system/drain-mode`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled: nextVal })
      })
      if (response.ok) {
        const data = await response.json()
        setDrainMode(data)
      }
    } catch {
      // Local state and queued jobs pausing handles pre-restart backend seamlessly
    } finally {
      setBulkMessage(
        nextVal
          ? '⏸ Đã kích hoạt Chặn nhận job mới. Hệ thống sẽ xả hết các job đang chạy để bạn restart an toàn.'
          : '▶ Đã tắt chặn job mới. Hàng đợi đã tiếp tục hoạt động bình thường.'
      )
      setTogglingDrainMode(false)
      await loadJobs()
    }
  }

  const clearSelection = useCallback(() => {
    setSelectedJobs({})
    setSelectAllMatching(false)
    setExcludedJobs({})
    setSelectionSnapshotAt('')
    setSelectionSummary(null)
  }, [])

  const handleOpenStudio = async (job) => {
    if (!job?.video_id) return
    try {
      const data = await openVideoStudioInGpm(job.video_id)
      setMessage(data.message || '🚀 Đã mở YouTube Studio trong GPM Profile!')
    } catch (err) {
      setMessage(`⚠️ Không thể mở Studio trong GPM: ${err.message}`)
    }
  }

  useEffect(() => {
    const timeoutId = setTimeout(
      () => setDebouncedSearchQuery(searchQuery.trim()),
      250
    )
    return () => clearTimeout(timeoutId)
  }, [searchQuery])

  const loadJobs = useCallback(async () => {
    const requestId = requestIdRef.current + 1
    requestIdRef.current = requestId
    try {
      const offset = (page - 1) * pageSize
      const params = new URLSearchParams({
        limit: String(pageSize),
        offset: String(offset)
      })
      if (debouncedSearchQuery) params.set('search', debouncedSearchQuery)
      if (filter !== 'all') params.set('status', filter)
      if (typeFilter !== 'all') params.set('job_type', typeFilter)
      if (sortOrder) params.set('sort_by', sortOrder)
      const response = await fetch(`${API_BASE}/api/jobs?${params.toString()}`)
      const data = await response.json()
      if (!response.ok) throw new Error(data.detail || `HTTP ${response.status}`)
      if (requestId !== requestIdRef.current) return
      const loadedJobs = Array.isArray(data.items) ? data.items : []
      setJobs(loadedJobs)
      setCounts(data.counts || { total: 0, active: 0, error: 0 })
      if (data.drain_mode) {
        setDrainMode(data.drain_mode)
        try {
          localStorage.setItem(DRAIN_MODE_STORAGE_KEY, String(Boolean(data.drain_mode.enabled)))
        } catch {}
      } else {
        const storedEnabled = localStorage.getItem(DRAIN_MODE_STORAGE_KEY) === 'true'
        const runningCount = loadedJobs.filter(j => ['running', 'processing', 'in_progress'].includes(j.status)).length
        if (storedEnabled) {
          setDrainMode({
            enabled: true,
            running_jobs_count: runningCount,
            safe_to_restart: runningCount === 0,
            queued_jobs_count: loadedJobs.filter(j => ['queued', 'retry_wait'].includes(j.status)).length
          })
        }
      }
      setFilteredTotal(Number(data.filtered_total) || 0)
      setSelectableTotal(Number(data.selectable_total) || 0)
      setServerActionCounts({
        retry: Number(data.action_counts?.retry) || 0,
        pause: Number(data.action_counts?.pause) || 0,
        resume: Number(data.action_counts?.resume) || 0,
        cancel: Number(data.action_counts?.cancel) || 0,
        force_stop: Number(data.action_counts?.force_stop) || 0
      })
      setListSnapshotAt(data.snapshot_at || '')
      const loadedById = new Map(loadedJobs.map(job => [job.id, job]))
      const loadedComplete = (Number(data.filtered_total) || 0) <= loadedJobs.length
      setSelectedJobs(previous => Object.fromEntries(
        Object.entries(previous)
          .filter(([jobId]) => loadedById.has(jobId) || !loadedComplete)
          .map(([jobId, job]) => [jobId, loadedById.get(jobId) || job])
          .filter(([, job]) => isSelectable(job))
      ))
      setExcludedJobs(previous => Object.fromEntries(
        Object.entries(previous)
          .filter(([jobId]) => (
            (loadedById.has(jobId) || !loadedComplete) &&
            (!loadedById.has(jobId) || isSelectable(loadedById.get(jobId)))
          ))
          .map(([jobId, job]) => [jobId, loadedById.get(jobId) || job])
      ))
      setError('')
    } catch (loadError) {
      if (requestId !== requestIdRef.current) return
      setError(`Không thể tải danh sách job: ${loadError.message}`)
    } finally {
      if (requestId === requestIdRef.current) setLoading(false)
    }
  }, [debouncedSearchQuery, filter, page, pageSize, sortOrder, typeFilter])

  useEffect(() => {
    setLoading(true)
    loadJobs()
  }, [loadJobs, refreshKey])

  const hasPollableJobs = useMemo(
    () => counts.active > 0,
    [counts.active]
  )

  useEffect(() => {
    if (!hasPollableJobs) return undefined
    const intervalId = setInterval(loadJobs, 2500)
    return () => clearInterval(intervalId)
  }, [hasPollableJobs, loadJobs])

  const filteredJobs = jobs
  const totalPages = Math.max(1, Math.ceil((filteredTotal || 0) / pageSize))
  const startItem = filteredTotal === 0 ? 0 : (page - 1) * pageSize + 1
  const endItem = Math.min(page * pageSize, filteredTotal)

  const renderPagination = () => (
    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: '12px', padding: '12px 16px', background: '#161616', borderRadius: '8px', border: '1px solid #333' }}>
      <div style={{ color: '#aaa', fontSize: '0.86em' }}>
        {filteredTotal > 0 ? (
          <>Hiển thị <strong style={{ color: '#fff' }}>{startItem} - {endItem}</strong> trong tổng số <strong style={{ color: '#a970ff' }}>{filteredTotal}</strong> job</>
        ) : (
          'Không có job nào'
        )}
      </div>
      {totalPages > 1 && (
        <div style={{ display: 'flex', alignItems: 'center', gap: '6px' }}>
          <button
            type="button"
            className="btn-secondary"
            disabled={page <= 1 || Boolean(actionId)}
            onClick={() => setPage(1)}
            style={{ padding: '6px 12px', fontSize: '0.85em', width: 'auto' }}
            title="Trang đầu"
          >
            «
          </button>
          <button
            type="button"
            className="btn-secondary"
            disabled={page <= 1 || Boolean(actionId)}
            onClick={() => setPage(p => Math.max(1, p - 1))}
            style={{ padding: '6px 14px', fontSize: '0.85em', width: 'auto' }}
          >
            ‹ Trước
          </button>
          <span style={{ color: '#eee', fontWeight: '600', fontSize: '0.85em', padding: '0 8px' }}>
            Trang {page} / {totalPages}
          </span>
          <button
            type="button"
            className="btn-secondary"
            disabled={page >= totalPages || Boolean(actionId)}
            onClick={() => setPage(p => Math.min(totalPages, p + 1))}
            style={{ padding: '6px 14px', fontSize: '0.85em', width: 'auto' }}
          >
            Sau ›
          </button>
          <button
            type="button"
            className="btn-secondary"
            disabled={page >= totalPages || Boolean(actionId)}
            onClick={() => setPage(totalPages)}
            style={{ padding: '6px 12px', fontSize: '0.85em', width: 'auto' }}
            title="Trang cuối"
          >
            »
          </button>
        </div>
      )}
    </div>
  )

  const selectedJobItems = useMemo(
    () => Object.values(selectedJobs),
    [selectedJobs]
  )
  const excludedJobItems = useMemo(
    () => Object.values(excludedJobs),
    [excludedJobs]
  )
  const selectedCount = selectAllMatching
    ? Math.max(0, (selectionSummary?.selectableTotal || 0) - excludedJobItems.length)
    : selectedJobItems.length
  const displayedSelectableTotal = selectAllMatching
    ? selectionSummary?.selectableTotal || 0
    : selectableTotal
  const bulkActionCounts = useMemo(() => Object.fromEntries(
    BULK_ACTIONS.map(action => {
      const count = selectAllMatching
        ? Math.max(
            0,
            (selectionSummary?.actionCounts?.[action] || 0) - excludedJobItems.filter(
              job => supportsAction(job, action)
            ).length
          )
        : selectedJobItems.filter(job => supportsAction(job, action)).length
      return [action, count]
    })
  ), [excludedJobItems, selectAllMatching, selectedJobItems, selectionSummary])

  useEffect(() => {
    if (!selectAllCheckboxRef.current) return
    selectAllCheckboxRef.current.indeterminate = (
      (!selectAllMatching && selectedCount > 0) ||
      (selectAllMatching && selectedCount > 0 && selectedCount < displayedSelectableTotal)
    )
  }, [displayedSelectableTotal, selectAllMatching, selectedCount])

  const isJobSelected = job => (
    selectAllMatching
      ? isSelectable(job) &&
        isWithinSnapshot(job, selectionSnapshotAt) &&
        !excludedJobs[job.id]
      : Boolean(selectedJobs[job.id])
  )

  const toggleJobSelection = job => {
    if (
      !isSelectable(job) ||
      actionId ||
      (selectAllMatching && !isWithinSnapshot(job, selectionSnapshotAt))
    ) return
    setBulkMessage('')
    if (selectAllMatching) {
      setExcludedJobs(previous => {
        const next = { ...previous }
        if (next[job.id]) delete next[job.id]
        else next[job.id] = job
        return next
      })
      return
    }
    setSelectedJobs(previous => {
      const next = { ...previous }
      if (next[job.id]) delete next[job.id]
      else next[job.id] = job
      return next
    })
  }

  const toggleSelectAll = event => {
    if (actionId || !displayedSelectableTotal) return
    setBulkMessage('')
    if (!event.target.checked) {
      clearSelection()
      return
    }
    setSelectedJobs({})
    setExcludedJobs({})
    setSelectAllMatching(true)
    setSelectionSnapshotAt(listSnapshotAt)
    setSelectionSummary({
      selectableTotal,
      actionCounts: serverActionCounts
    })
  }

  const runBulkAction = async action => {
    const actionCount = bulkActionCounts[action] || 0
    if (!actionCount || actionId) return
    const meta = BULK_ACTION_META[action]
    if (!window.confirm(
      `${meta.label} ${actionCount} job phù hợp? ` +
      'Các job không tương thích hoặc đã đổi trạng thái sẽ được bỏ qua.'
    )) return

    setActionId(`bulk:${action}`)
    setError('')
    setBulkMessage('')
    try {
      const payload = selectAllMatching
        ? {
            action,
            mode: 'all_matching',
            excluded_job_ids: Object.keys(excludedJobs),
            status: filter,
            job_type: typeFilter,
            search: debouncedSearchQuery,
            snapshot_at: selectionSnapshotAt
          }
        : {
            action,
            mode: 'explicit',
            job_ids: Object.keys(selectedJobs)
          }
      const response = await fetch(`${API_BASE}/api/jobs/bulk-action`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      })
      const data = await response.json()
      if (!response.ok || data.success === false) {
        throw new Error(data.detail || data.error || `HTTP ${response.status}`)
      }
      const summary = [
        `Đã ${meta.pastLabel} ${data.succeeded || 0} job`,
        data.skipped ? `bỏ qua ${data.skipped}` : '',
        data.failed ? `thất bại ${data.failed}` : ''
      ].filter(Boolean).join(' · ')
      const firstFailure = data.failures?.[0]?.error
      setBulkMessage(`${data.failed ? '⚠️' : '✅'} ${summary}${
        firstFailure ? ` · ${firstFailure}` : ''
      }`)
      clearSelection()
      await loadJobs()
    } catch (actionError) {
      setError(actionError.message)
    } finally {
      setActionId('')
    }
  }

  const runAction = async (job, action) => {
    if (action === 'resume' && job.attention_details?.kind === 'flow_scene_failure') {
      const sceneNumbers = (job.attention_details.failed_scenes || [])
        .map(scene => scene.scene_number)
        .join(', ')
      if (!window.confirm(
        `Thử lại cảnh ${sceneNumbers || 'lỗi'} trên Canvas hiện tại?\n\n` +
        'Hành động này mở một chu kỳ mới, tối đa 5 lượt gửi Google Flow cho mỗi cảnh lỗi và có thể dùng quota.'
      )) return
    }
    if (action === 'retry_new_flow_project' && job.attention_details?.kind === 'flow_scene_failure') {
      if (!window.confirm(
        'Đổi sang Canvas Google Flow mới và thử lại các cảnh lỗi?\n\n' +
        'Mọi ảnh/video đã hoàn tất vẫn được giữ nguyên; thao tác mới có thể dùng quota.'
      )) return
    }
    if (action === 'force_stop') {
      if (!window.confirm(`⚠️ BẠN CÓ CHẮC MUỐN DỪNG NGAY LẬP TỨC?\n\nJob: "${job.title || job.id}"\n\nHành động này sẽ ngắt toàn bộ tiến trình con (FFmpeg/ChatGPT worker/download) và hủy job ngay lập tức!`)) {
        return
      }
    }
    setActionId(`${job.id}:${action}`)
    setBulkMessage('')
    try {
      let endpoint = ''
      if (action === 'force_stop') {
        endpoint = `/api/jobs/${job.raw_id}/force-stop`
      } else if (action === 'fallback_static') {
        endpoint = `/api/jobs/${job.raw_id}/fallback-static`
      } else if (action === 'retry_new_flow_project') {
        endpoint = `/api/jobs/${job.raw_id}/retry-new-flow-project`
      } else if (job.type === 'youtube_download') {
        endpoint = `/api/youtube-download/jobs/${job.raw_id}/${action}`
      } else {
        endpoint = `/api/jobs/${job.raw_id}/${action}`
      }
      const response = await fetch(`${API_BASE}${endpoint}`, { method: 'POST' })
      const data = await response.json()
      if (!response.ok || data.success === false) {
        throw new Error(data.detail || data.error || `HTTP ${response.status}`)
      }
      if (selectAllMatching) {
        setExcludedJobs(previous => ({ ...previous, [job.id]: job }))
      } else {
        setSelectedJobs(previous => {
          const next = { ...previous }
          delete next[job.id]
          return next
        })
      }
      setBulkMessage(`✅ Đã gửi yêu cầu ${BULK_ACTION_META[action]?.pastLabel || action} cho job "${job.title || job.id}"`)
      setError('')
      await loadJobs()
    } catch (actionError) {
      setError(`Lỗi ${BULK_ACTION_META[action]?.pastLabel || action} job: ${actionError.message}`)
    } finally {
      setActionId('')
    }
  }

  return (
    <>
      <h1 className="hero-title">Trung tâm Job</h1>
      <p className="hero-subtitle">
        Theo dõi hàng đợi tạo video, audio, ChatGPT và tải YouTube tại một nơi.
      </p>

      <SystemCleanupPanel />

      <div className="result-panel" style={{ padding: '13px 16px', marginTop: '24px' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: '10px' }}>
          <span aria-hidden="true" style={{ color: '#999' }}>⌕</span>
          <input
            aria-label="Tìm job theo video"
            type="search"
            value={searchQuery}
            disabled={Boolean(actionId)}
            onChange={event => {
              clearSelection()
              setSearchQuery(event.target.value)
              setPage(1)
            }}
            placeholder="Tìm theo tiêu đề, link YouTube, mã video hoặc mã job..."
            style={{
              flex: 1, minWidth: 0, border: 0, outline: 0,
              background: 'transparent', color: '#fff', fontSize: '0.98em'
            }}
          />
          {searchQuery && (
            <button
              type="button"
              aria-label="Xóa nội dung tìm kiếm"
              className="btn-secondary"
              disabled={Boolean(actionId)}
              onClick={() => {
                clearSelection()
                setSearchQuery('')
                setPage(1)
              }}
              style={{ width: 'auto', padding: '5px 10px' }}
            >
              ×
            </button>
          )}
        </div>
        <div style={{ color: '#777', fontSize: '0.78em', marginTop: '6px' }}>
          Tìm cả tiêu đề trước/sau khi tạo và từng video trong job tải kênh.
          {searchQuery.trim() && searchQuery.trim() === debouncedSearchQuery
            ? ` · Tìm thấy ${filteredTotal || 0} job`
            : searchQuery.trim() ? ' · Đang tìm...' : ''}
        </div>
      </div>

      <div style={{ display: 'flex', gap: '12px', flexWrap: 'wrap', margin: '14px 0 24px' }}>
        {[
          ['all', `Tất cả ${counts.total || 0}`],
          ['active', `Đang xử lý ${counts.active || 0}`],
          ['error', `Lỗi ${counts.error || 0}`]
        ].map(([value, label]) => (
          <button
            key={value}
            className={filter === value ? 'btn-run' : 'btn-secondary'}
            disabled={Boolean(actionId)}
            onClick={() => {
              clearSelection()
              setFilter(value)
              setPage(1)
            }}
            style={{ padding: '9px 16px', width: 'auto' }}
          >
            {label}
          </button>
        ))}
        <select
          aria-label="Lọc loại job"
          value={typeFilter}
          disabled={Boolean(actionId)}
          onChange={event => {
            clearSelection()
            setTypeFilter(event.target.value)
            setPage(1)
          }}
          style={{
            padding: '9px 14px', borderRadius: '7px', border: '1px solid #555',
            background: '#191919', color: '#eee', fontWeight: '600'
          }}
        >
          <option value="all">Mọi loại job</option>
          <option value="video_generation">Tạo video</option>
          <option value="script_body_regeneration">Tạo lại toàn bộ lời đọc</option>
          <option value="short_video_generation">Tạo Short Video</option>
          <option value="full_movie_merge">Ghép phim Full</option>
          <option value="full_movie_thumbnail">Tạo thumbnail phim</option>
          <option value="audio_review">Kiểm duyệt audio</option>
          <option value="audio">Tạo audio</option>
          <option value="visual_scene_plan">Lập kế hoạch cảnh</option>
          <option value="flow_media_generation">Tạo media Google Flow</option>
          <option value="muse_media_generation">Tạo media Muse AI</option>
          <option value="video_render">Dựng video MP4</option>
          <option value="video_qc">Kiểm tra chất lượng video</option>
          <option value="youtube_publish">Upload / đặt lịch YouTube</option>
          <option value="competitor_scan">Quét đối thủ</option>
          <option value="youtube_download">Tải YouTube</option>
          <option value="chatgpt">Tác vụ ChatGPT</option>
          <option value="comment_sync">Đồng bộ bình luận</option>
          <option value="comment_draft">Soạn trả lời bình luận</option>
          <option value="comment_publish">Đăng trả lời bình luận</option>
          <option value="youtube_pinned_comment">Đăng &amp; ghim bình luận</option>
          <option value="comment_video_import">Khởi tạo Chat cho video cũ</option>
          <option value="fb_crosspost">Đăng chéo Facebook</option>
          <option value="fb_crosspost_sync">Đồng bộ video Facebook</option>
          <option value="thumbnail_generation">Sinh ảnh Thumbnail</option>
          <option value="tiktok_publish">Đăng video TikTok</option>
          <option value="trust_builder_session">Trust Builder</option>
        </select>
        <select
          aria-label="Sắp xếp danh sách job"
          value={sortOrder}
          disabled={Boolean(actionId)}
          onChange={event => {
            clearSelection()
            setSortOrder(event.target.value)
            setPage(1)
          }}
          style={{
            padding: '9px 14px', borderRadius: '7px', border: '1px solid #555',
            background: '#191919', color: '#eee', fontWeight: '600'
          }}
        >
          <option value="start_desc">Bắt đầu: Mới nhất trước</option>
          <option value="start_asc">Bắt đầu: Cũ nhất trước</option>
          <option value="created_desc">Thời gian tạo: Mới nhất</option>
          <option value="created_asc">Thời gian tạo: Cũ nhất</option>
          <option value="updated_desc">Cập nhật: Mới nhất</option>
          <option value="updated_asc">Cập nhật: Cũ nhất</option>
          <option value="active_first">Đang xử lý lên đầu (Active first)</option>
        </select>
        <div style={{ marginLeft: 'auto', display: 'flex', alignItems: 'center', gap: '10px', flexWrap: 'wrap' }}>
          <button
            type="button"
            disabled={Boolean(actionId) || togglingDrainMode}
            onClick={() => toggleDrainMode()}
            title={
              drainMode?.enabled
                ? 'Chế độ Chặn job mới ĐANG BẬT. Nhấn để TẮT và cho phép nhận job bình thường.'
                : 'Chế độ Chặn job mới ĐANG TẮT. Nhấn để BẬT chế độ chuẩn bị Restart (các job đang chạy không bị ảnh hưởng).'
            }
            style={{
              padding: '7px 14px',
              width: 'auto',
              borderRadius: '8px',
              fontWeight: 600,
              fontSize: '0.88em',
              cursor: 'pointer',
              display: 'flex',
              alignItems: 'center',
              gap: '10px',
              transition: 'all 0.25s cubic-bezier(0.4, 0, 0.2, 1)',
              ...(drainMode?.enabled
                ? {
                    background: drainMode?.safe_to_restart
                      ? 'linear-gradient(135deg, rgba(16, 185, 129, 0.2) 0%, rgba(5, 150, 105, 0.3) 100%)'
                      : 'linear-gradient(135deg, rgba(245, 158, 11, 0.2) 0%, rgba(217, 119, 6, 0.3) 100%)',
                    color: '#fff',
                    border: drainMode?.safe_to_restart
                      ? '1px solid #10b981'
                      : '1px solid #f59e0b',
                    boxShadow: drainMode?.safe_to_restart
                      ? '0 0 16px rgba(16, 185, 129, 0.5)'
                      : '0 0 16px rgba(245, 158, 11, 0.5)',
                  }
                : {
                    background: '#1c1c1c',
                    border: '1px solid #444',
                    color: '#ccc',
                  }),
            }}
          >
            {/* Status Pill Badge */}
            {drainMode?.enabled ? (
              drainMode?.safe_to_restart ? (
                <span
                  style={{
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: '4px',
                    padding: '2px 8px',
                    borderRadius: '4px',
                    fontSize: '0.78em',
                    fontWeight: 800,
                    letterSpacing: '0.05em',
                    background: '#059669',
                    color: '#fff',
                    boxShadow: '0 0 8px rgba(16, 185, 129, 0.8)',
                  }}
                >
                  <span style={{ fontSize: '0.85em' }}>●</span> ĐÃ SẴN SÀNG
                </span>
              ) : (
                <span
                  style={{
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: '4px',
                    padding: '2px 8px',
                    borderRadius: '4px',
                    fontSize: '0.78em',
                    fontWeight: 800,
                    letterSpacing: '0.05em',
                    background: '#d97706',
                    color: '#fff',
                    boxShadow: '0 0 8px rgba(245, 158, 11, 0.8)',
                  }}
                >
                  <span style={{ fontSize: '0.85em' }}>●</span> ĐÃ BẬT
                </span>
              )
            ) : (
              <span
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: '4px',
                  padding: '2px 8px',
                  borderRadius: '4px',
                  fontSize: '0.78em',
                  fontWeight: 800,
                  letterSpacing: '0.05em',
                  background: '#2f2f2f',
                  color: '#999',
                  border: '1px solid #4f4f4f',
                }}
              >
                <span style={{ fontSize: '0.85em' }}>○</span> ĐANG TẮT
              </span>
            )}

            {/* Label and Details */}
            {drainMode?.enabled ? (
              drainMode?.safe_to_restart ? (
                <span style={{ color: '#34d399', fontWeight: 700 }}>
                  Sẵn sàng Restart ({drainMode.running_jobs_count || 0} job chạy)
                </span>
              ) : (
                <span style={{ color: '#fef08a', fontWeight: 700 }}>
                  Đang chặn job mới ({drainMode.running_jobs_count || 0} đang chạy)
                </span>
              )
            ) : (
              <span style={{ color: '#ddd' }}>
                Chặn job mới (Chờ Restart)
              </span>
            )}
          </button>

          <button
            className="btn-secondary"
            disabled={Boolean(actionId)}
            onClick={loadJobs}
            style={{ padding: '9px 16px', width: 'auto' }}
          >
            ↻ Làm mới
          </button>
        </div>
      </div>

      {drainMode?.enabled && (
        <div
          style={{
            margin: '0 0 18px 0',
            padding: '12px 18px',
            borderRadius: '8px',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: '14px',
            flexWrap: 'wrap',
            background: drainMode?.safe_to_restart
              ? 'rgba(16, 185, 129, 0.12)'
              : 'rgba(245, 158, 11, 0.12)',
            border: drainMode?.safe_to_restart
              ? '1px solid rgba(16, 185, 129, 0.4)'
              : '1px solid rgba(245, 158, 11, 0.4)',
            boxShadow: '0 4px 16px rgba(0,0,0,0.2)',
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: '12px', minWidth: '260px', flex: 1 }}>
            <span style={{ fontSize: '1.4em' }}>
              {drainMode?.safe_to_restart ? '🟢' : '⏳'}
            </span>
            <div>
              <div
                style={{
                  fontWeight: '700',
                  fontSize: '0.98em',
                  color: drainMode?.safe_to_restart ? '#34d399' : '#fbbf24',
                }}
              >
                {drainMode?.safe_to_restart
                  ? 'Hệ thống đã IDLE hoàn toàn — Đã sẵn sàng Restart!'
                  : `Đang ở chế độ Chờ Restart — Đang đợi ${drainMode?.running_jobs_count || 0} job hoàn tất...`}
              </div>
              <div style={{ fontSize: '0.84em', color: '#ccc', marginTop: '3px' }}>
                {drainMode?.safe_to_restart
                  ? 'Tất cả job đang chạy đã kết thúc. Hàng đợi đã khóa an toàn. Bạn có thể chạy "run_nexus_restart.bat" ngay bây giờ.'
                  : 'Các job đang chạy tiếp tục xử lý bình thường. Các worker đã bị chặn không nhận thêm job mới.'}
              </div>
            </div>
          </div>
          <button
            type="button"
            className="btn-secondary"
            disabled={togglingDrainMode}
            onClick={() => toggleDrainMode(false)}
            style={{
              padding: '7px 14px',
              fontSize: '0.86em',
              width: 'auto',
              whiteSpace: 'nowrap',
              background: '#2a2a2a',
              borderColor: '#666',
            }}
          >
            Hủy chặn & Tiếp tục nhận job
          </button>
        </div>
      )}

      <div className="result-panel" style={{ padding: '12px 16px', marginBottom: '16px' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: '12px', flexWrap: 'wrap' }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: '8px', color: '#ddd', cursor: displayedSelectableTotal ? 'pointer' : 'default' }}>
            <input
              ref={selectAllCheckboxRef}
              type="checkbox"
              checked={selectAllMatching && excludedJobItems.length === 0}
              disabled={!displayedSelectableTotal || Boolean(actionId)}
              onChange={toggleSelectAll}
            />
            Chọn tất cả job có thể thao tác ({displayedSelectableTotal})
          </label>
          {selectedCount > 0 && (
            <>
              <strong style={{ color: '#a970ff' }}>
                Đã chọn {selectedCount}{selectAllMatching ? ' trên toàn bộ kết quả' : ''}
              </strong>
              <div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap', marginLeft: 'auto' }}>
                {BULK_ACTIONS.map(action => {
                  const actionCount = bulkActionCounts[action] || 0
                  const meta = BULK_ACTION_META[action]
                  return (
                    <button
                      key={action}
                      className={action === 'retry' ? 'btn-run' : 'btn-secondary'}
                      disabled={Boolean(actionId) || !actionCount}
                      onClick={() => runBulkAction(action)}
                      style={{
                        width: 'auto', padding: '8px 12px',
                        color: action === 'cancel' || action === 'force_stop' ? '#ff6b6b' : undefined,
                        background: action === 'force_stop' ? '#331515' : undefined,
                        borderColor: action === 'force_stop' ? '#ff4d4f' : undefined,
                        fontWeight: action === 'force_stop' ? '600' : undefined
                      }}
                    >
                      {action === 'force_stop' ? '⏹️ ' : ''}{meta.label} ({actionCount})
                    </button>
                  )
                })}
                <button
                  className="btn-secondary"
                  disabled={Boolean(actionId)}
                  onClick={clearSelection}
                  style={{ width: 'auto', padding: '8px 12px' }}
                >
                  Bỏ chọn
                </button>
              </div>
            </>
          )}
        </div>
        {selectAllMatching && (
          <div style={{ color: '#888', fontSize: '0.8em', marginTop: '7px' }}>
            Lựa chọn bao gồm cả job phù hợp chưa tải lên màn hình và không bao gồm job tạo sau thời điểm chọn.
          </div>
        )}
      </div>

      {error && <div style={{ color: '#ff6b6b', marginBottom: '16px' }}>{error}</div>}
      {bulkMessage && <div style={{ color: bulkMessage.startsWith('✅') ? '#4dd0e1' : '#f5b041', marginBottom: '16px' }}>{bulkMessage}</div>}
      {loading ? (
        <div className="result-panel">Đang tải danh sách job...</div>
      ) : filteredJobs.length === 0 ? (
        <div className="result-panel" style={{ color: '#888' }}>Không có job phù hợp.</div>
      ) : (
        <>
          {renderPagination()}
          <div style={{ display: 'grid', gap: '12px', marginTop: '12px', marginBottom: '12px' }}>
          {filteredJobs.map(job => {
            const rawDisplayStatus = job.display_status || job.status
            const displayStatus = rawDisplayStatus === 'completed' ? 'done' : rawDisplayStatus === 'failed' ? 'error' : rawDisplayStatus
            const isCastingAttention = displayStatus === 'paused' && job.attention_required === 'auto_cast'
            const isFlowSceneAttention = displayStatus === 'paused' && job.attention_details?.kind === 'flow_scene_failure'
            const isPinnedCommentPinRetry = job.type === 'youtube_pinned_comment' && job.status === 'retry_wait' && job.publish_stage === 'posted'
            const status = (
              isFlowSceneAttention
                ? { label: 'Cần thử lại cảnh Flow', color: '#f1c40f' }
              : isCastingAttention
                ? { label: 'Cần duyệt casting', color: '#f1c40f' }
              : displayStatus === 'paused' && job.attention_required === 'chatgpt_verification'
                ? job.automatic_login === 'pending'
                  ? { label: 'Đang Auto Login', color: '#4dd0e1' }
                  : { label: 'Cần xác minh ChatGPT', color: '#f1c40f' }
                : displayStatus === 'paused' && job.attention_required === 'muse_login_required'
                  ? job.automatic_muse_login === 'pending'
                    ? { label: 'Đang tự đăng nhập Muse', color: '#4dd0e1' }
                    : { label: 'Cần đăng nhập Muse', color: '#f1c40f' }
                : displayStatus === 'paused' && ['youtube_browser_cdp', 'fb_browser_cdp'].includes(job.attention_required)
                  ? { label: 'Chờ Profile CDP', color: '#f1c40f' }
                : displayStatus === 'paused' && job.attention_required === 'fb_browser_review'
                  ? { label: 'Cần kiểm tra Facebook', color: '#f1c40f' }
                : displayStatus === 'paused' && job.attention_required?.startsWith('youtube_')
                  ? job.missing_configuration?.length > 0
                    ? { label: 'Cần cấu hình', color: '#f1c40f' }
                    : { label: 'Chờ tiếp tục', color: '#4dd0e1' }
                : isPinnedCommentPinRetry
                  ? { label: 'Đang chờ ghim lại', color: '#4dd0e1' }
                : ['comment_publish', 'youtube_pinned_comment'].includes(job.type) && job.status === 'retry_wait'
                ? { label: 'Đã hẹn đăng', color: '#4dd0e1' }
                : STATUS_META[displayStatus] || STATUS_META.error
            )
            return (
              <div key={job.id} className="result-panel" style={{ padding: '18px 20px' }}>
                <div style={{ display: 'flex', gap: '12px', alignItems: 'flex-start', flexWrap: 'wrap' }}>
                  <input
                    type="checkbox"
                    aria-label={`Chọn job ${job.title || job.id}`}
                    checked={isJobSelected(job)}
                    disabled={
                      !isSelectable(job) ||
                      Boolean(actionId) ||
                      (selectAllMatching && !isWithinSnapshot(job, selectionSnapshotAt))
                    }
                    onChange={() => toggleJobSelection(job)}
                    title={isSelectable(job) ? 'Chọn job để thao tác hàng loạt' : 'Job này không có thao tác khả dụng'}
                    style={{ marginTop: '3px' }}
                  />
                  <div style={{ flex: 1, minWidth: '260px' }}>
                    <div style={{ display: 'flex', gap: '9px', alignItems: 'center', flexWrap: 'wrap' }}>
                      <strong style={{ color: '#fff' }}>{job.type_label}</strong>
                      <span style={{ color: status.color, border: `1px solid ${status.color}`, borderRadius: '12px', padding: '2px 9px', fontSize: '0.78em' }}>
                        {status.label}
                      </span>
                      {job.upload_method && (
                        <span style={{
                          color: job.upload_method === 'browser' ? '#38bdf8' : '#f59e0b',
                          border: `1px solid ${job.upload_method === 'browser' ? 'rgba(56, 189, 248, 0.4)' : 'rgba(245, 158, 11, 0.4)'}`,
                          borderRadius: '12px',
                          padding: '2px 8px',
                          fontSize: '0.76em',
                          background: job.upload_method === 'browser' ? 'rgba(56, 189, 248, 0.1)' : 'rgba(245, 158, 11, 0.1)'
                        }}>
                          {job.upload_method === 'browser' ? '🌐 Trình duyệt GPM' : '🔌 YouTube Data API'}
                        </span>
                      )}
                      {job.queue_position && (
                        <span style={{ color: '#f39c12', fontSize: '0.82em' }}>
                          Vị trí #{job.queue_position}
                        </span>
                      )}
                    </div>
                    <div title={job.title} style={{ color: '#ddd', marginTop: '9px', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                      {job.title || job.id}
                    </div>
                    <div style={{ color: '#999', marginTop: '7px', fontSize: '0.86em' }}>
                      {job.progress || 'Chưa có cập nhật'}
                    </div>
                    {job.type === 'audio_review' && Array.isArray(job.review_required) && job.review_required.length > 0 && (
                      <details style={{ marginTop: '9px', color: '#f5b041', fontSize: '0.84em' }}>
                        <summary>Xem {job.review_required.length} vấn đề cần sửa</summary>
                        {job.review_required.map((item, index) => {
                          const location = [
                            item.section,
                            Number.isInteger(item.paragraph_index) ? `đoạn ${item.paragraph_index + 1}` : ''
                          ].filter(Boolean).join(' · ')
                          return (
                            <div key={`${item.code || 'review'}-${index}`} style={{ marginTop: '8px', paddingLeft: '10px', borderLeft: '2px solid rgba(245,176,65,0.45)' }}>
                              <div>{location ? `${location}: ` : ''}{item.message}</div>
                              {item.preview && (
                                <div style={{ color: '#bbb', marginTop: '3px', whiteSpace: 'pre-wrap' }}>{item.preview}</div>
                              )}
                            </div>
                          )
                        })}
                      </details>
                    )}
                    {Number(job.intro_video_summary?.fallback_count || 0) > 0 && (
                      <div
                        role="status"
                        data-testid="intro-video-fallback-warning"
                        style={{
                          color: '#facc15',
                          background: 'rgba(250, 204, 21, 0.08)',
                          border: '1px solid rgba(250, 204, 21, 0.35)',
                          borderRadius: '8px',
                          marginTop: '9px',
                          padding: '8px 10px',
                          fontSize: '0.84em'
                        }}
                      >
                        <strong>
                          ⚠ Intro {Number(job.intro_video_summary.generated_count || 0)}/
                          {Number(job.intro_video_summary.requested_count || 0)} clip ·{' '}
                          {Number(job.intro_video_summary.fallback_count || 0)} cảnh dùng ảnh tĩnh
                        </strong>
                        {job.intro_video_summary.fallback_scenes?.length > 0 && (
                          <div style={{ marginTop: '4px', color: '#fde68a' }}>
                            Cảnh fallback: {job.intro_video_summary.fallback_scenes
                              .map(scene => Number(scene.scene_index) + 1)
                              .join(', ')}
                          </div>
                        )}
                      </div>
                    )}
                    {Number(job.intro_video_summary?.short_clip_count || 0) > 0 && (
                      <div
                        role="status"
                        data-testid="intro-video-duration-warning"
                        style={{
                          color: '#facc15',
                          background: 'rgba(250, 204, 21, 0.08)',
                          border: '1px solid rgba(250, 204, 21, 0.35)',
                          borderRadius: '8px',
                          marginTop: '9px',
                          padding: '8px 10px',
                          fontSize: '0.84em'
                        }}
                      >
                        <strong>
                          ⚠ {Number(job.intro_video_summary.short_clip_count || 0)} clip intro vẫn ngắn sau khi thử lại · sẽ được kéo dài khi render
                        </strong>
                        {job.intro_video_summary.short_clip_scenes?.length > 0 && (
                          <div style={{ marginTop: '4px', color: '#fde68a' }}>
                            {job.intro_video_summary.short_clip_scenes.map(scene => (
                              `Cảnh ${Number(scene.scene_index) + 1}: ${Number(scene.source_seconds).toFixed(1)}/${Number(scene.target_seconds).toFixed(1)} giây`
                            )).join(' · ')}
                          </div>
                        )}
                      </div>
                    )}
                    {job.publish_stage && (
                      <div style={{ color: '#76d7c4', marginTop: '6px', fontSize: '0.8em' }}>
                        Bước YouTube: {PUBLISH_STAGE_LABELS[job.publish_stage] || job.publish_stage}
                        {Number.isFinite(job.upload_percent) ? ` · ${job.upload_percent}%` : ''}
                      </div>
                    )}
                    {job.type === 'video_generation' && job.pipeline && (
                      <div style={{ color: '#b794f6', marginTop: '6px', fontSize: '0.8em' }}>
                        Pipeline: Kịch bản lõi → {formatPipeline(job.pipeline)}
                      </div>
                    )}
                    {(job.type === 'audio' || job.type === 'video_generation') && job.voice_id && (
                      <div style={{ color: '#76d7c4', marginTop: '6px', fontSize: '0.8em' }}>
                        TTS: {job.tts_provider_id === 'omnivoice' ? 'OmniVoice' : 'Genmax'} · {job.voice_name || job.voice_id}
                        {job.voice_revision ? ` · revision ${job.voice_revision}` : ''}
                      </div>
                    )}
                    <div style={{ color: '#666', marginTop: '6px', fontSize: '0.78em' }}>
                      Tạo: {formatDate(job.created_at)}
                      {job.started_at && job.started_at !== job.created_at ? ` · Bắt đầu: ${formatDate(job.started_at)}` : ''}
                      {job.attempt ? ` · Lần chạy ${job.attempt}` : ''}
                    </div>
                    {job.processing_poll_count > 0 && job.publish_stage === 'processing' && (
                      <div style={{ color: '#4dd0e1', marginTop: '6px', fontSize: '0.8em' }}>
                        Đã kiểm tra processing {job.processing_poll_count} lần · timeout an toàn 24 giờ
                      </div>
                    )}
                    {job.type === 'flow_media_generation' && job.reconcile_pending_count > 0 && (
                      <div style={{ color: '#4dd0e1', marginTop: '6px', fontSize: '0.8em' }}>
                        {job.flow_media_progress?.phase === 'images'
                          ? `Đối soát ảnh Flow: ${(job.pending_image_scene_indices || []).length} ảnh đang chờ · ${job.reconcile_poll_count || 0} lượt kiểm tra`
                          : job.flow_media_progress?.phase === 'videos'
                            ? `Đối soát video Flow: ${(job.pending_video_scene_indices || job.pending_scene_indices || []).length} video đang chờ · ${job.reconcile_poll_count || 0} lượt kiểm tra`
                            : `Đối soát Flow: ${(job.pending_image_scene_indices || []).length} ảnh, ${(job.pending_video_scene_indices || job.pending_scene_indices || []).length} video đang chờ · ${job.reconcile_poll_count || 0} lượt kiểm tra`}
                      </div>
                    )}
                    {job.type !== 'flow_media_generation' && job.notification?.retry_active && job.recovery_count > 0 && !(job.processing_poll_count > 0 && job.publish_stage === 'processing') && (
                      <div style={{ color: '#4dd0e1', marginTop: '6px', fontSize: '0.8em' }}>
                        Tự phục hồi: {job.recovery_count}
                        {Number(job.recovery_limit) > 0 ? `/${Number(job.recovery_limit)}` : ' lần'}
                        {job.notification?.resume_step_label ? ` · ${job.notification.resume_step_label}` : ''}
                      </div>
                    )}
                    {job.notification?.retry_active && job.notification?.retry_at && (
                      <div style={{ color: '#8aa', marginTop: '4px', fontSize: '0.78em' }}>
                        {isPinnedCommentPinRetry
                          ? 'Tự ghim lại lúc'
                          : ['comment_publish', 'youtube_pinned_comment'].includes(job.type)
                            ? 'Dự kiến đăng lúc'
                            : 'Tự chạy lại lúc'} {formatDate(job.notification.retry_at)}
                      </div>
                    )}
                    {job.type === 'muse_media_generation' && job.notification?.state === 'resume_required' && (
                      <div style={{ color: '#f1c40f', marginTop: '9px', fontSize: '0.84em' }}>
                        Muse đã giữ nguyên checkpoint sau khi Nexus khởi động lại. Bấm “Tiếp tục từ checkpoint” để chạy tiếp.
                      </div>
                    )}
                    {job.type === 'muse_media_generation' && (
                      job.muse_recovery?.wait_reason === 'service_busy'
                      || job.muse_recovery?.wait_reason === 'service_port_conflict'
                      || job.attention_required === 'muse_service_port_conflict'
                    ) && (
                      <div style={{ color: '#f1c40f', marginTop: '9px', fontSize: '0.84em' }}>
                        {displayStatus === 'paused'
                          ? 'Muse2API đang bị xung đột cổng. Checkpoint vẫn an toàn; hãy đóng Muse Studio chạy ngoài Nexus rồi bấm “Tiếp tục”.'
                          : `Muse2API đang bị xung đột cổng${job.muse_recovery?.service_busy_attempt ? ` (lần ${job.muse_recovery.service_busy_attempt}/3)` : ''}; hệ thống sẽ thử lại có giới hạn.`}
                      </div>
                    )}
                    {job.scheduled_at && (
                      <div style={{ color: '#4dd0e1', marginTop: '4px', fontSize: '0.78em' }}>
                        Lịch YouTube: {formatDate(job.scheduled_at)}
                      </div>
                    )}
                    {isFlowSceneAttention && (
                      <div
                        role="status"
                        data-testid="flow-scene-attention-card"
                        style={{
                          color: '#fde68a',
                          background: 'rgba(245, 158, 11, 0.10)',
                          border: '1px solid rgba(245, 158, 11, 0.45)',
                          borderRadius: '8px',
                          marginTop: '9px',
                          padding: '10px 12px',
                          fontSize: '0.84em'
                        }}
                      >
                        <strong>⚠ {job.attention_details.message}</strong>
                        {(job.attention_details.failed_scenes || []).map(scene => (
                          <div key={scene.scene_index} style={{ marginTop: '5px', color: '#fef3c7' }}>
                            Cảnh {scene.scene_number}: {scene.reason_code}
                            {scene.last_error ? ` · ${scene.last_error}` : ''}
                          </div>
                        ))}
                        <div style={{ marginTop: '5px', color: '#fbbf24' }}>
                          Khuyến nghị: thử lại đúng cảnh lỗi trên Canvas hiện tại.
                        </div>
                      </div>
                    )}
                    {!isFlowSceneAttention && job.error && (isCastingAttention ? (
                      <div
                        role="status"
                        data-testid="casting-attention-warning"
                        style={{
                          color: '#facc15',
                          background: 'rgba(250, 204, 21, 0.08)',
                          border: '1px solid rgba(250, 204, 21, 0.35)',
                          borderRadius: '8px',
                          marginTop: '9px',
                          padding: '8px 10px',
                          fontSize: '0.84em'
                        }}
                      >
                        <strong>⚠ Cần duyệt casting trước khi TTS bắt đầu</strong>
                        <div style={{ marginTop: '4px', whiteSpace: 'pre-wrap', color: '#fde68a' }}>
                          {job.error}
                        </div>
                      </div>
                    ) : (
                      <details style={{ marginTop: '9px', color: '#ff6b6b', fontSize: '0.84em' }}>
                        <summary>Xem lỗi</summary>
                        <div style={{ marginTop: '6px', whiteSpace: 'pre-wrap' }}>{job.error}</div>
                      </details>
                    ))}
                    {job.attention_required === 'chatgpt_verification' && (
                      <div style={{ color: '#f1c40f', marginTop: '9px', fontSize: '0.84em' }}>
                        {job.automatic_login === 'pending'
                          ? 'Phiên đã hết hạn. Hệ thống đang tự đăng nhập và sẽ tự tiếp tục đúng job này khi thành công.'
                          : ['failed', 'cooldown', 'interrupted'].includes(job.automatic_login)
                            ? 'Auto Login tự động không hoàn tất. Hãy kiểm tra tài khoản hoặc mở Open Profile để xác minh, sau đó bấm “Tiếp tục”.'
                            : 'ChatGPT đang yêu cầu CAPTCHA/Cloudflare hoặc xác minh thủ công. Mở Auto Login hoặc Open Profile, xác minh xong rồi bấm “Tiếp tục”.'}
                      </div>
                    )}
                    {job.attention_required === 'muse_login_required' && (
                      <div style={{ color: '#f1c40f', marginTop: '9px', fontSize: '0.84em' }}>
                        {job.automatic_muse_login === 'pending'
                          ? 'Muse đã hết phiên. Hệ thống đang tự đăng nhập lại và sẽ tiếp tục đúng checkpoint khi thành công.'
                          : job.automatic_muse_login === 'missing_credentials'
                            ? 'Thiếu cấu hình auto-login Muse. Hãy cấu hình tài khoản trong Muse AI Studio rồi bấm “Tiếp tục từ checkpoint”.'
                            : job.automatic_muse_login === 'loop_guard'
                              ? 'Muse tiếp tục mất phiên sau khi đã khôi phục; job đã dừng để tránh lặp.'
                              : 'Auto-login Muse không hoàn tất. Checkpoint vẫn được giữ nguyên; hãy kiểm tra tài khoản rồi bấm “Tiếp tục từ checkpoint”.'}
                      </div>
                    )}
                    {job.status === 'paused' && job.attention_required?.startsWith('youtube_') && (
                      <div style={{ color: job.missing_configuration?.length > 0 ? '#f1c40f' : '#4dd0e1', marginTop: '9px', fontSize: '0.84em' }}>
                        {job.attention_required === 'youtube_browser_cdp' ? (
                          <div>
                            Profile chưa sẵn sàng cho tự động hóa CDP. Tool sẽ không đóng hoặc khởi động lại trình duyệt đang chạy. Nếu Profile được mở không có CDP, hãy đóng thủ công khi không còn thao tác rồi mở lại bằng Tool; job sẽ tự tiếp tục khi CDP sẵn sàng.
                          </div>
                        ) : job.missing_configuration?.length > 0 ? (
                          <>
                            {job.missing_configuration?.some(item => ['made_for_kids', 'default_youtube_channel_id'].includes(item))
                              ? 'Hãy sửa trong Cài đặt (Settings) hoặc Channel Hub rồi bấm “Tiếp tục”.'
                              : 'Hãy sửa trong Channel Hub rồi bấm “Tiếp tục”.'}
                            <div style={{ marginTop: '4px' }}>
                              Còn thiếu: {job.missing_configuration
                                .map(item => CONFIGURATION_LABELS[item] || item)
                                .join(', ')}.
                            </div>
                          </>
                        ) : (
                          job.attention_required === 'youtube_browser_retry' ? (
                          <div>Quá trình upload gặp sự cố trên trình duyệt. Hãy bấm “Tiếp tục” để tự động thử lại.</div>
                        ) : (
                          <div>Video đã được tải lên YouTube. Hãy bấm “Tiếp tục” để tự động hoàn tất lưu và đặt lịch phát sóng.</div>
                        )
                        )}
                      </div>
                    )}
                    {job.status === 'paused' && job.attention_required?.startsWith('fb_browser_') && (
                      <div style={{ color: '#f1c40f', marginTop: '9px', fontSize: '0.84em' }}>
                        {job.attention_required === 'fb_browser_cdp'
                          ? 'Profile chưa sẵn sàng cho CDP. Tool giữ nguyên trình duyệt đang mở; khi Profile được đóng thủ công lúc rảnh và mở lại bằng Tool, job sẽ tự tiếp tục từ checkpoint an toàn.'
                          : 'Tác vụ đã đi qua bước kết nối CDP nên Tool giữ nguyên checkpoint để tránh đăng trùng. Hãy kiểm tra Facebook trước khi bấm “Tiếp tục”.'}
                      </div>
                    )}
                  </div>

                  <div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap' }}>
                    {job.artifact_download_url && (
                      <a
                        className="btn-secondary"
                        style={{ padding: '8px 12px', textDecoration: 'none' }}
                        href={`${API_BASE}${job.artifact_download_url}`}
                        target="_blank"
                        rel="noreferrer"
                      >
                        Mở / tải MP4
                      </a>
                    )}
                    {job.youtube_studio_url && (
                      <button
                        className="btn-secondary"
                        style={{ padding: '8px 12px' }}
                        onClick={() => handleOpenStudio(job)}
                        title="Mở YouTube Studio trong GPM Profile của kênh"
                      >
                        📺 YouTube Studio
                      </button>
                    )}
                    {job.video_id && (
                      <button className="btn-secondary" style={{ padding: '8px 12px' }} onClick={() => onOpenVideo(job.video_id)}>
                        Xem video
                      </button>
                    )}
                    {job.can_pause && (
                      <button className="btn-secondary" disabled={Boolean(actionId)} style={{ padding: '8px 12px' }} onClick={() => runAction(job, 'pause')}>
                        Tạm dừng
                      </button>
                    )}
                    {job.can_resume && (
                      <button className="btn-secondary" disabled={Boolean(actionId)} style={{ padding: '8px 12px' }} onClick={() => runAction(job, 'resume')}>
                        {['youtube_browser_cdp', 'fb_browser_cdp'].includes(job.attention_required) ? 'Kiểm tra lại' : 'Tiếp tục'}
                      </button>
                    )}
                    {job.can_retry_failed_scenes && (
                      <button
                        className="btn-run"
                        disabled={Boolean(actionId)}
                        style={{ padding: '8px 12px', width: 'auto', color: '#7ee787' }}
                        title="Giữ nguyên mọi artifact đã hoàn tất và thử lại đúng cảnh lỗi trên Canvas hiện tại"
                        onClick={() => runAction(job, 'resume')}
                      >
                        Thử lại cảnh {(job.attention_details?.failed_scenes || []).map(scene => scene.scene_number).join(', ')}
                      </button>
                    )}
                    {job.can_flow_fallback_static && (
                      <button
                        className="btn-secondary"
                        disabled={Boolean(actionId)}
                        style={{ padding: '8px 12px', borderColor: '#4ade80', color: '#4ade80', fontWeight: '600' }}
                        title="Dùng ảnh tĩnh làm nền và chuyển thẳng sang dựng video MP4"
                        onClick={() => runAction(job, 'fallback_static')}
                      >
                        🖼️ Dùng ảnh tĩnh & Dựng ngay
                      </button>
                    )}
                    {job.can_flow_reset_project && (
                      <button
                        className="btn-secondary"
                        disabled={Boolean(actionId)}
                        style={{ padding: '8px 12px', borderColor: '#38bdf8', color: '#38bdf8', fontWeight: '600' }}
                        title="Đổi Canvas Google Flow sau khi cùng cảnh đã thất bại thêm một chu kỳ"
                        onClick={() => runAction(job, 'retry_new_flow_project')}
                      >
                        🔄 Đổi Canvas mới & Thử lại
                      </button>
                    )}
                    {job.can_cancel && !job.cancel_requested && (
                      <button className="btn-secondary" disabled={Boolean(actionId)} style={{ padding: '8px 12px', color: '#ff6b6b' }} onClick={() => runAction(job, job.type === 'youtube_download' ? 'stop' : 'cancel')}>
                        Dừng
                      </button>
                    )}
                    {job.can_force_stop && (
                      <button
                        className="btn-secondary"
                        disabled={Boolean(actionId)}
                        style={{
                          padding: '8px 12px',
                          background: job.cancel_requested ? '#b32424' : '#331515',
                          borderColor: '#ff4d4f',
                          color: '#fff',
                          fontWeight: '700',
                          boxShadow: job.cancel_requested ? '0 0 10px rgba(255, 77, 79, 0.6)' : 'none'
                        }}
                        title="Ngắt tiến trình và dừng khẩn cấp ngay lập tức"
                        onClick={() => runAction(job, 'force_stop')}
                      >
                        ⏹️ {job.cancel_requested ? 'DỪNG NGAY LẬP TỨC' : 'Dừng ngay'}
                      </button>
                    )}
                    {job.can_resume_checkpoint && (
                      <button
                        className="btn-run"
                        disabled={Boolean(actionId)}
                        style={{ padding: '8px 12px', width: 'auto', color: '#7ee787' }}
                        title={`Giữ nguyên phần đã hoàn tất và tiếp tục từ ${job.checkpoint_resume_step || 'checkpoint'}`}
                        onClick={() => runAction(job, 'resume-checkpoint')}
                      >
                        Tiếp tục từ checkpoint
                      </button>
                    )}
                    {job.can_retry && (
                      <button
                        className="btn-run"
                        disabled={Boolean(actionId)}
                        style={{ padding: '8px 12px', width: 'auto' }}
                        title="Xóa checkpoint và chạy lại từ đầu"
                        onClick={() => runAction(job, 'retry')}
                      >
                        Chạy lại
                      </button>
                    )}
                  </div>
                </div>
              </div>
            )
          })}
          </div>
          {renderPagination()}
        </>
      )}
    </>
  )
}

export default JobCenter
