"""Tests for mcp_server.TokenAuth — vzdialený MCP server pustí len požiadavky s platným kľúčom."""
from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("mcp")
import mcp_server  # noqa: E402


def _call(path, headers=None):
    seen, sent = {}, []

    async def app(scope, receive, send):
        seen.update(path=scope["path"], raw=scope.get("raw_path"))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"mcp"})

    async def send(msg):
        sent.append(msg)

    async def receive():
        return {"type": "http.request", "body": b""}

    scope = {"type": "http", "path": path, "raw_path": path.encode(),
             "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]}
    asyncio.run(mcp_server.TokenAuth(app, ["k1", "k2"])(scope, receive, send))
    return sent[0]["status"], seen


@pytest.mark.parametrize("path,headers", [
    ("/mcp/k2", None), ("/mcp/k1/", None), ("/mcp", {"Authorization": "Bearer k1"}),
])
def test_valid_key_rewritten_to_mcp(path, headers):
    status, seen = _call(path, headers)
    assert status == 200 and seen == {"path": "/mcp", "raw": b"/mcp"}


@pytest.mark.parametrize("path,headers", [
    ("/mcp", None), ("/mcp/zly", None), ("/mcp/k1/x", None), ("/", None),
    ("/mcp", {"Authorization": "Bearer zly"}), ("/mcp/zly", {"Authorization": "Bearer k1"}),
])
def test_invalid_404(path, headers):
    status, seen = _call(path, headers)
    assert status == 404 and not seen


def test_health():
    assert _call("/health")[0] == 200


def test_no_tokens_refuses_to_start():
    with pytest.raises(SystemExit):
        mcp_server.TokenAuth(lambda *a: None, [])


class TestOverviewPrompt:
    def test_period_and_sources(self):
        from datetime import date, timedelta
        t = mcp_server.build_overview_prompt("14")
        assert f"{date.today() - timedelta(days=14):%d.%m.%Y} – {date.today():%d.%m.%Y}** (14 dní)" in t
        assert f'list_articles(date_from="{date.today() - timedelta(days=14)}"' in t
        assert "Vlastné hľadanie na webe" in t and "aps.dz" in t and "سلوفاكيا" in t
        assert "Zameranie" not in t

    def test_focus_and_bad_days(self):
        t = mcp_server.build_overview_prompt("x", "plyn")
        assert "(7 dní)" in t and "**Zameranie:** plyn" in t
        assert "(3 dni)" in mcp_server.build_overview_prompt("3") and "(1 deň)" in mcp_server.build_overview_prompt("0")

    def test_registered(self):
        import asyncio
        names = [p.name for p in asyncio.run(mcp_server.server.list_prompts())]
        assert "prehlad_sk_dz" in names


class TestCountries:
    @pytest.mark.parametrize("given,code", [
        ("", "dz"), ("tn", "tn"), ("Tunisko", "tn"), ("Tunis", "tn"), ("TUNISIE", "tn"), ("Niger", "ne"),
        ("Mauretánia", "mr"), ("mauritania", "mr"), ("Sénégal", "sn"), ("Alžírsko", "dz"),
    ])
    def test_pick_one(self, given, code):
        assert [c["code"] for c in mcp_server.pick_countries(given)] == [code]

    def test_pick_all_default_first(self):
        assert [c["code"] for c in mcp_server.pick_countries("všetky")] == ["dz", "tn", "ne", "mr", "sn"]
        assert mcp_server.pick_countries("all") == mcp_server.pick_countries("všetky")

    @pytest.mark.parametrize("bad", ["Nigéria", "Maroko", "xx"])
    def test_unknown_country_is_error(self, bad):
        with pytest.raises(mcp_server.ToolError, match="tn = Tunisko"):
            mcp_server.pick_countries(bad)

    def test_prompt_one_country(self):
        t = mcp_server.build_overview_prompt("14", "", "Tunisko")
        assert "**Slovensko–Tunisko**" in t and 'country="tn"' in t
        assert "lapresse.tn" in t and "Tunisie" in t
        assert "Alžír" not in t.replace("Iné krajiny než Alžírsko", "") and "aps.dz" not in t and "الجزائر" not in t

    def test_prompt_all_countries(self):
        t = mcp_server.build_overview_prompt("7", "", "all")
        assert 'country="all"' in t and "Udalosti podľa krajín" in t and "`countries`" in t
        assert all(x in t for x in ("aps.dz", "lapresse.tn", "anp.ne", "ami.mr", "aps.sn"))

    def test_prompt_default_is_algeria_only(self):
        t = mcp_server.build_overview_prompt("7")
        assert "**Slovensko–Alžírsko**" in t and 'country="dz"' in t and "Tunis" not in t
        assert "embbratislava.mfa.gov.dz" in t and "Veľvyslanectvo SR v Alžíri" in t

    def test_without_config_only_algeria(self, monkeypatch, tmp_path):
        monkeypatch.setattr(mcp_server, "__file__", str(tmp_path / "mcp_server.py"))
        assert [c["code"] for c in mcp_server.pick_countries("all")] == ["dz"]
        assert "aps.dz" in mcp_server.build_overview_prompt("7")

    def test_list_articles_sends_country(self, monkeypatch):
        sent = []
        monkeypatch.setattr(mcp_server, "_get", lambda path, params=None: sent.append(params) or {})
        mcp_server.list_articles()
        mcp_server.list_articles(country="TN")
        assert [p["country"] for p in sent] == ["dz", "tn"]

    def test_country_in_tool_schema(self):
        tools = {t.name: t for t in asyncio.run(mcp_server.server.list_tools())}
        dump = lambda n: str(tools[n].model_dump())
        assert "'country'" in dump("list_articles") and "'krajina'" in dump("zadanie_prehladu")
        assert "country" in mcp_server.server.instructions


class TestOverviewTool:
    def test_tool_listed_and_returns_prompt(self):
        import asyncio
        names = [t.name for t in asyncio.run(mcp_server.server.list_tools())]
        assert "zadanie_prehladu" in names
        text = mcp_server.zadanie_prehladu(14, "plyn")
        assert text == mcp_server.build_overview_prompt("14", "plyn")
        assert "zadanie_prehladu" in mcp_server.server.instructions
