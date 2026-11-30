import { connect } from "cloudflare:sockets";

interface Env {
  GATEWAY_TOKEN: string;
}

type SendBody = {
  email: string;
  app_password: string;
  to: string;
  raw_message_b64?: string;
  message_id?: string;
};

const encoder = new TextEncoder();
const decoder = new TextDecoder();
const SMTP_HOST = "smtp.gmail.com";
const SMTP_PORT = 465;
const MAX_MESSAGE_BYTES = 5 * 1024 * 1024;

function json(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
  });
}

function equalSecret(a: string, b: string): boolean {
  const aa = encoder.encode(a);
  const bb = encoder.encode(b);
  if (aa.length !== bb.length) return false;
  let diff = 0;
  for (let i = 0; i < aa.length; i++) diff |= aa[i] ^ bb[i];
  return diff === 0;
}

function validEmail(value: unknown): value is string {
  return typeof value === "string" && value.length <= 320 &&
    /^[^\s<>@]+@[^\s<>@]+\.[^\s<>@]+$/.test(value);
}

function decodeBase64(value: string): Uint8Array {
  const binary = atob(value);
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) out[i] = binary.charCodeAt(i);
  return out;
}

function encodeBase64(value: string): string {
  return btoa(value);
}

class SmtpSession {
  private reader: ReadableStreamDefaultReader<Uint8Array>;
  private writer: WritableStreamDefaultWriter<Uint8Array>;
  private pending = new Uint8Array(0);
  private socket: ReturnType<typeof connect>;

  constructor(socket: ReturnType<typeof connect>) {
    this.socket = socket;
    this.reader = socket.readable.getReader();
    this.writer = socket.writable.getWriter();
  }

  async write(bytes: Uint8Array): Promise<void> {
    await this.writer.write(bytes);
  }

  async command(command: string, expected: number[]): Promise<string> {
    await this.write(encoder.encode(command + "\r\n"));
    return this.response(expected);
  }

  async line(): Promise<string> {
    while (true) {
      const newline = this.pending.indexOf(10);
      if (newline >= 0) {
        const line = this.pending.slice(0, newline + 1);
        this.pending = this.pending.slice(newline + 1);
        return decoder.decode(line).replace(/[\r\n]+$/, "");
      }
      const chunk = await this.reader.read();
      if (chunk.done) throw new Error("SMTP server closed the connection unexpectedly");
      const combined = new Uint8Array(this.pending.length + chunk.value.length);
      combined.set(this.pending);
      combined.set(chunk.value, this.pending.length);
      this.pending = combined;
      if (this.pending.length > 65536) throw new Error("SMTP response line exceeded limit");
    }
  }

  async response(expected: number[]): Promise<string> {
    const first = await this.line();
    const code = Number(first.slice(0, 3));
    if (!expected.includes(code)) throw new Error("SMTP " + (code || "response") + ": " + first.slice(0, 240));
    let last = first;
    let lines = 1;
    while (first[3] === "-" && lines < 30) {
      last = await this.line();
      lines++;
      if (last.slice(0, 3) === first.slice(0, 3) && last[3] === " ") break;
    }
    if (lines >= 30 && last[3] !== " ") throw new Error("SMTP multiline response exceeded limit");
    return last;
  }

  async close(): Promise<void> {
    try { await this.writer.close(); } catch { /* socket is already closed */ }
    try { await this.reader.cancel(); } catch { /* ignore */ }
    try { await this.socket.close(); } catch { /* ignore */ }
  }
}

async function openSession(email: string, password: string): Promise<SmtpSession> {
  const normalizedPassword = typeof password === "string" ? password.replace(/\s/g, "") : "";
  if (!validEmail(email) || normalizedPassword.length < 8 || normalizedPassword.length > 128) {
    throw new Error("Invalid Gmail credentials");
  }
  const socket = connect(
    { hostname: SMTP_HOST, port: SMTP_PORT },
    { secureTransport: "on", allowHalfOpen: true },
  );
  await socket.opened;
  const session = new SmtpSession(socket);
  try {
    await session.response([220]);
    await session.command("EHLO rohenceflow.com", [250]);
    await session.command("AUTH LOGIN", [334]);
    await session.command(encodeBase64(email), [334]);
    await session.command(encodeBase64(normalizedPassword), [235]);
    return session;
  } catch (error) {
    await session.close();
    throw error;
  }
}

function dotStuff(bytes: Uint8Array): Uint8Array {
  const output: number[] = [];
  let lineStart = true;
  for (const byte of bytes) {
    if (lineStart && byte === 46) output.push(46);
    output.push(byte);
    lineStart = byte === 10;
  }
  const endsCrlf = bytes.length >= 2 && bytes[bytes.length - 2] === 13 && bytes[bytes.length - 1] === 10;
  if (!endsCrlf) output.push(13, 10);
  output.push(46, 13, 10);
  return new Uint8Array(output);
}

async function handleTest(body: SendBody): Promise<Response> {
  let session: SmtpSession | undefined;
  try {
    session = await openSession(body.email, body.app_password);
    try { await session.command("QUIT", [221]); } catch { /* authentication already succeeded */ }
    return json({ ok: true, smtp_ok: true });
  } catch (error) {
    return json({ ok: false, smtp_ok: false, error: error instanceof Error ? error.message.slice(0, 300) : "SMTP connection failed" }, 502);
  } finally {
    if (session) await session.close();
  }
}

async function handleSend(body: SendBody): Promise<Response> {
  if (!validEmail(body.to) || typeof body.raw_message_b64 !== "string") {
    return json({ ok: false, error: "A valid recipient and raw_message_b64 are required" }, 400);
  }
  let raw: Uint8Array;
  try { raw = decodeBase64(body.raw_message_b64); } catch { return json({ ok: false, error: "Invalid message encoding" }, 400); }
  if (!raw.length || raw.length > MAX_MESSAGE_BYTES) return json({ ok: false, error: "Message exceeds the 5 MB gateway limit" }, 413);

  let session: SmtpSession | undefined;
  try {
    session = await openSession(body.email, body.app_password);
    await session.command("MAIL FROM:<" + body.email + ">", [250]);
    await session.command("RCPT TO:<" + body.to + ">", [250, 251]);
    await session.command("DATA", [354]);
    await session.write(dotStuff(raw));
    const accepted = await session.response([250]);
    // The message is accepted once Gmail returns 250 after DATA. A later QUIT
    // failure must not turn a confirmed delivery into a retryable send failure.
    try { await session.command("QUIT", [221]); } catch { /* acceptance is already confirmed */ }
    return json({ ok: true, accepted: true, message_id: body.message_id || "", smtp_response: accepted.slice(0, 200) });
  } catch (error) {
    return json({ ok: false, accepted: false, error: error instanceof Error ? error.message.slice(0, 300) : "SMTP send failed" }, 502);
  } finally {
    if (session) await session.close();
  }
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    if (request.method === "GET" && new URL(request.url).pathname === "/health") {
      return json({ ok: true, service: "rohenceflow-gmail-smtp-gateway" });
    }
    if (request.method !== "POST") return json({ error: "Method not allowed" }, 405);
    if (!env.GATEWAY_TOKEN) return json({ error: "Gateway is not configured" }, 503);
    const auth = request.headers.get("authorization") || "";
    if (!auth.startsWith("Bearer ") || !equalSecret(auth.slice(7), env.GATEWAY_TOKEN)) {
      return json({ error: "Unauthorized" }, 401);
    }
    const path = new URL(request.url).pathname;
    if (path !== "/v1/test" && path !== "/v1/send") return json({ error: "Not found" }, 404);

    let body: SendBody;
    try {
      const length = Number(request.headers.get("content-length") || 0);
      if (length > 8 * 1024 * 1024) return json({ error: "Request too large" }, 413);
      body = await request.json() as SendBody;
    } catch {
      return json({ error: "Invalid JSON body" }, 400);
    }
    if (!body || typeof body !== "object") return json({ error: "Invalid request body" }, 400);
    if (!validEmail(body.email) || typeof body.app_password !== "string") {
      return json({ error: "Valid Gmail email and App Password are required" }, 400);
    }
    return path === "/v1/test" ? handleTest(body) : handleSend(body);
  },
};
