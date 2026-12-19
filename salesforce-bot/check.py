"""Abgleich: Gibt es die Firmen aus dem Leadgenerator schon als Account in Salesforce, und darf man sie kontaktieren?

Für jede Firma wird die Salesforce-Suche geöffnet (wie ein Mensch) und die Account-Tabelle der Trefferseite gelesen:
Firmenstatus, Kundenkontaktsperre, Account-Sperre, VIS ID, Debitoren-Nr. Nur lesen, es wird nichts verändert.
"""
import base64
import json
import re
from datetime import date, datetime
from urllib.parse import quote, unquote

import sf

LEGAL = {
    "gmbh", "ag", "kg", "ohg", "ug", "ek", "mbh", "co", "und", "inh", "inhaber", "gbr", "se", "kgaa", "ltd",
    "eg", "ev", "stiftung", "haftungsbeschraenkt", "cokg", "gmbhcokg", "the", "der", "die", "das",
}

# Account-Tabelle der Trefferseite: Zellen nach Spaltenposition (die Tabelle hat keine data-label-Attribute)
ACCOUNTS_JS = "() => {" + sf.DEEP + """
  for (const t of deepAll("table[role='grid']")) {
    const heads = deepAll('thead th', t).map((h) => (h.getAttribute('title') || h.innerText || '').trim());
    if (!heads.some((h) => /^accountname$/i.test(h))) continue;
    return deepAll('tbody tr', t).map((tr) => {
      const cells = [...tr.children];
      const off = cells.length - heads.length;
      const o = {};
      heads.forEach((h, i) => { const c = cells[i + off]; if (c && h) o[h] = cellVal(c); });
      const a = deepAll("a[href*='/lightning/r/']", tr)[0];
      o.__href = a ? a.getAttribute('href') : '';
      o.__text = tr.innerText.trim();
      return o;
    });
  }
  return null;
}"""

DETAIL_JS = "() => {" + sf.DEEP + """
  const out = {};
  deepAll('records-record-layout-item, lightning-output-field').forEach((el) => {
    const l = deepAll('.test-id__field-label, .slds-form-element__label', el)[0];
    const v = deepAll('.test-id__field-value, .slds-form-element__control', el)[0];
    if (l && v) out[l.innerText.trim()] = v.innerText.trim();
  });
  deepAll('records-highlights-details-item').forEach((el) => {
    const parts = (el.innerText || '').split('\\n').map((x) => x.trim()).filter(Boolean);
    if (parts.length > 1 && !(parts[0] in out)) out[parts[0]] = parts.slice(1).join(' ');
  });
  return out;
}"""

LINES_JS = """() => {
  const INLINE = /^(SPAN|A|B|I|EM|STRONG|ABBR|SMALL|LABEL|LIGHTNING-FORMATTED-TEXT|LIGHTNING-FORMATTED-DATE-TIME|LIGHTNING-BASE-FORMATTED-TEXT|LIGHTNING-RELATIVE-DATE-TIME|LIGHTNING-FORMATTED-URL)$/;
  const out = [];
  const walk = (n) => {
    if (n.nodeType === 3) { out.push(n.textContent); return; }
    if (n.nodeType === 11) { n.childNodes.forEach(walk); return; }
    if (n.nodeType !== 1 || /^(SCRIPT|STYLE)$/.test(n.tagName)) return;
    if (n.tagName === 'SLOT') { const a = n.assignedNodes({ flatten: true }); (a.length ? a : [...n.childNodes]).forEach(walk); return; }
    const block = !INLINE.test(n.tagName);
    if (block) out.push('\\n');
    if (n.shadowRoot) walk(n.shadowRoot); else n.childNodes.forEach(walk);
    if (block) out.push('\\n');
  };
  walk(document.body);
  return out.join('').split('\\n').map((x) => x.replace(/\\s+/g, ' ').trim()).filter(Boolean);
}"""

LINES_LINKS_JS = LINES_JS.replace(
    "const block = !INLINE.test(n.tagName);",
    "if (n.tagName === 'A' && n.getAttribute('href')) out.push('\\n§LINK§' + n.getAttribute('href') + '\\n');\n    const block = !INLINE.test(n.tagName);")

PAGE_TEXT_JS = """() => {
  const walk = (n) => {
    if (n.nodeType === 3) return n.textContent;
    if (n.nodeType === 1 && /^(SCRIPT|STYLE)$/.test(n.tagName)) return '';
    let t = n.shadowRoot ? walk(n.shadowRoot) : '';
    for (const c of n.childNodes) t += ' ' + walk(c);
    return t;
  };
  return walk(document.body);
}"""

APP_NAME = "LKM_AnwendungVertrieb"

DESCRIBE_JS = "() => {" + sf.DEEP + """
  const txt = (e) => (e.innerText || e.getAttribute('aria-label') || e.title || '').trim();
  const out = { url: location.href.split('#')[0], title: document.title };
  out.hinweise = deepAll('*').filter((e) => !e.children.length && !/^(SCRIPT|STYLE)$/.test(e.tagName) && /Ergebnis/i.test(e.innerText || '')).map((e) => e.innerText.trim()).slice(0, 5);
  out.tabellen = deepAll("table, [role='grid']").map((t) => ({
    tag: t.tagName.toLowerCase(), role: t.getAttribute('role'),
    kopf: deepAll('thead th', t).map((h) => (h.getAttribute('title') || h.innerText || '').trim()).filter(Boolean).slice(0, 25),
    zeilen: deepAll('tbody tr', t).length,
  }));
  out.ersteZeilen = deepAll("table[role='grid'] tbody tr").slice(0, 3).map((tr) =>
    deepAll('[data-label]', tr).map((c) => [c.getAttribute('data-label'), cellVal(c)]));
  out.filter = deepAll('select, input, textarea, button[role=combobox], lightning-combobox').map((e) => ({
    tag: e.tagName.toLowerCase(), typ: e.type || '',
    label: (e.labels && e.labels[0] ? e.labels[0].innerText : '') || e.getAttribute('aria-label') || e.getAttribute('placeholder') || e.getAttribute('name') || '',
    wert: e.type === 'checkbox' ? !!e.checked : (e.value || ''),
    optionen: e.tagName === 'SELECT' ? [...e.options].map((o) => o.text) : undefined,
  })).slice(0, 40);
  out.knoepfe = deepAll('button, a').map(txt).filter((t) => /anwenden|standard|filter|alle anzeigen|zurücksetzen|accounts/i.test(t)).slice(0, 20);
  return out;
}"""


def search_url(term):
    """Adresse der Salesforce-Suche (Account-Trefferseite) für einen Suchbegriff."""
    payload = {
        "componentDef": "forceSearch:searchPageDesktop",
        "attributes": {
            "term": term, "scopeMap": {"type": "TOP_RESULTS"},
            "context": {"FILTERS": {}, "searchSource": "ASSISTANT_DIALOG", "disableIntentQuery": False,
                        "disableSpellCorrection": False,
                        "debugInfo": {"appName": APP_NAME, "appType": "Standard", "appNamespace": "c",
                                      "location": "force:objectHomeDesktop", "sobjectType": "Account"}},
            "groupId": "DEFAULT",
        },
        "state": {},
    }
    raw = base64.b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode()
    return f"{sf.sf_url()}/one/one.app#{quote(raw, safe='')}"


OPTIONS_JS = "() => {" + sf.DEEP + """
  return deepAll("[role='option'], lightning-base-combobox-item").map((e) => ({
    text: (e.innerText || '').trim().replace(/\\s+/g, ' '),
    ausgewaehlt: e.getAttribute('aria-selected') === 'true' || e.classList.contains('slds-is-selected'),
  })).filter((o) => o.text);
}"""


def combobox_info(page, label):
    """Öffnet ein Auswahlfeld der Filterleiste und liest aktuellen Wert und alle Optionen (nur zur Analyse)."""
    out = {}
    try:
        btn = page.get_by_role("combobox", name=re.compile(label, re.I)).first
        if btn.count() == 0:
            btn = page.locator("button").filter(has_text=re.compile(label, re.I)).first
        out["aktuell"] = (btn.inner_text(timeout=3000) or "").strip().replace("\n", " ")[:80]
        btn.click(timeout=5000)
        page.wait_for_timeout(1500)
        out["optionen"] = page.evaluate(OPTIONS_JS)
        page.keyboard.press("Escape")
        page.wait_for_timeout(500)
    except Exception as e:
        out["fehler"] = str(e).strip().splitlines()[0][:150] if str(e).strip() else type(e).__name__
    return out


def decode_fragment(url):
    """Salesforce-Suchadresse (Teil nach '#') -> lesbares JSON. Hilft zu verstehen, wie Filter kodiert werden."""
    try:
        frag = unquote(url.split("#", 1)[1])
        return json.loads(base64.b64decode(frag + "=" * (-len(frag) % 4)))
    except Exception:
        return None


def _describe(page, label):
    rep = page.evaluate(DESCRIBE_JS)
    rep["stufe"] = label
    rep["adresse_dekodiert"] = decode_fragment(page.url)
    # Spaltenbreiten-Regler sind Rauschen
    rep["filter"] = [f for f in rep.get("filter", []) if "Spaltenbreite" not in (f.get("label") or "")]
    return rep


def diagnose_search(term, headed=False, log=print):
    """Öffnet die Suche, wechselt zur Account-Trefferseite und wendet einen PLZ-Filter an. Beschreibt jede Stufe
    (Spalten, Filter, Trefferzahl, dekodierte Adresse). Eingabe: 'Suchbegriff; PLZ-Anfang'. Nur lesen."""
    if not sf.STATE.exists():
        raise sf.NeedLogin("Noch nicht eingeloggt.")
    term, _, plz = (x.strip() for x in term.partition(";"))
    plz = plz or (re.sub(r"\D", "", term) or "704")
    out = {}
    with sf.sync_playwright() as p:
        browser, ctx = sf._session(p, headed)
        try:
            page = ctx.new_page()
            url = search_url(term)
            log(f"Öffne Suche nach „{term}“ ...")
            page.goto(url)
            page.wait_for_timeout(7000)
            sf.skip_passkey_prompt(page, url, log)
            sf.SHOTS.mkdir(exist_ok=True)
            out["1_beste_ergebnisse"] = _describe(page, "Beste Ergebnisse")
            page.screenshot(path=str(sf.SHOTS / "suche.png"), full_page=True)
            log("Wechsle zur Account-Trefferseite ...")
            try:
                page.get_by_role("link", name=re.compile(r"Mehr anzeigen.*Accounts", re.I | re.S)).first.click(timeout=8000)
                page.wait_for_timeout(7000)
                out["2_account_seite"] = _describe(page, "Account-Trefferseite")
                page.screenshot(path=str(sf.SHOTS / "suche_accounts.png"), full_page=True)
            except Exception as e:
                out["2_account_seite"] = {"fehler": "Wechsel nicht möglich: " + str(e).strip().splitlines()[0][:150]}
                return out
            log(f"Setze PLZ-Filter {plz} ...")
            try:
                box = page.get_by_label(re.compile(r"^PLZ", re.I)).first
                box.fill(plz, timeout=6000)
                page.get_by_role("button", name=re.compile(r"Anwenden", re.I)).first.click(timeout=6000)
                page.wait_for_timeout(7000)
                out["3_mit_plz_filter"] = _describe(page, f"PLZ-Filter {plz}")
                page.screenshot(path=str(sf.SHOTS / "suche_plz.png"), full_page=True)
                out["4_auswahlfelder"] = {name: combobox_info(page, name) for name in ("Firmenstatus", "Kunden Kontaktsperre")}
            except Exception as e:
                out["3_mit_plz_filter"] = {"fehler": "Filter nicht bedienbar: " + str(e).strip().splitlines()[0][:150]}
            return out
        finally:
            browser.close()


def tokens(name):
    s = (name or "").lower().replace("ß", "ss")
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue")):
        s = s.replace(a, b)
    return [t for t in re.findall(r"[a-z0-9]+", s) if t not in LEGAL and (len(t) > 1 or t.isdigit())]


def name_score(a, b):
    ta, tb = set(tokens(a)), set(tokens(b))
    inter = len(ta & tb)
    if not ta or not tb or not inter:
        return 0.0
    short = min(len(ta), len(tb))
    if short == 1:
        return 1.0 if ta == tb else 0.0
    if inter == short:
        return 0.9  # alle Wörter des kürzeren Namens stecken im längeren
    return inter / len(ta | tb)


def phone_match(a, b):
    da, db = re.sub(r"\D", "", a or ""), re.sub(r"\D", "", b or "")
    return len(da) >= 6 and len(db) >= 6 and da[-7:] == db[-7:]


def search_terms(name):
    # Suchbegriff mit der Originalschreibweise (Umlaute), damit Salesforce ihn findet
    toks = [t for t in re.findall(r"[a-zäöüß0-9]+", (name or "").lower()) if t not in LEGAL and (len(t) > 1 or t.isdigit())]
    terms = [" ".join(toks[:4])]
    if len(toks) > 2:
        terms.append(" ".join(toks[:2]))
    if toks and len(toks[0]) >= 4:
        terms.append(toks[0])  # zuletzt nur das erste Wort (meist die Marke), die Namensprüfung filtert danach
    return [t for t in dict.fromkeys(terms) if t]


def pick_matches(lead, rows):
    """Passende Zeilen aus den Suchergebnissen, beste zuerst. Gibt (score, zeile) zurück."""
    found = []
    for r in rows:
        score = name_score(lead.get("name", ""), r.get("Accountname", ""))
        plz_same = bool(lead.get("plz")) and r.get("PLZ (Rechnungsanschrift)", "").strip() == lead["plz"]
        if score >= 0.6:
            found.append((score + (0.3 if plz_same else 0), r, "gleich"))
        elif plz_same and score >= 0.3:
            found.append((score, r, "aehnlich"))  # gleiche PLZ, ähnlicher Name: könnte derselbe Betrieb sein
    found.sort(key=lambda x: -x[0])
    return found


def truthy(v):
    return str(v or "").strip().lower() in ("ja", "true", "wahr", "x", "1", "yes")


def interpret(row):
    """Account-Zeile -> (Status, Hinweistext).
    vergeben = gesperrt (Kundenkontaktsperre oder Account-Sperre-Status) | kunde = Firmenstatus Kunde
    ruhend = Ex-Kunde/inaktiv | potenzial = Potenzial, nicht gesperrt | unklar.
    Die Debitoren-Nr. ist NUR eine Information, keine Sperre."""
    firmenstatus = (row.get("Firmenstatus") or "").strip()
    sperre = truthy(row.get("Kunden Kontaktsperre"))
    acc_sperre = (row.get("Account Sperre Status") or "").strip()
    debitor = (row.get("Debitoren-Nr.") or "").strip()
    vis = (row.get("VIS ID") or "").strip()
    facts = (f"Firmenstatus: {firmenstatus or '–'} · Kontaktsperre: {'JA' if sperre else 'nein'}"
             f" · Sperre-Status: {acc_sperre or '–'} · Debitor: {debitor or '–'} · VIS: {vis or '–'}")
    unlocked = re.fullmatch(r"(keine( sperre)?|nicht gesperrt|-+|ok|aktiv|frei|nein|entsperrt)", acc_sperre.lower())
    locked = sperre or (acc_sperre and not unlocked)  # unbekannte Sperre-Werte lieber als gesperrt behandeln
    if locked:
        return "vergeben", "GESPERRT, nicht kontaktieren. " + facts
    if re.search(r"\bex\b|ex-|inaktiv|ehemal", firmenstatus, re.I) and not re.search(r"^kunde", firmenstatus, re.I):
        return "ruhend", "Ehemaliger oder inaktiver Kunde, nicht gesperrt. " + facts
    if re.search(r"kunde|aktiv|debitor", firmenstatus, re.I):
        return "kunde", "Bestandskunde, nicht gesperrt. " + facts
    if re.search(r"potenzial|interessent|lead|neu", firmenstatus, re.I):
        return "potenzial", "Account vorhanden (Potenzial), nicht gesperrt. " + facts
    return "unklar", "Status nicht eindeutig. " + facts


HIST_JS = "() => {" + sf.DEEP + """
  const out = [];
  for (const t of deepAll("table[role='grid']")) {
    const heads = deepAll('thead th', t).map((h) => (h.getAttribute('title') || h.innerText || '').trim());
    deepAll('tbody tr', t).forEach((tr) => {
      const cells = [...tr.children];
      const off = cells.length - heads.length;
      const o = {};
      heads.forEach((h, i) => { const c = cells[i + off]; if (c && h) o[h] = (c.innerText || '').trim(); });
      out.push(o);
    });
    if (out.length) break;
  }
  return out;
}"""

ERROR_RX = re.compile(r"Unterbrechung|CSS Error|Wir bitten", re.I)
MONTHS = {"januar": 1, "februar": 2, "märz": 3, "maerz": 3, "april": 4, "mai": 5, "juni": 6, "juli": 7, "august": 8,
          "september": 9, "oktober": 10, "november": 11, "dezember": 12}
MONTH_RX = re.compile(r"^(Januar|Februar|März|Maerz|April|Mai|Juni|Juli|August|September|Oktober|November|Dezember)\s*[•·\-–]\s*(\d{4})", re.I)
ITEM_RX = re.compile(r"^(?:\d{1,2}:\d{2}\s*\|\s*)?(\d{1,2})\.(\d{1,2})\.?(\d{4})?$")


END_RX = re.compile(r"^(Keine weiter|Alle Aktivit(ä|ae)ten anzeigen|Mehr laden|Weitere Aktivit)", re.I)


def parse_timeline(lines):
    """Aktivitätsverlauf (Zeilen) -> (neuestes vergangenes Datum als ISO oder '', Anzahl erkannter Einträge).
    Überschriften wie 'September • 2026' liefern das Jahr, die Einträge 'dd.mm' oder 'dd.mm.yyyy' (Jahr muss zur Überschrift passen).
    'Ausstehend und überfällig' wird übersprungen, nach dem Ende des Verlaufs ('Keine weiteren Aktivitäten ...') wird nichts mehr gelesen
    (rechts daneben stehen Formulare mit dem heutigen Datum)."""
    year = None
    found = []
    today = date.today()
    for ln in lines:
        m = MONTH_RX.match(ln)
        if m:
            year = int(m.group(2))
            continue
        if re.match(r"^(Ausstehend|Anstehend|Nächste|Upcoming|Overdue)", ln, re.I):
            year = None
            continue
        if year and END_RX.match(ln):
            break
        d = ITEM_RX.match(ln)
        if d and year:
            if d.group(3) and int(d.group(3)) != year:
                continue
            try:
                dt = date(year, int(d.group(2)), int(d.group(1)))
            except ValueError:
                continue
            if dt <= today:
                found.append(dt)
    return (max(found).isoformat() if found else ""), len(found)


PENDING_RX = re.compile(r"^(Ausstehend|Anstehend|Nächste|Upcoming)", re.I)


def parse_pending(lines):
    """Offene Aufgaben/Termine ('Ausstehend und überfällig' im Aktivitätsverlauf) -> Liste der Daten (z. B. ['07.12']).
    Gibt es den Abschnitt, aber kein lesbares Datum, steht '?' in der Liste. Ohne Abschnitt: []."""
    out, inside = [], False
    for ln in lines:
        if PENDING_RX.match(ln):
            inside = True
            out.append("?")
            continue
        if inside and MONTH_RX.match(ln):
            break
        if inside and re.match(r"^Keine Aktivit", ln, re.I):  # Abschnitt vorhanden, aber leer
            if out and out[-1] == "?":
                out.pop()
            inside = False
            continue
        if inside:
            d = ITEM_RX.match(ln)
            if d:
                if out and out[-1] == "?":
                    out.pop()
                out.append("%02d.%02d.%s" % (int(d.group(1)), int(d.group(2)), d.group(3) or ""))
    return out


TASK_HREF_RX = re.compile(r"/lightning/r/(?:Task|Event)/[A-Za-z0-9]{15,18}")


def parse_task_links(lines):
    """Aus den Zeilen mit §LINK§-Markern: (Links der offenen Aufgaben/Termine, Link des neuesten vergangenen Eintrags)."""
    pending, past, state = [], "", None
    for ln in lines:
        if PENDING_RX.match(ln):
            state = "pending"
            continue
        if MONTH_RX.match(ln):
            state = state if state == "past" else "past"
            continue
        if ln.startswith("§LINK§"):
            h = ln[len("§LINK§"):]
            if not TASK_HREF_RX.search(h):
                continue
            if state == "pending" and h not in pending:
                pending.append(h)
            elif state == "past" and not past:
                past = h
    return pending, past


COMMENT_RX = re.compile(r"^(kommentar|comment|beschreibung|description)$", re.I)


def read_task(ctx, href):
    """Aufgaben-/Terminseite öffnen: Kommentar, Fälligkeit, Status. Fehler -> 'fehler' gesetzt."""
    page = ctx.new_page()
    out = {}
    try:
        page.goto(href if href.startswith("http") else sf.sf_url() + href)
        try:
            page.wait_for_selector("records-record-layout-item, records-highlights-details-item", timeout=12_000)
        except Exception:
            pass
        page.wait_for_timeout(1500)
        fields = page.evaluate(DETAIL_JS)
        if not fields:
            out["fehler"] = "keine Felder gelesen"
        kom = next((v for k, v in fields.items() if COMMENT_RX.match(k.strip())), None)
        out["kommentar"] = (kom or "").strip()
        out["kommentar_gefunden"] = kom is not None
        out["faellig"] = next((v for k, v in fields.items() if re.search(r"fälligkeit|faellig|due date|startdatum", k, re.I) and v), "")
        out["status"] = next((v for k, v in fields.items() if re.search(r"^status", k, re.I) and v), "")
    except Exception as e:
        out["fehler"] = str(e).strip().splitlines()[0][:120] if str(e).strip() else type(e).__name__
    finally:
        page.close()
    return out


DATE_RX = re.compile(r"(\d{1,2}\.\d{1,2}\.\d{2,4}|\d{4}-\d{2}-\d{2})")


def find_date(text):
    m = DATE_RX.search(text or "")
    d = sf.parse_date(m.group(1)) if m else None
    return d.isoformat() if d else ""


def read_history_list(ctx, url):
    """Zweiter Weg: die Seite 'Aktivitätsverlauf' (verwandte Liste) des Accounts. Gibt (neuestes vergangenes Datum, Anzahl) zurück."""
    m = re.search(r"/r/(?:Account/)?([A-Za-z0-9]{15,18})", url)
    if not m:
        return "", 0
    page = ctx.new_page()
    try:
        page.goto(f"{sf.sf_url()}/lightning/r/Account/{m.group(1)}/related/ActivityHistories/view")
        try:
            page.wait_for_selector("table[role='grid'] tbody tr", timeout=15_000)
        except Exception:
            pass
        page.wait_for_timeout(1500)
        rows = page.evaluate(HIST_JS)
    finally:
        page.close()
    today = date.today().isoformat()
    dates = []
    for r in rows:
        for k, v in r.items():
            if re.search(r"datum|date|fällig|faellig", k, re.I):
                d = find_date(v)
                if d and d <= today:
                    dates.append(d)
    return (max(dates) if dates else ""), len(rows)


RELATED_JS = "() => {" + sf.DEEP + """
  const out = [];
  for (const t of deepAll("table[role='grid']")) {
    const heads = deepAll('thead th', t).map((h) => (h.getAttribute('title') || h.innerText || '').trim());
    deepAll('tbody tr', t).forEach((tr) => {
      const cells = [...tr.children];
      const off = cells.length - heads.length;
      const o = {};
      heads.forEach((h, i) => { const c = cells[i + off]; if (c && h) o[h] = (c.innerText || '').replace(/\\s+/g, ' ').trim(); });
      const a = deepAll("a[href*='/lightning/r/']", tr)[0];
      o.__href = a ? a.getAttribute('href') : '';
      out.push(o);
    });
    if (out.length) break;
  }
  return out;
}"""

WON_RX = re.compile(r"gewonnen|closed\s*won|\bwon\b|gebucht|booked", re.I)
LOST_RX = re.compile(r"verloren|lost", re.I)


def _col(row, rx):
    return next((v for k, v in row.items() if not k.startswith("__") and re.search(rx, k, re.I) and v), "")


def read_related(ctx, url, rel):
    """Verwandte Liste eines Accounts (z. B. 'Opportunities', 'Contacts'): Zeilen als {Spaltenüberschrift: Text}."""
    m = re.search(r"/r/(?:Account/)?([A-Za-z0-9]{15,18})", url)
    if not m:
        return []
    page = ctx.new_page()
    try:
        page.goto(f"{sf.sf_url()}/lightning/r/Account/{m.group(1)}/related/{rel}/view")
        if sf.is_login_url(page.url):
            raise sf.NeedLogin("Sitzung abgelaufen.")
        try:
            page.wait_for_selector("table[role='grid'] tbody tr", timeout=15_000)
        except Exception:
            pass
        page.wait_for_timeout(1500)
        return page.evaluate(RELATED_JS) or []
    finally:
        page.close()


def read_extras(ctx, url, opps_n=None, kontakte_n=None):
    """Opportunities (Name, Phase, Betrag, Abschluss, gebucht?) und Kontakte (Name, Funktion, Telefon, E-Mail) eines Accounts."""
    out = {"opps": [], "kontakte": [], "gebucht": None, "spalten": {}}
    if opps_n is None or opps_n > 0:
        rows = read_related(ctx, url, "Opportunities")
        if rows:
            out["spalten"]["opps"] = [k for k in rows[0] if not k.startswith("__")]
        for r in rows[:50]:
            phase = _col(r, r"phase|stage")
            out["opps"].append({"name": _col(r, r"name"), "phase": phase, "betrag": _col(r, r"betrag|amount|umsatz|volumen"),
                                "abschluss": _col(r, r"abschluss|close"), "gewonnen": bool(WON_RX.search(phase) and not LOST_RX.search(phase)),
                                "href": (sf.sf_url() + r["__href"]) if r.get("__href", "").startswith("/") else ""})
        out["gebucht"] = any(o["gewonnen"] for o in out["opps"]) if out["opps"] else (False if opps_n == 0 else None)
    if kontakte_n is None or kontakte_n > 0:
        rows = read_related(ctx, url, "Contacts")
        if rows:
            out["spalten"]["kontakte"] = [k for k in rows[0] if not k.startswith("__")]
        for r in rows[:50]:
            out["kontakte"].append({"name": _col(r, r"^name|nachname|vollst|kontaktname"), "funktion": _col(r, r"titel|funktion|title|position|rolle|abteilung"),
                                    "telefon": _col(r, r"telefon|phone|mobil"), "email": _col(r, r"e-?mail")})
    return out


class _Foreign(Exception):
    """Interner Abbruch: Account liegt nicht in Deutschland (spart das langsame Lesen des Verlaufs)."""


def read_detail(ctx, url, log, skip_foreign=False):
    """Öffnet die Account-Seite und liest Inhaber, letzte Aktivität und 'Zuletzt geändert'. Best effort."""
    page = ctx.new_page()
    fields = {}
    timeline = {}

    def grab():
        try:
            page.wait_for_selector("records-record-layout-item, records-highlights-details-item", timeout=10_000)
        except Exception:
            pass
        page.wait_for_timeout(1200)
        try:
            fields.update(page.evaluate(DETAIL_JS))
        except Exception as e:
            timeline["fehler"] = "Felder lesen: " + (str(e).strip().splitlines()[0][:150] if str(e).strip() else type(e).__name__)

    def quick_links():
        """'Schnell-Links für Themenlisten': Anzahl Opportunities, Vertriebsgesellschaften und Kontakte."""
        try:
            txt = " ".join(page.evaluate(LINES_JS))
            for key, rx in (("opps", r"Opportunities\s*\((\d+)\)"), ("vg", r"Vertriebsgesellschaften\s*\((\d+)\)"), ("kontakte", r"Kontakte\s*\((\d+)\)")):
                m = re.search(rx, txt)
                if m:
                    timeline[key] = int(m.group(1))
        except Exception:
            pass

    try:
        page.goto(url)
        grab()
        quick_links()
        if skip_foreign:
            addr = next((v for k, v in fields.items() if re.search(r"rechnungsanschrift|billing address", k, re.I) and v), "")
            if addr and not re.search(r"deutschland|germany", addr, re.I):
                raise _Foreign()
        try:  # Reiter 'Details' öffnen: dort stehen 'Zuletzt geändert' und Co.
            page.get_by_role("tab", name=re.compile(r"^Details$", re.I)).first.click(timeout=4000)
            grab()
            if "opps" not in timeline:
                quick_links()
        except Exception:
            pass
        try:  # nach unten scrollen, falls Abschnitte erst beim Scrollen geladen werden
            page.keyboard.press("End")
            grab()
            if "opps" not in timeline:
                quick_links()
        except Exception:
            pass
        try:
            timeline["tabs"] = [t.strip() for t in page.get_by_role("tab").all_inner_texts() if t.strip()][:12]
        except Exception:
            pass
        def read_timeline():
            tab = page.get_by_role("tab", name=re.compile(r"^Aktivit(ä|ae)t$", re.I)).first
            try:
                tab.click(timeout=10_000)
            except Exception:  # Seite war noch nicht fertig (Reiter fehlt): neu laden und noch einmal versuchen
                page.goto(url)
                page.wait_for_timeout(6000)
                tab = page.get_by_role("tab", name=re.compile(r"^Aktivit(ä|ae)t$", re.I)).first
                tab.click(timeout=15_000)
            page.wait_for_timeout(3500)
            lines = page.evaluate(LINES_JS)
            datum, anzahl = parse_timeline(lines)
            return lines, datum, anzahl

        try:  # Reiter 'Aktivität': Verlauf mit Datum der vergangenen Aufgaben, Anrufe und Termine
            lines, datum, anzahl = read_timeline()
            if not datum and any(ERROR_RX.search(l) for l in lines[:60]):
                # Salesforce zeigt manchmal eine Fehlerseite ("CSS Error"): Seite neu laden und noch einmal versuchen
                timeline["wiederholt"] = True
                page.goto(url)
                page.wait_for_timeout(5000)
                lines, datum, anzahl = read_timeline()
            timeline["datum"], timeline["anzahl"] = datum, anzahl
            timeline["offen"] = parse_pending(lines)
            if timeline["offen"]:
                try:  # Kommentare der offenen Aufgabe(n) und des Eintrags davor lesen: nur mit Kommentar gilt der Account als belegt
                    lines2 = page.evaluate(LINES_LINKS_JS)
                    pend, past = parse_task_links(lines2)
                    infos = [read_task(ctx, h) for h in pend[:3]]
                    prev = read_task(ctx, past) if past else None
                    comments = [i.get("kommentar", "") for i in infos] + ([prev.get("kommentar", "")] if prev else [])
                    unsicher = (not pend) or any(i.get("fehler") or not i.get("kommentar_gefunden") for i in infos + ([prev] if prev else []))
                    timeline["offen_kommentar"] = next((c for c in comments if c), "")[:300]
                    timeline["offen_blockt"] = bool(timeline["offen_kommentar"]) or unsicher
                    timeline["offen_hinweis"] = ("Kommentar steht im offenen Eintrag oder im Eintrag davor" if timeline["offen_kommentar"]
                                                 else "Kommentare nicht lesbar, sicherheitshalber nicht frei" if unsicher else "keine Kommentare")
                except Exception as e:
                    timeline["offen_blockt"] = True
                    timeline["offen_hinweis"] = "Kommentare nicht lesbar: " + (str(e).strip().splitlines()[0][:100] if str(e).strip() else type(e).__name__)
            if not datum:
                timeline["zeilen"] = lines[:25]
                try:  # Rückfall: Liste 'Aktivitätsverlauf' statt Reiter
                    d2, n2 = read_history_list(ctx, url)
                    if d2:
                        timeline["datum"], timeline["anzahl"], timeline["quelle"] = d2, n2, "Aktivitätsverlauf-Liste"
                        timeline.pop("zeilen", None)
                    else:
                        timeline["liste"] = f"{n2} Zeilen, kein Datum"
                except Exception as e:
                    timeline["liste"] = "Liste nicht lesbar: " + (str(e).strip().splitlines()[0][:100] if str(e).strip() else type(e).__name__)
        except Exception as e:
            timeline["fehler"] = ((timeline.get("fehler", "") + " | ") if timeline.get("fehler") else "") + "Aktivität: " + (str(e).strip().splitlines()[0][:120] if str(e).strip() else type(e).__name__)
    except _Foreign:
        timeline["ausland"] = True
    finally:
        page.close()
    pick = lambda rx: next((v for k, v in fields.items() if re.search(rx, k, re.I) and v), "")
    act_raw, mod_raw = pick(r"letzte aktivit|aktivitätsdatum|last activity"), pick(r"zuletzt ge(ä|ae)ndert|last modified")
    act_field = find_date(act_raw) if act_raw else ""
    act = max(act_field, timeline.get("datum", ""))  # Feld oder Verlauf: das jüngere Datum gewinnt
    return {
        "owner": pick(r"inhaber|owner"),
        "adresse": pick(r"rechnungsanschrift|billing address").replace("\n", ", ")[:160],
        "land_de": (bool(re.search(r"deutschland|germany", pick(r"rechnungsanschrift|billing address"), re.I)) if pick(r"rechnungsanschrift|billing address") else None),
        "last_activity": act,
        "aktivitaetsverlauf": {k: v for k, v in timeline.items()},
        "quellen": {"feld": act_field, "verlauf": timeline.get("datum", ""), "geaendert": find_date(mod_raw)},
        "opps": timeline.get("opps"), "vg": timeline.get("vg"), "kontakte": timeline.get("kontakte"),
        "offen": timeline.get("offen", []),
        "offen_blockt": timeline.get("offen_blockt"),
        "offen_kommentar": timeline.get("offen_kommentar", ""),
        "offen_hinweis": timeline.get("offen_hinweis", ""),
        "last_activity_raw": act_raw[:60],
        "last_modified": find_date(mod_raw),
        "last_modified_raw": mod_raw.replace("\n", " ")[:80],
        "felder": sorted(fields)[:60],
    }


def top_accounts(page, term, log):
    """Öffnet die Salesforce-Suche und liest die Account-Tabelle. Gibt die Zeilen zurück ([] = keine Treffer)."""
    page.goto("about:blank")  # jedes Mal neu laden, damit die Trefferseite sicher neu aufgebaut wird
    page.goto(search_url(term))
    rows = None
    stable = 0
    last = -1
    for _ in range(50):  # bis zu ~25 s warten
        page.wait_for_timeout(500)
        if sf.is_login_url(page.url):
            raise sf.NeedLogin("Sitzung abgelaufen.")
        rows = page.evaluate(ACCOUNTS_JS)
        if rows is not None:
            stable = stable + 1 if len(rows) == last else 0
            last = len(rows)
            if stable >= 2 and (rows or page.title()):
                return rows
        elif re.search(r"Keine Ergebnisse|keine Treffer|No results", page.evaluate(PAGE_TEXT_JS), re.I):
            return []
    if rows is not None:
        return rows
    if sf.is_login_url(page.url):
        raise sf.NeedLogin("Sitzung abgelaufen.")
    raise RuntimeError(f"Suchergebnisse nicht lesbar (Seite: {page.url.split('#')[0]}, Titel: {page.title()})")


def check_one(page, lead, log):
    rows, matches = [], []
    for term in search_terms(lead.get("name", "")):
        rows = top_accounts(page, term, log)
        matches = pick_matches(lead, rows)
        if matches:
            break
    out = []
    for score, r, art in matches[:3]:
        href = r.get("__href", "")
        status, note = interpret(r)
        out.append({
            "name": r.get("Accountname", ""), "plz": r.get("PLZ (Rechnungsanschrift)", ""), "ort": r.get("Stadt (Rechnungsanschrift)", ""),
            "firmenstatus": r.get("Firmenstatus", ""), "kontaktsperre": truthy(r.get("Kunden Kontaktsperre")),
            "debitor": r.get("Debitoren-Nr.", ""), "vis": r.get("VIS ID", ""),
            "url": (sf.sf_url() + href) if href.startswith("/") else href, "art": art,
            "status": status, "note": note, "score": round(score, 2),
        })
    if not out:
        return {"status": "frei", "note": "Nicht in Salesforce gefunden.", "matches": [], "checked": datetime.now().isoformat(timespec="seconds")}
    best = out[0]
    if best["url"]:
        try:
            best.update(read_detail(page.context, best["url"], log))
        except Exception as e:
            best["detail_fehler"] = str(e).strip().splitlines()[0][:200] if str(e).strip() else type(e).__name__
            log(f"  Detailseite nicht lesbar: {best['detail_fehler']}")
    status, note = best["status"], best["note"]
    # Letzter Kontakt = jüngeres Datum aus 'Letzte Aktivität' und 'Zuletzt geändert' (bei euch zählt beides als Kontakt)
    dates = [(d, q) for d, q in ((best.get("last_activity"), "Aktivität"), (best.get("last_modified"), "Änderung")) if d]
    if dates:
        kontakt, quelle = max(dates)
        tage = (datetime.now().date() - datetime.fromisoformat(kontakt).date()).days
        best.update(letzter_kontakt=kontakt, kontakt_quelle=quelle, tage_seit_kontakt=tage)
        note += f" · Letzter Kontakt: {kontakt} ({quelle}, vor {tage} Tagen)"
    for label, key in (("Letzte Aktivität", "last_activity"), ("Zuletzt geändert", "last_modified")):
        if best.get(key):
            note += f" · {label}: {best[key]}"
    if best["art"] == "aehnlich":
        status, note = "unklar", f"Ähnlicher Account „{best['name']}“ mit gleicher PLZ. Prüfen! " + best["note"]
    elif len(out) > 1 and any(m["status"] == "vergeben" for m in out[1:]) and status != "vergeben":
        note += " Achtung: weiterer ähnlicher Account ist gesperrt/Kunde."
    # Regel: gesperrt ist nur, was Kontaktsperre/Sperre-Status hat. Alles andere (egal welcher Firmenstatus) ist frei,
    # wenn der letzte Kontakt länger als 3 Monate zurückliegt.
    frei = None
    if best["art"] != "aehnlich":
        if status == "vergeben":
            frei = False
        elif best.get("offen") and best.get("offen_blockt") is not False:
            frei = False
            note += " · Offene Aufgabe/Termin: " + ", ".join(best["offen"]) + " (nicht frei" + (": " + best["offen_kommentar"][:120] if best.get("offen_kommentar") else "") + ")"
        elif best.get("tage_seit_kontakt") is not None:
            frei = best["tage_seit_kontakt"] > 90
            note += " · FREI (seit über 3 Monaten kein Kontakt)" if frei else " · Kontakt in den letzten 3 Monaten"
    return {"status": status, "note": note, "matches": out, "frei": frei, "checked": datetime.now().isoformat(timespec="seconds")}


def check_leads(leads, liste="", headed=False, log=print, on_result=lambda i, r: None, months=3):
    """leads: [{id, name, phone, plz}]. Ruft on_result(id, ergebnis) nach jeder Firma auf."""
    if not sf.STATE.exists():
        raise sf.NeedLogin("Noch nicht eingeloggt.")
    with sf.sync_playwright() as p:
        browser, ctx = sf._session(p, headed)
        try:
            page = ctx.new_page()
            for n, lead in enumerate(leads, 1):
                log(f"  Prüfe {n}/{len(leads)}: {lead.get('name', '')}")
                try:
                    result = check_one(page, lead, log)
                except sf.NeedLogin:
                    raise
                except Exception as e:
                    result = {"status": "fehler", "note": str(e).splitlines()[0][:200], "matches": [], "checked": ""}
                on_result(lead["id"], result)
        finally:
            browser.close()
