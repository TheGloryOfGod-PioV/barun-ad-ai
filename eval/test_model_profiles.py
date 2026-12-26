"""python -m unittest eval.test_model_profiles — 메모리 안에서만 SDK 요청을 처리한다."""

from __future__ import annotations

import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from unittest.mock import patch

import httpx
from eval.offline import TestClient, png, offline_settings
from openai import OpenAI

from app import claude, llm
from app.ad_suggestions import ad_proposals
from app.checker import load_ads_prompt, load_system_prompt
from app.config import Settings, settings
from app.helpdocs import help_index
from app.main import app
from app.model_profiles import available_profiles
from app.rag import index
from app.schemas import LLMAdFix, LLMAdRewrites, LLMCheckResult

TEXT = "업계 최고 이어폰!"
FACTS = "완충 후 볼륨 50%, 소음 차단 끔으로 음악 8시간 연속 재생"
FIX = dict(
    number=1, fragment="업계 최고 이어폰", creative="완충하고 귀에 쏙, 음악은 쭉",
    factual="이어폰을 완충해 음악을 연속으로 들어요", numeric="좋아하는 음악을 8시간 연속으로",
    basis=dict(creative="완충 후", factual="음악 8시간 연속 재생", numeric="음악 8시간 연속 재생"),
    note="완충 후 볼륨 50%, 소음 차단 끔",
)
INPUT = dict(text=TEXT, product_facts=FACTS)
PRODUCT = dict(product_name="이어폰", product_category="일반 상품·서비스", functional_declared=False)
CANDIDATE = dict(
    quote="업계 최고", rule_id="A-1", evidence_in_text="없음", measurable_fact=False,
    verdict="지적", reason="근거 없는 최상급", suggestion="제품의 특징을 쓴다",
)


class ModelTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.calls = []
        self.omit_first = False
        self.client = TestClient(app)  # lifespan을 열지 않음. 실사용 색인을 만들거나 변경하지 않는다.
        stack.callback(self.client.close)
        sdk = OpenAI(
            api_key="offline", base_url="https://api.openai.com/v1", max_retries=0,
            http_client=httpx.Client(transport=httpx.MockTransport(self.respond)),
        )
        stack.callback(sdk.close)
        transport = httpx.Client(transport=httpx.MockTransport(self.respond))
        stack.callback(transport.close)
        stack.enter_context(patch.object(claude, "client", return_value=transport))
        stack.enter_context(patch.object(llm, "get_client", return_value=sdk))
        stack.enter_context(patch.object(llm, "embed_texts", return_value=[[0.0]]))
        stack.enter_context(patch.object(index, "search", return_value=[(index.rules_by_id["A-1"], .9)]))
        stack.enter_context(patch.object(index, "nearest", return_value=[]))
        stack.enter_context(patch.object(help_index, "nearest", return_value=[]))
        stack.enter_context(patch("app.main.charge"))
        stack.enter_context(offline_settings(
            settings, llm_mode_setting="real", text_model="gpt-4o-mini", vision_model="", temperature=0,
            openai_api_key="offline-openai", anthropic_api_key="offline-claude",
        ))
        self.options = available_profiles()
        self.by_id = {p.id: p for p in self.options}

    def respond(self, request):
        req = json.loads(request.content)
        if req["model"].startswith("claude-"):
            self.assertEqual(str(request.url), "https://api.anthropic.com/v1/messages")
            self.assertEqual(request.headers["x-api-key"], "offline-claude")
            self.assertIn("anthropic-version", request.headers)
            self.assertNotIn("authorization", request.headers)
            self.assertNotIn("temperature", req)
            self.assertNotIn("reasoning", req)
            self.assertNotIn("input", req)
            self.assertEqual(req["messages"][0]["role"], "user")
            if "output_config" in req:
                fmt = req["output_config"]["format"]
                self.assertEqual(fmt["type"], "json_schema")
                schema = fmt["schema"]
                for sub in [schema, *schema.get("$defs", {}).values()]:
                    if sub.get("type") == "object":
                        self.assertFalse(sub["additionalProperties"])
                form = schema["title"]
            else:
                form = "image"
                image = req["messages"][0]["content"][0]
                self.assertEqual(image["source"], {"type": "base64", "media_type": "image/png", "data": png()})
        else:
            self.assertEqual(str(request.url), "https://api.openai.com/v1/responses")
            self.assertNotIn("x-api-key", request.headers)
            form = req.get("text", {}).get("format", {}).get("name", "image")
        self.calls.append((form, req))
        payloads = {
            "LLMProduct": PRODUCT,
            "LLMCheckResult": dict(candidates=[CANDIDATE], not_ad_copy=[]),
            "LLMAdRewrites": dict(fixes=[FIX]),
            "LLMChatAnswer": dict(help_ids=[], rule_ids=[], topic="사용법", answer="사용 방법", rewrites=[]),
        }
        if form == "LLMAdRewrites" and self.omit_first:
            self.omit_first = False
            payloads[form] = dict(fixes=[])
        body = "음악" if form == "image" else json.dumps(payloads[form], ensure_ascii=False)
        if req["model"].startswith("claude-"):
            return httpx.Response(200, json={
                "stop_reason": "end_turn",
                "content": [{"type": "thinking", "thinking": "ignore"}, {"type": "text", "text": body}],
            })
        return httpx.Response(200, json={
            "id": "resp_offline", "model": req["model"], "object": "response", "status": "completed",
            "created_at": 1, "output": [{
                "type": "message", "id": "msg_offline", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": body, "annotations": []}],
            }],
        })

    def post(self, route, **data):
        response = self.client.post("/api/" + route, json=data)
        self.assertEqual(response.status_code, 200, response.text[:300])
        return response

    def test_custom_instructions_are_per_role_and_per_request(self):
        edits = dict(review="점검 예시 A", creative="창의성 예시 B", factual="사실성 예시 C",
                     numeric="수치성 예시 D", common="세 가지 공통 예시 E")
        for model, writer in [("gpt-4o-mini", "claude-opus-5-6"), ("claude-sonnet-5-6", "gpt-4o-mini"),
                              ("gpt-6-luna", "gpt-6.2-sol"), ("gpt-4o-mini", "gpt-4o-mini")]:
            with self.subTest(model=model, writer=writer):
                self.calls.clear()
                self.omit_first = True
                data = self.post("check", model=model, rewrite_model=writer, instructions=edits, **INPUT).json()
                self.assertTrue(data["meta"]["custom_instructions"])
                self.assertEqual(sum(key == "LLMAdRewrites" for key, _ in self.calls), 2)
                for form, req in self.calls:
                    prompt = req["system"] if "system" in req else req["input"][0]["content"]
                    for key, text in edits.items():
                        requested = "LLMCheckResult" if key == "review" else "LLMAdRewrites"
                        self.assertEqual(prompt.count(text), int(form == requested))
                        if form == requested:
                            profile = self.by_id[model if key == "review" else writer]
                            self.assertNotIn(getattr(profile, key), prompt)
                    if form == "LLMAdRewrites":
                        self.assertIn("세 문구 모두 통과해야 하는 기준", prompt)
                        self.assertIn("# 최종 검토", prompt)
                        self.assertIn("basis.numeric", prompt)
                self.assertNotIn(edits["review"], str(data["meta"]))
                self.omit_first = False
                self.calls.clear()
                original = self.post("check", model=model, rewrite_model=writer, **INPUT).json()
                self.assertFalse(original["meta"]["custom_instructions"])
                health = self.client.get("/api/health").text
                for text in edits.values():
                    self.assertNotIn(text, str(self.calls))
                    self.assertNotIn(text, health)

    def test_partial_edits_and_blank_default(self):
        model = "gpt-6-luna"
        profile = self.by_id[model]
        new = "검증한 수량을 담아 주세요.\\1\n" + profile.creative
        self.post("check/stream", model=model, instructions={"review": "   ", "numeric": new}, **INPUT)
        review = self.calls[1][1]["input"][0]["content"]
        copy = self.calls[2][1]["input"][0]["content"]
        self.assertEqual(review, profile.review_prompt(load_system_prompt()))
        self.assertEqual(copy, profile.copy_prompt(load_ads_prompt()).replace(profile.numeric, new))
        self.assertEqual(copy.count(profile.creative), 2)

    def test_batch_and_chat_instructions(self):
        model = "claude-sonnet-5-6"
        edits = {"review": "원문 우선 01", "creative": "사용 장면 02", "common": "쉬운 말 03"}
        data = self.post("batch", model=model, texts=[TEXT, TEXT], instructions=edits).json()
        self.assertTrue(data["meta"]["custom_instructions"])
        self.assertEqual(sum(name == "LLMCheckResult" for name, _ in self.calls), 2)
        for name, req in self.calls:
            self.assertEqual(edits["review"] in req["system"], name == "LLMCheckResult")
            self.assertNotIn(edits["creative"], req["system"])
            self.assertNotIn(edits["common"], req["system"])
        self.post("chat", model=model, instructions=edits, messages=[dict(role="user", content="수정안")])
        prompt = self.calls[-1][1]["system"]
        for value in edits.values():
            self.assertIn(value, prompt)
        self.assertIn("수치는 판매자가 확인한 자료만 사용한다", prompt)

    def test_instruction_input_validation_and_no_ai(self):
        for bad in ({"review": "가" * 1001}, {"numeric": 3}, {"common": "시작\x00끝"}, {"other": "비밀"}):
            response = self.client.post("/api/check", json={**INPUT, "instructions": bad})
            self.assertEqual(response.status_code, 422)
            self.assertIn("지침", response.json()["detail"])
            self.assertNotIn("비밀", response.text)
        response = self.post("check", model="builtin", instructions={"review": "외부 호출 없음"}, **INPUT)
        self.assertFalse(response.json()["meta"]["custom_instructions"])
        self.assertEqual(self.calls, [])
        self.post("check", model="gpt-4o-mini", instructions={"review": "가" * 1000}, **INPUT)
        self.assertIn("가" * 1000, self.calls[1][1]["input"][0]["content"])

    def test_every_pair_uses_the_displayed_instructions(self):
        health = self.client.get("/api/health").json()
        self.assertEqual(health["default_model"], "gpt-4o-mini")
        self.assertEqual(health["model_options"], [p.model_dump(mode="json") for p in self.options])
        self.assertEqual(len(self.options), 5)
        self.assertEqual([p.id for p in self.options if p.dedicated], ["gpt-4o-mini"])
        for option in health["model_options"]:
            self.assertNotIn("review_usd_per_1k", option)
            self.assertNotIn("copy_usd_per_1k", option)
        common = [p for p in self.options if not p.dedicated]
        self.assertEqual({p.tag for p in common}, {"공통 지침"})
        self.assertEqual(self.by_id["gpt-4o-mini"].tag, "전용 지침")
        self.assertEqual(len({p.review_prompt("본문") for p in common}), 1)
        self.assertNotIn(self.by_id["gpt-4o-mini"].review, common[0].review_prompt("본문"))
        self.assertNotIn("offline-claude", json.dumps(health))
        self.assertNotIn("offline-openai", json.dumps(health))
        self.assertNotIn("api_key", json.dumps(health))
        for primary in self.options:
            for writer in self.options:
                with self.subTest(review=primary.id, writer=writer.id):
                    self.calls.clear()
                    data = self.post("check", model=primary.id, rewrite_model=writer.id, **INPUT).json()
                    self.assertEqual(data["meta"]["text_model"], primary.id)
                    self.assertEqual(data["meta"]["rewrite_model"], writer.id)
                    self.assertEqual([a["kind"] for a in data["groups"][0]["suggestions"]],
                                     ["창의성", "사실성", "수치성"])
                    suggestions = data["groups"][0]["suggestions"]
                    self.assertEqual(suggestions[2]["note"], FIX["note"])
                    self.assertEqual([s["basis"] for s in suggestions], list(FIX["basis"].values()))
                    self.assertNotIn("완충 후 볼륨", data["revised_text"])
                    self.assertCountEqual([name for name, _ in self.calls],
                                          ["LLMProduct", "LLMCheckResult", "LLMAdRewrites"])
                    for name, req in self.calls:
                        model = writer if name == "LLMAdRewrites" else primary
                        self.assertEqual(req["model"], model.id)
                        if model.provider == "Anthropic":
                            prompt = req["system"]
                        else:
                            self.assertFalse(req["store"])
                            prompt = req["input"][0]["content"]
                        if name == "LLMCheckResult":
                            self.assertEqual(prompt, primary.review_prompt(load_system_prompt()))
                            self.assertIn(primary.review, prompt)
                        if name == "LLMAdRewrites":
                            self.assertEqual(prompt, writer.copy_prompt(load_ads_prompt()))
                            self.assertIn("세 문구 모두 통과해야 하는 기준", prompt)
                            self.assertIn("basis", prompt)
                            self.assertIn("수치·단위만 나열하지 않는다", prompt)
                            for line in (writer.creative, writer.factual, writer.numeric):
                                self.assertIn(line, prompt)
                        if model.provider == "Anthropic":
                            self.assertNotIn("effort", req["output_config"])
                            continue
                        if model.id == "gpt-4o-mini":
                            self.assertEqual(req["temperature"], 0)
                            self.assertNotIn("reasoning", req)
                        else:
                            self.assertNotIn("temperature", req)
                            self.assertNotIn("reasoning", req)

    def test_independent_efforts_for_all_supported_levels(self):
        common = ["low", "medium", "high", "xhigh", "max"]
        expected = {
            "gpt-4o-mini": [], "gpt-6-luna": ["none", *common], "gpt-6.2-sol": common,
            "claude-sonnet-5-6": common, "claude-opus-5-6": common,
        }
        profiles = self.client.get("/api/health").json()["model_options"]
        self.assertEqual({p["id"]: p["effort_levels"] for p in profiles}, expected)
        for model, levels in expected.items():
            for review, rewrite in zip(levels, levels[1:] + levels[:1]):
                with self.subTest(model=model, review=review, rewrite=rewrite):
                    self.calls.clear()
                    result = self.post(
                        "check", **INPUT, model=model, review_effort=review, rewrite_effort=rewrite,
                    ).json()
                    self.assertEqual(result["meta"]["review_effort"], review)
                    self.assertEqual(result["meta"]["rewrite_effort"], rewrite)
                    key = "output_config" if model.startswith("claude-") else "reasoning"
                    req = dict(self.calls)
                    self.assertNotIn("effort", req["LLMProduct"].get(key, {}))
                    self.assertEqual(req["LLMCheckResult"][key]["effort"], review)
                    self.assertEqual(req["LLMAdRewrites"][key]["effort"], rewrite)

    def test_same_effort_is_sent_to_both_providers_for_each_task(self):
        for review, writer in (("gpt-6-luna", "claude-sonnet-5-6"), ("claude-opus-5-6", "gpt-6.2-sol")):
            for level in ("low", "medium", "high", "xhigh", "max"):
                with self.subTest(review=review, writer=writer, level=level):
                    self.calls.clear()
                    self.post("check", **INPUT, model=review, rewrite_model=writer,
                              review_effort=level, rewrite_effort=level)
                    calls = dict(self.calls)
                    for task, model in (("LLMCheckResult", review), ("LLMAdRewrites", writer)):
                        field = "output_config" if model.startswith("claude-") else "reasoning"
                        self.assertEqual(calls[task][field]["effort"], level)

    def test_effort_defaults_are_independent_for_the_same_model(self):
        for model, key in (("gpt-6-luna", "reasoning"), ("claude-opus-5-6", "output_config")):
            for field, sent, omitted in (
                ("review_effort", "LLMCheckResult", "LLMAdRewrites"),
                ("rewrite_effort", "LLMAdRewrites", "LLMCheckResult"),
            ):
                self.calls.clear()
                self.post("check", model=model, **INPUT, **{field: "high"})
                requests = dict(self.calls)
                self.assertEqual(requests[sent][key]["effort"], "high")
                self.assertNotIn("effort", requests[omitted].get(key, {}))
                self.assertNotIn("effort", requests["LLMProduct"].get(key, {}))

    def test_invalid_effort_rejected_before_charge_or_inference(self):
        for route in ("check", "check/stream"):
            for content in (
                dict(review_effort="low"),
                dict(model="gpt-6.2-sol", review_effort="none"),
                dict(model="gpt-6-luna", rewrite_model="gpt-4o-mini", rewrite_effort="medium"),
                dict(model="claude-opus-5-6", rewrite_effort="none"),
                dict(model="gpt-6-luna", review_effort="minimal"),
                dict(model="claude-sonnet-5-6", review_effort="bad"),
            ):
                with self.subTest(route=route, content=content), patch("app.main.charge") as charge:
                    response = self.client.post("/api/" + route, json={**INPUT, **content})
                    self.assertEqual(response.status_code, 400)
                    self.assertIn("추론 수준", response.json()["detail"])
                    charge.assert_not_called()
        invalid = dict(texts=[TEXT], model="gpt-6.2-sol", review_effort="none")
        self.assertEqual(self.client.post("/api/batch", json=invalid).status_code, 400)
        self.assertEqual(self.calls, [])

    def test_chat_shares_instructions_except_mini(self):
        common = set()
        for p in self.options:
            self.post("chat", model=p.id, messages=[dict(role="user", content="사용법")])
            req = self.calls[-1][1]
            prompt = req["system"] if p.provider == "Anthropic" else req["input"][0]["content"]
            self.assertIn("수치는 판매자가 확인한 자료만 사용한다", prompt)
            if p.id == "gpt-4o-mini":
                self.assertIn(p.review, prompt)
                self.assertIn(p.creative, prompt)
            else:
                self.assertNotIn("요청받았을 때만 적용할 작성 요령", prompt)
                common.add(prompt)
        self.assertEqual(len(common), 1)

    def test_retired_models_and_empty_config(self):
        with patch.dict(os.environ, {"TEXT_MODEL": "", "VISION_MODEL": ""}):
            self.assertEqual(Settings().text_model, "gpt-4o-mini")
        for removed in ("gpt-6.1-terra", "claude-haiku-5-5"):
            for model in (removed, removed + "-20261201"):
                with patch.dict(os.environ, {"TEXT_MODEL": model, "VISION_MODEL": model}):
                    local = Settings()
                    self.assertEqual((local.text_model, local.vision_model), ("gpt-4o-mini", ""))
                for field in ("model", "rewrite_model"):
                    result = self.client.post("/api/check", json={**INPUT, field: model})
                    self.assertEqual(result.status_code, 400)
        self.assertEqual(self.calls, [])

    def test_custom_server_model_uses_common_instructions(self):
        with patch.object(settings, "text_model", "custom-model"):
            custom = available_profiles()[-1]
            self.assertEqual(custom.id, "custom-model")
            self.assertEqual(custom.effort_levels, ())
            self.assertEqual(custom.copy_prompt("a"), self.by_id["gpt-6-luna"].copy_prompt("a"))

    def test_first_order_no_facts_and_writer_failure(self):
        data = dict(text="첫 주문은 무조건 반값!", product_facts="", model="gpt-6.2-sol")
        row = {**CANDIDATE, "quote": "무조건 반값", "rule_id": "E-2", "evidence_in_text": "첫 주문은"}
        blank = LLMAdRewrites(fixes=[dict(
            number=1, fragment="첫 주문은 무조건 반값", creative="", factual="", numeric="", note="",
            basis=dict(creative="", factual="", numeric=""),
        )])
        with (
            patch.object(index, "search", return_value=[(index.rules_by_id["E-2"], .9)]),
            patch.object(llm, "check_copy", return_value=LLMCheckResult(candidates=[row], not_ad_copy=[])),
            patch.object(llm, "write_ads", return_value=blank) as writer,
        ):
            result = self.post("check", **data).json()
            writer.assert_called_once()
            self.assertEqual(result["meta"]["rewrite_model"], "gpt-6.2-sol")
            self.assertEqual(result["groups"][0]["before"], data["text"][:-1])
            self.assertEqual(len(result["groups"][0]["suggestions"]), 2)
            self.assertTrue(all(s["basic"] for s in result["groups"][0]["suggestions"]))
            self.assertNotIn("반값", result["revised_text"])
            writer.side_effect = llm.LLMResponseError("테스트")
            events = [json.loads(s) for s in self.post("check/stream", **data).iter_lines()]
            self.assertEqual([e["event"] for e in events], ["search", "findings", "suggestions_failed"])
            self.assertEqual(events[1]["data"]["groups"], result["groups"])
            writer.reset_mock()
            self.post("batch", texts=[data["text"]], model=data["model"])
            writer.assert_not_called()

    def test_stream_retry_and_batch(self):
        primary, writer = self.by_id["gpt-6.2-sol"], self.by_id["claude-sonnet-5-6"]
        self.omit_first = True
        response = self.post(
            "check/stream", model=primary.id, rewrite_model=writer.id,
            review_effort="low", rewrite_effort="high", **INPUT,
        )
        events = [json.loads(line) for line in response.iter_lines()]
        self.assertEqual([line["event"] for line in events], ["search", "findings", "done"])
        self.assertEqual(events[-1]["data"]["meta"]["rewrite_model"], writer.id)
        self.assertEqual(events[1]["data"]["meta"]["review_effort"], "low")
        self.assertEqual(events[1]["data"]["meta"]["rewrite_effort"], "")
        self.assertEqual(events[-1]["data"]["meta"]["rewrite_effort"], "high")
        self.assertEqual(dict(self.calls)["LLMCheckResult"]["reasoning"]["effort"], "low")
        efforts = [q["output_config"]["effort"] for name, q in self.calls if name == "LLMAdRewrites"]
        self.assertEqual(efforts, ["high", "high"])
        self.assertEqual([q["model"] for name, q in self.calls if name == "LLMAdRewrites"], [writer.id] * 2)
        self.calls.clear()
        batch = self.post("batch", model=primary.id, review_effort="xhigh", texts=[TEXT, TEXT]).json()
        self.assertEqual(batch["meta"]["review_effort"], "xhigh")
        self.assertEqual(batch["meta"]["rewrite_effort"], "")
        for name, req in self.calls:
            if name == "LLMCheckResult":
                self.assertEqual(req["reasoning"]["effort"], "xhigh")
            else:
                self.assertNotIn("reasoning", req)
        self.assertEqual(batch["total_findings"], 2)
        self.assertCountEqual([key for key, _ in self.calls], ["LLMProduct", "LLMCheckResult"] * 2)
        self.assertEqual({r["model"] for _, r in self.calls}, {primary.id})

    def test_chat_and_image(self):
        p = self.by_id["gpt-4o-mini"]
        answer = self.post("chat", model=p.id, messages=[dict(role="user", content="사용법")]).json()
        self.assertEqual(answer["meta"]["text_model"], p.id)
        self.assertIn(p.review, self.calls[-1][1]["input"][0]["content"])
        self.assertEqual(self.calls[-1][1]["model"], p.id)
        image = dict(model=p.id, image_data_url="data:image/png;base64," + png())
        self.assertEqual(self.post("extract-image", **image).json()["model"], p.id)
        self.assertEqual(self.calls[-1][1]["model"], p.id)
        with patch.object(settings, "vision_model", "gpt-4o-mini"):
            self.post("extract-image", **image)
            self.assertEqual(self.calls[-1][1]["model"], "gpt-4o-mini")

    def test_claude_chat_image_and_batch(self):
        p = self.by_id["claude-sonnet-5-6"]
        answer = self.post("chat", model=p.id, messages=[
            dict(role="user", content="설명"), dict(role="assistant", content="이전 설명"),
            dict(role="user", content="사용법"),
        ]).json()
        self.assertEqual(answer["meta"]["text_model"], p.id)
        self.assertNotIn("지적을 설명할 때의 점검 요령", self.calls[-1][1]["system"])
        self.assertEqual(len(self.calls[-1][1]["messages"]), 3)
        result = self.post("extract-image", model=p.id, image_data_url="data:image/png;base64," + png())
        self.assertEqual(result.json()["text"], "음악")
        self.assertEqual(self.calls[-1][1]["model"], p.id)
        self.calls.clear()
        batch = self.post("batch", model=p.id, texts=[TEXT, TEXT]).json()
        self.assertEqual(batch["total_findings"], 2)
        self.assertEqual({req["model"] for _, req in self.calls}, {p.id})

    def test_missing_provider_is_rejected_before_work(self):
        with patch.object(settings.tab, "anthropic_api_key", ""):
            for field in ("model", "rewrite_model"):
                response = self.client.post("/api/check/stream", json={**INPUT, field: self.by_id["claude-opus-5-6"].id})
                self.assertEqual(response.status_code, 503)
                self.assertIn("Anthropic", response.json()["detail"])
            self.assertEqual(self.calls, [])
        with patch.dict(os.environ, {"LLM_MODE": "real", "TEXT_MODEL": "gpt-4o-mini"}):
            local = Settings()
            self.assertEqual(local.configured_providers, [])
            self.assertEqual((local.mode, local.index_mode, local.text_model), ("real", "local", "gpt-4o-mini"))
        with patch.object(settings.tab, "openai_api_key", ""):
            self.assertEqual(self.client.get("/api/health").json()["search_mode"], "local")
            self.assertEqual(self.client.post("/api/check", json=INPUT).status_code, 503)
            self.assertEqual(self.calls, [])

    @patch("app.ai_calls.time.sleep", return_value=None)
    def test_claude_rejects_invalid_results_and_hides_errors(self, _sleep):
        for status, reply in (
            (401, {"message": "secret-should-not-leak"}),
            (429, {}), (500, {}), (200, {"stop_reason": "max_tokens"}),
            (200, {"stop_reason": "refusal"}),
            (200, {"stop_reason": "end_turn", "content": [{"type": "text", "text": "bad json"}]}),
        ):
            with self.subTest(status=status), patch.object(
                claude.client(), "post", return_value=httpx.Response(status, json=reply)
            ):
                res = self.client.post("/api/check", json={**INPUT, "model": self.by_id["claude-opus-5-6"].id})
                self.assertIn(res.status_code, (502, 503))
                self.assertNotIn("secret-should-not-leak", res.text)
                self.assertNotIn("offline-claude", res.text)

    def test_parallel_requests_and_defaults(self):
        def send(p):
            return self.post("check", model=p.id, **INPUT).json()["meta"]

        with ThreadPoolExecutor(max_workers=4) as pool:
            replies = list(pool.map(send, self.options))
        for p, meta in zip(self.options, replies):
            self.assertEqual((meta["text_model"], meta["rewrite_model"]), (p.id, p.id))
        self.assertEqual(self.post("check", **INPUT).json()["meta"]["text_model"], "gpt-4o-mini")

    def test_invalid_model_and_mock_mode(self):
        for key in ("model", "rewrite_model"):
            res = self.client.post("/api/check/stream", json={**INPUT, key: "invalid"})
            self.assertEqual(res.status_code, 400)
        with patch.object(settings, "llm_mode_setting", "mock"):
            data = self.post("check", model=self.by_id["gpt-6.2-sol"].id, **INPUT).json()
            self.assertEqual(data["meta"]["text_model"], "가짜 응답")
            self.assertEqual(data["meta"]["selected_model"], self.by_id["gpt-6.2-sol"].id)
        self.assertEqual(self.calls, [])

    def test_copy_boundaries(self):
        def accepted(facts, **values):
            support = dict.fromkeys(("creative", "factual", "numeric"), facts)
            fix = LLMAdFix(**{**FIX, "note": "", "basis": support, **values})
            return [kind for kind, _, _, why in ad_proposals(fix, facts) if not why]

        self.assertNotIn("수치성", accepted(""))
        self.assertNotIn("수치성", accepted("18시간"))
        self.assertNotIn("수치성", accepted("최대 8시간"))
        self.assertNotIn("수치성", accepted("8분"))
        self.assertNotIn("수치성", accepted(FACTS, numeric="없음"))
        self.assertNotIn("창의성", accepted(FACTS, creative="경쟁사보다 오래"))
        self.assertNotIn("사실성", accepted(FACTS, factual="8시간 재생"))
        self.assertEqual(accepted(FACTS, note="볼륨 30%"), [])
        light = "밝기 1단에서 최대 12시간"
        self.assertNotIn("수치성", accepted(light, numeric="최대 12시간", note="밝기 1단"))
        self.assertIn("수치성", accepted(light, numeric="최대 12시간, 책상 위에 머무는 빛", note="밝기 1단"))


if __name__ == "__main__":
    unittest.main()
