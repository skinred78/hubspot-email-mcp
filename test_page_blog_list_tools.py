#!/usr/bin/env python3
"""
Local tests for the page, blog, list and property tools (task VND-14).

Calls the real tools through the server's audited tool call, against a stand-in HubSpot that
keeps pages, drafts, posts, lists and properties in memory and records every request. Nothing
leaves the machine: the HubSpot key is a throwaway value and every requests call is replaced.

Run:
    ./.venv/bin/python test_page_blog_list_tools.py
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
_TMP = tempfile.mkdtemp(prefix="page-blog-list-test-")
AUDIT_PATH = os.path.join(_TMP, "audit.jsonl")
for k in list(os.environ):
    if k.startswith("HUBSPOT_") or k == "SERVER_URL":
        del os.environ[k]
os.environ.update({"HUBSPOT_API_KEY": "throwaway-" + secrets.token_hex(8), "HUBSPOT_AUDIT_LOG_PATH": AUDIT_PATH})

from hubspot_email_mcp import server  # noqa: E402

server.load_config()

API = "https://api.hubapi.com"
LP = "/cms/v3/pages/landing-pages"
FORM_ID = "aaaa1111-2222-3333-4444-555566667777"
TEXT_KEY = "layoutSections/dnd_area/rows[0]/0/cells[0]/rows[0]/0/params/html"
FORM_KEY = "layoutSections/dnd_area/rows[1]/0/params/form"


def _page(pid, state="PUBLISHED", text="<p>Old text</p>", publish_date="2025-01-01T00:00:00Z"):
    return {"id": pid, "name": f"Page {pid}", "currentState": state, "published": state == "PUBLISHED",
            "publishDate": publish_date, "slug": f"p{pid}", "htmlTitle": "Old title", "templatePath": "t.html",
            "updatedAt": "2025-01-01T00:00:00Z",
            "layoutSections": {"dnd_area": {"rows": [
                {"0": {"cells": [{"rows": [{"0": {"params": {"html": text}}}]}]}},
                {"0": {"params": {"form": {"form_id": "old-form", "response_type": "inline"}}}},
            ]}},
            "widgets": {}}


LIVE, DRAFT = {}, {}
CALLS = []
STATE = {"next_id": 9000, "clone_state": "DRAFT", "post_raises": False, "draft_gets": 0, "change_draft_after": None,
         "variant_without_slots": False}


def reset():
    LIVE.clear(); DRAFT.clear()
    for pid, kw in (("100", {}), ("101", {}), ("102", {"state": "DRAFT"}),
                    ("103", {"publish_date": "2099-01-01T00:00:00Z"})):
        LIVE[pid] = _page(pid, **kw)
        DRAFT[pid] = copy.deepcopy(LIVE[pid])
    DRAFT["101"]["layoutSections"]["dnd_area"]["rows"][0]["0"]["cells"][0]["rows"][0]["0"]["params"]["html"] = "<p>Someone's edit</p>"
    LIVE["400"] = {"id": "400", "name": "Template post", "state": "PUBLISHED", "currentlyPublished": True,
                   "postBody": "<p>Old</p>", "htmlTitle": "Old", "contentGroupId": "77"}
    DRAFT["400"] = copy.deepcopy(LIVE["400"])
    STATE.update(next_id=9000, clone_state="DRAFT", post_raises=False, draft_gets=0, change_draft_after=None,
                 variant_without_slots=False)


LIST_500 = {"list": {"listId": "500", "name": "Webinar Nov", "objectTypeId": "0-1", "processingType": "DYNAMIC",
                     "filterBranch": {"filterBranchType": "OR", "filters": [
                         {"property": "createdate", "operation": {"value": 1730419200000, "operator": "IS_AFTER"}},
                         {"property": "event", "operation": {"values": ["2026-11 webinar"]}}]}}}


class _Resp:
    def __init__(self, status, payload):
        self.status_code, self._p, self.text = status, payload, json.dumps(payload)

    def json(self):
        return self._p

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"stub HTTP {self.status_code}")


def _new_id():
    STATE["next_id"] += 1
    return str(STATE["next_id"])


def _get(url, *a, params=None, **k):
    p = url.replace(API, "")
    CALLS.append(("GET", p, None))
    if "account-info" in p:
        return _Resp(200, {"portalId": 123})
    if p == LP:
        return _Resp(200, {"results": [LIVE["100"]], "paging": {}})
    for base in (LP, "/cms/v3/pages/site-pages", "/cms/v3/blogs/posts"):
        if p.startswith(base + "/"):
            rest = p[len(base) + 1:]
            pid, _, tail = rest.partition("/")
            store = DRAFT if tail == "draft" else LIVE
            if tail == "draft" and pid == "100":
                STATE["draft_gets"] += 1
                if STATE["change_draft_after"] and STATE["draft_gets"] > STATE["change_draft_after"]:
                    DRAFT["100"]["htmlTitle"] = "Someone saved meanwhile"
            return _Resp(200, copy.deepcopy(store[pid])) if pid in store else _Resp(404, {"message": "nope"})
    if p == "/cms/v3/blogs/posts":
        return _Resp(200, {"results": [LIVE["400"]]})
    if p == "/crm/v3/lists/500":
        return _Resp(200, copy.deepcopy(LIST_500))
    if p == "/crm/v3/properties/deals":
        return _Resp(200, {"results": [{"name": "existing_prop"}]})
    if p == "/crm/v3/properties/contacts":
        return _Resp(403, {"category": "MISSING_SCOPES", "message": "missing scope"})
    return _Resp(404, {"message": "not found"})


def _post(url, *a, json=None, **k):
    p = url.replace(API, "")
    CALLS.append(("POST", p, copy.deepcopy(json)))
    if STATE["post_raises"]:
        raise TimeoutError("stub timeout")
    if p in (LP + "/clone", "/cms/v3/blogs/posts/clone"):
        nid = _new_id()
        src = LIVE[json["id"]]
        LIVE[nid] = dict(copy.deepcopy(src), id=nid, name=json["cloneName"], currentState=STATE["clone_state"],
                         state=STATE["clone_state"], published=False, currentlyPublished=False)
        DRAFT[nid] = copy.deepcopy(LIVE[nid])
        return _Resp(201, {"id": nid})
    if p.endswith("/ab-test/create-variation"):
        nid = _new_id()
        LIVE[nid] = dict(copy.deepcopy(LIVE[json["contentId"]]), id=nid, name=json["variationName"],
                         currentState="DRAFT", published=False)
        if STATE["variant_without_slots"]:
            LIVE[nid]["layoutSections"] = {}
        DRAFT[nid] = copy.deepcopy(LIVE[nid])
        return _Resp(201, {"id": nid})
    if p == "/crm/v3/lists/search":
        return _Resp(200, {"lists": [dict(LIST_500["list"], additionalProperties={"hs_list_size": "12"})]})
    if p == "/crm/v3/lists":
        return _Resp(200, {"list": {"listId": "501", "name": json["name"]}})
    if p.startswith("/crm/v3/properties/"):
        return _Resp(201, dict(json))
    return _Resp(404, {"message": "not found"})


def _patch(url, *a, json=None, **k):
    p = url.replace(API, "")
    CALLS.append(("PATCH", p, copy.deepcopy(json)))
    pid = p.rstrip("/").split("/")[-2]
    DRAFT[pid].update(copy.deepcopy(json))
    return _Resp(200, DRAFT[pid])


def _never(name):
    def f(url, *a, **k):
        CALLS.append((name, url, None))
        raise AssertionError(f"{name} must never be called")
    return f


server.requests.get, server.requests.post, server.requests.patch = _get, _post, _patch
for _m in ("put", "delete", "request"):
    setattr(server.requests, _m, _never(_m.upper()))

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))


def call(tool, args):
    try:
        res = asyncio.run(server.mcp.call_tool(tool, args))
    except Exception as e:
        return False, str(e)
    if isinstance(res, tuple):
        res = res[1] if len(res) > 1 and isinstance(res[1], dict) else res[0]
    if isinstance(res, dict) and "result" in res and len(res) == 1:
        res = res["result"]
    if isinstance(res, list):
        res = json.loads(res[0].text)
    return True, res


def audit(event=None):
    if not os.path.exists(AUDIT_PATH):
        return []
    rows = [json.loads(x) for x in open(AUDIT_PATH, encoding="utf-8") if x.strip()]
    return [r for r in rows if event is None or r.get("event") == event]


def writes():
    return [c for c in CALLS if c[0] != "GET" and not c[1].endswith("/lists/search")]


def text_of(page):
    return server._get_by_key(page, TEXT_KEY)


def main():
    reset()
    print("\n-- Read tools")
    ok, res = call("list_pages", {"search": "Page"})
    check("list_pages lists pages", ok and res["count"] == 1 and res["pages"][0]["id"] == "100", str(res)[:120])
    ok, res = call("get_page_slots", {"page_id": "100"})
    kinds = {s["key"]: s["kind"] for s in res.get("slots", [])} if ok else {}
    check("get_page_slots finds the text slot and the form slot",
          ok and kinds.get(TEXT_KEY) == "text" and kinds.get(FORM_KEY) == "form", str(kinds))
    ok, res = call("list_blog_posts", {})
    check("list_blog_posts lists posts", ok and res["posts"][0]["blog_id"] == "77")
    ok, res = call("find_lists", {"search": "Webinar"})
    check("find_lists finds a list with its size", ok and res["lists"][0]["size"] == "12")
    check("read tools made no write", not writes(), str(writes()))

    print("\n-- create_page_draft")
    CALLS.clear()
    ok, res = call("create_page_draft", {"template_page_id": "100", "name": "ZZZ TEST page",
                                         "slots": {TEXT_KEY: "## 見出し\n\n本文 **太字** {{ contact.firstname }}", FORM_KEY: FORM_ID},
                                         "html_title": "New title"})
    nid = res.get("id") if ok else None
    check("copies the page and fills it", ok and nid and all(res["checks"].values()), str(res)[:200])
    check("the draft has the rendered text, the token kept, and the new form",
          nid and "<h2>見出し</h2>" in text_of(DRAFT[nid]) and "{{ contact.firstname }}" in text_of(DRAFT[nid])
          and server._get_by_key(DRAFT[nid], FORM_KEY)["form_id"] == FORM_ID)
    check("only the copy's draft was edited; the template page is untouched",
          [c[1] for c in writes()] == [LP + "/clone", f"{LP}/{nid}/draft"] and text_of(LIVE["100"]) == "<p>Old text</p>")
    a = audit("create_page_draft")
    check("audit: attempt, copied (with the new id) and ok lines",
          [x["status"] for x in a[-3:]] == ["attempt", "copied", "ok"] and a[-1].get("new_id") == nid)
    CALLS.clear()
    ok, err = call("create_page_draft", {"template_page_id": "100", "name": "ZZZ TEST", "slots": {"layoutSections/nope": "x"}})
    check("an unknown slot stops before anything is copied", not ok and "nope" in err and not writes())
    ok, err = call("create_page_draft", {"template_page_id": "100", "name": "ZZZ TEST", "slots": {FORM_KEY: "x/../y"}})
    check("a bad form id in a form slot is refused", not ok and "form id" in err)
    STATE["clone_state"] = "PUBLISHED"
    CALLS.clear()
    ok, err = call("create_page_draft", {"template_page_id": "100", "name": "ZZZ TEST published copy"})
    check("if HubSpot made the copy published, the tool stops before filling it",
          not ok and "not an unpublished draft" in err and not [c for c in writes() if c[0] == "PATCH"])
    STATE["clone_state"] = "DRAFT"
    ok, res = call("create_page_draft", {"template_page_id": "100", "name": "ZZZ TEST dry", "dry_run": True})
    check("dry run creates nothing", ok and res.get("dry_run") and not [c for c in writes() if "ZZZ TEST dry" in json.dumps(c[2])])

    print("\n-- edit_page_draft")
    reset(); CALLS.clear()
    ok, res = call("edit_page_draft", {"page_id": "100", "slots": {TEXT_KEY: "新しい本文"}})
    check("fills the draft of a published page", ok and all(res["checks"].values()), str(res)[:200])
    check("the live page is unchanged and only its draft was written",
          text_of(LIVE["100"]) == "<p>Old text</p>" and "新しい本文" in text_of(DRAFT["100"])
          and [c[0] + " " + c[1] for c in writes()] == [f"PATCH {LP}/100/draft"])
    check("the draft edit sends layout fields only", set(writes()[0][2]) <= {"layoutSections", "widgets"})
    for pid, why in (("101", "unpublished changes"), ("102", "is DRAFT"), ("103", "future")):
        CALLS.clear()
        ok, err = call("edit_page_draft", {"page_id": pid, "slots": {TEXT_KEY: "x"}})
        check(f"page {pid} refused ({why}), nothing written", not ok and why in err and not writes(), err[:120])
    ok, err = call("edit_page_draft", {"page_id": "100", "slots": {}})
    check("an empty edit is refused", not ok and "nothing to change" in err)
    reset(); CALLS.clear()
    LIVE["100"]["updatedAt"], DRAFT["100"]["updatedAt"] = "2026-12-05T03:00:00Z", "2026-12-05T03:02:26Z"
    LIVE["100"]["updatedById"], DRAFT["100"]["updatedById"] = "1", "2"
    ok, res = call("edit_page_draft", {"page_id": "100", "slots": {TEXT_KEY: "y"}})
    check("a draft that differs from the live page only in its timestamps is not pending work (live 5 Dec defect)",
          ok and all(res["checks"].values()) and [c[1] for c in writes()] == [f"{LP}/100/draft"], str(res)[:160])

    reset(); CALLS.clear()
    STATE["change_draft_after"] = 1
    ok, err = call("edit_page_draft", {"page_id": "100", "slots": {TEXT_KEY: "x"}})
    check("if the draft changes between the check and the write, nothing is written",
          not ok and "changed while" in err and not writes(), err[:120])
    STATE["change_draft_after"] = None

    print("\n-- Text safety")
    reset(); CALLS.clear()
    ok, res = call("create_page_draft", {"template_page_id": "100", "name": "ZZZ TEST",
                                         "slots": {TEXT_KEY: '[x](https://a.example/"onmouseover="alert(1))'}})
    t = text_of(DRAFT[res["id"]]) if ok else ""
    check("a link with a quote in its address is not turned into a link", ok and "<a " not in t and 'href="' not in t, t[:120])
    for bad in ('<p>x</p><script>alert(1)</script>', '<p onclick="x()">x</p>', '<a href="java&#115;cript:x()">x</a>',
                '<svg/onload=alert(1)>'):
        reset()
        ok, res = call("create_page_draft", {"template_page_id": "100", "name": "ZZZ TEST", "slots": {TEXT_KEY: bad}})
        t = text_of(DRAFT[res["id"]]) if ok else ""
        check(f"HTML is escaped, never passed through: {bad[:24]}", ok and "<script" not in t and "<svg" not in t
              and "<a " not in t and "<p onclick" not in t and "&lt;" in t, t[:80])
    reset()
    ok, res = call("create_blog_draft", {"template_post_id": "400", "name": "ZZZ TEST", "body": "<p>a</p><script>x</script>"})
    check("HTML is escaped in a blog body", ok and "<script" not in DRAFT[res["id"]]["postBody"])

    print("\n-- create_ab_variant")
    reset(); CALLS.clear()
    ok, err = call("create_ab_variant", {"page_id": "100", "variation_name": "ZZZ TEST B", "slots": {TEXT_KEY: "B"}})
    check("without the person's agreement it stops before any write", not ok and "test mode" in err and not writes())
    ok, res = call("create_ab_variant", {"page_id": "100", "variation_name": "ZZZ TEST B", "slots": {TEXT_KEY: "B text"},
                                         "live_page_enters_test_mode_agreed": True})
    vid = res.get("id") if ok else None
    check("with agreement it makes the variant and fills it", ok and all(res["checks"].values()), str(res)[:200])
    check("writes: the variation, then the variant's draft only",
          [c[0] + " " + c[1] for c in writes()] == [f"POST {LP}/ab-test/create-variation", f"PATCH {LP}/{vid}/draft"])
    STATE["variant_without_slots"] = True
    ok, err = call("create_ab_variant", {"page_id": "100", "variation_name": "ZZZ TEST B2", "slots": {TEXT_KEY: "B"},
                                         "live_page_enters_test_mode_agreed": True})
    check("if the new variant lacks the slots, the error says the page is in test mode and links the variant",
          not ok and "A/B test mode" in err and "/editor/" in err, err[:160])
    STATE["variant_without_slots"] = False
    ok, err = call("create_ab_variant", {"page_id": "102", "variation_name": "x", "live_page_enters_test_mode_agreed": True})
    check("refused on a page that is not published", not ok and "is DRAFT" in err)

    print("\n-- create_blog_draft")
    reset(); CALLS.clear()
    ok, res = call("create_blog_draft", {"template_post_id": "400", "name": "ZZZ TEST post", "body": "第一段落\n\n- 項目"})
    bid = res.get("id") if ok else None
    check("copies the post and writes the article", ok and all(res["checks"].values()), str(res)[:200])
    check("the template post is untouched; only the copy's draft is written",
          LIVE["400"]["postBody"] == "<p>Old</p>" and "<li>項目</li>" in DRAFT[bid]["postBody"]
          and [c[1] for c in writes()] == ["/cms/v3/blogs/posts/clone", f"/cms/v3/blogs/posts/{bid}/draft"])
    STATE["clone_state"] = "PUBLISHED"
    CALLS.clear()
    ok, err = call("create_blog_draft", {"template_post_id": "400", "name": "ZZZ TEST", "body": "x"})
    check("a published copy stops the tool before it writes the article",
          not ok and "not an unpublished draft" in err and not [c for c in writes() if c[0] == "PATCH"])
    STATE["clone_state"] = "SCHEDULED"
    CALLS.clear()
    ok, err = call("create_blog_draft", {"template_post_id": "400", "name": "ZZZ TEST", "body": "x"})
    check("a scheduled copy also stops the tool before it writes the article",
          not ok and "not an unpublished draft" in err and not [c for c in writes() if c[0] == "PATCH"])
    STATE["clone_state"] = "DRAFT"
    ok, err = call("create_blog_draft", {"template_post_id": "400", "name": "ZZZ TEST", "body": "  "})
    check("an empty body is refused", not ok and "empty" in err)

    print("\n-- copy_list")
    CALLS.clear()
    ok, res = call("copy_list", {"template_list_id": "500", "name": "ZZZ TEST list",
                                 "replace": {"1730419200000": "1764547200000", "2026-11": "2026-12"}})
    body = writes()[0][2] if writes() else {}
    flt = body.get("filterBranch", {}).get("filters", [{}, {}])
    check("copies the list with the values replaced",
          ok and flt[0]["operation"]["value"] == 1764547200000 and flt[1]["operation"]["values"] == ["2026-12 webinar"]
          and res["listId"] == "501", str(res)[:160])
    check("the new list keeps the template's object and processing type, and the template is not written",
          body.get("objectTypeId") == "0-1" and body.get("processingType") == "DYNAMIC"
          and [c[1] for c in writes()] == ["/crm/v3/lists"])
    CALLS.clear()
    ok, err = call("copy_list", {"template_list_id": "500", "name": "ZZZ TEST", "replace": {"2025-01": "2025-02"}})
    check("a value not in the filters stops before anything is created", not ok and "not found" in err and not writes())
    ok, err = call("copy_list", {"template_list_id": "500", "name": "ZZZ TEST", "replace": {"": "x"}})
    check("an empty old value is refused", not ok and "empty old value" in err)
    ok, res = call("copy_list", {"template_list_id": "500", "name": "ZZZ TEST", "dry_run": True})
    check("dry run shows the filters and creates nothing", ok and "createdate" in res["filters"] and not writes())

    LIST_500["list"]["filterBranch"]["filters"].append(
        {"property": "lastorderdate", "operation": {"operator": "IS_BETWEEN", "lowerBoundEndpointBehavior": "INCLUSIVE",
                                                    "upperBoundEndpointBehavior": "EXCLUSIVE", "type": "TIME_RANGED"}})
    CALLS.clear()
    ok, err = call("copy_list", {"template_list_id": "500", "name": "ZZZ TEST"})
    check("a relative date range HubSpot's API cannot create stops the copy before any call",
          not ok and "duplicates this list in HubSpot" in err and not writes(), err[:140])
    LIST_500["list"]["filterBranch"]["filters"].pop()

    print("\n-- create_properties")
    CALLS.clear()
    prop = {"name": "zzz_test_prop", "label": "ZZZ TEST", "type": "string", "fieldType": "text", "groupName": "dealinformation"}
    ok, res = call("create_properties", {"object_type": "deals", "properties": [prop]})
    check("creates a new deal property", ok and res["created"] == ["zzz_test_prop"]
          and [c[1] for c in writes()] == ["/crm/v3/properties/deals"], str(res)[:120])
    for bad, why in (({**prop, "name": "existing_prop"}, "already exist"),
                     ({**prop, "fieldType": "calculation_equation"}, "calculated"),
                     ({**prop, "calculationFormula": "a+b"}, "not allowed"),
                     ({**prop, "name": "Bad Name"}, "lower-case"),
                     ({**prop, "hasUniqueValue": True}, "not allowed"),
                     ({**prop, "CalculationFormula": "a+b"}, "not allowed")):
        CALLS.clear()
        ok, err = call("create_properties", {"object_type": "deals", "properties": [bad]})
        check(f"refused: {why}", not ok and why in err and not writes(), err[:100])
    ok, err = call("create_properties", {"object_type": "contacts", "properties": [prop]})
    check("a missing scope is named in plain words", not ok and "crm.schemas.contacts.read" in err, err[:160])
    ok, err = call("create_properties", {"object_type": "emails", "properties": [prop]})
    check("other object types are refused", not ok and "object_type" in err)

    print("\n-- Failure leaves an audit trail")
    reset(); STATE["post_raises"] = True
    n0 = len(audit())
    ok, err = call("create_blog_draft", {"template_post_id": "400", "name": "ZZZ TEST timeout", "body": "x"})
    new = [x["status"] for x in audit()[n0:] if x.get("event") == "create_blog_draft"]
    check("a failed copy writes attempt and error lines", not ok and new == ["attempt", "error"], str(new))
    STATE["post_raises"] = False

    print("\n-- The guard on the new calls")
    g = server._guarded_call
    cases = [
        ("PATCH a page draft not opened by this call", "PATCH", f"{LP}/100/draft", {"widgets": {}}, frozenset()),
        ("PATCH a draft with a publish date", "PATCH", f"{LP}/100/draft", {"publishDate": "2026-01-01"}, frozenset({"100"})),
        ("PATCH a draft with a state", "PATCH", f"{LP}/100/draft", {"currentState": "PUBLISHED"}, frozenset({"100"})),
        ("PATCH the live page (no /draft)", "PATCH", f"{LP}/100", {"name": "x"}, frozenset({"100"})),
        ("push the draft live", "POST", f"{LP}/100/draft/push-live", {}, frozenset({"100"})),
        ("publish via schedule", "POST", f"{LP}/schedule", {"id": "100"}, frozenset()),
        ("reset a draft", "POST", f"{LP}/100/draft/reset", {}, frozenset({"100"})),
        ("clone a site page (not offered)", "POST", "/cms/v3/pages/site-pages/clone", {"id": "1"}, frozenset()),
        ("end an A/B test", "POST", f"{LP}/ab-test/end", {}, frozenset()),
        ("PATCH a blog post outside /draft", "PATCH", "/cms/v3/blogs/posts/400", {"name": "x"}, frozenset({"400"})),
        ("publish a blog post", "POST", "/cms/v3/blogs/posts/schedule", {"id": "400"}, frozenset()),
        ("DELETE a list", "DELETE", "/crm/v3/lists/500", None, frozenset()),
        ("add members to a list", "PUT", "/crm/v3/lists/500/memberships/add", [1], frozenset()),
        ("change a list's filters", "PUT", "/crm/v3/lists/500/update-list-filters", {}, frozenset()),
        ("PATCH an existing property", "PATCH", "/crm/v3/properties/deals/existing_prop", {"label": "x"}, frozenset()),
        ("a calculated property", "POST", "/crm/v3/properties/deals", {"name": "c", "fieldType": "calculation_equation"}, frozenset()),
        ("a property key off the list", "POST", "/crm/v3/properties/deals", {"name": "c", "hasUniqueValue": True}, frozenset()),
        ("an existing page's draft changing its address", "PATCH", f"{LP}/100/draft", {"slug": "new"}, frozenset({"100"})),
        ("an existing page's draft changing its name", "PATCH", f"{LP}/100/draft", {"name": "new"}, frozenset({"100"})),
        ("a property on another object", "POST", "/crm/v3/properties/0-1", {"name": "c"}, frozenset()),
        ("write a CRM record", "POST", "/crm/v3/objects/contacts", {}, frozenset()),
    ]
    for label, m, p, b, ids in cases:
        CALLS.clear()
        try:
            g(m, p, b, writable_ids=ids)
            refused = False
        except server.GuardRefused:
            refused = True
        check(f"refused: {label}", refused and not CALLS)

    CALLS.clear()
    DRAFT["9001"] = {}
    g("PATCH", f"{LP}/9001/draft", {"slug": "zzz", "name": "ZZZ"}, writable_ids=frozenset({"9001"}), new_copy=True)
    check("allowed: a new copy's draft may set its name and address", len(CALLS) == 1)

    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    for n in failed:
        print("  FAILED:", n)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
