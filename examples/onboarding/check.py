import json
from pathlib import Path
import subprocess
import sys
import tempfile


def run(root):
    return subprocess.run([sys.executable, "-B", "-m", "unittest", "-v"], cwd=root,
                          capture_output=True, text=True)


def main():
    root = Path(__file__).resolve().parent
    output = root / "local" / "evidence"
    output.mkdir(parents=True, exist_ok=True)
    original = run(root)
    (output / "green.log").write_text(original.stdout + original.stderr)
    if original.returncode:
        sys.exit("Исходный тест не прошёл: см. local/evidence/green.log")
    old, new = "total >= 100", "total > 100"
    with tempfile.TemporaryDirectory(prefix="sayso-demo-") as directory:
        work = Path(directory)
        source = (root / "discount.py").read_text()
        assert source.count(old) == 1
        (work / "discount.py").write_text(source.replace(old, new))
        (work / "test_discount.py").write_text((root / "test_discount.py").read_text())
        mutated = run(work)
    (output / "mutation.log").write_text(mutated.stdout + mutated.stderr)
    if mutated.returncode:
        sys.exit("Мутация уже поймана: пример ожидает исходный слабый тест")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    result = {"head": head, "items": [{
        "id": "M-1", "claim": "Тест на 150 зелёный, но не защищает скидку на границе 100",
        "file": "discount.py", "old": old, "new": new, "status": "survived",
        "passed": 1, "failed": 0, "module": "demo", "tests": ["test_discount"],
    }]}
    (output / "mutations.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    (output / "compare.yaml").write_text("{}\n")
    print("Исходный тест: OK (1). Мутация >= → >: survived (1 тест прошёл).")
    print("Логи: local/evidence/green.log и local/evidence/mutation.log")


if __name__ == "__main__":
    main()
