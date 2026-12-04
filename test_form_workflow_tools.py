#!/usr/bin/env python3
"""
Local tests for the form and workflow tools (task VND-11).

Calls the real tools through the server's audited tool call, against a stand-in HubSpot that
records every request. Nothing leaves the machine: the HubSpot key is a throwaway value, real
config files are ignored, and every requests call is replaced by the stand-in.

Run:
    ./.venv/bin/python test_form_workflow_tools.py

Prints a PASS/FAIL transcript and exits non-zero on any failure.
"""
import asyncio
import copy
import json
import os
import secrets
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "src"))

_TMP = tempfile.mkdtemp(prefix="form-workflow-test-")
AUDIT_PATH = os.path.join(_TMP, "audit.jsonl")
for k in list(os.environ):
    if k.startswith("HUBSPOT_") or k == "SERVER_URL":
        del os.environ[k]
os.environ.update({"HUBSPOT_API_KEY": "throwaway-" + secrets.token_hex(8), "HUBSPOT_AUDIT_LOG_PATH": AUDIT_PATH})

from hubspot_email_mcp import server  # noqa: E402

server.load_config()

# ---------------------------------------------------------------------------------------
# Stand-in HubSpot
# ---------------------------------------------------------------------------------------
CALLS = []  # (method, path, body)
FORM_ID = "aaaa1111-2222-3333-4444-555566667777"
TEMPLATE_FORM = {
    "id": FORM_ID, "name": "Template form", "formType": "hubspot", "createdAt": "2024-01-01T00:00:00Z",
    "updatedAt": "2024-01-02T00:00:00Z", "archived": False,
    "fieldGroups": [
        {"groupType": "default_group", "fields": [
            {"name": "email", "label": "Email", "fieldType": "email", "required": True, "hidden": False},
            {"name": "firstname", "label": "First name", "fieldType": "single_line_text", "required": False},
        ]},
        {"groupType": "default_group", "fields": [
            {"name": "field_of_study", "label": "Field", "fieldType": "dropdown",
             "options": [{"label": "A", "value": "a", "displayOrder": 0, "description": ""}]},
        ]},
        {"groupType": "default_group", "fields": [
            {"name": "company", "label": "Company", "fieldType": "single_line_text"},
        ]},
    ],
    "configuration": {"language": "ja"},
}


def _flow(actions, start, enabled=True, fid="501"):
    return {"id": fid, "name": "Template flow", "isEnabled": enabled, "flowType": "WORKFLOW",
            "objectTypeId": "0-1", "revisionId": "7", "startActionId": start, "actions": actions,
            "createdAt": "2024-01-01T00:00:00Z", "updatedAt": "2024-01-02T00:00:00Z"}


# A straight-line flow: 1 send -> 2 delay -> 3 send. Listed out of run order on purpose.
STRAIGHT = _flow([
    {"actionId": "3", "actionTypeId": "0-4", "fields": {"content_id": "900003"}},
    {"actionId": "1", "actionTypeId": "0-4", "fields": {"content_id": "900001"}, "connection": {"nextActionId": "2"}},
    {"actionId": "2", "actionTypeId": "0-1", "fields": {"delta": "1440"}, "connection": {"nextActionId": "3"}},
], "1", fid="501")
BRANCHING = _flow([
    {"actionId": "1", "actionTypeId": "0-4", "fields": {"content_id": "900001"}, "connection": {"nextActionId": "2"}},
    {"actionId": "2", "actionTypeId": "0-1", "fields": {}},
    {"actionId": "9", "actionTypeId": "0-4", "fields": {"content_id": "900009"}},
], "1", fid="502")
NO_EMAIL = _flow([
    {"actionId": "1", "actionTypeId": "0-5", "fields": {"property_name": "lifecyclestage"}},
], "1", fid="503")

STATE = {"created_flow_enabled": False, "forms_status": 200, "post_raises": False, "readback_raises": False}
NULL_CONFIG_FORM_ID = "cccc1111-2222-3333-4444-555566667777"


class _Resp:
    def __init__(self, status, payload):
        self.status_code = status
        self._p = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._p

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"stub HTTP {self.status_code}")


def _path(url):
    return url.replace("https://api.hubapi.com", "")


def _get(url, *a, **k):
    p = _path(url)
    CALLS.append(("GET", p, None))
    if "account-info" in p:
        return _Resp(200, {"portalId": 123})
    if p.rstrip("/") == "/marketing/v3/forms":
        if STATE["forms_status"] != 200:
            return _Resp(STATE["forms_status"], {"category": "MISSING_SCOPES", "message": "missing scope forms"})
        return _Resp(200, {"results": [TEMPLATE_FORM, dict(TEMPLATE_FORM, id="b", name="Other")],
                           "paging": {"next": {"after": "CUR"}}})
    if p == f"/marketing/v3/forms/{FORM_ID}":
        return _Resp(200, copy.deepcopy(TEMPLATE_FORM))
    if p == f"/marketing/v3/forms/{NULL_CONFIG_FORM_ID}":
        return _Resp(200, dict(copy.deepcopy(TEMPLATE_FORM), id=NULL_CONFIG_FORM_ID, configuration=None))
    if p.rstrip("/") == "/automation/v4/flows":
        if STATE.get("flows_status", 200) != 200:
            return _Resp(STATE["flows_status"], {"category": "MISSING_SCOPES", "message": "missing scope"})
        return _Resp(200, {"results": [STRAIGHT, BRANCHING]})
    for f in (STRAIGHT, BRANCHING, NO_EMAIL):
        if p == f"/automation/v4/flows/{f['id']}":
            return _Resp(200, copy.deepcopy(f))
    if p == "/automation/v4/flows/777":
        if STATE["readback_raises"]:
            raise TimeoutError("stub read-back timeout")
        return _Resp(200, {"id": "777", "isEnabled": STATE["created_flow_enabled"]})
    return _Resp(404, {"message": "not found"})


def _post(url, *a, json=None, **k):
    p = _path(url)
    CALLS.append(("POST", p, copy.deepcopy(json)))
    if STATE["post_raises"]:
        raise TimeoutError("stub POST timeout")
    if p.rstrip("/") == "/marketing/v3/forms":
        return _Resp(201, dict(json, id="new-form-1"))
    if p.rstrip("/") == "/automation/v4/flows":
        return _Resp(201, dict(json, id="777"))
    return _Resp(404, {"message": "not found"})


def _never(name):
    def f(url, *a, **k):
        CALLS.append((name, _path(url), None))
        raise AssertionError(f"{name} must never be called")
    return f


server.requests.get = _get
server.requests.post = _post
for _m in ("patch", "put", "delete", "request"):
    setattr(server.requests, _m, _never(_m.upper()))

# ---------------------------------------------------------------------------------------
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))


def call(tool, args):
    """Call a tool the way a client does (through the audited call). Returns (ok, result or error text)."""
    try:
        res = asyncio.run(server.mcp.call_tool(tool, args))
    except Exception as e:  # FastMCP raises ToolError on a failing tool
        return False, str(e)
    if isinstance(res, tuple):
        res = res[1] if len(res) > 1 and isinstance(res[1], dict) else res[0]
    if isinstance(res, dict) and "result" in res and len(res) == 1:
        res = res["result"]
    if isinstance(res, list):
        res = json.loads(res[0].text)
    return True, res


def audit():
    if not os.path.exists(AUDIT_PATH):
        return []
    with open(AUDIT_PATH, encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


def posts(path_start):
    return [c for c in CALLS if c[0] == "POST" and c[1].startswith(path_start)]


def main():
    print("\n-- The server lists the new tools beside the nine email tools")
    names = sorted(t.name for t in asyncio.run(server.mcp.list_tools()))
    check("13 tools: 9 email tools + list_forms, create_form, list_workflows, create_workflow",
          len(names) == 13 and {"list_forms", "create_form", "list_workflows", "create_workflow"} <= set(names),
          ", ".join(names))

    print("\n-- list_forms and list_workflows only read")
    CALLS.clear()
    ok, res = call("list_forms", {"search": "template"})
    check("list_forms returns the matching form with its field names",
          ok and res["count"] == 1 and res["forms"][0]["fields"] == ["email", "firstname", "field_of_study", "company"]
          and res["next_after"] == "CUR", json.dumps(res)[:200])
    ok, res = call("list_workflows", {})
    check("list_workflows returns workflows with their on/off state",
          ok and res["count"] == 2 and res["workflows"][0]["isEnabled"] is True, json.dumps(res)[:200])
    check("the list tools made GET calls only", all(c[0] == "GET" for c in CALLS), str(CALLS))
    STATE["forms_status"] = 403
    ok, err = call("list_forms", {})
    check("a missing scope gives a plain message naming the scope", not ok and "`forms` scope" in err, err[:200])
    STATE["forms_status"] = 200
    STATE["flows_status"] = 403
    ok, err = call("list_workflows", {})
    check("a missing workflow scope names workflows.all.read (HubSpot's scope picker has no plain automation scope)",
          not ok and "`workflows.all.read` scope" in err, err[:200])
    STATE["flows_status"] = 200

    print("\n-- create_form copies a form under a new name")
    CALLS.clear()
    ok, res = call("create_form", {
        "template_form_id": FORM_ID, "name": "ZZZ TEST form",
        "field_labels": {"firstname": "お名前"}, "remove_fields": ["company"],
        "required": {"firstname": True}, "hidden": {"email": False},
        "field_options": {"field_of_study": [{"label": "医学", "value": "medicine"}, {"label": "工学", "value": "eng"}]},
        "add_fields": [{"after": "email", "field": {"name": "phone", "label": "電話", "fieldType": "phone"}}],
        "redirect_url": "https://www.edanz.com/ja/thanks",
    })
    fp = posts("/marketing/v3/forms")
    body = fp[0][2] if fp else {}
    flds = {f["name"]: f for g in body.get("fieldGroups", []) for f in g["fields"]}
    check("one POST to /marketing/v3/forms (a new form)", ok and len(fp) == 1, json.dumps(res)[:200])
    check("the new form has the new name and no copied id or update date",
          body.get("name") == "ZZZ TEST form" and not {"id", "updatedAt"} & set(body))
    check("createdAt is the time of creation (HubSpot requires it on a new form)",
          body.get("createdAt", "")[:4] >= "2026" and body.get("createdAt") != TEMPLATE_FORM["createdAt"],
          body.get("createdAt", ""))
    check("field changes applied: label, required, options, added field, removed field",
          flds.get("firstname", {}).get("label") == "お名前" and flds["firstname"].get("required") is True
          and [o["value"] for o in flds.get("field_of_study", {}).get("options", [])] == ["medicine", "eng"]
          and "phone" in flds and "company" not in flds, ", ".join(flds))
    check("the added field sits after the named field",
          [f["name"] for f in body["fieldGroups"][0]["fields"]] == ["email", "phone", "firstname"])
    check("redirect set", body.get("configuration", {}).get("postSubmitAction", {}).get("value") == "https://www.edanz.com/ja/thanks")
    check("the empty group left by the removed field is dropped", len(body.get("fieldGroups", [])) == 2)
    check("the only write is that one POST (the template is only read)",
          [c[0] for c in CALLS if c[0] != "GET"] == ["POST"])
    check("result carries the new id and an edit link",
          ok and res.get("id") == "new-form-1" and "/forms/123/editor/new-form-1/" in res.get("edit_url", ""))
    a = [x for x in audit() if x.get("event") == "create_form"]
    check("audit line for create_form with the new id", a and a[-1].get("new_id") == "new-form-1" and "account" in a[-1],
          json.dumps(a[-1] if a else {}))
    tc = [x for x in audit() if x.get("event") == "tool_call" and x.get("tool") == "create_form"]
    check("audit tool_call line written for create_form", tc and tc[-1].get("status") == "ok")

    CALLS.clear()
    ok, res = call("create_form", {"template_form_id": FORM_ID, "name": "ZZZ TEST dry", "remove_fields": ["company"],
                                   "dry_run": True})
    check("dry run returns the fields and creates nothing",
          ok and res.get("dry_run") and "company" not in res["fields"] and not posts("/marketing/v3/forms"))
    CALLS.clear()
    ok, err = call("create_form", {"template_form_id": FORM_ID, "name": "ZZZ TEST", "field_labels": {"nope": "x"}})
    check("an unknown field name stops before anything is created",
          not ok and "nope" in err and not posts("/marketing/v3/forms"), err[:160])
    ok, err = call("create_form", {"template_form_id": FORM_ID, "name": "  "})
    check("an empty name is refused", not ok and "name" in err)
    ok, err = call("create_form", {"template_form_id": FORM_ID, "name": "x", "field_options": {"email": [{"label": "a", "value": "a"}]}})
    check("options on a field without options are refused", not ok and "no options" in err)
    CALLS.clear()
    ok, err = call("create_form", {"template_form_id": "../../cms/v3/pages/landing-pages/1/publish", "name": "x"})
    check("a template id that tries to reach another path is refused before any call",
          not ok and ("not allowed" in err or "must be a HubSpot id" in err) and not CALLS, err[:160])

    for bad in ["", "   ", "abc?x=1", "abc#x", "abc%2Fpublish", "a/b", "abc def", "ａｂｃ", "x" * 65]:
        CALLS.clear()
        ok, err = call("create_form", {"template_form_id": bad, "name": "ZZZ TEST"})
        check(f"template_form_id {bad[:12]!r} refused before any call", not ok and not CALLS, err[:120])
    CALLS.clear()
    ok, err = call("create_form", {"template_form_id": FORM_ID, "name": "ZZZ TEST",
                                   "add_fields": [{"after": "email", "field": {"name": "lifecyclestage", "label": "x",
                                                   "fieldType": "single_line_text", "defaultValue": "customer"}}]})
    check("an added field may not set a default value (or any key off the list)",
          not ok and "defaultValue" in err and not posts("/marketing"), err[:160])
    for bad in ["javascript:alert(1)", "http://example.com", "https://ex ample.com", "//evil.example"]:
        ok, err = call("create_form", {"template_form_id": FORM_ID, "name": "ZZZ TEST", "redirect_url": bad})
        check(f"redirect_url {bad!r} refused", not ok and "https" in err)
    ok, res = call("create_form", {"template_form_id": NULL_CONFIG_FORM_ID, "name": "ZZZ TEST null config",
                                   "redirect_url": "https://www.edanz.com/ja/thanks", "dry_run": True})
    check("a template with configuration null still takes a redirect", ok and res.get("dry_run"), str(res)[:160])
    STATE["post_raises"] = True
    n0 = len(audit())
    ok, err = call("create_form", {"template_form_id": FORM_ID, "name": "ZZZ TEST timeout"})
    new = [x for x in audit()[n0:] if x.get("event") == "create_form"]
    check("a create_form POST that fails still leaves an attempt line and an error line",
          not ok and [x["status"] for x in new] == ["attempt", "error"] and "search for the name" in new[-1].get("note", ""),
          json.dumps(new)[:200])
    STATE["post_raises"] = False

    print("\n-- create_workflow copies a workflow, switched off")
    CALLS.clear()
    ok, res = call("create_workflow", {"template_flow_id": "501", "name": "ZZZ TEST flow",
                                       "email_ids": ["111", "333"]})
    fp = posts("/automation/v4/flows")
    body = fp[0][2] if fp else {}
    check("one POST to /automation/v4/flows", ok and len(fp) == 1, json.dumps(res)[:240])
    check("created with isEnabled false although the template is on", body.get("isEnabled") is False)
    acts = {a["actionId"]: a for a in body.get("actions", [])}
    check("new email ids go into the send steps in run order (not list order)",
          acts.get("1", {}).get("fields", {}).get("content_id") == "111"
          and acts.get("3", {}).get("fields", {}).get("content_id") == "333")
    check("no copied id or revision", not {"id", "revisionId", "createdAt"} & set(body))
    check("result says switched off, after reading the workflow back",
          ok and res.get("switched_off") is True and "warning" not in res
          and ("GET", "/automation/v4/flows/777", None) in CALLS)
    a = [x for x in audit() if x.get("event") == "create_workflow"]
    check("audit line for create_workflow with the new id and switched_off",
          a and a[-1].get("new_id") == "777" and a[-1].get("switched_off") is True, json.dumps(a[-1] if a else {}))

    CALLS.clear()
    ok, err = call("create_workflow", {"template_flow_id": "501", "name": "ZZZ TEST"})
    check("a template that sends emails needs email_ids", not ok and "email_ids" in err and not posts("/automation"), err[:160])
    ok, err = call("create_workflow", {"template_flow_id": "501", "name": "ZZZ TEST", "email_ids": ["1"]})
    check("the number of email ids must match the send steps", not ok and "2 email" in err and not posts("/automation"), err[:160])
    ok, err = call("create_workflow", {"template_flow_id": "502", "name": "ZZZ TEST", "email_ids": ["1", "2"]})
    check("a branching template is refused", not ok and "branches" in err and not posts("/automation"), err[:160])
    ok, res = call("create_workflow", {"template_flow_id": "503", "name": "ZZZ TEST no email", "dry_run": True})
    check("dry run on a template with no emails returns steps and creates nothing",
          ok and res.get("dry_run") and res["steps"] == [{"actionTypeId": "0-5"}] and not posts("/automation"))
    STATE["created_flow_enabled"] = True
    ok, res = call("create_workflow", {"template_flow_id": "503", "name": "ZZZ TEST on"})
    check("if HubSpot reports the new workflow as on, the result warns",
          ok and res.get("switched_off") is False and "switch it off" in res.get("warning", ""))
    a = [x for x in audit() if x.get("event") == "create_workflow"]
    check("and the audit line says the check failed", a and a[-1].get("status") == "check_failed")
    STATE["created_flow_enabled"] = False

    for bad in ["", "501?isEnabled=true", "501/../9", "١٢٣", "50 1", "abc"]:
        CALLS.clear()
        ok, err = call("create_workflow", {"template_flow_id": bad, "name": "ZZZ TEST"})
        check(f"template_flow_id {bad[:12]!r} refused before any call", not ok and not CALLS, err[:120])
    CALLS.clear()
    ok, err = call("create_workflow", {"template_flow_id": "501", "name": "ZZZ TEST", "email_ids": ["111", "1; DROP"]})
    check("non-numeric email ids are refused", not ok and "email id" in err and not posts("/automation"), err[:120])
    STATE["readback_raises"] = True
    ok, res = call("create_workflow", {"template_flow_id": "503", "name": "ZZZ TEST readback"})
    a = [x for x in audit() if x.get("event") == "create_workflow"]
    check("if the read-back fails, the audit line still has the new id and the result warns",
          ok and a and a[-1].get("new_id") == "777" and a[-1].get("status") == "check_failed" and "warning" in res,
          json.dumps(a[-1] if a else {})[:200])
    STATE["readback_raises"] = False
    STATE["post_raises"] = True
    n0 = len(audit())
    ok, err = call("create_workflow", {"template_flow_id": "503", "name": "ZZZ TEST timeout"})
    new = [x for x in audit()[n0:] if x.get("event") == "create_workflow"]
    check("a create_workflow POST that fails still leaves an attempt line and an error line",
          not ok and [x["status"] for x in new] == ["attempt", "error"], json.dumps(new)[:200])
    STATE["post_raises"] = False

    print("\n-- The guard refuses anything else before it is sent")
    g = server._guarded_call
    cases = [
        ("DELETE form", "DELETE", f"/marketing/v3/forms/{FORM_ID}", None),
        ("PATCH form (change a live form)", "PATCH", f"/marketing/v3/forms/{FORM_ID}", {}),
        ("PUT workflow", "PUT", "/automation/v4/flows/501", {"isEnabled": True}),
        ("PATCH workflow (switch on)", "PATCH", "/automation/v4/flows/501", {"isEnabled": True}),
        ("POST workflow switched on", "POST", "/automation/v4/flows", {"isEnabled": True}),
        ("POST workflow with no isEnabled", "POST", "/automation/v4/flows", {"name": "x"}),
        ("POST workflow with no body", "POST", "/automation/v4/flows", None),
        ("POST publish a page", "POST", "/cms/v3/pages/landing-pages/1/draft/push-live", {}),
        ("POST send an email", "POST", "/marketing/v3/emails/1/send", {}),
        ("POST publish an email", "POST", "/marketing/v3/emails/1/publish", {}),
        ("POST schedule", "POST", "/marketing/v3/forms/schedule", {}),
        ("POST another API", "POST", "/crm/v3/objects/contacts", {}),
        ("GET with dot segments", "GET", "/marketing/v3/forms/../../crm/v3/objects/contacts", None),
        ("GET with encoded dots", "GET", "/marketing/v3/forms/%2e%2e/x", None),
        ("GET outside forms and workflows", "GET", "/crm/v3/objects/contacts", None),
        ("GET workflow id in non-ASCII digits", "GET", "/automation/v4/flows/١٢٣", None),
    ]
    for label, m, p, b in cases:
        CALLS.clear()
        try:
            g(m, p, b)
            refused = False
        except server.GuardRefused:
            refused = True
        check(f"refused: {label}", refused and not CALLS)
    CALLS.clear()
    code, _ = g("POST", "/automation/v4/flows", {"name": "ok", "isEnabled": False})
    check("allowed: POST workflow with isEnabled false", code == 201 and len(CALLS) == 1)

    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    for n in failed:
        print("  FAILED:", n)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
