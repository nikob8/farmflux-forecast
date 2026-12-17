// The short chemistry deck: nitrogen species, emissions, smoke and dust, and air paths.
//
//   node deck/build_chem_deck.js out/2026121412 [deck.pptx]
//
// It reads the "chem", "traj" and "cams" blocks that farmflux.chem, farmflux.traj and farmflux.cams add to brief.json.
// Tables are native PowerPoint tables, so a number or a tint can be changed by hand.
const fs = require("fs");
const path = require("path");
const sharp = require("sharp");
const { makeDeck, HEX, W, MX, border, GAP_W, dayBorder, gapCell } = require("./common.js");

const outDir = process.argv[2];
if (!outDir) throw new Error("usage: node build_chem_deck.js <output folder> [deck.pptx]");
const brief = JSON.parse(fs.readFileSync(path.join(outDir, "brief.json"), "utf8"));
const deckPath = process.argv[3] || path.join(outDir, "farmflux_chemistry_outlook.pptx");
if (!brief.chem) throw new Error("brief.json has no chemistry block: run python -m farmflux.chem first");

const cf = brief.chem.geoscf;
const footer = `FarmFlux chemistry outlook  ·  ${cf ? `GEOS-CF ${cf.run}, ` : ""}weather models ${brief.cycle_label.split(" ")[0]}  ·  automated draft, forecaster review required`;
const { pres, C, newSlide, divider, sideTable, figureSlide, write } = makeDeck({ outDir, title: "FarmFlux chemistry outlook", footer });

// ------------------------------------------------------------------ helpers
const f1 = (v) => (v === null || v === undefined ? "–" : v.toFixed(1));
const r0 = (v) => (v === null || v === undefined ? "–" : String(Math.round(v)));
// one hue per species, light to dark, the same steps as the dashboard table
const TINT = {
  nh3: [[1, "EEF5DC"], [2, "CFE6A8"], [3, "9CCB74"], [5, "5FA650"], [Infinity, "237039"]],
  nox: [[0.5, "FBEEE0"], [1, "F6D5AE"], [2, "EEB074"], [4, "E0823C"], [Infinity, "A8451D"]],
  col: [[2, "EEF5DC"], [4, "CFE6A8"], [6, "9CCB74"], [8, "5FA650"], [Infinity, "237039"]],
  enh3: [[5, "EEF5DC"], [10, "CFE6A8"], [20, "9CCB74"], [40, "5FA650"], [Infinity, "237039"]],
  eno: [[1, "FBEEE0"], [2, "F6D5AE"], [4, "EEB074"], [8, "E0823C"], [Infinity, "A8451D"]],
  smoke: [[2, "EFECE8"], [5, "DDD3C8"], [10, "C3B19E"], [35, "9C7F66"], [Infinity, "6A4A36"]],
  pm: [[5, "F1ECF7"], [9, "DDD0EE"], [12, "C2ABE0"], [35, "9272C6"], [Infinity, "5C3C97"]],
};
function tintCell(kind, v, text, extra = {}) {
  if (v === null || v === undefined) return { text: "–", options: { fill: { color: HEX.lt2 }, color: HEX.accent6, align: "center", valign: "middle", margin: 0, ...extra } };
  const i = TINT[kind].findIndex(([lim]) => v < lim);
  return { text: text === undefined ? f1(v) : text, options: { fill: { color: TINT[kind][i][1] }, color: i === 4 ? "FFFFFF" : HEX.dk1, bold: i >= 3, align: "center", valign: "middle", margin: 0, ...extra } };
}
const plainCell = (t, extra = {}) => ({ text: t, options: { fontSize: 12, color: HEX.dk1, fill: { color: HEX.lt2 }, align: "center", valign: "middle", margin: 0, ...extra } });
const headCell = (t, al = "center") => ({ text: t, options: { bold: true, fontSize: 11, color: HEX.accent6, fill: { color: "FFFFFF" }, align: al, valign: "bottom", margin: 0 } });
const keyCell = (t) => ({ text: t.key, options: { bold: true, fontSize: 12, color: HEX.dk1, fill: { color: HEX.lt2 }, align: "left", valign: "middle", margin: [0, 0, 0, 0.08] } });
const list = (a) => a.join(", ").replace(/, ([^,]*)$/, " and $1");

const F = (dom, id) => dom.figures.find((f) => f.id === id);
const chemDay = (dom, day) => ((brief.chem.domains[dom.key] || {}).days || {})[String(day)] || {};
const trajDay = (dom, day) => (((brief.traj || {}).domains || {})[dom.key] || { days: {} }).days[String(day)];
const nitro = (dom, day) => chemDay(dom, day).nitrogen || {};
const cams = brief.cams && brief.cams.status === "ok" ? brief.cams : null;
const camsDay = (dom, day) => (cams && ((cams.domains[dom.key] || {}).days || {})[String(day)]) || null;

// the chemistry counterpart of the stoplight table: tinted numbers, darker is more
function outlookSlide(sec, dom, title) {
  const days = dom.days.filter((d) => chemDay(dom, d.day).nitrogen);
  const s = newSlide("CONTENT", sec);
  let best = null;
  for (const d of days) for (const t of dom.targets) { const v = (nitro(dom, d.day)[t.key] || {}).nh3; if (v != null && (!best || v > best.v)) best = { v, t, d }; }
  s.addText(title || (best ? `Ammonia outlook: highest over ${best.t.key} on Day ${best.d.day}` : "Nitrogen outlook by target"), { placeholder: "title" });
  s.addText(`NASA GEOS-CF${cf ? `, ${cf.run} run` : ""}`, { placeholder: "source" });
  const top = [{ text: "", options: { fill: { color: "FFFFFF" } } }], sub = [{ text: "", options: { fill: { color: "FFFFFF" } } }];
  // every day has its own frame, as in the stoplight table: an empty column in front of it and a dark line around its three columns
  const framed = (cell, b) => ({ ...cell, options: { ...cell.options, border: b } });
  days.forEach((d, n) => {
    top.push(gapCell(n > 0), { text: `Day ${d.day} · ${d.label}`, options: { colspan: 3, bold: true, fontSize: 13, color: HEX.dk1, fill: { color: "FFFFFF" }, align: "center", valign: "bottom", margin: 0,
      border: [dayBorder(0, 1, { top: true })[0], dayBorder(0, 1)[1], border(0), dayBorder(0, 1)[3]] } });
    sub.push(gapCell(n > 0));
    ["NH3", "NOx", "NH3 col."].forEach((h, i) => sub.push(framed(headCell(h), [border(0), dayBorder(i, 3)[1], border(2), dayBorder(i, 3)[3]])));
  });
  const body = [top, sub];
  for (const t of dom.targets) {
    const row = [{ text: [{ text: t.key, options: { bold: true, fontSize: 14 } }, { text: "  " + t.name, options: { fontSize: 11, color: HEX.accent6 } }], options: { fill: { color: HEX.lt2 }, align: "left", valign: "middle", margin: [0, 0, 0, 0.1] } }];
    const edge = (i) => dayBorder(i, 3, { bottom: t === dom.targets[dom.targets.length - 1], inner: 2 });
    days.forEach((d, n) => { const r = nitro(dom, d.day)[t.key] || {}; row.push(gapCell(n > 0), framed(tintCell("nh3", r.nh3), edge(0)), framed(tintCell("nox", r.nox), edge(1)), framed(tintCell("col", r.nh3_col), edge(2))); });
    body.push(row);
  }
  const nameW = 2.1, cw = (W - 2 * MX - nameW - days.length * GAP_W) / (days.length * 3), rh = Math.min(0.5, 3.6 / dom.targets.length);
  const colW = [nameW];
  for (let n = 0; n < days.length; n++) colW.push(GAP_W, cw, cw, cw);
  s.addTable(body, { x: MX, y: 1.3, w: W - 2 * MX, colW, rowH: [0.42, 0.3].concat(dom.targets.map(() => rh)), fontSize: 13, color: HEX.dk1, border: border(2), objectName: "Nitrogen outlook" });
  const y = 1.3 + 0.72 + dom.targets.length * rh + 0.25;
  s.addText([
    { text: "How to read it", options: { bold: true, breakLine: true } },
    { text: "Box means for 1 to 2 pm local time. NH3 and NOx (NO + NO2) are near the surface, in ppb. NH3 col. is the tropospheric column in 10¹⁵ molecules per cm².", options: { breakLine: true } },
    { text: "Darker means more, which is what the flights are looking for. There are no good-day thresholds yet: the steps are 1, 2, 3 and 5 ppb for NH3 and 0.5, 1, 2 and 4 ppb for NOx." },
  ], { x: MX, y, w: W - 2 * MX, h: 6.9 - y, fontSize: 14, color: C.text1, valign: "top", margin: 0, paraSpaceAfter: 4, isTextBox: true, objectName: "How to read" });
  s.addNotes(cams ? "Numbers are from one GEOS-CF forecast. The two-model slides put ECMWF CAMS beside it." : "Numbers are from one GEOS-CF forecast.");
  return s;
}

// side tables for the wide four-panel figures
const sides = {
  nitrogen: (dom, day) => (s) => {
    const n = nitro(dom, day);
    let y = sideTable(s, 1.25, "NH3, ppb", dom.targets.map((t) => ({ key: t.key, cell: tintCell("nh3", (n[t.key] || {}).nh3) })));
    y = sideTable(s, y, "NO + NO2, ppb", dom.targets.map((t) => ({ key: t.key, cell: tintCell("nox", (n[t.key] || {}).nox) })));
    if (y + 0.7 <= 6.9) s.addText("Box mean near the surface, 1 to 2 pm.", { x: 11.2, y, w: W - MX - 11.2, h: 0.7, fontSize: 10, color: C.accent6, valign: "top", margin: 0, isTextBox: true, objectName: "Nitrogen key" });
  },
  particles: (dom, day) => (s) => {
    const a = chemDay(dom, day).aerosol || {}, n = nitro(dom, day);
    let y = sideTable(s, 1.25, "Smoke, µg/m³", dom.targets.map((t) => ({ key: t.key, cell: tintCell("smoke", (a[t.key] || {}).smoke_max) })));
    y = sideTable(s, y, "PM2.5, µg/m³", dom.targets.map((t) => ({ key: t.key, cell: tintCell("pm", (n[t.key] || {}).pm25) })));
    if (y + 0.9 <= 6.9) s.addText("Smoke is the highest value in the box (RRFS). PM2.5 is the box mean (GEOS-CF).", { x: 11.2, y, w: W - MX - 11.2, h: 0.9, fontSize: 10, color: C.accent6, valign: "top", margin: 0, isTextBox: true, objectName: "Particle key" });
  },
  // emissions in the two models: one small table per species, in the space to the right of the four maps
  emission: (dom, day) => (s, pos) => {
    const e = chemDay(dom, day).emission || {};
    const x = pos.x + pos.w + 0.35, w = W - MX - x, cw = (w - 0.62) / 2;
    const small = (t, al) => { const c = headCell(t, al); c.options.fontSize = 10; return c; };
    let y = 1.25;
    for (const [kind, name, head, fmt] of [["enh3", "e_nh3", "Farm NH3", r0], ["eno", "e_no", "Soil NO", f1]]) {
      const body = [[small(head, "left"), small("GEOS-CF"), small("CAMS")]];
      for (const t of dom.targets) { const r = e[t.key] || {}; body.push([keyCell(t), tintCell(kind, r[name + "_day"], r[name + "_day"] == null ? "–" : fmt(r[name + "_day"])), tintCell(kind, r[name + "_cams"], r[name + "_cams"] == null ? "–" : fmt(r[name + "_cams"]))]); }
      s.addTable(body, { x, y, w, colW: [0.62, cw, cw], rowH: [0.42].concat(dom.targets.map(() => 0.3)), fontSize: 12, border: border(1.5), objectName: `Emissions in two models: ${head}` });
      y += 0.42 + dom.targets.length * 0.3 + 0.16;
    }
    if (y + 0.75 <= 6.9) s.addText("Box means, ng per m² per s. GEOS-CF: mean of the day. CAMS: published inventory, mean of the month. Not measurements.",
      { x, y, w, h: 0.75, fontSize: 10, color: C.accent6, valign: "top", margin: 0, isTextBox: true, objectName: "Emission key" });
  },
  // GEOS-CF beside CAMS, one small table per species
  cams: (dom, day) => (s, pos) => {
    const rec = camsDay(dom, day);
    if (!rec) return;
    const x = pos.x + pos.w + 0.35, w = W - MX - x, cw = (w - 0.62) / 2;
    const small = (t, al) => { const c = headCell(t, al); c.options.fontSize = 10; return c; };
    let y = 1.25;
    for (const [kind, name, head] of [["nh3", "nh3", "NH3, ppb"], ["nox", "nox", "NOx, ppb"]]) {
      const body = [[small(head, "left"), small("GEOS-CF"), small("CAMS")]];
      for (const t of dom.targets) body.push([keyCell(t), tintCell(kind, ((rec.geoscf || {})[t.key] || {})[name]), tintCell(kind, (rec.cams[t.key] || {})[name])]);
      s.addTable(body, { x, y, w, colW: [0.62, cw, cw], rowH: [0.42].concat(dom.targets.map(() => 0.3)), fontSize: 12, border: border(1.5), objectName: `Two models: ${head}` });
      y += 0.42 + dom.targets.length * 0.3 + 0.16;
    }
    if (y + 0.75 <= 6.9) s.addText(`Box means near the surface for ${rec.time.replace(/^\w+ \d+ \w+, /, "")}. Where the models differ, treat the amount as uncertain.`,
      { x, y, w, h: 0.75, fontSize: 10, color: C.accent6, valign: "top", margin: 0, isTextBox: true, objectName: "Two-model key" });
  },
  // the grid of paths across each whole box: leading direction and typical distance, with a mark where a box holds two flows
  trajGrid: (dom, day) => (s, pos) => {
    const td = trajDay(dom, day), g = td && td.grid;
    if (!g) return;
    const x = pos.x + pos.w + 0.4, w = W - MX - x, cw = (w - 0.62) / 2;
    const txt = (b, back) => {
      if (!b) return "–";
      if (!b.sectors.length) return "nearly calm";
      const mixed = b.sectors.length > 1 && b.sectors[1][1] >= b.n / 4;
      return `${back ? "from" : "toward"} ${b.sectors[0][0]}${mixed ? ` and ${b.sectors[1][0]}` : ""}, ${b.km_med} km`;
    };
    const body = [[headCell("Box", "left"), headCell(`Arrives, ${brief.traj.back_hours} h back`), headCell(`Leaves, ${brief.traj.fwd_hours} h on`)]];
    for (const t of dom.targets) { const r = g.targets[t.key] || {}; body.push([keyCell(t), plainCell(txt(r.back, true)), plainCell(txt(r.fwd, false))]); }
    s.addTable(body, { x, y: 1.25, w, colW: [0.62, cw, cw], rowH: [0.42].concat(body.slice(1).map(() => 0.34)), fontSize: 12, border: border(1.5), objectName: "Air paths across each box" });
    s.addText(`Paths start from a grid of points across each whole box and follow the ${g.series.label}. The table gives the leading direction and the typical straight-line distance; two directions mean a wind shift across the box. Arriving air is traced ${brief.traj.back_hours} hours back from ${g.time || td.arrive}, and leaving air ${brief.traj.fwd_hours} hours on from the same time. One wind level, no vertical motion or spreading. Not a HYSPLIT run.`,
      { x, y: 1.25 + 0.42 + (body.length - 1) * 0.34 + 0.2, w, h: 2.6, fontSize: 12, color: C.accent6, valign: "top", margin: 0, isTextBox: true, objectName: "Air path notes" });
  },
  traj: (dom, day) => (s, pos) => {
    const td = trajDay(dom, day);
    if (!td) return;
    const x = pos.x + pos.w + 0.4, w = W - MX - x, cw = (w - 0.62) / 2, first = td.series[0];
    const txt = (v, back) => (!v ? "–" : v.dir === "calm" ? "nearly calm" : `${back ? "from" : "toward"} ${v.dir}, ${v.km} km`);
    const body = [[headCell("Box", "left"), headCell(`Arrives, ${brief.traj.back_hours} h back`), headCell(`Leaves, ${brief.traj.fwd_hours} h on`)]];
    for (const t of dom.targets) body.push([keyCell(t), plainCell(txt(td.targets[t.key].back[first.id], true)), plainCell(txt(td.targets[t.key].fwd[first.id], false))]);
    s.addTable(body, { x, y: 1.25, w, colW: [0.62, cw, cw], rowH: [0.42].concat(body.slice(1).map(() => 0.34)), fontSize: 12, border: border(1.5), objectName: "Air paths by target" });
    s.addText(`Numbers follow the ${first.label}. Arriving air is traced back from ${td.arrive}; leaving air forward from ${td.release}. Distances are straight lines from the box centre. These paths follow one wind level with no vertical motion or spreading. They are not a HYSPLIT run.`,
      { x, y: 1.25 + 0.42 + (body.length - 1) * 0.34 + 0.2, w, h: 2.2, fontSize: 12, color: C.accent6, valign: "top", margin: 0, isTextBox: true, objectName: "Air path notes" });
  },
};

// titles that say what the numbers show; the first wording that fits on one line wins
const fitTitle = (...options) => options.find((t) => t.length <= 46) || options[options.length - 1];
function nitrogenTitle(dom, day, lead) {
  const n = nitro(dom, day), ranked = dom.targets.filter((t) => (n[t.key] || {}).nh3 != null).sort((a, b) => n[b.key].nh3 - n[a.key].nh3);
  if (!ranked.length) return `${lead}: nitrogen species`;
  const top = ranked.filter((t) => n[t.key].nh3 >= n[ranked[0].key].nh3 - 0.15).slice(0, 2);
  const where = list(top.map((t) => t.key)), v = f1(n[ranked[0].key].nh3);
  return fitTitle(`${lead}: ammonia is highest over ${where} (${v} ppb)`, `${lead}: ammonia peaks over ${where} (${v} ppb)`, `${lead}: ammonia peaks over ${where}`);
}
// how the two models compare on ammonia over the targets: the middle of the CAMS to GEOS-CF ratios
function camsTitle(dom, day, lead) {
  const rec = camsDay(dom, day);
  const r = !rec || !rec.geoscf ? [] : dom.targets.map((t) => [(rec.cams[t.key] || {}).nh3, (rec.geoscf[t.key] || {}).nh3])
    .filter(([c, g]) => c != null && g > 0).map(([c, g]) => c / g).sort((x, y) => x - y);
  if (!r.length) return fitTitle(`${lead}: ammonia and NOx in two models`, `${lead}: two models`);
  const mid = r.length % 2 ? r[(r.length - 1) / 2] : (r[r.length / 2 - 1] + r[r.length / 2]) / 2;
  if (mid >= 2) return fitTitle(`${lead}: CAMS has ${mid.toFixed(1)}× the ammonia of GEOS-CF`, `${lead}: CAMS has ${mid.toFixed(1)}× GEOS-CF's ammonia`, `${lead}: CAMS has far more ammonia`);
  if (mid > 1.25) return fitTitle(`${lead}: CAMS has more ammonia than GEOS-CF`, `${lead}: CAMS has more ammonia`);
  if (mid < 0.5) return fitTitle(`${lead}: CAMS has under half GEOS-CF's ammonia`, `${lead}: CAMS has far less ammonia`);
  if (mid < 0.8) return fitTitle(`${lead}: CAMS has less ammonia than GEOS-CF`, `${lead}: CAMS has less ammonia`);
  return fitTitle(`${lead}: the two models agree on ammonia`, `${lead}: models agree on ammonia`);
}
function particleTitle(dom, day, lead) {
  const a = chemDay(dom, day).aerosol || {};
  const smoke = dom.targets.filter((t) => ((a[t.key] || {}).smoke_max || 0) >= 10).map((t) => t.key);
  const dust = dom.targets.filter((t) => ((a[t.key] || {}).dust_max || 0) >= 20).map((t) => t.key);
  const fire = dom.targets.filter((t) => ((a[t.key] || {}).fires || 0) > 0).map((t) => t.key);
  const parts = [];
  if (smoke.length) parts.push(`smoke over ${list(smoke)}`);
  if (dust.length) parts.push(`dust over ${list(dust)}`);
  if (fire.length) parts.push(`a model fire in ${list(fire)}`);
  if (!parts.length) return fitTitle(`${lead}: no smoke or dust of note over the targets`, `${lead}: no smoke or dust of note`);
  return fitTitle(`${lead}: ${parts.join(", ")}`, `${lead.replace(/ Day \d$/, "")}: ${parts.join(", ")}`, `${lead}: smoke, dust or fire near ${list([...new Set([...smoke, ...dust, ...fire])])}`);
}

// --------------------------------------------------------------------- build
(async () => {
  const mw = brief.domains.midwest, ca = brief.domains.california;
  const briefDay = new Date(mw.days[0].date + "T12:00:00Z"); briefDay.setUTCDate(briefDay.getUTCDate() - 1);
  const briefLabel = briefDay.toLocaleDateString("en-US", { weekday: "long", day: "numeric", month: "long", year: "numeric", timeZone: "UTC" });

  // cover: the Day 1 surface ammonia panel, cut out of the four-panel figure
  let s = newSlide("COVER", "Bottom line");
  s.addText("FarmFlux chemistry outlook", { placeholder: "title" });
  s.addText([{ text: briefLabel, options: { breakLine: true } }, { text: "Nitrogen species, smoke and dust, and where the air goes" }], { placeholder: "body" });
  s.addText([{ text: "Automated draft. Forecaster review required.", options: { bold: true, breakLine: true } },
    { text: `NASA GEOS-CF${cf ? ` ${cf.run}` : ""}${cams ? `   ·   ECMWF CAMS ${cams.run}` : ""}   ·   RRFS and HRRR-Smoke ${brief.cycle_label.split(" ")[0]}   ·   air paths from model winds` }],
    { x: 0.7, y: 5.3, w: 6.9, h: 1.5, fontSize: 12, color: C.background2, valign: "bottom", margin: 0, isTextBox: true, objectName: "Runs used" });
  const n1 = F(mw, "nitrogen_d1");
  if (n1) {
    const file = path.join(outDir, n1.file), meta = await sharp(file).metadata();
    const pw = Math.round(meta.width * ((12.6 - 0.36) / 4) / 12.6), hh = Math.round(meta.height - meta.width * 1.06 / 12.6);
    const buf = await sharp(file).extract({ left: 0, top: 0, width: pw, height: hh }).png({ palette: true }).toBuffer();
    const h = 5.9, w = h * pw / hh;
    s.addImage({ data: "image/png;base64," + buf.toString("base64"), x: W - 0.7 - w, y: 0.6, w, h, altText: "Day 1 ammonia near the surface", objectName: "Cover map" });
    s.addText(`Day 1 ammonia near the surface, ${chemDay(mw, 1).nitrogen_time || ""}`, { x: W - 0.7 - w, y: 6.58, w, h: 0.35, fontSize: 11, color: C.background2, align: "left", margin: 0, isTextBox: true, objectName: "Cover map caption" });
  }
  outlookSlide("Bottom line", mw);

  // Day 1 in full
  const fig = (dom, id, day) => F(dom, `${id}_d${day}`);
  if (fig(mw, "nitrogen", 1)) await figureSlide("Day 1", fig(mw, "nitrogen", 1), { title: nitrogenTitle(mw, 1, "Day 1"), side: sides.nitrogen(mw, 1), caption: "" });
  if (fig(mw, "cams", 1)) await figureSlide("Day 1", fig(mw, "cams", 1), { title: camsTitle(mw, 1, "Day 1"), side: sides.cams(mw, 1), caption: "", figW: 9.7 });
  if (fig(mw, "emission", 1)) await figureSlide("Day 1", fig(mw, "emission", 1), { title: "Day 1: emissions in GEOS-CF and the CAMS inventory", side: sides.emission(mw, 1), caption: "", figW: 9.7 });
  if (fig(mw, "trajgrid", 1)) await figureSlide("Day 1", fig(mw, "trajgrid", 1), { title: "Day 1: where the air comes from and goes", side: sides.trajGrid(mw, 1), caption: "", figW: 7.2 });
  else if (fig(mw, "traj", 1)) await figureSlide("Day 1", fig(mw, "traj", 1), { title: "Day 1: where the air comes from and goes", side: sides.traj(mw, 1), caption: "", figW: 7.2 });
  if (fig(mw, "particles", 1)) await figureSlide("Day 1", fig(mw, "particles", 1), { title: particleTitle(mw, 1, "Day 1"), side: sides.particles(mw, 1), caption: "" });

  // Days 2 to 4: the nitrogen maps, and the air paths for Day 2
  for (const day of [2, 3, 4]) {
    if (fig(mw, "nitrogen", day)) await figureSlide("Days 2 to 4", fig(mw, "nitrogen", day), { title: nitrogenTitle(mw, day, `Day ${day}`), side: sides.nitrogen(mw, day), caption: "" });
    if (day === 2 && fig(mw, "trajgrid", day)) await figureSlide("Days 2 to 4", fig(mw, "trajgrid", day), { title: "Day 2: where the air comes from and goes", side: sides.trajGrid(mw, day), caption: "", figW: 7.2 });
    else if (day === 2 && fig(mw, "traj", day)) await figureSlide("Days 2 to 4", fig(mw, "traj", day), { title: "Day 2: where the air comes from and goes", side: sides.traj(mw, day), caption: "", figW: 7.2 });
  }

  // California
  if (ca && chemDay(ca, 1).nitrogen) {
    outlookSlide("California", ca, null);
    if (fig(ca, "nitrogen", 1)) await figureSlide("California", fig(ca, "nitrogen", 1), { title: nitrogenTitle(ca, 1, "California Day 1"), side: sides.nitrogen(ca, 1), caption: "" });
    if (fig(ca, "cams", 1)) await figureSlide("California", fig(ca, "cams", 1), { title: camsTitle(ca, 1, "California"), side: sides.cams(ca, 1), caption: "", figW: 9.7 });
    if (fig(ca, "trajgrid", 1)) await figureSlide("California", fig(ca, "trajgrid", 1), { title: "California Day 1: where the air travels", side: sides.trajGrid(ca, 1), caption: "", figW: 7.2 });
    else if (fig(ca, "traj", 1)) await figureSlide("California", fig(ca, "traj", 1), { title: "California Day 1: where the air travels", side: sides.traj(ca, 1), caption: "", figW: 7.2 });
    if (fig(ca, "particles", 1)) await figureSlide("California", fig(ca, "particles", 1), { title: particleTitle(ca, 1, "California Day 1"), side: sides.particles(ca, 1), caption: "" });
  }

  // method
  s = newSlide("CONTENT", "Method");
  s.addText("Where the chemistry outlook comes from", { placeholder: "title" });
  s.addText("Sources and known limits", { placeholder: "source" });
  const colw = (W - 2 * MX - 0.5) / 2;
  const card = (x, head, items) => {
    s.addShape(pres.ShapeType.roundRect, { x, y: 1.3, w: colw, h: 4.3, fill: { color: HEX.lt2 }, line: { color: HEX.lt2, width: 0 }, rectRadius: 0.08, objectName: `Card ${head}` });
    s.addText([{ text: head, options: { bold: true, fontSize: 18, breakLine: true } }].concat(items.map((t, i) => ({ text: t, options: { bullet: true, breakLine: i < items.length - 1 } }))),
      { x: x + 0.3, y: 1.5, w: colw - 0.6, h: 3.9, fontSize: 14, color: C.text1, valign: "top", margin: 0, paraSpaceAfter: 6, isTextBox: true, objectName: `Notes ${head}` });
  };
  card(MX, "Sources", [
    `Nitrogen species and emissions: NASA GEOS-CF version 2 at 0.25 degree, one 5-day forecast a day${cf ? ` (this deck uses the ${cf.run} run)` : ""}.`,
    ...(cams ? [`Second opinion on ammonia and NOx: ECMWF CAMS at 0.4 degree, ${cams.run} run.` + (brief.chem.camsemis ? " The emission maps use the published CAMS-GLOB inventories as a stand-in for its emissions." : "")] : []),
    "Smoke, dust and fires: NOAA RRFS and HRRR-Smoke at 3 km, the same runs as the weather briefing.",
    "Fine particles from all sources: GEOS-CF, because the NOAA 3 km models carry smoke and dust only.",
    "Air paths: computed by this project's own code from RRFS, HRRR and GFS winds.",
  ]);
  card(MX + colw + 0.5, "Limits and next steps", [
    cams ? "Two chemistry models, neither checked against measurements here. Where they differ, treat the amount as uncertain."
      : "One chemistry model in this deck. ECMWF CAMS is added when the build has the Atmosphere Data Store key.",
    "Model ammonia follows an emission inventory with a seasonal cycle. It will not know about a field fertilized yesterday.",
    "Air paths follow one wind level, with no vertical motion or spreading. They are a first look, not a HYSPLIT or STILT run.",
    "There are no good-day thresholds for chemistry yet. The tints only rank the targets.",
    "Target boxes are placeholders until the flight plans arrive.",
  ]);
  s.addText(`Data credits: NASA GMAO (GEOS-CF); NOAA (RRFS, HRRR-Smoke, GFS).${cams ? ` Contains modified Copernicus Atmosphere Monitoring Service information ${brief.cycle.slice(0, 4)}; neither the European Commission nor ECMWF is responsible for any use that may be made of it.` : ""} Automated prototype, not an official NASA, NOAA or ECMWF product.`,
    { x: MX, y: 5.82, w: W - 2 * MX, h: 0.6, fontSize: 10, color: C.accent6, valign: "top", margin: 0, isTextBox: true, objectName: "Data credits" });

  await write(deckPath);
})().catch((e) => { console.error(e); process.exit(1); });
