// OTLP/HTTP JSON parser/normalizer for Claude Code telemetry (TOKEN-271, TOKEN-272).
// Accepts `claude_code.token.usage` metric data points and `claude_code.api_request` log records,
// strictly allowlisting numeric counters and safe metadata labels (zero prompt/response text),
// and normalizing them into Claude-compatible digest rows validated by validateWireRow().
import { sha256Hex } from "./dedupe.ts";
import { validateWireRow, type Valid } from "./validate.ts";

const ID = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/;
const TAG = /^[A-Za-z0-9][A-Za-z0-9_.:\-\[\]]{0,63}$/;
const LABEL = /^[\w.\-]{1,32}$/;
const MAX_COUNTER = Number.MAX_SAFE_INTEGER;
const MAX_OTEL_ROWS = 200;

const METRIC_TYPE_MAP: Record<string, "input_tokens" | "output_tokens" | "cache_read_input_tokens" | "cache_creation_input_tokens"> = {
  input: "input_tokens",
  output: "output_tokens",
  cacheRead: "cache_read_input_tokens",
  cache_read: "cache_read_input_tokens",
  cacheCreation: "cache_creation_input_tokens",
  cache_creation: "cache_creation_input_tokens",
};

export interface OtelParseResult {
  ok: true;
  rows: Valid[];
  skipped: number;
}

export interface OtelParseError {
  ok: false;
  status: number;
  code: string;
  message: string;
}

function isObject(v: unknown): v is Record<string, unknown> {
  return v !== null && typeof v === "object" && !Array.isArray(v);
}

function readAttrValue(value: unknown): string | number | boolean | undefined {
  if (!isObject(value)) return undefined;
  if (typeof value.stringValue === "string") return value.stringValue;
  if (typeof value.intValue === "number" && Number.isInteger(value.intValue)) return value.intValue;
  if (typeof value.intValue === "string" && /^\d+$/.test(value.intValue)) {
    const n = Number(value.intValue);
    if (Number.isSafeInteger(n) && n >= 0) return n;
  }
  if (typeof value.doubleValue === "number" && Number.isFinite(value.doubleValue)) return value.doubleValue;
  if (typeof value.boolValue === "boolean") return value.boolValue;
  return undefined;
}

function readAttrs(list: unknown): Map<string, string | number | boolean> {
  const out = new Map<string, string | number | boolean>();
  if (!Array.isArray(list)) return out;
  for (const item of list) {
    if (!isObject(item) || typeof item.key !== "string") continue;
    const val = readAttrValue(item.value);
    if (val !== undefined) out.set(item.key, val);
  }
  return out;
}

function attrStr(attrs: Map<string, string | number | boolean>, ...keys: string[]): string | undefined {
  for (const k of keys) {
    const v = attrs.get(k);
    if (typeof v === "string" && v.length > 0) return v;
  }
  return undefined;
}

function toSafeCounter(v: unknown): number | undefined {
  if (typeof v === "number") {
    if (Number.isInteger(v) && v >= 0 && v <= MAX_COUNTER) return v;
    return undefined;
  }
  if (typeof v === "string" && /^\d+$/.test(v)) {
    const n = Number(v);
    if (Number.isSafeInteger(n) && n >= 0 && n <= MAX_COUNTER) return n;
  }
  return undefined;
}

function attrCounter(attrs: Map<string, string | number | boolean>, ...keys: string[]): number | undefined {
  for (const k of keys) {
    const v = toSafeCounter(attrs.get(k));
    if (v !== undefined) return v;
  }
  return undefined;
}

function safeId(raw: string | undefined): string | undefined {
  return raw && ID.test(raw) ? raw : undefined;
}

function safeTag(raw: string | undefined): string | undefined {
  return raw && TAG.test(raw) ? raw : undefined;
}

function safeLabel(raw: string | undefined): string | undefined {
  return raw && LABEL.test(raw) ? raw : undefined;
}

function nanoToIso(raw: unknown): string | null {
  if (typeof raw === "string" || typeof raw === "number") {
    const text = String(raw);
    if (/^\d{10,22}$/.test(text)) {
      const ms = Number(BigInt(text) / 1_000_000n);
      if (Number.isFinite(ms) && ms >= Date.UTC(2020, 0, 1) && ms <= Date.UTC(2100, 0, 1)) {
        return new Date(ms).toISOString();
      }
    }
  }
  return null;
}

function isDeltaTemporality(value: unknown): boolean {
  return value === undefined || value === null || value === 1 || value === "AGGREGATION_TEMPORALITY_DELTA";
}

function safeSession(raw: string | undefined): string {
  if (raw && ID.test(raw)) return raw;
  return "otel";
}

function deriveSession(attrs: Map<string, string | number | boolean>, resAttrs: Map<string, string | number | boolean>): Promise<string> {
  const raw = attrStr(attrs, "session.id", "session_id", "sessionId") ?? attrStr(resAttrs, "session.id", "session_id", "sessionId");
  if (!raw) return Promise.resolve("otel");
  if (ID.test(raw)) return Promise.resolve(raw);
  // Deterministic short ID for non-ID-grammar session strings (e.g. dotted or >64 chars) without leaking raw text.
  return sha256Hex(`otel-session:${raw}`).then((h) => `otel_${h.slice(0, 24)}`);
}

async function buildClaudeRow(input: {
  kind: "metric" | "log";
  session: string;
  timestamp: string;
  model?: string;
  requestId?: string;
  serviceTier?: string;
  speed?: string;
  usage: {
    input_tokens?: number;
    output_tokens?: number;
    cache_read_input_tokens?: number;
    cache_creation_input_tokens?: number;
  };
}): Promise<Valid | null> {
  const counters = input.usage;
  const total =
    (counters.input_tokens ?? 0) +
    (counters.output_tokens ?? 0) +
    (counters.cache_read_input_tokens ?? 0) +
    (counters.cache_creation_input_tokens ?? 0);
  if (total <= 0) return null;

  // Omit `kind` when requestId is present so a metric and log carrying the same
  // (session, request_id) converge to the same uuid / dedupe_key.
  const idSeed = input.requestId
    ? JSON.stringify([
        "otel",
        input.session,
        input.requestId,
        input.model ?? "",
        counters.input_tokens ?? 0,
        counters.output_tokens ?? 0,
        counters.cache_read_input_tokens ?? 0,
        counters.cache_creation_input_tokens ?? 0,
      ])
    : JSON.stringify([
        "otel",
        input.kind,
        input.session,
        input.timestamp,
        input.model ?? "",
        counters.input_tokens ?? 0,
        counters.output_tokens ?? 0,
        counters.cache_read_input_tokens ?? 0,
        counters.cache_creation_input_tokens ?? 0,
      ]);
  const uuid = `otel_${(await sha256Hex(idSeed)).slice(0, 32)}`;

  const usage: Record<string, string | number> = {
    input_tokens: counters.input_tokens ?? 0,
    output_tokens: counters.output_tokens ?? 0,
    cache_read_input_tokens: counters.cache_read_input_tokens ?? 0,
    cache_creation_input_tokens: counters.cache_creation_input_tokens ?? 0,
  };
  if (input.serviceTier) usage.service_tier = input.serviceTier;
  if (input.speed) usage.speed = input.speed;

  const msg: Record<string, unknown> = {
    role: "assistant",
    usage,
  };
  if (input.model) msg.model = input.model;
  if (input.requestId) msg.id = input.requestId;

  const wire: Record<string, unknown> = {
    harness: "claude",
    session: safeSession(input.session),
    sessionId: safeSession(input.session),
    uuid,
    timestamp: input.timestamp,
    type: "assistant",
    entrypoint: "claude-otel",
    message: msg,
  };
  if (input.requestId) wire.requestId = input.requestId;

  const validated = validateWireRow(wire);
  return validated.ok ? validated : null;
}

export async function parseOtelPayload(body: string, _receivedAt: string): Promise<OtelParseResult | OtelParseError> {
  if (!body.trim()) {
    return { ok: false, status: 400, code: "empty", message: "empty OTLP payload" };
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(body);
  } catch {
    return { ok: false, status: 400, code: "bad_json", message: "OTLP payload must be valid JSON" };
  }
  if (!isObject(parsed)) {
    return { ok: false, status: 400, code: "bad_payload", message: "OTLP payload must be a JSON object" };
  }

  const rows: Valid[] = [];
  let skipped = 0;

  // Group `claude_code.token.usage` data points sharing (session, timestamp, model, requestId) into one digest row.
  const metricGroups = new Map<
    string,
    {
      session: string;
      timestamp: string;
      model?: string;
      requestId?: string;
      usage: {
        input_tokens?: number;
        output_tokens?: number;
        cache_read_input_tokens?: number;
        cache_creation_input_tokens?: number;
      };
    }
  >();

  if (Array.isArray(parsed.resourceMetrics)) {
    for (const rm of parsed.resourceMetrics) {
      if (!isObject(rm)) continue;
      const resAttrs = readAttrs(isObject(rm.resource) ? rm.resource.attributes : undefined);
      const scopeMetrics = Array.isArray(rm.scopeMetrics) ? rm.scopeMetrics : [];
      for (const sm of scopeMetrics) {
        if (!isObject(sm) || !Array.isArray(sm.metrics)) continue;
        for (const metric of sm.metrics) {
          if (!isObject(metric) || metric.name !== "claude_code.token.usage") continue;
          const isSum = isObject(metric.sum);
          const dataObj = isSum ? (metric.sum as Record<string, unknown>) : isObject(metric.gauge) ? (metric.gauge as Record<string, unknown>) : null;
          if (!dataObj || !Array.isArray(dataObj.dataPoints)) continue;
          if (isSum && !isDeltaTemporality(dataObj.aggregationTemporality)) {
            skipped += dataObj.dataPoints.length;
            continue;
          }
          for (const dp of dataObj.dataPoints) {
            if (!isObject(dp)) {
              skipped++;
              continue;
            }
            const timestamp = nanoToIso(dp.timeUnixNano);
            if (!timestamp) {
              skipped++;
              continue;
            }
            const attrs = readAttrs(dp.attributes);
            const rawType = attrStr(attrs, "type");
            const field = rawType ? METRIC_TYPE_MAP[rawType] : undefined;
            const value = toSafeCounter(dp.asInt ?? dp.asDouble);
            if (!field || value === undefined || value === 0) {
              skipped++;
              continue;
            }
            const session = await deriveSession(attrs, resAttrs);
            const model = safeTag(attrStr(attrs, "model"));
            const requestId = safeId(attrStr(attrs, "request_id", "request.id", "requestId"));
            const gKey = JSON.stringify([session, requestId ?? timestamp, model ?? ""]);
            let group = metricGroups.get(gKey);
            if (!group) {
              group = { session, timestamp, model, requestId, usage: {} };
              metricGroups.set(gKey, group);
            }
            group.usage[field] = (group.usage[field] ?? 0) + value;
          }
        }
      }
    }
  }

  for (const group of metricGroups.values()) {
    if (rows.length >= MAX_OTEL_ROWS) {
      return { ok: false, status: 413, code: "too_many_rows", message: `at most ${MAX_OTEL_ROWS} normalized rows per request` };
    }
    const row = await buildClaudeRow({ kind: "metric", ...group });
    if (row) rows.push(row);
    else skipped++;
  }

  if (Array.isArray(parsed.resourceLogs)) {
    for (const rl of parsed.resourceLogs) {
      if (!isObject(rl)) continue;
      const resAttrs = readAttrs(isObject(rl.resource) ? rl.resource.attributes : undefined);
      const scopeLogs = Array.isArray(rl.scopeLogs) ? rl.scopeLogs : [];
      for (const sl of scopeLogs) {
        if (!isObject(sl) || !Array.isArray(sl.logRecords)) continue;
        for (const lr of sl.logRecords) {
          if (!isObject(lr)) {
            skipped++;
            continue;
          }
          const attrs = readAttrs(lr.attributes);
          const bodyName = isObject(lr.body) && typeof lr.body.stringValue === "string" ? lr.body.stringValue : undefined;
          const eventName =
            typeof lr.eventName === "string"
              ? lr.eventName
              : attrStr(attrs, "event.name") ?? bodyName;
          if (eventName !== "claude_code.api_request") {
            skipped++;
            continue;
          }
          if (rows.length >= MAX_OTEL_ROWS) {
            return { ok: false, status: 413, code: "too_many_rows", message: `at most ${MAX_OTEL_ROWS} normalized rows per request` };
          }
          const timestamp = nanoToIso(lr.timeUnixNano ?? lr.observedTimeUnixNano);
          if (!timestamp) {
            skipped++;
            continue;
          }
          const session = await deriveSession(attrs, resAttrs);
          const model = safeTag(attrStr(attrs, "model"));
          const requestId = safeId(attrStr(attrs, "request_id", "request.id", "requestId"));
          const serviceTier = safeLabel(attrStr(attrs, "service_tier", "service.tier"));
          const speed = safeLabel(attrStr(attrs, "speed"));
          const usage = {
            input_tokens: attrCounter(attrs, "input_tokens"),
            output_tokens: attrCounter(attrs, "output_tokens"),
            cache_read_input_tokens: attrCounter(attrs, "cache_read_tokens", "cache_read_input_tokens"),
            cache_creation_input_tokens: attrCounter(attrs, "cache_creation_tokens", "cache_creation_input_tokens"),
          };
          const row = await buildClaudeRow({
            kind: "log",
            session,
            timestamp,
            model,
            requestId,
            serviceTier,
            speed,
            usage,
          });
          if (row) rows.push(row);
          else skipped++;
        }
      }
    }
  }

  return { ok: true, rows, skipped };
}
