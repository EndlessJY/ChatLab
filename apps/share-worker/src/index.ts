import playerHtml from "./recap_player.html";

export interface Env {
  RECAP_KV: KVNamespace;
  SHARE_ADMIN_TOKEN: string;
}

const SHARE_ID_RE = /^[A-Za-z0-9_-]{8,32}$/;
const MAX_BODY_BYTES = 1_500_000;
const MAX_TTL_SECONDS = 365 * 86400;

const SECURITY_HEADERS: Record<string, string> = {
  "X-Robots-Tag": "noindex, nofollow, noarchive",
  "Referrer-Policy": "no-referrer",
  "X-Content-Type-Options": "nosniff",
  "Cache-Control": "no-store",
};

function jsonResp(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      ...SECURITY_HEADERS,
    },
  });
}

function timingSafeEqual(a: string, b: string): boolean {
  const enc = new TextEncoder();
  const ba = enc.encode(a);
  const bb = enc.encode(b);
  if (ba.length !== bb.length || ba.length === 0) return false;
  let diff = 0;
  for (let i = 0; i < ba.length; i++) {
    diff |= ba[i] ^ bb[i];
  }
  return diff === 0;
}

function checkAdminAuth(request: Request, env: Env): boolean {
  const expected = env.SHARE_ADMIN_TOKEN || "";
  if (!expected) return false;
  const auth = request.headers.get("Authorization") || "";
  if (!auth.startsWith("Bearer ")) return false;
  const provided = auth.slice(7).trim();
  return timingSafeEqual(provided, expected);
}

function generateShareId(): string {
  const bytes = new Uint8Array(12);
  crypto.getRandomValues(bytes);
  let bin = "";
  for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

const LANDING_HTML = `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>时光回忆 · 端到端加密分享</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;background:radial-gradient(circle at 20% 20%,#1b1236,#090a15 70%);color:#f3f0ff;font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Helvetica Neue",sans-serif}
.box{max-width:400px;text-align:center;padding:36px 28px;border-radius:24px;background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.12);backdrop-filter:blur(16px)}
h1{font-size:20px;margin-bottom:12px;letter-spacing:.04em}
p{font-size:13px;line-height:1.75;color:rgba(243,240,255,.68)}
</style>
</head>
<body>
<div class="box">
  <h1>✦ 端到端加密年度报告</h1>
  <p>请通过完整分享链接打开这份专属回忆。<br>内容均在发送端本地完成 AES-256-GCM 加密，云端仅托管密文，到期自动销毁。</p>
</div>
</body>
</html>`;

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    const path = url.pathname;
    const method = request.method.toUpperCase();

    if (method === "GET" && path === "/favicon.ico") {
      return new Response(null, { status: 204, headers: SECURITY_HEADERS });
    }

    if (method === "GET" && path === "/api/health") {
      return jsonResp({ ok: true, service: "wechat-export-recap" });
    }

    // H5 沉浸播放器页：/s/<id>
    // 0ms 流式首屏架构：不等 KV 先吐出首屏加载壳（彻底消灭白屏），并行热缓存读 KV 后流式注入密文到 </body> 尾部
    if (method === "GET" && path.startsWith("/s/")) {
      const shareId = path.slice(3).replace(/\/+$/, "");
      if (!SHARE_ID_RE.test(shareId)) {
        return new Response(LANDING_HTML, {
          status: 404,
          headers: { "Content-Type": "text/html; charset=utf-8", ...SECURITY_HEADERS },
        });
      }
      const kvPromise = env.RECAP_KV.get(`share:${shareId}`, { cacheTtl: 60 });
      const flushMarker = "<!--WXE_STREAM_FLUSH-->";
      const envMarker = "<!--WXE_ENV_SLOT-->";
      const flushIdx = playerHtml.indexOf(flushMarker);
      const envIdx = playerHtml.indexOf(envMarker);

      if (flushIdx > 0 && envIdx > flushIdx) {
        const part1 = playerHtml.slice(0, flushIdx);
        const part2 = playerHtml.slice(flushIdx + flushMarker.length, envIdx);
        const part3 = playerHtml.slice(envIdx + envMarker.length);
        const encoder = new TextEncoder();

        const stream = new ReadableStream({
          async start(controller) {
            try {
              // 0ms 立刻推送首屏星夜加载画布，彻底告别白屏
              controller.enqueue(encoder.encode(part1));
              controller.enqueue(encoder.encode(part2));
              const rawEnv = await kvPromise;
              const safeInline = (rawEnv || '{"__not_found":true}')
                .replace(/</g, "\\u003c")
                .replace(/>/g, "\\u003e")
                .replace(/&/g, "\\u0026");
              controller.enqueue(
                encoder.encode(`<script id="wxe-inline-env" type="application/json">${safeInline}</script>${part3}`),
              );
            } catch {
              controller.enqueue(
                encoder.encode(`<script id="wxe-inline-env" type="application/json">{"__not_found":true}</script>${part3}`),
              );
            } finally {
              controller.close();
            }
          },
        });
        return new Response(stream, {
          status: 200,
          headers: {
            "Content-Type": "text/html; charset=utf-8",
            "Content-Security-Policy":
              "default-src 'self' 'unsafe-inline' data: blob:; connect-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline';",
            ...SECURITY_HEADERS,
          },
        });
      }

      const rawEnv = await kvPromise;
      const safeInline = (rawEnv || '{"__not_found":true}')
        .replace(/</g, "\\u003c")
        .replace(/>/g, "\\u003e")
        .replace(/&/g, "\\u0026");
      const injectedHtml = playerHtml.replace(
        envMarker,
        `<script id="wxe-inline-env" type="application/json">${safeInline}</script>`,
      );
      return new Response(injectedHtml, {
        status: rawEnv ? 200 : 404,
        headers: {
          "Content-Type": "text/html; charset=utf-8",
          "Content-Security-Policy":
            "default-src 'self' 'unsafe-inline' data: blob:; connect-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline';",
          ...SECURITY_HEADERS,
        },
      });
    }

    // 拉取密文：GET /api/payload/<id>
    if (method === "GET" && path.startsWith("/api/payload/")) {
      const shareId = path.slice("/api/payload/".length).replace(/\/+$/, "");
      if (!SHARE_ID_RE.test(shareId)) {
        return jsonResp({ error: "invalid_id" }, 400);
      }
      const raw = await env.RECAP_KV.get(`share:${shareId}`);
      if (!raw) {
        return jsonResp({ error: "not_found" }, 404);
      }
      return new Response(raw, {
        status: 200,
        headers: {
          "Content-Type": "application/json; charset=utf-8",
          ...SECURITY_HEADERS,
        },
      });
    }

    // 发布加密密文：POST /api/share
    if (method === "POST" && path === "/api/share") {
      if (!checkAdminAuth(request, env)) {
        return jsonResp({ error: "unauthorized" }, 401);
      }
      const rawText = await request.text();
      if (rawText.length > MAX_BODY_BYTES) {
        return jsonResp({ error: "payload_too_large" }, 413);
      }
      let parsed: { envelope?: Record<string, unknown>; ttl_seconds?: number };
      try {
        parsed = JSON.parse(rawText);
      } catch {
        return jsonResp({ error: "invalid_json" }, 400);
      }
      const envObj = parsed?.envelope;
      if (
        !envObj ||
        typeof envObj !== "object" ||
        typeof envObj.iv !== "string" ||
        typeof envObj.ct !== "string"
      ) {
        return jsonResp({ error: "invalid_envelope" }, 400);
      }

      const rawTtl = Number(parsed?.ttl_seconds ?? 7 * 86400);
      let ttlSeconds = 0;
      let expiresAt = 0;
      const putOpts: KVNamespacePutOptions = {};
      if (Number.isFinite(rawTtl) && rawTtl > 0) {
        ttlSeconds = Math.max(60, Math.min(MAX_TTL_SECONDS, Math.floor(rawTtl)));
        putOpts.expirationTtl = ttlSeconds;
        expiresAt = Math.floor(Date.now() / 1000) + ttlSeconds;
      }

      const shareId = generateShareId();
      await env.RECAP_KV.put(`share:${shareId}`, JSON.stringify(envObj), putOpts);
      return jsonResp({ id: shareId, expires_at: expiresAt, ttl_seconds: ttlSeconds }, 201);
    }

    // 立即远程销毁：DELETE /api/share/<id>
    if (method === "DELETE" && path.startsWith("/api/share/")) {
      if (!checkAdminAuth(request, env)) {
        return jsonResp({ error: "unauthorized" }, 401);
      }
      const shareId = path.slice("/api/share/".length).replace(/\/+$/, "");
      if (!SHARE_ID_RE.test(shareId)) {
        return jsonResp({ error: "invalid_id" }, 400);
      }
      await env.RECAP_KV.delete(`share:${shareId}`);
      return jsonResp({ ok: true, deleted: shareId }, 200);
    }

    return new Response(LANDING_HTML, {
      status: path === "/" ? 200 : 404,
      headers: { "Content-Type": "text/html; charset=utf-8", ...SECURITY_HEADERS },
    });
  },
};
