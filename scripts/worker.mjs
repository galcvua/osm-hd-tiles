import {createArchiveCache} from "./archive-cache.mjs";

// Static /tiles hits bypass this handler. Each pack holds 8 × 8 independently encoded sprites.
const SIDE = 8;
const HEADER = (SIDE * SIDE + 1) * 4;
const MAX_BYTES = 24 * 1024 * 1024;
// At most 32 MiB retained plus two 24 MiB reads in flight per isolate.
const getArchive = createArchiveCache(32 * 1024 * 1024, 2);

function missing() {
  return new Response(null, {status: 404, headers: {"Cache-Control": "no-store"}});
}

async function loadArchive(assets, url) {
  const response = await assets.fetch(url);
  if (response.status !== 200 || !response.body) return null;
  if (Number(response.headers.get("Content-Length")) > MAX_BYTES) return null;
  // Only deployment assets can reach here. Validate the complete index before caching.
  const buffer = await response.arrayBuffer();
  if (buffer.byteLength < HEADER || buffer.byteLength > MAX_BYTES) return null;
  const index = new DataView(buffer);
  if (index.getUint32(0, true) !== HEADER || index.getUint32(HEADER - 4, true) !== buffer.byteLength) return null;
  for (let i = 4; i < HEADER; i += 4) {
    if (index.getUint32(i, true) < index.getUint32(i - 4, true)) return null;
  }
  return new Uint8Array(buffer);
}

export default {
  async fetch(request, env, ctx) {
    if (request.method !== "GET" && request.method !== "HEAD") return missing();
    const url = new URL(request.url);
    const match = /^\/tiles\/(\d{1,2})\/(\d{1,7})\/(\d{1,7})\.png$/.exec(url.pathname);
    if (!match) return missing();
    const [, z, x, y] = match.map(Number);
    const bounds = env.PACK_BOUNDS[z];
    if (!bounds || x < bounds[0] || y < bounds[1] || x > bounds[2] || y > bounds[3]) return missing();

    const pack = new URL(`/packs/${z}/${Math.floor(x / SIDE)}/${Math.floor(y / SIDE)}.bin`, url);
    // A deployment owns one immutable asset set, shared by all its hostnames.
    const bytes = await getArchive(pack.pathname, () => loadArchive(env.ASSETS, pack), ctx);
    if (!bytes) return missing();
    const index = new DataView(bytes.buffer);
    const slot = (y % SIDE) * SIDE + x % SIDE;
    const start = index.getUint32(slot * 4, true);
    const end = index.getUint32((slot + 1) * 4, true);
    if (end === start) return missing();
    // Copy only the sprite so a slow client cannot pin an evicted pack.
    return new Response(request.method === "HEAD" ? null : bytes.slice(start, end), {headers: {
      "Content-Type": "image/png",
      "Cache-Control": "public, stale-while-revalidate=604800, stale-if-error=604800",
      "Expires": env.TILE_EXPIRES,
    }});
  },
};
