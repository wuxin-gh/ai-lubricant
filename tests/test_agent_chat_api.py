import os
import sys
from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

import agent.api as agent_api
import db


def make_client():
    app = FastAPI()
    app.include_router(agent_api.router)
    return TestClient(app)


class FakePostgresClient:
    conversations: dict[str, dict] = {}
    messages: dict[str, list[dict]] = {}
    counter = 0
    msg_counter = 0
    touched: list[str] = []

    @classmethod
    def reset(cls):
        cls.conversations = {}
        cls.messages = {}
        cls.counter = 0
        cls.msg_counter = 0
        cls.touched = []

    @classmethod
    def _now(cls):
        return datetime.now(timezone.utc).isoformat()

    @classmethod
    async def create_conversation(
        cls,
        title='新对话',
        system_prompt='',
        model='',
        agent_id=None,
        llm_model_id=None,
        kind='agent',
        chat_settings=None,
    ):
        cls.counter += 1
        conv_id = f"{kind}-{cls.counter}"
        row = {
            "id": conv_id,
            "title": title,
            "system_prompt": system_prompt,
            "model": model,
            "agent_id": agent_id,
            "llm_model_id": llm_model_id,
            "status": "active",
            "kind": kind,
            "chat_settings": chat_settings,
            "created_at": cls._now(),
            "updated_at": cls._now(),
        }
        cls.conversations[conv_id] = row
        cls.messages[conv_id] = []
        return dict(row)

    @classmethod
    async def list_conversations(cls, limit=50, kind='agent'):
        rows = [c for c in cls.conversations.values() if c.get("status") == "active" and c.get("kind") == kind]
        return [dict(r) for r in rows[:limit]]

    @classmethod
    async def get_conversation(cls, conv_id):
        row = cls.conversations.get(conv_id)
        return dict(row) if row else None

    @classmethod
    async def delete_conversation(cls, conv_id):
        existed = conv_id in cls.conversations
        cls.conversations.pop(conv_id, None)
        cls.messages.pop(conv_id, None)
        return existed

    @classmethod
    async def update_conversation(cls, conv_id, **fields):
        row = cls.conversations.get(conv_id)
        if not row:
            return {}
        row.update(fields)
        row["updated_at"] = cls._now()
        return dict(row)

    @classmethod
    async def add_message(cls, conversation_id, role, content='', tool_calls=None, tool_results=None, turn_number=0, status='done', error=None, media=None):
        cls.msg_counter += 1
        msg = {
            "id": cls.msg_counter,
            "conversation_id": conversation_id,
            "role": role,
            "content": content,
            "tool_calls": tool_calls,
            "tool_results": tool_results,
            "turn_number": turn_number,
            "status": status,
            "error": error,
            "media": media,
            "created_at": cls._now(),
        }
        cls.messages.setdefault(conversation_id, []).append(msg)
        return dict(msg)

    @classmethod
    async def get_messages(cls, conversation_id):
        return [dict(m) for m in cls.messages.get(conversation_id, [])]

    @classmethod
    async def touch_conversation(cls, conv_id):
        cls.touched.append(conv_id)
        if conv_id in cls.conversations:
            cls.conversations[conv_id]["updated_at"] = cls._now()


def install_fake(monkeypatch):
    FakePostgresClient.reset()
    monkeypatch.setattr(db, "PostgresClient", FakePostgresClient)


def test_chat_conversation_crud_and_message_append(monkeypatch):
    install_fake(monkeypatch)
    with make_client() as client:
        create = client.post("/agent/chat/conversations", json={
            "system_prompt": "be concise",
            "model": "test-model",
            "chat_settings": {
                "model": "test-model",
                "apiKey": "sk-test",
                "protocol": "openai",
                "temperature": 0.7,
                "maxTokens": 1024,
                "stream": True,
                "systemPrompt": "be concise",
            },
        })
        assert create.status_code == 200
        conv = create.json()
        assert conv["kind"] == "chat"
        assert conv["chat_settings"]["protocol"] == "openai"

        user = client.post(f"/agent/chat/conversations/{conv['id']}/messages", json={
            "role": "user",
            "content": "你好，这是第一条消息，应该成为标题",
            "status": "done",
        })
        assert user.status_code == 200
        assistant = client.post(f"/agent/chat/conversations/{conv['id']}/messages", json={
            "role": "assistant",
            "content": "你好",
            "status": "done",
        })
        assert assistant.status_code == 200
        assert FakePostgresClient.touched == [conv["id"], conv["id"]]

        detail = client.get(f"/agent/chat/conversations/{conv['id']}")
        assert detail.status_code == 200
        body = detail.json()
        assert body["conversation"]["title"].startswith("你好，这是第一条消息")
        assert [m["role"] for m in body["messages"]] == ["user", "assistant"]


def test_chat_list_isolated_from_agent_conversations(monkeypatch):
    install_fake(monkeypatch)
    with make_client() as client:
        chat = client.post("/agent/chat/conversations", json={"model": "chat-model"}).json()
        agent = client.post("/agent/conversations", json={"model": "agent-model"}).json()

        chat_list = client.get("/agent/chat/conversations").json()
        agent_list = client.get("/agent/conversations").json()

        assert [c["id"] for c in chat_list] == [chat["id"]]
        assert [c["id"] for c in agent_list] == [agent["id"]]

        assert client.get(f"/agent/chat/conversations/{agent['id']}").status_code == 404


def test_chat_patch_settings_and_delete(monkeypatch):
    install_fake(monkeypatch)
    with make_client() as client:
        conv = client.post("/agent/chat/conversations", json={"model": "old"}).json()

        patch = client.patch(f"/agent/chat/conversations/{conv['id']}", json={
            "model": "new",
            "chat_settings": {
                "model": "new",
                "apiKey": "",
                "protocol": "responses",
                "temperature": 1,
                "maxTokens": 2048,
                "stream": False,
                "systemPrompt": "updated",
            },
        })
        assert patch.status_code == 200
        assert patch.json()["model"] == "new"
        assert patch.json()["chat_settings"]["protocol"] == "responses"

        delete = client.delete(f"/agent/chat/conversations/{conv['id']}")
        assert delete.status_code == 200
        assert delete.json() == {"deleted": True}
        assert client.get(f"/agent/chat/conversations/{conv['id']}").status_code == 404


def test_chat_append_message_persists_media(monkeypatch):
    install_fake(monkeypatch)
    with make_client() as client:
        conv = client.post("/agent/chat/conversations", json={"model": "img-model"}).json()
        media = [{"type": "image", "url": "https://example.com/a.png", "mimeType": "image/png"}]
        msg = client.post(f"/agent/chat/conversations/{conv['id']}/messages", json={
            "role": "assistant",
            "content": "已生成 1 张图片",
            "status": "done",
            "media": media,
        }).json()
        assert msg["media"] == media

        detail = client.get(f"/agent/chat/conversations/{conv['id']}").json()
        assert detail["messages"][-1]["media"] == media

