/**
 * WeChat 4.x Bridge unified service facade for Electron & CLI Web runtimes.
 */

import type { DatabaseManager } from '../database-manager'
import { WeChatBridgeStore } from './bridge-store'
import { WeChatSidecarManager } from './sidecar-manager'
import { WeChatAvatarResolver, type ResolvedAvatar } from './avatar-resolver'
import { WeChatMediaResolver } from './media-resolver'
import { WeChatDirectSyncService } from './direct-sync'
import { WeChatVoiceTranscribeService } from './voice-transcribe'
import { ChatLabFtsService } from './fts-search'
import { WeChatBatchExportService, type PdfRendererFn } from './batch-export'
import { buildSameSourceRecap, type BuildRecapOptions } from './recap-builder'
import { resolveAgyBinary, WeChatRecapAiService } from './ai-deep-read'
import { WeChatRecapShareService } from './recap-share'
import type { WeChatBridgeConfig, WeChatBridgePublicConfig } from './types'

export * from './types'
export { WeChatBridgeStore, DEFAULT_BRIDGE_CONFIG, resolveDefaultExportDir } from './bridge-store'
export { WeChatSidecarManager } from './sidecar-manager'
export { WeChatAvatarResolver, type ResolvedAvatar } from './avatar-resolver'
export { WeChatMediaResolver } from './media-resolver'
export { WeChatDirectSyncService, buildAvatarProxyUrl } from './direct-sync'
export { WeChatVoiceTranscribeService } from './voice-transcribe'
export { ChatLabFtsService, buildSearchTokens } from './fts-search'
export type { FtsIndexStatus, FtsSearchOptions } from './fts-search'
export { WeChatBatchExportService, renderStyledHtml } from './batch-export'
export type { PdfRendererFn } from './batch-export'
export { buildSameSourceRecap, fetchAvatarDataUri } from './recap-builder'
export { WeChatRecapAiService, resolveAgyBinary, resolveAgyModelArgs, buildAiCacheKey } from './ai-deep-read'
export {
  WeChatRecapShareService,
  encryptRecapPayload,
  decryptRecapEnvelope,
  buildPlayerWirePayload,
} from './recap-share'
export type { EncryptedRecapEnvelope } from './recap-share'

export interface CreateWeChatBridgeServiceOptions {
  systemDir: string
  dbManager: DatabaseManager
  nativeBinding?: string
  renderPdf?: PdfRendererFn
}

export class WeChatBridgeService {
  readonly store: WeChatBridgeStore
  readonly sidecar: WeChatSidecarManager
  readonly avatars: WeChatAvatarResolver
  readonly media: WeChatMediaResolver
  readonly directSync: WeChatDirectSyncService
  readonly voice: WeChatVoiceTranscribeService
  readonly fts: ChatLabFtsService
  readonly batchExport: WeChatBatchExportService
  readonly recapAi: WeChatRecapAiService
  readonly recapShare: WeChatRecapShareService
  private readonly dbManager: DatabaseManager

  constructor(options: CreateWeChatBridgeServiceOptions) {
    this.dbManager = options.dbManager
    this.store = new WeChatBridgeStore(options.systemDir)
    const sidecarConfigDir = `${options.systemDir}/cache/wechat-engine`
    this.sidecar = new WeChatSidecarManager(this.store, sidecarConfigDir)
    this.avatars = new WeChatAvatarResolver({
      systemDir: options.systemDir,
      sidecar: this.sidecar,
      nativeBinding: options.nativeBinding,
    })
    this.media = new WeChatMediaResolver(this.sidecar, this.store, options.dbManager)
    this.directSync = new WeChatDirectSyncService(this.sidecar, this.store, options.dbManager)
    this.voice = new WeChatVoiceTranscribeService(this.sidecar, this.store, options.dbManager, this.media)
    this.fts = new ChatLabFtsService(options.systemDir, options.dbManager, options.nativeBinding)
    this.batchExport = new WeChatBatchExportService(options.dbManager, this.store, options.renderPdf)
    this.recapAi = new WeChatRecapAiService(options.dbManager, this.store)
    this.recapShare = new WeChatRecapShareService(this.store)
  }

  getPublicConfig(): WeChatBridgePublicConfig {
    const cfg = this.store.getConfig()
    const agyPath = resolveAgyBinary()
    const { engineDir, pythonPath } = this.sidecar.resolveEnginePaths()
    return {
      ...cfg,
      hasShareAdminToken: Boolean(this.store.getShareAdminToken()),
      agyAvailable: Boolean(agyPath),
      agyPath,
      resolvedWeChatExportDir: engineDir,
      resolvedPythonPath: pythonPath,
    }
  }

  updateConfig(patch: Partial<WeChatBridgeConfig> & { shareAdminToken?: string }): WeChatBridgePublicConfig {
    const { shareAdminToken, ...rest } = patch
    if (Object.keys(rest).length > 0) {
      this.store.updateConfig(rest)
    }
    if (shareAdminToken !== undefined) {
      this.store.setShareAdminToken(shareAdminToken)
    }
    return this.getPublicConfig()
  }

  async resolveAvatar(wxid: string): Promise<ResolvedAvatar | null> {
    return this.avatars.resolve(wxid)
  }

  async resolveMediaMeta(sessionId: string, platformMessageId: string, kindHint?: string) {
    return this.media.resolve(sessionId, platformMessageId, kindHint)
  }

  async buildRecap(options: BuildRecapOptions) {
    return buildSameSourceRecap(this.dbManager, this.store, this.sidecar, options, this.avatars)
  }

  async close(): Promise<void> {
    this.fts.close()
    await this.sidecar.stop()
  }
}
