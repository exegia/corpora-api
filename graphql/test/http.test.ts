import assert from "node:assert/strict";
import { once } from "node:events";
import { createServer } from "node:http";
import { test } from "node:test";
import { gql } from "@apollo/client";
import { createCorporaClient } from "../client.ts";
import { startGateway } from "../server.ts";

test("Apollo Client reaches the HTTP endpoint and authorization stays request-scoped", async (t) => {
  const id = "00000000-0000-4000-8000-000000000001";
  const seen: (string | undefined)[] = [];
  const upstream = createServer((req, res) => {
    assert.equal(req.url, `/v1/corpora/${id}/index`);
    seen.push(req.headers.authorization);
    res.writeHead(req.headers.authorization ? 200 : 401, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ toc: ["Genesis"] }));
  });
  upstream.listen(0, "127.0.0.1");
  await once(upstream, "listening");
  t.after(() => new Promise<void>((resolve) => upstream.close(() => resolve())));
  const address = upstream.address();
  assert.ok(address && typeof address !== "string");
  const gateway = await startGateway(new URL(`http://127.0.0.1:${address.port}`), 0);
  t.after(gateway.stop);
  const query = gql`query Index($id: ID!) { index(corpusId: $id) { toc } }`;
  const variables = { id };
  const client = createCorporaClient(gateway.url, "fixture");
  const result = await client.query<{ index: { toc: string[] } }>({ query, variables });
  assert.deepEqual(result.data?.index.toc, ["Genesis"]);
  const anonymous = await createCorporaClient(gateway.url).query({
    query, variables, errorPolicy: "all",
  });
  assert.match(anonymous.error?.message ?? "", /401/);
  assert.deepEqual(seen, ["Bearer fixture", undefined]);
});
