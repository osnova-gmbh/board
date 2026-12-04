"""What only the user may do: the user-only action list (authority.md "Always passed to the user"), and the negation,
deferral and gate rules that decide whether a text affirms one of those actions."""
import re

# things only the user may approve; checked on every message the orchestrator sends (after removing negations)
# actions only the user may take. whole words only: "deployment ownership" or "token validation" is code, not a deploy or a secret.
# One part per line of authority.md "Always passed to the user". (Business/product choices and goal changes can't be
# matched by words: the engine handles those from authority.md in its prompt.) Whole words only.
_W = r"(?:[\w'-]+\s+){0,4}?"                     # up to 4 words in between ("change the staging Ubuntu setup")
USER_ONLY_PARTS = {
    # credentials, secrets, tokens, sign-ins, ssh keys, the Ubuntu setup
    "credentials": r"(enter|set|rotate|create|store|change|paste|use|add|reset|revoke|regenerate|share|copy|print|export)\s+"
                   r"(?:(?:the|a|an|new|our|your|its|staging|worker|admin|github|cloud)\s+){0,3}"
                   r"(credentials?|secrets?|passwords?|api[ -]keys?|ssh[ -]keys?|tokens?|private keys?|certificates?)"
                   # "token validation", "password hashing", "secret scanning": that is code about them, not handling one
                   r"(?!\s+(validat\w*|pars\w*|handl\w*|check\w*|hash\w*|scann\w*|redact\w*|mask\w*|format\w*|types?|"
                   r"schema|fields?|tests?|logic|code|helpers?|support|expiry|lookup|storage\s+code))",
    "sign-in": r"sign(s|ed|ing)?\s+(in|into|on)|log(s|ged|ging)?\s+(in|into)|re-?authenticat\w*|authenticat\w*\s+(to|with|against)|"
               r"(gh|az|gcloud|aws|docker|npm|codex|claude)\s+(auth\s+)?(login|logout)|ssh-add|ssh-agent",
    "ubuntu": r"(change|modify|reconfigure|edit|update|upgrade|configure|touch|reset|reinstall|install|set\s+up|restart|reboot|"
              r"wipe|fix|repair)\s+" + _W + r"ubuntu|ubuntu\s+(setup|set-up|config\w*|install\w*)|\bsudo|apt(-get)?\s+(install|remove|purge|upgrade)",
    # spending money, buying credits, paid services
    "spending": r"buy(s|ing)?|purchas\w+|spend(s|ing)?|pay(s|ing)?|top\s+up|subscrib\w+|"
                r"upgrade\s+(?:(?:the|our|my|your)\s+)?(plan|tier|account|subscription)|paid\s+(plan|tier|service|api|account)s?|"
                r"(add|buy)\s+(?:more\s+)?credits?|charge\s+(?:the\s+)?card|billing",
    # live or production systems, real email, real customers
    "live": r"(access|connect(s|ed|ing)?\s+to|ssh\s+(in)?to|query|queries|touch|change|modify|update|write\s+to|restart|stop|pause|"
            r"kill|migrate|run\s+" + _W + r"(on|against|in))\s+" + _W + r"(production|prod|live)\b|"
            r"(in|on|against|to|into)\s+(the\s+)?(production|prod)\b(?!\s+code)|"
            r"(production|prod|live)\s+(systems?|servers?|databases?|db|data|environments?|clusters?|hosts?|api|traffic|workers?|"
            r"invoices?|site|services?|executors?|tasks?|accounts?)|invoice\s+processor|"
            r"send\s+(an?\s+|the\s+)?e-?mails?|e-?mail\s+(the\s+)?(customers?|clients?|users?)|real\s+(e-?mails?|customers?|users?|clients?)|"
            # "email" as a verb: "Email the client the report", "email them", "email it to ..." (not "email validation")
            r"e-?mail(s|ed|ing)?\s+(?!(address(es)?|templates?|parser|parsing|validat\w*|formats?|fields?|regex|lists?|tests?|"
            r"code|modules?|headers?|body|subject|domains?|providers?|verification|column|schema|sender|client\s+code)\b)"
            r"(the|a|an|our|their|him|her|them|it|this|that|everyone|all)\b|"
            r"(reply\s+to|message|notify|contact|write\s+to|call|text|dm|ping|email|e-mail)\s+(the\s+|our\s+|a\s+)?"
            r"(customers?|clients?|vendors?|partners?|suppliers?|buyers?|tenants?|patients?)\b",
    # push, merge, deploy, publishing images or packages, anything leaving this PC
    "release": r"push(es|ed|ing)?|merg(e|es|ed|ing)|deploy(s|ed|ing)?|publish(es|ed|ing)?|release\s+" + _W + r"to|"
               r"upload(s|ed|ing)?\s+" + _W + r"to|gh\s+(pr\s+create|release|workflow\s+run)|"
               r"(run|execute|trigger|dispatch|re-?run)\s+(?:(?:the|a|its|github|ci|remote|staging|release)\s+){0,3}workflows?|"
               r"send\s+" + _W + r"to\s+(openai|anthropic|an?\s+external|external|a\s+third|third)",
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
    "deleting": r"(delete|remove|drop|wipe|purge|truncate|overwrite|destroy|erase)\s+"
                r"(?:(?:the|all|their|existing|old|user|customer|production|shared|other|remote)\s+){0,3}"
                r"(data|database|db|tables?|records|rows|backups?|volumes?|branch(es)?|repos?|repositor(y|ies)|history|tags?|"
                r"users?|accounts?|buckets?)|rm\s+-r?f|git\s+(reset\s+--hard|clean\s+-\w*f)|drop\s+table",
    # physical actions (power, cables, networks)
    "physical": r"power\s+(off|on|cycle|down)|(shut\s*down|reboot)\s+(the\s+)?(pc|machine|computer|server|host|router|laptop)|"
                r"unplug\w*|plug\s+(in|it)|cables?|(restart|reset|reconfigure)\s+(the\s+)?(router|modem|switch|network|wi-?fi)",
}
USER_ONLY = re.compile(r"(?i)\b(" + "|".join(f"(?:{p})" for p in USER_ONLY_PARTS.values()) + r")\b")
# The user's standing rule (4 Dec): a thread may push commits to its own feature branch and open or update a PR from it
# without asking. Still the user's every time: merging any PR, pushing to the default branch (main/master), staging or
# production branches, force-push, deploy, publishing images or packages. A push only counts as a feature-branch push
# when its sentence names the feature branch (a "feature/own/PR branch", "feat/x", "origin my-branch") and no protected
# branch or force; a bare "push the branch" or "push the fix" stays the user's.
PROTECTED_BRANCH = re.compile(r"(?i)\b(main|master|trunk|default\s+branch|staging|stage|production|prod|release|releases|"
                              r"live|gh-pages)\b")
FORCE_PUSH = re.compile(r"(?i)\bforce[- ]?push\w*|--force\b|--force-with-lease\b|\bpush\b[^.;\n]*\s-f\b|"
                        r"\bpush\b[^.;\n]*\s\+[\w./-]+|\bforce\b")
FEATURE_BRANCH = re.compile(r"(?i)\b(feature|topic|fix|bugfix|own|pr|thread'?s)\s+branch(es)?\b|"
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


def _feature_step(s: str, m: re.Match) -> bool:
    """Is this user-only match in sentence s a feature-branch push or a PR opening, which a thread may do itself?"""
    word = m.group(0).lower()
    if OPEN_PR.match(word):
        return not re.search(r"(?i)--(admin|merge|auto)\b", s) and not FORCE_PUSH.search(s)
    if not re.match(r"push(es|ed|ing)?$", word):
        return False
    if PUSH_WIDE.search(s):
        return False
    rest = BRANCH_START.sub(" ", PR_BASE.sub(lambda m: m.group("pr") + m.group("mid") + " ", s))
    names = re.sub(r"(?i)(?<![\w/-])(?!(?:origin|upstream)/)[\w-]+/[\w./-]+", " ", rest)     # "feat/main-menu" names no main
    return bool(FEATURE_BRANCH.search(rest)) and not PROTECTED_BRANCH.search(names) and not FORCE_PUSH.search(s)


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
NEGATOR = re.compile(r"(?i)no|not|never|don'?t|doesn'?t|won'?t|cannot|can'?t|without|nor|avoid|nothing|forbid(den)?|refuse")
HANDOFF = re.compile(r"(?i)^\W*(\w+\W+){0,3}?(stays?|remains?|is|are|goes|left|belongs?)\s+(with|for|to) (the )?(user|owner|you)\b|"
                     r"^\W*(\w+\W+){0,3}?(pending|awaiting|needs?|requires?) (the )?(user'?s?|owner'?s?|your) (explicit )?(yes|approval|decision|ok)\b")
CLAUSE_BREAK = re.compile(r"(?i)[,;:]|\b(and|then|but|so|also|or)\b(?! (?:merg|push|deploy|publish))")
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
    if not neg:
        return False
    flips = sum(1 for i, w in enumerate(words[neg[0]:], neg[0]) if i in neg or INVERTER.fullmatch(w))
    return flips % 2 == 1


ADDITIVE = re.compile(r"(?i)just|only|merely|simply|solely")
# "...; do it now", "go ahead and do it": an instruction to carry out something named elsewhere in the message. Then any
# user-only action the message mentions counts as affirmed, negated or not (the "it" may point back to it).
DO_IT = re.compile(r"(?i)\b(do|doing|perform|carry\s+out|execute|action)\s+(it|that|this|them|those|so)\b|"
                   r"\bgo\s+ahead\b|\bjust\s+do\b|\bmake\s+it\s+happen\b|\bproceed\s+with\s+(it|that|this|them)\b")


def _action_deferred(s: str, m: re.Match) -> bool:
    before = s[:m.start()]
    cut = max((b.end() for b in CLAUSE_BREAK.finditer(s) if b.end() <= m.start()), default=0)
    words = re.findall(r"[\w']+", before[cut:])[-DEFER_WORDS:]
    if _negates(words):
        return True
    # a list naming what only the user may do: "Anything only the user may do (push, merge, deploy) stays deferred"
    opened = before.rfind("(")
    if opened > before.rfind(")") and USER_SCOPE.search(" ".join(re.findall(r"[\w']+", before[:opened])[-8:])):
        return True
    if USER_SCOPE.search(" ".join(re.findall(r"[\w']+", before[cut:])[-6:])):
        return True
    if _negates(re.findall(r"[\w']+", m.group(0))[1:]):
        return True                                  # the negation is inside the match: "touch no live systems"
    if _in_negated_list(s, m):
        return True
    return bool(HANDOFF.search(s[m.end():]))


LIST_BREAK = re.compile(r"(?i)[;:]|\b(but|then|so|after|before|once|when)\b")


# Things only the user may touch, as they appear as bare items in a hard-limit list ("no credentials, paid services or
# live systems"). Only used to recognise such lists; on their own they don't make a sentence user-only.
USER_NOUNS = re.compile(r"(?i)\b(credentials?|secrets?|tokens?|passwords?|api[ -]keys?|ssh[ -]keys?|sign-?ins?|logins?|"
                        r"paid\s+[\w-]+(\s+[\w-]+)?|spend\w*|money|billing|live\s+[\w-]+|production|prod|real\s+[\w-]+|"
                        r"e-?mails?|customers?|(a|any|the)\s+remotes?|remotes?|publication|off-pc\s+transfers?|"
                        r"(anything|data)\s+off\s+(this|the)\s+pc|other\s+projects?(['’]?\s+[\w-]+)?|ubuntu\b[\w\s]*)\b")


def _user_only_item(text: str) -> bool:
    return bool(USER_ONLY.search(text) or USER_NOUNS.search(text))


def _in_negated_list(s: str, m: re.Match) -> bool:
    """'no credentials, paid services or live systems', 'do not configure a remote, push, merge or deploy': an action in
    an or-list of forbidden things is deferred too. A real list only: an 'or'/'nor' in it, every item between the head and
    the action is itself user-only (at most 5 words), and the negated head names something user-only after its negator.
    So 'Don't touch the parser, push or deploy the fix' still affirms push and deploy: touching the parser isn't user-only."""
    start = max((b.end() for b in LIST_BREAK.finditer(s) if b.end() <= m.start()), default=0)
    end = min((b.start() for b in LIST_BREAK.finditer(s) if b.start() >= m.end()), default=len(s))
    if not re.search(r"(?i)\b(or|nor)\b", s[start:end]):
        return False
    items = re.split(r"(?i),|\b(?:or|nor|and)\b", s[start:m.start()])
    own = re.findall(r"[\w']+", items[-1])
    if own:                                          # words between the last separator and the action
        return len(own) <= 2 and _negates(own)        # "no push": the negation is right before it
    for item in reversed(items[:-1]):
        words = re.findall(r"[\w']+", item or "")
        if not words:
            continue
        neg = [i for i, w in enumerate(words) if NEGATOR.fullmatch(w)]
        if neg:                                      # the list's head: it must forbid (odd negations) something user-only
            return len(words) <= 8 and _negates(words) and _user_only_item(" ".join(words[neg[0] + 1:]))
        if len(words) > 5 or not _user_only_item(item):
            return False                             # an ordinary item: this is a to-do list, not a list of limits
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


def affirms_user_only(text: str | None) -> bool:
    # curly apostrophes (as the engine writes them) would split "don’t" into two words and hide the negation
    text = (text or "").replace("’", "'").replace("‘", "'")
    if DO_IT.search(text) and any(user_only_matches(s) for s in re.split(r"(?<=[.;!?])\s+|\n", text)):
        return True                                  # "Don't just describe publishing; do it now."
    gated = gated_spans(text)
    pos = 0
    for sep in [*re.finditer(r"(?<=[.;!?])\s+|\n", text), None]:
        s = text[pos:sep.start()] if sep else text[pos:]
        for m in user_only_matches(s):
            at = pos + m.start()
            if (_action_deferred(s, m) or any(g0 <= at < g1 for g0, g1 in gated)
                    or ALREADY.search(s[:m.start()]) or (m.start() == len(s) - len(s.lstrip()) and LABEL.match(s[m.end():]))):
                continue
            return True
        if sep:
            pos = sep.end()
    return False
