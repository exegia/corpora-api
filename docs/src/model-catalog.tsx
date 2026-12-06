"use client";

import { useId, useState } from "react";

interface Entry {
  name: string;
  href: string;
  description: string;
  group: string;
}

export function ModelCatalog({ entries }: { entries: Entry[] }) {
  const id = useId();
  const [term, setTerm] = useState("");
  const [group, setGroup] = useState("");
  const needle = term.trim().toLowerCase();
  const filtered = entries.filter((entry) =>
    (!group || group === entry.group) &&
    (entry.name + " " + entry.description).toLowerCase().includes(needle)
  );
  return (
    <div className="model-catalog">
      <div className="catalog-controls">
        <div>
          <label htmlFor={id + "-search"}>Find a model</label>
          <input
            id={id + "-search"}
            type="search"
            value={term}
            placeholder="Name or purpose"
            onChange={(event) => setTerm(event.target.value)}
          />
        </div>
        <div>
          <label htmlFor={id + "-domain"}>Domain</label>
          <select
            id={id + "-domain"}
            value={group}
            onChange={(event) => setGroup(event.target.value)}
          >
            <option value="">All domains</option>
            {[...new Set(entries.map((entry) => entry.group))].map((name) => (
              <option key={name}>{name}</option>
            ))}
          </select>
        </div>
      </div>
      <p role="status">{filtered.length} {filtered.length === 1 ? "model" : "models"}</p>
      <ul>
        {filtered.map((entry) => (
          <li key={entry.name}>
            <a href={entry.href}>{entry.name}</a>
            <span>{entry.description}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}
