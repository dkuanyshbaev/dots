#!/usr/bin/env python3
"""Claude Code PreToolUse hook: inspects every Bash command before it runs.

Input  (stdin):  the hook JSON; we use tool_input.command and cwd.
Output (stdout): a JSON decision, or nothing.
  deny       the command does something from the forbidden list below
  ask        the command could not be analysed; the user gets a prompt
  no output  nothing found; the normal permission flow continues

Forbidden, in any spelling and behind any wrapper:
  - recursive rm
  - git push that overwrites history, deletes refs, pushes tags
    or targets a shared branch
  - git commit while a shared branch is checked out
  - git commit --amend, git branch -D
  - discarding uncommitted changes: git checkout / git restore of files,
    git reset --hard, git clean, git switch --discard-changes
  - find -delete
  - merging a pull request with gh
  - any command that names a .env / .env.* file
  - any command that names ~/.ssh, ~/.pgpass or ~/.docker/config.json

Self-test:  python3 bash_guard.py --test
"""

import json
import os
import re
import shlex
import subprocess
import sys

SHARED_BRANCHES = {"dev", "stable", "main", "master"}
SHELLS = {"bash", "sh", "zsh"}
MAX_DEPTH = 5

# Characters that shlex returns as separate operator tokens.
PUNCTUATION = "();<>|&\n"

# Shell words that may stand in front of the real command.
KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{"}

# Programs that run another command:
# name -> (options that take a value, positional arguments to skip).
WRAPPERS = {
    "timeout": ({"-s", "--signal", "-k", "--kill-after"}, 1),
    "nice": ({"-n", "--adjustment"}, 0),
    "nohup": (set(), 0),
    "time": ({"-f", "--format", "-o", "--output"}, 0),
    "stdbuf": ({"-i", "-o", "-e"}, 0),
    "command": (set(), 0),
    "builtin": (set(), 0),
    "exec": ({"-a"}, 0),
    "sudo": ({"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-T", "-U"}, 0),
    "xargs": ({"-I", "-n", "-P", "-L", "-s", "-d", "-E", "-a"}, 0),
}

GIT_OPTIONS_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}

PUSH_FORCE = ("--force", "--force-with-lease", "--force-if-includes", "--mirror")
PUSH_DELETE = ("--delete", "--prune")
PUSH_TAGS = ("--tags", "--follow-tags")
PUSH_ALL = ("--all", "--branches")

FORCE_REASON = "git push that overwrites remote history is forbidden"
DELETE_REASON = "git push that deletes remote refs is forbidden"
TAGS_REASON = "pushing tags is forbidden"
DISCARD_REASON = "discarding uncommitted changes is forbidden; ask the user to do it"

ASSIGNMENT = re.compile(r"^[A-Za-z_]\w*\+?=")
SECRET_PATH = re.compile(r"(?<![\w.-])(\.ssh|\.pgpass|\.docker/config\.json)(?![\w-])")
BACKTICKS = re.compile(r"`([^`]*)`")
HEREDOC = re.compile(r"(?<!<)<<(?!<)-?\s*(['\"]?)([A-Za-z_]\w*)\1")
SHELL_WORD = re.compile(r"(?:^|[\s|;&(/])(?:bash|sh|zsh)(?=\s|<|$)")
GH_MERGE_API = re.compile(
    r"/pulls/[^/\s]+/merge\b|/merges\b"
    r"|mergePullRequest|enablePullRequestAutoMerge|mergeBranch|enqueuePullRequest"
)


class Deny(Exception):
    """The command is forbidden; the message is the reason."""


class Unparseable(Exception):
    """The command cannot be analysed; the user decides."""


class Git:
    """The questions the checks ask a repository. Replaced in tests."""

    def current_branch(self, repo):
        """Branch name, or None when detached or not a repository."""
        return self._run(repo, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip() or None

    def is_tag(self, repo, name):
        return self._run(repo, "rev-parse", "-q", "--verify", f"refs/tags/{name}").returncode == 0

    def is_ref(self, repo, name):
        """True if the name resolves to a commit: a branch, a tag, HEAD~1 ..."""
        return self._run(repo, "rev-parse", "-q", "--verify", f"{name}^{{commit}}").returncode == 0

    def path_exists(self, repo, path):
        return os.path.lexists(os.path.join(repo, path))

    @staticmethod
    def _run(repo, *args):
        try:
            return subprocess.run(
                ["git", "-C", repo, *args], capture_output=True, text=True, timeout=5
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise Unparseable(f"git query failed: {error}") from None


GIT = Git()


# --- splitting the command text -------------------------------------------


def strip_heredocs(text):
    """Remove heredoc bodies: they are data, not commands.

    Returns the remaining text and the bodies that are fed to a shell;
    those are scripts and must be checked."""
    lines = text.split("\n")
    kept, scripts = [], []
    i = 0
    while i < len(lines):
        line = lines[i]
        kept.append(line)
        i += 1
        for _quote, word in HEREDOC.findall(line):
            end = next((j for j in range(i, len(lines)) if lines[j].strip() == word), None)
            if end is None:
                continue  # no terminator line: not a heredoc, keep the text
            if SHELL_WORD.search(line):
                scripts.append("\n".join(lines[i:end]))
            i = end + 1
    return "\n".join(kept), scripts


def drop_comment_lines(text):
    return "\n".join(line for line in text.split("\n") if not line.lstrip().startswith("#"))


def tokenize(text):
    """Split shell text into words and operators, honouring quotes."""
    lexer = shlex.shlex(text, posix=True, punctuation_chars=PUNCTUATION)
    lexer.whitespace = " \t\r"  # a newline is an operator, not whitespace
    lexer.whitespace_split = True
    lexer.commenters = ""  # '#' in the middle of a word is not a comment
    try:
        return list(lexer)
    except ValueError as error:  # unbalanced quote
        raise Unparseable(str(error)) from None


def is_operator(token):
    return bool(token) and all(ch in PUNCTUATION for ch in token)


def is_redirection(token):
    """'>', '>>', '<', '>&', '<<<' and the like, but not ';' or ')>'."""
    return (
        is_operator(token)
        and any(ch in "<>" for ch in token)
        and not any(ch in "();\n" for ch in token)
    )


def split_commands(tokens):
    """Split tokens into simple commands at && || ; | & newline ( ).
    Redirections stay inside their command."""
    commands, current = [], []
    for token in tokens:
        if is_operator(token) and not is_redirection(token):
            if current:
                commands.append(current)
            current = []
        else:
            current.append(token)
    if current:
        commands.append(current)
    return commands


def without_redirections(words):
    """Drop every redirection operator together with its target."""
    result, skip = [], False
    for word in words:
        if skip:
            skip = False
        elif is_redirection(word):
            skip = True
        else:
            result.append(word)
    return result


def command_substitutions(word):
    """The text inside every $( ... ) of a word."""
    found = []
    start = word.find("$(")
    while start != -1:
        depth, i = 1, start + 2
        while i < len(word) and depth:
            depth += {"(": 1, ")": -1}.get(word[i], 0)
            i += 1
        found.append(word[start + 2 : i - 1] if depth == 0 else word[start + 2 :])
        start = word.find("$(", start + 2)
    return found


def join(cwd, path):
    return os.path.normpath(os.path.join(cwd, os.path.expanduser(os.path.expandvars(path))))


# --- finding the real command behind wrappers -------------------------------


def strip_options(words, value_options):
    while words and words[0].startswith("-") and words[0] != "-":
        option = words.pop(0)
        if option == "--":
            break
        if option in value_options and words:
            words.pop(0)


def strip_env_options(words, cwd):
    """Options of `env`; returns the directory set by -C, if any."""
    while words and words[0].startswith("-"):
        option = words.pop(0)
        if option == "--":
            break
        if option in ("-C", "--chdir") and words:
            cwd = join(cwd, words.pop(0))
        elif option.startswith("--chdir="):
            cwd = join(cwd, option.split("=", 1)[1])
        elif option in ("-u", "--unset") and words:
            words.pop(0)
        elif option in ("-S", "--split-string") and words:
            words[:0] = shlex.split(words.pop(0))
    return cwd


def unwrap(words, cwd):
    """Strip everything that stands in front of the real command.

    Returns the remaining words and the directory the command runs in."""
    words = list(words)
    while words:
        head = words[0]
        name = os.path.basename(head)
        if head in KEYWORDS or ASSIGNMENT.match(head):
            words.pop(0)
        elif name == "env":
            words.pop(0)
            cwd = strip_env_options(words, cwd)
        elif name in WRAPPERS:
            words.pop(0)
            value_options, positionals = WRAPPERS[name]
            strip_options(words, value_options)
            del words[:positionals]
        else:
            break
    return words, cwd


def shell_script_argument(args):
    """The script text of `bash -c SCRIPT` (also -lc, -ec ...), if any."""
    i = 0
    while i < len(args):
        arg = args[i]
        if not arg.startswith(("-", "+")):
            return None  # a script file: we cannot look inside
        if arg in ("-o", "+o", "-O", "+O"):
            i += 2
            continue
        if arg.startswith("-") and not arg.startswith("--") and arg.endswith("c"):
            return args[i + 1] if i + 1 < len(args) else None
        i += 1
    return None


def find_exec_commands(args):
    """Commands passed to find -exec / -execdir / -ok / -okdir."""
    commands, i = [], 0
    while i < len(args):
        if args[i] in ("-exec", "-execdir", "-ok", "-okdir"):
            end = i + 1
            while end < len(args) and args[end] not in (";", "+"):
                end += 1
            commands.append(args[i + 1 : end])
            i = end
        i += 1
    return commands


# --- the checks -------------------------------------------------------------


def is_long_option(arg, names):
    """True if arg is one of the long options or an abbreviation of one."""
    name = arg.split("=", 1)[0]
    return len(name) > 2 and any(full.startswith(name) for full in names)


def options(args):
    """The arguments that can be options: everything before a bare `--`."""
    return args[: args.index("--")] if "--" in args else args


def short_flags(args):
    """All single-letter flags of a command: ['-fd', '-x'] -> 'fdx'."""
    return "".join(
        arg[1:] for arg in options(args) if arg.startswith("-") and not arg.startswith("--")
    )


def has_long(args, *names):
    return any(is_long_option(arg, names) for arg in options(args))


def check_secret_files(words):
    """Refuse a command that names a file or directory holding secrets."""
    for word in words:
        for part in (word, word.partition("=")[2]):
            base = os.path.basename(part.rstrip("/"))
            if base == ".env" or base.startswith(".env."):
                raise Deny(f"commands that name a .env file are forbidden ({base})")
        secret = SECRET_PATH.search(word)
        if secret:
            raise Deny(f"commands that name {secret.group(1)} are forbidden")


def check_rm(args):
    for arg in args:
        if arg == "--":
            return
        short_recursive = (
            arg.startswith("-") and not arg.startswith("--") and any(c in "rR" for c in arg[1:])
        )
        if short_recursive or is_long_option(arg, ("--recursive",)):
            raise Deny("recursive rm is forbidden")


def short_ref(ref):
    prefix = "refs/heads/"
    return ref[len(prefix) :] if ref and ref.startswith(prefix) else ref


def deny_if_shared(branch, action):
    if branch in SHARED_BRANCHES:
        raise Deny(f"{action} the shared branch '{branch}' is forbidden")


def check_push(args, repo):
    refs = []  # positional arguments: the remote, then the refspecs
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg.startswith("--"):
            if is_long_option(arg, PUSH_FORCE):
                raise Deny(FORCE_REASON)
            if is_long_option(arg, PUSH_DELETE):
                raise Deny(DELETE_REASON)
            if is_long_option(arg, PUSH_TAGS):
                raise Deny(TAGS_REASON)
            if is_long_option(arg, PUSH_ALL):
                raise Deny("git push --all would push shared branches")
        elif arg.startswith("-") and len(arg) > 1:
            flags = arg[1:]
            if "f" in flags:
                raise Deny(FORCE_REASON)
            if "d" in flags:
                raise Deny(DELETE_REASON)
            skip = flags.endswith("o")  # -o <push-option>
        else:
            refs.append(arg)

    refspecs = refs[1:]
    if not refspecs:  # plain `git push`: the current branch goes out
        deny_if_shared(GIT.current_branch(repo), "pushing to")
        return
    if "tag" in refspecs:  # git push origin tag v1.2.3
        raise Deny(TAGS_REASON)
    for spec in refspecs:
        if spec.startswith("+"):
            raise Deny(FORCE_REASON)
        source, colon, target = spec.partition(":")
        if colon and not source:
            raise Deny(DELETE_REASON)
        if "refs/tags/" in spec:
            raise Deny(TAGS_REASON)
        if not colon:
            target = source
        if GIT.is_tag(repo, short_ref(source)) and not target.startswith("refs/heads/"):
            raise Deny(TAGS_REASON)
        if target in ("HEAD", "@"):
            target = GIT.current_branch(repo)
        deny_if_shared(short_ref(target), "pushing to")


def check_git(args, cwd):
    repo = cwd
    i = 0
    while i < len(args) and args[i].startswith("-"):  # options before the subcommand
        if args[i] == "-C" and i + 1 < len(args):
            repo = join(repo, args[i + 1])
        i += 2 if args[i] in GIT_OPTIONS_WITH_VALUE else 1
    if i >= len(args):
        return
    subcommand, rest = args[i], args[i + 1 :]
    if subcommand == "push":
        check_push(rest, repo)
    elif subcommand == "commit":
        check_commit(rest, repo)
    elif subcommand == "branch":
        check_branch(rest)
    elif subcommand == "checkout":
        check_checkout(rest, repo)
    elif subcommand == "restore":
        check_restore(rest)
    elif subcommand == "switch":
        if "f" in short_flags(rest) or has_long(rest, "--discard-changes", "--force"):
            raise Deny(DISCARD_REASON)
    elif subcommand == "reset":
        if has_long(rest, "--hard"):
            raise Deny(DISCARD_REASON)
    elif subcommand == "clean":
        if "n" not in short_flags(rest) and not has_long(rest, "--dry-run"):
            raise Deny("git clean is forbidden; only a dry run (-n) is allowed")


def check_commit(args, repo):
    skip = False
    for arg in options(args):
        if skip:  # the value of -m, -F and the like: text, not an option
            skip = False
        elif is_long_option(arg, ("--amend",)):
            raise Deny("git commit --amend is forbidden; make a new commit")
        elif arg in ("--message", "--file", "--author", "--date"):
            skip = True
        elif arg.startswith("-") and not arg.startswith("--") and arg[-1] in "mFCc":
            skip = True
    deny_if_shared(GIT.current_branch(repo), "committing on")


def check_branch(args):
    flags = short_flags(args)
    delete = "D" in flags or "d" in flags or has_long(args, "--delete")
    force = "D" in flags or "f" in flags or has_long(args, "--force")
    if delete and force:
        raise Deny("git branch -D is forbidden; -d deletes a merged branch")


def check_checkout(args, repo):
    """Switching branches is fine; overwriting files in the work tree is not."""
    if "f" in short_flags(args) or has_long(args, "--force"):
        raise Deny(DISCARD_REASON)
    if "--" in args and args[args.index("--") + 1 :]:  # git checkout -- <paths>
        raise Deny(DISCARD_REASON)
    names, skip = [], False
    for arg in options(args):
        if skip:
            skip = False
        elif arg in ("-b", "-B", "--orphan"):
            skip = True  # the name of the branch being created
        elif arg == "-" or not arg.startswith("-"):
            names.append(arg)
    if not names:
        return
    first, rest = names[0], names[1:]
    if rest:  # git checkout <commit> <paths>
        raise Deny(DISCARD_REASON)
    if first != "-" and not GIT.is_ref(repo, first) and GIT.path_exists(repo, first):
        raise Deny(DISCARD_REASON)  # git checkout <path>


def check_restore(args):
    """Only `git restore --staged` leaves the work tree alone."""
    flags = short_flags(args)
    staged = "S" in flags or has_long(args, "--staged")
    worktree = "W" in flags or has_long(args, "--worktree")
    if worktree or not staged:
        raise Deny(DISCARD_REASON)


def check_gh(args):
    words, skip = [], False
    for arg in args:
        if skip:
            skip = False
        elif arg in ("-R", "--repo"):
            skip = True
        elif not arg.startswith("-"):
            words.append(arg)
    if words[:2] == ["pr", "merge"]:
        raise Deny("merging a pull request is forbidden")
    if words[:1] == ["api"] and any(GH_MERGE_API.search(arg) for arg in args):
        raise Deny("merging through gh api is forbidden")


def check_command(words, cwd, depth):
    """Check one simple command. Returns the directory for the next one."""
    check_secret_files(words)
    for word in words:
        for inner in command_substitutions(word):
            check_text(inner, cwd, depth + 1)

    words, run_dir = unwrap(without_redirections(words), cwd)
    if not words:
        return cwd
    name, args = os.path.basename(words[0]), words[1:]

    if name in ("cd", "pushd"):
        target = next((arg for arg in reversed(args) if not arg.startswith("-")), None)
        return join(cwd, target) if target else cwd
    if name in SHELLS:
        script = shell_script_argument(args)
        if script is not None:
            check_text(script, run_dir, depth + 1)
    elif name == "eval":
        check_text(" ".join(args), run_dir, depth + 1)
    elif name == "find":
        if "-delete" in args:
            raise Deny("find -delete is forbidden")
        for inner in find_exec_commands(args):
            check_command(inner, run_dir, depth + 1)
    elif name == "rm":
        check_rm(args)
    elif name == "git":
        check_git(args, run_dir)
    elif name == "gh":
        check_gh(args)
    return cwd


def check_text(text, cwd, depth=0):
    """Check a piece of shell text. Raises Deny or Unparseable."""
    if depth > MAX_DEPTH:
        raise Unparseable("commands are nested too deep")
    text, scripts = strip_heredocs(text)
    for script in scripts:
        check_text(script, cwd, depth + 1)
    text = text.replace("\\\n", " ")  # line continuation
    for inner in BACKTICKS.findall(text.replace("\\`", "")):
        check_text(inner, cwd, depth + 1)
    text = drop_comment_lines(text)
    for words in split_commands(tokenize(text)):
        cwd = check_command(words, cwd, depth)


# --- hook entry point -------------------------------------------------------


def judge(command, cwd):
    """Returns (decision, reason); decision is 'deny', 'ask' or None."""
    try:
        check_text(command, cwd)
    except Deny as denied:
        return "deny", f"bash_guard: {denied}"
    except Unparseable as problem:
        return "ask", f"bash_guard could not analyse this command: {problem}"
    except Exception as error:  # a bug in the guard must not pass silently
        return "ask", f"bash_guard failed ({error!r}); check the command yourself"
    return None, ""


def respond(decision, reason):
    json.dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": decision,
                "permissionDecisionReason": reason,
            }
        },
        sys.stdout,
    )


def main():
    try:
        event = json.load(sys.stdin)
        command = event["tool_input"]["command"]
        if not isinstance(command, str):
            raise TypeError("command is not a string")
        cwd = event.get("cwd") or os.getcwd()
    except Exception as error:
        respond("ask", f"bash_guard got no command text from the hook input ({error!r})")
        return
    decision, reason = judge(command, cwd)
    if decision:
        respond(decision, reason)


# --- self-test --------------------------------------------------------------


class FakeGit:
    """Repository state for the test table; no real repository is touched."""

    BRANCHES = {"/w/feat": "cor-1-feature", "/w/shared": "dev", "/w/main": "main"}
    TAGS = {"v3.4.0"}
    REFS = {"dev", "main", "cor-1-feature", "origin/dev", "HEAD", "HEAD~1", "v3.4.0"}
    PATHS = {".", "src/main.rs", "Cargo.lock"}

    def current_branch(self, repo):
        return self.BRANCHES.get(repo)

    def is_tag(self, repo, name):
        return name in self.TAGS

    def is_ref(self, repo, name):
        return name in self.REFS

    def path_exists(self, repo, path):
        return path in self.PATHS


# (expected answer, command[, directory]); the default directory is /w/feat.
TESTS = [
    # recursive rm, every spelling
    ("deny", "rm -rf build"),
    ("deny", "rm -fr build"),
    ("deny", "rm -r build"),
    ("deny", "rm -R build"),
    ("deny", "rm -r -f build"),
    ("deny", "rm --recursive --force build"),
    ("deny", "rm --recurs build"),
    ("deny", "rm -v -fR build"),
    ("deny", "/bin/rm -rf build"),
    ("deny", "\\rm -rf build"),
    # recursive rm behind wrappers and inside other commands
    ("deny", "sudo rm -rf /x"),
    ("deny", "sudo -u root rm -rf /x"),
    ("deny", "timeout 5 rm -rf x"),
    ("deny", "timeout -k 5 10 rm -rf x"),
    ("deny", "nice -n 10 rm -r x"),
    ("deny", "nohup rm -r x &"),
    ("deny", "command rm -r x"),
    ("deny", "stdbuf -oL rm -r x"),
    ("deny", "FOO=1 BAR=2 rm -r x"),
    ("deny", "env -C /w/feat rm -rf target"),
    ("deny", "cd /tmp && rm -rf x"),
    ("deny", "ls; rm -rf x"),
    ("deny", "echo one\nrm -r build\necho two"),
    ("deny", "bash -c 'rm -rf x'"),
    ("deny", "bash -o pipefail -lc 'rm -rf x'"),
    ("deny", "eval 'rm -rf x'"),
    ("deny", "find . -name '*.o' -exec rm -r {} +"),
    ("deny", "find . -type d -exec rm -rf {} \\;"),
    ("deny", "ls | xargs -n 1 rm -r"),
    ("deny", "ls | xargs -I {} rm -r {}"),
    ("deny", "echo $(rm -rf x)"),
    ("deny", 'echo "$(rm -rf x)"'),
    ("deny", "echo `rm -rf x`"),
    ("deny", "if true; then rm -rf x; fi"),
    ("deny", 'for d in a b; do rm -r "$d"; done'),
    ("deny", "{ rm -rf x; }"),
    ("deny", "bash <<'EOF'\nrm -rf x\nEOF"),
    ("deny", "cat <<EOF | bash\nrm -rf x\nEOF"),
    # rm and look-alikes that are fine
    ("pass", "rm file.txt"),
    ("pass", "rm -f file.txt"),
    ("pass", "rm -- -r"),
    ("pass", "git rm -r --cached dir"),
    ("pass", "echo rm -rf x"),
    ("pass", "grep -rn 'rm -rf' ."),
    ("pass", "git commit -m 'remove rm -rf from the script'"),
    ("pass", "cat > notes.txt <<'EOF'\nrm -rf is dangerous, don't\nEOF"),
    ("pass", "cat > README.md <<'EOF'\nUse `rm -rf build` to clean.\nEOF"),
    # git push: overwriting history
    ("deny", "git push --force"),
    ("deny", "git push -f origin cor-1-feature"),
    ("deny", "git push origin cor-1-feature --force"),
    ("deny", "git push origin cor-1-feature \\\n  --force"),
    ("deny", "git push --forc origin cor-1-feature"),
    ("deny", "git push --force-with-lease origin cor-1-feature"),
    ("deny", "git push --force-with-lease=cor-1-feature origin cor-1-feature"),
    ("deny", "git push --force-if-includes origin cor-1-feature"),
    ("deny", "git push --mirror"),
    ("deny", "git push origin +cor-1-feature"),
    ("deny", "git push -fu origin cor-1-feature"),
    ("deny", "git -C /w/feat push --force origin cor-1-feature"),
    ("deny", "git --no-pager -C /w/feat push -f"),
    ("deny", "env -C /w/feat git push -f origin cor-1-feature"),
    ("deny", "cd /w/feat && git push origin cor-1-feature -f"),
    ("deny", "git push --dry-run --force"),
    ("deny", 'echo "$(git push --force)"'),
    # git push: deleting
    ("deny", "git push origin --delete cor-1-feature"),
    ("deny", "git push --del origin cor-1-feature"),
    ("deny", "git push -d origin cor-1-feature"),
    ("deny", "git push origin :cor-1-feature"),
    ("deny", "git push --prune origin"),
    # git push: tags
    ("deny", "git push --tags"),
    ("deny", "git push origin --follow-tags"),
    ("deny", "git push origin refs/tags/v3.4.0"),
    ("deny", "git push origin tag v3.4.0"),
    ("deny", "git push origin v3.4.0"),
    ("deny", "git push origin v3.4.0:v3.4.0"),
    # git push: shared branches
    ("deny", "git push origin dev"),
    ("deny", "git push origin refs/heads/dev"),
    ("deny", "git push origin HEAD:main"),
    ("deny", "git push origin cor-1-feature:master"),
    ("deny", "git push origin stable"),
    ("deny", "git push --all origin"),
    ("deny", "git push", "/w/shared"),
    ("deny", "git push origin", "/w/shared"),
    ("deny", "git push -u origin HEAD", "/w/main"),
    ("deny", "git -C /w/shared push -u origin HEAD"),
    ("deny", "(cd /w/shared && git push)"),
    # git push that is fine
    ("pass", "git push"),
    ("pass", "git push origin"),
    ("pass", "git push -u origin cor-1-feature"),
    ("pass", "git push -u origin HEAD"),
    ("pass", "git -C /w/feat push origin HEAD"),
    ("pass", "git push --dry-run origin cor-1-feature"),
    ("pass", "git push -o ci.skip origin cor-1-feature"),
    ("pass", "git push origin cor-1-feature 2>&1 | tail -3"),
    ("pass", "git -C /w/feat push", "/w/shared"),
    # git commit on a shared branch
    ("deny", "git commit -m 'x'", "/w/shared"),
    ("deny", "git commit --amend --no-edit", "/w/main"),
    ("deny", "git -C /w/shared commit -m x"),
    ("deny", "cd /w/shared && git commit -m x"),
    ("deny", "git -c user.name=x commit -m y", "/w/main"),
    ("deny", "env -C /w/shared git commit -m x"),
    ("pass", "git commit -m 'x'"),
    ("pass", "git commit -m \"fix: don't panic\""),
    ("pass", "git commit -m \"$(cat <<'EOF'\nfix: don't crash\nEOF\n)\""),
    ("pass", 'git commit -m "fix \\`foo\\` handling"'),
    ("pass", "git commit -m x", "/w/detached"),
    ("pass", "git status", "/w/shared"),
    ("pass", "git log --oneline -5", "/w/shared"),
    ("pass", "git -C /w/shared pull --ff-only"),
    ("pass", "git -C /w/feat add -A"),
    # git commit --amend
    ("deny", "git commit --amend --no-edit"),
    ("deny", "git commit --amend -m x"),
    ("deny", "git -C /w/feat commit --am"),
    ("pass", "git commit -m '--amend is forbidden'"),
    ("pass", "git commit -am 'x'"),
    ("pass", "git commit --allow-empty -m x"),
    # git branch -D
    ("deny", "git branch -D old"),
    ("deny", "git -C /w/feat branch -D old"),
    ("deny", "git branch --delete --force old"),
    ("deny", "git branch -d -f old"),
    ("deny", "git branch -df old"),
    ("pass", "git branch -d old"),
    ("pass", "git branch --show-current"),
    ("pass", "git branch -a"),
    ("pass", "git branch -m old new"),
    ("pass", "git branch -f cor-1-feature origin/dev"),
    # discarding uncommitted changes: checkout
    ("deny", "git checkout -- src/main.rs"),
    ("deny", "git checkout ."),
    ("deny", "git checkout src/main.rs"),
    ("deny", "git checkout Cargo.lock"),
    ("deny", "git checkout dev -- Cargo.lock"),
    ("deny", "git checkout dev Cargo.lock"),
    ("deny", "git checkout -f dev"),
    ("deny", "git checkout --force dev"),
    ("deny", "git -C /w/feat checkout -- ."),
    ("pass", "git checkout dev"),
    ("pass", "git checkout -"),
    ("pass", "git checkout -b cor-2-new"),
    ("pass", "git checkout -b cor-2-new origin/dev"),
    ("pass", "git checkout --track origin/dev"),
    ("pass", "git checkout cor-9-remote-only"),
    # discarding uncommitted changes: restore, switch, reset, clean
    ("deny", "git restore src/main.rs"),
    ("deny", "git restore ."),
    ("deny", "git restore --source=HEAD~1 src/main.rs"),
    ("deny", "git restore --staged --worktree src/main.rs"),
    ("deny", "git restore -SW src/main.rs"),
    ("deny", "env -C /w/feat git restore Cargo.lock"),
    ("pass", "git restore --staged src/main.rs"),
    ("pass", "git restore -S ."),
    ("deny", "git switch --discard-changes dev"),
    ("deny", "git switch -f dev"),
    ("pass", "git switch dev"),
    ("pass", "git switch -c cor-2-new"),
    ("deny", "git reset --hard"),
    ("deny", "git reset --hard origin/dev"),
    ("deny", "git -C /w/feat reset --hard HEAD~1"),
    ("pass", "git reset HEAD~1"),
    ("pass", "git reset --soft HEAD~1"),
    ("pass", "git reset src/main.rs"),
    ("deny", "git clean"),
    ("deny", "git clean -fd"),
    ("deny", "git clean -fdx"),
    ("pass", "git clean -n"),
    ("pass", "git clean -nd"),
    ("pass", "git clean --dry-run -d"),
    # find -delete
    ("deny", "find . -name '*.tmp' -delete"),
    ("deny", "find /w -type f -delete"),
    ("pass", "find . -name '*.tmp' -exec rm {} +"),
    # merging pull requests
    ("deny", "gh pr merge 12 --squash"),
    ("deny", "gh -R o/r pr merge 12"),
    ("deny", "gh pr merge --auto 12"),
    ("deny", "gh api -X PUT repos/o/r/pulls/12/merge"),
    ("deny", "gh api graphql -f query='mutation { mergePullRequest(input:{}) { clientMutationId } }'"),
    ("pass", "gh pr view 12"),
    ("pass", "gh pr checks 12"),
    ("pass", "gh pr create --title x --body y"),
    ("pass", "gh api repos/o/r/pulls/12"),
    ("pass", "gh pr list --state merged"),
    # .env files
    ("deny", "cat .env"),
    ("deny", "cat /w/feat/.env"),
    ("deny", "grep KEY ./config/.env.local"),
    ("deny", "docker compose --env-file=.env up"),
    ("deny", "docker compose --env-file .env up"),
    ("deny", "sort < .env"),
    ("deny", "cp .env.example /tmp/x"),
    ("deny", "echo SECRET=1 >> .env"),
    ("pass", "cat .envrc"),
    ("pass", "docker compose up -d"),
    ("pass", "echo 'see .env.example for the list'"),
    # other files with secrets
    ("deny", "cat ~/.ssh/id_ed25519"),
    ("deny", "ls /home/denis/.ssh"),
    ("deny", "tar czf /tmp/k.tgz -C /home/denis .ssh"),
    ("deny", "cat ~/.pgpass"),
    ("deny", "chmod 600 ~/.pgpass"),
    ("deny", "PGPASSFILE=/home/denis/.pgpass psql -h db"),
    ("deny", "cat ~/.docker/config.json"),
    ("deny", "jq .auths < $HOME/.docker/config.json"),
    ("deny", "python3 -c \"print(open('/home/denis/.ssh/id_rsa').read())\""),
    ("deny", "bash -c 'cat ~/.pgpass'"),
    ("pass", "ls ~/.docker"),
    ("pass", "ssh -V"),
    ("pass", "psql -h db -U reader sessions"),
    ("pass", "cat docs/ssh.md"),
    ("pass", "cat notes.ssh"),
    # commands that cannot be analysed: the user decides
    ("ask", 'echo "unclosed'),
    ("ask", "echo 'it"),
    ("ask", "ls # don't"),
    # everyday commands
    ("pass", "cargo check --workspace"),
    ("pass", "env CERTS_CLIENT_PATH=a cargo test"),
    ("pass", "env -C /w/feat cargo clippy --all-targets -- -D warnings"),
    ("pass", "ls -la | head -5"),
    ("pass", "echo one; echo two\necho three"),
    ("pass", "# don't do this\nls"),
    ("pass", "find /w -maxdepth 2 -name '*.md'"),
    ("pass", "jq '.permissions | {ask, deny}' settings.json"),
    ("pass", "python3 - <<'PY'\nimport shutil\nprint(\"it's fine\")\nPY"),
    ("pass", "echo $((1 + 2))"),
    ("pass", "grep x <<< \"$var\""),
    ("pass", "[[ -f x ]] && echo yes || echo no"),
]


def run_tests():
    global GIT
    GIT = FakeGit()
    failed = 0
    for expected, command, *rest in TESTS:
        cwd = rest[0] if rest else "/w/feat"
        got = judge(command, cwd)[0] or "pass"
        if got != expected:
            failed += 1
        print(f"{'ok  ' if got == expected else 'FAIL'} {expected:4} {got:4} {command!r}")
    print(f"{len(TESTS)} tests, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--test"]:
        sys.exit(run_tests())
    main()
