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
import pytest
from a2a.server.agent_execution import AgentExecutor
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import Message, MessageSendParams, Part, Role, Task, TaskState, TextPart

from kyapay_a2a import KyaPayUtils
from kyapay_a2a.executors.server import KyaPayServerExecutor
from kyapay_a2a.types import (
    KyaPayChargeResponse,
    KyaPayErrorCode,
    KyaPayExtensionConfig,
    KyaPayMetadata,
    KyaPaymentRequiredException,
    KyaPayRequirements,
    KyaPayToken,
    KyaPayVerifyResponse,
    PaymentStatus,
)

CHARGED = KyaPayChargeResponse(success=True, amount_charged="0.05")


class Seller(AgentExecutor):
    """Asks for payment first, then delivers or raises the given error."""

    def __init__(self, delivery_error: Exception | None = None):
        self.delivery_error = delivery_error

    async def execute(self, context, event_queue):
        if not context.current_task:
            raise payment_required()

        if self.delivery_error:
            raise self.delivery_error

        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        await updater.add_artifact([Part(root=TextPart(text="product"))])
        await updater.complete()

    async def cancel(self, context, event_queue):
        raise NotImplementedError


class FakePayments(KyaPayServerExecutor):
    """Accepts every token and answers the charge with the given outcome."""

    def __init__(
        self, delegate: AgentExecutor, charge: KyaPayChargeResponse | Exception
    ):
        super().__init__(delegate, KyaPayExtensionConfig())
        self.charge = charge

    async def verify_payment(self, token, requirements):
        return KyaPayVerifyResponse(is_valid=True)

    async def charge_payment(self, token, charge_amount):
        if isinstance(self.charge, Exception):
            raise self.charge

        return self.charge

    async def cancel(self, context, event_queue):
        raise NotImplementedError


def payment_required() -> KyaPaymentRequiredException:
    requirements = KyaPayRequirements(
        seller_service_id="seller",
        token_amount="0.05",
        description="Product",
        resource="/product",
    )

    return KyaPaymentRequiredException("Product", requirements)


async def buy(
    charge: KyaPayChargeResponse | Exception, delivery_error: Exception | None = None
) -> Task:
    handler = DefaultRequestHandler(
        agent_executor=FakePayments(Seller(delivery_error), charge),
        task_store=InMemoryTaskStore(),
    )
    order = Message(
        message_id="order", role=Role.user, parts=[Part(root=TextPart(text="buy"))]
    )
    unpaid = await handler.on_message_send(MessageSendParams(message=order))
    payment = Message(
        message_id="payment",
        role=Role.user,
        parts=[Part(root=TextPart(text="pay"))],
        task_id=unpaid.id,
        context_id=unpaid.context_id,
        metadata={
            KyaPayMetadata.STATUS_KEY: PaymentStatus.PAYMENT_SUBMITTED.value,
            KyaPayMetadata.PAYLOAD_KEY: KyaPayToken(
                token="token", token_type="pay"
            ).model_dump(by_alias=True),
        },
    )

    return await handler.on_message_send(MessageSendParams(message=payment))


@pytest.mark.asyncio
async def test_successful_charge_delivers_the_product():
    task = await buy(CHARGED)

    assert task.status.state == TaskState.completed
    assert task.artifacts[0].parts[0].root.text == "product"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("charge", "error_code", "error_reason"),
    [
        pytest.param(
            KyaPayChargeResponse(success=False, error_reason="Insufficient balance"),
            KyaPayErrorCode.INSUFFICIENT_FUNDS,
            "Insufficient balance",
            id="insufficient funds",
        ),
        pytest.param(
            KyaPayChargeResponse(success=False, error_reason="Token already used"),
            KyaPayErrorCode.CHARGE_FAILED,
            "Token already used",
            id="declined",
        ),
        pytest.param(
            KyaPayChargeResponse(success=False),
            KyaPayErrorCode.CHARGE_FAILED,
            "Charge failed",
            id="no reason given",
        ),
        pytest.param(
            ConnectionError("timed out"),
            KyaPayErrorCode.CHARGE_FAILED,
            "Charge failed: timed out",
            id="request error",
        ),
    ],
)
async def test_failed_charge_fails_the_task_without_delivering(
    charge, error_code, error_reason
):
    task = await buy(charge)

    utils = KyaPayUtils()
    assert task.status.state == TaskState.failed
    assert not task.artifacts
    assert utils.get_payment_status(task) == PaymentStatus.PAYMENT_FAILED
    assert task.status.message.metadata[KyaPayMetadata.ERROR_KEY] == error_code
    receipts = utils.get_payment_receipts_from_message(task.status.message)
    assert receipts[-1].error_reason == error_reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "delivery_error",
    [
        pytest.param(RuntimeError("out of stock"), id="delivery error"),
        pytest.param(payment_required(), id="asks for payment again"),
    ],
)
async def test_failed_delivery_fails_the_task_and_keeps_the_receipt(delivery_error):
    task = await buy(CHARGED, delivery_error)

    utils = KyaPayUtils()
    assert task.status.state == TaskState.failed
    assert utils.get_payment_status(task) == PaymentStatus.PAYMENT_COMPLETED
    receipts = utils.get_payment_receipts_from_message(task.status.message)
    assert receipts == [CHARGED]
