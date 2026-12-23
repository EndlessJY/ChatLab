/**
 * On-demand Whisper voice transcription service.
 *
 * Fetches decoded WAV audio via the WeChat sidecar (/api/media?kind=voice) and runs
 * local mlx-whisper through the sidecar's Python environment (default model:
 * `mlx-community/whisper-large-v3-turbo`). Results are persisted to local 0600 cache
 * and optionally written back into ChatLab's SQLite message content for FTS & AI search.
 */

import * as fs from 'node:fs'
import * as os from 'node:os'
import * as path from 'node:path'
import { execFile } from 'node:child_process'
import { promisify } from 'node:util'
import { randomBytes } from 'node:crypto'
import { appLogger } from '../logging/app-logger'
import type { DatabaseManager } from '../database-manager'
import type { WeChatBridgeStore } from './bridge-store'
import type { WeChatSidecarManager } from './sidecar-manager'
import type { WeChatMediaResolver } from './media-resolver'
import type { VoiceTranscriptEntry, WeChatMediaMeta } from './types'

const execFileAsync = promisify(execFile)

const TRANSCRIBE_PY_SCRIPT = `
import json, sys
wav_path, model_name = sys.argv[1], sys.argv[2]
try:
    import mlx_whisper
except Exception as exc:
    print(json.dumps({"error": f"mlx_whisper unavailable: {exc}"}, ensure_ascii=False))
    sys.exit(2)
res = mlx_whisper.transcribe(wav_path, path_or_hf_repo=model_name, language="zh")
text = (res.get("text") or "").strip() if isinstance(res, dict) else ""
print(json.dumps({"text": text}, ensure_ascii=False))
`

export interface VoiceTranscribeParams {
  sessionId: string
  platformMessageId: string
  messageId?: number
  model?: string
  writeBackToDb?: boolean
  force?: boolean
}

export interface VoiceTranscribeResult {
  cached: boolean
  entry: VoiceTranscriptEntry
  writtenBack: boolean
}

export class WeChatVoiceTranscribeService {
  private readonly sidecar: WeChatSidecarManager
  private readonly store: WeChatBridgeStore
  private readonly dbManager: DatabaseManager
  private readonly mediaResolver?: WeChatMediaResolver

  constructor(
    sidecar: WeChatSidecarManager,
    store: WeChatBridgeStore,
    dbManager: DatabaseManager,
    mediaResolver?: WeChatMediaResolver
  ) {
    this.sidecar = sidecar
    this.store = store
    this.dbManager = dbManager
    this.mediaResolver = mediaResolver
  }

  async transcribe(params: VoiceTranscribeParams): Promise<VoiceTranscribeResult> {
    const existing = this.store.getTranscript(params.sessionId, params.platformMessageId)
    if (existing && !params.force) {
      const writtenBack = params.writeBackToDb ? this.writeBackMessageContent(params, existing.text) : false
      return { cached: true, entry: existing, writtenBack }
    }

    const link = this.store.getSessionLink(params.sessionId)
    if (!link) {
      throw new Error('This session is not linked to a WeChat 4.x conversation')
    }

    const mediaMap = this.store.getSessionMediaMap(params.sessionId)
    let meta: WeChatMediaMeta | undefined = mediaMap[params.platformMessageId]
    if (!meta && this.mediaResolver) {
      meta = (await this.mediaResolver.resolve(params.sessionId, params.platformMessageId, 'voice')) ?? undefined
    }
    const serverId =
      meta?.serverId || (Number.isFinite(Number(params.platformMessageId)) ? Number(params.platformMessageId) : 0)
    const localId = meta?.localId || 0
    const ts = meta?.timestamp || 0

    // Fetch WAV bytes from sidecar (which extracts VoiceInfo SILK & decodes via pilk)
    const rawResp = await this.sidecar.requestRaw('GET', '/api/media', {
      query: {
        kind: 'voice',
        talker: link.talker,
        server_id: serverId,
        local_id: localId,
        timestamp: ts,
      },
      timeoutMs: 60_000,
    })

    if (rawResp.status !== 200 || rawResp.body.length < 64) {
      throw new Error(`Unable to decode voice audio from WeChat database (HTTP ${rawResp.status})`)
    }

    const { pythonPath } = this.sidecar.resolveEnginePaths()
    if (!pythonPath) {
      throw new Error('Python environment with mlx-whisper not found')
    }

    const model = (params.model || this.store.getConfig().whisperModel || 'mlx-community/whisper-large-v3-turbo').trim()
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'chatlab-v2t-'))
    try {
      fs.chmodSync(tmpDir, 0o700)
    } catch {
      /* ignore */
    }
    const wavPath = path.join(tmpDir, `${randomBytes(6).toString('hex')}.wav`)

    try {
      fs.writeFileSync(wavPath, rawResp.body, { mode: 0o600 })
      const { stdout } = await execFileAsync(pythonPath, ['-c', TRANSCRIBE_PY_SCRIPT, wavPath, model], {
        timeout: 180_000,
        maxBuffer: 4 * 1024 * 1024,
      })

      const lastLine = stdout
        .trim()
        .split('\n')
        .reverse()
        .find((line) => line.trim().startsWith('{'))
      if (!lastLine) {
        throw new Error('Whisper returned empty transcription output')
      }
      const parsed = JSON.parse(lastLine) as { text?: string; error?: string }
      if (parsed.error) {
        throw new Error(parsed.error)
      }
      const text = (parsed.text ?? '').trim()
      if (!text) {
        throw new Error('No speech recognized in this voice clip')
      }

      const entry: VoiceTranscriptEntry = {
        text,
        model,
        updatedAt: Math.floor(Date.now() / 1000),
      }
      this.store.saveTranscript(params.sessionId, params.platformMessageId, entry)
      const writtenBack = params.writeBackToDb !== false ? this.writeBackMessageContent(params, text) : false
      appLogger.info('wechat-bridge', 'Voice transcription completed', {
        sessionId: params.sessionId,
        writtenBack,
      })
      return { cached: false, entry, writtenBack }
    } finally {
      try {
        fs.rmSync(tmpDir, { recursive: true, force: true })
      } catch {
        /* ignore */
      }
    }
  }

  private writeBackMessageContent(params: VoiceTranscribeParams, transcriptText: string): boolean {
    try {
      const db = this.dbManager.openRawSessionDatabase(params.sessionId, { create: false })
      const formatted = `[语音转文字] ${transcriptText}`
      if (params.messageId !== undefined) {
        db.prepare('UPDATE message SET content = ? WHERE id = ?').run(formatted, params.messageId)
        return true
      }
      db.prepare('UPDATE message SET content = ? WHERE platform_message_id = ?').run(
        formatted,
        params.platformMessageId
      )
      return true
    } catch (err) {
      appLogger.warn('wechat-bridge', `Failed to write voice transcript back to DB: ${err}`)
      return false
    }
  }
}
