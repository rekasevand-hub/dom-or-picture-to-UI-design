// v2.7.0 桥接层一次性升级：effects（含 inset）/ 富文本落色顺序 / 字重方向 / build 号。
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const repoRoot = path.resolve(__dirname, "..", "..");
const codePath = path.join(repoRoot, "figma_bridge", "code.js");
const code = fs.readFileSync(codePath, "utf8");

const events = [];
const rangeFills = new Map();
let baseFills = [];

function makeTextNode() {
  return {
    type: "TEXT",
    fontName: null,
    characters: "",
    fontSize: 16,
    textAutoResize: "NONE",
    width: 300,
    height: 48,
    x: 0,
    y: 0,
    effects: [],
    get fills() {
      return baseFills;
    },
    // 真实 Figma 语义：整段写 fills 会把每一段的 setRangeFills 全部抹平。
    set fills(value) {
      baseFills = value;
      rangeFills.clear();
      events.push(["fills", JSON.stringify(value)]);
    },
    get characters() {
      return this._characters || "";
    },
    // 真实 Figma 语义：重写 characters 会重建文本，range 级样式全部丢失。
    set characters(value) {
      this._characters = String(value);
      rangeFills.clear();
      events.push(["characters", this._characters]);
    },
    resize(width, height) {
      this.width = width;
      this.height = height;
    },
    setRangeFontName(start, end, value) {
      events.push(["font", start, end, value.style]);
    },
    setRangeFontSize(start, end, value) {
      events.push(["size", start, end, value]);
    },
    setRangeFills(start, end, value) {
      rangeFills.set(`${start}-${end}`, value);
      events.push(["rangeFill", start, end, value[0].color]);
    },
    setRangeTextDecoration() {},
  };
}

let currentText = makeTextNode();

function makeFrameNode() {
  return {
    type: "FRAME",
    name: "",
    x: 0,
    y: 0,
    width: 100,
    height: 100,
    fills: [],
    strokes: [],
    effects: [],
    children: [],
    layoutMode: "NONE",
    clipsContent: false,
    resize(width, height) {
      this.width = width;
      this.height = height;
    },
    appendChild(node) {
      this.children.push(node);
    },
    setPluginData() {},
  };
}

const createdFrames = [];
const figma = {
  showUI() {},
  ui: { onmessage: null, postMessage() {} },
  currentPage: { appendChild() {}, children: [] },
  getNodeById() {
    return null;
  },
  createText() {
    currentText = makeTextNode();
    return currentText;
  },
  createFrame() {
    const frame = makeFrameNode();
    createdFrames.push(frame);
    return frame;
  },
  createRectangle() {
    return makeFrameNode();
  },
  async listAvailableFontsAsync() {
    return [
      { fontName: { family: "Arial", style: "Regular" } },
      { fontName: { family: "Arial", style: "Bold" } },
      { fontName: { family: "Inter", style: "Regular" } },
      { fontName: { family: "Inter", style: "Medium" } },
      { fontName: { family: "Inter", style: "Semi Bold" } },
      { fontName: { family: "Inter", style: "Bold" } },
      { fontName: { family: "Inter", style: "Extra Bold" } },
      { fontName: { family: "Inter", style: "Black" } },
    ];
  },
  async loadFontAsync() {},
};

const context = vm.createContext({ __html__: "", figma, console });
vm.runInContext(code, context, { filename: codePath });

function assert(condition, message) {
  if (!condition) throw new Error(message);
}

function build() {
  return vm.runInContext("BRIDGE_BUILD", context);
}

async function main() {
  // ① build 号：探针靠它确认插件真的重载了。
  assert(
    build() === "2026-12-25-v310-headless-plan-import",
    `bridge build not bumped: ${build()}`,
  );

  // ② effects：inset → INNER_SHADOW，普通层仍是 DROP_SHADOW，顺序不变。
  const effectNode = { effects: [] };
  context.applyEffects(effectNode, {
    shadows: [
      { dx: 0, dy: 2.48, blur: 7.45, spread: 0, color: "#171a2b", alpha: 0.11 },
      { dx: 0, dy: 0, blur: 3, spread: 0, color: "#000000", alpha: 0.5, inset: true },
    ],
  });
  assert(effectNode.effects.length === 2, "effects length");
  assert(effectNode.effects[0].type === "DROP_SHADOW", "outset must stay DROP_SHADOW");
  assert(effectNode.effects[1].type === "INNER_SHADOW", "inset must map to INNER_SHADOW");
  assert(effectNode.effects[1].offset.y === 0 && effectNode.effects[1].radius === 3, "inset geometry");
  assert(effectNode.effects[0].color.a === 0.11, "alpha passthrough");

  // ③ 裁剪框（clipsContent）也要吃自己的投影，否则卡片底影被自己切掉。
  await context.createFrame({
    name: "Clip",
    x: 0, y: 0, width: 462, height: 346,
    clipsContent: true,
    transparent: true,
    shadows: [{ dx: 0, dy: 2.48, blur: 7.45, spread: 0, color: "#171a2b", alpha: 0.11 }],
  });
  const clip = createdFrames[createdFrames.length - 1];
  assert(clip.clipsContent === true, "clip frame must clip");
  assert(clip.fills.length === 0, "clip frame must stay transparent");
  assert(clip.effects.length === 1 && clip.effects[0].type === "DROP_SHADOW", "clip frame lost its shadow");

  // ④ 富文本：整段基础色先落，逐段颜色后落，且中间不能再被 characters 重建抹掉。
  events.length = 0;
  await context.createText({
    text: "公告 Alpha\nBeta 链接",
    lines: ["公告 Alpha", "Beta 链接"],
    richRuns: [
      { start: 0, end: 6, style: { fontSize: 14, fontWeight: "400", textColor: "#333333" } },
      { start: 7, end: 12, style: { fontSize: 14, fontWeight: "400", textColor: "#2f6fed" } },
    ],
    fontFamily: "Arial",
    fontSize: 14,
    textColor: "#333333",
    textShadows: [{ dx: -4, dy: 0, blur: 0, spread: 0, color: "#ffd8b3", alpha: 1 }],
    x: 0, y: 0, width: 300, height: 40,
  });
  const baseIndex = events.findIndex((event) => event[0] === "fills");
  const lastCharacters = events.map((e) => e[0]).lastIndexOf("characters");
  const firstRange = events.findIndex((event) => event[0] === "rangeFill");
  assert(baseIndex >= 0, "base fills never set");
  assert(firstRange > baseIndex, "range fills must come after the base fill");
  assert(lastCharacters < firstRange, "characters must be final before range styles");
  assert(rangeFills.size === 2, `range fills were wiped: ${JSON.stringify([...rangeFills])}`);
  const blue = rangeFills.get("7-12");
  assert(blue && blue[0].color.b > 0.8 && blue[0].color.r < 0.3, "blue link fill lost");

  // ⑤ 字形投影跟着文本节点走（t8 热榜 1/2/3 名）。
  assert(currentText.effects.length === 1, "text-shadow not applied to TEXT node");
  assert(currentText.effects[0].type === "DROP_SHADOW", "text-shadow type");

  // ⑥ 字重方向：700 以上等距往粗取，700 以下等距往细取，整数档逐位不变。
  const candidates = (weight) => context.styleCandidates(weight, "normal");
  assert(candidates(900)[0] === "Black", "900 → Black");
  assert(candidates(800)[0] === "Extra Bold", "800 → Extra Bold");
  assert(candidates(750)[0] === "Extra Bold", `750 → Extra Bold, got ${candidates(750)[0]}`);
  assert(candidates(700)[0] === "Bold", "700 → Bold");
  assert(candidates(650)[0] === "Semi Bold", `650 → Semi Bold, got ${candidates(650)[0]}`);
  assert(candidates(400)[0] === "Regular", "400 → Regular");
  assert(candidates(600)[0] === "Semi Bold", "600 hits the ladder step exactly");
  assert(candidates(550)[0] === "Medium", `550 ties 500/600 → lighter, got ${candidates(550)[0]}`);

  console.log("v270 bridge upgrade materialized");
}

main().catch((error) => {
  console.error(error.stack || error.message);
  process.exitCode = 1;
});
