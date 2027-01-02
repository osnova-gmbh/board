# Verify a private Board peer

Run `uv sync` and install Chromium with `uv run playwright install chromium` if there is no system Chromium.
Run `uv run python -I scripts/verify_federation_e2e.py` from the checkout. Any failed boundary sets exit 1.
Pass any subset of `federation container inference` as positional arguments.

* Federation boots three isolated processes with fresh Ed25519 keys. A real browser sends same-origin dispatch and control requests to the Master. Direct signed HTTP carries messages to two proof peers. Their bounded arithmetic subprocesses demonstrate one execution per retry, a changed result after steering, cancellation and mirrored status. No paid engine, live fleet or gateway is involved.
* Container builds the checkout, publishes a random loopback port, uses an ephemeral bearer and creates a waiting thread so no job runs. For a build behind a private CA set `BOARD_BUILD_CA` to a PEM trust bundle. BuildKit mounts it only for dependency installation.
* Inference probes the configured service from the invoking network namespace and reports model IDs and elapsed times. A nonempty chat completion is required.

## Plan a peer

Use a separate state per peer and protect state and plan files as secrets. From the repository root, build and publish an immutable image accessible to the app. Use a dedicated vault with a tailnet enrollment key. Copy the example variables into the ignored terraform.tfvars and fill in the image, vault, secret ID, exact tailnet DNS name and allowed users. Enable MagicDNS and HTTPS certificates. Use an ephemeral enrollment key suitable for replica replacements and check the assigned DNS name after replacement.

```sh
az login
export ARM_SUBSCRIPTION_ID="$(az account show --query id -o tsv)"
cd deploy/opentofu/azure-aca
tofu init
tofu validate
tofu plan -var resource_group_name=board -var name_prefix=board-4 \
  -var expected_location=germanywestcentral -var serve_federation=true \
  -var ingress_mode=tailscale -out=peer.tfplan
```

Review the subscription, region and single-writer share before applying the saved plan. The path is an alias of the existing deployment directory. Use the original directory on checkouts without symlink support. Check that UID 10001 can create and lock the database on the mounted share. Verify persistence across a restart before routing real work.

## Pair with the Master

On each board create a separate keypair locally with `board.federation_crypto.generate_keypair(issuer=board_id)`. It returns key ID, private key and public key. Preserve existing keys and peers. Exchange only public keys and the Master key ID. Merge these fragments into each board's board-settings.json under its data directory.

```json
{"federation":{"mode":"node","board_id":"board-4","remote_host":"127.0.0.1","remote_port":7822,
 "trusted_keys":[{"key_id":"MASTER_KEY_ID","issuer_board":"board-1","public_key_b64":"MASTER_PUBLIC","role":"master"}]}}
```

```json
{"federation":{"mode":"master","board_id":"board-1","peers":{"board-4":{
 "url":"https://board-4.TAILNET.ts.net:8443","key_id":"MASTER_KEY_ID","peer_public_key_b64":"NODE_PUBLIC"}}}}
```

Keep runtime/federation-keys.json private (0600). On the node set `node_private_key_b64` to its private key. On the Master set `peers.board-4.private_key_b64` to the Master's private key. Restrict tailnet TCP 8443 to the Master and 443 to operators. Restart each Board, confirm the peer is healthy in the fleet view and verify a disposable dispatch and stop before production use.

## Reach local inference from a VPS

Run an OpenAI-compatible server on the RTX 5090 machine bound to 127.0.0.1:8000. On that machine run `tailscale serve --bg http://127.0.0.1:8000`. Allow only authorized VPS identities to reach its tailnet TCP 443. Keep the public firewall closed. Join each VPS to the same tailnet and ensure its Board process can resolve the full MagicDNS name and route to it. A userspace ingress sidecar alone does not give other containers outbound tailnet routes.

```sh
export AGENT_BOX_URL=https://agent-box.TAILNET.ts.net/v1
export AGENT_BOX_MODEL='served-model-id'
uv run python -I scripts/verify_federation_e2e.py inference
```

Inject AGENT_BOX_API_KEY from the service secret store when required. Run inside the Board network namespace. The default probe URL assumes direct private HTTP on agent-box:8000. Override it for Serve. Configure the actual OpenAI-compatible client with the same base URL, key and model. The probe variables configure only the harness. A successful probe does not select an engine in Board or prove which GPU served the request.

For a containerized VPS, export the three variables in your shell and use the bundled probe in the running Board container.

```sh
docker compose exec -T -e AGENT_BOX_URL -e AGENT_BOX_MODEL -e AGENT_BOX_API_KEY \
  board python -I scripts/verify_federation_e2e.py inference
```
