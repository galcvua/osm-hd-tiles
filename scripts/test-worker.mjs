import assert from "node:assert/strict";
import {test} from "node:test";
import {createArchiveCache} from "./archive-cache.mjs";
import worker from "./worker.mjs";

const base = "https://map.example/tiles";
const ctx = {waitUntil(promise) { assert.ok(promise instanceof Promise); }};
const expires = "Fri, 05 Mar 2027 00:00:00 GMT";
const sprites = Array.from({length: 64}, (_, i) => new Uint8Array(i + 1).fill(i));

function pack(images) {
  const header = new DataView(new ArrayBuffer(260));
  let offset = 260;
  header.setUint32(0, offset, true);
  images.forEach((image, i) => {
    offset += image.length;
    header.setUint32((i + 1) * 4, offset, true);
  });
  return Buffer.concat([Buffer.from(header.buffer), ...images]);
}

function request(path, fetch, method = "GET") {
  return worker.fetch(new Request(base + path, {method}), {
    ASSETS: {fetch}, TILE_EXPIRES: expires, PACK_BOUNDS: {16: [80, 88, 111, 95]},
  }, ctx);
}

test("each sprite is read from its own slot, including split headers and payloads", async () => {
  let reads = 0;
  const bytes = pack(sprites);
  for (let i = 0; i < 64; i++) {
    const response = await request(`/16/${80 + i % 8}/${88 + Math.floor(i / 8)}.png`, url => {
      reads++;
      assert.equal(url.href, "https://map.example/packs/16/10/11.bin");
      let pos = 0;
      return new Response(new ReadableStream({pull(controller) {
        if (pos >= bytes.length) return controller.close();
        controller.enqueue(bytes.subarray(pos, pos + 83));
        pos += 83;
      }}));
    });
    assert.equal(response.status, 200);
    assert.equal(response.headers.get("Expires"), expires);
    assert.equal(response.headers.get("Content-Type"), "image/png");
    assert.deepEqual(new Uint8Array(await response.arrayBuffer()), sprites[i]);
  }
  assert.equal(reads, 1);
});

test("missing and corrupt archives are retried, empty slots leave other sprites usable", async () => {
  const images = [...sprites];
  images[0] = new Uint8Array();
  const badIndex = pack(sprites);
  badIndex.writeUInt32LE(259, 12);
  const sources = [new Response(null, {status: 404}), new Response(badIndex),
    new Response(pack(sprites).subarray(0, 260)), new Response(pack(images))];
  let reads = 0;
  for (const source of sources) {
    const response = await request("/16/88/88.png", () => {
      reads++;
      return source;
    });
    assert.equal(response.status, 404);
    assert.equal(response.headers.get("Cache-Control"), "no-store");
  }
  assert.equal(reads, sources.length);
  const response = await request("/16/89/88.png", assert.fail);
  assert.deepEqual(new Uint8Array(await response.arrayBuffer()), sprites[1]);
});

test("invalid paths, direct archive URLs and out-of-bounds tiles never fetch assets", async () => {
  for (const path of ["/../packs/16/10/11.bin", "/14/80/88.png", "/16/79/88.png", "/16/80/96.png", "/16/80/89.jpg"]) {
    assert.equal((await request(path, assert.fail)).status, 404);
  }
  assert.equal((await request("/16/80/88.png", assert.fail, "POST")).status, 404);
});

test("concurrent sprites share a cold read and HEAD reuses the same pack", async () => {
  let reads = 0;
  const load = async () => {
    reads++;
    await new Promise(resolve => setImmediate(resolve));
    return new Response(pack(sprites));
  };
  const responses = await Promise.all([0, 1, 2, 3].map(i => request(`/16/${96 + i}/88.png`, load)));
  for (const [i, response] of responses.entries()) {
    assert.deepEqual(new Uint8Array(await response.arrayBuffer()), sprites[i]);
  }
  const head = await request("/16/99/88.png", load, "HEAD");
  assert.equal(head.status, 200);
  assert.equal(head.body, null);
  assert.equal(reads, 1);
});

test("LRU counts bytes, refreshes on access and can evict several packs at once", async () => {
  const get = createArchiveCache(10, 2);
  const loads = [];
  const read = (key, size) => get(key, async () => {
    loads.push(key);
    return new Uint8Array(size);
  }, ctx);
  await read("a", 6);
  await read("b", 4);
  await read("a", 6);
  await read("c", 4); // b, not a, is oldest.
  await read("a", 6);
  await read("d", 9);
  await read("c", 4);
  await read("a", 6);
  assert.deepEqual(loads, ["a", "b", "c", "d", "c", "a"]);
});

test("two read slots bound concurrent misses and a failed read releases its slot", async () => {
  const get = createArchiveCache(32, 2);
  let active = 0;
  let peak = 0;
  const loads = [];
  async function read(key) {
    return get(key, async () => {
      loads.push(key);
      peak = Math.max(peak, ++active);
      await new Promise(resolve => setImmediate(resolve));
      active--;
      if (key === "a") throw new Error("failed");
      return new Uint8Array(1);
    }, ctx);
  }
  const results = await Promise.all(["a", "b", "c", "c", "d", "d"].map(read));
  assert.equal(peak, 2);
  assert.equal(results[0], null);
  assert.deepEqual(loads, ["a", "b", "c", "d"]);
  assert.ok(await get("a", async () => new Uint8Array(1), ctx));
});
