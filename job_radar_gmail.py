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
    def __init__(self): super().__init__(); self.bits=[]; self.links=[]; self._href=None; self._link=[]
    def handle_starttag(self, tag, attrs):
        if tag.lower() == "a": self._href=dict(attrs).get("href"); self._link=[]
        if tag.lower() in {"br", "tr", "td", "p", "div", "li", "h1", "h2", "h3"}: self.bits.append("\n")
    def handle_data(self, data):
        self.bits.append(data)
        if self._href is not None: self._link.append(data)
    def handle_endtag(self, tag):
        if tag.lower() == "a" and self._href is not None:
            self.links.append((" ".join(" ".join(self._link).split()), self._href)); self._href=None; self._link=[]
        if tag.lower() in {"tr", "p", "div", "li"}: self.bits.append("\n")
    @property
    def text(self): return "\n".join(x.strip() for x in "".join(self.bits).splitlines() if x.strip())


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
    cards=_cards(content,parser.links,platform)
    if not cards: return {"status":"unsupported","reason":"recognized sender with unsupported vacancy card structure","platform":platform,"vacancies":[]}
    received=None
    try: received=datetime.fromtimestamp(int(message.get("internalDate"))/1000,timezone.utc).isoformat()
    except (TypeError,ValueError,OverflowError,OSError): pass
    out=[]
    for card in cards:
        idx=next((i for i,line in enumerate(content.splitlines()) if line.strip()==card["title"]),-1)
        context=[html.unescape(x).strip() for x in content.splitlines()[idx+1:idx+7] if x.strip()] if idx>=0 else []
        company=location=salary=description=None
        city_re=re.compile(r"(?i)\b(Jakarta(?:\s+(?:Barat|Timur|Utara|Selatan|Pusat|Raya|Metropolitan Area))?|Bandung|Batam|Surabaya|Yogyakarta|Denpasar|Tangerang|Bekasi|Depok|Semarang|Indonesia|Remote)\b")
        for line in context:
            if salary is None and re.search(r"(?:Rp\s?[\d.,]+|IDR\s?[\d.,]+|\$\s?[\d,.]+|salary|gaji)",line,re.I): salary=line[:160]
            if location is None:
                match=city_re.search(line)
                if match:
                    location=line[:160]
                    if " - " in line: company=line.split(" - ",1)[0][:120]
            if description is None and len(line)>45 and not line.startswith("http") and not re.search(r"apply|lamar|view job|salary|gaji",line,re.I): description=line[:500]
        if platform=="linkedin" and context and location is None and re.search(r"Jakarta|Indonesia|Bandung|Remote",context[0],re.I): location=context[0][:160]
        limitations=[]
        if not company: limitations.append("Employer was not reliably isolated from this alert card.")
        if not location: limitations.append("Structured location was not reliably isolated from this alert card.")
        limitations.append("Email receipt time is not a vacancy posting date.")
        if not card.get("url"): limitations.append("A stable vacancy URL could not be recovered without following an opaque tracking link.")
        out.append({"title":card["title"],"company":company,"location":location,"work_arrangement":None,"employment_type":None,"salary":salary,"description":description,"posting_date":None,"email_received_at":received,"vacancy_id":card.get("vacancy_id"),"original_job_url":card.get("url"),"discovery_channel":"gmail","originating_platform":platform,"parsing_limitations":limitations,"source_ids":[f"gmail:{platform}"]})
    return {"status":"parsed","platform":platform,"vacancies":out}


def collect_gmail(*, executable=None, label_name=LABEL_NAME, lookback_days=7, max_messages=MAX_MESSAGES, request_budget=MAX_REQUESTS, now=None, call=gws_call):
    if not 0<=request_budget<=MAX_REQUESTS: raise ValueError("Gmail request budget must be 0..40")
    if not 0<=max_messages<=MAX_MESSAGES: raise ValueError("Gmail message limit must be 0..30")
    metrics={"request_budget":request_budget,"api_invocations":0,"messages_listed":0,"messages_retrieved":0,"messages_parsed":0,"ignored":0,"unsupported":0,"errors":[]}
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
            if parsed["status"]=="parsed": metrics["messages_parsed"]+=1
            elif parsed["status"]=="ignored": metrics["ignored"]+=1
            elif parsed["status"]=="unsupported": metrics["unsupported"]+=1
            else: metrics["errors"].append(parsed.get("reason","message parsing error"))
            raw.extend(parsed.get("vacancies",[]))
    except GwsError as exc: metrics["errors"].append(str(exc))
    return raw,metrics
