// Parse every Mermaid block of the given Markdown files (and *.mmd files). Exit 1 and print the failing file:line on any error.
import { readFileSync } from "node:fs";
import { JSDOM } from "jsdom";

const dom = new JSDOM("<!DOCTYPE html><body></body>");
globalThis.window = dom.window;
globalThis.document = dom.window.document;
for (const k of ["Element", "HTMLElement", "Node", "DOMParser", "SVGElement", "DocumentFragment", "NodeFilter"]) globalThis[k] = dom.window[k];
globalThis.DOMPurify = undefined;
const mermaid = (await import("mermaid")).default;
mermaid.initialize({ startOnLoad: false });

let failed = 0, count = 0;
for (const file of process.argv.slice(2)) {
  const text = readFileSync(file, "utf8");
  const blocks = [];
  if (file.endsWith(".mmd")) blocks.push({ line: 1, src: text });
  else {
    const re = /^```mermaid\s*\n([\s\S]*?)^```/gm;
    let m;
    while ((m = re.exec(text))) blocks.push({ line: text.slice(0, m.index).split("\n").length, src: m[1] });
  }
  for (const b of blocks) {
    count++;
    try { await mermaid.parse(b.src); }
    catch (e) { failed++; console.error(`${file}:${b.line}: ${String(e.message || e).split("\n")[0]}`); }
  }
}
console.log(JSON.stringify({ blocks: count, failed }));
process.exit(failed ? 1 : 0);
