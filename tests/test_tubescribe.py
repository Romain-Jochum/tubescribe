"""Tests for the local yt-dlp / TypeWhisper bridge."""

import http.client
import json
import plistlib
import tempfile
import threading
import unittest
from email.parser import BytesParser
from email.policy import HTTP
from pathlib import Path

import tubescribe as h


def valid_body(**overrides):
    body = {
        "video_id": "aqz-KE-bpKQ",
        "mode": "1080",
        "transcribe": True,
        "model": "parakeet-tdt-0.6b-v3",
        "language": "auto",
    }
    body.update(overrides)
    return body


class ParseJobRequestTest(unittest.TestCase):
    def test_valid_request(self):
        spec = h.parse_job_request(valid_body())
        self.assertEqual(spec, h.JobSpec("aqz-KE-bpKQ", "1080", True, "parakeet-tdt-0.6b-v3", "auto"))

    def test_model_optional_when_not_transcribing(self):
        spec = h.parse_job_request(valid_body(transcribe=False, model=None))
        self.assertIsNone(spec.model)

    def test_model_required_when_transcribing(self):
        with self.assertRaises(h.BadRequest):
            h.parse_job_request(valid_body(model=None))

    def test_rejects_invalid_fields(self):
        for bad in (
            {"video_id": "../../etc/pas"},
            {"video_id": "short"},
            {"mode": "200"},
            {"language": "de; rm -rf"},
            {"model": "x" * 101},
            {"model": "--exec=evil"},
            {"transcribe": "yes"},
        ):
            with self.subTest(bad=bad), self.assertRaises(h.BadRequest):
                h.parse_job_request(valid_body(**bad))

    def test_rejects_non_object(self):
        with self.assertRaises(h.BadRequest):
            h.parse_job_request(["aqz-KE-bpKQ"])


class YtdlpArgsTest(unittest.TestCase):
    def test_audio_mode(self):
        args = h.ytdlp_args(h.parse_job_request(valid_body(mode="audio")), Path("/out"), "yt-dlp", "/bin/node")
        self.assertEqual(args[0], "yt-dlp")
        self.assertEqual(args[-1], "https://www.youtube.com/watch?v=aqz-KE-bpKQ")
        joined = " ".join(args)
        self.assertIn("-f ba[ext=m4a]/ba -x --audio-format m4a", joined)
        self.assertIn("--js-runtimes node:/bin/node", joined)
        self.assertIn("-P /out", joined)

    def test_video_mode_sorts_by_resolution_cap(self):
        args = h.ytdlp_args(h.parse_job_request(valid_body(mode="2160")), Path("/out"), "yt-dlp", None)
        joined = " ".join(args)
        self.assertIn("-f bv*+ba/b -S res:2160,vcodec:h264,acodec:aac --merge-output-format mp4", joined)
        self.assertNotIn("--js-runtimes", joined)


class ParseProgressTest(unittest.TestCase):
    def test_total_bytes(self):
        self.assertEqual(h.parse_progress("TSPROG 50 100 NA"), 0.5)

    def test_estimate_fallback(self):
        self.assertEqual(h.parse_progress("TSPROG 25 NA 100.0"), 0.25)

    def test_unknown_total(self):
        self.assertIsNone(h.parse_progress("TSPROG 25 NA NA"))

    def test_other_line(self):
        self.assertIsNone(h.parse_progress("[download] 50% of 10MiB"))


class TypewhisperFieldsTest(unittest.TestCase):
    def test_auto(self):
        spec = h.parse_job_request(valid_body(language="auto"))
        self.assertEqual(h.typewhisper_fields(spec), [("model", "parakeet-tdt-0.6b-v3")])

    def test_language(self):
        spec = h.parse_job_request(valid_body(language="fr"))
        self.assertEqual(h.typewhisper_fields(spec), [("model", "parakeet-tdt-0.6b-v3"), ("language", "fr")])

    def test_translate(self):
        spec = h.parse_job_request(valid_body(language="translate"))
        self.assertEqual(
            h.typewhisper_fields(spec),
            [("model", "parakeet-tdt-0.6b-v3"), ("task", "translate"), ("target_language", "en")],
        )


class EncodeMultipartTest(unittest.TestCase):
    def test_round_trip(self):
        body, content_type = h.encode_multipart([("model", "m1")], "file", "a.m4a", b"\x00\x01audio", "audio/mp4")
        msg = BytesParser(policy=HTTP).parsebytes(b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + body)
        parts = {p.get_param("name", header="content-disposition"): p for p in msg.iter_parts()}
        self.assertEqual(parts["model"].get_content(), "m1")
        self.assertEqual(parts["file"].get_filename(), "a.m4a")
        self.assertEqual(parts["file"].get_payload(decode=True), b"\x00\x01audio")


META = {
    "id": "aqz-KE-bpKQ",
    "title": "Big Buck Bunny",
    "channel": "Blender",
    "upload_date": "20141110",
    "webpage_url": "https://www.youtube.com/watch?v=aqz-KE-bpKQ",
    "duration": 635,
}


class RenderMarkdownTest(unittest.TestCase):
    def test_plain_text(self):
        md = h.render_markdown(META, {"text": "Hello world.", "engine": "parakeet", "model": "m", "language": "en"})
        self.assertTrue(md.startswith("# Big Buck Bunny\n"))
        self.assertIn("- Source: <https://www.youtube.com/watch?v=aqz-KE-bpKQ>", md)
        self.assertIn("- Uploaded: 2014-11-10", md)
        self.assertIn("- Duration: 0:10:35", md)
        self.assertIn("- Transcribed with: parakeet / m (language: en)", md)
        self.assertIn("## Transcript\n\nHello world.\n", md)

    def test_segments_with_timestamps(self):
        result = {"text": "a b", "segments": [{"start": 0, "text": " a"}, {"start": 65.4, "text": "b "}]}
        md = h.render_markdown(META, result)
        self.assertIn("[0:00:00] a\n\n[0:01:05] b\n", md)


class JobToDictTest(unittest.TestCase):
    def test_serialisable_without_lock(self):
        job = h.Job(id="j1", spec=h.parse_job_request(valid_body()))
        job.update(state="downloading", progress=0.5)
        data = json.loads(json.dumps(job.to_dict()))
        self.assertEqual(data["state"], "downloading")
        self.assertEqual(data["progress"], 0.5)
        self.assertEqual(data["spec"]["video_id"], "aqz-KE-bpKQ")
        self.assertNotIn("lock", data)


class TranscribeUrlTest(unittest.TestCase):
    def test_waits_for_unloaded_models(self):
        self.assertEqual(
            h.transcribe_url("http://127.0.0.1:8978"), "http://127.0.0.1:8978/v1/transcribe?await_download=1"
        )


class IdleTrackerTest(unittest.TestCase):
    def test_exits_only_when_idle_and_no_jobs(self):
        tracker = h.IdleTracker(idle_s=60, now=0)
        self.assertFalse(tracker.should_exit(59))
        self.assertTrue(tracker.should_exit(61))
        tracker.touch(61)
        self.assertFalse(tracker.should_exit(100))
        tracker.job_started()
        self.assertFalse(tracker.should_exit(1000))
        tracker.job_finished(1000)
        self.assertFalse(tracker.should_exit(1059))
        self.assertTrue(tracker.should_exit(1061))


class JobPersistenceTest(unittest.TestCase):
    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            job = h.Job(id="a" * 32, spec=h.parse_job_request(valid_body()))
            job.update(state="done", file="/x.mp4")
            h.save_job(job, Path(tmp))
            self.assertEqual(h.load_job("a" * 32, Path(tmp))["file"], "/x.mp4")

    def test_rejects_bad_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(h.load_job("../../etc/passwd", Path(tmp)))
            self.assertIsNone(h.load_job("b" * 32, Path(tmp)))


class ActivatedSocketTest(unittest.TestCase):
    def test_none_outside_launchd(self):
        self.assertIsNone(h.activated_socket())


class RenderPlistTest(unittest.TestCase):
    def test_on_demand_socket_agent(self):
        data = plistlib.loads(h.render_plist(["/uv", "run", "/h.py"], 8977, {"PATH": "/bin"}, Path("/log")).encode())
        self.assertEqual(data["Label"], h.AGENT_LABEL)
        self.assertEqual(data["ProgramArguments"], ["/uv", "run", "/h.py"])
        listener = data["Sockets"]["Listeners"]
        self.assertEqual((listener["SockNodeName"], listener["SockServiceName"]), ("127.0.0.1", "8977"))
        self.assertNotIn("RunAtLoad", data)
        self.assertNotIn("KeepAlive", data)
        self.assertEqual(data["EnvironmentVariables"], {"PATH": "/bin"})


class SummarizeModelsTest(unittest.TestCase):
    def test_keeps_every_model_with_menu_fields(self):
        raw = {
            "models": [
                {"id": "parakeet-ultra", "name": "Parakeet Ultra", "engine_name": "Parakeet",
                 "status": "not_configured", "selected": True, "size_description": "~630 MB"},
                {"id": "voxtral-mini-latest", "name": "Voxtral Mini Latest", "engine_name": "Mistral AI"},
                {"name": "no id"},
            ]
        }  # fmt: skip
        self.assertEqual(
            h.summarize_models(raw),
            [
                {"id": "parakeet-ultra", "name": "Parakeet Ultra", "engine_name": "Parakeet", "selected": True},
                {"id": "voxtral-mini-latest", "name": "Voxtral Mini Latest", "engine_name": "Mistral AI",
                 "selected": False},
            ],
        )  # fmt: skip


class AgentEnvTest(unittest.TestCase):
    def test_path_and_settings_passthrough(self):
        environ = {"TUBESCRIBE_OUT_DIR": "~/Movies", "TUBESCRIBE_PORT": "9000", "HOME": "/Users/x", "SECRET": "s"}
        self.assertEqual(
            h.agent_env(["/opt/homebrew/bin", "/opt/homebrew/bin", "/u/.local/bin"], environ),
            {
                "PATH": "/opt/homebrew/bin:/u/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                "TUBESCRIBE_OUT_DIR": "~/Movies",
                "TUBESCRIBE_PORT": "9000",
            },
        )


class HostAllowedTest(unittest.TestCase):
    def test_hosts(self):
        self.assertTrue(h.host_allowed("127.0.0.1:8977", 8977))
        self.assertTrue(h.host_allowed("localhost:8977", 8977))
        self.assertFalse(h.host_allowed("evil.example:8977", 8977))
        self.assertFalse(h.host_allowed(None, 8977))


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        config = h.Config(
            port=0,
            out_dir=Path("/tmp"),
            typewhisper="http://127.0.0.1:9",
            ytdlp="yt-dlp",
            node=None,
            state_dir=Path(self.tmp.name),
        )
        self.server = h.make_server(config)
        self.port = self.server.server_address[1]
        self.server.config = h.Config(**{**config.__dict__, "port": self.port})
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def request(self, method, path, headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = json.loads(resp.read() or b"null")
        conn.close()
        return resp.status, data, resp

    def test_requires_custom_header(self):
        status, _, _ = self.request("GET", "/health")
        self.assertEqual(status, 403)

    def test_rejects_foreign_host(self):
        status, _, _ = self.request("GET", "/health", {"X-Tubescribe": "1", "Host": "evil.example"})
        self.assertEqual(status, 403)

    def test_health(self):
        status, data, resp = self.request("GET", "/health", {"X-Tubescribe": "1"})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertIsNone(resp.getheader("Access-Control-Allow-Origin"))

    def test_bad_job_request(self):
        status, data, _ = self.request(
            "POST", "/jobs", {"X-Tubescribe": "1", "Content-Type": "application/json"}, json.dumps({"video_id": "x"})
        )
        self.assertEqual(status, 400)
        self.assertIn("video_id", data["error"])

    def test_persisted_job_survives_restart(self):
        job = h.Job(id="c" * 32, spec=h.parse_job_request(valid_body()))
        job.update(state="done")
        h.save_job(job, Path(self.tmp.name))
        status, data, _ = self.request("GET", "/jobs/" + "c" * 32, {"X-Tubescribe": "1"})
        self.assertEqual((status, data["state"]), (200, "done"))

    def test_models_reports_typewhisper_error(self):
        status, data, _ = self.request("GET", "/models", {"X-Tubescribe": "1"})
        self.assertEqual(status, 502)
        self.assertIn("TypeWhisper not reachable", data["error"])

    def test_unknown_job(self):
        status, _, _ = self.request("GET", "/jobs/nope", {"X-Tubescribe": "1"})
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
