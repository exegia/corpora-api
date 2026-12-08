import assert from "node:assert/strict";
import { readFile, writeFile } from "node:fs/promises";
import { test } from "node:test";
import { createEpubClient } from "../epub-client.ts";

// Opt in with an isolated owner account, a fresh job UUID and a disposable directory.
test("owner client converts, replays, and retrieves the complete illustrated EPUB bundle", {
  skip: process.env.RUN_EPUB_CLIENT_E2E !== "1",
}, async () => {
  const { CORPORA_USER_TOKEN, EPUB_SOURCE, EPUB_OUTPUT, EPUB_JOB_ID, EPUB_ARCHIVE } = process.env;
  assert.ok(CORPORA_USER_TOKEN && EPUB_SOURCE && EPUB_OUTPUT && EPUB_JOB_ID && EPUB_ARCHIVE);
  const client = createEpubClient(CORPORA_USER_TOKEN);
  const phases: string[] = [];
  await client.convert(EPUB_JOB_ID, EPUB_SOURCE, EPUB_OUTPUT, phase => phases.push(phase));
  assert.deepEqual(phases, ["validating", "converting", "finalizing", "uploading"]);
  await client.convert(EPUB_JOB_ID, EPUB_SOURCE, EPUB_OUTPUT, () => {});
  const reopened = createEpubClient(CORPORA_USER_TOKEN);
  const receipt = await reopened.progress(EPUB_JOB_ID);
  assert.equal(receipt.status, "succeeded");
  const archive = await reopened.bundle(EPUB_JOB_ID);
  assert.equal(receipt.bundle_bytes, archive.length);
  await writeFile(EPUB_ARCHIVE, archive, { flag: "wx" });
  assert.deepEqual(await readFile(EPUB_OUTPUT + "/sources/original.epub"), await readFile(EPUB_SOURCE));
});

test("fresh owner reads require an intact bundle and keep the bearer on the API origin", async t => {
  const id = "00000000-0000-4000-8000-000000000001";
  const client = createEpubClient("owner");
  const requests: Request[] = [];
  t.mock.method(globalThis, "fetch", async (url: URL, init: RequestInit) => {
    const request = new Request(url, init);
    requests.push(request);
    return url.origin === "https://api.exegia.co"
      ? Response.json({ download_url: "https://storage.example/bundle", size: 3, sha256: "wrong" })
      : new Response("zip");
  });
  await assert.rejects(client.bundle(id), /integrity/);
  assert.equal(requests[0]?.url, "https://api.exegia.co/v1/sidecar/epub/jobs/" + id + "/bundle");
  assert.equal(requests[0]?.headers.get("authorization"), "Bearer owner");
  assert.equal(requests[1]?.headers.get("authorization"), null);
});
