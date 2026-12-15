"""`neuralosd openapi` — OpenAPI 3.1 + MCP manifest from a menu or instance."""
import json
import os


def run(a):
    from ._common import load_instance
    from ..probe_format import normalize_probe

    menu_path = a.menu
    if os.path.isfile(menu_path) and menu_path.endswith(".json"):
        with open(menu_path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            menu = data.get("menu")
            if menu is None and isinstance(data.get("probes"), list):
                menu = data["probes"]          # canonical nsp/1 document
            if menu is None:
                menu = data
        else:
            menu = data
        if not isinstance(menu, list):
            raise SystemExit(f"error: {menu_path}: expected a menu array, a "
                             "{\"menu\": [...]} wrapper, or an nsp/1 "
                             "{\"probes\": [...]} document")
        title = a.agent or "neuralos-instance"
        # Canonicalise before export: `type: enum`/`values` is the router's
        # internal spelling and is not a legal JSON-Schema type for OpenAPI
        # or MCP clients.
        menu = [normalize_probe(m) for m in menu]
        spec = _openapi_from_menu(menu, title)
    else:
        inst = load_instance(menu_path)
        spec = inst.router.openapi(a.agent)
        menu = [normalize_probe(m) for m in inst.menu]

    print(json.dumps(spec, indent=2, ensure_ascii=False, default=str))

    # MCP manifest next to it
    mcp = {"name": (a.agent or "neuralos-instance"),
           "tools": [{"name": m["name"], "description": m["description"],
                      "inputSchema": m["parameters"]} for m in menu]}
    out = os.path.join(os.path.dirname(os.path.abspath(menu_path)) or ".",
                       "mcp_manifest.json")
    try:
        with open(out, "w", encoding="utf-8") as f:
            json.dump(mcp, f, indent=2, ensure_ascii=False)
        print(f"\n# MCP manifest written to {out}", file=__import__("sys").stderr)
    except OSError:
        pass


def _openapi_from_menu(menu, title):
    paths = {}
    for m in menu:
        props = m.get("parameters", {}).get("properties", {})
        op = {"operationId": m["name"], "summary": m.get("description", ""),
              "requestBody": {"content": {"application/json": {
                  "schema": {"type": "object", "properties": props}}}},
              "responses": {"200": {"description": "envelope"}}}
        if m.get("write"):
            op["summary"] = (op["summary"] + " — write probe: `ask` mints "
                             "a plan; confirm through /ask")
            op["x-neuralos-write"] = True
        paths[f"/probes/{m['name']}"] = {"post": op}
    return {"openapi": "3.1.0",
            "info": {"title": title, "version": "1.0.0"},
            "paths": paths}