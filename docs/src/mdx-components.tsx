import base from "fumadocs-ui/mdx";
import { Accordion, Accordions } from "fumadocs-ui/components/accordion";
import { Step, Steps } from "fumadocs-ui/components/steps";
import { Tab, Tabs } from "fumadocs-ui/components/tabs";

import { PassageInspector } from "./passage-inspector";

import { ResourceFile } from "./resource-file";

import { SchemaExplorer } from "./schema-explorer";

import { ModelCatalog } from "./model-catalog";

export default { ...base, ModelCatalog, SchemaExplorer, ResourceFile, PassageInspector, Accordion, Accordions, Step, Steps, Tab, Tabs };
