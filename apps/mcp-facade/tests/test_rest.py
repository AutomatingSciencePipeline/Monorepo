import json
import unittest

from glados_mcp import errors
from glados_mcp.errors import FacadeError
from glados_mcp.rest import (AGENT_FIELD, AGENT_MARKER, QUERY_ROUTE, STATUS_ROUTE, GladosClient, TransportError,
                             UploadFile, encode_multipart, start_route, urllib_transport)
from tests import fake_glados

TOKEN = "SENTINEL-TOKEN-7f3a"


class FakeTransport:
    """Records calls and replays scripted outcomes: (status, body) tuples or exceptions."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []
        # File parts of each call, in the same order as `calls`; None for a JSON request
        self.files = []

    def __call__(self, url, payload, timeout, files=None):
        self.calls.append((url, dict(payload), timeout))
        self.files.append(files)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        status, body = outcome
        return status, body if isinstance(body, bytes) else json.dumps(body).encode()


def make_client(transport, token=TOKEN):
    return GladosClient("https://glados.example", lambda: token, transport=transport, max_retries=2)


class TestGladosClient(unittest.TestCase):
    def test_attaches_token_and_fields(self):
        transport = FakeTransport((200, {"success": True}))
        self.assertEqual(make_client(transport).post(STATUS_ROUTE, {"eid": "x"}), {"success": True})
        url, payload, _ = transport.calls[0]
        self.assertEqual(url, "https://glados.example/api/cli/status")
        self.assertEqual(payload, {"eid": "x", "token": TOKEN})

    def test_agent_fields_cannot_override_token(self):
        transport = FakeTransport((200, {}))
        make_client(transport).post(QUERY_ROUTE, {"exp_title": "*", "token": "attacker"})
        self.assertEqual(transport.calls[0][1]["token"], TOKEN)

    def test_no_token_makes_no_request(self):
        transport = FakeTransport()
        with self.assertRaises(FacadeError) as ctx:
            make_client(transport, token=None).post(STATUS_ROUTE, {})
        self.assertEqual(ctx.exception.code, errors.NOT_LOGGED_IN)
        self.assertEqual(transport.calls, [])

    def test_unknown_route_refused(self):
        transport = FakeTransport()
        with self.assertRaises(FacadeError):
            make_client(transport).post("/api/cli/downloadResult", {})
        self.assertEqual(transport.calls, [])

    def test_transport_errors_retried_then_unavailable(self):
        transport = FakeTransport(TransportError(), TransportError(), TransportError())
        with self.assertRaises(FacadeError) as ctx:
            make_client(transport).post(STATUS_ROUTE, {})
        self.assertEqual(ctx.exception.code, errors.UNAVAILABLE)
        self.assertEqual(len(transport.calls), 3)

    def test_transport_error_then_success(self):
        transport = FakeTransport(TransportError(), (200, {"ok": 1}))
        self.assertEqual(make_client(transport).post(STATUS_ROUTE, {}), {"ok": 1})
        self.assertEqual(len(transport.calls), 2)

    def test_http_errors_are_not_retried(self):
        for status, code in ((401, errors.AUTH_FAILED), (403, errors.AUTH_FAILED), (400, errors.INVALID_ARGUMENT),
                             (404, errors.UPSTREAM_ERROR), (500, errors.UPSTREAM_ERROR),
                             (302, errors.UPSTREAM_ERROR)):
            with self.subTest(status=status):
                transport = FakeTransport((status, {"response": "Missing User"}))
                with self.assertRaises(FacadeError) as ctx:
                    make_client(transport).post(STATUS_ROUTE, {})
                self.assertEqual(ctx.exception.code, code)
                self.assertEqual(len(transport.calls), 1)

    def test_bad_bodies(self):
        for body in (b"<html>oops</html>", b"[1, 2]", b"\xff\xfe"):
            with self.subTest(body=body), self.assertRaises(FacadeError) as ctx:
                make_client(FakeTransport((200, body))).post(STATUS_ROUTE, {})
            self.assertEqual(ctx.exception.code, errors.UPSTREAM_ERROR)

    def test_errors_never_carry_the_token(self):
        transport = FakeTransport((500, ("boom " + TOKEN).encode()))
        with self.assertRaises(FacadeError) as ctx:
            make_client(transport).post(STATUS_ROUTE, {})
        self.assertNotIn(TOKEN, str(ctx.exception))
        self.assertNotIn(TOKEN, repr(ctx.exception))


class TestRequest(unittest.TestCase):
    """`request` hands the status and body to the tool instead of mapping them itself."""

    def test_status_and_body_are_passed_through(self):
        for status in (200, 202, 403, 404, 409, 500, 502, 503):
            with self.subTest(status=status):
                transport = FakeTransport((status, {"success": False, "error": "some_code"}))
                self.assertEqual(make_client(transport).request(STATUS_ROUTE, {"eid": "x"}),
                                 (status, {"success": False, "error": "some_code"}))
                self.assertEqual(len(transport.calls), 1)

    def test_body_that_is_not_a_json_object_is_none(self):
        for body in (b"not_found", b"[1, 2]", b"\xff\xfe", b""):
            with self.subTest(body=body):
                self.assertEqual(make_client(FakeTransport((404, body))).request(STATUS_ROUTE), (404, None))

    def test_401_is_auth_failed_on_every_route(self):
        with self.assertRaises(FacadeError) as ctx:
            make_client(FakeTransport((401, {"error": "auth_error"}))).request(STATUS_ROUTE)
        self.assertEqual(ctx.exception.code, errors.AUTH_FAILED)

    def test_token_echo_fails_closed_for_any_status(self):
        for status in (200, 202, 404, 503):
            with self.subTest(status=status), self.assertRaises(FacadeError) as ctx:
                make_client(FakeTransport((status, {"error": "echo " + TOKEN}))).request(STATUS_ROUTE)
            self.assertEqual(ctx.exception.code, errors.UPSTREAM_ERROR)

    def test_unknown_route_and_missing_token_make_no_request(self):
        transport = FakeTransport()
        with self.assertRaises(FacadeError) as ctx:
            make_client(transport).request("/api/cli/downloadResult", {})
        self.assertEqual(ctx.exception.code, errors.INVALID_ARGUMENT)
        with self.assertRaises(FacadeError) as ctx:
            make_client(transport, token=None).request(STATUS_ROUTE, {})
        self.assertEqual(ctx.exception.code, errors.NOT_LOGGED_IN)
        self.assertEqual(transport.calls, [])

    def test_start_route_needs_a_hex_id_in_the_path(self):
        exp_id = "0123456789abcdef01234567"
        transport = FakeTransport((200, {}))
        make_client(transport).request(start_route(exp_id), mutating=True)
        self.assertEqual(transport.calls[0][0], "https://glados.example/api/experiments/start/" + exp_id)
        bad_routes = ("/api/experiments/start/", "/api/experiments/start/" + exp_id.upper(),
                      "/api/experiments/start/" + exp_id + "/..", "/api/experiments/start/../cli/tokenAuth",
                      "/api/experiments/start/" + exp_id + "?x=1", "/api/experiments/delete/" + exp_id,
                      "/api/experiments/start/" + exp_id + "\n", None)
        for bad in bad_routes:
            with self.subTest(bad=bad), self.assertRaises(FacadeError) as ctx:
                make_client(transport).request(bad, mutating=True)
            self.assertEqual(ctx.exception.code, errors.INVALID_ARGUMENT)
        self.assertEqual(len(transport.calls), 1)

    def test_read_requests_carry_no_agent_marker(self):
        transport = FakeTransport((200, {}))
        make_client(transport).request(STATUS_ROUTE, {"eid": "x"})
        self.assertEqual(transport.calls[0][1], {"eid": "x", "token": TOKEN})
        self.assertEqual(transport.files, [None])

    def test_mutating_requests_carry_the_fixed_agent_marker(self):
        transport = FakeTransport((200, {}))
        make_client(transport).request(STATUS_ROUTE, {"eid": "x", AGENT_FIELD: "someone-else"}, mutating=True)
        self.assertEqual(transport.calls[0][1], {"eid": "x", "token": TOKEN, AGENT_FIELD: AGENT_MARKER})

    def test_caller_cannot_set_the_marker_on_a_read(self):
        transport = FakeTransport((200, {}))
        make_client(transport).request(STATUS_ROUTE, {AGENT_FIELD: "forged"})
        self.assertNotIn(AGENT_FIELD, transport.calls[0][1])

    def test_multipart_uses_the_form_token_field(self):
        transport = FakeTransport((200, {}))
        files = {"file": UploadFile("a.py", b"print(1)")}
        make_client(transport).request(STATUS_ROUTE, {"execFileID": "f", "token": "attacker", "userToken": "attacker"},
                                       files=files, mutating=True)
        self.assertEqual(transport.calls[0][1], {"execFileID": "f", "userToken": TOKEN, AGENT_FIELD: AGENT_MARKER})
        self.assertEqual(transport.files, [files])

    def test_reserved_names_are_refused_as_file_parts(self):
        for name in ("token", "userToken", AGENT_FIELD):
            for mutating in (False, True):
                with self.subTest(name=name, mutating=mutating):
                    transport = FakeTransport()
                    files = {"file": UploadFile("a.py", b"x"), name: UploadFile("b", b"forged")}
                    with self.assertRaises(FacadeError) as ctx:
                        make_client(transport).request(STATUS_ROUTE, {}, files=files, mutating=mutating)
                    self.assertEqual(ctx.exception.code, errors.INVALID_ARGUMENT)
                    self.assertEqual(transport.calls, [])

    def test_mutating_call_is_not_retried_by_default(self):
        # The response may be lost after the server acted, so a repeat could act twice
        transport = FakeTransport(TransportError())
        with self.assertRaises(FacadeError) as ctx:
            make_client(transport).request(STATUS_ROUTE, {}, mutating=True)
        self.assertEqual(ctx.exception.code, errors.UNAVAILABLE)
        self.assertEqual(len(transport.calls), 1)

    def test_mutating_call_can_opt_in_to_retries(self):
        transport = FakeTransport(TransportError(), (200, {"ok": 1}))
        self.assertEqual(make_client(transport).request(STATUS_ROUTE, {}, mutating=True, max_retries=1),
                         (200, {"ok": 1}))
        self.assertEqual(len(transport.calls), 2)

    def test_retries_can_be_turned_off_for_a_read(self):
        transport = FakeTransport(TransportError())
        with self.assertRaises(FacadeError) as ctx:
            make_client(transport).request(STATUS_ROUTE, {}, max_retries=0)
        self.assertEqual(ctx.exception.code, errors.UNAVAILABLE)
        self.assertEqual(len(transport.calls), 1)

    def test_timeout_override(self):
        transport = FakeTransport((200, {}), (200, {}))
        client = make_client(transport)
        client.request(STATUS_ROUTE, {})
        client.request(STATUS_ROUTE, {}, timeout=120)
        self.assertEqual([call[2] for call in transport.calls], [10, 120])


class TestMultipartEncoding(unittest.TestCase):
    def test_round_trip_keeps_every_byte(self):
        # Every byte value, CRLF sequences and something that looks like a boundary line
        content = bytes(range(256)) * 3 + b"\r\n--glados-mcp-not-the-boundary\r\n\r\n"
        body, content_type = encode_multipart({"execFileID": "abc", "note": "caf\u00e9"},
                                              {"file": UploadFile("run me.py", content)})
        fields, files = fake_glados.parse_multipart(content_type, body)
        self.assertEqual(fields, {"execFileID": "abc", "note": "caf\u00e9"})
        self.assertEqual(files, {"file": ("run me.py", content)})

    def test_file_name_cannot_break_out_of_its_header(self):
        body, content_type = encode_multipart({}, {"file": UploadFile('a"; name="userToken\r\nX: y', b"data")})
        fields, files = fake_glados.parse_multipart(content_type, body)
        self.assertEqual(fields, {})
        self.assertEqual(list(files), ["file"])
        self.assertEqual(files["file"][1], b"data")

    def test_boundary_differs_between_requests(self):
        first = encode_multipart({"a": "1"}, {})[1]
        second = encode_multipart({"a": "1"}, {})[1]
        self.assertNotEqual(first, second)


class TestUrllibTransport(unittest.TestCase):
    """Exercises the real HTTP transport against the local fake server."""

    def setUp(self):
        self.server, self.base_url = fake_glados.start()

    def tearDown(self):
        self.server.shutdown()

    def test_real_round_trip(self):
        status, body = urllib_transport(self.base_url + STATUS_ROUTE,
                                        {"token": fake_glados.VALID_TOKEN, "eid": fake_glados.KNOWN_EXP_ID}, 5)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["success"])

    def test_http_error_status_is_returned_not_raised(self):
        status, _ = urllib_transport(self.base_url + STATUS_ROUTE, {"token": "bad"}, 5)
        self.assertEqual(status, 401)

    def test_multipart_round_trip(self):
        content = bytes(range(256)) * 8
        status, body = urllib_transport(self.base_url + fake_glados.UPLOAD_ROUTE,
                                        {"userToken": fake_glados.VALID_TOKEN}, 5,
                                        files={"file": UploadFile("exp.bin", content)})
        self.assertEqual(status, 200)
        self.assertRegex(json.loads(body)["fileId"], r"\A[0-9a-f]{24}\Z")
        recorded = self.server.requests[-1]
        self.assertEqual(recorded.path, fake_glados.UPLOAD_ROUTE)
        self.assertEqual(recorded.fields, {"userToken": fake_glados.VALID_TOKEN})
        self.assertEqual(recorded.files, {"file": ("exp.bin", content)})

    def test_json_routes_refuse_multipart(self):
        # Catches a read tool that switches encodings by accident
        for route, fields in ((STATUS_ROUTE, {"eid": fake_glados.KNOWN_EXP_ID}), (QUERY_ROUTE, {"exp_title": "*"})):
            with self.subTest(route=route):
                status, _ = urllib_transport(self.base_url + route, {"userToken": fake_glados.VALID_TOKEN, **fields},
                                             5, files={"file": UploadFile("exp.bin", b"data")})
                self.assertEqual(status, 400)

    def test_upload_route_needs_a_file_part(self):
        status, _ = urllib_transport(self.base_url + fake_glados.UPLOAD_ROUTE, {"token": fake_glados.VALID_TOKEN}, 5)
        self.assertEqual(status, 400)

    def test_every_request_is_recorded(self):
        urllib_transport(self.base_url + STATUS_ROUTE, {"token": "bad"}, 5)
        urllib_transport(self.base_url + STATUS_ROUTE, {"token": fake_glados.VALID_TOKEN}, 5)
        self.assertEqual([request.path for request in self.server.requests], [STATUS_ROUTE, STATUS_ROUTE])

    def test_redirects_are_not_followed(self):
        status, _ = urllib_transport(self.base_url + "/redirect", {}, 5)
        self.assertEqual(status, 302)

    def test_connection_refused_is_transport_error(self):
        port = self.server.server_address[1]
        self.server.shutdown()
        self.server.server_close()
        with self.assertRaises(TransportError):
            urllib_transport(f"http://127.0.0.1:{port}/api/cli/status", {}, 2)
