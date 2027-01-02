//! Copy to crates/fatt-plugin/examples/board.rs in the pinned fatt checkout.
use fatt_plugin::{ComputerUse, ComputerUseConfig, PluginCapability, PluginHost, PluginManifest};
use std::io::{self, BufRead};

#[tokio::main]
async fn main() {
    let mut host = PluginHost::default();
    let mut manifest = PluginManifest::new("desktop", "node");
    manifest.args = std::env::args().skip(1).collect();
    manifest.capabilities = vec![PluginCapability::McpComputerUse];
    manifest.allowed_env = ["DISPLAY", "HOME", "PATH", "XAUTHORITY"]
        .map(String::from)
        .to_vec();
    manifest.timeout_ms = Some(60000);
    host.register(manifest).await.unwrap();
    let bridge = ComputerUse::new(
        host.plugin("desktop").unwrap().clone(),
        ComputerUseConfig {
            allowed_windows: vec!["Board".into()],
            dry_run: false,
        },
    );
    for line in io::stdin().lock().lines() {
        let line = line.unwrap();
        let reply = if line == "capture" {
            bridge.screenshot("Board").await
        } else {
            let point: serde_json::Value = serde_json::from_str(&line).unwrap();
            bridge
                .click(
                    "Board",
                    point["x"].as_i64().unwrap(),
                    point["y"].as_i64().unwrap(),
                )
                .await
        };
        let result = reply.unwrap().result.unwrap();
        assert!(!result.is_error, "{}", result.output);
        println!("ok");
    }
    host.shutdown().await;
}
