import base64
from io import BytesIO
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from PIL import Image

from app import analyze, server
from app.agent.graph import build_agent, build_llm


class SingleAgentConfigTests(unittest.TestCase):
    def test_llm_disables_reasoning_by_default(self):
        llm = build_llm()
        self.assertFalse(llm.reasoning)
        params = llm._chat_params([HumanMessage(content="hi")])
        self.assertIs(params["think"], False)

    def test_build_agent_is_single_react_agent(self):
        agent = build_agent()
        nodes = set(agent.nodes.keys())
        self.assertIn("agent", nodes)
        self.assertIn("tools", nodes)
        self.assertNotIn("supervisor", nodes)
        self.assertNotIn("DB_Expert", nodes)
        self.assertNotIn("Researcher", nodes)


class AnalyzeOptimizationTests(unittest.TestCase):
    def test_prepare_image_resizes_large_image_to_jpeg(self):
        img = Image.new("RGB", (2000, 1000), color=(120, 180, 220))
        buf = BytesIO()
        img.save(buf, format="PNG")
        src = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

        prepared = analyze._prepare_image_data_url(src)
        self.assertTrue(prepared.startswith("data:image/jpeg;base64,"))
        out_bytes = base64.b64decode(prepared.split(",", 1)[1])
        with Image.open(BytesIO(out_bytes)) as resized:
            self.assertLessEqual(max(resized.size), analyze._MAX_IMAGE_SIDE)
            self.assertEqual(resized.size, (1024, 512))

    def test_extract_json_strips_think_tags(self):
        raw = '<think>let me check</think>\n{"category":"road_damage","description":"路面坑洞"}'
        parsed = analyze._extract_json(raw)
        self.assertEqual(
            parsed,
            {"category": "road_damage", "description": "路面坑洞"},
        )


class ChatStreamAndHistoryTests(unittest.TestCase):
    def test_chat_history_trims_to_max_messages(self):
        msgs = [
            server.ChatMessage(role="user" if i % 2 == 0 else "assistant", content=f"m{i}")
            for i in range(20)
        ]
        req = server.ChatRequest(message="latest", messages=msgs)
        history = server._chat_history(req)
        self.assertEqual(len(history), server._MAX_HISTORY_MESSAGES)
        self.assertEqual(history[-1].content, "latest")

    def test_chat_stream_emits_tool_status_delta_and_done(self):
        class FakeAgent:
            def stream(self, chat_input, config=None, stream_mode=None):
                yield (
                    "messages",
                    (
                        AIMessageChunk(
                            content="",
                            tool_call_chunks=[
                                {"name": "query_community_database", "args": "{}", "id": "1", "index": 0}
                            ],
                        ),
                        {"langgraph_node": "agent"},
                    ),
                )
                yield (
                    "messages",
                    (AIMessageChunk(content="查到了！"), {"langgraph_node": "agent"}),
                )
                yield (
                    "messages",
                    (AIMessageChunk(content="最近有 2 件路燈案件。"), {"langgraph_node": "agent"}),
                )
                yield (
                    "values",
                    {
                        "messages": [
                            HumanMessage(content="最近有路燈案件嗎？"),
                            AIMessage(content="查到了！最近有 2 件路燈案件。"),
                        ]
                    },
                )

        client = TestClient(server.app, base_url="https://testserver")
        with patch.object(server, "_get_chat_agent", return_value=FakeAgent()):
            response = client.post(
                "/api/chat/stream",
                json={"message": "最近有路燈案件嗎？"},
            )
        self.assertEqual(response.status_code, 200)
        body = response.text
        self.assertIn("event: status", body)
        self.assertIn("正在查資料庫…", body)
        self.assertIn("event: delta", body)
        self.assertIn("event: done", body)
        self.assertIn("查到了！最近有 2 件路燈案件。", body)


if __name__ == "__main__":
    unittest.main()
