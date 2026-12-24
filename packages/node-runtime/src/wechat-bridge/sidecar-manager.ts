/**
 * Python Sidecar Manager for WeChat 4.x local decryption & rich media engine.
 *
 * Launches an isolated `python3 -m wechat_export serve --port 0 --ready-file <path> --parent-pid <pid>`
 * child process owned by ChatLab. Never modifies the external wechat-export source repository and never
 * hijacks a running WeChatExport.app instance.
 */

import * as fs from 'node:fs'
import * as path from 'node:path'
import * as os from 'node:os'
import { spawn, execFileSync, type ChildProcess } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import { appLogger } from '../logging/app-logger'
import type { WeChatBridgeStore } from './bridge-store'
import type { WeChatSidecarStatus } from './types'

interface SidecarReadyInfo {
  url: string
  port: number
  token: string
}

export interface SidecarRawResponse {
  status: number
  headers: Record<string, string>
  body: Buffer
}

function expandHome(p: string): string {
  const trimmed = p.trim()
  if (!trimmed) return ''
  return trimmed.startsWith('~') ? path.join(os.homedir(), trimmed.slice(1)) : trimmed
}

function isExecutableFile(filePath: string): boolean {
  if (!filePath) return false
  try {
    return fs.existsSync(filePath) && fs.statSync(filePath).isFile()
  } catch {
    return false
  }
}

function isValidEngineDir(dirPath: string): boolean {
  if (!dirPath) return false
  return fs.existsSync(path.join(dirPath, 'src', 'wechat_export', 'server.py'))
}

function detectExternalWeChatExportApp(): boolean {
  if (process.platform !== 'darwin') return false
  try {
    const out = execFileSync('/usr/bin/pgrep', ['-f', '/Applications/WeChatExport.app/Contents/MacOS/WeChatExport'], {
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
    }).trim()
    return out.length > 0
  } catch {
    return false
  }
}

export class WeChatSidecarManager {
  private readonly store: WeChatBridgeStore
  private readonly sidecarConfigDir: string | null
  private child: ChildProcess | null = null
  private ready: SidecarReadyInfo | null = null
  private readyFilePath: string | null = null
  private startPromise: Promise<SidecarReadyInfo> | null = null
  private lastError: string | null = null

  constructor(store: WeChatBridgeStore, sidecarConfigDir?: string) {
    this.store = store
    this.sidecarConfigDir = sidecarConfigDir ?? null
  }

  resolveEnginePaths(): {
    engineDir: string | null
    pythonPath: string | null
    bundledBinaryPath: string | null
  } {
    const cfg = this.store.getConfig()
    const envDir = process.env.CHATLAB_WECHAT_EXPORT_DIR || ''
    const explicitPy = expandHome(cfg.pythonExecutable) || expandHome(process.env.CHATLAB_WECHAT_EXPORT_PYTHON || '')
    const home = os.homedir()

    // 1. User-configured external engine override (supports custom venvs e.g. with mlx-whisper)
    const explicitDirs = [expandHome(cfg.wechatExportDir), expandHome(envDir)].filter(Boolean)
    for (const candidate of explicitDirs) {
      if (isValidEngineDir(candidate)) {
        const py =
          explicitPy && isExecutableFile(explicitPy)
            ? explicitPy
            : isExecutableFile(path.join(candidate, '.venv', 'bin', 'python3'))
              ? path.join(candidate, '.venv', 'bin', 'python3')
              : null
        if (py) {
          return { engineDir: candidate, pythonPath: py, bundledBinaryPath: null }
        }
      }
      const binInDir = path.join(candidate, 'chatlab-wechat-engine')
      if (isExecutableFile(binInDir)) {
        return { engineDir: candidate, pythonPath: binInDir, bundledBinaryPath: binInDir }
      }
    }

    // 2. Built-in self-contained binary packaged inside ChatLab+.app (zero-config on fresh Macs)
    const resourcesPath = (process as NodeJS.Process & { resourcesPath?: string }).resourcesPath
    const bundledCandidates = [
      expandHome(process.env.CHATLAB_WECHAT_ENGINE_BIN || ''),
      resourcesPath ? path.join(resourcesPath, 'wechat-engine', 'chatlab-wechat-engine') : '',
      path.resolve(process.cwd(), 'native', 'wechat-engine', 'chatlab-wechat-engine'),
      path.resolve(process.cwd(), 'apps', 'desktop', 'native', 'wechat-engine', 'chatlab-wechat-engine'),
    ].filter(Boolean)

    for (const binPath of bundledCandidates) {
      if (isExecutableFile(binPath)) {
        return {
          engineDir: path.dirname(binPath),
          pythonPath: binPath,
          bundledBinaryPath: binPath,
        }
      }
    }

    // 3. Fallback to workspace / sibling source directories (dev mode)
    const fallbackDirs = [
      path.resolve(process.cwd(), 'packages', 'wechat-engine'),
      path.resolve(process.cwd(), '..', '..', 'packages', 'wechat-engine'),
      path.resolve(process.cwd(), '..', 'wechat-export'),
      path.join(home, 'wechat-export'),
    ]

    let engineDir: string | null = null
    for (const candidate of fallbackDirs) {
      if (isValidEngineDir(candidate)) {
        engineDir = candidate
        break
      }
    }

    let pythonPath: string | null = null
    if (explicitPy && isExecutableFile(explicitPy)) {
      pythonPath = explicitPy
    } else if (engineDir) {
      const venvPy = path.join(engineDir, '.venv', 'bin', 'python3')
      const buildVenvPy = path.join(engineDir, '.build', 'venv', 'bin', 'python3')
      if (isExecutableFile(venvPy)) {
        pythonPath = venvPy
      } else if (isExecutableFile(buildVenvPy)) {
        pythonPath = buildVenvPy
      }
    }

    return { engineDir, pythonPath, bundledBinaryPath: null }
  }

  isRunning(): boolean {
    return Boolean(this.child && !this.child.killed && this.child.exitCode === null && this.ready)
  }

  async getStatus(probeEngine = false): Promise<WeChatSidecarStatus> {
    const { engineDir, pythonPath, bundledBinaryPath } = this.resolveEnginePaths()
    const available = Boolean((bundledBinaryPath || (engineDir && pythonPath)) && process.platform === 'darwin')
    const externalAppRunning = detectExternalWeChatExportApp()

    let engineStatus: Record<string, unknown> | null = null
    if (probeEngine && available) {
      try {
        await this.ensureStarted()
        engineStatus = await this.requestJson<Record<string, unknown>>('GET', '/api/status')
      } catch (err) {
        this.lastError = err instanceof Error ? err.message : String(err)
      }
    } else if (this.isRunning()) {
      try {
        engineStatus = await this.requestJson<Record<string, unknown>>('GET', '/api/status')
      } catch {
        engineStatus = null
      }
    }

    return {
      available,
      running: this.isRunning(),
      port: this.ready?.port ?? null,
      resolvedEngineDir: engineDir,
      resolvedPythonPath: pythonPath,
      externalAppRunning,
      error: this.lastError,
      engineStatus,
    }
  }

  async ensureStarted(): Promise<SidecarReadyInfo> {
    if (this.isRunning() && this.ready) {
      return this.ready
    }
    if (this.startPromise) {
      return this.startPromise
    }

    this.startPromise = this.launchSidecar().finally(() => {
      this.startPromise = null
    })
    return this.startPromise
  }

  private async launchSidecar(): Promise<SidecarReadyInfo> {
    if (process.platform !== 'darwin') {
      const msg = 'WeChat 4.x local bridge is currently supported on macOS only'
      this.lastError = msg
      throw new Error(msg)
    }

    const { engineDir, pythonPath, bundledBinaryPath } = this.resolveEnginePaths()
    if (!bundledBinaryPath && (!engineDir || !pythonPath)) {
      const msg =
        'WeChat 4.x sidecar engine not found. Reinstall ChatLab+ or configure an external wechat-engine directory.'
      this.lastError = msg
      throw new Error(msg)
    }

    await this.stop()

    const readyFile = path.join(os.tmpdir(), `chatlab-wxe-${process.pid}-${randomBytes(6).toString('hex')}.json`)
    this.readyFilePath = readyFile
    this.lastError = null

    const env: NodeJS.ProcessEnv = {
      ...process.env,
      PYTHONUNBUFFERED: '1',
    }
    if (!bundledBinaryPath && engineDir) {
      env.PYTHONPATH = path.join(engineDir, 'src')
    }

    // Keep all sidecar decrypted DB & media caches inside ChatLab's managed cache directory
    if (this.sidecarConfigDir) {
      try {
        fs.mkdirSync(this.sidecarConfigDir, { recursive: true, mode: 0o700 })
        // Preserve already-unlocked account index on first migration (non-sensitive JSON, ~100 bytes)
        const targetAccounts = path.join(this.sidecarConfigDir, 'accounts.json')
        const legacyAccounts = path.join(os.homedir(), '.config', 'wechat-export', 'accounts.json')
        if (!fs.existsSync(targetAccounts) && fs.existsSync(legacyAccounts)) {
          fs.copyFileSync(legacyAccounts, targetAccounts)
        }
        env.WECHAT_EXPORT_CONFIG_DIR = this.sidecarConfigDir
      } catch {
        /* fallback to default if cache dir is read-only */
      }
    }

    const spawnCmd = bundledBinaryPath || pythonPath!
    const spawnArgs = bundledBinaryPath
      ? ['serve', '--port', '0', '--ready-file', readyFile, '--parent-pid', String(process.pid)]
      : ['-m', 'wechat_export', 'serve', '--port', '0', '--ready-file', readyFile, '--parent-pid', String(process.pid)]
    const spawnCwd = bundledBinaryPath ? path.dirname(bundledBinaryPath) : engineDir!

    appLogger.info('wechat-bridge', 'Starting WeChat 4.x sidecar process', {
      mode: bundledBinaryPath ? 'bundled' : 'python',
      engineDir: spawnCwd,
    })

    const child = spawn(spawnCmd, spawnArgs, {
      cwd: spawnCwd,
      env,
      stdio: ['ignore', 'pipe', 'pipe'],
    })

    this.child = child
    let stderrTail = ''
    child.stderr?.on('data', (chunk: Buffer) => {
      stderrTail = (stderrTail + chunk.toString('utf8')).slice(-2000)
    })

    child.on('exit', (code, signal) => {
      if (this.child === child) {
        this.child = null
        this.ready = null
        if (code !== 0 && code !== null) {
          this.lastError = `Sidecar exited (code=${code}, signal=${signal ?? 'none'})`
          appLogger.warn('wechat-bridge', this.lastError)
        }
      }
      this.cleanupReadyFile(readyFile)
    })

    const deadline = Date.now() + 20_000
    while (Date.now() < deadline) {
      if (child.exitCode !== null) {
        const msg = `WeChat sidecar terminated prematurely (code=${child.exitCode}): ${stderrTail.trim()}`
        this.lastError = msg
        throw new Error(msg)
      }
      if (fs.existsSync(readyFile)) {
        try {
          const raw = fs.readFileSync(readyFile, 'utf8')
          const parsed = JSON.parse(raw) as SidecarReadyInfo
          if (parsed.port && parsed.token) {
            this.ready = parsed
            this.lastError = null
            appLogger.info('wechat-bridge', 'WeChat 4.x sidecar ready', { port: parsed.port })
            return parsed
          }
        } catch {
          // File may still be flushing; retry shortly.
        }
      }
      await new Promise((r) => setTimeout(r, 80))
    }

    await this.stop()
    const timeoutErr = `Timed out waiting for WeChat sidecar startup: ${stderrTail.trim()}`
    this.lastError = timeoutErr
    throw new Error(timeoutErr)
  }

  private cleanupReadyFile(filePath: string | null): void {
    if (!filePath) return
    try {
      if (fs.existsSync(filePath)) fs.unlinkSync(filePath)
    } catch {
      /* ignore */
    }
  }

  async stop(): Promise<void> {
    const child = this.child
    this.child = null
    this.ready = null
    const readyFile = this.readyFilePath
    this.readyFilePath = null

    if (child && child.exitCode === null && !child.killed) {
      try {
        child.kill('SIGTERM')
        await new Promise<void>((resolve) => {
          const timer = setTimeout(() => {
            try {
              child.kill('SIGKILL')
            } catch {
              /* ignore */
            }
            resolve()
          }, 2500)
          child.once('exit', () => {
            clearTimeout(timer)
            resolve()
          })
        })
      } catch {
        /* ignore */
      }
    }
    this.cleanupReadyFile(readyFile)
  }

  private buildUrl(
    ready: SidecarReadyInfo,
    apiPath: string,
    query?: Record<string, string | number | undefined>
  ): string {
    const normalizedPath = apiPath.startsWith('/') ? apiPath : `/${apiPath}`
    const url = new URL(`http://127.0.0.1:${ready.port}${normalizedPath}`)
    if (query) {
      for (const [key, val] of Object.entries(query)) {
        if (val !== undefined && val !== '') {
          url.searchParams.set(key, String(val))
        }
      }
    }
    return url.toString()
  }

  async requestJson<T>(
    method: 'GET' | 'POST' | 'DELETE',
    apiPath: string,
    options?: {
      query?: Record<string, string | number | undefined>
      body?: unknown
      timeoutMs?: number
    }
  ): Promise<T> {
    const ready = await this.ensureStarted()
    const url = this.buildUrl(ready, apiPath, options?.query)
    const controller = new AbortController()
    const timeout = setTimeout(() => controller.abort(), options?.timeoutMs ?? 60_000)

    try {
      const headers: Record<string, string> = {
        'X-Auth-Token': ready.token,
      }
      let bodyStr: string | undefined
      if (options?.body !== undefined) {
        headers['Content-Type'] = 'application/json'
        bodyStr = JSON.stringify(options.body)
      }

      const resp = await fetch(url, {
        method,
        headers,
        body: bodyStr,
        signal: controller.signal,
      })

      const text = await resp.text()
      let parsed: unknown = null
      try {
        parsed = text ? JSON.parse(text) : {}
      } catch {
        parsed = { raw: text }
      }

      if (!resp.ok) {
        const errMsg =
          parsed && typeof parsed === 'object' && 'error' in parsed && (parsed as { error: unknown }).error
            ? String((parsed as { error: unknown }).error)
            : `Sidecar HTTP ${resp.status}`
        throw new Error(errMsg)
      }
      return parsed as T
    } finally {
      clearTimeout(timeout)
    }
  }

  async requestRaw(
    method: 'GET' | 'POST',
    apiPath: string,
    options?: {
      query?: Record<string, string | number | undefined>
      headers?: Record<string, string>
      timeoutMs?: number
    }
  ): Promise<SidecarRawResponse> {
    const ready = await this.ensureStarted()
    const url = this.buildUrl(ready, apiPath, options?.query)
    const controller = new AbortController()
    const timeout = setTimeout(() => controller.abort(), options?.timeoutMs ?? 60_000)

    try {
      const reqHeaders: Record<string, string> = {
        ...(options?.headers ?? {}),
        'X-Auth-Token': ready.token,
      }
      const resp = await fetch(url, {
        method,
        headers: reqHeaders,
        signal: controller.signal,
      })
      const arrayBuf = await resp.arrayBuffer()
      const headers: Record<string, string> = {}
      resp.headers.forEach((value, key) => {
        headers[key.toLowerCase()] = value
      })
      return {
        status: resp.status,
        headers,
        body: Buffer.from(arrayBuf),
      }
    } finally {
      clearTimeout(timeout)
    }
  }
}
