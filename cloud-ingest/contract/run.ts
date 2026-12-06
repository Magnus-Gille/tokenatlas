// Usage:
//   node contract/run.ts --local                          reference implementation (node:sqlite), no network
//   TOKENATLAS_CONTRACT_INGEST_TOKEN=... TOKENATLAS_CONTRACT_READ_TOKEN=... node contract/run.ts --url https://ingest.example
// Tokens come only from the environment (command-line arguments are readable by every local process and land in shell history).
// The target must be https:// (plain http:// only for loopback). The suite writes test rows (a random session id per run) to the
// target; point it at a staging tenant, not at production data you care about.
import { after } from "node:test";
import { parseArgs } from "node:util";
import { checkTarget, runContract } from "./suite.ts";

const { values } = parseArgs({ options: { url: { type: "string" }, local: { type: "boolean" }, "daily-cap": { type: "string" } } });

if (values.local) {
  const { startLocal } = await import("./local-server.ts");
  const s = await startLocal();
  after(() => s.close());
  runContract({ baseUrl: s.url, ingestToken: s.ingestToken, readToken: s.readToken, dailyCap: s.dailyCap });
} else {
  const ingestToken = process.env.TOKENATLAS_CONTRACT_INGEST_TOKEN;
  const readToken = process.env.TOKENATLAS_CONTRACT_READ_TOKEN;
  if (!values.url || !ingestToken || !readToken) {
    console.error("need --url and the TOKENATLAS_CONTRACT_INGEST_TOKEN / TOKENATLAS_CONTRACT_READ_TOKEN environment variables (or --local)");
    process.exit(2);
  }
  try {
    checkTarget(values.url);
  } catch (e) {
    console.error((e as Error).message);
    process.exit(2);
  }
  runContract({ baseUrl: values.url, ingestToken, readToken, dailyCap: values["daily-cap"] ? Number(values["daily-cap"]) : undefined });
}
