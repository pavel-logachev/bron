"""Доступ к заявкам MCP без новых колонок в базе."""

import hmac
import secrets
from datetime import date, time
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from bron.agents.tools import ToolContext, local_iso
from bron.core.booking import Booking, BookingError, BookingStatus, _booking_lock, cancel_hold
from bron.core.models import Client, Service, Tenant
from bron.core.timeutil import from_db, to_db
from bron.core.waitlist import WaitlistEntry, WaitlistStatus, join_waitlist
from bron.mcp.validation import ToolError


class WaitlistTools:
    def __init__(self, server_secret: str) -> None:
        self._server_secret = server_secret

    def _secret(self, tenant: Tenant) -> bytes:
        secret = self._server_secret or tenant.owner_secret
        if not secret:
            raise ToolError(
                "waitlist_unavailable", "Доступ к очереди не настроен. Обратитесь к владельцу бизнеса."
            )
        return secret.encode()

    def _key(self, tenant: Tenant, entry: WaitlistEntry) -> str:
        payload = f"bron:mcp:waitlist:v1:{tenant.id}:{entry.id}:{entry.created_at.isoformat()}"
        return hmac.digest(self._secret(tenant), payload.encode(), "sha256").hex()

    def check_configuration(self, tenant: Tenant) -> None:
        self._secret(tenant)

    def join(
        self,
        s: Session,
        tenant: Tenant,
        service: Service,
        client: Client,
        ctx: ToolContext,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        try:
            entry = join_waitlist(
                s,
                tenant,
                service,
                client,
                date.fromisoformat(args["date"]),
                ctx.now(),
                time_from=time.fromisoformat(args["time_from"]) if "time_from" in args else None,
                time_to=time.fromisoformat(args["time_to"]) if "time_to" in args else None,
                conversation_id=ctx.conversation_id,
                require_new=True,
                commit=False,
            )
        except BookingError as e:
            raise ToolError(e.code, e.message) from e
        return {**self._view(s, tenant, entry, ctx), "waitlist_key": self._key(tenant, entry)}

    def replay_key(self, s: Session, tenant: Tenant, waitlist_id: int) -> str:
        entry = s.get(WaitlistEntry, waitlist_id)
        if entry is None or entry.tenant_id != tenant.id:
            raise ToolError("waitlist_access_denied", "Заявка не найдена.")
        return self._key(tenant, entry)

    def _authorized(self, s: Session, tenant: Tenant, args: dict[str, Any]) -> WaitlistEntry:
        entry = s.get(WaitlistEntry, args["waitlist_id"])
        if (
            entry is None
            or entry.tenant_id != tenant.id
            or not secrets.compare_digest(
                self._key(tenant, entry).encode(), args["waitlist_key"].encode("utf-8", "replace")
            )
        ):
            raise ToolError(
                "waitlist_access_denied",
                "Заявка не найдена или неверный ключ. Используйте пару waitlist_id и waitlist_key из join_waitlist.",
            )
        return entry

    @staticmethod
    def _linked_booking(s: Session, entry: WaitlistEntry) -> Booking | None:
        booking = s.get(Booking, entry.offered_booking_id) if entry.offered_booking_id else None
        if booking and (booking.tenant_id, booking.client_id, booking.service_id) == (
            entry.tenant_id,
            entry.client_id,
            entry.service_id,
        ):
            return booking
        return None

    def _view(self, s: Session, tenant: Tenant, entry: WaitlistEntry, ctx: ToolContext) -> dict[str, Any]:
        now = ctx.now()
        service = s.get(Service, entry.service_id)
        status = entry.status
        booking = self._linked_booking(s, entry)
        if status is WaitlistStatus.WAITING and entry.date < now.astimezone(ZoneInfo(tenant.timezone)).date():
            status = WaitlistStatus.EXPIRED
        if status is WaitlistStatus.OFFERED and (
            not booking
            or booking.status is not BookingStatus.HOLD
            or not booking.hold_expires_at
            or booking.hold_expires_at <= to_db(now)
        ):
            status = WaitlistStatus.EXPIRED
        out = {
            "ok": True,
            "waitlist_id": entry.id,
            "status": status.value,
            "service": service.name,
            "date": entry.date.isoformat(),
        }
        if booking and status in (WaitlistStatus.OFFERED, WaitlistStatus.BOOKED):
            out.update(booking_id=booking.id, access_key=booking.access_key)
            if status is WaitlistStatus.OFFERED:
                out.update(
                    start=local_iso(from_db(booking.start_at), tenant.timezone),
                    offered_until=from_db(booking.hold_expires_at)
                    .astimezone(ZoneInfo(tenant.timezone))
                    .isoformat(timespec="seconds"),
                    next="Подтвердите окно с человеком и вызовите get_payment_link до конца удержания.",
                )
        return out

    async def status(self, ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        with _booking_lock, ctx.factory() as s:
            tenant = s.get(Tenant, ctx.tenant_id)
            return self._view(s, tenant, self._authorized(s, tenant, args), ctx)

    async def cancel(self, ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        with _booking_lock, ctx.factory() as s:
            tenant = s.get(Tenant, ctx.tenant_id)
            entry = self._authorized(s, tenant, args)
            if entry.status is WaitlistStatus.CANCELLED:
                return self._view(s, tenant, entry, ctx)
            booking = self._linked_booking(s, entry)
            if entry.status not in (WaitlistStatus.WAITING, WaitlistStatus.OFFERED) or (
                entry.status is WaitlistStatus.OFFERED
                and (not booking or booking.status is not BookingStatus.HOLD)
            ):
                raise ToolError(
                    "waitlist_not_cancellable",
                    "Заявку уже нельзя отменить. Для оплаченной брони используйте cancel_booking.",
                )
            entry.status = WaitlistStatus.CANCELLED
            if entry.offered_booking_id and booking:
                # Отмена заявки, освобождение окна и предложение следующему фиксируются вместе.
                cancel_hold(s, booking, ctx.now(), unpaid_only=True, commit=False)
            s.commit()
            return self._view(s, tenant, entry, ctx)
