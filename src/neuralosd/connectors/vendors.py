"""Declarative vendor endpoint specs (3.11.17).

The SDK is the contract; every vendor is a small endpoint map over the same
HTTP/JSON connector. These maps are deliberately minimal — they name the shapes a
connector needs (path template, method, undo method), NOT a full vendor client.
Add the fields your tenant uses; the runtime never invents a path.

    from neuralosd.connectors.vendors import connector
    c = connector("servicenow", base_url="https://acme.service-now.com",
                  auth_ref="scrt:connectors:servicenow")
    c.read("incident", {"sys_id": "..."})
"""
from typing import Any, Dict, Optional

from .http import HTTPConnector

VENDORS: Dict[str, Dict[str, Any]] = {
    "servicenow": {
        "base": "https://instance.service-now.com",
        "endpoints": {
            "incident": {"method": "GET", "path": "/api/now/table/incident/{sys_id}"},
            "create_incident": {"method": "POST",
                                "path": "/api/now/table/incident",
                                "undo_method": "DELETE"},
            "change_request": {"method": "GET",
                                "path": "/api/now/table/change_request/{sys_id}"},
            "create_change": {"method": "POST",
                               "path": "/api/now/table/change_request",
                               "undo_method": "DELETE"},
        },
    },
    "jira": {
        "base": "https://acme.atlassian.net",
        "endpoints": {
            "issue": {"method": "GET", "path": "/rest/api/3/issue/{key}"},
            "create_issue": {"method": "POST", "path": "/rest/api/3/issue",
                              "undo_method": "DELETE"},
            "comment": {"method": "POST",
                         "path": "/rest/api/3/issue/{key}/comment",
                         "undo_method": "DELETE"},
        },
    },
    "salesforce": {
        "base": "https://acme.my.salesforce.com",
        "endpoints": {
            "record": {"method": "GET", "path": "/services/data/v60.0/sobjects/{sobject}/{id}"},
            "create_record": {"method": "POST",
                               "path": "/services/data/v60.0/sobjects/{sobject}",
                               "undo_method": "DELETE"},
        },
    },
    "okta": {
        "base": "https://acme.okta.com",
        "endpoints": {
            "user": {"method": "GET", "path": "/api/v1/users/{id}"},
            "create_user": {"method": "POST", "path": "/api/v1/users",
                             "undo_method": "DELETE"},
            "add_group": {"method": "PUT",
                            "path": "/api/v1/groups/{group_id}/users/{id}",
                            "undo_method": "DELETE"},
        },
    },
    "slack": {
        "base": "https://slack.com",
        "endpoints": {
            "post_message": {"method": "POST",
                               "path": "/api/chat.postMessage"},
        },
    },
    "s3": {
        "base": "https://s3.amazonaws.com",
        "endpoints": {
            "object": {"method": "GET", "path": "/{bucket}/{key}"},
            "put_object": {"method": "PUT", "path": "/{bucket}/{key}",
                            "undo_method": "DELETE"},
        },
    },
}


def spec(vendor: str) -> Dict[str, Any]:
    if vendor not in VENDORS:
        raise ValueError(f"unknown vendor {vendor!r} — known: "
                         f"{', '.join(sorted(VENDORS))}")
    return VENDORS[vendor]


def connector(vendor: str, base_url: Optional[str] = None,
               auth_ref: Optional[str] = None,
               token: Optional[str] = None) -> HTTPConnector:
    data = spec(vendor)
    return HTTPConnector(vendor, base_url or data["base"],
                          data["endpoints"], auth_ref=auth_ref,
                          token=token)
