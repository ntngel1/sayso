import glob
import os
from pathlib import Path
import re
import shlex
import subprocess

from sayso.hooks import check_draft, guard_approvals
from sayso.hooks.common import post_errors


READERS = {"cat", "head", "tail", "less", "more", "wc", "stat", "ls", "file", "diff", "cmp", "sha256sum", "shasum"}
SEPARATORS = {";", "&&", "||", "|", "&", "\n"}
PROTECTED = re.compile(r"(?<![\w.-])(?:" + "|".join(re.escape(name) for name in guard_approvals.PROTECTED) + r")(?![\w.-])")
GIT_WRITERS = {"checkout", "switch", "restore", "reset", "clean", "apply", "read-tree", "stash", "merge", "rebase", "cherry-pick", "revert"}


def protected(token, cwd, directories=False):
    found = PROTECTED.search(token)
    if found:
        return found.group()
    for value in [token, *glob.glob(os.path.join(cwd, os.path.expanduser(token)))]:
        path = Path(cwd) / os.path.expanduser(value)
        if path.resolve().name in guard_approvals.PROTECTED:
            return path.resolve().name
        if directories and path.is_dir():
            for name in guard_approvals.PROTECTED:
                if next(path.rglob(name), None):
                    return name
    return None


def readonly(words):
    if not words:
        return True
    command = Path(words[0]).name
    if command in READERS:
        return True
    if command in ("rg", "grep"):
        return not any(word in ("--pre", "--pre-glob") or word.startswith("--pre=") for word in words[1:])
    if command == "sed":
        return len(words) > 2 and words[1] == "-n" and bool(re.fullmatch(r"[0-9,$/\\.*^ -]+p", words[2]))
    if command == "git":
        return len(words) > 1 and words[1] in ("status", "diff", "show", "log", "ls-files", "rev-parse", "add", "commit") and not any(word.startswith(("--output", "--ext-diff", "--textconv")) for word in words)
    return False


def command_reason(words, cwd):
    if not words:
        return ""
    command = Path(words[0]).name
    if command == "sayso" and words[1:3] in (["chat", "answer"], ["hook", "chat"]):
        return "Оценки из чата записывает только хук по настоящему ответу владельца; не вызывай его через shell"
    if command == "sayso" and len(words) > 1 and words[1] in ("approve", "pin-approve"):
        return ""
    if any(guard_approvals.AMENDMENT_MARK in word for word in words) and not readonly(words) and not guard_approvals.owner_amended(cwd):
        return guard_approvals.AMENDMENT_REASON
    git_write = command == "git" and len(words) > 1 and words[1] in GIT_WRITERS
    directory_changes = command in ("rm", "rmdir", "mv", "cp", "rsync", "install") or git_write
    checked = list(words)
    if git_write:
        root = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True, timeout=2)
        checked.append(root.stdout.strip() if root.returncode == 0 else cwd)
    names = [name for word in checked for name in [protected(word, cwd, directory_changes)] if name]
    if names and (not readonly(words) or any(any(mark in word for mark in ("$(", "`", "(", ")")) for word in words)):
        name = names[0]
        return guard_approvals.REASON.format(name=name, writer=guard_approvals.PROTECTED[name])
    return ""


def reason(event):
    data = event.get("tool_input") or {}
    command = data.get("command")
    if not isinstance(command, str):
        raise ValueError("Нет текста shell-команды")
    cwds = {str(Path(event.get("cwd") or ".").resolve())}
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>()")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = "#"
    tokens = list(lexer)
    words, segments = [], []
    for token in tokens:
        if token in SEPARATORS:
            segments.append(words)
            words = []
        else:
            words.append(token)
    segments.append(words)
    for words in segments:
        if words and words[0] == "cd" and len(words) == 2:
            cwds |= {str((Path(cwd) / os.path.expanduser(words[1])).resolve()) for cwd in cwds}
        for cwd in sorted(cwds):
            for index, word in enumerate(words):
                if ">" in word and set(word) <= set("<>&|"):
                    target = words[index + 1] if index + 1 < len(words) else ""
                    if name := protected(target, cwd):
                        return guard_approvals.REASON.format(name=name, writer=guard_approvals.PROTECTED[name])
            if found := command_reason(words, cwd):
                return found
    return ""


def check_drafts(event):
    cwd = event.get("cwd") or "."
    root = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True, timeout=5)
    if root.returncode:
        return 0
    cwd = root.stdout.strip()
    result = subprocess.run(["git", "ls-files", "--modified", "--others", "--exclude-standard", "-z"],
                            cwd=cwd, capture_output=True, text=True, timeout=5)
    staged = subprocess.run(["git", "diff", "--cached", "--name-only", "-z"],
                            cwd=cwd, capture_output=True, text=True, timeout=5)
    if result.returncode or staged.returncode:
        return 0
    specs = {spec for name in (result.stdout + staged.stdout).split("\0") if name
             if (spec := check_draft.draft_dir(Path(cwd) / name))}
    found = [check_draft.reason("shell", errors) for spec in specs if (errors := check_draft.draft_errors(spec))]
    if found:
        return post_errors("\n".join(found), codex=True)
    return 0
