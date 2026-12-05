import glob
import io
import os
from pathlib import Path
import re
import shlex
import subprocess

from sayso.hooks import check_draft, guard_approvals, python_guard


READERS = {"cat", "head", "tail", "less", "more", "wc", "stat", "ls", "file", "diff", "cmp", "sha256sum", "shasum", "jq"}
SEPARATORS = {";", "&&", "||", "|", "&", "\n"}
PROTECTED = re.compile(r"(?<![\w.-])(?:" + "|".join(re.escape(name) for name in guard_approvals.PROTECTED) + r")(?![\w.-])")
GIT_WRITERS = {"checkout", "switch", "restore", "reset", "clean", "apply", "read-tree", "stash", "merge", "rebase", "cherry-pick", "revert"}
PUNCTUATION = ";&|<>()\n"
HEREDOC = re.compile(r"""(?<![<\\])<<(-?)[ \t]*(?:'([^'\n]+)'|"([^"\n]+)"|([\w.-]+))(?=$|[\s;&|<>()])""")
BODY_WORD = re.compile(r"""'([^'\n]+)'|"([^"\n]+)"|([^\s'"`\\;<>|&(){}\[\],=]+)""")
PYTHON_STDIN = re.compile(r"python(?:3(?:\.[0-9]+)?)?[ \t]+-[ \t]*")
SED_ADDRESS = r"(?:[0-9]+|\$|/(?:[^/\\\n]|\\.)*/)"
SED_PRINT = rf"[ \t]*(?:{SED_ADDRESS}(?:[ \t]*,[ \t]*(?:{SED_ADDRESS}|\+[0-9]+))?)?[ \t]*p[ \t]*"
SED_PRINT_SCRIPT = re.compile(rf"{SED_PRINT}(?:[;\n]{SED_PRINT})*[;\n]?")


class ShellInput(io.StringIO):
    def readline(self, size=-1):
        # shlex читает хвост комментария через readline, а перевод строки отделяет следующую команду.
        line = super().readline(size)
        if line.endswith("\n"):
            self.seek(self.tell() - 1)
        return line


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
        return (len(words) > 2 and words[1] == "-n" and bool(SED_PRINT_SCRIPT.fullmatch(words[2]))
                and (words[3:4] == ["--"] or not any(word.startswith("-") for word in words[3:])))
    if command == "git":
        return len(words) > 1 and words[1] in ("status", "diff", "show", "log", "ls-files", "rev-parse", "add", "commit") and not any(word.startswith(("--output", "--ext-diff", "--textconv")) for word in words)
    return False


def git_location(words, cwd):
    index = 1
    while words[index:index + 1] == ["-C"] and index + 1 < len(words):
        directory = words[index + 1]
        if directory:
            cwd = str((Path(cwd) / os.path.expanduser(directory)).resolve())
        index += 2
    return [words[0], *words[index:]], cwd


def git_restore_scope(args, cwd):
    paths = args[1:] if args[:1] == ["--"] else args
    if not paths or any(not re.fullmatch(r"[\w.][\w. /-]*", path) or path.endswith("/")
                        or ".." in Path(path).parts or os.path.normpath(path) == "." for path in paths):
        return [], False
    result = subprocess.run(["git", "ls-files", "--stage", "-z", "--", *paths], cwd=cwd, capture_output=True, text=True, timeout=2)
    if result.returncode:
        return [], False
    records = [row.split("\t", 1) for row in result.stdout.split("\0") if row]
    indexed = [path for _, path in records]
    if (set(indexed) != {os.path.normpath(path) for path in paths}
            or any(not header.startswith(("100644 ", "100755 ")) or not header.endswith(" 0") for header, _ in records)):
        return indexed, False
    return indexed, not git_restore_helpers(indexed, cwd)


def git_restore_helpers(paths, cwd):
    hook = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-path", "hooks/post-checkout"],
                          cwd=cwd, capture_output=True, text=True, timeout=2)
    hook_path = hook.stdout.strip()
    if hook.returncode or not Path(hook_path).is_absolute() or "\n" in hook_path or os.access(hook_path, os.X_OK):
        return True
    for flags in ([], ["--cached"]):
        result = subprocess.run(["git", "check-attr", *flags, "-z", "--all", "--", *paths],
                                cwd=cwd, capture_output=True, text=True, timeout=2)
        if result.returncode or "filter" in result.stdout.split("\0")[1::3]:
            return True
    return False


def command_reason(segment, cwd):
    words = [word for word, _ in segment]
    if not words:
        return ""
    command = Path(words[0]).name
    if command == "sayso" and words[1:3] in (["chat", "answer"], ["hook", "chat"]):
        return "Оценки из чата записывает только хук по настоящему ответу владельца; не вызывай его через shell"
    if command == "sayso" and len(words) > 1 and words[1] in ("approve", "pin-approve"):
        return ""
    checked = list(words)
    if command == "git":
        words, cwd = git_location(words, cwd)
    can_read = readonly(words)
    if any(guard_approvals.AMENDMENT_MARK in word for word in checked) and not can_read and not guard_approvals.owner_amended(cwd):
        return guard_approvals.AMENDMENT_REASON
    shell_syntax = any("$(" in word or "`" in word or (operator and ("(" in word or ")" in word))
                       for word, operator in segment)
    git_write = command == "git" and len(words) > 1 and words[1] in GIT_WRITERS
    directory_changes = command in ("rm", "rmdir", "mv", "cp", "rsync", "install") or git_write
    if git_write:
        indexed, exact = git_restore_scope(words[2:], cwd) if words[:2] == ["git", "restore"] and not shell_syntax else ([], False)
        if exact:
            checked = indexed
        else:
            root = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True, timeout=2)
            checked = [*checked, *indexed, root.stdout.strip() if root.returncode == 0 else cwd]
    names = [name for word in checked for name in [protected(word, cwd, directory_changes)] if name]
    if names and (not can_read or shell_syntax):
        name = names[0]
        reason = guard_approvals.REASON.format(name=name, writer=guard_approvals.PROTECTED[name])
        if git_write and words[1] == "rebase":
            reason += " Для переноса ветки используй sayso safe-rebase <база>."
        return f"Операция `git {words[1]}` может изменить файлы рабочей копии. {reason}" if git_write else reason
    return ""


def tokens(command):
    source = ShellInput(command)
    lexer = shlex.shlex(source, posix=True, punctuation_chars=PUNCTUATION)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = "#"
    for word in lexer:
        operator = bool(word) and set(word) <= set(PUNCTUATION) and unquoted_operator(source, lexer, command, word)
        if operator and "\n" in word:
            yield from ((part, True) for part in re.split(r"(\n)", word) if part)
        else:
            yield word, operator


def unquoted_operator(source, lexer, command, word):
    # shlex возвращает одинаковый токен для литерала и оператора, а прочитанный заранее символ держит отдельно.
    end = source.tell() - len(lexer._pushback_chars)
    while end and command[end - 1] in " \t\r":
        end -= 1
    start = end - len(word)
    if start < 0 or command[start:end] != word:
        return False
    backslash = start
    while backslash and command[backslash - 1] == "\\":
        backslash -= 1
    return (start - backslash) % 2 == 0


def heredoc_markers(prefix, line):
    for match in HEREDOC.finditer(line):
        try:
            header = list(tokens(prefix + line[:match.start()] + " << SAYSO_HEREDOC_END"))
        except ValueError:
            continue
        if header[-2:] == [("<<", True), ("SAYSO_HEREDOC_END", False)]:
            tail = line[match.end():].strip()
            quoted = bool(match[2] or match[3])
            python = quoted and bool(PYTHON_STDIN.fullmatch(line[:match.start()].lstrip())) and (not tail or tail.startswith("#"))
            yield match[1] == "-", match[2] or match[3] or match[4], python


def heredocs(command):
    lines = iter(io.StringIO(command))
    commands, bodies = [], []
    for line in lines:
        markers = list(heredoc_markers("".join(commands), line)) if "<<" in line else []
        commands.append(line)
        for strip_tabs, marker, python in markers:
            if line.endswith("\\\n"):
                raise ValueError("Разбор here-document с переносом объявления не поддержан")
            body = []
            for content in lines:
                candidate = content.lstrip("\t") if strip_tabs else content
                if candidate.removesuffix("\n") == marker:
                    break
                body.append(candidate)
            else:
                raise ValueError(f"Не закрыт here-document {marker}")
            bodies.append(("".join(body), python))
    return "".join(commands), bodies


def shell_reason(shell_tokens, cwds):
    current, segments = [], []
    for token, operator in shell_tokens:
        if operator and token in SEPARATORS:
            segments.append(current)
            current = []
        else:
            current.append((token, operator))
    segments.append(current)
    for segment in segments:
        words = [word for word, _ in segment]
        if words and words[0] == "cd" and len(words) == 2:
            cwds |= {str((Path(cwd) / os.path.expanduser(words[1])).resolve()) for cwd in cwds}
        for cwd in sorted(cwds):
            for index, (word, operator) in enumerate(segment):
                if operator and ">" in word and set(word) <= set("<>&|"):
                    target = words[index + 1] if index + 1 < len(words) else ""
                    if name := protected(target, cwd):
                        return guard_approvals.REASON.format(name=name, writer=guard_approvals.PROTECTED[name])
            if found := command_reason(segment, cwd):
                return found
    return ""


def body_reason(body, cwds, python):
    if python:
        body = python_guard.mask_reads(body)
    if found := PROTECTED.search(body):
        name = found.group()
        return guard_approvals.REASON.format(name=name, writer=guard_approvals.PROTECTED[name])
    if guard_approvals.AMENDMENT_MARK in body and not all(guard_approvals.owner_amended(cwd) for cwd in cwds):
        return guard_approvals.AMENDMENT_REASON
    for line in body.splitlines():
        try:
            words = list(tokens(line))
        except ValueError:
            words = [(match[1] or match[2] or match[3], False) for match in BODY_WORD.finditer(line)]
        if found := shell_reason(words, cwds):
            return found
        for candidate in BODY_WORD.finditer(line):
            for cwd in cwds:
                if name := protected(candidate[1] or candidate[2] or candidate[3], cwd):
                    return guard_approvals.REASON.format(name=name, writer=guard_approvals.PROTECTED[name])
    return ""


def reason(event):
    data = event.get("tool_input") or {}
    command = data.get("command")
    if not isinstance(command, str):
        raise ValueError("Нет текста shell-команды")
    cwds = {str(Path(event.get("cwd") or ".").resolve())}
    shell, bodies = heredocs(command)
    if found := shell_reason(tokens(shell), cwds):
        return found
    return next((found for body, python in bodies if (found := body_reason(body, cwds, python))), "")


def check_drafts(event):
    cwd = event.get("cwd") or "."
    root = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True, timeout=5,
                          env={**os.environ, "LC_ALL": "C"})
    if root.returncode:
        if root.stderr.startswith(("fatal: not a git repository", "fatal: this operation must be run in a work tree")):
            return 0
        raise RuntimeError(f"git rev-parse: {root.stderr.strip() or root.returncode}")
    cwd = root.stdout.strip()
    specs = {}
    for args in (["ls-files", "--modified", "--others", "--exclude-standard", "-z"],
                 ["diff", "--cached", "--name-only", "-z"]):
        result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=5)
        if result.returncode:
            raise RuntimeError(f"git {args[0]}: {result.stderr.strip() or result.returncode}")
        for name in result.stdout.split("\0"):
            if name and (spec := check_draft.draft_dir(Path(cwd) / name)):
                specs[spec] = "shell"
    return check_draft.check_specs(specs, codex=True)
