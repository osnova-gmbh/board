"""Stand-in for `az keyvault secret show`: answers from the JSON vault in FAKE_VAULT and records each call in FAKE_LOG.
Never reaches Azure."""
import json
import os
import sys

args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps({"tool": "az", "argv": args}) + "\n")
if os.environ.get("FAKE_AZ_FAIL"):
    sys.stderr.write("ERROR: Please run 'az login' to setup account.\n")
    sys.exit(1)
vault = json.load(open(os.environ["FAKE_VAULT"], encoding="utf-8"))
name = args[args.index("--name") + 1]
if args[args.index("--vault-name") + 1] != vault["name"] or name not in vault["secrets"]:
    sys.stderr.write(f"ERROR: (SecretNotFound) A secret with (name/id) {name} was not found in this key vault.\n")
    sys.exit(3)
sys.stdout.write(vault["secrets"][name] + "\n")
