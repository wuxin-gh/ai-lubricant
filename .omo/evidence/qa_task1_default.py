import sys
sys.path.insert(0, r'C:\Users\Administrator\AppData\Local\Temp\opencode\wt-reasoning-effort-compat')
import model_metadata

# Test 1: FALLBACK_DEFAULT_MODEL_METADATA has is_thinking
assert model_metadata.FALLBACK_DEFAULT_MODEL_METADATA['is_thinking'] == True, 'FAIL: is_thinking should be True'
print('PASS: FALLBACK_DEFAULT_MODEL_METADATA["is_thinking"] == True')

# Test 2a: normalize_openrouter_model with reasoning
item_with_reasoning = {
    "id": "test/model",
    "name": "Test Model",
    "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
    "top_provider": {"context_length": 4096},
    "supported_parameters": ["reasoning"],
    "created": 1234567890
}
result = model_metadata.normalize_openrouter_model(item_with_reasoning)
assert result['is_thinking'] == True, f'FAIL: is_thinking should be True when reasoning in supported, got {result["is_thinking"]}'
print('PASS: normalize_openrouter_model with reasoning -> is_thinking == True')

# Test 2b: normalize_openrouter_model without reasoning
item_without_reasoning = {
    "id": "test/model",
    "name": "Test Model",
    "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
    "top_provider": {"context_length": 4096},
    "supported_parameters": [],
    "created": 1234567890
}
result2 = model_metadata.normalize_openrouter_model(item_without_reasoning)
assert result2['is_thinking'] == False, f'FAIL: is_thinking should be False when no reasoning, got {result2["is_thinking"]}'
print('PASS: normalize_openrouter_model without reasoning -> is_thinking == False')

# Test 3: normalize_modelsdev_model with reasoning
item_with_r = {"reasoning": True, "modalities": {"input": ["text"], "output": ["text"]}}
result3 = model_metadata.normalize_modelsdev_model("test", item_with_r)
assert result3['is_thinking'] == True, f'FAIL: is_thinking should be True when reasoning present, got {result3["is_thinking"]}'
print('PASS: normalize_modelsdev_model with reasoning -> is_thinking == True')

# Test 4: normalize_modelsdev_model without reasoning
item_without_r = {"modalities": {"input": ["text"], "output": ["text"]}}
result4 = model_metadata.normalize_modelsdev_model("test", item_without_r)
assert result4['is_thinking'] == False, f'FAIL: is_thinking should be False when no reasoning, got {result4["is_thinking"]}'
print('PASS: normalize_modelsdev_model without reasoning -> is_thinking == False')

print('\nAll tests PASSED!')