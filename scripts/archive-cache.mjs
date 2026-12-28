// Per isolate. Share only validated, immutable bytes, never a request's Response or stream.
export function createArchiveCache(maxBytes, maxLoads) {
  const entries = new Map();
  const loading = new Map();
  let bytes = 0;

  function remember(key, data) {
    if (!data || data.byteLength > maxBytes) return data;
    while (bytes + data.byteLength > maxBytes) {
      const oldest = entries.keys().next().value;
      bytes -= entries.get(oldest).byteLength;
      entries.delete(oldest);
    }
    entries.set(key, data);
    bytes += data.byteLength;
    return data;
  }

  return async function get(key, load, ctx) {
    for (;;) {
      const cached = entries.get(key);
      if (cached) {
        entries.delete(key);
        entries.set(key, cached);
        return cached;
      }
      if (loading.has(key)) return loading.get(key);
      if (loading.size < maxLoads) break;
      // Another waiter may claim the slot or start this same pack before we resume.
      await Promise.race(loading.values());
    }

    const pending = load()
      .then(data => remember(key, data))
      .catch(() => null)
      .finally(() => loading.delete(key));
    loading.set(key, pending);
    // Keep the owning request's I/O alive if its client disconnects during a shared read.
    ctx.waitUntil(pending);
    return pending;
  };
}
