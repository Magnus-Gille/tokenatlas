import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { describe, it } from "node:test";
import { checkTarget } from "../contract/suite.ts";

describe("contract runner target and credentials", () => {
  it("requires HTTPS except on loopback and refuses other schemes", () => {
    for (const ok of ["https://ingest.example", "http://127.0.0.1:8787", "http://localhost:8787", "http://[::1]:8787"]) assert.doesNotThrow(() => checkTarget(ok), ok);
    for (const bad of ["http://ingest.example", "http://10.0.0.5", "ftp://x", "not a url", "http://localhost.evil.example"]) assert.throws(() => checkTarget(bad), undefined, bad);
  });
  it("does not accept token values on the command line", () => {
    const run = spawnSync(process.execPath, ["--no-warnings", new URL("../contract/run.ts", import.meta.url).pathname, "--url", "https://x.example", "--ingest-token", "a", "--read-token", "b"], { encoding: "utf8", env: { PATH: process.env.PATH } });
    assert.notEqual(run.status, 0);
    assert.match(run.stderr, /Unknown option|--ingest-token/);
  });
});
