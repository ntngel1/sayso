import argparse
import importlib


HOOKS = {"guard": "guard_approvals", "draft": "check_draft", "stop": "stop_gate", "chat": "chat_verdicts"}


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Хуки sayso для Claude Code, Codex, DeepSeek Harness и OpenCode; событие — JSON на stdin")
    parser.add_argument("hook", choices=HOOKS)
    parser.add_argument("--codex", action="store_true", help="протокол событий Codex")
    parser.add_argument("--dsh", action="store_true", help="протокол событий DeepSeek Harness поверх моста Claude Code hooks")
    parser.add_argument("--opencode", action="store_true", help="протокол событий плагина OpenCode V2")
    args = parser.parse_args(argv)
    if args.opencode:
        from sayso.hooks import opencode
        return opencode.main(args.hook)
    if args.codex:
        from sayso.hooks import codex
        return codex.main(args.hook)
    hook = importlib.import_module(f"sayso.hooks.{HOOKS[args.hook]}")
    if args.hook == "draft":
        return hook.main(codex=args.codex)
    if args.hook == "chat":
        return hook.main(dsh=args.dsh)
    return hook.main()
