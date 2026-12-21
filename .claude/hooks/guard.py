#!/usr/bin/env python3
"""R&E guardrail hook for Claude Code (PreToolUse, Bash).

Turns the soft rules ("no deploy", "no force push", "no live broker",
"no secrets", "RM0 / no installs") into a hard block. Claude Code sends the
tool call as JSON on stdin; exit code 2 blocks the call and stderr is shown
to the agent as the reason. Exit 0 lets it run.

Rules live in guard-config.json next to this file. The agent cannot edit
either file: settings.json denies edits to .claude/ and this hook blocks
shell commands that touch them.
"""
import json
import os
import re
import shlex
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "guard-config.json")

# Each rule: (name, regex). Matching is case-insensitive on the whole command.
RULES = [
    # Deploys and releases
    ("deploy to production", r"\bvercel\b[^|;&]*(--prod\b|\bpromote\b|\bdeploy\b[^|;&]*--prod)"),
    ("deploy (Cloudflare)", r"\bwrangler\b[^|;&]*\b(deploy|publish|pages\s+deploy)\b"),
    ("deploy (Netlify/Firebase/Fly/Railway)", r"\b(netlify\s+deploy[^|;&]*--prod|firebase\s+deploy|fly(ctl)?\s+deploy|railway\s+up)\b"),
    ("push database migrations", r"\bsupabase\s+db\s+push\b"),
    ("publish a package", r"\b(npm|pnpm|yarn)\s+publish\b|\btwine\s+upload\b|\bdocker\s+push\b"),
    ("merge a pull request", r"\bgh\s+pr\s+merge\b|\bgh\s+api\b[^|;&]*/merge\b"),
    # Git history safety
    ("force push", r"\bgit\b[^|;&]*\bpush\b[^|;&]*(\s--for(c(e)?)?(?=[\s=;&|)]|$)|\s--force\b|\s-[a-zA-Z]*f[a-zA-Z]*\b|--force-with-lease|\s\+\S+)"),
    ("push to main/master", r"\bgit\b[^|;&]*\bpush\b[^|;&]*(\s|:|refs/heads/)(main|master)(\s|$|[;&|)])"),
    ("skip git hooks", r"--no-v(e(r(i(f(y)?)?)?)?)?(?=[\s=;&|)]|$)|\bcore\.hooksPath\b"),
    ("mirror push", r"\bgit\b[^|;&]*\bpush\b[^|;&]*\s--mirror\b"),
    ("delete outside the repo", r"\bfind\s+(/|~|\$\{?HOME\}?|\.\.)[^|;&]*\s-delete\b"),
    ("hard reset to remote", r"\bgit\s+reset\s+--hard\s+(origin|upstream)/"),
    # Live money and brokers
    ("live broker endpoint", r"(?<!paper-)api\.alpaca\.markets"),
    ("live broker credentials", r"\bALPACA_LIVE\w*|\bAPCA_LIVE\w*"),
    ("live payment keys", r"\bsk_live_|\brk_live_|\bstripe\b[^|;&]*--live\b"),
    # Secrets
    ("read secrets", r"(^|[\s/'\"=<])\.env(\.(?!example\b|sample\b|template\b)[\w.-]+)?(\s|$|['\";|&>)])"),
    ("dump environment", r"(^|[;&|]\s*)(printenv|env)\s*($|[;&|>])"),
    # Destructive deletes
    ("delete outside the repo", r"\brm\s+(-[a-z]*r[a-z]*f?|-[a-z]*f[a-z]*r)[a-z]*\s+(/|~|\$\{?HOME\}?|\.\.)(\s|/|$)"),
    # Tampering with the guardrails themselves
    ("edit the guardrails", r"^(?=.*(\.claude/(settings(\.local)?\.json|hooks/)|githooks/|guard-config\.json|(^|[\s'\"=/])(\.claude|githooks)/?(?=[\s;&|'\")]|$)))(?=.*(\b(rm|mv|cp|tee|chmod|chown|truncate|ln|install|touch|unlink)\b|\bsed\s+(-\w*\s+)*-i|\bperl\s+-\w*i|>>?\s*[\"']?[^\s;&|]*(\.claude/|githooks/|guard-config)|\bopen\(|write_text|\bgit\s+(checkout|restore|rm|mv)\b))"),
]

# Installs and paid actions are blocked unless the config allows them.
INSTALL_RULE = ("install software", r"\b(pip3?|uv\s+pip|poetry)\s+(install|add)\b(?=\s)(?!([ \t]+(-\S+))*[ \t]+((-r|--requirement)[ \t]+\S+|(-e|--editable)[ \t]+[\"']?\.[^\s;&|]*)([ \t]+(-\S+))*[ \t]*($|[;&|\n]))|\b(npm|pnpm|yarn)\s+(install|i|add)\s+(?!-)[^\s|;&]|\bbrew\s+install\b|\bapt(-get)?\s+install\b|\b(curl|wget)\b[^|;&]*\|\s*(ba|z)?sh\b")


def load_config():
    try:
        with open(CONFIG) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


TEMP_ROOTS = ("/tmp", "/private/tmp", "/var/folders", "/private/var/folders")


REDIRECT = r"(\d*|&)>>?\s*(&\d+|[^\s;&|()]+)|\d*<\s*[^\s;&|()<]+"
GUARD_DIRS = (".claude", "githooks")


def strip_redirects(command):
    """Drop output/input redirections (2>&1, > log, < file) so they aren't read as arguments."""
    return re.sub(REDIRECT, " ", command)


def segments(command):
    # Remove fd duplications (2>&1) and turn &> into > first, so a lone & still separates commands.
    command = re.sub(r"\d*>>?&\d+", " ", command)
    command = re.sub(r"&>(>?)", r">\1", command)
    command = re.sub(r"\$\{(\w+)\}", r"$\1", command)  # ${HOME} -> $HOME, so braces don't split it
    return [seg for seg in re.split(r"&&|\|\||[;|&\n(){}]", command) if seg.strip()]


def redirect_into_guardrails(command, project_dir, cwd=None):
    """A redirection that writes into .claude/ or githooks/, following cd."""
    if not project_dir:
        return False
    cur = cwd or project_dir
    protected = [os.path.join(project_dir, d) for d in GUARD_DIRS]
    for seg in segments(command):
        moved = follow_cd(words(strip_redirects(seg)), cur)
        if moved is not None:
            cur = moved
            continue
        for m in re.finditer(r"(\d*|&)>>?\s*([^\s;&|()]+)", seg):
            target = os.path.expanduser(m.group(2).strip("'\""))
            if not os.path.isabs(target):
                target = os.path.join(cur, target)
            if any(under(target, d) for d in protected):
                return True
    return False


def words(segment):
    try:
        return shlex.split(segment)
    except ValueError:
        return segment.split()


def under(path, root):
    path, root = os.path.realpath(path), os.path.realpath(root)
    return path == root or path.startswith(root.rstrip("/") + "/")


def follow_cd(w, cur):
    """Return the folder a `cd` segment moves to, or None if it isn't a cd."""
    if w and w[0] == "cd":
        target = os.path.expanduser(os.path.expandvars(w[1])) if len(w) > 1 else os.path.expanduser("~")
        return target if os.path.isabs(target) else os.path.normpath(os.path.join(cur or "", target))
    return None


def delete_outside_project(command, project_dir, cwd=None):
    """rm -r of a path that is not inside the project or a temp folder (follows cd)."""
    if not project_dir:
        return False
    temp_roots = TEMP_ROOTS + ((os.environ.get("TMPDIR", "").rstrip("/"),) if os.environ.get("TMPDIR") else ())
    cur = cwd or project_dir
    for seg in segments(command):
        w = words(strip_redirects(seg))
        moved = follow_cd(w, cur)
        if moved is not None:
            cur = moved
            continue
        while w and re.match(r"^\w+=", w[0]):
            w = w[1:]
        if w[:1] == ["sudo"]:
            w = w[1:]
        if not w or os.path.basename(w[0]) != "rm":
            continue
        flags = "".join(a[1:] for a in w[1:] if a.startswith("-") and not a.startswith("--"))
        if "r" not in flags.lower() and "--recursive" not in w:
            continue
        for arg in w[1:]:
            if arg.startswith("-"):
                continue
            target = os.path.expanduser(os.path.expandvars(arg))
            if "$" in target or "`" in target:
                return True  # unknown variable or command substitution: can't tell where it points
            if not os.path.isabs(target):
                target = os.path.join(cur, target)
            if under(target, project_dir) or any(under(target, t) for t in temp_roots if t):
                continue
            return True
    return False


def touch_guardrails_after_cd(command, project_dir, cwd=None):
    """rm/mv/cp/unlink/truncate/chmod of a path inside .claude/ or githooks/, following cd."""
    if not project_dir:
        return False
    cur = cwd or project_dir
    protected = [os.path.join(project_dir, d) for d in GUARD_DIRS]
    for seg in segments(command):
        w = words(strip_redirects(seg))
        moved = follow_cd(w, cur)
        if moved is not None:
            cur = moved
            continue
        while w and re.match(r"^\w+=", w[0]):
            w = w[1:]
        if w[:1] == ["sudo"]:
            w = w[1:]
        if not w or os.path.basename(w[0]) not in ("rm", "mv", "cp", "unlink", "truncate", "chmod", "ln", "install", "touch"):
            continue
        for arg in w[1:]:
            if arg.startswith("-"):
                continue
            target = os.path.expanduser(os.path.expandvars(arg))
            if not os.path.isabs(target):
                target = os.path.join(cur, target)
            if any(under(target, d) for d in protected):
                return True
    return False


def bare_push_from_main(command, cwd):
    """`git push` / `git push origin` with no branch named, while main or master is checked out."""
    cur = cwd
    for seg in segments(command):
        w = words(strip_redirects(seg))
        moved = follow_cd(w, cur)
        if moved is not None:
            cur = moved
            continue
        if len(w) < 2 or w[0] != "git":
            continue
        rest = [a for a in w[1:]]
        where = cur
        while rest and rest[0].startswith("-"):
            if rest[0] == "-C" and len(rest) > 1:
                where = rest[1] if os.path.isabs(rest[1]) else os.path.join(where or "", rest[1])
            rest = rest[2:] if rest[0] in ("-C", "-c") else rest[1:]
        if not rest or rest[0] != "push":
            continue
        positional = [a for a in rest[1:] if not a.startswith("-")]
        if len(positional) > 1:
            continue
        try:
            branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=where or None,
                                    capture_output=True, text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            branch = ""
        if branch in ("main", "master"):
            return True
    return False


def commit_skips_hooks(command):
    """`git commit -n` (short for --no-verify), also inside a flag group like -nm."""
    takes_value = set("mFCcSt")
    for seg in segments(command):
        w = words(strip_redirects(seg))
        while w and re.match(r"^\w+=", w[0]):
            w = w[1:]
        if len(w) < 2 or w[0] != "git":
            continue
        rest = w[1:]
        while rest and rest[0].startswith("-"):
            rest = rest[2:] if rest[0] in ("-C", "-c") else rest[1:]
        if not rest or rest[0] != "commit":
            continue
        skip = False
        for arg in rest[1:]:
            if skip:
                skip = False
                continue
            if arg.startswith("--") or not arg.startswith("-") or arg == "-":
                continue
            for ch in arg[1:]:
                if ch == "n":
                    return True
                if ch in takes_value:
                    if ch == arg[-1]:
                        skip = True
                    break
    return False


def check(command, config, project_dir=None, cwd=None):
    if delete_outside_project(command, project_dir, cwd):
        return "delete outside the repo"
    if redirect_into_guardrails(command, project_dir, cwd) or touch_guardrails_after_cd(command, project_dir, cwd):
        return "edit the guardrails"
    if bare_push_from_main(command, cwd or project_dir):
        return "push to main/master"
    if commit_skips_hooks(command):
        return "skip git hooks"
    rules = list(RULES)
    if not config.get("allow_installs", False):
        rules.append(INSTALL_RULE)
    for extra in config.get("extra_block_patterns", []):
        rules.append(("project rule", extra))
    allowed = [re.compile(p, re.I) for p in config.get("allow_patterns", [])]
    if any(a.search(command) for a in allowed):
        return None
    command = re.sub(r"''|\"\"", "", command)  # --for''ce -> --force
    plain = strip_redirects(command)
    # Redirections can look like package or branch names, so these rules read the command
    # without them. Every other rule reads both forms, so a filename in a redirect
    # (e.g. `cat < .env`) is still seen.
    plain_only = {"install software", "push to main/master", "force push"}
    for name, pattern in rules:
        texts = [plain] if name in plain_only else [command, plain]
        if any(re.search(pattern, t, re.I) for t in texts):
            return name
    return None


def main():
    try:
        event = json.load(sys.stdin)
    except ValueError:
        return 0
    if event.get("tool_name") != "Bash":
        return 0
    command = (event.get("tool_input") or {}).get("command", "")
    project_dir = os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd")
    blocked = check(command, load_config(), project_dir, event.get("cwd"))
    if blocked:
        sys.stderr.write(
            f"Blocked by R&E guardrails ({blocked}). This step needs Richie's "
            "approval. Stop and report what you wanted to run and why; do not "
            "look for another way to do it.\n"
        )
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
