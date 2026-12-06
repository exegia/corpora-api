import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { imports, projection } from "./reference-projections.mjs";

const docs = fileURLToPath(new URL("../", import.meta.url));
const source = path.join(docs, "public/reference");
const pages = path.join(docs, "content/core/models");
const downloads = path.join(docs, "public/reference/models");
const json = (file) => JSON.parse(fs.readFileSync(path.join(source, file), "utf8"));
const revision = fs.readFileSync(path.join(source, "core-revision.txt"), "utf8").trim();
const schema = json("schema/model.json");
const groups = { Scalars: schema.scalars, Enums: schema.enums, Unions: schema.unions };
for (const file of fs.readdirSync(path.join(source, "schema/domains")).sort()) {
  groups[path.basename(file, ".json")] = json("schema/domains/" + file).types;
}
const all = Object.assign({}, ...Object.values(groups));
const ordered = Object.keys(all).sort();
const languages = {
  TypeScript: "ts",
  Rust: "rs",
  Python: "py",
  Swift: "swift",
  Kotlin: "kt",
  "C#": "cs",
};
const highlight = {
  TypeScript: "typescript",
  Rust: "rust",
  Python: "python",
  Swift: "swift",
  Kotlin: "kotlin",
  "C#": "csharp",
};
const native = {};
for (const lang of ["TypeScript", "Rust", "Swift"]) {
  const root = path.join(source, "generated", lang.toLowerCase());
  native[lang] = {};
  for (const file of fs.readdirSync(root)) {
    const lines = fs.readFileSync(path.join(root, file), "utf8").split("\n");
    for (let i = 0; i < lines.length; i++) {
      const match =
        /^(?:export (?:interface|type)|pub (?:struct|enum)|public (?:struct|enum)) (\w+)/.exec(
          lines[i],
        );
      if (!match) continue;
      let start = i;
      while (start && /^(?:\/\/\/|\/\*\*|#\[)/.test(lines[start - 1])) start--;
      if (!lines[i].startsWith("export type ")) {
        while (i < lines.length && lines[i] !== "}") i++;
        if (i === lines.length) throw Error("Unclosed declaration in " + file);
      }
      native[lang][match[1]] = lines.slice(start, i + 1).join("\n");
    }
  }
}
function code(name, lang) {
  const model = all[name];
  if (!native[lang]) return projection(name, model, lang, all);
  if (schema.scalars[name]) {
    const type = model[lang.toLowerCase()];
    return {
      TypeScript: "export type " + name + " = " + type,
      Rust: "pub type " + name + " = " + type + ";",
      Swift: "public typealias " + name + " = " + type,
    }[lang];
  }
  const result = native[lang][name];
  if (!result) throw Error("Missing " + lang + " binding for " + name);
  return result;
}

const slug = (name) => name.replace(/([a-z0-9])([A-Z])/g, "$1-$2").toLowerCase();
const link = (name) => "[" + name + "](/core/models/" + slug(name) + ")";
const tick = (value) => "`" + value + "`";
const esc = (s) =>
  s.replaceAll("|", "\\|").replaceAll("{", "&#123;").replaceAll("}", "&#125;").replaceAll(
    "<",
    "&lt;",
  );
const meta = (title, description) =>
  "---\ntitle: " + JSON.stringify(title) + "\ndescription: " + JSON.stringify(description) +
  "\n---\n\n";
const tabs = (children) =>
  "<Tabs items={" + JSON.stringify(Object.keys(languages)) + "}>\n" + children.join("\n") +
  "\n</Tabs>\n";
const tab = (lang, body) => "<Tab value=" + JSON.stringify(lang) + ">\n\n" + body + "\n\n</Tab>";
fs.mkdirSync(pages, { recursive: true });
fs.mkdirSync(downloads, { recursive: true });
const validPages = new Set(["index.mdx", "meta.json", ...ordered.map((n) => slug(n) + ".mdx")]);
for (const file of fs.readdirSync(pages)) {
  if (file.endsWith(".mdx") && !validPages.has(file)) fs.unlinkSync(path.join(pages, file));
}
const related = {};
for (const [name, model] of Object.entries(all)) {
  const deps = [model.extends, ...(model.variants ?? [])];
  for (const field of Object.values(model.fields ?? {})) {
    deps.push(...field.type.matchAll(/\w+/g).map((m) => m[0]), field.references?.split(".")[0]);
  }
  related[name] = [...new Set(deps.filter((dep) => dep && dep in all && dep !== name))].sort();
}
for (const name of ordered) {
  const model = all[name];
  let body = meta(name, model.description);
  const fields = { ...all[model.extends]?.fields, ...model.fields };
  if (model.fields) {
    body += "## Properties\n\n| Wire key | Type | Purpose |\n| --- | --- | --- |\n";
    for (const [key, field] of Object.entries(fields)) {
      const ref = field.references?.split(".");
      body += "| " + tick(field.wire_name ?? key) + " | " + tick(field.type) + " | " +
        esc(field.description ?? "") +
        (ref ? " References " + link(ref[0]) + "." + tick(ref[1]) + "." : "") + " |\n";
    }
  }
  if (model.values) body += "## Values\n\n" + model.values.map(tick).join(" · ") + "\n";
  if (related[name].length) body += "\n**Depends on** " + related[name].map(link).join(", ") + "\n";
  const uses = ordered.filter((n) => related[n].includes(name));
  if (uses.length) body += "\n**Used by** " + uses.map(link).join(", ") + "\n";
  body += "\n## Language reference\n\n" + tabs(
    Object.entries(languages).map(([lang, ext]) => {
      const filename = name + "." + ext;
      let snippet = code(name, lang);
      const pythonFile = {
        TextRange: "document",
        CanonicalGraph: "canonical_graph",
        Doc4cfReport: "doc4cf",
        Doc4cfVerdict: "doc4cf",
      }[name];
      const isPythonBinding = lang === "Python" && pythonFile;
      if (isPythonBinding) {
        const module = fs.readFileSync(
          path.join(source, "generated/python", pythonFile + ".py.txt"),
          "utf8",
        );
        const declaration = module.match(
          new RegExp("^class " + name + "\\([^\\n]+:\\n(?:(?: +[^\\n]*|)\\n)*", "m"),
        );
        if (!declaration) throw Error("Missing Python declaration for " + name);
        snippet = declaration[0].trimEnd();
      }
      fs.writeFileSync(path.join(downloads, filename), snippet + "\n");
      let label = (native[lang] || isPythonBinding)
        ? "Generated Core binding."
        : "Wire-shape example.";
      if (native[lang] && schema.scalars[name]) label = "Alias illustrating Core’s scalar mapping.";
      return tab(
        lang,
        label + ' <a download="' + filename + '" href="/reference/models/' + filename +
          '">Download ' + filename + "</a>\n" + "\n```" + highlight[lang] + "\n" + snippet +
          "\n```",
      );
    }),
  );
  fs.writeFileSync(path.join(pages, slug(name) + ".mdx"), body);
}
let index = meta(
  "Types and models",
  "Look up a wire key, follow a model dependency, or copy a typed declaration.",
);
const entries = Object.entries(groups).flatMap(([group, models]) =>
  Object.keys(models).map((name) => ({
    name,
    href: "/core/models/" + slug(name),
    group: group[0].toUpperCase() + group.slice(1),
    description: models[name].description,
  }))
);
index += "<ModelCatalog entries={" +
  JSON.stringify(entries.sort((a, b) => a.name.localeCompare(b.name))) + "} />\n\n";
index += "## Language downloads\n\n" + tabs(
  Object.entries(languages).map(([lang, ext]) => {
    const filename = "corpora." + ext + (native[lang] ? ".txt" : "");
    let names = ordered;
    // Python tagged variants inherit from the concrete TypedDict declarations.
    if (lang === "Python") names = [...ordered.filter((n) => n !== "Node"), "Node"];
    if (lang === "C#") {
      names = [
        ...Object.keys(schema.scalars),
        ...ordered.filter((n) => !(n in schema.scalars)),
      ];
    }
    const sourceText = [imports[lang], ...names.map((n) => code(n, lang))].filter(Boolean).join(
      "\n\n",
    );
    fs.writeFileSync(path.join(downloads, filename), sourceText + "\n");
    const note = native[lang]
      ? "[Download generated modules with imports and support types](/reference/" +
        lang.toLowerCase() +
        "-modules.zip) · [Source](https://github.com/exegia/corpora-core/tree/" + revision +
        "/generated/" + lang.toLowerCase() + ")"
      : "Schema-derived wire shapes for the shared catalog.";

    return tab(
      lang,
      note + '\n\n<ResourceFile href="/reference/models/' + filename + '" label="All ' + lang +
        ' declarations" />',
    );
  }),
);
fs.writeFileSync(path.join(pages, "index.mdx"), index);
fs.writeFileSync(
  path.join(pages, "meta.json"),
  JSON.stringify({
    title: "Types and models",
    pages: Object.entries(groups).flatMap(([group, models]) => [
      "---" + group[0].toUpperCase() + group.slice(1) + "---",
      ...Object.keys(models).sort().map(slug),
    ]),
  }),
);
