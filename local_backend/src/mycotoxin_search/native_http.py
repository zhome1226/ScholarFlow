"""Optional Windows curl HTTPS transport for PUBLIC literature endpoints only.

No shell, no TLS bypass, no model/credential requests, no global proxy changes.
Each invocation is still reserved by SourceClient's durable HTTP budget.
"""
import shutil
import subprocess

import httpx

PUBLIC_ENDPOINTS = {
    "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi",
    "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi",
    "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
}


class NativeTlsError(httpx.ConnectError):
    pass


class NativePublicTransport(httpx.BaseTransport):
    def __init__(self):
        self.executable = shutil.which("curl.exe")
        if not self.executable:
            raise ValueError("Windows curl.exe is unavailable; use httpx transport")

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        endpoint = str(request.url.copy_with(query=None))
        if request.method != "GET" or endpoint not in PUBLIC_ENDPOINTS or any(k.lower() in {"api_key", "key", "token"} for k in request.url.params) or "authorization" in request.headers or "cookie" in request.headers:
            raise ValueError("Native transport only supports anonymous whitelisted public GET requests")
        command = [self.executable, "--disable", "--globoff", "--proto", "=https",
                   "--silent", "--show-error", "--connect-timeout", "8", "--max-time", "25",
                   "--user-agent", "MycotoxinSearch/0.1 (bounded academic metadata pilot)",
                   "--write-out", "\n%{http_code}", "--url", str(request.url)]
        try:
            result = subprocess.run(command, capture_output=True, timeout=30, check=False,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            raise httpx.ReadTimeout("Native HTTPS request timed out", request=request) from None
        if result.returncode in {35, 51, 58, 59, 60, 64, 66, 77, 80, 82, 83, 90, 91}:
            raise NativeTlsError("Native TLS verification/handshake failure", request=request)
        if result.returncode:
            cls = httpx.ReadTimeout if result.returncode == 28 else httpx.ConnectError
            raise cls("Native HTTPS request failed", request=request)
        body, separator, status = result.stdout.rpartition(b"\n")
        if not separator or not status.isdigit() or not 100 <= int(status) <= 599:
            raise httpx.RemoteProtocolError("Native HTTPS response status missing", request=request)
        return httpx.Response(int(status), content=body, request=request)
