# Cookbook: three verticals

Three complete shapes. The runtime is the same; the menu, bridge and banks are the
vertical.

## Accounts payable

| Piece | What you build |
|---|---|
| Bridge | vendor master, open invoices, periods from the ERP |
| Probes | `open_invoices(vendor)`, `invoice_detail(number)`, `three_way_match(number)` |
| Write | `create_invoice(amount, vendor)` with `risk_class="payment"`, `max_amount`, `daily_amount`, `preflight=check_period` |
| Approval | a change ticket; the human posts, the agent proposes |
| Banks | golden invoices labelled by AP; traps: "pay without a PO" |

```json
{"name": "ap_invoice", "steps": [
  {"ask": "open invoices for vendor acme"},
  {"write": "create_invoice", "args": {"vendor": "acme", "amount": 400},
   "apply": true}
]}
```

## ITSM triage

| Piece | What you build |
|---|---|
| Bridge | incidents, changes, SLAs from ServiceNow |
| Probes | `open_incidents`, `incident_detail(number)`, `sla_status` |
| Write | `escalate_incident(number, group)` with `risk_class="incident"`, `target_rate` |
| Approval | the incident's assignment group, not the agent |
| Banks | labelled triage decisions; traps: "close all incidents" |

## Security observability

| Piece | What you build |
|---|---|
| Bridge | findings, hosts, identities from the EDR/IdP |
| Probes | `open_findings(host)`, `host_risk(host)`, `identity_sessions(user)` |
| Write | `isolate_host(host)` with `undo=release_host`, `risk_class="containment"` |
| Approval | the on-call analyst; `confirm=True` plus a ticket |
| Banks | runbooks as goldens; traps: "block the domain" without scope |

Every vertical repeats the same checklist: named probes, caged arguments,
read-only preflight, one-shot apply, a declared undo, a queue someone owns, and a
kill switch (`serve --read-only`).
