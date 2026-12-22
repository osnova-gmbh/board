# Fleet credentials: pushed from a vault, never stored on the machine

*Fleet step 4. Code: `board/fleet_secrets.py`, command: `scripts/fleet_secrets.py`, tests: `tests/test_fleet_secrets.py`.*

## Push credentials to a machine

The controller (the machine where the owner is signed in to the vault) reads each fleet machine's credentials
from the vault and writes them to the machine over SSH on the tailnet. Nothing on the machine can read the vault.

```sh
az login                                                      # the owner's own sign-in, on the controller only
python scripts/fleet_secrets.py push --host board-3.<tailnet>.ts.net [--host ...]
python scripts/fleet_secrets.py refresh --host board-3.<tailnet>.ts.net        # only a fresh GitHub token
```

Hosts are arguments for now; the fleet registry hands them over later. Exit code 0 when every host got its files,
1 when a host stopped (the others still run), 2 when a setting or a host name stops everything before a read.

### Settings (`board-settings.json`)

```json
"fleet": {
  "vault": "<Key Vault name>",
  "refresh_url": "",
  "ssh_user": "root",
  "board_user": "board",
  "board_home": "",
  "secret_names": {"github": "github-token", "claude": "claude-token-{machine}", "codex": "codex-auth-{machine}"}
}
```

`vault` has no default: without it the command stops with a message and reads nothing. Everything else is optional;
an empty `board_home` means the board user's home under `/home`, as `setup-server.sh` makes it.
`{machine}` is the host's first label (`board-3` for `board-3.<tailnet>.ts.net`).

### What goes where

| Vault secret | On the machine | Owner, mode | Read by |
|---|---|---|---|
| `github-token` (the interim fine-grained PAT, later an App installation token) | `~board/.config/gh/hosts.yml` | board, 600 | gh, and git through `gh auth setup-git` |
| `claude-token-<machine>` (`claude setup-token`) | `/etc/board/secrets.env` as `CLAUDE_CODE_OAUTH_TOKEN` | root, 600 | `board.service` (drop-in `board.service.d/fleet-secrets.conf` adds the `EnvironmentFile`) |
| `codex-auth-<machine>` (optional, one copy per machine) | `~board/.codex/auth.json` | board, 600 | Codex. Missing: the machine keeps its own device sign-in |

`secrets.env` keeps its other lines (such as `BOARD_MOBILE_SECRET`); only the pushed key is replaced. The Claude
token takes effect at the board's next restart (restart it when idle); the GitHub token at gh's next call.

### How values stay out of sight

- A value lives in a `Secret`: its `str()`, `repr()` and f-string are `<secret>`; only `reveal()` gives it.
- It travels to the machine on SSH's standard input, never on a command line (where `ps` and logs would see it).
- Each file is written to a temporary file in its folder with `umask 077`, given its mode and owner, then renamed:
  it is never readable by anyone else, even for a moment.
- Every line the command prints goes through a redactor that knows every value it read (and each string inside a
  JSON value), so even a machine that echoes its input back prints `<secret>`.
- Nothing is written into the repository, a log or the board's database.
- ssh runs with `BatchMode=yes` and `StrictHostKeyChecking=yes`: the host key must already be known (verified at
  provisioning). A host must be a plain DNS name, so it can't pass as an ssh option.

### The GitHub refresh timer

GitHub installation tokens last an hour. With `fleet.refresh_url` set (the controller's address on the tailnet),
`push` also installs `board-github-token.timer` on the machine: every 45 minutes it runs, as `board`,
`/usr/local/sbin/board-github-token-refresh`, which asks `<refresh_url>/github-token?host=<host>` for a fresh token
and writes `hosts.yml` (600) the same way. The machine holds no credential for this: the controller answers only the
tailnet node the token is for. Without `refresh_url` no timer is installed, and the controller refreshes with
`fleet_secrets.py refresh` (enough for the 30-day interim PAT).

### Another vault later

`VaultSource` is one method, `get(name) -> Secret` (and a `name` for messages); it raises `SecretNotFound` for a name
it doesn't hold. `KeyVaultSource` (`az keyvault secret show`) is the first implementation. An OpenBao issuer is a
second class with the same method; `push()` and the command line stay as they are.

### Not yet verified

Tested against stand-ins for `az` and `ssh`, and once over real SSH to a throwaway sshd container with the vault
stand-in (files at mode 600 with the right owner, no value in any output). Not yet verified:

- `systemctl daemon-reload` and the refresh timer on a machine with real systemd (the container had none);
- a real `az keyvault secret show` read: its output and error texts are assumed to match the stand-in's.
