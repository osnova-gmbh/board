const { Cua } = require("/tmp/dive/app/cua");
const driver = new Cua("/tmp/dive/vendor/linux-x64");

(async () => {
  await driver.connect();
  const lines = require("node:readline").createInterface({ input: process.stdin });
  for await (const line of lines) {
    if (line === "capture") {
      const result = await driver.call("get_desktop_state", {}, undefined, true);
      if (!result.content.some(item => item.type === "image" && item.data)) {
        throw Error("Missing desktop image");
      }
    } else {
      await driver.call("click", { scope: "desktop", ...JSON.parse(line) });
    }
    console.log("ok");
  }
})().finally(() => driver.close());

