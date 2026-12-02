#!/usr/bin/env python3
"""AI Search demand map / TAM, built on Google Search Console + Ahrefs.

Adapted from Mike King's method (iPullRank, "AI Search Needs a Total Addressable
Market", Dec 2026), with Profound's prompt volumes swapped for first-party GSC data
and Ahrefs keyword volumes. Stdlib only.

  python3 tam.py portfolio --gsc <classified.csv|queries.csv> [--prompts extra.txt] --out <dir>
  python3 tam.py build --gsc <classified.csv|queries.csv> --entities entities.txt \
        --ahrefs <ahrefs export(s)> --months 6 --client "Name" --out <dir> \
        [--prompts extra.txt] [--fanout fanout.csv] [--floor-entity "label"]

entities.txt: one multi-word entity per line; "variant => canonical" merges synonyms.
Ahrefs: Keywords Explorer export (UTF-16 TSV or CSV) or a hand CSV keyword,volume,aio.
fanout.csv (optional, any source): prompt,fanout_query.
"""
import argparse, csv, html, io, itertools, json, math, os, re, statistics, sys
from collections import defaultdict

AI_BUCKETS = {"Conversational", "Pivot", "Tracker probe", "Long, uncategorised", "Agent harness"}
STOP = {"the", "a", "an", "of", "for", "to", "in", "and", "or", "on", "with", "is", "are", "vs", "my", "your"}


def norm_tokens(s):
    toks = re.findall(r"[a-z0-9]+", s.lower())
    out = []
    for t in toks:
        if len(t) > 3 and t.endswith("ies"):
            t = t[:-3] + "y"
        elif len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
            t = t[:-1]
        out.append(t)
    return out


def key_tokens(s):
    return frozenset(t for t in norm_tokens(s) if t not in STOP)


def num(x):
    try:
        return float(str(x).replace(",", "").replace("%", "").strip() or 0)
    except ValueError:
        return 0.0


def read_table(path):
    raw = open(path, "rb").read()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):  # Ahrefs exports are UTF-16 with a BOM
        text = raw.decode("utf-16")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeError:
            text = raw.decode("latin-1")
    first = text.splitlines()[0] if text else ""
    delim = "\t" if first.count("\t") > first.count(",") else ","
    return list(csv.DictReader(io.StringIO(text), delimiter=delim))


def col(row, *names):
    low = {k.lower().strip(): v for k, v in row.items() if k}
    for n in names:
        if n in low:
            return low[n]
    return None


def load_gsc(path):
    rows = []
    for r in read_table(path):
        q = col(r, "query", "top queries", "keyword")
        if not q:
            continue
        bucket = col(r, "bucket") or ""
        words = len(q.split())
        is_ai = bucket in AI_BUCKETS if bucket else words >= 7
        rows.append({"q": q, "imp": num(col(r, "impressions")), "clk": num(col(r, "clicks")),
                     "pos": num(col(r, "position")), "ai": is_ai, "tok": key_tokens(q)})
    return rows


def load_prompts(path):
    if not path:
        return []
    return [l.strip() for l in open(path, encoding="utf-8") if l.strip() and not l.startswith("#")]


def load_entities(path):
    ents, alias = [], {}
    for line in open(path, encoding="utf-8"):
        line = line.strip().lower()
        if not line or line.startswith("#"):
            continue
        if "=>" in line:
            v, c = [x.strip() for x in line.split("=>", 1)]
            alias[v] = c
            if c not in ents:
                ents.append(c)
        elif line not in ents:
            ents.append(line)
    return ents, alias


def load_ahrefs(paths):
    vol = {}
    for p in paths:
        for r in read_table(p):
            k = col(r, "keyword")
            if not k:
                continue
            feats = (col(r, "serp features") or "").lower()
            aio = col(r, "aio", "ai overview")
            has_aio = (str(aio).strip().lower() in ("1", "true", "yes", "y")) if aio is not None else ("ai overview" in feats)
            mv = col(r, "matching_volume", "matching terms volume")
            vol[" ".join(norm_tokens(k))] = {"volume": num(col(r, "volume", "search volume")), "aio": has_aio,
                                             "matching": num(mv) if mv not in (None, "") else None}
    return vol


def pair_kw(x, y):
    """Google-searchable string for a pair: x then y, repeated words dropped
    ("ecommerce fulfillment" + "fulfillment company" -> "ecommerce fulfillment company")."""
    seen, out = set(), []
    for t in (x + " " + y).split():
        if t not in seen:
            seen.add(t); out.append(t)
    return " ".join(out)


def matches(ent_tok, text_tok):
    return bool(ent_tok) and ent_tok <= text_tok


def portfolio_items(gsc, extra):
    items = [{"text": r["q"], "imp": r["imp"], "src": "gsc"} for r in gsc if r["ai"]]
    items += [{"text": p, "imp": 0, "src": "tracked"} for p in extra]
    for it in items:
        it["tok"] = key_tokens(it["text"])
    return items


def cmd_portfolio(a):
    gsc = load_gsc(a.gsc)
    items = portfolio_items(gsc, load_prompts(a.prompts))
    os.makedirs(a.out, exist_ok=True)
    p = os.path.join(a.out, "portfolio.txt")
    with open(p, "w", encoding="utf-8") as f:
        for it in sorted(items, key=lambda x: -x["imp"]):
            f.write(it["text"] + "\n")
    print(f"portfolio: {len(items)} prompts ({sum(1 for i in items if i['src']=='gsc')} from GSC) -> {p}")


def svg_scatter(roots, xkey, ykey):
    W, H, P = 760, 480, 56
    pts = [r for r in roots]
    xs = [r[xkey] for r in pts if r[xkey] > 0] or [1]
    ys = [r[ykey] for r in pts if r[ykey] > 0] or [1]
    lx = lambda v: math.log10(max(v, 1))
    x0, x1 = 0, max(lx(max(xs)) * 1.05, 1)
    y0, y1 = 0, max(lx(max(ys)) * 1.05, 1)
    sx = lambda v: P + (lx(v) - x0) / (x1 - x0) * (W - 2 * P)
    sy = lambda v: H - P - (lx(v) - y0) / (y1 - y0) * (H - 2 * P)
    mx = statistics.median(xs); my = statistics.median(ys)
    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="Entity map">',
           f'<line x1="{sx(mx):.0f}" y1="{P}" x2="{sx(mx):.0f}" y2="{H-P}" class="med"/>',
           f'<line x1="{P}" y1="{sy(my):.0f}" x2="{W-P}" y2="{sy(my):.0f}" class="med"/>',
           f'<line x1="{P}" y1="{H-P}" x2="{W-P}" y2="{H-P}" class="ax"/><line x1="{P}" y1="{P}" x2="{P}" y2="{H-P}" class="ax"/>',
           f'<text x="{W/2}" y="{H-14}" class="lab" text-anchor="middle">AI signal: AI-style GSC impressions on queries containing the entity (log)</text>',
           f'<text x="16" y="{H/2}" class="lab" transform="rotate(-90 16 {H/2})" text-anchor="middle">Google search volume, Ahrefs (log)</text>',
           f'<text x="{W-P-4}" y="{P+14}" class="q" text-anchor="end">Dual-value</text>',
           f'<text x="{P+6}" y="{P+14}" class="q">Classic-only</text>',
           f'<text x="{W-P-4}" y="{H-P-8}" class="q" text-anchor="end">Conversational-only</text>',
           f'<text x="{P+6}" y="{H-P-8}" class="q">Dormant</text>']
    mp = max([r["prompts"] for r in pts] or [1]) or 1
    for r in sorted(pts, key=lambda r: -r["prompts"]):
        rad = 4 + 14 * math.sqrt(r["prompts"] / mp)
        cx, cy = sx(r[xkey]) if r[xkey] > 0 else P, sy(r[ykey]) if r[ykey] > 0 else H - P
        share = r["owned_share"]
        op = 0.25 + 0.75 * min(share, 1)
        hollow = r[ykey] <= 0 or r[xkey] <= 0
        fill = "none" if hollow else "var(--dot)"
        out.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{rad:.1f}" fill="{fill}" fill-opacity="{op:.2f}" stroke="var(--dot)" stroke-width="1.2"><title>{html.escape(r["entity"])}: {int(r[ykey]):,} searches/mo, {int(r[xkey]):,} AI-style imp, {r["prompts"]} prompts, imp share {share:.0%}</title></circle>')
    for r in sorted(pts, key=lambda r: -(r["prompts"] + r[ykey] / 1e4))[:12]:
        cx, cy = sx(r[xkey]) if r[xkey] > 0 else P, sy(r[ykey]) if r[ykey] > 0 else H - P
        right = cx > W * 0.7
        out.append(f'<text x="{cx-8 if right else cx+8:.0f}" y="{cy-6:.0f}" class="pt" text-anchor="{"end" if right else "start"}">{html.escape(r["entity"])}</text>')
    out.append("</svg>")
    return "\n".join(out)


def svg_bars(pairs):
    pairs = [p for p in pairs if p["volume"] > 0][:12]
    if not pairs:
        return "<p class='muted'>No pair volumes from Ahrefs yet.</p>"
    W, rowh = 760, 28
    H = rowh * len(pairs) + 20
    mv = max(p["volume"] for p in pairs)
    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="Entity pairs">']
    for i, p in enumerate(pairs):
        y = 10 + i * rowh
        w = (W - 360) * p["volume"] / mv
        out.append(f'<text x="290" y="{y+17}" class="pt" text-anchor="end">{html.escape(p["pair"])}</text>'
                   f'<rect x="300" y="{y+4}" width="{w:.0f}" height="18" rx="3" fill="var(--dot)"/>'
                   f'<text x="{306+w:.0f}" y="{y+17}" class="pt">{int(p["volume"]):,}</text>')
    out.append("</svg>")
    return "\n".join(out)


def cmd_build(a):
    gsc = load_gsc(a.gsc)
    ents, alias = load_entities(a.entities)
    vol = load_ahrefs(a.ahrefs or [])
    items = portfolio_items(gsc, load_prompts(a.prompts))
    ent_tok = {e: key_tokens(e) for e in ents}
    alias_tok = defaultdict(list)
    for v, c in alias.items():
        alias_tok[c].append(key_tokens(v))

    def hit(e, tok):
        return matches(ent_tok[e], tok) or any(matches(t, tok) for t in alias_tok[e])

    # fan-out centrality (optional)
    fan = defaultdict(set)
    if a.fanout:
        for r in read_table(a.fanout):
            pr, fq = col(r, "prompt"), col(r, "fanout_query", "fanout", "query")
            if pr and fq:
                ft = key_tokens(fq)
                for e in ents:
                    if hit(e, ft):
                        fan[e].add(pr.strip().lower())

    # per-entity stats
    stats = {}
    for e in ents:
        touching = [i for i, it in enumerate(items) if hit(e, it["tok"])]
        g = [r for r in gsc if hit(e, r["tok"])]
        imp = sum(r["imp"] for r in g)
        ai_imp = sum(r["imp"] for r in g if r["ai"])
        clk = sum(r["clk"] for r in g)
        pos = (sum(r["pos"] * r["imp"] for r in g) / imp) if imp else 0
        v = vol.get(" ".join(norm_tokens(e)), {"volume": 0, "aio": False, "matching": None})
        exact_forms = {ent_tok[e]} | set(alias_tok[e])
        exact_imp = sum(r["imp"] for r in g if r["tok"] in exact_forms)
        share = min(exact_imp / a.months / v["volume"], 1.0) if v["volume"] else 0.0
        phrase_mode = v.get("matching") is not None
        stats[e] = {"entity": e, "prompts": len(touching), "touch": set(touching), "gsc_impressions": imp,
                    "ai_impressions": ai_imp, "gsc_clicks": clk, "avg_position": round(pos, 1),
                    "volume": (v["matching"] if v.get("matching") is not None else v["volume"]), "head_volume": v["volume"],
                    "exact_impressions": exact_imp, "aio": v["aio"], "owned_share": share,
                    "fanout_centrality": len(fan[e]), "has_volume": " ".join(norm_tokens(e)) in vol}

    # containment de-dup -> roots (King step A)
    norm_label = {e: " ".join(norm_tokens(e)) for e in ents}
    roots = []
    for e in ents:
        contained = any(o != e and re.search(r"\b" + re.escape(norm_label[o]) + r"\b", norm_label[e]) for o in ents)
        if not contained:
            roots.append(e)

    # pairs: root pairs co-occurring in >= 2 portfolio prompts
    pairs = []
    for x, y in itertools.combinations(roots, 2):
        co = stats[x]["touch"] & stats[y]["touch"]
        if len(co) >= 2:
            pk_options = [pair_kw(x, y), pair_kw(y, x)]
            pv = next((vol[" ".join(norm_tokens(k))] for k in pk_options if " ".join(norm_tokens(k)) in vol), {"volume": 0, "aio": False})
            pairs.append({"pair": f"{x} + {y}", "keyword": pk_options[0], "prompts": len(co), "volume": pv["volume"]})
    pairs.sort(key=lambda p: (-p["volume"], -p["prompts"]))

    R = [stats[e] for e in roots]

    phrase = any(x.get("matching") is not None for x in vol.values())

    def tam(rows, pair_rows):
        """low / mid / high. Exact mode (Ahrefs head-term volumes, no overlap): low = largest root,
        mid = sum of roots, high = roots + pair terms. Phrase mode (matching-terms volumes, overlapping,
        as in King): low = largest root, mid = sum of roots minus pair volumes, high = sum of roots."""
        s_roots = sum(r["volume"] for r in rows)
        s_pairs = sum(p["volume"] for p in pair_rows)
        fl_row = None
        if a.floor_entity and a.floor_entity.lower() in stats:
            fl_row = stats[a.floor_entity.lower()]
        elif rows:
            fl_row = max(rows, key=lambda r: r["volume"])
        fl = fl_row["volume"] if fl_row else 0
        if phrase:
            return fl, max(s_roots - s_pairs, fl), s_roots, (fl_row["entity"] if fl_row else "")
        return fl, s_roots, s_roots + s_pairs, (fl_row["entity"] if fl_row else "")

    root_set = set(roots)
    aio_roots = [r for r in R if r["aio"]]
    aio_names = {r["entity"] for r in aio_roots}
    aio_pairs = [p for p in pairs if all(x in aio_names for x in p["pair"].split(" + "))]
    c_fl, c_ref, c_up, c_fle = tam(R, pairs)
    a_fl, a_ref, a_up, a_fle = tam(aio_roots, aio_pairs)
    tot_imp = sum(r["gsc_impressions"] for r in R) / a.months
    hv = sum(r["head_volume"] for r in R)
    vis_w = (sum(r["head_volume"] * r["owned_share"] for r in R) / hv) if hv else 0

    # quadrants at medians (King view 1)
    xs = [r["ai_impressions"] for r in R if r["ai_impressions"] > 0] or [0]
    ys = [r["volume"] for r in R if r["volume"] > 0] or [0]
    mx, my = statistics.median(xs), statistics.median(ys)
    for r in R:
        hx, hy = r["ai_impressions"] > mx, r["volume"] > my
        r["quadrant"] = "Dual-value" if hx and hy else "Conversational-only" if hx else "Classic-only" if hy else "Dormant"

    os.makedirs(a.out, exist_ok=True)
    fields = ["entity", "quadrant", "prompts", "volume", "head_volume", "aio", "exact_impressions", "gsc_impressions", "ai_impressions",
              "gsc_clicks", "avg_position", "owned_share", "fanout_centrality", "has_volume"]
    with open(os.path.join(a.out, "roots.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore"); w.writeheader()
        for r in sorted(R, key=lambda r: (-r["volume"], -r["prompts"])):
            w.writerow({**r, "owned_share": f"{r['owned_share']:.3f}"})
    with open(os.path.join(a.out, "pairs.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["pair", "keyword", "prompts", "volume"]); w.writeheader(); w.writerows(pairs)
    missing = [e for e in ents + [p["keyword"] for p in pairs] if " ".join(norm_tokens(e)) not in vol]
    with open(os.path.join(a.out, "ahrefs_lookup.txt"), "w") as f:
        f.write("\n".join(missing) + ("\n" if missing else ""))

    summary = [
        ("Portfolio prompts", len(items), "AI-style GSC queries (classifier buckets or 7+ words) plus tracked prompts"),
        ("Entities / roots / pairs", f"{len(ents)} / {len(roots)} / {len(pairs)}", "Roots = entities not containing another entity; pairs = roots in 2+ prompts together"),
        ("Volume mode", "phrase" if phrase else "exact", ("phrase-match: Ahrefs matching-terms volumes, overlaps removed" if phrase else "exact head terms: Ahrefs volume per root, pair terms added on top")),
        ("Classic TAM low", int(c_fl), f"Largest single root ({c_fle}), Google searches/mo"),
        ("Classic TAM mid", int(c_ref), "The working number" ),
        ("Classic TAM high", int(c_up), ""),
        ("AI-exposed TAM low", int(a_fl), f"Same, only roots whose Google SERP shows an AI Overview ({a_fle})"),
        ("AI-exposed TAM mid", int(a_ref), "Searches/mo where an AI Overview answers before the links"),
        ("AI-exposed TAM high", int(a_up), ""),
        ("AI-exposed share of classic", f"{(a_ref / c_ref if c_ref else 0):.0%}", "AI-exposed mid / classic mid"),
        ("Site impressions on root queries", int(tot_imp), f"GSC, per month, averaged over {a.months} months"),
        ("Head-term impression share", f"{vis_w:.1%}", "GSC monthly impressions on the exact root query / Ahrefs volume, capped at 100%, volume-weighted. Below ~100% = searches where the site never appeared"),
        ("Roots missing Ahrefs volume", sum(1 for r in R if not r["has_volume"]), "Look these up (ahrefs_lookup.txt) before sharing numbers"),
    ]
    with open(os.path.join(a.out, "tam_summary.csv"), "w", newline="") as f:
        w = csv.writer(f); w.writerow(["metric", "value", "definition"]); w.writerows(summary)

    # report.html
    def fmt(v):
        return f"{v:,}" if isinstance(v, int) else html.escape(str(v))
    rows_html = "".join(
        f"<tr><td>{html.escape(r['entity'])}</td><td>{r['quadrant']}</td><td>{r['prompts']}</td><td>{int(r['volume']):,}</td>"
        f"<td>{'yes' if r['aio'] else ''}</td><td>{int(r['ai_impressions']):,}</td><td>{int(r['gsc_impressions']):,}</td>"
        f"<td>{r['avg_position'] or ''}</td><td>{r['owned_share']:.0%}</td><td>{r['fanout_centrality'] or ''}</td></tr>"
        for r in sorted(R, key=lambda r: (-r["volume"], -r["prompts"])))
    sum_html = "".join(f"<tr><td>{html.escape(m)}</td><td class='n'>{fmt(v)}</td><td class='muted'>{html.escape(d)}</td></tr>" for m, v, d in summary)
    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>AI Search Demand Map</title><style>
:root{{--bg:#fff;--fg:#1a1a1a;--mut:#666;--line:#ddd;--dot:#7a5af8}}
@media (prefers-color-scheme:dark){{:root:not([data-theme="light"]){{--bg:#141414;--fg:#eee;--mut:#9a9a9a;--line:#333;--dot:#a48bff}}}}
:root[data-theme="dark"]{{--bg:#141414;--fg:#eee;--mut:#9a9a9a;--line:#333;--dot:#a48bff}}
body{{background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif;max-width:980px;margin:0 auto;padding:24px 16px}}
h1{{font-size:24px;margin:0 0 4px}}h2{{font-size:18px;margin:32px 0 8px}}.muted{{color:var(--mut)}}
table{{border-collapse:collapse;width:100%;font-size:13px}}td,th{{border-bottom:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top}}
.n{{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}}.wrap{{overflow-x:auto}}
svg{{width:100%;height:auto}}svg text{{fill:var(--fg);font-size:11px}}svg .lab{{fill:var(--mut);font-size:12px}}svg .q{{fill:var(--mut);font-size:12px;font-weight:600}}
svg .med{{stroke:var(--line);stroke-dasharray:4 4}}svg .ax{{stroke:var(--mut)}}
</style></head><body>
<h1>{html.escape(a.client)}: AI Search demand map</h1>
<p class="muted">Search Console ({a.months} months) + Ahrefs volumes. Method adapted from Mike King (iPullRank). Prompt volume is not available from Google; the AI axis uses this site's own AI-style queries.</p>
<h2>The numbers</h2><div class="wrap"><table>{sum_html}</table></div>
<h2>Entity map</h2><p class="muted">Bubble size = portfolio prompts touching the entity. Darker = higher head-term impression share. Hollow = missing one axis. Dashed lines at medians.</p>{svg_scatter(R, "ai_impressions", "volume")}
<h2>Entity pairs</h2><p class="muted">Ahrefs volume for searches that contain both roots.</p>{svg_bars(pairs)}
<h2>Root entities</h2><div class="wrap"><table><tr><th>Entity</th><th>Quadrant</th><th>Prompts</th><th>Volume/mo</th><th>AIO</th><th>AI-style imp</th><th>GSC imp</th><th>Avg pos</th><th>Imp share</th><th>Fan-out</th></tr>{rows_html}</table></div>
</body></html>"""
    open(os.path.join(a.out, "report.html"), "w", encoding="utf-8").write(page)
    print(json.dumps({m: v for m, v, _ in summary}, indent=1, default=str))
    print(f"-> {a.out}/report.html, roots.csv, pairs.csv, tam_summary.csv, ahrefs_lookup.txt ({len(missing)} labels need Ahrefs volume)")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("portfolio"); p.add_argument("--gsc", required=True); p.add_argument("--prompts"); p.add_argument("--out", required=True)
    b = sub.add_parser("build")
    b.add_argument("--gsc", required=True); b.add_argument("--entities", required=True)
    b.add_argument("--ahrefs", nargs="*"); b.add_argument("--prompts"); b.add_argument("--fanout")
    b.add_argument("--months", type=float, default=6); b.add_argument("--client", default="Client")
    b.add_argument("--floor-entity"); b.add_argument("--out", required=True)
    a = ap.parse_args()
    cmd_portfolio(a) if a.cmd == "portfolio" else cmd_build(a)


if __name__ == "__main__":
    main()
