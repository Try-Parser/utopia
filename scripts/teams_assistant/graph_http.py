"""One Microsoft HTTP exchange. Deadline-limited callers run this in an owned child."""
import json
import sys
import time
import urllib.error
import urllib.request

MAX_RESPONSE = 4 * 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def read_response(method, url, *, headers, body, timeout, limit=MAX_RESPONSE + 1):
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        response = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        return response.code, dict(response.headers), response.read(limit)


def main():
    # Only the parent supplies input, after URL and credential validation.
    # Headers and bodies travel through anonymous pipes, never command arguments.
    source = sys.stdin.buffer
    method, url, headers, has_body, deadline, *options = json.loads(source.readline())
    # Optional: extra response header names to return (a redirect Location) and a smaller read limit.
    keep, limit = (list(options) + [[], None])[:2]
    body = source.read() if has_body else None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return 1
    status, received, raw = read_response(method, url, headers=headers, body=body,
                                          timeout=min(30, remaining), limit=limit or MAX_RESPONSE + 1)
    # Only Retry-After is consumed by the Graph/OAuth JSON client.
    retry = {k: v for k, v in received.items() if k.lower() == 'retry-after' or k.lower() in keep}
    sys.stdout.buffer.write(json.dumps([status, retry]).encode() + b'\n' + raw)
    return 0


if __name__ == '__main__':
    sys.exit(main())
