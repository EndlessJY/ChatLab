#!/usr/bin/env node
/**
 * Package ChatLab+ (arm64 macOS .app) and install to /Applications/ChatLab+.app
 * without touching /Applications/ChatLab.app or /Applications/WeChatExport.app.
 *
 * Guarantees Electron-ABI better-sqlite3 in BOTH:
 * 1) Contents/Resources/native/better_sqlite3.node (via extraResources)
 * 2) Contents/Resources/app.asar.unpacked/node_modules/better-sqlite3/build/Release/better_sqlite3.node
 * and verifies real SQLite execution inside the packaged Electron binary before installing.
 * Always restores shared Node ABI better-sqlite3 after packaging so `pnpm test` stays green.
 */

import { copyFileSync, existsSync, rmSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { spawnSync } from 'node:child_process'
import { restoreNodeAbi } from './restore-node-abi.mjs'

const desktopDir = dirname(dirname(fileURLToPath(import.meta.url)))
const appSource = resolve(desktopDir, 'dist-plus/mac-arm64/ChatLab+.app')
const appTarget = '/Applications/ChatLab+.app'
const electronAbiBinding = resolve(desktopDir, 'native/better_sqlite3.node')

function run(cmd, args, cwd = desktopDir, env = process.env) {
  const res = spawnSync(cmd, args, { cwd, stdio: 'inherit', env })
  if (res.status !== 0) {
    throw new Error(`${cmd} ${args.join(' ')} failed with exit code ${res.status ?? 1}`)
  }
}

let exitCode = 0
try {
  if (!existsSync(electronAbiBinding)) {
    throw new Error(`Missing Electron-ABI better_sqlite3.node at ${electronAbiBinding}`)
  }

  run('pnpm', ['exec', 'electron-builder', '--mac', '--arm64', '--config', 'electron-builder.plus.yml', '-p', 'never'])

  if (!existsSync(appSource)) {
    throw new Error(`Expected packaged app not found: ${appSource}`)
  }

  // Ensure unpacked better-sqlite3 binary is also Electron ABI (pnpm monorepo can link Node ABI 137 copy)
  const unpackedSqlite = resolve(
    appSource,
    'Contents/Resources/app.asar.unpacked/node_modules/better-sqlite3/build/Release/better_sqlite3.node'
  )
  if (existsSync(unpackedSqlite)) {
    copyFileSync(electronAbiBinding, unpackedSqlite)
  }

  // Verify real SQLite execution inside the packaged Electron binary (both default & explicit nativeBinding)
  const packagedBin = resolve(appSource, 'Contents/MacOS/ChatLab+')
  const resourcesDir = resolve(appSource, 'Contents/Resources')
  const verifyScript = `
    const path = require('node:path');
    const { createRequire } = require('node:module');
    const req = createRequire(path.join(process.env.RES_DIR, 'app.asar', 'package.json'));
    const Database = req('better-sqlite3');
    const db1 = new Database(':memory:');
    if (db1.prepare('SELECT 42 AS v').get().v !== 42) throw new Error('default better-sqlite3 failed');
    db1.close();
    const db2 = new Database(':memory:', { nativeBinding: path.join(process.env.RES_DIR, 'native', 'better_sqlite3.node') });
    if (db2.prepare('SELECT 99 AS v').get().v !== 99) throw new Error('nativeBinding better-sqlite3 failed');
    db2.close();
    console.log('[install:mac] Verified Electron-ABI better-sqlite3 inside packaged app OK');
  `
  run(packagedBin, ['-e', verifyScript], desktopDir, {
    ...process.env,
    ELECTRON_RUN_AS_NODE: '1',
    RES_DIR: resourcesDir,
  })

  // Verify bundled WeChat 4.x sidecar binary exists inside packaged app
  const bundledSidecar = resolve(resourcesDir, 'wechat-engine/chatlab-wechat-engine')
  if (!existsSync(bundledSidecar)) {
    throw new Error(`Missing bundled WeChat sidecar binary at ${bundledSidecar}`)
  }

  // Ad-hoc sign so macOS Gatekeeper / TCC treats the local bundle cleanly
  run('codesign', ['--force', '--deep', '--sign', '-', appSource])
  run('codesign', ['--verify', '--deep', '--strict', appSource])

  // Smoke-test the signed bundled WeChat sidecar inside ChatLab+.app (simulates fresh Mac)
  run(
    'python3',
    [
      '-c',
      `import sys; sys.path.insert(0, ${JSON.stringify(resolve(desktopDir, '../../packages/wechat-engine'))}); from pathlib import Path; from build_sidecar import smoke_test_binary; smoke_test_binary(Path(${JSON.stringify(bundledSidecar)}))`,
    ],
    desktopDir
  )

  // Replace /Applications/ChatLab+.app atomically (never touches ChatLab.app)
  if (existsSync(appTarget)) {
    rmSync(appTarget, { recursive: true, force: true })
  }
  run('ditto', [appSource, appTarget])
  run('xattr', ['-dr', 'com.apple.quarantine', appTarget])

  console.error(`[install:mac] Installed successfully to ${appTarget}`)
} catch (err) {
  console.error(`[install:mac] Failed: ${err instanceof Error ? err.message : String(err)}`)
  exitCode = 1
} finally {
  const restored = restoreNodeAbi()
  if (!restored && exitCode === 0) exitCode = 1
}

process.exit(exitCode)
