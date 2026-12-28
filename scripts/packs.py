"""Pack 8×8 PNG assets per file. Offsets are shared with worker.mjs."""

import struct
from collections import Counter, defaultdict

SIDE = 8
INDEX = struct.Struct(f"<{SIDE * SIDE + 1}I")
MAX_BYTES = 24 * 1024 * 1024


def address(x, y):
    return x // SIDE, y // SIDE, y % SIDE * SIDE + x % SIDE


def partition(coords, start, fixed):
    # Keep previously deployed PNG URLs on the free static path, even at archive zooms.
    direct = Counter()
    groups = defaultdict(dict)
    for z, points in coords.items():
        if z < start:
            direct[z] = len(points)
            continue
        protected = fixed.get(z, ()) if fixed else ()
        for x, y in points:
            if (x, y) in protected:
                direct[z] += 1
                continue
            px, py, slot = address(x, y)
            groups[z, px, py][slot] = (x, y)
    return direct, groups


def minimum_files(coords, start, fixed=None):
    direct, groups = partition(coords, start, fixed)
    return sum(direct.values()) + len(groups)


def write_pack(path, slots):
    # Equal consecutive offsets denote an absent sprite, including one served directly.
    offsets = [INDEX.size]
    for index in range(SIDE * SIDE):
        offsets.append(offsets[-1] + (slots[index][0] if index in slots else 0))
    if offsets[-1] > MAX_BYTES:
        raise ValueError(f"Oversized archive {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(INDEX.pack(*offsets))
        for index in sorted(slots):
            stream.write(slots[index][1].read_bytes())
    # Verify the index and payload before dropping the original PNGs.
    with path.open("rb") as stream:
        if path.stat().st_size != offsets[-1] or INDEX.unpack(stream.read(INDEX.size)) != tuple(offsets):
            raise ValueError(f"Bad archive index in {path}")
        for index, (size, source) in slots.items():
            stream.seek(offsets[index])
            if stream.read(size) != source.read_bytes():
                raise ValueError(f"Bad archive data for {source}")
    for _, source in slots.values():
        source.unlink()


def package(output, coords, start, limit, fixed=None):
    direct, groups = partition(coords, start, fixed)
    for (z, _, _), slots in groups.items():
        for slot, (x, y) in slots.items():
            path = output / "tiles" / str(z) / str(x) / f"{y}.png"
            slots[slot] = (path.stat().st_size, path)

    # Promote large sprites first if a pack could exceed the upload limit.
    candidates = []
    for key, slots in groups.items():
        size = INDEX.size + sum(n for n, _ in slots.values())
        for slot in sorted(slots, key=lambda i: -slots[i][0]):
            if size > MAX_BYTES:
                size -= slots.pop(slot)[0]
                direct[key[0]] += 1
            elif key[0] == start:
                candidates.append((-slots[slot][0], key, slot))

    # Reserve all archives, then use spare slots for detailed PNGs at the first packed zoom.
    # Promoting the last sprite in a pack also frees the archive's slot.
    free = limit - sum(direct.values()) - sum(bool(slots) for slots in groups.values())
    if free < 0:
        raise ValueError("Too many assets after enforcing the archive size limit")
    for _, key, slot in sorted(candidates):
        slots = groups[key]
        if not free and len(slots) > 1:
            continue
        del slots[slot]
        direct[key[0]] += 1
        if slots:
            free -= 1

    archives = Counter()
    for (z, x, y), slots in groups.items():
        if slots:
            write_pack(output / "packs" / str(z) / str(x) / f"{y}.bin", slots)
            archives[z] += 1
    return {"direct_by_zoom": dict(direct), "archives_by_zoom": dict(archives),
            "asset_count": sum(direct.values()) + sum(archives.values())}
