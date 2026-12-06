// Wire-shape examples for languages without complete upstream model coverage.
const primitives = {
  Python: {
    String: "str",
    bool: "bool",
    u32: "int",
    i64: "int",
    f64: "float",
    NodeId: "int",
    EpochMillis: "int",
    Json: "object",
  },
  Kotlin: {
    String: "String",
    bool: "Boolean",
    u32: "UInt",
    i64: "Long",
    f64: "Double",
    NodeId: "ULong",
    EpochMillis: "Long",
    Json: "JsonElement",
  },
  "C#": {
    String: "string",
    bool: "bool",
    u32: "uint",
    i64: "long",
    f64: "double",
    NodeId: "ulong",
    EpochMillis: "long",
    Json: "JsonElement",
  },
};

function fieldType(source, lang) {
  const inner = (type) => fieldType(type, lang);
  if (source.endsWith("?")) {
    return inner(source.slice(0, -1)) + (lang === "Python" ? " | None" : "?");
  }
  if (source.endsWith("[]")) {
    const item = inner(source.slice(0, -2));
    return lang === "Python" ? "list[" + item + "]" : "List<" + item + ">";
  }
  const map = /^Map<String, (.+)>$/.exec(source);
  if (map) {
    const item = inner(map[1]);
    if (lang === "Python") return "dict[str, " + item + "]";
    return (lang === "Kotlin" ? "Map<String, " : "Dictionary<string, ") + item + ">";
  }
  if (["CorpusId", "DocumentId", "Uuid", "Timestamp"].includes(source)) {
    return primitives[lang].String;
  }
  return primitives[lang][source] ?? source;
}

const quote = JSON.stringify;
const tag = (value) =>
  value.split(/[^a-zA-Z0-9]+/).map((word) => word[0].toUpperCase() + word.slice(1)).join("");

export function projection(name, model, lang, all) {
  if (!model.fields && !model.values && !model.variants) {
    const type = fieldType(name, lang);
    if (lang === "Python") return "type " + name + " = " + type;
    if (lang === "Kotlin") return "typealias " + name + " = " + type;
    return "using " + name + " = " +
      (type === "JsonElement" ? "System.Text.Json.JsonElement" : type) + ";";
  }
  if (model.values) {
    if (lang === "Python") {
      return "type " + name + " = Literal[" + model.values.map((v) => quote(v)).join(", ") + "]";
    }
    if (lang === "Kotlin") {
      return "@Serializable\nenum class " + name + " {\n" +
        model.values.map((v) => "    @SerialName(" + quote(v) + ") " + tag(v)).join(",\n") + "\n}";
    }
    return "[JsonConverter(typeof(JsonStringEnumConverter<" + name + ">))]\npublic enum " + name +
      "\n{\n" +
      model.values.map((v) => "    [JsonStringEnumMemberName(" + quote(v) + ")] " + tag(v)).join(
        ",\n",
      ) + "\n}";
  }
  if (model.variants) {
    if (lang === "Python") {
      return model.variants.map((v) =>
        "class Tagged" + v + "(" + v + "):\n    type: Literal[" + quote(v.toLowerCase()) + "]"
      ).join("\n\n") +
        "\n\ntype " + name + " = " + model.variants.map((v) => "Tagged" + v).join(" | ");
    }
    if (lang === "Kotlin") return "@Serializable\nsealed interface " + name;
    return '[JsonPolymorphic(TypeDiscriminatorPropertyName = "type")]\n' + model.variants.map((v) =>
      "[JsonDerivedType(typeof(" + v + "), " + quote(v.toLowerCase()) + ")]"
    ).join("\n") + "\npublic abstract record " + name + ";";
  }
  const fields = Object.entries({ ...all[model.extends]?.fields, ...model.fields });
  const variant = all.Node.variants.includes(name);
  if (lang === "Python") {
    // Functional TypedDict supports wire keys that are Python keywords.
    return name + " = TypedDict(" + quote(name) + ", {\n" + fields.map(([key, field]) => {
      const t = fieldType(field.type, lang);
      return "    " + quote(field.wire_name ?? key) + ": " +
        quote(field.omit_if_none ? "NotRequired[" + t + "]" : t) + ",";
    }).join("\n") + "\n})";
  }
  if (lang === "Kotlin") {
    return (variant ? "@SerialName(" + quote(name.toLowerCase()) + ")\n" : "") +
      "@Serializable\ndata class " + name + "(\n" + fields.map(([key, field]) =>
        "    val `" + (field.wire_name ?? key) + "`: " + fieldType(field.type, lang) +
        (field.omit_if_none ? " = null" : "") + ","
      ).join("\n") + "\n)" + (variant ? " : Node" : "");
  }
  return "public record " + name + (variant ? " : Node" : "") + "\n{\n" +
    fields.map(([key, field]) =>
      "    [JsonPropertyName(" + quote(field.wire_name ?? key) + ")]\n    public " +
      (field.omit_if_none ? "" : "required ") + fieldType(field.type, lang) + " @" + key +
      " { get; init; }"
    ).join("\n") + "\n}";
}

export const imports = {
  Python: "from typing import Literal, NotRequired, TypedDict",
  Kotlin: "import kotlinx.serialization.*\nimport kotlinx.serialization.json.JsonElement",
  "C#":
    "#nullable enable\nusing System.Collections.Generic;\nusing System.Text.Json;\nusing System.Text.Json.Serialization;",
};
