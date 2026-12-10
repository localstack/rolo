"""gRPC status codes, see https://grpc.github.io/grpc/core/md_doc_statuscodes.html."""

import enum


class StatusCode(enum.IntEnum):
    """The gRPC status codes that are sent in the ``grpc-status`` trailer."""

    OK = 0
    CANCELLED = 1
    UNKNOWN = 2
    INVALID_ARGUMENT = 3
    DEADLINE_EXCEEDED = 4
    NOT_FOUND = 5
    ALREADY_EXISTS = 6
    PERMISSION_DENIED = 7
    RESOURCE_EXHAUSTED = 8
    FAILED_PRECONDITION = 9
    ABORTED = 10
    OUT_OF_RANGE = 11
    UNIMPLEMENTED = 12
    INTERNAL = 13
    UNAVAILABLE = 14
    DATA_LOSS = 15
    UNAUTHENTICATED = 16


def from_http_status(status_code: int) -> StatusCode:
    """
    Maps a non-OK HTTP status code to a gRPC status code, as described in
    https://github.com/grpc/grpc/blob/master/doc/http-grpc-status-mapping.md.

    :param status_code: the HTTP status code
    :return: the gRPC status code
    """
    if status_code == 400:
        return StatusCode.INTERNAL
    if status_code == 401:
        return StatusCode.UNAUTHENTICATED
    if status_code == 403:
        return StatusCode.PERMISSION_DENIED
    if status_code == 404:
        return StatusCode.UNIMPLEMENTED
    if status_code in (429, 502, 503, 504):
        return StatusCode.UNAVAILABLE
    return StatusCode.UNKNOWN
