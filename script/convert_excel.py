import re
import openpyxl
from copy import copy

RESERVED_KEYWORDS = {
    'True', 'False', 'None', 'and', 'or', 'not', 'if', 'else', 'sum',
    'min', 'max', 'len', 'for', 'in', 'item', 'device_twin', 'telemetry', 'systemstatus',
    'IF', 'THEN', 'ELSE', 'If', 'Then', 'Else'
}

def protect_strings(text):
    placeholders = {}
    counter = [0]
    def repl(m):
        ph = f'__STR_{counter[0]}__'
        counter[0] += 1
        placeholders[ph] = m.group(0)
        return ph
    text = re.sub(r'"(?:[^"\\]|\\.)*"', repl, text)
    text = re.sub(r"'(?:[^'\\]|\\.)*'", repl, text)
    return text, placeholders

def restore_strings(text, placeholders):
    for ph, val in placeholders.items():
        text = text.replace(ph, val)
    return text

def clean_comment(text):
    return re.sub(r'\[.*?\]', '', text)

def normalize_prefixes(text):
    text = re.sub(r'(?i)\bdevice\s*twin\s*:\s*', 'device_twin.', text)
    text = re.sub(r'(?i)\bdevicetwin\s*:\s*', 'device_twin.', text)
    text = re.sub(r'(?i)\btelemetry\s*:\s*', 'telemetry.', text)
    text = re.sub(r'(?i)\bsystemstatus\s*:\s*', 'systemstatus.', text)
    return text

def normalize_paths(text):
    text = text.replace('/', '.')
    text = text.replace('?.', '.')
    return text

def normalize_operators(text):
    text = text.replace('<>', '!=')
    text = re.sub(r'(?<![=<>!])=(?![=])', '==', text)
    text = re.sub(r'(?i)\bAND\b', 'and', text)
    text = re.sub(r'(?i)\bOR\b', 'or', text)
    text = re.sub(r'(?i)\bNOT\b', 'not', text)
    return text

def add_systemstatus_prefix(text):
    def replacer(m):
        token = m.group(1)
        if token in RESERVED_KEYWORDS:
            return token
        before = text[m.start()-1:m.start()] if m.start() > 0 else ''
        if before == '.':
            return token
        return f'systemstatus.{token}'
    pattern = r'(?<![.\w])\b([A-Za-z_][A-Za-z0-9_]*)\b'
    return re.sub(pattern, replacer, text)

def convert_sum_of(text):
    pattern = re.compile(r'(?i)SUM\s+OF\s+([A-Za-z_][A-Za-z0-9_\.]*)\[(i|0)\]\.([A-Za-z_][A-Za-z0-9_]*)')
    def repl(m):
        array_path = m.group(1).strip()
        field = m.group(3).strip()
        return f"sum(item.{field} for item in {array_path})"
    text = pattern.sub(repl, text)
    pattern2 = re.compile(r'(?i)SUM\s+OF\s+([A-Za-z_][A-Za-z0-9_\.]*)\.([A-Za-z_][A-Za-z0-9_]*)')
    def repl2(m):
        array_path = m.group(1).strip()
        field = m.group(2).strip()
        return f"sum(item.{field} for item in {array_path})"
    text = pattern2.sub(repl2, text)
    return text

def tokenize_if(text):
    tokens = []
    i = 0
    n = len(text)
    depth = 0
    current = ''
    keywords = ['IF', 'THEN', 'ELSE']
    while i < n:
        ch = text[i]
        if ch == '(':
            depth += 1
            current += ch
            i += 1
        elif ch == ')':
            depth -= 1
            current += ch
            i += 1
        else:
            found_kw = None
            for kw in keywords:
                if text[i:i+len(kw)].upper() == kw:
                    if i == 0 or not text[i-1].isalnum():
                        end = i + len(kw)
                        if end >= n or not text[end].isalnum():
                            if depth == 0:
                                found_kw = kw
                                break
            if found_kw:
                if current.strip():
                    tokens.append(current.strip())
                tokens.append(found_kw)
                current = ''
                i += len(found_kw)
            else:
                current += ch
                i += 1
    if current.strip():
        tokens.append(current.strip())
    return tokens

def parse_if_tokens(tokens):
    try:
        if_idx = tokens.index('IF')
    except ValueError:
        return None
    then_idx = None
    depth = 0
    for i in range(if_idx + 1, len(tokens)):
        if tokens[i] == 'IF':
            depth += 1
        elif tokens[i] == 'THEN':
            if depth == 0:
                then_idx = i
                break
            else:
                depth -= 1
    if then_idx is None:
        return None
    else_idx = None
    depth = 0
    for i in range(then_idx + 1, len(tokens)):
        if tokens[i] == 'IF':
            depth += 1
        elif tokens[i] == 'THEN':
            depth += 1
        elif tokens[i] == 'ELSE':
            if depth == 0:
                else_idx = i
                break
            else:
                depth -= 1
    if else_idx is None:
        return None
    cond = ' '.join(str(t) for t in tokens[if_idx+1:then_idx])
    true_part = ' '.join(str(t) for t in tokens[then_idx+1:else_idx])
    false_part = ' '.join(str(t) for t in tokens[else_idx+1:])
    return (cond, true_part, false_part)

def convert_if_then_else(text):
    if not re.match(r'(?i)^IF\b', text.strip()):
        return text
    tokens = tokenize_if(text)
    parsed = parse_if_tokens(tokens)
    if not parsed:
        return text
    cond, true_part, false_part = parsed
    cond = transform_expression(cond)
    true_part = transform_expression(true_part)
    false_part = transform_expression(false_part)
    return f"({true_part}) if ({cond}) else ({false_part})"

def transform_expression(expr):
    if not isinstance(expr, str):
        return expr
    expr = expr.strip()
    if not expr:
        return expr
    if expr.lower() in ('null', 'none'):
        return 'None'
    expr, placeholders = protect_strings(expr)
    expr = normalize_prefixes(expr)
    expr = normalize_paths(expr)
    expr = convert_sum_of(expr)
    expr = normalize_operators(expr)
    expr = add_systemstatus_prefix(expr)
    expr = restore_strings(expr, placeholders)
    return expr

def convert_paragraph(para):
    para = para.strip()
    if not para:
        return para
    para = clean_comment(para)
    para = para.strip()
    if not para:
        return para
    m = re.match(r'^([A-Za-z_][A-Za-z0-9_\.]*)\s*=\s*(.+)$', para)
    if m:
        left = m.group(1).strip()
        right = m.group(2).strip()
        converted_right = convert_paragraph(right)
        return left, converted_right
    if re.match(r'(?i)^IF\b', para):
        return convert_if_then_else(para)
    return transform_expression(para)

def split_paragraphs(text):
    lines = text.splitlines()
    paragraphs = []
    current = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            if current:
                paragraphs.append('\n'.join(current))
                current = []
        else:
            current.append(line)
    if current:
        paragraphs.append('\n'.join(current))
    return paragraphs

def is_expression_like(text):
    t = text.strip()
    if not t:
        return False
    if t.lower() in ('null', 'none'):
        return True
    if re.search(r'(?i)(device\s*twin|devicetwin|telemetry|systemstatus)\s*:', t):
        return True
    if re.search(r'(?i)\bIF\b.*\bTHEN\b', t):
        return True
    if re.search(r'(?i)\bSUM\s+OF\b', t):
        return True
    if re.search(r'\b[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_]', t):
        return True
    if re.search(r'[\+\*\-/=<>]', t) and not t.startswith('Day Total'):
        return True
    return False

def convert_cell(value):
    if not isinstance(value, str):
        return value, None
    original = value.strip()
    if not original:
        return value, None
    if original in ('Built', 'Not Started', 'N/A', 'Approved', 'Deferred', 'PR', 'Spec Changed'):
        return value, None
    if not is_expression_like(original):
        return value, None
    paragraphs = split_paragraphs(value)
    assignments = {}
    expressions = []
    for para in paragraphs:
        para = para.strip()
        if not para:
            continue
        result = convert_paragraph(para)
        if isinstance(result, tuple):
            left, right = result
            assignments[left] = right
            expressions.append(right)
        else:
            expressions.append(result)
    if not expressions:
        return value, None
    final_expr = expressions[-1]
    for var, expr_val in assignments.items():
        pattern = r'(?<![.\w])\b' + re.escape(var) + r'\b'
        final_expr = re.sub(pattern, f'({expr_val})', final_expr)
    return final_expr, None

if __name__ == '__main__':
    samples = [
        "SoftExportLimitEnabled =\n    IF (device twin:settings/v2/inverter/MeterCTConfigW.BIT04= 1\n    Then True\n    Else False\n\nIf SoftExportLimitEnabled\nTHEN device twin:settings/v2/inverter/SoftLimitPower\nELSE null",
        "IF ACLoad.P > ACLoad.DayMaxP \nTHEN ACLoad.DayMaxP = ACLoad.P",
        "telemetry:power_mode_target/actual_generation_limit_pct * device twin:settings/v2/inverter/RatedPower",
        "Sum of Battery.Batteries[i].RatedCapacity",
        "IF deviceTwin: settings/v2/batteryManager/BatteryType == \"Pylon\"\nThen deviceTwin: settings/v2/batteryManager/BatteryCount * 4.8kwh\nElse if deviceTwin: settings/v2/batteryManager/BatteryType == \"Redback\" and deviceTwin: settings/v2/batteryManager/BatteryModuleCapacity > 0\nThen deviceTwin: settings/v2/batteryManager/BatteryCount * deviceTwin: settings/v2/batteryManager/BatteryModuleCapacity kwh\nElse Sum of Battery.Batteries[i].Capacity",
        "Grid.F",
        "null",
        "Time as epoch at which ACLoad.DayMaxP is set",
        "Day Total = Battery.TotalChargingEnergykWh [End of Day] - Battery.TotalChargingEnergykWh [Start of Day]\n\nif Current Day =  Battery.TotalChargingEnergykWh [NOW] - Battery.TotalChargingEnergykWh [Start of Day]",
        "-1*[telemetry:battery_stack.comms_units[i].raw_data_bands[PylonUSModuleChargeManagement].ModuleDischargeCurrentLimit]",
        "AC coupled mode: device twin: settings.v2.site.measuringThirdrtyInverter = TRUE\n\nIF AC Coupled Mode THEN\n   [Grid.DayTotalImportE - Grid.DayTotalExportE] + [ThirdrtyInverter.DayTotalE] + PV.DayTotalE + [Battery.DayTotalOutputE - Battery.DayTotalInputE]\nELSE\n   telemetry:inverter.raw_data_bands[EH1PInverterLoadEnergy].ACLoadEnergyTotal + telemetry:inverter.raw_data_bands[EH1PInverterLoadEnergy].BackupLoadEnergyTotal",
    ]
    for s in samples:
        result, err = convert_cell(s)
        print("=== ORIGINAL ===")
        print(s)
        print("--- CONVERTED ---")
        print(result)
        if err:
            print(f"ERROR: {err}")
        print()
