import argparse
import json
from pathlib import Path
import sys

from mandate import adapters, config


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Собирает имена тестов изменённых спеков как оглавление правил")
    parser.add_argument("--base", default="origin/master", help="ревизия, от общего предка с которой берётся diff")
    parser.add_argument("--out", required=True, help="куда записать JSON")
    parser.add_argument("--head", help="проверяемый коммит; без него — рабочее дерево с незакоммиченными правками")
    config.add_argument(parser)
    args = parser.parse_args(argv)
    root = config.repo_root()
    settings = config.load(args.config, root)
    result = adapters.load(settings["test_index"]).index(root, args.base, args.head)
    Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=1))
    index = result["items"]
    total = sum(len(spec["tests"]) for spec in index)
    print(f"Спеков: {len(index)}, тестов: {total}, новых: {sum(t['new'] for s in index for t in s['tests'])} → {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
