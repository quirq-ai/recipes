// Link check for a static site or a folder of Markdown (static-docs, V1-REC-02).
//
//   node qq_linkcheck.mjs SITE_DIR JUNIT_PATH [BASE] [PAGES]
//
// Every link inside the site must resolve to a file in SITE_DIR. PAGES says which files are pages:
//   html  only .html pages (their href and src attributes): a built site, whose .md files are
//         data it serves rather than pages
//   all   .html pages and the [text](target) links of .md files: a folder of files that are the
//         site as they are, where a README.md is as much a page as an .html file
//   auto  (default) .html pages, or the .md files in a site with no .html page
// A path link resolves as the file itself, PATH/index.html, PATH.html, PATH.md or PATH/README.md.
// Links with a scheme (https:, mailto:, ...), protocol-relative links (//host) and bare fragments
// (#id) are not followed: the check is offline and says nothing about other hosts. BASE is the
// path the site is served under ("/" by default); a root link outside BASE is broken. A site with
// no page at all fails: an empty build is not a site. Writes one JUnit case per page with a
// broken link, plus one summary case, and exits 1 if any link is broken.
import { readdirSync, readFileSync, statSync, mkdirSync, writeFileSync } from "node:fs";
import { dirname, extname, join, relative, resolve, sep } from "node:path";

const [siteArg, junitPath, baseArg = "/", pagesArg = "auto"] = process.argv.slice(2);
if (!siteArg || !junitPath || !["html", "all", "auto"].includes(pagesArg)) {
  console.error("usage: qq_linkcheck.mjs SITE_DIR JUNIT_PATH [BASE] [html|all|auto]");
  process.exit(2);
}
const site = resolve(siteArg);
const base = ("/" + baseArg.replace(/^\/+|\/+$/g, "") + "/").replace(/^\/\/$/, "/");
let isDir = false;
try { isDir = statSync(site).isDirectory(); } catch {}
if (!isDir) {
  console.error(`qq: site directory ${siteArg} does not exist; build it first or set params.site`);
  process.exit(1);
}

const SKIP_DIRS = new Set([".git", "node_modules", ".qq"]);
function walk(dir, out = []) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    if (entry.isDirectory()) {
      if (!SKIP_DIRS.has(entry.name)) walk(join(dir, entry.name), out);
    } else if (entry.isFile()) {
      out.push(join(dir, entry.name));
    }
  }
  return out;
}

const ENTITIES = { "&amp;": "&", "&quot;": '"', "&#39;": "'", "&apos;": "'", "&lt;": "<", "&gt;": ">" };
const decodeEntities = (s) => s.replace(/&(amp|quot|#39|apos|lt|gt);/g, (m) => ENTITIES[m]);
const TAG = /<[a-z][a-z0-9-]*\b(?:[^>"']|"[^"]*"|'[^']*')*>/gi;  // a start tag, quotes may hold ">"
const ATTR = /\s(?:href|src)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>"']+))/gi;
const MD_LINK = /!?\[[^\]\n]*\]\(\s*<?([^)\s>]+)>?(?:\s+"[^"]*")?\s*\)/g;
const FENCE = /^(```|~~~)[^\n]*\n[\s\S]*?^\1[ \t]*$/gm;
const COMMENT = /<!--[\s\S]*?-->/g;
// A comment, or a <script>/<style> element, whichever starts first: a "<!--" inside a script is
// script text, and a "<script>" inside a comment is comment text.
const NOT_MARKUP = /<!--[\s\S]*?-->|<(script|style)\b[^>]*>[\s\S]*?<\/\1\s*>/gi;

function linksOf(file) {
  const text = readFileSync(file, "utf8");
  const ext = extname(file).toLowerCase();
  const links = [];
  if (ext === ".html" || ext === ".htm") {
    // Skip comments and <script> and <style> bodies: their text is not markup. A script keeps its
    // start tag, whose src is a link.
    const markup = text.replace(NOT_MARKUP, (m) => (m.startsWith("<!--") ? "" : m.slice(0, m.indexOf(">") + 1)));
    for (const tag of markup.matchAll(TAG)) {
      for (const m of tag[0].matchAll(ATTR)) links.push(decodeEntities(m[1] ?? m[2] ?? m[3]));
    }
  } else if (ext === ".md") {
    const prose = text.replace(FENCE, "").replace(/`[^`\n]*`/g, "").replace(COMMENT, "");
    for (const m of prose.matchAll(MD_LINK)) links.push(m[1]);
  }
  return links;
}

function isFile(p) {
  try { return statSync(p).isFile(); } catch { return false; }
}

// The file a link names, or null. Paths never leave the site directory.
function target(file, link) {
  let path = link.split("#", 1)[0].split("?", 1)[0];
  if (path === "") return file; // "?q" or "#id": this page
  try { path = decodeURIComponent(path); } catch { return null; }
  let abs;
  if (path.startsWith("/")) {
    if (!(path + (path.endsWith("/") ? "" : "/")).startsWith(base)) return null;
    abs = join(site, path.slice(base.length - 1));
  } else {
    abs = resolve(dirname(file), path);
  }
  if (abs !== site && !abs.startsWith(site + sep)) return null;
  for (const cand of [abs, join(abs, "index.html"), abs + ".html", abs + ".md", join(abs, "README.md")]) {
    if (isFile(cand)) return cand;
  }
  return null;
}

const SCHEME = /^[a-z][a-z0-9+.-]*:/i;
const files = walk(site);
const html = files.filter((f) => /\.html?$/i.test(f));
const markdown = files.filter((f) => /\.md$/i.test(f));
const pages = (pagesArg === "all" ? [...html, ...markdown] : pagesArg === "html" || html.length ? html : markdown).sort();
if (pages.length === 0) {
  console.error(`qq: ${siteArg} has no ${pagesArg === "html" ? ".html" : ".html or .md"} page; an empty site is not a site`);
}
const broken = new Map();
let checked = 0;
for (const page of pages) {
  for (const raw of linksOf(page)) {
    const link = raw.trim();
    if (!link || link.startsWith("#") || link.startsWith("//") || SCHEME.test(link)) continue;
    checked++;
    if (target(page, link) === null) {
      const rel = relative(site, page);
      if (!broken.has(rel)) broken.set(rel, []);
      if (!broken.get(rel).includes(link)) broken.get(rel).push(link);
    }
  }
}

const esc = (s) => s.replace(/[<>&"']/g, (c) => ({ "<": "&lt;", ">": "&gt;", "&": "&amp;", '"': "&quot;", "'": "&apos;" })[c]);
const brokenCount = [...broken.values()].reduce((n, l) => n + l.length, 0);
const cases = [`  <testcase classname="links" name="${pages.length} pages, ${checked} links">${brokenCount
  ? `<failure message="${brokenCount} broken links on ${broken.size} pages"/>`
  : pages.length === 0 ? `<failure message="no pages: the site is empty"/>` : ""}</testcase>`];
for (const [page, links] of broken) {
  cases.push(`  <testcase classname="links" name="${esc(page)}"><failure message="${esc(`${links.length} broken`)}">${
    esc(links.join("\n"))}</failure></testcase>`);
}
mkdirSync(dirname(resolve(junitPath)), { recursive: true });
writeFileSync(junitPath, `<?xml version="1.0" encoding="UTF-8"?>\n<testsuite name="links" tests="${cases.length}"` +
  ` failures="${broken.size ? broken.size + 1 : pages.length === 0 ? 1 : 0}">\n${cases.join("\n")}\n</testsuite>\n`);

for (const [page, links] of broken) for (const l of links) console.log(`broken: ${page} -> ${l}`);
console.log(`qq: ${pages.length} pages, ${checked} links, ${brokenCount} broken`);
process.exit(brokenCount || pages.length === 0 ? 1 : 0);
