// Builds slides/final-presentation.pptx. Run:
//   NODE_PATH=<dir with pptxgenjs>/node_modules node build_deck.js <path to apply_theme.js>
const fs = require("fs");
const path = require("path");
const pptxgen = require("pptxgenjs");
const { applyTheme } = require(process.argv[2]);

const HERE = __dirname;
const OUT = path.join(HERE, "final-presentation.pptx");

const THEME = {
  name: "Erosion Study",
  headFontFace: "Cambria",
  bodyFontFace: "Calibri",
  colors: {
    dk1: "1B1F23", lt1: "FFFFFF", dk2: "1D2B3A", lt2: "F1F3F5",
    accent1: "A3214F", // Functional (rose)
    accent2: "2B6F9E", // Anti-slop (steel blue)
    accent3: "4A4F57", // Baseline (graphite)
    accent4: "D9A441", // highlight (gold)
    accent5: "6B7280", // muted text
    accent6: "F6E3EA", // rose tint
    hlink: "2B6F9E", folHlink: "6B7280",
  },
};
const H = THEME.colors;

// ---------- data ----------
function readCsv(p) {
  const [head, ...rows] = fs.readFileSync(p, "utf8").trim().split("\n").map((l) => l.split(","));
  return rows.map((r) => Object.fromEntries(head.map((h, i) => [h, r[i]])));
}
const rows = readCsv(path.join(HERE, "..", "slopbench", "summary_per_checkpoint.csv"));
function series(problem, group, key, scale = 1, digits = 2) {
  const n = problem === "forge" ? 8 : 4;
  const out = [];
  for (let ck = 1; ck <= n; ck++) {
    const v = rows.filter((r) => r.problem === problem && r.group === group && +r.checkpoint === ck).map((r) => +r[key]);
    out.push(+((v.reduce((a, b) => a + b, 0) / v.length) * scale).toFixed(digits));
  }
  return out;
}
const GROUPS = [["baseline", "Baseline"], ["antislop", "Anti-slop"], ["fp", "Functional"]];
const CK8 = ["1", "2", "3", "4", "5", "6", "7", "8"];
const lineData = (key, scale, digits) => GROUPS.map(([g, name]) => ({ name, labels: CK8, values: series("forge", g, key, scale, digits) }));

// ---------- deck ----------
const pres = new pptxgen();
pres.layout = "LAYOUT_WIDE"; // 13.33 x 7.5 in
pres.title = "Functional Design Principles Stop Structural Erosion in Agent-Written Code";
pres.author = "Yunheng Zou and Yuchi Zhao";
pres.theme = { headFontFace: THEME.headFontFace, bodyFontFace: THEME.bodyFontFace };
const C = pres.SchemeColor;
const W = 13.33;
const FOOT = "Functional principles and structural erosion  |  CSC2126, Fall 2026";

pres.defineSlideMaster({
  title: "TITLE_DARK",
  background: { color: C.text2 },
  objects: [
    { placeholder: { options: { name: "title", type: "title", x: 0.8, y: 2.0, w: 11.7, h: 2.2, fontSize: 40, bold: true, color: C.background1, align: "left", valign: "top" }, text: "" } },
    { placeholder: { options: { name: "body", type: "body", x: 0.8, y: 4.5, w: 11.7, h: 1.6, fontSize: 20, color: C.background2, align: "left", valign: "top" }, text: "" } },
  ],
});
pres.defineSlideMaster({
  title: "SECTION",
  background: { color: C.text2 },
  objects: [
    { placeholder: { options: { name: "title", type: "title", x: 0.8, y: 3.0, w: 11.7, h: 1.2, fontSize: 40, bold: true, color: C.background1, align: "left", valign: "top" }, text: "" } },
    { placeholder: { options: { name: "body", type: "body", x: 0.8, y: 4.3, w: 11.7, h: 1.2, fontSize: 20, color: C.background2, align: "left", valign: "top" }, text: "" } },
  ],
});
pres.defineSlideMaster({
  title: "CONTENT",
  background: { color: C.background1 },
  margin: [0.5, 0.6, 0.7, 0.6],
  objects: [
    { placeholder: { options: { name: "title", type: "title", x: 0.6, y: 0.35, w: 12.1, h: 1.0, fontSize: 30, bold: true, color: C.text2, align: "left", valign: "middle" }, text: "" } },
    { text: { text: FOOT, options: { x: 0.6, y: 7.0, w: 9, h: 0.3, fontSize: 10, color: C.accent5, margin: 0 } } },
  ],
  slideNumber: { x: 12.1, y: 7.0, w: 0.63, h: 0.3, fontSize: 10, color: C.accent5, align: "right" },
});

let section = "";
const startSection = (title) => { section = title; pres.addSection({ title }); };
function content(title, notes) {
  const s = pres.addSlide({ masterName: "CONTENT", sectionTitle: section });
  s.addText(title, { placeholder: "title" });
  if (notes) s.addNotes(notes);
  return s;
}
function divider(num, title, sub, notes) {
  const s = pres.addSlide({ masterName: "SECTION", sectionTitle: section });
  s.addText(num, { x: 0.8, y: 1.6, w: 3, h: 1.2, fontSize: 66, bold: true, color: C.accent4, margin: 0, isTextBox: true, objectName: "Section number" });
  s.addText(title, { placeholder: "title" });
  s.addText(sub, { placeholder: "body" });
  if (notes) s.addNotes(notes);
  return s;
}
// helpers (fresh option objects every call)
const T = (s, text, o) => s.addText(text, Object.assign({ isTextBox: true, margin: 0, fontSize: 16, color: C.text1, valign: "top" }, o));
const card = (s, x, y, w, h, fill, name) => s.addShape(pres.ShapeType.roundRect, { x, y, w, h, rectRadius: 0.08, fill: { color: fill || C.background2 }, line: { color: fill || C.background2, width: 0 }, objectName: name || "Card" });
const bullets = (items, size) => items.map((t, i) => ({ text: t, options: { bullet: true, breakLine: i < items.length - 1, fontSize: size || 16, paraSpaceAfter: 8 } }));
function chip(s, x, y, label, color, w) {
  s.addShape(pres.ShapeType.roundRect, { x, y, w: w || 1.55, h: 0.36, rectRadius: 0.18, fill: { color }, line: { color, width: 0 }, objectName: "Chip " + label });
  T(s, label, { x, y, w: w || 1.55, h: 0.36, fontSize: 12, bold: true, color: C.background1, align: "center", valign: "middle" });
}
function stat(s, x, y, w, big, label, color) {
  card(s, x, y, w, 1.75, C.background2, "Stat card");
  T(s, big, { x: x + 0.2, y: y + 0.15, w: w - 0.4, h: 0.9, fontSize: 40, bold: true, color: color || C.accent1, fontFace: THEME.headFontFace });
  T(s, label, { x: x + 0.2, y: y + 1.05, w: w - 0.4, h: 0.6, fontSize: 13, color: C.accent5 });
}
const CHART_COLORS = [H.accent3, H.accent2, H.accent1];
function lineChart(s, data, o) {
  s.addChart(pres.charts.LINE, data, Object.assign({
    chartColors: CHART_COLORS, lineSize: 2.5, lineDataSymbolSize: 7,
    showLegend: true, legendPos: "b", legendFontSize: 12, legendFontFace: "+mn-lt", legendColor: H.accent3,
    catAxisLabelFontSize: 12, valAxisLabelFontSize: 12, catAxisLabelFontFace: "+mn-lt", valAxisLabelFontFace: "+mn-lt",
    catAxisLabelColor: H.accent3, valAxisLabelColor: H.accent3,
    showCatAxisTitle: true, catAxisTitle: "Checkpoint", catAxisTitleFontSize: 12, catAxisTitleColor: H.accent3, catAxisTitleFontFace: "+mn-lt",
    showValAxisTitle: true, valAxisTitleFontSize: 12, valAxisTitleColor: H.accent3, valAxisTitleFontFace: "+mn-lt",
    valGridLine: { color: "E3E6EA", size: 0.75 }, catGridLine: { style: "none" },
  }, o));
}
function barChart(s, data, o) {
  s.addChart(pres.charts.BAR, data, Object.assign({
    barDir: "col", barGapWidthPct: 60, chartColors: CHART_COLORS,
    showLegend: true, legendPos: "b", legendFontSize: 12, legendFontFace: "+mn-lt", legendColor: H.accent3,
    showValue: true, dataLabelPosition: "outEnd", dataLabelFontSize: 11, dataLabelColor: H.accent3, dataLabelFontFace: "+mn-lt",
    catAxisLabelFontSize: 12, valAxisLabelFontSize: 12, catAxisLabelFontFace: "+mn-lt", valAxisLabelFontFace: "+mn-lt",
    catAxisLabelColor: H.accent3, valAxisLabelColor: H.accent3,
    valGridLine: { color: "E3E6EA", size: 0.75 }, catGridLine: { style: "none" },
  }, o));
}

// ================= 1. Title =================
startSection("Opening");
{
  const s = pres.addSlide({ masterName: "TITLE_DARK", sectionTitle: section });
  T(s, "CSC2126 ADVANCED FUNCTIONAL PROGRAMMING  |  FINAL PROJECT", { x: 0.8, y: 1.2, w: 11.7, h: 0.4, fontSize: 14, bold: true, color: C.accent4, charSpacing: 2 });
  s.addText("Functional Design Principles Stop Structural Erosion in Agent-Written Code", { placeholder: "title" });
  s.addText("Yunheng Zou and Yuchi Zhao\nUniversity of Toronto, Fall 2026", { placeholder: "body" });
  s.addNotes("Thirty-minute talk. The one-line claim: when a coding agent is asked to follow six functional design principles, the code it writes over many requests keeps its complexity spread out, at the same correctness. We test this on a public benchmark, SlopCodeBench.");
}

// ================= 2. Talk in one slide =================
{
  const s = content("The talk in one slide", "Give the answer first. Three numbers carry the result: erosion at the last checkpoint, tests passed, and how many functional programs kept a single owner for a cross-cutting rule. Then say what it cost: twice the code.");
  T(s, "We gave a coding agent six functional design principles and watched its programs grow over many requests.", { x: 0.6, y: 1.5, w: 12.1, h: 0.8, fontSize: 20, color: C.text2 });
  stat(s, 0.6, 2.6, 3.85, "0.57 to 0.22", "Structural erosion at the last checkpoint, Baseline to Functional");
  stat(s, 4.74, 2.6, 3.85, "89% to 90%", "Hidden tests passed: correctness did not move");
  stat(s, 8.88, 2.6, 3.85, "5 of 5", "Functional programs with one owner for a rule on every command (Baseline: 1 of 5)");
  card(s, 0.6, 4.75, 12.13, 1.6, C.accent6, "Cost card");
  T(s, "What it cost", { x: 0.9, y: 4.9, w: 4, h: 0.4, fontSize: 16, bold: true, color: C.accent1 });
  T(s, bullets(["The functional programs were twice as long (1749 lines against 894).", "The benchmark's verbosity score went up, because its rules count dataclasses as waste."], 16), { x: 0.9, y: 5.35, w: 11.5, h: 1.15 });
}

// ================= 3-4. Motivation =================
startSection("Motivation");
{
  const s = content("This started with one of our own repositories", "MAPPA is a research library for atom-to-atom matching. It was built almost entirely by delegating requests to coding agents. The animation is the library's own demo: it grows a matching between reactant and product atoms. The point for this talk is the workflow, not the chemistry.");
  s.addImage({ path: path.join(HERE, "media", "mappa-demo.gif"), x: 0.6, y: 1.55, w: 6.9, h: 4.31, objectName: "MAPPA demo animation", altText: "Animation of MAPPA growing an atom matching between a reactant and a product" });
  T(s, "MAPPA: atom-to-atom matching for chemical reactions", { x: 7.9, y: 1.55, w: 4.83, h: 0.8, fontSize: 18, bold: true, color: C.text2 });
  T(s, bullets([
    "A Python library with native extensions, built over seven months.",
    "1,125 commits. Most features were requested from a coding agent one at a time.",
    "Each request worked. Tests passed. We read the results and moved on.",
    "Nobody asked the agent to keep the design in shape.",
  ], 15), { x: 7.9, y: 2.45, w: 4.83, h: 3.4 });
  T(s, "Animation: MAPPA's search growing one fragment of a matching.", { x: 0.6, y: 5.95, w: 6.9, h: 0.3, fontSize: 11, color: C.accent5 });
}
{
  const s = content("The code grew to 70,000 lines before we cut it by hand", "Play the video: it replays the repository's file tree commit by commit. The chart is the Python line count on the main branch by week. It climbs to seventy thousand lines in September. In late October we removed forty thousand lines by hand in one week: competing pipelines, superseded commands, dead scripts. One week later thirteen thousand lines had grown back. That is the experience this project tries to explain and prevent.");
  s.addMedia({ type: "video", path: path.join(HERE, "media", "mappa-repository.mp4"), cover: "image/png;base64," + fs.readFileSync(path.join(HERE, "media", "mappa-repository-cover.png")).toString("base64"), x: 0.6, y: 1.55, w: 5.9, h: 3.56, objectName: "Repository evolution video" });
  T(s, "Video: the MAPPA file tree, replayed commit by commit.", { x: 0.6, y: 5.2, w: 5.9, h: 0.3, fontSize: 11, color: C.accent5 });
  const wk = ["5", "", "", "6", "", "", "8", "9", "", "10", "", "", "", "11", "", "", ""];
  const loc = [4.8, 8.4, 9.2, 11.0, 13.2, 13.3, 17.2, 69.9, 69.9, 69.9, 70.1, 68.7, 29.9, 42.6, 44.0, 42.3, 42.4];
  lineChart(s, [{ name: "Python lines on main (thousands)", labels: wk, values: loc }], {
    x: 6.8, y: 1.45, w: 5.93, h: 3.75, chartColors: [H.accent1], showLegend: false, lineDataSymbolSize: 5,
    catAxisTitle: "Month of 2026 (weekly points)", valAxisTitle: "Python lines (thousands)", valAxisMinVal: 0, valAxisMaxVal: 80, valAxisMajorUnit: 20,
  });
  card(s, 0.6, 5.65, 3.85, 1.15, C.background2); card(s, 4.74, 5.65, 3.85, 1.15, C.background2); card(s, 8.88, 5.65, 3.85, 1.15, C.accent6);
  T(s, [{ text: "70,000 lines", options: { bold: true, color: C.accent1, fontSize: 18, breakLine: true } }, { text: "of Python by October", options: { fontSize: 13, color: C.accent5 } }], { x: 0.8, y: 5.78, w: 3.5, h: 0.9 });
  T(s, [{ text: "40,000 lines removed", options: { bold: true, color: C.accent1, fontSize: 18, breakLine: true } }, { text: "by hand, in one week", options: { fontSize: 13, color: C.accent5 } }], { x: 4.94, y: 5.78, w: 3.5, h: 0.9 });
  T(s, [{ text: "13,000 lines back", options: { bold: true, color: C.accent1, fontSize: 18, breakLine: true } }, { text: "one week after the cleanup", options: { fontSize: 13, color: C.accent5 } }], { x: 9.08, y: 5.78, w: 3.5, h: 0.9 });
}

// ================= 5-8. Background =================
startSection("Background");
divider("01", "Background", "SlopCodeBench, its two metrics, and what functional programming says about growth", "Two pieces of background: the benchmark that measures this decay, and the functional design ideas we test against it.");
{
  const s = content("SlopCodeBench makes an agent extend its own code", "SlopCodeBench is from Orlanski and colleagues, 2026. Each problem is a command-line or web program described only by its behaviour, split into checkpoints. At each checkpoint the agent gets the new text and its old directory, nothing else. Hidden tests run from outside. Earlier tests run again as regression tests.");
  const steps = [
    ["1", "Checkpoint text", "The agent receives the next requirement and the directory it left last time."],
    ["2", "Agent edits", "A fresh container. No earlier conversation. No tests."],
    ["3", "Hidden tests", "Run from outside through the command line. Earlier tests run again."],
    ["4", "Metrics", "Correctness, erosion and verbosity are recorded for this checkpoint."],
  ];
  steps.forEach(([n, h, d], i) => {
    const x = 0.6 + i * 3.1;
    card(s, x, 1.6, 2.75, 2.5, C.background2, "Step " + n);
    s.addShape(pres.ShapeType.ellipse, { x: x + 0.2, y: 1.8, w: 0.55, h: 0.55, fill: { color: C.accent1 }, line: { color: C.accent1, width: 0 }, objectName: "Step dot " + n });
    T(s, n, { x: x + 0.2, y: 1.8, w: 0.55, h: 0.55, fontSize: 16, bold: true, color: C.background1, align: "center", valign: "middle" });
    T(s, h, { x: x + 0.9, y: 1.83, w: 1.75, h: 0.5, fontSize: 17, bold: true, color: C.text2, valign: "middle" });
    T(s, d, { x: x + 0.2, y: 2.55, w: 2.35, h: 1.45, fontSize: 14 });
    if (i < 3) s.addShape(pres.ShapeType.line, { x: x + 2.78, y: 2.85, w: 0.29, h: 0, line: { color: C.accent5, width: 1.75, endArrowType: "triangle" }, objectName: "Arrow " + n });
  });
  T(s, "The loop repeats for every checkpoint of the problem.", { x: 0.6, y: 4.25, w: 12.1, h: 0.35, fontSize: 13, italic: true, color: C.accent5 });
  stat(s, 0.6, 4.85, 3.85, "36", "problems, each described only by observable behaviour");
  stat(s, 4.74, 4.85, 3.85, "196", "checkpoints in total, three to eight per problem");
  stat(s, 8.88, 4.85, 3.85, "Any language", "tests are black-box; the published runs use Python");
}
{
  const s = content("Its two metrics look at the shape of the code", "Erosion: every function gets a complexity mass, its cyclomatic complexity times the square root of its length. Erosion is the share of that mass sitting in functions with complexity above ten. Verbosity: the share of lines flagged by 137 pattern rules or belonging to a duplicated block. Both are syntactic. Neither asks whether one business rule is implemented twice.");
  card(s, 0.6, 1.55, 5.9, 4.6, C.background2, "Erosion card");
  chip(s, 0.85, 1.8, "EROSION", C.accent1);
  T(s, "How much complexity sits in big functions", { x: 0.85, y: 2.3, w: 5.4, h: 0.45, fontSize: 18, bold: true, color: C.text2 });
  T(s, "mass(f) = CC(f) × √SLOC(f)", { x: 0.85, y: 2.9, w: 5.4, h: 0.45, fontSize: 18, fontFace: "Courier New", color: C.text1 });
  T(s, "erosion = mass of functions with CC > 10\n          ÷ mass of all functions", { x: 0.85, y: 3.4, w: 5.4, h: 0.8, fontSize: 15, fontFace: "Courier New", color: C.text1 });
  T(s, bullets(["CC is McCabe's cyclomatic complexity: one plus the number of branches.", "0 means no function is complex. 1 means all complexity is in complex functions."], 14), { x: 0.85, y: 4.4, w: 5.4, h: 1.6 });
  card(s, 6.83, 1.55, 5.9, 4.6, C.background2, "Verbosity card");
  chip(s, 7.08, 1.8, "VERBOSITY", C.accent2);
  T(s, "How much of the code looks like padding", { x: 7.08, y: 2.3, w: 5.4, h: 0.45, fontSize: 18, bold: true, color: C.text2 });
  T(s, "verbosity = flagged or cloned lines\n            ÷ all lines", { x: 7.08, y: 2.9, w: 5.4, h: 0.8, fontSize: 15, fontFace: "Courier New", color: C.text1 });
  T(s, bullets(["137 syntactic rules for habits such as needless guards, trivial wrappers and single-use variables.", "Plus lines that belong to a structurally duplicated block."], 14), { x: 7.08, y: 4.0, w: 5.4, h: 2.0 });
  T(s, "Both metrics read syntax. Neither can see one rule implemented in two places.", { x: 0.6, y: 6.35, w: 12.1, h: 0.4, fontSize: 15, bold: true, color: C.accent1 });
}
{
  const s = content("The benchmark found decay that prompts did not stop", "Three results from the paper set up our question. Erosion rose in 77 percent of trajectories and verbosity in 75.5 percent. No agent solved any problem end to end; the best strict solve rate was 14.8 percent. And two quality prompts, anti-slop and plan-first, lowered the starting level of both metrics, cost 2.4 and 3.6 points of solve rate on average, and had little effect on the degradation that followed. So the open question: is there an instruction that changes the course, not only the starting point?");
  stat(s, 0.6, 1.6, 3.85, "77%", "of trajectories: structural erosion rose from first to last checkpoint");
  stat(s, 4.74, 1.6, 3.85, "14.8%", "best share of checkpoints solved strictly; no agent finished a problem end to end", C.accent3);
  stat(s, 8.88, 1.6, 3.85, "-2.4 / -3.6", "points of solve rate lost, on average, under the two quality prompts", C.accent2);
  card(s, 0.6, 3.7, 12.13, 1.5, C.background2, "Finding card");
  T(s, "What the authors concluded about prompts", { x: 0.9, y: 3.85, w: 11.5, h: 0.4, fontSize: 16, bold: true, color: C.text2 });
  T(s, "Quality prompts improve the starting quality and have little effect on the degradation that follows. They trade capability for a better first checkpoint.", { x: 0.9, y: 4.3, w: 11.5, h: 0.8, fontSize: 16 });
  card(s, 0.6, 5.45, 12.13, 1.25, C.accent6, "Question card");
  T(s, "Our question", { x: 0.9, y: 5.58, w: 3, h: 0.4, fontSize: 16, bold: true, color: C.accent1 });
  T(s, "Is there an instruction that changes the course of the decay, and not only its starting point?", { x: 0.9, y: 6.0, w: 11.5, h: 0.6, fontSize: 18, color: C.text2 });
  T(s, "Source: Orlanski et al., SlopCodeBench, arXiv:2603.24755 (2026).", { x: 0.6, y: 6.72, w: 9, h: 0.25, fontSize: 10, color: C.accent5 });
}
{
  const s = content("Functional programming already has rules for growing code", "These six principles are standard in functional programming. Hughes: programs should grow by composing small parts. Parnas: hide each design decision in one place. Bernhardt: functional core, imperative shell. King: parse, don't validate. Minsky: make illegal states unrepresentable. Each one leaves a trace we can count in Python source, which matters for the method.");
  const P = [
    ["1", "Pure core, effectful shell", "Parsing arguments, files, the clock and printing stay at the edge. The rest is functions from values to values."],
    ["2", "Immutable data", "Functions do not change their arguments or shared state. They return new values."],
    ["3", "Parse, don't validate", "Raw input is converted once into typed domain values. Later functions accept only those types."],
    ["4", "Illegal states unrepresentable", "Alternatives are distinct types, not flags and optional fields."],
    ["5", "Errors are values", "The core returns explicit error results. Only the shell picks exit codes and messages."],
    ["6", "Build by composition", "New behaviour composes small functions and passes functions as arguments, in place of new branches."],
  ];
  P.forEach(([n, h, d], i) => {
    const x = 0.6 + (i % 3) * 4.14, y = 1.55 + Math.floor(i / 3) * 2.55;
    card(s, x, y, 3.85, 2.3, C.background2, "Principle " + n);
    s.addShape(pres.ShapeType.ellipse, { x: x + 0.2, y: y + 0.2, w: 0.5, h: 0.5, fill: { color: C.accent1 }, line: { color: C.accent1, width: 0 }, objectName: "Principle dot " + n });
    T(s, n, { x: x + 0.2, y: y + 0.2, w: 0.5, h: 0.5, fontSize: 15, bold: true, color: C.background1, align: "center", valign: "middle" });
    T(s, h, { x: x + 0.85, y: y + 0.2, w: 2.85, h: 0.5, fontSize: 16, bold: true, color: C.text2, valign: "middle" });
    T(s, d, { x: x + 0.2, y: y + 0.9, w: 3.45, h: 1.3, fontSize: 14 });
  });
  T(s, "Sources: Hughes 1989; Parnas 1972; Bernhardt 2012; King 2019; Minsky 2011.", { x: 0.6, y: 6.72, w: 9, h: 0.25, fontSize: 10, color: C.accent5 });
}

// ================= 9-12. Method =================
startSection("Method");
divider("02", "Method", "Two problems, three prompts, five runs each, and five ways of measuring", "The design is simple: change one thing, the text placed before the checkpoint description, and measure everything else the same way.");
{
  const s = content("We changed one thing: the prompt before each checkpoint", "Baseline is the benchmark's default prompt. Anti-slop ships with the benchmark and names bad habits to avoid, including large functions. Functional is the default prompt plus our six principles. The important detail is on the right: the functional prompt never mentions function size, duplication, refactoring or files. So any effect on erosion comes from the style, not from telling the agent about the metric.");
  const conds = [
    ["Baseline", C.accent3, "The benchmark's default prompt.", "\"Implement a program that 100% solves the specification. That is all you need to do.\""],
    ["Anti-slop", C.accent2, "The benchmark's own prompt against decay.", "Split code into files. No god functions. Avoid a list of named habits: extra guards, trivial wrappers, heavy nesting."],
    ["Functional", C.accent1, "The default prompt plus six principles.", "Pure core and effectful shell, immutable data, parse don't validate, illegal states unrepresentable, errors as values, composition."],
  ];
  conds.forEach(([name, col, h, d], i) => {
    const y = 1.55 + i * 1.6;
    card(s, 0.6, y, 7.6, 1.42, C.background2, "Condition " + name);
    chip(s, 0.82, y + 0.2, name, col);
    T(s, h, { x: 2.55, y: y + 0.17, w: 5.5, h: 0.42, fontSize: 16, bold: true, color: C.text2, valign: "middle" });
    T(s, d, { x: 0.82, y: y + 0.68, w: 7.2, h: 0.7, fontSize: 13, color: C.text1 });
  });
  card(s, 8.5, 1.55, 4.23, 4.62, C.accent6, "Absent words card");
  T(s, "What the functional prompt does not say", { x: 8.75, y: 1.75, w: 3.75, h: 0.8, fontSize: 17, bold: true, color: C.accent1 });
  T(s, bullets(["Nothing about function size.", "Nothing about duplication.", "Nothing about refactoring.", "Nothing about files or modules."], 15), { x: 8.75, y: 2.65, w: 3.75, h: 2.0 });
  T(s, "Any effect on erosion comes from the style, not from an instruction about the metric.", { x: 8.75, y: 4.75, w: 3.75, h: 1.3, fontSize: 15, italic: true, color: C.text2 });
  T(s, "Agent: Codex CLI 0.172.0 with GPT-6.2-sol, medium reasoning effort. Programs in Python 3.12.", { x: 0.6, y: 6.4, w: 12.1, h: 0.35, fontSize: 13, color: C.accent5 });
}
{
  const s = content("Two problems, 30 runs, 180 checkpoints", "A run is one agent developing one problem under one prompt, from an empty directory to the last checkpoint. Five runs per problem and prompt. No run failed. We picked forge because checkpoints seven and eight add rules that every command must obey: a revision flag, and role and scope flags. That is exactly where one rule can end up implemented in several places.");
  card(s, 0.6, 1.55, 5.9, 3.3, C.background2, "file_backup card");
  T(s, "file_backup", { x: 0.85, y: 1.7, w: 5.4, h: 0.5, fontSize: 22, bold: true, color: C.text2, fontFace: "Courier New" });
  T(s, "A backup scheduler", { x: 0.85, y: 2.2, w: 5.4, h: 0.4, fontSize: 15, color: C.accent5 });
  T(s, bullets(["4 checkpoints, 89 hidden tests at the last one.", "Reads a YAML schedule, decides which jobs are due, emits an event log.", "Adds full, packed and incremental backup modes."], 14), { x: 0.85, y: 2.7, w: 5.4, h: 2.0 });
  card(s, 6.83, 1.55, 5.9, 3.3, C.background2, "forge card");
  T(s, "forge", { x: 7.08, y: 1.7, w: 5.4, h: 0.5, fontSize: 22, bold: true, color: C.text2, fontFace: "Courier New" });
  T(s, "A resource manager with 24 commands", { x: 7.08, y: 2.2, w: 5.4, h: 0.4, fontSize: 15, color: C.accent5 });
  T(s, bullets(["8 checkpoints, 295 hidden tests at the last one.", "Five kinds of resource, each with create, list, get and more.", "Checkpoints 7 and 8 add flags that every command must accept."], 14), { x: 7.08, y: 2.7, w: 5.4, h: 2.0 });
  stat(s, 0.6, 5.05, 2.8, "2 × 3 × 5", "problems, prompts, runs", C.text2);
  stat(s, 3.71, 5.05, 2.8, "30", "runs, none failed");
  stat(s, 6.82, 5.05, 2.8, "180", "checkpoints measured");
  stat(s, 9.93, 5.05, 2.8, "5.9 h", "of agent time in total", C.accent3);
}
{
  const s = content("Five measurements, from syntax to behaviour", "The first comes from the benchmark. The second checks that the agent actually followed the principles, by counting constructs in the source. The third and fourth are ours and they look at behaviour: properties that the specification states for every command, checked route by route with generated inputs in the manner of QuickCheck; and a mutation probe that counts how many source sites own a rule. The fifth explains the verbosity score.");
  const M = [
    ["1", "Benchmark metrics", "Tests passed, source lines, largest complexity, erosion and verbosity at every checkpoint."],
    ["2", "Adherence count", "Frozen dataclasses, enums, raise statements and higher-order functions, counted from the source."],
    ["3", "Cross-route properties", "8 rules the specification states for all commands, checked on 24 command routes with generated inputs."],
    ["4", "Single-site mutation probe", "Change one occurrence of a rule's literal. Count the routes whose behaviour changes."],
    ["5", "Verbosity by rule", "Which of the checker's rules produce the score for each program."],
  ];
  M.forEach(([n, h, d], i) => {
    const y = 1.5 + i * 1.0;
    card(s, 0.6, y, 12.13, 0.86, i === 2 || i === 3 ? C.accent6 : C.background2, "Measure " + n);
    s.addShape(pres.ShapeType.ellipse, { x: 0.8, y: y + 0.17, w: 0.52, h: 0.52, fill: { color: C.accent1 }, line: { color: C.accent1, width: 0 }, objectName: "Measure dot " + n });
    T(s, n, { x: 0.8, y: y + 0.17, w: 0.52, h: 0.52, fontSize: 15, bold: true, color: C.background1, align: "center", valign: "middle" });
    T(s, h, { x: 1.55, y: y, w: 3.3, h: 0.86, fontSize: 16, bold: true, color: C.text2, valign: "middle" });
    T(s, d, { x: 4.95, y: y, w: 7.6, h: 0.86, fontSize: 14, valign: "middle" });
  });
  T(s, "Measurements 3 and 4 are new in this project. Both passed on the benchmark's reference solution before we used them.", { x: 0.6, y: 6.55, w: 12.1, h: 0.35, fontSize: 13, italic: true, color: C.accent1 });
}

// ================= 13-21. Results =================
startSection("Results");
divider("03", "Results", "What the agent wrote, how it aged, what it cost, and who owns each rule", "Six results. For each one the slide title is the finding.");
{
  const s = content("The agent followed the functional principles", "Before comparing anything we check that the prompt was obeyed. Final forge programs, mean of five runs. Under Functional: 81 frozen dataclasses, 11 enumeration classes, 10 higher-order functions, and fewer than 2 raise statements because errors are returned as values. Baseline and Anti-slop are near zero on the functional constructs and raise about 53 times. So the later differences are differences of style.");
  barChart(s, [
    { name: "Baseline", labels: ["Frozen dataclasses", "Enum classes", "raise statements", "Higher-order functions"], values: [0, 0, 53.0, 0] },
    { name: "Anti-slop", labels: ["Frozen dataclasses", "Enum classes", "raise statements", "Higher-order functions"], values: [0.6, 0.4, 54.0, 0] },
    { name: "Functional", labels: ["Frozen dataclasses", "Enum classes", "raise statements", "Higher-order functions"], values: [81.4, 10.8, 1.6, 10.0] },
  ], { x: 0.6, y: 1.45, w: 8.0, h: 5.3, valAxisMinVal: 0, valAxisMaxVal: 100, valAxisMajorUnit: 20, showValAxisTitle: true, valAxisTitle: "Count per program", valAxisTitleFontSize: 12, valAxisTitleColor: H.accent3, valAxisTitleFontFace: "+mn-lt" });
  stat(s, 8.95, 1.6, 3.78, "81", "frozen dataclasses per Functional program. Baseline: none");
  stat(s, 8.95, 3.55, 3.78, "53 to 2", "raise statements: errors became values");
  T(s, "Final forge programs, mean of five runs per prompt. Counted by parsing the source.", { x: 8.95, y: 5.55, w: 3.78, h: 0.9, fontSize: 13, color: C.accent5 });
}
{
  const s = content("Erosion fell by 62% under the functional prompt", "The main result. Erosion on forge across its eight checkpoints, mean of five runs. Baseline sits between 0.46 and 0.64. Functional stays under 0.3 at every checkpoint and ends at 0.22. The highest Functional run, 0.28, is below the lowest Baseline run, 0.48, so the groups do not overlap. The largest cyclomatic complexity of any function drops from 35 to 16.");
  lineChart(s, lineData("mass.high_cc_pct", 1, 2), { x: 0.6, y: 1.45, w: 8.0, h: 5.3, valAxisTitle: "Erosion", valAxisMinVal: 0, valAxisMaxVal: 0.8, valAxisMajorUnit: 0.2 });
  stat(s, 8.95, 1.6, 3.78, "0.57 to 0.22", "erosion at checkpoint 8, Baseline to Functional");
  stat(s, 8.95, 3.55, 3.78, "35 to 16", "largest cyclomatic complexity of any function");
  T(s, "The highest Functional run (0.28) lies below the lowest Baseline run (0.48).", { x: 8.95, y: 5.55, w: 3.78, h: 0.9, fontSize: 14, bold: true, color: C.accent1 });
}
{
  const s = content("Erosion stayed flat, while Anti-slop started low and climbed", "The level matters less than the course, because a real project passes many checkpoints. This chart is the change in erosion from the first to the last checkpoint. Functional: minus 0.05 on forge, plus 0.03 on file_backup. Flat. Anti-slop starts lower, then rises by 0.14 and 0.44. That is the pattern the benchmark's authors reported for their prompts: a better start, the same decay. The functional prompt held the level.");
  barChart(s, [
    { name: "Baseline", labels: ["forge (8 checkpoints)", "file_backup (4 checkpoints)"], values: [-0.07, 0.38] },
    { name: "Anti-slop", labels: ["forge (8 checkpoints)", "file_backup (4 checkpoints)"], values: [0.14, 0.44] },
    { name: "Functional", labels: ["forge (8 checkpoints)", "file_backup (4 checkpoints)"], values: [-0.05, 0.03] },
  ], { x: 0.6, y: 1.45, w: 7.4, h: 5.3, valAxisMinVal: -0.2, valAxisMaxVal: 0.6, valAxisMajorUnit: 0.2, dataLabelFormatCode: "+0.00;-0.00", showValAxisTitle: true, valAxisTitle: "Change in erosion, first to last checkpoint", valAxisTitleFontSize: 12, valAxisTitleColor: H.accent3, valAxisTitleFontFace: "+mn-lt", catAxisLabelPos: "low" });
  s.addTable([
    [{ text: "Erosion", options: { bold: true, color: C.background1, fill: { color: C.text2 } } }, { text: "First", options: { bold: true, color: C.background1, fill: { color: C.text2 }, align: "right" } }, { text: "Last", options: { bold: true, color: C.background1, fill: { color: C.text2 }, align: "right" } }],
    [{ text: "forge", options: { bold: true, colspan: 3, fill: { color: C.background2 } } }],
    ["Baseline", { text: "0.65", options: { align: "right" } }, { text: "0.57", options: { align: "right" } }],
    ["Anti-slop", { text: "0.13", options: { align: "right" } }, { text: "0.28", options: { align: "right" } }],
    [{ text: "Functional", options: { bold: true, color: C.accent1 } }, { text: "0.27", options: { align: "right", bold: true, color: C.accent1 } }, { text: "0.22", options: { align: "right", bold: true, color: C.accent1 } }],
    [{ text: "file_backup", options: { bold: true, colspan: 3, fill: { color: C.background2 } } }],
    ["Baseline", { text: "0.24", options: { align: "right" } }, { text: "0.62", options: { align: "right" } }],
    ["Anti-slop", { text: "0.00", options: { align: "right" } }, { text: "0.44", options: { align: "right" } }],
    [{ text: "Functional", options: { bold: true, color: C.accent1 } }, { text: "0.44", options: { align: "right", bold: true, color: C.accent1 } }, { text: "0.47", options: { align: "right", bold: true, color: C.accent1 } }],
  ], { x: 8.4, y: 1.6, w: 4.33, colW: [2.13, 1.1, 1.1], rowH: 0.42, fontSize: 14, color: C.text1, border: { type: "solid", color: "E3E6EA", pt: 0.75 }, valign: "middle", objectName: "Erosion first and last" });
  T(s, "Mean of five runs per cell.", { x: 8.4, y: 5.55, w: 4.33, h: 0.3, fontSize: 12, color: C.accent5 });
}
{
  const s = content("The functional programs passed as many tests", "Share of hidden tests passed on forge, regression tests included. The three lines move together and end at 89, 90 and 90 percent. In the benchmark paper the two quality prompts cost solve rate on average. The functional prompt did not. One caveat on the right: on file_backup two errors shared by many runs set the pass rate, so that problem tells us about structure only.");
  lineChart(s, lineData("strict_pass_rate", 100, 1), { x: 0.6, y: 1.45, w: 8.0, h: 5.3, valAxisTitle: "Hidden tests passed (%)", valAxisMinVal: 80, valAxisMaxVal: 100, valAxisMajorUnit: 5 });
  stat(s, 8.95, 1.6, 3.78, "88.8 to 90.4", "percent of 295 tests passed at checkpoint 8: Baseline 88.8, Anti-slop 89.7, Functional 90.4", C.text2);
  card(s, 8.95, 3.55, 3.78, 3.2, C.background2, "Caveat card");
  T(s, "A caveat on file_backup", { x: 9.15, y: 3.7, w: 3.4, h: 0.4, fontSize: 15, bold: true, color: C.text2 });
  T(s, bullets(["From checkpoint 3, every program rejected an address that older tests still used. Those tests failed in all 15 runs.", "Two runs printed timestamps in a form the tests refused.", "We read only its structural measures."], 13), { x: 9.15, y: 4.15, w: 3.4, h: 2.5 });
}
{
  const s = content("The price: functional programs were twice as long", "Source lines on forge. Functional ends at 1749 lines, Baseline at 894. Same ratio on file_backup: 763 against 375. The extra lines are type declarations and small functions: the number of functions more than doubles, from 62 to 144. All Functional programs stayed in a single file; only Anti-slop, whose prompt asks for it, split into about 13 files.");
  lineChart(s, lineData("sloc", 1, 0), { x: 0.6, y: 1.45, w: 8.0, h: 5.3, valAxisTitle: "Source lines", valAxisMinVal: 0, valAxisMaxVal: 2000, valAxisMajorUnit: 500 });
  stat(s, 8.95, 1.6, 3.78, "1749 vs 894", "source lines at checkpoint 8, Functional against Baseline");
  stat(s, 8.95, 3.55, 3.78, "62 to 144", "functions per program: the extra lines are types and small functions", C.text2);
  T(s, "All Functional programs stayed in one file. Only Anti-slop split the code, into about 13 files.", { x: 8.95, y: 5.55, w: 3.78, h: 0.9, fontSize: 13, color: C.accent5 });
}
{
  const s = content("The verbosity score counts functional types as waste", "Verbosity was highest under Functional: 0.37 against 0.25. We listed the rule findings behind the score. A Functional program draws 134 findings from two rules about dataclasses: one fires on every dataclass once a file has more than ten, the other on any dataclass with two fields or fewer. A Baseline program draws none, because it declares no dataclasses. Small immutable types are exactly what principles three and four ask for. So the metric reads a design decision as a defect. This is a concrete criticism of the benchmark.");
  s.addChart(pres.charts.BAR, [
    { name: "All other rules", labels: ["Baseline", "Anti-slop", "Functional"], values: [55.4, 81.0, 103.4] },
    { name: "Two dataclass rules", labels: ["Baseline", "Anti-slop", "Functional"], values: [0, 0.6, 134.4] },
  ], {
    x: 0.6, y: 1.45, w: 7.4, h: 5.3, barDir: "bar", barGrouping: "stacked", barGapWidthPct: 55, chartColors: ["9AA0A6", H.accent1],
    showLegend: true, legendPos: "b", legendFontSize: 12, legendFontFace: "+mn-lt", legendColor: H.accent3,
    showValue: true, dataLabelPosition: "ctr", dataLabelFontSize: 11, dataLabelColor: "FFFFFF", dataLabelFontFace: "+mn-lt", dataLabelFormatCode: "[>=5]0;;",
    catAxisLabelFontSize: 12, valAxisLabelFontSize: 12, catAxisLabelFontFace: "+mn-lt", valAxisLabelFontFace: "+mn-lt", catAxisLabelColor: H.accent3, valAxisLabelColor: H.accent3,
    catAxisOrientation: "maxMin", valAxisMinVal: 0, valAxisMaxVal: 250, valAxisMajorUnit: 50,
    showValAxisTitle: true, valAxisTitle: "Rule findings per program", valAxisTitleFontSize: 12, valAxisTitleColor: H.accent3, valAxisTitleFontFace: "+mn-lt",
    valGridLine: { color: "E3E6EA", size: 0.75 }, catGridLine: { style: "none" },
  });
  card(s, 8.3, 1.6, 4.43, 2.55, C.background2, "Rules card");
  T(s, "The two rules", { x: 8.5, y: 1.75, w: 4.0, h: 0.4, fontSize: 15, bold: true, color: C.text2 });
  T(s, bullets(["dataclass-count-explosion: fires on every dataclass once a file holds more than ten.", "dataclass-few-attributes: fires on a dataclass with two fields or fewer."], 13), { x: 8.5, y: 2.2, w: 4.0, h: 1.85 });
  card(s, 8.3, 4.35, 4.43, 2.4, C.accent6, "Reading card");
  T(s, "A design choice read as a defect", { x: 8.5, y: 4.5, w: 4.0, h: 0.4, fontSize: 15, bold: true, color: C.accent1 });
  T(s, "Small immutable types are what principles 3 and 4 ask for. A benchmark that ranks by this score ranks typed functional code below untyped code with more than twice its erosion.", { x: 8.5, y: 4.95, w: 4.0, h: 1.7, fontSize: 13 });
}
{
  const s = content("Every program behaved consistently across 24 routes", "Now behaviour. A route is one forge command with a fixed argument pattern. A cross-route property is a rule the specification states for all commands, checked on each route with generated inputs. Eight properties, six about the revision flag and two about scope and role. Result: zero failures in 4830 route checks, across all fifteen forge runs, under every prompt. So even the plain prompt keeps behaviour consistent. The reference solution also passes all eight, which confirms the properties follow from the specification.");
  const props = [
    ["P1", "No revision flag: response carries revision 1.0"],
    ["P2", "--revision latest resolves to 1.2"],
    ["P3", "Leading zeros are normalised"],
    ["P4", "Malformed revision is a parse_error"],
    ["P5", "Out-of-range revision is unsupported_revision"],
    ["P6", "Errors: exit code 1, fields error and detail"],
    ["P7", "Unknown scope is a validation_error"],
    ["P8", "Role with scope project changes nothing"],
  ];
  props.forEach(([p, d], i) => {
    const x = 0.6 + (i % 2) * 4.05, y = 1.55 + Math.floor(i / 2) * 1.0;
    card(s, x, y, 3.85, 0.85, C.background2, "Property " + p);
    T(s, p, { x: x + 0.15, y: y, w: 0.6, h: 0.85, fontSize: 15, bold: true, color: C.accent1, valign: "middle" });
    T(s, d, { x: x + 0.78, y: y, w: 2.95, h: 0.85, fontSize: 13, valign: "middle" });
  });
  stat(s, 8.95, 1.55, 3.78, "0 of 4830", "route checks failed, across 15 forge runs and all three prompts");
  card(s, 8.95, 3.5, 3.78, 2.0, C.background2, "Method note");
  T(s, "How they were checked", { x: 9.15, y: 3.62, w: 3.4, h: 0.4, fontSize: 15, bold: true, color: C.text2 });
  T(s, "Inputs generated from a fixed seed, in the manner of QuickCheck. Each route called through the command line, in a container.", { x: 9.15, y: 4.05, w: 3.4, h: 1.4, fontSize: 13 });
  card(s, 0.6, 5.75, 12.13, 1.0, C.accent6, "Bridge card");
  T(s, "Equal behaviour does not tell us how many places decide a rule. That needs a different instrument.", { x: 0.9, y: 5.75, w: 11.5, h: 1.0, fontSize: 18, bold: true, color: C.accent1, valign: "middle" });
}
{
  const s = content("Only functional programs gave a shared rule one owner", "The mutation probe. Take the literal that names a rule, change one occurrence, rerun the property on all 24 routes. If all routes change, that site owns the rule alone. Three of four rules have a single owner in all fifteen programs. The fourth, every response carries the revision, has a single owner in five of five Functional programs, and in only one of five under each other prompt. In the others, one site decides it for the 17 routes that return an error and another for the 7 that return a result. Note Anti-slop: lower erosion, thirteen files, and still two owners.");
  const hdr = (t, col) => ({ text: t, options: { bold: true, color: C.background1, fill: { color: col || C.text2 }, align: "center" } });
  const cell = (t, hi) => ({ text: t, options: { align: "center", bold: !!hi, color: hi ? C.accent1 : C.text1 } });
  s.addTable([
    [{ text: "Rule from checkpoint 7", options: { bold: true, color: C.background1, fill: { color: C.text2 } } }, hdr("Baseline", C.accent3), hdr("Anti-slop", C.accent2), hdr("Functional", C.accent1)],
    ["Malformed revision is a parse error", cell("5 of 5"), cell("5 of 5"), cell("5 of 5")],
    ["Revision out of range is rejected", cell("5 of 5"), cell("5 of 5"), cell("5 of 5")],
    ["latest resolves to 1.2", cell("5 of 5"), cell("5 of 5"), cell("5 of 5")],
    [{ text: "Every response carries the revision", options: { bold: true, fill: { color: C.accent6 } } }, { text: "1 of 5", options: { align: "center", bold: true, fill: { color: C.accent6 } } }, { text: "1 of 5", options: { align: "center", bold: true, fill: { color: C.accent6 } } }, { text: "5 of 5", options: { align: "center", bold: true, color: C.accent1, fill: { color: C.accent6 } } }],
  ], { x: 0.6, y: 1.55, w: 12.13, colW: [5.83, 2.1, 2.1, 2.1], rowH: 0.5, fontSize: 15, color: C.text1, border: { type: "solid", color: "E3E6EA", pt: 0.75 }, valign: "middle", objectName: "Single owner table" });
  T(s, "Programs with a single owner for the rule, out of five forge runs per prompt.", { x: 0.6, y: 4.15, w: 12.1, h: 0.3, fontSize: 12, color: C.accent5 });
  card(s, 0.6, 4.6, 5.9, 2.15, C.background2, "Probe card");
  T(s, "The probe", { x: 0.85, y: 4.72, w: 5.4, h: 0.4, fontSize: 15, bold: true, color: C.text2 });
  T(s, bullets(["Change one occurrence of the rule's literal.", "Rerun the property on all 24 routes.", "All routes change: a single owner."], 13), { x: 0.85, y: 5.15, w: 5.4, h: 1.5 });
  card(s, 6.83, 4.6, 5.9, 2.15, C.accent6, "Split card");
  T(s, "Two owners, same tests passed", { x: 7.08, y: 4.72, w: 5.4, h: 0.4, fontSize: 15, bold: true, color: C.accent1 });
  T(s, "In 8 of 10 Baseline and Anti-slop programs, one site sets the field for the 17 routes that return an error and another for the 7 that return a result.", { x: 7.08, y: 5.15, w: 5.4, h: 1.5, fontSize: 13 });
}
{
  const s = content("Errors as values give the program one exit", "The cause, in the agents' own code. Left: a Baseline program. Errors are exceptions, so the except branch builds its response and the normal path builds another. The revision field is written in both. Right: a Functional program. Errors are values of the same response type as results, principle five. One function turns any response into output and adds the field there. Both programs pass the same tests.");
  chip(s, 0.6, 1.55, "Baseline", C.accent3); T(s, "two owners", { x: 2.3, y: 1.55, w: 3, h: 0.36, fontSize: 14, color: C.accent5, valign: "middle" });
  card(s, 0.6, 2.05, 5.9, 3.1, C.background2, "Baseline code");
  T(s, [
    { text: "except ForgeError as error:", options: { breakLine: true } },
    { text: "    print(encode_json({", options: { breakLine: true } },
    { text: "        \"error\": error.category,", options: { breakLine: true } },
    { text: "        \"detail\": str(error),", options: { breakLine: true } },
    { text: "        \"revision\": revision}))", options: { breakLine: true, bold: true, color: C.accent1 } },
    { text: "    return 1", options: { breakLine: true } },
    { text: "...", options: { breakLine: true } },
    { text: "print(encode_json({**result,", options: { breakLine: true } },
    { text: "    \"revision\": revision}))", options: { bold: true, color: C.accent1 } },
  ], { x: 0.85, y: 2.2, w: 5.4, h: 2.8, fontSize: 14, fontFace: "Courier New" });
  chip(s, 6.83, 1.55, "Functional", C.accent1); T(s, "one owner", { x: 8.53, y: 1.55, w: 3, h: 0.36, fontSize: 14, color: C.accent5, valign: "middle" });
  card(s, 6.83, 2.05, 5.9, 3.1, C.background2, "Functional code");
  T(s, [
    { text: "def encode_response(", options: { breakLine: true } },
    { text: "    result: Response,", options: { breakLine: true } },
    { text: "    revision: Revision,", options: { breakLine: true } },
    { text: ") -> dict[str, object]:", options: { breakLine: true } },
    { text: "    return (", options: { breakLine: true } },
    { text: "        encode_response_fields(", options: { breakLine: true } },
    { text: "            result, revision)", options: { breakLine: true } },
    { text: "        | {\"revision\": revision})", options: { bold: true, color: C.accent1 } },
  ], { x: 7.08, y: 2.2, w: 5.4, h: 2.8, fontSize: 14, fontFace: "Courier New" });
  card(s, 0.6, 5.45, 12.13, 1.3, C.accent6, "Explanation card");
  T(s, "With exceptions the program has two exits, and a rule for every response must be written at both. With errors as values it has one. The prompt never asked for this.", { x: 0.9, y: 5.45, w: 11.5, h: 1.3, fontSize: 18, color: C.text2, valign: "middle" });
}

// ================= 22-25. Discussion and close =================
startSection("Discussion");
divider("04", "Discussion", "Why it works, what it does not show, and what comes next", "Three slides: the explanation, the limits, and the conclusion.");
{
  const s = content("Why the functional style resists erosion", "Erosion grows when a new requirement becomes a new branch in an existing function. Principle six asks for a new function instead. Principles three and four move case distinctions into types, where they cost no cyclomatic complexity. Anti-slop names large functions as a thing to avoid and reaches a similar level at the end of forge, but its erosion rises with every checkpoint. Our reading: a rule about style gives the agent a way to add code; a rule about the metric gives it only something to avoid.");
  const R = [
    ["A way to add code", "Principle 6 asks for a new function where the plain agent adds a branch. Functions per program rise from 62 to 144; the largest complexity halves.", C.background2],
    ["Cases move into types", "Principles 3 and 4 turn flags and optional fields into distinct types. A type costs no cyclomatic complexity.", C.background2],
    ["One exit", "Principle 5 makes errors and results the same kind of value, so a rule for every response has one place to live.", C.background2],
  ];
  R.forEach(([h, d, f], i) => {
    const x = 0.6 + i * 4.14;
    card(s, x, 1.55, 3.85, 2.7, f, "Reason " + (i + 1));
    s.addShape(pres.ShapeType.ellipse, { x: x + 0.2, y: 1.75, w: 0.5, h: 0.5, fill: { color: C.accent1 }, line: { color: C.accent1, width: 0 }, objectName: "Reason dot " + (i + 1) });
    T(s, String(i + 1), { x: x + 0.2, y: 1.75, w: 0.5, h: 0.5, fontSize: 15, bold: true, color: C.background1, align: "center", valign: "middle" });
    T(s, h, { x: x + 0.85, y: 1.75, w: 2.85, h: 0.5, fontSize: 17, bold: true, color: C.text2, valign: "middle" });
    T(s, d, { x: x + 0.2, y: 2.45, w: 3.45, h: 1.7, fontSize: 14 });
  });
  card(s, 0.6, 4.5, 12.13, 2.25, C.accent6, "Contrast card");
  T(s, "Style against metric", { x: 0.9, y: 4.65, w: 6, h: 0.4, fontSize: 16, bold: true, color: C.accent1 });
  T(s, bullets([
    "Anti-slop names the symptom: no god functions. It starts lowest and erodes at every checkpoint.",
    "Functional names a structure. It never mentions size, and its erosion stays flat.",
    "A rule about style gives the agent a way to add code. A rule about the metric gives it only a thing to avoid.",
  ], 15), { x: 0.9, y: 5.1, w: 11.5, h: 1.6 });
}
{
  const s = content("Limitations and what comes next", "Be plain about the limits. Five runs per cell, two problems, one model, one language; we report means and ranges. The mutation probe found a difference on one of four rules, and we chose those rules after the property tests passed. The probe finds a rule by its literal. On the right, four extensions. The most interesting for this course is language: the benchmark tests from outside, so the same prompts can run in Haskell or OCaml, where purity is enforced by the compiler and not by the agent's good will.");
  card(s, 0.6, 1.55, 5.9, 5.2, C.background2, "Limitations card");
  T(s, "Limitations", { x: 0.85, y: 1.7, w: 5.4, h: 0.45, fontSize: 18, bold: true, color: C.text2 });
  T(s, bullets([
    "Five runs per problem and prompt. Means and ranges, no significance tests.",
    "Two problems, one model, one agent, one language.",
    "The probe found a difference on one of four rules, chosen after the property tests passed.",
    "The probe finds a rule by its string literal.",
    "On file_backup only the structural measures are informative.",
  ], 16), { x: 0.85, y: 2.25, w: 5.4, h: 4.4 });
  card(s, 6.83, 1.55, 5.9, 5.2, C.accent6, "Future card");
  T(s, "Next steps", { x: 7.08, y: 1.7, w: 5.4, h: 0.45, fontSize: 18, bold: true, color: C.accent1 });
  T(s, bullets([
    "Scale: the other 34 problems, to test the flat course over more steps and domains.",
    "Language: the same prompts in Haskell or OCaml, where the compiler enforces purity and immutability.",
    "A wider probe: every rule stated for all commands, with owners found by data flow.",
    "Cost: a weaker model with a shorter context, to see when twice the code starts to hurt.",
    "A type-aware verbosity score, to offer back to the benchmark.",
  ], 16), { x: 7.08, y: 2.25, w: 5.4, h: 4.4 });
}
{
  const s = pres.addSlide({ masterName: "TITLE_DARK", sectionTitle: section });
  s.addText("Functional structure is a cheap instruction with a lasting effect", { placeholder: "title" });
  T(s, "TAKEAWAYS", { x: 0.8, y: 1.2, w: 11.7, h: 0.4, fontSize: 14, bold: true, color: C.accent4, charSpacing: 2 });
  T(s, bullets([
    "An agent asked to follow functional design principles does follow them.",
    "Its programs keep complexity spread over small functions as requirements accumulate, at unchanged correctness.",
    "A rule that spans every command ends up in one place, because errors and results leave through the same door.",
    "The price is a longer program, and current quality metrics misread its types as padding.",
  ], 18), { x: 0.8, y: 3.75, w: 11.7, h: 3.0, color: C.background1 });
  s.addNotes("Close on ideas, not numbers. Four sentences. Then questions.");
}
{
  const s = pres.addSlide({ masterName: "SECTION", sectionTitle: section });
  T(s, "Q", { x: 0.8, y: 1.6, w: 3, h: 1.2, fontSize: 66, bold: true, color: C.accent4, isTextBox: true });
  s.addText("Questions", { placeholder: "title" });
  s.addText("Report, prompts, scripts and all 180 program snapshots:\ngithub.com/yunhzou/course_project_FP", { placeholder: "body" });
  s.addNotes("Backup facts if asked. Agent: Codex CLI 0.172.0, GPT-6.2-sol, medium effort. Runner: SlopCodeBench commit de70a47. 30 runs, 180 checkpoints, about 5.9 hours of agent time. Experiments and report were produced with AI coding assistants under our direction.");
}

(async () => {
  await pres.writeFile({ fileName: OUT });
  await applyTheme(OUT, THEME);
  console.log("wrote", OUT);
})();
