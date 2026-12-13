import io
import json
import unittest
import urllib.error
from contextlib import nullcontext
from email.message import Message
from unittest.mock import Mock, patch

from glados_mcp import errors
from glados_mcp.rest import GladosClient, LOGS_ROUTE, RESULTS_ROUTE, STATUS_ROUTE, ZIP_ROUTE


TOKEN = "token-for-stream-test"
EXP_ID = "0123456789abcdef01234567"


def response(body=b"example", *, media="text/csv", size="7"):
    reply = io.BytesIO(body)
    reply.status = 200
    reply.headers = Message()
    reply.headers["Content-Type"] = media
    if size is not None:
        reply.headers["Content-Length"] = size
    return reply


class DownloadTransportTests(unittest.TestCase):
    def setUp(self):
        self.client = GladosClient("https://glados.example", lambda: TOKEN)
        self.stream = io.BytesIO()
        self.check_size = Mock()
        self.open_destination = Mock(return_value=nullcontext(self.stream))
        patcher = patch("glados_mcp.rest._OPENER.open")
        self.open_http = patcher.start()
        self.addCleanup(patcher.stop)

    def download(self, route=RESULTS_ROUTE):
        return self.client.download(route, {"expID": EXP_ID}, self.check_size, self.open_destination)

    def test_raw_bytes_and_request_contract(self):
        for route, media in [(RESULTS_ROUTE, "text/csv"), (LOGS_ROUTE, "text/plain"), (ZIP_ROUTE, "application/zip")]:
            with self.subTest(route=route):
                # Text can contain non-ASCII characters; a ZIP can contain any byte.
                body = b"PK\x00\xfe" if route == ZIP_ROUTE else "héllo\r\n".encode()
                self.stream.seek(0)
                self.stream.truncate()
                self.open_http.reset_mock()
                self.check_size.reset_mock()
                self.open_http.return_value = response(body, size=str(len(body)), media=media)
                self.assertEqual(self.download(route), len(body))
                self.check_size.assert_called_once_with(len(body))
                self.assertEqual(self.stream.getvalue(), body)
                self.open_http.assert_called_once()
                request = self.open_http.call_args.args[0]
                self.assertEqual(request.full_url, "https://glados.example" + route)
                self.assertEqual(request.get_method(), "POST")
                self.assertEqual(json.loads(request.data), {"expID": EXP_ID, "token": TOKEN})
                self.assertEqual(request.get_header("Accept-encoding"), "identity")

    def test_invalid_route_and_missing_credentials_do_not_connect(self):
        with self.assertRaises(errors.FacadeError) as raised:
            self.download(STATUS_ROUTE)
        self.assertEqual(raised.exception.code, errors.INVALID_ARGUMENT)
        self.client = GladosClient("https://glados.example", lambda: None)
        with self.assertRaises(errors.FacadeError) as raised:
            self.download()
        self.assertEqual(raised.exception.code, errors.NOT_LOGGED_IN)
        self.open_http.assert_not_called()
        self.check_size.assert_not_called()
        self.open_destination.assert_not_called()

    def test_size_check_can_refuse_before_reading_or_writing(self):
        reply = response(size="50000001")
        reply.read = Mock(side_effect=AssertionError("body was read"))
        self.open_http.return_value = reply
        self.check_size.side_effect = errors.FacadeError(errors.NOT_ALLOWED)
        with self.assertRaises(errors.FacadeError) as raised:
            self.download()
        self.assertEqual(raised.exception.code, errors.NOT_ALLOWED)
        self.check_size.assert_called_once_with(50_000_001)
        self.open_destination.assert_not_called()
        self.assertTrue(reply.closed)

    def test_bad_lengths_refused_before_size_check_or_destination(self):
        for size in [None, "-1", "2, 2", "9" * 10_000]:
            with self.subTest(size=size):
                reply = response(size=size)
                reply.read = Mock(side_effect=AssertionError("body was read"))
                self.open_http.return_value = reply
                with self.assertRaises(errors.FacadeError) as raised:
                    self.download()
                self.assertEqual(raised.exception.code, errors.UPSTREAM_ERROR)
                self.check_size.assert_not_called()
                self.open_destination.assert_not_called()

    def test_unexpected_encoding_ambiguous_length_and_wrong_media_are_refused(self):
        for header, value in [("Content-Encoding", "gzip"), ("Transfer-Encoding", "chunked"),
                              ("Content-Length", "7"), ("Content-Type", "text/html")]:
            with self.subTest(header=header):
                reply = response()
                if header == "Content-Type":
                    reply.headers.replace_header(header, value)
                else:
                    reply.headers[header] = value
                self.open_http.return_value = reply
                with self.assertRaises(errors.FacadeError) as raised:
                    self.download()
                self.assertEqual(raised.exception.code, errors.UPSTREAM_ERROR)
                self.check_size.assert_not_called()
                self.open_destination.assert_not_called()

    def test_credential_split_across_reads_is_refused(self):
        body = b"x" * (64 * 1024 - 5) + TOKEN.encode() + b"!!"
        self.open_http.return_value = response(body, size=str(len(body)))
        with self.assertRaises(errors.FacadeError) as raised:
            self.download()
        self.assertEqual(raised.exception.code, errors.UPSTREAM_ERROR)
        self.assertNotIn(TOKEN.encode(), self.stream.getvalue())

    def test_short_and_excess_bodies(self):
        for body in [b"abc", b"abcdef"]:
            with self.subTest(body=body):
                self.open_http.return_value = response(body, size="4")
                with self.assertRaises(errors.FacadeError) as raised:
                    self.download()
                self.assertEqual(raised.exception.code, errors.UPSTREAM_ERROR)

    def test_status_precedes_error_body(self):
        for status, code in [(302, errors.UPSTREAM_ERROR), (401, errors.AUTH_FAILED), (404, errors.NOT_FOUND),
                             (500, errors.UPSTREAM_ERROR)]:
            with self.subTest(status=status):
                self.open_http.side_effect = urllib.error.HTTPError(
                    "https://glados.example", status, "not_found", Message(), io.BytesIO(b"not_found"))
                with self.assertRaises(errors.FacadeError) as raised:
                    self.download()
                self.assertEqual(raised.exception.code, code)
                self.check_size.assert_not_called()
                self.open_destination.assert_not_called()

    def test_transport_failures_use_fixed_code_without_retrying(self):
        for at_open in (True, False):
            with self.subTest(at_open=at_open):
                self.open_http.reset_mock(side_effect=True)
                if at_open:
                    self.open_http.side_effect = urllib.error.URLError("private detail")
                else:
                    reply = response()
                    reply.read = Mock(side_effect=ConnectionResetError("private detail"))
                    self.open_http.return_value = reply
                with self.assertRaises(errors.FacadeError) as raised:
                    self.download()
                self.assertEqual(str(raised.exception), errors.UNAVAILABLE)
                self.open_http.assert_called_once()
