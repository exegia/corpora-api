"use client";

import { useState } from "react";

export function ResourceFile({ href, label }: { href: string; label: string }) {
  const [status, setStatus] = useState("");
  async function copy() {
    try {
      const response = await fetch(href);
      if (!response.ok) throw new Error();
      await navigator.clipboard.writeText(await response.text());
      setStatus("Copied");
    } catch {
      setStatus("Copy unavailable. Use Download.");
    }
  }
  return (
    <div className="resource-file">
      <strong>{label}</strong>
      <a href={href} download>Download</a>
      <button type="button" onClick={copy}>Copy</button>
      <span role="status">{status}</span>
    </div>
  );
}
