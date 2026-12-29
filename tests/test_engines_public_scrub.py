"""board/engines/*.py is meant to be copied into a public repository (docs/engines.md, "Phase B"). This test fails when a
module in it carries an obvious personal path, a credential, an e-mail address or the owner's account or repository
name. Hosting-provider names are checked for the whole repository by test_vps_provider_neutrality.py, so this test
carries no such literal either. Run:  python -m pytest tests/test_engines_public_scrub.py"""
import pathlib
import re
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
ENGINES = sorted((HERE / "board" / "engines").glob("*.py"))

CHECKS = {
    "a user's home folder on Windows": re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+(?!person\b|<)[^\\/\s\"']+", re.I),
    "a user's home folder on Linux or macOS": re.compile(r"(?<![\w.~])/(?:home|Users)/(?!person\b|<|\.\.\.)[\w.-]+"),
    "the root user's home": re.compile(r"(?<![\w.~])/root/"),
    "a credential": re.compile(
        r"\b(?:ghp_|gho_|ghs_|github_pat_|sk-ant-|sk-proj-|xox[abpr]-|AKIA|AIza)[A-Za-z0-9_-]{8,}"
        r"|\bsk-[A-Za-z0-9]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
        r"|\bBearer\s+[A-Za-z0-9._~+/=-]{24,}"),
    "an e-mail address": re.compile(r"\b[\w.+-]+@(?!example\.(?:com|org)\b)[\w-]+\.(?:com|org|net|io|de|ch|ai|dev)\b"),
    "the owner's account or repository name": re.compile("osn" + "ova|enterprise" + "ai"),
    "an internal host name": re.compile(r"\b[\w-]+\.(?:internal|corp|lan|local)\b(?<!localhost\.local)"),
}


class EngineModulesAreScrubbed(unittest.TestCase):
    def test_there_are_modules_to_check(self):
        self.assertGreaterEqual(len(ENGINES), 20)

    def test_no_personal_paths_tokens_or_names(self):
        found = []
        for path in ENGINES:
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                for what, rx in CHECKS.items():
                    m = rx.search(line)
                    if m:
                        found.append(f"{path.name}:{n}: {what}: {m.group(0)!r}")
        self.assertEqual(found, [], "\n".join(found))

    def test_the_checks_catch_what_they_name(self):
        samples = {
            "a user's home folder on Windows": "C:" + "\\" + "Users" + "\\" + "alice\\x",
            "a user's home folder on Linux or macOS": "/ho" + "me/alice/x",
            "the root user's home": "/root/.ccr",
            "a credential": "ghp_" + "a" * 20,
            "an e-mail address": "alice@corp-mail.com",
            "the owner's account or repository name": "osn" + "ova-x",
        }
        for what, text in samples.items():
            with self.subTest(what):
                self.assertTrue(CHECKS[what].search(text))
        self.assertFalse(CHECKS["a user's home folder on Windows"].search("C:" + "\\" + "Users" + "\\" + "person\\.codex"))


if __name__ == "__main__":
    unittest.main()
