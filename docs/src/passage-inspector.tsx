"use client";

import { useState } from "react";

/** The five word slots in the downloadable tiny.corpus fixture, in node order. */
export function PassageInspector({ words }: { words: string[] }) {
  const [selected, setSelected] = useState(0);
  const node = selected + 1;

  return (
    <div className="passage-inspector">
      <div role="group" aria-label="Select a word to inspect its node" className="passage-words">
        {words.map((word, index) => (
          <button key={index} type="button" aria-pressed={selected === index}
            onClick={() => setSelected(index)}>
            {word.trimEnd()}
          </button>
        ))}
      </div>
      <output aria-live="polite">
        <span>Node {node}</span>
        <code>text = {JSON.stringify(words[selected])}</code>
      </output>
    </div>
  );
}
