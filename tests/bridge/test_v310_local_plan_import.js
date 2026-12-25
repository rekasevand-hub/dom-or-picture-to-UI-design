// v3.1.0 插件端本地导入计划包：importLocalPlan 复用既有物化核心（零网络）。
// 验证：调用顺序 upload_image_assets → preload_fonts → plan_chunk(≤96KiB) → materialize_plan、
// 发 local-plan-result 不误发 type:response、非法 JSON/结构报错、物化失败回滚清理。
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const repoRoot = path.resolve(__dirname, "..", "..");
const codePath = path.join(repoRoot, "figma_bridge", "code.js");
const code = fs.readFileSync(codePath, "utf8");

const nodes = new Map();
const removed = [];
let nodeSeq = 0;
let createdImages = 0;

function makeNode(type) {
  const id = `${type}:${++nodeSeq}`;
  const node = {
    id,
    type,
    name: "",
    x: 0,
    y: 0,
    width: 0,
    height: 0,
    fills: [],
    strokes: [],
    effects: [],
    children: [],
    layoutMode: "NONE",
    clipsContent: false,
    cornerRadius: 0,
    opacity: 1,
    resize(width, height) {
      this.width = width;
      this.height = height;
    },
    appendChild(child) {
      this.children.push(child);
    },
    setPluginData() {},
    remove() {
      removed.push(this.id);
      nodes.delete(this.id);
    },
  };
  nodes.set(id, node);
  return node;
}

const posted = [];
const figma = {
  showUI() {},
  ui: {
    onmessage: null,
    postMessage(message) {
      posted.push(message);
    },
  },
  currentPage: {
    children: [],
    appendChild(node) {
      this.children.push(node);
    },
  },
  getNodeById(id) {
    return nodes.get(id) || null;
  },
  createFrame() {
    return makeNode("FRAME");
  },
  createRectangle() {
    return makeNode("RECTANGLE");
  },
  createEllipse() {
    return makeNode("ELLIPSE");
  },
  createText() {
    return makeNode("TEXT");
  },
  createImage(bytes) {
    createdImages += 1;
    return { hash: `hash-${createdImages}` };
  },
  async listAvailableFontsAsync() {
    return [
      { fontName: { family: "Arial", style: "Regular" } },
      { fontName: { family: "Inter", style: "Regular" } },
    ];
  },
  async loadFontAsync() {},
  base64Encode(bytes) {
    return Buffer.from(bytes).toString("base64");
  },
};

const context = vm.createContext({
  __html__: "",
  figma,
  console,
  atob,
  TextEncoder,
  TextDecoder,
});
vm.runInContext(code, context, { filename: codePath });

function assert(condition, message) {
  if (!condition) throw new Error(message);
}

function bridgeBuild() {
  return vm.runInContext("BRIDGE_BUILD", context);
}

function makePlan(overrides = {}) {
  const assetSha = "0".repeat(64);
  return {
    schema: "figma-plan/1.0",
    bridge_build: "test-build",
    design_name: "Local Import Fixture",
    canvas: { width: 320, height: 200 },
    stats: { ops: 2, images: 1, fonts: 1 },
    assets: {
      [assetSha]: Buffer.from("fake-png-bytes").toString("base64"),
    },
    fonts: [{ family: "Arial", weight: 400, style: "Regular", strict: false }],
    ops: [
      { id: "L1", op: "create_frame", params: { name: "Screen", x: 0, y: 0, width: 320, height: 200, backgroundColor: "#ffffff" } },
      {
        id: "L2",
        op: "create_image",
        params: { name: "Hero", parentId: "L1", x: 10, y: 10, width: 100, height: 60, imageHashRef: assetSha },
      },
    ],
    ...overrides,
  };
}

async function main() {
  // ① 正常路径：复用既有批处理物化函数，结果回传 local-plan-result（不是 response）
  posted.length = 0;
  const response = await context.handleImportLocalPlan(makePlan());
  assert(response && response.ok === true, `import failed: ${JSON.stringify(response)}`);
  const resultMessages = posted.filter((m) => m.type === "local-plan-result");
  assert(resultMessages.length === 1, `expected 1 local-plan-result, got ${posted.length}`);
  assert(resultMessages[0].ok === true, "local-plan-result not ok");
  assert(resultMessages[0].bridgeBuild === bridgeBuild(), "bridgeBuild missing");
  assert(resultMessages[0].result.nodeCount === 2, `nodeCount ${resultMessages[0].result.nodeCount}`);
  assert(resultMessages[0].result.images === 1, "images count");
  assert(resultMessages[0].result.fonts === 1, "fonts count");
  assert(!posted.some((m) => m.type === "response"), "local import must not emit type:response (WS relay)");
  assert(createdImages === 1, "image asset was not uploaded via figma.createImage");
  assert(nodes.size === 2, `created nodes ${nodes.size}`);

  // ② 结构非法：清晰中文报错 + ok:false，不抛出
  posted.length = 0;
  const bad = await context.handleImportLocalPlan({ schema: "figma-plan/1.0", ops: "nope" });
  assert(bad && bad.ok === false && /ops/.test(bad.error), `bad plan not rejected: ${JSON.stringify(bad)}`);
  const badMsg = posted.find((m) => m.type === "local-plan-result");
  assert(badMsg && badMsg.ok === false && /格式无效/.test(badMsg.error), "bad plan message");
  assert(!posted.some((m) => m.type === "response"), "bad plan must not emit response");

  // ③ schema 不匹配
  posted.length = 0;
  const wrongSchema = await context.handleImportLocalPlan(makePlan({ schema: "figma-plan/9.9" }));
  assert(wrongSchema && wrongSchema.ok === false && /schema/.test(wrongSchema.error), "schema not rejected");

  // ④ 物化失败回滚：父节点缺失 → materializePlan 抛错并删除已创建节点
  removed.length = 0;
  const before = nodes.size;
  posted.length = 0;
  const broken = makePlan({
    assets: {},
    fonts: [],
    ops: [
      { id: "L1", op: "create_frame", params: { name: "OkFrame", x: 0, y: 0, width: 50, height: 50 } },
      {
        id: "L2",
        op: "create_rectangle",
        params: { parentId: "L_missing", x: 0, y: 0, width: 10, height: 10, fillColor: "#000000" },
      },
    ],
  });
  const failed = await context.handleImportLocalPlan(broken);
  assert(failed && failed.ok === false && /PARENT_NOT_FOUND/.test(failed.error), `rollback error: ${JSON.stringify(failed)}`);
  assert(removed.length === 1, `rollback should remove created frame, removed=${removed.join(",")}`);
  assert(nodes.size === before, `node count changed after rollback: ${nodes.size} vs ${before}`);
  const failedMsg = posted.find((m) => m.type === "local-plan-result");
  assert(failedMsg && failedMsg.ok === false, "failure local-plan-result missing");

  // ⑤ 96 KiB UTF-8 分片边界（多字节字符不被切断）
  const big = JSON.stringify({ ops: [] }) + "汉".repeat(40000);
  const chunks = context._splitPlanTextByBytes(big, 96 * 1024);
  assert(chunks.length >= 2, `expected multiple chunks, got ${chunks.length}`);
  for (const chunk of chunks) {
    assert(new TextEncoder().encode(chunk).length <= 96 * 1024, "chunk exceeds 96KiB");
  }
  assert(chunks.join("") === big, "chunk join mismatch (multibyte split corrupted)");

  // ⑥ build 号已递进
  assert(
    bridgeBuild() === "2026-12-25-v310-headless-plan-import",
    `unexpected bridge build: ${bridgeBuild()}`,
  );

  console.log("v310 local plan import completed");
}

main().catch((error) => {
  console.error(error.stack || error.message);
  process.exitCode = 1;
});
