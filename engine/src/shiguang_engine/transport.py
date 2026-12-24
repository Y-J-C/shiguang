from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener


class ServiceUnavailable(RuntimeError):
    pass


class RejectRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


def direct_open(request, *, timeout):
    return build_opener(ProxyHandler({}), RejectRedirect()).open(request, timeout=timeout)
