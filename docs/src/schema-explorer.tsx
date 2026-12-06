"use client";

import { useId, useState } from "react";
import type { GraphQLSchema } from "graphql";

const examples = {
  "Query fields": "{\n  __schema {\n    queryType { fields { name } }\n  }\n}",
  "Passage fields":
    '{\n  __type(name: "Passage") {\n    name\n    fields { name type { kind name ofType { name } } }\n  }\n}',
  "Mutation fields": "{\n  __schema {\n    mutationType { fields { name } }\n  }\n}",
};
let schema: GraphQLSchema | undefined;

export function SchemaExplorer() {
  const id = useId();
  const [query, setQuery] = useState(examples["Query fields"]);
  const [result, setResult] = useState("");
  const [busy, setBusy] = useState(false);
  async function run() {
    setBusy(true);
    try {
      const { buildSchema, graphql } = await import("graphql");
      if (!schema) {
        const response = await fetch("/reference/schema.graphql");
        if (!response.ok) throw new Error("The schema could not be loaded.");
        schema = buildSchema(await response.text());
      }
      const reply = await graphql({
        schema,
        source: query,
        fieldResolver() {
          throw new Error("For corpus data, use the local gateway below.");
        },
      });
      setResult(JSON.stringify(reply, null, 2));
    } catch (error) {
      setResult(error instanceof Error ? error.message : "Query failed");
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="schema-explorer">
      <label htmlFor={id + "-preset"}>Example</label>
      <select
        id={id + "-preset"}
        onChange={(e) => {
          setQuery(examples[e.target.value as keyof typeof examples]);
          setResult("");
        }}
      >
        {Object.keys(examples).map((k) => <option key={k}>{k}</option>)}
      </select>
      <label htmlFor={id}>Query</label>
      <textarea
        id={id}
        value={query}
        spellCheck={false}
        rows={6}
        onChange={(e) => setQuery(e.target.value)}
      />
      <button type="button" disabled={busy} onClick={run}>
        {busy ? "Running…" : "Run schema query"}
      </button>
      {result && <pre aria-live="polite" tabIndex={0}>{result}</pre>}
    </div>
  );
}
