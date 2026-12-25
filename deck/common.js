// Shared by the weather and chemistry decks: the theme, the slide layouts, and the helpers
// that place a figure with a small table beside it.
const fs = require("fs");
const path = require("path");
const pptxgen = require("pptxgenjs");
const sharp = require("sharp");
const { applyTheme } = require("./theme.js");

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
const W = 13.333, H = 7.5, MX = 0.5;
const border = (pt) => ({ type: "solid", pt, color: "FFFFFF" });
// Day frames, for tables whose columns are grouped by day: a narrow empty column in front of each
// day, and a dark line around the day's own columns, so it is plain which cells belong to which day.
const FRAME = { type: "solid", pt: 1.75, color: HEX.accent6 };
const GAP_W = 0.13;                                   // width of the empty column, inches
// Borders [top, right, bottom, left] of a cell in a day's group. i is its column in the group of n;
// top and bottom say whether the cell lies on the frame's upper or lower edge.
const dayBorder = (i, n, { top = false, bottom = false, inner = 1.5 } = {}) =>
  [top ? { ...FRAME } : border(inner), i === n - 1 ? { ...FRAME } : border(inner), bottom ? { ...FRAME } : border(inner), i === 0 ? { ...FRAME } : border(inner)];
// The empty cell in front of a day. Its sides repeat the frame lines of the days next to it, because
// two cells share each line. afterDay: there is a day on its left as well.
const gapCell = (afterDay) => ({ text: "", options: { fill: { color: "FFFFFF" }, margin: 0, border: [{ type: "none" }, { ...FRAME }, { type: "none" }, afterDay ? { ...FRAME } : { type: "none" }] } });
function fit(img, box) {
  const a = img.w / img.h;
  let w = box.w, h = w / a;
  if (h > box.h) { h = box.h; w = h * a; }
  return { x: box.x, y: box.y, w, h };
}

// One deck: makeDeck({ outDir, title, footer }) returns the presentation and its helpers.
function makeDeck({ outDir, title, footer }) {
  const pres = new pptxgen();
  pres.layout = "LAYOUT_WIDE";                      // 13.33 x 7.5 in
  pres.theme = { headFontFace: THEME.headFontFace, bodyFontFace: THEME.bodyFontFace };
  pres.title = title;
  pres.author = "FarmFlux forecast pipeline";
  const C = pres.SchemeColor;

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

  const imgCache = {};
  // a picture from outside (a NOAA chart) may be unreadable: null then, so the slide can leave it out
  async function outsideImage(rel) {
    try { return await image(rel); } catch (e) { console.warn(`deck: ${rel} could not be read (${String(e.message).split("\n")[0]}), left out`); return null; }
  }
  async function image(rel) {
    if (!imgCache[rel]) {
      const file = path.join(outDir, rel);
      const meta = await sharp(file).metadata();
      const buf = await sharp(file).png({ palette: true, colours: 256, effort: 7 }).toBuffer();
      imgCache[rel] = { data: "image/png;base64," + buf.toString("base64"), w: meta.width, h: meta.height };
    }
    return imgCache[rel];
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
    slide.addTable(body, { x, y, w, colW: [0.62, w - 0.62], rowH: [0.42].concat(rows.map(() => 0.3)), fontSize: 12, border: border(1.5), objectName: `Flight areas: ${title}` });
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

  async function write(deckPath) {
    await pres.writeFile({ fileName: deckPath });
    await applyTheme(deckPath, THEME);
    console.log("wrote", deckPath, (fs.statSync(deckPath).size / 1e6).toFixed(1), "MB");
  }
  return { pres, C, image, outsideImage, newSlide, divider, sideTable, figureSlide, write };
}

module.exports = { makeDeck, THEME, HEX, W, H, MX, fit, border, FRAME, GAP_W, dayBorder, gapCell };
