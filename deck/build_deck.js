// Step 3 of a run: turn brief.json and its figures into an editable PowerPoint deck.
//
//   node deck/build_deck.js out/2026121412 [deck.pptx]
//
// The stoplight table and the number tables are native PowerPoint tables, so the
// forecaster can recolour a cell or change a number by hand after the script runs.
const fs = require("fs");
const path = require("path");
const pptxgen = require("pptxgenjs");
const sharp = require("sharp");
const { applyTheme } = require("./theme.js");

const outDir = process.argv[2];
if (!outDir) throw new Error("usage: node build_deck.js <output folder> [deck.pptx]");
const brief = JSON.parse(fs.readFileSync(path.join(outDir, "brief.json"), "utf8"));
const deckPath = process.argv[3] || path.join(outDir, "farmflux_weather_briefing.pptx");

const THEME = {
  name: "FarmFlux briefing",
  headFontFace: "Arial",
  bodyFontFace: "Arial",
  colors: {
    dk1: "1C2430", lt1: "FFFFFF", dk2: "17263A", lt2: "EEF2F6",
    accent1: "8A5A2B",   // soil brown: the one accent
    accent2: "2E9E44",   // favorable
    accent3: "F2B90F",   // marginal
    accent4: "D8433B",   // unfavorable
    accent5: "3C8DD9",   // fair-weather cumulus marker
    accent6: "5B6675",   // muted ink
    hlink: "0B5CAD", folHlink: "5B6675",
  },
};
const HEX = THEME.colors;
const SOFT = ["BFE3C6", "FAE7A8", "F3C3BF"];      // lighter status fills for the low-confidence days
const S_SHORT = { frozen: "frozen", thawing: "thaw", dry: "dry", moist: "moist", wet: "wet", "recent precip": "precip" };

const pres = new pptxgen();
pres.layout = "LAYOUT_WIDE";                      // 13.33 x 7.5 in
pres.theme = { headFontFace: THEME.headFontFace, bodyFontFace: THEME.bodyFontFace };
pres.title = "FarmFlux weather briefing";
pres.author = "FarmFlux forecast pipeline";
const C = pres.SchemeColor;
const W = 13.333, H = 7.5, MX = 0.5;
const cycleDate = new Date(brief.cycle);
const footer = `FarmFlux weather briefing  ·  ${brief.cycle_label} runs  ·  automated draft, forecaster review required`;

// ------------------------------------------------------------------ layouts
pres.defineSlideMaster({
  title: "COVER",
  background: { color: C.text2 },
  objects: [
    { placeholder: { options: { name: "title", type: "title", x: 0.7, y: 1.55, w: 6.9, h: 1.7, fontSize: 44, bold: true, color: C.background1, align: "left", valign: "bottom", margin: 0 }, text: "" } },
    { placeholder: { options: { name: "body", type: "body", x: 0.7, y: 3.45, w: 6.9, h: 1.2, fontSize: 18, color: C.background2, align: "left", valign: "top", margin: 0 }, text: "" } },
  ],
});
pres.defineSlideMaster({
  title: "SECTION",
  background: { color: C.text2 },
  objects: [
    { placeholder: { options: { name: "title", type: "title", x: 0.7, y: 2.6, w: 11.9, h: 1.2, fontSize: 40, bold: true, color: C.background1, align: "left", valign: "bottom", margin: 0 }, text: "" } },
    { placeholder: { options: { name: "body", type: "body", x: 0.7, y: 3.95, w: 11.9, h: 1.0, fontSize: 18, color: C.background2, align: "left", valign: "top", margin: 0 }, text: "" } },
  ],
});
pres.defineSlideMaster({
  title: "CONTENT",
  background: { color: C.background1 },
  margin: [1.2, 0.5, 0.6, 0.5],
  objects: [
    { placeholder: { options: { name: "title", type: "title", x: MX, y: 0.32, w: 9.0, h: 0.72, fontSize: 28, bold: true, color: C.text1, align: "left", valign: "middle", margin: 0 }, text: "" } },
    { placeholder: { options: { name: "source", type: "body", x: 9.6, y: 0.42, w: W - MX - 9.6, h: 0.5, fontSize: 11, color: C.accent6, align: "right", valign: "middle", margin: 0 }, text: "" } },
    { text: { text: footer, options: { x: MX, y: 7.08, w: 10.5, h: 0.3, fontSize: 10, color: C.accent6, align: "left", valign: "middle", margin: 0 } } },
  ],
  slideNumber: { x: W - MX - 0.6, y: 7.08, w: 0.6, h: 0.3, fontSize: 10, color: C.accent6, align: "right" },
});

// ------------------------------------------------------------------ helpers
const imgCache = {};
async function image(rel) {
  if (!imgCache[rel]) {
    const file = path.join(outDir, rel);
    const meta = await sharp(file).metadata();
    const buf = await sharp(file).png({ palette: true, colours: 256, effort: 7 }).toBuffer();
    imgCache[rel] = { data: "image/png;base64," + buf.toString("base64"), w: meta.width, h: meta.height };
  }
  return imgCache[rel];
}
function fit(img, box) {
  const a = img.w / img.h;
  let w = box.w, h = w / a;
  if (h > box.h) { h = box.h; w = h * a; }
  return { x: box.x, y: box.y, w, h };
}
const r0 = (v) => (v === null || v === undefined ? "–" : String(Math.round(v)));
const compass = (d) => (d === null || d === undefined ? "" : ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"][Math.round(d / 22.5) % 16]);
const textOn = (cat) => (cat === 1 ? HEX.dk1 : "FFFFFF");
const border = (pt) => ({ type: "solid", pt, color: "FFFFFF" });

function statusCell(cat, text, soft, split, extra = {}) {
  if (cat === null || cat === undefined) return { text: "–", options: { fill: { color: HEX.lt2 }, color: HEX.accent6, align: "center", valign: "middle", margin: 0, ...extra } };
  const fill = soft ? SOFT[cat] : [HEX.accent2, HEX.accent3, HEX.accent4][cat];
  return { text: text + (split ? "?" : ""), options: { fill: { color: fill }, color: soft ? HEX.dk1 : textOn(cat), bold: !soft, align: "center", valign: "middle", margin: 0, ...extra } };
}

// flight categories use the colours of US aviation charts, not the stoplight colours
const FC_HEX = { VFR: "2E9E44", MVFR: "2F6FDE", IFR: "D8433B", LIFR: "C026D3" };
function fcCell(cat, text) {
  return { text, options: { fill: { color: cat ? FC_HEX[cat] : HEX.lt2 }, color: cat ? "FFFFFF" : HEX.accent6, bold: !!cat, fontSize: 11, align: "center", valign: "middle", margin: 0 } };
}
// icing cells are tinted like the icing maps: darker blue is a higher chance or share
function iceCell(v, text) {
  const k = v == null || v < 5 ? 0 : v < 30 ? 1 : v < 60 ? 2 : 3;
  return { text, options: { fill: { color: [HEX.lt2, "D7E5F7", "9DBFE8", "3F7FD0"][k] }, color: k === 3 ? "FFFFFF" : HEX.dk1, bold: k >= 2, fontSize: 11, align: "center", valign: "middle", margin: 0 } };
}

let section = null;
function newSlide(master, sec) {
  if (sec !== section) { pres.addSection({ title: sec }); section = sec; }
  return pres.addSlide({ masterName: master, sectionTitle: sec });
}
function divider(sec, title, sub) {
  const s = newSlide("SECTION", sec);
  s.addText(title, { placeholder: "title" });
  s.addText(sub, { placeholder: "body" });
  return s;
}

// mini stoplight table beside a map: the same colours as the main table
function sideTable(slide, y, title, rows, x = 11.2, w = W - MX - x) {
  const body = [[{ text: title, options: { colspan: 2, bold: true, fontSize: 11, color: HEX.dk1, fill: { color: "FFFFFF" }, align: "left", valign: "bottom", margin: [0, 0, 0.04, 0] } }]];
  for (const r of rows) {
    body.push([
      { text: r.key, options: { bold: true, fontSize: 12, color: HEX.dk1, fill: { color: HEX.lt2 }, align: "left", valign: "middle", margin: [0, 0, 0, 0.08] } },
      r.cell,
    ]);
  }
  slide.addTable(body, { x, y, w, colW: [0.62, w - 0.62], rowH: [0.42].concat(rows.map(() => 0.3)), fontSize: 12, border: border(1.5), objectName: `Targets: ${title}` });
  return y + 0.42 + rows.length * 0.3 + 0.18;
}

async function figureSlide(sec, fig, opts = {}) {
  const s = newSlide("CONTENT", sec);
  s.addText(opts.title || fig.title, { placeholder: "title" });
  s.addText(fig.source || "", { placeholder: "source" });
  const img = await image(fig.file);
  const side = opts.side;
  const box = { x: MX, y: 1.25, w: opts.figW || (side ? 10.5 : W - 2 * MX), h: 5.65 };
  const pos = fit(img, box);
  if (!side) pos.x += (box.w - pos.w) / 2;
  s.addImage({ data: img.data, ...pos, altText: fig.title, objectName: fig.id || "figure" });
  if (side) side(s, pos);
  const cap = opts.caption !== undefined ? opts.caption : fig.note;
  if (cap && pos.y + pos.h + 0.5 <= 6.95) {
    s.addText(cap, { x: MX, y: pos.y + pos.h + 0.12, w: side ? 10.5 : W - 2 * MX, h: 0.4, fontSize: 14, color: C.accent6, align: "left", valign: "top", margin: 0, isTextBox: true, objectName: "Caption" });
  }
  s.addNotes(`${fig.title}. Source: ${fig.source || "see slide"}. ${fig.note || ""}`.trim());
  return s;
}

// ------------------------------------------------------------- table slides
function stoplightSlide(sec, dom) {
  const s = newSlide("CONTENT", sec);
  const d1 = dom.days[0];
  const good = (d1.headline.match(/Favorable: ([^.]*)\./) || [])[1];
  const dayName = new Date(d1.date + "T12:00:00Z").toLocaleDateString("en-US", { weekday: "long", timeZone: "UTC" });
  s.addText(good ? `${dom.name}: ${dayName} looks best for ${good.replace(/, ([^,]*)$/, " and $1")}` : `${dom.name}: no fully favorable target on ${dayName}`, { placeholder: "title" });
  s.addText("Draft from HRRR, RRFS, REFS and global models", { placeholder: "source" });

  const colT = 2.05, colS = 0.6, colN = (W - 2 * MX - colT - 5 * colS) / 20;
  const colW = [colT];
  for (let d = 0; d < 5; d++) colW.push(colN, colN, colN, colN, colS);
  const head = { bold: true, color: HEX.dk1, fill: { color: "FFFFFF" }, align: "center", valign: "middle" };
  const row0 = [{ text: "", options: { rowspan: 2, fill: { color: "FFFFFF" } } }];
  const row1 = [];
  for (const d of dom.days) {
    row0.push({ text: `Day ${d.day} · ${d.label}`, options: { ...head, colspan: 5, fontSize: 13, border: [border(0), border(0), border(1.5), border(6)] } });
    "PCWTS".split("").forEach((k, i) => row1.push({ text: k, options: { ...head, fontSize: 12, color: HEX.accent6, border: [border(0), border(1.5), border(1.5), border(i === 0 ? 6 : 1.5)] } }));
  }
  const rows = [row0, row1];
  const notes = [];
  for (const t of dom.targets) {
    const row = [{ text: [{ text: t.key, options: { bold: true, fontSize: 14, color: HEX.dk1 } }, { text: "  " + t.name, options: { fontSize: 10, color: HEX.accent6 } }], options: { fill: { color: HEX.lt2 }, align: "left", valign: "middle", margin: [0, 0, 0, 0.11] } }];
    for (const d of dom.days) {
      const c = (dom.table[t.key] || {})[String(d.day)];
      const lead = { border: [border(1.5), border(1.5), border(1.5), border(6)] };
      if (!c) { for (let i = 0; i < 5; i++) row.push({ text: "–", options: { fill: { color: HEX.lt2 }, color: HEX.accent6, align: "center", ...(i === 0 ? lead : {}) } }); continue; }
      const soft = c.coarse;
      row.push(statusCell(c.P.cat, r0(c.P.share), soft, c.P.split, lead));
      if (c.C.cu) row.push({ text: "Cu", options: { fill: { color: HEX.accent5 }, color: "FFFFFF", bold: true, align: "center", valign: "middle", margin: 0 } });
      else row.push(statusCell(c.C.cat, r0(c.C.lcc), soft, c.C.split));
      row.push(statusCell(c.W.cat, r0(c.W.ws), soft, c.W.split));
      row.push({ text: c.T.tmax === null ? "–" : `${Math.round(c.T.tmax)}°`, options: { fill: { color: HEX.lt2 }, color: HEX.dk1, align: "center", valign: "middle", margin: 0 } });
      row.push(statusCell(c.S.cat, S_SHORT[c.S.label] || "–", soft, false, { fontSize: 10 }));
      notes.push(`${t.key} day ${d.day}: precipitation on ${r0(c.P.share)}% of box (${(c.P.rain_mm ?? 0).toFixed(1)} mm mean${c.P.refs != null ? `, REFS chance ${r0(c.P.refs)}%` : ""}${c.P.spc ? `, SPC ${c.P.spc}` : ""}); low cloud ${r0(c.C.lcc)}%${c.C.ceil3 != null ? `, ceilings under 3,000 ft over ${r0(c.C.ceil3)}%` : ""}; wind ${c.W.ws != null ? c.W.ws.toFixed(1) : "–"} m/s from ${compass(c.W.wd)}, turning ${r0(c.W.turn)} deg; max temp ${c.T.tmax != null ? c.T.tmax.toFixed(1) : "–"} C; soil ${c.S.label || "–"}; models ${c.models.join(", ")}.`);
    }
    rows.push(row);
  }
  const rowH = [0.42, 0.34].concat(dom.targets.map(() => 0.4));
  const tableH = rowH.reduce((a, b) => a + b, 0);
  s.addTable(rows, { x: MX, y: 1.25, w: W - 2 * MX, colW, rowH, fontSize: 11, color: HEX.dk1, border: border(1.5), objectName: "Stoplight table" });

  // key
  let y = 1.25 + tableH + 0.22;
  const key = [[HEX.accent2, "favorable"], [HEX.accent3, "marginal"], [HEX.accent4, "unfavorable"], [HEX.accent5, "fair-weather cumulus"], [SOFT[0], "lighter: days 4 and 5, global models only"]];
  let x = MX;
  for (const [col, lab] of key) {
    s.addShape(pres.ShapeType.roundRect, { x, y: y + 0.05, w: 0.22, h: 0.22, fill: { color: col }, line: { color: col, width: 0 }, rectRadius: 0.04, objectName: `Key ${lab}` });
    const w = 0.32 + lab.length * 0.088;
    s.addText(lab, { x: x + 0.3, y, w, h: 0.32, fontSize: 11, color: C.text1, valign: "middle", margin: 0, isTextBox: true, objectName: `Key label ${lab}` });
    x += 0.3 + w + 0.1;
  }
  y += 0.38;
  s.addText("Numbers in cells: P share of the box with precipitation of any type (%), C low cloud cover (%), W boundary-layer wind (m/s), T afternoon maximum (°C), S soil state. A question mark means the models disagree. T is a number with no judgement. S is favorable when the soil is thawing or moist (a first guess). The day's headline counts P, C and W.",
    { x: MX, y, w: W - 2 * MX, h: 0.5, fontSize: 11, color: C.accent6, valign: "top", margin: 0, isTextBox: true, objectName: "Table reading guide" });
  y += 0.5;
  // one line per day
  const lines = dom.days.map((d, i) => ([
    { text: `Day ${d.day}  ${d.label}   `, options: { bold: true, color: C.text1 } },
    { text: d.headline, options: { color: C.text1, breakLine: i < dom.days.length - 1 } },
  ])).flat();
  s.addText(lines, { x: MX, y, w: W - 2 * MX, h: 6.95 - y, fontSize: 14, valign: "top", margin: 0, paraSpaceAfter: 3, isTextBox: true, objectName: "Draft day summaries" });
  s.addNotes("Automated draft. Numbers behind each cell:\n" + notes.join("\n"));
  return s;
}

function numbersSlide(sec, dom, d) {
  const s = newSlide("CONTENT", sec);
  s.addText(`${dom.name} Day ${d.day} in numbers, ${d.label}`, { placeholder: "title" });
  s.addText("Flight window averages over each target box", { placeholder: "source" });
  const cols = ["Target", "Precip, % of box", "REFS precip chance, %", "Low cloud, %", "Ceiling under 3,000 ft, %", "Wind, m/s", "From", "Turning, deg", "Gust, m/s", "PBL height, m", "Max temp, °C", "Soil temp, °C", "Soil water", "Models"];
  const hd = { bold: true, fontSize: 10, color: HEX.dk1, fill: { color: HEX.lt2 }, align: "center", valign: "middle" };
  const rows = [cols.map((c, i) => ({ text: c, options: { ...hd, align: i === 0 ? "left" : "center" } }))];
  const f1 = (v) => (v === null || v === undefined ? "–" : v.toFixed(1));
  for (const t of dom.targets) {
    const c = (dom.table[t.key] || {})[String(d.day)];
    if (!c) continue;
    const soft = c.coarse;
    const plain = (text) => ({ text, options: { align: "center", valign: "middle", color: HEX.dk1 } });
    rows.push([
      { text: t.key, options: { bold: true, align: "left", valign: "middle", color: HEX.dk1, fill: { color: HEX.lt2 } } },
      statusCell(c.P.cat, r0(c.P.share), soft, c.P.split), plain(r0(c.P.refs)),
      c.C.cu ? { text: `${r0(c.C.lcc)} Cu`, options: { fill: { color: HEX.accent5 }, color: "FFFFFF", bold: true, align: "center", valign: "middle" } } : statusCell(c.C.cat, r0(c.C.lcc), soft, c.C.split),
      plain(r0(c.C.ceil3)),
      statusCell(c.W.cat, f1(c.W.ws), soft, c.W.split), plain(compass(c.W.wd)), plain(r0(c.W.turn)), plain(r0(c.W.gust)),
      plain(r0(c.hpbl)), plain(f1(c.T.tmax)), plain(f1(c.T.tsoil)), plain(c.S.soilw == null ? "–" : c.S.soilw.toFixed(2)),
      { text: c.models.join(", "), options: { align: "center", valign: "middle", color: HEX.accent6, fontSize: 10 } },
    ]);
  }
  const wT = 0.9, wM = 1.55, wN = (W - 2 * MX - wT - wM) / 12;
  s.addTable(rows, { x: MX, y: 1.35, w: W - 2 * MX, colW: [wT].concat(Array(12).fill(wN), [wM]), rowH: [0.62].concat(rows.slice(1).map(() => 0.44)), fontSize: 12, border: { type: "solid", pt: 1, color: "D9DEE5" }, objectName: `Numbers day ${d.day}` });
  s.addText("Coloured cells use the draft thresholds on the method slide. Wind is the boundary-layer mean where the model provides it, otherwise 80 m. Turning is the largest change in direction during the window.",
    { x: MX, y: 1.35 + 0.62 + (rows.length - 1) * 0.44 + 0.25, w: W - 2 * MX, h: 0.6, fontSize: 14, color: C.accent6, valign: "top", margin: 0, isTextBox: true, objectName: "Table note" });
  return s;
}

// side columns that tie each map back to the table
const cellsFor = (dom, day) => dom.targets.map((t) => ({ t, c: (dom.table[t.key] || {})[String(day)] })).filter((x) => x.c);
const sides = {
  clouds: (dom, day) => (s) => {
    const cs = cellsFor(dom, day);
    let y = sideTable(s, 1.25, "Low cloud, %", cs.map(({ t, c }) => ({ key: t.key, cell: c.C.cu ? { text: `${r0(c.C.lcc)} Cu`, options: { fill: { color: HEX.accent5 }, color: "FFFFFF", bold: true, align: "center", valign: "middle" } } : statusCell(c.C.cat, r0(c.C.lcc), false, c.C.split) })));
    sideTable(s, y, "Precip, % of box", cs.map(({ t, c }) => ({ key: t.key, cell: statusCell(c.P.cat, r0(c.P.share), false, c.P.split) })));
  },
  ceiling: (dom, day) => (s) => {
    const cs = cellsFor(dom, day);
    let y = sideTable(s, 1.25, "Under 3,000 ft, %", cs.map(({ t, c }) => ({ key: t.key, cell: statusCell(c.C.cat, r0(c.C.ceil3), false, false) })));
    sideTable(s, y, "Under 5,000 ft, %", cs.map(({ t, c }) => ({ key: t.key, cell: statusCell(c.C.cat, r0(c.C.ceil5), false, false) })));
  },
  pbl: (dom, day) => (s) => {
    const cs = cellsFor(dom, day);
    let y = sideTable(s, 1.25, "Wind, m/s", cs.map(({ t, c }) => ({ key: t.key, cell: statusCell(c.W.cat, `${r0(c.W.ws)} ${compass(c.W.wd)}`, false, c.W.split) })));
    sideTable(s, y, "PBL height, m", cs.map(({ t, c }) => ({ key: t.key, cell: { text: r0(c.hpbl), options: { fill: { color: HEX.lt2 }, color: HEX.dk1, align: "center", valign: "middle" } } })));
  },
  // one target's own row of the draft table, days down the side
  target: (dom, t) => (s) => {
    const x = 11.2, w = W - MX - x, cw = (w - 0.55) / 3;
    const hd = { bold: true, fontSize: 11, color: HEX.accent6, fill: { color: "FFFFFF" }, align: "center", valign: "bottom", margin: 0 };
    const body = [[{ text: "Draft", options: { ...hd, color: HEX.dk1, align: "left" } }, { text: "P", options: { ...hd } }, { text: "C", options: { ...hd } }, { text: "W", options: { ...hd } }]];
    const small = { fontSize: 10, margin: 0 };
    for (const d of dom.days) {
      const c = (dom.table[t.key] || {})[String(d.day)];
      if (!c) continue;
      body.push([
        { text: d.label.split(" ").slice(0, 2).join(" "), options: { bold: true, fontSize: 10, color: HEX.dk1, fill: { color: HEX.lt2 }, align: "left", valign: "middle", margin: [0, 0, 0, 0.06] } },
        statusCell(c.P.cat, r0(c.P.share), c.coarse, c.P.split, small),
        c.C.cu ? { text: "Cu", options: { fill: { color: HEX.accent5 }, color: "FFFFFF", bold: true, align: "center", valign: "middle", ...small } } : statusCell(c.C.cat, r0(c.C.lcc), c.coarse, c.C.split, small),
        statusCell(c.W.cat, r0(c.W.ws), c.coarse, c.W.split, small),
      ]);
    }
    s.addTable(body, { x, y: 1.25, w, colW: [0.55, cw, cw, cw], rowH: [0.42].concat(body.slice(1).map(() => 0.34)), border: border(1.5), objectName: `Draft row for ${t.key}` });
    s.addText("P precipitation share (%), C low cloud (%), W wind (m/s). Lighter cells come from global models.", { x, y: 1.25 + 0.42 + (body.length - 1) * 0.34 + 0.12, w, h: 0.9, fontSize: 10, color: C.accent6, valign: "top", margin: 0, isTextBox: true, objectName: "Draft row key" });
  },
  // current conditions: station reports in each box, then the base airports, in the space beside the maps
  now: (dom) => (s, pos) => {
    const cd = brief.current.domains[dom.key];
    const x = pos.x + pos.w + 0.35, w = W - MX - x;
    const hd = (t, al = "center") => ({ text: t, options: { bold: true, fontSize: 11, color: HEX.accent6, fill: { color: "FFFFFF" }, align: al, valign: "bottom", margin: 0 } });
    const plain = (t) => ({ text: t, options: { fontSize: 11, color: HEX.dk1, fill: { color: HEX.lt2 }, align: "center", valign: "middle", margin: 0 } });
    const body = [[hd("Box", "left"), hd("Lowest category"), hd("Stations"), hd("Lowest ceiling"), hd("Lowest visibility")]];
    for (const t of dom.targets) {
      const v = (cd.targets || {})[t.key];
      const key = { text: t.key, options: { bold: true, fontSize: 12, color: HEX.dk1, fill: { color: HEX.lt2 }, align: "left", valign: "middle", margin: [0, 0, 0, 0.08] } };
      if (!v || !v.n) { body.push([key, { text: "no reporting station", options: { colspan: 4, fontSize: 11, color: HEX.accent6, fill: { color: HEX.lt2 }, align: "center", valign: "middle", margin: 0 } }]); continue; }
      body.push([key, fcCell(v.worst, v.worst), plain(`${v.counts[v.worst]} of ${v.n}`),
        plain(v.lowest_ceiling_ft == null ? "none" : `${Math.round(v.lowest_ceiling_ft).toLocaleString()} ft`), plain(v.min_vis_mi == null ? "–" : `${v.min_vis_mi} mi`)]);
    }
    const cw = (w - 0.62) / 4;
    s.addTable(body, { x, y: 1.25, w, colW: [0.62, cw, cw, cw, cw], rowH: [0.5].concat(body.slice(1).map(() => 0.32)), border: border(1.5), objectName: "Station reports by target" });
    let y = 1.25 + 0.5 + (body.length - 1) * 0.32 + 0.2;
    const lines = [{ text: "Stations counts the reports in the box at the lowest category. Dots on the map: green VFR, blue MVFR, red IFR, magenta LIFR.", options: { color: HEX.accent6, fontSize: 11, breakLine: true } }];
    for (const a of cd.airports || []) {
      lines.push({ text: " ", options: { fontSize: 6, breakLine: true } });
      lines.push({ text: `${a.id} at ${a.time}`, options: { bold: true, breakLine: true } });
      lines.push({ text: a.text, options: { breakLine: true } });
    }
    s.addText(lines, { x, y, w, h: 6.9 - y, fontSize: 13, color: C.text1, valign: "top", margin: 0, isTextBox: true, objectName: "Station notes" });
  },
  // official icing forecast: highest chance in each box, low and high layers
  icingNow: (dom) => (s) => {
    const tg = ((brief.icing.domains[dom.key] || {}).now || {}).targets || {};
    const pick = (rows, a, b) => { const r = (rows || []).slice(a, b).filter((x) => x.prob != null); return r.length ? r.reduce((m, x) => (x.prob > m.prob ? x : m)) : null; };
    const cell = (r) => (r ? iceCell(r.prob, r.prob < 5 ? "none" : `${r0(r.prob)}% ${({ none: "", moderate: "mod." })[r.severity] ?? r.severity}`.trim()) : iceCell(null, "–"));
    let y = sideTable(s, 1.25, "Below 8,000 ft", dom.targets.map((t) => ({ key: t.key, cell: cell(pick(tg[t.key], 0, 2)) })));
    y = sideTable(s, y, "8,000 to 22,000 ft", dom.targets.map((t) => ({ key: t.key, cell: cell(pick(tg[t.key], 2, 4)) })));
    s.addText("Highest chance of icing anywhere in the box, with the worst severity forecast there (mod. is moderate).", { x: 11.2, y, w: W - MX - 11.2, h: 0.9, fontSize: 10, color: C.accent6, valign: "top", margin: 0, isTextBox: true, objectName: "Icing key" });
  },
  // RRFS estimate: share of each box with supercooled water
  icing: (dom, day) => (s) => {
    const tg = (((brief.icing.domains[dom.key] || {}).days || {})[String(day)] || {}).targets || {};
    const pick = (rows, a, b) => { const r = (rows || []).slice(a, b).filter((x) => x.share != null); return r.length ? Math.max(...r.map((x) => x.share)) : null; };
    const cell = (v) => (v == null ? iceCell(null, "–") : iceCell(v, v < 1 ? "none" : `${r0(v)}%`));
    let y = sideTable(s, 1.25, "Below 8,000 ft", dom.targets.map((t) => ({ key: t.key, cell: cell(pick(tg[t.key], 0, 2)) })));
    y = sideTable(s, y, "8,000 to 22,000 ft", dom.targets.map((t) => ({ key: t.key, cell: cell(pick(tg[t.key], 2, 4)) })));
    s.addText("Share of the box with supercooled water of 0.05 g/m³ or more at 1 pm.", { x: 11.2, y, w: W - MX - 11.2, h: 0.9, fontSize: 10, color: C.accent6, valign: "top", margin: 0, isTextBox: true, objectName: "Icing key" });
  },
  refs: (dom, day) => (s) => {
    const cs = cellsFor(dom, day);
    let y = sideTable(s, 1.25, "Precip chance, %", cs.map(({ t, c }) => ({ key: t.key, cell: statusCell(c.P.cat, r0(c.P.refs), false, false) })));
    sideTable(s, y, "Ceiling chance, %", cs.map(({ t, c }) => ({ key: t.key, cell: statusCell(c.C.cat, r0(c.C.refs), false, false) })));
  },
};

// --------------------------------------------------------------------- build
(async () => {
  const mw = brief.domains.midwest, ca = brief.domains.california;
  const F = (dom, id) => dom.figures.find((f) => f.id === id);
  const briefDay = new Date(mw.days[0].date + "T12:00:00Z"); briefDay.setUTCDate(briefDay.getUTCDate() - 1);
  const briefLabel = briefDay.toLocaleDateString("en-US", { weekday: "long", day: "numeric", month: "long", year: "numeric", timeZone: "UTC" });

  // cover
  let s = newSlide("COVER", "Bottom line");
  s.addText("FarmFlux weather briefing", { placeholder: "title" });
  s.addText([{ text: briefLabel, options: { breakLine: true } }, { text: `Midwest and California, from the ${brief.cycle_label.split(" ")[0]} model runs` }], { placeholder: "body" });
  const ml = Object.entries(brief.models).filter(([k, v]) => v && v.cycle && k !== "refs_eas")
    .map(([k, v]) => `${({ rrfs: "RRFS", hrrr: "HRRR", refs: "REFS", hrrrcast: "HRRR-Cast", gfs: "GFS", ifs: "ECMWF IFS", aifs: "ECMWF AIFS", aigfs: "AIGFS" })[k] || k} ${v.cycle.slice(11)} ${v.cycle.slice(8, 10)}/${v.cycle.slice(5, 7)}`).join("   ·   ");
  s.addText([{ text: "Automated draft. Forecaster review required.", options: { bold: true, breakLine: true } }, { text: ml }],
    { x: 0.7, y: 5.3, w: 6.9, h: 1.5, fontSize: 12, color: C.background2, valign: "bottom", margin: 0, isTextBox: true, objectName: "Runs used" });
  const fly = F(mw, "flyable");
  if (fly) {
    const file = path.join(outDir, fly.file);
    const meta = await sharp(file).metadata();
    const pw = Math.round(meta.width * ((12.6 - 0.24) / 3) / 12.6);
    const ph = Math.round(pw / (meta.width / 3 / (meta.height - meta.width * 0.72 / 12.6)) * 1.0);
    const hh = Math.min(meta.height, Math.round(meta.height - meta.width * 0.72 / 12.6));
    const buf = await sharp(file).extract({ left: 0, top: 0, width: pw, height: hh }).png({ palette: true }).toBuffer();
    const h = 5.9, w = h * pw / hh;
    s.addImage({ data: "image/png;base64," + buf.toString("base64"), x: W - 0.7 - w, y: 0.6, w, h, altText: "Day 1 hours that meet the draft flight criteria", objectName: "Cover map" });
    s.addText("Day 1 hours that meet the draft flight criteria", { x: W - 0.7 - w, y: 6.58, w, h: 0.35, fontSize: 12, color: C.background2, align: "left", margin: 0, isTextBox: true, objectName: "Cover map caption" });
  }

  // bottom line
  stoplightSlide("Bottom line", mw);
  if (fly) await figureSlide("Bottom line", fly, { title: "Where and when the draft criteria are met", caption: "" , side: (sl) => {
    sl.addText([
      { text: "Draft criteria", options: { bold: true, breakLine: true } },
      { text: "No precipitation or radar echo", options: { bullet: true, breakLine: true } },
      { text: "No ceiling below 5,000 ft", options: { bullet: true, breakLine: true } },
      { text: "Wind from 2 to 10 m/s in the boundary layer", options: { bullet: true, breakLine: true } },
      { text: " ", options: { breakLine: true } },
      { text: "Darker green means more of the 10:00 to 16:00 window qualifies. Outlines show which limit is in the way.", options: {} },
    ], { x: 11.2, y: 1.25, w: W - MX - 11.2, h: 4.6, fontSize: 12, color: C.text1, valign: "top", margin: 0, paraSpaceAfter: 4, isTextBox: true, objectName: "Criteria" });
  } });

  // big picture: NOAA guidance
  const wpc = brief.external.filter((e) => e.kind === "wpc");
  const spc = brief.external.filter((e) => e.kind === "spc");
  if (wpc.length) {
    s = newSlide("CONTENT", "Big picture");
    s.addText("National picture from the NOAA forecast centers", { placeholder: "title" });
    s.addText("WPC forecast charts and SPC convective outlooks", { placeholder: "source" });
    const n = wpc.length, gap = 0.2, w = (W - 2 * MX - gap * (n - 1)) / n;
    let bottom = 1.3;
    for (let i = 0; i < n; i++) {
      const img = await image(wpc[i].file);
      const pos = fit(img, { x: MX + i * (w + gap), y: 1.3, w, h: 3.2 });
      s.addImage({ data: img.data, ...pos, altText: `WPC national forecast chart ${i + 1}`, objectName: `WPC chart ${i + 1}` });
      bottom = Math.max(bottom, pos.y + pos.h);
    }
    let x = MX;
    for (const e of spc) {
      const img = await image(e.file);
      const pos = fit(img, { x, y: bottom + 0.2, w: 3.6, h: 6.9 - bottom - 0.2 });
      s.addImage({ data: img.data, ...pos, altText: `SPC outlook for day ${e.day}`, objectName: `SPC outlook day ${e.day}` });
      x += pos.w + 0.2;
    }
    s.addText([
      { text: "Read with the model slides", options: { bold: true, breakLine: true } },
      { text: "Top: Weather Prediction Center fronts and weather type, valid dates printed on each chart.", options: { breakLine: true } },
      { text: `Bottom: Storm Prediction Center outlooks for ${spc.map((e) => "Day " + e.day).join(" and ") || "the period"}. Any thunderstorm area over a target raises its P cell to at least marginal.` },
    ], { x: x + 0.1, y: bottom + 0.2, w: W - MX - x - 0.1, h: 6.9 - bottom - 0.2, fontSize: 14, color: C.text1, valign: "top", margin: 0, paraSpaceAfter: 6, isTextBox: true, objectName: "How to read" });
    s.addNotes("Images are NOAA products downloaded when the deck was built. Check their issue times on the charts.");
  }

  // current conditions: present when farmflux.current and farmflux.icing have run
  const cur = brief.current;
  // a box counts as low when at least two stations, and 15% of them, report IFR or LIFR;
  // as marginal when at least two, and 25%, report MVFR or worse. One odd station does not make the title.
  const iceTitle = (dom, lead) => {
    const n = brief.icing.domains[dom.key].now, soon = (new Date(n.valid.replace("Z", ":00Z")) - new Date(cur.at.replace("Z", ":00Z"))) / 36e5 <= 2;
    return `${lead}${soon ? " now" : ""}, ${soon ? n.label.replace(/^\w+ \d+ \w+, /, "") : n.label}`;
  };
  const nowTitle = (dom) => {
    const tg = (cur.domains[dom.key] || {}).targets || {};
    const share = (t, cats, need) => { const v = tg[t.key]; if (!v || !v.n) return false; const k = cats.reduce((a, c) => a + (v.counts[c] || 0), 0); return k >= 2 && k >= need * v.n; };
    const low = dom.targets.filter((t) => share(t, ["IFR", "LIFR"], 0.15));
    const mid = dom.targets.filter((t) => !low.includes(t) && share(t, ["MVFR", "IFR", "LIFR"], 0.25));
    const list = (a) => a.map((t) => t.key).join(", ").replace(/, ([^,]*)$/, " and $1");
    if (low.length) return `Now: low ceilings or visibility in ${list(low)}` + (mid.length ? `, marginal in ${list(mid)}` : "");
    if (mid.length) return `Now: marginal flight conditions in ${list(mid)}`;
    return "Now: VFR at nearly every station in the target boxes";
  };
  if (cur && F(mw, "now")) {
    await figureSlide("Now", F(mw, "now"), { title: nowTitle(mw), side: sides.now(mw), caption: "", figW: 8.2 });
    if (F(mw, "satloop")) await figureSlide("Now", F(mw, "satloop"), { title: F(mw, "satloop").title.replace(/, to .*/, ""), caption: "" });
    if (brief.icing && F(mw, "icing_now")) await figureSlide("Now", F(mw, "icing_now"), { title: iceTitle(mw, "Icing by altitude"), side: sides.icingNow(mw), caption: "" });
  }

  // day sections
  for (const day of [1, 2, 3]) {
    const d = mw.days[day - 1], sec = `Day ${day}`;
    const f = (id) => F(mw, `${id}_d${day}`);
    if (!f("clouds")) continue;
    divider(sec, `Day ${day}, ${d.label}`, d.headline);
    await figureSlide(sec, f("clouds"), { side: sides.clouds(mw, day), title: `Day ${day}: low cloud and precipitation` });
    if (f("ceiling")) await figureSlide(sec, f("ceiling"), { side: sides.ceiling(mw, day), title: `Day ${day}: cloud ceilings` });
    if (f("pbl")) await figureSlide(sec, f("pbl"), { side: sides.pbl(mw, day), title: `Day ${day}: boundary layer height and wind` });
    if (day === 1 && brief.icing && f("icing")) await figureSlide(sec, f("icing"), { side: sides.icing(mw, day), title: `Day ${day} at 1 pm: possible icing by altitude`, caption: "" });
    if (day === 1 && F(mw, "compare_d1")) await figureSlide(sec, F(mw, "compare_d1"), { title: "Day 1 at 1 pm: do the models agree?" });
    if (f("refs")) await figureSlide(sec, f("refs"), { side: sides.refs(mw, day), title: `Day ${day}: precipitation and low-ceiling chances` });
  }

  // winds and soil
  if (F(mw, "steady")) await figureSlide("Winds and soil", F(mw, "steady"), { title: "Steady flow or a wind shift in the window?", caption: "", side: (sl) => {
    const rows = (day) => cellsFor(mw, day).map(({ t, c }) => ({ key: t.key, cell: statusCell(c.W.cat, `${r0(c.W.turn)}°`, false, false) }));
    let y = 1.25;
    for (const day of [1, 2]) y = sideTable(sl, y, `Day ${day} turning`, rows(day));
  } });
  if (F(mw, "soil")) await figureSlide("Winds and soil", F(mw, "soil"), { title: "Soil state and precipitation on the way", caption: "Soil fields are from RRFS at 5 cm. Observed soil moisture (SMAP, SCAN, USCRN) is planned as a cross-check." });

  // targets
  const p1 = mw.targets.filter((t) => t.priority === 1);
  for (const t of p1) { const f = F(mw, `meteogram_${t.key}`); if (f) await figureSlide("Targets", f, { title: `${t.name}: hour by hour to Day 3`, caption: "", side: sides.target(mw, t) }); }

  // extended
  if (brief.extended) {
    await figureSlide("Days 4 to 6", { ...brief.extended, id: "extended" }, { title: "Days 4 to 6: physics and AI models compared", caption: "" });
  }

  // California
  if (ca) {
    divider("California", "California", ca.days[0].headline);
    stoplightSlide("California", ca);
    if (cur && F(ca, "now")) await figureSlide("California", F(ca, "now"), { title: nowTitle(ca).replace("Now:", "California now:"), side: sides.now(ca), caption: "", figW: 8.2 });
    if (F(ca, "flyable")) await figureSlide("California", F(ca, "flyable"), { title: "California: hours that meet the draft criteria", caption: "Calm air in the valleys fails the 2 m/s wind minimum on most of these days. That threshold deserves a second look for California." });
    if (F(ca, "clouds_d1")) await figureSlide("California", F(ca, "clouds_d1"), { side: sides.clouds(ca, 1), title: "California Day 1: low cloud and precipitation", caption: "" });
    if (F(ca, "pbl_d1")) await figureSlide("California", F(ca, "pbl_d1"), { side: sides.pbl(ca, 1), title: "California Day 1: boundary layer and wind", caption: "" });
  }

  // method
  s = newSlide("CONTENT", "Method");
  s.addText("How the draft table is made", { placeholder: "title" });
  s.addText("Thresholds are starting proposals", { placeholder: "source" });
  const th = brief.thresholds;
  const mrows = [
    [{ text: "Column", options: { bold: true, fill: { color: HEX.lt2 } } }, { text: "Measured over each target box in the flight window", options: { bold: true, fill: { color: HEX.lt2 } } }, { text: "Favorable", options: { bold: true, fill: { color: HEX.accent2 }, color: "FFFFFF" } }, { text: "Marginal", options: { bold: true, fill: { color: HEX.accent3 } } }, { text: "Unfavorable", options: { bold: true, fill: { color: HEX.accent4 }, color: "FFFFFF" } }],
    ["P", `Share of the box with precipitation of ${th.wet_mm} mm or more, or radar echo of ${th.refl_dbz} dBZ or more`, `under ${th.p_green_max}%`, `${th.p_green_max} to ${th.p_red_min}%, or any SPC thunderstorm area`, `${th.p_red_min}% or more, or SPC slight risk and above`],
    ["C", "Low cloud cover and ceiling height above ground", `low cloud under ${th.c_green_lowcloud}%, or ceilings below ${th.ceil_mid_ft.toLocaleString()} ft over less than ${th.c_green_share}%`, "in between", `ceilings below ${th.ceil_low_ft.toLocaleString()} ft over ${th.c_red_share}% or more`],
    ["W", "Boundary-layer mean wind and its change in direction", `${th.w_min_green} to ${th.w_max_green} m/s, turning ${th.turn_green}° or less`, `${th.w_min_yellow} to ${th.w_min_green} or ${th.w_max_green} to ${th.w_max_yellow} m/s, or turning up to ${th.turn_yellow}°`, `outside that range, turning over ${th.turn_yellow}°, or gusts of ${th.gust_red} m/s`],
    ["T", "Afternoon maximum 2 m temperature", { text: "A number only, so the team knows if it is hot or cold. No judgement.", options: { colspan: 3, color: HEX.accent6 } }],
    ["S", "Soil temperature and water near 5 cm, and precipitation before the window", `thawing (at or below ${th.s_frozen_c} °C in the ${th.s_thaw_lookback_h} h before, above ${th.s_thaw_c} °C in the window), or unfrozen with soil water of ${th.s_dry} or more`, `dry: soil water under ${th.s_dry}`, `frozen: at or below ${th.s_thaw_c} °C through the window`],
  ];
  s.addTable(mrows, { x: MX, y: 1.3, w: W - 2 * MX, colW: [1.05, 3.95, 2.45, 2.45, 2.433], fontSize: 12, color: HEX.dk1, valign: "middle", border: { type: "solid", pt: 1, color: "D9DEE5" }, objectName: "Draft thresholds" });
  s.addText("These limits are a first draft to tune with the flight scientists. The day's headline counts P, C and W. S is shown beside them and does not change the headline yet.",
    { x: MX, y: 4.9, w: W - 2 * MX, h: 0.8, fontSize: 14, color: C.accent6, valign: "top", margin: 0, isTextBox: true, objectName: "Threshold note" });

  s = newSlide("CONTENT", "Method");
  s.addText("Where each part of the briefing comes from", { placeholder: "title" });
  s.addText("Sources and known limits", { placeholder: "source" });
  const colw = (W - 2 * MX - 0.5) / 2;
  const card = (x, head, items) => {
    s.addShape(pres.ShapeType.roundRect, { x, y: 1.3, w: colw, h: 4.9, fill: { color: HEX.lt2 }, line: { color: HEX.lt2, width: 0 }, rectRadius: 0.08, objectName: `Card ${head}` });
    s.addText([{ text: head, options: { bold: true, fontSize: 18, breakLine: true } }].concat(items.map((t, i) => ({ text: t, options: { bullet: true, breakLine: i < items.length - 1 } }))),
      { x: x + 0.3, y: 1.5, w: colw - 0.6, h: 4.5, fontSize: 14, color: C.text1, valign: "top", margin: 0, paraSpaceAfter: 6, isTextBox: true, objectName: `Notes ${head}` });
  };
  card(MX, "Forecast table and maps", [
    "Day 1 uses HRRR and RRFS together, with REFS ensemble probabilities. Days 2 and 3 use RRFS, with REFS through 60 hours.",
    "Days 4 and 5 use the vote of GFS, ECMWF IFS, ECMWF AIFS and AIGFS at 0.25 degrees, drawn lighter.",
    "Precipitation is the model total of rain, snow, sleet and freezing rain as liquid equivalent. The table does not yet tell them apart.",
    "Target boxes are placeholders until the Midwest flight plans arrive.",
    "The fair-weather cumulus flag is a first guess: low cloud between 8 and 55 percent with bases near the boundary-layer top and no precipitation.",
  ]);
  card(MX + colw + 0.5, "Current conditions and icing", [
    "Station flight categories are worked out from METAR ceiling and visibility, taken from the Iowa Environmental Mesonet. Reports older than 80 minutes are left out.",
    "Satellite images are GOES-19 (Midwest) and GOES-18 (California) from NOAA on AWS: true colour by day, infrared at night.",
    "Flight-day icing is NOAA's operational in-flight icing forecast: every 500 ft, a new run each hour, out to 18 hours.",
    "Icing on Days 1 to 3 is an estimate made here from RRFS cloud water below freezing. It shows where icing is possible and is not an official icing forecast.",
    "The Now slides are a snapshot from the time printed on them.",
  ]);

  // backup
  divider("Backup", "Backup", "Numbers behind the table, remaining targets and extra maps");
  for (const d of mw.days.slice(0, 3)) numbersSlide("Backup", mw, d);
  if (brief.icing) for (const day of [2, 3]) { const f = F(mw, `icing_d${day}`); if (f) await figureSlide("Backup", f, { side: sides.icing(mw, day), title: `Day ${day} at 1 pm: possible icing by altitude`, caption: "" }); }
  if (cur && ca) {
    if (F(ca, "satloop")) await figureSlide("Backup", F(ca, "satloop"), { title: "California: " + F(ca, "satloop").title.replace(/, to .*/, "").replace(/^S/, "s"), caption: "" });
    if (brief.icing && F(ca, "icing_now")) await figureSlide("Backup", F(ca, "icing_now"), { title: iceTitle(ca, "California icing by altitude"), side: sides.icingNow(ca), caption: "" });
  }
  for (const t of mw.targets.filter((t) => t.priority !== 1)) { const f = F(mw, `meteogram_${t.key}`); if (f) await figureSlide("Backup", f, { title: `${t.name}: hour by hour to Day 3`, caption: "", side: sides.target(mw, t) }); }
  for (const t of (ca ? ca.targets : [])) { const f = F(ca, `meteogram_${t.key}`); if (f) await figureSlide("Backup", f, { title: `${t.name}: hour by hour to Day 3`, caption: "", side: sides.target(ca, t) }); }

  await pres.writeFile({ fileName: deckPath });
  await applyTheme(deckPath, THEME);
  console.log("wrote", deckPath, (fs.statSync(deckPath).size / 1e6).toFixed(1), "MB");
})().catch((e) => { console.error(e); process.exit(1); });
