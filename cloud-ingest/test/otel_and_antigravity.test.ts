import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { run as admin } from "../admin/tokens.ts";
import { type D1Binding, type D1Statement } from "../src/d1-adapter.ts";
import { handle } from "../src/handler.ts";
import { openSqlite } from "../src/sqlite-adapter.ts";
import { validateWireRow } from "../src/validate.ts";
import worker from "../worker/index.ts";

function fakeD1(raw: ReturnType<typeof openSqlite>["raw"]): D1Binding {
  const stmt = (sql: string, params: any[] = []): D1Statement & { _run(): any } => ({
    bind: (...v: any[]) => stmt(sql, v),
    all: async () => ({ results: raw.prepare(sql).all(...params) as any[] }),
    _run: () => ({ meta: { changes: Number(raw.prepare(sql).run(...params).changes) } }),
  });
  return {
    prepare: (sql) => stmt(sql),
    batch: async (list: any[]) => {
      raw.exec("BEGIN");
      try {
        const out = list.map((s) => s._run());
        raw.exec("COMMIT");
        return out;
      } catch (e) {
        raw.exec("ROLLBACK");
        throw e;
      }
    },
  };
}

async function setup() {
  const { db, raw } = openSqlite();
  raw.exec((await admin(["create-tenant", "--id", "t1", "--name", "test"])).sql);
  const ingest = await admin(["mint", "--tenant", "t1", "--scope", "ingest", "--source", "otel-env", "--label", "otel", "--cap", "100"]);
  const read = await admin(["mint", "--tenant", "t1", "--scope", "read", "--source", "mac", "--label", "mac"]);
  raw.exec(ingest.sql);
  raw.exec(read.sql);
  const deps = { db, clock: { now: () => new Date("2026-12-20T12:00:00.000Z") } };
  const env = { DB: fakeD1(raw) };
  return { raw, deps, env, ingest: ingest.secret!, read: read.secret! };
}

describe("Claude Code OTEL /v1/otel ingest", () => {
  it("accepts token.usage metrics and api_request logs idempotently and strips text", async () => {
    const s = await setup();
    const metricsPayload = {
      resourceMetrics: [
        {
          resource: { attributes: [{ key: "session.id", value: { stringValue: "sess-otel-1" } }] },
          scopeMetrics: [
            {
              metrics: [
                {
                  name: "claude_code.token.usage",
                  sum: {
                    dataPoints: [
                      {
                        timeUnixNano: "1797768000000000000",
                        asInt: "120",
                        attributes: [
                          { key: "type", value: { stringValue: "input" } },
                          { key: "model", value: { stringValue: "claude-sonnet-5-5" } },
                          { key: "request_id", value: { stringValue: "req-otel-1" } },
                          { key: "prompt", value: { stringValue: "SECRET PROMPT TEXT" } },
                        ],
                      },
                      {
                        timeUnixNano: "1797768000000000000",
                        asInt: "45",
                        attributes: [
                          { key: "type", value: { stringValue: "output" } },
                          { key: "model", value: { stringValue: "claude-sonnet-5-5" } },
                          { key: "request_id", value: { stringValue: "req-otel-1" } },
                        ],
                      },
                      {
                        timeUnixNano: "1797768000000000000",
                        asInt: "500",
                        attributes: [
                          { key: "type", value: { stringValue: "cacheRead" } },
                          { key: "model", value: { stringValue: "claude-sonnet-5-5" } },
                          { key: "request_id", value: { stringValue: "req-otel-1" } },
                        ],
                      },
                      {
                        timeUnixNano: "1797768000000000000",
                        asInt: "25",
                        attributes: [
                          { key: "type", value: { stringValue: "cacheCreation" } },
                          { key: "model", value: { stringValue: "claude-sonnet-5-5" } },
                          { key: "request_id", value: { stringValue: "req-otel-1" } },
                        ],
                      },
                    ],
                  },
                },
              ],
            },
          ],
        },
      ],
    };

    const logsPayload = {
      resourceLogs: [
        {
          resource: { attributes: [{ key: "session.id", value: { stringValue: "sess-otel-2" } }] },
          scopeLogs: [
            {
              logRecords: [
                {
                  timeUnixNano: "1797768060000000000",
                  body: { stringValue: "claude_code.api_request" },
                  attributes: [
                    { key: "model", value: { stringValue: "claude-opus-5-5" } },
                    { key: "request_id", value: { stringValue: "req-otel-log-1" } },
                    { key: "input_tokens", value: { intValue: "80" } },
                    { key: "output_tokens", value: { intValue: "30" } },
                    { key: "cache_read_tokens", value: { intValue: "200" } },
                    { key: "cache_creation_tokens", value: { intValue: "10" } },
                    { key: "response_text", value: { stringValue: "SECRET RESPONSE" } },
                  ],
                },
              ],
            },
          ],
        },
      ],
    };

    const r1 = await worker.fetch(
      new Request("http://x/v1/otel/v1/metrics", {
        method: "POST",
        headers: { authorization: `Bearer ${s.ingest}`, "content-type": "application/json" },
        body: JSON.stringify(metricsPayload),
      }),
      s.env,
    );
    assert.equal(r1.status, 200);
    const b1 = (await r1.json()) as any;
    assert.equal(b1.counts.accepted, 1);

    // Retry must be idempotent (duplicate, not accepted again).
    const r1Retry = await worker.fetch(
      new Request("http://x/v1/otel", {
        method: "POST",
        headers: { authorization: `Bearer ${s.ingest}`, "content-type": "application/json" },
        body: JSON.stringify(metricsPayload),
      }),
      s.env,
    );
    assert.equal(r1Retry.status, 200);
    const b1Retry = (await r1Retry.json()) as any;
    assert.equal(b1Retry.counts.duplicate, 1);

    const r2 = await worker.fetch(
      new Request("http://x/v1/otel/v1/logs", {
        method: "POST",
        headers: { authorization: `Bearer ${s.ingest}`, "content-type": "application/json; charset=utf-8" },
        body: JSON.stringify(logsPayload),
      }),
      s.env,
    );
    assert.equal(r2.status, 200);
    const b2 = (await r2.json()) as any;
    assert.equal(b2.counts.accepted, 1);

    const stored = s.raw.prepare("SELECT session_id, request_id, row_json FROM events ORDER BY seq").all() as any[];
    assert.equal(stored.length, 2);
    assert.ok(!JSON.stringify(stored).includes("SECRET"));

    const mRow = JSON.parse(stored[0].row_json);
    assert.equal(mRow.entrypoint, "claude-otel");
    assert.equal(mRow.requestId, "req-otel-1");
    assert.deepEqual(mRow.message.usage, {
      input_tokens: 120,
      output_tokens: 45,
      cache_read_input_tokens: 500,
      cache_creation_input_tokens: 25,
    });

    const lRow = JSON.parse(stored[1].row_json);
    assert.equal(lRow.entrypoint, "claude-otel");
    assert.equal(lRow.requestId, "req-otel-log-1");
    assert.equal(lRow.message.model, "claude-opus-5-5");
    assert.deepEqual(lRow.message.usage, {
      input_tokens: 80,
      output_tokens: 30,
      cache_read_input_tokens: 200,
      cache_creation_input_tokens: 10,
    });
  });

  it("enforces ingest auth and rejects protobuf with 415", async () => {
    const s = await setup();
    const unauth = await handle(s.deps, { method: "POST", path: "/v1/otel", query: {}, headers: {}, body: "{}" });
    assert.equal(unauth.status, 401);

    const wrongScope = await handle(s.deps, {
      method: "POST",
      path: "/v1/otel",
      query: {},
      headers: { authorization: `Bearer ${s.read}`, "content-type": "application/json" },
      body: "{}",
    });
    assert.equal(wrongScope.status, 403);

    const proto = await handle(s.deps, {
      method: "POST",
      path: "/v1/otel",
      query: {},
      headers: { authorization: `Bearer ${s.ingest}`, "content-type": "application/x-protobuf" },
      body: "binary",
    });
    assert.equal(proto.status, 415);
  });

  it("converges metric+log with same request_id, forces claude-otel entrypoint, skips missing timeUnixNano and cumulative sums", async () => {
    const s = await setup();
    const sharedMetric = {
      resourceMetrics: [
        {
          resource: { attributes: [{ key: "session.id", value: { stringValue: "sess-conv" } }] },
          scopeMetrics: [
            {
              metrics: [
                {
                  name: "claude_code.token.usage",
                  sum: {
                    aggregationTemporality: 1,
                    dataPoints: [
                      {
                        timeUnixNano: "1797768000000000000",
                        asInt: "100",
                        attributes: [
                          { key: "type", value: { stringValue: "input" } },
                          { key: "model", value: { stringValue: "claude-sonnet-5-5" } },
                          { key: "request_id", value: { stringValue: "req-converge-1" } },
                          { key: "entrypoint", value: { stringValue: "cli" } }, // spoof attempt
                        ],
                      },
                      {
                        timeUnixNano: "1797768000000000000",
                        asInt: "20",
                        attributes: [
                          { key: "type", value: { stringValue: "output" } },
                          { key: "model", value: { stringValue: "claude-sonnet-5-5" } },
                          { key: "request_id", value: { stringValue: "req-converge-1" } },
                        ],
                      },
                      {
                        // missing timeUnixNano -> must be skipped
                        asInt: "999",
                        attributes: [
                          { key: "type", value: { stringValue: "input" } },
                          { key: "model", value: { stringValue: "claude-sonnet-5-5" } },
                        ],
                      },
                    ],
                  },
                },
                {
                  name: "claude_code.token.usage",
                  sum: {
                    aggregationTemporality: 2, // CUMULATIVE -> must be skipped
                    dataPoints: [
                      {
                        timeUnixNano: "1797768000000000000",
                        asInt: "5000",
                        attributes: [
                          { key: "type", value: { stringValue: "input" } },
                          { key: "model", value: { stringValue: "claude-sonnet-5-5" } },
                        ],
                      },
                    ],
                  },
                },
              ],
            },
          ],
        },
      ],
    };

    const mRes = await handle(s.deps, {
      method: "POST",
      path: "/v1/otel/v1/metrics",
      query: {},
      headers: { authorization: `Bearer ${s.ingest}`, "content-type": "application/json" },
      body: JSON.stringify(sharedMetric),
    });
    assert.equal(mRes.status, 200);
    const mBody = JSON.parse(mRes.body);
    assert.equal(mBody.counts.accepted, 1);
    assert.equal(mBody.skipped, 2); // missing timeUnixNano + cumulative datapoint

    // Matching log with same (session, request_id, model, counters) converges to duplicate
    const sharedLog = {
      resourceLogs: [
        {
          resource: { attributes: [{ key: "session.id", value: { stringValue: "sess-conv" } }] },
          scopeLogs: [
            {
              logRecords: [
                {
                  timeUnixNano: "1797768000000000000",
                  body: { stringValue: "claude_code.api_request" },
                  attributes: [
                    { key: "model", value: { stringValue: "claude-sonnet-5-5" } },
                    { key: "request_id", value: { stringValue: "req-converge-1" } },
                    { key: "entrypoint", value: { stringValue: "cli" } }, // spoof attempt
                    { key: "input_tokens", value: { intValue: "100" } },
                    { key: "output_tokens", value: { intValue: "20" } },
                    { key: "cache_read_tokens", value: { intValue: "0" } },
                    { key: "cache_creation_tokens", value: { intValue: "0" } },
                  ],
                },
                {
                  // missing timeUnixNano -> must be skipped
                  body: { stringValue: "claude_code.api_request" },
                  attributes: [
                    { key: "model", value: { stringValue: "claude-sonnet-5-5" } },
                    { key: "input_tokens", value: { intValue: "10" } },
                  ],
                },
              ],
            },
          ],
        },
      ],
    };

    const lRes = await handle(s.deps, {
      method: "POST",
      path: "/v1/otel/v1/logs",
      query: {},
      headers: { authorization: `Bearer ${s.ingest}`, "content-type": "application/json" },
      body: JSON.stringify(sharedLog),
    });
    assert.equal(lRes.status, 200);
    const lBody = JSON.parse(lRes.body);
    assert.equal(lBody.counts.duplicate, 1);
    assert.equal(lBody.skipped, 1);

    const rows = s.raw.prepare("SELECT row_json FROM events").all() as any[];
    assert.equal(rows.length, 1);
    assert.equal(JSON.parse(rows[0].row_json).entrypoint, "claude-otel");
  });
});

describe("Antigravity cloud digest validation and ingest", () => {
  it("validates Antigravity rows and rejects free-text errors", async () => {
    const ok = validateWireRow({
      harness: "antigravity",
      session: "conv.abc-123",
      step_index: 2,
      source: "MODEL",
      type: "PLANNER_RESPONSE",
      created_at: "2026-12-20T12:00:00Z",
      model: "gemini-4-neon",
      display_model: "Gemini 4 Neon (High)",
      input_tokens: 100,
      cache_read_tokens: 50,
      cache_write_tokens: 0,
      output_tokens: 40,
      reasoning_tokens: 15,
      response_id: "resp_123",
      origin: "antigravity-web",
      cwd: "/workspace/app",
      content: "SECRET TEXT MUST BE STRIPPED",
    });
    assert.ok(ok.ok, JSON.stringify(ok));
    assert.equal(ok.harness, "antigravity");
    assert.equal((ok.row as any).content, undefined);
    assert.equal(ok.requestId, "resp_123");

    const errOk = validateWireRow({
      harness: "antigravity",
      session: "conv-1",
      type: "ERROR_MESSAGE",
      created_at: "2026-12-20T12:01:00Z",
      error: "429 RESOURCE_EXHAUSTED (daily quota) resets at 2026-12-21T00:00:00Z",
    });
    assert.ok(errOk.ok);

    const errBad = validateWireRow({
      harness: "antigravity",
      session: "conv-1",
      type: "ERROR_MESSAGE",
      created_at: "2026-12-20T12:01:00Z",
      error: "some arbitrary leaked prompt text",
    });
    assert.ok(!errBad.ok && errBad.code === "bad_field:error");

    const badHarness = validateWireRow({ harness: "unknown", session: "s1" });
    assert.ok(!badHarness.ok && badHarness.code === "bad_field:harness");

    const s = await setup();
    const line = JSON.stringify({
      harness: "antigravity",
      session: "conv-ship-1",
      step_index: 1,
      source: "MODEL",
      type: "PLANNER_RESPONSE",
      created_at: "2026-12-20T12:00:00Z",
      model: "gemini-4-neon",
      input_tokens: 200,
      output_tokens: 50,
      reasoning_tokens: 20,
      response_id: "resp_ship_1",
      origin: "antigravity-web",
      cwd: "/home/user/demo",
      text: "NEVER STORE",
    });
    const res1 = await handle(s.deps, {
      method: "POST",
      path: "/v1/ingest",
      query: {},
      headers: { authorization: `Bearer ${s.ingest}`, "x-tokenatlas-client": "2" },
      body: line + "\n",
    });
    assert.equal(res1.status, 200);
    assert.equal(JSON.parse(res1.body).counts.accepted, 1);

    const res2 = await handle(s.deps, {
      method: "POST",
      path: "/v1/ingest",
      query: {},
      headers: { authorization: `Bearer ${s.ingest}`, "x-tokenatlas-client": "2" },
      body: line + "\n",
    });
    assert.equal(JSON.parse(res2.body).counts.duplicate, 1);

    const pulled = await handle(s.deps, {
      method: "GET",
      path: "/v1/events",
      query: {},
      headers: { authorization: `Bearer ${s.read}` },
      body: "",
    });
    assert.equal(pulled.status, 200);
    assert.ok(!pulled.body.includes("NEVER STORE"));
    const envRow = JSON.parse(pulled.body.trim());
    assert.equal(envRow.row.harness, "antigravity");
    assert.equal(envRow.row.origin, "antigravity-web");
  });
});

describe("Authorization header handling (TOKEN-290)", () => {
  it("accepts Bearer%20, lowercase bearer, and plain Bearer while rejecting malformed headers", async () => {
    const s = await setup();
    const post = (authorization: string) =>
      handle(s.deps, {
        method: "POST",
        path: "/v1/otel/v1/logs",
        query: {},
        headers: { authorization, "content-type": "application/json" },
        body: JSON.stringify({ resourceLogs: [] }),
      });

    for (const header of [
      `Bearer ${s.ingest}`,
      `Bearer%20${s.ingest}`,
      `bearer ${s.ingest}`,
      `bearer%20${s.ingest}`,
      `  Bearer%20${s.ingest}  `,
    ]) {
      const res = await post(header);
      assert.equal(res.status, 200, `expected 200 for ${header}, got ${res.status}: ${res.body}`);
      assert.deepEqual(JSON.parse(res.body), { partialSuccess: {}, results: [], counts: {}, skipped: 0 });
    }

    for (const bad of [
      "Bearer%20garbage",
      "Bearer%20tka_ingest_aaaaaaaa_",
      "Bearer%20%ZZ",
      "Basic xyz",
      s.ingest,
    ]) {
      const res = await post(bad);
      assert.equal(res.status, 401, `expected 401 for ${bad}`);
      assert.equal(JSON.parse(res.body).error.code, "unauthorized");
    }
  });
});
