#!/usr/bin/env python3
"""Pull Google Search Console data for the SEO agent, before Claude runs.

Runs in GitHub Actions. Reads the service-account key from the
GSC_SERVICE_ACCOUNT_JSON environment variable, so the key never reaches the
agent itself; the agent only reads the output file.

Output: .gsc-data/latest.json (gitignored - search figures stay out of this
public repo). Always exits 0 and writes a "status" field, so a missing or
broken key never stops the weekly run.
"""
import datetime as dt
import json
import os
import re
import sys
import urllib.parse

OUT_DIR = ".gsc-data"
OUT = os.path.join(OUT_DIR, "latest.json")
SCOPES = ["https://www.googleapis.com/auth/webmasters.readonly"]
API = "https://searchconsole.googleapis.com"


def write(data):
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    print(f"gsc_pull: status={data.get('status')} -> {OUT}")
    if data.get("detail"):
        print(f"gsc_pull: detail={data['detail']}")
    # Counts only - the figures themselves stay out of the public Actions log.
    for name, win in (data.get("search") or {}).items():
        print(f"gsc_pull: {name} rows: " + ", ".join(
            f"{k}={len(v) if isinstance(v, list) else v}" for k, v in win.items() if k not in ("start", "end")))
    if isinstance(data.get("inspection"), dict):
        verdicts = [v.get("verdict") or v.get("error") for v in data["inspection"].values()]
        print(f"gsc_pull: inspected {len(verdicts)} URLs: " + ", ".join(
            f"{x}={verdicts.count(x)}" for x in sorted(set(map(str, verdicts)))))


def config_property():
    try:
        text = open("seo-agent/config.yml", encoding="utf-8").read()
    except OSError:
        return None
    m = re.search(r'^gsc_property:\s*"([^"]+)"', text, re.M)
    return m.group(1) if m else None


def sitemap_urls():
    try:
        text = open("frontend/sitemap.xml", encoding="utf-8").read()
    except OSError:
        return []
    return re.findall(r"<loc>([^<]+)</loc>", text)


def main():
    raw = os.environ.get("GSC_SERVICE_ACCOUNT_JSON", "").strip()
    prop = config_property()
    if not raw:
        return write({"status": "no_key", "detail": "GSC_SERVICE_ACCOUNT_JSON is empty or not set"})
    if not prop:
        return write({"status": "no_property", "detail": "gsc_property missing in seo-agent/config.yml"})
    try:
        info = json.loads(raw)
    except ValueError:
        return write({"status": "bad_key", "detail": "GSC_SERVICE_ACCOUNT_JSON is not valid JSON"})

    from google.oauth2 import service_account
    from google.auth.transport.requests import AuthorizedSession

    creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
    s = AuthorizedSession(creds)
    site = urllib.parse.quote(prop, safe="")
    out = {"status": "ok", "property": prop, "service_account": info.get("client_email"),
           "pulled_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}

    # Is the property visible to this account at all?
    r = s.get(f"{API}/webmasters/v3/sites")
    if r.status_code != 200:
        return write({"status": "auth_failed", "http": r.status_code, "detail": r.text[:500]})
    sites = [x.get("siteUrl") for x in r.json().get("siteEntry", [])]
    out["sites_visible"] = sites
    if prop not in sites:
        out["status"] = "property_not_shared"
        out["detail"] = ("Add the service account as a user on this Search Console property, "
                         "or fix gsc_property to match one of sites_visible.")
        return write(out)

    end = dt.date.today() - dt.timedelta(days=3)   # GSC data lags ~2-3 days
    windows = {"last_28d": (end - dt.timedelta(days=27), end),
               "prev_28d": (end - dt.timedelta(days=55), end - dt.timedelta(days=28))}
    out["search"] = {}
    for name, (a, b) in windows.items():
        out["search"][name] = {"start": a.isoformat(), "end": b.isoformat()}
        for dims, limit in ((["query"], 250), (["page"], 250), (["query", "page"], 500)):
            body = {"startDate": a.isoformat(), "endDate": b.isoformat(),
                    "dimensions": dims, "rowLimit": limit}
            r = s.post(f"{API}/webmasters/v3/sites/{site}/searchAnalytics/query", json=body)
            key = "+".join(dims)
            out["search"][name][key] = r.json().get("rows", []) if r.status_code == 200 \
                else {"error": r.status_code, "detail": r.text[:300]}

    r = s.get(f"{API}/webmasters/v3/sites/{site}/sitemaps")
    out["sitemaps"] = r.json().get("sitemap", []) if r.status_code == 200 \
        else {"error": r.status_code, "detail": r.text[:300]}

    # Index status of every sitemap URL (URL Inspection quota is 2,000/day per property).
    out["inspection"] = {}
    for url in sitemap_urls()[:100]:
        r = s.post(f"{API}/v1/urlInspection/index:inspect",
                   json={"inspectionUrl": url, "siteUrl": prop})
        if r.status_code == 200:
            res = r.json().get("inspectionResult", {}).get("indexStatusResult", {})
            out["inspection"][url] = {k: res.get(k) for k in
                                      ("verdict", "coverageState", "indexingState",
                                       "lastCrawlTime", "googleCanonical", "userCanonical")}
        else:
            out["inspection"][url] = {"error": r.status_code}
    write(out)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # never break the weekly run
        write({"status": "error", "detail": f"{type(e).__name__}: {e}"[:500]})
    sys.exit(0)
