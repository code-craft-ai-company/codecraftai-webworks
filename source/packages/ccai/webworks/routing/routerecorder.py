"""
    Route recorder module.

    A server layer that counts requests (the production server's metrics)
    wants to label them by the route they reached, ``/users/{id:int}``, and
    not by the path a client sent, ``/users/7f3c9a-...``: a raw path can carry
    tokens a client put in a URL, and every distinct path would become a
    label of its own. The route is only known to the dispatcher, several
    layers further in (behind the ASGI bridge, in another scope dict), so the
    server puts a recorder, a plain dict, into the WSGI environ of a request;
    the ASGI bridge passes the same dict on in the ASGI scope, and the
    dispatcher writes into it what it routed. Copies of the scope are shallow,
    so every layer sees the one dict.
"""

from typing import Any, Dict, Mapping, Optional


#: Key of the recorder in the WSGI environ and in the ASGI scope of a request
ROUTE_RECORDER_KEY: str = "webworks.route_recorder"

#: Key in the recorder: the route template the dispatcher matched
ROUTE_RECORDER_TEMPLATE: str = "route"

#: Key in the recorder: True once a dispatcher routed the request, matched or not
ROUTE_RECORDER_ROUTED: str = "routed"

#: Label of a request a dispatcher routed but no route matched (404, 405, redirects)
UNMATCHED_ROUTE_LABEL: str = "__unmatched__"


def create_route_recorder() -> Dict[str, Any]:
    """
        Create an empty route recorder.

        :returns: The recorder, to be put into the environ or scope under
            :data:`ROUTE_RECORDER_KEY`.
    """
    rtnval: Dict[str, Any] = {}
    return rtnval


def get_route_recorder(scope: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """
        Get the route recorder a server put into a request's environ or scope.

        :param scope: The WSGI environ or ASGI scope, or None.

        :returns: The recorder, or None when there is none.
    """
    rtnval: Optional[Dict[str, Any]] = None

    if scope is not None:
        candidate = scope.get(ROUTE_RECORDER_KEY)
        if isinstance(candidate, dict):
            rtnval = candidate

    return rtnval


def record_routing(scope: Optional[Mapping[str, Any]], route_template: Optional[str] = None) -> None:
    """
        Record that a request was routed and, when a route matched, its template.

        Does nothing when the request carries no recorder.

        :param scope: The WSGI environ or ASGI scope of the request.
        :param route_template: The template of the matched route, None while
            no route has matched.
    """
    recorder = get_route_recorder(scope)

    if recorder is None:
        return

    recorder[ROUTE_RECORDER_ROUTED] = True
    if route_template is not None:
        recorder[ROUTE_RECORDER_TEMPLATE] = route_template

    return


def resolve_route_label(recorder: Optional[Mapping[str, Any]], fallback: str) -> str:
    """
        Decide the label of a request from its route recorder.

        :param recorder: The route recorder of the request, or None.
        :param fallback: The label of a request that no dispatcher routed (a
            plain WSGI or ASGI application); the caller passes the request path.

        :returns: The matched route template; :data:`UNMATCHED_ROUTE_LABEL`
            when a dispatcher routed the request and no route matched; the
            fallback otherwise.
    """
    rtnval = fallback

    if recorder is not None:
        route_template = recorder.get(ROUTE_RECORDER_TEMPLATE)
        if isinstance(route_template, str) and route_template != "":
            rtnval = route_template
        elif recorder.get(ROUTE_RECORDER_ROUTED) is True:
            rtnval = UNMATCHED_ROUTE_LABEL

    return rtnval
