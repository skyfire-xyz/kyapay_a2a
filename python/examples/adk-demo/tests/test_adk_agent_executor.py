# Copyright 2026 Skyfire Systems Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
import unittest
from collections.abc import Callable

from a2a.server.agent_execution import RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import (
    Message,
    MessageSendParams,
    Part,
    Role,
    Task,
    TaskState,
    TaskStatus,
    TextPart,
)
from google.adk import Runner
from google.adk.agents import LlmAgent
from google.adk.models import BaseLlm, LlmResponse
from google.adk.sessions import InMemorySessionService
from google.genai import types
from kyapay_a2a import KyaPayUtils
from kyapay_a2a.types import PaymentStatus

from server.agents._adk_agent_executor import ADKAgentExecutor
from server.agents.adk_merchant_agent import AdkMerchantAgent
from server.agents.datasets import DAPPIER_DATASETS
from server.agents.kyapay_merchant_executor import KyaPayMerchantExecutor


class FakeLlm(BaseLlm):
    responses: list[LlmResponse]
    prompts: list[str] = []

    async def generate_content_async(self, llm_request, stream=False):
        self.prompts.append(llm_request.contents[-1].parts[0].text)
        yield self.responses.pop(0)


def call_tool(name: str, **args) -> LlmResponse:
    function_call = types.FunctionCall(name=name, args=args)

    return LlmResponse(
        content=types.Content(
            role="model", parts=[types.Part(function_call=function_call)]
        )
    )


def reply(text: str) -> LlmResponse:
    return LlmResponse(
        content=types.Content(role="model", parts=[types.Part(text=text)])
    )


async def send_message(tools: list[Callable], responses: list[LlmResponse]) -> Task:
    merchant = AdkMerchantAgent(seller_service_id="seller")
    agent = LlmAgent(
        name="merchant", model=FakeLlm(model="fake", responses=responses), tools=tools
    )
    runner = Runner(
        app_name="merchant", agent=agent, session_service=InMemorySessionService()
    )
    executor = KyaPayMerchantExecutor(
        ADKAgentExecutor(runner, merchant.create_agent_card("http://merchant.test")),
        skyfire_seller_api_key="unused",
    )
    handler = DefaultRequestHandler(
        agent_executor=executor, task_store=InMemoryTaskStore()
    )
    message = Message(
        message_id="message", role=Role.user, parts=[Part(root=TextPart(text="buy"))]
    )

    return await handler.on_message_send(MessageSendParams(message=message))


async def deliver_paid_dataset(dataset_id: int) -> str:
    model = FakeLlm(model="fake", responses=[reply("done")])
    runner = Runner(
        app_name="merchant",
        agent=LlmAgent(name="merchant", model=model),
        session_service=InMemorySessionService(),
    )
    card = AdkMerchantAgent("seller").create_agent_card("http://merchant.test")
    payment_required = Message(
        message_id="payment",
        role=Role.agent,
        parts=[],
        metadata={
            "kyapay.payment.required": {
                "accepts": [{"resource": f"/api/dataset/{dataset_id}"}]
            }
        },
    )
    task = Task(
        id="task",
        context_id="context",
        status=TaskStatus(state=TaskState.working, message=payment_required),
        metadata={"kyapay_payment_verified": True},
    )
    context = RequestContext(task_id="task", context_id="context", task=task)

    await ADKAgentExecutor(runner, card).execute(context, EventQueue())

    return model.prompts[0]


def get_greeting() -> str:
    """Returns a greeting."""
    return "hello"


def fail_lookup() -> str:
    """Fails to look anything up."""
    raise ValueError("lookup failed")


class AdkAgentExecutorTest(unittest.IsolatedAsyncioTestCase):
    async def test_payment_request_asks_for_payment(self):
        dataset = DAPPIER_DATASETS[0]
        tool = AdkMerchantAgent("seller").get_datatset_and_request_payment

        task = await send_message(
            [tool], [call_tool(tool.__name__, product_name=dataset["title"])]
        )

        utils = KyaPayUtils()
        requirements = utils.get_payment_requirements(task)
        self.assertEqual(task.status.state, TaskState.input_required)
        self.assertEqual(utils.get_payment_status(task), PaymentStatus.PAYMENT_REQUIRED)
        self.assertEqual(requirements.accepts[0].token_amount, dataset["price"])

    async def test_payment_delivers_the_dataset_that_was_paid_for(self):
        for dataset in DAPPIER_DATASETS:
            with self.subTest(dataset=dataset["title"]):
                prompt = await deliver_paid_dataset(dataset["id"])

                self.assertIn(dataset["dataUrl"], prompt)

    async def test_successful_run_completes(self):
        task = await send_message(
            [get_greeting], [call_tool("get_greeting"), reply("done")]
        )

        self.assertEqual(task.status.state, TaskState.completed)
        self.assertEqual(task.artifacts[0].parts[0].root.text, "done")

    async def test_tool_error_fails_the_task(self):
        task = await send_message([fail_lookup], [call_tool("fail_lookup")])

        self.assertEqual(task.status.state, TaskState.failed)

    async def test_model_error_fails_the_task(self):
        task = await send_message(
            [], [LlmResponse(error_code="SAFETY", error_message="blocked")]
        )

        self.assertEqual(task.status.state, TaskState.failed)
