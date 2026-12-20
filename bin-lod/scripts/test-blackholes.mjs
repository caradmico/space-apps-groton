import { readFileSync } from "node:fs";
import assert from "node:assert/strict";

const data = JSON.parse(
  readFileSync(new URL("../overlays/blackholes.json", import.meta.url), "utf8")
);

assert.equal(data.length, 6);
assert.deepEqual(
  data.map((r) => r.name),
  ["Gaia BH1", "Gaia BH2", "Gaia BH3", "Cygnus X-1", "Sagittarius A*", "M87*"]
);

for (const row of data) {
  const ra = Number(row.ra_deg);
  const dec = Number(row.dec_deg);
  const mass = Number(row.mass_msun);
  assert.ok(Number.isFinite(ra) && ra >= 0 && ra < 360);
  assert.ok(Number.isFinite(dec) && dec >= -90 && dec <= 90);
  assert.ok(Number.isFinite(mass) && mass > 0);
  assert.ok(typeof row.mass_label === "string" && row.mass_label.length > 5);
  assert.ok(typeof row.source === "string" && row.source.length > 10);
}

console.log("blackholes.json test passed");
