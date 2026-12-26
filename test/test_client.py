from __future__ import annotations

import io
import json
import os
import pathlib
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import product
from unittest import mock

from octoprint_companion import client as companion
from octoprint_companion.client import (
    ClientError,
    MAX_JSON_BODY,
    OctoPrintClient,
    Response,
    SecretStore,
    authorize,
    canonical_url,
    classify_state,
    configure,
    image_dimensions,
    normalize_status,
    set_setting,
    _mjpeg_frames,
)


FIXTURES = pathlib.Path(__file__).parent / "fixtures"
TEST_JPEG = b"\xff\xd8\xff\xc0\x00\x11\x08\x00\x01\x00\x01" + (b"\x00" * 10) + b"\xff\xd9"


def fixture(name: str):
    return json.loads((FIXTURES / name).read_text())


class OctoPrintHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    starts: list[tuple[str, float]] = []
    api_key_headers: list[str | None] = []

    def log_message(self, *_args):
        pass

    def respond(self, status: int, body: bytes = b"", content_type: str = "application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        type(self).starts.append((self.path, time.monotonic()))
        type(self).api_key_headers.append(self.headers.get("X-Api-Key"))
        if self.path == "/api/job":
            self.server.both_requests.wait()
            self.respond(200, json.dumps(fixture("printing-job.json")).encode())
        elif self.path == "/api/printer?exclude=sd":
            self.server.both_requests.wait()
            self.respond(200, json.dumps(fixture("printing-printer.json")).encode())
        elif self.path == "/snapshot":
            self.respond(200, TEST_JPEG, "image/jpeg")
        elif self.path in {"/stream", "/stream-no-length"}:
            frames = (TEST_JPEG, TEST_JPEG)
            parts = []
            for frame in frames:
                length = b"" if self.path.endswith("no-length") else b"Content-Length: " + str(len(frame)).encode() + b"\r\n"
                parts.append(b"--frame\r\nContent-Type: image/jpeg\r\n" + length + b"\r\n" + frame + b"\r\n")
            self.respond(200, b"".join(parts) + b"--frame--\r\n", "multipart/x-mixed-replace; boundary=frame")
        elif self.path == "/redirect-cross":
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{self.server.server_port}/snapshot")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/forbidden":
            self.respond(403, b'{"error":"forbidden"}')
        elif self.path == "/api/version":
            self.respond(200, b'{"api":"0.1","server":"2.0.0"}')
        else:
            self.respond(404, b"{}")

    def do_POST(self):
        type(self).api_key_headers.append(self.headers.get("X-Api-Key"))
        length = int(self.headers.get("Content-Length", "0"))
        self.server.last_post = (self.path, json.loads(self.rfile.read(length) or b"{}"))
        self.respond(204)


class ServerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), OctoPrintHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        OctoPrintHandler.starts = []
        OctoPrintHandler.api_key_headers = []

    def test_simultaneous_loopback_requests(self):
        client = OctoPrintClient(self.url, "test-key", timeout=2)
        # Neither handler can respond until the other has entered.
        self.server.both_requests = threading.Barrier(2, timeout=1)
        result = client.fetch_status()

        self.assertEqual(result["state"], "printing")
        self.assertEqual(result["job"]["name"], "voronoi-lamp.gcode")
        self.assertEqual(result["progress"]["completion"], 63.4)
        self.assertEqual(result["temperature"]["tool0"]["actual"], 211.3)
        self.assertEqual(OctoPrintHandler.api_key_headers, ["test-key", "test-key"])

    def test_pause_resume_and_cancel_payloads(self):
        client = OctoPrintClient(self.url, "test-key")
        expectations = {
            "pause": {"command": "pause", "action": "pause"},
            "resume": {"command": "pause", "action": "resume"},
            "cancel": {"command": "cancel"},
        }
        for action, payload in expectations.items():
            with self.subTest(action=action):
                client.command(action)
                self.assertEqual(self.server.last_post, ("/api/job", payload))

    def test_snapshot_uses_private_runtime_file(self):
        client = OctoPrintClient(self.url, "test-key")
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            os.environ, {"XDG_RUNTIME_DIR": directory}
        ):
            target = client.fetch_snapshot("/snapshot")
            self.assertEqual(target.read_bytes(), TEST_JPEG)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertTrue(str(target).startswith(directory))
            self.assertEqual(OctoPrintHandler.api_key_headers[-1], "test-key")

    def test_camera_directory_symlink_is_rejected_without_touching_target(self):
        with tempfile.TemporaryDirectory() as runtime, tempfile.TemporaryDirectory() as victim:
            directory = pathlib.Path(runtime) / "io.github.luxore.octoprint"
            directory.symlink_to(victim, target_is_directory=True)
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": runtime}):
                with self.assertRaises(ClientError):
                    OctoPrintClient._store_frame(TEST_JPEG, "snapshot.jpg")
            self.assertEqual(list(pathlib.Path(victim).iterdir()), [])

    def test_camera_rejects_shared_runtime_and_frame_directories(self):
        for shared_child in (False, True):
            with self.subTest(shared_child=shared_child), tempfile.TemporaryDirectory() as runtime:
                directory = pathlib.Path(runtime)
                if shared_child:
                    directory /= "io.github.luxore.octoprint"
                    directory.mkdir()
                directory.chmod(0o755)
                with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": runtime}):
                    with self.assertRaises(ClientError):
                        OctoPrintClient._store_frame(TEST_JPEG, "snapshot.jpg")
                self.assertEqual(directory.stat().st_mode & 0o777, 0o755)

    def test_exclusive_temporary_collision_does_not_delete_existing_file(self):
        with tempfile.TemporaryDirectory() as runtime:
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": runtime}):
                path = OctoPrintClient._store_frame(TEST_JPEG, "snapshot.jpg")
                existing = path.parent / ".collision.tmp"
                existing.write_bytes(b"keep")
                with mock.patch("octoprint_companion.client.secrets.token_hex", return_value="collision"):
                    with self.assertRaises(ClientError):
                        OctoPrintClient._store_frame(TEST_JPEG, "snapshot.jpg")
                self.assertEqual(existing.read_bytes(), b"keep")

    def test_failed_frame_replace_preserves_previous_frame_and_cleans_temporary(self):
        with tempfile.TemporaryDirectory() as runtime:
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": runtime}):
                path = OctoPrintClient._store_frame(TEST_JPEG, "snapshot.jpg")
                with mock.patch("octoprint_companion.client.os.replace", side_effect=OSError("full")):
                    with self.assertRaises(ClientError):
                        OctoPrintClient._store_frame(TEST_JPEG, "snapshot.jpg")
                self.assertEqual(path.read_bytes(), TEST_JPEG)
                self.assertEqual(list(path.parent.iterdir()), [path])

    def test_frame_replacement_does_not_follow_destination_symlink(self):
        with tempfile.TemporaryDirectory() as runtime:
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": runtime}):
                path = OctoPrintClient._store_frame(TEST_JPEG, "snapshot.jpg")
                victim = pathlib.Path(runtime) / "keep"
                victim.write_bytes(b"keep")
                path.unlink()
                path.symlink_to(victim)
                OctoPrintClient._store_frame(TEST_JPEG, "snapshot.jpg")
                self.assertEqual(victim.read_bytes(), b"keep")
                self.assertFalse(path.is_symlink())
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_stream_uses_one_connection_and_private_runtime_file(self):
        client = OctoPrintClient(self.url, "test-key")
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            os.environ, {"XDG_RUNTIME_DIR": directory}
        ):
            paths = list(client.stream_frames("/stream", frames_per_second=1_000_000_000))
            self.assertEqual(len(paths), 2)
            self.assertEqual(paths[-1].read_bytes(), TEST_JPEG)
            self.assertEqual(paths[-1].stat().st_mode & 0o777, 0o600)
            self.assertEqual(OctoPrintHandler.api_key_headers[-1], "test-key")

    def test_stream_accepts_frames_without_content_length(self):
        client = OctoPrintClient(self.url, "test-key")
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            os.environ, {"XDG_RUNTIME_DIR": directory}
        ):
            paths = list(client.stream_frames("/stream-no-length", frames_per_second=1_000_000_000))
            self.assertEqual(len(paths), 2)
            self.assertEqual(paths[-1].read_bytes(), TEST_JPEG)

    def test_stream_does_not_leak_key_cross_origin(self):
        other = OctoPrintClient("http://localhost:9", "test-key", timeout=1)
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            os.environ, {"XDG_RUNTIME_DIR": directory}
        ):
            list(other.stream_frames(f"{self.url}/stream", frames_per_second=1_000_000_000))
        self.assertIsNone(OctoPrintHandler.api_key_headers[-1])

    def test_authenticated_snapshot_refuses_cross_origin_redirect(self):
        client = OctoPrintClient(self.url, "test-key")
        with self.assertRaisesRegex(ClientError, "unsafe cross-origin redirect"):
            client.fetch_snapshot("/redirect-cross")
        self.assertEqual([path for path, _started in OctoPrintHandler.starts], ["/redirect-cross"])

    def test_version_read_precedes_storage(self):
        for whitespace in ("", " ", "\t"):
            OctoPrintHandler.starts.clear()
            with mock.patch.object(SecretStore, "store") as store:
                authorize(self.url, api_key=whitespace + "fixture" + whitespace)
                store.assert_called_once_with(self.url, "fixture")
            self.assertEqual([path for path, _ in OctoPrintHandler.starts], ["/api/version"])


class SetupContract(unittest.TestCase):
    def test_validation_controls_persistence(self):
        for supplied, accepted in product((False, True), repeat=2):
            events = []

            def validate(path):
                events.append("validate")
                if not accepted:
                    raise ClientError("unavailable")

            def record(server, value):
                self.assertEqual((server, value), ("https://printer.example", "fixture"))
                events.append("save")

            with mock.patch.object(OctoPrintClient, "get_json", side_effect=validate), \
                    mock.patch.object(SecretStore, "store", record):
                value = " fixture " if supplied else " "
                if supplied and accepted:
                    authorize("https://printer.example/", api_key=value)
                else:
                    with self.assertRaises(ClientError):
                        authorize("https://printer.example/", api_key=value)
            self.assertEqual(events, ["validate"] * supplied + ["save"] * (supplied and accepted))

    def test_dialog_and_poll_selection(self):
        server = "https://printer.example"
        roots = ("", server, "https://other.example")
        for dialog, poll in product(roots, repeat=2):
            permitted = all(root in ("", server) for root in (dialog, poll))
            responses = [
                Response(204, {}, b""),
                Response(201, {"Location": poll + "/pending"},
                         json.dumps({"auth_dialog": dialog + "/confirm"}).encode()),
            ]
            with mock.patch.object(OctoPrintClient, "request", side_effect=responses) as send, \
                    mock.patch.object(companion.subprocess, "Popen") as launch:
                # A zero deadline observes only the initial handoff.
                expected = "timed out" if permitted else "unsafe authorization URL"
                with self.assertRaisesRegex(ClientError, expected):
                    authorize(server, timeout=0)
                self.assertEqual(send.call_count, 2)
                self.assertEqual(launch.call_count, int(permitted))
                if permitted:
                    self.assertEqual(launch.call_args.args[0][-1], server + "/confirm")

    def test_clear_targets_only_the_chosen_printer(self):
        for scheme, host, port in product(("http", "https"), ("printer.example", "192.0.2.42"),
                                          ("", ":5000")):
            server = f"{scheme}://{host}{port}"
            with mock.patch.object(companion.subprocess, "run") as run:
                SecretStore.clear(server)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0], [
                "/usr/bin/secret-tool", "clear", "application", "io.github.luxore.octoprint",
                "server", server,
            ])
            self.assertFalse(run.call_args.kwargs["check"])


class StatusContract(unittest.TestCase):
    def test_state_precedence(self):
        # Priority is independent of the order of flags on the wire.
        labels = {
            "cancelling": ("Cancelling",),
            "paused": ("Paused", "Pausing", "Paused from SD"),
            "printing": ("Starting", "Starting print from SD", "Printing", "Printing from SD",
                         "Resuming", "Finishing"),
            "offline": ("Offline", "Offline after error", "Disconnected", "Closed"),
            "error": ("Error",),
            "idle": ("Ready", "Operational"),
            "unknown": ("Unknown",),
        }
        votes = {
            "error": "error", "printing": "printing", "pausing": "paused",
            "paused": "paused", "resuming": "printing", "finishing": "printing",
            "cancelling": "cancelling", "ready": "idle", "operational": "idle",
        }
        for bits in product((False, True), repeat=len(votes)):
            flags = dict(zip(votes, bits))
            selected = {votes[k] for k, active in flags.items() if active}
            for group, texts in labels.items():
                for label, upper, from_job in product(texts, (False, True), (False, True)):
                    text = label.upper() if upper else label
                    active = selected | {group}
                    state = next(k for k in labels if k in active)
                    if state == "unknown":
                        state = "offline"
                    fault = "error" in active or label == "Offline after error"
                    self.assertEqual(classify_state(text, flags), (state, fault))
                    job = {"state": text if from_job else "Ignored"}
                    machine = {"flags": flags}
                    if not from_job:
                        machine["text"] = text
                    status = normalize_status(job, {"state": machine})
                    self.assertEqual((status["stateText"], status["state"], status["faulted"],
                                      status["connected"]), (text, state, fault, state != "offline"))

    def test_job_fields_and_missing_printer(self):
        for state, normalized, fault, connected in (
            ("Offline", "offline", False, False),
            ("Offline after error", "offline", True, False),
            ("Error", "error", True, True),
        ):
            self.assertEqual(classify_state(state), (normalized, fault))
            for error, display, name in product((None, " ", " Thermal runaway "),
                                                (None, "display.gcode"), (None, "file.gcode")):
                job = {"state": state, "error": error, "job": {"file": {"display": display, "name": name}}}
                result = normalize_status(job, None)
                self.assertEqual(
                    (result["stateText"], result["state"], result["connected"], result["faulted"]),
                    (state, normalized, connected, fault),
                )
                self.assertEqual(result["errorMessage"], (error or "").strip())
                self.assertEqual(result["job"]["name"], display or name or "")
                self.assertIsNone(result["progress"]["completion"])

        times = (None, 0, 0.5, 2, 60)
        for elapsed, remaining, fraction, error in product(times, times, (None, 0, 63.4, 100), (None, "Job")):
            job = {"progress": {"printTime": elapsed, "printTimeLeft": remaining, "completion": fraction},
                   "error": error}
            result = normalize_status(job, {"state": {"error": " Firmware "}})
            self.assertEqual(result["errorMessage"], error or "Firmware")
            eta = None if remaining is None else result["fetchedAt"] + int(remaining * 1000)
            self.assertEqual(result["progress"], dict(job["progress"], etaAt=eta))

    def test_job_and_printer_outcomes(self):
        # A disconnected printer is tolerable. A missing job never is.
        outcomes = (200, 403, 409, 500)
        for job, printer in product(outcomes, repeat=2):
            client = OctoPrintClient("printer.example")

            def fetch(path):
                code = job if path == "/api/job" else printer
                if code != 200:
                    raise ClientError("unavailable", code)
                return {"state": "Offline"} if path == "/api/job" else {"state": {"text": "Ready"}}

            expected = (403 if 403 in (job, printer) else job if job != 200
                        else printer if printer not in (200, 409) else None)
            with mock.patch.object(client, "get_json", fetch):
                if expected is None:
                    self.assertEqual(client.fetch_status()["connected"], printer == 200)
                else:
                    with self.assertRaises(ClientError) as err:
                        client.fetch_status()
                    self.assertEqual(err.exception.status, expected)


class MediaContract(unittest.TestCase):
    def test_snapshot_request_scope(self):
        schemes = {"http": 80, "https": 443}
        addresses = [(scheme, host, port) for scheme, host in product(
            schemes, ("printer.example", "viewer.example")
        ) for port in (None, schemes[scheme], 5000)]

        def url(endpoint):
            scheme, host, port = endpoint
            return f"{scheme}://{host}" + (f":{port}" if port else "")

        def scope(endpoint):
            scheme, host, port = endpoint
            return scheme, host, port or schemes[scheme]

        with mock.patch.object(companion, "open_request") as send, \
                tempfile.TemporaryDirectory() as directory, mock.patch.dict(
                    os.environ, {"XDG_RUNTIME_DIR": directory}
                ):
            response = send.return_value.__enter__.return_value
            response.headers.get_content_type.return_value = "image/jpeg"
            response.read.return_value = TEST_JPEG
            for server, destination, configured in product(addresses, addresses, (False, True)):
                marker = "fixture" if configured else None
                client = OctoPrintClient(url(server), marker)
                send.reset_mock()
                client.fetch_snapshot(url(destination) + "/snapshot")
                self.assertEqual(send.call_count, 1)
                self.assertTrue(send.call_args.kwargs["protect_origin"])
                request = send.call_args.args[0]
                self.assertEqual(request.full_url, url(destination) + "/snapshot")
                expected = marker if scope(server) == scope(destination) else None
                self.assertEqual(request.get_header("X-api-key"), expected)

            send.reset_mock()
            rejected = ("/snapshot?token=unused", "/snapshot#fragment",
                        "file:///tmp/snapshot.jpg", "//camera.example/snapshot")
            for server, marker, path in product(addresses, (None, "fixture"), rejected):
                with self.assertRaises(ClientError):
                    OctoPrintClient(url(server), marker).fetch_snapshot(path)
            send.assert_not_called()

    def test_response_limit(self):
        client = OctoPrintClient("printer.example")
        # Exhaust small limits and both sides of the actual production cutoff.
        for limit in (*range(33), MAX_JSON_BODY):
            sizes = range(35) if limit < 33 else (0, limit - 1, limit, limit + 1)
            with mock.patch.object(companion, "MAX_JSON_BODY", limit):
                for size in sizes:
                    response = io.BytesIO(b"x" * size)
                    response.status, response.headers = 200, {}
                    with mock.patch.object(companion, "open_request", return_value=response):
                        if size <= limit:
                            self.assertEqual(len(client.request("GET", "/api/version").body), size)
                        else:
                            with self.assertRaisesRegex(ClientError, "unexpectedly large response"):
                                client.request("GET", "/api/version")

    def test_frame_boundaries_reset_for_each_part(self):
        def stream(modes):
            expected = [TEST_JPEG[:-3] + bytes([index]) + TEST_JPEG[-2:] for index in range(len(modes))]
            body = bytearray()
            for length, frame in zip(modes, expected):
                body.extend(b"--frame\r\nContent-Type: image/jpeg\r\n")
                if length:
                    body.extend(b"Content-Length: %d\r\n" % len(frame))
                body.extend(b"\r\n" + frame + b"\r\n")
            body.extend(b"--frame--\r\n")
            self.assertEqual(list(_mjpeg_frames(io.BytesIO(body), b"frame")), expected)

        for count in range(7):
            for sequence in product((False, True), repeat=count):
                stream(sequence)
        for count, length in product(range(7, 71), (False, True)):
            stream([length] * count)

    def test_camera_dimensions(self):
        axes = (0, 1, 1953, 1954, 3999, 4000, 4001, 8192, 8193, 9000)
        for data in (b"<svg/>", b"GIF89a", b"RIFF....WEBP"):
            for length in range(len(data) + 1):
                with self.assertRaisesRegex(ClientError, "JPEG or PNG"):
                    image_dimensions(data[:length])
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            os.environ, {"XDG_RUNTIME_DIR": directory}
        ):
            for w, h in product(axes, repeat=2):
                headers = {
                    "jpg": TEST_JPEG[:7] + h.to_bytes(2, "big") + w.to_bytes(2, "big") + TEST_JPEG[11:],
                    "png": b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + w.to_bytes(4, "big") + h.to_bytes(4, "big"),
                }
                for ext, body in headers.items():
                    self.assertEqual(image_dimensions(body), (w, h))
                    filename = "snapshot." + ext
                    if min(w, h) >= 1 and max(w, h) <= 8192 and w * h <= 16_000_000:
                        self.assertEqual(OctoPrintClient._store_frame(body, filename).read_bytes(), body)
                    else:
                        with self.assertRaisesRegex(ClientError, "dimensions"):
                            OctoPrintClient._store_frame(body, filename)


class PreferencesContract(unittest.TestCase):
    def test_server_addresses(self):
        for scheme, host, port, path, space in product(
            ("", "http://", "https://"), ("printer.example", "192.0.2.42"),
            ("", ":5000", ":65535"), ("", "/", "/printer", "/printer/"), ("", " ")
        ):
            raw = scheme + host + port + path
            expected = (scheme or "http://") + host + port + path.rstrip("/")
            self.assertEqual(canonical_url(space + raw + space), expected)
            self.assertEqual(canonical_url(expected), expected)
        for scheme, host in product(("", "http://", "https://", "ftp://"), ("", ".", "not a url")):
            with self.assertRaisesRegex(ClientError, "complete OctoPrint URL"):
                OctoPrintClient(scheme + host)
        for scheme in ("http", "https"):
            for port in ("not-a-port", "65536"):
                with self.assertRaisesRegex(ClientError, "invalid port"):
                    canonical_url(f"{scheme}://printer.example:{port}")
            with self.assertRaisesRegex(ClientError, "Do not put credentials"):
                OctoPrintClient(f"{scheme}://unused:unused@printer.example")
        for scheme, host in product(("ftp", "file"), ("printer.example", "192.0.2.42")):
            with self.assertRaisesRegex(ClientError, "complete OctoPrint URL"):
                canonical_url(f"{scheme}://{host}")

    def test_setup_and_single_preference_writes(self):
        choices = ("stream", "snapshots", "off")
        flags = ("showProgress", "notifyFinished", "notifyPaused", "notifyError")
        boolean = ("true", "false")
        self.assertEqual(companion.PREFERENCE_SETTINGS, {"cameraMode", *flags})
        command = ["/usr/bin/omarchy", "bar", "set", "io.github.luxore.octoprint"]
        server = "http://printer.example"
        writes = []

        def capture(args, **options):
            self.assertTrue(options["check"])
            writes.append(args)

        with mock.patch.object(companion.subprocess, "run", capture):
            for mode, bits, snapshot, stream in product(
                (None, *choices), tuple(product((None, *boolean), repeat=len(flags))),
                (None, "/snapshot"), (None, "/stream"),
            ):
                prefs = {k: v for k, v in zip(flags, bits) if v is not None}
                if mode is not None:
                    prefs["cameraMode"] = mode
                expected = {"snapshotPath": snapshot, "streamPath": stream, **prefs,
                            "instanceUrl": server, "setupComplete": "true"}
                writes.clear()
                self.assertEqual(configure("printer.example", snapshot, stream, prefs), server)
                self.assertEqual(writes, [command + [k, v] for k, v in expected.items() if v is not None])

            for key, value in product(
                (*flags, "cameraMode", "refreshMode", "apiKey"),
                (*choices, *boolean, "both", "sometimes", "gentle", ""),
            ):
                writes.clear()
                valid = choices if key == "cameraMode" else boolean if key in flags else ()
                if value in valid:
                    set_setting(key, value)
                    self.assertEqual(writes, [command + [key, value]])
                    continue
                error = ("Unsupported" if not valid else "Stream, Snapshots, or Off"
                         if key == "cameraMode" else "true or false")
                with self.assertRaisesRegex(ClientError, error):
                    set_setting(key, value)
                with self.assertRaisesRegex(ClientError, error):
                    configure(server, "/snapshot", "/stream", {key: value})
                self.assertEqual(writes, [])

            for snapshot, stream in (("/snapshot?apikey=unused", "/stream"),
                                     ("/snapshot", "/stream?apikey=unused")):
                with self.assertRaisesRegex(ClientError, "credentials"):
                    configure(server, snapshot, stream)
                self.assertEqual(writes, [])


if __name__ == "__main__":
    unittest.main()
