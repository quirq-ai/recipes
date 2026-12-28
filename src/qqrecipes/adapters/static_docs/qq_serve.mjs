// Serve a built static site on 127.0.0.1 for deploy and run (static-docs, V1-REC-02).
//
//   node qq_serve.mjs SITE_DIR PORT [BASE]
//
// GET and HEAD only. A request path resolves as qq_linkcheck.mjs resolves a link: the file, then
// PATH/index.html, PATH.html, PATH.md. Nothing outside SITE_DIR is ever served; a miss answers
// 404 with the site's own 404.html when it has one.
import { createReadStream, statSync } from "node:fs";
import { createServer } from "node:http";
import { extname, join, resolve, sep } from "node:path";

const [siteArg, portArg, baseArg = "/"] = process.argv.slice(2);
const site = resolve(siteArg ?? ".");
const port = Number(portArg);
if (!Number.isInteger(port) || port <= 0) {
  console.error("usage: qq_serve.mjs SITE_DIR PORT [BASE]");
  process.exit(2);
}
const base = ("/" + baseArg.replace(/^\/+|\/+$/g, "") + "/").replace(/^\/\/$/, "/");
const TYPES = {
  ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
  ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
  ".json": "application/json", ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp", ".ico": "image/x-icon",
  ".txt": "text/plain; charset=utf-8", ".md": "text/markdown; charset=utf-8", ".xml": "application/xml",
  ".woff2": "font/woff2", ".woff": "font/woff", ".wasm": "application/wasm", ".pdf": "application/pdf",
};

function isFile(p) {
  try { return statSync(p).isFile(); } catch { return false; }
}

function lookup(urlPath) {
  let path;
  try { path = decodeURIComponent(urlPath.split("?", 1)[0]); } catch { return null; }
  if (!(path + (path.endsWith("/") ? "" : "/")).startsWith(base)) return null;
  const abs = join(site, path.slice(base.length - 1));
  if (abs !== site && !abs.startsWith(site + sep)) return null;
  for (const cand of [abs, join(abs, "index.html"), abs + ".html", abs + ".md"]) {
    if (isFile(cand)) return cand;
  }
  return null;
}

function send(res, status, file, head) {
  res.writeHead(status, { "content-type": TYPES[extname(file).toLowerCase()] ?? "application/octet-stream" });
  if (head) return res.end();
  createReadStream(file).pipe(res);
}

createServer((req, res) => {
  if (req.method !== "GET" && req.method !== "HEAD") {
    res.writeHead(405, { allow: "GET, HEAD" });
    return res.end();
  }
  const head = req.method === "HEAD";
  const file = lookup(req.url ?? "/");
  if (file) return send(res, 200, file, head);
  const notFound = join(site, "404.html");
  if (isFile(notFound)) return send(res, 404, notFound, head);
  res.writeHead(404, { "content-type": "text/plain; charset=utf-8" });
  res.end(head ? undefined : "not found\n");
}).listen(port, "127.0.0.1", () => console.log(`qq: serving ${site} at http://127.0.0.1:${port}${base}`));
