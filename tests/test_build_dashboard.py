import json

import scripts.build_dashboard as builder


def test_template_has_data_placeholder():
    assert "/*__DATA__*/null" in builder.TEMPLATE.read_text(encoding="utf-8")


def test_main_embeds_data_safely(tmp_path, monkeypatch):
    out = tmp_path / "index.html"
    monkeypatch.setattr(builder, "OUTPUT", out)
    monkeypatch.setattr(builder, "build_data",
                        lambda: {"as_of": "2026-11-20", "radar": [], "note": "</script><b>x"})
    assert builder.main() == 0
    html = out.read_text(encoding="utf-8")
    assert "/*__DATA__*/null" not in html
    # a "</script>" inside the data must not terminate the page's script block
    assert "<\\/script><b>x" in html
    start = html.index("const DATA = ") + len("const DATA = ")
    payload = html[start:html.index(";\n", start)]
    assert json.loads(payload.replace("<\\/", "</"))["as_of"] == "2026-11-20"
