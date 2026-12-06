import { GraphQLError } from "graphql";

type Params = Record<string, string | number | boolean | null | undefined>;
type Upload = { filename: string; base64: string };
type ConversionKind = "tei" | "epub" | "pdf";

function badInput(message: string) {
  return new GraphQLError(message, { extensions: { code: "BAD_USER_INPUT" } });
}

function multipart({ filename, base64 }: Upload) {
  if (!filename || filename === "." || filename === ".." || /[/\\\x00-\x1f\x7f]/.test(filename)) {
    throw badInput("Supply a filename without a directory.");
  }
  // Check the encoded length before allocating the decoded buffer.
  if (base64.length > 4_000_000 || base64.length % 4 !== 0) {
    throw badInput("Supply a base64 file of at most 3,000,000 decoded bytes.");
  }
  const bytes = Buffer.from(base64, "base64");
  if (bytes.toString("base64") !== base64) throw badInput("Invalid base64 file.");
  const form = new FormData();
  form.set("file", new Blob([bytes]), filename);
  return form;
}

// One instance per request. FastAPI verifies the supplied credential for each route.
export function corporaApi(origin: URL, authorization?: string) {
  async function request(path: string, params: Params, body?: FormData) {
    const url = new URL(path, origin);
    for (const [key, value] of Object.entries(params)) {
      if (value != null) url.searchParams.set(key, String(value));
    }
    let response: Response;
    try {
      response = await fetch(url, {
        method: body ? "POST" : "GET",
        headers: authorization ? { Authorization: authorization } : {},
        ...(body && { body }),
        redirect: "error",
      });
    } catch {
      throw new GraphQLError("Corpora API is unavailable.", { extensions: { code: "UPSTREAM_UNAVAILABLE" } });
    }
    if (!response.ok) {
      await response.body?.cancel();
      const codes: Record<number, string> = {
        401: "UNAUTHENTICATED",
        403: "FORBIDDEN",
        404: "NOT_FOUND",
        413: "BAD_USER_INPUT",
        415: "BAD_USER_INPUT",
        422: "BAD_USER_INPUT",
      };
      throw new GraphQLError(`Corpora API returned HTTP ${response.status}.`, {
        extensions: { code: codes[response.status] ?? "UPSTREAM_ERROR", status: response.status },
      });
    }
    return response;
  }

  return {
    async browse(id: string, view: string, params: Params) {
      if (!/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(id)) {
        throw badInput("Supply a corpus UUID.");
      }
      const response = await request(`/v1/corpora/${id}/${view}`, params);
      if (view !== "versions") return response.json();
      // REST uses 64-bit sequence numbers. Preserve the original digits for GraphQL IDs.
      return JSON.parse(await response.text(), (key, value, context?: { source: string }) =>
        context && typeof value === "number" && ["sequence", "current_sequence", "next_before"].includes(key)
          ? context.source
          : value
      );
    },
    async validate(file: Upload) {
      return (await request("/v1/validate", {}, multipart(file))).json();
    },
    async convert(kind: ConversionKind, file: Upload, params: Params) {
      const response = await request(`/v1/conversions/${kind}-to-tf`, params, multipart(file));
      return {
        status: response.headers.get("X-Conversion-Status"),
        sourceSha256: response.headers.get("X-Source-SHA256"),
        artifactSha256: response.headers.get("X-Artifact-SHA256"),
        archiveBase64: Buffer.from(await response.arrayBuffer()).toString("base64"),
      };
    },
  };
}

export type Context = { api: ReturnType<typeof corporaApi> };
type BrowseArgs = { corpusId: string } & Params;
type ConvertArgs = { file: Upload; options?: Params; languages?: string; repair?: boolean };

function browse(view: string) {
  return (_: unknown, { corpusId, ...params }: BrowseArgs, { api }: Context) =>
    api.browse(corpusId, view, params);
}

export const resolvers = {
  Query: {
    index: browse("index"),
    sections: browse("sections"),
    passages: browse("content"),
    versions: browse("versions"),
    node: (_: unknown, { corpusId, node }: { corpusId: string; node: number }, { api }: Context) =>
      api.browse(corpusId, `nodes/${node}`, {}),
  },
  Mutation: {
    convertTei: (_: unknown, { file, options }: ConvertArgs, { api }: Context) =>
      api.convert("tei", file, options ?? {}),
    convertEpub: (_: unknown, { file, repair }: ConvertArgs, { api }: Context) =>
      api.convert("epub", file, { repair }),
    convertPdf: (_: unknown, { file, languages }: ConvertArgs, { api }: Context) =>
      api.convert("pdf", file, { languages: languages?.replace("_", "+") }),
    validate: (_: unknown, { file }: ConvertArgs, { api }: Context) => api.validate(file),
  },
};
