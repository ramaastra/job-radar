"""Read-only, bounded Gmail job-alert discovery and offline MIME parsing."""
from __future__ import annotations

import base64
import binascii
import email.header
import html
import json
import os
import re
import shutil
import subprocess
import hashlib
import tomllib
from functools import lru_cache
from pathlib import Path
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

LABEL_NAME = "Job Radar"
MAX_REQUESTS = 40
MAX_MESSAGES = 30
TIMEOUT = 20
MAX_OUTPUT = 8 * 1024 * 1024
ALLOWED = {("gmail", "users", "labels", "list"), ("gmail", "users", "messages", "list"), ("gmail", "users", "messages", "get")}
SENDERS = {"indeed_digest": "donotreply@jobalert.indeed.com", "indeed_match": "donotreply@match.indeed.com", "linkedin": "jobalerts-noreply@linkedin.com", "jobstreet": "noreply@e.jobstreet.com"}
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "config" / "gmail.toml"


def load_gmail_config(path=DEFAULT_CONFIG_PATH):
    """Load documented Gmail defaults while keeping collection opt-in in the CLI."""
    try:
        with Path(path).open("rb") as stream:
            value = tomllib.load(stream).get("gmail")
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"Cannot read Gmail configuration ({type(exc).__name__})") from exc
    if not isinstance(value, dict):
        raise ValueError("Gmail configuration must define a [gmail] table")
    label = value.get("label_name")
    lookback = value.get("lookback_days")
    messages = value.get("max_messages")
    requests = value.get("max_requests")
    if not isinstance(value.get("enabled_by_default"), bool) or value["enabled_by_default"]:
        raise ValueError("Gmail must remain disabled by default")
    if not isinstance(label, str) or not label.strip():
        raise ValueError("Gmail label_name must be a non-empty string")
    if type(lookback) is not int or not 0 <= lookback <= 365:
        raise ValueError("Gmail lookback_days must be between 0 and 365")
    if type(messages) is not int or not 0 <= messages <= MAX_MESSAGES:
        raise ValueError(f"Gmail max_messages must be between 0 and {MAX_MESSAGES}")
    if type(requests) is not int or not 0 <= requests <= MAX_REQUESTS:
        raise ValueError(f"Gmail max_requests must be between 0 and {MAX_REQUESTS}")
    if value.get("exclude_spam_trash") is not True or value.get("persist_raw_messages") is not False:
        raise ValueError("Gmail configuration must exclude spam/trash and disable raw message persistence")
    return {"enabled_by_default": False, "label_name": label.strip(), "lookback_days": lookback,
            "max_messages": messages, "max_requests": requests}


class GwsError(RuntimeError): pass


def gws_call(operation, params, *, executable=None, timeout=TIMEOUT, output_limit=MAX_OUTPUT, runner=subprocess.run):
    """Invoke one allowlisted GWS Gmail operation; diagnostics never include response bodies."""
    op = tuple(operation.split()) if isinstance(operation, str) else tuple(operation)
    if op not in ALLOWED: raise GwsError("GWS operation blocked by the read-only Gmail allowlist")
    exe = executable or os.environ.get("GWS_EXECUTABLE") or shutil.which("gws")
    if not exe: raise GwsError("GWS executable unavailable; configure --gws-executable or PATH")
    cmd = [exe, *op, "--params", json.dumps(params, separators=(",", ":"))]
    try:
        result = runner(cmd, shell=False, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc: raise GwsError("GWS command timed out") from exc
    except OSError as exc: raise GwsError(f"GWS executable could not start ({type(exc).__name__})") from exc
    stdout = result.stdout or b""
    if isinstance(stdout, str): stdout = stdout.encode()
    stderr = result.stderr or b""
    diag = stderr.decode("utf-8", "replace").lower() if isinstance(stderr, bytes) else str(stderr).lower()
    if len(stdout) > output_limit: raise GwsError("GWS output exceeded configured size limit")
    if result.returncode:
        if any(s in diag for s in ("keyring", "key ring", "locked")): message = "GWS credential keyring is locked"
        elif any(s in diag for s in ("unauthorized", "authentication", "invalid_grant", "login required")): message = "GWS authentication failed; interactive authentication was not started"
        elif any(s in diag for s in ("quota", "rate limit", "billing", "429")): message = "Gmail quota or billing related error; collection stopped without retry"
        else: message = f"GWS exited with status {result.returncode}"
        raise GwsError(message)
    try: return json.loads(stdout)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc: raise GwsError("GWS returned invalid JSON") from exc


def decode_body(data):
    if not data: return ""
    if not re.fullmatch(r"[A-Za-z0-9_\-]*={0,2}", data): raise ValueError("malformed base64url body")
    try: raw = base64.b64decode(data + "=" * (-len(data) % 4), altchars=b"-_", validate=True)
    except (ValueError, binascii.Error): raise ValueError("malformed base64url body")
    for encoding in ("utf-8", "windows-1252", "latin-1"):
        try: return raw.decode(encoding)
        except UnicodeDecodeError: continue
    return raw.decode("utf-8", "replace")


def mime_parts(payload):
    out = []
    def visit(part):
        if not isinstance(part, dict): return
        mime = str(part.get("mimeType", "")).lower()
        data = (part.get("body") or {}).get("data")
        if data and mime in {"text/plain", "text/html"}:
            out.append((mime, decode_body(data)))
        for child in part.get("parts", []) or []: visit(child)
    visit(payload)
    return out


class TextExtractor(HTMLParser):
    def __init__(self): super().__init__(); self.bits=[]; self.links=[]; self._href=None; self._link=[]; self._active_depth=0
    def handle_starttag(self, tag, attrs):
        if tag.lower() in {"script", "style", "noscript"}: self._active_depth+=1; return
        if self._active_depth: return
        if tag.lower() == "a": self._href=dict(attrs).get("href"); self._link=[]
        if tag.lower() in {"br", "tr", "td", "p", "div", "li", "h1", "h2", "h3"}: self.bits.append("\n")
    def handle_data(self, data):
        if self._active_depth: return
        self.bits.append(data)
        if self._href is not None: self._link.append(data)
    def handle_endtag(self, tag):
        if tag.lower() in {"script", "style", "noscript"} and self._active_depth: self._active_depth-=1; return
        if self._active_depth: return
        if tag.lower() == "a" and self._href is not None:
            self.links.append((" ".join(" ".join(self._link).split()), self._href)); self._href=None; self._link=[]
        if tag.lower() in {"tr", "p", "div", "li"}: self.bits.append("\n")
    @property
    def text(self): return "\n".join(x.strip() for x in "".join(self.bits).splitlines() if x.strip())


class _Node:
    def __init__(self, tag, attrs, parent=None):
        self.tag=tag; self.attrs=dict(attrs); self.parent=parent; self.children=[]; self.data=[]
    def text(self): return " ".join((" ".join(self.data)+" "+" ".join(n.text() for n in self.children)).split())


class _Tree(HTMLParser):
    """Inert HTML structure reader. Scripts/styles are never interpreted or included."""
    VOID={"area","base","br","col","embed","hr","img","input","link","meta","param","source","track","wbr"}
    def __init__(self): super().__init__(convert_charrefs=True); self.root=_Node("root",[]); self.stack=[self.root]; self.nodes=[]; self.blocked=0
    def handle_starttag(self, tag, attrs):
        if tag in {"script","style","noscript"}: self.blocked+=1; return
        if self.blocked: return
        node=_Node(tag,attrs,self.stack[-1]); self.stack[-1].children.append(node); self.nodes.append(node)
        if tag not in self.VOID: self.stack.append(node)
    def handle_startendtag(self,tag,attrs): self.handle_starttag(tag,attrs); self.handle_endtag(tag)
    def handle_endtag(self,tag):
        if tag in {"script","style","noscript"} and self.blocked: self.blocked-=1; return
        if self.blocked: return
        for i in range(len(self.stack)-1,0,-1):
            if self.stack[i].tag==tag: self.stack=self.stack[:i]; return
    def handle_data(self,data):
        if not self.blocked: self.stack[-1].data.append(data)


CTA_RE=re.compile(r"(?i)^(?:apply(?: now| with resume(?:\s*&\s*profile)?)?|view (?:job|all jobs)|see all jobs|learn more|sign in|save job)$")
HIRING_BADGE_RE=re.compile(r"(?i)^(?:this company is actively hiring|actively hiring|actively recruiting|urgent hiring|hiring now)$")
NAV_RE=re.compile(r"(?i)^(?:manage (?:your )?alerts?|unsubscribe|privacy(?: policy)?|terms(?: of use)?|help(?: center)?|edit profile|see all jobs|learn why we included this)$")
LOCATION_ONLY_RE=re.compile(r"(?i)^(?:kecamatan|kelurahan|kabupaten|kota)\s+[\w\s-]+$")
SALARY_RE=re.compile(r"(?i)(?:\brp\s*[\d.,]+|\bidr\s*[\d.,]+|\$\s*[\d,.]+|salary\s*[:：]|gaji\s*[:：])")


@lru_cache(maxsize=1)
def indonesia_location_aliases():
    path=Path(__file__).parent/"config"/"indonesia_locations.txt"
    return frozenset(x.strip().casefold() for x in path.read_text(encoding="utf-8").splitlines() if x.strip() and not x.lstrip().startswith("#"))


def is_indonesian_location(value):
    """True only when a location component exactly matches the offline reference."""
    if not isinstance(value,str) or not value.strip(): return False
    normalized=re.sub(r"\s+"," ",html.unescape(value).replace("\xa0"," ")).strip().casefold()
    parts=re.split(r"\s*(?:,|;|\||/|\s[-–—]\s|·)\s*",normalized)
    aliases=indonesia_location_aliases()
    for part in parts:
        part=re.sub(r"\s+\d{5}$","",part).strip()
        part=re.sub(r"^(?:kota|kabupaten|city|regency)\s+","",part).strip()
        if part in aliases: return True
    return False


def valid_gmail_employer(value):
    """Reject obvious alt text, greetings and UI labels; do not reject geography-like names."""
    if not isinstance(value,str): return False
    value=" ".join(html.unescape(value).split()).strip(" ,:;|-")
    if not 2<=len(value)<=120 or len(value.split())>14: return False
    if value.casefold() in {"logo","company logo","employer logo","image","profile photo","company","unknown company","n/a"}: return False
    if re.match(r"(?i)^(?:hi|hello|dear)\s+",value): return False
    if reject_nonvacancy_title(value) or LOCATION_ONLY_RE.fullmatch(value): return False
    return True


def reject_nonvacancy_title(title):
    value=" ".join(str(title or "").split()).strip(" ·|-")
    return bool(not value or len(value)>180 or CTA_RE.fullmatch(value) or HIRING_BADGE_RE.fullmatch(value) or NAV_RE.fullmatch(value) or LOCATION_ONLY_RE.fullmatch(value))


def _walk(node):
    yield node
    for child in node.children: yield from _walk(child)


def _ancestors(node):
    while node is not None:
        yield node; node=node.parent


def _tree_for_html(value):
    tree=_Tree()
    try: tree.feed(value); tree.close()
    except Exception: return None
    return tree


def _structural_cards(platform, html_body, plain_text):
    tree=_tree_for_html(html_body)
    if not tree: return [], 0
    cards=[]
    if platform=="linkedin":
        for node in tree.nodes:
            if node.tag!="a" or "font-bold" not in node.attrs.get("class",""): continue
            url,vid=safe_job_url(node.attrs.get("href",""),platform)
            title=node.text()
            if url and vid and not reject_nonvacancy_title(title): cards.append({"title":title,"url":url,"vacancy_id":vid,"node":node,"container":next((a for a in _ancestors(node.parent) if a.tag=="table" and len(a.text())>len(title)),None)})
    elif platform=="indeed_digest":
        for node in tree.nodes:
            if node.tag not in {"h2","h3"}: continue
            anchors=[x for x in _walk(node) if x.tag=="a"]
            for anchor in anchors:
                url,vid=safe_job_url(anchor.attrs.get("href",""),platform)
                title=node.text()
                if url and not reject_nonvacancy_title(title):
                    cards.append({"title":title,"url":url,"vacancy_id":vid,"node":anchor,"container":next((a for a in _ancestors(node.parent) if a.tag=="table"),None)}); break
    elif platform=="indeed_match":
        job_title_re=re.compile(r"(?i)\b(?:engineer|developer|programmer|software|full[ -]?stack|backend|frontend|data analyst|intern)\b")
        plain_lines={x.strip() for x in plain_text.splitlines() if x.strip()}
        for node in tree.nodes:
            title=node.text()
            if node.tag not in {"h1","h2","h3"} or title not in plain_lines or not job_title_re.search(title) or reject_nonvacancy_title(title): continue
            cards.append({"title":title,"url":None,"vacancy_id":None,"node":node,"container":next((a for a in _ancestors(node.parent) if a.tag=="table"),None)})
    elif platform=="jobstreet":
        for node in tree.nodes:
            if node.tag!="td" or "title-with-logo" not in node.attrs.get("class",""): continue
            title=node.text()
            if not reject_nonvacancy_title(title): cards.append({"title":title,"url":None,"vacancy_id":None,"node":node,"container":next((a for a in _ancestors(node.parent) if a.tag=="table"),None)})
    unique=[]; seen=set()
    for card in cards:
        key=re.sub(r"\W+"," ",card["title"].casefold()).strip()
        if key and key not in seen: seen.add(key); unique.append(card)
    lines=[x.strip() for x in plain_text.splitlines() if x.strip()]
    noise=sum(bool(CTA_RE.fullmatch(x) or HIRING_BADGE_RE.fullmatch(x) or NAV_RE.fullmatch(x) or LOCATION_ONLY_RE.fullmatch(x)) for x in set(lines))
    return unique,noise


def safe_job_url(url, platform):
    if not isinstance(url, str): return None, None
    raw = html.unescape(url.strip())
    for _ in range(2):
        try:
            p = urlsplit(raw)
            if p.scheme.lower() not in {"http", "https"}: return None, None
            q = dict(parse_qsl(p.query, keep_blank_values=True))
            # Unwrap only common, locally encoded destination parameters.
            for key in ("url", "u", "redirect", "redirect_url", "dest", "destination"):
                target = q.get(key)
                if target:
                    target = unquote(target)
                    if urlsplit(target).scheme.lower() in {"http", "https"}: raw = target; break
            else: break
        except ValueError: return None, None
    p = urlsplit(raw)
    host = (p.hostname or "").lower()
    platform = "indeed" if platform.startswith("indeed") else platform
    allowed = {"indeed": ("id.indeed.com",), "linkedin": ("linkedin.com",), "jobstreet": ("jobstreet.com", "seek.com.au")}
    if platform not in allowed or not any(host == d or platform!="indeed" and host.endswith("."+d) for d in allowed[platform]): return None, None
    path = p.path
    # JobStreet's observed SendGrid /ss/c paths are opaque personalized tracking IDs.
    if platform == "jobstreet" and re.match(r"/(?:uni/)?ss/c/", path, re.I): return None, None
    vid = None
    if platform == "indeed": vid = dict(parse_qsl(p.query)).get("jk") or None
    elif platform == "linkedin":
        m = re.search(r"/(?:comm/)?jobs/view/(?:[^/?#]*-)?(\d{6,})(?:/|$)", path); vid = m.group(1) if m else None
    elif platform == "jobstreet":
        m = re.search(r"/(?:job|jobs)/([^/?#]+)", path); vid = m.group(1) if m else None
    tracking = {"fbclid", "gclid", "li_fat_id", "trk", "trkemail", "trackingid", "trackingid", "lipi", "midtoken", "midsig", "otptoken", "refid", "eid", "utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term"}
    keep = [(k,v) for k,v in parse_qsl(p.query, keep_blank_values=True) if k.lower() not in tracking and not k.lower().startswith("utm_")]
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), path, urlencode(keep), "")), vid


def _sender(message):
    headers = {str(x.get("name", "")).lower(): str(x.get("value", "")) for x in (message.get("payload") or {}).get("headers", [])}
    from email.utils import parseaddr
    return parseaddr(headers.get("from", ""))[1].lower(), headers.get("subject", "")


def _cards(text, links, platform):
    """Extract repeated alert cards from plain text or linked HTML text conservatively."""
    lines=[html.unescape(x).strip() for x in text.splitlines() if x.strip()]
    urlmap=[]
    for label,url in links:
        cleaned,vid=safe_job_url(url,platform)
        if cleaned and (platform!="linkedin" or vid): urlmap.append((label,cleaned,vid))
    cards=[]
    if platform == "linkedin":
        for i,line in enumerate(lines):
            if re.search(r"\bview job\b",line,re.I) and i:
                url=next((u for _,u,_ in urlmap if u not in {c.get("url") for c in cards}),None)
                title=lines[i-1]
                if url and len(title)<180 and not re.search(r"alert|unsubscribe|see all",title,re.I): cards.append({"title":title,"url":url,"vacancy_id":next((v for _,u,v in urlmap if u==url),None)})
    else:
        jobish=re.compile(r"\b(engineer|developer|programmer|software|full stack|backend|frontend|data analyst|intern|designer|application|IT staff|solution delivery)\b",re.I)
        for i,line in enumerate(lines):
            if len(line)>180 or not jobish.search(line) or re.search(r"salary|gaji|see matching|privacy|terms|unsubscribe|help center",line,re.I): continue
            following=" ".join(lines[i+1:i+4])
            if platform=="jobstreet" and not any(p in following.lower() for p in ("jakarta","bandung","batam","indonesia","remote","rp","salary","hibrid","surabaya")): continue
            url = urlmap[min(len(cards),len(urlmap)-1)][1] if urlmap else None
            if (url or platform in {"jobstreet","indeed_match"}) and not any(c["title"].casefold()==line.casefold() for c in cards):
                vid=next((v for _,u,v in urlmap if u==url),None); cards.append({"title":line,"url":url,"vacancy_id":vid})
    # Plain text lacks anchor labels; pair filtered platform URLs in observed card order.
    if not cards and platform in {"indeed","jobstreet"}:
        for line in lines:
            if len(line)<180 and jobish.search(line) and not re.search(r"salary|gaji|privacy|unsubscribe|terms",line,re.I):
                idx=min(len(cards),len(urlmap)-1)
                if idx>=0: cards.append({"title":line,"url":urlmap[idx][1],"vacancy_id":urlmap[idx][2]})
    return cards


def parse_message(message):
    sender,subject=_sender(message)
    platform=next((p for p,s in SENDERS.items() if sender==s),None)
    if not platform: return {"status":"ignored","reason":"unrecognized sender","vacancies":[]}
    if platform=="jobstreet" and "peringatan pekerjaan dari jobstreet.com" not in subject.casefold():
        return {"status":"ignored","reason":"sender shared with non-alert mail","vacancies":[]}
    try: parts=mime_parts(message.get("payload") or {})
    except (ValueError,TypeError): return {"status":"error","reason":"malformed MIME payload","vacancies":[]}
    plain=next((v for k,v in parts if k=="text/plain"),"")
    htmlpart=next((v for k,v in parts if k=="text/html"),"")
    parser=TextExtractor()
    if htmlpart:
        try: parser.feed(htmlpart); parser.close()
        except Exception: pass
    content=plain or parser.text
    for found in re.findall(r"https?://[^\s<>\"']+", content):
        found=found.rstrip(")]},.;")
        if not any(url==found for _,url in parser.links): parser.links.append(("",found))
    cards, rejected=_structural_cards(platform,htmlpart,content) if htmlpart else ([],0)
    if not cards and (not htmlpart or platform=="indeed_match"): cards=_cards(content,parser.links,platform)
    detected=len(cards)
    cards=[card for card in cards if not reject_nonvacancy_title(card.get("title"))]
    if not cards: return {"status":"unsupported","reason":"recognized sender with unsupported vacancy card structure","platform":platform,"vacancies":[]}
    received=None
    try: received=datetime.fromtimestamp(int(message.get("internalDate"))/1000,timezone.utc).isoformat()
    except (TypeError,ValueError,OverflowError,OSError): pass
    out=[]
    visible_lines=[html.unescape(x).strip() for x in content.splitlines() if x.strip()]
    card_titles=[x.get("title") for x in cards]
    for card in cards:
        idx=next((i for i,line in enumerate(visible_lines) if line==card["title"]),-1)
        next_idx=next((i for i,line in enumerate(visible_lines) if i>idx and line in card_titles),len(visible_lines)) if idx>=0 else -1
        context=visible_lines[max(0,idx-2):next_idx] if idx>=0 else []
        container=card.get("container")
        struct_lines=[]
        if container:
            struct_lines=[n.text().strip() for n in _walk(container) if n.tag in {"p","span","tr","td","li"} and n.text().strip() and len(n.text())<500]
        evidence_lines=list(dict.fromkeys(context+struct_lines))
        company=location=salary=description=employment=None
        company_validated=location_validated=False
        if platform=="linkedin" and container:
            employer_nodes=[n.text() for n in _walk(container) if n.tag=="p" and "job-card-flavor__detail" in n.attrs.get("class","")]
            company=next((x for x in employer_nodes if valid_gmail_employer(x) and not is_indonesian_location(x)),None)
            company_validated=bool(company)
            location=next((n.text() for n in _walk(container) if n.tag=="p" and is_indonesian_location(n.text())),None)
            location_validated=bool(location)
        elif platform=="jobstreet" and container:
            rows=[n for n in _walk(container) if n.tag=="tr"]
            title_row=next((i for i,n in enumerate(rows) if card["title"] in n.text()),-1)
            following=[n.text() for n in rows[title_row+1:] if n.text()] if title_row>=0 else []
            for line in following:
                if location is None and is_indonesian_location(line): location=line; location_validated=True; continue
                if company is None and valid_gmail_employer(line): company=line; company_validated=True
                if salary is None and SALARY_RE.search(line): salary=line[:160]
                if description is None and len(line)>45: description=line[:500]
        for line in evidence_lines:
            if line==card["title"] or line.startswith("http") or reject_nonvacancy_title(line): continue
            if salary is None and SALARY_RE.search(line): salary=line[:160]
            if location is None and is_indonesian_location(line):
                location=line[:160]
                location_validated=True
                if " - " in line:
                    candidate_company=line.split(" - ",1)[0][:120]
                    if valid_gmail_employer(candidate_company): company=candidate_company; company_validated=True
            if employment is None:
                match=re.search(r"(?i)\b(full[ -]?time|part[ -]?time|contract(?:or)?|permanent|internship|temporary)\b",line)
                if match: employment=match.group(1)
            if description is None and len(line)>45 and not re.search(r"(?i)apply|lamar|view job|salary|gaji|unsubscribe|privacy|terms",line): description=line[:500]
        if platform=="linkedin" and location and " · " in location:
            possible_company,possible_location=(x.strip() for x in location.split(" · ",1))
            locality=re.sub(r"\s*\((?:on[- ]site|hybrid|remote)\)\s*$","",possible_location,flags=re.I)
            if valid_gmail_employer(possible_company) and is_indonesian_location(locality):
                company=possible_company;company_validated=True
                location=possible_location;location_validated=True
        if company is not None and not valid_gmail_employer(company): company=None; company_validated=False
        if location is not None and not is_indonesian_location(location): location=None; location_validated=False
        date_match=re.search(r"(?i)\b(?:posted|diposting|tanggal posting)\s*(?:on|at|pada)?\s*[:,-]?\s*(\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{4}-\d{2}-\d{2}|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{1,2},?\s+\d{4})", " ".join(evidence_lines))
        posting_date=date_match.group(1) if date_match else None
        if posting_date and not re.match(r"^\d{4}-",posting_date):
            from datetime import datetime as _dt
            for fmt in ("%d/%m/%Y","%m/%d/%Y","%d-%m-%Y","%b %d, %Y","%B %d, %Y"):
                try: posting_date=_dt.strptime(posting_date,fmt).date().isoformat(); break
                except ValueError: continue
        all_evidence=" ".join([card["title"],*evidence_lines])
        if employment is None:
            m=re.search(r"(?i)\b(full[ -]?time|part[ -]?time|contract(?:or)?|permanent|internship|temporary)\b",all_evidence)
            employment=m.group(1) if m else None
        arrangement=None
        if re.search(r"(?i)\bhybrid\b|\bhibrid\b",all_evidence): arrangement="Hybrid"
        elif re.search(r"(?i)\bremote\b|\bwork from home\b|\bwfh\b",all_evidence): arrangement="Remote"
        elif re.search(r"(?i)\bon[- ]site\b|\bonsite\b",all_evidence): arrangement="On-site"
        limitations=[]
        if not company: limitations.append("Employer was not reliably isolated from this alert card.")
        if not location: limitations.append("Structured location was not reliably isolated from this alert card.")
        limitations.append("Email receipt time is not a vacancy posting date.")
        if not card.get("url"): limitations.append("A stable vacancy URL could not be recovered without following an opaque tracking link.")
        reason=None
        if not card.get("url"):
            hosts=[(urlsplit(url).hostname or "").lower() for _,url in parser.links if urlsplit(url).scheme.lower() in {"http","https"}]
            reason="opaque_tracking_url" if platform=="jobstreet" and any(h.endswith("jobstreet.com") for h in hosts) or platform.startswith("indeed") and any(h.startswith("cts.") for h in hosts) else "no_supported_stable_vacancy_link"
        manual="Search {title}{company}{location} on {platform}".format(title=card["title"],company=f" at {company}" if company else "",location=f" in {location}" if location else "",platform=platform.replace("_"," "))
        out.append({"title":card["title"],"company":company,"company_validated":company_validated,"location":location,"location_validated":location_validated,"work_arrangement":arrangement,"employment_type":employment,"salary":salary,"description":description,"posting_date":posting_date,"email_received_at":received,"vacancy_id":card.get("vacancy_id"),"original_job_url":card.get("url"),"discovery_channel":"gmail","originating_platform":platform,"gmail_card_validated":True,"manual_search_hint":manual,"unresolved_url_reason":reason,"parsing_limitations":limitations,"source_ids":[f"gmail:{platform}"]})
    # Hash the message ID and a stable card key locally. The raw Gmail message ID
    # and MIME body never leave this function. Mutable card positions are not keys.
    message_id=message.get("id")
    if isinstance(message_id,str) and message_id:
        card_keys=[]
        for item in out:
            if item.get("vacancy_id"):
                identity=["vacancy-id",str(item["vacancy_id"])]
            elif item.get("original_job_url"):
                identity=["vacancy-url",item["original_job_url"]]
            elif item.get("company_validated") and item.get("location_validated"):
                identity=["title-employer-location",*(" ".join(str(item.get(key) or "").casefold().split()) for key in ("title","company","location"))]
            elif len((item.get("description") or "").strip())>=80:
                identity=["title-description",*(" ".join(str(item.get(key) or "").casefold().split()) for key in ("title","description"))]
            else:
                identity=None
            card_keys.append(json.dumps(identity,ensure_ascii=False,separators=(",",":"),sort_keys=True) if identity else None)
        repeated={key for key in card_keys if key and card_keys.count(key)>1}
        for item,key in zip(out,card_keys):
            if key and key not in repeated:
                digest=hashlib.sha256(json.dumps(["gmail-observation-v1",platform,message_id,key],ensure_ascii=False,separators=(",",":")).encode()).hexdigest()
                item["source_observation_id"]=digest
    return {"status":"parsed","platform":platform,"vacancies":out,"candidate_cards_detected":detected,"genuine_vacancies_extracted":len(out),"non_vacancy_elements_rejected":rejected}


def collect_gmail(*, executable=None, label_name=LABEL_NAME, lookback_days=7, max_messages=MAX_MESSAGES, request_budget=MAX_REQUESTS, now=None, call=gws_call):
    if not 0<=request_budget<=MAX_REQUESTS: raise ValueError("Gmail request budget must be 0..40")
    if not 0<=max_messages<=MAX_MESSAGES: raise ValueError("Gmail message limit must be 0..30")
    metrics={"request_budget":request_budget,"api_invocations":0,"messages_listed":0,"messages_retrieved":0,"messages_parsed":0,"ignored":0,"unsupported":0,"candidate_cards_detected":0,"genuine_vacancies_extracted":0,"non_vacancy_elements_rejected":0,"stable_urls_recovered":0,"unresolved_links":0,"unresolved_url_reasons":{},"employer_complete":0,"location_complete":0,"parsing_failures":0,"errors":[]}
    raw=[]
    def invoke(op,params):
        if metrics["api_invocations"]>=request_budget: raise GwsError("Gmail API request budget exhausted")
        metrics["api_invocations"]+=1
        return call(op,params,executable=executable)
    try:
        labels=invoke(("gmail","users","labels","list"),{"userId":"me"}).get("labels",[])
        label=next((x for x in labels if x.get("name")==label_name),None)
        if not label: raise GwsError(f"Required Gmail label not found: {label_name}")
        after=int((now or datetime.now(timezone.utc)).timestamp())-lookback_days*86400
        query=f"after:{after}"
        token=None; seen_tokens=set(); seen_ids=set()
        while len(seen_ids)<max_messages:
            params={"userId":"me","labelIds":[label["id"]],"q":query,"maxResults":min(100,max_messages-len(seen_ids)),"includeSpamTrash":False}
            if token: params["pageToken"]=token
            page=invoke(("gmail","users","messages","list"),params)
            for item in page.get("messages",[]) or []:
                mid=item.get("id")
                if mid and mid not in seen_ids and len(seen_ids)<max_messages: seen_ids.add(mid)
            token=page.get("nextPageToken")
            if not token: break
            if token in seen_tokens: metrics["errors"].append("Repeated Gmail page token; pagination stopped."); break
            seen_tokens.add(token)
        metrics["messages_listed"]=len(seen_ids)
        for mid in seen_ids:
            message=invoke(("gmail","users","messages","get"),{"userId":"me","id":mid,"format":"full"})
            if label["id"] not in message.get("labelIds",[]):
                metrics["errors"].append("Retrieved message did not carry required label; skipped."); continue
            metrics["messages_retrieved"]+=1
            parsed=parse_message(message)
            if parsed["status"]=="parsed":
                metrics["messages_parsed"]+=1
                metrics["candidate_cards_detected"]+=parsed.get("candidate_cards_detected",len(parsed.get("vacancies",[])))
                metrics["genuine_vacancies_extracted"]+=parsed.get("genuine_vacancies_extracted",len(parsed.get("vacancies",[])))
                metrics["non_vacancy_elements_rejected"]+=parsed.get("non_vacancy_elements_rejected",0)
                metrics["stable_urls_recovered"]+=sum(bool(x.get("original_job_url")) for x in parsed.get("vacancies",[]))
                metrics["unresolved_links"]+=sum(not x.get("original_job_url") for x in parsed.get("vacancies",[]))
                metrics["employer_complete"]+=sum(x.get("company_validated") is True for x in parsed.get("vacancies",[]))
                metrics["location_complete"]+=sum(x.get("location_validated") is True for x in parsed.get("vacancies",[]))
                for item in parsed.get("vacancies",[]):
                    reason=item.get("unresolved_url_reason")
                    if reason: metrics["unresolved_url_reasons"][reason]=metrics["unresolved_url_reasons"].get(reason,0)+1
            elif parsed["status"]=="ignored": metrics["ignored"]+=1
            elif parsed["status"]=="unsupported": metrics["unsupported"]+=1
            else: metrics["parsing_failures"]+=1; metrics["errors"].append(parsed.get("reason","message parsing error"))
            raw.extend(parsed.get("vacancies",[]))
    except GwsError as exc: metrics["errors"].append(str(exc))
    return raw,metrics
