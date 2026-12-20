# Passive verification harness

Keep this folder as the executable behavioral evidence for privacy-v6. Run:

```powershell
python -B -I privacy-v6-tests/verify_v6.py
```

The parent launches both normal and optimized child Python modes. All disposable
copies, sentinels, links and junctions are confined to its own newly created local
directory, checked before cleanup and removed afterward. No native model/protocol
process, network request, prompt, reviewer or installed service is exercised.

`results.json` retains the actual results. `symlink-ci.yml` is an uninstalled
CI-ready definition for a host where actual symbolic links are supported. Add
`--require-symlinks` to require both file and directory escape probes; this fails
instead of skipping when unsupported. Do not change PC privileges to run it here.

All path/token-shaped values in test source are harmless synthetic controls.
The normal verification command reads the package's recorded index; production
use of the separate bootstrap must instead supply the trusted external digest.
