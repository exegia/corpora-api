# GraphQL for Corpora CLI operations

Run FastAPI and the Apollo gateway in separate terminals. Use Node 24 or newer.

1. From the repository root, start FastAPI with `uv run uvicorn corpora_api.app:app --port 8000`.
2. In `graphql/`, run `npm ci`, then `npm start`. Send GraphQL requests to `http://127.0.0.1:4000/v1/graphql`.

Set `CORPORA_API_ORIGIN` to use another trusted FastAPI origin. The gateway binds to loopback and forwards the caller's `Authorization` header to that origin. For validation and version history, supply a Supabase user access token. Public corpus reads support anonymous callers. Conversion follows the API's configured service-token policy.

The npm lock uses an override for `@graphql-tools/utils` because Apollo Server 5.5.4 caps its dependency below the patched release. Recheck the override when upgrading Apollo Server.

| CLI operation | GraphQL fields | Input and result |
| --- | --- | --- |
| `convert` | `convertTei`, `convertPdf` mutations | Upload a source file. Select the ZIP bytes, conversion status, or SHA-256 digests. A gated PDF returns a review archive. |
| `validate` | `validate` mutation | Upload a corpus archive. Inspect `valid`, `checks`, and `reasons`, including when the archive fails validation. |
| `show` | `index`, `sections`, `passages`, `node`, `versions` queries | Browse a stored corpus by UUID. Use `next_offset` for sections and passages and `next_before` for versions. |

### Read passages with Apollo Client

Run this module from `graphql/` with a readable corpus UUID in `CORPUS_ID`. The optional token belongs to the current caller.

```ts
import { gql } from "@apollo/client";
import { createCorporaClient } from "./client.ts";

const client = createCorporaClient(
  "http://127.0.0.1:4000/v1/graphql",
  process.env.CORPORA_ACCESS_TOKEN,
);
const result = await client.query({
  query: gql`
    query ReadPassages($id: ID!) {
      passages(corpusId: $id, limit: 5) {
        passages { ref text }
        next_offset
      }
    }
  `,
  variables: { id: process.env.CORPUS_ID },
});
console.log(result.data);
```

### Upload a file

Supply the original filename and padded base64 in a GraphQL variable. In Node, create the variable with `{ filename: "edition.xml", base64: (await readFile("edition.xml")).toString("base64") }` using `readFile` from `node:fs/promises`. The decoded upload limit is 3,000,000 bytes. The API limits the returned ZIP to 4,000,000 bytes before base64 encoding.

```graphql
mutation Convert($file: UploadInput!) {
  convertTei(file: $file, options: { choice: edited }) {
    status
    archiveBase64
    artifactSha256
  }
}
```

Use `Buffer.from(archiveBase64, "base64")` to recover the ZIP. Upstream HTTP failures appear in the affected field's GraphQL errors with `extensions.status`. Run `npm run typecheck` and `npm test` in this directory to check the adapter and its client. The full field and option list is in [schema.graphql](schema.graphql).

### Convert an EPUB from a Node client app

Install Corpora CLI with its Core EPUB tools on the client machine. Pass the signed-in
owner's access token to the local client. Save the job UUID before starting the sidecar
and reuse it when retrying or reopening the app. The gateway accepts TEI and PDF uploads.

```ts
import { randomUUID } from "node:crypto";
import { writeFile } from "node:fs/promises";
import { createEpubClient } from "./epub-client.ts";

const epub = createEpubClient(process.env.CORPORA_USER_TOKEN!);
const jobId = randomUUID();
console.log(jobId);
await epub.convert(jobId, "edition.epub", "edition-tf", phase => console.log(phase));
console.log(await epub.progress(jobId));
await writeFile("edition.zip", await epub.bundle(jobId));
```
