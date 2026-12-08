// Node entry point for client apps. Never spawn the converter in the HTTP gateway.
import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { once } from "node:events";
import { resolve } from "node:path";
import { createInterface } from "node:readline";

export function createEpubClient(token: string, apiOrigin = "https://api.exegia.co") {
  if (!token) throw new Error("Sign in before starting an EPUB job.");
  const origin = new URL(apiOrigin);
  if (origin.href !== origin.origin + "/" || (origin.protocol !== "https:" &&
      !(origin.protocol === "http:" && ["localhost", "127.0.0.1", "[::1]"].includes(origin.hostname)))) {
    throw new Error("Supply a trusted HTTPS API origin or a local development origin.");
  }
  function endpoint(jobId: string) {
    if (!/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(jobId)) throw new Error("Invalid job ID.");
    return new URL("/v1/sidecar/epub/jobs/" + jobId, origin);
  }
  async function ownerRead(url: URL) {
    const res = await fetch(url, { headers: { Authorization: "Bearer " + token }, redirect: "error" });
    if (!res.ok) throw new Error("Owner job request returned HTTP " + res.status);
    return res.json();
  }

  return {
    async convert(jobId: string, source: string, output: string, onProgress: (phase: string) => void, repair = false) {
      endpoint(jobId);
      const args = ["sidecar", "convert", resolve(source), "--format", "epub", "-o", resolve(output),
        "--job-id", jobId, "--api-url", origin.origin];
      if (repair) args.push("--repair");
      const child = spawn("corpora", args, {
        env: { ...process.env, CORPORA_USER_TOKEN: token }, stdio: ["ignore", "pipe", "inherit"],
      });
      let succeeded = false;
      const lines = createInterface({ input: child.stdout, crlfDelay: Infinity });
      try {
        const [[code]] = await Promise.all([once(child, "close"), (async () => {
          for await (const line of lines) {
            const event = JSON.parse(line);
            if (event.job_id !== jobId) throw new Error("Unexpected sidecar job ID.");
            if (event.type === "progress") onProgress(event.phase);
            if (event.type === "finished") succeeded = event.outcome === "succeeded";
          }
        })()]);
        if (code !== 0 || !succeeded) throw new Error("EPUB sidecar did not complete successfully.");
      } finally {
        lines.close();
        if (child.exitCode === null && !child.signalCode) child.kill();
      }
    },
    progress(jobId: string) { return ownerRead(endpoint(jobId)); },
    async bundle(jobId: string) {
      const ticket = await ownerRead(new URL(endpoint(jobId).href + "/bundle"));
      const url = new URL(ticket.download_url);
      if (url.protocol !== "https:" && !(url.origin === origin.origin && url.protocol === "http:")) {
        throw new Error("Invalid bundle download URL.");
      }
      const response = await fetch(url, { redirect: "error" });
      if (!response.ok) throw new Error("Bundle download returned HTTP " + response.status);
      const bytes = Buffer.from(await response.arrayBuffer());
      if (bytes.length !== ticket.size || createHash("sha256").update(bytes).digest("hex") !== ticket.sha256) {
        throw new Error("Downloaded bundle failed integrity verification.");
      }
      return bytes;
    },
  };
}
