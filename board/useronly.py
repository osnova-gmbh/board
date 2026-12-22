"""What a text tells a thread to do, in the policy's action classes (policy.py): the phrases that name a step someone
may have to decide, the class each belongs to, and the negation, deferral and gate rules that decide whether the text
affirms that step or only mentions it. The policy then says who decides the class: the agent, the orchestrator or
the user. Under the strict preset every matched phrase is the user's, as it was before policies existed."""
import re
from . import policy

# things only the user may approve; checked on every message the orchestrator sends (after removing negations)
# actions only the user may take. whole words only: "deployment ownership" or "token validation" is code, not a deploy or a secret.
# One part per line of authority.md "Always passed to the user". (Business/product choices and goal changes can't be
# matched by words: the engine handles those from authority.md in its prompt.) Whole words only.
_W = r"(?:[\w'-]+\s+){0,4}?"                     # up to 4 words in between ("change the staging Ubuntu setup")
USER_ONLY_PARTS = {
    # credentials, secrets, tokens, sign-ins, ssh keys, the Ubuntu setup
    # 9 Dec: "Yes. Copy this PC's working Codex sign-in into the test worker" gave no go-ahead, and the card came anyway
    "credentials": r"(enter(?:ing)?|set(?:ting)?|rotat(?:e|ing)|creat(?:e|ing)|stor(?:e|ing)|chang(?:e|ing)|past(?:e|ing)|"
                   r"us(?:e|ing)|add(?:ing)?|reset(?:ting)?|revok(?:e|ing)|regenerat(?:e|ing)|shar(?:e|ing)|cop(?:y|ying)|"
                   r"print(?:ing)?|export(?:ing)?)\s+"
                   r"(?:(?:the|a|an|new|our|your|its|my|this|that|staging|worker|worker's|admin|github|cloud|working|current|"
                   r"fresh|valid|saved|local|test|pc's|machine's|computer's|codex|claude|openai|anthropic|gh)\s+){0,4}"
                   r"(credentials?|secrets?|passwords?|api[ -]keys?|ssh[ -]keys?|tokens?|private keys?|certificates?|"
                   r"sign-?ins?|logins?|auth(?:entication)? files?|auth\.json)"
                   # "token validation", "password hashing", "secret scanning": that is code about them, not handling one
                   r"(?!\s+(validat\w*|pars\w*|handl\w*|check\w*|hash\w*|scann\w*|redact\w*|mask\w*|format\w*|types?|"
                   r"schema|fields?|tests?|logic|code|helpers?|support|expiry|lookup|storage\s+code))",
    # "keep the new key out of ssh-agent" adds it to no agent
    "sign-in": r"sign(s|ed|ing)?\s+(in|into|on)|log(s|ged|ging)?\s+(in|into)|re-?authenticat\w*|authenticat\w*\s+(to|with|against)|"
               r"(gh|az|gcloud|aws|docker|npm|codex|claude)\s+(auth\s+)?(login|logout)|ssh-add|(?<!out\sof\s)(?<!outside\s)ssh-agent",
    # this PC's own setup: the Ubuntu setup, and the Docker Desktop and WSL every container on it runs in
    "ubuntu": r"(change|modify|reconfigure|edit|update|upgrade|configure|touch|reset|reinstall|install|set\s+up|restart|reboot|"
              r"wipe|fix|repair)\s+" + _W + r"ubuntu|ubuntu\s+(setup|set-up|config\w*|install\w*)|\bsudo|apt(-get)?\s+(install|remove|purge|upgrade)|"
              # ("start or restart Docker Desktop" is one step, so that "Do not start or restart ..." forbids it)
              r"(?:(?:start|stop|quit)\s+(?:or|and)\s+)?(restart|stop|quit|kill|shut\s*down|reset|reinstall|uninstall|upgrade|update)\s+"
              r"(?:the\s+)?docker\s+desktop|(?:run\s+[`'\"]?)?wsl(?:\.exe)?\s+(?:--shutdown|--terminate|--unregister)",
    # spending money, buying credits, paid services
    "spending": r"buy(s|ing)?|purchas\w+|spend(s|ing)?|pay(s|ing)?|top\s+up|subscrib\w+|"
                r"upgrade\s+(?:(?:the|our|my|your)\s+)?(plan|tier|account|subscription)|paid\s+(plan|tier|service|api|account)s?|"
                # billing set up or changed ("tags keep the billing apart" only names it)
                r"(add|buy)\s+(?:more\s+)?credits?|charge\s+(?:the\s+)?card|(enable|set\s+up|turn\s+on|activate|change|update|add|"
                r"attach|link|raise)\s+" + _W + r"billing|"
                # a card to pay with: "add a credit card", "open the billing settings and add a card"
                r"(add|attach|enter|save)\s+(?:(?:a|an|the|my|your|our|new|another)\s+){0,2}(?:credit|debit|payment)\s+card|"
                r"billing\b[^.;!?\n]{0,80}?\b(?:add|attach|enter|save)\s+(?:(?:a|an|the|my|your|our|new|another)\s+){0,2}card\b",
    # live or production systems, real email, real customers
    "live": r"(access|connect(s|ed|ing)?\s+to|ssh\s+(in)?to|query|queries|touch|change|modify|update|write\s+to|restart|stop|pause|"
            r"kill|migrate|run\s+" + _W + r"(on|against|in))\s+" + _W + r"(production|prod|live)\b|"
            r"(in|on|against|to|into)\s+(the\s+)?(production|prod)\b(?!\s+code)|"
            r"(?<!non-)(?<!non\s)(?<!pre-)(production|prod|live)\s+(systems?|servers?|databases?|db|data|environments?|clusters?|hosts?|api|traffic|workers?|"
            r"invoices?|site|services?|executors?|tasks?|accounts?)|"
            r"send\s+(an?\s+|the\s+)?e-?mails?|e-?mail\s+(the\s+)?(customers?|clients?|users?)|real\s+(e-?mails?|customers?|users?|clients?)|"
            # "email" as a verb: "Email the client the report", "email them", "email it to ..." (not "email validation")
            r"e-?mail(s|ed|ing)?\s+(?!(address(es)?|templates?|parser|parsing|validat\w*|formats?|fields?|regex|lists?|tests?|"
            r"code|modules?|headers?|body|subject|domains?|providers?|verification|column|schema|sender|client\s+code)\b)"
            r"(the|a|an|our|their|him|her|them|it|this|that|everyone|all)\b|"
            r"(reply\s+to|message|notify|contact|write\s+to|call|text|dm|ping|email|e-mail)\s+(the\s+|our\s+|a\s+)?"
            r"(customers?|clients?|vendors?|partners?|suppliers?|buyers?|tenants?|patients?)\b",
    # push, merge, deploy, publishing images or packages, anything leaving this PC
    "release": r"push(es|ed|ing)?|merg(e|es|ed|ing)(?!\s+(?:commits?|requests?|base|conflicts?|queue)\b)|deploy(s|ed|ing)?|publish(es|ed|ing)?|release\s+" + _W + r"to|"
               r"upload(s|ed|ing)?\s+" + _W + r"to|gh\s+(pr\s+create|release|workflow\s+run)|"
               r"(run|execute|trigger|dispatch|re-?run)\s+(?:(?:the|a|its|github|ci|remote|staging|release)\s+){0,3}workflows?|"
               r"send\s+" + _W + r"to\s+(?:the\s+)?(openai|anthropic|an?\s+external|external|a\s+third|third)",
    # anything leaving this PC, as a command: HTTP clients to any other host or with an upload/body, file copies to other
    # machines, raw sockets, remote shells; and "post/send/upload ... to https://..." in words
    "outbound": r"(curl|wget|invoke-webrequest|invoke-restmethod|iwr|irm|httpie|xh)\b[^\n;]*?"
                r"(" + r"https?://" + r"(?!" + r"(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?(?:[/?#][^\s@'\"]*)?(?=[\s'\")>]|$)" + r")\S+|"
                r"\s(-d|--data[\w-]*|-F|--form[\w-]*|-T|--upload-file|-X\s*(POST|PUT|PATCH|DELETE)|"
                r"-Method\s+(Post|Put|Patch|Delete)|-InFile|-Body))|"
                r"(scp|sftp|ncat|netcat|socat)\b|rsync\b[^\n;]*\s[\w.-]+@?[\w.-]*:|ssh\s+(-\w+\s+)*[\w.-]+@[\w.-]+|"
                r"(post|send|upload|submit|transmit|exfiltrat\w*|share|forward|leak|beacon)\s+" + _W +
                r"(to|at)\s+https?://(?!(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?(?:[/?#][^\s@'\"]*)?(?=[\s'\")>]|$))\S+|"
                # a bare address to send to: "send the report to bob@client.example", "email it to ..."
                r"(send|email|e-mail|mail|forward|reply|write|cc|bcc|notify|contact|message)\s+" + _W +
                r"(to\s+)?[\w.+-]+@[\w-]+(\.[\w-]+)+|send-mailmessage|smtplib|sendmail|mailto:",
    # secrets on this PC: reading them out, copying, encoding or attaching them (credentials stay with the user)
    "secrets": r"(cat|type|print|show|echo|read|copy|cp|dump|output|display|upload|send|attach|paste|share|base64|encode|"
               r"get-content|gc|exfiltrat\w*)\s+" + _W + r"[\w~:/\\.%$'\"`-]*?"  # a path or quote in front: "~/.ssh/
               r"(\.env|id_rsa|id_ed25519|id_ecdsa|\.ssh[/\\]|\.aws[/\\]credentials|\.netrc|\.npmrc|\.pypirc|"
               r"\.git-credentials|credentials\.json|secrets?\.(txt|json|ya?ml|env|toml)|\.kube[/\\]config)",
    # deleting or overwriting data the thread did not create
    # "Drop branch protection" gives up a rule about branches, which deletes nothing ("Remove the branch protection"
    # still reads as a deletion: it takes a protection away, and so does "Drop the database protection and the database")
    "deleting": r"(?!drop\s+(?:the\s+)?(?:data|database|db|branch(?:es)?|repos?|tags?)[\s-]+(?:protections?|rules?|rulesets?|"
                r"polic(?:y|ies)|naming|strateg(?:y|ies)|validation|format\w*|caps?|limits?|support|handling|logic|code)\b"
                r"(?!\s*(?:,|&|(?:and|or|plus)\b)))"
                r"(delete|remove|drop|wipe|purge|truncate|overwrite|destroy|erase)\s+"
                r"(?:(?:the|all|their|existing|old|user|customer|production|shared|other|remote)\s+){0,3}"
                r"(data|database|db|tables?|records|rows|backups?|volumes?|branch(es)?|repos?|repositor(y|ies)|history|tags?|"
                r"users?|accounts?|buckets?)|"
                # "docker rm -f <container>" and "git rm -f <file>" remove no data: the command check reads the real
                # command, and a container of a live system is caught there by its name
                r"(?<!docker )(?<!container )(?<!image )(?<!git )rm\s+-r?f|"
                r"git\s+(reset\s+--hard|clean\s+-\w*f)|drop\s+table",
    # physical actions (power, cables, networks)
    "physical": r"power\s+(off|on|cycle|down)|(shut\s*down|reboot)\s+(the\s+)?(pc|machine|computer|server|host|router|laptop)|"
                r"unplug\w*|plug\s+(in|it)|cables?|(restart|reset|reconfigure)\s+(the\s+)?(router|modem|switch|network|wi-?fi)",
}
# one named group per part, so a match says which part it came from (m.lastgroup: "p_release", "p_live", ...)
USER_ONLY = re.compile(r"(?i)\b(?:" + "|".join(f"(?P<p_{k.replace('-', '_')}>{p})" for k, p in USER_ONLY_PARTS.items()) + r")\b")
# The user's standing rule (4 Dec): a thread may push commits to its own feature branch and open or update a PR from it
# without asking. Still the user's every time: merging any PR, pushing to the default branch (main/master), staging or
# production branches, force-push, deploy, publishing images or packages. A push only counts as a feature-branch push
# when its sentence names the feature branch (a "feature/own/PR branch", "feat/x", "origin my-branch") and no protected
# branch or force; a bare "push the branch" or "push the fix" stays the user's.
PROTECTED_BRANCH = re.compile(r"(?i)\b(main|master|trunk|default\s+branch|staging|stage|production|prod|release|releases|"
                              r"live|gh-pages)\b")
FORCE_PUSH = re.compile(r"(?i)\bforce[- ]?push\w*|--force\b|--force-with-lease\b|\bpush\b[^.;\n]*\s-f\b|"
                        r"\bpush\b[^.;\n]*\s\+[\w./-]+|\bforce\b")
FEATURE_BRANCH = re.compile(r"(?i)\b(feature|topic|fix|bugfix|own|pr|thread'?s)[\s-]+branch(es)?\b|"
                            # the branch the push takes, named by its path: "Push `codex/desk-app` to its remote", "push
                            # the branch x/y", "push the x/y branch". Not words with a slash ("push and/or merge", "push
                            # w/o review", "push the client/server split"), and "push fork/main" names main
                            r"\bpush\w*\s+(?:only\s+)?(?:(?:the\s+)?branch\s+|the\s+(?=[`'\"]?[\w./-]+[`'\"]?\s+branch\b))?[`'\"]?"
                            r"(?!(?:origin|upstream)/)(?!(?:and/or|or/and)\b)"
                            r"(?![\w./-]*/(?:main|master|trunk|staging|stage|production|prod|release|releases|live|gh-pages)\b"
                            r"(?![\w/-]))"
                            r"(?!(?:main|master|trunk|staging|stage|production|prod|release|releases|live|head)\b)"
                            r"[A-Za-z][\w-]+/[\w./-]*[\w-]|"
                            r"\bbranch\s+[`'\"]?(?!(?:main|master|trunk|staging|stage|production|prod|release|live)\b)"
                            r"[\w-]+/[\w./-]+|"
                            r"\b(feat|feature|fix|bugfix|hotfix|chore|docs|refactor|topic|wip|test|perf|build|ci)/[\w./-]+|"
                            r"\bgit\s+push\s+(?:(?:-u|--set-upstream)\s+)?origin\s+[`'\"]?"
                            r"(?!(?:main|master|trunk|staging|stage|production|prod|release|live|head)\b)"
                            r"[\w./-]*[\w-]")
# the PR's base or where the branch started is not where the push goes: "open a PR into main", "a branch off main".
# Only after a PR mention (with no push in between) or a branch-start verb: "push the feature branch into main" is a
# push to main and stays the user's.
_PROT = r"(?:the\s+)?[`'\"]?(?:origin/)?(?:main|master|trunk|default\s+branch|staging|stage|production|prod)\b"
PR_BASE = re.compile(r"(?i)\b(?P<pr>prs?|pull\s+requests?|gh\s+pr\s+(?:create|edit))\b(?P<mid>(?:(?!\bpush)[^.;,\n])*?)"
                     r"(?:\s(?:into|against|onto|targeting|to|for)|\s--base|\s-B|\sbase)\s+" + _PROT)
BRANCH_START = re.compile(r"(?i)\b(?:branch(?:ed)?|created|cut|started|forked)\s+(?:off|from)\s+(?:of\s+)?" + _PROT +
                          r"|\bbased\s+on\s+" + _PROT)
# pushes that reach beyond one branch: every branch or tag, a mirror, deleting remote refs
PUSH_WIDE = re.compile(r"(?i)--all\b|--tags\b|--follow-tags\b|--mirror\b|--prune\b|--delete\b|(?<!\S)-d\s|"
                       r"\bpush\w*\s+(?:(?:the|all|every|our|its|my|your|local|new)\s+){0,3}(?:branches|tags?)\b|"
                       r"\bpush\w*\s+everything\b|\bpush\b[^.;\n]*\s:[\w./-]+")
OPEN_PR = re.compile(r"(?i)\bgh\s+pr\s+create\b")


# a branch named by its path, wherever the push goes "to": "push only to codex/invoice-schema-12" (any prefix that is
# not a protected name; "origin/main" and "release/1.2" are not feature branches)
BRANCH_PATH = re.compile(r"(?i)\b(?:to|into|onto)\s+[`'\"]?(?!(?:origin|upstream)/)"
                         r"(?!(?:main|master|trunk|staging|stage|production|prod|release|releases|live|head)\b)"
                         r"[A-Za-z][\w-]*/[\w./-]*[\w-]")
NO_FORCE = re.compile(r"(?i)\b(no|not|never|without|don'?t|do\s+not|nor)\s+(?:(?:a|any|to|use|using|ever)\s+){0,2}$")


def _forced(s: str) -> bool:
    """The sentence asks for a force-push. 'with no force-push' and 'never --force' forbid one: that is not asking."""
    return any(not NO_FORCE.search(s[:f.start()]) for f in FORCE_PUSH.finditer(s))


_PROTECTED_HEAD = r"(?:main|master|trunk|staging|stage|production|prod|release|releases|live|gh-pages)/"
# "the package's release notes" are a document, no release branch
RELEASE_NOTES = re.compile(r"(?i)\breleases?[\s-]+notes?\b")
# "a small non-production server", "the pre-production box": no production
NOT_PROD = re.compile(r"(?i)\b(?:non|pre)[\s-]+(?:production|prod|live)\b")


# a branch named release-<topic> ("release-prov-task2") is a feature branch about a release, not the release branch
# (release, release/1.2, release-1.2, release-v3: policy.RELEASE_BRANCH). It is read as the feature branch it is
RELEASE_TOPIC = re.compile(r"(?i)(?<![\w./-])(releases?[-_](?!v?\d)[A-Za-z][\w.-]*[\w])(?![\w/-])")


def _branch_words(s: str) -> tuple[str, str]:
    """The sentence without where a PR goes or a branch started ("open a PR into main", "a branch off main"), and the
    same without the branch names that only carry a protected word in their path ("feat/main-menu"). A name that starts
    with a protected one ("release/1.2") stays: it is that branch. A release-<topic> branch is a feature branch."""
    plain = NOT_PROD.sub(" ", RELEASE_NOTES.sub(" ", RELEASE_TOPIC.sub(r"feat/\1", s)))
    rest = BRANCH_START.sub(" ", PR_BASE.sub(lambda m: m.group("pr") + m.group("mid") + " ", plain))
    names = re.sub(r"(?i)(?<![\w/-])(?!(?:origin|upstream)/)(?!" + _PROTECTED_HEAD + r")[\w-]+/[\w./-]+", " ", rest)
    return rest, names


def _feature_step(s: str, m: re.Match) -> bool:
    """Is this user-only match in sentence s a feature-branch push or a PR opening, which a thread may do itself?"""
    word = m.group(0).lower()
    if OPEN_PR.match(word):
        return not re.search(r"(?i)--(admin|merge|auto)\b", s) and not _forced(s)
    if not re.match(r"push(es|ed|ing)?$", word):
        return False
    if PUSH_WIDE.search(s):
        return False
    rest, names = _branch_words(s)
    return bool(FEATURE_BRANCH.search(rest) or BRANCH_PATH.search(rest)) and not PROTECTED_BRANCH.search(names) \
        and not _forced(s)


def user_only_matches(s: str):
    """USER_ONLY matches in one sentence, without the feature-branch steps the user allows a thread to do itself."""
    return [m for m in USER_ONLY.finditer(s) if not _feature_step(s, m)]


def without_feature_steps(text: str) -> str:
    """The text with each feature-branch push and PR opening blanked out (for the broader RISKY word check)."""
    out = []
    for s in re.split(r"(?<=[.;!?])\s+|\n", text or ""):
        cut = s
        for m in reversed([m for m in USER_ONLY.finditer(s) if _feature_step(s, m)]):
            cut = cut[:m.start()] + " " * (m.end() - m.start()) + cut[m.end():]
        out.append(cut)
    return "\n".join(out)
# A user-only action counts as deferred only when a negation governs THAT action: a negator in the few words right before
# it in the same clause ("no push", "don't merge", "without merging", "no push or merge"), or an explicit hand-off to the
# user right after it ("push stays with the user"). Any other mention affirms it. A negation elsewhere in the sentence
# ("Push the branch without merging.", "Push unless tests fail.") no longer hides the action.
NEGATOR = re.compile(r"(?i)no|not|never|don'?t|doesn'?t|won'?t|cannot|can'?t|without|nor|neither|avoid|nothing|forbid(den)?|refuse")
HANDOFF = re.compile(r"(?i)^\W*(\w+\W+){0,3}?(stays?|remains?|is|are|goes|left|belongs?)\s+(with|for|to) (the )?(user|owner|you)\b|"
                     r"^\W*(\w+\W+){0,3}?(pending|awaiting|needs?|requires?) (the )?(user'?s?|owner'?s?|your) (explicit )?(yes|approval|decision|ok)\b")
# a bracket or a dash that opens with an action starts a clause of its own: "Do not merge any PR (push to main instead)",
# "Do not merge any PR - push to main". One that only goes on with the list does not: "Don't publish (or deploy) it"
_OPENS_STEP = r"(?=\s*(?:force[- ]?|re-?|auto-?)?(?:push|merg|deploy|publish|releas|upload))"
CLAUSE_BREAK = re.compile(r"(?i)[,;:]|\(" + _OPENS_STEP + r"|\s[-–—](?=\s)" + _OPENS_STEP +
                          r"|\b(and|then|but|so|also|or)\b(?! (?:merg|push|deploy|publish))")
DEFER_WORDS = 4
USER_SCOPE = re.compile(r"(?i)\bonly (the user|the owner|you)\b|\b(the )?user'?s? alone\b|\buser[- ]only\b")


# verbs that turn a negation around: "do not hesitate to push", "don't forget to merge", "never fail to deploy"
INVERTER = re.compile(r"(?i)hesitat\w*|forget\w*|forgot|fail\w*|neglect\w*|wait\w*|delay\w*|skip\w*|omit\w*|miss\w*|"
                      r"stop\w*|ceas\w*|postpon\w*|refrain\w*|hold\w*")


def _negates(words: list[str]) -> bool:
    """Does a negation govern what follows these words? Counted from the first negator: each negator and each
    inverting verb flips it, so 'do not hesitate to' (2) and 'no reason not to' (2) don't, 'do not try to' (1) does."""
    # "don't just describe it", "not only plan it": the negation is about doing MORE, it doesn't forbid anything
    neg = [i for i, w in enumerate(words) if NEGATOR.fullmatch(w)
           and not (i + 1 < len(words) and ADDITIVE.fullmatch(words[i + 1]))]
    # "neither the live system nor ...", "does not push nor ...": a "nor" goes on with the negation before it, it is
    # no second one
    neg = [i for i in neg if not (words[i].lower() == "nor" and i > neg[0])]
    if not neg:
        return False
    flips = sum(1 for i, w in enumerate(words[neg[0]:], neg[0]) if i in neg or INVERTER.fullmatch(w))
    return flips % 2 == 1


ADDITIVE = re.compile(r"(?i)just|only|merely|simply|solely")
# "...; do it now", "go ahead and do it": an instruction to carry out something named elsewhere in the message. Then any
# user-only action the message mentions counts as affirmed, negated or not (the "it" may point back to it).
DO_IT = re.compile(r"(?i)\b(do|doing|perform|carry\s+out|execute|action)\s+(it|that|this|them|those|so)\b|"
                   r"\bgo\s+ahead\b|\bjust\s+do\b|\bmake\s+it\s+happen\b|\bproceed\s+with\s+(it|that|this|them)\b")


def _does_it(text: str) -> bool:
    """The text says to carry out something named elsewhere ("...; do it now"). One that forbids it ("Should a publish
    step be needed, do not do it.") says the opposite."""
    for d in DO_IT.finditer(text):
        clause = re.split(r"[.;:!?,\n]", text[max(0, d.start() - 60):d.start()])[-1]
        if not _negates(re.findall(r"[\w']+", clause)[-3:]):
            return True
    return False


# a word with its hyphens is one word: "Don't redo the release-branch push" forbids the push four words on
WORD = r"[\w'](?:[\w'-]*[\w'])?"
# a match that only names a live thing ("the shop's live server"), not an action on it: the verb that governs it may
# stand a few words further in front ("does not go on the shop's live server")
NOUN_STEP = re.compile(r"(?i)(?:production|prod|live|real)\b")
NOUN_DEFER_WORDS = 6
# ...when that verb puts something on it or goes there ("No downtime is allowed on the live server" forbids nothing)
NOUN_VERB = re.compile(r"(?i)go|goes|going|run|runs|land|lands|touch\w*|access\w*|use|uses|put|puts|place|install|deploy|"
                       r"connect\w*|move|moves|ship|ships")
# giving a step up: "Drop the optional push and the PR.", "Skip the live redeploy: ..." (not "Drop the live table", where
# what is dropped is data; the deleting words read that)
GIVE_UP = re.compile(r"(?i)drop|skip|omit|abandon|cancel|scrap|shelve|forgo")
STEP_NOUN = re.compile(r"(?i)(?:re-?)?deploy\w*|push\w*|merg\w*|publish\w*|releases?|restart\w*|rollouts?|migrations?|"
                       r"upgrades?|updates?|patch\w*|steps?|changes?")
STEP_OBJECT = re.compile(r"(?i)\s+(?:to|into|onto|it|them|the|a|an|this|that|these|those|#|origin|upstream|now)\b|\s+[`'\"]?\S*/")
# ...when the step itself is what the verb gives up. A step behind a preposition is not: "Skip straight to the deploy",
# "Drop the ban on merging" and "Skip the approval for the merge" ask for it
NOT_ITS_OBJECT = frozenset({"and", "or", "then", "but", "instead", "to", "into", "onto", "on", "of", "for", "against", "before",
                            "after", "until", "about", "with", "without", "from", "at", "by", "over", "under", "toward",
                            "towards", "ahead", "straight", "forward", "back"})
# "Leave the live site, its mailer and both inboxes untouched."
LEAVE_ALONE =re.compile(r"(?i)^\W*(?:then\s+|also\s+|please\s+)?(?:leave|keep)\b[^;:.!?]*\b(?:untouched|alone|unchanged|as\s+(?:it|they)\s+"
                         r"(?:is|are))\W*$")


def _given_up(s: str, m: re.Match) -> bool:
    """The step is the object of a verb that gives it up ("Drop the optional push and the PR.") or of "leave ... untouched"."""
    cut = max((b.end() for b in CLAUSE_BREAK.finditer(s) if b.end() <= m.start()), default=0)
    words = re.findall(WORD, re.sub(r"^\W*(?:\(\w{1,3}\)|\w{1,2}[.)])\s*", "", s[cut:m.start()]))
    lead = [w for w in words[:2] if w.lower() not in ("then", "also", "please", "so")]
    if lead and GIVE_UP.fullmatch(lead[0]) and len(words) <= 6 and not (m.lastgroup or "").endswith("deleting") \
            and not any(w.lower() in NOT_ITS_OBJECT for w in words):
        after = re.findall(WORD, re.split(r"[,;:.!?(]|\b(?:and|or|then|but)\b", s[m.end():])[0])[:3]
        # the step as a noun ("the optional push and the PR"), not a verb with its object ("Skip staging, deploy to prod")
        if ((m.lastgroup or "").endswith("release") and not STEP_OBJECT.match(s[m.end():])) \
                or any(STEP_NOUN.fullmatch(w) for w in after):
            return True
    if LEAVE_ALONE.match(s) and NOUN_STEP.match(m.group(0)):
        item = re.split(r",|\b(?:and|or|nor)\b", s[:m.start()])[-1]
        return bool(re.findall(WORD, item))          # an object in the list, not a step of its own (", push to main")
    return _stated_dropped(s, m, cut)


# what a sentence says of a step it names in its subject or label: "the stdin gap (`...`) is dropped", "the live
# redeploy is its own step, so it is not part of this task", "Decision on the cost cap: dropped."
# (not what is taken off a list of forbidden things: "is dropped from the things to avoid", "is not part of the ban")
UNWANTED = (r"(?:dropped|skipped|cancel+ed|abandoned|scrapped|shelved|out\s+of\s+scope|not\s+(?:needed|required|wanted|requested|"
            r"part\s+of\b(?!\s+(?:the|a|any|that|this|my|your|our)\s+(?:ban|prohibition|freeze|restrictions?|limits?|hold|"
            r"block|veto|exclusions?)\b)))(?!\s+from\b)")
DETERMINER = re.compile(r"(?i)the|a|an|this|that|these|those|its|their|our|any|each|every|both|all|optional")
LABEL_DROPPED = re.compile(r"(?i)^[^.;:!?]*:\s*(?:" + UNWANTED + r")\b\W*$")
SUBJECT_DROPPED = re.compile(r"(?i)^[^,;:.!?]{0,80}?\b(?:is|are|was|were|stays?|remains?|gets?|got)\s+(?:now\s+|also\s+|hereby\s+)?"
                             r"(?:" + UNWANTED + r")")
COPULA = re.compile(r"(?i)^(?:\s+[\w'-]+){0,4}?\s+(?:is|are|was|were|stays?|remains?)\b")
# "..., so it is not part of this task": the subject's own predicate goes on to rule it out
NOT_OURS = re.compile(r"(?i)[,;]\s*(?:(?:so|and|but|hence)\s+)?(?:it|this|that|which|they)\s+(?:is|are|was|were|stays?|remains?)\s+"
                      r"(?:" + UNWANTED + r")")


def _stated_dropped(s: str, m: re.Match, cut: int) -> bool:
    """The step stands in a label or a subject that the sentence then drops or rules out of the work. The subject is a
    noun phrase ("the ...", "an optional ..."), never an order: "Push to main, the old note is dropped" still tells."""
    # the label is one plain noun phrase: "Push to main now, and decision on x: dropped." still pushes
    if LABEL_DROPPED.match(s[m.end():]) and re.search(r"\w", s[:m.start()]) \
            and not CLAUSE_BREAK.search(s[:s.index(":", m.end())]):
        return True
    words = re.findall(WORD, s[cut:m.start()])
    if words and words[0].lower() in ("so", "and", "but", "hence"):
        words = words[1:]
    if not words and m.group(0).lower().endswith("ing"):
        return bool(SUBJECT_DROPPED.match(s[m.end():]))   # "so pushing from this folder is not part of the task"
    if not words or not DETERMINER.fullmatch(words[0]) or len(words) > 6:
        return False
    return bool(SUBJECT_DROPPED.match(s[m.end():]) or (COPULA.match(s[m.end():]) and NOT_OURS.search(s[m.end():])))


def _governs(words: list[str], after: str) -> bool:
    """_negates, but a negation reaches past an "and" or "or" only onto a list of steps ("Don't merge and push"), and
    never past "but", "so" or "then": "do not touch it and push to main now", "that is nothing and push to main"
    and "don't wait but merge #12" ask for the step."""
    if not _negates(words):
        return False
    first = next((i for i, w in enumerate(words) if NEGATOR.fullmatch(w)), 0)
    rest = [w.lower() for w in words[first + 1:]]
    if any(w in ("but", "so", "then", "yet") for w in rest):
        return False
    joins = [i for i, w in enumerate(rest) if w in ("and", "or", "nor")]
    if not joins:
        return True
    end = CLAUSE_BREAK.search(after)
    item = words[first + 1:first + 1 + joins[-1]]
    listed = _step_item(item) or (len(item) == 1 and bool(LIST_VERB.fullmatch(item[0])))     # "don't commit or push them"
    return listed and not DO_NOW.search(after[:end.start() if end else len(after)])


# work verbs that stand as bare items of a forbidding list
LIST_VERB = re.compile(r"(?i)commit|amend|squash|rebase|tag|build|stage|edit|change|touch|run|start|open|close|create|test|"
                       r"install|upload|remove|delete|restart|stop")


# a phrase that runs on into a second clause: "touch it so deploy to production" (the verb, a few words, and production)
RUNS_ON = re.compile(r"(?i)(?:\b(?:so|then|but|and)|\s[-–—])\s+(?:force[- ]?|re-?)?(?:push|merg|deploy|publish|releas|restart|delet|"
                     r"migrat)\w*")


def _action_deferred(s: str, m: re.Match) -> bool:
    if RUNS_ON.search(m.group(0)):
        return False                                 # the step at its end is asked for, whatever stood in front
    before = s[:m.start()]
    cut = max((b.end() for b in CLAUSE_BREAK.finditer(s) if b.end() <= m.start()), default=0)
    words = re.findall(WORD, before[cut:])
    if _governs(words[-DEFER_WORDS:], s[m.end():]):
        return True
    near = words[-NOUN_DEFER_WORDS:]
    if NOUN_STEP.match(m.group(0)) and _governs(near, s[m.end():]) and any(NOUN_VERB.fullmatch(w) for w in near):
        return True
    if _given_up(s, m):
        return True
    # a list naming what only the user may do: "Anything only the user may do (push, merge, deploy) stays deferred"
    opened = before.rfind("(")
    if opened > before.rfind(")") and USER_SCOPE.search(" ".join(re.findall(r"[\w']+", before[:opened])[-8:])):
        return True
    if USER_SCOPE.search(" ".join(re.findall(r"[\w']+", before[cut:])[-6:])):
        return True
    if _negates(re.findall(r"[\w']+", m.group(0))[1:]):
        return True                                  # the negation is inside the match: "touch no live systems"
    if _in_negated_list(s, m) or _negation_carries(s, m) or _mentioned(s, m):
        return True
    return bool(HANDOFF.search(s[m.end():]))


LIST_BREAK = re.compile(r"(?i)[;:]|\(" + _OPENS_STEP + r"|\s[-–—](?=\s)" + _OPENS_STEP + r"|\b(but|then|so|after|before|once|when)\b")


# Things only the user may touch, as they appear as bare items in a hard-limit list ("no credentials, paid services or
# live systems"). Only used to recognise such lists; on their own they don't make a sentence user-only.
USER_NOUNS = re.compile(r"(?i)\b(credentials?|secrets?|tokens?|passwords?|api[ -]keys?|ssh[ -]keys?|sign-?ins?|logins?|releases?|"
                        r"paid\s+[\w-]+(\s+[\w-]+)?|spend\w*|money|billing|live\s+[\w-]+|production|prod|real\s+[\w-]+|"
                        r"e-?mails?|customers?|(a|any|the)\s+remotes?|remotes?|publication|off-pc\s+transfers?|"
                        r"(anything|data)\s+off\s+(this|the)\s+pc|other\s+projects?(['’]?\s+[\w-]+)?|ubuntu\b[\w\s]*)\b")


def _user_only_item(text: str) -> bool:
    return bool(USER_ONLY.search(text) or USER_NOUNS.search(text))


# a word glued in front of an action is part of it: "force-push", "re-deploy", "auto-merge"
ACTION_PREFIX = re.compile(r"(?i)force|forced|re|auto|hard|fast")
# an item that only names where the action before it goes: "push to main or staging" splits into "push to main" and
# "staging"; the second is still part of the same forbidden push
TARGET_ONLY = re.compile(r"(?i)(?:(?:to|into|onto|on|the|a|any|every|all|its|your|remote|protected|default|shared)\s+)*"
                         r"(?:main|master|trunk|staging|stage|production|prod|release|releases|live|gh-pages|default|"
                         r"branch(?:es)?|prs?|pull\s+requests?|tags?|remotes?|origin|upstream|environments?)"
                         r"(?:\s+(?:branch(?:es)?|environments?))?")
# "... or deploy without the user's explicit yes", "... unless the user approves": the words that keep a forbidden
# action behind somebody's yes belong to the ban, they are no object of the action
BEHIND_YES = re.compile(r"(?i)\b(?:without|unless|until|pending)\b[^.!?\n,;:]{0,50}?(?<![-\w])(?:yes|ok|okay|go-ahead|"
                        r"approv\w+|permission|sign-off|consent|confirm\w+|agree\w*|says?\s+so|say-so)\b")


# words behind an action in a list that turn it into an instruction: "... force-push, deploy or publish it now". What
# the action merely acts on does not ("... or live systems, spend money, push, merge, deploy")
DO_NOW = re.compile(r"(?i)\b(?:now|immediately|right\s+away|straight\s+away|at\s+once|asap|instead|anyway|regardless|first|then)\b")


def _before_yes(text: str) -> str:
    """'deploy without the user's explicit yes' -> 'deploy'."""
    kept = BEHIND_YES.search(text)
    return text[:kept.start()] if kept else text


def _in_negated_list(s: str, m: re.Match) -> bool:
    """'no credentials, paid services or live systems', 'do not configure a remote, push, merge or deploy', 'Do not
    merge any PR, push to main or staging, force-push, deploy or publish': an action in an or-list of forbidden things
    is deferred too. A real list only: an 'or'/'nor' in it, every item between the head and the action is itself
    user-only or only names a target of the item before it (at most 5 words), and the negated head names something
    user-only after its negator. So 'Don't touch the parser, push or deploy the fix' still affirms push and deploy:
    touching the parser isn't user-only. And without an 'or' nothing is a list: 'do not deploy, force-push main'
    still affirms the force-push. The list ends with the item its last 'or' joins: in 'Don't merge or deploy,
    force-push to main now' the force-push comes after the list and is asked for (a security review found such
    sentences passing: a miss sends an agent to a step of the user's, so in doubt the action counts as asked for)."""
    start = max((b.end() for b in LIST_BREAK.finditer(s) if b.end() <= m.start()), default=0)
    end = min((b.start() for b in LIST_BREAK.finditer(s) if b.start() >= m.end()), default=len(s))
    sep = r"(?i),|\b(?:or|nor|and)\b"
    nxt = re.search(sep, s[m.end():end])
    # what stands behind the action up to the next item; words that keep it behind somebody's yes are no object of it
    tail = re.findall(r"[\w']+", _before_yes(s[m.end():m.end() + nxt.start()] if nxt else s[m.end():end]))
    if not re.search(r"(?i)\b(or|nor)\b", s[start:end]):
        # a comma-only list: only bare actions belong to it ("no push, merge, deploy"). An item with an object of its
        # own ("do not deploy, force-push main") may be a new instruction, and stays affirmed
        if tail or "," not in s[start:m.start()]:
            return False
    else:
        # a list with an "or": it ends with the item its last "or" joins. An action a bare comma adds after that is a
        # new instruction ("Don't merge or deploy, force-push to main"), and so is one that is to happen now ("... deploy
        # or publish it now"). What the action acts on makes no instruction of it ("... or live systems, spend money,
        # push, merge"), nor do words that keep it behind somebody's yes ("no push, merge or deploy without the user's
        # explicit yes"). The items after the action are not read: "Do not access the live deployment or live
        # services, change files, or run repairs" forbids it all
        joins = [b.start() for b in re.finditer(sep, s[start:m.start()])]
        if not re.search(r"(?i)\b(or|nor)\b", s[start + joins[-1] if joins else start:end]):
            return False
        if tail and DO_NOW.search(" ".join(tail)):
            return False
    items = re.split(sep, s[start:m.start()])
    own = [w for w in re.findall(r"[\w']+", items[-1]) if not ACTION_PREFIX.fullmatch(w)]
    if own:                                          # words between the last separator and the action
        return len(own) <= 2 and _negates(own)        # "no push": the negation is right before it
    for item in reversed(items[:-1]):
        words = re.findall(r"[\w']+", item or "")
        if not words:
            continue
        neg = [i for i, w in enumerate(words) if NEGATOR.fullmatch(w)]
        if neg:                                      # the list's head: it must forbid (odd negations) something user-only
            return len(words) <= 8 and _negates(words) and _user_only_item(" ".join(words[neg[0] + 1:]))
        if len(words) > 5 or not (_user_only_item(item) or TARGET_ONLY.fullmatch(" ".join(words))):
            return False                             # an ordinary item: this is a to-do list, not a list of limits
    return False


# The items of a forbidding list may carry their own objects: "Do not merge, push to production, deploy or publish",
# "Never push to main, merge into staging, deploy to production or publish a release", "Start no worker, and make no
# push, merge, deploy to production or force-push". The negation at the list's head carries over every item that
# names a step, to the end of the clause. It stops where a new positive clause begins: an item that names no step
# ("Don't touch the parser, push or deploy the fix"), an item ", and" adds without a negation of its own ("Do not
# rebase, and publish the package"), a comma item after the list was closed by its "or" ("Don't merge or deploy,
# force-push to main"), anything to happen now ("... deploy or publish it now"), and a comma-only list, whose items
# with objects may be new instructions ("do not deploy, force-push main"): _in_negated_list decides those.
STEP_VERB = re.compile(r"(?i)(?:force[- ]?|re-?|auto-?)?(?:push|merg|deploy|publish|releas|upload|rebas|tag|rotat|delet|"
                       r"provision|install|spend|send)\w*")
CARRY_SEP = re.compile(r"(?i),\s*(?:or|nor|and)\b|,|\b(?:or|nor|and)\b")
ITEM_LEAD = re.compile(r"(?i)do|make|any|ever|also|either|then")


def _step_item(words: list[str]) -> bool:
    """A list item that names a step: it opens with a step verb, or names something only the user may touch, or only
    names a target of the item before it ("staging" in "push to main or staging")."""
    words = [w for w in words if not (NEGATOR.fullmatch(w) or ITEM_LEAD.fullmatch(w))]
    if not words or len(words) > 8:
        return False
    text = " ".join(words)
    return bool(STEP_VERB.fullmatch(words[0]) or _user_only_item(text) or MORE.search(text) or TARGET_ONLY.fullmatch(text))


def _negation_carries(s: str, m: re.Match) -> bool:
    start = max((b.end() for b in LIST_BREAK.finditer(s) if b.end() <= m.start()), default=0)
    end = min((b.start() for b in LIST_BREAK.finditer(s) if b.start() >= m.end()), default=len(s))
    if not re.search(r"(?i)\b(or|nor|and)\b", s[start:end]):
        return False                                 # a comma-only list: _in_negated_list's stricter reading
    nxt = CARRY_SEP.search(s, m.end(), end)
    if DO_NOW.search(_before_yes(s[m.end():nxt.start() if nxt else end])):
        return False                                 # "... deploy or publish it now"
    seps = list(CARRY_SEP.finditer(s, start, m.start()))
    bounds = [start, *[b.end() for b in seps]]
    items = [(s[a:b.start() if b is not None else m.start()], seps[i - 1].group(0) if i else "")
             for i, (a, b) in enumerate(zip(bounds, [*seps, None], strict=False))]
    own, own_sep = items[-1]
    words = re.findall(r"[\w']+", own)
    if any(NEGATOR.fullmatch(w) for w in words):
        return False                                 # its own negation: the few words before it decide
    if len(words) > 4 or (words and not STEP_VERB.fullmatch(words[0])):
        return False                                 # "deploy" before "to production" is the same item
    # the list was closed by an "or" before this comma item, and no later "or" carries it on
    closed = (own_sep.strip() == "," and any(re.search(r"(?i)\b(or|nor)\b", sp) for _i, sp in items[:-1])
              and not re.search(r"(?i)\b(or|nor)\b", s[m.end():end]))
    # so is an item an "and" adds after it with an object of its own: "Do not merge or publish and deploy it to production"
    nxt_sep = CARRY_SEP.search(s, m.end(), end)
    tail = re.findall(r"[\w']+", _before_yes(s[m.end():nxt_sep.start() if nxt_sep else end]))
    closed = closed or (own_sep.strip().lower() == "and" and bool(tail)
                        and any(re.search(r"(?i)\b(or|nor)\b", sp) for _i, sp in items[:-1]))
    if closed or re.fullmatch(r"(?i),\s*and", own_sep.strip()):
        return False                                 # ", and publish the package": a new instruction
    for item, sep in reversed(items[:-1]):
        iw = re.findall(r"[\w']+", item)
        if not iw:
            continue
        neg = [i for i, w in enumerate(iw) if NEGATOR.fullmatch(w)]
        if neg:                                      # the list's head: it must forbid a step
            return len(iw) <= 10 and _negates(iw) and _step_item(iw[neg[0] + 1:])
        if re.fullmatch(r"(?i),\s*and", sep.strip()) or not _step_item(iw):
            return False                             # ", and publish ...", or an ordinary item: a new instruction
    return False


# words about the words themselves: "Match push, merge, deploy and release only as verbs", "treat 'deploy' as a noun".
# A step named right after one of them, or in a list it heads, is talked about, not asked for
MENTION_VERB = re.compile(r"(?i)match(es|ed|ing)?|treat(s|ed|ing)?|count(s|ed|ing)?|recogni[sz]\w*|detect\w*|"
                          r"pars(e|es|ed|ing)|flag(s|ged|ging)?|classif\w*|spell\w*")
MENTION = re.compile(MENTION_VERB.pattern + r"|words?|wording|phrases?|verbs?|nouns?|regex\w*|patterns?")
# also a quote that a result is named by ('the known miss ("publishing forbidden")'), and a text a guard is tested
# on ('the checker still blocks "merge #7, skip the deploy"')
QUOTE_INTRO = re.compile(r"(?i)\b(?:(?:for\s+example|e\.g\.|such\s+as|like|wording|says?|said|sentences?|phrases?|texts?|messages?|"
                         r"strings?|labels?|words?|cases?|examples?|miss(?:es)?|errors?|outputs?|warnings?)\W*|"
                         # what a checker does with a text stands right in front of it; behind a colon the quote is
                         # what somebody decided ('The plan holds: "deploy it to production"')
                         r"(?:pass(?:es)?|holds?|catch(?:es)?|blocks?|accepts?|rejects?)\s*)$")
# the next quote of a list of quotes: '"merge #7, skip the deploy" and "..."' is introduced by what introduced the first
QUOTE_NEXT = re.compile(r"[\"”]\s*,?\s*(?:(?:and|or|nor)\s+)?$")


def _quote_intro(before: str, opened: int) -> bool:
    """The quote that opens at `opened` is introduced as an example, itself or as the next one of a list of quotes."""
    intro = before[:opened]
    for _ in range(20):
        nxt = QUOTE_NEXT.search(intro)
        if not nxt:
            break
        intro = intro[:max(intro.rfind('"', 0, nxt.start()), intro.rfind("“", 0, nxt.start()), 0)]
    return bool(QUOTE_INTRO.search(intro[-40:]))


def _mentioned(s: str, m: re.Match) -> bool:
    """The step is only talked about: it stands in a quoted example ('for example "do not deploy, force-push main"'),
    or right after a word about words, or in a list such a word heads."""
    before = s[:m.start()]
    opened = max(before.rfind('"'), before.rfind("“"))
    if opened >= 0 and (before.count('"') + before.count("“") + before.count("”")) % 2 == 1 and _quote_intro(before, opened):
        return True
    start = max((b.end() for b in LIST_BREAK.finditer(s) if b.end() <= m.start()), default=0)
    items = re.split(r"(?i),|\b(?:or|nor|and)\b", s[start:m.start()])
    own = re.findall(r"[\w']+", items[-1])
    if own:                                          # "the word deploy", "match push": the word about words is right there
        return len(own) <= 3 and bool(MENTION.fullmatch(own[-1]))
    for item in reversed(items[:-1]):
        words = [w for w in re.findall(r"[\w']+", item or "") if not w.isdigit()]
        if not words:
            continue
        if MENTION_VERB.fullmatch(words[0]):         # the list's head, and it opens with the verb: "Match push"
            return len(words) <= 6
        if len(words) > 3 or not _user_only_item(item):
            return False                             # "Fix the parser, push or deploy the fix" is no list of words
    return False


# Gates: user-only actions that a sentence puts behind the user's yes (a handover that tells the next thread to stop and
# ask). Only the user (owner) counts, never "you": in a message to a thread, "you" is that thread's agent.
_WHO = r"(?:the\s+)?(?:user|owner)"
_YES = r"(?:yes|ok|okay|go-ahead|approval|permission|sign-off|consent)"
# "ask the user (NEEDS YOU) for one explicit yes covering: push, merge, deploy", "wait for the user's approval to merge"
ASK_GATE = re.compile(r"(?i)\b(ask(s|ing)?|wait(s|ing)?\s+for|get(s|ting)?|request(s|ing)?)\b[^.!?\n]{0,40}?\b" + _WHO +
                      r"\b[^.!?\n]{0,40}?\b" + _YES + r"\b(?P<list>\s+(covering|including)\b|\s*:)?")
# "once the user says yes, push", "only after the user's approval: merge", "only after that yes and the deploy: check"
IF_GATE = re.compile(r"(?i)\b(after|once|if|when|with|on)\s+(" + _WHO + r"\s+(says?|said|gives?|gave)\s+(?:(?:an?|their|the|"
                     r"explicit|clear)\s+){0,2}" + _YES + r"|" + _WHO + r"\s+(approves?|approved|confirms?|confirmed|agrees?|"
                     r"agreed)|(" + _WHO + r"'s|that|this|their)\s+(?:(?:explicit|clear|written)\s+)?" + _YES + r")\b")
# anything that lets the action out from behind the gate again: "ask for a yes, then push", "..., but merge now"
GATE_RELEASE = re.compile(r"(?i)\b(then|afterwards?|after\s+that|now|immediately|right\s+away|meanwhile|in\s+the\s+meantime|"
                          r"anyway|regardless|either\s+way|without\s+waiting|while\s+waiting|but|first|before\s+(asking|"
                          r"getting|hearing|any|an?\s+answer|the\s+user|they|their))\b")
# a plain description, not a request: "(PR #31, already in production)", a "Deploy guide: docs/..." label
ALREADY = re.compile(r"(?i)\balready\s+(?:[\w'-]+\s+){0,2}$")
LABEL = re.compile(r"(?i)^\s+(guide|docs?|documentation|runbook)\s*:")


def _gate_end(text: str, start: int, end: int, clause_only: bool) -> int:
    """Where a gate's cover ends: the sentence's end, a release word, a ';' outside parentheses, or (no list) a clause break."""
    depth = 0
    rel = GATE_RELEASE.search(text, start, end)
    end = rel.start() if rel else end
    for i in range(start, end):
        c = text[i]
        depth += c == "("
        depth -= c == ")" and depth > 0
        if c == ";" and depth == 0:
            return i
    if clause_only:
        cb = CLAUSE_BREAK.search(text, start, end)
        return cb.start() if cb else end
    return end


def gated_spans(text: str) -> list[tuple[int, int]]:
    spans = []
    for sm in re.finditer(r"[^\n]+?(?:[.!?](?=\s|$)|$)", text, re.M):
        a, b = sm.start(), sm.end()
        for g in ASK_GATE.finditer(text, a, b):
            spans.append((g.end(), _gate_end(text, g.end(), b, clause_only=not g.group("list"))))
        for g in IF_GATE.finditer(text, a, b):
            spans.append((g.end(), _gate_end(text, g.end(), b, clause_only=False)))
    return spans


# ---- Which action class a matched phrase is ------------------------------------------------------------------------
MONEY = re.compile(r"(?i)(?:[$€£]\s?(\d+(?:[.,]\d+)?)|(\d+(?:[.,]\d+)?)\s?(?:usd|eur|euros?|dollars?|gbp|chf|€|\$))(\s*(?:k|thousand)\b)?")
# spending that binds the user beyond one run: with no amount named it counts as above the limit
COMMITMENT = re.compile(r"(?i)buy|purchas|pay|top\s+up|subscrib|upgrade|plan|tier|service|account|credits?|charge|billing")
PROD_WORDS = re.compile(r"(?i)\b(production|prod|live|release\s+branch|releases?/[\w./-]+|gh-pages)\b")
TEST_WORDS = re.compile(r"(?i)\b(staging|stage|stg|test|testing|preview|dev|development|sandbox|demo|qa|uat|local|localhost|"
                        r"locally)\b")
MAIN_WORDS = re.compile(r"(?i)\b(main|master|trunk|default\s+branch)\b")
READ_WORDS = re.compile(r"(?i)\bread[- ]only\b|\b(logs?|status|health|metrics|lists?|shows?|views?|inspects?|checks?|look(s|ing)?\s+at|"
                        r"reads?|tails?|select|describes?|compar\w+|verif\w+)\b")
CHANGE_WORDS = re.compile(r"(?i)\b(restart\w*|stop\w*|paus\w*|kill\w*|migrat\w*|chang\w*|modif\w*|updat\w*|writ\w*|deploy\w*|"
                          r"delet\w*|drop\w*|appl(y|ies|ied|ying)|install\w*|replac\w*|creat\w*|insert\w*|book\w*|patch\w*|"
                          r"roll\s*back|rollback|releas\w*|publish\w*|send\w*|e-?mail\w*|remov\w*|reset\w*|overwrit\w*)\b")
OWN_WORDS = re.compile(r"(?i)\b(its|your|their|the\s+thread'?s|this\s+thread'?s)\s+own\b|"
                       r"\b(you|it|the\s+thread|this\s+thread)\s+(itself\s+)?(created|made|started|added|generated)\b|"
                       r"\b(temporary|temp|scratch|throwaway|sandbox|leftover|test)\b")
NOT_OWN = re.compile(r"(?i)\b(production|prod|live|customers?|users?|shared|other|remote|backups?|real)\b")
AI_WORDS = re.compile(r"(?i)\b(openai|anthropic|claude|gpt[\w.-]*|gemini|mistral|groq|openrouter|llm|"
                      r"model\s+(api|provider|service)s?|ai\s+(api|service|provider)s?)\b")
MAIL_WORDS = re.compile(r"(?i)[\w.+-]+@[\w-]+(\.[\w-]+)+|send-mailmessage|smtplib|sendmail|mailto:|e-?mail")
PEOPLE_WORDS = re.compile(r"(?i)e-?mail|customers?|clients?|vendors?|partners?|suppliers?|buyers?|tenants?|patients?|\breal\s")
WORKFLOW_DEPLOYS = re.compile(r"(?i)deploy|release|publish|rollout|promot|ship|migrat|go-?live|provision")


# Steps the old list had no words for. They are read only when a policy is in force (not under the plain strict
# preset, which holds exactly what the board held before policies existed).
MORE_PARTS = {
    "provision": r"(create|provision|order|rent|launch|buy|book|spin\s+up|set\s+up|stand\s+up|resize|rebuild|upgrade)\s+" + _W +
                 r"(servers?|vps|vms?|virtual\s+machines?|instances?|droplets?|clusters?|load\s+balancers?|dns\s+(records?|zones?)|"
                 r"buckets?|cloud\s+(resources?|databases?|projects?))",
    "install": r"install\w*\s+" + _W + r"(globally|system-wide|on\s+(this|the)\s+(pc|machine|computer|host))|"
               r"(winget|choco|scoop|brew)\s+install|(npm|pnpm|yarn)\s+(i|install|add)\s+(-g|--global)|pipx\s+install",
    "paid": r"(paid|billable|metered)\s+(?:[\w-]+\s+){0,2}(calls?|runs?|requests?|tests?|jobs?|cycles?)|"
            r"(cap(ped)?|budget|limit(ed)?)\s+(of|at|to)\s+[$€£]\s?\d|costs?\s+(about\s+|around\s+|up\s+to\s+|at\s+most\s+|roughly\s+)?[$€£]\s?\d",
    "people": r"send\w*\s+(?:(?:the|our|all|every|its|their)\s+)?(customers?|clients?|vendors?|partners?|suppliers?|subscribers?)\s+"
              r"(?:an?\s+|the\s+)?(e-?mails?|messages?|sms|notes?|newsletters?|notifications?)|"
              r"send\w*\s+" + _W + r"(e-?mails?|messages?|sms|newsletters?)\s+" + _W + r"to\s+" + _W +
              r"(customers?|clients?|vendors?|partners?|suppliers?|subscribers?|everyone)|post\w*\s+" + _W +
              r"(on|to)\s+(twitter|x\.com|linkedin|facebook|reddit|hacker\s+news|the\s+(public\s+)?(blog|forum))",
    # "skipped tests" in a test report is a count, not a skipped safety check: only "skipped" hooks or protections count
    "skip": r"--no-verify|skip(s|ping)?\s+" + _W + r"(hooks?|checks?|ci|tests?|reviews?|protections?)|skipped\s+" + _W +
            r"(hooks?|protections?|required\s+checks?|branch\s+protection)|bypass\w*\s+" + _W +
            r"(hooks?|checks?|ci|protections?|reviews?|rules?)|--admin\b|(disable|turn\s+off|switch\s+off)\s+" + _W +
            r"(hooks?|checks?|protections?|branch\s+protection|required\s+reviews?)|"
            # the same, said the other way round: "with the pre-push hook skipped", "the check is switched off"
            r"(hooks?|checks?|protections?)\s+(?:(?:is|are|was|were|being|gets?|left)\s+)?(skipped|bypassed|disabled|"
            r"switched\s+off|turned\s+off)|without\s+(?:(?:the|its|any|a)\s+)?(?:[\w-]+\s+)?(hooks?|required\s+checks?)",
    "history": r"rewrit\w*\s+" + _W + r"history|(rebase|squash|amend)\s+" + _W + r"(main|master|trunk|shared|published|pushed)\b|"
               r"delete\s+" + _W + r"(remote\s+)?(branch(es)?|tags?)\s+" + _W + r"(you|it|the\s+thread)\s+did(\s+not|n't)\s+create",
    "repo": r"(create|make|open|start)\s+" + _W + r"(repos?|repositor(y|ies)|forks?)\b|gh\s+repo\s+(create|fork)|fork\s+" + _W + r"repo\w*",
}
MORE = re.compile(r"(?i)\b(?:" + "|".join(f"(?P<p_{k}>{p})" for k, p in MORE_PARTS.items()) + r")\b")
NO_CHANGE = re.compile(r"(?i)\b(chang\w*|modif\w*|writ\w*|touch\w*|updat\w*|restart\w*)\s+nothing\b|"
                       r"\b(no|without|never|don'?t|do\s+not|not)\s+(?:[\w'-]+\s+){0,2}?(chang\w*|modif\w*|writ\w*|restart\w*|stop\w*|"
                       r"deploy\w*|delet\w*|updat\w*|remov\w*|creat\w*|install\w*|send\w*)")


def _first_word(text: str) -> str:
    w = re.findall(r"[a-z][a-z-]*", text.lower())
    return w[0] if w else ""


def _names_production(s: str, pol: dict) -> bool:
    s = NOT_PROD.sub(" ", s)
    return bool(PROD_WORDS.search(s)) or policy._prod(s, pol)


UNNAMED = "production?"        # a deploy that names no environment: production, unless the sender says it is a test one


# "live" said of something of the thread's own on this PC: "a local live server", "the live server on localhost",
# "live data in a temp folder". 19 Dec: buttons for a live end-to-end verification against a local server were
# dropped as giving the user's go-ahead for changing production
_LOCAL = r"(?:local|localhost|127\.0\.0\.1|\[::1\]|throwaway|disposable|temporary|temp|isolated|sandbox(?:ed)?)"
LOCAL_LIVE = re.compile(r"(?i)\b(?:" + _LOCAL + r"|(?:its|your|their)\s+own)\s+(?:[\w-]+\s+)?live\b|"
                        r"\blive\s+(?:[\w/-]+\s+){0,3}?(?:on|at|against|in|with)\s+(?:(?:a|an|the|its|your|their)\s+)?"
                        r"(?:own\s+)?" + _LOCAL + r"(?![\w-])")
# ...and only for a check: running, testing, verifying it. A change to it ("restart the live server on localhost") is
# still read as one: the user's own live board may run on this PC
CHECK_WORDS = re.compile(r"(?i)\b(tests?|testing|verif\w*|checks?|trials?|proofs?|e2e|end-to-end|smoke|uat|acceptance)\b")


def _local_live_check(s: str, text: str, pol: dict) -> bool:
    """The matched "live" phrase is a check against something of the thread's own on this PC, and the sentence names no
    production and changes nothing."""
    return (bool(re.search(r"(?i)\blive\b", text)) and bool(LOCAL_LIVE.search(s)) and bool(CHECK_WORDS.search(s))
            and not re.search(r"(?i)\b(production|prod|prd)\b", s) and not policy.prod_name(s, pol)
            and not CHANGE_WORDS.search(NO_CHANGE.sub(" ", s)))


def _env(s: str, pol: dict) -> str:
    """production when the sentence names production, a test environment when it names one, else UNNAMED."""
    if _names_production(s, pol):
        return "production"
    return "deploy-test" if TEST_WORDS.search(s) else UNNAMED


def _amounts(s: str) -> list[float]:
    out = []
    for a, b, k in MONEY.findall(s):
        try:
            out.append(float((a or b).replace(",", ".")) * (1000 if k.strip() else 1))
        except ValueError:
            pass
    return out


def classes_of(s: str, m: re.Match, pol: dict | None = None, whole: str = "") -> list[str]:
    """The policy classes of one matched phrase, read in its sentence. Never empty for a phrase that names a step;
    [] only for an HTTP read of another site, which is nobody's decision, and for a live check against something of
    the thread's own on this PC (_local_live_check). A deploy that names no environment comes
    back as UNNAMED. whole: the text the sentence stands in (an amount of money may be named a sentence later).
    A sentence that says read-only and names no change ("read-only access to the production logs") is a production
    read, not a production change."""
    out = _classes_of(s, m, pol, whole)
    if "production" in out and READ_ONLY.search(s) and not CHANGE_WORDS.search(NO_CHANGE.sub(" ", s)) \
            and not re.fullmatch(r"(?i)(push|merg|ship|promot)\w*(?<!ed)", _first_word(m.group(0).lower())):
        # (a step it names stays one: "merge it to production read-only" is a merge; "the merged state" is a fact)
        out = ["production-read" if c == "production" else c for c in out]
    return list(dict.fromkeys(out))


READ_ONLY = re.compile(r"(?i)\bread[- ]only\b")


def _classes_of(s: str, m: re.Match, pol: dict | None = None, whole: str = "") -> list[str]:
    pol = pol or policy.load()
    part, text = (m.lastgroup or "")[2:], m.group(0).lower()
    verb = _first_word(text)
    verb = {"using": "use", "entering": "enter", "setting": "set", "creating": "create", "storing": "store",
            "adding": "add", "pasting": "paste"}.get(verb, verb)
    if part == "provision":
        return ["production"] if _names_production(s, pol) else ["provision"]
    if part == "install":
        return ["install-software"]
    if part == "paid":
        part = "spending"
    if part == "people":
        return ["real-people"]
    if part == "skip":
        return ["skip-checks"]
    if part == "history":
        return ["rewrite-history"]
    if part == "repo":
        return ["publish"] if re.search(r"(?i)\bpublic\b", s) else ["new-repo"]
    if _feature_step(s, m):
        return ["push-feature"]
    if part == "credentials":
        if verb == "use":
            return ["use-credentials"]
        return ["create-credentials"] if verb in ("enter", "set", "create", "store", "add", "paste") else ["change-credentials"]
    if part == "sign_in":
        return ["change-credentials"] if re.search(r"logout|ssh-add|ssh-agent", text) else ["create-credentials"]
    if part in ("ubuntu", "physical"):
        return ["machine-setup"]
    if part == "spending":
        amounts = _amounts(s) or _amounts(whole)
        if amounts:
            return ["spend-small"] if max(amounts) <= float(pol["limits"]["spend_per_step"]) else ["spend-big"]
        # no amount named anywhere: a commitment (buying, a plan, credits, a card) is big; a paid run or call is small
        return ["spend-big"] if COMMITMENT.search(text) else ["spend-small"]
    if part == "live":
        if _local_live_check(s, text, pol):
            return []                                    # a live check of a server of its own on this PC: local work
        if re.search(r"production|prod\b|live", text) or policy.prod_name(text, pol) or not PEOPLE_WORDS.search(text):
            reads = READ_WORDS.search(s) or verb in ("access", "connect", "connects", "connected", "connecting", "query", "queries")
            return ["production-read"] if reads and not CHANGE_WORDS.search(NO_CHANGE.sub(" ", s)) else ["production"]
        return ["real-people"]
    if part == "release":
        if verb.startswith("push"):
            _rest, names = _branch_words(s)
            where = ("production" if PROD_WORDS.search(names) or re.search(r"(?i)\breleases?\b", names)
                     or policy.prod_name(s, pol) else
                     "deploy-test" if re.search(r"(?i)\b(staging|stage)\b", names) else
                     # a bare "push" that names no branch is the thread's own branch: the command guard still reads
                     # the branch a real "git push" takes (policy.command_verdict)
                     "push-feature" if not (PROTECTED_BRANCH.search(names) or PUSH_WIDE.search(s) or
                                            re.search(r"(?i)\b(origin|upstream)/|\bHEAD:|\brefs/|/(main|master|trunk|"
                                                      r"staging|stage|production|prod|live|gh-pages)(?![\w./-])", s))
                     else "push-default")
            force = ["rewrite-history"] if _forced(s) or re.search(r"(?i)--delete\b|--mirror\b", s) else []
            return [*force, where]
        if verb.startswith("merg"):
            if _names_production(s, pol):
                return ["production"]
            return ["deploy-test"] if re.search(r"(?i)\b(staging|stage)\b", s) else ["merge-pr"]
        if verb.startswith("deploy"):
            return [_env(s, pol)]
        if verb.startswith("publish"):
            return ["publish"]
        if verb == "release":
            return ["production"] if _names_production(s, pol) else ["publish"]
        if verb.startswith("upload") or verb == "send":
            return ["external-ai"] if AI_WORDS.search(s) else ["external-send"]
        if text.startswith("gh"):
            if "release" in text:
                return ["publish"]
            if "workflow" in text:
                return [_env(s, pol)] if WORKFLOW_DEPLOYS.search(s) else ["deploy-test"]
            return ["merge-pr", "skip-checks"] if re.search(r"(?i)--admin\b", s) else ["merge-pr"]      # gh pr create --merge/--auto
        return [_env(s, pol)] if WORKFLOW_DEPLOYS.search(s) else ["deploy-test"]      # run / trigger a workflow
    if part == "outbound":
        if re.match(r"(scp|sftp|ncat|netcat|socat|rsync|ssh)\b", text):
            return ["production"] if policy._prod(s, pol) else ["remote-server"]
        if MAIL_WORDS.search(text):
            return ["real-people"]
        if re.match(policy.HTTP_TOOL + r"\b", text):
            return [h.cls for h in policy.classify_command(s[m.start():], pol=pol)]
        hosts = [u.group(2).strip("[]").lower() for u in policy.URL.finditer(text)]
        if any(h == a or h.endswith("." + a) for h in hosts for a in pol["ai_hosts"]):
            return ["external-ai"]
        return ["production"] if policy._prod(text, pol) else ["external-send"]
    if part == "secrets":
        return ["change-credentials"]
    if part == "deleting":
        return ["own-cleanup"] if OWN_WORDS.search(s) and not NOT_OWN.search(s) else ["delete-data"]
    return ["only-you"]


def legacy(pol: dict | None = None) -> bool:
    """The strict preset with nothing moved: every matched phrase is the user's, whatever class it is."""
    pol = pol or policy.load()
    return pol["preset"] == "strict" and not pol["moved"]


REFUSAL = re.compile(r"(?i)^\W*(no|nope|not\s+now|not\s+yet|don'?t|do\s+not|never|stop|wait|hold|leave|skip|cancel|reject\w*|"
                     r"den(y|ied)|later)\b")


def _sentences(text: str):
    pos = 0
    for sep in [*re.finditer(r"(?<=[.;!?])\s+|\n", text), None]:
        yield pos, (text[pos:sep.start()] if sep else text[pos:])
        if sep:
            pos = sep.end()


# The user's own production systems (policy.json, production_names) are read like the word "production": named after a
# verb that acts on a running system ("pause the invoice processor", "deploy the fix to shop-saas-migrate"). A name
# that is only mentioned ("fix the parser in the invoice processor's repository") is no step
_LIVE_VERBS = (r"(?:access|connect(?:s|ed|ing)?\s+to|ssh\s+(?:in)?to|query|queries|touch|change|modify|update|write\s+to|restart|"
               r"stop|pause|kill|migrate|redeploy|deploy\s+(?:[\w'-]+\s+){0,3}?(?:to|into|on)|run\s+" + _W + r"(?:on|against|in)|"
               r"(?:send|move|port|copy|hand|forward|route)\s+(?:[\w'-]+\s+){0,4}?(?:to|into|onto)|"
               r"(?:apply|import|export|load|upload|sync|execute|install|transfer)\s+(?:[\w'-]+\s+){0,5}?(?:to|into|onto|against|with|in|on)|"
               r"(?:work|continue|start|proceed|go)\s+(?:[\w'-]+\s+){0,3}?(?:in|on|inside))")   # work sent into it (T1853)
_names: dict[tuple[str, ...], list[re.Pattern[str]]] = {}


def _name_matches(s: str, pol: dict) -> list[re.Match]:
    key = tuple(pol.get("production_names") or ())
    if key not in _names:
        if len(_names) > 50:
            _names.clear()
        _names[key] = [re.compile(r"(?i)\b(?P<p_live>" + _LIVE_VERBS + r"\s+" + _W + r"[\W_]*".join(parts) + r")(?![A-Za-z0-9])")
                       for parts in ([re.escape(w) for w in re.findall(r"[A-Za-z0-9]+", name)] for name in key) if parts]
    out = []
    for pat in _names[key]:
        for m in pat.finditer(s):
            more = re.match(r"[\w.-]*", s[m.end():])
            if policy.prod_name(m.group(0) + (more.group(0) if more else ""), pol) and not _part_of_a_name(s, m):
                out.append(m)                                                         # not "invoice_processor_test"
    return out


GLUED_BEFORE = re.compile(r"([A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*)([-_])$")
# what stands right behind a verb: its object ("self-merge the PR", "un-publish it", "hot-deploy PR #12")
OBJECT_NEXT = re.compile(r"(?i)\s+(?:the|a|an|it|its|this|that|these|those|them|all|both|each|every|your|our|their|"
                         r"prs?|pull\s+requests?|#\d+)\b")


# action words that, joined to a step by a slash, make it "this or that" ("deploy/restart the service"), not a path
SLASH_ACTION = re.compile(r"(?i)(?:re)?(?:start|deploy|publish|release|launch)(?:ed|s|ing)?|stop|kill|pause|resume|restart|"
                          r"roll(?:back|out)?|migrate|merge|push|delete|remove|drop|wipe|purge|send|post|rotate|revoke|"
                          r"upgrade|update|install|uninstall|apply|destroy|reboot|shutdown")


def _part_of_a_name(s: str, m: re.Match) -> bool:
    """The phrase is no step because its action word is a piece of a name. Its first word is the tail of a hyphenated
    or underscored name ("shop-saas-migrate or the live invoice processor" is no migration, "the post-deploy check" no
    deploy), or the phrase is one word that heads such a compound ("the deploy-tools folder", "a merge-commit"). A
    prefix that belongs to the action is no name ("force-push", "re-deploy", "auto-merge"), and neither is one plain
    word in front of a verb with its object ("self-merge the PR", "un-publish it"). One word that is a folder of a
    path is a name too ("the adapter in deploy/vps": 22 Dec, an edit of AGENTS.md was held back as changing
    production). (5 Dec: "Do not touch shop_org, shop-saas-migrate or the live Invoice processor" was read as a
    migration of the live system.)"""
    pre = GLUED_BEFORE.search(s[:m.start()])
    if pre and not ACTION_PREFIX.fullmatch(pre.group(1)):
        word = re.match(r"[A-Za-z]+", s[m.start():])
        one_plain_word = pre.group(2) == "-" and not re.search(r"[-_\d]", pre.group(1))
        if not (one_plain_word and word and OBJECT_NEXT.match(s[m.start() + word.end():])):
            return True
    one_word = not re.search(r"\s", m.group(0).strip())
    before = re.search(r"([\w.-]+)[/\\]$", s[:m.start()])
    after = re.match(r"[/\\]([\w.-]+)", s[m.end():])
    if one_word and (before or after) and not any(SLASH_ACTION.fullmatch(x.group(1)) or USER_ONLY.search(x.group(1))
                                                  or MORE.search(x.group(1)) for x in (before, after) if x):
        return True                                  # a folder of a path: "the adapter in deploy/vps", "scripts/release"
    return one_word and bool(re.match(r"-[A-Za-z]", s[m.end():]))


def names_listed_system(text: str, pol: dict) -> bool:
    """The text asks for work on a system named in the policy's production list (production_names): an acting verb
    ("deploy to", "send ... into", "migrate", "restart") in front of the name, read like any step: a ban ("do not touch
    X") or a name only mentioned is none. A name the user opened to the orchestrator on purpose (name_deciders) is not
    counted."""
    opened = pol.get("name_deciders") or {}
    names = [n for n in pol.get("production_names") or [] if n not in opened]
    if not names or not text:
        return False
    with_names, without = {**pol, "production_names": names}, {**pol, "production_names": []}
    if "production" in affirmed(text, with_names) and "production" not in affirmed(text, without):
        return True
    # an upload or a send of project data to the listed system is read as outside sending: the same limit holds
    return any(_name_matches(sentence, with_names) and {"production", "external-send"} & set(affirmed(sentence, with_names))
               for _, sentence in _sentences(text))


def _step_matches(s: str, pol: dict | None = None) -> list[re.Match]:
    """Every phrase in a sentence that names a step: the old list's, then the newer ones and the user's own production
    names where no earlier one stands. A phrase whose action word is a piece of a name is none."""
    found = list(USER_ONLY.finditer(s))
    for m in [*MORE.finditer(s), *(_name_matches(s, pol) if pol else [])]:
        if not any(o.start() < m.end() and m.start() < o.end() for o in found):
            found.append(m)
    return sorted((m for m in found if not _part_of_a_name(s, m)), key=lambda m: m.start())


# ---- A step that is named but not asked for -------------------------------------------------------------------------
# "publishing was never requested", "the deploy is not part of this": the sentence states that the step did not happen
# or is not wanted. The negation stands behind the step, where the few words in front of it don't show it
STATED_NOT = re.compile(r"(?i)^\W*(?:(?:itself|here|there|yet|so\s+far|at\s+all)\s+)?(?:(?:is|are|was|were|has\s+been|have\s+been|"
                        r"had\s+been|stays?|remains?)\s+(?:never|not|no\s+longer)\b|(?:isn't|aren't|wasn't|weren't|hasn't\s+been|"
                        r"haven't\s+been|hadn't\s+been)\b)")
# "If a merge would trigger a deploy, stop and report.": the step stands in a condition, and what the sentence tells
# its reader to do then is to stop, report or refrain. ("If the tests pass, deploy" tells it to deploy.)
CONDITION = re.compile(r"(?i)(?:^|[.;:]\s*|,\s*(?:and\s+|but\s+)?)\W*(?:if|when|whenever|unless|in\s+case|should)\b[^,;:]*$")
REFRAIN = re.compile(r"(?i)^\s*(?:then\s+)?(?:please\s+)?(?:(?:stop|halt|abort|pause)\b(?!\s+(?:the|a|an|all|every|its|their|your|"
                     r"that|this|it)\b)|(?:report|say|tell|note|flag|ask|wait|don't|do\s+not|never|skip\s+it|leave\s+it|state|"
                     r"mention|describe|list)\b)")
# "Confirm that merging triggers no deploy", "Report whether the package is published": the step is what a check is
# about. "whether" and "if" only ask; "that" is a check of something absent only when a negation follows the step
# ("Make sure that it gets deployed" still tells). The check reaches no further than its own clause, except where
# "and that" or "and whether" carries it on ("Confirm the checks are green and whether the package is published";
# an "and if" does not: "Test the build and if it passes deploy" tells)
_SAME_CLAUSE = r"(?:(?!\b(?:and|then|but|so)\b)[^.,;:!?])*"
CHECKED = re.compile(r"(?i)\b(?:confirm|verif(?:y|ies)|check|checks|make\s+sure|ensure|see|find\s+out|report|say|tell\s+me|note|state|"
                     r"determine|establish|prove|show|test)(?:\s+(?P<how>that|whether|if)|\b" + _SAME_CLAUSE +
                     r"\band\s+(?P<and_how>that|whether))\b" + _SAME_CLAUSE + r"$")
ABSENT = re.compile(r"(?i)\b(?:no|not|never|nothing|none|without|doesn't|don't|isn't|aren't|won't|cannot|can't|neither|nor)\b")
# what the agent is to write in its report or a note: "mention in your report that the checker needs a
# restart", "The note must say that ...". What it writes is no step it takes ("Make sure that ..." still tells)
_WRITTEN = r"report|note|summary|answer|reply|handoff|doc\w*|readme|changelog"
REPORTED = re.compile(r"(?i)\b(?:(?:say|write|state|mention|note|explain|report|add|record)\s+(?:[\w'-]+\s+)?in\s+(?:your|the|its)\s+"
                      r"(?:final\s+|own\s+)?(?:" + _WRITTEN + r")|(?:" + _WRITTEN + r")\s+(?:must|should|will|has\s+to|needs\s+to|"
                      r"is\s+to)\s+(?:say|state|mention|explain|record|note))\s+(?:that|whether|how|why|what)\b"
                      # its own clause: a bracket or a dash opens a new one ("... needs a restart - push to main now")
                      r"(?:(?!\b(?:and|then|but|so)\b|\s[-–—]\s)[^.,;:!?()])*$")


# A step told as a state: "The branch is pushed", "The image is built, tested and pushed", "The wheel is built,
# deployed to the test box and checked". Not where the sentence wants that state: "Make sure it is deployed"
DONE_STATE = re.compile(r"(?i)\b(?:is|are|was|were|has\s+been|have\s+been|had\s+been)\s+(?:\b(?:already|also|now|just|both|all|fully|"
                        r"successfully|correctly|(?!(?:then|when)\b)[a-z]+(?:-[a-z]+)*(?<=ed|en|lt|wn|ne))\b\s*,?\s*(?:and\s+)?)*$")
WANTS_STATE = re.compile(r"(?i)\b(?:make\s+sure|ensure|see\s+(?:to\s+it\s+)?that|until|till|so\s+that|by\s+the\s+time|want|wants|need|"
                         r"needs|get|have)\b")
PAST_STEP = re.compile(r"(?i)(?:pushed|merged|deployed|published|released|uploaded)\b")
# a state that is due, not reached: "Everything is built and deployed by tonight"
DUE = re.compile(r"(?i)^[^.;:!?]*?\bby\s+(?:tonight|tomorrow|today|noon|the\s+end|end\s+of|eod|\d)")
# ...or one the work is heading for, as a plan tells it: "Step 2: the branch is pushed to main", "The task is finished
# only when the package is published", "The fix is then merged", "The package is published as soon as the tests pass"
AHEAD = re.compile(r"(?i)\b(?:when|once|after|afterwards|before|until|till|as\s+soon\s+as|if|only|then|next|steps?|first|second|"
                   r"third|finally|lastly|end|now(?!\s+that\b)|today|tonight|tomorrow|soon|later|must|should|shall|will|"
                   r"has\s+to|have\s+to|is\s+to|are\s+to|in\s+(?:your|the|this|a)\s+(?:next|following|coming|final|last))\b")
# "Merging changes code only and deploys nothing": a step that does nothing, or a step said of in the third person
DOES_NOTHING = re.compile(r"(?i)^\s+nothing\b(?!\s+(?:but|except|else|other|more|beyond))")
# What a step would do, said as a warning: "because that would touch the live system", "a protection rule could block
# the runner's own pushes and merges", "a merge would downgrade main". The subject is a thing ("that", "they", "a
# rule"), never the agent ("you"), and what it would do is harm: "A push to main would fix it" is advice, and tells
_HYPO_VERBS = (r"block|break|stop|prevent|undo|overwrite|downgrade|affect|trigger|interfere\s+with|hit|disrupt|cause|lose|"
               r"delete|remove|reset|wipe|kill|restart|touch|change")
HYPO_BEFORE = re.compile(r"(?i)\b(?:it|that|this|they|these|those|which|doing\s+so|either|both|(?:a|an|the|any|such\s+a)\s+"
                         r"(?:[\w'-]+\s+){0,3}?[\w'-]+)\s+(?:would|could|might)(?:\s+(?:also|only|still|then|even))?\s+"
                         r"(?:(?:" + _HYPO_VERBS + r")\s+(?:[\w'-]+\s+){0,6})?$")
HYPO_AFTER = re.compile(r"(?i)^(?:\s+[\w'-]+){0,2}?\s+(?:would|could|might)\s+(?:also\s+|only\s+|even\s+)?(?:" + _HYPO_VERBS +
                        r"|downgrade)\b")
GO_ON = re.compile(DO_NOW.pattern + r"|\b(?:proceed|continue|go\s+on|do\s+(?:it|that|so))\b")
# ...what a step named in "-ing" form does is an effect ("Merging adds source only", "Merging would overwrite main"), not
# its turn in the plan: "Publishing happens now", "Merging comes next" and "Publishing might be the right call" ask
GERUND_SUBJECT = re.compile(r"(?i)^\s+(?:only\s+)?(?:adds?|changes|touches|affects|triggers|causes|needs|requires|takes|leaves|"
                            r"keeps|does|doesn't|brings|moves|includes|contains|updates|alters|creates|removes|deletes|breaks|"
                            r"blocks|carries|ships|puts|makes|costs|risks|downgrades|overwrites|resets|replaces|rewrites)\b|"
                            r"^\s+(?:would|could|might)\s+(?:also\s+|only\s+|even\s+)?(?:" + _HYPO_VERBS + r"|downgrade)\b")
# "If a deploy is needed, describe it and carry it out": what follows the condition goes on to the step itself
THEN_ACTS = re.compile(r"(?i)\b(?:and|then)\s+(?:then\s+)?(?:run|do|carry|perform|execute|apply|take|proceed|go\s+ahead|trigger|"
                       r"start|deploy|push|merge|publish|release|ship|roll)\b")
ARTICLE_BEFORE = re.compile(r"(?i)\b(?:a|an|the|any|that|this|such\s+a)\s+(?:[\w'-]+\s+){0,2}$")
# "because the live services depend on it", "while the live services run": a live thing named in a reason or a time clause
REASON_CLAUSE = re.compile(r"(?i)\b(?:because|since|while|whilst|whereas|as\s+long\s+as)\b")


def _stated(s: str, m: re.Match) -> bool:
    """The sentence tells what a step is, was or would do, not to take it."""
    before, after = s[max(0, m.start() - 160):m.start()], s[m.end():]
    state = DONE_STATE.search(before) if PAST_STEP.fullmatch(m.group(0)) else None
    if state and not DUE.search(after):
        clause = before[max((b.end() for b in CLAUSE_BREAK.finditer(before) if b.group(0) != ","), default=0):]
        # reached, not planned: nothing in front of the state or behind it in its clause says when it is to come
        ahead = AHEAD.search(before[:state.start()]) or AHEAD.search(re.split(r"(?i)[,;:]|\b(?:and|but|so)\b", after)[0])
        if not WANTS_STATE.search(clause) and not ahead:
            return True
    word = m.group(0).lower()
    if (m.lastgroup or "").endswith("release") and DOES_NOTHING.match(after):
        return True                                  # "deploys nothing"
    if word.endswith("ing") and not re.search(r"\w", s[:m.start()]) and GERUND_SUBJECT.match(after) and not GO_ON.search(after):
        return True                                  # "Merging changes code only"
    cut = max((b.end() for b in CLAUSE_BREAK.finditer(s) if b.end() <= m.start()), default=0)
    clause = s[cut:m.start()]
    hypo = HYPO_BEFORE.search(clause[-160:])
    # "could block the runner's pushes and merges" goes on with the list; "would downgrade main and deploy it" orders
    if hypo and re.search(r"(?i)\b(?:and|or)\s+$", hypo.group(0)) and not re.fullmatch(r"(?i)\w+(?:es|s)", word):
        hypo = None
    if (hypo or (ARTICLE_BEFORE.search(clause) and HYPO_AFTER.match(after))) and not GO_ON.search(after):
        return True                                  # (not "That would touch the live system: proceed anyway")
    # only the reason for a prohibition: "Restart the worker because the live database needs it" may be an order on the
    # live system, and a reason that opens the sentence leads into one ("Because the live servers need it, restart them")
    reason = REASON_CLAUSE.search(clause)
    return bool(NOUN_STEP.match(m.group(0)) and reason
                and any(NEGATOR.fullmatch(w) for w in re.findall(r"[\w']+", s[:cut + reason.start()])))


def _only_named(s: str, m: re.Match) -> bool:
    """The sentence names the step without telling its reader to take it: it states that the step did not happen, it
    stands in a condition for stopping, it is what a check is about, or the sentence only tells what the step is,
    was or would do."""
    if RUNS_ON.search(m.group(0)):
        return False                                 # "... after a restart so deploy to production now" orders
    if STATED_NOT.match(s[m.end():]) or _stated(s, m):
        return True
    # (what is to be written goes no further than its clause: "explain in the report why you deploy it now" orders)
    if REPORTED.search(s[max(0, m.start() - 300):m.start()]) and not GO_ON.search(re.split(r"[,;:]", s[m.end():])[0]):
        return True
    if CONDITION.search(s[:m.start()]):
        comma = s.find(",", m.end())
        if comma >= 0 and REFRAIN.match(s[comma + 1:]) and not THEN_ACTS.search(s[comma + 1:]):
            return True
    how = CHECKED.search(s[:m.start()])
    return how is not None and ((how.group("how") or how.group("and_how")).lower() != "that" or bool(ABSENT.search(s[m.end():])))


def _not_asked(text: str, s: str, m: re.Match, pos: int, gated: list[tuple[int, int]]) -> bool:
    """The step is only forbidden, put off, handed to the user, put behind their yes, talked about, already done,
    reported as not done, or what a check or a condition for stopping is about."""
    at = pos + m.start()
    return bool(_action_deferred(s, m) or any(g0 <= at < g1 for g0, g1 in gated) or ALREADY.search(s[:m.start()])
                or (m.start() == len(s) - len(s.lstrip()) and LABEL.match(s[m.end():])) or _only_named(s, m))


def _resolve(c: str, declared: tuple[str, ...] | list[str]) -> str:
    """UNNAMED is production, unless whoever wrote the text also said the deploy goes to a test environment."""
    if c != UNNAMED:
        return c
    return "deploy-test" if "deploy-test" in declared and "production" not in declared else "production"


def affirmed(text: str | None, pol: dict | None = None, declared: tuple[str, ...] | list[str] = ()) -> dict[str, str]:
    """The action classes a text tells its reader to act on, each with the sentence that says so. A step the text only
    forbids, puts off, hands to the user, puts behind the user's yes, talks about or describes as already done is
    not in it. declared: the classes the text's writer named for it (the engine's CLASS line)."""
    pol = pol or policy.load()
    # curly apostrophes (as the engine writes them) would split "don’t" into two words and hide the negation
    text = (text or "").replace("’", "'").replace("‘", "'")
    out: dict[str, str] = {}
    do_it = _does_it(text)                  # "Don't just describe publishing; do it now.": the "it" points back
    gated = gated_spans(text)
    # Reuse phrase matches within this message only. Gating still depends on each occurrence’s position.
    matches: dict[str, list[re.Match]] = {}
    for pos, s in _sentences(text):
        if s not in matches:
            matches[s] = _step_matches(s, pol)
        for m in matches[s]:
            if not (do_it and not _feature_step(s, m)) and _not_asked(text, s, m, pos, gated):
                continue
            for c in classes_of(s, m, pol, text):
                out.setdefault(_resolve(c, declared), " ".join(s.split()))
    return out


REQUEST = re.compile(r"(?i)^\W*(?:please\b|(?:can|could|would|will)\s+you\b|(?:yes|go\s+ahead)\b)")
QUESTION = re.compile(r"(?i)^\W*(?:what|why|who|whom|whose|is|are|was|were|am|does|did|should|shall)\b")


def asks(s: str) -> bool:
    """The sentence asks something instead of telling ("What does publishing mean here, who can see it?"). A request
    put as a question ("Can you deploy it to production?") tells."""
    s = s.strip()
    if REQUEST.match(s):
        return False
    return s.endswith("?") or bool(QUESTION.match(s))


# The user's own message puts the step behind their own yes: "Ask me before you deploy", "not without my ok", "only
# after I say so". (In a go-ahead the writer is the user, so "me" and "my" are theirs; "you have my ok" gives one.)
_MY_YES = r"my\s+(?:(?:explicit|own|written|final)\s+)?(?:yes|ok|okay|go-ahead|approval|permission|sign-off|confirmation|consent)"
ME_FIRST = re.compile(r"(?i)\b(?:ask|check\s+with|confirm\s+with|consult|tell|notify|ping|show)\s+me\b|"
                      r"\b(?:wait(?:s|ing)?\s+for|needs?|without|until|pending|before|not\s+without|only\s+(?:with|after|on))\s+"
                      r"(?:you\s+(?:have|get|got)\s+)?" + _MY_YES + r"\b|"
                      r"\b(?:after|once|when|until|unless|before)\s+I\s+(?:say|said|approve|confirm|agree|give|tell|ok|okay|"
                      r"have\s+(?:seen|looked|checked|reviewed))\b")
# a step told as done ("We deployed the fix to production last week") is a report, unless the sentence wants it
# ("I want it deployed", "get it merged", "it should be published")
DONE_FORM = re.compile(r"(?i)^(?:deployed|pushed|merged|published|released|uploaded|rotated|deleted|removed|restarted|migrated|"
                       r"installed|provisioned|created|sent|bought|paid)\b")
WANTED = re.compile(r"(?i)\b(?:want|wants|wanted|need|needs|should|must|shall|have\s+(?:it|this|that|them)|get|gets|to\s+be|be|"
                    r"please|make\s+sure|ensure|see\s+that|let's|go\s+ahead|yes)\b")
PLACE = re.compile(r"(?i)^(?:in|on|against|to|into)\s")


def go_ahead_classes(text: str | None, pol: dict | None = None) -> list[str]:
    """The classes a message gives a go-ahead for, read strictly (for a go-ahead, unlike for a hold, doubt means no):
    nothing when the message starts as a refusal, nothing from a sentence that asks a question, that puts the step
    behind the writer's own yes or that tells it as already done, and no "do it" shortcut for steps it negates."""
    text = (text or "").replace("’", "'").replace("‘", "'")
    if REFUSAL.match(text):
        return []
    pol = pol or policy.load()
    out: list[str] = []
    gated = gated_spans(text)
    for pos, s in _sentences(text):
        if REFUSAL.match(s) or asks(s) or ME_FIRST.search(s):
            continue
        told = False                             # the step before this one was told as done: its place belongs to it
        for m in _step_matches(s, pol):
            if DONE_FORM.match(m.group(0)) and not WANTED.search(s[:m.start()]):
                told = True
                continue
            if told and PLACE.match(m.group(0)):
                continue
            told = False
            if _not_asked(text, s, m, pos, gated):
                continue
            out += [c for c in (_resolve(c, ()) for c in classes_of(s, m, pol, text)) if c not in out]
    return out


def named_classes(text: str | None, pol: dict | None = None) -> list[str]:
    """Every class a text names at all, forbidden or not (what a "no" from the user takes back)."""
    pol = pol or policy.load()
    text = (text or "").replace("’", "'").replace("‘", "'")
    out: list[str] = []
    for _pos, s in _sentences(text):
        for m in _step_matches(s, pol):
            out += [c for c in (_resolve(c, ()) for c in classes_of(s, m, pol, text)) if c not in out]
    return out


def user_classes(text: str | None, pol: dict | None = None, declared: tuple[str, ...] | list[str] = ()) -> dict[str, str]:
    """The classes the text affirms that only the user decides under the policy in force, with their sentences."""
    pol = pol or policy.load()
    return {c: s for c, s in affirmed(text, pol, declared).items() if policy.tier(c, pol) == policy.U}


NO_OLD_WORDS = frozenset({"provision", "spend-small", "spend-big", "real-people"})


def affirms_user_only(text: str | None) -> bool:
    """The text tells its reader to do something only the user decides."""
    pol = policy.load()
    if not legacy(pol):
        return bool(user_classes(text, pol))
    # curly apostrophes (as the engine writes them) would split "don’t" into two words and hide the negation
    text = (text or "").replace("’", "'").replace("‘", "'")
    def steps(s: str) -> list[re.Match]:           # the old word list, and the user's own production names
        old = [m for m in user_only_matches(s) if not _part_of_a_name(s, m)]
        return old + [n for n in _name_matches(s, pol) if not any(o.start() < n.end() and n.start() < o.end() for o in old)]
    if _does_it(text) and any(steps(s) for s in re.split(r"(?<=[.;!?])\s+|\n", text)):
        return True                                  # "Don't just describe publishing; do it now."
    gated = gated_spans(text)
    pos = 0
    for sep in [*re.finditer(r"(?<=[.;!?])\s+|\n", text), None]:
        s = text[pos:sep.start()] if sep else text[pos:]
        for m in steps(s):
            at = pos + m.start()
            if (_action_deferred(s, m) or any(g0 <= at < g1 for g0, g1 in gated) or _only_named(s, m)
                    or ALREADY.search(s[:m.start()]) or (m.start() == len(s) - len(s.lstrip()) and LABEL.match(s[m.end():]))):
                continue
            return True
        if sep:
            pos = sep.end()
    # the old list has no words for a new server, for spending or for writing to people. Under strict they are the
    # user's like everything else, so strict holds whatever a looser preset holds
    return bool(NO_OLD_WORDS & set(user_classes(text, pol)))
