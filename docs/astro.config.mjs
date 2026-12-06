// @ts-check
import { defineConfig } from "astro/config";
import tailwindcss from "@tailwindcss/vite";
import press from "@fumapress/astro";
import vercel from "@astrojs/vercel";

export default defineConfig({
  site: "https://docs.exegia.co",
  adapter: vercel(),
  markdown: { syntaxHighlight: false },
  integrations: [
    press({
      components: "./src/mdx-components.tsx",
      // Sätteri wraps fenced code in a pre. Keep the inner element as code so
      // Fumadocs highlights it and renders exactly one copyable frame.
      mdastPlugins: [{
        name: "fenced-code-element",
        code(node, ctx) {
          ctx.setProperty(node, "data", { hName: "code", ...node.data });
        },
      }],
      collections: { docs: { dir: "content" } },
      lastModified: true,
      includeProcessedMarkdown: true,
    }),
  ],
  vite: {
    plugins: [tailwindcss()],
  },
});
