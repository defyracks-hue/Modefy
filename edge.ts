const TARGET = process.env.MODEFY_TARGET || "http://127.0.0.1:7690";
const HOSTS = new Set((process.env.MODEFY_HOSTS || "8gb.defyracks.com").split(",").map((h) => h.trim().toLowerCase()));
const BIND = process.env.MODEFY_BIND || "100.119.15.125";

const server = Bun.serve({
  hostname: BIND,
  port: Number(process.env.MODEFY_EDGE_PORT || 80),
  async fetch(req) {
    const url = new URL(req.url);
    const host = (req.headers.get("host") || "").split(":")[0].toLowerCase();

    if (!HOSTS.has(host)) {
      return Response.redirect(`https://${host}${url.pathname}${url.search}`, 308);
    }
    if (url.pathname === "/") return Response.redirect("/Modefy/", 302);
    if (!url.pathname.startsWith("/Modefy")) return Response.redirect(`/Modefy${url.pathname}`, 302);

    const upstream = new URL(TARGET);
    upstream.pathname = url.pathname;
    upstream.search = url.search;
    const headers = new Headers(req.headers);
    headers.set("x-forwarded-host", req.headers.get("host") || "");
    headers.set("x-forwarded-proto", "http");

    try {
      const res = await fetch(upstream, {
        method: req.method,
        headers,
        body: req.method === "GET" || req.method === "HEAD" ? undefined : req.body,
        redirect: "manual",
      });
      const out = new Headers(res.headers);
      out.set("x-modefy-edge", "1");
      return new Response(res.body, { status: res.status, statusText: res.statusText, headers: out });
    } catch {
      return new Response("Modefy is starting. Refresh in a moment.", { status: 503 });
    }
  },
});

console.log(`Modefy edge on http://${BIND}:${server.port} for ${[...HOSTS].join(", ")} -> ${TARGET}`);
