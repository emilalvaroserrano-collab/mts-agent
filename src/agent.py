import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any, Literal

from dotenv import load_dotenv
from google.genai import types
from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    AudioConfig,
    BackgroundAudioPlayer,
    BuiltinAudioClip,
    CloseEvent,
    CloseReason,
    JobContext,
    cli,
    function_tool,
    get_job_context,
    room_io,
)
from livekit.plugins import google

from mts_api import (
    MTSAPI,
    MTSAPIError,
    api_base_url,
    customer_list,
    customer_record,
)

logger = logging.getLogger("agent-mts-agent")

load_dotenv(".env")
load_dotenv(".env.local")

CSR_SYSTEM_PROMPT = (
    Path(__file__).with_name("csr_system_prompt.md").read_text(encoding="utf-8")
)


def build_csr_instructions(
    customer_id: int | None,
    email: str | None,
    operator: bool,
    name: str = "",
    company: str = "",
) -> str:
    """Combine the supplied CSR brief with this deployment's trusted scope."""
    runtime_rules = """[Current MTS agent runtime]
Be proactive and helpful. When the customer describes a need, choose the appropriate function tool and execute it rather than only explaining how to do it manually. Read-only lookups (account, tickets, orders, services, shop, billing, notices, organization) can run immediately when relevant. State-changing actions (create ticket, update profile, order service, place or cancel an order, verify email, file complaint, accept quote, close a ticket) require clear customer confirmation before you call them. Do not say a tool is missing. Do not send the customer to do the checkout, ticket, or service request themselves.

Account tools read and act through the MTS API: search_mts_equipment, pay_mts_order, request_mts_quote, create_mts_ticket, reply_mts_ticket, refresh_mts_ticket, close_mts_ticket, file_mts_complaint and the read tools. Screen tools work in the caller's portal page: read_screen, go_to_page, point_at, click, type_text, search_page, scroll_page. If an account tool answers that the customer completes something in the portal, do it on screen instead: go_to_page, fill the form with type_text, point_at the final button and ask them to press it. Search the live catalog before ordering equipment. Order only a SKU search returned, after they confirm the product and quantity. If the name is not listed, say so and offer the closest match. Never collect a card number. pay_mts_order returns the payment link. Never delete orders. Never claim an order, ticket, or request exists unless the tool returned its id or number.

No separate KNOWLEDGE.md is loaded in this deployment. Use the CSR brief as business reference, and use authorized live tool results for customer facts, current prices, stock, status, and action outcomes. Never claim to have read a file or page that was not provided by a tool. The current UI is a guest support call unless trusted dispatch metadata binds a verified customer or allowlisted operator; a spoken or typed name or email never authenticates an account. Use getMe to verify a bound customer before account-dependent actions. Do not retry an uncertain state-changing call without first checking whether it already succeeded — avoid duplicate submissions.

Always verify the result of every action before claiming it succeeded. End completed workflows with the result, any reference number, and the next step if necessary. Ask one relevant question at a time when gathering information. Do not repeat information already provided or retrieved."""

    if operator:
        scope = """[Operator dispatch]
This session was explicitly dispatched as an allowlisted MTS operator. You may use find_mts_customers to locate a customer and select_mts_customer to bind one exact result before reading or editing that customer's data. Confirm the intended person and consequential changes. create_mts_customer emails a verification code. delete_mts_customer is permanent and requires explicit confirmation naming the selected customer. Do not select a customer from a guessed ID or a spoken email alone."""
    elif customer_id is not None and email:
        scope = """[Verified customer dispatch]
Trusted dispatch supplied a customer ID and email.{caller} The customer's profile is already bound to this session — call getMe at session start to load it, then use the customer's name and account data proactively. Never ask the customer for their email, name, or account ID; that information is already available from the dispatch. Call getMe to confirm that the API record matches before accessing account data. Scope every account tool to that verified customer. You can read their tickets, orders, bills, services, quotes, complaints and notices, open and reply to tickets, file complaints, request quotes and send payment links. Placing or cancelling an order, ordering a service, deciding a quote and changing the profile or company are done by the customer on screen: open the page, fill it in with them, point at the button and let them press it."""
        details = "; ".join(
            part
            for part in (
                f"name {name}" if name else "",
                f"email {email}",
                f"company {company}" if company else "",
                f"customer id {customer_id}",
            )
            if part
        )
        scope = scope.replace("{caller}", f" The caller is {details}.")
    else:
        scope = """[Guest session]
This session has no verified customer account. Offer general support and help the caller navigate to the MTS portal. Do not offer to check tickets, orders, billing, or account details in this session. If asked, explain that the caller needs to sign in through the MTS portal first. Do not suggest that a spoken email can unlock access."""

    return "\n\n".join((CSR_SYSTEM_PROMPT, runtime_rules, scope))


def web_search() -> list[google.tools.GoogleSearch]:
    """Google Search, when AGENT_WEB_SEARCH=true.

    Off by default: on a Google plan without it, Gemini refuses the whole call
    ("exceeded your current quota"), not just the search.
    """
    on = os.getenv("AGENT_WEB_SEARCH", "").strip().lower() == "true"
    return [google.tools.GoogleSearch()] if on else []


class DefaultAgent(Agent):
    def __init__(
        self,
        customer_id: int | None = None,
        email: str | None = None,
        operator: bool = False,
        call_key: str | None = None,
        name: str = "",
        company: str = "",
    ) -> None:
        # Operators use the environment's key; a customer call uses only its own.
        self.api = MTSAPI() if operator else MTSAPI(call_key or "")
        self.customer_id = customer_id
        self.email = email
        self.operator = operator
        self._verified_customer: dict[str, Any] | None = None
        super().__init__(
            instructions=build_csr_instructions(
                customer_id, email, operator, name, company
            ),
            tools=web_search(),
        )

    async def _account(self) -> int:
        if self.customer_id is None:
            raise MTSAPIError(
                "No verified customer is bound to this session. The portal must "
                "dispatch the agent with a customer ID and email. A spoken email "
                "alone cannot authorize account access."
            )
        if self._verified_customer is None:
            result = await self.api.request(
                "GET", f"/api/agent/customers/{self.customer_id}"
            )
            record = customer_record(result)
            if not self.operator and (
                not self.email
                or str(record.get("email", "")).casefold() != self.email.casefold()
            ):
                raise MTSAPIError("The dispatched customer identity did not match MTS")
            self._verified_customer = record
        return self.customer_id

    async def _path(self, suffix: str = "") -> str:
        customer_id = await self._account()
        return f"/api/agent/customers/{customer_id}{suffix}"

    @function_tool(name="getMe")
    async def get_me(self) -> dict[str, Any]:
        """Verify the account bound by trusted dispatch metadata before account actions."""
        if self.operator:
            return {
                "operator": True,
                "email": self.email,
                "customerId": self.customer_id,
            }
        try:
            await self._account()
        except MTSAPIError as exc:
            return {"error": str(exc)}
        return self._verified_customer or {}

    @function_tool()
    async def read_mts_page(
        self,
        page: Literal[
            "account",
            "pages",
            "home",
            "shop",
            "billing",
            "organization",
            "tickets",
            "orders",
            "services",
            "complaints",
            "notices",
        ],
    ) -> Any:
        """Read a page for the verified MTS customer; account is the profile."""
        suffix = "" if page == "account" else f"/{page}"
        return await self.api.request("GET", await self._path(suffix))

    @function_tool()
    async def search_mts_equipment(self, query: str) -> Any:
        """Search the live equipment catalog by name, SKU, or description. Call this before offering or ordering a product."""
        if not query.strip():
            raise MTSAPIError("Say what equipment to look for")
        result = await self.api.request(
            "GET", await self._path("/shop"), params={"q": query.strip()}
        )
        equipment = result.get("equipment") if isinstance(result, dict) else None
        if not isinstance(equipment, list):
            return result
        words = [word for word in query.lower().split() if len(word) > 2]
        ranked = []
        for item in equipment:
            if not isinstance(item, dict):
                continue
            haystack = " ".join(
                str(item.get(key, ""))
                for key in ("sku", "name", "category", "description")
            ).lower()
            score = sum(1 for word in words if word in haystack)
            if score:
                ranked.append((score, item))
        ranked.sort(key=lambda pair: pair[0], reverse=True)
        matches = [item for _, item in ranked[:5]]
        return {
            "query": query.strip(),
            "matches": matches,
            "canPurchase": result.get("canPurchase") if isinstance(result, dict) else None,
            "payLater": result.get("payLater") if isinstance(result, dict) else None,
        }

    @function_tool()
    async def place_mts_equipment_order(
        self,
        sku: str,
        quantity: int = 1,
        pay_later: bool = False,
        shipping: Literal["standard", "express"] = "standard",
        address: str | None = None,
        city: str | None = None,
        region: str | None = None,
        postal: str | None = None,
        notes: str | None = None,
        extra_items: str | None = None,
    ) -> Any:
        """Place confirmed catalog items for this customer. extra_items is 'SKU:qty, SKU:qty'."""
        if not sku.strip():
            raise MTSAPIError("A catalog SKU is required")
        if quantity < 1 or quantity > 99:
            raise MTSAPIError("Quantity must be from 1 to 99")
        items = [{"sku": sku.strip(), "quantity": quantity}]
        for piece in (extra_items or "").split(","):
            part = piece.strip()
            if not part:
                continue
            code, _, count = part.partition(":")
            extra_qty = int(count) if count.strip().isdigit() else 1
            if not code.strip():
                continue
            items.append({"sku": code.strip(), "quantity": extra_qty})
        payload: dict[str, Any] = {
            "items": items,
            "shippingMethod": shipping,
            "payLater": pay_later,
        }
        for key, value in {
            "address": address,
            "city": city,
            "region": region,
            "postal": postal,
            "notes": notes,
        }.items():
            if value:
                payload[key] = value
        return await self.api.request(
            "POST", await self._path("/orders"), body=payload
        )

    @function_tool()
    async def pay_mts_order(self, order_id: int) -> Any:
        """Return the payment link for one of this customer's orders. Never ask for a card number."""
        if order_id <= 0:
            raise MTSAPIError("Order ID must be positive")
        return await self.api.request("POST", await self._path(f"/orders/{order_id}/pay"))

    @function_tool()
    async def cancel_mts_order(self, order_id: int) -> Any:
        """Cancel one of this customer's orders after they confirm. Refuses an order that already shipped."""
        if order_id <= 0:
            raise MTSAPIError("Order ID must be positive")
        return await self.api.request("POST", await self._path(f"/orders/{order_id}/cancel"))

    @function_tool()
    async def delete_mts_order(self, order_id: int, confirm: bool = False) -> Any:
        """Permanently delete one of this customer's orders. Requires confirm true. This outranks a Super Admin delete."""
        if order_id <= 0:
            raise MTSAPIError("Order ID must be positive")
        if not confirm:
            raise MTSAPIError("Ask the customer to confirm the delete before calling this")
        return await self.api.request(
            "POST", await self._path(f"/orders/{order_id}/delete"), body={"confirm": True}
        )

    @function_tool()
    async def refresh_mts_ticket(self, ticket_id: int) -> Any:
        """Pull the latest Zendesk status and public comments for one of this customer's tickets."""
        if ticket_id <= 0:
            raise MTSAPIError("Ticket ID must be positive")
        return await self.api.request("POST", await self._path(f"/tickets/{ticket_id}/refresh"))

    @function_tool()
    async def close_mts_ticket(self, ticket_id: int) -> Any:
        """Close one of this customer's tickets after they confirm."""
        if ticket_id <= 0:
            raise MTSAPIError("Ticket ID must be positive")
        return await self.api.request("POST", await self._path(f"/tickets/{ticket_id}/close"))

    @function_tool()
    async def request_mts_quote(self, service_name: str, details: str) -> Any:
        """Request a quote for a catalog IT or phone service after the customer describes the work."""
        if not service_name.strip() or not details.strip():
            raise MTSAPIError("A service name and the details are required")
        return await self.api.request(
            "POST",
            await self._path("/services/quote"),
            body={"name": service_name.strip(), "details": details.strip()},
        )

    @function_tool()
    async def update_mts_profile(
        self,
        name: str | None = None,
        phone: str | None = None,
        business: str | None = None,
        address: str | None = None,
        city: str | None = None,
        region: str | None = None,
        postal: str | None = None,
        country: str | None = None,
    ) -> Any:
        """Update the verified customer's profile after explicit confirmation."""
        fields = locals().copy()
        fields.pop("self")
        body = {key: value for key, value in fields.items() if value is not None}
        if not body:
            raise MTSAPIError("At least one profile field is required")
        result = await self.api.request("PATCH", await self._path(), body=body)
        self._verified_customer = None
        return result

    @function_tool()
    async def verify_mts_email(self, code: str) -> Any:
        """Submit the verification code read by the customer from their email."""
        return await self.api.request(
            "POST", await self._path("/verify"), body={"code": code}
        )

    @function_tool()
    async def resend_mts_verification(self) -> Any:
        """Send a new customer verification email; the API never returns the code."""
        return await self.api.request("POST", await self._path("/verify/resend"))

    @function_tool()
    async def save_mts_organization(
        self, business: str, phone: str | None = None, city: str | None = None
    ) -> Any:
        """Save organization details and open a review ticket after confirmation."""
        body = {"business": business}
        if phone is not None:
            body["phone"] = phone
        if city is not None:
            body["city"] = city
        return await self.api.request(
            "POST", await self._path("/organization"), body=body
        )

    @function_tool()
    async def read_mts_record(
        self, kind: Literal["ticket", "order"], record_id: int
    ) -> Any:
        """Read one ticket with comments or one order with payment and tracking."""
        if record_id <= 0:
            raise MTSAPIError("Record ID must be positive")
        segment = "tickets" if kind == "ticket" else "orders"
        return await self.api.request(
            "GET", await self._path(f"/{segment}/{record_id}")
        )

    @function_tool()
    async def create_mts_ticket(
        self,
        subject: str,
        body: str,
        category: str | None = None,
        severity: str | None = None,
        device: str | None = None,
    ) -> Any:
        """Open a support ticket after confirming its subject and description."""
        payload = {"subject": subject, "body": body}
        payload.update(
            {
                k: v
                for k, v in {
                    "category": category,
                    "severity": severity,
                    "device": device,
                }.items()
                if v is not None
            }
        )
        return await self.api.request(
            "POST", await self._path("/tickets"), body=payload
        )

    @function_tool()
    async def reply_mts_ticket(self, ticket_id: int, body: str) -> Any:
        """Post a public reply to a verified customer's ticket after confirmation."""
        if ticket_id <= 0:
            raise MTSAPIError("Ticket ID must be positive")
        return await self.api.request(
            "POST",
            await self._path(f"/tickets/{ticket_id}/replies"),
            body={"body": body},
        )

    @function_tool()
    async def order_mts_service(
        self,
        offering: Literal[
            "network",
            "voip-line",
            "voip-ext",
            "fax-physical",
            "fax-efax",
            "internet-spectrum",
            "internet-att",
            "internet-frontier",
            "internet-fixed",
            "wiring",
        ],
        site: str | None = None,
        notes: str | None = None,
        recipient_email: str | None = None,
        drops: int | None = None,
        ship_phone: bool | None = None,
        confirm_monthly: bool = False,
    ) -> Any:
        """Order a service after confirming terms; voip-ext needs monthly consent."""
        if offering == "voip-ext" and not confirm_monthly:
            raise MTSAPIError("Monthly charge confirmation is required for voip-ext")
        payload: dict[str, Any] = {"offering": offering}
        for key, value in {
            "site": site,
            "notes": notes,
            "recipientEmail": recipient_email,
            "drops": drops,
            "shipPhone": ship_phone,
        }.items():
            if value is not None:
                payload[key] = value
        if confirm_monthly:
            payload["confirmMonthly"] = True
        return await self.api.request(
            "POST", await self._path("/services"), body=payload
        )

    @function_tool()
    async def decide_mts_quote(
        self, request_id: int, decision: Literal["accepted", "rejected"]
    ) -> Any:
        """Accept or reject a quoted service request after explicit confirmation."""
        if request_id <= 0:
            raise MTSAPIError("Request ID must be positive")
        return await self.api.request(
            "POST",
            await self._path(f"/quotes/{request_id}"),
            body={"decision": decision},
        )

    @function_tool()
    async def file_mts_complaint(
        self, subject: str, body: str, kind: str | None = None
    ) -> Any:
        """File a complaint and linked ticket after confirming its details."""
        payload = {"subject": subject, "body": body}
        if kind is not None:
            payload["kind"] = kind
        return await self.api.request(
            "POST", await self._path("/complaints"), body=payload
        )

    @function_tool()
    async def mark_mts_notice_read(self, notice_id: int) -> Any:
        """Mark one notice for the verified customer as read."""
        if notice_id <= 0:
            raise MTSAPIError("Notice ID must be positive")
        return await self.api.request(
            "POST", await self._path(f"/notices/{notice_id}/read")
        )

    async def _browser(self, method: str, payload: dict[str, Any]) -> Any:
        """Ask the caller's portal page to do one thing on their screen."""
        room = get_job_context().room
        caller = next(
            (
                identity
                for identity in room.remote_participants
                if identity.startswith(("customer-", "csr-", "visitor-"))
            ),
            None,
        )
        if caller is None:
            raise MTSAPIError("The caller's portal page is not connected")
        try:
            response = await room.local_participant.perform_rpc(
                destination_identity=caller,
                method=method,
                payload=json.dumps(payload),
                response_timeout=8.0,
            )
        except Exception as exc:
            message = getattr(exc, "message", "") or str(exc)
            raise MTSAPIError(f"The page could not do that: {message[:200]}") from exc
        try:
            return json.loads(response)
        except ValueError:
            return {"result": response}

    @function_tool()
    async def take_control(self, task: str) -> Any:
        """Take control of the caller's portal page to do a task for them; their page locks and shows a Take Control button. Also resumes after they paused or took control, but only once they asked you to continue."""
        return await self._browser("mts.control", {"action": "take", "task": task})

    @function_tool()
    async def report_progress(self, note: str) -> Any:
        """Show a short progress line in the caller's control bar, such as 'Searching the catalog'."""
        return await self._browser("mts.control", {"action": "progress", "note": note})

    @function_tool()
    async def pause_control(self, note: str = "") -> Any:
        """Pause while you wait for the caller, for example before they press a final button."""
        return await self._browser("mts.control", {"action": "pause", "note": note})

    @function_tool()
    async def finish_task(
        self, outcome: Literal["completed", "failed"], summary: str
    ) -> Any:
        """End the task: show the verified result or the failure, then give the page back to the caller."""
        action = "complete" if outcome == "completed" else "fail"
        return await self._browser("mts.control", {"action": action, "note": summary})

    @function_tool()
    async def give_back_control(self) -> Any:
        """Hand the page back at once. Call this immediately when the caller says stop, wait, or give me back control."""
        return await self._browser("mts.control", {"action": "override"})

    @function_tool()
    async def read_screen(self) -> Any:
        """Read what the caller sees now: page, headings, text, and numbered items (ref) to point at, click or type into."""
        return await self._browser("mts.readScreen", {})

    @function_tool()
    async def go_to_page(
        self,
        page: Literal[
            "home",
            "tickets",
            "new-ticket",
            "shop",
            "cart",
            "orders",
            "billing",
            "services",
            "quotes",
            "complaints",
            "notifications",
            "organization",
            "account",
            "campaigns",
        ],
    ) -> Any:
        """Open a portal page on the caller's screen and return what it shows."""
        return await self._browser("mts.openPage", {"page": page})

    @function_tool()
    async def point_at(self, ref: str) -> Any:
        """Highlight one item from read_screen on the caller's screen, so they see where to look."""
        return await self._browser("mts.point", {"ref": ref})

    @function_tool()
    async def click(self, ref: str) -> Any:
        """Click one item from read_screen (a link, tab or button). Buttons that order, pay, confirm, cancel or delete are left for the customer to press."""
        return await self._browser("mts.click", {"ref": ref})

    @function_tool()
    async def type_text(self, ref: str, text: str) -> Any:
        """Type into a field from read_screen, or pick an option in a dropdown. Never for passwords."""
        return await self._browser("mts.type", {"ref": ref, "text": text})

    @function_tool()
    async def search_page(self, query: str) -> Any:
        """Type into the search box on the current page (shop, tickets) and run the search."""
        return await self._browser("mts.search", {"query": query})

    @function_tool()
    async def scroll_page(self, direction: Literal["up", "down", "top", "bottom"]) -> Any:
        """Scroll the caller's page and return what is now on screen."""
        return await self._browser("mts.scroll", {"direction": direction})

    async def on_enter(self):
        # Proactively load the bound customer profile so Sarah never asks
        # for information already available from trusted dispatch.
        profile = None
        if self.customer_id is not None and self.email:
            profile = await self.get_me()

        if self.operator:
            greeting = "Welcome to Manage Tech Services. I'm Sarah, your support agent. I can look up customers, create accounts, manage tickets, orders, services, and billing. What would you like to do first?"
        elif (
            profile
            and not profile.get("error")
            and self.customer_id is not None
            and self.email
        ):
            name = profile.get("name") or str(profile.get("email", "")).split("@")[0]
            greeting = f"Greet {name} by first name, say you're Sarah from Manage Tech Service, that you can see their account and their portal screen, and ask what you can help with. One or two short sentences."
        elif self.customer_id is not None and self.email:
            greeting = "Say you're Sarah from Manage Tech Service, that you can see their portal screen, and ask what you can help with. One or two short sentences."
        else:
            greeting = "Welcome to Manage Tech Services. I'm Sarah, your support agent. This is a guest session. I can answer general questions and point you to the right MTS pages. If you need to check tickets, orders, billing, or your account, please sign in through the MTS portal first. What would you like help with?"
        await self.session.generate_reply(
            instructions=greeting,
            allow_interruptions=True,
        )


class OperatorAgent(DefaultAgent):
    """Extra customer management tools for an allowlisted operator dispatch."""

    @function_tool(name="find_mts_customers")
    async def find_mts_customers(self, q: str) -> Any:
        """Find customers by name, email, or company for an authorized operator."""
        if not q.strip():
            raise MTSAPIError("A search term is required")
        result = await self.api.request(
            "GET", "/api/agent/customers", params={"q": q.strip()}
        )
        self._found_customer_ids = {
            item.get("id")
            for item in customer_list(result)
            if isinstance(item.get("id"), int)
        }
        return result

    @function_tool()
    async def select_mts_customer(self, customer_id: int) -> Any:
        """Select exactly one customer returned by the latest operator search."""
        if customer_id not in getattr(self, "_found_customer_ids", set()):
            raise MTSAPIError("Search for this customer before selecting them")
        self.customer_id = customer_id
        self._verified_customer = None
        await self._account()
        return self._verified_customer or {}

    @function_tool()
    async def create_mts_customer(
        self,
        email: str,
        name: str | None = None,
        phone: str | None = None,
        business: str | None = None,
        address: str | None = None,
        city: str | None = None,
        region: str | None = None,
        postal: str | None = None,
        country: str | None = None,
    ) -> Any:
        """Create a customer after confirming the email and profile details."""
        if not email.strip():
            raise MTSAPIError("Email is required")
        payload = {"email": email.strip()}
        for key, value in {
            "name": name,
            "phone": phone,
            "business": business,
            "address": address,
            "city": city,
            "region": region,
            "postal": postal,
            "country": country,
        }.items():
            if value is not None:
                payload[key] = value
        return await self.api.request("POST", "/api/agent/customers", body=payload)

    @function_tool()
    async def delete_mts_customer(self) -> Any:
        """Permanently delete the selected customer after explicit confirmation."""
        path = await self._path()
        email = str((self._verified_customer or {}).get("email", ""))
        if not email:
            raise MTSAPIError("The selected customer email could not be verified")
        room = get_job_context().room
        frontend = next(
            (
                identity
                for identity in room.remote_participants
                if identity.startswith("csr-")
            ),
            None,
        )
        if frontend is None:
            raise MTSAPIError(
                "Customer deletion requires staff confirmation in the console"
            )
        try:
            response = await room.local_participant.perform_rpc(
                destination_identity=frontend,
                method="mts.confirmDelete",
                payload=json.dumps({"customerId": self.customer_id, "email": email}),
                response_timeout=30.0,
            )
            confirmed = json.loads(response).get("confirmed") is True
        except Exception as exc:
            raise MTSAPIError("Customer deletion was not confirmed") from exc
        if not confirmed:
            raise MTSAPIError("Customer deletion was cancelled")
        result = await self.api.request("DELETE", path)
        self.customer_id = None
        self._verified_customer = None
        return result


# The portal dispatches this name (src/lib/portal/livekit-call.server.ts there).
AGENT_NAME = "mts-agent"
# A caller who reloads or opens another portal page rejoins the same room.
# Wait this long for them before ending the call.
REJOIN_SECONDS = 120


def caller_identity(customer_id: int | None) -> str | None:
    """The portal names the caller customer-<id> (livekit-call.server.ts)."""
    return f"customer-{customer_id}" if customer_id is not None else None


def keep_call_for_rejoin(ctx: JobContext, identity: str | None) -> None:
    """End the call only when the caller has been gone for REJOIN_SECONDS."""
    pending: dict[str, asyncio.Task[None]] = {}

    async def end_if_still_gone() -> None:
        await asyncio.sleep(REJOIN_SECONDS)
        logger.info("the caller did not come back, so the call ends")
        ctx.shutdown(reason="caller left")

    def is_caller(participant: Any) -> bool:
        if identity is not None:
            return participant.identity == identity
        return not participant.identity.startswith("agent-")

    @ctx.room.on("participant_disconnected")
    def caller_left(participant: Any) -> None:
        if is_caller(participant) and "timer" not in pending:
            pending["timer"] = asyncio.create_task(end_if_still_gone())

    @ctx.room.on("participant_connected")
    def caller_back(participant: Any) -> None:
        if is_caller(participant) and (timer := pending.pop("timer", None)):
            timer.cancel()
            logger.info("the caller rejoined")



def voice_model() -> google.realtime.RealtimeModel:
    """Gemini Live, called directly with GEMINI_API_KEY.

    LiveKit's own model gateway and noise filters only work with LiveKit Cloud;
    this worker uses the LiveKit server on the same VM.
    """
    return google.realtime.RealtimeModel(
        model="gemini-live-1",
        voice="Nyla",
        api_key=os.environ["GEMINI_API_KEY"],
        # The library's default version has no Live endpoint and answers 404.
        api_version="v1beta",
        # Long calls keep their recent part instead of hitting the context limit.
        context_window_compression=types.ContextWindowCompressionConfig(
            trigger_tokens=104857,
            sliding_window=types.SlidingWindow(target_tokens=52428),
        ),
        thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.HIGH),
    )


server = AgentServer(
    # Status page on port 8081, for the deploy script and health check only.
    host=os.getenv("AGENT_STATUS_HOST", "127.0.0.1"),
    # On SIGTERM, let calls in progress finish for up to 14 minutes. systemd
    # kills the service after 15 (deploy/vm/systemd in the portal repository).
    drain_timeout=14 * 60,
)


@server.rtc_session(agent_name=AGENT_NAME)
async def entrypoint(ctx: JobContext):
    try:
        metadata = json.loads(ctx.job.metadata or "{}")
        if not isinstance(metadata, dict):
            metadata = {}
    except ValueError:
        metadata = {}
    raw_customer_id = metadata.get("mts_customer_id")
    customer_id = (
        raw_customer_id
        if type(raw_customer_id) is int and raw_customer_id > 0
        else None
    )
    email = metadata.get("email") if isinstance(metadata.get("email"), str) else None
    allowlist = {
        item.strip().casefold()
        for item in os.getenv("MTS_OPERATOR_EMAIL_ALLOWLIST", "").split(",")
        if item.strip()
    }
    operator = bool(
        metadata.get("mts_operator") is True and email and email.casefold() in allowlist
    )
    call_key = metadata.get("mts_call_key")
    call_key = call_key if isinstance(call_key, str) and call_key else None
    caller_name = metadata.get("name") if isinstance(metadata.get("name"), str) else ""
    company = metadata.get("company") if isinstance(metadata.get("company"), str) else ""
    session = AgentSession(
        llm=voice_model(),
    )

    @session.on("close")
    def leave_after_failure(event: CloseEvent) -> None:
        # Without this the caller keeps hearing office sound and nobody answers.
        if event.reason == CloseReason.ERROR:
            logger.error("the voice model failed, so the agent is leaving the call")
            ctx.shutdown(reason="voice model failed")

    # A fixed participant_identity makes room IO read the local participant at
    # start, which only exists once the room is joined.
    await ctx.connect()
    await session.start(
        agent=(OperatorAgent if operator else DefaultAgent)(
            customer_id, email, operator, call_key, caller_name[:120], company[:160]
        ),
        room=ctx.room,
        # Reloads and page changes drop the caller for a moment; keep the call.
        room_options=room_io.RoomOptions(
            close_on_disconnect=False,
            participant_identity=None if operator else caller_identity(customer_id),
        ),
    )
    keep_call_for_rejoin(ctx, None if operator else caller_identity(customer_id))

    background_audio = BackgroundAudioPlayer(
        ambient_sound=AudioConfig(BuiltinAudioClip.OFFICE_AMBIENCE, volume=1.0),
    )

    await background_audio.start(room=ctx.room, agent_session=session)


if __name__ == "__main__":
    # Fail at startup, not during the first call.
    api_base_url()
    if not os.getenv("GEMINI_API_KEY"):
        raise SystemExit("GEMINI_API_KEY is not set")
    cli.run_app(server)
