import ast

from sayso.hooks import guard_approvals


BUILTINS = {"Path", "bool", "dict", "enumerate", "int", "isinstance", "len", "list", "open", "print", "range",
            "set", "sorted", "str", "sum", "tuple"}
IMPORTS = {"glob", "json", "re"}
MODULE_CALLS = {"glob": {"glob", "iglob"}, "json": {"loads", "dumps"}, "re": {"search", "findall"}}
METHODS = {"get", "items", "keys", "values", "split", "splitlines", "strip", "lstrip", "rstrip", "startswith",
           "endswith", "count", "lower", "upper", "join", "read", "read_text", "read_bytes", "glob", "rglob",
           "iterdir", "open", "exists", "is_file", "expanduser", "resolve", "home"}
PROPERTIES = {"JSONDecodeError", "name", "parent", "suffix", "stem"}
ANALYSIS_NODES = (ast.Module, ast.Expr, ast.Assign, ast.Load, ast.Store, ast.Constant, ast.List, ast.Tuple, ast.Dict,
                  ast.Set, ast.For, ast.If, ast.IfExp, ast.Subscript, ast.Slice, ast.Try, ast.Continue, ast.Break,
                  ast.Pass, ast.With, ast.withitem, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp,
                  ast.comprehension, ast.BoolOp, ast.And, ast.Or, ast.Compare, ast.cmpop, ast.UnaryOp, ast.unaryop,
                  ast.BinOp, ast.operator, ast.JoinedStr, ast.FormattedValue, ast.alias, ast.keyword)


def read_only_open(call, positional):
    if len(call.args) > positional + 1:
        return False
    modes = call.args[positional:] + [arg.value for arg in call.keywords if arg.arg == "mode"]
    return (all(isinstance(mode, ast.Constant) and mode.value in ("r", "rt", "rb") for mode in modes)
            and all(arg.arg in ("mode", "encoding", "errors") for arg in call.keywords))


def analysis_call(call):
    keywords = {arg.arg for arg in call.keywords}
    match call.func:
        case ast.Name(id="open"):
            return read_only_open(call, 1)
        case ast.Name(id="print"):
            return keywords <= {"sep", "end", "flush"}
        case ast.Name(id=name):
            return name in BUILTINS and not keywords
        case ast.Attribute(value=ast.Name(id=module), attr=method) if module in MODULE_CALLS:
            allowed = {"ensure_ascii", "indent", "sort_keys"} if (module, method) == ("json", "dumps") else set()
            return method in MODULE_CALLS[module] and keywords <= allowed
        case ast.Attribute(attr="open"):
            return read_only_open(call, 0)
        case ast.Attribute(attr="read_text"):
            return keywords <= {"encoding", "errors"}
        case ast.Attribute(attr=method):
            return method in METHODS and not keywords
    return False


def analysis_node(node):
    match node:
        case ast.Import(names=names):
            return all(name.name in IMPORTS and name.asname is None for name in names)
        case ast.ImportFrom(module="pathlib", level=0, names=[ast.alias(name="Path", asname=None)]):
            return True
        case ast.Call():
            return analysis_call(node)
        case ast.Attribute(value=ast.Name(id=module), attr=attr, ctx=ast.Load()) if module in MODULE_CALLS:
            return attr in MODULE_CALLS[module] or attr == "JSONDecodeError"
        case ast.Attribute(attr=attr, ctx=ast.Load()):
            return attr in METHODS or attr in PROPERTIES
        case ast.Name(id=name, ctx=ast.Store()) | ast.ExceptHandler(name=name):
            return name not in BUILTINS | IMPORTS
        case ast.Name(ctx=ast.Load()):
            return True
    return isinstance(node, ANALYSIS_NODES)


def read_literals(tree):
    pathlib_path = any(isinstance(node, ast.ImportFrom) for node in tree.body)
    for node in ast.walk(tree):
        match node:
            case ast.Compare(left=ast.Constant() as literal, ops=[ast.In() | ast.NotIn()]):
                yield literal
            case ast.Call(func=ast.Attribute(
                    value=ast.Call(func=ast.Name(id="Path"), args=[ast.Constant() as literal], keywords=[]),
                    attr="read_text" | "read_bytes")) if pathlib_path:
                yield literal


def mask_reads(body):
    try:
        tree = ast.parse(body)
    except SyntaxError:
        return body
    if not all(map(analysis_node, ast.walk(tree))):
        return body
    lines = body.replace("\r\n", "\n").replace("\r", "\n").encode().split(b"\n")
    for literal in read_literals(tree):
        if (isinstance(literal.value, str) and guard_approvals.AMENDMENT_MARK not in literal.value
                and literal.lineno == literal.end_lineno):
            start, end = literal.col_offset, literal.end_col_offset
            line = lines[literal.lineno - 1]
            lines[literal.lineno - 1] = line[:start] + b"''".ljust(end - start) + line[end:]
    return b"\n".join(lines).decode()
