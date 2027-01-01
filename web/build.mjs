// Bundles src/ into dist/ with esbuild: hashed app-HASH.js / app-HASH.css and an index.html that references them.
import { build } from "esbuild";
import { minify } from "terser";
import { readFileSync, writeFileSync, rmSync, mkdirSync, existsSync, readdirSync } from "node:fs";
import { gzipSync } from "node:zlib";
import { basename } from "node:path";
import { spawnSync } from "node:child_process";

// Windows' Python lacks curses, and the container image build stages only the checked-in web
// tree. The artifact is regenerated in source checkouts and drift-checked by the Python tests.
if (process.platform === "win32" || !existsSync("../llm_tools/bridge_tui.py")) {
  if (!existsSync("src/event-phrases.generated.ts")) throw new Error("missing generated TUI event phrases");
} else {
  const phraseGeneration = spawnSync("python3", ["generate_event_phrases.py"], { encoding: "utf8" });
  if (phraseGeneration.status !== 0) throw new Error(`cannot generate TUI event phrases: ${phraseGeneration.stderr || phraseGeneration.error}`);
}

rmSync("dist", { recursive: true, force: true });
mkdirSync("dist", { recursive: true });
// The xterm.js stylesheet is only needed on a mission page: it is its own hashed file that the terminal chunk loads, so it stays out of the first load.
const xtermCss = await build({
  entryPoints: { xterm: "node_modules/@xterm/xterm/css/xterm.css" },
  bundle: true,
  minify: true,
  outdir: "dist",
  entryNames: "[name]-[hash]",
  metafile: true,
  logLevel: "warning",
});
const xtermFile = Object.keys(xtermCss.metafile.outputs).map((p) => basename(p)).find((f) => f.endsWith(".css"));
if (!xtermFile) throw new Error("esbuild produced no xterm css output");
// Page stylesheets that belong to lazy routes are separate hashed files too. The route chunk's loader fetches the stylesheet in
// parallel with the chunk and waits for both before it renders (src/route-css.ts), so the first-load CSS stays small.
const routeCssEntries = { fleet: "src/css/fleet.css", auth: "src/css/auth.css", mission: "src/css/route-mission.css" };
const routeCss = await build({
  entryPoints: routeCssEntries,
  bundle: true,
  minify: true,
  outdir: "dist",
  entryNames: "[name]-[hash]",
  metafile: true,
  logLevel: "warning",
});
const routeCssFiles = Object.fromEntries(
  Object.entries(routeCss.metafile.outputs).map(([out, o]) => [Object.entries(routeCssEntries).find(([, src]) => src === o.entryPoint)?.[0] ?? "", `/${basename(out)}`]),
);
for (const name of Object.keys(routeCssEntries)) if (!routeCssFiles[name]) throw new Error(`esbuild produced no ${name} route css output`);
// Terser makes a second pass over esbuild's output (D58). esbuild names each file after its own output, so the Terser version and settings go into a
// banner: a change to either renames the files, which browsers cache by name. Terser drops the banner again.
const terserOptions = { module: true, compress: { passes: 2 }, mangle: true, format: { comments: false, ascii_only: false } };
const terserVersion = JSON.parse(readFileSync("node_modules/terser/package.json", "utf8")).version;
const result = await build({
  banner: { js: `/* terser ${terserVersion} ${JSON.stringify(terserOptions)} */` },
  define: { __XTERM_CSS__: JSON.stringify(`/${xtermFile}`), __ROUTE_CSS__: JSON.stringify(routeCssFiles) },
  entryPoints: { app: "src/main.ts" },
  bundle: true,
  minify: true,
  sourcemap: false,
  format: "esm",
  splitting: true, // the terminal (xterm.js) is a separate chunk, loaded only on a mission page
  chunkNames: "chunk-[hash]",
  target: ["es2022", "chrome110", "firefox110", "safari16"],
  outdir: "dist",
  entryNames: "[name]-[hash]",
  metafile: true,
  legalComments: "none",
  charset: "utf8",
  logLevel: "warning",
});
// xterm.js is published minified and is left as esbuild wrote it.
for (const [path, output] of Object.entries(result.metafile.outputs)) {
  if (!path.endsWith(".js") || Object.keys(output.inputs).some((input) => input.includes("@xterm/xterm/"))) continue;
  writeFileSync(path, (await minify(readFileSync(path, "utf8"), terserOptions)).code);
}
const css = await build({
  entryPoints: { app: "src/app.css" },
  bundle: true,
  minify: true,
  outdir: "dist",
  entryNames: "[name]-[hash]",
  metafile: true,
  logLevel: "warning",
});
const outputs = [...Object.keys(result.metafile.outputs), ...Object.keys(css.metafile.outputs)].map((p) => basename(p));
const js = outputs.find((f) => f.startsWith("app-") && f.endsWith(".js"));
const style = outputs.find((f) => f.endsWith(".css"));
if (!js || !style) throw new Error("esbuild produced no js/css output");
// The browser learns the whole first-load graph from the HTML instead of from the entry script, and the session state starts with the document:
// without these hints the entry script, then its static chunks, then the sign-in check follow one another (one round trip each, PRD-037 T37).
const entryOutput = Object.entries(result.metafile.outputs).find(([, output]) => output.entryPoint === "src/main.ts")?.[1];
const preload = [
  ...(entryOutput?.imports ?? []).filter((i) => i.kind === "import-statement").map((i) => `<link rel="modulepreload" href="/${basename(i.path)}">`),
  '<link rel="preload" as="fetch" href="/api/v1/auth/state" crossorigin="anonymous">',
].join("\n");
const html = readFileSync("src/index.html", "utf8").replace("{{JS}}", js).replace("{{CSS}}", style).replace("{{PRELOAD}}", preload);
writeFileSync("dist/index.html", html);
console.log(`dist/index.html -> ${js}, ${style}`);
// A gzip copy of every text asset sits next to it (`app-HASH.js.gz`): the coordinator sends it to a client that accepts gzip, which cuts the bytes of the first
// load by about 75% on a slow link (PRD-037 T37). The plain files stay, for clients that do not accept gzip and for the budget check.
for (const file of readdirSync("dist")) {
  if (/\.(html|js|css|svg|json)$/.test(file)) writeFileSync(`dist/${file}.gz`, gzipSync(readFileSync(`dist/${file}`), { level: 9 }));
}
