"""QA script for Task 2: config defaults verification."""
import sys
import types

sys.path.insert(0, r'C:\Users\Administrator\AppData\Local\Temp\opencode\wt-reasoning-effort-compat')

# Mock PostgresClient before config imports it
class MockPostgresClient:
    pool = None

sys.modules['db'] = types.ModuleType('db')
sys.modules['db'].PostgresClient = MockPostgresClient

from config import Config

results = []

# Test 1: reasoning_owned_by
owned_by = Config.get_reasoning_owned_by()
assert 'openai' in owned_by, 'Expected openai in owned_by, got %s' % owned_by
assert owned_by == ['openai', 'deepseek', 'google'], 'Expected full list, got %s' % owned_by
results.append('PASS: get_reasoning_owned_by() = %s' % owned_by)

# Test 2: thinking_defaults
td = Config.get_thinking_defaults()
assert td['thinking_mode'] == 'Fast', 'Expected Fast, got %s' % td['thinking_mode']
assert td['thinking_enabled'] == False
assert td['auto_thinking'] == False
assert td['thinking_format'] == 'summary'
assert td['auto_search'] == False
results.append('PASS: get_thinking_defaults() = %s' % td)

# Test 3: reasoning_defaults
rd = Config.get_reasoning_defaults()
assert rd['reasoning_effort'] == 'xhigh', 'Expected xhigh, got %s' % rd['reasoning_effort']
assert rd['research_mode'] == 'normal', 'Expected normal, got %s' % rd['research_mode']
results.append('PASS: get_reasoning_defaults() = %s' % rd)

# Test 4: thinking_global_enabled
tge = Config.get_thinking_global_enabled()
assert tge == True, 'Expected True, got %s' % tge
results.append('PASS: get_thinking_global_enabled() = %s' % tge)

print('=== ALL CHECKS PASSED ===')
for r in results:
    print(r)