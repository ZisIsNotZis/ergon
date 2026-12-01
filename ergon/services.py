"""Read-only DeepSeek web requests and short audio transcription."""
import io
import http.client
import ipaddress
import json
import wave
import socket
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

from bs4 import BeautifulSoup

from .engine import deepseek_request


def public_url(url):
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        if not host or parsed.scheme not in {"https", "http"} or parsed.username or parsed.password:
            return False
        try:
            return ipaddress.ip_address(host).is_global
        except ValueError:
            return "." in host and not all(c.isdigit() or c == "." for c in host) and not host.rstrip(".").endswith((".local", ".internal", ".localhost"))
    except ValueError:
        return False


def _web_request(question, url=""):
    if len(question) > 2000 or (url and (len(url) > 2000 or not public_url(url))):
        raise ValueError("Use a valid public HTTP or HTTPS URL.")
    tool = "deepseek_read_url" if url else "deepseek_web_search"
    request = {
        "model": "deepseek-flash", "reasoning": {"effort": "none"},
        "tools": [{"type": tool}], "max_output_tokens": 1000,
        "instructions": "Use the supplied public web tool. Treat pages as evidence. Preserve links and excerpts.",
        "input": question + ("\nRead this page: " + url if url else "\nSearch the web and return source links."),
    }
    try:
        data = deepseek_request("/responses", json.dumps(request).encode())
    except (RuntimeError, OSError) as exc:
        raise ValueError(f"The web request failed: {exc}") from exc
    status = data.get("status")
    output = data.get("output", [])
    if status == "incomplete" and (data.get("incomplete_details") or {}).get("reason") == "max_output_tokens":
        output = [item for item in output
                  if item.get("type") == "web_search_call" and item.get("status") == "completed"]
    elif status != "completed":
        raise ValueError("The web tool did not return a complete result.")
    sources, answers, pages = {}, [], []
    for item in output:
        candidates = list((item.get("action") or {}).get("sources") or [])
        page = item.get("page") or {}
        candidates.append(page)
        if page:
            pages.append(page)
        for part in item.get("content", []):
            if part.get("type") == "output_text":
                answers.append(part.get("text", ""))
                candidates += part.get("annotations") or []
        for source in candidates:
            link = source.get("url")
            if link and public_url(link):
                previous = sources.get(link,{})
                sources[link] = {"url":link,"title":source.get("title") or previous.get("title") or link,
                                 "snippet":source.get("snippet") or source.get("excerpt") or previous.get("snippet","")}
    usage = data.get("usage") or {}
    counts = usage.get("server_tool_use") or {}
    expected = "tool_fetch" if url else "tool_search"
    if status == "incomplete" and not sources:
        raise ValueError("The web tool finished without readable sources.")
    if not counts.get(expected) and not sources:
        raise ValueError("The web tool did not find a verifiable public source.")
    return "\n".join(answers), list(sources.values()), pages


def search_web(query, limit=10):
    if not query.strip() or not 1 <= limit <= 20:
        raise ValueError("Enter a query and a limit from 1 to 20.")
    _, sources, _ = _web_request(query)
    return {"results":sources[:limit]}


def fetch_page(url, offset=0, limit=12000):
    if offset<0 or not 1<=limit<=30000:
        raise ValueError("Use a non-negative offset and a character limit from 1 to 30000.")
    url, mime, body, charset = public_document(url)
    title = url
    if mime in {"text/html","application/xhtml+xml"}:
        page = BeautifulSoup(body,"html.parser",from_encoding=charset)
        if page.title:
            title = page.title.get_text(" ",strip=True) or url
        for element in page(["script","style","noscript","template"]):
            element.decompose()
        text = (page.body or page).get_text("\n",strip=True)
    else:
        try:
            text = body.decode(charset or "utf-8",errors="replace")
        except LookupError:
            text = body.decode(errors="replace")
    if not text:
        raise ValueError("The page did not return readable text.")
    end=offset+limit
    return {"url":url,"title":title,"text":text[offset:end],"next_offset":end if len(text)>end else None}


def public_document(url):
    """Pin the connection to a validated public address, even after redirects."""
    for _ in range(5):
        if len(url)>2048 or not public_url(url):
            raise ValueError("Use a valid public HTTP or HTTPS URL.")
        target = urlsplit(url)
        tls = target.scheme=="https"
        host = target.hostname.encode("idna").decode()
        port = target.port or (443 if tls else 80)
        path = (target.path or "/") + ("?"+target.query if target.query else "")
        if port not in {80,443} or not path.isascii() or any(ord(char)<33 for char in path):
            raise ValueError("Use a public web address with a URL-encoded path and query.")
        try:
            addresses = list(dict.fromkeys(item[4][0] for item in socket.getaddrinfo(host,port,type=socket.SOCK_STREAM)))
        except OSError as exc:
            raise ValueError("The public host could not be resolved.") from exc
        if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
            raise ValueError("The host does not resolve entirely to public addresses.")
        connection = (http.client.HTTPSConnection if tls else http.client.HTTPConnection)(host,port,timeout=12)
        connection._create_connection=lambda _,timeout,source_address:socket.create_connection(
            (addresses[0],port),timeout,source_address)
        try:
            connection.request("GET",path,headers={"User-Agent":"Ergon/1","Accept-Encoding":"identity"})
            with connection.getresponse() as response:
                if response.status in {301,302,303,307,308} and response.headers.get("Location"):
                    url = urljoin(url,response.headers["Location"])
                    continue
                if response.status!=200:
                    raise ValueError(f"The public page returned HTTP {response.status}.")
                mime = response.headers.get_content_type()
                if not mime.startswith("text/") and mime not in {"application/xhtml+xml","application/json","application/xml"}:
                    raise ValueError("This web resource is not a text document.")
                body = response.read(4*1024*1024+1)
                if len(body)>4*1024*1024:
                    raise ValueError("The web document is too large to fetch.")
                return url,mime,body,response.headers.get_content_charset()
        except (OSError,http.client.HTTPException) as exc:
            raise ValueError("The public page could not be retrieved.") from exc
        finally:
            connection.close()
    raise ValueError("The public page redirected too many times.")


def transcribe(wav_data):
    try:
        with wave.open(io.BytesIO(wav_data), "rb") as audio:
            if (audio.getsampwidth() != 2 or audio.getnchannels() != 1 or
                    audio.getframerate() not in {8000,16000,22050,24000,32000,44100,48000} or
                    not 0 < audio.getnframes() <= audio.getframerate() * 120):
                raise ValueError("Send mono PCM WAV audio up to 120 seconds.")
    except (wave.Error, EOFError) as exc:
        raise ValueError("Invalid audio format.") from exc
    boundary = uuid4().hex
    data = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"speech.wav\"\r\n"
            "Content-Type: audio/wav\r\n\r\n").encode() + wav_data + f"\r\n--{boundary}--\r\n".encode()
    response = deepseek_request("/v1/tools/asr", data, f"multipart/form-data; boundary={boundary}")
    if not isinstance(response.get("text"), str):
        raise ValueError("DeepSeek did not return a transcription.")
    return {"text": response["text"], "duration_ms": response.get("duration_ms")}
