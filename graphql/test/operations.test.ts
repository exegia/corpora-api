import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test, type TestContext } from "node:test";
import { buildSchema, graphql } from "graphql";
import { corporaApi, resolvers } from "../api.ts";

const schema = buildSchema(readFileSync(new URL("../schema.graphql", import.meta.url), "utf8"));
for (const [name, resolve] of Object.entries(resolvers.Query)) {
  schema.getQueryType()!.getFields()[name]!.resolve = resolve;
}
for (const [name, resolve] of Object.entries(resolvers.Mutation)) {
  schema.getMutationType()!.getFields()[name]!.resolve = resolve;
}

const id = "00000000-0000-4000-8000-000000000001";
const origin = new URL("http://127.0.0.1:8000");
const file = { filename: "sample.zip", base64: "AP8=" };

function execute(source: string, variables = {}, authorization?: string) {
  return graphql({
    schema, source, variableValues: variables,
    contextValue: { api: corporaApi(origin, authorization) },
  });
}

function upstream(t: TestContext, handle: (req: Request) => Promise<Response> | Response) {
  return t.mock.method(globalThis, "fetch", (url: URL, init: RequestInit) =>
    handle(new Request(url, init))
  );
}

test("conversion preserves uploaded bytes, format options, ZIP bytes and gated status", async (t) => {
  const cases = [
    ["convertTei", "options: {choice: edited, allow_no_namespace: false}", "tei", "choice=edited&allow_no_namespace=false"],
    ["convertEpub", "repair: true", "epub", "repair=true"],
    ["convertPdf", "languages: eng_heb", "pdf", "languages=eng%2Bheb"],
  ] as const;
  for (const [field, options, kind, query] of cases) {
    const mock = upstream(t, async (req) => {
      assert.equal(req.method, "POST");
      assert.equal(req.url, `${origin.origin}/v1/conversions/${kind}-to-tf?${query}`);
      assert.equal(req.headers.get("authorization"), "Bearer fixture");
      const part = (await req.formData()).get("file");
      assert.ok(part instanceof File);
      assert.equal(part.name, file.filename);
      assert.deepEqual([...new Uint8Array(await part.arrayBuffer())], [0, 255]);
      return new Response(new Uint8Array([80, 75]), { headers: {
        "X-Conversion-Status": kind === "pdf" ? "gated" : "converted",
        "X-Source-SHA256": "source", "X-Artifact-SHA256": "archive",
      } });
    });
    const result = await execute(`mutation($file: UploadInput!) {
      result: ${field}(file: $file, ${options}) { status archiveBase64 sourceSha256 artifactSha256 }
    }`, { file }, "Bearer fixture");
    assert.equal(result.errors, undefined);
    assert.deepEqual({ ...(result.data?.result as object) }, {
      status: kind === "pdf" ? "gated" : "converted", archiveBase64: "UEs=",
      sourceSha256: "source", artifactSha256: "archive",
    });
    mock.mock.restore();
  }
});

test("validation preserves an invalid verdict and nullable checks", async (t) => {
  upstream(t, (req) => {
    assert.equal(new URL(req.url).pathname, "/v1/validate");
    return Response.json({ corpus: "test", path: file.filename, valid: false,
      checks: { tf: false, cf: null }, reasons: ["unloadable"] });
  });
  const result = await execute(
    "mutation($file: UploadInput!) { validate(file: $file) { valid checks reasons } }", { file }
  );
  assert.equal(result.errors, undefined);
  assert.deepEqual({ ...(result.data?.validate as object) }, {
    valid: false, checks: { tf: false, cf: null }, reasons: ["unloadable"],
  });
});

test("invalid filenames, base64, oversize uploads, and malformed UUIDs stay local", async (t) => {
  const mock = upstream(t, () => { throw new Error("Unexpected upstream request"); });
  for (const invalid of [
    { ...file, filename: "../sample.zip" }, { ...file, base64: "!!!=" },
    { ...file, base64: "A".repeat(4_000_004) },
  ]) {
    const result = await execute("mutation($file: UploadInput!) { validate(file: $file) { valid } }", { file: invalid });
    assert.equal(result.errors?.[0]?.extensions.code, "BAD_USER_INPUT");
  }
  const result = await execute('{ index(corpusId: "..") { toc } }');
  assert.equal(result.errors?.[0]?.extensions.code, "BAD_USER_INPUT");
  assert.equal(mock.mock.callCount(), 0);
});

test("browsing delegates each view and preserves partial data, denied reads and a 64-bit cursor", async (t) => {
  const prefix = `/v1/corpora/${id}/`;
  const seen = new Set<string>();
  upstream(t, (req) => {
    assert.equal(req.headers.get("authorization"), null);
    const url = new URL(req.url);
    assert.ok(url.pathname.startsWith(prefix));
    const view = url.pathname.slice(prefix.length);
    seen.add(view);
    switch (view) {
      case "index": return Response.json({ toc: { title: "Genesis" } });
      case "sections":
        assert.equal(url.searchParams.get("parent"), "A & B");
        return Response.json({ next_offset: 50 });
      case "content":
        assert.equal(url.searchParams.get("fmt"), "text-orig-full");
        assert.equal(url.searchParams.get("offset"), "0");
        return Response.json({ passages: [{ text: "Hello" }] });
      case "nodes/9": return new Response(null, { status: 404 });
      case "versions":
        assert.equal(url.searchParams.get("before"), "9223372036854775807");
        return new Response('{"next_before":9223372036854775806}');
      default: throw new Error("Unexpected route");
    }
  });
  const result = await execute(`query($id: ID!) {
    index(corpusId: $id) { toc }
    sections(corpusId: $id, parent: "A & B") { next_offset }
    passages(corpusId: $id, fmt: "text-orig-full", offset: 0) { passages { text } }
    node(corpusId: $id, node: 9) { text }
    versions(corpusId: $id, before: "9223372036854775807") { next_before }
  }`, { id });
  assert.equal(seen.size, 5);
  assert.equal(result.errors?.length, 1);
  assert.equal(result.errors[0]?.extensions.status, 404);
  assert.deepEqual(JSON.parse(JSON.stringify(result.data)), {
    index: { toc: { title: "Genesis" } }, sections: { next_offset: 50 },
    passages: { passages: [{ text: "Hello" }] }, node: null,
    versions: { next_before: "9223372036854775806" },
  });
});
