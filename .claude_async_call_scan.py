import ast
from pathlib import Path

ROOT = Path('D:/code/model-api')
SKIP = {'.git', '.claude', '__pycache__', '.venv', 'venv'}

files = [p for p in ROOT.rglob('*.py') if not any(part in SKIP for part in p.parts)]
module_async = {}
class_async = {}
for p in files:
    try:
        tree = ast.parse(p.read_text(encoding='utf-8'), filename=str(p))
    except Exception:
        continue
    mod = p.relative_to(ROOT).with_suffix('').as_posix().replace('/', '.')
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef):
            module_async.setdefault(mod, set()).add(node.name)
        elif isinstance(node, ast.ClassDef):
            for child in node.body:
                if isinstance(child, ast.AsyncFunctionDef):
                    class_async.setdefault((mod, node.name), set()).add(child.name)

# Known modules/classes whose async methods are commonly called across files.
target_module_funcs = {
    'model_metadata': module_async.get('model_metadata', set()),
}
target_class_methods = {
    'config.Config': class_async.get(('config', 'Config'), set()),
    'rate_limiter.ModelClientPool': class_async.get(('rate_limiter', 'ModelClientPool'), set()),
    'rate_limiter.RateLimiter': class_async.get(('rate_limiter', 'RateLimiter'), set()),
    'db.PostgresClient': class_async.get(('db', 'PostgresClient'), set()),
}
# Keep output actionable: these DB methods are often intentionally wrapped in helper functions, but direct unawaited calls are suspect.

class Scanner(ast.NodeVisitor):
    def __init__(self, path):
        self.path = path
        self.parents = []
        self.import_alias = {}
        self.from_import = {}
        self.current_async = False
        self.findings = []

    def visit_Import(self, node):
        for a in node.names:
            self.import_alias[a.asname or a.name.split('.')[0]] = a.name

    def visit_ImportFrom(self, node):
        if node.module:
            for a in node.names:
                self.from_import[a.asname or a.name] = f'{node.module}.{a.name}'

    def visit_FunctionDef(self, node):
        old = self.current_async
        self.current_async = False
        self.generic_visit(node)
        self.current_async = old

    def visit_AsyncFunctionDef(self, node):
        old = self.current_async
        self.current_async = True
        self.generic_visit(node)
        self.current_async = old

    def visit_Await(self, node):
        self.parents.append(node)
        self.generic_visit(node)
        self.parents.pop()

    def visit_Call(self, node):
        awaited = any(isinstance(p, ast.Await) for p in self.parents)
        name = self.call_name(node.func)
        if name and not awaited:
            reason = self.is_target(name)
            if reason:
                self.findings.append((node.lineno, name, reason, self.current_async))
        self.parents.append(node)
        self.generic_visit(node)
        self.parents.pop()

    def call_name(self, f):
        if isinstance(f, ast.Name):
            return self.from_import.get(f.id, f.id)
        if isinstance(f, ast.Attribute):
            base = self.call_name(f.value)
            return f'{base}.{f.attr}' if base else f.attr
        return None

    def is_target(self, name):
        # module function via import model_metadata or from model_metadata import fn
        for mod, funcs in target_module_funcs.items():
            if name.startswith(mod + '.') and name.split('.')[-1] in funcs:
                return 'module-async'
            if name in {f'{mod}.{fn}' for fn in funcs}:
                return 'module-async'
        # direct imported functions
        for local, full in self.from_import.items():
            mod, _, fn = full.rpartition('.')
            if name == full and mod in target_module_funcs and fn in target_module_funcs[mod]:
                return 'imported-async'
        for cls, methods in target_class_methods.items():
            if name.startswith(cls + '.') and name.split('.')[-1] in methods:
                return 'class-async'
        return None

for p in files:
    try:
        tree = ast.parse(p.read_text(encoding='utf-8'), filename=str(p))
    except Exception as e:
        print(f'PARSE_ERROR {p}: {e}')
        continue
    s = Scanner(p)
    s.visit(tree)
    for lineno, name, reason, in_async in s.findings:
        print(f'{p.relative_to(ROOT)}:{lineno}: {name} [{reason}] in_async={in_async}')
