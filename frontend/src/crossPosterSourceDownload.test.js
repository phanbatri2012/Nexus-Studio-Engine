import test from 'node:test'
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'


test('Cross-Poster exposes fixed public/studio source modes and batch override', async () => {
  const source = await readFile(new URL('./CrossPoster.jsx', import.meta.url), 'utf8')

  assert.match(source, /source_download_mode:\s*'youtube_public'/)
  assert.match(source, /value="youtube_public">YouTube công khai/)
  assert.match(source, /value="youtube_studio">YouTube Studio/)
  assert.match(source, /<option value="">Theo cấu hình Fanpage<\/option>/)
  assert.match(source, /batchSourceDownloadMode\s*\?\s*\{ source_download_mode: batchSourceDownloadMode \}/)
  assert.match(source, /disabled=\{settings\.source_download_mode === 'youtube_studio'\}/)
  assert.match(source, /Studio tải MP4 720p hoặc 360p/)
  assert.match(source, /preScheduleTask\.source_download_mode/)
  assert.match(source, /data\.status === 'partial'/)
  assert.match(source, /preScheduleTask\.status === 'partial'/)
})
