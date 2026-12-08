"""This module holds glue code between web servers and rolo. Any ASGI-compliant server can server rolo with
a few patches via ``rolo.serving.asgi``. Moreover, rolo can be served through twisted via
``rolo.serving.twisted``."""

SERVER_HEADER_PASSTHROUGH = "rolo.server_header.passthrough"
"""WSGI environ key that an application sets to a truthy value while handling a request (e.g.,
``request.environ[SERVER_HEADER_PASSTHROUGH] = True``), so that the response carries exactly the ``Server``
headers the application set, or none at all, instead of the web server's own. It has to be set before the
response starts. Currently only honored when serving through ``rolo.serving.twisted``."""
