# Connectors

A connector is the narrow waist between a probe and a system. One contract, one
closed registry, and a small set of shipped implementations — so a vertical is a
configuration, not a rewrite.

## The contract

`neuralosd.connectors.Connector` has four methods, and every one takes the
role's **data identity**:

```python
read(action, args, identity=None)
write(action, args, identity=None, idempotency_key=None)
undo(action, args, identity=None)
preflight(action, args, identity=None)
```

The action names and SQL/paths come from the connector's own declaration, never
from a question. Values are bound as parameters.

## SQL

```python
from neuralosd.connectors import SQLConnector

c = SQLConnector(
    "billing", dsn="sqlite:///billing.db",
    reads={"invoice": "select * from invoices where id = :id"},
    writes={"add": "insert into invoices (amount) values (:amount)"},
    undos={"add": "delete from invoices where amount = :amount"})
c.read("invoice", {"id": 7})
```

The built-in driver is SQLite, because it ships with Python. Other databases
inject a DB-API 2.0 `connect` callable.

## HTTP and the vendor maps

Every REST system is the same shape. The vendor maps name paths, methods and undo
methods; they are deliberately **declarations, not full vendor clients**:

```python
from neuralosd.connectors.vendors import connector

snow = connector("servicenow", base_url="https://acme.service-now.com",
                 auth_ref="scrt:connectors:servicenow")
snow.read("incident", {"sys_id": "..."})
snow.write("create_incident", {"short_description": "..."},
           idempotency_key="k1")
```

Shipped maps: `servicenow`, `jira`, `salesforce`, `okta`, `slack`, `s3`.
Add the fields your tenant uses; the runtime never invents a path.

## Registry and sinks

`Registry` is a closed list: register only the connectors an instance enables.
`FileSink` and `WebhookSink` receive the same masked exception row the write
journal stores, so a refusal reaches the team that owns it.
