// Benchmark-only adapter. Run inside a fresh, single-window 1280x800 Xvfb.
const { createRequire } = require("node:module");
const { execFileSync } = require("node:child_process");
const path = require("node:path");
const [root, mode] = process.argv.slice(2);
const dive = createRequire(path.resolve(root, "package.json"));
const { start } = dive("./app/mcp-server");
const width = 1280;
const height = 800;

function checkWindow() {
  const tree = execFileSync("xwininfo", ["-root", "-tree", "-stats"], {
    encoding: "utf8",
  });
  const match = tree.match(/"Board benchmark - Chromium".*? (\d+)x(\d+)\+0\+0/);
  if (
    !match ||
    !tree.includes("Width: 1280") ||
    !tree.includes("Height: 800")
  ) {
    throw Error("Board kiosk missing");
  }
  return [Number(match[1]), Number(match[2])];
}

async function isolatedDesktop() {
  const { Cua } = dive("./app/cua");
  const driver = new Cua(path.resolve(root, "vendor/linux-x64"));
  await driver.connect();
  let active = true;
  await start({
    onStop() {},
    stop() {
      active = false;
    },
    close() {
      driver.close();
    },
    async observe() {
      checkWindow();
      const state = await driver.call("get_desktop_state", {}, undefined, true);
      const image = state.content.find((block) => block.type === "image");
      if (!image?.data) throw Error("No desktop frame");
      const jpeg = execFileSync("convert", ["png:-", "jpeg:-"], {
        input: Buffer.from(image.data, "base64"),
        maxBuffer: 4194304,
      });
      return {
        app: "Board",
        image: "data:image/jpeg;base64," + jpeg.toString("base64"),
      };
    },
    async act(step) {
      checkWindow();
      if (!active || step.action !== "click") throw Error("Refused");
      return driver.call("click", {
        scope: "desktop",
        x: Math.round((step.x * (width - 1)) / 1000),
        y: Math.round((step.y * (height - 1)) / 1000),
      });
    },
  });
}

async function bridge() {
  const { Client } = dive("@modelcontextprotocol/sdk/client/index.js");
  const { StdioClientTransport } = dive(
    "@modelcontextprotocol/sdk/client/stdio.js",
  );
  const { McpServer } = dive("@modelcontextprotocol/sdk/server/mcp.js");
  const { StdioServerTransport } = dive(
    "@modelcontextprotocol/sdk/server/stdio.js",
  );
  const { z } = dive("zod");
  const client = new Client({ name: "board", version: "1" });
  const args =
    mode === "sandbox"
      ? [__filename, root, "desktop"]
      : [path.resolve(root, "bin/opendive.cjs"), "mcp"];
  await client.connect(
    new StdioClientTransport({
      command: process.execPath,
      args,
      env: process.env,
    }),
  );
  const { tools } = await client.listTools();
  for (const name of ["desktop_observe", "desktop_act"]) {
    if (!tools.some((tool) => tool.name === name))
      throw Error("Missing " + name);
  }
  const server = new McpServer({ name: "board-adapter", version: "1" });
  const window = z.literal("Board");
  let observation;
  server.registerTool("screenshot", { inputSchema: { window } }, async () => {
    observation = undefined;
    checkWindow();
    const result = await client.callTool({
      name: "desktop_observe",
      arguments: {},
    });
    if (result.isError) return result;
    const metadata = JSON.parse(
      result.content.find((b) => b.type === "text").text,
    );
    if (
      !result.content.some((b) => b.type === "image" && b.data) ||
      !metadata.observation
    ) {
      throw Error("Incomplete observation");
    }
    observation = metadata.observation;
    return { content: [{ type: "text", text: "Captured" }] };
  });
  server.registerTool(
    "click",
    {
      inputSchema: {
        window,
        x: z.number().int().min(0).lt(width),
        y: z.number().int().min(0).lt(height),
      },
    },
    async ({ x, y }) => {
      const id = observation;
      observation = undefined;
      if (!id) throw Error("Capture required");
      const [w, h] = checkWindow();
      if (x >= w || y >= h) throw Error("Click outside Board");
      return client.callTool({
        name: "desktop_act",
        arguments: {
          observation: id,
          step: {
            action: "click",
            x: Math.round((x * 1000) / (width - 1)),
            y: Math.round((y * 1000) / (height - 1)),
          },
        },
      });
    },
  );
  server.server.onclose = () => client.close();
  await server.connect(new StdioServerTransport());
}

if (!["desktop", "sandbox", "review"].includes(mode))
  throw Error("Unknown mode");
(mode === "desktop" ? isolatedDesktop() : bridge()).catch((error) => {
  console.error(error);
  process.exit(1);
});
