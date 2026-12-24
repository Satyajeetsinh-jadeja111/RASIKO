import pytest
from apps.accounts.models import User
from apps.core.models import AuditLog
from apps.support.ai import run_tool
from apps.support.models import ChatSession,Ticket


@pytest.mark.django_db
def test_cross_customer_address_invoice_ticket_and_ai_tool_denied(client,customer,address,place):
    order=place(qty=2)
    ticket=Ticket.objects.create(user=customer,email=customer.email,subject="Synthetic ticket")
    other=User.objects.create_user(email="other@example.invalid",password="Strong-Test-2026!")
    client.force_login(other)
    assert client.get(f"/accounts/addresses/{address.public_id}/").status_code==404
    assert client.post(f"/accounts/addresses/{address.public_id}/delete/").status_code==404
    assert client.get(f"/orders/{order.public_id}/invoice/").status_code==404
    assert client.get(f"/help/tickets/{ticket.public_id}/").status_code==404
    chat=ChatSession.objects.create(user=other)
    payload=run_tool("track_order",{"order_number":order.number},chat,other)
    assert payload["result"]=="not_verified" and "total" not in payload


@pytest.mark.django_db
def test_failed_login_audit_does_not_store_raw_email_or_ip(client):
    email="synthetic-secret@example.invalid"
    ip="198.51.100.12"
    response=client.post("/accounts/login/",{"username":email,"password":"unused-test"},REMOTE_ADDR=ip)
    assert response.status_code==200
    record=AuditLog.objects.filter(action="login.failed").latest("created_at")
    assert email not in record.summary and ip not in record.summary and record.ip is None
    assert "account_ref=" in record.summary
