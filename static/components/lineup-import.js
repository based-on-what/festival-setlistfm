/**
 * planImport - what an imported festival lineup does to the current lineup.
 * Pure (no DOM, no store) so the cap and duplicate rules are unit-tested.
 *
 * Identity is the mbid; the name is the fallback only when one side has no
 * mbid, because two different artists can share a name.
 *
 * @param {object[]} existing - current lineup ({ id, mbid, name, festival })
 * @param {object[]} incoming - artists from the import, in import order
 * @param {number}   max      - lineup cap
 * @returns {{ fresh: object[], overflow: object[],
 *             duplicates: { existing: object, incoming: object }[] }}
 *   fresh: new artists that fit; overflow: new artists left out by the cap;
 *   duplicates: incoming artists already in the lineup (they use no slot).
 */
export function planImport(existing, incoming, max) {
  const byMbid = new Map();
  const byName = new Map();
  for (const a of existing) {
    if (a.mbid) byMbid.set(a.mbid, a);
    byName.set(nameKey(a.name), a);
  }

  const findExisting = (artist) => {
    if (artist.mbid && byMbid.has(artist.mbid)) return byMbid.get(artist.mbid);
    const sameName = byName.get(nameKey(artist.name));
    return sameName && (!artist.mbid || !sameName.mbid) ? sameName : null;
  };

  const fresh = [];
  const overflow = [];
  const duplicates = [];
  const seen = new Set();
  let room = Math.max(0, max - existing.length);

  for (const artist of incoming) {
    if (seen.has(artist.id)) continue;
    seen.add(artist.id);
    const match = findExisting(artist);
    if (match) {
      duplicates.push({ existing: match, incoming: artist });
    } else if (room > 0) {
      fresh.push(artist);
      room--;
    } else {
      overflow.push(artist);
    }
  }
  return { fresh, overflow, duplicates };
}

/**
 * parseLinks - setlist links pasted in the festival box, one per stage.
 * Splits on whitespace or commas (setlist.fm URLs contain neither) and drops
 * repeats. Links past `max` come back in `rest` for a later import.
 *
 * @param {string} text
 * @param {number} max
 * @returns {{ links: string[], rest: string[] }}
 */
export function parseLinks(text, max) {
  const unique = [...new Set(String(text || '').split(/[\s,]+/).filter(Boolean))];
  return { links: unique.slice(0, max), rest: unique.slice(max) };
}

function nameKey(name) {
  return String(name || '').trim().toLowerCase();
}
