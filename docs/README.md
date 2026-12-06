# Corpora Docs

Astro/Fumapress site for `docs.exegia.co`. Its `/api` pages are generated from
`openapi.json`, exported from the FastAPI app with
`uv run python scripts/export_openapi.py` at the repository root.
The playground calls `https://api.exegia.co/v1/*` and documents bearer auth,
multipart conversion uploads, ZIP responses, and PDF score-gated reports.
The `/api` reference also documents `POST /v1/checks/text-fabric` for a
bounded static TF ZIP preflight. The API MCP server at `api.exegia.co/v1/mcp/`
exposes the matching `check_text_fabric_archive` tool and `text_fabric_checker`
host prompt; the docs site's `/mcp` remains documentation search.

## Development

```sh
npm run dev
```

`npm run types:check` and `npm run build` verify the site. On Vercel, create an
Astro project from `exegia/corpora-api` with Root Directory `docs` and attach
`docs.exegia.co`. The Vercel adapter serves documentation search at `/mcp`
and AI chat; OpenAPI pages are prerendered.

`npm install` applies the version-checked `fumadocs-openapi` 12.6.2 example
patch. It unwraps sampled JSON examples before the playground clones them.
Remove the patch after upgrading to a version that fixes this upstream.

AI chat uses Vercel's deployment OIDC token for AI Gateway authentication, or
`AI_GATEWAY_API_KEY` outside Vercel. It returns 503 until
`UPSTASH_REDIS_REST_URL` and `UPSTASH_REDIS_REST_TOKEN` are set in the Vercel project. The request guard
caps body size, message count, and requests per hour. `/llms.txt` and
`/llms-full.txt` are generated automatically.

## Content sources

The sidebar groups setup, contributor help and five library references. The API
operations keep their published URLs when grouped under Endpoints. The CLI
examples and recordings come from `exegia/homebrew-corpora`.

The model catalog reads the Core schema and generated sources in
`public/reference`. To refresh them after updating the API's
`corpora-schema-types` pin, run the following from the repository root:

```sh
uv run python docs/scripts/refresh-core-reference.py /path/to/corpora-core
```

The docs build generates a page per named type plus language downloads.
TypeScript, Rust and Swift declarations come from Core. Python uses its upstream
bindings when available. Additional Python, Kotlin and C# examples describe wire
shapes. The language index distinguishes source modules from declaration excerpts.

The GraphQL explorer uses the SDL from the [development gateway snapshot](https://github.com/exegia/corpora-api/tree/d6b89d6d7dffe80489e7dbc2af1b7a614b1f0000/graphql).
Schema queries execute in the browser. The downloadable live explorer sends
requests through loopback to the developer's gateway. MCP setup lives under
`/mcp-tools`; the documentation MCP server owns `/mcp`.
