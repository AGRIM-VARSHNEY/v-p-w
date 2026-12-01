from __future__ import annotations

from fastapi.testclient import TestClient

from lethe.demo import build_demo_app


def test_dashboard_is_served_with_strict_security_headers(tmp_path):
    app, key = build_demo_app(str(tmp_path))
    with TestClient(app) as client:
        r = client.get("/", follow_redirects=False)
        assert r.status_code in (302, 307) and r.headers["location"].endswith("dashboard/")
        page = client.get("/dashboard/")
        assert page.status_code == 200 and "<script src=\"app.js\">" in page.text
        csp = page.headers["content-security-policy"]
        assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp and "unsafe-inline" not in csp
        for asset in ("app.js", "styles.css"):
            res = client.get(f"/dashboard/{asset}")
            assert res.status_code == 200 and res.headers["x-content-type-options"] == "nosniff"
        # No inline script or style anywhere, so the CSP can stay strict.
        assert "<script>" not in page.text and "style=" not in page.text
        # The demo data the dashboard shows.
        h = {"x-lethe-key": key}
        assert client.get("/v1/me", headers=h).json()["name"] == "Acme AI (demo)"
        assert len(client.get("/v1/deletions", headers=h).json()["jobs"]) == 3


def test_dashboard_js_never_renders_server_data_as_html():
    from pathlib import Path

    import lethe

    js = (Path(lethe.__file__).parent / "dashboard" / "app.js").read_text()
    for risky in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert risky not in js, risky
