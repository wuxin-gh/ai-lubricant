"""凭据遮蔽/还原测试"""

from security.masking import mask_credentials, restore_credentials, restore_response_body
from security.masking_rules import BUILTIN_RULES


class TestMaskCredentials:
    def test_mask_anthropic_key(self):
        body = {"messages": [{"role": "user", "content": "key: sk-ant-api03-xKd9Lm2Qp8Rv5Tx1Zb6Nc4Gg0Js_aBcDeFgHiJkLmNoPqRsTuVwXyZ123456789"}]}
        result = mask_credentials(body)
        assert "sk-ant-api03-xKd9Lm2Qp8Rv5Tx1Zb6Nc4Gg0Js_aBcDeFgHiJkLmNoPqRsTuVwXyZ123456789" not in str(result.masked_body)
        assert len(result.restore_map) > 0

    def test_restore_reverses_masking(self):
        real_key = "sk-ant-api03-xKd9Lm2Qp8Rv5Tx1Zb6Nc4Gg0Js_aBcDeFgHiJkLmNoPqRsTuVwXyZ123456789"
        body = {"messages": [{"role": "user", "content": f"key: {real_key}"}]}
        result = mask_credentials(body)

        masked_content = result.masked_body["messages"][0]["content"]
        restored_content = restore_credentials(masked_content, result.restore_map)
        assert real_key in restored_content

    def test_mask_preserves_non_secret_text(self):
        body = {"messages": [{"role": "user", "content": "hello world, no secrets here"}]}
        result = mask_credentials(body)
        assert result.masked_body["messages"][0]["content"] == "hello world, no secrets here"
        assert len(result.restore_map) == 0

    def test_mask_content_parts_array(self):
        body = {"messages": [{"role": "user", "content": [
            {"type": "text", "text": "key: sk-ant-api03-xKd9Lm2Qp8Rv5Tx1Zb6Nc4Gg0Js_aBcDeFgHiJkLmNoPqRsTuVwXyZ123456789"},
            {"type": "text", "text": "normal text"},
        ]}]}
        result = mask_credentials(body)
        parts = result.masked_body["messages"][0]["content"]
        assert "sk-ant-api03-xKd9Lm2Qp8Rv5Tx1Zb6Nc4Gg0Js_aBcDeFgHiJkLmNoPqRsTuVwXyZ123456789" not in str(parts)
        assert parts[1]["text"] == "normal text"

    def test_mask_openai_key(self):
        body = {"messages": [{"role": "user", "content": "sk-proj-T3BlbkFJH2kPq7Rj4tXcV8B1mYwE6sZ0dLfG5uIoA3eK7D3ShQ2NvGxRm"}]}
        result = mask_credentials(body)
        assert "sk-proj-T3BlbkFJH2kPq7Rj4tXcV8B1mYwE6sZ0dLfG5uIoA3eK7D3ShQ2NvGxRm" not in str(result.masked_body)

    def test_mask_aws_key(self):
        body = {"messages": [{"role": "user", "content": "aws: AKIAIOSFODNN7EXAMPLE"}]}
        result = mask_credentials(body)
        assert "AKIAIOSFODNN7EXAMPLE" not in str(result.masked_body)

    def test_multiple_secrets_same_type_unique_fakes(self):
        """同类型多个不同密钥应分配不同的 fake"""
        body = {"messages": [
            {"role": "user", "content": "key1: sk-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"},
            {"role": "user", "content": "key2: sk-ant-api03-BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"},
        ]}
        result = mask_credentials(body)
        assert len(result.restore_map) >= 2

    def test_deep_copy_original_unchanged(self):
        original_content = "key: sk-ant-api03-xKd9Lm2Qp8Rv5Tx1Zb6Nc4Gg0Js_aBcDeFgHiJkLmNoPqRsTuVwXyZ123456789"
        body = {"messages": [{"role": "user", "content": original_content}]}
        mask_credentials(body)
        assert body["messages"][0]["content"] == original_content

    def test_restore_response_body(self):
        real_key = "sk-ant-api03-xKd9Lm2Qp8Rv5Tx1Zb6Nc4Gg0Js_aBcDeFgHiJkLmNoPqRsTuVwXyZ123456789"
        body = {"messages": [{"role": "user", "content": f"key: {real_key}"}]}
        result = mask_credentials(body)

        fake = list(result.restore_map.keys())[0]
        response_body = {"choices": [{"message": {"role": "assistant", "content": f"your key is {fake}"}}]}
        restored = restore_response_body(response_body, result.restore_map)
        assert real_key in restored["choices"][0]["message"]["content"]

    def test_builtin_rules_not_empty(self):
        assert len(BUILTIN_RULES) > 0

    def test_mask_empty_messages(self):
        body = {"messages": []}
        result = mask_credentials(body)
        assert result.masked_body == {"messages": []}
        assert len(result.restore_map) == 0

    def test_mask_no_messages_key(self):
        body = {"model": "gpt-4"}
        result = mask_credentials(body)
        assert result.masked_body == {"model": "gpt-4"}
        assert len(result.restore_map) == 0

    def test_github_pat_masked(self):
        body = {"messages": [{"role": "user", "content": "token: ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef12"}]}
        result = mask_credentials(body)
        assert "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef12" not in str(result.masked_body)

    def test_bearer_token_masked(self):
        body = {"messages": [{"role": "user", "content": "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"}]}
        result = mask_credentials(body)
        assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in str(result.masked_body)
