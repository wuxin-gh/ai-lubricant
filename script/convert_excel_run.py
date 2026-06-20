import re
import openpyxl
from copy import copy as cell_copy

RESERVED = {'True','False','None','and','or','not','if','else','sum','min','max','len','for','in','item',
            'device_twin','telemetry','systemstatus','null','NULL','None'}

def protect_strings(text):
    ph = {}
    c = [0]
    def repl(m):
        key = f'__PH{c[0]}__'
        c[0] += 1
        ph[key] = m.group(0)
        return key
    text = re.sub(r'"(?:[^"\\]|\\.)*"', repl, text)
    text = re.sub(r"'(?:[^'\\]|\\.)*'", repl, text)
    return text, ph

def restore_strings(text, ph):
    for k,v in ph.items():
        text = text.replace(k, v)
    return text

def clean_square_brackets(text):
    """Remove [...] comments, but preserve [i] and [0]"""
    def repl(m):
        inner = m.group(1).strip()
        if inner in ('i', '0'):
            return m.group(0)
        return ''
    return re.sub(r'\[(.*?)\]', repl, text)

def convert_prefixes(text):
    text = re.sub(r'(?i)\bdevice\s*twin\s*:\s*', 'device_twin.', text)
    text = re.sub(r'(?i)\bdevicetwin\s*:\s*', 'device_twin.', text)
    text = re.sub(r'(?i)\btelemetry\s*:\s*', 'telemetry.', text)
    text = re.sub(r'(?i)\bsystemstatus\s*:\s*', 'systemstatus.', text)
    return text

def convert_paths(text):
    def repl(m):
        return f'{m.group(1)}.{m.group(2)}'
    text = re.sub(r'([A-Za-z0-9_\.\]\-])/([A-Za-z0-9_\.\[])', repl, text)
    text = text.replace('?.', '.')
    return text

def convert_ops(text):
    text = text.replace('<>', '!=')
    text = re.sub(r'(?<![=<>!])=(?![=])', '==', text)
    text = re.sub(r'(?i)\bAND\b', 'and', text)
    text = re.sub(r'(?i)\bOR\b', 'or', text)
    text = re.sub(r'(?i)\bNOT\b', 'not', text)
    text = re.sub(r'(?i)\bTRUE\b', 'True', text)
    text = re.sub(r'(?i)\bFALSE\b', 'False', text)
    return text

def add_prefix(text):
    def repl(m):
        tok = m.group(1)
        if tok in RESERVED:
            return tok
        if text[m.start()-1:m.start()] == '.':
            return tok
        return f'systemstatus.{tok}'
    return re.sub(r'(?<![.\w])\b([A-Za-z_][A-Za-z0-9_]*)\b', repl, text)

def safe_add_prefix(text):
    text, ph = protect_strings(text)
    text = add_prefix(text)
    text = restore_strings(text, ph)
    return text

def convert_sum(text):
    text = re.sub(r'(?i)SUM\s+OF\s+([A-Za-z_][A-Za-z0-9_\.]*)\[(?:i|0)\]\.([A-Za-z_][A-Za-z0-9_]*)',
                  lambda m: f"sum(item.{m.group(2)} for item in {m.group(1)})", text)
    text = re.sub(r'(?i)SUM\s+OF\s+([A-Za-z_][A-Za-z0-9_\.]*)\.([A-Za-z_][A-Za-z0-9_]*)',
                  lambda m: f"sum(item.{m.group(2)} for item in {m.group(1)})", text)
    return text

def fix_parens_before_then(text):
    """Close unclosed parens inside IF...THEN condition"""
    import re
    m = re.search(r'(?i)\bIF\b', text)
    if not m:
        return text
    then_m = re.search(r'(?i)\bTHEN\b', text)
    if not then_m:
        return text
    cond = text[m.end():then_m.start()]
    depth = 0
    for ch in cond:
        if ch == '(': depth += 1
        elif ch == ')': depth -= 1
    if depth > 0:
        text = text[:then_m.start()] + ')' * depth + text[then_m.start():]
    # Also fix ELSE
    else_m = re.search(r'(?i)\bELSE\b', text)
    if else_m:
        cond2 = text[then_m.end():else_m.start()]
        depth = 0
        for ch in cond2:
            if ch == '(': depth += 1
            elif ch == ')': depth -= 1
        if depth > 0:
            text = text[:else_m.start()] + ')' * depth + text[else_m.start():]
    return text

def tokenize_if(text):
    toks, i, n, depth, cur = [], 0, len(text), 0, ''
    KWS = ['IF', 'THEN', 'ELSE']
    while i < n:
        ch = text[i]
        if ch == '(':
            depth += 1; cur += ch; i += 1
        elif ch == ')':
            depth -= 1; cur += ch; i += 1
        else:
            found = None
            for kw in KWS:
                if text[i:i+len(kw)].upper() == kw:
                    if (i == 0 or not text[i-1].isalnum()) and (i + len(kw) >= n or not text[i+len(kw)].isalnum()):
                        if depth == 0:
                            found = kw; break
            if found:
                if cur.strip(): toks.append(cur.strip())
                toks.append(found); cur = ''; i += len(found)
            else:
                cur += ch; i += 1
    if cur.strip(): toks.append(cur.strip())
    return toks

def parse_if(toks):
    try:
        if_idx = toks.index('IF')
    except ValueError:
        return None
    then_idx = None; depth = 0
    for i in range(if_idx + 1, len(toks)):
        if toks[i] == 'IF': depth += 1
        elif toks[i] == 'THEN':
            if depth == 0: then_idx = i; break
            else: depth -= 1
    if then_idx is None: return None
    else_idx = None; depth = 0
    for i in range(then_idx + 1, len(toks)):
        if toks[i] == 'IF': depth += 1
        elif toks[i] == 'THEN': depth += 1
        elif toks[i] == 'ELSE':
            if depth == 0: else_idx = i; break
            else: depth -= 1
    if else_idx is None: return None
    return (' '.join(toks[if_idx + 1:then_idx]),
            ' '.join(toks[then_idx + 1:else_idx]),
            ' '.join(toks[else_idx + 1:]))

def convert_if(text):
    if not re.match(r'(?i)^IF\b', text.strip()):
        return text
    text = fix_parens_before_then(text)
    parsed = parse_if(tokenize_if(text))
    if not parsed:
        return '#UNSUPPORTED: IF without matching ELSE'
    c, tr, fa = parsed
    c = apply_core_transforms(c)
    tr = convert_paragraph(tr)
    fa = convert_paragraph(fa)
    if isinstance(tr, tuple): tr = tr[1]
    if isinstance(fa, tuple): fa = fa[1]
    return f"({tr}) if ({c}) else ({fa})"

def apply_core_transforms(expr):
    if not isinstance(expr, str): return expr
    expr = expr.strip()
    if expr.lower() in ('null', 'none'): return 'None'
    expr, ph = protect_strings(expr)
    expr = clean_square_brackets(expr)
    expr = convert_prefixes(expr)
    expr = convert_paths(expr)
    expr = convert_sum(expr)
    expr = convert_ops(expr)
    expr = restore_strings(expr, ph)
    return expr

def convert_paragraph(para):
    para = para.strip()
    if not para: return para
    para = clean_square_brackets(para).strip()
    if not para: return para
    m = re.match(r'^([A-Za-z_][A-Za-z0-9_\.]*)\s*=\s*(.+)$', para, re.DOTALL)
    if m:
        left = m.group(1).strip()
        right = m.group(2).strip()
        return left, convert_paragraph(right)
    if re.match(r'(?i)^IF\b', para):
        return convert_if(para)
    return apply_core_transforms(para)

def split_paras(text):
    lines = text.splitlines()
    paras, cur = [], []
    for line in lines:
        s = line.strip()
        if not s:
            if cur:
                paras.append('\n'.join(cur)); cur = []
        else:
            cur.append(line)
    if cur:
        paras.append('\n'.join(cur))
    return paras

def is_plain_sentence(text):
    """Heuristic: returns True for descriptive sentences like 'Time as epoch...' or 'Limit AC Load...'"""
    t = text.strip()
    if not t: return True
    if re.search(r'(?i)(device\s*twin|devicetwin|telemetry|systemstatus)\s*:', t): return False
    if re.search(r'(?i)^IF\b', t): return False
    if re.search(r'(?i)\bSUM\s+OF\b', t): return False
    if re.search(r'(?i)\bnull\b', t): return False
    common_words = {'the','as','at','which','be','from','of','to','for','in','on','is','are','was','were','will','would','should','could','can','may','might','must','shall','this','that','these','those','with','without','by','about','into','through','during','before','after','above','below','between','under','again','further','then','once','here','there','when','where','why','how','all','any','both','each','few','more','most','other','some','such','no','nor','not','only','own','same','so','than','too','very','just','now','also','back','down','off','over','out','up','set','time','day','start','end','limit','current','use','value','epoch','offset','location','total','charging','discharging','energy','generated','import','export'}
    words = re.findall(r'\b[A-Za-z_]+\b', t)
    common_count = sum(1 for w in words if w.lower() in common_words)
    # Many common words → description
    if len(words) >= 5 and common_count >= 3:
        return True
    if re.match(r'^[A-Z][a-z]+\s+(?:the|as|at|which|be|from|of|to|for|in|on|is|are|was|were|will|would|should|could|can|may|might|must|shall|this|that|these|those|with|without|by|about|into|through|during|before|after|above|below|between|under|again|further|then|once|here|there|when|where|why|how|all|any|both|each|few|more|most|other|some|such|no|nor|not|only|own|same|so|than|too|very|just|now|also|back|down|off|over|out|up|set|time|day|start|end|limit|current|use|value|epoch|offset|location|total|charging|discharging|energy|generated|import|export)\b', t):
        return True
    return False

def is_expr_like(text):
    t = text.strip()
    if not t: return False
    if t.lower() in ('null', 'none'): return True
    if re.search(r'(?i)(device\s*twin|devicetwin|telemetry|systemstatus)\s*:', t): return True
    if re.search(r'(?i)^IF\b', t): return True
    if re.search(r'(?i)\bSUM\s+OF\b', t): return True
    if re.search(r'[+\*/=<>,\-]', t): return True
    if re.search(r'\d', t): return True
    if re.match(r'^[A-Za-z_][A-Za-z0-9_\.]*$', t): return True
    return False

def convert_cell_telemetry(value):
    if not isinstance(value, str):
        return value
    orig = value.strip()
    if not orig: return value
    if not is_expr_like(orig):
        return value
    paras = split_paras(value)
    ass = {}
    exprs = []
    for para in paras:
        para = para.strip()
        if not para: continue
        if is_plain_sentence(para):
            continue
        r = convert_paragraph(para)
        if isinstance(r, tuple):
            left, right = r
            ass[left] = right
            exprs.append(right)
        else:
            exprs.append(r)
    if not exprs:
        return value
    final = exprs[-1]
    while isinstance(final, tuple):
        final = final[1]
    for var, val in ass.items():
        while isinstance(val, tuple):
            val = val[1]
        # Case-insensitive exact match (supports spaced names like "AC Coupled Mode")
        final = re.sub(r'(?i)' + re.escape(var) + r'(?![A-Za-z0-9_])', f'({val})', final)
    final = safe_add_prefix(final)
    # Normalize whitespace
    final = ' '.join(final.split())
    return final

def convert_cell_system_status(value):
    if not isinstance(value, str):
        return value
    orig = value.strip()
    if not orig:
        return value
    # Merge multiline
    orig = ' '.join(orig.splitlines()).strip()
    # Remove square bracket comments
    orig = clean_square_brackets(orig).strip()
    # Remove parenthetical notes like "(includes backup energy)"
    orig = re.sub(r'\s*\([^)]*\)', '', orig).strip()
    if not orig:
        return value
    # Convert / to .
    orig = convert_paths(orig)
    # If already prefixed, leave it
    if re.match(r'^(device_twin|telemetry|systemstatus)\.', orig):
        return orig
    # Add systemstatus prefix
    return f'systemstatus.{orig}'

# Process Excel
src = r'D:\Download\System Status Mappings.xlsx'
dst = r'D:\code1\auto-move\model-api\System Status Mappings_Python.xlsx'
ws_name = 'EH1P 2.25'

wb = openpyxl.load_workbook(src, data_only=True)
ws = wb[ws_name]
new_wb = openpyxl.Workbook()
new_ws = new_wb.active
try:
    new_ws.title = ws.title
except Exception:
    pass

mr = ws.max_row
mc = ws.max_column

for r in range(1, mr + 1):
    for c in range(1, mc + 1):
        cell = ws.cell(row=r, column=c)
        nc = new_ws.cell(row=r, column=c, value=cell.value)
        if cell.has_style:
            nc.font = cell_copy(cell.font)
            nc.border = cell_copy(cell.border)
            nc.fill = cell_copy(cell.fill)
            nc.number_format = cell_copy(cell.number_format)
            nc.protection = cell_copy(cell.protection)
            nc.alignment = cell_copy(cell.alignment)

# Convert column B (2) and column C (3)
for r in range(2, mr + 1):
    val_b = new_ws.cell(row=r, column=2).value
    if isinstance(val_b, str):
        cv = convert_cell_system_status(val_b)
        if cv != val_b:
            new_ws.cell(row=r, column=2, value=cv)
    val_c = new_ws.cell(row=r, column=3).value
    if isinstance(val_c, str):
        cv = convert_cell_telemetry(val_c)
        if cv != val_c:
            new_ws.cell(row=r, column=3, value=cv)

new_wb.save(dst)
print(f'Saved to {dst}')

for r in [3, 4, 5, 10, 12, 16, 56, 57, 19, 20, 26, 33]:
    b = new_ws.cell(row=r, column=2).value
    c = new_ws.cell(row=r, column=3).value
    print(f'Row {r}')
    print(f'  B={repr(b)[:120]}')
    print(f'  C={repr(c)[:250]}')
    print()
