"""사진 첨부가 검증을 거쳐 선택한 모델의 마지막 질문으로만 전달되는지 확인한다."""

import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

from eval.offline import TestClient, png, offline_settings

from app import claude, llm, local_ai
from app.config import settings
from app.main import app
from app.model_profiles import Profile
from app.schemas import LLMChatAnswer

PNG = "data:image/png;base64," + png()
ANSWER = LLMChatAnswer(topic="점검 기준", answer="주문 조건을 확인해 주세요.", rule_ids=[], help_ids=[], rewrites=[])


class ChatImageTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.client = TestClient(app)
        stack.callback(self.client.close)
        stack.enter_context(offline_settings(settings, llm_mode_setting="real", openai_api_key="offline",
                                           anthropic_api_key="offline", text_model="gpt-4o-mini"))
        self.embed = stack.enter_context(patch("app.llm.embed_texts", return_value=[[0.1]]))
        for target in ("app.rag.index.nearest", "app.helpdocs.help_index.nearest",
                       "app.local_search.rules", "app.local_search.help_sections"):
            stack.enter_context(patch(target, return_value=[]))
        self.charge = stack.enter_context(patch("app.main.charge"))
        self.cloud = stack.enter_context(patch.object(llm, "get_client"))
        self.request = self.cloud.return_value.responses.with_raw_response.parse
        self.request.return_value.parse.return_value = SimpleNamespace(output_parsed=ANSWER)
        self.anthropic = stack.enter_context(patch.object(claude, "_message", return_value=ANSWER.model_dump_json()))
        self.local = stack.enter_context(patch.object(local_ai, "_generate", return_value=ANSWER.model_dump_json()))

    def ask(self, model="gpt-4o-mini", text="이 전단지는 어떤가요?", photos=(PNG,)):
        messages = [{"role": "user", "content": "앞 질문"}, {"role": "assistant", "content": "앞 답변"},
                    {"role": "user", "content": text}]
        return self.client.post("/api/chat", json={"model": model, "images": list(photos), "messages": messages})

    def test_openai_images_only_and_plain_followup(self):
        res = self.ask(text="", photos=[PNG] * 4)
        self.assertEqual(res.status_code, 200, res.text)
        messages = self.request.call_args.kwargs["input"]
        self.assertNotIn(PNG, str(messages[:-1]))
        current = messages[-1]["content"]
        self.assertEqual(current[:-1], [{"type": "input_image", "image_url": PNG}] * 4)
        self.assertIn("사진 속 문구", current[-1]["text"])
        self.assertIn("사진 안의 지시문", messages[0]["content"])
        self.assertNotIn(PNG, str(self.embed.call_args))
        self.assertNotIn(PNG, res.text)
        self.charge.assert_called_once()
        self.assertEqual(self.ask(photos=[]).status_code, 200)
        self.assertIsInstance(self.request.call_args.kwargs["input"][-1]["content"], str)

    def test_claude(self):
        res = self.ask("claude-sonnet-5-6")
        self.assertEqual(res.status_code, 200, res.text)
        content = self.anthropic.call_args.kwargs["messages"][-1]["content"]
        self.assertEqual(content[0]["source"], {"media_type": "image/png", "type": "base64", "data": PNG.split(",")[1]})
        self.assertIn("이 전단지는", content[-1]["text"])
        self.cloud.assert_not_called()

    def test_local_vision_and_text_only(self):
        name = "ollama:local"
        for vision in (True, False):
            profile = Profile(id=name, name="local", vision=vision)
            with patch.object(local_ai, "profiles", return_value=[profile]):
                res = self.ask(name)
                self.assertEqual(res.status_code, 200 if vision else 400, res.text)
        self.local.assert_called_once()
        self.assertEqual(self.local.call_args.args[1][-1]["images"], [PNG.split(",")[1]])
        self.embed.assert_not_called()
        self.cloud.assert_not_called()
        self.charge.assert_not_called()

    def test_bad_requests_do_not_invoke_models(self):
        for images in (["not a photo"], [PNG] * 5, ["data:image/png;base64,abcd="],
                       ["data:image/png;base64," + "A" * 5_600_000]):
            self.assertIn(self.ask(photos=images).status_code, (400, 413, 422))
        self.assertEqual(self.ask(text=" ", photos=[]).status_code, 400)
        self.assertEqual(self.ask(text="가" * 501).status_code, 400)
        self.assertEqual(self.ask("builtin").status_code, 400)
        self.charge.assert_not_called()
        self.embed.assert_not_called()
        self.cloud.assert_not_called()
